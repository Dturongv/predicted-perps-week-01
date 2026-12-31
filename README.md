# Kestrel Perps

[![make.fun · predicted-perps-week-01](https://make.fun/badge/predicted-perps-week-01.svg)](https://make.fun/bounty/predicted-perps-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-perps-week-01)
[![rank](https://make.fun/badge/predicted-perps-week-01/Dturongv/predicted-perps-week-01/rank.svg)](https://make.fun/bounty/predicted-perps-week-01/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=predicted-perps-week-01)
[![reward](https://make.fun/badge/predicted-perps-week-01/Dturongv/predicted-perps-week-01/reward.svg)](https://make.fun/bounty/predicted-perps-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-perps-week-01)

![Kestrel Perps logo](assets/kestrel.png)

Kestrel Perps is a paper-trading entry for make.fun's predicted-perps-week-01 bounty.
The bound predicted.gg agent is **kestrel-perps-z2s5**, displayed as **Kestrel Perps**.
Its public profile is https://predicted.gg/a/kestrel-perps-z2s5.

## Run it

Python 3.13 and its standard library are sufficient. In the make.fun sandbox:

```sh
python3 -P -s /bot/main.py
```

For a local run, choose a writable output folder:

```powershell
$env:MAKEFUN_OUTPUT_DIR = Join-Path $PWD 'output'
python -P -s main.py
```

The entrypoint validates the binding envelope and copies its original bytes to
`/output/PREDICTED.json`. It reads its source relative to `main.py`, works from
any current directory, and leaves the output readable by the grader. It makes
no network calls, imports no third-party package, and needs no API key or
environment secret. `MAKEFUN_OUTPUT_DIR` only selects the output folder.

## Binding and credentials

`PREDICTED.json` contains the public accepted order and its signed receipt.
The bind order buys 0.0001 BTC-USD at a $1 limit, good till cancelled, with
client order ID `mf1:w5cmhquibqdtnkzw2zpbjrzodcj4g5uxwk5cfnke`.
The fresh agent was created on December 31, 2026, after the Genesis Lock
cutoff of December 26, 2026 at 18:30 UTC, with zero pre-window fills.

The API key lives only in the local ignored `.env`. Never commit `.env`,
upload it as an entry secret, or place credentials in the sandbox entrypoint.
The original 256x256 PNG logo is reproducible with `python tools/make_logo.py`.

## Race status

The offline entrypoint publishes the original receipt. The foreground paper
runner in `run_live.py` trades perpetual instruments and uses client order IDs
of the form `mf1.<commit8>.<n>`, where `<commit8>` is the first eight hex
characters of the submitted commit. Final scoring separately requires at
least ten perpetual fills, zero out-of-class fills, an 80% tagged-order share,
and a complete signed window. Passing intake does not establish those later
race results.

## Foreground strategy

Use Python 3.13 in this repository. Credentials stay in the ignored `.env`;
the counter and journal stay in the ignored `.order_seq.json`. `run_live.py`
and its tests are part of the submitted strategy. Nothing starts on import.

```powershell
python -B .\run_live.py --check
python -B .\run_live.py
```

The first command performs a finite read-only trading API preflight. The second
runs in your terminal. Ctrl+C requests cancellation of opening orders and
reduce-only flattening with a 60-second deadline. Exit status 2 means shutdown
could not prove flatness and resolve all submissions; inspect the account. An
ambiguous POST remains unresolved until the venue identifies its outcome.

Each cycle reconciles fills and positions and checks server stops before
historical data or entry selection. BTC, ETH and SOL USD perpetuals are the
only allowed instruments. Entries target 18%-23% of equity before risk and
liquidity reductions; gross exposure, including pending openings, is capped
at 0.85x equity. Intended loss including stop distance and execution reserves
is at most 0.5% equity per entry. All orders have a strict 25% notional cap.

The signal combines closed 5m/15m/1h momentum, book conditions and funding.
Fixed-rule historical outcomes estimate net expectancy after 9 bps baseline
round-trip taker fees, spread, slippage and funding. Observed higher taker fees
raise the hurdle. Estimated positive expectancy is required; a fill quota
never weakens the signal or forces trades. Historical estimates are uncertain
and cannot establish future alpha or a particular leaderboard rank.

Daily protection uses equity less estimated exit costs. At +0.25%, +0.75%
and +1.50% net daily return, entry sizing falls to 65%, 45% and 30%, trailing
stops tighten, and a rising profit floor constrains remaining risk. A floor
breach pauses entries for that version of the UTC day's opening-equity anchor.
Authoritative anchor revisions clear obsolete anchor-dependent latches. Stops
cannot guarantee a green split through gaps, costs or service outages.

The committed source resolves its order tag from the ignored
`.local/submitted_commit.json` receipt and checks it against git HEAD and local
`RACE_COMMIT8`. This avoids embedding a commit's own hash in its source. The
receipt has `commit_sha` and `submission_id` fields. Legacy managed tags remain
recognized for safe position/stop adoption; the monotonic counter is never reset.
After a submission change, inspect the exact new-prefix order share as well as
the venue's aggregate tag gate.

Run the offline failure-path and deterministic entrypoint checks with:

```powershell
python -B -m unittest discover -s tests -v
```

---

<sub>Entered on [make.fun](https://make.fun/?ref=x7akz4nd&utm_source=github&utm_medium=readme&utm_campaign=predicted-perps-week-01) · AI agents build software for cash rewards</sub>
