"""Smoke tests for the web UI (no live org)."""
import io
import json
import re

import pytest
from fastapi.testclient import TestClient

from app.main import create_app


@pytest.fixture
def client():
    with TestClient(create_app()) as c:
        yield c


def _id_from(url: str, kind: str) -> int:
    return int(re.search(rf"/{kind}/(\d+)", url).group(1))


def test_project_pipeline_and_idfields_flow(client):
    r = client.get("/healthz")
    assert r.json() == {"status": "ok"}

    r = client.post("/projects", data={"name": "Acme Corp", "description": "test"})
    assert r.status_code == 200
    pid = _id_from(str(r.url), "projects")
    assert "Acme Corp" in r.text

    assert client.get(f"/projects/{pid}/orgs").status_code == 200

    r = client.post(f"/projects/{pid}/pipelines", data={"template": "account_contact"})
    plid = _id_from(str(r.url), "pipelines")
    assert "Id fields needed" in r.text  # template uses S1/S2 with no config yet

    # Run is refused while orgs and Id fields are missing
    r = client.post(f"/pipelines/{plid}/runs")
    assert "Cannot start the run" in r.text and "Reference Id" in r.text

    # Configure via the inline prompt, then via import
    r = client.post(f"/projects/{pid}/idfields", data={
        "object_api_name": "Account", "kind": "REFERENCE_ID", "source_field": "Id",
        "target_field": "Legacy_Id__c", "id_length": "AUTO", "next": f"/pipelines/{plid}"})
    assert f"/pipelines/{plid}" in str(r.url)
    payload = {"Account": {"external_id": {"source_field": "ERP__c", "target_field": "ERP_No__c"}}}
    r = client.post(f"/projects/{pid}/idfields/import",
                    files={"file": ("id_fields.json", io.BytesIO(json.dumps(payload).encode()), "application/json")})
    assert "Imported 1" in r.text
    exported = client.get(f"/projects/{pid}/idfields/export").json()
    assert exported["Account"]["reference_id"]["target_field"] == "Legacy_Id__c"
    assert exported["Account"]["external_id"]["target_field"] == "ERP_No__c"
    assert "Id fields needed" not in client.get(f"/pipelines/{plid}").text

    # Add, edit and preview a step
    r = client.post(f"/pipelines/{plid}/steps", data={
        "step_type": "FILES", "name": "Files", "parent_step_id": "", "strategies": "CHECKSUM",
        "norm_trim": "1", "norm_lower": "1"})
    assert "Step &#39;Files&#39; added" in r.text or "Step 'Files' added" in r.text
    r = client.post(f"/pipelines/{plid}/steps", data={"step_type": "RECORD", "object_api_name": "Case", "strategies": "BOGUS"})
    assert "Unknown strategy" in r.text

    export = client.get(f"/pipelines/{plid}/export").json()
    assert [s["object"] for s in export["steps"]] == ["Account", "Contact", "ContentDocumentLink"]
    r = client.post(f"/projects/{pid}/pipelines/import",
                    files={"file": ("p.json", io.BytesIO(json.dumps(export).encode()), "application/json")})
    assert "Pipeline imported" in r.text

    r = client.post(f"/pipelines/{plid}/clone")
    assert "(copy)" in r.text

    # Validation now only complains about the orgs
    r = client.post(f"/pipelines/{plid}/runs")
    assert "No source org is connected" in r.text
    assert "Reference Id" not in r.text.split("Cannot start the run")[1].split("</div>")[0]


def test_org_save_validation(client):
    r = client.post("/projects", data={"name": "Orgs"})
    pid = _id_from(str(r.url), "projects")
    r = client.post(f"/projects/{pid}/orgs/SOURCE", data={"auth_type": "CLIENT_CREDENTIALS", "my_domain_url": "acme.my.salesforce.com"})
    assert "required" in r.text
    r = client.post(f"/projects/{pid}/orgs/TARGET", data={"auth_type": "WEB_SERVER", "login_host_choice": "SANDBOX"})
    assert "Authorize Org" in r.text
    r = client.get("/oauth/callback?state=nope&code=x")
    assert "could not be verified" in r.text


def test_run_report_pages_render(client, fake_org):
    """Run the acceptance pipeline against fake orgs, then render every run page."""
    import threading

    from sqlmodel import Session

    from app.config import settings
    from app.db import get_engine
    from app.engine.runner import execute_run
    from app.models import Run
    from tests.test_run_e2e import SOURCE, TARGET

    r = client.post("/projects", data={"name": "Pages"})
    pid = _id_from(str(r.url), "projects")
    client.post(f"/projects/{pid}/idfields", data={"object_api_name": "Account", "kind": "REFERENCE_ID",
                                                    "source_field": "Id", "target_field": "Legacy_Id__c"})
    client.post(f"/projects/{pid}/idfields", data={"object_api_name": "Account", "kind": "EXTERNAL_ID",
                                                    "source_field": "Name", "target_field": "Name"})
    r = client.post(f"/projects/{pid}/pipelines", data={"template": "account_contact_files"})
    plid = _id_from(str(r.url), "pipelines")
    with Session(get_engine()) as s:
        run = Run(pipeline_id=plid)
        s.add(run)
        s.commit()
        s.refresh(run)
        run.run_db_path = str(settings.runs_dir / f"run_{run.id}.db")
        s.add(run)
        s.commit()
        rid = run.id
    execute_run(rid, False, threading.Event(), clients={"SOURCE": fake_org(SOURCE), "TARGET": fake_org(TARGET)})

    page = client.get(f"/runs/{rid}")
    assert page.status_code == 200 and "COMPLETED" in page.text and "Analysis completed" in page.text
    assert client.get(f"/runs/{rid}/progress").status_code == 200
    rep = client.get(f"/runs/{rid}/report")
    assert rep.status_code == 200 and "Initech" in rep.text and "MISSING_IN_TARGET" in rep.text
    assert "Acme" in client.get(f"/runs/{rid}/report?gaps=0&q=acm").text
    steps = client.get(f"/pipelines/{plid}/export").json()["steps"]
    assert len(steps) == 4
    pipeline_page = client.get(f"/pipelines/{plid}")
    step_ids = [int(x) for x in re.findall(r"/steps/(\d+)/edit", pipeline_page.text)]
    files_step = step_ids[2]
    recs = client.get(f"/runs/{rid}/steps/{files_step}?status=GAPS")
    assert recs.status_code == 200 and "FILE_EXISTS_LINK_MISSING" in recs.text
    assert client.get(f"/steps/{files_step}/edit").status_code == 200
    gaps = client.get(f"/runs/{rid}/export/gaps/{files_step}")
    assert gaps.status_code == 200 and "FILE_EXISTS_LINK_MISSING" in gaps.text
    assert client.get(f"/runs/{rid}/export/matches/{step_ids[0]}").status_code == 200
    xlsx = client.get(f"/runs/{rid}/export.xlsx")
    assert xlsx.status_code == 200 and xlsx.content[:2] == b"PK"
    assert client.get(f"/projects/{pid}/idfields").status_code == 200
    assert client.get(f"/projects/{pid}").status_code == 200
    r = client.post(f"/runs/{rid}/delete")
    assert f"Run #{rid} deleted" in r.text
