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
reduce-only flattening. Shutdown stays in that terminal beyond 60 seconds until
two fresh coherent reads prove zero positions, zero possible openings, zero
nonbinding working orders (including orphan closes), and zero uncertain journal
entries. Each HTTP operation has a bounded deadline. Keep the terminal open
while supervision is unresolved; an ambiguous POST needs a venue-confirmed
outcome. The superseded ignored launcher is archived as text and is not used.

Each cycle reconciles fills and positions and checks server stops before
historical data or entry selection. BTC, ETH and SOL USD perpetuals are the
only allowed instruments. Entries target 18%-23% of equity before risk and
liquidity reductions; gross exposure, including pending openings, is capped
at 0.85x equity. Intended loss including stop distance, costs and gap reserves
is at most 0.40% equity per entry before daily scaling. Openings are capped at
23% equity, below the 25% venue cap. Reduce-only stops and exits cover the full
residual position independently of opening caps. All positions and unresolved
openings share a stressed-loss budget below the 0.75% daily loss halt, with a
0.025% anchor-equity reserve; a budget breach forces reductions.

All three symbols bootstrap closed 5m/15m/1h candles through identical validated
parsers. Entries require an observed mild pullback touching the fast average
and a subsequent reclaim in an aligned higher-timeframe trend. Continuation
spikes have no entry fallback. Nonoverlapping closed-bar replay uses the same
setup rule and conservative stop-first ambiguity handling. An unclipped
shrinkage estimate includes a clearly identified heuristic cold-start prior.
Any observed negative net mean vetoes entry; mature history also needs a
positive lower bound, with no strong-trend exemption.

The cost model walks both sides of quoted depth at the actual rounded order
quantity and checks every consumed entry level against its limit. It charges
entry/exit taker fees (at least 9 bps round trip), quoted spread, depth impact,
two adverse funding boundaries, and separate 1 bp entry / 1.5 bp exit execution
reserves. Higher observed fees replace the fee component once. Net equity
deducts only future exit costs from account equity, which already includes paid
entry fees. Six-minute per-symbol cooldowns use the final reconciled fill.
Activity targets of 14-18 round trips never bypass expectancy or risk guards;
these estimates cannot establish future alpha or leaderboard rank.

Daily protection uses equity less estimated exit costs. One shared tier table
controls entry sizing, minimum floor, peak giveback and ATR trail distance:

| Peak net UTC return | Minimum floor | Maximum peak giveback | Entry scale | ATR trail |
| --- | --- | --- | --- | --- |
| +0.03% | +0.01% | 0.015% | 65% | 1.10 |
| +0.10% | +0.05% | 0.040% | 45% | 0.85 |
| +0.25% | +0.15% | 0.080% | 30% | 0.65 |
| +0.75% | +0.55% | 0.150% | 15% | 0.50 |

Floors never decrease after being earned, including across tier changes.
At +0.55R net unrealized profit after round-trip fees, the server stop locks
breakeven plus a 12 bp net buffer; at +1R it also trails at 0.65 ATR. A newly
armed lock uses protective execution capacity ahead of optional history reads.
The old stop stays until a complete active replacement or proven flat state
is confirmed. A floor breach pauses entries for that UTC opening-equity anchor.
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
