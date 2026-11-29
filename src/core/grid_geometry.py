def _tick_decimals(tick_size: float) -> int:
    try:
        t = float(tick_size)
        if t > 0 and t < 1.0:
            import math
            return max(2, min(8, -int(math.floor(math.log10(t) + 1e-12))))
    except Exception:
        pass
    return 2

from src.config import TICK_SIZES, LOT_STEPS, MIN_QTYS, HL_PERP_SPECS, IC_FX_SPECS
import math
from typing import Dict, Any, List, Optional
from src.config import TICK_SIZES

def round_to_tick(price: float, tick_size: float = 0.25) -> float:
    if tick_size <= 0:
        return price
    ticks = round(price / tick_size)
    dec = _tick_decimals(tick_size)
    return round(ticks * tick_size, dec)

def round_entry(price: float, side: str, tick_size: float = 0.25) -> float:
    ticks = price / tick_size
    if side == "LONG":
        dec = _tick_decimals(tick_size)
        return round(math.floor(ticks + 1e-9) * tick_size, dec)
    elif side == "SHORT":
        dec = _tick_decimals(tick_size)
        return round(math.ceil(ticks - 1e-9) * tick_size, dec)
    dec = _tick_decimals(tick_size)
    return round(round(ticks) * tick_size, dec)

class HarmonicGridGeometry:
    ROLES = {
        0: "STOP_LOW",
        1: "OUTER_BUFFER",
        2: "SWEEP_WICK",
        3: "BREAKER_MT",
        4: "QUARTILE_ANCHOR",
        5: "BREAKER_FRONT",
        6: "MID_TRANSIT",
        7: "SUB_EQ_PIVOT",
        8: "MEDIAN_EQUILIBRIUM",
        9: "PREM_EQ_PIVOT",
        10: "PREM_MID_TRANSIT",
        11: "PREM_BREAKER_FRONT",
        12: "PREM_QUARTILE_ANCHOR",
        13: "PREM_BREAKER_MT",
        14: "PREM_SWEEP_WICK",
        15: "PREM_OUTER_BUFFER",
        16: "STOP_HIGH"
    }

    TARGET_RUNGS = {
        2: 4, 3: 5, 4: 6, 5: 7, 6: 8, 7: 8,
        9: 8, 10: 8, 11: 9, 12: 10, 13: 11, 14: 12
    }

    @staticmethod
    def get_range_level(rung_idx: int) -> float:
        return round(rung_idx / 16.0, 4)

    def __init__(
        self,
        range_low: float,
        range_high: float,
        resolution: int = 16,
        tick_size: Optional[float] = None,
        multiplier: float = 0.20,
        fee_per_rt: float = 1.86,
        r_budget: Optional[float] = None,
        r_side_budget: float = 200.0,
        instrument: str = "NNQ"
    ):
        self.instrument = instrument.upper()
        self.tick_size = tick_size if tick_size is not None else TICK_SIZES.get(self.instrument, 0.50 if self.instrument == "NNQ" else 0.25)
        self.range_low = round_to_tick(range_low, self.tick_size)
        self.range_high = round_to_tick(range_high, self.tick_size)
        self.resolution = resolution
        self.multiplier = float(multiplier)
        self.fee_per_rt = float(fee_per_rt)
        self.r_side_budget = float(r_budget if r_budget is not None else r_side_budget)

        self.delta_p = self.range_high - self.range_low
        self.s_step = self.delta_p / float(self.resolution)
        self.s_harvest = round_to_tick(2.0 * self.s_step, self.tick_size)

        self.sl_low = round_to_tick(self.range_low - self.s_step, self.tick_size)
        self.sl_high = round_to_tick(self.range_high + self.s_step, self.tick_size)

    def snap_harmonic_before(self, price: float, side: str) -> float:
        raw_level = (price - self.range_low) / self.s_step
        if side.upper() == "SHORT":
            snapped_idx = math.floor(raw_level + 1e-9)
        else:
            snapped_idx = math.ceil(raw_level - 1e-9)
        snapped_price = self.range_low + (snapped_idx * self.s_step)
        return round_to_tick(snapped_price, self.tick_size)

    def diagnose_breaker(self, p1: Optional[float], p2: Optional[float], side: str = "LONG") -> Dict[str, Any]:
        if p1 is not None and p2 is not None:
            width_pts = abs(float(p1) - float(p2))
            width_L = round(width_pts / self.s_step, 2)
            if side == "LONG":
                front = max(float(p1), float(p2))
                back = min(float(p1), float(p2))
            else:
                front = min(float(p1), float(p2))
                back = max(float(p1), float(p2))
        else:
            width_pts = 0.0
            width_L = 0.0
            front = None
            back = None

        if width_L <= 0:
            regime = "UNDEFINED"
            fit = "OPTION_M4_UNIFIED"
        elif width_L < 3.0:
            regime = "NARROW"
            fit = "OPTION_I_QUARTILE_BOX"
        elif width_L <= 5.5:
            regime = "NORMAL"
            fit = "OPTION_M4_UNIFIED"
        else:
            regime = "WIDE"
            fit = "OPTION_B"

        return {
            "front": front,
            "back": back,
            "width_pts": round(width_pts, 2),
            "width_L": width_L,
            "regime": regime,
            "best_fit": fit
        }


    def generate_trend_breaker_profile(
        self,
        direction: str,
        brk_front: Optional[float] = None,
        brk_back: Optional[float] = None,
        brk_poc: Optional[float] = None
    ) -> Dict[str, Any]:
        """
        Directional Trend-Continuation Model:
        - Structural Entries: Mitigation, Absorption, and Breaker Front.
        - Inclusive Equilibrium Domain Rule:
            BULLISH: Allowed strictly <= 8 (Discount + Midline)
            BEARISH: Allowed strictly >= 8 (Premium + Midline)
        - Targeted Structural Exits:
            Mitigation    -> 0.50 (L8 Equilibrium)
            Absorption    -> 0.75 (L12 Quartile for Longs / L4 for Shorts)
            Breaker Front -> 1.00 (L16 External Boundary for Longs / L0 for Shorts)
        - Rotation Cap: Strictly 1 rotation per level.
        """
        is_bull = str(direction).upper() in ("BULLISH", "LONG", "BUY")
        span = self.range_high - self.range_low

        default_front = (self.range_low + 0.3125 * span) if is_bull else (self.range_high - 0.3125 * span)
        default_back = (self.range_low + 0.1875 * span) if is_bull else (self.range_high - 0.1875 * span)

        f_px = brk_front if (brk_front is not None and brk_front > 0) else default_front
        b_px = brk_back if (brk_back is not None and brk_back > 0) else default_back

        f_idx = max(1, min(15, int(round((f_px - self.range_low) / self.s_step))))
        b_idx = max(1, min(15, int(round((b_px - self.range_low) / self.s_step))))
        abs_idx = int(round((f_idx + b_idx) / 2.0))

        if is_bull:
            # Ensure 3 distinct discount levels (1 <= r_idx <= 7)
            raw_front = max(f_idx, b_idx)
            raw_mit = min(f_idx, b_idx)
            # Clamp front edge to L7 so it operates as a valid discount entry below Eq
            front_idx = min(7, max(3, raw_front if raw_front < 8 else 7))
            mit_idx = max(1, min(front_idx - 2, raw_mit))
            abs_idx = int(round((front_idx + mit_idx) / 2.0))
            if abs_idx == front_idx:
                abs_idx = front_idx - 1
            if abs_idx == mit_idx:
                mit_idx = max(1, abs_idx - 1)
            
            candidate_rungs = [
                (front_idx, 'BREAKER_FRONT', 14),  # Front edge -> 0.875 (L14 Sweep Wick, -1/8 retracted)
                (abs_idx, 'ABSORPTION', 10),       # Mid absorption -> 0.625 (L10 Premium Transit, -1/8 retracted)
                (mit_idx, 'MITIGATION', 8)         # Deepest mitigation -> 0.50 (L8 Equilibrium Magnet)
            ]
            active_entries = {}
            for r_idx, role, tp_idx in candidate_rungs:
                if 1 <= r_idx <= 7 and r_idx not in active_entries:
                    active_entries[r_idx] = {'role': role, 'tp_idx': tp_idx}
            return {
                'name': 'OPTION_F_TREND_BREAKER',
                'label': 'Directional Trend Breaker (Bullish)',
                'direction': 'LONG',
                'discount_rungs': sorted(list(active_entries.keys())),
                'premium_rungs': [],
                'target_mapping': active_entries,
                'default_cap': 1
            }
        else:
            # Ensure 3 distinct premium levels (9 <= r_idx <= 15)
            raw_front = min(f_idx, b_idx)
            raw_mit = max(f_idx, b_idx)
            # Clamp front edge to L9 so it operates as a valid premium entry above Eq
            front_idx = max(9, min(13, raw_front if raw_front > 8 else 9))
            mit_idx = min(15, max(front_idx + 2, raw_mit))
            abs_idx = int(round((front_idx + mit_idx) / 2.0))
            if abs_idx == front_idx:
                abs_idx = front_idx + 1
            if abs_idx == mit_idx:
                mit_idx = min(15, abs_idx + 1)
            
            candidate_rungs = [
                (front_idx, 'BREAKER_FRONT', 2),   # Front edge -> 0.125 (L2 Sweep Wick, +1/8 retracted)
                (abs_idx, 'ABSORPTION', 6),        # Mid absorption -> 0.375 (L6 Discount Transit, +1/8 retracted)
                (mit_idx, 'MITIGATION', 8)         # Deepest mitigation -> 0.50 (L8 Equilibrium Magnet)
            ]
            active_entries = {}
            for r_idx, role, tp_idx in candidate_rungs:
                if 9 <= r_idx <= 15 and r_idx not in active_entries:
                    active_entries[r_idx] = {'role': role, 'tp_idx': tp_idx}
            return {
                'name': 'OPTION_F_TREND_BREAKER',
                'label': 'Directional Trend Breaker (Bearish)',
                'direction': 'SHORT',
                'discount_rungs': [],
                'premium_rungs': sorted(list(active_entries.keys())),
                'target_mapping': active_entries,
                'default_cap': 1
            }
    M4_UNIFIED_SCHEDULES = {
        2:  [0.10],
        3:  [0.30, 0.21, 0.147, 0.103],
        4:  [0.40, 0.28, 0.196, 0.137],
        5:  [0.10, 0.07, 0.049],
        6:  [0.10, 0.07],
        10: [0.10, 0.07],
        11: [0.10, 0.07, 0.049],
        12: [0.40, 0.28, 0.196, 0.137],
        13: [0.30, 0.21, 0.147, 0.103],
        14: [0.10],
    }

    def generate_grid(
        self,
        active_discount_rungs: List[int],
        active_premium_rungs: List[int],
        brk_low_front: Optional[float] = None,
        brk_low_back: Optional[float] = None,
        brk_low_poc: Optional[float] = None,
        brk_high_front: Optional[float] = None,
        brk_high_back: Optional[float] = None,
        brk_high_poc: Optional[float] = None,
        target_mapping: Optional[Dict[int, Any]] = None,
        profile_key: Optional[str] = None
    ) -> Dict[int, Dict[str, Any]]:
        raw_prices = [round_to_tick(self.range_low + i * self.s_step, self.tick_size) for i in range(17)]
        max_snap_dist = 0.60 * self.s_step

        prices = list(raw_prices)
        snap_reason = {i: "Geometric Natural" for i in range(17)}
        snap_roles = {}

        # 1. Base roles: Equilibrium, Stops, and internal mid-range decimal fractions
        snap_roles[0] = "STOP_LOW"
        snap_roles[8] = "MEDIAN_EQUILIBRIUM"
        snap_roles[16] = "STOP_HIGH"

        for i in range(1, 8):
            snap_roles[i] = f"MID_RANGE ({i / 16.0:.4f})"
        for i in range(9, 16):
            snap_roles[i] = f"MID_RANGE ({i / 16.0:.4f})"

        # 2. Quartiles stay strictly geometric (tick rounding only, zero snap distortion)
        prices[4] = round_to_tick(raw_prices[4], self.tick_size)
        snap_roles[4] = "QUARTILE_ANCHOR (0.2500)"
        snap_reason[4] = "Harmonic Octave Quartile (25%)"

        prices[12] = round_to_tick(raw_prices[12], self.tick_size)
        snap_roles[12] = "PREM_QUARTILE_ANCHOR (0.7500)"
        snap_reason[12] = "Harmonic Octave Quartile (75%)"

        is_m4 = (str(profile_key or "").upper() == "OPTION_M4_UNIFIED")
        d_mt_exact = raw_prices[3]
        s_mt_exact = raw_prices[13]

        # 3. Demand Breaker Snapping & Dynamic Outer Sweep
        if brk_low_front is not None and brk_low_back is not None:
            f_low = max(float(brk_low_front), float(brk_low_back))
            b_low = min(float(brk_low_front), float(brk_low_back))
            mt_low = (f_low + b_low) / 2.0
            d_mt_exact = mt_low
            wl_d = abs(f_low - b_low) / self.s_step if self.s_step > 0 else 0.0

            if is_m4:
                if 3.0 <= wl_d <= 5.5:
                    leash = 0.50 * self.s_step
                    cand_mt3 = min(raw_prices[3] + leash, max(raw_prices[3] - leash, mt_low))
                    prices[3] = round_entry(cand_mt3, "LONG", self.tick_size)
                    snap_reason[3] = "M4 Leash MT (0.50 step)"
                    cand_f5 = min(raw_prices[5] + leash, max(raw_prices[5] - leash, f_low))
                    if cand_f5 < raw_prices[8] - self.tick_size:
                        prices[5] = round_entry(cand_f5, "LONG", self.tick_size)
                        snap_reason[5] = "M4 Leash Front (0.50 step)"
                snap_roles[3] = "BREAKER_MT"
                snap_roles[5] = "BREAKER_FRONT"
                snap_roles[2] = "SWEEP_WICK"
            else:
                d_front_idx = max(1, min(7, int(round((f_low - self.range_low) / self.s_step))))
                d_mt_idx = max(1, min(d_front_idx - 1, int(round((mt_low - self.range_low) / self.s_step))))

                cand_f = f_low if target_mapping else min(raw_prices[8] - self.tick_size, f_low)
                if profile_key not in {"OPTION_M4_UNIFIED", "OPTION_A", "OPTION_B", "OPTION_C", "OPTION_I_QUARTILE_BOX"}:  # STATIC_HARMONIC
                    prices[d_front_idx] = round_entry(cand_f, "LONG", self.tick_size)
                snap_roles[d_front_idx] = "BREAKER_FRONT"
                snap_reason[d_front_idx] = "Demand Breaker Front Edge (Exact)"

                cand_mt = min(prices[d_front_idx] - self.tick_size, mt_low)
                if profile_key not in {"OPTION_M4_UNIFIED", "OPTION_A", "OPTION_B", "OPTION_C", "OPTION_I_QUARTILE_BOX"}:  # STATIC_HARMONIC
                    prices[d_mt_idx] = round_entry(cand_mt, "LONG", self.tick_size)
                snap_roles[d_mt_idx] = "BREAKER_MT"
                snap_reason[d_mt_idx] = "Demand Breaker 50% MT"

                for r_mid in range(d_mt_idx + 1, d_front_idx):
                    if r_mid != 4:
                        snap_roles[r_mid] = "BREAKER_ABSORPTION"
                        snap_reason[r_mid] = "Breaker Absorption Core"

                sweep_idx_long = max(1, d_mt_idx - 1)
                snap_roles[sweep_idx_long] = "SWEEP_WICK"
                snap_reason[sweep_idx_long] = "Outer Mitigation Liquidity Sweep"

                for r_ext in range(1, sweep_idx_long):
                    snap_roles[r_ext] = "EXT_RUNWAY"
                    snap_reason[r_ext] = "External Buffer Runway"

        # 4. Supply Breaker Snapping & Dynamic Outer Sweep
        if brk_high_front is not None and brk_high_back is not None:
            f_high = min(float(brk_high_front), float(brk_high_back))
            b_high = max(float(brk_high_front), float(brk_high_back))
            mt_high = (f_high + b_high) / 2.0
            s_mt_exact = mt_high
            wl_s = abs(b_high - f_high) / self.s_step if self.s_step > 0 else 0.0

            if is_m4:
                if 3.0 <= wl_s <= 5.5:
                    leash = 0.50 * self.s_step
                    cand_mt13 = max(raw_prices[13] - leash, min(raw_prices[13] + leash, mt_high))
                    prices[13] = round_entry(cand_mt13, "SHORT", self.tick_size)
                    snap_reason[13] = "M4 Leash MT (0.50 step)"
                    cand_f11 = max(raw_prices[11] - leash, min(raw_prices[11] + leash, f_high))
                    if cand_f11 > raw_prices[8] + self.tick_size:
                        prices[11] = round_entry(cand_f11, "SHORT", self.tick_size)
                        snap_reason[11] = "M4 Leash Front (0.50 step)"
                snap_roles[13] = "PREM_BREAKER_MT"
                snap_roles[11] = "PREM_BREAKER_FRONT"
                snap_roles[14] = "PREM_SWEEP_WICK"
            else:
                s_front_idx = max(9, min(15, int(round((f_high - self.range_low) / self.s_step))))
                s_mt_idx = max(s_front_idx + 1, min(15, int(round((mt_high - self.range_low) / self.s_step))))

                cand_sf = f_high if target_mapping else max(raw_prices[8] + self.tick_size, f_high)
                if profile_key not in {"OPTION_M4_UNIFIED", "OPTION_A", "OPTION_B", "OPTION_C", "OPTION_I_QUARTILE_BOX"}:  # STATIC_HARMONIC
                    prices[s_front_idx] = round_entry(cand_sf, "SHORT", self.tick_size)
                snap_roles[s_front_idx] = "PREM_BREAKER_FRONT"
                snap_reason[s_front_idx] = "Supply Breaker Front Edge (Exact)"

                cand_smt = max(prices[s_front_idx] + self.tick_size, mt_high)
                if profile_key not in {"OPTION_M4_UNIFIED", "OPTION_A", "OPTION_B", "OPTION_C", "OPTION_I_QUARTILE_BOX"}:  # STATIC_HARMONIC
                    prices[s_mt_idx] = round_entry(cand_smt, "SHORT", self.tick_size)
                snap_roles[s_mt_idx] = "PREM_BREAKER_MT"
                snap_reason[s_mt_idx] = "Supply Breaker 50% MT"

                for r_mid in range(s_front_idx + 1, s_mt_idx):
                    if r_mid != 12:
                        snap_roles[r_mid] = "PREM_BREAKER_ABSORPTION"
                        snap_reason[r_mid] = "Prem Breaker Absorption Core"

                sweep_idx_short = min(15, s_mt_idx + 1)
                snap_roles[sweep_idx_short] = "PREM_SWEEP_WICK"
                snap_reason[sweep_idx_short] = "Outer Mitigation Liquidity Sweep"

                for r_ext in range(sweep_idx_short + 1, 16):
                    snap_roles[r_ext] = "PREM_EXT_RUNWAY"
                    snap_reason[r_ext] = "External Buffer Runway"

        # Strictly enforce price monotonicity
        for i in range(1, 16):
            if prices[i] <= prices[i - 1]:
                prices[i] = round_to_tick(prices[i - 1] + self.tick_size, self.tick_size)

        if active_discount_rungs is None:
            active_discount_rungs = [2, 3, 4, 5, 6, 7]
        if active_premium_rungs is None:
            active_premium_rungs = [9, 10, 11, 12, 13, 14]

        n_disc = len(active_discount_rungs)
        n_prem = len(active_premium_rungs)
        r_target_disc = (self.r_side_budget / n_disc) if n_disc > 0 else 0.0
        r_target_prem = (self.r_side_budget / n_prem) if n_prem > 0 else 0.0

        grid = {}
        for idx in range(17):
            if idx < 8:
                side = "LONG"
            elif idx > 8:
                side = "SHORT"
            elif idx in active_discount_rungs:
                side = "LONG"
            elif idx in active_premium_rungs:
                side = "SHORT"
            else:
                side = "MID"
            is_active = (idx in active_discount_rungs) if side == "LONG" else ((idx in active_premium_rungs) if side == "SHORT" else False)

            role = snap_roles.get(idx, f"MID_RANGE ({idx / 16.0:.4f})")
            if not is_active:
                cap = 0
            elif "BREAKER_FRONT" in role:
                cap = 3   # Primary edge rejection: 3 rotations
            elif "BREAKER_ABSORPTION" in role:
                cap = 2   # Inner core volume absorption: 2 rotations
            elif "BREAKER_MT" in role:
                cap = 1   # Structural exhaustion line: 1-shot limit
            elif "SWEEP_WICK" in role:
                cap = 1   # Outer boundary sweep: 1-shot limit
            elif "EXT_RUNWAY" in role:
                cap = 1   # Perimeter extension runway: 1-shot limit (protect against runaway momentum)
            elif idx in (1, 2, 14, 15) and "BREAKER" not in role:
                cap = 1   # Outer boundary deciles default to 1 rotation unless snapped to breaker
            elif "QUARTILE_ANCHOR" in role:
                # Quartile adopts the cap of its closest neighbor inward toward Equilibrium (L8)
                inward_neighbor_idx = (idx + 1) if idx < 8 else (idx - 1)
                neighbor_role = snap_roles.get(inward_neighbor_idx, "")
                if "BREAKER_FRONT" in neighbor_role:
                    cap = 3
                elif "BREAKER_ABSORPTION" in neighbor_role:
                    cap = 2
                elif "BREAKER_MT" in neighbor_role:
                    cap = 1
                else:
                    cap = 4   # Inherits Mid-Range corridor dynamic (4 rotations)
            else:
                cap = 4   # Mid-Range corridor and octave deciles: 4 rotations

            px = prices[idx]
            raw_px = raw_prices[idx]
            snap_delta = round_to_tick(px - raw_px, self.tick_size)
            target_rung = self.TARGET_RUNGS.get(idx, idx)
            range_lvl = self.get_range_level(idx)

            if side == "LONG":
                dist_stop = abs(px - self.sl_low)
                k_i = (dist_stop * self.multiplier) + self.fee_per_rt
                if target_mapping and idx in target_mapping:
                    tp_idx = target_mapping[idx]["tp_idx"]
                    tp_px = round_to_tick(self.range_low + tp_idx * self.s_step, self.tick_size)
                    cap = 1
                else:
                    tp_px = round_to_tick(px + self.s_harvest, self.tick_size)
                sl_px = self.sl_low
                r_target = r_target_disc
            elif side == "SHORT":
                dist_stop = abs(px - self.sl_high)
                k_i = (dist_stop * self.multiplier) + self.fee_per_rt
                if target_mapping and idx in target_mapping:
                    tp_idx = target_mapping[idx]["tp_idx"]
                    tp_px = round_to_tick(self.range_low + tp_idx * self.s_step, self.tick_size)
                    cap = 1
                else:
                    tp_px = round_to_tick(px - self.s_harvest, self.tick_size)
                sl_px = self.sl_high
                r_target = r_target_prem
            else:
                dist_stop = 0.0
                k_i = 0.0
                tp_px = px
                sl_px = 0.0
                r_target = 0.0

            rot_sched = list(self.M4_UNIFIED_SCHEDULES.get(idx, [])) if (is_m4 and is_active) else []
            if is_m4:
                if is_active and rot_sched:
                    cap = len(rot_sched)
                    r_target = self.r_side_budget * rot_sched[0]
                else:
                    cap = 0
                    r_target = 0.0

            is_p = ("HL_PERP" in self.instrument or "-USD" in self.instrument or (self.instrument in HL_PERP_SPECS or self.instrument in IC_FX_SPECS))
            if cap > 0 and k_i > 0:
                exact_qty = r_target / k_i
                if is_m4:
                    # M4-Clean fractional 0.01 sizing: floor to 0.01 step; if < 0.01 keep at 0 rather than blowing out budget
                    contracts = round(int(exact_qty * 100.0) / 100.0, 2) if is_p else int(exact_qty)
                else:
                    contracts = max(0.01, round(exact_qty, 2)) if is_p else max(1, round(exact_qty))
                realized_risk = round(contracts * k_i, 2)
            else:
                exact_qty = 0.0
                contracts = 0
                realized_risk = 0.0

            if target_mapping is not None and idx in target_mapping:
                cap = 1
            reward_pts = round_to_tick(abs(tp_px - px), self.tick_size)
            gross_reward = contracts * reward_pts * self.multiplier
            net_reward = max(0.0, gross_reward - (self.fee_per_rt * contracts))
            reward_dollar = round(net_reward, 2)
            rr_ratio = round(reward_dollar / realized_risk, 2) if realized_risk > 0 else 0.0
            grid[idx] = {
                "index": idx,
                "role": role,
                "side": side,
                "range_level": range_lvl,
                "price": px,
                "raw_price": raw_px,
                "snap_delta": snap_delta,
                "snap_reason": snap_reason.get(idx, role),
                "tp": tp_px,
                "sl": sl_px,
                "target_rung": target_rung,
                "cap": cap,
                "rotations": 0,
                "contracts": contracts,
                "exact_qty": round(exact_qty, 4),
                "unit_risk": round(k_i, 2),
                "k_i": k_i,
                "reward_pts": reward_pts,
                "risk_dollar": realized_risk,
                "reward_dollar": reward_dollar,
                "rr_ratio": rr_ratio,
                "weight": rot_sched[0] if rot_sched else contracts,
                "target_risk_dollar": round(r_target, 2),
                "rot_risk_schedule": rot_sched,
                "d_mt_exact": d_mt_exact,
                "s_mt_exact": s_mt_exact,
                "r_side_budget": self.r_side_budget,
                "decimal_multiplier": 1.0,
                "is_active": is_active
            }

        # Dynamic budget optimizer: fill remaining budget without exceeding r_side_budget
        for active_side in ["LONG", "SHORT"]:
            active_rungs = [idx for idx, r in grid.items() if r.get("side") == active_side and r.get("cap", 0) > 0 and r.get("k_i", 0) > 0]
            if not active_rungs:
                continue

            current_risk = sum(grid[idx]["contracts"] * grid[idx]["k_i"] for idx in active_rungs)
            step_q = 0.01 if ("HL_PERP" in self.instrument or "-USD" in self.instrument or (self.instrument in HL_PERP_SPECS or self.instrument in IC_FX_SPECS)) else 1
            min_q = 0 if is_m4 else step_q
            while current_risk > self.r_side_budget and any(grid[idx]["contracts"] > min_q for idx in active_rungs):
                candidates = [idx for idx in active_rungs if grid[idx]["contracts"] > min_q]
                if is_m4:
                    idx_to_trim = max(candidates, key=lambda i: (grid[i]["contracts"] * grid[i]["k_i"]) - grid[i].get("target_risk_dollar", 0.0))
                else:
                    idx_to_trim = max(candidates, key=lambda i: grid[i]["k_i"])
                grid[idx_to_trim]["contracts"] = round(grid[idx_to_trim]["contracts"] - step_q, 2)
                current_risk = sum(grid[idx]["contracts"] * grid[idx]["k_i"] for idx in active_rungs)

            rem_budget = self.r_side_budget - current_risk
            while rem_budget > 0:
                eligible = [idx for idx in active_rungs if (grid[idx]["k_i"] * step_q) <= rem_budget]
                if not eligible:
                    break
                if is_m4:
                    deficit_eligible = [i for i in eligible if (grid[i].get("target_risk_dollar", 0.0) - grid[i]["contracts"] * grid[i]["k_i"]) >= (grid[i]["k_i"] * step_q * 0.5)]
                    if not deficit_eligible:
                        break
                    best_idx = max(deficit_eligible, key=lambda i: ((grid[i].get("target_risk_dollar", 0.0) - grid[i]["contracts"] * grid[i]["k_i"]), -abs(8 - i)))
                else:
                    best_idx = min(eligible, key=lambda i: grid[i]["k_i"])
                grid[best_idx]["contracts"] = round(grid[best_idx]["contracts"] + step_q, 2)
                rem_budget -= (grid[best_idx]["k_i"] * step_q)

            for idx in active_rungs:
                c = grid[idx]["contracts"]
                grid[idx]["risk_dollar"] = round(c * grid[idx]["k_i"], 2)
                grid[idx]["reward_dollar"] = round(max(0.0, c * grid[idx]["reward_pts"] * self.multiplier - (self.fee_per_rt * c)), 2)
                grid[idx]["rr_ratio"] = round(grid[idx]["reward_dollar"] / grid[idx]["risk_dollar"], 2) if grid[idx]["risk_dollar"] > 0 else 0.0

        return grid

    def compute_remaining_risk(self, grid_state: Dict[int, Dict[str, Any]]) -> Dict[str, float]:
        """Calculates live remaining risk by side taking into account exhausted rungs."""
        long_rem = 0.0
        short_rem = 0.0

        for idx, r in grid_state.items():
            side = r.get("side", "MID")
            if side not in ("LONG", "SHORT"):
                continue

            cap = r.get("cap", 0)
            rots = r.get("rotations", 0)
            open_pos = r.get("open_position", 0) or r.get("position", 0)
            k_i = r.get("k_i", r.get("unit_risk", 0.0))
            order_qty = r.get("contracts", 0)

            # If rung holds an active open position, that risk is locked until TP/SL
            pos_risk = abs(open_pos) * k_i

            # If rung has remaining rotations allowed, pending limit orders still carry risk
            unexhausted = (rots < cap) if cap > 0 else False
            pending_risk = order_qty * k_i if unexhausted and (open_pos == 0) else 0.0

            rung_live_risk = pos_risk + pending_risk

            if side == "LONG":
                long_rem += rung_live_risk
            elif side == "SHORT":
                short_rem += rung_live_risk

        return {
            "long_rem_risk": round(long_rem, 2),
            "short_rem_risk": round(short_rem, 2),
            "max_side_rem_risk": round(max(long_rem, short_rem), 2)
        }

    def generate_proposal_package(
        self,
        brk_low_front: Optional[float] = None,
        brk_low_back: Optional[float] = None,
        brk_low_poc: Optional[float] = None,
        brk_high_front: Optional[float] = None,
        brk_high_back: Optional[float] = None,
        brk_high_poc: Optional[float] = None
    ) -> Dict[str, Any]:
        d_diag = self.diagnose_breaker(brk_low_front, brk_low_back, side="LONG")
        s_diag = self.diagnose_breaker(brk_high_front, brk_high_back, side="SHORT")

        max_L = max(d_diag["width_L"], s_diag["width_L"])
        if max_L <= 0:
            composite_regime = "NORMAL"
            composite_fit = "OPTION_M4_UNIFIED"
        elif max_L < 3.0:
            composite_regime = "NARROW"
            composite_fit = "OPTION_I_QUARTILE_BOX"
        elif max_L <= 5.5:
            composite_regime = "NORMAL"
            composite_fit = "OPTION_M4_UNIFIED"
        else:
            composite_regime = "WIDE"
            composite_fit = "OPTION_B"

        # Derive dynamic breaker-centered rungs for Option D
        d_front_idx = 5
        if brk_low_front is not None:
            d_front_idx = max(2, min(7, int(round((float(brk_low_front) - self.range_low) / self.s_step))))
        s_front_idx = 11
        if brk_high_front is not None:
            s_front_idx = max(9, min(14, int(round((float(brk_high_front) - self.range_low) / self.s_step))))

        # Build dynamic cluster including 6/7 and 9/10 whenever breaker sits adjacent
        opt_d_disc = sorted(list(set([d_front_idx, max(2, d_front_idx - 1), 4, 6, 7])))
        opt_d_disc = [r for r in opt_d_disc if 1 <= r <= 7]
        
        opt_d_prem = sorted(list(set([s_front_idx, min(14, s_front_idx + 1), 9, 10, 12])))
        opt_d_prem = [r for r in opt_d_prem if 9 <= r <= 15]

        # Derive dynamic breaker-centered rungs
        d_front_idx = 5
        if brk_low_front is not None:
            d_front_idx = max(2, min(7, int(round((float(brk_low_front) - self.range_low) / self.s_step))))
        d_mt_idx = max(1, d_front_idx - 1)
        if brk_low_front is not None and brk_low_back is not None:
            mt_l = min(float(brk_low_front), float(brk_low_back)) + 0.5 * abs(float(brk_low_front) - float(brk_low_back))
            d_mt_idx = max(1, min(d_front_idx - 1, int(round((mt_l - self.range_low) / self.s_step))))

        s_front_idx = 11
        if brk_high_front is not None:
            s_front_idx = max(9, min(14, int(round((float(brk_high_front) - self.range_low) / self.s_step))))
        s_mt_idx = min(15, s_front_idx + 1)
        if brk_high_front is not None and brk_high_back is not None:
            mt_h = min(float(brk_high_front), float(brk_high_back)) + 0.5 * abs(float(brk_high_front) - float(brk_high_back))
            s_mt_idx = max(s_front_idx + 1, min(15, int(round((mt_h - self.range_low) / self.s_step))))

        opt_d_disc = sorted(list(set([d_front_idx, max(2, d_front_idx - 1), 4, 6, 7])))
        opt_d_disc = [r for r in opt_d_disc if 1 <= r <= 7]
        
        opt_d_prem = sorted(list(set([s_front_idx, min(14, s_front_idx + 1), 9, 10, 12])))
        opt_d_prem = [r for r in opt_d_prem if 9 <= r <= 15]

        configs = {
            "OPTION_M4_UNIFIED": {
                "name": "Unified Core (5-Rung M4-Clean)",
                "desc": "70% L3/L4 core, L1/L7 disarmed, non-increasing rotations + persisted MT_FAIL",
                "discount_rungs": [2, 3, 4, 5, 6],
                "premium_rungs": [10, 11, 12, 13, 14],
                "l7_policy": "Disarmed (L1/L7 off, MT_FAIL guarded)",
                "is_m4_unified": True
            },
            "OPTION_A": {
                "name": "6-Level Balanced",
                "desc": "Full density with rotational chop capping",
                "discount_rungs": [2, 3, 4, 5, 6, 7],
                "premium_rungs": [9, 10, 11, 12, 13, 14],
                "l7_policy": "Armed (Cap: 4 rot)"
            },
            "OPTION_B": {
                "name": "Conservative Backbone (3-Rung)",
                "desc": "Pure 1/8 steps, zero midline chop risk",
                "discount_rungs": [2, 4, 6],
                "premium_rungs": [10, 12, 14],
                "l7_policy": "Dropped (Zero midline exposure)"
            },
            "OPTION_C": {
                "name": "Structural Core (4-Rung)",
                "desc": "Quartile anchor L4/L12 locked, outer wick dropped",
                "discount_rungs": [3, 4, 6, 7],
                "premium_rungs": [9, 10, 12, 13],
                "l7_policy": "Armed (Cap: 4 rot)"
            },
            "OPTION_D": {
                "name": "Breaker Snapped (Ratio-Driven Allocation)",
                "desc": "Structure-anchored with heavy midline velocity ratio",
                "discount_rungs": opt_d_disc,
                "premium_rungs": opt_d_prem,
                "l7_policy": "Velocity Sized (Cap: 4 rot)",
                "is_ratio_weighted": True
            },
            "OPTION_E": {
                "name": "Lean Mitigation Core (2-Rung)",
                "desc": "Tight 2-rung defense at Breaker Front and MT",
                "discount_rungs": sorted(list(set([d_front_idx, d_mt_idx]))),
                "premium_rungs": sorted(list(set([s_front_idx, s_mt_idx]))),
                "l7_policy": "Bypassed"
            }
        }

        full_grid = self.generate_grid(
            active_discount_rungs=[2, 3, 4, 5, 6, 7],
            active_premium_rungs=[9, 10, 11, 12, 13, 14],
            brk_low_front=brk_low_front,
            brk_low_back=brk_low_back,
            brk_low_poc=brk_low_poc,
            brk_high_front=brk_high_front,
            brk_high_back=brk_high_back,
            brk_high_poc=brk_high_poc
        )

        options = {}
        for opt_key, cfg in configs.items():
            d_rungs = cfg["discount_rungs"]
            p_rungs = cfg["premium_rungs"]
            N = len(d_rungs)
            r_target = self.r_side_budget / N

            if cfg.get("is_m4_unified", False):
                m4_grid = self.generate_grid(
                    active_discount_rungs=d_rungs,
                    active_premium_rungs=p_rungs,
                    brk_low_front=brk_low_front,
                    brk_low_back=brk_low_back,
                    brk_low_poc=brk_low_poc,
                    brk_high_front=brk_high_front,
                    brk_high_back=brk_high_back,
                    brk_high_poc=brk_high_poc,
                    profile_key="OPTION_M4_UNIFIED"
                )
                k_weights_disc = [m4_grid[r]["k_i"] for r in d_rungs]
                ladder_qty = [m4_grid[r]["contracts"] for r in d_rungs]
                total_catastrophic_risk = sum(q * k for q, k in zip(ladder_qty, k_weights_disc))
            else:
                k_weights_disc = []
                for r in d_rungs:
                    rung_item = full_grid[r]
                    dist_pts = abs(rung_item["price"] - self.sl_low)
                    k_i = (dist_pts * self.multiplier) + self.fee_per_rt
                    k_weights_disc.append(k_i)

                if cfg.get("is_ratio_weighted", False):
                    weights = []
                    for r in d_rungs:
                        rg_role = full_grid[r]["role"]
                        if r in [6, 7, 9, 10]:
                            weights.append(1.8)
                        elif "FRONT" in rg_role or "MT" in rg_role:
                            weights.append(1.6)
                        elif "QUARTILE" in rg_role:
                            weights.append(1.2)
                        else:
                            weights.append(1.0)
                    sum_w = sum(weights)
                    budget_shares = [(w / sum_w) * self.r_side_budget for w in weights]
                    is_f = (self.instrument in IC_FX_SPECS or self.instrument in HL_PERP_SPECS)
                    ladder_qty = [max(0.01, round(b_share / k, 2)) if is_f else max(1, round(b_share / k)) for b_share, k in zip(budget_shares, k_weights_disc)]
                else:
                    is_f = (self.instrument in IC_FX_SPECS or self.instrument in HL_PERP_SPECS)
                    ladder_qty = [max(0.01, round(r_target / k, 2)) if is_f else max(1, round(r_target / k)) for k in k_weights_disc]

                total_catastrophic_risk = sum(q * k for q, k in zip(ladder_qty, k_weights_disc))
                sq = 0.01 if (self.instrument in IC_FX_SPECS or self.instrument in HL_PERP_SPECS) else 1
                while total_catastrophic_risk > self.r_side_budget and any(q > sq for q in ladder_qty):
                    candidates = [i for i, q in enumerate(ladder_qty) if q > sq]
                    idx_to_trim = min(candidates, key=lambda i: (1.0 / k_weights_disc[i]))
                    ladder_qty[idx_to_trim] = round(ladder_qty[idx_to_trim] - sq, 2)
                    total_catastrophic_risk = sum(q * k for q, k in zip(ladder_qty, k_weights_disc))

            level_rules_long = []
            for r, q in zip(d_rungs, ladder_qty):
                rg = full_grid[r]
                snap_info = f" [Snap: {rg['snap_delta']:+.2f} | {rg['snap_reason']}]" if abs(rg["snap_delta"]) > 0 else f" [{rg['snap_reason']}]"
                level_rules_long.append(
                    f"L{r} ({rg['range_level']:.4f}) @ <b>{rg['price']:.2f}</b>{snap_info} -> TP: <code>{rg['tp']:.2f}</code> | max {q} ct, cap {rg['cap']} rot"
                )

            level_rules_short = []
            for r, q in zip(p_rungs, ladder_qty):
                rg = full_grid[r]
                snap_info = f" [Snap: {rg['snap_delta']:+.2f} | {rg['snap_reason']}]" if abs(rg["snap_delta"]) > 0 else f" [{rg['snap_reason']}]"
                level_rules_short.append(
                    f"L{r} ({rg['range_level']:.4f}) @ <b>{rg['price']:.2f}</b>{snap_info} -> TP: <code>{rg['tp']:.2f}</code> | max {q} ct, cap {rg['cap']} rot"
                )

            # 1. Harvest Yield per full rotation net of round-trip fees
            harvest_pts = self.s_harvest
            gross_yield = sum(q * harvest_pts * self.multiplier for q in ladder_qty)
            total_fees = sum(q * self.fee_per_rt for q in ladder_qty)
            net_harvest_yield = max(0.0, round(gross_yield - total_fees, 2))

            # 2. Breaker Body Coverage percentage
            breaker_rungs_active = 0
            breaker_rungs_total = 0
            for r in d_rungs:
                rg_role = full_grid[r]["role"]
                if "BREAKER" in rg_role or "FRONT" in rg_role or "MT" in rg_role:
                    breaker_rungs_active += 1
            for idx in range(1, 8):
                if "BREAKER" in full_grid[idx]["role"] or "FRONT" in full_grid[idx]["role"] or "MT" in full_grid[idx]["role"]:
                    breaker_rungs_total += 1
            
            coverage_pct = round((breaker_rungs_active / breaker_rungs_total) * 100) if breaker_rungs_total > 0 else 0
            coverage_label = f"{coverage_pct}%" if breaker_rungs_total > 0 else "N/A"

            # 3. Budget clearance status
            budget_delta = round(self.r_side_budget - total_catastrophic_risk, 2)
            fits_budget = total_catastrophic_risk <= self.r_side_budget

            options[opt_key] = {
                "name": cfg["name"],
                "harvest_yield_per_rot": net_harvest_yield,
                "breaker_coverage": coverage_label,
                "fits_budget": fits_budget,
                "budget_delta": budget_delta,
                "desc": cfg["desc"],
                "discount_rungs": d_rungs,
                "premium_rungs": p_rungs,
                "rung_labels_long": [f"L{r} ({self.get_range_level(r):.4f} @ {full_grid[r]['price']:.2f})" for r in d_rungs],
                "rung_labels_short": [f"L{r} ({self.get_range_level(r):.4f} @ {full_grid[r]['price']:.2f})" for r in p_rungs],
                "level_rules_long": level_rules_long,
                "level_rules_short": level_rules_short,
                "l7_policy": cfg["l7_policy"],
                "n_active": N,
                "ladder_qty": ladder_qty,
                "total_contracts": sum(ladder_qty),
                "total_catastrophic_risk": round(total_catastrophic_risk, 2),
                "is_best_fit": (opt_key == composite_fit)
            }

        # Option F: Directional Trend Breaker Profile
        try:
            brk_f = brk_low_front or brk_high_front
            brk_b = brk_low_back or brk_high_back
            brk_p = brk_low_poc or brk_high_poc
            trend_dir = "BULLISH" if (brk_low_front or 0) > 0 else ("BEARISH" if (brk_high_front or 0) > 0 else "BULLISH")
            opt_f = self.generate_trend_breaker_profile(
                direction=trend_dir,
                brk_front=brk_f,
                brk_back=brk_b,
                brk_poc=brk_p
            )
            opt_f["desc"] = "Structural Directional Breaker (Mitigation -> 0.50, Absorption -> 0.75, Front -> 1.00)"
            options["OPTION_F_TREND_BREAKER"] = opt_f
        except Exception as _e:
            pass
        # Option G & Option H: Midpoint-to-Midpoint (MT) Breaker Profiles
        try:
            _f_low  = float(brk_low_front)  if brk_low_front  is not None else (self.range_low + 0.3125 * self.delta_p)
            _b_low  = float(brk_low_back)   if brk_low_back   is not None else (self.range_low + 0.1250 * self.delta_p)
            _f_high = float(brk_high_front) if brk_high_front is not None else (self.range_high - 0.3125 * self.delta_p)
            _b_high = float(brk_high_back)  if brk_high_back  is not None else (self.range_high - 0.1250 * self.delta_p)

            _d_front = max(1, min(7, int(round((_f_low - self.range_low) / self.s_step))))
            _d_back  = max(1, min(_d_front, int(round((_b_low - self.range_low) / self.s_step))))
            _d_mt    = max(1, min(_d_front, int(round((_d_front + _d_back) / 2.0))))

            _s_front = max(9, min(15, int(round((_f_high - self.range_low) / self.s_step))))
            _s_back  = max(_s_front, min(15, int(round((_b_high - self.range_low) / self.s_step))))
            _s_mt    = max(_s_front, min(15, int(round((_s_front + _s_back) / 2.0))))
            options["OPTION_H_MT_SPAN"] = {
                "name": "MT-to-MT Full Span (All Inner Rungs)",
                "desc": "Every contiguous rung from Demand MT through L7/L9 to Supply MT (L8 excluded)",
                "discount_rungs": list(range(_d_mt, 8)),
                "premium_rungs": list(range(9, _s_mt + 1)),
            }
            options["OPTION_I_QUARTILE_BOX"] = {
                "name": "Quartile Box (0.25–0.75)",
                "desc": "All & only rungs between 0.25 (L4) and 0.75 (L12) inclusive",
                "discount_rungs": [4, 5, 6, 7],
                "premium_rungs": [9, 10, 11, 12],
                "l7_policy": "Included (Inner quartile box)",
            }
        except Exception as _mt_err:
            print(f"[WARN] MT profile generation skipped: {_mt_err}")

        return {
            "instrument": self.instrument,
            "tick_size": self.tick_size,
            "range_low": self.range_low,
            "range_high": self.range_high,
            "delta_p": round(self.delta_p, 2),
            "s_step": round_to_tick(self.s_step, self.tick_size),
            "s_harvest": self.s_harvest,
            "sl_low": self.sl_low,
            "sl_high": self.sl_high,
            "r_side_budget": self.r_side_budget,
            "fee_per_rt": self.fee_per_rt,
            "diagnosis": {
                "demand_breaker": d_diag,
                "supply_breaker": s_diag,
                "regime": composite_regime,
                "best_fit": composite_fit
            },
            "options": options
        }
