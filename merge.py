"""Merge the app's state with the server's, without losing records.

Three-way when the client sends the state of its last successful sync (base):
a record missing on one side and unchanged on the other was deleted. Without a
base nothing is ever deleted: the result is the union of both sides.
"""

import json
import time

COLLECTIONS = ("tragitti", "rifornimenti", "restituzioni", "spese")
DRIVER = "Luca"


def _number(value):
    if isinstance(value, str):
        try:
            value = float(value.strip().replace(",", "."))
        except ValueError:
            return value
    return round(float(value), 6) if isinstance(value, (int, float)) else 0.0


def _core(collection, record):
    """What makes two records the same entry, whatever their representation."""
    if collection == "tragitti":
        people = record.get("partecipanti") or record.get("personeNomi") or [DRIVER]
        values = [record.get("data"), _number(record.get("km")), _number(record.get("consumo")),
                  sorted(map(str, people)), _number(record.get("costiAgg"))]
    elif collection == "rifornimenti":
        values = [record.get("data"), _number(record.get("importo")), _number(record.get("costo"))]
    elif collection == "restituzioni" and isinstance(record.get("dettaglio"), dict):
        values = [record.get("data"), {p: _number(v) for p, v in record["dettaglio"].items()}]
    else:
        values = {k: v for k, v in record.items() if k != "id"}
    return json.dumps(values, sort_keys=True, default=str)


def _key(record):
    value = record.get("id")
    return None if value in (None, "", 0) else str(value)


def _records(state, collection):
    items = state.get(collection) if isinstance(state, dict) else None
    return [i for i in items if isinstance(i, dict)] if isinstance(items, list) else None


def _merge_collection(collection, base, local, remote):
    """Return (records, conflicts). Conflicting versions are both kept."""
    core = lambda r: _core(collection, r)
    before = {_key(r): core(r) for r in base or [] if _key(r)}
    local_ids = {_key(r) for r in local} - {None}
    remote_ids = {_key(r) for r in remote} - {None}
    free = list(range(len(remote)))
    pairs = {}

    def pair(matches):
        for i, mine in enumerate(local):
            if i in pairs:
                continue
            for j in free:
                if matches(mine, remote[j]):
                    pairs[i] = j
                    free.remove(j)
                    break

    pair(lambda a, b: _key(a) == _key(b) and core(a) == core(b))
    # Equal entries under different ids are one entry only if the ids are
    # missing or clash. Two identical trips with distinct ids are two trips.
    pair(lambda a, b: core(a) == core(b) and (
        _key(a) is None or _key(b) is None or _key(a) in remote_ids or _key(b) in local_ids))
    pair(lambda a, b: _key(a) is not None and _key(a) == _key(b))

    merged, extra, conflicts = {}, [], 0
    for i, mine in enumerate(local):
        if i not in pairs:
            key = _key(mine)
            if not (key not in remote_ids and before.get(key) == core(mine)):
                extra.append(dict(mine))
            continue
        theirs = remote[pairs[i]]
        old = before.get(_key(mine))
        if core(mine) == core(theirs):
            merged[pairs[i]] = {**theirs, **mine}
        elif old == core(mine):
            merged[pairs[i]] = dict(theirs)
        elif old == core(theirs):
            merged[pairs[i]] = {**theirs, **mine}
        else:
            conflicts += 1
            merged[pairs[i]] = dict(mine)
            copy = {**theirs, "id": None}
            if collection == "tragitti":
                copy["daRivedere"] = True
            extra.append(copy)
    for j in free:
        key = _key(remote[j])
        if not (key not in local_ids and before.get(key) == core(remote[j])):
            merged[j] = dict(remote[j])
    return [merged[j] for j in sorted(merged)] + extra, conflicts


def _unique_ids(records):
    numbers = [r["id"] for r in records if isinstance(r.get("id"), int)]
    fresh = max([int(time.time() * 1000), *numbers])
    seen = set()
    for record in records:
        if _key(record) is None or _key(record) in seen:
            fresh += 1
            record["id"] = fresh
        seen.add(_key(record))


def merge_states(base, local, remote):
    """Return (merged_state, conflicts). base is None on a first sync."""
    merged, conflicts = {}, 0
    for collection in COLLECTIONS:
        theirs = _records(remote, collection) or []
        mine = _records(local, collection)
        if mine is None:  # the client does not send it: leave it alone
            records = [dict(r) for r in theirs]
        else:
            records, found = _merge_collection(collection, _records(base, collection), mine, theirs)
            conflicts += found
        _unique_ids(records)
        merged[collection] = records

    mine = local.get("persone") or []
    theirs = remote.get("persone") or []
    old = set((base or {}).get("persone") or [])
    people = [p for p in dict.fromkeys([*mine, *theirs])
              if p not in old or (p in mine and p in theirs)]
    if DRIVER not in people:
        people.insert(0, DRIVER)
    return {"persone": people, **merged}, conflicts
