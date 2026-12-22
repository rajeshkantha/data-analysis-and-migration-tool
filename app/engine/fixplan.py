"""Phase 2 planner: turns the output of an analysis run into a list of fix actions.

Nothing is written here; the planner only reads the source and target orgs.

    Analysis status            Fix action
    MISSING_IN_TARGET          CREATE_RECORD / CREATE_FILE / CREATE_ATTACHMENT
    PARENT_MISSING             same, if the parent is created by this fix; else MANUAL_REVIEW
    WRONG_PARENT               UPDATE_PARENT (re-point the lookup to the right target parent)
    FILE_EXISTS_LINK_MISSING   CREATE_LINK (ContentDocumentLink only, no re-upload)
    DUPLICATE / AMBIGUOUS /
    KEY_EMPTY                  MANUAL_REVIEW (never changed automatically)
"""
from collections.abc import Callable

from ..sf.client import SFClient
from .match import AMBIGUOUS, DUPLICATE, KEY_EMPTY, LINK_MISSING, MISSING, PARENT_MISSING, WRONG_PARENT
from .rundb import RunDB

CREATE_RECORD = "CREATE_RECORD"
UPDATE_PARENT = "UPDATE_PARENT"
CREATE_FILE = "CREATE_FILE"
CREATE_LINK = "CREATE_LINK"
CREATE_ATTACHMENT = "CREATE_ATTACHMENT"
MANUAL = "MANUAL_REVIEW"

APPLY_ORDER = [CREATE_RECORD, UPDATE_PARENT, CREATE_FILE, CREATE_LINK, CREATE_ATTACHMENT]
ACTION_TYPES = APPLY_ORDER + [MANUAL]
ACTION_LABELS = {
    CREATE_RECORD: "Create missing records",
    UPDATE_PARENT: "Re-parent wrongly linked records",
    CREATE_FILE: "Copy missing files",
    CREATE_LINK: "Link existing files",
    CREATE_ATTACHMENT: "Copy missing attachments",
    MANUAL: "Manual review",
}

DEFAULT_FIX_OPTIONS = {
    "create_records": True,
    "fix_wrong_parent": True,
    "create_files": True,
    "create_links": True,
    "create_attachments": True,
    "attachments_as_files": "auto",  # auto (follow the step's cross-type option) | always | never
    "exclude_fields": "",            # "Account.Rating, Contact.Description, Description"
    "verify_after_apply": True,
}

# Never copied: Ids, audit and system fields. OwnerId is left to default to the writing user.
SYSTEM_FIELDS = {
    "id", "ownerid", "createdbyid", "createddate", "lastmodifiedbyid", "lastmodifieddate", "systemmodstamp",
    "isdeleted", "masterrecordid", "lastactivitydate", "lastvieweddate", "lastreferenceddate",
    "jigsaw", "jigsawcompanyid", "cleanstatus",
}
MANUAL_REASONS = {
    DUPLICATE: "Several source records share the match key; decide which one belongs in the target.",
    AMBIGUOUS: "Several target records share the match key; there may be duplicates in the target.",
    KEY_EMPTY: "The match key is blank on the source record, so it cannot be matched safely.",
}
FILE_FIELDS = "Id, ContentDocumentId, Title, PathOnClient, FileExtension, ContentSize"


def parse_excludes(text: str) -> dict[str, set[str]]:
    out: dict[str, set[str]] = {}
    for part in (text or "").replace("\n", ",").split(","):
        part = part.strip()
        if not part:
            continue
        obj, _, fld = part.rpartition(".")
        out.setdefault((obj or "*").lower(), set()).add(fld.lower())
    return out


class Planner:
    def __init__(self, src: SFClient, tgt: SFClient, rdb: RunDB, steps: list, idcfg: dict, opts: dict,
                 say: Callable[[str], None], stop: Callable[[], None]) -> None:
        self.src, self.tgt, self.rdb = src, tgt, rdb
        self.steps = steps
        self.by_id = {s.id: s for s in steps}
        self.idcfg = idcfg
        self.opts = {**DEFAULT_FIX_OPTIONS, **opts}
        self.excludes = parse_excludes(self.opts["exclude_fields"])
        self.say, self.stop = say, stop
        self.matched: dict[int, dict[str, str]] = {}
        self.creates: dict[int, set[str]] = {}
        self.actions: list[dict] = []

    # -- helpers -----------------------------------------------------------------
    def _add(self, step, action_type: str, row: dict | None, **kw) -> dict:
        a = {
            "seq": len(self.actions) + 1,
            "step_id": step.id,
            "action_type": action_type,
            "object_name": step.object_api_name,
            "source_id": row.get("source_id") if row else None,
            "target_id": row.get("target_id") if row else None,
            "src_parent_id": row.get("src_parent_id") if row else None,
            "target_parent_id": None,
            "label": row.get("label") if row else None,
            "analysis_status": row.get("status") if row else None,
            "payload": {},
            "before": None,
            "status": "MANUAL" if action_type == MANUAL else "PLANNED",
            "note": None,
        }
        a.update(kw)
        self.actions.append(a)
        return a

    def _resolve_parent(self, step, src_parent_id: str | None) -> tuple[str | None, str | None]:
        parent = self.by_id.get(step.parent_step_id)
        if parent is None:
            return None, None
        tp = self.matched.get(parent.id, {}).get(src_parent_id)
        if tp:
            return tp, None
        if src_parent_id in self.creates.get(parent.id, set()):
            return "@" + src_parent_id, None
        return None, f"Parent {src_parent_id} is not in the target and is not created by this fix."

    def _manual(self, step, rows: list[dict]) -> None:
        for r in rows:
            reason = MANUAL_REASONS.get(r["status"])
            if reason:
                self._add(step, MANUAL, r, note=reason)

    # -- plan ----------------------------------------------------------------------
    def run(self) -> list[dict]:
        for step in self.steps:
            self.stop()
            if step.step_type == "RECORD":
                self.matched[step.id] = self.rdb.matched_pairs(step.id)
            n0 = len(self.actions)
            if step.step_type == "RECORD":
                self._plan_records(step)
            elif step.step_type == "FILES":
                self._plan_files(step)
            elif step.step_type == "ATTACHMENTS":
                self._plan_attachments(step)
            self.say(f"Step {step.seq} {step.name}: {len(self.actions) - n0:,} actions planned")
        return self.actions

    def _copy_fields(self, obj: str, parent_field: str) -> tuple[list[str], dict[str, list[str]], str | None]:
        """Fields to copy (target API names), reference fields -> referenceTo, Reference Id target field."""
        tdesc = self.tgt.describe(obj)
        snames = {f["name"].lower() for f in self.src.describe(obj)["fields"]}
        ex = self.excludes.get(obj.lower(), set()) | self.excludes.get("*", set())
        ref_cfg = self.idcfg.get((obj.lower(), "REFERENCE_ID"))
        ref_target = None
        fields, refs = [], {}
        for f in tdesc["fields"]:
            name, low = f["name"], f["name"].lower()
            if ref_cfg and low == ref_cfg[1].lower() and f.get("createable"):
                ref_target = name
                continue
            if not f.get("createable") or low in SYSTEM_FIELDS or low in ex or low not in snames:
                continue
            if f["type"] in ("base64",) or low == (parent_field or "").lower():
                continue
            if f["type"] == "reference":
                refs[name] = list(f.get("referenceTo") or [])
            fields.append(name)
        return fields, refs, ref_target

    def _record_type_map(self, obj: str) -> dict[str, str]:
        def by_name(client):
            return {
                r["id"]: r["developername"]
                for r in client.query_all(
                    f"SELECT Id, DeveloperName, SobjectType FROM RecordType WHERE SobjectType = '{obj}'"
                )
                if (r.get("sobjecttype") or obj).lower() == obj.lower()
            }
        src_rt = by_name(self.src)
        tgt_by_dev = {dev: rid for rid, dev in by_name(self.tgt).items()}
        return {sid: tgt_by_dev[dev] for sid, dev in src_rt.items() if dev in tgt_by_dev}

    def _plan_records(self, step) -> None:
        obj = step.object_api_name
        rows = self.rdb.rows(step.id, [MISSING, PARENT_MISSING, WRONG_PARENT, DUPLICATE, AMBIGUOUS, KEY_EMPTY])
        to_create = [r for r in rows if r["status"] in (MISSING, PARENT_MISSING)] if self.opts["create_records"] else []
        if to_create:
            fields, refs, ref_target = self._copy_fields(obj, step.parent_field)
            ref_cfg = self.idcfg.get((obj.lower(), "REFERENCE_ID"))
            ref_source = ref_cfg[0] if ref_cfg else None
            select = ["Id"] + [f for f in fields if f.lower() != "id"]
            if ref_source and ref_source.lower() not in {s.lower() for s in select}:
                select.append(ref_source)
            values = {
                r["id"]: r
                for r in self.src.query_in(f"SELECT {', '.join(select)} FROM {obj} WHERE Id IN ({{ids}})",
                                           [r["source_id"] for r in to_create])
            }
            rt_map = self._record_type_map(obj) if any(f.lower() == "recordtypeid" for f in fields) else {}
            created = self.creates.setdefault(step.id, set())
            for r in to_create:
                self.stop()
                v = values.get(r["source_id"])
                if v is None:
                    self._add(step, MANUAL, r, note="The source record no longer exists.")
                    continue
                tp = None
                if step.parent_step_id:
                    tp, reason = self._resolve_parent(step, r["src_parent_id"])
                    if tp is None:
                        self._add(step, MANUAL, r, note=reason)
                        continue
                payload, ref_values, notes = {}, {}, []
                for f in fields:
                    val = v.get(f.lower())
                    if val is None:
                        continue
                    if f.lower() == "recordtypeid":
                        if val in rt_map:
                            payload[f] = rt_map[val]
                        else:
                            notes.append("Record type has no match in the target; the default is used.")
                        continue
                    if f in refs:
                        ref_values[f] = val
                    else:
                        payload[f] = val
                if ref_target:
                    payload[ref_target] = v.get((ref_source or "id").lower())
                self._add(step, CREATE_RECORD, r, target_parent_id=tp,
                          payload={"fields": payload, "refs": {f: {"value": val, "to": refs[f]} for f, val in ref_values.items()}},
                          note=" ".join(notes) or None)
                created.add(r["source_id"])
        if self.opts["fix_wrong_parent"] and step.parent_field:
            for r in rows:
                if r["status"] == WRONG_PARENT:
                    self._add(step, UPDATE_PARENT, r, target_parent_id=r["tgt_parent_id"],
                              payload={"field": step.parent_field},
                              before={step.parent_field: r["actual_parent_id"]},
                              note=f"Now under {r['actual_parent_id'] or 'no parent'}; should be under {r['tgt_parent_id']}.")
        self._manual(step, rows)

    def _plan_files(self, step) -> None:
        rows = self.rdb.rows(step.id, [MISSING, PARENT_MISSING, LINK_MISSING, DUPLICATE, AMBIGUOUS, KEY_EMPTY])
        need_meta = [r for r in rows if r["status"] in (MISSING, PARENT_MISSING)] if self.opts["create_files"] else []
        links = [r for r in rows if r["status"] == LINK_MISSING] if self.opts["create_links"] else []
        doc_ids = {r["source_id"] for r in need_meta + links}
        versions = {v["contentdocumentid"]: v for v in self.src.query_in(
            f"SELECT {FILE_FIELDS} FROM ContentVersion WHERE IsLatest = true AND ContentDocumentId IN ({{ids}})",
            [r["source_id"] for r in need_meta])} if need_meta else {}
        share = {}
        if doc_ids:
            for l in self.src.query_in(
                "SELECT ContentDocumentId, LinkedEntityId, ShareType, Visibility FROM ContentDocumentLink "
                "WHERE ContentDocumentId IN ({ids})", doc_ids):
                share[(l["contentdocumentid"], l["linkedentityid"])] = (l.get("sharetype"), l.get("visibility"))
        for r in need_meta:
            tp, reason = (r["tgt_parent_id"], None) if r["status"] == MISSING else self._resolve_parent(step, r["src_parent_id"])
            if tp is None:
                self._add(step, MANUAL, r, note=reason)
                continue
            v = versions.get(r["source_id"])
            if v is None:
                self._add(step, MANUAL, r, note="The source file no longer exists.")
                continue
            st, vis = share.get((r["source_id"], r["src_parent_id"]), (None, None))
            self._add(step, CREATE_FILE, r, target_parent_id=tp, payload={
                "version_id": v["id"], "title": v.get("title"), "path_on_client": v.get("pathonclient"),
                "size": v.get("contentsize"), "share_type": st, "visibility": vis})
        for r in links:
            st, vis = share.get((r["source_id"], r["src_parent_id"]), (None, None))
            self._add(step, CREATE_LINK, r, target_parent_id=r["tgt_parent_id"],
                      payload={"share_type": st, "visibility": vis},
                      note="The file is already in the target; only the link is created.")
        self._manual(step, rows)

    def _plan_attachments(self, step) -> None:
        import json as _json

        rows = self.rdb.rows(step.id, [MISSING, PARENT_MISSING, DUPLICATE, AMBIGUOUS, KEY_EMPTY])
        todo = [r for r in rows if r["status"] in (MISSING, PARENT_MISSING)] if self.opts["create_attachments"] else []
        mode = self.opts["attachments_as_files"]
        as_file = mode == "always" or (mode == "auto" and bool(_json.loads(step.options or "{}").get("cross_type")))
        meta = {a["id"]: a for a in self.src.query_in(
            "SELECT Id, ParentId, Name, ContentType, BodyLength FROM Attachment WHERE Id IN ({ids})",
            [r["source_id"] for r in todo])} if todo else {}
        for r in todo:
            tp, reason = (r["tgt_parent_id"], None) if r["status"] == MISSING else self._resolve_parent(step, r["src_parent_id"])
            if tp is None:
                self._add(step, MANUAL, r, note=reason)
                continue
            a = meta.get(r["source_id"])
            if a is None:
                self._add(step, MANUAL, r, note="The source attachment no longer exists.")
                continue
            self._add(step, CREATE_ATTACHMENT, r, target_parent_id=tp, payload={
                "name": a.get("name"), "content_type": a.get("contenttype"), "size": a.get("bodylength"),
                "as_file": as_file}, note="Copied as a File (ContentVersion)." if as_file else None)
        self._manual(step, rows)
