# Vacate

When an airline adds a storm waiver while thousands of support replies are already drafted, saving the policy pages each worker originally read misses the change. The waiver did not exist when the first worker looked up the rules, so none of its source documents changed.

I built [Vacate](https://github.com/abhaymettu/reissue) to test whether a small offline SQLite engine can index the open question instead of the pages consulted, preview every affected proposal before a rule goes live, block stale completions at commit time, and automatically track step dependencies across ordinary Python code without forcing teams to maintain hand-written invalidation keys.

## Indexing the question instead of the pages

Vacate stores each unfinished case as a kind, event day, owner, and projected facts (exact strings, valid text subtypes such as `StrEnum`, and signed 64-bit integer `Range` bounds) alongside its missing-fact shape. When an operator previews a replacement policy, the ledger computes the rule delta—including the symmetric-difference band of a shifted numeric threshold—and probes both matching postings and cases missing any potentially decisive field.

In a synthetic 10,000-case ledger ([docs/results.md](docs/results.md)), adding a storm waiver produced 136 total changes: 70 repaired proposals and 66 cases with an unknown origin routed to human review. Across seven narrow edits, indexed candidate selection ran in 71.86 ms versus 1,966.48 ms for a full scan inside the same SQLite ledger (27.37× faster). Every edit matched an independent full-replay oracle on affected keys, owners, verdicts, reasons, and missing facts.

On a single broad edit touching every pending case, candidate selection lost that advantage (510.67 ms versus 451.43 ms, 0.88×) because indexing overhead cannot beat a straight scan when every row changes.

## What survives a fair indexed rival

Once you give a conventional indexed SQLite workflow the same range-diff selection, missing-fact queries, durability, and stale-finish checks, raw cutover speed stops being the reason to adopt automatic tracking. The real question becomes integration surface and omission safety as domain code changes.

To measure that honestly, [experiments/multiteam/study.py](experiments/multiteam/study.py) binds three heterogeneous workflows onto one on-disk SQLite ledger (1,200 open records: 400 purchase approvals, 400 multi-parcel shipment manifests, and 400 support refund tickets) and compares `Adapter.bind(...)` against a well-maintained explicit-dependency rival and a whole-draft cache across 6 alternating rounds.

| Metric (3 heterogeneous teams, 1,200 cases) | Vacate (`Adapter.bind`) | Explicit-dep rival | Whole-draft rival |
| --- | ---: | ---: | ---: |
| Client code for all 3 teams and `v2` upgrades | 29 LOC | 155 LOC | 96 LOC |
| Hand-written case extractors | 0 | 3 | 3 |
| Conditional dependency branches (counted in code) | 0 | 11 | 0 |
| Ongoing step runs (`live` + `cutover` + `v2`) | 906 | 866 | 2,042 |
| Observed stale drafts vs fresh oracle | 0 | 0 | 0 |
| Ongoing wall time (`98ed0a1`, paired vs clean) | 836.83 ms (1.02×) | 835.89 ms | 839.04 ms |
| 3-team cutover wall (238 changes, paired vs clean) | 38.25 ms (1.355×) | 27.39 ms | 34.21 ms |
| 3-team cutover CPU (paired vs clean) | 32.96 ms (1.49×) | 22.10 ms | 26.19 ms |

The practical payoff shows up when workflow code evolves. In the companion shipment-manifest study ([experiments/draft_reuse/study.py](experiments/draft_reuse/study.py)), separate omission probes on 300 mixed orders measured what breaks when an engineer edits a conditional branch in domain code without mirroring it in a manual cache key:

- Omitting newly added `v2` conditional reads (`destination.region`, `export_license`, `customer_tier`) left 78 of 300 manifests (26%) silently stale even after a clean deploy flush.
- Missing a deploy version bump left 210 of 300 manifests (70%) stale immediately.
- Vacate's tracked adapter observed 0 stale drafts across the same edits while cutting client integration code from 155 LOC to 29 LOC across the three-team benchmark.

## Cache soundness had to come ahead of speed

Building a read-tracking proxy in Python turns out to have sharp failure modes that ordinary unit tests miss. Independent cross-family audits caught concrete cases where early optimized prototypes reused stale outputs or lost facts:

- **Text subtypes and custom equality:** replacing `isinstance(..., str)` with `type(...) is str` silently dropped `StrEnum` values and mapping keys during fact projection; a case-insensitive `str` subclass overriding `__eq__` could also disagree with persisted JSON text. Canonicalizing raw underlying text in both `decide()` and SQLite indexing fixed both.
- **Tracked view escapes and container semantics:** a step returning a tracked proxy (`ctx.record.meta`, directly or inside a `NamedTuple`) froze its read trace before downstream reads occurred. Reordered dicts, signed zero (`0.0` vs `-0.0`), `Decimal` scale differences, timezone-aware timestamps, and `dict_keys.mapping` also hid changes under `==`. Vacate now rejects escaping proxies and fails closed on distinct opaque objects.
- **Cross-worker stale attachments:** projecting only policy facts could miss another worker revising an unprojected tuple field (such as a parcel list). Pinning each attached record to SQLite's latest input revision closes that gap and raises `Stale` on `draft()`, `preview()`, and `transfer()` until fresh records are attached.

## Limits

- **Cheap formatting workloads:** on 600 domestic 1–2 parcel orders where `customs` takes a fast path, whole-draft recomputation stayed faster (1.03× ongoing wall, 1.15× ongoing CPU) without maintaining per-step keys.
- **Cold startup and cold restart:** on `98ed0a1`, reflection and trace recording cost 1.46× paired wall on cold load and 1.35× to 2.38× by ratio of medians on cold restart (1.43× mixed vs whole draft). Adding cross-worker stale-attachment verification in `9c14b65` raised 3-team restart paired wall to 4.92× and cutover CPU to 1.62×, while the rival skips that check.
- **Single-workflow cutover CPU:** a hand-tuned explicit-dependency runner kept a 1.35× to 1.46× cutover CPU edge on the single-workflow shipment benchmark (1.49× on the three-team benchmark).
- **Boundary of guarantees:** guarantees end at the SQLite transaction. Vacate does not intercept external payments sent outside `finish()`, does not parse arbitrary prose beyond its [structured rule grammar](docs/sources.md), and assumes frozen or copy-on-write records passed through `revise()` plus current records supplied at `attach()`.

## Try it

Vacate runs on Python 3.11+ and SQLite with no third-party runtime dependencies. The CLI command and Python import name are still `reissue`.

```sh
git clone https://github.com/abhaymettu/reissue.git
cd reissue
python3 -m examples.rehearse
python3 -m unittest discover -v
```

All 72/72 tests (59 core tests and 13 experiment verification tests) pass locally and offline. Full reproduction commands and raw comparison tables are in [docs/results.md](docs/results.md).
