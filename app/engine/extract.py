"""Record extraction (design section 8, step 1): Id + parent field + key fields only."""
from collections.abc import Callable

from ..sf.client import SFClient, SFError
from .keys import Resolved, fields_needed
from .match import Rec

Log = Callable[[str], None]
Stop = Callable[[], None]


def name_field(desc: dict) -> str | None:
    return next((f["name"] for f in desc["fields"] if f.get("nameField")), None)


def build_record_soql(client: SFClient, step, strategies: list[Resolved], side: str, parent_step) -> tuple[str, str, str | None]:
    """Returns (select soql, count soql, name field)."""
    obj = step.object_api_name
    desc = client.describe(obj)
    fieldmap = {f["name"].lower() for f in desc["fields"]}
    nf = name_field(desc)

    wanted = ["Id"]
    if parent_step is not None:
        wanted.append(step.parent_field)
    if nf:
        wanted.append(nf)
    for s in strategies:
        wanted.extend(fields_needed(s, side))

    fields, seen = [], set()
    for f in wanted:
        if f.lower() in seen:
            continue
        seen.add(f.lower())
        if "." not in f and f.lower() not in fieldmap:
            raise SFError(f"{side} org: field {obj}.{f} does not exist or the user cannot read it")
        fields.append(f)

    where = []
    if (step.soql_filter or "").strip():
        where.append(f"({step.soql_filter.strip()})")
    if parent_step is not None:
        if parent_step.parent_step_id is None and parent_step.step_type == "RECORD":
            sub = f"SELECT Id FROM {parent_step.object_api_name}"
            if (parent_step.soql_filter or "").strip():
                sub += f" WHERE {parent_step.soql_filter.strip()}"
            where.append(f"{step.parent_field} IN ({sub})")
        else:
            where.append(f"{step.parent_field} != null")
    clause = (" WHERE " + " AND ".join(where)) if where else ""
    return f"SELECT {', '.join(fields)} FROM {obj}{clause}", f"SELECT COUNT() FROM {obj}{clause}", nf


def extract_records(
    client: SFClient,
    step,
    strategies: list[Resolved],
    side: str,
    parent_step,
    parent_ids: set | None,
    bulk_threshold: int,
    log: Log,
    stop: Stop,
) -> list[Rec]:
    soql, count_soql, nf = build_record_soql(client, step, strategies, side, parent_step)
    n = client.count(count_soql)
    use_bulk = n > bulk_threshold
    log(f"{side}: {step.object_api_name} — {n:,} rows via {'Bulk API 2.0' if use_bulk else 'REST'}")

    rows = None
    if use_bulk:
        try:
            rows = client.bulk_query(soql, stop)
            first = next(rows, None)
            rows = _chain(first, rows)
        except SFError as e:
            log(f"{side}: Bulk query not possible ({e}); falling back to REST")
            rows = None
    if rows is None:
        rows = client.query_all(soql)

    pf = step.parent_field.lower() if parent_step is not None else None
    nfl = nf.lower() if nf else None
    recs: list[Rec] = []
    for i, r in enumerate(rows):
        pid = r.get(pf) if pf else None
        if parent_ids is not None and pid not in parent_ids:
            continue
        label = r.get(nfl) if nfl else None
        recs.append(Rec(sf_id=r["id"], parent_id=pid, data=r, label=str(label) if label is not None else r["id"]))
        if i % 5000 == 0:
            stop()
    log(f"{side}: {len(recs):,} {step.object_api_name} records kept for matching")
    return recs


def _chain(first, rest):
    if first is not None:
        yield first
    yield from rest
