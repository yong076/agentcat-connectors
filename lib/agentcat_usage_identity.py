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
from typing import Any, Dict, Iterable, List, Optional

SCHEMA = "agentcat.usage-identity/v1"
TOKEN_CLASSES = ("input", "output", "cacheRead", "cacheWrite5m", "cacheWrite1h")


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
    message: Optional[str],
    timestamp: Optional[str],
    model: str,
    tokens: Dict[str, int],
) -> Dict[str, Any]:
    """Build one record from raw identifiers, hashing every one of them.

    ``message`` is the provider's own id when it has one. Without it, a copy is
    still recognised by (session, timestamp, model, counts). Without session or
    timestamp too, the record is ``unverifiable`` and is never summed.
    """
    counts = {name: max(0, int(tokens.get(name) or 0)) for name in TOKEN_CLASSES}
    if message:
        basis, key = "provider_id", opaque("message", provider, message)
    elif session and timestamp:
        basis, key = "fingerprint", opaque("fingerprint", provider, session, timestamp, model, counts)
    else:
        basis, key = "unverifiable", None
    return {
        "schema": SCHEMA,
        "provider": provider,
        "source": source,
        "machine": opaque("machine", machine),
        "session": opaque("session", provider, session) if session else None,
        "message": key,
        "identityBasis": basis,
        "timestamp": timestamp,
        "model": model,
        "tokens": counts,
    }


def _rank(record: Dict[str, Any]):
    # The larger count wins, as in the local Claude reader: a smaller one is an
    # earlier streaming snapshot. The rest only makes ties order-independent.
    return (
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
    chosen: Dict[tuple, Dict[str, Any]] = {}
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
        if not record.get("message"):
            unverifiable += 1
            continue
        key = (record["provider"], record["message"])
        previous = chosen.get(key)
        if previous is None:
            chosen[key] = record
            continue
        duplicates += 1
        if _rank(record) > _rank(previous):
            chosen[key] = record

    totals = {name: 0 for name in TOKEN_CLASSES}
    providers: Dict[str, int] = {}
    for record in chosen.values():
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
            "recordsCounted": len(chosen),
            "duplicatesRemoved": duplicates,
            "unverifiableExcluded": unverifiable,
        },
    }
