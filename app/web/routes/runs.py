from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse
from sqlmodel import Session

from ...config import settings
from ...db import get_session
from ...engine import report
from ...engine.match import ALL_STATUSES
from ...engine.rundb import RunDB
from ...engine.runner import cancel_run, create_run, start_run
from ...models import Pipeline, PipelineStep, Project, Run
from ...services.pipelines import delete_run, ordered_steps, validate_pipeline
from .. import get_or_404, redirect, templates

router = APIRouter()
PAGE_SIZE = 50


def _ctx(session: Session, run: Run) -> dict:
    pipeline = session.get(Pipeline, run.pipeline_id)
    steps = ordered_steps(session, pipeline.id)
    return {
        "run": run,
        "pipeline": pipeline,
        "project": session.get(Project, pipeline.project_id),
        "steps": steps,
        "results": report.step_results(session, run.id),
    }


def _rdb(run: Run) -> RunDB:
    if not run.run_db_path:
        raise HTTPException(404, "This run has no data yet.")
    return RunDB(run.run_db_path)


@router.post("/pipelines/{plid}/runs")
def start(plid: int, session: Session = Depends(get_session)):
    pipeline = get_or_404(session, Pipeline, plid)
    problems = validate_pipeline(session, pipeline)
    if problems:
        return redirect(f"/pipelines/{plid}", err="Cannot start the run: " + " ".join(problems))
    run = create_run(session, plid)
    start_run(run.id)
    return redirect(f"/runs/{run.id}")


@router.get("/runs/{rid}")
def run_page(rid: int, request: Request, session: Session = Depends(get_session)):
    run = get_or_404(session, Run, rid)
    return templates.TemplateResponse(request, "run.html", _ctx(session, run))


@router.get("/runs/{rid}/progress")
def run_progress(rid: int, request: Request, session: Session = Depends(get_session)):
    run = get_or_404(session, Run, rid)
    return templates.TemplateResponse(request, "_run_progress.html", _ctx(session, run))


@router.post("/runs/{rid}/cancel")
def cancel(rid: int, session: Session = Depends(get_session)):
    get_or_404(session, Run, rid)
    cancel_run(rid)
    return redirect(f"/runs/{rid}", msg="Cancelling… the run stops at the next checkpoint.")


@router.post("/runs/{rid}/resume")
def resume(rid: int, session: Session = Depends(get_session)):
    run = get_or_404(session, Run, rid)
    if run.status not in ("FAILED", "CANCELLED"):
        return redirect(f"/runs/{rid}", err="Only failed or cancelled runs can be resumed.")
    problems = validate_pipeline(session, session.get(Pipeline, run.pipeline_id))
    if problems:
        return redirect(f"/runs/{rid}", err="Cannot resume: " + " ".join(problems))
    run.status = "PENDING"
    session.add(run)
    session.commit()
    start_run(rid, resume=True)
    return redirect(f"/runs/{rid}", msg="Resuming from the first step that did not complete.")


@router.post("/runs/{rid}/delete")
def delete(rid: int, session: Session = Depends(get_session)):
    run = get_or_404(session, Run, rid)
    if run.status in ("PENDING", "RUNNING"):
        return redirect(f"/runs/{rid}", err="Cancel the run before deleting it.")
    plid = run.pipeline_id
    delete_run(session, run)
    return redirect(f"/pipelines/{plid}", msg=f"Run #{rid} deleted.")


@router.get("/runs/{rid}/report")
def report_page(rid: int, request: Request, gaps: int = 1, q: str = "", page: int = 1,
                session: Session = Depends(get_session)):
    run = get_or_404(session, Run, rid)
    ctx = _ctx(session, run)
    steps = ctx["steps"]
    roots = [s for s in steps if s.parent_step_id is None and s.step_type == "RECORD"]
    root = roots[0] if roots else None
    children = [s for s in steps if root and s.parent_step_id == root.id]
    total, rows = 0, []
    if root and run.run_db_path and ctx["results"].get(root.id):
        total, rows = report.drilldown(_rdb(run), root.id, [c.id for c in children], bool(gaps), q or None,
                                       PAGE_SIZE, (max(page, 1) - 1) * PAGE_SIZE)
    ctx.update(
        root=root, children=children, rows=rows, total=total, page=max(page, 1), page_size=PAGE_SIZE,
        gaps=gaps, q=q, comparison=report.compare(session, run), count_fields=report.COUNT_FIELDS,
    )
    return templates.TemplateResponse(request, "report.html", ctx)


@router.get("/runs/{rid}/steps/{sid}")
def step_records(rid: int, sid: int, request: Request, status: str = "", q: str = "", page: int = 1,
                 session: Session = Depends(get_session)):
    run = get_or_404(session, Run, rid)
    step = get_or_404(session, PipelineStep, sid)
    ctx = _ctx(session, run)
    total, rows = report.records(_rdb(run), sid, status or None, q or None, PAGE_SIZE, (max(page, 1) - 1) * PAGE_SIZE)
    ctx.update(step=step, rows=rows, total=total, page=max(page, 1), page_size=PAGE_SIZE, status=status, q=q,
               statuses=ALL_STATUSES)
    return templates.TemplateResponse(request, "records.html", ctx)


@router.get("/runs/{rid}/export/{kind}/{sid}")
def export_step(rid: int, kind: str, sid: int, session: Session = Depends(get_session)):
    run = get_or_404(session, Run, rid)
    step = get_or_404(session, PipelineStep, sid)
    if kind == "gaps":
        path = report.write_gaps_csv(_rdb(run), rid, step)
    elif kind == "matches":
        path = report.write_matches_csv(_rdb(run), rid, step)
    else:
        raise HTTPException(404)
    return FileResponse(path, filename=path.name, media_type="text/csv")


@router.get("/runs/{rid}/export.xlsx")
def export_xlsx(rid: int, session: Session = Depends(get_session)):
    run = get_or_404(session, Run, rid)
    ctx = _ctx(session, run)
    path = report.write_xlsx(_rdb(run), run, ctx["steps"], ctx["results"])
    return FileResponse(path, filename=path.name,
                        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
