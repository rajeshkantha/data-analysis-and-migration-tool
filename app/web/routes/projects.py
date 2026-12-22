import json

from fastapi import APIRouter, Depends, File, Form, Request, UploadFile
from fastapi.responses import RedirectResponse
from sqlmodel import Session, func, select

from ...db import get_session
from ...models import IdFieldConfig, OrgConnection, Pipeline, PipelineStep, Project, Run
from ...services.orgs import connections, forget_client
from ...services.pipelines import (
    apply_definition,
    delete_pipeline,
    id_configs,
    list_templates,
    load_template,
)
from .. import get_or_404, redirect, templates

router = APIRouter()


@router.get("/")
def home():
    return RedirectResponse("/projects", status_code=303)


@router.get("/projects")
def list_projects(request: Request, session: Session = Depends(get_session)):
    projects = session.exec(select(Project).order_by(Project.created_at.desc())).all()
    counts = dict(
        session.exec(select(Pipeline.project_id, func.count(Pipeline.id)).group_by(Pipeline.project_id)).all()
    )
    return templates.TemplateResponse(request, "projects.html", {"projects": projects, "counts": counts})


@router.post("/projects")
def create_project(name: str = Form(...), description: str = Form(""), session: Session = Depends(get_session)):
    name = name.strip()
    if not name:
        return redirect("/projects", err="Name is required.")
    p = Project(name=name, description=description.strip())
    session.add(p)
    session.commit()
    session.refresh(p)
    return redirect(f"/projects/{p.id}", msg="Project created. Connect the source and target orgs next.")


@router.get("/projects/{pid}")
def project_page(pid: int, request: Request, session: Session = Depends(get_session)):
    project = get_or_404(session, Project, pid)
    pipelines = session.exec(select(Pipeline).where(Pipeline.project_id == pid).order_by(Pipeline.name)).all()
    step_counts = dict(
        session.exec(
            select(PipelineStep.pipeline_id, func.count(PipelineStep.id))
            .where(PipelineStep.pipeline_id.in_([p.id for p in pipelines] or [0]))
            .group_by(PipelineStep.pipeline_id)
        ).all()
    )
    last_runs = {}
    for p in pipelines:
        last_runs[p.id] = session.exec(select(Run).where(Run.pipeline_id == p.id).order_by(Run.id.desc())).first()
    return templates.TemplateResponse(
        request,
        "project.html",
        {
            "project": project,
            "conns": connections(session, pid),
            "pipelines": pipelines,
            "step_counts": step_counts,
            "last_runs": last_runs,
            "idcfgs": id_configs(session, pid),
            "pipeline_templates": list_templates(),
        },
    )


@router.post("/projects/{pid}/edit")
def edit_project(pid: int, name: str = Form(...), description: str = Form(""), session: Session = Depends(get_session)):
    project = get_or_404(session, Project, pid)
    project.name = name.strip() or project.name
    project.description = description.strip()
    session.add(project)
    session.commit()
    return redirect(f"/projects/{pid}", msg="Project saved.")


@router.post("/projects/{pid}/delete")
def delete_project(pid: int, session: Session = Depends(get_session)):
    project = get_or_404(session, Project, pid)
    for p in session.exec(select(Pipeline).where(Pipeline.project_id == pid)).all():
        delete_pipeline(session, p)
    for c in session.exec(select(OrgConnection).where(OrgConnection.project_id == pid)).all():
        forget_client(c.id)
        session.delete(c)
    for c in session.exec(select(IdFieldConfig).where(IdFieldConfig.project_id == pid)).all():
        session.delete(c)
    session.delete(project)
    session.commit()
    return redirect("/projects", msg=f"Project '{project.name}' deleted.")


@router.post("/projects/{pid}/pipelines")
def create_pipeline(
    pid: int,
    name: str = Form(""),
    template: str = Form(""),
    session: Session = Depends(get_session),
):
    get_or_404(session, Project, pid)
    definition = None
    if template:
        try:
            definition = load_template(template)
        except ValueError as e:
            return redirect(f"/projects/{pid}", err=str(e))
    name = name.strip() or (definition["name"] if definition else "")
    if not name:
        return redirect(f"/projects/{pid}", err="Give the pipeline a name or pick a template.")
    pipeline = Pipeline(project_id=pid, name=name, description=(definition or {}).get("description", ""))
    session.add(pipeline)
    session.commit()
    session.refresh(pipeline)
    if definition:
        apply_definition(session, pipeline, definition)
    return redirect(f"/pipelines/{pipeline.id}", msg="Pipeline created.")


@router.post("/projects/{pid}/pipelines/import")
async def import_pipeline(pid: int, file: UploadFile = File(...), session: Session = Depends(get_session)):
    get_or_404(session, Project, pid)
    try:
        definition = json.loads((await file.read()).decode("utf-8-sig"))
        pipeline = Pipeline(project_id=pid, name=definition.get("name") or "Imported pipeline",
                            description=definition.get("description", ""))
        session.add(pipeline)
        session.commit()
        session.refresh(pipeline)
        apply_definition(session, pipeline, definition)
    except (ValueError, KeyError, TypeError) as e:
        session.rollback()
        return redirect(f"/projects/{pid}", err=f"Could not import the pipeline: {e}")
    return redirect(f"/pipelines/{pipeline.id}", msg="Pipeline imported.")
