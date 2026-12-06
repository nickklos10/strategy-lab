# Strategy Lab

Strategy Lab is a Python toolkit for testing trading strategies on stock and crypto data. It searches strategy settings, tests promising candidates on fresh data, and tracks confirmed candidates in paper trading. Every result can be traced to the prices, strategy settings, fees, and slippage used in the run.

Run the pipeline from the CLI, schedule a nightly research brief, or connect Codex, Claude Code, or Grok through the Model Context Protocol (MCP). The Python engine does the calculations and applies the same rules regardless of who submits a strategy.

## Quick start

From a checkout, use Python 3.11 or later to run the bundled example. It uses synthetic prices and needs no credentials.

~~~sh
python -m venv .venv
source .venv/bin/activate
python -m pip install .
mkdir -p runs

strategy-lab walk-forward examples/synthetic_research_bars.csv \
  --spec examples/strategy_search.json \
  --fee-bps 10 --slippage-bps 5 > runs/discovery.json
~~~

Open `runs/discovery.json` to see 28 trials across four test windows. The report records every setting tested, any rejection reasons, the strategy selected for each window, and out-of-sample fills and equity. The [strategy specification](examples/strategy_search.json) shows how to declare a hypothesis, lookback grid, and validation windows.

## How a strategy advances

1. **Backtest with trading costs.** The daily-bar engine supports momentum, breakout, and mean reversion on one instrument at a time. Signals use completed closes, with simulated trades at the next eligible open. Fees and slippage apply to the strategy and its buy-and-hold benchmark. Positions are long or in cash.
2. **Search settings with walk-forward validation.** Each fold ranks candidates on earlier periods. A setting needs positive median excess return and at least one simulated fill. A strict majority of the setting and its nearest grid neighbors must clear both requirements. The selected settings stay fixed during the later test window. A fold stays in cash when nothing qualifies.
3. **Confirm on fresh data.** Freeze the shortlist, dates, costs, and minimum edge before the confirmation window opens. The test resamples the same time blocks across all candidates to preserve patterns within those blocks and relationships between strategies. Romano–Wolf step-down adjustment accounts for testing several strategies. A candidate must pass the specified block-length checks and minimum fill count. [Romano and Wolf on multiple testing](https://econ-papers.upf.edu/papers/712.pdf)
4. **Observe paper execution.** Confirmed candidates can run in a persistent SQLite shadow portfolio or be reconciled against imported fills from an external paper account. Review requires at least 14 calendar days of observed coverage, enough completed orders on both sides, and a clear order ledger. External campaigns also require a current balance reconciliation. The final state is `ready_for_review`.

## Use real market data

**Coinbase spot.** Use the exact Coinbase Advanced product you intend to trade, such as `BTC-USD`. The importer downloads completed UTC daily candles through the public API. The end date is exclusive. Public market data needs no credentials. [Coinbase candles API](https://docs.cdp.coinbase.com/api-reference/advanced-trade-api/rest-api/public/get-public-product-candles)

~~~sh
strategy-lab ingest coinbase BTC-USD --start 2025-01-01 --end 2026-01-01
~~~

**Binance spot.** Download completed daily bars from the public archive or add `--source rest` for the market-data API. [Binance archive](https://github.com/binance/binance-public-data) · [Binance public API](https://developers.binance.com/docs/binance-spot-api-docs/faqs/market_data_only)

~~~sh
strategy-lab ingest binance BTCUSDT --start 2025-01-01 --end 2025-02-01
~~~

**Stocks.** Import your provider’s `open_time,close_time,open,close` CSV and a separate `open_time,close_time` session calendar. Supply the feed and whether prices are raw, split-adjusted, or total-return adjusted. The importer uses the supplied prices and calendar, including early closes. [Example stock CSV](examples/synthetic_bars.csv) · [Example session calendar](examples/synthetic_sessions.csv)

~~~sh
strategy-lab ingest stocks examples/synthetic_bars.csv \
  --sessions examples/synthetic_sessions.csv --symbol SYNTH --feed fixtures --adjustment raw
~~~

Ingestion excludes incomplete bars and checks the remaining bars for gaps or duplicates against the expected schedule. It saves the source files, normalized bars, and a SHA-256 manifest. A revision creates a distinct snapshot. Pass the printed manifest path to `walk-forward --snapshot` or `backtest --snapshot` to verify the input and attach its snapshot ID to the report.

## Confirm and paper trade

Install the statistics extra with `python -m pip install '.[statistics]'`. Run walk-forward discovery with a verified snapshot. Set `DISCOVERY_SNAPSHOT` to its manifest path and `TEST_START` and `TEST_END` to the future window’s first open and last close, including timezone offsets.

~~~sh
strategy-lab walk-forward --snapshot "$DISCOVERY_SNAPSHOT" \
  --spec examples/strategy_search.json --fee-bps 10 --slippage-bps 5 > runs/discovery.json

strategy-lab freeze-confirmation runs/discovery.json \
  --discovery-snapshot "$DISCOVERY_SNAPSHOT" \
  --start "$TEST_START" --end "$TEST_END" \
  --min-edge-bps 1 --block-lengths 6 12 24
~~~

After the window closes, set `PLAN` to the printed plan path and `HOLDOUT_SNAPSHOT` to a snapshot covering the complete window plus warmup bars. For stocks, use the same feed and price adjustment as discovery.

~~~sh
strategy-lab confirm --plan "$PLAN" --snapshot "$HOLDOUT_SNAPSHOT"
strategy-lab paper enroll --plan "$PLAN" --start "$FIRST_PAPER_OPEN"
strategy-lab paper advance --campaign "$CAMPAIGN" --snapshot "$PAPER_SNAPSHOT"
strategy-lab paper status --campaign "$CAMPAIGN" --details
~~~

Confirmation reports the net edge per session, adjusted p-values, uncertainty bounds, and fill counts. Reusing the plan and snapshot returns the recorded verdict. The error threshold applies to the frozen shortlist, so plan an error budget across repeated confirmation cohorts. Run [the calibration example](examples/evaluate_confirmation.py) to see how the test behaves on synthetic data with and without an injected edge.

Set `FIRST_PAPER_OPEN` to a future session open. Use the campaign path printed by enrollment. Shadow campaigns price simulated fills with the backtest model. External campaigns use `--mode external`, `paper import-events`, and `paper reconcile` to track partial fills, fees, and balances from your paper account. Both modes expose the recorded positions, costs, and review status.

## Review for manual trading on Coinbase

Keep discovery, fresh confirmation, and paper trading on the same Coinbase spot pair. Before freezing a plan, set the fee assumption for the order style and fee tier you expect to use, and allow for spread and slippage. A Binance result needs its own Coinbase validation before it can inform a Coinbase trade. [Coinbase Advanced fees](https://help.coinbase.com/en/coinbase/trading-and-funding/advanced-trade/advanced-trade-fees)

Agents can run discovery against an approved dataset through MCP. The operator controls confirmation and paper trading through the CLI and shares the resulting reports with the team for review. Once a paper campaign reaches `ready_for_review`, the operator checks the current signal, quote, fees, and intended size, then decides whether to enter the order manually in Coinbase Advanced. Daily shadow fills are simulated at the next bar open. Use paper results to check what happens when an operator can act at a different time.

## Run nightly research

~~~sh
strategy-lab nightly --config examples/nightly_config.json --date 2026-01-01 --store data/nightly
~~~

The [example profile](examples/nightly_config.json) downloads a year of BTCUSDT data and runs a fixed strategy grid. The runner writes a JSON manifest and Markdown brief covering selections, rejections, data failures, and any configured confirmation or paper campaigns. Retry the same UTC date to resume from the saved checkpoints.

For Coinbase, use `--config examples/coinbase_nightly_config.json`. Its capital and cost settings illustrate how to configure a research run. Set your own assumptions before relying on a report. [Coinbase profile](examples/coinbase_nightly_config.json)

The [GitHub Actions workflow](.github/workflows/nightly.yml) is configured for **4:17 a.m. Eastern**. It posts the brief to the run summary and stores the reports as an artifact. Manual runs take a UTC cutoff date for backfills or recovery. [GitHub Actions scheduling](https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows#schedule)

## Connect an agent

Install the MCP extra with `python -m pip install '.[mcp]'`. The adapter lets agents list approved discovery snapshots, submit strategy grids, start bounded runs, and read their trial reports. Set costs, search limits, and the latest approved bar in the catalog. Keep confirmation and paper snapshots in a separate store.

Create a `catalog.json` beside your discovery store’s `snapshots/` directory and replace `SNAPSHOT_ID` with the ID printed by ingestion.

~~~json
{
  "schema_version": 1,
  "datasets": [{"name": "BTCUSDT", "snapshot_id": "SNAPSHOT_ID", "approved_through": "2025-02-01T00:00:00Z"}],
  "execution": {"initial_cash": "10000", "costs": {"fee_bps": "10", "slippage_bps": "5"}},
  "limits": {"max_bars": 2000, "max_trials": 1000, "max_signal_operations": 20000000}
}
~~~

**Codex and Claude Code** can start the server over stdio. Register `strategy-lab mcp --catalog /absolute/path/to/catalog.json` as the local MCP command. Use the full path to `strategy-lab` if it is installed in a virtual environment. [Codex setup](https://developers.openai.com/codex/mcp) · [Claude Code setup](https://code.claude.com/docs/en/mcp)

**Grok and remote clients** connect over Streamable HTTP. Set a random `STRATEGY_LAB_MCP_TOKEN` of at least 32 characters, start the local server with the command below, and route the public HTTPS endpoint to its loopback listener through a TLS reverse proxy. Forward the public `Host` and bearer `Authorization` headers. [Grok remote MCP setup](https://docs.x.ai/docs/guides/tools/remote-mcp-tools)

~~~sh
strategy-lab mcp --catalog /absolute/path/to/catalog.json \
  --transport streamable-http --public-url https://research.example.com/mcp
~~~

## Tests

~~~sh
python -m pip install '.[statistics,mcp]'
python -m unittest discover -s tests -v
~~~
