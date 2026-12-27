# AGENTS.md

Vacate keeps `reissue` as its Python package, import name and CLI command. Use only the files in this checkout and the user's request.

## Layout and entry points

- `reissue/model.py` — core types (`Case`, `Rule`, `Range`, `Verdict`) and pure `decide()` evaluator.
- `reissue/ledger.py` — versioned SQLite `Ledger`, missing-fact and `num_postings` range indexing, token-bound `preview()`/`approve()`, `finish()`, and `history()`.
- `reissue/adapter.py` — multi-team `Adapter`, `Adapter.bind()`, `TeamSpec`, `facts_from()`, and read-traced step caching (`StepContext`, `TypedRender`).
- `reissue/sources.py` — strict parser for fenced Markdown (`reissue`) and offline JSON rule snapshots (`load_rules`).
- `reissue/workflow.py` — standalone string-fact `Workflow` and `Inputs`.
- `reissue/cli.py` — `reissue` CLI (`demo`, `init`, `preview`, `approve`, `show`, `pending`, `transfer`, `finish`, `history`).
- `tests/` — core unit, differential replay, threshold, CLI, cross-process handoff, and adapter compatibility suites.
- `examples/` — runnable local examples (`rehearse.py`, `retail.py`, `handoff.py` + `desk.mjs`).
- `benchmarks/` and `experiments/` — reproducible local comparisons against full replay, matched scans, explicit-dependency rivals, and 3-team heterogeneous workloads.
- `docs/` — [API](docs/interface.md), [policy syntax](docs/sources.md), [workflow guide](docs/workflows.md), and [measured results](docs/results.md).

## Setup and verification

Python 3.11+ is required; there are zero third-party runtime dependencies. Node.js is only required for `examples.handoff` and `tests/test_handoff.py`.

| Run from repo root | Expected observable result |
| --- | --- |
| `python3 -m unittest discover -v` | All tests in `tests/` pass (`OK`) |
| `python3 -m unittest experiments.portability.test_portability experiments.matched_threshold.test_matched_threshold experiments.draft_reuse.test_draft_reuse experiments.multiteam.test_multiteam -v` | All experiment verification tests pass (`OK`) |
| `python3 -m reissue demo` | Prints storm waiver preview and ends with `Approved  ·  old ORD-7 proposal blocked` |
| `python3 -m examples.rehearse` | Prints `ORD-7 preview  refund-desk`, `Reused balance.`, and `TBD-2 preview  Held for review. Missing origin.` |
| `python3 -m pip install .` (in a clean venv) and `reissue demo` from an empty directory | CLI installs cleanly and runs without relying on repo working directory |

## Project invariants

- **Offline and dependency-free:** `reissue` must work with only the Python 3.11+ standard library and SQLite—no accounts, network calls, model calls, or third-party dependencies.
- **Read-only preview and transactional approval:** `preview()` must never mutate ledger state or active step caches; `approve()` must recompute under a SQLite write lock and raise `Stale` if any reviewed proposal changed.
- **Ambiguity routes to review:** missing, wrong-type, or conflicting decisive facts must never auto-approve. `Case` and `decide()` accept exact signed 64-bit `int` (not `bool` or `IntEnum`) and valid trimmed `str` or `str` subclasses (including `StrEnum`).
- **Completed work is historical:** closed proposals are never reopened by later policy changes and reject edits or duplicate completions with `Stale`.
- **Cache soundness ahead of speed:** when changing `reissue/adapter.py` or `reissue/ledger.py`, verify zero stale reuse against an independent fresh-evaluation oracle (including absent/appearing nested fields, mapping operations, and type-changing Python-equal values such as `1`/`True` and `"DE"`/`StrEnum`), and verify sparse changes, broad changes touching nearly all cases, and persisted restarts.
- **Record contract:** `Adapter` expects immutable/frozen or copy-on-write records passed through `revise()`, not silent in-place mutation of attached records.
- **Local synthetic scope:** examples and benchmarks are local simulations. Do not connect to live external services, publish packages, or push releases unless explicitly requested by the user.
