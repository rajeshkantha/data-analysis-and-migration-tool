import json

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import JSONResponse
from sqlmodel import Session, select

from ...db import get_session
from ...engine.keys import DEFAULT_NORMALISATION, check_field, parse_strategies
from ...models import FixRun, Pipeline, PipelineStep, Project, Run, utcnow
from ...services.checks import check_pipeline, preview_step
from ...services.orgs import connections
from ...services.pipelines import (
    STEP_TYPES,
    clone_pipeline,
    delete_pipeline,
    export_definition,
    missing_id_configs,
    ordered_steps,
    renumber,
)
from .. import get_or_404, redirect, templates

router = APIRouter()


def _pipeline_context(session: Session, pipeline: Pipeline) -> dict:
    steps = ordered_steps(session, pipeline.id)
    return {
        "pipeline": pipeline,
        "project": session.get(Project, pipeline.project_id),
        "steps": steps,
        "steps_by_id": {s.id: s for s in steps},
        "strategies": {s.id: json.loads(s.match_strategies or "[]") for s in steps},
        "missing": missing_id_configs(session, pipeline.project_id, steps),
        "runs": session.exec(select(Run).where(Run.pipeline_id == pipeline.id).order_by(Run.id.desc())).all(),
        "fixes": session.exec(select(FixRun).where(FixRun.pipeline_id == pipeline.id).order_by(FixRun.id.desc())).all(),
        "conns": connections(session, pipeline.project_id),
        "step_types": STEP_TYPES,
        "default_norm": DEFAULT_NORMALISATION,
    }


@router.get("/pipelines/{plid}")
def pipeline_page(plid: int, request: Request, session: Session = Depends(get_session)):
    pipeline = get_or_404(session, Pipeline, plid)
    return templates.TemplateResponse(request, "pipeline.html", _pipeline_context(session, pipeline))


@router.post("/pipelines/{plid}/edit")
def edit_pipeline(plid: int, name: str = Form(...), description: str = Form(""), session: Session = Depends(get_session)):
    pipeline = get_or_404(session, Pipeline, plid)
    pipeline.name = name.strip() or pipeline.name
    pipeline.description = description.strip()
    pipeline.updated_at = utcnow()
    session.add(pipeline)
    session.commit()
    return redirect(f"/pipelines/{plid}", msg="Pipeline saved.")


def _step_from_form(step: PipelineStep, form: dict) -> None:
    step.name = (form.get("name") or "").strip()
    step.step_type = (form.get("step_type") or "RECORD").upper()
    if step.step_type not in STEP_TYPES:
        raise ValueError("Unknown step type")
    obj = (form.get("object_api_name") or "").strip()
    step.object_api_name = check_field(obj) if obj else ""
    if step.step_type == "RECORD" and not step.object_api_name:
        raise ValueError("Object is required for a record step.")
    if step.step_type == "FILES":
        step.object_api_name = "ContentDocumentLink"
    if step.step_type == "ATTACHMENTS":
        step.object_api_name = "Attachment"
    parent = form.get("parent_step_id") or ""
    step.parent_step_id = int(parent) if parent else None
    pf = (form.get("parent_field") or "").strip()
    step.parent_field = check_field(pf) if pf else ""
    step.soql_filter = (form.get("soql_filter") or "").strip()
    strategies = parse_strategies(form.get("strategies") or "")
    if not strategies:
        raise ValueError("Add at least one match strategy.")
    step.match_strategies = json.dumps(strategies)
    step.normalisation = json.dumps({k: bool(form.get(f"norm_{k}")) for k in DEFAULT_NORMALISATION})
    step.options = json.dumps({k: bool(form.get(f"opt_{k}")) for k in ("extra_in_target", "deep_verify", "cross_type", "detect_wrong_parent")})
    if not step.name:
        step.name = step.object_api_name if step.step_type == "RECORD" else step.step_type.title()


@router.post("/pipelines/{plid}/steps")
async def add_step(plid: int, request: Request, session: Session = Depends(get_session)):
    pipeline = get_or_404(session, Pipeline, plid)
    form = dict(await request.form())
    step = PipelineStep(pipeline_id=plid, seq=len(ordered_steps(session, plid)) + 1)
    try:
        _step_from_form(step, form)
    except ValueError as e:
        return redirect(f"/pipelines/{plid}", err=str(e))
    session.add(step)
    pipeline.updated_at = utcnow()
    session.add(pipeline)
    session.commit()
    return redirect(f"/pipelines/{plid}", msg=f"Step '{step.name}' added.")


@router.get("/steps/{sid}/edit")
def edit_step_page(sid: int, request: Request, session: Session = Depends(get_session)):
    step = get_or_404(session, PipelineStep, sid)
    pipeline = session.get(Pipeline, step.pipeline_id)
    ctx = _pipeline_context(session, pipeline)
    ctx["step"] = step
    return templates.TemplateResponse(request, "step_edit.html", ctx)


@router.post("/steps/{sid}")
async def update_step(sid: int, request: Request, session: Session = Depends(get_session)):
    step = get_or_404(session, PipelineStep, sid)
    form = dict(await request.form())
    try:
        _step_from_form(step, form)
        if step.parent_step_id == step.id:
            raise ValueError("A step cannot be its own parent.")
    except ValueError as e:
        session.rollback()
        return redirect(f"/steps/{sid}/edit", err=str(e))
    session.add(step)
    session.commit()
    return redirect(f"/pipelines/{step.pipeline_id}", msg=f"Step '{step.name}' saved.")


@router.post("/steps/{sid}/delete")
def delete_step(sid: int, session: Session = Depends(get_session)):
    step = get_or_404(session, PipelineStep, sid)
    plid = step.pipeline_id
    children = session.exec(select(PipelineStep).where(PipelineStep.parent_step_id == sid)).all()
    if children:
        return redirect(f"/pipelines/{plid}", err=f"Remove or re-parent its child steps first: {', '.join(c.name for c in children)}.")
    session.delete(step)
    session.commit()
    renumber(session, plid)
    return redirect(f"/pipelines/{plid}", msg="Step removed.")


@router.post("/steps/{sid}/move/{direction}")
def move_step(sid: int, direction: str, session: Session = Depends(get_session)):
    step = get_or_404(session, PipelineStep, sid)
    steps = ordered_steps(session, step.pipeline_id)
    i = next(i for i, s in enumerate(steps) if s.id == sid)
    j = i - 1 if direction == "up" else i + 1
    if 0 <= j < len(steps):
        steps[i], steps[j] = steps[j], steps[i]
        for n, s in enumerate(steps, start=1):
            s.seq = n
            session.add(s)
        session.commit()
    return redirect(f"/pipelines/{step.pipeline_id}")


@router.get("/steps/{sid}/preview")
def preview(sid: int, request: Request, session: Session = Depends(get_session)):
    step = get_or_404(session, PipelineStep, sid)
    pipeline = session.get(Pipeline, step.pipeline_id)
    return templates.TemplateResponse(request, "_preview.html", {"step": step, "preview": preview_step(session, pipeline, step)})


@router.post("/pipelines/{plid}/check")
def check(plid: int, request: Request, session: Session = Depends(get_session)):
    pipeline = get_or_404(session, Pipeline, plid)
    return templates.TemplateResponse(request, "_checks.html", {"results": check_pipeline(session, pipeline)})


@router.post("/pipelines/{plid}/clone")
def clone(plid: int, session: Session = Depends(get_session)):
    copy = clone_pipeline(session, get_or_404(session, Pipeline, plid))
    return redirect(f"/pipelines/{copy.id}", msg="Pipeline cloned.")


@router.post("/pipelines/{plid}/delete")
def delete(plid: int, session: Session = Depends(get_session)):
    pipeline = get_or_404(session, Pipeline, plid)
    pid = pipeline.project_id
    delete_pipeline(session, pipeline)
    return redirect(f"/projects/{pid}", msg=f"Pipeline '{pipeline.name}' deleted.")


@router.get("/pipelines/{plid}/export")
def export(plid: int, session: Session = Depends(get_session)):
    pipeline = get_or_404(session, Pipeline, plid)
    from ...engine.report import slug

    return JSONResponse(
        export_definition(session, pipeline),
        headers={"Content-Disposition": f'attachment; filename="pipeline_{slug(pipeline.name)}.json"'},
    )

