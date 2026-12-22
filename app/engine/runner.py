"""Runs a pipeline in ANALYSIS mode in a background thread (design section 8).

Every step checkpoints into step_result, so a failed or cancelled run can be resumed
from the first step that did not complete.
"""
import json
import logging
import threading
import traceback
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

from sqlmodel import Session, select

from ..config import settings
from ..db import get_engine
from ..models import Pipeline, PipelineStep, Run, StepResult, utcnow
from ..services.orgs import connections, get_client
from ..services.pipelines import load_idcfg, ordered_steps, validate_pipeline
from ..sf.client import SFClient
from .extract import extract_records
from .files import extract_attachments, extract_files, mark_link_missing
from .keys import DEFAULT_NORMALISATION, make_key, resolve
from .match import match_step, summarize
from .rundb import RunDB

log = logging.getLogger(__name__)

_executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="run")
_cancel: dict[int, threading.Event] = {}


class Cancelled(Exception):
    pass


def create_run(session: Session, pipeline_id: int) -> Run:
    run = Run(pipeline_id=pipeline_id, mode="ANALYSIS", status="PENDING")
    session.add(run)
    session.commit()
    session.refresh(run)
    settings.ensure_dirs()
    run.run_db_path = str(settings.runs_dir / f"run_{run.id}.db")
    session.add(run)
    session.commit()
    session.refresh(run)
    return run


def start_run(run_id: int, resume: bool = False) -> None:
    ev = threading.Event()
    _cancel[run_id] = ev
    _executor.submit(_safe_execute, run_id, resume, ev)


def cancel_run(run_id: int) -> None:
    ev = _cancel.get(run_id)
    if ev is not None:
        ev.set()
        return
    with Session(get_engine()) as s:
        run = s.get(Run, run_id)
        if run and run.status in ("PENDING", "RUNNING"):
            run.status = "CANCELLED"
            run.finished_at = utcnow()
            s.add(run)
            s.commit()


def recover_interrupted() -> None:
    with Session(get_engine()) as s:
        for run in s.exec(select(Run).where(Run.status.in_(["PENDING", "RUNNING"]))).all():
            run.status = "FAILED"
            run.error = "Interrupted because the app restarted. Click Resume to continue."
            run.finished_at = utcnow()
            s.add(run)
            for sr in s.exec(select(StepResult).where(StepResult.run_id == run.id, StepResult.status == "RUNNING")).all():
                sr.status = "FAILED"
                s.add(sr)
        s.commit()


def append_log(run_id: int, message: str) -> None:
    log.info("run %s: %s", run_id, message)
    with Session(get_engine()) as s:
        run = s.get(Run, run_id)
        if run:
            run.log = (run.log or "") + f"[{datetime.now():%H:%M:%S}] {message}\n"
            s.add(run)
            s.commit()


def _update(model, obj_id: int, **fields) -> None:
    with Session(get_engine()) as s:
        obj = s.get(model, obj_id)
        for k, v in fields.items():
            setattr(obj, k, v)
        s.add(obj)
        s.commit()


def _safe_execute(run_id: int, resume: bool, ev: threading.Event) -> None:
    try:
        execute_run(run_id, resume, ev)
    except Exception:  # pragma: no cover - last-resort guard
        log.exception("run %s crashed", run_id)
    finally:
        _cancel.pop(run_id, None)


def execute_run(run_id: int, resume: bool, ev: threading.Event, clients: dict | None = None) -> None:
    def say(msg: str) -> None:
        append_log(run_id, msg)

    def stop() -> None:
        if ev.is_set():
            raise Cancelled()

    with Session(get_engine(), expire_on_commit=False) as s:
        run = s.get(Run, run_id)
        pipeline = s.get(Pipeline, run.pipeline_id)
        steps = ordered_steps(s, pipeline.id)
        problems = validate_pipeline(s, pipeline) if clients is None else []
        conns = connections(s, pipeline.project_id)
        idcfg = load_idcfg(s, pipeline.project_id)
        run.status = "RUNNING"
        run.error = ""
        run.finished_at = None
        run.started_at = run.started_at if resume and run.started_at else utcnow()
        s.add(run)
        s.commit()
        run_db_path = run.run_db_path

    say(("Resuming" if resume else "Starting") + f" analysis of '{pipeline.name}' ({len(steps)} steps)")
    current_sr: int | None = None
    try:
        if problems:
            raise ValueError("Cannot start: " + " ".join(problems))
        if clients is None:
            src, tgt = get_client(conns["SOURCE"]), get_client(conns["TARGET"])
        else:
            src, tgt = clients["SOURCE"], clients["TARGET"]
        rdb = RunDB(run_db_path)
        by_id = {st.id: st for st in steps}

        for step in steps:
            stop()
            with Session(get_engine()) as s:
                sr = s.exec(select(StepResult).where(StepResult.run_id == run_id, StepResult.step_id == step.id)).first()
                if sr and resume and sr.status == "COMPLETED":
                    say(f"Step {step.seq} {step.name}: already completed, skipped")
                    continue
                if sr is None:
                    sr = StepResult(run_id=run_id, step_id=step.id)
                sr.status = "RUNNING"
                sr.started_at = utcnow()
                sr.finished_at = None
                s.add(sr)
                s.commit()
                current_sr = sr.id

            say(f"Step {step.seq} {step.name} ({step.step_type} {step.object_api_name}) started")
            src_n, tgt_n, rows = process_step(step, by_id, src, tgt, idcfg, rdb, say, stop)
            rdb.replace_step(step.id, rows)
            counts = summarize(rows)
            _update(StepResult, current_sr, status="COMPLETED", finished_at=utcnow(),
                    source_count=src_n, target_count=tgt_n, **counts)
            say(
                f"Step {step.seq} {step.name} done: {counts['matched']:,} matched, {counts['missing']:,} missing, "
                f"{counts['wrong_parent']:,} wrong parent, {counts['parent_missing']:,} parent missing, "
                f"{counts['dup_source'] + counts['ambiguous_target']:,} duplicates"
            )
            current_sr = None

        _update(Run, run_id, status="COMPLETED", finished_at=utcnow())
        say("Analysis completed")
    except Cancelled:
        if current_sr:
            _update(StepResult, current_sr, status="FAILED", finished_at=utcnow())
        _update(Run, run_id, status="CANCELLED", finished_at=utcnow())
        say("Cancelled. Click Resume to continue from this step.")
    except Exception as e:
        log.debug(traceback.format_exc())
        if current_sr:
            _update(StepResult, current_sr, status="FAILED", finished_at=utcnow())
        _update(Run, run_id, status="FAILED", finished_at=utcnow(), error=str(e))
        say(f"FAILED: {e}")


def process_step(
    step: PipelineStep,
    steps_by_id: dict,
    src: SFClient,
    tgt: SFClient,
    idcfg: dict,
    rdb: RunDB,
    say,
    stop,
) -> tuple[int, int, list]:
    strategies = [resolve(s, step.object_api_name or step.step_type, idcfg) for s in json.loads(step.match_strategies or "[]")]
    norm = {**DEFAULT_NORMALISATION, **json.loads(step.normalisation or "{}")}
    opts = json.loads(step.options or "{}")
    parent = steps_by_id.get(step.parent_step_id) if step.parent_step_id else None

    parent_map = None
    src_parent_ids: set | None = None
    tgt_parent_ids: set | None = None
    if parent is not None:
        parent_map = rdb.matched_pairs(parent.id)
        src_parent_ids = rdb.source_ids(parent.id)
        tgt_parent_ids = set(parent_map.values())
        say(f"Parent step {parent.name}: {len(src_parent_ids):,} source parents, {len(parent_map):,} matched")

    # Child record steps look at target children under *any* parent, so a child migrated
    # under the wrong parent is reported as WRONG_PARENT instead of missing.
    detect_wrong_parent = (
        step.step_type == "RECORD" and parent is not None and bool(opts.get("detect_wrong_parent", True))
    )
    if step.step_type == "RECORD":
        src_recs = extract_records(src, step, strategies, "source", parent, src_parent_ids,
                                   settings.bulk_threshold, lambda m: say(m), stop)
        tgt_recs = extract_records(tgt, step, strategies, "target", parent,
                                   None if detect_wrong_parent else tgt_parent_ids,
                                   settings.bulk_threshold, lambda m: say(m), stop)
    elif step.step_type == "FILES":
        src_recs = extract_files(src, src_parent_ids or [], lambda m: say(f"source: {m}"), stop)
        tgt_recs = extract_files(tgt, tgt_parent_ids or [], lambda m: say(f"target: {m}"), stop)
    elif step.step_type == "ATTACHMENTS":
        deep = bool(opts.get("deep_verify")) or any(s.type == "CHECKSUM" for s in strategies)
        src_recs = extract_attachments(src, src_parent_ids or [], deep, lambda m: say(f"source: {m}"), stop)
        tgt_recs = extract_attachments(tgt, tgt_parent_ids or [], deep, lambda m: say(f"target: {m}"), stop)
        if opts.get("cross_type"):
            tgt_recs += extract_files(tgt, tgt_parent_ids or [], lambda m: say(f"target (cross-type): {m}"), stop)
    else:
        raise ValueError(f"Unknown step type {step.step_type}")

    stop()
    rows = match_step(src_recs, tgt_recs, strategies, norm, make_key, parent_map,
                      bool(opts.get("extra_in_target")), detect_wrong_parent)
    if step.step_type == "FILES" and any(s.type == "CHECKSUM" for s in strategies):
        mark_link_missing(tgt, rows, say)
    return len(src_recs), len(tgt_recs), rows
