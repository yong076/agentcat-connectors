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
_MODEL_RE = re.compile(r"[A-Za-z0-9<][A-Za-z0-9._:<>\[\]-]{0,63}")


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
    request: Optional[str] = None,
    ids: Iterable[str] = (),
    event: Optional[List[Any]] = None,
    timestamp: Optional[str],
    model: str,
    tokens: Dict[str, int],
    anchored: int = 2,
) -> Dict[str, Any]:
    """Build one record from raw identifiers, hashing every one of them.

    ``request`` names one provider request: two different ones are never the
    same usage. ``ids`` are other ids of the message, preferred first. ``event`` is
    what identifies a turn when the provider gives no id. With neither, a copy is
    still recognised by (session, timestamp, model, counts); without session or
    timestamp too, the record is ``unverifiable`` and is never summed.
    ``anchored`` says what the counts were measured from: 2 the turn's own
    counts or an earlier running total, 1 a total rebuilt from turn counts, 0
    nothing, so they may include earlier, unseen turns.
    """
    counts = {name: max(0, int(tokens.get(name) or 0)) for name in TOKEN_CLASSES}
    model = model if isinstance(model, str) and _MODEL_RE.fullmatch(model) else "unknown"
    keys = [opaque("message", provider, value) for value in ids if value]
    request_key = opaque("request", provider, request) if request else None
    if request_key:
        keys.insert(0, request_key)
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
        "request": request_key,
        "message": keys[0] if keys else None,
        "aliases": keys[1:],
        "identityBasis": basis,
        "anchored": int(anchored),
        "timestamp": timestamp,
        "model": model,
        "tokens": counts,
    }


def _rank(record: Dict[str, Any]):
    # A count measured from a known baseline beats one that may carry lost
    # history. Then the larger wins, as in the local Claude reader: a smaller one
    # is an earlier streaming snapshot. The rest makes ties order-independent.
    # Between two rebuilt totals the smaller count wins: it saw more history.
    anchored, total = record.get("anchored", 2), sum(record["tokens"].values())
    return (
        anchored,
        -total if anchored == 1 else total,
        record.get("timestamp") or "",
        record.get("model") or "",
        json.dumps(record, sort_keys=True),
    )


def _keys(record: Dict[str, Any]):
    return [(record["provider"], key) for key in [record["message"], *record.get("aliases", [])]]


def _count_once(records: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """One record per identity, whatever order they arrive in.

    Records that name their request are grouped by it alone, so two requests
    stay two even when they share a message id. A record without a request then
    joins the request it shares another id with, or groups with its own kind.
    """
    requests: Dict[tuple, Dict[str, Any]] = {}
    claimed: Dict[tuple, set] = {}
    loose: List[Dict[str, Any]] = []
    for record in records:
        if not record.get("request"):
            loose.append(record)
            continue
        group = (record["provider"], record["request"])
        if group not in requests or _rank(record) > _rank(requests[group]):
            requests[group] = record
        for key in _keys(record):
            claimed.setdefault(key, set()).add(group)

    # Attach to requests, narrowing by every id the record states. A record that
    # joins one passes its other ids on, so repeat until nothing more attaches.
    while True:
        hits = [(record, [claimed[key] for key in _keys(record) if key in claimed]) for record in loose]
        loose = [record for record, sets in hits if not sets]
        attached = [(record, sets) for record, sets in hits if sets]
        if not attached:
            break
        learned: Dict[tuple, set] = {}
        for record, sets in attached:
            matches = set.intersection(*sets)
            # With several candidates it is a copy of one of them: not counted,
            # but its other ids still lead to them.
            if len(matches) == 1:
                group = next(iter(matches))
                if _rank(record) > _rank(requests[group]):
                    requests[group] = record
            for key in _keys(record):
                if key not in claimed:
                    learned.setdefault(key, set()).update(matches or set.union(*sets))
        claimed.update(learned)

    parent: Dict[tuple, tuple] = {}

    def find(key):
        while parent.setdefault(key, key) != key:
            parent[key] = parent[parent[key]]
            key = parent[key]
        return key

    for record in loose:
        first, *rest = _keys(record)
        for key in rest:
            parent[find(key)] = find(first)
    components: Dict[tuple, List[Dict[str, Any]]] = {}
    for record in loose:
        components.setdefault(find(_keys(record)[0]), []).append(record)
    return list(requests.values()) + [max(members, key=_rank) for members in components.values()]


def merge(records: Iterable[Dict[str, Any]]) -> Dict[str, Any]:
    """Sum records from any number of machines, counting each identity once.

    The result states what was read (``coverage``). ``billedAmount`` is always
    null: local logs measure tokens, not invoices.
    """
    identified: List[Dict[str, Any]] = []
    seen_on: Dict[str, Dict[str, set]] = {}
    bases = {"provider_id": 0, "fingerprint": 0, "unverifiable": 0}
    read = unverifiable = 0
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
        if record.get("message"):
            identified.append(record)
        else:
            unverifiable += 1
    counted = _count_once(identified)
    duplicates = len(identified) - len(counted)

    totals = {name: 0 for name in TOKEN_CLASSES}
    providers: Dict[str, int] = {}
    for record in counted:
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
            "recordsCounted": len(counted),
            "identityBasis": bases,
            "duplicatesRemoved": duplicates,
            "unverifiableExcluded": unverifiable,
        },
    }
