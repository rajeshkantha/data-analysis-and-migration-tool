"""Bulk API 2.0 query -> stream of rows (lower-case keys, '' -> None)."""
import csv
import io
import time
from collections.abc import Callable, Iterator

from .client import SFClient, SFError

POLL_SECONDS = 3
MAX_WAIT_SECONDS = 4 * 3600
PAGE_SIZE = 50000


def bulk_query(
    client: SFClient, soql: str, should_stop: Callable[[], None] | None = None
) -> Iterator[dict]:
    job = client._request(
        "POST",
        f"{client.base}/jobs/query",
        json={"operation": "query", "query": soql, "contentType": "CSV"},
    ).json()
    job_id = job["id"]

    waited = 0
    while True:
        state = client._request("GET", f"{client.base}/jobs/query/{job_id}").json()
        s = state.get("state")
        if s == "JobComplete":
            break
        if s in ("Failed", "Aborted"):
            raise SFError(f"Bulk query job {job_id} {s}: {state.get('errorMessage', '')}")
        if should_stop:
            should_stop()
        if waited > MAX_WAIT_SECONDS:
            raise SFError(f"Bulk query job {job_id} did not finish in time")
        time.sleep(POLL_SECONDS)
        waited += POLL_SECONDS

    locator = None
    while True:
        params = {"maxRecords": PAGE_SIZE}
        if locator:
            params["locator"] = locator
        r = client._request(
            "GET",
            f"{client.base}/jobs/query/{job_id}/results",
            params=params,
            headers={"Accept": "text/csv"},
        )
        r.encoding = "utf-8"
        reader = csv.DictReader(io.StringIO(r.text))
        for row in reader:
            yield {k.lower(): (v if v != "" else None) for k, v in row.items()}
        if should_stop:
            should_stop()
        locator = r.headers.get("Sforce-Locator")
        if not locator or locator == "null":
            return
