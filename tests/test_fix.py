"""Phase 2: plan fixes from an analysis run, apply them to the (fake) target, verify, roll back."""
import json
import threading

from sqlmodel import Session

from app.config import settings
from app.db import get_engine
from app.engine import report
from app.engine.fixapply import apply_fix, fixes_dir, plan_fix, rollback_fix
from app.engine.fixdb import FixDB
from app.engine.fixplan import APPLY_ORDER
from app.engine.runner import create_run, execute_run
from app.models import FixRun, Pipeline, Project, Run
from app.services.pipelines import apply_definition, load_template, ordered_steps, save_id_config
from tests.test_run_e2e import SOURCE, TARGET


def _setup():
    with Session(get_engine()) as s:
        project = Project(name="Fix")
        s.add(project)
        s.commit()
        s.refresh(project)
        save_id_config(s, project.id, "Account", "REFERENCE_ID", "Id", "Legacy_Id__c")
        save_id_config(s, project.id, "Account", "EXTERNAL_ID", "Name", "Name")
        pipeline = Pipeline(project_id=project.id, name="Fix pipeline")
        s.add(pipeline)
        s.commit()
        s.refresh(pipeline)
        apply_definition(s, pipeline, load_template("account_contact_files"))
        run = create_run(s, pipeline.id)
        return pipeline.id, run.id


def _analyse(pipeline_id, src, tgt) -> tuple[int, dict]:
    with Session(get_engine()) as s:
        run_id = create_run(s, pipeline_id).id
    execute_run(run_id, False, threading.Event(), clients={"SOURCE": src, "TARGET": tgt})
    with Session(get_engine()) as s:
        run = s.get(Run, run_id)
        assert run.status == "COMPLETED", run.log + run.error
        steps = ordered_steps(s, pipeline_id)
        results = report.step_results(s, run_id)
        return run_id, {st.name: results[st.id] for st in steps}


def _new_fix(pipeline_id, run_id, **opts) -> int:
    with Session(get_engine()) as s:
        fx = FixRun(analysis_run_id=run_id, pipeline_id=pipeline_id, options=json.dumps(opts),
                    target_org_id="00DT0000000TGT", target_org_name="Target")
        s.add(fx)
        s.commit()
        s.refresh(fx)
        fx.db_path = str(fixes_dir() / f"fix_{fx.id}.db")
        s.add(fx)
        s.commit()
        return fx.id


def test_plan_apply_verify_and_rollback(fake_org):
    src, tgt = fake_org(SOURCE), fake_org(TARGET)
    pipeline_id, _ = _setup()
    run_id, before = _analyse(pipeline_id, src, tgt)
    assert before["Contacts"].wrong_parent == 1

    # -- plan (read-only) -------------------------------------------------------------
    fix_id = _new_fix(pipeline_id, run_id)
    plan_fix(fix_id, threading.Event(), clients={"SOURCE": src, "TARGET": tgt})
    assert tgt.writes == [], "planning must not write"
    with Session(get_engine()) as s:
        fx = s.get(FixRun, fix_id)
        assert fx.status == "PLANNED", fx.log + fx.error
    fdb = FixDB(fx.db_path)
    by_type = {}
    for a in fdb.fetch():
        by_type.setdefault(a["action_type"], []).append(a)
    creates = {a["label"]: a for a in by_type["CREATE_RECORD"]}
    assert set(creates) == {"Initech", "003000000000002AAA", "003000000000003AAA"} or "Initech" in creates
    initech = creates["Initech"]
    assert initech["payload"]["fields"]["legacy_id__c"] == "001000000000003AAA"  # Reference Id stamped
    child_of_new = [a for a in by_type["CREATE_RECORD"] if a["src_parent_id"] == "001000000000003AAA"]
    assert child_of_new and child_of_new[0]["target_parent_id"] == "@001000000000003AAA"
    (reparent,) = by_type["UPDATE_PARENT"]
    assert reparent["target_id"] == "003T00000000005AAA"
    assert reparent["before"] == {"AccountId": "001T00000000002AAA"}
    assert reparent["target_parent_id"] == "001T00000000001AAA"
    assert [a["label"] for a in by_type["CREATE_LINK"]] == ["logo.png"]
    assert [a["label"] for a in by_type["CREATE_FILE"]] == ["deck.pptx"]

    # -- apply ---------------------------------------------------------------------------
    apply_fix(fix_id, threading.Event(), APPLY_ORDER, clients={"SOURCE": src, "WRITER": tgt})
    with Session(get_engine()) as s:
        fx = s.get(FixRun, fix_id)
        assert fx.status == "APPLIED", fx.log + fx.error
    assert fdb.count("status = 'ERROR'") == 0
    new_initech = next(r for r in tgt.data["account"] if r.get("name") == "Initech")
    c3 = next(r for r in tgt.data["contact"] if r.get("email") == "c@initech.com")
    assert c3["accountid"] == new_initech["id"]  # child created under the parent created by this fix
    e5 = next(r for r in tgt.data["contact"] if r["id"] == "003T00000000005AAA")
    assert e5["accountid"] == "001T00000000001AAA"  # re-parented to Acme

    # applying again does nothing: DONE actions are never repeated
    n_writes = len(tgt.writes)
    apply_fix(fix_id, threading.Event(), APPLY_ORDER, clients={"SOURCE": src, "WRITER": tgt})
    assert len(tgt.writes) == n_writes

    # -- verify: a fresh analysis finds no gaps left ----------------------------------
    _, after = _analyse(pipeline_id, src, tgt)
    assert (after["Accounts"].missing, after["Accounts"].matched) == (0, 3)
    assert (after["Contacts"].missing, after["Contacts"].parent_missing, after["Contacts"].wrong_parent) == (0, 0, 0)
    assert (after["Files"].missing, after["Files"].link_missing) == (0, 0)

    # -- rollback --------------------------------------------------------------------------
    rollback_fix(fix_id, threading.Event(), clients={"WRITER": tgt})
    with Session(get_engine()) as s:
        assert s.get(FixRun, fix_id).status == "ROLLED_BACK"
    assert not any(r.get("name") == "Initech" for r in tgt.data["account"])
    e5 = next(r for r in tgt.data["contact"] if r["id"] == "003T00000000005AAA")
    assert e5["accountid"] == "001T00000000002AAA"  # back under its previous parent
    _, rolled = _analyse(pipeline_id, src, tgt)
    assert rolled["Accounts"].missing == before["Accounts"].missing
    assert rolled["Contacts"].wrong_parent == 1


def test_plan_respects_options_and_manual_review(fake_org):
    src_data = json.loads(json.dumps(SOURCE))
    src_data["Account"].append({"Id": "001000000000009AAA", "Name": "Twin", "BillingCountry": "DE"})
    src_data["Account"].append({"Id": "001000000000008AAA", "Name": "Twin", "BillingCountry": "DE"})
    src, tgt = fake_org(src_data), fake_org(TARGET)
    pipeline_id, _ = _setup()
    run_id, _ = _analyse(pipeline_id, src, tgt)
    fix_id = _new_fix(pipeline_id, run_id, create_records=False, create_files=False,
                      exclude_fields="Contact.FirstName")
    plan_fix(fix_id, threading.Event(), clients={"SOURCE": src, "TARGET": tgt})
    with Session(get_engine()) as s:
        fx = s.get(FixRun, fix_id)
    actions = FixDB(fx.db_path).fetch()
    types = {a["action_type"] for a in actions}
    assert "CREATE_RECORD" not in types and "CREATE_FILE" not in types
    assert {"UPDATE_PARENT", "CREATE_LINK"} <= types
    manual = [a for a in actions if a["action_type"] == "MANUAL_REVIEW"]
    assert manual and all(a["status"] == "MANUAL" for a in manual)
    assert any("share the match key" in a["note"] for a in manual)


def test_failed_creates_are_reported_and_retryable(fake_org):
    src_data = json.loads(json.dumps(SOURCE))
    src_data["Account"].append({"Id": "001000000000007AAA", "Name": "FAIL", "BillingCountry": "NL"})
    src, tgt = fake_org(src_data), fake_org(TARGET)
    pipeline_id, _ = _setup()
    run_id, _ = _analyse(pipeline_id, src, tgt)
    fix_id = _new_fix(pipeline_id, run_id)
    plan_fix(fix_id, threading.Event(), clients={"SOURCE": src, "TARGET": tgt})
    apply_fix(fix_id, threading.Event(), ["CREATE_RECORD"], clients={"SOURCE": src, "WRITER": tgt})
    with Session(get_engine()) as s:
        fx = s.get(FixRun, fix_id)
    fdb = FixDB(fx.db_path)
    (err,) = fdb.fetch("status = 'ERROR'")
    assert err["label"] == "FAIL" and "nope" in err["error"]
    assert fdb.reset_errors() == 1
    assert fdb.count("status = 'PLANNED' AND action_type = 'CREATE_RECORD'") == 1


def test_fix_pages_render(fake_org):
    from fastapi.testclient import TestClient

    from app.main import create_app

    src, tgt = fake_org(SOURCE), fake_org(TARGET)
    pipeline_id, _ = _setup()
    run_id, _ = _analyse(pipeline_id, src, tgt)
    fix_id = _new_fix(pipeline_id, run_id)
    plan_fix(fix_id, threading.Event(), clients={"SOURCE": src, "TARGET": tgt})
    with TestClient(create_app()) as c:
        assert "Plan fixes" in c.get(f"/runs/{run_id}/report").text
        assert c.get(f"/runs/{run_id}/fixes/new").status_code == 200
        page = c.get(f"/fixes/{fix_id}")
        assert page.status_code == 200 and "Re-parent wrongly linked records" in page.text
        assert "target org is not connected" in page.text  # apply needs a real write connection
        assert c.get(f"/fixes/{fix_id}?type=UPDATE_PARENT").status_code == 200
        csv_text = c.get(f"/fixes/{fix_id}/plan.csv").text
        assert "UPDATE_PARENT" in csv_text and "CREATE_LINK" in csv_text
        r = c.post(f"/fixes/{fix_id}/apply", data={"type_CREATE_RECORD": "1", "confirm": "1"})
        assert "Cannot apply" in r.text
        assert "Fixes (Phase 2)" in c.get(f"/pipelines/{pipeline_id}").text
        assert "Target — write access" in c.get("/projects/1/orgs").text
        r = c.post(f"/fixes/{fix_id}/delete")
        assert f"Fix #{fix_id} deleted" in r.text
