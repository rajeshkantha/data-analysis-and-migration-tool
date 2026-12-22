"""Phase 2 write client. Used only by the fix runner, only against the TARGET org.

The Phase 1 analysis never builds one of these, so analysis stays read-only by construction.
"""
import json

from .client import SFClient, chunks

BATCH = 200  # sObject Collections limit


def result_error(res: dict) -> str:
    errs = res.get("errors") or []
    return "; ".join(f"{e.get('statusCode', '')}: {e.get('message', '')}" for e in errs) or "Unknown error"


class SFWriter(SFClient):
    def create(self, sobject: str, records: list[dict]) -> list[dict]:
        out: list[dict] = []
        for part in chunks(records, BATCH):
            body = {"allOrNone": False, "records": [{"attributes": {"type": sobject}, **r} for r in part]}
            out.extend(self._request("POST", f"{self.base}/composite/sobjects", json=body).json())
        return out

    def update(self, sobject: str, records: list[dict]) -> list[dict]:
        out: list[dict] = []
        for part in chunks(records, BATCH):
            body = {"allOrNone": False, "records": [{"attributes": {"type": sobject}, **r} for r in part]}
            out.extend(self._request("PATCH", f"{self.base}/composite/sobjects", json=body).json())
        return out

    def delete(self, ids: list[str]) -> list[dict]:
        out: list[dict] = []
        for part in chunks(ids, BATCH):
            out.extend(
                self._request(
                    "DELETE", f"{self.base}/composite/sobjects", params={"ids": ",".join(part), "allOrNone": "false"}
                ).json()
            )
        return out

    def create_content_version(self, fields: dict, filename: str, data: bytes) -> str:
        """Multipart insert, so large files are not base64-encoded into JSON."""
        r = self._request(
            "POST",
            f"{self.base}/sobjects/ContentVersion",
            files={
                "entity_content": (None, json.dumps(fields), "application/json"),
                "VersionData": (filename or "file", data, "application/octet-stream"),
            },
        )
        return r.json()["id"]
