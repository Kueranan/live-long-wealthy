"""Live Long Wealthy — model validation suite.

Checks model.py against real data and published benchmarks without changing it:
  1. Monte Carlo stability       — does the answer move with the random seed?
  2. Mortality vs Thai life table — Gompertz survival vs WHO Thailand 2019
  3. Return assumptions vs history — US 1871-2025 real returns (Shiller data)
  4. Safe-withdrawal benchmark   — Bengen (1994) / Trinity Study (Cooley et al., 1998)
  5. Persona backtest            — each persona's plan run through real history
  6. Sensitivity                 — how far each assumption moves the success number

Run:  python validation/validate.py      (writes validation/results.json)
"""
from __future__ import annotations

import json
import sys
from dataclasses import replace
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT.parent))
import model as M  # noqa: E402

DATA = ROOT / "data"


# ---------------------------------------------------------------- history
def load_history() -> pd.DataFrame:
    """Annual (Jan->Jan) nominal stock/bond returns and inflation, US 1871-2025."""
    d = pd.read_csv(DATA / "shiller_sp500_monthly.csv", parse_dates=["Date"])
    d = d[d.Date < "2026-02-01"].reset_index(drop=True)
    P, D = d.SP500.values, d.Dividend.values
    monthly = (P[1:] + D[:-1] / 12) / P[:-1]
    d = d.iloc[:-1].assign(m_ret=monthly)
    d["year"] = d.Date.dt.year
    d = d[d.year <= 2025]
    eq = d.groupby("year").m_ret.prod() - 1

    jan = pd.read_csv(DATA / "shiller_sp500_monthly.csv", parse_dates=["Date"])
    jan = jan[jan.Date.dt.month == 1].set_index(jan[jan.Date.dt.month == 1].Date.dt.year)
    cpi = jan["Consumer Price Index"]
    y = jan["Long Interest Rate"] / 100
    rows = []
    for yr in eq.index:
        y0, y1 = y[yr], y[yr + 1]
        # 10-year par bond bought at y0, valued one year later (9 years left) at y1
        price = sum(y0 / (1 + y1) ** k for k in range(1, 10)) + 1 / (1 + y1) ** 9
        rows.append((yr, eq[yr], y0 + price - 1, cpi[yr + 1] / cpi[yr] - 1))
    return pd.DataFrame(rows, columns=["year", "stock", "bond", "infl"]).set_index("year")


# ---------------------------------------------------------- shared engine
def run_plan(p: M.Profile, real: np.ndarray, death: np.ndarray | None = None):
    """Same cash-flow rules as model.simulate, but on any matrix of real returns.

    real: (paths, years) real portfolio returns from age p.age.
    Returns (success, ruin_age). With death=None, success integrates the model's
    Gompertz survival: a path that runs out at age r fails only if alive at r.
    """
    years = real.shape[1]
    ages = p.age + np.arange(years + 1)
    t = np.arange(years)
    working = ages[:-1] < p.retire_age
    contrib = M._invest_schedule(p, years) * (1 + M.REAL_WAGE_GROWTH) ** t
    if p.save_more_tomorrow:
        contrib = contrib + p.income * 12 * (1 + M.REAL_WAGE_GROWTH) ** t * np.minimum(0.10, 0.01 * t)
    health = np.where(ages[:-1] > 60, 1 + M.HEALTH_COST_GROWTH * (ages[:-1] - 60), 1.0)
    flow = np.where(working, contrib, -p.retire_spend * 12 * health)

    W = np.full(real.shape[0], float(p.assets))
    ruin = np.full(real.shape[0], np.nan)
    for k in range(years):
        W = np.where(W > 0, W * (1 + real[:, k]), W) + flow[k]
        newly = (W < 0) & np.isnan(ruin)
        ruin[newly] = ages[k] + 1
    if death is not None:
        ok = np.isnan(ruin) | (ruin > death)
        return float(ok.mean()), ruin
    alive_at_ruin = np.array([M.survival(p.age, r) if not np.isnan(r) else 0.0 for r in ruin])
    return float(1 - alive_at_ruin.mean()), ruin


def model_real(p: M.Profile, sc: M.Scenarios, weight=None) -> np.ndarray:
    """The model's own real-return paths (identical formula to model.simulate)."""
    years = M.MAX_AGE - p.age
    ages = p.age + np.arange(years)
    idx = ages - 20
    w = M.equity_share(ages, p.risk) if weight is None else np.full(years, weight)
    nominal = w * (sc.mu_eq[:, None] + M.EQ_VOL * sc.z_eq[:, idx]) + (1 - w) * (sc.mu_bd[:, None] + M.BD_VOL * sc.z_bd[:, idx])
    infl = M.INFL_MU + M.INFL_VOL * sc.z_in[:, idx]
    return (1 + nominal) / (1 + infl) - 1


def hist_real(h: pd.DataFrame, start: int, ages: np.ndarray, risk: float, weight=None) -> np.ndarray:
    w = M.equity_share(ages, risk) if weight is None else np.full(len(ages), weight)
    seg = h.loc[start:start + len(ages) - 1]
    nominal = w * seg.stock.values + (1 - w) * seg.bond.values
    return (1 + nominal) / (1 + seg.infl.values) - 1


# ------------------------------------------------------------------ tests
def t1_stability(sc):
    out = {}
    for name, p in M.PERSONAS.items():
        vals = [M.simulate(p, M.Scenarios(seed=s)).success for s in range(1, 31)]
        base = M.simulate(p, sc).success
        out[name] = dict(base=base, seed_min=min(vals), seed_max=max(vals), seed_sd=float(np.std(vals)),
                         binomial_se=float(np.sqrt(base * (1 - base) / M.N_PATHS)))
    return out


def t2_mortality():
    who = pd.read_csv(DATA / "who_thailand_2019_nqx.csv")

    def lx(col, from_age):
        s, out = 1.0, {}
        for _, r in who.iterrows():
            a, n, q = int(r.age_start), int(r.n), r[col]
            if a < from_age:
                continue
            out[a] = s
            if n < 99:
                s *= 1 - q
        return out

    ages = [25, 40, 60, 65, 70, 75, 80, 85]
    tab = {}
    for col in ("both", "male", "female"):
        l = lx(col, 20)
        tab[col] = {a: l[a] for a in ages}
    tab["model_gompertz"] = {a: M.survival(20, a) for a in ages}

    # Gompertz fit to WHO "both sexes" ages 40-85 (one-year hazard from 5-year nqx)
    x = who[(who.age_start >= 40) & (who.n == 5)]
    hz = -np.log(1 - x.both.values) / 5
    B, logA = np.polyfit(x.age_start.values + 2.5, np.log(hz), 1)
    A = float(np.exp(logA))

    def median_death(age, a, b):
        return float(np.log(np.exp(b * age) + b * np.log(2) / a) / b)

    thai = {}
    for name, p in M.PERSONAS.items():
        base = M.simulate(p, M.Scenarios()).success
        old = (M.GOMPERTZ_A, M.GOMPERTZ_B)
        M.GOMPERTZ_A, M.GOMPERTZ_B = A, float(B)
        thai[name] = dict(model=base, thai_mortality=M.simulate(p, M.Scenarios()).success)
        M.GOMPERTZ_A, M.GOMPERTZ_B = old
    return dict(survival_from_20=tab, success_with_thai_mortality=thai, fitted_A=A, fitted_B=float(B),
                median_death_from_23_model=median_death(23, M.GOMPERTZ_A, M.GOMPERTZ_B),
                median_death_from_23_thai_fit=median_death(23, A, B),
                median_death_from_60_model=median_death(60, M.GOMPERTZ_A, M.GOMPERTZ_B),
                median_death_from_60_thai_fit=median_death(60, A, B))


def t3_returns(h, sc):
    r_eq = (1 + h.stock) / (1 + h.infl) - 1
    r_bd = (1 + h.bond) / (1 + h.infl) - 1
    p = M.Profile()
    m60 = model_real(p, sc, weight=0.6)
    hist60 = (1 + 0.6 * h.stock + 0.4 * h.bond) / (1 + h.infl) - 1
    # 30-year annualised real return: where does each real window fall in the model's spread?
    model30 = np.prod(1 + m60[:, :30], axis=1) ** (1 / 30) - 1
    hist30 = [(np.prod(1 + hist60.loc[s:s + 29]) ** (1 / 30) - 1) for s in range(h.index[0], h.index[-1] - 28)]
    pct = [float((model30 < v).mean()) for v in hist30]
    lo, hi = np.percentile(model30, [10, 90])
    return dict(
        hist_stock_real_mean=float(r_eq.mean()), hist_stock_real_sd=float(r_eq.std()),
        hist_bond_real_mean=float(r_bd.mean()), hist_bond_real_sd=float(r_bd.std()),
        hist_infl_mean=float(h.infl.mean()),
        model_stock_real_mean=float(((1 + sc.mu_eq[:, None] + M.EQ_VOL * sc.z_eq) / (1 + M.INFL_MU + M.INFL_VOL * sc.z_in) - 1).mean()),
        model_6040_real_mean=float(m60.mean()), hist_6040_real_mean=float(hist60.mean()),
        model_6040_real_sd=float(m60.std()), hist_6040_real_sd=float(hist60.std()),
        model30_p10=float(lo), model30_p50=float(np.median(model30)), model30_p90=float(hi),
        hist30_min=float(min(hist30)), hist30_median=float(np.median(hist30)), hist30_max=float(max(hist30)),
        hist30_share_inside_p10_p90=float(np.mean([(lo <= v <= hi) for v in hist30])),
        hist30_percentiles=pct, n_windows=len(hist30), first_year=int(h.index[0]), last_year=int(h.index[-1]))


def withdrawal(real: np.ndarray, rate: float) -> float:
    W = np.ones(real.shape[0])
    for k in range(real.shape[1]):
        W = W * (1 + real[:, k]) - rate
        W = np.where(W < 0, -1e9, W)
    return float((W >= 0).mean())


def t4_bengen(h, sc):
    p = replace(M.Profile(), age=65)
    out = {}
    for w in (0.5, 0.75):
        mreal = model_real(p, sc, weight=w)[:, :30]
        starts = range(h.index[0], h.index[-1] - 28)
        hreal = np.array([hist_real(h, s, np.arange(30), 1, weight=w) for s in starts])
        hreal_1926 = np.array([hist_real(h, s, np.arange(30), 1, weight=w) for s in range(1926, 1996)])
        out[f"{int(w*100)}/{int(100-w*100)}"] = {
            f"{r:.1%}": dict(model=withdrawal(mreal, r), history_1871=withdrawal(hreal, r),
                             history_1926=withdrawal(hreal_1926, r))
            for r in (0.03, 0.035, 0.04, 0.045, 0.05)}
        # highest withdrawal rate that succeeds in >= 95% of paths / every historical window
        grid = np.arange(0.015, 0.06, 0.0005)
        out[f"{int(w*100)}/{int(100-w*100)}"]["swr95_model"] = float(max(r for r in grid if withdrawal(mreal, r) >= 0.95))
        out[f"{int(w*100)}/{int(100-w*100)}"]["swr_all_history_1871"] = float(max(r for r in grid if withdrawal(hreal, r) >= 1.0))
    return out


def t5_backtest(h, sc):
    out = {}
    for name, p in M.PERSONAS.items():
        years = M.MAX_AGE - p.age
        ages = p.age + np.arange(years)
        starts = list(range(h.index[0], h.index[-1] - years + 2))
        real = np.array([hist_real(h, s, ages, p.risk) for s in starts])
        hs, ruin = run_plan(p, real)
        mc = M.simulate(p, sc).success
        mc_same_rule, _ = run_plan(p, model_real(p, sc))  # model returns, same success rule
        out[name] = dict(model_success=mc, model_success_survival_weighted=mc_same_rule,
                         history_success=hs, windows=len(starts), first=starts[0], last=starts[-1],
                         history_never_ran_out=float(np.isnan(ruin).mean()),
                         history_median_ruin_age=float(np.nanmedian(ruin)) if (~np.isnan(ruin)).any() else None,
                         worst_start=int(starts[int(np.nanargmin(np.where(np.isnan(ruin), 999, ruin)))]))
    return out


def t6_sensitivity():
    base_consts = {k: getattr(M, k) for k in ("EQ_MU", "EQ_VOL", "INFL_MU", "REAL_WAGE_GROWTH",
                                             "HEALTH_COST_GROWTH", "GOMPERTZ_A")}
    shocks = [
        ("ผลตอบแทนหุ้นคาดหวัง ±1%", "EQ_MU", -0.01, +0.01),
        ("ความผันผวนหุ้น ±3%", "EQ_VOL", +0.03, -0.03),
        ("เงินเฟ้อ ±1%", "INFL_MU", +0.01, -0.01),
        ("รายได้จริงโต 1% / 3% ต่อปี", "REAL_WAGE_GROWTH", -0.01, +0.01),
        ("ค่ารักษาพยาบาลโต 3% / 0% ต่อปี", "HEALTH_COST_GROWTH", +0.015, -0.015),
        ("อายุยืนขึ้น / สั้นลง ~3 ปี", "GOMPERTZ_A", np.exp(-0.09 * 3), np.exp(0.09 * 3)),
    ]
    out = {}
    for name, p in M.PERSONAS.items():
        base = M.simulate(p, M.Scenarios()).success
        rows = []
        for label, key, down, up in shocks:
            res = []
            for d in (down, up):
                if key == "GOMPERTZ_A":  # multiplier: shifts the whole lifespan by ~3 years
                    val = base_consts[key] * d
                else:
                    val = base_consts[key] + d
                setattr(M, key, val)
                res.append(M.simulate(p, M.Scenarios()).success - base)
                setattr(M, key, base_consts[key])
            rows.append(dict(label=label, worse=min(res), better=max(res)))
        out[name] = dict(base=base, rows=rows)
    return out


def main():
    h = load_history()
    sc = M.Scenarios()
    # sanity: the re-implemented engine reproduces model.simulate exactly
    p = M.Profile()
    same, _ = run_plan(p, model_real(p, sc), death=M.death_age(p.age, sc.u_death))
    assert abs(same - M.simulate(p, sc).success) < 1e-12, "engine mismatch"

    res = dict(stability=t1_stability(sc), mortality=t2_mortality(), returns=t3_returns(h, sc),
               bengen=t4_bengen(h, sc), backtest=t5_backtest(h, sc), sensitivity=t6_sensitivity())
    (ROOT / "results.json").write_text(json.dumps(res, ensure_ascii=False, indent=1))
    return res


if __name__ == "__main__":
    r = main()
    print(json.dumps({k: v for k, v in r.items() if k != "returns"}, ensure_ascii=False, indent=1))
    print(json.dumps({k: v for k, v in r["returns"].items() if k != "hist30_percentiles"}, indent=1))
