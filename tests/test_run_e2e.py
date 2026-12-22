"""End-to-end analysis run against in-memory fake orgs (no live Salesforce needed)."""
import threading

from sqlmodel import Session

from app.config import settings
from app.db import get_engine
from app.engine import report
from app.engine.rundb import RunDB
from app.engine.runner import execute_run
from app.models import Pipeline, Project, Run
from app.services.pipelines import apply_definition, load_template, ordered_steps, save_id_config

SOURCE = {
    "Account": [
        {"Id": "001000000000001AAA", "Name": "Acme", "BillingCountry": "BE"},
        {"Id": "001000000000002AAA", "Name": "Globex", "BillingCountry": "FR"},
        {"Id": "001000000000003AAA", "Name": "Initech", "BillingCountry": "US"},
    ],
    "Contact": [
        {"Id": "003000000000001AAA", "AccountId": "001000000000001AAA", "Email": "a@acme.com", "FirstName": "A", "LastName": "One"},
        {"Id": "003000000000002AAA", "AccountId": "001000000000001AAA", "Email": "b@acme.com", "FirstName": "B", "LastName": "Two"},
        {"Id": "003000000000003AAA", "AccountId": "001000000000003AAA", "Email": "c@initech.com", "FirstName": "C", "LastName": "Three"},
        {"Id": "003000000000004AAA", "AccountId": "001000000000002AAA", "Email": None, "FirstName": "Dee", "LastName": "Four"},
        {"Id": "003000000000005AAA", "AccountId": "001000000000001AAA", "Email": "e@acme.com", "FirstName": "E", "LastName": "Five"},
    ],
    "ContentDocumentLink": [
        {"ContentDocumentId": "069000000000001AAA", "LinkedEntityId": "001000000000001AAA"},
        {"ContentDocumentId": "069000000000002AAA", "LinkedEntityId": "001000000000001AAA"},
        {"ContentDocumentId": "069000000000003AAA", "LinkedEntityId": "001000000000002AAA"},
    ],
    "ContentVersion": [
        {"Id": "068000000000001AAA", "ContentDocumentId": "069000000000001AAA", "Title": "contract", "FileExtension": "pdf", "ContentSize": 10, "Checksum": "aaa111"},
        {"Id": "068000000000002AAA", "ContentDocumentId": "069000000000002AAA", "Title": "logo", "FileExtension": "png", "ContentSize": 20, "Checksum": "bbb222"},
        {"Id": "068000000000003AAA", "ContentDocumentId": "069000000000003AAA", "Title": "deck", "FileExtension": "pptx", "ContentSize": 30, "Checksum": "ccc333"},
    ],
    "Attachment": [
        {"Id": "00P000000000001AAA", "ParentId": "001000000000001AAA", "Name": "notes.txt", "BodyLength": 5},
    ],
}
TARGET = {
    "Account": [
        {"Id": "001T00000000001AAA", "Name": "Acme NV", "BillingCountry": "BE", "Legacy_Id__c": "001000000000001"},
        {"Id": "001T00000000002AAA", "Name": "Globex", "BillingCountry": "FR", "Legacy_Id__c": None},
    ],
    "Contact": [
        {"Id": "003T00000000001AAA", "AccountId": "001T00000000001AAA", "Email": "A@ACME.COM", "FirstName": "A", "LastName": "One"},
        {"Id": "003T00000000004AAA", "AccountId": "001T00000000002AAA", "Email": None, "FirstName": "dee", "LastName": "four"},
        # migrated, but under Globex instead of Acme -> WRONG_PARENT
        {"Id": "003T00000000005AAA", "AccountId": "001T00000000002AAA", "Email": "e@acme.com", "FirstName": "E", "LastName": "Five"},
    ],
    "ContentDocumentLink": [
        {"ContentDocumentId": "069T00000000001AAA", "LinkedEntityId": "001T00000000001AAA"},
        {"ContentDocumentId": "069T00000000009AAA", "LinkedEntityId": "001T00000000002AAA"},
    ],
    "ContentVersion": [
        {"ContentDocumentId": "069T00000000001AAA", "Title": "contract", "FileExtension": "pdf", "ContentSize": 10, "Checksum": "aaa111"},
        # logo exists in the target but is linked to another record -> FILE_EXISTS_LINK_MISSING
        {"ContentDocumentId": "069T00000000002AAA", "Title": "logo", "FileExtension": "png", "ContentSize": 20, "Checksum": "bbb222"},
        {"ContentDocumentId": "069T00000000009AAA", "Title": "other", "FileExtension": "doc", "ContentSize": 1, "Checksum": "zzz999"},
        # the source attachment was converted to a File in the target (cross-type)
        {"ContentDocumentId": "069T00000000010AAA", "Title": "notes", "FileExtension": "txt", "ContentSize": 5, "Checksum": "nnn000"},
    ],
    "Attachment": [],
}
TARGET["ContentDocumentLink"].append({"ContentDocumentId": "069T00000000010AAA", "LinkedEntityId": "001T00000000001AAA"})


def test_full_pipeline_run(fake_org):
    with Session(get_engine()) as s:
        project = Project(name="Test")
        s.add(project)
        s.commit()
        s.refresh(project)
        save_id_config(s, project.id, "Account", "REFERENCE_ID", "Id", "Legacy_Id__c")
        save_id_config(s, project.id, "Account", "EXTERNAL_ID", "Name", "Name")
        pipeline = Pipeline(project_id=project.id, name="E2E")
        s.add(pipeline)
        s.commit()
        s.refresh(pipeline)
        apply_definition(s, pipeline, load_template("account_contact_files"))
        settings.ensure_dirs()
        run = Run(pipeline_id=pipeline.id)
        s.add(run)
        s.commit()
        s.refresh(run)
        run.run_db_path = str(settings.runs_dir / f"run_{run.id}.db")
        s.add(run)
        s.commit()
        run_id, pipeline_id = run.id, pipeline.id

    src, tgt = fake_org(SOURCE), fake_org(TARGET)
    execute_run(run_id, False, threading.Event(), clients={"SOURCE": src, "TARGET": tgt})

    with Session(get_engine()) as s:
        run = s.get(Run, run_id)
        assert run.status == "COMPLETED", run.log + run.error
        steps = ordered_steps(s, pipeline_id)
        results = report.step_results(s, run_id)
        acc, con, files, att = (results[st.id] for st in steps)

        # Accounts: Acme by Reference Id (15-char stored), Globex by External Id (Name), Initech missing
        assert (acc.source_count, acc.matched, acc.missing) == (3, 2, 1)
        # Contacts: a@ matched, b@ missing, c@ under missing Initech -> parent missing, Dee matched by First+Last,
        # e@ exists in the target but under Globex -> wrong parent
        assert (con.matched, con.missing, con.parent_missing, con.wrong_parent) == (2, 1, 1, 1)
        # Files: contract matched by checksum, logo exists elsewhere -> link missing, deck missing
        assert (files.matched, files.link_missing, files.missing) == (1, 1, 1)
        # Attachments: notes.txt matched to the converted File (cross-type, Name + size)
        assert att.matched == 1

        rdb = RunDB(run.run_db_path)
        total, rows = report.drilldown(rdb, steps[0].id, [st.id for st in steps[1:]], True, None, 50, 0)
        labels = {r["label"] for r in rows}
        assert "Initech" in labels and "Acme" in labels  # Acme has a missing contact and files
        gaps = report.write_gaps_csv(rdb, run_id, steps[2])
        assert "FILE_EXISTS_LINK_MISSING" in gaps.read_text(encoding="utf-8-sig")
        xlsx = report.write_xlsx(rdb, run, steps, results)
        assert xlsx.exists() and xlsx.stat().st_size > 0


def test_resume_skips_completed_steps(fake_org):
    with Session(get_engine()) as s:
        project = Project(name="Resume")
        s.add(project)
        s.commit()
        s.refresh(project)
        pipeline = Pipeline(project_id=project.id, name="R")
        s.add(pipeline)
        s.commit()
        s.refresh(pipeline)
        apply_definition(s, pipeline, load_template("account_files"))
        settings.ensure_dirs()
        run = Run(pipeline_id=pipeline.id)
        s.add(run)
        s.commit()
        s.refresh(run)
        run.run_db_path = str(settings.runs_dir / f"run_{run.id}.db")
        s.add(run)
        s.commit()
        run_id = run.id

    src, tgt = fake_org(SOURCE), fake_org(TARGET)
    execute_run(run_id, False, threading.Event(), clients={"SOURCE": src, "TARGET": tgt})
    first = len(src.queries)
    execute_run(run_id, True, threading.Event(), clients={"SOURCE": src, "TARGET": tgt})
    with Session(get_engine()) as s:
        run = s.get(Run, run_id)
        assert run.status == "COMPLETED"
        assert "already completed, skipped" in run.log
    assert len(src.queries) == first  # nothing re-queried on resume


def test_cancel_marks_run_cancelled(fake_org):
    with Session(get_engine()) as s:
        project = Project(name="Cancel")
        s.add(project)
        s.commit()
        s.refresh(project)
        pipeline = Pipeline(project_id=project.id, name="C")
        s.add(pipeline)
        s.commit()
        s.refresh(pipeline)
        apply_definition(s, pipeline, load_template("account_files"))
        settings.ensure_dirs()
        run = Run(pipeline_id=pipeline.id, run_db_path=str(settings.runs_dir / "run_c.db"))
        s.add(run)
        s.commit()
        run_id = run.id
    ev = threading.Event()
    ev.set()
    execute_run(run_id, False, ev, clients={"SOURCE": fake_org(SOURCE), "TARGET": fake_org(TARGET)})
    with Session(get_engine()) as s:
        assert s.get(Run, run_id).status == "CANCELLED"
