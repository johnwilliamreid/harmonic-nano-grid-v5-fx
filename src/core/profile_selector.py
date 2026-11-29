import math
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Any
from src.core.grid_geometry import IC_FX_SPECS

FEES = {"MNQ": 1.86, "NNQ": 1.68, "MES": 1.88, "M2K": 1.88, "MYM": 1.88, "MGC": 5.88, "MCL": 3.02, "NQ": 5.14, "ES": 5.14, "RTY": 5.14, "YM": 5.14, "GC": 8.08, "CL": 8.08}
MULTS = {"MNQ": 2.0, "NNQ": 0.2, "MES": 5.0, "M2K": 5.0, "MYM": 0.5, "MGC": 10.0, "MCL": 100.0, "NQ": 20.0, "ES": 50.0, "RTY": 50.0, "YM": 5.0, "GC": 100.0, "CL": 1000.0}
PROFILES = ["OPTION_M4_UNIFIED", "OPTION_B", "OPTION_C", "SNAPPED", "LEAN_2_RUNG", "OPTION_F_TREND_BREAKER", "OPTION_H_MT_SPAN", "OPTION_I_QUARTILE_BOX"]
DRAG_SENS = {"OPTION_M4_UNIFIED": 0.45, "OPTION_C": 0.60, "OPTION_H_MT_SPAN": 0.60, "OPTION_I_QUARTILE_BOX": 0.35, "OPTION_B": 0.35, "SNAPPED": 0.35, "LEAN_2_RUNG": 0.15, "OPTION_F_TREND_BREAKER": 0.0}

M4_TARGET_WEIGHTS = {2: 0.10, 3: 0.30, 4: 0.40, 5: 0.10, 6: 0.10, 10: 0.10, 11: 0.10, 12: 0.40, 13: 0.30, 14: 0.10}

def resolve_v5_economics(inst, low, high):
    s = str(inst or "EURUSD").upper()
    if s in IC_FX_SPECS:
        spec = IC_FX_SPECS[s]
        return float(spec.get("multiplier", 100000.0)), float(spec.get("fee_per_rt", 7.0))
    return float(MULTS.get(s, 100000.0)), float(FEES.get(s, 7.0))

def compute_risk_fit_pct(grid_dict: Dict[int, Dict[str, Any]], r_side_budget: float, profile_key: str = "") -> float:
    """Profile-aware Risk Fit %: measures budget utilization & target-weight tracking accuracy without penalizing weighted profiles."""
    if not grid_dict or r_side_budget <= 0:
        return 0.0
    side_scores = []
    for side in ("LONG", "SHORT"):
        rungs = [r for r in grid_dict.values() if r.get("side") == side and r.get("cap", 0) > 0]
        if not rungs:
            continue
        actual_risks = [float(r.get("risk_dollar", 0.0)) for r in rungs]
        total_risk = sum(actual_risks)
        if total_risk <= 0:
            side_scores.append(0.0)
            continue
        if total_risk > r_side_budget * 1.005:
            util_score = max(0.0, 1.0 - (total_risk - r_side_budget) / r_side_budget)
        else:
            util_score = min(1.0, total_risk / r_side_budget)

        has_sched = any(bool(r.get("rot_risk_schedule")) for r in rungs)
        if has_sched or str(profile_key).upper() == "OPTION_M4_UNIFIED":
            raw_w = [float(r["rot_risk_schedule"][0]) if r.get("rot_risk_schedule") else M4_TARGET_WEIGHTS.get(r.get("index", 0), 0.0) for r in rungs]
        else:
            raw_w = [1.0 for _ in rungs]
        sum_w = sum(raw_w) or 1.0
        target_shares = [w / sum_w for w in raw_w]
        actual_shares = [rk / total_risk for rk in actual_risks]
        l1_err = sum(abs(a - t) for a, t in zip(actual_shares, target_shares))
        shape_score = max(0.0, 1.0 - 0.5 * l1_err)
        side_scores.append(round((0.65 * util_score + 0.35 * shape_score) * 100.0, 1))
    return round(sum(side_scores) / len(side_scores), 1) if side_scores else 0.0

@dataclass
class V5SelectionContext:
    range_low: float; range_high: float; multiplier: float; fee_per_rt: float
    max_fee_drag_pct: float = 0.30; s_bias: float = 0.0; macro_regime: str = "RANGE"
    d_front: Optional[float] = None; d_back: Optional[float] = None; s_front: Optional[float] = None; s_back: Optional[float] = None
    demand_mit: str = "FRESH"; supply_mit: str = "FRESH"; drawdown_type: str = "EOD"
    elapsed_seconds: float = 0.0; max_lifespan_seconds: float = 3840.0
    empirical_stats: Dict[str, Dict[str, float]] = field(default_factory=dict)

class V5ProfileSelector:
    W = {"geometry": 0.35, "symmetry": 0.25, "mitigation": 0.25, "lifecycle": 0.15}
    def __init__(self, tau=0.15, lmax=0.25, n0=20.0):
        self.tau, self.lmax, self.n0 = tau, lmax, n0

    def evaluate(self, ctx):
        span = max(1e-9, ctx.range_high - ctx.range_low)
        dp_25 = (8.0 * ctx.fee_per_rt) / max(1e-9, ctx.multiplier * 0.25)
        dp_30 = (8.0 * ctx.fee_per_rt) / max(1e-9, ctx.multiplier * ctx.max_fee_drag_pct)
        drag = (8.0 * ctx.fee_per_rt) / max(1e-9, span * ctx.multiplier)
        wd = abs(ctx.d_front - ctx.d_back) / span if (ctx.d_front is not None and ctx.d_back is not None) else 0.1875
        ws = abs(ctx.s_back - ctx.s_front) / span if (ctx.s_front is not None and ctx.s_back is not None) else 0.1875
        wl = round(max(wd, ws) * 16.0, 4)
        df = ctx.d_front if ctx.d_front is not None else (ctx.range_low + 0.3125 * span)
        sf = ctx.s_front if ctx.s_front is not None else (ctx.range_high - 0.3125 * span)
        rc = max(0.0, (sf - df) / span)
        sym = 0.5 * ((1.0 - abs(wd - ws) / max(wd, ws, 1e-6)) + max(0.0, 1.0 - abs(0.5 * (df + sf) - 0.5 * (ctx.range_low + ctx.range_high)) / (0.5 * span)))
        age = min(1.0, max(0.0, ctx.elapsed_seconds / max(1.0, ctx.max_lifespan_seconds)))
        taper_t = min(1.0, max(0.0, (drag - 0.25) / max(1e-9, ctx.max_fee_drag_pct - 0.25))) if drag > 0.25 else 0.0
        ranks, utils = {}, {}
        for p in PROFILES:
            ok, why = self._gate(p, ctx, span, drag, dp_30)
            if not ok:
                ranks[p] = {"feasible": False, "utility": 0.0, "probability": 0.0, "reasons": why}
                continue
            u = max(0.0, self.W["geometry"] * self._p2(p, wl, rc) + self.W["symmetry"] * self._p3(p, sym) + self.W["mitigation"] * self._p4(p, ctx.demand_mit, ctx.supply_mit) + self.W["lifecycle"] * self._p5(p, ctx.drawdown_type, age) + self._emp(p, ctx.empirical_stats))
            if abs(ctx.s_bias) > 0.35:
                u += 0.35 if p == "OPTION_F_TREND_BREAKER" else -0.10
            drag_mult = 1.0 - (taper_t * DRAG_SENS.get(p, 0.35))
            u *= drag_mult
            utils[p] = u
            ranks[p] = {"feasible": True, "utility": round(u, 4), "reasons": self._tags(p, ctx, wl, rc, sym, age, drag, drag_mult)}
        if utils:
            mu = max(utils.values())
            ex = {p: math.exp((u - mu) / self.tau) for p, u in utils.items()}
            den = sum(ex.values())
            for p, v in ex.items():
                ranks[p]["probability"] = round(v / den, 4)
            best = max(utils.items(), key=lambda kv: kv[1])[0]
        else:
            best = "NONE_BLOCKED"
        return {
            "best_fit": best,
            "diagnostics": {
                "fee_drag_pct": round(drag * 100.0, 1),
                "dp_min_fee_floor": round(dp_25, 2),
                "dp_hard_floor": round(dp_30, 2),
                "symmetry_score": round(sym, 3)
            },
            "rankings": ranks
        }

    def _gate(self, p, ctx, span, drag, dp_30):
        if ctx.demand_mit == "BREACHED" and ctx.supply_mit == "BREACHED":
            return False, ["Both MTs BREACHED"]
        if (ctx.demand_mit == "BREACHED" or ctx.supply_mit == "BREACHED") and p != "OPTION_F_TREND_BREAKER":
            return False, ["One MT breached"]
        if drag > ctx.max_fee_drag_pct and p not in ("LEAN_2_RUNG", "OPTION_F_TREND_BREAKER"):
            return False, [f"Drag {drag*100:.1f}% > 30% floor ({dp_30:.2f} pts)"]
        if ctx.drawdown_type.upper() == "INTRADAY" and p in ("OPTION_H_MT_SPAN",):
            return False, ["Intraday DD heat limit"]
        return True, []

    def _p2(self, p, wl, rc):
        if wl > 5.5 or rc < 0.25:
            d = {"OPTION_B": 1.0, "LEAN_2_RUNG": 0.85, "OPTION_M4_UNIFIED": 0.55, "SNAPPED": 0.45, "OPTION_I_QUARTILE_BOX": 0.35, "OPTION_C": 0.3, "OPTION_H_MT_SPAN": 0.25, "OPTION_F_TREND_BREAKER": 0.5}
        elif wl < 3.0:
            d = {"OPTION_I_QUARTILE_BOX": 0.96, "OPTION_C": 0.90, "SNAPPED": 0.85, "OPTION_M4_UNIFIED": 0.72, "LEAN_2_RUNG": 0.75, "OPTION_B": 0.6, "OPTION_H_MT_SPAN": 0.65, "OPTION_F_TREND_BREAKER": 0.6}
        else:
            d = {"OPTION_M4_UNIFIED": 0.96, "SNAPPED": 0.88, "OPTION_I_QUARTILE_BOX": 0.82, "OPTION_H_MT_SPAN": 0.78, "OPTION_B": 0.75, "OPTION_C": 0.72, "LEAN_2_RUNG": 0.68, "OPTION_F_TREND_BREAKER": 0.7}
        return d.get(p, 0.5)

    def _p3(self, p, sym):
        if p == "OPTION_M4_UNIFIED":
            return 0.95 if sym >= 0.70 else (0.75 * sym)
        return sym if p in ("OPTION_B", "OPTION_C", "OPTION_I_QUARTILE_BOX") else (1.0 - 0.35 * sym if p in ("SNAPPED", "OPTION_H_MT_SPAN", "LEAN_2_RUNG") else 0.6)

    def _p4(self, p, dm, sm):
        st = {dm, sm}
        if st == {"FRESH"}:
            return {"OPTION_M4_UNIFIED": 0.96, "SNAPPED": 0.92, "OPTION_I_QUARTILE_BOX": 0.85, "OPTION_H_MT_SPAN": 0.88, "OPTION_B": 0.85, "OPTION_C": 0.85, "LEAN_2_RUNG": 0.72, "OPTION_F_TREND_BREAKER": 0.85}[p]
        if "MT_MITIGATED" in st:
            return {"LEAN_2_RUNG": 0.92, "OPTION_B": 0.75, "OPTION_M4_UNIFIED": 0.72, "OPTION_F_TREND_BREAKER": 0.65, "OPTION_C": 0.55, "SNAPPED": 0.5, "OPTION_I_QUARTILE_BOX": 0.50, "OPTION_H_MT_SPAN": 0.3}[p]
        return {"OPTION_M4_UNIFIED": 0.94, "SNAPPED": 0.86, "LEAN_2_RUNG": 0.80, "OPTION_B": 0.80, "OPTION_C": 0.75, "OPTION_H_MT_SPAN": 0.70, "OPTION_I_QUARTILE_BOX": 0.70, "OPTION_F_TREND_BREAKER": 0.75}[p]

    def _p5(self, p, dd, age):
        if dd.upper() == "INTRADAY":
            b = {"LEAN_2_RUNG": 0.96, "OPTION_B": 0.88, "OPTION_F_TREND_BREAKER": 0.85, "OPTION_I_QUARTILE_BOX": 0.75, "OPTION_M4_UNIFIED": 0.72, "OPTION_C": 0.65, "SNAPPED": 0.6, "OPTION_H_MT_SPAN": 0.0}[p]
        else:
            b = {"OPTION_M4_UNIFIED": 0.95, "SNAPPED": 0.88, "OPTION_I_QUARTILE_BOX": 0.85, "OPTION_B": 0.85, "OPTION_C": 0.85, "OPTION_H_MT_SPAN": 0.82, "LEAN_2_RUNG": 0.75, "OPTION_F_TREND_BREAKER": 0.80}[p]
        return min(1.0, b * max(0.35, 1.0 - (age - 0.65) * 1.5)) if (age > 0.65 and p in ("OPTION_M4_UNIFIED", "SNAPPED", "OPTION_H_MT_SPAN")) else b

    def _emp(self, p, stats):
        r = stats.get(p)
        if not r or r.get("n", 0) <= 0:
            return 0.0
        n = float(r["n"])
        sh = max(-1.0, min(1.0, float(r.get("mean_alpha", 0.0)) / (float(r.get("std_pnl", 100.0)) + 1e-6)))
        return (self.lmax * (n / (n + self.n0))) * sh * (1.0 - float(r.get("blowout_rate", 0.0)))

    def _tags(self, p, ctx, wl, rc, sym, age, drag, drag_mult):
        t = []
        if drag > 0.25 and drag_mult < 0.999:
            t.append(f"Drag {drag*100:.1f}% ({drag_mult:.2f}x taper)")
        if (wl > 5.5 or rc < 0.25) and p in ("OPTION_B", "LEAN_2_RUNG"):
            t.append(f"+Wide breakers ({wl:.1f}L): skips chop")
        elif wl < 3.0 and p in ("OPTION_C", "OPTION_I_QUARTILE_BOX"):
            t.append(f"+Tight shelf ({wl:.1f}L): core density")
        elif 3.0 <= wl <= 5.5 and p in ("OPTION_M4_UNIFIED", "SNAPPED", "OPTION_I_QUARTILE_BOX"):
            t.append(f"+Balanced width ({wl:.1f}L)")
        if sym >= 0.70 and p in ("OPTION_M4_UNIFIED", "OPTION_B", "OPTION_C", "OPTION_I_QUARTILE_BOX"):
            t.append(f"+High symmetry ({sym*100:.0f}%)")
        elif sym < 0.70 and p in ("SNAPPED", "LEAN_2_RUNG"):
            t.append(f"+Asymmetric ({sym*100:.0f}%) favors snap")
        return t or [f"Geom {wl:.1f}L • Sym {sym*100:.0f}%"]

def apply_selector(inst, low, high, df, db, sf, sb, data, tel, cards):
    m, fee = resolve_v5_economics(inst, low, high)
    s_bias = float((tel.get("bias") or {}).get("s_bias", 0.0))
    res = V5ProfileSelector().evaluate(V5SelectionContext(
        range_low=low, range_high=high, multiplier=m, fee_per_rt=fee,
        s_bias=s_bias, macro_regime="RANGE", d_front=df, d_back=db, s_front=sf, s_back=sb,
        demand_mit=str(data.get("demand_mit", "FRESH")).upper(),
        supply_mit=str(data.get("supply_mit", "FRESH")).upper(),
        drawdown_type=str(data.get("drawdown_type", "EOD")).upper()
    ))
    ranks = res.get("rankings", {})
    m4_card = next((c for c in cards if (c.get("key") or c.get("id")) == "OPTION_M4_UNIFIED"), None)
    if m4_card and "OPTION_M4_UNIFIED" in ranks and ranks["OPTION_M4_UNIFIED"].get("feasible"):
        r_fit = float(m4_card.get("risk_fit_pct", 100.0))
        if r_fit < 75.0:
            damp = max(0.35, r_fit / 100.0)
            ranks["OPTION_M4_UNIFIED"]["utility"] = round(ranks["OPTION_M4_UNIFIED"]["utility"] * damp, 4)
            ranks["OPTION_M4_UNIFIED"]["reasons"].append(f"Risk Fit {r_fit:.0f}% < 75% (dampened)")
            feasible_utils = {k: v["utility"] for k, v in ranks.items() if v.get("feasible")}
            if feasible_utils:
                mu = max(feasible_utils.values())
                ex = {k: math.exp((u - mu) / 0.15) for k, u in feasible_utils.items()}
                den = sum(ex.values())
                for k, v in ex.items():
                    ranks[k]["probability"] = round(v / den, 4)
                res["best_fit"] = max(feasible_utils.items(), key=lambda kv: kv[1])[0]

    tel["staged_proposal"]["selector_eval"] = res
    for c in cards:
        c["recommended"] = False
        c["is_best_fit"] = False
        rk = ranks.get((c.get("key") or c.get("id")), {})
        if rk:
            c["fit_probability"] = round(float(rk.get("probability", 0)) * 100.0, 1)
            c["fit_reasons"] = rk.get("reasons", [])
            if (c.get("key") or c.get("id")) == res.get("best_fit"):
                c["recommended"] = True
                c["is_best_fit"] = True
