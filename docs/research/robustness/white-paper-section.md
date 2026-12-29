## How sensitive is the strategy to its settings?

The Yau-Weinstein stock portfolio returned 12.6% annualized from January 2000 through August 2026, with a 35.0% maximum drawdown. SPY, measured in pounds, returned 9.0% with a 51.4% maximum drawdown. This comparison leaves idle balances in cash. The analysis deducts estimated costs of 0.2% of each purchase and sale from the return on the fill date.

These figures replace an earlier version. Every variant was rerun after price histories found to belong to the wrong company, or to be out of date, were hidden for the affected dates and missing payouts were added. The last two columns show the earlier results.

| Change from the baseline | Annualized return | Maximum drawdown | Earlier return | Earlier drawdown |
|---|---:|---:|---:|---:|
| Baseline, 10 positions and daily decisions | 12.6% | 35.0% | 11.6% | 36.5% |
| Stop-loss at 8% / 12% | 12.4% / 12.6% | 36.1% / 35.0% | 11.1% / 11.7% | 32.1% / 35.5% |
| Breakout lookback of 40 / 60 sessions | 11.8% / 12.7% | 32.7% / 35.1% | 11.2% / 11.1% | 36.6% / 32.1% |
| Minimum volume of 1.25× / 1.75× average | 11.5% / 10.0% | 33.6% / 32.4% | 11.1% / 10.9% | 33.5% / 32.3% |
| Maximum of 15 / 20 positions | 9.7% / 9.3% | 30.7% / 28.7% | 9.7% / 9.2% | 30.3% / 28.5% |
| Check the 150-day moving-average exit weekly | 12.0% | 32.8% | 12.2% | 33.4% |
| Check both that exit and upgrades weekly | 10.3% | 40.9% | 9.8% | 40.8% |

The stop-loss made little difference: the 12% stop gave exactly the same result as the baseline. Changing the breakout lookback moved the return by less than one point. The volume threshold mattered more. The stricter setting returned 10.0%, and 7.2% over 2016–2025 against 9.9% for the baseline. The grid did not vary the market filter length.

Doubling the position cap reduced the worst decline by six percentage points and cost 3.3 points of annualized return. The weekly moving-average exit no longer leads the baseline: it trails by 0.6 points over the full period and 0.3 points through December 2025. Checking upgrades weekly as well took closed trades from 1,108 to 693 and deepened the worst decline. These in-sample results favour keeping the daily rules.

### Ranking and idle cash

| Portfolio | Annualized return | Maximum drawdown | Return, 2016–2025 | Earlier return |
|---|---:|---:|---:|---:|
| Baseline, idle balances in cash | 12.6% | 35.0% | 9.9% | 11.6% |
| Idle balances half in SPY | 13.2% | 35.5% | 11.5% | 12.8% |
| Idle balances fully in SPY | 14.5% | 37.2% | 13.8% | 13.3% |
| Weinstein, ranked by momentum | 9.7% | 34.6% | 5.3% | 9.3% |
| SPY in pounds | 9.0% | 51.4% | 15.8% | n/a |

Ranking by relative strength beat ranking by momentum in 16 of 26 full years, the same count as before the corrections.

### Limits

- Every version trailed SPY over 2016–2025. The full-period lead comes from the earlier years and from 2026.
- The first eight months of 2026 returned 77% for the baseline. Through December 2025 its annualized return was 10.4%, against 8.8% for SPY.
- Correcting a small number of price histories moved individual variants by between −0.9 and +1.6 points a year. Differences of that size between settings are not evidence that one is better.
- The price review is not complete, so further corrections could move these figures again.
- The settings were tested on the same history used to develop the rules. An independent evaluation of the frozen rules is still needed.

[Corrected results](clean/summary.json) · [Before and after](clean/comparison.csv) · [Earlier results](summary.json)
