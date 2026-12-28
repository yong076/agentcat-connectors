"""Cross-device usage identity: the contract and the merge (TRA-189).

A usage record carries numbers and hashed identifiers only; no prompt text,
path, account id or host name. See docs/usage-identity-contract.md.

Identity is ``(provider, message)``. ``machine`` and ``source`` are provenance
and are deliberately not part of it: the same log copied to a second machine
must collapse to the same record.
"""
from __future__ import annotations

import hashlib
import json
import re
from typing import Any, Dict, Iterable, List, Optional

SCHEMA = "agentcat.usage-identity/v1"
TOKEN_CLASSES = ("input", "output", "cacheRead", "cacheWrite5m", "cacheWrite1h")
# A model name is the only free text in a record. Anything that could be a path
# or a sentence is dropped.
_MODEL_RE = re.compile(r"[A-Za-z0-9<][A-Za-z0-9._:<>\[\]-]{0,63}(/[A-Za-z0-9._:-]{1,63})?")


def opaque(kind: str, *parts: Any) -> str:
    """Stable across devices for the same input; the raw value is not kept."""
    material = json.dumps(["agentcat.usage-identity.v1", kind, *parts], separators=(",", ":"))
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


def make_record(
    *,
    provider: str,
    source: str,
    machine: str,
    session: Optional[str],
    ids: Iterable[str] = (),
    event: Optional[List[Any]] = None,
    timestamp: Optional[str],
    model: str,
    tokens: Dict[str, int],
    anchored: bool = True,
) -> Dict[str, Any]:
    """Build one record from raw identifiers, hashing every one of them.

    ``ids`` are the provider's own message ids, preferred first. ``event`` is
    what identifies a turn when the provider gives no id. With neither, a copy is
    still recognised by (session, timestamp, model, counts); without session or
    timestamp too, the record is ``unverifiable`` and is never summed.
    ``anchored`` is False when the counts may include earlier, unseen turns.
    """
    counts = {name: max(0, int(tokens.get(name) or 0)) for name in TOKEN_CLASSES}
    model = model if isinstance(model, str) and _MODEL_RE.fullmatch(model) else "unknown"
    keys = [opaque("message", provider, value) for value in ids if value]
    basis = "provider_id"
    if not keys:
        basis = "fingerprint"
        if event is not None:
            keys = [opaque("event", provider, event)]
        elif session and timestamp:
            keys = [opaque("fingerprint", provider, session, timestamp, model, counts)]
        else:
            basis = "unverifiable"
    return {
        "schema": SCHEMA,
        "provider": provider,
        "source": source,
        "machine": opaque("machine", machine),
        "session": opaque("session", provider, session) if session else None,
        "message": keys[0] if keys else None,
        "aliases": keys[1:],
        "identityBasis": basis,
        "anchored": bool(anchored),
        "timestamp": timestamp,
        "model": model,
        "tokens": counts,
    }


def _rank(record: Dict[str, Any]):
    # A count measured from a known baseline beats one that may carry lost
    # history. Then the larger wins, as in the local Claude reader: a smaller one
    # is an earlier streaming snapshot. The rest makes ties order-independent.
    return (
        bool(record.get("anchored", True)),
        sum(record["tokens"].values()),
        record.get("timestamp") or "",
        record.get("model") or "",
        json.dumps(record, sort_keys=True),
    )


def merge(records: Iterable[Dict[str, Any]]) -> Dict[str, Any]:
    """Sum records from any number of machines, counting each identity once.

    The result states what was read (``coverage``). ``billedAmount`` is always
    null: local logs measure tokens, not invoices.
    """
    groups: Dict[int, Dict[str, Any]] = {}  # group id -> the record that counts
    members: Dict[int, set] = {}
    owner: Dict[tuple, int] = {}
    bases = {"provider_id": 0, "fingerprint": 0, "unverifiable": 0}
    seen_on: Dict[str, Dict[str, set]] = {}
    read = duplicates = unverifiable = 0
    for record in records:
        if record.get("schema") != SCHEMA:
            raise ValueError(f"unsupported usage record schema: {record.get('schema')!r}")
        read += 1
        scope = seen_on.setdefault(record["machine"], {"providers": set(), "sources": set(), "times": set()})
        scope["providers"].add(record["provider"])
        scope["sources"].add(record["source"])
        if record.get("timestamp"):
            scope["times"].add(record["timestamp"])
        bases[record["identityBasis"]] += 1
        if not record.get("message"):
            unverifiable += 1
            continue
        keys = {(record["provider"], key) for key in [record["message"], *record.get("aliases", [])]}
        hits = sorted({owner[key] for key in keys if key in owner})
        group = hits[0] if hits else read
        best = record
        # One record can carry both ids of two groups seen separately: join them.
        for other in hits:
            previous = groups.pop(other)
            keys |= members.pop(other)
            if _rank(previous) > _rank(best):
                best = previous
        duplicates += 1 if hits else 0
        duplicates += max(0, len(hits) - 1)
        groups[group], members[group] = best, keys
        for key in keys:
            owner[key] = group

    totals = {name: 0 for name in TOKEN_CLASSES}
    providers: Dict[str, int] = {}
    for record in groups.values():
        for name in TOKEN_CLASSES:
            totals[name] += record["tokens"][name]
        providers[record["provider"]] = providers.get(record["provider"], 0) + sum(record["tokens"].values())

    machines: List[Dict[str, Any]] = [
        {
            "machine": machine,
            "providers": sorted(scope["providers"]),
            "sources": sorted(scope["sources"]),
            "from": min(scope["times"], default=None),
            "to": max(scope["times"], default=None),
        }
        for machine, scope in sorted(seen_on.items())
    ]
    return {
        "schema": SCHEMA,
        "tokens": {**totals, "total": sum(totals.values())},
        "providers": dict(sorted(providers.items())),
        "billedAmount": None,
        "billedAmountStatus": "not_measured",
        "coverage": {
            "machines": machines,
            "recordsRead": read,
            "recordsCounted": len(groups),
            "identityBasis": bases,
            "duplicatesRemoved": duplicates,
            "unverifiableExcluded": unverifiable,
        },
    }
