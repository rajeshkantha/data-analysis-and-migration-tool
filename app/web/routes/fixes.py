"""Phase 2: plan, review, apply and roll back fixes from an analysis run."""
import csv
import io
import json
from pathlib import Path

from fastapi import APIRouter, Depends, Request
from fastapi.responses import StreamingResponse
from sqlmodel import Session, select

from ...db import get_session
from ...engine.fixapply import ACTIVE, cancel_fix, fixes_dir, start_apply, start_plan, start_rollback
from ...engine.fixdb import FixDB
from ...engine.fixplan import ACTION_LABELS, ACTION_TYPES, APPLY_ORDER, DEFAULT_FIX_OPTIONS
from ...models import FixRun, Pipeline, Project, Run
from ...services.orgs import connections, write_connection
from ...services.pipelines import ordered_steps
from .. import get_or_404, redirect, templates

router = APIRouter()
PAGE_SIZE = 50
ACTION_STATUSES = ["PLANNED", "DONE", "ERROR", "SKIPPED", "MANUAL", "ROLLED_BACK", "ROLLBACK_ERROR"]


def _ctx(session: Session, fx: FixRun) -> dict:
    pipeline = session.get(Pipeline, fx.pipeline_id)
    steps = ordered_steps(session, pipeline.id)
    fdb = FixDB(fx.db_path) if fx.db_path and Path(fx.db_path).exists() else None
    summary: dict = {}
    totals: dict = {}
    if fdb:
        for r in fdb.summary():
            summary.setdefault((r["step_id"], r["action_type"]), {})[r["status"]] = r["n"]
            totals.setdefault(r["action_type"], {}).setdefault(r["status"], 0)
            totals[r["action_type"]][r["status"]] += r["n"]
    writer, problem = write_connection(session, pipeline.project_id)
    return {
        "fx": fx,
        "pipeline": pipeline,
        "project": session.get(Project, pipeline.project_id),
        "analysis": session.get(Run, fx.analysis_run_id),
        "steps": steps,
        "steps_by_id": {s.id: s for s in steps},
        "summary": summary,
        "totals": totals,
        "options": {**DEFAULT_FIX_OPTIONS, **json.loads(fx.options or "{}")},
        "applied_types": json.loads(fx.applied_types or "[]"),
        "ACTION_TYPES": ACTION_TYPES,
        "APPLY_ORDER": APPLY_ORDER,
        "ACTION_LABELS": ACTION_LABELS,
        "writer": writer,
        "writer_problem": problem,
        "active": fx.status in ACTIVE,
        "planned_left": fdb.count("status IN ('PLANNED','ERROR')") if fdb else 0,
        "done_count": fdb.count("status = 'DONE'") if fdb else 0,
        "error_count": fdb.count("status = 'ERROR'") if fdb else 0,
    }


@router.get("/runs/{rid}/fixes/new")
def new_fix(rid: int, request: Request, session: Session = Depends(get_session)):
    run = get_or_404(session, Run, rid)
    pipeline = session.get(Pipeline, run.pipeline_id)
    if run.status != "COMPLETED":
        return redirect(f"/runs/{rid}", err="Fixes can be planned only from a completed analysis run.")
    latest = session.exec(
        select(Run).where(Run.pipeline_id == pipeline.id, Run.status == "COMPLETED").order_by(Run.id.desc())
    ).first()
    writer, problem = write_connection(session, pipeline.project_id)
    return templates.TemplateResponse(request, "fix_new.html", {
        "run": run, "pipeline": pipeline, "project": session.get(Project, pipeline.project_id),
        "options": DEFAULT_FIX_OPTIONS, "latest": latest, "writer": writer, "writer_problem": problem,
    })


@router.post("/runs/{rid}/fixes")
async def create_fix(rid: int, request: Request, session: Session = Depends(get_session)):
    run = get_or_404(session, Run, rid)
    if run.status != "COMPLETED":
        return redirect(f"/runs/{rid}", err="Fixes can be planned only from a completed analysis run.")
    pipeline = session.get(Pipeline, run.pipeline_id)
    form = await request.form()
    opts = {k: bool(form.get(k)) for k, v in DEFAULT_FIX_OPTIONS.items() if isinstance(v, bool)}
    opts["attachments_as_files"] = form.get("attachments_as_files") if form.get("attachments_as_files") in ("auto", "always", "never") else "auto"
    opts["exclude_fields"] = (form.get("exclude_fields") or "").strip()
    target = connections(session, pipeline.project_id).get("TARGET")
    fx = FixRun(analysis_run_id=rid, pipeline_id=pipeline.id, options=json.dumps(opts),
                target_org_id=target.org_id if target else "", target_org_name=target.org_name if target else "")
    session.add(fx)
    session.commit()
    session.refresh(fx)
    fx.db_path = str(fixes_dir() / f"fix_{fx.id}.db")
    session.add(fx)
    session.commit()
    start_plan(fx.id)
    return redirect(f"/fixes/{fx.id}")


@router.get("/fixes/{fid}")
def fix_page(fid: int, request: Request, type: str = "", status: str = "", step: str = "", page: int = 1,
             session: Session = Depends(get_session)):
    fx = get_or_404(session, FixRun, fid)
    ctx = _ctx(session, fx)
    where, params = ["1=1"], []
    if type:
        where.append("action_type = ?")
        params.append(type)
    if status:
        where.append("status = ?")
        params.append(status)
    if step:
        where.append("step_id = ?")
        params.append(int(step))
    page = max(page, 1)
    rows, total = [], 0
    if fx.db_path and Path(fx.db_path).exists() and fx.status not in ("PLANNING",):
        fdb = FixDB(fx.db_path)
        clause = " AND ".join(where)
        total = fdb.count(clause, tuple(params))
        rows = fdb.fetch(clause, tuple(params), limit=PAGE_SIZE, offset=(page - 1) * PAGE_SIZE)
    ctx.update(rows=rows, total=total, page=page, page_size=PAGE_SIZE, f_type=type, f_status=status, f_step=step,
               ACTION_STATUSES=ACTION_STATUSES)
    return templates.TemplateResponse(request, "fix.html", ctx)


@router.get("/fixes/{fid}/progress")
def fix_progress(fid: int, request: Request, session: Session = Depends(get_session)):
    fx = get_or_404(session, FixRun, fid)
    return templates.TemplateResponse(request, "_fix_progress.html", _ctx(session, fx))


@router.get("/fixes/{fid}/plan.csv")
def plan_csv(fid: int, session: Session = Depends(get_session)):
    fx = get_or_404(session, FixRun, fid)
    steps = {s.id: s for s in ordered_steps(session, fx.pipeline_id)}
    fdb = FixDB(fx.db_path)

    def gen():
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(["seq", "step", "action", "status", "object", "label", "source_id", "target_id",
                    "source_parent_id", "target_parent_id", "analysis_status", "result_id", "error", "note", "values"])
        yield "﻿" + buf.getvalue()
        offset = 0
        while True:
            chunk = fdb.fetch(limit=5000, offset=offset)
            if not chunk:
                return
            buf = io.StringIO()
            w = csv.writer(buf)
            for a in chunk:
                st = steps.get(a["step_id"])
                w.writerow([a["seq"], st.name if st else a["step_id"], a["action_type"], a["status"], a["object_name"],
                            a["label"], a["source_id"], a["target_id"], a["src_parent_id"], a["target_parent_id"],
                            a["analysis_status"], a["result_id"], a["error"], a["note"],
                            json.dumps(a["payload"], ensure_ascii=False) if a["payload"] else ""])
            yield buf.getvalue()
            offset += len(chunk)

    return StreamingResponse(gen(), media_type="text/csv",
                             headers={"Content-Disposition": f'attachment; filename="fix_{fid}_plan.csv"'})


@router.post("/fixes/{fid}/apply")
async def apply(fid: int, request: Request, session: Session = Depends(get_session)):
    fx = get_or_404(session, FixRun, fid)
    if fx.status not in ("PLANNED", "APPLIED", "FAILED", "CANCELLED") or not fx.planned_at:
        return redirect(f"/fixes/{fid}", err="This fix cannot be applied in its current state.")
    form = await request.form()
    types = [t for t in APPLY_ORDER if form.get(f"type_{t}")]
    if not types:
        return redirect(f"/fixes/{fid}", err="Choose at least one kind of fix to apply.")
    if not form.get("confirm"):
        return redirect(f"/fixes/{fid}", err="Tick the confirmation box to apply changes to the target org.")
    pipeline = session.get(Pipeline, fx.pipeline_id)
    writer, problem = write_connection(session, pipeline.project_id)
    if problem:
        return redirect(f"/fixes/{fid}", err=f"Cannot apply: {problem}")
    if writer.org_id[:15] != (fx.target_org_id or "")[:15]:
        return redirect(f"/fixes/{fid}", err="The target org connection changed since this fix was planned. Plan again.")
    if writer.is_sandbox is not True and (form.get("org_name") or "").strip() != (writer.org_name or "").strip():
        return redirect(f"/fixes/{fid}", err=f"This is a production org. Type its name exactly ({writer.org_name}) to apply.")
    fx.status = "APPLYING"
    session.add(fx)
    session.commit()
    start_apply(fid, types)
    return redirect(f"/fixes/{fid}", msg="Applying the fixes to the target org…")


@router.post("/fixes/{fid}/retry-errors")
def retry_errors(fid: int, session: Session = Depends(get_session)):
    fx = get_or_404(session, FixRun, fid)
    if fx.status in ACTIVE:
        return redirect(f"/fixes/{fid}", err="Wait until the current job finishes.")
    n = FixDB(fx.db_path).reset_errors()
    return redirect(f"/fixes/{fid}", msg=f"{n:,} failed actions are planned again. Apply to retry them.")


@router.post("/fixes/{fid}/cancel")
def cancel(fid: int, session: Session = Depends(get_session)):
    get_or_404(session, FixRun, fid)
    cancel_fix(fid)
    return redirect(f"/fixes/{fid}", msg="Stopping at the next checkpoint…")


@router.post("/fixes/{fid}/rollback")
async def rollback(fid: int, request: Request, session: Session = Depends(get_session)):
    fx = get_or_404(session, FixRun, fid)
    form = await request.form()
    if fx.status in ACTIVE:
        return redirect(f"/fixes/{fid}", err="Wait until the current job finishes.")
    if not form.get("confirm"):
        return redirect(f"/fixes/{fid}", err="Tick the confirmation box to roll back.")
    if FixDB(fx.db_path).count("status = 'DONE'") == 0:
        return redirect(f"/fixes/{fid}", err="Nothing has been applied, so there is nothing to roll back.")
    fx.status = "ROLLING_BACK"
    session.add(fx)
    session.commit()
    start_rollback(fid)
    return redirect(f"/fixes/{fid}", msg="Rolling back…")


@router.post("/fixes/{fid}/delete")
def delete(fid: int, session: Session = Depends(get_session)):
    fx = get_or_404(session, FixRun, fid)
    if fx.status in ACTIVE:
        return redirect(f"/fixes/{fid}", err="Wait until the current job finishes.")
    if fx.db_path and Path(fx.db_path).exists() and FixDB(fx.db_path).count("status = 'DONE'"):
        return redirect(f"/fixes/{fid}", err="This fix has applied changes. Roll it back first, or keep it as the audit record.")
    plid = fx.pipeline_id
    if fx.db_path:
        Path(fx.db_path).unlink(missing_ok=True)
    session.delete(fx)
    session.commit()
    return redirect(f"/pipelines/{plid}", msg=f"Fix #{fid} deleted.")
