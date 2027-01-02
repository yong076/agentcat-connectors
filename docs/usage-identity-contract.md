# Usage identity contract (`agentcat.usage-identity/v1`)

How usage read on several machines is recognised as the same usage. Code:
`lib/agentcat_usage_identity.py` (record and merge) and
`usage_identity_records()` in `bin/agentcat` (Claude and Codex readers).

## Record

One provider message or turn. Numbers and SHA-256 identifiers only.

| Field | Meaning |
|---|---|
| `provider` | `claude` or `codex` |
| `source` | reader that produced it: `claude-journal`, `codex-rollout` |
| `machine` | hash of a caller-chosen, stable machine id |
| `session` | hash of the provider session id |
| `request` | hash of the provider request id, or `null` |
| `message`, `aliases` | identities of the message; `message` is `null` if unverifiable |
| `anchored` | 2 measured, 1 from a total rebuilt from turn counts, 0 may include unseen turns |
| `identityBasis` | `provider_id`, `fingerprint` or `unverifiable` |
| `timestamp`, `model`, `tokens` | UTC time, model name, five token classes |

## Identity

Records match on `(provider, any of message + aliases)`, except that two different
request ids are always two records. `machine` and `source`
are provenance only, so a copied log collapses into one record.

| Reader | Derived from | `identityBasis` |
|---|---|---|
| Claude | `requestId`, `message.id` and the line's `uuid`, all kept, so a copy that states only some still matches. The session is left out: resume and fork copy lines into new session files. | `provider_id` |
| Codex | session id (`session_meta` first, file name second), timestamp and the line's running total; without a total, the per-turn counts and their order. Deltas come from the same function and fork bookkeeping as the local reader. | `fingerprint` |
| Claude with no id at all | session, timestamp, model and counts | `fingerprint` |
| No id, and no session or timestamp | nothing: reported in coverage, never summed | `unverifiable` |

When records match, the higher `anchored` wins (between two rebuilt totals the
smaller count, which saw more history), then the larger token count wins (a smaller one is
an earlier streaming snapshot). The result does not depend on input order.

## Merge result

- `tokens`: per class and `total`. `providers`: total per provider.
- `billedAmount` is always `null` (`billedAmountStatus: "not_measured"`). Local
  logs measure tokens, not invoices, and an API-price estimate is not a charge.
- `coverage`: per machine the providers, sources and first/last timestamp, plus
  records read, counted, removed as duplicates, excluded as unverifiable and by
  identity basis.

`coverage` describes only what was passed to `merge`. It is not a claim that all
of a person's usage is in the total.

## Limits

- Not covered: Gemini, Copilot, OpenCode, Cursor and other providers; provider
  cloud sessions that leave no local log; deleted logs.
- A Codex copy that lost its head, with no other copy to correct it, is counted
  with the running total it starts at.
- Codex turns with no running total are told apart by order. Two partial copies
  that start at different turns and hold equal turns at the same timestamp can
  be folded together.
- Records are per message, so merge has to run where all of them are available.
  This contract adds no upload, sync or CLI command.
- A Claude line with neither `requestId` nor `message.id` is deduplicated here by
  fingerprint, but the local journal reader still counts each copy of it.
- Hashes of ids are pseudonymous, not anonymous.

## Privacy

A model name that could be a path or a sentence is replaced by `unknown`.
No prompt or response text, file path, working directory, account id or host
name enters a record.
