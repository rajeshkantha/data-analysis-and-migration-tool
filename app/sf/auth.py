"""OAuth 2.0 providers (design section 5).

Every provider exposes get_session(force=False) -> (instance_url, access_token).
Access tokens live in memory only.
"""
import base64
import hashlib
import secrets
import threading
from urllib.parse import urlencode

import requests

TIMEOUT = 60
PRODUCTION = "https://login.salesforce.com"
SANDBOX = "https://test.salesforce.com"


class AuthError(Exception):
    pass


class ReauthRequired(AuthError):
    """The refresh token is missing, expired or revoked: the user must authorize again."""


_APP_BLOCKED_HINT = (
    "This org blocks connected apps that are not installed. The user needs the "
    "'Approve Uninstalled Connected Apps' or 'Use Any API Client' permission, or an admin "
    "must install or allow the app (design section 5.3)."
)
_HINTS = [
    ("no client credentials user enabled",
     "Set a Run As user in the app's Client Credentials policy (design section 5.1)."),
    ("request not supported on this domain",
     "Use the org's My Domain URL (https://<domain>.my.salesforce.com), not login.salesforce.com."),
    ("invalid_client_id",
     "The Consumer Key is wrong, or the app is new (it can take up to 10 minutes to become usable)."),
    ("invalid client credentials", "The Consumer Secret is wrong."),
    ("app must be installed", _APP_BLOCKED_HINT),
    ("oauth_app_blocked", _APP_BLOCKED_HINT),
    ("oauth_app_access_denied", _APP_BLOCKED_HINT),
    ("expired access/refresh token", "The refresh token expired or was revoked. Authorize the org again."),
    ("redirect_uri_mismatch",
     "The Connected App's Callback URL must equal OAUTH_REDIRECT_URI (http://localhost:8000/oauth/callback)."),
]


def friendly(message: str) -> str:
    low = message.lower()
    hints = []
    for key, hint in _HINTS:
        if key in low and hint not in hints:
            hints.append(hint)
    return message + (" — " + " ".join(hints) if hints else "")


def normalize_url(url: str) -> str:
    url = (url or "").strip().rstrip("/")
    if url and not url.startswith(("http://", "https://")):
        url = "https://" + url
    return url


def _token_request(base: str, data: dict) -> dict:
    try:
        r = requests.post(
            f"{base}/services/oauth2/token",
            data=data,
            timeout=TIMEOUT,
            headers={"Accept": "application/json"},
        )
    except requests.RequestException as e:
        raise AuthError(f"Could not reach {base}: {e}") from e
    try:
        body = r.json()
    except ValueError:
        body = {}
    if r.status_code != 200 or "access_token" not in body:
        err = body.get("error", f"HTTP {r.status_code}")
        desc = body.get("error_description", "" if body else r.text[:300])
        cls = (
            ReauthRequired
            if err == "invalid_grant" and data.get("grant_type") == "refresh_token"
            else AuthError
        )
        raise cls(friendly(f"{err}: {desc}"))
    return body


class AuthProvider:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._session: tuple[str, str] | None = None

    def get_session(self, force: bool = False) -> tuple[str, str]:
        with self._lock:
            if force or self._session is None:
                self._session = self._fetch()
            return self._session

    def _fetch(self) -> tuple[str, str]:  # pragma: no cover
        raise NotImplementedError


class ClientCredentialsProvider(AuthProvider):
    """Option A: server-to-server, runs as the app's Run As user."""

    def __init__(self, my_domain_url: str, client_id: str, client_secret: str) -> None:
        super().__init__()
        self.base = normalize_url(my_domain_url)
        self.client_id = client_id
        self.client_secret = client_secret

    def _fetch(self) -> tuple[str, str]:
        if not (self.base and self.client_id and self.client_secret):
            raise AuthError("My Domain URL, Consumer Key and Consumer Secret are all required.")
        body = _token_request(
            self.base,
            {
                "grant_type": "client_credentials",
                "client_id": self.client_id,
                "client_secret": self.client_secret,
            },
        )
        return body.get("instance_url") or self.base, body["access_token"]


class WebServerOAuthProvider(AuthProvider):
    """Option B: refresh-token based session from the Web Server + PKCE login."""

    def __init__(
        self,
        login_host: str,
        client_id: str,
        refresh_token: str,
        client_secret: str = "",
        instance_url: str = "",
    ) -> None:
        super().__init__()
        self.base = normalize_url(instance_url) or normalize_url(login_host)
        self.client_id = client_id
        self.refresh_token = refresh_token
        self.client_secret = client_secret

    def _fetch(self) -> tuple[str, str]:
        if not self.client_id:
            raise AuthError("SF_OAUTH_CLIENT_ID is not set in .env (design section 5.3).")
        if not self.refresh_token:
            raise ReauthRequired("Not authorized yet. Click 'Authorize Org'.")
        data = {
            "grant_type": "refresh_token",
            "refresh_token": self.refresh_token,
            "client_id": self.client_id,
        }
        if self.client_secret:
            data["client_secret"] = self.client_secret
        body = _token_request(self.base, data)
        return body.get("instance_url") or self.base, body["access_token"]


def new_pkce() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(64)
    digest = hashlib.sha256(verifier.encode()).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode()
    return verifier, challenge


def authorize_url(login_host: str, client_id: str, redirect_uri: str, state: str, challenge: str) -> str:
    params = {
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "state": state,
        "prompt": "login",
        "scope": "api refresh_token",
    }
    return f"{normalize_url(login_host)}/services/oauth2/authorize?{urlencode(params)}"


def exchange_code(
    login_host: str,
    client_id: str,
    code: str,
    redirect_uri: str,
    verifier: str,
    client_secret: str = "",
) -> dict:
    data = {
        "grant_type": "authorization_code",
        "code": code,
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "code_verifier": verifier,
    }
    if client_secret:
        data["client_secret"] = client_secret
    return _token_request(normalize_url(login_host), data)
