"""Compare the clean GH139/GH140/robustness reruns with the published runs.

Reads ``docs/research/robustness/clean/*.json`` from ``gh140_clean.py`` and
writes ``comparison.csv`` and ``summary.json`` beside them. Every figure is
after 0.2% per stock or SPY trade.
"""

import csv
import json

import gh139_ranking_compare as ranking
import gh140_compare
import robustness_compare as robust
from gh140_clean import ARMS


def with_spy_costs(result: dict) -> dict:
    """Charge the sleeve's own SPY trades as well as the stock trades."""
    traded = dict(result["traded_base_by_day"])
    for day, value in result["sleeve_traded_base_by_day"].items():
        traded[day] = traded.get(day, 0.0) + value
    return {**result, "traded_base_by_day": traded}


def opening(result: dict) -> float:
    """First-day equity after costs, as a multiple of the £10,000 start."""
    first = result["equity_curve"][0]
    cost = robust.COST * result["traded_base_by_day"].get(first["date"], 0.0)
    return (float(first["total"]) - cost) / 10_000


def by_year(dates: list[str], curve: list[float]) -> dict[str, float]:
    """Return per calendar year, from an opening value of 1."""
    ends = {day[:4]: value for day, value in zip(dates, curve)}
    starts = [1.0, *ends.values()]
    return {year: end / start - 1 for (year, end), start in zip(ends.items(), starts)}


def published(arm: str) -> dict:
    """Return the figures the earlier study reported for ``arm``."""
    if arm in ("sleeve", "half"):
        name = {"sleeve": "full", "half": "half"}[arm]
        folder = robust.ROOT / "docs/research/gh140"
        found = json.loads((folder / f"{name}-costed-summary.json").read_text())
        return {
            "net": found["net_cagr"],
            "drawdown": found["net_drawdown"],
            "final": found["net_final_gbp"],
        }
    if arm == "momentum":
        with ranking.sqlite3.connect(
            f"file:{robust.ROOT / 'data/backtest.db'}?mode=ro", uri=True
        ) as db:
            dates, _, net, _ = ranking.load(db, ranking.RUNS["Weinstein (momentum)"])
        return {
            "net": robust.cagr(dates, net, "0", "9"),
            "net_to_2025": robust.cagr(dates, net, "0", "2025-12-31"),
            "drawdown": robust.max_drawdown(net),
            "final": 10_000 * net[-1],
        }
    if arm == "off":
        result = robust.baseline()
    else:
        result = json.loads((robust.FOLDER / f"{arm}.json").read_text())
    _, _, net = robust.curves(result)
    return {**robust.summarise(result), "final": 10_000 * net[-1]}


def main() -> None:
    """Write the before-and-after tables."""
    folder = robust.FOLDER / "clean"
    summary, rows = {}, []
    for arm in ARMS:
        result = with_spy_costs(json.loads((folder / f"{arm}.json").read_text()))
        dates, _, net = robust.curves(result)
        net = [value * opening(result) for value in net]
        now = {**robust.summarise(result), "final": 10_000 * net[-1]}
        now["net"] = net[-1] ** (251.5 / (len(net) - 1)) - 1
        now["drawdown"] = robust.max_drawdown([1.0, *net])
        now["years"] = by_year(dates, net)
        summary[arm] = now
        old = published(arm)
        row = [arm]
        for key in ("net", "net_to_2025", "drawdown", "final"):
            scale = 1 if key == "final" else 100
            before = old.get(key)
            row += [
                "" if before is None else round(before * scale, 2),
                round(now[key] * scale, 2),
            ]
        rows.append(row)
    spy = gh140_compare.spy_gbp()
    curve = [spy(day) / spy(dates[0]) / (1 + robust.COST) for day in dates]
    summary["SPY"] = {
        "net": curve[-1] ** (251.5 / (len(curve) - 1)) - 1,
        "net_to_2025": robust.cagr(dates, curve, "0", "2025-12-31"),
        "net_2016_2025": robust.cagr(dates, curve, "2015-12-31", "2025-12-31"),
        "drawdown": robust.max_drawdown([1.0, *curve]),
        "final": 10_000 * curve[-1],
        "years": by_year(dates, curve),
    }
    (folder / "summary.json").write_text(json.dumps(summary, indent=1))
    header = ["arm"]
    for name in ("cagr_pct", "cagr_to_2025_pct", "max_drawdown_pct", "final_gbp"):
        header += [f"published_{name}", f"clean_{name}"]
    with (folder / "comparison.csv").open("w", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(header)
        writer.writerows(rows)
    for row in [header, *rows]:
        print(*row, sep="\t")
    print("SPY", {k: round(v, 4) for k, v in summary["SPY"].items() if k != "years"})


if __name__ == "__main__":
    main()
