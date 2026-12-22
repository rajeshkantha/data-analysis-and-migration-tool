import json

from fastapi import APIRouter, Depends, File, Form, Request, UploadFile
from fastapi.responses import JSONResponse
from sqlmodel import Session

from ...db import get_session
from ...models import IdFieldConfig, Project
from ...services.checks import check_id_config
from ...services.orgs import client_for_role
from ...services.pipelines import export_id_configs, id_configs, import_id_configs, save_id_config
from .. import get_or_404, redirect, templates

router = APIRouter()


def _safe_next(next_url: str, default: str) -> str:
    return next_url if next_url.startswith("/") and not next_url.startswith("//") else default


@router.get("/projects/{pid}/idfields")
def idfields_page(pid: int, request: Request, object_api_name: str = "", kind: str = "",
                  session: Session = Depends(get_session)):
    project = get_or_404(session, Project, pid)
    return templates.TemplateResponse(
        request,
        "idfields.html",
        {
            "project": project,
            "configs": id_configs(session, pid),
            "prefill_object": object_api_name,
            "prefill_kind": kind.upper(),
            "next": request.query_params.get("next", ""),
        },
    )


@router.post("/projects/{pid}/idfields")
def save_idfield(
    pid: int,
    object_api_name: str = Form(...),
    kind: str = Form(...),
    source_field: str = Form(...),
    target_field: str = Form(...),
    id_length: str = Form("AUTO"),
    next: str = Form(""),
    session: Session = Depends(get_session),
):
    get_or_404(session, Project, pid)
    back = _safe_next(next, f"/projects/{pid}/idfields")
    try:
        cfg = save_id_config(session, pid, object_api_name, kind, source_field, target_field, id_length)
    except ValueError as e:
        return redirect(back, err=str(e))
    label = "Reference Id" if cfg.kind == "REFERENCE_ID" else "External Id"
    return redirect(back, msg=f"{cfg.object_api_name} {label} saved: {cfg.source_field} → {cfg.target_field}.")


@router.post("/idfields/{cfg_id}/delete")
def delete_idfield(cfg_id: int, session: Session = Depends(get_session)):
    cfg = get_or_404(session, IdFieldConfig, cfg_id)
    pid = cfg.project_id
    session.delete(cfg)
    session.commit()
    return redirect(f"/projects/{pid}/idfields", msg="Id field config removed.")


@router.get("/projects/{pid}/idfields/export")
def export_idfields(pid: int, session: Session = Depends(get_session)):
    get_or_404(session, Project, pid)
    return JSONResponse(
        export_id_configs(session, pid),
        headers={"Content-Disposition": 'attachment; filename="id_fields.json"'},
    )


@router.post("/projects/{pid}/idfields/import")
async def import_idfields(pid: int, file: UploadFile = File(...), session: Session = Depends(get_session)):
    get_or_404(session, Project, pid)
    try:
        data = json.loads((await file.read()).decode("utf-8-sig"))
        n = import_id_configs(session, pid, data)
    except (ValueError, KeyError, TypeError, AttributeError) as e:
        session.rollback()
        return redirect(f"/projects/{pid}/idfields", err=f"Could not import id_fields.json: {e}")
    return redirect(f"/projects/{pid}/idfields", msg=f"Imported {n} Id field settings.")


@router.post("/projects/{pid}/idfields/check")
def check_idfields(pid: int, request: Request, session: Session = Depends(get_session)):
    src = client_for_role(session, pid, "SOURCE")
    tgt = client_for_role(session, pid, "TARGET")
    if src is None or tgt is None:
        results = [("error", "Connect both orgs before running checks.")]
    else:
        results = []
        for cfg in id_configs(session, pid):
            results.extend(check_id_config(src, tgt, cfg))
        if not results:
            results = [("info", "No Id fields configured yet.")]
    return templates.TemplateResponse(request, "_checks.html", {"results": results})
