"""Read-only Salesforce client (design section 13).

It exposes only query, describe and download methods, so Phase 1 cannot write to an org
by construction. The one POST it makes creates a Bulk 2.0 *query* job.
"""
import re
from collections.abc import Callable, Iterable, Iterator
from urllib.parse import quote

import requests

from .auth import AuthProvider

_SAFE_VALUE = re.compile(r"^[A-Za-z0-9]{1,64}$")


class SFError(Exception):
    pass


def flatten(record: dict, prefix: str = "") -> dict:
    """REST record -> {lower-case dotted field name: value}."""
    out: dict = {}
    for key, value in record.items():
        if key == "attributes":
            continue
        name = f"{prefix}{key}".lower()
        if isinstance(value, dict) and "attributes" in value:
            out.update(flatten(value, name + "."))
        else:
            out[name] = value
    return out


def chunks(items: list, size: int) -> Iterator[list]:
    for i in range(0, len(items), size):
        yield items[i : i + size]


class SFClient:
    def __init__(self, provider: AuthProvider, api_version: str) -> None:
        self.provider = provider
        self.api_version = api_version.lstrip("v")
        self.http = requests.Session()
        self._describe_cache: dict[str, dict] = {}
        self._global_cache: list[dict] | None = None

    @property
    def base(self) -> str:
        return f"/services/data/v{self.api_version}"

    # -- transport -------------------------------------------------------
    def _request(self, method: str, path: str, **kwargs) -> requests.Response:
        headers = kwargs.pop("headers", {})
        r = None
        for attempt in (0, 1):
            instance_url, token = self.provider.get_session(force=attempt == 1)
            url = path if path.startswith("http") else instance_url + path
            try:
                r = self.http.request(
                    method,
                    url,
                    headers={"Authorization": f"Bearer {token}", **headers},
                    timeout=300,
                    **kwargs,
                )
            except requests.RequestException as e:
                raise SFError(f"Network error calling Salesforce: {e}") from e
            if r.status_code == 401 and attempt == 0:
                continue  # INVALID_SESSION_ID: get a new token and retry once
            break
        assert r is not None
        if r.status_code >= 400:
            raise SFError(f"HTTP {r.status_code}: {self._error_text(r)}")
        return r

    @staticmethod
    def _error_text(r: requests.Response) -> str:
        try:
            body = r.json()
        except ValueError:
            return r.text[:500]
        if isinstance(body, list) and body:
            return "; ".join(f"{e.get('errorCode', '')}: {e.get('message', '')}" for e in body)
        if isinstance(body, dict):
            return f"{body.get('errorCode') or body.get('error', '')}: {body.get('message') or body.get('error_description', '')}"
        return str(body)[:500]

    # -- queries -----------------------------------------------------------
    def query_all(self, soql: str) -> Iterator[dict]:
        r = self._request("GET", f"{self.base}/query", params={"q": soql}).json()
        while True:
            for rec in r.get("records", []):
                yield flatten(rec)
            if r.get("done", True) or not r.get("nextRecordsUrl"):
                return
            r = self._request("GET", r["nextRecordsUrl"]).json()

    def count(self, soql: str) -> int:
        return int(self._request("GET", f"{self.base}/query", params={"q": soql}).json()["totalSize"])

    def query_in(self, template: str, values: Iterable[str], chunk_size: int = 200) -> Iterator[dict]:
        """Run `template` (with an {ids} placeholder) once per chunk of values."""
        vals = sorted({v for v in values if v})
        for v in vals:
            if not _SAFE_VALUE.match(v):
                raise SFError(f"Unsafe value in IN list: {v!r}")
        for part in chunks(vals, chunk_size):
            ids = ",".join(f"'{v}'" for v in part)
            yield from self.query_all(template.format(ids=ids))

    def bulk_query(self, soql: str, should_stop: Callable[[], None] | None = None) -> Iterator[dict]:
        from .bulk import bulk_query

        return bulk_query(self, soql, should_stop)

    # -- metadata ----------------------------------------------------------
    def describe_global(self) -> list[dict]:
        if self._global_cache is None:
            body = self._request("GET", f"{self.base}/sobjects").json()
            self._global_cache = [
                {"name": s["name"], "label": s["label"]} for s in body["sobjects"] if s.get("queryable")
            ]
        return self._global_cache

    def describe(self, sobject: str) -> dict:
        key = sobject.lower()
        if key not in self._describe_cache:
            self._describe_cache[key] = self._request(
                "GET", f"{self.base}/sobjects/{quote(sobject)}/describe"
            ).json()
        return self._describe_cache[key]

    def userinfo(self) -> dict:
        return self._request("GET", "/services/oauth2/userinfo").json()

    def org_info(self) -> dict:
        recs = list(self.query_all("SELECT Id, Name, IsSandbox FROM Organization"))
        return recs[0] if recs else {}

    def get_blob(self, path: str) -> bytes:
        return self._request("GET", path).content
