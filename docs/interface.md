# Local API

The public package exports Case, Rule, Verdict, decide, Ledger, Stale and NeedsReview.
Use with Ledger(path) as db. The default path is :memory:. Every call below is a separate transaction.

* db.load(cases, rules, today) initializes an empty ledger. Pass iterables of Case and Rule plus an ISO day.
* db.preview(rules, today=None) proposes a full replacement snapshot. A new day can expire a policy. Returns a Preview with .token (str), .candidates (int) and .changes (tuple of Change). Each change has .key, .version (the reviewed case version), .owner, .before and .after (Verdict) and .effect (one of "repair", "review", "evidence"). Candidates whose effective evidence and answer are unchanged are omitted from changes.
* db.approve(rules, token, today=None, *, by) binds approval to the ledger identity, current policy revision, proposed rules and day, and the versions and effects of all changed proposals. Approval recomputes the plan under the write lock. Other cases can progress during review. Adding a new affected case, transferring one or editing its facts requires a fresh preview. Returns a Preview. Use the same proposed day as the preview. The reviewer name is attribution within a trusted process. Only approval publishes a snapshot.
* db.get(key) returns a Proposal with .case, .verdict, .version (int), .closed (bool). db.pending() returns pending proposals in key order. db.rules(revision=None) returns a tuple of Rule. db.revision and db.today are properties.
* db.transfer(key, version, owner) and db.revise(case, version) replace the owner or case facts respectively, returning a new Proposal. db.finish(key, version) checks the proposal and records a simulated action. A replaced or closed proposal raises Stale. Review raises NeedsReview. The ledger has no external effects.
* Rule bounds start and end apply to case.on inclusive. Bounds since and until apply to the operational day inclusive. Conditions conjoin exact string comparisons. All potentially decisive missing values go to review. Higher integer priority wins. Tied winners with incompatible outcomes need review.
