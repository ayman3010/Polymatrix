# Testing a five-second market-making signal

I froze a LightGBM bidding rule before evaluating it on 1,116 five-minute Bitcoin markets. The offline model chose 4,977 bids. A paper bot running alongside it logged 6,242. I replayed both sets with the same queue simulator, calibrated separately on 1,126 live bids.

## Mean markout in US cents per simulated filled share

| Horizon | Offline rule | Paper bids replayed |
|---|---:|---:|
| 5 seconds | +1.23 | −1.19 |
| 60 seconds | +0.20 | −1.55 |
| Settlement | +0.15 | −2.49 |

Markout uses the later midpoint less the bid price plus the maker rebate. The final midpoint is a proxy for settlement. These are simulated results. The replay draws reuse the same bids, and the last day of data is incomplete.

## Why the strategy stayed in paper trading

I matched 29,270 decisions by token and second. On just 61% of the matched rows where the bot bid, the offline rule also bid. The bot measured book age 100 ms later and often lacked queue changes. Even with the offline inputs, a strategy holding to settlement could not count on the five-second markout.

I would train against settlement and verify that both implementations agree on identical snapshots before running a new forward test. The research code is in `server/backtesting/research/ml-maker-protect/`. The private order logs and source recordings are excluded.
