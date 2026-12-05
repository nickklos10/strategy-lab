# Strategy Lab

Strategy Lab is a Python toolkit for researching trading strategies on stocks and crypto. The goal is to turn a strategy idea into a reproducible decision that accounts for trading costs, the number of ideas tested, and performance on fresh data.

The CLI is the primary interface. Claude Code, Codex, Grok, or a person can propose strategies and read results. A scheduled worker will run the same Python engine and apply the promotion rules. An MCP adapter is planned so different agents can use the shared workflow.

## Run the reference backtest

Requires Python 3.11 or later. The backtest has no runtime dependencies.

~~~sh
python -m venv .venv
source .venv/bin/activate
python -m pip install .
strategy-lab backtest examples/synthetic_bars.csv \
  --initial-cash 1210 --fee-bps 1000 --slippage-bps 1000
~~~

The first release runs a one-bar momentum rule and a buy-and-hold benchmark on a single instrument. The sample uses synthetic bars and deliberately exaggerated costs so you can verify the numbers by hand. Use your own fee and slippage assumptions on real data.

- Momentum enters when a close exceeds the previous close and exits when that condition ceases to hold.
- Both rules first make an investment decision at the second bar’s close. Each decision can fill at the next supplied bar’s open. The benchmark then stays invested.
- Slippage moves buys above the open and sells below it. Fees apply to the resulting notional. The buy sizes to available cash, including fees, and the simulator permits fractional units.
- The final equity marks any remaining position at the last close. The engine only fills a signal if a subsequent bar exists.

The expected momentum ledger buys 10 units at 110 and pays 110 in fees, then sells 10 units at 108 and pays 108 in fees. It turns 1,210 into 972. The benchmark ends at 1,300 marked to market.

### Input and output

Provide a UTF-8 CSV with the columns below. Use ISO 8601 timestamps with an explicit timezone offset and finite, positive prices. Each row is a completed bar. Provide one instrument per file in chronological order with no overlapping bars. The reference engine permits session gaps and uses the next supplied open, so the data adapter will eventually be responsible for detecting missing expected bars.

~~~csv
open_time,close_time,open,close
2025-01-06T14:30:00Z,2025-01-06T21:00:00Z,90,90
~~~

The CLI emits JSON with the input SHA-256, settings, fill ledgers, and close-by-close equity for both rules. Prices, cash, and returns are decimal strings. The report uses UTC timestamps and has no generated timestamp, so identical inputs and settings produce identical output.

The reference model covers long-or-cash positions, constant fees and slippage, and next-open fills. Data ingestion, exchange lot rules, corporate actions, statistical inference, and paper execution each have their own PR below. Use consistently denominated prices and cash.

## PR sequence

| PR | Scope | Evaluation required for review |
| --- | --- | --- |
| 1 | CLI, ledger, and benchmark | Hand-calculate a round trip, verify next-open fills, and reproduce the report byte for byte. |
| 2 | Binance spot and stock CSV data, normalized snapshots, and provenance | Replay fixtures with revised archives, mixed timestamp precision, incomplete bars, and missing expected bars. Verify provider behavior with a read-only smoke test. |
| 3 | Strategy specifications, search, and walk-forward evaluation | Detect a deliberately leaky strategy and verify parameter selection uses only the training window. Check that every attempted configuration is logged. |
| 4 | Statistical confirmation | Use known-null and injected-edge simulations to check false promotions, power, and block-length sensitivity. Use a joint block bootstrap and account for selection across the strategy family. |
| 5 | Nightly runner and morning brief | Replay a failed job from a checkpoint, reproduce run decisions, and confirm the brief reports data failures and zero-survivor nights. |
| 6 | Paper trading | Replay duplicate and partial fills, recover positions after restart, and verify feed differences and execution costs are visible. Require at least two weeks and sufficient trading activity before a strategy is eligible for review. |
| 7 | MCP adapter | Run the same requests through two client integrations and confirm that their results match the CLI and that confirmation data stays out of discovery tools. |

Each PR should include its evaluation command, the expected outcome, and the observed result. Keep unfinished research exploratory. Freeze the strategy, benchmark, costs, and evaluation policy before opening fresh confirmation data.

### Tests

~~~sh
python -m unittest discover -s tests -v
~~~

The suite includes CLI evaluation on the synthetic ledger, deterministic output, invalid input handling, and a prefix replay that checks earlier results are independent of later bars.

### Research references

- [White’s Reality Check for Data Snooping](https://www.ssc.wisc.edu/~bhansen/718/White2000.pdf)
- [Hansen’s Test for Superior Predictive Ability](https://cdr.lib.unc.edu/concern/articles/hd76s214m)
- [Romano and Wolf on step-down multiple testing](https://econ-papers.upf.edu/papers/712.pdf)
- [Probability of Backtest Overfitting](https://www.davidhbailey.com/dhbpapers/backtest-prob.pdf)
