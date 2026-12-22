import secrets
import threading
import time
from html import escape as esc

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlmodel import Session

from ... import crypto
from ...config import settings
from ...db import get_session
from ...models import OrgConnection, Project
from ...services.checks import field_options, object_options
from ...services.orgs import ROLE_LABELS, ROLES, client_for_role, connections, forget_client, test_connection
from ...sf.auth import PRODUCTION, SANDBOX, AuthError, authorize_url, exchange_code, friendly, new_pkce, normalize_url
from ...sf.client import SFError
from .. import get_or_404, redirect, templates

router = APIRouter()

# state -> (connection id, PKCE verifier, created at). Single process, so memory is enough.
_pending_oauth: dict[str, tuple[int, str, float]] = {}
_oauth_lock = threading.Lock()
OAUTH_STATE_TTL = 900


@router.get("/projects/{pid}/orgs")
def orgs_page(pid: int, request: Request, session: Session = Depends(get_session)):
    project = get_or_404(session, Project, pid)
    return templates.TemplateResponse(
        request,
        "orgs.html",
        {
            "project": project,
            "conns": connections(session, pid),
            "oauth_client_configured": bool(settings.oauth_client_id),
            "redirect_uri": settings.oauth_redirect_uri,
            "PRODUCTION": PRODUCTION,
            "SANDBOX": SANDBOX,
            "ROLES": ROLES,
            "ROLE_LABELS": ROLE_LABELS,
        },
    )


@router.post("/projects/{pid}/orgs/{role}")
def save_org(
    pid: int,
    role: str,
    auth_type: str = Form(...),
    label: str = Form(""),
    my_domain_url: str = Form(""),
    client_id: str = Form(""),
    client_secret: str = Form(""),
    login_host_choice: str = Form("PRODUCTION"),
    login_host_custom: str = Form(""),
    api_version: str = Form(""),
    session: Session = Depends(get_session),
):
    get_or_404(session, Project, pid)
    role = role.upper()
    if role not in ROLES:
        return redirect(f"/projects/{pid}/orgs", err="Unknown role.")
    conn = connections(session, pid).get(role) or OrgConnection(project_id=pid, role=role)
    previous = (conn.auth_type, conn.my_domain_url, conn.client_id, conn.login_host)
    conn.label = label.strip()
    conn.auth_type = auth_type
    conn.api_version = api_version.strip().lstrip("v")
    if auth_type == "CLIENT_CREDENTIALS":
        conn.my_domain_url = normalize_url(my_domain_url)
        conn.client_id = client_id.strip()
        if client_secret.strip():
            conn.enc_client_secret = crypto.encrypt(client_secret.strip())
        if not (conn.my_domain_url and conn.client_id and conn.enc_client_secret):
            return redirect(f"/projects/{pid}/orgs", err="My Domain URL, Consumer Key and Consumer Secret are required.")
        if ".my.salesforce.com" not in conn.my_domain_url and "salesforce.com" in conn.my_domain_url and "login." in conn.my_domain_url:
            return redirect(f"/projects/{pid}/orgs", err="Use the org's My Domain URL, not login.salesforce.com.")
    elif auth_type == "WEB_SERVER":
        host = {"PRODUCTION": PRODUCTION, "SANDBOX": SANDBOX}.get(login_host_choice) or normalize_url(login_host_custom)
        if not host:
            return redirect(f"/projects/{pid}/orgs", err="Enter the My Domain URL to log in with.")
        if host != conn.login_host:
            conn.enc_refresh_token = ""
            conn.instance_url = ""
        conn.login_host = host
    else:
        return redirect(f"/projects/{pid}/orgs", err="Unknown auth type.")
    if previous != (conn.auth_type, conn.my_domain_url, conn.client_id, conn.login_host):
        conn.auth_status = "NOT_CONNECTED"
        conn.org_id = conn.org_name = conn.run_as_username = ""
        conn.is_sandbox = None
    session.add(conn)
    session.commit()
    session.refresh(conn)
    forget_client(conn.id)
    if auth_type == "WEB_SERVER" and not conn.enc_refresh_token:
        return redirect(f"/projects/{pid}/orgs", msg=f"{ROLE_LABELS[role]} org saved. Click 'Authorize Org' to log in.")
    test_connection(session, conn)
    if conn.auth_status == "CONNECTED":
        return redirect(f"/projects/{pid}/orgs", msg=f"{ROLE_LABELS[role]} org connected: {conn.org_name} as {conn.run_as_username}.")
    return redirect(f"/projects/{pid}/orgs", err=f"{ROLE_LABELS[role]} org saved, but the connection failed: {conn.last_error}")


@router.post("/orgs/{cid}/test")
def test_org(cid: int, session: Session = Depends(get_session)):
    conn = get_or_404(session, OrgConnection, cid)
    test_connection(session, conn)
    if conn.auth_status == "CONNECTED":
        return redirect(f"/projects/{conn.project_id}/orgs", msg=f"Connected to {conn.org_name} as {conn.run_as_username}.")
    return redirect(f"/projects/{conn.project_id}/orgs", err=f"Connection failed: {conn.last_error}")


@router.post("/orgs/{cid}/delete")
def delete_org(cid: int, session: Session = Depends(get_session)):
    conn = get_or_404(session, OrgConnection, cid)
    pid = conn.project_id
    forget_client(cid)
    session.delete(conn)
    session.commit()
    return redirect(f"/projects/{pid}/orgs", msg="Connection removed.")


@router.get("/orgs/{cid}/authorize")
def authorize(cid: int, session: Session = Depends(get_session)):
    conn = get_or_404(session, OrgConnection, cid)
    if not settings.oauth_client_id:
        return redirect(f"/projects/{conn.project_id}/orgs",
                        err="SF_OAUTH_CLIENT_ID is not set in .env. Create the shared Connected App first (design section 5.3).")
    verifier, challenge = new_pkce()
    state = secrets.token_urlsafe(24)
    now = time.time()
    with _oauth_lock:
        for k in [k for k, v in _pending_oauth.items() if now - v[2] > OAUTH_STATE_TTL]:
            _pending_oauth.pop(k, None)
        _pending_oauth[state] = (cid, verifier, now)
    url = authorize_url(conn.login_host or PRODUCTION, settings.oauth_client_id, settings.oauth_redirect_uri, state, challenge)
    return RedirectResponse(url, status_code=303)


@router.get("/oauth/callback")
def oauth_callback(
    state: str = "",
    code: str = "",
    error: str = "",
    error_description: str = "",
    session: Session = Depends(get_session),
):
    with _oauth_lock:
        pending = _pending_oauth.pop(state, None)
    if pending is None or time.time() - pending[2] > OAUTH_STATE_TTL:
        return redirect("/projects", err="The login could not be verified (unknown or expired state). Start again from the Orgs page.")
    cid, verifier, _ = pending
    conn = get_or_404(session, OrgConnection, cid)
    back = f"/projects/{conn.project_id}/orgs"
    if error:
        conn.auth_status = "ERROR"
        conn.last_error = friendly(f"{error}: {error_description}")
        session.add(conn)
        session.commit()
        return redirect(back, err=f"Salesforce refused the login: {conn.last_error}")
    try:
        tok = exchange_code(conn.login_host or PRODUCTION, settings.oauth_client_id, code,
                            settings.oauth_redirect_uri, verifier, settings.oauth_client_secret)
    except AuthError as e:
        conn.auth_status = "ERROR"
        conn.last_error = str(e)
        session.add(conn)
        session.commit()
        return redirect(back, err=f"Could not complete the login: {e}")
    if not tok.get("refresh_token"):
        conn.auth_status = "ERROR"
        conn.last_error = "No refresh token returned. Add the 'refresh_token, offline_access' scope to the Connected App."
        session.add(conn)
        session.commit()
        return redirect(back, err=conn.last_error)
    conn.enc_refresh_token = crypto.encrypt(tok["refresh_token"])
    conn.instance_url = tok.get("instance_url", "")
    session.add(conn)
    session.commit()
    session.refresh(conn)
    test_connection(session, conn)
    if conn.auth_status == "CONNECTED":
        return redirect(back, msg=f"{ROLE_LABELS.get(conn.role, conn.role)} org authorized: {conn.org_name} as {conn.run_as_username}.")
    return redirect(back, err=f"Authorized, but the connection test failed: {conn.last_error}")


# -- describe helpers for datalists (HTMX) ------------------------------------------
@router.get("/projects/{pid}/describe/{role}/objects", response_class=HTMLResponse)
def describe_objects(pid: int, role: str, session: Session = Depends(get_session)):
    client = client_for_role(session, pid, role.upper())
    if client is None:
        return ""
    try:
        return "".join(f'<option value="{esc(o["name"])}">{esc(o["label"])}</option>' for o in object_options(client))
    except SFError:
        return ""


@router.get("/projects/{pid}/describe/{role}/fields", response_class=HTMLResponse)
def describe_fields(pid: int, role: str, object_api_name: str = "", session: Session = Depends(get_session)):
    client = client_for_role(session, pid, role.upper())
    if client is None or not object_api_name.strip():
        return ""
    try:
        opts = field_options(client, object_api_name.strip(), target_first=role.upper() == "TARGET")
    except SFError:
        return ""
    out = []
    for f in opts:
        tags = ", ".join(t for t, on in (("External ID", f["external"]), ("Unique", f["unique"])) if on)
        text = f'{f["label"]} · {f["type"]}{" · " + tags if tags else ""}'
        out.append(f'<option value="{esc(f["name"])}">{esc(text)}</option>')
    return "".join(out)
