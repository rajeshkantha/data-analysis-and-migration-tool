"""Match strategies and normalisation (design sections 6.1 and 6.4).

A strategy in a step is stored as JSON, e.g.
    {"type": "REFERENCE_ID"}                                  S1, fields from Id field config
    {"type": "REFERENCE_ID", "source": "Id", "target": "X__c"} S1 with a per-step override
    {"type": "EXTERNAL_ID"}                                   S2, fields from Id field config
    {"type": "FIELDS", "fields": ["Name"]}                    S3 single field
    {"type": "FIELDS", "fields": ["Name", "BillingCountry"]}  S4 composite key
    {"type": "CHECKSUM"} / {"type": "METADATA"}               Files and Attachments steps
"""
import re
from dataclasses import dataclass, field

RECORD_STRATEGIES = ("REFERENCE_ID", "EXTERNAL_ID", "FIELDS")
FILE_STRATEGIES = ("CHECKSUM", "METADATA")
STRATEGY_TYPES = RECORD_STRATEGIES + FILE_STRATEGIES
ID_KINDS = ("REFERENCE_ID", "EXTERNAL_ID")
ALIASES = {"S1": "REFERENCE_ID", "S2": "EXTERNAL_ID", "S3": "FIELDS", "S4": "FIELDS"}

DEFAULT_NORMALISATION = {
    "trim": True,
    "lower": True,
    "collapse_ws": True,
    "strip_punct": False,
    "empty_null": True,
}
NORMALISATION_LABELS = {
    "trim": "Trim",
    "lower": "Lower-case",
    "collapse_ws": "Collapse whitespace",
    "strip_punct": "Strip punctuation",
    "empty_null": "Empty = NULL",
}

SEP = "\x1f"
_FIELD_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)*$")
_PUNCT = re.compile(r"[^\w\s]", re.UNICODE)
_WS = re.compile(r"\s+")
_TRAILING_ZERO = re.compile(r"^(-?\d+)\.0+$")
_ID_CHARS = "ABCDEFGHIJKLMNOPQRSTUVWXYZ012345"


class MissingIdConfig(Exception):
    def __init__(self, object_api_name: str, kind: str) -> None:
        self.object_api_name = object_api_name
        self.kind = kind
        super().__init__(
            f"{object_api_name}: no {kind_label(kind)} field configured. "
            "Set it on the project's Id fields page (design section 6.4)."
        )


def kind_label(kind: str) -> str:
    return {"REFERENCE_ID": "Reference Id", "EXTERNAL_ID": "External Id"}.get(kind, kind)


def valid_field(name: str) -> bool:
    return bool(name) and bool(_FIELD_RE.match(name))


def check_field(name: str) -> str:
    name = (name or "").strip()
    if not valid_field(name):
        raise ValueError(f"Not a valid field or object API name: {name!r}")
    return name


@dataclass
class Resolved:
    type: str
    source_fields: list[str] = field(default_factory=list)
    target_fields: list[str] = field(default_factory=list)
    id_length: str = "AUTO"
    label: str = ""


def resolve(strategy: dict, object_api_name: str, idcfg: dict) -> Resolved:
    """idcfg: {(object lower-case, kind): (source_field, target_field, id_length)}"""
    t = strategy["type"].upper()
    if t in ID_KINDS:
        if strategy.get("source") and strategy.get("target"):
            src, tgt, idlen = strategy["source"], strategy["target"], strategy.get("id_length", "AUTO")
        else:
            cfg = idcfg.get((object_api_name.lower(), t))
            if not cfg:
                raise MissingIdConfig(object_api_name, t)
            src, tgt, idlen = cfg
        prefix = "S1" if t == "REFERENCE_ID" else "S2"
        return Resolved(t, [src], [tgt], idlen or "AUTO", f"{prefix} {kind_label(t)}: {src} → {tgt}")
    if t == "FIELDS":
        fields = list(strategy.get("fields") or [])
        tfields = list(strategy.get("target_fields") or fields)
        if not fields:
            raise ValueError("FIELDS strategy needs at least one field")
        if len(fields) != len(tfields):
            raise ValueError("FIELDS strategy: source and target field lists differ in length")
        name = "+".join(fields) if fields == tfields else f"{'+'.join(fields)} → {'+'.join(tfields)}"
        return Resolved(t, fields, tfields, label=f"{'S3' if len(fields) == 1 else 'S4'} {name}")
    if t == "CHECKSUM":
        return Resolved(t, label="Checksum (MD5)")
    if t == "METADATA":
        return Resolved(t, label="Name + size")
    raise ValueError(f"Unknown strategy type {t}")


def fields_needed(res: Resolved, side: str) -> list[str]:
    return list(res.source_fields if side == "source" else res.target_fields)


def to18(sfid: str) -> str:
    """Convert a 15-character case-sensitive Salesforce Id to its 18-character form."""
    if len(sfid) != 15:
        return sfid
    suffix = ""
    for i in range(3):
        chunk = sfid[i * 5 : (i + 1) * 5]
        flags = sum(1 << j for j, c in enumerate(chunk) if "A" <= c <= "Z")
        suffix += _ID_CHARS[flags]
    return sfid + suffix


def normalise_id(value, id_length: str = "AUTO") -> str | None:
    if value is None:
        return None
    v = str(value).strip()
    if not v:
        return None
    if id_length == "15":
        return v[:15] if len(v) in (15, 18) and v.isalnum() else v
    if len(v) == 15 and v.isalnum():
        v = to18(v)
    # 18-character Ids are unique case-insensitively.
    return v.lower() if len(v) == 18 and v.isalnum() else v


def normalise(value, norm: dict) -> str | None:
    if value is None:
        return None
    if isinstance(value, bool):
        s = "true" if value else "false"
    elif isinstance(value, float) and value.is_integer():
        s = str(int(value))
    else:
        s = str(value)
    m = _TRAILING_ZERO.match(s.strip())
    if m:
        s = m.group(1)
    if norm.get("trim", True):
        s = s.strip()
    if norm.get("collapse_ws", True):
        s = _WS.sub(" ", s)
    if norm.get("strip_punct", False):
        s = _PUNCT.sub("", s)
        if norm.get("collapse_ws", True):
            s = _WS.sub(" ", s).strip()
    if norm.get("lower", True):
        s = s.casefold()
    if norm.get("empty_null", True) and s == "":
        return None
    return s


def make_key(res: Resolved, rec: dict, side: str, norm: dict) -> str | None:
    t = res.type
    if t == "REFERENCE_ID":
        f = fields_needed(res, side)[0]
        return normalise_id(rec.get(f.lower()), res.id_length)
    if t in ("EXTERNAL_ID", "FIELDS"):
        parts = [normalise(rec.get(f.lower()), norm) for f in fields_needed(res, side)]
        if all(p is None for p in parts):
            return None
        return SEP.join(p or "" for p in parts)
    if t == "CHECKSUM":
        h = rec.get("hash")
        return str(h).lower() if h else None
    if t == "METADATA":
        name = normalise(rec.get("match_name"), norm)
        size = rec.get("size")
        if name is None and size is None:
            return None
        return f"{name or ''}{SEP}{int(size) if size is not None else ''}"
    raise ValueError(f"Unknown strategy type {t}")


def display_key(key: str | None) -> str:
    return (key or "").replace(SEP, " | ")


# -- text form used in the pipeline builder -------------------------------------
def _split_csv(text: str) -> list[str]:
    return [check_field(x) for x in text.split(",") if x.strip()]


def parse_strategies(text: str) -> list[dict]:
    out: list[dict] = []
    for raw in (text or "").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        head, _, rest = line.partition(":")
        t = head.strip().upper()
        t = ALIASES.get(t, t)
        if t not in STRATEGY_TYPES:
            raise ValueError(f"Unknown strategy '{head.strip()}'. Use one of: {', '.join(STRATEGY_TYPES)}")
        rest = rest.strip()
        if t in ID_KINDS:
            s: dict = {"type": t}
            if rest:
                if "->" not in rest:
                    raise ValueError(f"{t}: write 'source_field -> target_field', or leave it empty to use the Id field config")
                a, b = (x.strip() for x in rest.split("->", 1))
                s.update(source=check_field(a), target=check_field(b))
        elif t == "FIELDS":
            if not rest:
                raise ValueError("FIELDS: list the fields, e.g. 'FIELDS: Name, BillingCountry'")
            if "->" in rest:
                a, b = rest.split("->", 1)
                s = {"type": t, "fields": _split_csv(a), "target_fields": _split_csv(b)}
                if len(s["fields"]) != len(s["target_fields"]):
                    raise ValueError("FIELDS: source and target field lists must have the same length")
            else:
                s = {"type": t, "fields": _split_csv(rest)}
        else:
            s = {"type": t}
        out.append(s)
    return out


def format_strategies(strategies: list[dict]) -> str:
    lines = []
    for s in strategies:
        t = s["type"]
        if t in ID_KINDS and s.get("source"):
            lines.append(f"{t}: {s['source']} -> {s['target']}")
        elif t == "FIELDS":
            line = f"FIELDS: {', '.join(s.get('fields', []))}"
            if s.get("target_fields") and s["target_fields"] != s.get("fields"):
                line += f" -> {', '.join(s['target_fields'])}"
            lines.append(line)
        else:
            lines.append(t)
    return "\n".join(lines)


def short_strategy(s: dict) -> str:
    t = s["type"]
    if t == "REFERENCE_ID":
        return "S1 Ref Id" + (f" ({s['source']}→{s['target']})" if s.get("source") else "")
    if t == "EXTERNAL_ID":
        return "S2 Ext Id" + (f" ({s['source']}→{s['target']})" if s.get("source") else "")
    if t == "FIELDS":
        f = s.get("fields", [])
        return ("S3 " if len(f) == 1 else "S4 ") + "+".join(f)
    return {"CHECKSUM": "Checksum", "METADATA": "Name+size"}.get(t, t)
