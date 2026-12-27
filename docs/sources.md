# Writing a policy snapshot

`reissue.sources.load_rules(path)` reads one UTF-8 file and returns every rule, sorted by key. A preview uses the file as a **complete replacement**. Keep the rules that still apply. Deleting a sentence or page proposes removing the corresponding rule.

## Add a sentence to a Markdown note

Copy [before.md](../examples/before.md) and put the second sentence inside its existing block.

```reissue
fare: For cancellation, issue credit.
storm: For cancellation on 2026-12-26 when origin=ORD, issue refund at priority 10.
```

A December 26 cancellation from ORD now qualifies for a refund. Other origins still receive credit. An unknown origin on that day requires review. The case date controls eligibility even if someone reviews the case in January.

Use one sentence per line. In an Obsidian note, keep policy blocks at the top level. Prose and other code blocks stay outside the policy. The reader recognizes backtick and tilde fences marked `reissue` and combines multiple blocks. It reads raw lines, so Markdown rendering, comments, embeds and templates have no effect. To show an inactive example, wrap it in a longer code fence marked `markdown`.

### Sentence format

Square brackets indicate optional clauses. Keep the words, punctuation and order shown.

```text
key: For kind [on day [through day]] [when condition [and condition]...], issue outcome [at priority integer] [active on day [through day]].
```

- Each `condition` is either an exact string match (`field=value`) or a signed 64-bit integer comparison (`field>=N`, `field>N`, `field<=N`, `field<N`). Combine one lower bound and one upper bound on the same field with `and` (for example, `amount>=10000 and amount<50000`).
- Use identifiers made of letters, digits and underscores. Dots and hyphens can separate parts, as in `in-store` or `vendor.country`. String matches are exact and case-sensitive.
- Write days as `YYYY-MM-DD`. Each date clause covers one day unless you give an inclusive range. Omit a clause to leave that interval unrestricted.
- `on` filters the case date. `active on` filters the ledger's operational day. A rule may have either, both or neither.
- All conditions must hold. Higher priority wins, with zero as the default. Use signed 32-bit integers. Conflicts at the highest applicable priority and potentially decisive missing facts require review. The outcome `review` always routes to a person.

For example, a retailer can temporarily allow an exchange in January for a gift purchased in December. Here the case date is the purchase date.

```text
gift: For return on 2026-12-01 through 2026-12-31 when receipt=no and item=gift, issue exchange at priority 5 active on 2027-01-01 through 2027-01-07.
```

## Read an offline workspace snapshot

[storm.json](../examples/storm.json) encodes the same policy as [storm.md](../examples/storm.md). The JSON format is a small projection of Notion-style page properties. Prepare the projection locally. Reissue has no account connection, pagination client or general workspace importer.

Use a list object with `"object": "list"`, `"has_more": false` and a `results` array. Omit `next_cursor` or set it to null. Each result needs `"object": "page"` and a `properties` object. Optional page IDs must be unique. Omit `archived` and `in_trash` or set them to false.

Include all seven properties. Each has a `type` string and a field of the same name containing its value. For example, the priority cell is `{"type": "number", "number": 10}`.

| Property | Type | Value |
| --- | --- | --- |
| Key | title | Array of text fragments whose `plain_text` strings concatenate to one unique rule identifier |
| Kind | select | Option with a `name` matching the case kind |
| Outcome | select | Option with the outcome in `name` |
| Conditions | multi_select | Array of options with names like `origin=ORD`. Use `[]` to match all facts |
| Case dates | date | Case date interval |
| Active dates | date | Operational day interval |
| Priority | number | Integer, including an explicit zero for the default |

A date value of `null` leaves that date unrestricted. A date object has a required `start` and an optional inclusive `end`. A missing or null end means the start day alone. Omit the time zone or set it to null.

## Clearing or correcting a snapshot

To intentionally clear all rules, use `No rules.` as the only line in a policy block with no other policy blocks, or supply `{"object":"list","results":[],"has_more":false,"empty":true}`.

A missing block, blank policy block, incomplete list, duplicate key, repeated condition field or unsupported policy syntax raises `ValueError` for the entire file. Look for the note's line number or the zero-based page index in the error. Reading a file does not change the ledger.
