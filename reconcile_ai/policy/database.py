"""Private local database configuration; importing this module makes no DB calls."""

from contextlib import contextmanager
from dataclasses import dataclass, field
import os
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[2]
ENV_PATH = PROJECT_ROOT / ".env"
DATABASE_ENV_NAMES = ("RECONCILE_DB_USER", "RECONCILE_DB_PASSWORD", "RECONCILE_DB_DSN")
DATABASE_USER = "RECONCILEAI"
ALLOWED_DSNS = {"localhost:1521/FREEPDB1", "127.0.0.1:1521/FREEPDB1"}


class DatabaseNotConfigured(RuntimeError):
    """A safe configuration error that never embeds connection values."""

    def __init__(self, error_code="MISSING_CONFIGURATION", missing_names=()):
        self.error_code = error_code
        self.missing_names = tuple(sorted(missing_names))
        super().__init__("Local policy database configuration is unavailable or invalid")

    def diagnostics(self):
        return {"configured": False, "missing_names": list(self.missing_names),
                "error_code": self.error_code}


@dataclass(frozen=True)
class DatabaseSettings:
    user: str
    password: str = field(repr=False)
    dsn: str

    def __post_init__(self):
        if self.user != DATABASE_USER:
            raise DatabaseNotConfigured("INVALID_DATABASE_USER")
        if not isinstance(self.dsn, str) or self.dsn not in ALLOWED_DSNS:
            raise DatabaseNotConfigured("INVALID_DATABASE_DSN")
        if not isinstance(self.password, str) or not self.password.strip() or any(
            character in self.password for character in ("\x00", "\r", "\n")
        ):
            raise DatabaseNotConfigured("INVALID_DATABASE_PASSWORD")

    def diagnostics(self):
        """Configuration availability does not imply a tested connection."""
        return {"configured": True, "missing_names": []}


def load_database_settings() -> DatabaseSettings:
    """Use these three process variables first, then only the project .env.

    Values are not written to os.environ. Explicitly empty process variables
    remain missing rather than silently falling back to a file's old value.
    """
    file_values = {}
    if any(name not in os.environ for name in DATABASE_ENV_NAMES) and ENV_PATH.exists():
        try:
            from dotenv import dotenv_values
        except ImportError:
            raise DatabaseNotConfigured("DOTENV_UNAVAILABLE") from None
        try:
            file_values = dotenv_values(ENV_PATH, interpolate=False)
        except (OSError, UnicodeError, ValueError):
            raise DatabaseNotConfigured("ENV_FILE_UNAVAILABLE") from None
    values = {name: os.environ[name] if name in os.environ else file_values.get(name)
              for name in DATABASE_ENV_NAMES}
    missing = [name for name, value in values.items() if not isinstance(value, str) or not value.strip()]
    if missing:
        raise DatabaseNotConfigured(missing_names=missing)
    return DatabaseSettings(user=values["RECONCILE_DB_USER"].strip(),
                            password=values["RECONCILE_DB_PASSWORD"],
                            dsn=values["RECONCILE_DB_DSN"].strip())


def database_diagnostics() -> dict:
    """Return safe readiness information without printing or connecting."""
    try:
        return load_database_settings().diagnostics()
    except DatabaseNotConfigured as error:
        return error.diagnostics()


@contextmanager
def export_database_environment(settings: DatabaseSettings | None = None):
    """Temporarily expose only the three names used by IAT env_var configs."""
    settings = settings if settings is not None else load_database_settings()
    if not isinstance(settings, DatabaseSettings):
        raise DatabaseNotConfigured("INVALID_SETTINGS_TYPE")
    values = dict(zip(DATABASE_ENV_NAMES, (settings.user, settings.password, settings.dsn)))
    previous = {name: os.environ.get(name) for name in DATABASE_ENV_NAMES}
    try:
        os.environ.update(values)
        yield settings
    finally:
        for name, value in previous.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value
