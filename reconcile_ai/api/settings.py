"""Local-only service settings and excluded client credentials."""

from dataclasses import dataclass, field
import os
from pathlib import Path
import re
import secrets


ROOT = Path(__file__).resolve().parents[2]
SERVICE_ENV = ROOT / ".env.service"
PRIVATE_ROOT = ROOT / "private-data"


class ServiceConfigError(RuntimeError):
    pass


@dataclass(frozen=True)
class ServiceSettings:
    private_root: Path
    api_keys: dict[str, str] = field(repr=False)
    max_pending: int = 4
    browser_owner: str | None = None

    def __post_init__(self):
        if (not self.api_keys or not all(isinstance(owner, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,64}", owner)
                and isinstance(key, str) and re.fullmatch(r"[A-Za-z0-9_-]{32,256}", key) for owner, key in self.api_keys.items())
                or len(set(self.api_keys.values())) != len(self.api_keys)):
            raise ServiceConfigError("INVALID_SERVICE_CREDENTIALS")
        if type(self.max_pending) is not int or not 1 <= self.max_pending <= 16:
            raise ServiceConfigError("INVALID_PENDING_LIMIT")
        if self.browser_owner is not None and set(self.api_keys) != {self.browser_owner}:
            raise ServiceConfigError("INVALID_BROWSER_OWNER")
        root = Path(self.private_root)
        if root.is_symlink() or (hasattr(root, "is_junction") and root.is_junction()):
            raise ServiceConfigError("INVALID_PRIVATE_DIRECTORY")


def load_service_settings():
    values = {}
    if SERVICE_ENV.exists():
        try:
            from dotenv import dotenv_values
            values = dotenv_values(SERVICE_ENV, interpolate=False)
        except (OSError, ValueError, UnicodeError):
            raise ServiceConfigError("SERVICE_CREDENTIALS_UNAVAILABLE") from None
    key = os.environ.get("RECONCILE_API_KEY", values.get("RECONCILE_API_KEY"))
    if not key:
        raise ServiceConfigError("SERVICE_CREDENTIALS_NOT_INITIALIZED")
    return ServiceSettings(private_root=PRIVATE_ROOT, api_keys={"local-demo": key}, browser_owner="local-demo")


def initialize_service_credentials():
    if SERVICE_ENV.exists() or SERVICE_ENV.is_symlink():
        # Verify rather than overwrite or print a previously generated key.
        load_service_settings()
        return {"status": "ALREADY_INITIALIZED", "credential_file": ".env.service", "key_printed": False}
    key = secrets.token_urlsafe(36)
    descriptor = os.open(SERVICE_ENV, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as file:
        file.write("# Private local API key. Excluded from Git and deliverable archives.\n")
        file.write("RECONCILE_API_KEY=" + key + "\n")
    return {"status": "INITIALIZED", "credential_file": ".env.service", "key_printed": False}
