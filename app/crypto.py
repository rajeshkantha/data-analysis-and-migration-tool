"""Fernet encryption for Consumer Secrets and refresh tokens (design section 13)."""
from cryptography.fernet import Fernet

from .config import settings

_fernet: Fernet | None = None


def _get() -> Fernet:
    global _fernet
    if _fernet is None:
        key = settings.secret_key
        if not key:
            settings.ensure_dirs()
            path = settings.data_dir / "secret.key"
            if path.exists():
                key = path.read_text().strip()
            else:
                key = Fernet.generate_key().decode()
                path.write_text(key)
        _fernet = Fernet(key.encode())
    return _fernet


def reset() -> None:
    global _fernet
    _fernet = None


def encrypt(value: str) -> str:
    return _get().encrypt(value.encode()).decode() if value else ""


def decrypt(value: str) -> str:
    return _get().decrypt(value.encode()).decode() if value else ""
