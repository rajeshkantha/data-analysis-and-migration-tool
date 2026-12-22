"""Checks against the live orgs: Id field config checks, pipeline checks and key preview (design 6.4, 9.1)."""
import json

from sqlmodel import Session

from ..engine.extract import build_record_soql, name_field
from ..engine.keys import (
    DEFAULT_NORMALISATION,
    MissingIdConfig,
    display_key,
    make_key,
    resolve,
)
from ..models import IdFieldConfig, Pipeline, PipelineStep
from ..sf.client import SFClient, SFError
from .orgs import client_for_role
from .pipelines import load_idcfg, ordered_steps, validate_pipeline

TEXT_TYPES = {"string", "id", "reference", "textarea", "email", "phone", "url", "picklist"}


def _field(client: SFClient, obj: str, field: str) -> dict | None:
    desc = client.describe(obj)
    return next((f for f in desc["fields"] if f["name"].lower() == field.lower()), None)


def _fill_rate(client: SFClient, obj: str, field: str) -> tuple[int, int] | None:
    try:
        total = client.count(f"SELECT COUNT() FROM {obj}")
        filled = client.count(f"SELECT COUNT() FROM {obj} WHERE {field} != null")
        return filled, total
    except SFError:
        return None


def check_id_config(src: SFClient, tgt: SFClient, cfg: IdFieldConfig) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    label = f"{cfg.object_api_name} {('Reference Id' if cfg.kind == 'REFERENCE_ID' else 'External Id')}"
    for side, client, field in (("source", src, cfg.source_field), ("target", tgt, cfg.target_field)):
        try:
            f = _field(client, cfg.object_api_name, field)
        except SFError as e:
            out.append(("error", f"{label}: {side} org cannot describe {cfg.object_api_name}: {e}"))
            continue
        if f is None:
            out.append(("error", f"{label}: {side} field {cfg.object_api_name}.{field} does not exist or cannot be read."))
            continue
        if side == "target":
            if f["type"] not in TEXT_TYPES:
                out.append(("warn", f"{label}: target field {field} is of type {f['type']}, not a text type."))
            if cfg.kind == "REFERENCE_ID" and f["type"] == "string" and int(f.get("length") or 0) < 18:
                out.append(("warn", f"{label}: target field {field} holds only {f.get('length')} characters; 18 are needed for an Id."))
            rate = _fill_rate(client, cfg.object_api_name, field)
            if rate is None:
                out.append(("info", f"{label}: could not count filled values of {field} (field may not be filterable)."))
            else:
                filled, total = rate
                pct = (filled / total * 100) if total else 0
                level = "ok" if pct >= 50 else "warn"
                msg = f"{label}: {filled:,} of {total:,} target records ({pct:.0f}%) have {field} filled."
                if level == "warn":
                    msg += " Few matches expected; add a fallback strategy."
                out.append((level, msg))
        else:
            out.append(("ok", f"{label}: source field {field} found ({f['type']})."))
    return out


def check_pipeline(session: Session, pipeline: Pipeline) -> list[tuple[str, str]]:
    results = [("error", p) for p in validate_pipeline(session, pipeline)]
    src = client_for_role(session, pipeline.project_id, "SOURCE")
    tgt = client_for_role(session, pipeline.project_id, "TARGET")
    if src is None or tgt is None:
        return results or [("error", "Connect both orgs first.")]
    idcfg = load_idcfg(session, pipeline.project_id)
    steps = ordered_steps(session, pipeline.id)
    by_id = {s.id: s for s in steps}
    for step in steps:
        if step.step_type != "RECORD":
            continue
        try:
            strategies = [resolve(s, step.object_api_name, idcfg) for s in json.loads(step.match_strategies or "[]")]
        except (MissingIdConfig, ValueError) as e:
            results.append(("error", f"Step {step.seq}: {e}"))
            continue
        parent = by_id.get(step.parent_step_id)
        for side, client in (("source", src), ("target", tgt)):
            try:
                _, count_soql, _ = build_record_soql(client, step, strategies, side, parent)
                n = client.count(count_soql)
                results.append(("ok", f"Step {step.seq} {step.object_api_name}: {side} has {n:,} records to compare."))
            except SFError as e:
                results.append(("error", f"Step {step.seq} {step.object_api_name}: {e}"))
        for s in strategies:
            if s.type in ("REFERENCE_ID", "EXTERNAL_ID"):
                rate = _fill_rate(tgt, step.object_api_name, s.target_fields[0])
                if rate:
                    filled, total = rate
                    pct = (filled / total * 100) if total else 0
                    results.append(
                        ("ok" if pct >= 50 else "warn",
                         f"Step {step.seq}: {s.label} — {filled:,}/{total:,} target records ({pct:.0f}%) have it filled.")
                    )
    if not results:
        results.append(("ok", "All checks passed."))
    return results


def preview_step(session: Session, pipeline: Pipeline, step: PipelineStep) -> dict:
    """Ten sample keys from each org for each strategy."""
    out = {"error": None, "strategies": [], "sides": {}}
    if step.step_type != "RECORD":
        out["error"] = "Key preview is available for record steps."
        return out
    idcfg = load_idcfg(session, pipeline.project_id)
    try:
        strategies = [resolve(s, step.object_api_name, idcfg) for s in json.loads(step.match_strategies or "[]")]
    except (MissingIdConfig, ValueError) as e:
        out["error"] = str(e)
        return out
    out["strategies"] = [s.label for s in strategies]
    norm = {**DEFAULT_NORMALISATION, **json.loads(step.normalisation or "{}")}
    steps = {s.id: s for s in ordered_steps(session, pipeline.id)}
    parent = steps.get(step.parent_step_id)
    for role, side in (("SOURCE", "source"), ("TARGET", "target")):
        client = client_for_role(session, pipeline.project_id, role)
        if client is None:
            out["sides"][side] = {"error": f"The {side} org is not connected.", "rows": []}
            continue
        try:
            soql, _, nf = build_record_soql(client, step, strategies, side, parent)
            rows = []
            for rec in client.query_all(soql + " LIMIT 10"):
                label = rec.get(nf.lower()) if nf else rec.get("id")
                rows.append({
                    "id": rec.get("id"),
                    "label": label,
                    "keys": [display_key(make_key(s, rec, side, norm)) or "∅" for s in strategies],
                })
            out["sides"][side] = {"error": None, "rows": rows}
        except SFError as e:
            out["sides"][side] = {"error": str(e), "rows": []}
    return out


def object_options(client: SFClient) -> list[dict]:
    return sorted(client.describe_global(), key=lambda s: s["name"].lower())


def field_options(client: SFClient, obj: str, target_first: bool = False) -> list[dict]:
    desc = client.describe(obj)
    fields = [
        {
            "name": f["name"],
            "label": f["label"],
            "type": f["type"],
            "external": bool(f.get("externalId")),
            "unique": bool(f.get("unique")),
        }
        for f in desc["fields"]
    ]
    if target_first:
        fields.sort(key=lambda f: (not (f["external"] or f["unique"]), f["type"] not in TEXT_TYPES, f["name"].lower()))
    else:
        fields.sort(key=lambda f: f["name"].lower())
    return fields


__all__ = ["check_id_config", "check_pipeline", "preview_step", "object_options", "field_options", "name_field"]
