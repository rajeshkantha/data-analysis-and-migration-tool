import os
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()


class Settings:
    def __init__(self) -> None:
        self.data_dir = Path(os.getenv("DATA_DIR", "data")).resolve()
        self.api_version = os.getenv("SF_API_VERSION", "62.0")
        self.oauth_client_id = os.getenv("SF_OAUTH_CLIENT_ID", "").strip()
        self.oauth_client_secret = os.getenv("SF_OAUTH_CLIENT_SECRET", "").strip()
        self.oauth_redirect_uri = os.getenv(
            "OAUTH_REDIRECT_URI", "http://localhost:8000/oauth/callback"
        ).strip()
        self.bulk_threshold = int(os.getenv("BULK_THRESHOLD", "2000"))
        self.secret_key = os.getenv("APP_SECRET_KEY", "").strip()
        self.host = os.getenv("HOST", "127.0.0.1")
        self.port = int(os.getenv("PORT", "8000"))

    @property
    def runs_dir(self) -> Path:
        return self.data_dir / "runs"

    @property
    def exports_dir(self) -> Path:
        return self.data_dir / "exports"

    def ensure_dirs(self) -> None:
        for d in (self.data_dir, self.runs_dir, self.exports_dir):
            d.mkdir(parents=True, exist_ok=True)


settings = Settings()
