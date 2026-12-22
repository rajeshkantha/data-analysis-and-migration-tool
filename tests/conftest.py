import re

import pytest

from app import crypto
from app.config import settings
from app.db import reset_engine


@pytest.fixture(autouse=True)
def isolated_data_dir(tmp_path):
    settings.data_dir = tmp_path / "data"
    settings.secret_key = ""
    reset_engine()
    crypto.reset()
    yield
    reset_engine()


class FakeOrg:
    """Minimal stand-in for SFClient: in-memory records, naive SOQL handling."""

    def __init__(self, data: dict[str, list[dict]], fields: dict[str, list[str]] | None = None):
        self.data = {k.lower(): [{kk.lower(): vv for kk, vv in r.items()} for r in v] for k, v in data.items()}
        self.fields = fields or {}
        self.base = "/services/data/v62.0"
        self.queries: list[str] = []
        self.writes: list[tuple] = []

    def _obj(self, soql: str) -> str:
        return re.search(r"\bFROM\s+(\w+)", soql, re.I).group(1).lower()

    REF_TO = {"accountid": ["Account"], "parentid": ["Account"], "reportstoid": ["Contact"]}

    def describe(self, obj: str) -> dict:
        names = self.fields.get(obj) or sorted({k for r in self.data.get(obj.lower(), []) for k in r})
        out = []
        for n in names:
            ref = self.REF_TO.get(n.lower())
            out.append({"name": n, "label": n, "type": "id" if n.lower() == "id" else "reference" if ref else "string",
                        "referenceTo": ref or [], "nameField": n.lower() == "name", "length": 255,
                        "createable": n.lower() != "id"})
        return {"fields": out}

    def count(self, soql: str) -> int:
        return len(self.data.get(self._obj(soql), []))

    def query_all(self, soql: str):
        self.queries.append(soql)
        yield from (dict(r) for r in self.data.get(self._obj(soql), []))

    def query_in(self, template: str, values, chunk_size: int = 200):
        field = re.search(r"(\w+) IN \(\{ids\}\)", template).group(1).lower()
        vals = {v.lower() for v in values}
        for r in self.data.get(self._obj(template), []):
            if str(r.get(field, "")).lower() in vals:
                yield dict(r)

    def bulk_query(self, soql, should_stop=None):
        return self.query_all(soql)

    def get_blob(self, path: str) -> bytes:
        m = re.search(r"ContentVersion/(\w+)/VersionData", path)
        if m:  # lets the fake target reproduce the source checksum after an upload
            cv = next(r for r in self.data.get("contentversion", []) if r.get("id") == m.group(1))
            return f"checksum:{cv['checksum']}".encode()
        return b"body:" + path.encode()

    # -- writer side (Phase 2) ------------------------------------------------------
    _seq = 0

    def _new_id(self, prefix: str) -> str:
        FakeOrg._seq += 1
        return f"{prefix}NEW{FakeOrg._seq:012d}"[:18].ljust(18, "A")

    def create(self, sobject: str, records: list[dict]) -> list[dict]:
        out = []
        for rec in records:
            row = {k.lower(): v for k, v in rec.items()}
            if row.get("name") == "FAIL":
                out.append({"success": False, "errors": [{"statusCode": "FIELD_CUSTOM_VALIDATION_EXCEPTION", "message": "nope"}]})
                continue
            row["id"] = self._new_id(sobject[:3])
            self.data.setdefault(sobject.lower(), []).append(row)
            out.append({"id": row["id"], "success": True, "errors": []})
        self.writes.append(("create", sobject, len(records)))
        return out

    def update(self, sobject: str, records: list[dict]) -> list[dict]:
        out = []
        rows = {r.get("id"): r for r in self.data.get(sobject.lower(), [])}
        for rec in records:
            row = rows.get(rec["Id"])
            if row is None:
                out.append({"success": False, "errors": [{"statusCode": "ENTITY_IS_DELETED", "message": "gone"}]})
                continue
            row.update({k.lower(): v for k, v in rec.items() if k != "Id"})
            out.append({"id": rec["Id"], "success": True, "errors": []})
        self.writes.append(("update", sobject, len(records)))
        return out

    def delete(self, ids: list[str]) -> list[dict]:
        ids = set(ids)
        for obj, rows in self.data.items():
            keep = []
            for r in rows:
                gone = r.get("id") in ids or (obj in ("contentversion", "contentdocumentlink") and r.get("contentdocumentid") in ids)
                if not gone:
                    keep.append(r)
            self.data[obj] = keep
        self.writes.append(("delete", "*", len(ids)))
        return [{"id": i, "success": True, "errors": []} for i in ids]

    def create_content_version(self, fields: dict, filename: str, data: bytes) -> str:
        text = data.decode(errors="ignore")
        checksum = text.split(":", 1)[1] if text.startswith("checksum:") else __import__("hashlib").md5(data).hexdigest()
        cv_id, doc_id = self._new_id("068"), self._new_id("069")
        title = fields["Title"]
        ext = filename.rsplit(".", 1)[1] if "." in filename else None
        self.data.setdefault("contentversion", []).append({
            "id": cv_id, "contentdocumentid": doc_id, "title": title, "fileextension": ext,
            "contentsize": len(data), "checksum": checksum, "pathonclient": filename})
        self.data.setdefault("contentdocumentlink", []).append(
            {"id": self._new_id("06A"), "contentdocumentid": doc_id, "linkedentityid": fields["FirstPublishLocationId"]})
        self.writes.append(("upload", filename, len(data)))
        return cv_id


@pytest.fixture
def fake_org():
    return FakeOrg
