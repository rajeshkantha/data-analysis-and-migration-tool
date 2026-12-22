from app.engine.keys import DEFAULT_NORMALISATION, Resolved, make_key
from app.engine.match import (
    AMBIGUOUS,
    DUPLICATE,
    EXTRA,
    KEY_EMPTY,
    MATCHED,
    MISSING,
    PARENT_MISSING,
    Rec,
    match_step,
    summarize,
)

REF = Resolved("REFERENCE_ID", ["Id"], ["Legacy_Id__c"], label="S1")
NAME = Resolved("FIELDS", ["Name"], ["Name"], label="S3 Name")
EMAIL = Resolved("FIELDS", ["Email"], ["Email"], label="S3 Email")


def by_source(rows):
    return {r.source_id: r for r in rows if r.source_id}


def test_root_fallback_chain_and_statuses():
    src = [
        Rec("001000000000001AAA", data={"id": "001000000000001AAA", "name": "Acme"}),      # S1 match
        Rec("001000000000002AAA", data={"id": "001000000000002AAA", "name": "Globex"}),    # S3 fallback
        Rec("001000000000003AAA", data={"id": "001000000000003AAA", "name": "Initech"}),   # missing
        Rec("001000000000004AAA", data={"id": "001000000000004AAA", "name": "Dup"}),       # duplicate in source
        Rec("001000000000005AAA", data={"id": "001000000000005AAA", "name": "Dup"}),
        Rec("001000000000006AAA", data={"id": "001000000000006AAA", "name": "Twin"}),      # ambiguous in target
        Rec("001000000000007AAA", data={"id": "001000000000007AAA", "name": None}),        # S1 keyed, S3 empty -> missing
    ]
    tgt = [
        Rec("T1", data={"legacy_id__c": "001000000000001", "name": "ACME Inc"}),
        Rec("T2", data={"legacy_id__c": None, "name": " globex "}),
        Rec("T3", data={"name": "Twin"}),
        Rec("T4", data={"name": "Twin"}),
        Rec("T5", data={"name": "Only in target"}),
    ]
    rows = match_step(src, tgt, [REF, NAME], DEFAULT_NORMALISATION, make_key, extra_in_target=True)
    s = by_source(rows)
    assert s["001000000000001AAA"].status == MATCHED and s["001000000000001AAA"].target_id == "T1"
    assert s["001000000000001AAA"].strategy_used == "S1"
    assert s["001000000000002AAA"].status == MATCHED and s["001000000000002AAA"].target_id == "T2"
    assert s["001000000000002AAA"].strategy_used == "S3 Name"
    assert s["001000000000003AAA"].status == MISSING
    assert s["001000000000004AAA"].status == DUPLICATE
    assert s["001000000000006AAA"].status == AMBIGUOUS
    assert s["001000000000007AAA"].status == MISSING
    extras = {r.target_id for r in rows if r.status == EXTRA}
    assert extras == {"T3", "T4", "T5"}
    c = summarize(rows)
    assert c["matched"] == 2 and c["dup_source"] == 2 and c["extra_target"] == 3


def test_key_empty_when_no_strategy_gives_a_key():
    rows = match_step([Rec("A", data={"name": ""})], [], [NAME], DEFAULT_NORMALISATION, make_key)
    assert rows[0].status == KEY_EMPTY


def test_child_matching_is_parent_scoped():
    parent_map = {"SA1": "TA1", "SA2": "TA2"}
    src = [
        Rec("C1", "SA1", {"email": "john@acme.com"}),
        Rec("C2", "SA2", {"email": "john@acme.com"}),   # same email, different parent: still unique per scope
        Rec("C3", "SA3", {"email": "x@y.com"}),         # parent not matched
        Rec("C4", "SA2", {"email": "mary@globex.com"}),
    ]
    tgt = [
        Rec("TC1", "TA1", {"email": "JOHN@acme.com"}),
        Rec("TC2", "TA2", {"email": "john@acme.com"}),
        Rec("TC3", "TA1", {"email": "mary@globex.com"}),   # under the wrong parent
        Rec("TC9", "TA9", {"email": "x@y.com"}),           # parent not in the matched set: ignored
    ]
    rows = match_step(src, tgt, [EMAIL], DEFAULT_NORMALISATION, make_key, parent_map=parent_map)
    s = by_source(rows)
    assert s["C1"].target_id == "TC1" and s["C1"].tgt_parent_id == "TA1"
    assert s["C2"].target_id == "TC2"
    assert s["C3"].status == PARENT_MISSING
    assert s["C4"].status == MISSING


def test_a_target_is_used_only_once_across_strategies():
    src = [
        Rec("001000000000001AAA", data={"id": "001000000000001AAA", "name": "Acme"}),
        Rec("001000000000002AAA", data={"id": "001000000000002AAA", "name": "Acme"}),
    ]
    tgt = [Rec("T1", data={"legacy_id__c": "001000000000001AAA", "name": "Acme"})]
    rows = match_step(src, tgt, [REF, NAME], DEFAULT_NORMALISATION, make_key)
    s = by_source(rows)
    assert s["001000000000001AAA"].status == MATCHED
    # second record shares the name with the first in the source, so S3 flags it as a duplicate
    assert s["001000000000002AAA"].status in (DUPLICATE, MISSING)
