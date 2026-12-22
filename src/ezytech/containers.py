"""Sign Docker or Podman in on this computer, without showing the password to anyone."""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import time
from typing import Callable
from urllib.parse import urlsplit

from .client import ApiError

_HOST = re.compile(r"^[a-z0-9][a-z0-9.-]{2,252}(?::[0-9]{1,5})?$")
_USER = re.compile(r"^[a-z0-9][a-z0-9_-]{2,127}$")
# A new credential reaches the registry within seconds, so an early refusal is retried.
_TRY_FOR = 90


def find_engine() -> str:
    for name in ("docker", "podman"):
        if shutil.which(name):
            return name
    raise ApiError(400, "engine_missing", "Docker or Podman is not installed on this computer.")


def _storage(engine: str, host: str) -> str:
    """Where the engine keeps the password: "keychain" or "file"."""
    if engine == "docker":
        try:
            folder = Path(os.environ.get("DOCKER_CONFIG") or Path.home() / ".docker")
            config = json.loads((folder / "config.json").read_text(encoding="utf-8"))
            if config.get("credsStore") or (config.get("credHelpers") or {}).get(host):
                return "keychain"
        except (OSError, ValueError, AttributeError):
            pass
    return "file"


def sign_in(engine: str, credential: dict, *, site: str, sleep: Callable[[float], None] = time.sleep) -> dict:
    """Hand the password to the engine through standard input. Returns no secret.

    site is the API address: only a registry under its name is accepted, so a
    wrong answer cannot replace a saved login for another registry.
    """
    host, user, password = (credential.get(key) or "" for key in ("registry", "username", "password"))
    if not _HOST.fullmatch(host) or not _USER.fullmatch(user) or not password \
            or not host.split(":")[0].endswith("." + (urlsplit(site).hostname or "-")):
        raise ApiError(502, "unavailable", "Ezytech returned an unexpected answer. Try again.")
    deadline = time.monotonic() + _TRY_FOR
    while True:
        try:
            result = subprocess.run([shutil.which(engine) or engine, "login", host, "--username", user, "--password-stdin"],
                                    input=password, capture_output=True, text=True, timeout=60, check=False)
        except (OSError, subprocess.TimeoutExpired):
            raise ApiError(500, "engine_failed", f"{engine} did not answer. Is it running? Start it and run this again.") from None
        if result.returncode == 0:
            return {"registry": host, "imagePrefix": f"{host}/{credential.get('repositoryPrefix', '')}", "username": user,
                    "engine": engine, "passwordStoredIn": _storage(engine, host)}
        output = (result.stderr + result.stdout).replace(password, "[hidden]")
        if not re.search(r"401|unauthorized|denied", output, re.IGNORECASE) or time.monotonic() >= deadline:
            reason = (output.strip().splitlines() or ["no reason given"])[-1][:200]
            raise ApiError(500, "engine_failed", f"{engine} could not sign in: {reason}")
        sleep(5)


def sign_out(engine: str, host: str) -> None:
    if _HOST.fullmatch(host):
        subprocess.run([shutil.which(engine) or engine, "logout", host], capture_output=True, timeout=60, check=False)
