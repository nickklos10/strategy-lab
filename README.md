# Strategy Lab

Strategy Lab is a Python toolkit for researching trading strategies on stocks and crypto. The goal is to turn a strategy idea into a reproducible decision that accounts for trading costs, the number of ideas tested, and performance on fresh data.

The CLI and nightly runner use the same Python engine for discovery, confirmation, and paper trading. Claude Code, Codex, and Grok can submit declarative strategies and read discovery results through the MCP adapter. The operator configures the datasets, costs, and research limits.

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

Provide a UTF-8 CSV with the columns below. Use ISO 8601 timestamps with an explicit timezone offset and finite, positive prices. Provide one instrument per file in chronological order with no overlapping bars. A plain CSV uses the next supplied open. Use a data snapshot to validate coverage against an expected schedule before backtesting.

~~~csv
open_time,close_time,open,close
2025-01-06T14:30:00Z,2025-01-06T21:00:00Z,90,90
~~~

The CLI emits JSON with the input SHA-256, settings, fill ledgers, and close-by-close equity for both rules. Prices, cash, and returns are decimal strings. The report uses UTC timestamps and has no generated timestamp, so identical inputs and settings produce identical output.

The reference model covers long-or-cash positions, constant fees and slippage, and next-open fills. Use consistently denominated prices and cash.

## Create a market-data snapshot

For Binance Spot, use the public archive for historical backfills and REST for recent completed bars. Both accept a half-open range of UTC days and cap coverage at the most recent completed daily close. Archive imports verify the companion checksum for every ZIP and use monthly files for mature full months. The manifest records the requested and effective range. [Binance archive](https://github.com/binance/binance-public-data) · [Public market-data API](https://developers.binance.com/docs/binance-spot-api-docs/faqs/market_data_only)

~~~sh
strategy-lab ingest binance BTCUSDT --start 2024-12-31 --end 2025-01-02
strategy-lab ingest binance BTCUSDT --start 2024-12-31 --end 2025-01-02 --source rest
~~~

For equities, export the same bar columns shown above. Supply a second CSV with `open_time,close_time` for every expected session in the input window, including early closes and omitting holidays. Supply the actual source feed and price adjustment policy. The import records those labels and uses the prices as supplied. It does not download equity quotes or apply corporate actions.

~~~sh
strategy-lab ingest stocks examples/synthetic_bars.csv \
  --sessions examples/synthetic_sessions.csv \
  --symbol SYNTH --feed fixtures --adjustment raw --as-of 2025-01-11T00:00:00Z
~~~

Both commands exclude unclosed bars and reject missing, duplicate, or mismatched completed bars. An optional `--as-of` cuts off the session timeline. A historical cutoff does not undo provider revisions or establish when a vendor first published a bar.

The default store is `data/`. Each manifest records the source URLs or file names, raw objects and their SHA-256 digests, coverage, and the normalized CSV hash. Identical inputs and coverage reuse the same snapshot. A revised archive produces a new snapshot and leaves the old one available. The ingest command prints the manifest path. Pass that path to the backtest to verify the normalized bytes and record the snapshot ID in the report.

~~~sh
strategy-lab backtest --snapshot data/snapshots/SNAPSHOT_ID.json \
  --fee-bps 10 --slippage-bps 5
~~~

## Search strategy settings with walk-forward evaluation

~~~sh
strategy-lab walk-forward examples/synthetic_research_bars.csv \
  --spec examples/strategy_search.json --fee-bps 10 --slippage-bps 5
~~~

The versioned JSON spec declares a hypothesis and a grid of integer lookbacks for each family. Supported close signals are momentum (above the close N bars ago), breakout (above all of the prior N closes), and mean reversion (below the average of the prior N closes). Each family uses the same long-or-cash execution model and fills at the next open. Use `--snapshot` in place of the CSV path to evaluate a verified market-data snapshot.

1. Each rolling fold reserves a training window, an optional gap, and a subsequent test window. Training is split into chronological validation periods after a shared warmup. The gap stays out of parameter scoring. Earlier bars, including gap bars already observed by the decision time, can initialize a test signal.
2. Every candidate is compared with buy-and-hold on the same scored bars and with the same costs. A candidate needs a positive median validation excess return and at least one validation fill. A strict majority of its neighborhood also needs to meet those conditions. The neighborhood includes the candidate and its immediate neighbors on the declared lookback grid.
3. The eligible candidate with the highest neighborhood median advances to the test fold. Ties use the candidate’s own median, then rule name and shorter lookback. If no candidate qualifies, that test fold stays in cash. Each test fold begins with the same capital and open positions are marked at its final close. The report treats these as independent simulations.

The report records input and spec hashes, all candidate attempts and rejection reasons, actual validation and test boundaries, and out-of-sample fills and equity. Incomplete trailing test windows are reported as unused bars. The synthetic example evaluates seven settings in each of four folds and selects a candidate twice. This is a discovery report. Statistical confirmation against a null and fresh data is a subsequent step.

## Confirm a frozen shortlist

Install the statistics extra to enable confirmation.

~~~sh
python -m pip install '.[statistics]'
~~~

Run discovery using a verified snapshot. Before the first test open, freeze its selected candidates, costs, calendar boundaries, and inference settings. Set `TEST_START` and `TEST_END` to the exact first scored open and last scored close with timezone offsets. Set the start at or after the last close in the discovery input, including any unused tail bars.

~~~sh
strategy-lab walk-forward --snapshot "$DISCOVERY_SNAPSHOT" \
  --spec examples/strategy_search.json --fee-bps 10 --slippage-bps 5 > discovery.json
strategy-lab freeze-confirmation discovery.json --discovery-snapshot "$DISCOVERY_SNAPSHOT" \
  --start "$TEST_START" --end "$TEST_END" --min-edge-bps 1 --block-lengths 6 12 24
~~~

After the test window closes, set `PLAN` to the printed plan path and `HOLDOUT_SNAPSHOT` to the verified test snapshot. Include enough earlier bars for signal warmup. Binance archive and REST snapshots can be used together for the same Spot symbol. Equity feed and price adjustment labels must match discovery.

~~~sh
strategy-lab confirm --plan "$PLAN" --snapshot "$HOLDOUT_SNAPSHOT"
~~~

Confirmation compares each frozen candidate’s mean net session return against buy-and-hold and the declared minimum excess in basis points. Its stationary bootstrap draws the same time indices for all candidates. Bartlett standard errors are recomputed within each draw, then a global max test and Romano–Wolf step-down p-values account for the search across the frozen family. The first block length is primary. A candidate must also pass every specified sensitivity length and the minimum fill threshold. [Romano and Wolf](https://econ-papers.upf.edu/papers/712.pdf)

The report includes mean excess, adjusted p-values, approximate simultaneous lower bounds, fill counts, and the resolution of the resampling test. The first result for a plan is retained in `data/confirmation_results/`. Replaying the same snapshot returns that result. The CLI rejects replacement snapshots for a scored plan.

The inference assumes the return differentials are sufficiently stable for block resampling. The error budget applies to each frozen family. Allocate alpha across repeated confirmation cohorts before using the pipeline indefinitely. The local freeze records a plan and its hash. Independent proof of preregistration requires storing that plan before the window in a system with a trusted timestamp.

Reproduce the finite-sample checks on synthetic dependent returns with zero edge and a known injected edge.

~~~sh
python examples/evaluate_confirmation.py
python examples/evaluate_confirmation.py --seed 406
~~~

## Run nightly research

~~~sh
strategy-lab nightly --config examples/nightly_config.json --date 2026-01-01 --store data/nightly
~~~

Run a named JSON profile for one UTC date. The date is a midnight data cutoff. Omit it to use the current UTC date. The sample profile downloads a year of public Binance Spot bars and searches the settings in `examples/nightly_search.json`. Additional jobs can use Binance archives or REST, or stock CSV and session files. Resolve input paths relative to the profile. Replace the search spec between slots to evaluate a new agent proposal.

Each slot stores its configuration fingerprint, a copy of the search specs, verified snapshot IDs, trial report hashes, the run manifest, and a Markdown brief. Repeat the same command and date to recover a failed slot. Completed jobs remain pinned to their original inputs. A repeat after success reproduces the manifest and brief byte for byte. The runner continues other jobs when a market fails and writes the failure into the brief. Exit code `1` indicates a recorded stage failure. Exit code `2` indicates an invalid invocation or setup error.

For a stock job, use `source.type` of `stocks` and supply `bars`, `sessions`, `symbol`, `feed`, and `adjustment`. The stock data export and session calendar are maintained outside the runner. To score a pre-registered plan, add a `plan` and `snapshot` entry to `confirmations`. The runner verifies the plan and waits for its end before reading the confirmation snapshot. For a matching discovery instrument, it cuts off prices at the start of any pending or failed confirmation. Supply stock discovery CSVs that omit the protected rows. The runner uses the existing frozen plan and its alpha allocation.

The [Nightly research workflow](.github/workflows/nightly.yml) is configured for 4:17 a.m. Eastern time on GitHub Actions. It runs the public Binance example, restores and saves a checkpoint by UTC date, and posts the morning brief to the run summary. Failed stages get up to two retries. Manual workflow dispatch accepts the same cutoff date for recovery or backfill. Keep the store on a persistent POSIX filesystem for local scheduled runs and use the GitHub workflow’s public example for repository-hosted reports.

## Paper trade confirmed candidates

Set `PLAN` to a frozen plan with a completed confirmation, and `FIRST_OPEN` to the future session open where the paper campaign will begin. Enrollment creates one SQLite campaign for each passed candidate. Use `--candidate momentum:3` to select a single passed variant. Each campaign retains the frozen rule, costs, capital, market, and confirmation result digest.

~~~sh
strategy-lab paper enroll --plan "$PLAN" --start "$FIRST_OPEN"
strategy-lab paper advance --campaign "$CAMPAIGN" --snapshot "$PAPER_SNAPSHOT"
strategy-lab paper status --campaign "$CAMPAIGN" --details
~~~

The default shadow mode prices simulated fills at the next open using completed bars observed after enrollment. It uses the backtest’s fill model. The ledger records both the modeled execution time and when the source bars entered the campaign. The first snapshot needs earlier closes for warmup and must cover the exact enrolled open once scoring begins. Later snapshots must overlap the most recent recorded bar. Revised overlaps are rejected so the campaign keeps the prices it originally saw.

To run this from a nightly profile, add a `paper` list with `plan`, `start`, `min_orders`, and a market `source` for each cohort. Use the same Binance or stock source shapes as discovery. Run the first slot before the configured open so it can enroll every confirmed pass. Subsequent slots advance the enrolled shadow campaigns and add their review status to the morning brief. Keep the nightly store persistent so the campaign database survives retries and restarts.

For external reconciliation, enroll with `--mode external` and set `--feed` explicitly when the paper feed differs from confirmation. Initialize with the latest completed warmup bars by the first scored open. `paper advance` exposes one open intent with a stable ID, its signal price, and a buy budget or sell quantity. Use that ID when importing events from your paper account. External order submission is handled by the paper account operator. [Alpaca paper trading](https://docs.alpaca.markets/docs/paper-trading)

~~~json
[
  {
    "id": "provider-execution-1",
    "order_id": "COPIED_ORDER_ID",
    "kind": "fill",
    "happened_at": "2026-01-06T14:31:00Z",
    "quantity": "2.5",
    "price": "100.25",
    "fee": "0.10",
    "terminal": false
  }
]
~~~

Import new events in execution order. A partial fill leaves its intent open. Set `terminal` for the last reported fill, or use a `canceled` or `rejected` event with the ID, order ID, and timestamp. Exact duplicate events are idempotent. Conflicting IDs, overdraws, and oversells roll back the batch.

~~~sh
strategy-lab paper import-events --campaign "$CAMPAIGN" provider-events.json
strategy-lab paper reconcile --campaign "$CAMPAIGN" --cash "$PAPER_CASH" \
  --units "$PAPER_UNITS" --as-of "$BALANCE_TIMESTAMP"
~~~

Review status requires 14 days of completed market observations, the configured minimum of completed filled orders across buys and sells, and a closed order ledger. External mode also requires a current, matching balance reconciliation for the isolated paper allocation. The report shows the feeds, fees, and modeled and observed execution costs. External shortfall uses the recorded signal close as its price reference. `ready_for_review` is the handoff for a human decision about any funded pilot.

## Connect an agent through MCP

~~~sh
python -m pip install '.[statistics,mcp]'
strategy-lab ingest binance BTCUSDT --start 2025-01-01 --end 2025-02-01 \
  --store data/agent-discovery
~~~

Create `data/agent-discovery/catalog.json` next to that store’s `snapshots/` directory. Replace `APPROVED_SNAPSHOT_ID` with the ID printed by ingestion. Set the approval boundary to the latest close the agent may see. Keep confirmation and paper data in a separate store. The server loads only listed discovery snapshots and rejects an approved file if any of its bars extend beyond the declared boundary.

~~~json
{
  "schema_version": 1,
  "datasets": [{
    "name": "BTCUSDT research",
    "snapshot_id": "APPROVED_SNAPSHOT_ID",
    "approved_through": "2025-02-01T00:00:00Z"
  }],
  "execution": {
    "initial_cash": "10000",
    "costs": {"fee_bps": "10", "slippage_bps": "5"}
  },
  "limits": {"max_bars": 2000, "max_trials": 1000, "max_signal_operations": 20000000}
}
~~~

Call `list_discovery_datasets`, then send a grid shaped like [the search example](examples/strategy_search.json) to `submit_strategy_spec`. Call `start_discovery_run` with the approved snapshot ID and returned spec ID. `get_discovery_run` gives progress, the selected settings, and the report hash. `get_trial_page` returns the trial ledger by zero-based fold. An interrupted request can be resumed by calling `start_discovery_run` again with the same inputs. By default the server stores canonical proposal files in `mcp_state/specs/` beside the catalog. A proposal reviewed by the operator can be used as a later nightly job’s spec.

### Local clients

For Codex, add the following to its `config.toml`. Use paths for your installation and discovery store. [Codex MCP configuration](https://developers.openai.com/codex/mcp)

~~~toml
[mcp_servers.strategy_lab]
command = "/absolute/path/to/.venv/bin/strategy-lab"
args = ["mcp", "--catalog", "/absolute/path/to/data/agent-discovery/catalog.json"]
~~~

For Claude Code, register the same stdio command. [Claude Code MCP configuration](https://code.claude.com/docs/en/mcp)

~~~sh
claude mcp add --transport stdio strategy-lab -- /absolute/path/to/.venv/bin/strategy-lab \
  mcp --catalog /absolute/path/to/data/agent-discovery/catalog.json
~~~

### Remote clients

Set `STRATEGY_LAB_MCP_TOKEN` to a generated secret in the server’s environment. The HTTP server binds to loopback. For remote clients, terminate TLS at a reverse proxy that forwards `/mcp` to `127.0.0.1:8765` and preserves the public `Host` and `Authorization` headers. Share the token through the client’s secret configuration.

~~~sh
strategy-lab mcp --catalog data/agent-discovery/catalog.json --transport streamable-http \
  --public-url https://research.example.com/mcp
~~~

- In Codex, use `url = "https://research.example.com/mcp"` and `bearer_token_env_var = "STRATEGY_LAB_MCP_TOKEN"` in the MCP server table. [Codex MCP configuration](https://developers.openai.com/codex/mcp)
- In Claude Code, use an HTTP server entry in `.mcp.json` with `"type": "http"`, `"url": "https://research.example.com/mcp"`, and `"headers": {"Authorization": "Bearer ${STRATEGY_LAB_MCP_TOKEN}"}`. [Claude Code environment expansion](https://code.claude.com/docs/en/mcp#environment-variable-expansion-in-mcp-json)
- In the Grok Responses API, use an MCP tool entry with `"type": "mcp"`, `"server_label": "strategy_lab"`, and `"server_url": "https://research.example.com/mcp"`. Set `"headers"` with an `Authorization` bearer header using the token from your application’s environment. [Grok remote MCP tools](https://docs.x.ai/docs/guides/tools/remote-mcp-tools)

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
python -m pip install '.[statistics,mcp]'
python -m unittest discover -s tests -v
~~~

The suite includes CLI evaluation on the synthetic ledger, deterministic output, invalid input handling, and a prefix replay that checks earlier results are independent of later bars. Ingestion tests cover the Binance timestamp transition, archive revisions and checksums, REST pagination, stock session coverage, and backtest verification of the normalized snapshot. The walk-forward tests alter test-period prices and check that only a deliberately contaminated selector changes its earlier choice.

### Research references

- [White’s Reality Check for Data Snooping](https://www.ssc.wisc.edu/~bhansen/718/White2000.pdf)
- [Hansen’s Test for Superior Predictive Ability](https://cdr.lib.unc.edu/concern/articles/hd76s214m)
- [Romano and Wolf on step-down multiple testing](https://econ-papers.upf.edu/papers/712.pdf)
- [Probability of Backtest Overfitting](https://www.davidhbailey.com/dhbpapers/backtest-prob.pdf)
