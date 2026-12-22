"""Files and Attachments (design section 7).

Every file or attachment becomes a Rec whose data has:
    kind        "file" | "attachment"
    match_name  file name used by METADATA matching (Title + extension, or Attachment.Name)
    size        ContentSize / BodyLength
    hash        ContentVersion.Checksum, or MD5 of Attachment.Body when deep verify is on
"""
import hashlib
from collections.abc import Callable

from ..sf.client import SFClient, SFError
from .match import LINK_MISSING, MISSING, MatchRow, Rec

CDL_SOQL = (
    "SELECT ContentDocumentId, LinkedEntityId, ShareType, Visibility "
    "FROM ContentDocumentLink WHERE LinkedEntityId IN ({ids})"
)
CV_SOQL = (
    "SELECT Id, ContentDocumentId, Title, FileExtension, ContentSize, Checksum, VersionNumber "
    "FROM ContentVersion WHERE IsLatest = true AND ContentDocumentId IN ({ids})"
)
CV_BY_CHECKSUM_SOQL = (
    "SELECT ContentDocumentId, Checksum FROM ContentVersion "
    "WHERE IsLatest = true AND Checksum IN ({ids})"
)
ATT_SOQL = "SELECT Id, ParentId, Name, ContentType, BodyLength FROM Attachment WHERE ParentId IN ({ids})"


def file_match_name(title: str | None, ext: str | None) -> str:
    title = title or ""
    if ext and not title.lower().endswith("." + ext.lower()):
        return f"{title}.{ext}"
    return title


def extract_files(client: SFClient, parent_ids, log: Callable[[str], None], stop: Callable[[], None]) -> list[Rec]:
    parent_ids = sorted(set(parent_ids))
    if not parent_ids:
        return []
    links = []
    for i, link in enumerate(client.query_in(CDL_SOQL, parent_ids)):
        links.append(link)
        if i % 2000 == 0:
            stop()
    doc_ids = {l["contentdocumentid"] for l in links}
    versions = {}
    for v in client.query_in(CV_SOQL, doc_ids):
        versions[v["contentdocumentid"]] = v
    stop()
    recs = []
    for l in links:
        v = versions.get(l["contentdocumentid"], {})
        recs.append(
            Rec(
                sf_id=l["contentdocumentid"],
                parent_id=l["linkedentityid"],
                label=file_match_name(v.get("title"), v.get("fileextension")) or l["contentdocumentid"],
                data={
                    "kind": "file",
                    "match_name": file_match_name(v.get("title"), v.get("fileextension")),
                    "size": v.get("contentsize"),
                    "hash": v.get("checksum"),
                    "version_number": v.get("versionnumber"),
                    "share_type": l.get("sharetype"),
                    "visibility": l.get("visibility"),
                },
            )
        )
    log(f"{len(recs):,} file links under {len(parent_ids):,} parents ({len(doc_ids):,} distinct files)")
    return recs


def extract_attachments(
    client: SFClient, parent_ids, deep: bool, log: Callable[[str], None], stop: Callable[[], None]
) -> list[Rec]:
    parent_ids = sorted(set(parent_ids))
    if not parent_ids:
        return []
    recs = []
    for i, a in enumerate(client.query_in(ATT_SOQL, parent_ids)):
        data = {"kind": "attachment", "match_name": a.get("name"), "size": a.get("bodylength"), "hash": None}
        if deep:
            body = client.get_blob(f"{client.base}/sobjects/Attachment/{a['id']}/Body")
            data["hash"] = hashlib.md5(body).hexdigest()
        recs.append(Rec(sf_id=a["id"], parent_id=a["parentid"], label=a.get("name") or a["id"], data=data))
        if i % (50 if deep else 2000) == 0:
            stop()
    log(f"{len(recs):,} attachments under {len(parent_ids):,} parents{' (bodies downloaded)' if deep else ''}")
    return recs


def mark_link_missing(client: SFClient, rows: list[MatchRow], log: Callable[[str], None]) -> None:
    """A missing source file whose checksum exists elsewhere in the target -> FILE_EXISTS_LINK_MISSING."""
    missing = [
        r for r in rows
        if r.status == MISSING and r.src is not None and r.src.data.get("kind") == "file" and r.src.data.get("hash")
    ]
    if not missing:
        return
    sums = {r.src.data["hash"].lower() for r in missing}
    found: dict[str, str] = {}
    try:
        for rec in client.query_in(CV_BY_CHECKSUM_SOQL, sums):
            found.setdefault((rec.get("checksum") or "").lower(), rec["contentdocumentid"])
    except SFError as e:
        log(f"Could not look up checksums in the target ({e}); FILE_EXISTS_LINK_MISSING not detected")
        return
    n = 0
    for r in missing:
        doc = found.get(r.src.data["hash"].lower())
        if doc:
            r.status = LINK_MISSING
            r.target_id = doc
            n += 1
    log(f"{n:,} missing files already exist in the target and only need a link")
