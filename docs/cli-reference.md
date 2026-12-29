---
title: "CLI reference"
description: "The invisible-playwright command line: fetch and version across both Firefox 162 and Chromium 159 backends."
parent: "Documentation"
nav_order: 5
---


# CLI reference

The installed console script is `invisible-playwright` (with a hyphen).
`python -m invisible_playwright` runs the exact same entrypoint.

```bash
invisible-playwright fetch    # download/verify the selected backend's engine and print its executable path
invisible-playwright version  # print wrapper, core, Firefox & Chromium engine versions, and cache paths
```

## `fetch`

Ensures the selected backend's browser binary is downloaded, matches its sealed
SHA256 (and BuildID / `omni.ja` for Firefox), and prints the executable's
absolute path as the final line on stdout.

- By default (`--backend firefox`, or `INVPW_BACKEND` unset/`firefox`), `fetch`
  verifies every cached Firefox tree against the seal shipped in `invisible-core`,
  reports any stale tree on stderr, and downloads `firefox-162.0.2-r1` if needed:

```bash
FIREFOX_BIN="$(invisible-playwright fetch)"
```

- Pass `--backend chromium` (or set `INVPW_BACKEND=chromium`) to verify cached
  Chromium trees and download `chromium-159.0.8154.112-r2`, or `--backend all`
  to fetch both:

```bash
CHROME_BIN="$(invisible-playwright fetch --backend chromium)"
invisible-playwright fetch --backend all
```

Running `fetch` when the verified engine is already cached is a fast local
check with zero network traffic.

## `version`

```text
invisible_playwright 0.66.0
invisible_core       162.90.0   (declared: ==162.90.0)
engine               firefox-162.0.2-r1  Firefox 162.0.2  build 20261229103000
seal                 <digest>  [.../invisible_core/seal.json]
chromium_engine      chromium-159.0.8154.112-r2  Chromium 159.0.8154.112
chromium_seal        <digest>  [packaged]
engines              /home/you/.cache/invisible-playwright
chromium_engines     /home/you/.cache/invisible-chromium
state                /home/you/.cache/invisible-playwright
```

Paste this output into bug reports:

- If package metadata disagrees with the `invisible_core` module imported at
  runtime, `version` prints a `STALE RECORD` diagnostic line that `pip check`
  alone cannot see.
- `engines` and `chromium_engines` show where the unpacked Firefox and Chromium
  builds live on disk so you can inspect or reclaim disk space directly.

## Why there are only two subcommands

Earlier versions had six commands (`fetch`, `fetch --force`, `path`, `version`,
`clear-cache`, `doctor`). Their useful behavior was folded into `fetch` and
`version`:

| Former command | Where it lives now |
|---|---|
| `doctor` | `fetch` verifies cached trees against the seal on every run. |
| `fetch --force` | Unnecessary once every run checks integrity against the seal. |
| `path` | `fetch` prints the verified executable path on its final stdout line. |
| `clear-cache` | Intentionally omitted so one wrapper never deletes another tool's cached engines; `version` prints the exact directories. |

## See also

[Installation](installation.md) for system dependencies and first-run setup, and
[Configuration](configuration.md) for cache and binary path environment variables.
