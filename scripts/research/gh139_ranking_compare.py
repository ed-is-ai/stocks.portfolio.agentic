"""Compare Yau-Weinstein (Mansfield RS ranking) with Weinstein (momentum ranking).

Both stored runs share every parameter, the c898 point-in-time scan profile,
684 securities, the SPY regime pin and company exits; only the entry ranking
differs. Costs of 0.2% per buy and sale are applied to each run's own fills.
"""

import json
import sqlite3
import statistics as st
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
RUNS = {
    "Yau-Weinstein (Mansfield RS)": "93f205c5-35ab-4007-afb8-b22ada16264b",
    "Weinstein (momentum)": "dc5d99ca-f06e-43a1-93cf-a1bb1d39b509",
}
COST = 0.002


def load(db, run_id):
    """Daily equity and a daily cost-drag series from the run's own fills."""
    eq = [
        (d, float(v))
        for d, v in db.execute(
            "SELECT date,total_equity_base FROM equity_curve WHERE run_id=? ORDER BY sequence",
            (run_id,),
        )
    ]
    traded = defaultdict(float)
    for kind, j in db.execute(
        "SELECT kind,event_json FROM trade_log WHERE run_id=? AND kind IN ('entry_fill','exit_fill')",
        (run_id,),
    ):
        e = json.loads(j)
        traded[e["fill_session"]] += float(
            e["cost_base"] if kind == "entry_fill" else e["proceeds_base"]
        )
    gross, net = [1.0], [1.0]
    for (d0, v0), (d1, v1) in zip(eq, eq[1:]):
        r = v1 / v0 - 1
        gross.append(gross[-1] * (1 + r))
        net.append(net[-1] * (1 + r - COST * traded.get(d1, 0) / v0))
    trades = [
        json.loads(j)
        for (j,) in db.execute(
            "SELECT event_json FROM trade_log WHERE run_id=? AND kind IN ('exit_fill','terminal_settlement')",
            (run_id,),
        )
    ]
    rets = [float(t["realized_pnl_base"]) / float(t["cost_basis_base"]) for t in trades]
    return [d for d, _ in eq], gross, net, rets


def stats(dates, curve, a="0000", b="9999"):
    idx = [i for i, d in enumerate(dates) if a <= d <= b]
    i, j = idx[0], idx[-1]
    years = (j - i) / 252
    peak, dd = curve[i], 0.0
    for v in curve[i : j + 1]:
        peak = max(peak, v)
        dd = min(dd, v / peak - 1)
    return (curve[j] / curve[i]) ** (1 / years) - 1, dd


def yearly(dates, curve):
    out, last = {}, {}
    for d, v in zip(dates, curve):
        last[d[:4]] = v
    prev = curve[0]
    for y in sorted(last):
        out[y] = last[y] / prev - 1
        prev = last[y]
    return out


def main():
    db = sqlite3.connect(f"file:{ROOT / 'data/backtest.db'}?mode=ro", uri=True)
    res = {name: load(db, rid) for name, rid in RUNS.items()}
    report = {}
    for name, (dates, gross, net, rets) in res.items():
        wins = [r for r in rets if r > 0]
        losses = [r for r in rets if r <= 0]
        report[name] = {
            "cagr_gross": stats(dates, gross)[0],
            "cagr_net": stats(dates, net)[0],
            "net_to_2025": stats(dates, net, b="2025-12-31")[0],
            "net_2000_2015": stats(dates, net, b="2015-12-31")[0],
            "net_2016_2025": stats(dates, net, "2015-12-31", "2025-12-31")[0],
            "max_drawdown": stats(dates, net)[1],
            "trades": len(rets),
            "win_rate": len(wins) / len(rets),
            "avg_win": st.mean(wins),
            "avg_loss": st.mean(losses),
            "payoff": st.mean(wins) / -st.mean(losses),
            "years": yearly(dates, net),
        }
    names = list(report)
    a, b = (report[n]["years"] for n in names)
    common = sorted(set(a) & set(b))
    report["years_yau_ahead"] = sum(a[y] > b[y] for y in common if y < "2026")
    report["full_years"] = sum(1 for y in common if y < "2026")
    out = ROOT / "docs/research/gh139"
    out.mkdir(parents=True, exist_ok=True)
    (out / "ranking-comparison.json").write_text(json.dumps(report, indent=1))
    for n in names:
        r = report[n]
        print(
            f"{n:30} gross {r['cagr_gross']:.2%} net {r['cagr_net']:.2%} to2025 {r['net_to_2025']:.2%} "
            f"00-15 {r['net_2000_2015']:.2%} 16-25 {r['net_2016_2025']:.2%} DD {r['max_drawdown']:.1%} "
            f"trades {r['trades']} win {r['win_rate']:.1%} avgW {r['avg_win']:.1%} avgL {r['avg_loss']:.1%} payoff {r['payoff']:.2f}"
        )
    print(
        f"Yau ahead in {report['years_yau_ahead']} of {report['full_years']} full years"
    )
    print("year  " + "  ".join(f"{y[2:]:>6}" for y in common))
    for n in names:
        print(
            f"{n[:5]:5} " + "  ".join(f"{report[n]['years'][y]:+6.1%}" for y in common)
        )


if __name__ == "__main__":
    main()
