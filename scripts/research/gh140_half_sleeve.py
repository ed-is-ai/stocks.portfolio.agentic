"""Compare half and full idle-cash SPY targets with the pinned GH140 run."""

import argparse
import json
from collections import defaultdict
from unittest.mock import patch

import gh140_sleeve_replay as replay
import robustness_compare as compare
from app.services.backtest.backtest_engine import _Engine, SignalSide


def half_sweep(engine, day):
    price = engine._sleeve_open(day)
    if price is None:
        return
    unit = engine._sleeve_share_value(price, day)
    held = int(engine.sleeve_position.shares) if engine.sleeve_position else 0
    target = int((engine.cash / unit + held) / 2)
    delta = target - held
    if delta:
        engine._trade_sleeve(
            SignalSide.BUY if delta > 0 else SignalSide.SELL, abs(delta), price, day
        )


def run(arm):
    volume = defaultdict(float)
    trade = _Engine._trade_sleeve

    def record(engine, side, shares, price, day):
        value = trade(engine, side, shares, price, day)
        volume[day.isoformat()] += float(value)
        return value

    sweep = half_sweep if arm == "half" else _Engine._sweep_cash_into_sleeve
    with (
        patch.object(_Engine, "_sweep_cash_into_sleeve", sweep),
        patch.object(_Engine, "_trade_sleeve", record),
    ):
        result = replay.replay("sleeve")
    folder = replay.ROOT / "docs/research/gh140"
    if arm == "full":
        original = json.loads((folder / "sleeve.json").read_bytes())
        assert result["equity_curve"] == original["equity_curve"]
    traded = result["traded_base_by_day"]
    for day, value in volume.items():
        traded[day] = traded.get(day, 0) + value
    dates, gross, net = compare.curves(result)
    opening_cost = compare.COST * traded.get(dates[0], 0) / 10000
    opening_equity = float(result["equity_curve"][0]["total"]) / 10000
    net = [value * (opening_equity - opening_cost) for value in net]
    summary = {
        "target": arm,
        "net_cagr": (net[-1] ** (251.5 / (len(net) - 1))) - 1,
        "net_drawdown": compare.max_drawdown([1, *net]),
        "net_final_gbp": net[-1] * 10000,
        "gross_final_gbp": float(result["equity_curve"][-1]["total"]),
        "gross_drawdown": compare.max_drawdown(
            [1, *(v * opening_equity for v in gross)]
        ),
        "sleeve_turnover_gbp": sum(volume.values()),
        "elapsed_seconds": result["elapsed_seconds"],
    }
    (folder / f"{arm}-costed-summary.json").write_text(json.dumps(summary, indent=2))
    print(summary, flush=True)


def report():
    folder = replay.ROOT / "docs/research/gh140"
    baseline = compare.baseline()
    dates, _, net = compare.curves(baseline)
    assert baseline["traded_base_by_day"].get(dates[0], 0) == 0
    cash = {
        "net_cagr": compare.cagr(dates, net, "0", "9"),
        "net_drawdown": compare.max_drawdown(net),
        "net_final_gbp": 10000 * net[-1],
    }
    half, full = (
        json.loads((folder / f"{arm}-costed-summary.json").read_bytes())
        for arm in ("half", "full")
    )
    for arm, data in (("Cash", cash), ("Half SPY", half), ("Full SPY", full)):
        print(
            f"{arm:8}  £{data['net_final_gbp']:,.0f}  "
            f"{data['net_cagr']:.2%} CAGR  {data['net_drawdown']:.2%} drawdown"
        )
    for key in ("net_cagr", "net_final_gbp"):
        gain = full[key] - cash[key]
        if gain > 0:
            print(
                f"Fraction of full SPY gain retained ({key}): "
                f"{(half[key] - cash[key]) / gain:.1%}"
            )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("arm", choices=["half", "full", "report"])
    arm = parser.parse_args().arm
    if arm == "report":
        report()
    else:
        run(arm)
