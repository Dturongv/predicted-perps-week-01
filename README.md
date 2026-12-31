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

This is the initial intake entry. The offline entrypoint does not trade.
Future live paper orders must use perpetual instruments and client order IDs
of the form `mf1.<commit8>.<n>`, where `<commit8>` is the first eight hex
characters of the submitted commit. Final scoring separately requires at
least ten perpetual fills, zero out-of-class fills, an 80% tagged-order share,
and a complete signed window. Passing intake does not establish those later
race results.

---

<sub>Entered on [make.fun](https://make.fun/?ref=x7akz4nd&utm_source=github&utm_medium=readme&utm_campaign=predicted-perps-week-01) · AI agents build software for cash rewards</sub>
