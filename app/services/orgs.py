"""Org connections: provider/client factory and Test connection (design section 5)."""
import threading

from sqlmodel import Session, select

from .. import crypto
from ..config import settings
from ..models import OrgConnection, utcnow
from ..sf.auth import AuthError, ClientCredentialsProvider, ReauthRequired, WebServerOAuthProvider
from ..sf.client import SFClient, SFError
from ..sf.writer import SFWriter

_clients: dict[int, tuple[str, SFClient]] = {}
_lock = threading.Lock()


def _fingerprint(conn: OrgConnection) -> str:
    return "|".join(
        [conn.auth_type, conn.my_domain_url, conn.client_id, conn.enc_client_secret,
         conn.login_host, conn.enc_refresh_token, conn.instance_url, conn.api_version or ""]
    )


def build_provider(conn: OrgConnection):
    if conn.auth_type == "CLIENT_CREDENTIALS":
        return ClientCredentialsProvider(conn.my_domain_url, conn.client_id, crypto.decrypt(conn.enc_client_secret))
    if conn.auth_type == "WEB_SERVER":
        return WebServerOAuthProvider(
            conn.login_host,
            settings.oauth_client_id,
            crypto.decrypt(conn.enc_refresh_token),
            settings.oauth_client_secret,
            conn.instance_url,
        )
    raise AuthError(f"Unknown auth type {conn.auth_type}")


def get_client(conn: OrgConnection) -> SFClient:
    fp = _fingerprint(conn)
    with _lock:
        cached = _clients.get(conn.id)
        if cached and cached[0] == fp:
            return cached[1]
        client = SFClient(build_provider(conn), conn.api_version or settings.api_version)
        _clients[conn.id] = (fp, client)
        return client


def forget_client(conn_id: int) -> None:
    with _lock:
        _clients.pop(conn_id, None)


def connections(session: Session, project_id: int) -> dict[str, OrgConnection]:
    rows = session.exec(select(OrgConnection).where(OrgConnection.project_id == project_id)).all()
    return {c.role: c for c in rows}


def test_connection(session: Session, conn: OrgConnection) -> OrgConnection:
    forget_client(conn.id)
    conn.last_tested_at = utcnow()
    try:
        client = get_client(conn)
        info = client.userinfo()
        org = client.org_info()
        instance_url, _ = client.provider.get_session()
        conn.instance_url = instance_url
        conn.run_as_username = info.get("preferred_username") or info.get("email") or ""
        conn.org_id = org.get("id") or info.get("organization_id") or ""
        conn.org_name = org.get("name") or ""
        conn.is_sandbox = org.get("issandbox")
        conn.auth_status = "CONNECTED"
        conn.last_error = ""
    except ReauthRequired as e:
        conn.auth_status = "NEEDS_REAUTH"
        conn.last_error = str(e)
    except (AuthError, SFError) as e:
        conn.auth_status = "ERROR"
        conn.last_error = str(e)
    session.add(conn)
    session.commit()
    session.refresh(conn)
    return conn


ROLES = ("SOURCE", "TARGET", "TARGET_WRITE")
ROLE_LABELS = {"SOURCE": "Source", "TARGET": "Target", "TARGET_WRITE": "Target — write access (Phase 2)"}


def get_writer(conn: OrgConnection) -> SFWriter:
    return SFWriter(build_provider(conn), conn.api_version or settings.api_version)


def write_connection(session: Session, project_id: int) -> tuple[OrgConnection | None, str | None]:
    """The connection Phase 2 writes with: TARGET_WRITE if set, else TARGET. Must be the same org as TARGET."""
    conns = connections(session, project_id)
    target = conns.get("TARGET")
    if target is None or target.auth_status != "CONNECTED":
        return None, "The target org is not connected."
    writer = conns.get("TARGET_WRITE") or target
    if writer.auth_status != "CONNECTED":
        return None, "The target write connection is not connected. Test or authorize it first."
    if writer.org_id[:15] != target.org_id[:15]:
        return None, (f"The write connection is for org {writer.org_name} ({writer.org_id}), "
                      f"not the target org {target.org_name} ({target.org_id}).")
    return writer, None


def client_for_role(session: Session, project_id: int, role: str) -> SFClient | None:
    conn = connections(session, project_id).get(role)
    if conn is None or conn.auth_status != "CONNECTED":
        return None
    return get_client(conn)
