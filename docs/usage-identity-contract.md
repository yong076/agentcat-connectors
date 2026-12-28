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
| `message` | identity of the message; `null` if unverifiable |
| `identityBasis` | `provider_id`, `fingerprint` or `unverifiable` |
| `timestamp`, `model`, `tokens` | UTC time, model name, five token classes |

## Identity

The key is `(provider, message)`. `machine` and `source` are provenance only,
so a copied log collapses into one record.

| Reader | `message` is derived from |
|---|---|
| Claude | `requestId`, else `message.id` (the local dedupe key). The session is left out: resume and fork copy lines into new session files. |
| Codex | session id, timestamp and raw running total (`token_count` has no id). Built on the same delta function as the local reader, so repeated events and inherited fork totals are not counted. |
| Either, no id | session, timestamp, model and counts (`fingerprint`) |
| No id, and no session or timestamp | `unverifiable`: reported in coverage, never summed |

When two records share a key, the larger token count wins (a smaller one is an
earlier streaming snapshot). The result does not depend on input order.

## Merge result

- `tokens`: per class and `total`. `providers`: total per provider.
- `billedAmount` is always `null` (`billedAmountStatus: "not_measured"`). Local
  logs measure tokens, not invoices, and an API-price estimate is not a charge.
- `coverage`: per machine the providers, sources and first/last timestamp, plus
  records read, counted, removed as duplicates and excluded as unverifiable.

`coverage` describes only what was passed to `merge`. It is not a claim that all
of a person's usage is in the total.

## Limits

- Not covered: Gemini, Copilot, OpenCode, Cursor and other providers; provider
  cloud sessions that leave no local log; deleted logs.
- Records are per message, so merge has to run where all of them are available.
  This contract adds no upload, sync or CLI command.
- A Claude line with neither `requestId` nor `message.id` is deduplicated here by
  fingerprint, but the local journal reader still counts each copy of it.
- Hashes of ids are pseudonymous, not anonymous.

## Privacy

No prompt or response text, file path, working directory, account id or host
name enters a record.
