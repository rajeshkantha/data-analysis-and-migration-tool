"""Pipelines, steps, templates, Id field config and validation (design sections 6.4, 12)."""
import json
from pathlib import Path

from sqlmodel import Session, select

from ..engine.keys import (
    FILE_STRATEGIES,
    ID_KINDS,
    RECORD_STRATEGIES,
    check_field,
)
from ..models import FixRun, IdFieldConfig, Pipeline, PipelineStep, Run, StepResult, utcnow
from .orgs import connections

TEMPLATES_DIR = Path(__file__).resolve().parent.parent / "templates" / "pipelines"
STEP_TYPES = ("RECORD", "FILES", "ATTACHMENTS")


# -- templates & import/export --------------------------------------------------
def list_templates() -> list[dict]:
    out = []
    for p in sorted(TEMPLATES_DIR.glob("*.json")):
        d = json.loads(p.read_text(encoding="utf-8"))
        out.append({"id": p.stem, "name": d["name"], "description": d.get("description", "")})
    return out


def load_template(template_id: str) -> dict:
    path = TEMPLATES_DIR / f"{template_id}.json"
    if not path.is_file() or path.parent != TEMPLATES_DIR:
        raise ValueError(f"Unknown template {template_id}")
    return json.loads(path.read_text(encoding="utf-8"))


def ordered_steps(session: Session, pipeline_id: int) -> list[PipelineStep]:
    return list(
        session.exec(
            select(PipelineStep).where(PipelineStep.pipeline_id == pipeline_id).order_by(PipelineStep.seq, PipelineStep.id)
        ).all()
    )


def apply_definition(session: Session, pipeline: Pipeline, definition: dict) -> None:
    """Add the steps of a template or exported pipeline. Templates never name Id fields."""
    keymap: dict[str, int] = {}
    seq = len(ordered_steps(session, pipeline.id))
    for s in definition.get("steps", []):
        seq += 1
        step_type = s.get("step_type", "RECORD").upper()
        if step_type not in STEP_TYPES:
            raise ValueError(f"Unknown step type {step_type}")
        parent_key = s.get("parent")
        if parent_key and parent_key not in keymap:
            raise ValueError(f"Step '{s.get('name')}' refers to unknown parent '{parent_key}'")
        step = PipelineStep(
            pipeline_id=pipeline.id,
            seq=seq,
            name=s.get("name") or s.get("object", ""),
            object_api_name=check_field(s["object"]) if s.get("object") else "",
            step_type=step_type,
            parent_step_id=keymap.get(parent_key) if parent_key else None,
            parent_field=check_field(s["parent_field"]) if s.get("parent_field") else "",
            soql_filter=s.get("filter", ""),
            match_strategies=json.dumps(s.get("strategies", [])),
            normalisation=json.dumps(s.get("normalisation", {})),
            options=json.dumps(s.get("options", {})),
        )
        session.add(step)
        session.flush()
        keymap[s.get("key") or f"s{seq}"] = step.id
    pipeline.updated_at = utcnow()
    session.add(pipeline)
    session.commit()


def export_definition(session: Session, pipeline: Pipeline) -> dict:
    steps = ordered_steps(session, pipeline.id)
    keys = {s.id: f"s{i + 1}" for i, s in enumerate(steps)}
    return {
        "name": pipeline.name,
        "description": pipeline.description,
        "steps": [
            {
                "key": keys[s.id],
                "name": s.name,
                "object": s.object_api_name,
                "step_type": s.step_type,
                "parent": keys.get(s.parent_step_id) if s.parent_step_id else None,
                "parent_field": s.parent_field,
                "filter": s.soql_filter,
                "strategies": json.loads(s.match_strategies or "[]"),
                "normalisation": json.loads(s.normalisation or "{}"),
                "options": json.loads(s.options or "{}"),
            }
            for s in steps
        ],
    }


def clone_pipeline(session: Session, pipeline: Pipeline) -> Pipeline:
    definition = export_definition(session, pipeline)
    copy = Pipeline(project_id=pipeline.project_id, name=f"{pipeline.name} (copy)", description=pipeline.description)
    session.add(copy)
    session.commit()
    session.refresh(copy)
    apply_definition(session, copy, definition)
    return copy


def delete_pipeline(session: Session, pipeline: Pipeline) -> None:
    for run in session.exec(select(Run).where(Run.pipeline_id == pipeline.id)).all():
        delete_run(session, run, commit=False)
    for step in ordered_steps(session, pipeline.id):
        session.delete(step)
    session.delete(pipeline)
    session.commit()


def delete_run(session: Session, run: Run, commit: bool = True) -> None:
    for fx in session.exec(select(FixRun).where(FixRun.analysis_run_id == run.id)).all():
        if fx.db_path:
            Path(fx.db_path).unlink(missing_ok=True)
        session.delete(fx)
    for sr in session.exec(select(StepResult).where(StepResult.run_id == run.id)).all():
        session.delete(sr)
    if run.run_db_path:
        for suffix in ("", "-wal", "-shm"):
            Path(run.run_db_path + suffix).unlink(missing_ok=True)
    session.delete(run)
    if commit:
        session.commit()


def renumber(session: Session, pipeline_id: int) -> None:
    for i, s in enumerate(ordered_steps(session, pipeline_id), start=1):
        s.seq = i
        session.add(s)
    session.commit()


# -- Id field config -----------------------------------------------------------
def id_configs(session: Session, project_id: int) -> list[IdFieldConfig]:
    return list(
        session.exec(
            select(IdFieldConfig)
            .where(IdFieldConfig.project_id == project_id)
            .order_by(IdFieldConfig.object_api_name, IdFieldConfig.kind)
        ).all()
    )


def load_idcfg(session: Session, project_id: int) -> dict:
    return {
        (c.object_api_name.lower(), c.kind): (c.source_field, c.target_field, c.id_length)
        for c in id_configs(session, project_id)
    }


def save_id_config(
    session: Session, project_id: int, object_api_name: str, kind: str,
    source_field: str, target_field: str, id_length: str = "AUTO",
) -> IdFieldConfig:
    obj = check_field(object_api_name)
    kind = kind.upper()
    if kind not in ID_KINDS:
        raise ValueError(f"Unknown kind {kind}")
    if id_length not in ("AUTO", "15", "18"):
        raise ValueError("Id length must be AUTO, 15 or 18")
    existing = session.exec(
        select(IdFieldConfig).where(IdFieldConfig.project_id == project_id, IdFieldConfig.kind == kind)
    ).all()
    cfg = next((c for c in existing if c.object_api_name.lower() == obj.lower()), None)
    if cfg is None:
        cfg = IdFieldConfig(project_id=project_id, object_api_name=obj, kind=kind, source_field="", target_field="")
    cfg.object_api_name = obj
    cfg.source_field = check_field(source_field)
    cfg.target_field = check_field(target_field)
    cfg.id_length = id_length if kind == "REFERENCE_ID" else "AUTO"
    cfg.updated_at = utcnow()
    session.add(cfg)
    session.commit()
    session.refresh(cfg)
    return cfg


def export_id_configs(session: Session, project_id: int) -> dict:
    out: dict = {}
    for c in id_configs(session, project_id):
        entry = {"source_field": c.source_field, "target_field": c.target_field}
        if c.kind == "REFERENCE_ID":
            entry["id_length"] = c.id_length.lower() if c.id_length == "AUTO" else c.id_length
        out.setdefault(c.object_api_name, {})[c.kind.lower()] = entry
    return out


def import_id_configs(session: Session, project_id: int, data: dict) -> int:
    n = 0
    if not isinstance(data, dict):
        raise ValueError("id_fields.json must be an object keyed by object API name")
    for obj, kinds in data.items():
        if not isinstance(kinds, dict):
            raise ValueError(f"{obj}: expected an object with reference_id / external_id")
        for kind_key, entry in kinds.items():
            kind = kind_key.upper()
            if kind not in ID_KINDS:
                raise ValueError(f"{obj}: unknown key '{kind_key}' (use reference_id or external_id)")
            idlen = str(entry.get("id_length", "AUTO")).upper()
            save_id_config(session, project_id, obj, kind, entry["source_field"], entry["target_field"], idlen)
            n += 1
    return n


def missing_id_configs(session: Session, project_id: int, steps: list[PipelineStep]) -> list[tuple[str, str]]:
    idcfg = load_idcfg(session, project_id)
    missing = []
    for step in steps:
        for s in json.loads(step.match_strategies or "[]"):
            t = s.get("type", "").upper()
            if t in ID_KINDS and not (s.get("source") and s.get("target")):
                key = (step.object_api_name, t)
                if (step.object_api_name.lower(), t) not in idcfg and key not in missing:
                    missing.append(key)
    return missing


# -- validation before a run ------------------------------------------------------
def validate_pipeline(session: Session, pipeline: Pipeline) -> list[str]:
    problems: list[str] = []
    steps = ordered_steps(session, pipeline.id)
    if not steps:
        problems.append("The pipeline has no steps.")
    conns = connections(session, pipeline.project_id)
    for role in ("SOURCE", "TARGET"):
        c = conns.get(role)
        if c is None:
            problems.append(f"No {role.lower()} org is connected.")
        elif c.auth_status != "CONNECTED":
            problems.append(f"The {role.lower()} org is not connected ({c.auth_status}). Test or authorize it first.")
    by_id = {s.id: s for s in steps}
    for s in steps:
        name = f"Step {s.seq} ({s.name or s.object_api_name or s.step_type})"
        strategies = json.loads(s.match_strategies or "[]")
        if s.step_type == "RECORD" and not s.object_api_name:
            problems.append(f"{name}: object is required.")
        if not strategies:
            problems.append(f"{name}: add at least one match strategy.")
        allowed = RECORD_STRATEGIES if s.step_type == "RECORD" else FILE_STRATEGIES
        for st in strategies:
            if st.get("type") not in allowed:
                problems.append(f"{name}: strategy {st.get('type')} cannot be used in a {s.step_type} step.")
        parent = by_id.get(s.parent_step_id) if s.parent_step_id else None
        if s.parent_step_id and parent is None:
            problems.append(f"{name}: its parent step no longer exists.")
        if parent is not None:
            if parent.seq >= s.seq:
                problems.append(f"{name}: the parent step must come earlier in the pipeline.")
            if parent.step_type != "RECORD":
                problems.append(f"{name}: the parent must be a RECORD step.")
        if s.step_type == "RECORD" and parent is not None and not s.parent_field:
            problems.append(f"{name}: set the relationship field to the parent (e.g. AccountId).")
        if s.step_type in ("FILES", "ATTACHMENTS") and parent is None:
            problems.append(f"{name}: Files and Attachments steps need a parent step.")
    for obj, kind in missing_id_configs(session, pipeline.project_id, steps):
        label = "Reference Id" if kind == "REFERENCE_ID" else "External Id"
        problems.append(f"{obj}: no {label} field configured (used by a step). Set it in Id fields.")
    return problems
