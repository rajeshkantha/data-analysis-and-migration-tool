"""Phase 2 fix runs: plan (read-only), apply (writes to the TARGET org only), rollback.

Every write is recorded per action with the new record Id or the value it replaced, so an
applied fix can be rolled back. Applying is resumable: DONE actions are never repeated.
"""
import base64
import json
import logging
import threading
import traceback
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

from sqlmodel import Session, select

from ..config import settings
from ..db import get_engine
from ..models import FixRun, Pipeline, Run, utcnow
from ..services.orgs import connections, get_client, get_writer, write_connection
from ..services.pipelines import load_idcfg, ordered_steps
from ..sf.client import SFError
from ..sf.writer import result_error
from .fixdb import FixDB
from .fixplan import (
    APPLY_ORDER,
    CREATE_ATTACHMENT,
    CREATE_FILE,
    CREATE_LINK,
    CREATE_RECORD,
    UPDATE_PARENT,
    Planner,
)
from .rundb import RunDB

log = logging.getLogger(__name__)
_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="fix")  # one writer at a time
_cancel: dict[int, threading.Event] = {}
ACTIVE = ("PLANNING", "APPLYING", "ROLLING_BACK")


class Cancelled(Exception):
    pass


# -- bookkeeping -----------------------------------------------------------------------
def fixes_dir() -> Path:
    d = settings.data_dir / "fixes"
    d.mkdir(parents=True, exist_ok=True)
    return d


def say(fix_id: int, message: str) -> None:
    log.info("fix %s: %s", fix_id, message)
    with Session(get_engine()) as s:
        fx = s.get(FixRun, fix_id)
        if fx:
            fx.log = (fx.log or "") + f"[{datetime.now():%H:%M:%S}] {message}\n"
            s.add(fx)
            s.commit()


def _set(fix_id: int, **fields) -> None:
    with Session(get_engine()) as s:
        fx = s.get(FixRun, fix_id)
        for k, v in fields.items():
            setattr(fx, k, v)
        s.add(fx)
        s.commit()


def _start(fix_id: int, fn, *args) -> None:
    ev = threading.Event()
    _cancel[fix_id] = ev

    def job():
        try:
            fn(fix_id, ev, *args)
        except Exception:  # pragma: no cover
            log.exception("fix %s crashed", fix_id)
        finally:
            _cancel.pop(fix_id, None)

    _executor.submit(job)


def start_plan(fix_id: int) -> None:
    _start(fix_id, plan_fix)


def start_apply(fix_id: int, types: list[str]) -> None:
    _start(fix_id, apply_fix, types)


def start_rollback(fix_id: int) -> None:
    _start(fix_id, rollback_fix)


def cancel_fix(fix_id: int) -> None:
    ev = _cancel.get(fix_id)
    if ev:
        ev.set()


def recover_interrupted() -> None:
    with Session(get_engine()) as s:
        for fx in s.exec(select(FixRun).where(FixRun.status.in_(list(ACTIVE)))).all():
            fx.error = "Interrupted because the app restarted. " + (
                "Plan again." if fx.status == "PLANNING" else "Apply again to continue; finished actions are not repeated."
            )
            fx.status = "FAILED"
            fx.finished_at = utcnow()
            s.add(fx)
        s.commit()


def _load(fix_id: int):
    with Session(get_engine(), expire_on_commit=False) as s:
        fx = s.get(FixRun, fix_id)
        run = s.get(Run, fx.analysis_run_id)
        pipeline = s.get(Pipeline, fx.pipeline_id)
        steps = ordered_steps(s, pipeline.id)
        conns = connections(s, pipeline.project_id)
        idcfg = load_idcfg(s, pipeline.project_id)
        writer_conn, problem = write_connection(s, pipeline.project_id)
    return fx, run, pipeline, steps, conns, idcfg, writer_conn, problem


# -- plan --------------------------------------------------------------------------------
def plan_fix(fix_id: int, ev: threading.Event, clients: dict | None = None) -> None:
    def stop():
        if ev.is_set():
            raise Cancelled()

    fx, run, pipeline, steps, conns, idcfg, _, _ = _load(fix_id)
    _set(fix_id, status="PLANNING", error="")
    say(fix_id, f"Planning fixes from analysis run #{run.id} of '{pipeline.name}' (read-only)")
    try:
        src = clients["SOURCE"] if clients else get_client(conns["SOURCE"])
        tgt = clients["TARGET"] if clients else get_client(conns["TARGET"])
        planner = Planner(src, tgt, RunDB(run.run_db_path), steps, idcfg, json.loads(fx.options or "{}"),
                          lambda m: say(fix_id, m), stop)
        actions = planner.run()
        FixDB(fx.db_path).replace_all(actions)
        _set(fix_id, status="PLANNED", planned_at=utcnow())
        say(fix_id, f"Plan ready: {len(actions):,} actions. Review them, then apply.")
    except Cancelled:
        _set(fix_id, status="CANCELLED", finished_at=utcnow())
        say(fix_id, "Planning cancelled")
    except Exception as e:
        log.debug(traceback.format_exc())
        _set(fix_id, status="FAILED", error=str(e), finished_at=utcnow())
        say(fix_id, f"FAILED: {e}")


# -- apply -------------------------------------------------------------------------------
class Applier:
    def __init__(self, fix_id, steps, rdb: RunDB, fdb: FixDB, src, writer, stop):
        self.fix_id, self.steps, self.rdb, self.fdb = fix_id, steps, rdb, fdb
        self.by_id = {s.id: s for s in steps}
        self.src, self.w, self.stop = src, writer, stop
        # source Id -> target Id per object, from the analysis matches and from this fix's creations
        self.idmap: dict[str, dict[str, str]] = {}
        for s in steps:
            if s.step_type == "RECORD":
                self.idmap.setdefault(s.object_api_name.lower(), {}).update(rdb.matched_pairs(s.id))
        self.docmap: dict[str, str] = {}  # source ContentDocumentId -> target ContentDocumentId
        for a in fdb.fetch("status = 'DONE'"):
            if a["action_type"] == CREATE_RECORD:
                self.idmap.setdefault(a["object_name"].lower(), {})[a["source_id"]] = a["result_id"]
            elif a["action_type"] == CREATE_FILE and a["result_kind"] == "document":
                self.docmap[a["source_id"]] = a["result_id"]
        self.done = self.errors = self.skipped = 0

    def say(self, m: str) -> None:
        say(self.fix_id, m)

    def _parent(self, step, a) -> str | None:
        tp = a["target_parent_id"]
        if tp and tp.startswith("@"):
            parent = self.by_id.get(step.parent_step_id)
            return self.idmap.get(parent.object_api_name.lower(), {}).get(tp[1:]) if parent else None
        return tp

    def _lookup(self, value: str, objects: list[str]) -> str | None:
        for o in objects:
            hit = self.idmap.get(o.lower(), {}).get(value)
            if hit:
                return hit
        return None

    def _record(self, results: list[tuple]) -> None:
        for r in results:
            if r[1] == "DONE":
                self.done += 1
            elif r[1] == "ERROR":
                self.errors += 1
            elif r[1] == "SKIPPED":
                self.skipped += 1
        self.fdb.set_results(results)

    def run(self, types: list[str]) -> None:
        for step in self.steps:
            for t in APPLY_ORDER:
                if t not in types:
                    continue
                actions = self.fdb.fetch("step_id = ? AND action_type = ? AND status = 'PLANNED'", (step.id, t))
                if not actions:
                    continue
                self.say(f"Step {step.seq} {step.name}: {t} × {len(actions):,}")
                for i in range(0, len(actions), 200):
                    self.stop()
                    batch = actions[i:i + 200]
                    {CREATE_RECORD: self._create_records, UPDATE_PARENT: self._update_parents,
                     CREATE_LINK: self._create_links, CREATE_FILE: self._create_files,
                     CREATE_ATTACHMENT: self._create_attachments}[t](step, batch)

    def _create_records(self, step, batch) -> None:
        obj = step.object_api_name
        results, records, owners = [], [], []
        for a in batch:
            fields = dict(a["payload"].get("fields", {}))
            dropped = []
            for f, ref in a["payload"].get("refs", {}).items():
                hit = self._lookup(ref["value"], ref["to"])
                if hit:
                    fields[f] = hit
                else:
                    dropped.append(f)
            if step.parent_step_id and step.parent_field:
                tp = self._parent(step, a)
                if not tp:
                    results.append((a["id"], "ERROR", None, None, "The parent record was not created.", None))
                    continue
                fields[step.parent_field] = tp
            note = (f"Lookups left empty (no match in the target): {', '.join(dropped)}." if dropped else None)
            records.append(fields)
            owners.append((a, note))
        if records:
            for (a, note), res in zip(owners, self.w.create(obj, records)):
                if res.get("success"):
                    self.idmap.setdefault(obj.lower(), {})[a["source_id"]] = res["id"]
                    results.append((a["id"], "DONE", res["id"], "record", None, note))
                else:
                    results.append((a["id"], "ERROR", None, None, result_error(res), note))
        self._record(results)

    def _update_parents(self, step, batch) -> None:
        obj, pf = step.object_api_name, step.parent_field
        current = {
            r["id"]: r.get(pf.lower())
            for r in self.w.query_in(f"SELECT Id, {pf} FROM {obj} WHERE Id IN ({{ids}})", [a["target_id"] for a in batch])
        }
        results, updates, owners = [], [], []
        for a in batch:
            before = a["before"].get(pf)
            if a["target_id"] not in current:
                results.append((a["id"], "SKIPPED", None, None, None, "The target record no longer exists."))
            elif (current[a["target_id"]] or None) != (before or None):
                results.append((a["id"], "SKIPPED", None, None, None,
                                "Skipped: the parent changed in the target after the plan was made."))
            else:
                updates.append({"Id": a["target_id"], pf: a["target_parent_id"]})
                owners.append(a)
        if updates:
            for a, res in zip(owners, self.w.update(obj, updates)):
                if res.get("success"):
                    results.append((a["id"], "DONE", a["target_id"], "update", None, None))
                else:
                    results.append((a["id"], "ERROR", None, None, result_error(res), None))
        self._record(results)

    def _link_record(self, doc_id: str, parent_id: str, payload: dict) -> dict:
        rec = {"ContentDocumentId": doc_id, "LinkedEntityId": parent_id,
               "ShareType": payload.get("share_type") if payload.get("share_type") in ("V", "C", "I") else "V"}
        if payload.get("visibility"):
            rec["Visibility"] = payload["visibility"]
        return rec

    def _create_links(self, step, batch) -> None:
        results, recs, owners = [], [], []
        for a in batch:
            tp = self._parent(step, a)
            if not tp:
                results.append((a["id"], "ERROR", None, None, "The parent record was not created.", None))
                continue
            recs.append(self._link_record(a["target_id"], tp, a["payload"]))
            owners.append(a)
        if recs:
            for a, res in zip(owners, self.w.create("ContentDocumentLink", recs)):
                if res.get("success"):
                    results.append((a["id"], "DONE", res["id"], "link", None, None))
                elif "DUPLICATE" in result_error(res).upper():
                    results.append((a["id"], "SKIPPED", None, None, None, "Already linked."))
                else:
                    results.append((a["id"], "ERROR", None, None, result_error(res), None))
        self._record(results)

    def _upload(self, tp: str, title: str, path: str, data: bytes) -> str:
        cv = self.w.create_content_version({"Title": title, "PathOnClient": path, "FirstPublishLocationId": tp}, path, data)
        rows = list(self.w.query_in("SELECT Id, ContentDocumentId FROM ContentVersion WHERE Id IN ({ids})", [cv]))
        return rows[0]["contentdocumentid"]

    def _create_files(self, step, batch) -> None:
        for a in batch:
            self.stop()
            p = a["payload"]
            tp = self._parent(step, a)
            try:
                if not tp:
                    raise SFError("The parent record was not created.")
                if a["source_id"] in self.docmap:  # same file under another parent: link only
                    res = self.w.create("ContentDocumentLink", [self._link_record(self.docmap[a["source_id"]], tp, p)])[0]
                    if not res.get("success"):
                        raise SFError(result_error(res))
                    self._record([(a["id"], "DONE", res["id"], "link", None, "File already copied; link created.")])
                    continue
                data = self.src.get_blob(f"{self.src.base}/sobjects/ContentVersion/{p['version_id']}/VersionData")
                path = p.get("path_on_client") or p.get("title") or "file"
                doc = self._upload(tp, p.get("title") or path, path, data)
                self.docmap[a["source_id"]] = doc
                self._record([(a["id"], "DONE", doc, "document", None, None)])
            except SFError as e:
                self._record([(a["id"], "ERROR", None, None, str(e), None)])

    def _create_attachments(self, step, batch) -> None:
        for a in batch:
            self.stop()
            p = a["payload"]
            tp = self._parent(step, a)
            try:
                if not tp:
                    raise SFError("The parent record was not created.")
                body = self.src.get_blob(f"{self.src.base}/sobjects/Attachment/{a['source_id']}/Body")
                name = p.get("name") or "attachment"
                if p.get("as_file"):
                    title = name.rsplit(".", 1)[0] if "." in name else name
                    doc = self._upload(tp, title, name, body)
                    self._record([(a["id"], "DONE", doc, "document", None, None)])
                else:
                    rec = {"ParentId": tp, "Name": name, "Body": base64.b64encode(body).decode()}
                    if p.get("content_type"):
                        rec["ContentType"] = p["content_type"]
                    res = self.w.create("Attachment", [rec])[0]
                    if not res.get("success"):
                        raise SFError(result_error(res))
                    self._record([(a["id"], "DONE", res["id"], "record", None, None)])
            except SFError as e:
                self._record([(a["id"], "ERROR", None, None, str(e), None)])


def apply_fix(fix_id: int, ev: threading.Event, types: list[str], clients: dict | None = None) -> None:
    def stop():
        if ev.is_set():
            raise Cancelled()

    fx, run, pipeline, steps, conns, _, writer_conn, problem = _load(fix_id)
    _set(fix_id, status="APPLYING", error="", applied_types=json.dumps(types),
         apply_started_at=fx.apply_started_at or utcnow(), finished_at=None)
    try:
        if clients:
            src, writer = clients["SOURCE"], clients["WRITER"]
        else:
            if problem:
                raise SFError(problem)
            src, writer = get_client(conns["SOURCE"]), get_writer(writer_conn)
            _set(fix_id, applied_by=writer_conn.run_as_username)
        say(fix_id, f"Applying {', '.join(types)} to the target org {fx.target_org_name} ({fx.target_org_id})")
        ap = Applier(fix_id, steps, RunDB(run.run_db_path), FixDB(fx.db_path), src, writer, stop)
        ap.run(types)
        _set(fix_id, status="APPLIED", finished_at=utcnow())
        say(fix_id, f"Applied: {ap.done:,} done, {ap.errors:,} errors, {ap.skipped:,} skipped")
        if json.loads(fx.options or "{}").get("verify_after_apply", True) and not clients:
            from .runner import create_run, start_run

            with Session(get_engine()) as s:
                vr = create_run(s, pipeline.id)
            _set(fix_id, verify_run_id=vr.id)
            start_run(vr.id)
            say(fix_id, f"Started verification analysis run #{vr.id}")
    except Cancelled:
        _set(fix_id, status="CANCELLED", finished_at=utcnow())
        say(fix_id, "Cancelled. Finished actions are kept; apply again to continue.")
    except Exception as e:
        log.debug(traceback.format_exc())
        _set(fix_id, status="FAILED", error=str(e), finished_at=utcnow())
        say(fix_id, f"FAILED: {e}")


# -- rollback ----------------------------------------------------------------------------
def rollback_fix(fix_id: int, ev: threading.Event, clients: dict | None = None) -> None:
    fx, run, pipeline, steps, conns, _, writer_conn, problem = _load(fix_id)
    by_id = {s.id: s for s in steps}
    _set(fix_id, status="ROLLING_BACK", error="")
    try:
        if clients:
            writer = clients["WRITER"]
        else:
            if problem:
                raise SFError(problem)
            writer = get_writer(writer_conn)
        fdb = FixDB(fx.db_path)
        done = fdb.fetch("status = 'DONE'", order="seq DESC")
        say(fix_id, f"Rolling back {len(done):,} applied actions in reverse order")
        undone = errors = 0
        i = 0
        while i < len(done):
            if ev.is_set():
                raise Cancelled()
            a = done[i]
            if a["result_kind"] == "update":
                batch = [a]
                while i + len(batch) < len(done) and done[i + len(batch)]["result_kind"] == "update" \
                        and done[i + len(batch)]["step_id"] == a["step_id"] and len(batch) < 200:
                    batch.append(done[i + len(batch)])
                step = by_id[a["step_id"]]
                pf = step.parent_field
                res = writer.update(step.object_api_name, [{"Id": b["target_id"], pf: b["before"].get(pf)} for b in batch])
            else:
                batch = [a]
                while i + len(batch) < len(done) and done[i + len(batch)]["result_kind"] != "update" and len(batch) < 200:
                    batch.append(done[i + len(batch)])
                res = writer.delete([b["result_id"] for b in batch])
            out = []
            for b, r in zip(batch, res):
                if r.get("success") or "ENTITY_IS_DELETED" in result_error(r):
                    out.append((b["id"], "ROLLED_BACK", None, None, None, None))
                    undone += 1
                else:
                    out.append((b["id"], "ROLLBACK_ERROR", None, None, result_error(r), None))
                    errors += 1
            fdb.set_results(out)
            i += len(batch)
        _set(fix_id, status="ROLLED_BACK", finished_at=utcnow())
        say(fix_id, f"Rollback finished: {undone:,} undone, {errors:,} errors")
    except Cancelled:
        _set(fix_id, status="FAILED", error="Rollback cancelled part-way; roll back again to finish.", finished_at=utcnow())
        say(fix_id, "Rollback cancelled")
    except Exception as e:
        _set(fix_id, status="FAILED", error=f"Rollback failed: {e}", finished_at=utcnow())
        say(fix_id, f"Rollback FAILED: {e}")
