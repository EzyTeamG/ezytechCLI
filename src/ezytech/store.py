"""Where the credential is kept: one file that only the current user can read."""

from __future__ import annotations

import json
import os
from pathlib import Path
import stat
import tempfile


class StoreError(Exception):
    pass


def default_path(name: str = "credentials.json") -> Path:
    if configured := os.environ.get("EZYTECH_CONFIG_DIR"):
        return Path(configured) / name
    if os.name == "nt" and os.environ.get("APPDATA"):
        return Path(os.environ["APPDATA"]) / "ezytech" / name
    return Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "ezytech" / name


class CredentialStore:
    def __init__(self, path: Path | None = None) -> None:
        self.path = path or default_path()

    def load(self) -> str | None:
        try:
            mode = self.path.stat().st_mode
            if os.name == "posix" and stat.S_IMODE(mode) & 0o077:
                raise StoreError(f"{self.path} can be read by other users. Run: chmod 600 {self.path}")
            token = json.loads(self.path.read_text(encoding="utf-8"))["token"]
        except FileNotFoundError:
            return None
        except (OSError, ValueError, KeyError, TypeError) as error:
            raise StoreError(f"{self.path} cannot be read. Run: ezytech login") from error
        return token if isinstance(token, str) else None

    def save(self, token: str) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        # mkstemp creates the file with mode 0600, so it is never readable by others.
        handle, temporary = tempfile.mkstemp(dir=self.path.parent, prefix=".credentials-")
        try:
            with os.fdopen(handle, "w", encoding="utf-8") as file:
                json.dump({"token": token}, file)
            os.replace(temporary, self.path)
        except BaseException:
            Path(temporary).unlink(missing_ok=True)
            raise

    def delete(self) -> None:
        self.path.unlink(missing_ok=True)
