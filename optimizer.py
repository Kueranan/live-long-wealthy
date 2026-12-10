"""Live Long Wealthy — Goals-based portfolio optimizer

Turns the financial plan into a portfolio: which equity/bond mix, year by year,
gives the best odds that the money lasts a lifetime, within the client's risk limits.

Method: chance-constrained, goals-based optimization
- Objective: maximize P(money lasts a lifetime)  (goals-based investing, Das, Markowitz, Scheid & Statman, 2010)
- Constraint 1 (suitability ceiling): equity share never above the client's ceiling
- Constraint 2 (red zone, sequence-of-returns risk): in the 5 years before and after retirement,
  P(a year with a real loss worse than -15%) must stay within the client's loss tolerance (safety-first, Roy 1952; Telser 1955)
- Decision variables: equity while young, equity in the red zone, equity late in retirement,
  and the age de-risking starts. Equity may rise again after the red zone
  (rising equity glide path, Pfau & Kitces, 2014).
- Search: exhaustive grid on the same 2,000 futures (common random numbers), then an
  out-of-sample check on 2,000 fresh futures so the result is not overfitted.
- Fund split: two-fund separation (Tobin, 1958) with mean-variance baskets (Markowitz, 1952):
  every client holds the same growth and defensive baskets; only the split changes.
All amounts are real (today's baht).
"""
from __future__ import annotations

from dataclasses import dataclass, replace

import numpy as np

import model as M

# risk level -> (equity ceiling, max P(real loss < -15% in a year) in the red zone)
SUITABILITY = {
    "cautious": (0.60, 0.02),
    "moderate": (0.80, 0.05),
    "high": (0.90, 0.10),
}
RISK_TO_LEVEL = {0.7: "cautious", 1.0: "moderate", 1.25: "high"}

# Trinity's Monthly Fund Selection (Fundfolio, Dec 2026) plus a Thai equity sleeve.
# Long-run assumptions per asset class (rounded; nominal, per year): return, volatility.
ASSETS = {
    "K-GLOBE": ("Global equity", 0.075, 0.16),
    "ES-EAE": ("Emerging-market equity", 0.085, 0.21),
    "Thai equity": ("Thai defensive stocks via a Trinity account", 0.070, 0.18),
    "KT-ST": ("Short-term Thai bonds", 0.025, 0.015),
    "K-GOLD-A(A)": ("Gold, FX-hedged", 0.045, 0.15),
}
# Sleeves found by mean-variance search (max Sharpe for growth, max return with vol <= 5% for defensive).
GROWTH_MIX = {"K-GLOBE": 0.60, "ES-EAE": 0.15, "Thai equity": 0.25}   # ~7.5% return, ~15% vol
DEFENSIVE_MIX = {"KT-ST": 0.70, "K-GOLD-A(A)": 0.30}                   # ~3.1% return, ~4.7% vol


def fund_mix(equity: float) -> dict[str, float]:
    """Split an equity share from the glide path across Trinity's recommended funds."""
    out = {k: equity * v for k, v in GROWTH_MIX.items()}
    out.update({k: (1 - equity) * v for k, v in DEFENSIVE_MIX.items()})
    return out
LOSS_LINE = -0.15
RED_ZONE = 5          # years either side of retirement
TARGET = 0.85


def loss_prob(w: float, sc: M.Scenarios) -> float:
    """P(one-year real return < -15%) for an equity share w, measured on the simulated futures."""
    nominal = w * (sc.mu_eq[:, None] + M.EQ_VOL * sc.z_eq) + (1 - w) * (sc.mu_bd[:, None] + M.BD_VOL * sc.z_bd)
    infl = M.INFL_MU + M.INFL_VOL * sc.z_in
    real = (1 + nominal) / (1 + infl) - 1
    return float((real < LOSS_LINE).mean())


def glide(p: M.Profile, young: float, red: float, late: float, start: int) -> np.ndarray:
    """Equity share for each simulated year: `young` until `start`, linear down to `red`
    at the red zone, held through it, then linear up to `late` over the next 10 years."""
    ages = p.age + np.arange(M.MAX_AGE - p.age)
    rz0, rz1 = p.retire_age - RED_ZONE, p.retire_age + RED_ZONE
    w = np.empty(len(ages))
    for i, a in enumerate(ages):
        if a < start:
            w[i] = young
        elif a < rz0:
            w[i] = young + (red - young) * (a - start) / max(1, rz0 - start)
        elif a <= rz1:
            w[i] = red
        else:
            w[i] = red + (late - red) * min(1.0, (a - rz1) / 10)
    return np.clip(w, 0.1, 0.9)


@dataclass
class Plan:
    level: str
    weights: np.ndarray
    young: float
    red: float
    late: float
    start: int
    success: float
    success_default: float
    success_oos: float
    success_default_oos: float
    saving_needed: float          # monthly saving for TARGET odds with the optimized mix
    saving_needed_default: float  # same with the default age-based glide path


def saving_for_target(p: M.Profile, sc: M.Scenarios, weights=None, target: float = TARGET) -> float:
    if M.simulate(replace(p, saving=0), sc, weights).success >= target:
        return 0.0
    lo, hi = 0.0, max(20_000.0, p.income)
    if M.simulate(replace(p, saving=hi), sc, weights).success < target:
        return float("nan")
    for _ in range(16):
        mid = (lo + hi) / 2
        if M.simulate(replace(p, saving=mid), sc, weights).success >= target:
            hi = mid
        else:
            lo = mid
    return hi



def optimize(p: M.Profile, level: str | None = None, sc: M.Scenarios | None = None,
             sc_check: M.Scenarios | None = None) -> Plan:
    level = level or RISK_TO_LEVEL.get(p.risk, "moderate")
    ceiling, tolerance = SUITABILITY[level]
    sc = sc or M.Scenarios()
    sc_check = sc_check or M.Scenarios(seed=M.SEED + 1)
    grid = np.round(np.arange(0.1, ceiling + 1e-9, 0.05), 2)
    red_ok = [w for w in grid if loss_prob(w, sc) <= tolerance] or [0.1]
    rz0 = p.retire_age - RED_ZONE
    starts = sorted({max(p.age, rz0 - k) for k in (5, 10, 15, 20)})
    best = None
    for young in grid:
        for red in red_ok:
            if red > young:
                continue
            for late in grid:
                for start in starts:
                    w = glide(p, young, red, late, start)
                    s = M.simulate(p, sc, w).success
                    # tie-break: prefer the less risky path (lower average equity)
                    key = (round(s, 3), -w.mean())
                    if best is None or key > best[0]:
                        best = (key, young, red, late, start, w, s)
    _, young, red, late, start, w, s = best
    default = M.simulate(p, sc).success
    return Plan(
        level=level, weights=w, young=float(young), red=float(red), late=float(late), start=int(start),
        success=s, success_default=default,
        success_oos=M.simulate(p, sc_check, w).success,
        success_default_oos=M.simulate(p, sc_check).success,
        saving_needed=saving_for_target(p, sc, w),
        saving_needed_default=saving_for_target(p, sc),
    )


if __name__ == "__main__":
    import time
    sc, sc2 = M.Scenarios(), M.Scenarios(seed=M.SEED + 1)
    for lvl, (cap, tol) in SUITABILITY.items():
        print(f"{lvl}: ceiling {cap:.0%}, red-zone equity allowed up to "
              f"{max(w for w in np.arange(0.1, cap + 1e-9, 0.05) if loss_prob(w, sc) <= tol):.0%}")
    for name, prof in M.PERSONAS.items():
        t = time.time()
        r = optimize(prof, sc=sc, sc_check=sc2)
        print(f"{name} [{r.level}] {time.time()-t:.1f}s")
        print(f"   equity {r.young:.0%} until {r.start} -> {r.red:.0%} in red zone -> {r.late:.0%} late")
        print(f"   odds: default glide {r.success_default:.1%} -> optimized {r.success:.1%}"
              f"   (out-of-sample {r.success_default_oos:.1%} -> {r.success_oos:.1%})")
        print(f"   saving for {TARGET:.0%} odds: {r.saving_needed_default:,.0f} -> {r.saving_needed:,.0f} baht/month")
        mix = fund_mix(r.young)
        print("   Trinity funds today: " + ", ".join(f"{k} {v:.0%}" for k, v in mix.items()))
