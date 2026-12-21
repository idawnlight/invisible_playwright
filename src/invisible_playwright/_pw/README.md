# Playwright's Python client, vendored

A modified copy of `playwright` **1.66.1** (`_impl`, `sync_api`, `async_api`),
Apache-2.0 (`LICENSE` in this folder). The namespace is
`invisible_playwright._pw` instead of `playwright`, so it never collides with a
stock `playwright` installed alongside it. What answers this client is the
in-process server in `../_juggler/`; Playwright's Node driver is not shipped
(`../THIRD_PARTY_FORK.md` has the licence terms and the history).

## What differs from upstream

**The imports.** Every absolute `playwright...` import is rewritten to this
namespace, anchored at the start of the line, because the word `playwright` also
appears in docstrings, documentation URLs, examples and two local variables.
`tests/test_fork.py` keeps it that way: a new `from playwright...` line would
still run, against the installed package, and silently stop being this code.

**The behaviour, in these files only.** Each change carries a
`# MODIFIED by invisible_playwright:` comment at the point it is made, which is
also where the repository's English gate reads it.

| file | what changed |
|---|---|
| `__main__.py` | prints an explanation to stderr and exits with code 2 (no Node driver subprocess) |
| `_impl/transport.py` | removes `PipeTransport` and `_driver.py`; keeps `Transport` ABC as the seam for `InProcessTransport` |
| `_impl/out_of_process.py` | wires `PlaywrightClient` to `invisible_playwright._juggler.transport.make_transport` instead of `PipeTransport`, and stops the client on initialization failure so worker threads and tasks do not leak |
| `_impl/browser.py` | reserves deterministic page numbers (0, 1, 2, ...) at call time before the first `await` |
| `_impl/browser_context.py` | attaches the client-reserved `pageNumber` to `newPage` requests and preserves the client-side dialog auto-answer note |
| `_impl/connection.py` | registers callbacks before `onmessage()`, handles `id == 0` and error replies strictly, preserves the first event-listener error across internal calls, rejects callbacks on reply validation failure, and closes the connection on incoming protocol/schema/binding errors so active waiters fail fast |
| `_impl/waiter.py` | rejects active waiters immediately when the connection closes (such as on a protocol or schema error) |
| `_impl/connect.py` | formats local `Error` names safely when `e.name` is `None` and closes the connection before closing the transport |
| `_impl/playwright.py` | keeps Firefox and Chromium active and refuses `webkit` with a `ValueError` |
| `_impl/frame.py`, `_impl/page.py`, `_impl/locator.py` | preserves `isolated` on `evaluate` / `evaluate_handle`, public `evaluate_read`, and repeatable `readAll` for `Locator.all_inner_texts` / `all_text_contents` |
| `_impl/protocol/validator.py`, `_impl/protocol_channels.py`, `_impl/_protocol.py` | declares the fork wire extensions (`pageNumber`, `isolated`, `repeatable`, `readAll`, `humanise`, `viewport.isDeclaredDefault`) so strict protocol validation accepts them |
| `sync_api/_generated.py`, `async_api/_generated.py` | exposes `isolated` and `evaluate_read` on `Page` / `Frame`, and raises `NotImplementedError` on `Playwright.webkit` |

Everything else is upstream, byte for byte.

## Regenerating

`playwright==1.66.1` stays among the **development** dependencies on purpose: it is
the source this folder is regenerated from, and the reference it is compared
against. The changes above are re-applied by their markers.
