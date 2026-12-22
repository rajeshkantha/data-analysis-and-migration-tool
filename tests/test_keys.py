import pytest

from app.engine.keys import (
    DEFAULT_NORMALISATION,
    MissingIdConfig,
    Resolved,
    format_strategies,
    make_key,
    normalise,
    normalise_id,
    parse_strategies,
    resolve,
    to18,
)


def test_to18_known_value():
    assert to18("001D000000IqhSL") == "001D000000IqhSLIAZ"
    assert to18("001000000000001") == "001000000000001AAA"
    assert to18("001D000000IqhSLIAZ") == "001D000000IqhSLIAZ"


def test_normalise_id_matches_15_and_18():
    assert normalise_id("001D000000IqhSL") == normalise_id("001D000000IqhSLIAZ")
    # 15-character Ids differing only in case are different records
    assert normalise_id("001D000000IqhSL") != normalise_id("001D000000IQHSL")
    assert normalise_id("") is None
    assert normalise_id(None) is None
    assert normalise_id("001D000000IqhSLIAZ", "15") == "001D000000IqhSL"


def test_normalise_rules():
    n = DEFAULT_NORMALISATION
    assert normalise("  ACME   Corp. ", n) == "acme corp."
    assert normalise("ACME  Corp.", {**n, "strip_punct": True}) == "acme corp"
    assert normalise("   ", n) is None
    assert normalise(12.0, n) == "12"
    assert normalise("12.00", n) == "12"
    assert normalise(True, n) == "true"


def test_resolve_uses_id_config_and_override():
    idcfg = {("account", "REFERENCE_ID"): ("Id", "Legacy_Id__c", "AUTO")}
    r = resolve({"type": "REFERENCE_ID"}, "Account", idcfg)
    assert r.source_fields == ["Id"] and r.target_fields == ["Legacy_Id__c"]
    r2 = resolve({"type": "REFERENCE_ID", "source": "Id", "target": "Old__c"}, "Account", idcfg)
    assert r2.target_fields == ["Old__c"]
    with pytest.raises(MissingIdConfig):
        resolve({"type": "EXTERNAL_ID"}, "Account", idcfg)


def test_make_key_composite_and_empty():
    r = Resolved("FIELDS", ["Name", "BillingCountry"], ["Name", "BillingCountry"])
    assert make_key(r, {"name": "Acme", "billingcountry": "BE"}, "source", DEFAULT_NORMALISATION) == "acme\x1fbe"
    assert make_key(r, {"name": "Acme", "billingcountry": None}, "source", DEFAULT_NORMALISATION) == "acme\x1f"
    assert make_key(r, {"name": " ", "billingcountry": None}, "source", DEFAULT_NORMALISATION) is None


def test_make_key_reference_id_target_side():
    r = Resolved("REFERENCE_ID", ["Id"], ["Legacy_Id__c"])
    s = make_key(r, {"id": "001D000000IqhSLIAZ"}, "source", DEFAULT_NORMALISATION)
    t = make_key(r, {"legacy_id__c": "001D000000IqhSL"}, "target", DEFAULT_NORMALISATION)
    assert s == t


def test_parse_and_format_strategies_round_trip():
    text = "REFERENCE_ID\nEXTERNAL_ID: ERP__c -> ERP_No__c\nFIELDS: Name, BillingCountry\nFIELDS: Name -> Acc_Name__c\n# comment\nS3: Phone"
    parsed = parse_strategies(text)
    assert parsed == [
        {"type": "REFERENCE_ID"},
        {"type": "EXTERNAL_ID", "source": "ERP__c", "target": "ERP_No__c"},
        {"type": "FIELDS", "fields": ["Name", "BillingCountry"]},
        {"type": "FIELDS", "fields": ["Name"], "target_fields": ["Acc_Name__c"]},
        {"type": "FIELDS", "fields": ["Phone"]},
    ]
    assert parse_strategies(format_strategies(parsed)) == parsed


@pytest.mark.parametrize("bad", ["NOPE", "FIELDS:", "EXTERNAL_ID: ERP__c", "FIELDS: Name; DROP"])
def test_parse_strategies_rejects_bad_input(bad):
    with pytest.raises(ValueError):
        parse_strategies(bad)
