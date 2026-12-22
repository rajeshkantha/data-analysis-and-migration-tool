"""Report queries and exports (design section 9)."""
import csv
import re
from pathlib import Path

from openpyxl import Workbook
from sqlmodel import Session, select

from ..config import settings
from ..models import Run, StepResult
from .keys import display_key
from .match import EXTRA, GAP_STATUSES, MATCHED
from .rundb import RunDB

COUNT_FIELDS = [
    ("source_count", "Source"),
    ("target_count", "Target"),
    ("matched", "Matched"),
    ("missing", "Missing"),
    ("link_missing", "Link missing"),
    ("wrong_parent", "Wrong parent"),
    ("parent_missing", "Parent missing"),
    ("dup_source", "Duplicate in source"),
    ("ambiguous_target", "Ambiguous in target"),
    ("key_empty", "Key empty"),
    ("extra_target", "Extra in target"),
]


def slug(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9]+", "_", text).strip("_").lower() or "step"


def step_results(session: Session, run_id: int) -> dict[int, StepResult]:
    return {sr.step_id: sr for sr in session.exec(select(StepResult).where(StepResult.run_id == run_id)).all()}


def previous_run(session: Session, run: Run) -> Run | None:
    return session.exec(
        select(Run)
        .where(Run.pipeline_id == run.pipeline_id, Run.id < run.id, Run.status == "COMPLETED")
        .order_by(Run.id.desc())
    ).first()


def compare(session: Session, run: Run) -> dict:
    prev = previous_run(session, run)
    if prev is None:
        return {}
    now, before = step_results(session, run.id), step_results(session, prev.id)
    out = {"run_id": prev.id, "steps": {}}
    for step_id, sr in now.items():
        old = before.get(step_id)
        if old is None:
            continue
        out["steps"][step_id] = {f: getattr(sr, f) - getattr(old, f) for f, _ in COUNT_FIELDS}
    return out


def records(rdb: RunDB, step_id: int, status: str | None, q: str | None, limit: int, offset: int) -> tuple[int, list[dict]]:
    where = ["step_id = ?"]
    params: list = [step_id]
    if status == "GAPS":
        where.append(f"status IN ({','.join('?' * len(GAP_STATUSES))})")
        params.extend(GAP_STATUSES)
    elif status:
        where.append("status = ?")
        params.append(status)
    if q:
        where.append("(label LIKE ? OR source_id LIKE ? OR target_id LIKE ? OR match_key LIKE ?)")
        like = f"%{q}%"
        params.extend([like, like, like, like])
    clause = " AND ".join(where)
    with rdb.connect() as c:
        total = c.execute(f"SELECT COUNT(*) FROM record_match WHERE {clause}", params).fetchone()[0]
        rows = c.execute(
            f"SELECT source_id, target_id, src_parent_id, tgt_parent_id, status, strategy_used, match_key, label, actual_parent_id "
            f"FROM record_match WHERE {clause} ORDER BY label, source_id LIMIT ? OFFSET ?",
            params + [limit, offset],
        ).fetchall()
    keys = ["source_id", "target_id", "src_parent_id", "tgt_parent_id", "status", "strategy_used", "match_key", "label",
            "actual_parent_id"]
    out = []
    for r in rows:
        d = dict(zip(keys, r))
        d["match_key"] = display_key(d["match_key"])
        out.append(d)
    return total, out


def drilldown(rdb: RunDB, root_step_id: int, child_step_ids: list[int], gaps_only: bool, q: str | None,
              limit: int, offset: int) -> tuple[int, list[dict]]:
    with rdb.connect() as c:
        aggs = {}
        for sid in child_step_ids:
            aggs[sid] = {
                row[0]: (row[1], row[2] or 0)
                for row in c.execute(
                    "SELECT src_parent_id, COUNT(*), SUM(status = ?) FROM record_match "
                    "WHERE step_id = ? AND source_id IS NOT NULL GROUP BY src_parent_id",
                    (MATCHED, sid),
                )
            }
        roots = c.execute(
            "SELECT source_id, target_id, status, label FROM record_match "
            "WHERE step_id = ? AND source_id IS NOT NULL ORDER BY label, source_id",
            (root_step_id,),
        ).fetchall()
    out = []
    ql = (q or "").lower()
    for sid, tid, status, label in roots:
        cells = []
        has_gap = status != MATCHED
        for child in child_step_ids:
            total, matched = aggs[child].get(sid, (0, 0))
            cells.append({"total": total, "matched": matched, "gap": total - matched})
            if total != matched:
                has_gap = True
        if gaps_only and not has_gap:
            continue
        if ql and ql not in (label or "").lower() and ql not in sid.lower():
            continue
        out.append({"source_id": sid, "target_id": tid, "status": status, "label": label, "cells": cells})
    return len(out), out[offset : offset + limit]


# -- exports ---------------------------------------------------------------------
def export_dir(run_id: int) -> Path:
    d = settings.exports_dir / f"run_{run_id}"
    d.mkdir(parents=True, exist_ok=True)
    return d


def write_gaps_csv(rdb: RunDB, run_id: int, step) -> Path:
    path = export_dir(run_id) / f"gaps_{slug(step.name or step.object_api_name)}.csv"
    with rdb.connect() as c, path.open("w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(["source_id", "label", "key", "status", "parent_source_id", "parent_target_id", "existing_target_id",
                    "existing_target_parent_id"])
        cur = c.execute(
            f"SELECT source_id, label, match_key, status, src_parent_id, tgt_parent_id, target_id, actual_parent_id "
            f"FROM record_match "
            f"WHERE step_id = ? AND status IN ({','.join('?' * len(GAP_STATUSES))}) ORDER BY label",
            [step.id, *GAP_STATUSES],
        )
        for r in cur:
            w.writerow([r[0], r[1], display_key(r[2]), r[3], r[4], r[5], r[6], r[7]])
    return path


def write_matches_csv(rdb: RunDB, run_id: int, step) -> Path:
    path = export_dir(run_id) / f"matches_{slug(step.name or step.object_api_name)}.csv"
    with rdb.connect() as c, path.open("w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(["source_id", "target_id", "label", "strategy", "key", "parent_source_id", "parent_target_id"])
        for r in c.execute(
            "SELECT source_id, target_id, label, strategy_used, match_key, src_parent_id, tgt_parent_id "
            "FROM record_match WHERE step_id = ? AND status = ? ORDER BY label",
            (step.id, MATCHED),
        ):
            w.writerow([r[0], r[1], r[2], r[3], display_key(r[4]), r[5], r[6]])
    return path


def write_xlsx(rdb: RunDB, run: Run, steps: list, results: dict[int, StepResult]) -> Path:
    path = export_dir(run.id) / f"report_run_{run.id}.xlsx"
    wb = Workbook(write_only=True)
    ws = wb.create_sheet("Summary")
    ws.append(["Step", "Object", "Type"] + [label for _, label in COUNT_FIELDS])
    for st in steps:
        sr = results.get(st.id)
        ws.append([st.name, st.object_api_name, st.step_type] + [getattr(sr, f, 0) if sr else 0 for f, _ in COUNT_FIELDS])
    used = {"Summary"}
    max_rows = 1_048_000
    for st in steps:
        title = (re.sub(r"[\[\]\*\?/\\:]", "", f"{st.seq} {st.name or st.object_api_name}") or f"Step {st.seq}")[:31]
        while title in used:
            title = title[:28] + f"_{st.seq}"
        used.add(title)
        sheet = wb.create_sheet(title)
        sheet.append(["Source Id", "Label", "Status", "Target Id", "Strategy", "Key", "Parent source Id", "Parent target Id"])
        with rdb.connect() as c:
            for i, r in enumerate(c.execute(
                "SELECT source_id, label, status, target_id, strategy_used, match_key, src_parent_id, tgt_parent_id "
                "FROM record_match WHERE step_id = ? ORDER BY status != ?, label",
                (st.id, EXTRA),
            )):
                if i >= max_rows:
                    break
                sheet.append([r[0], r[1], r[2], r[3], r[4], display_key(r[5]), r[6], r[7]])
    wb.save(path)
    return path
