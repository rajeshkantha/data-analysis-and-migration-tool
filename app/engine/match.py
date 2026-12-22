"""Match engine (design sections 6.1-6.3).

Records are matched by the first strategy in the fallback chain that gives a unique match.
Child records are matched only inside a matched parent pair. A child that is missing under
its own parent but has a unique match under a *different* target parent is WRONG_PARENT:
it was migrated, but linked to the wrong record.
"""
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Optional

MATCHED = "MATCHED"
MISSING = "MISSING_IN_TARGET"
PARENT_MISSING = "PARENT_MISSING"
WRONG_PARENT = "WRONG_PARENT"
DUPLICATE = "DUPLICATE_IN_SOURCE"
AMBIGUOUS = "AMBIGUOUS_IN_TARGET"
KEY_EMPTY = "KEY_EMPTY"
EXTRA = "EXTRA_IN_TARGET"
LINK_MISSING = "FILE_EXISTS_LINK_MISSING"

ALL_STATUSES = [MATCHED, MISSING, LINK_MISSING, WRONG_PARENT, PARENT_MISSING, DUPLICATE, AMBIGUOUS, KEY_EMPTY, EXTRA]
GAP_STATUSES = [MISSING, LINK_MISSING, WRONG_PARENT, PARENT_MISSING, DUPLICATE, AMBIGUOUS, KEY_EMPTY]


@dataclass
class Rec:
    sf_id: str
    parent_id: Optional[str] = None
    data: dict = field(default_factory=dict)
    label: str = ""


@dataclass
class MatchRow:
    source_id: Optional[str]
    target_id: Optional[str]
    src_parent_id: Optional[str]
    tgt_parent_id: Optional[str]
    status: str
    strategy_used: str = ""
    match_key: str = ""
    label: str = ""
    src: Optional[Rec] = field(default=None, repr=False, compare=False)
    actual_parent_id: Optional[str] = None  # WRONG_PARENT: the parent the target record is linked to now


KeyFn = Callable[[object, dict, str, dict], Optional[str]]


def match_step(
    src: list[Rec],
    tgt: list[Rec],
    strategies: list,
    norm: dict,
    key_fn: KeyFn,
    parent_map: Optional[dict] = None,
    extra_in_target: bool = False,
    detect_wrong_parent: bool = False,
) -> list[MatchRow]:
    """parent_map: {source parent id: target parent id} for MATCHED parents, or None for a root step.

    For a child step `tgt` may contain records under any parent; only those under matched
    parents take part in normal matching, the rest are used for WRONG_PARENT detection.
    """
    rows: list[MatchRow] = []
    scoped = parent_map is not None

    pending: list[tuple[Rec, str]] = []
    for r in src:
        if scoped:
            tp = parent_map.get(r.parent_id)
            if tp is None:
                rows.append(MatchRow(r.sf_id, None, r.parent_id, None, PARENT_MISSING, label=r.label, src=r))
                continue
            pending.append((r, tp))
        else:
            pending.append((r, ""))

    valid_parents = set(parent_map.values()) if scoped else None
    tgt_scoped = [(t, t.parent_id if scoped else "") for t in tgt if not scoped or t.parent_id in valid_parents]
    used: set[int] = set()  # id() of target Recs already matched
    flags: dict[int, dict] = {}
    label_of = lambda res: getattr(res, "label", str(res))  # noqa: E731

    for res in strategies:
        if not pending:
            break
        tindex: dict[tuple, list[Rec]] = defaultdict(list)
        for t, scope in tgt_scoped:
            if id(t) in used:
                continue
            k = key_fn(res, t.data, "target", norm)
            if k is not None:
                tindex[(scope, k)].append(t)

        keys = [key_fn(res, r.data, "source", norm) for r, _ in pending]
        groups: dict[tuple, int] = defaultdict(int)
        for (r, scope), k in zip(pending, keys):
            if k is not None:
                groups[(scope, k)] += 1

        still: list[tuple[Rec, str]] = []
        for (r, scope), k in zip(pending, keys):
            f = flags.setdefault(id(r), {"keyed": False, "dup": False, "amb": False, "key": ""})
            if k is None:
                still.append((r, scope))
                continue
            f["keyed"] = True
            f["key"] = f["key"] or k
            if groups[(scope, k)] > 1:
                f["dup"] = True
                still.append((r, scope))
                continue
            cands = tindex.get((scope, k), [])
            if len(cands) == 1:
                t = cands[0]
                used.add(id(t))
                rows.append(MatchRow(r.sf_id, t.sf_id, r.parent_id, scope or None, MATCHED, label_of(res), k, r.label, r))
            else:
                if len(cands) > 1:
                    f["amb"] = True
                still.append((r, scope))
        pending = still

    if scoped and detect_wrong_parent and pending:
        pending = _wrong_parent_pass(pending, tgt, used, flags, strategies, norm, key_fn, rows, label_of)

    for r, scope in pending:
        f = flags.get(id(r), {"keyed": False, "dup": False, "amb": False, "key": ""})
        if f["amb"]:
            status = AMBIGUOUS
        elif f["dup"]:
            status = DUPLICATE
        elif f["keyed"]:
            status = MISSING
        else:
            status = KEY_EMPTY
        rows.append(MatchRow(r.sf_id, None, r.parent_id, scope or None, status, "", f["key"], r.label, r))

    if extra_in_target:
        for t, scope in tgt_scoped:
            if id(t) not in used:
                rows.append(MatchRow(None, t.sf_id, None, t.parent_id, EXTRA, label=t.label))
    return rows


def _wrong_parent_pass(pending, tgt, used, flags, strategies, norm, key_fn, rows, label_of):
    """Missing children whose key is unique among *all* unmatched target children of the object."""
    candidates = [(r, scope) for r, scope in pending
                  if flags.get(id(r), {}).get("keyed") and not flags[id(r)]["dup"] and not flags[id(r)]["amb"]]
    if not candidates:
        return pending
    resolved: set[int] = set()
    for res in strategies:
        todo = [(r, scope) for r, scope in candidates if id(r) not in resolved]
        if not todo:
            break
        index: dict[str, list[Rec]] = defaultdict(list)
        for t in tgt:
            if id(t) in used:
                continue
            k = key_fn(res, t.data, "target", norm)
            if k is not None:
                index[k].append(t)
        keys = [key_fn(res, r.data, "source", norm) for r, _ in todo]
        counts: dict[str, int] = defaultdict(int)
        for k in keys:
            if k is not None:
                counts[k] += 1
        for (r, scope), k in zip(todo, keys):
            if k is None or counts[k] > 1:
                continue
            cands = [t for t in index.get(k, []) if id(t) not in used]
            if len(cands) == 1 and cands[0].parent_id != scope:
                t = cands[0]
                used.add(id(t))
                resolved.add(id(r))
                rows.append(MatchRow(r.sf_id, t.sf_id, r.parent_id, scope, WRONG_PARENT, label_of(res), k,
                                     r.label, r, actual_parent_id=t.parent_id))
    return [(r, scope) for r, scope in pending if id(r) not in resolved]


def summarize(rows: list[MatchRow]) -> dict:
    c: dict[str, int] = defaultdict(int)
    for r in rows:
        c[r.status] += 1
    return {
        "matched": c[MATCHED],
        "missing": c[MISSING],
        "parent_missing": c[PARENT_MISSING],
        "dup_source": c[DUPLICATE],
        "ambiguous_target": c[AMBIGUOUS],
        "key_empty": c[KEY_EMPTY],
        "extra_target": c[EXTRA],
        "link_missing": c[LINK_MISSING],
        "wrong_parent": c[WRONG_PARENT],
    }
