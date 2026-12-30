"""HTTP client for the Ezytech customer API. Standard library only."""

from __future__ import annotations

from datetime import datetime, timezone
import json
import re
import secrets
import time
from typing import Any, Callable, Iterator
from urllib import error as urlerror, parse, request as urlrequest

from . import __version__

DEFAULT_URL = "https://ezytech.dev"
DATABASE_AUDIENCE = "ezytech-db-api"
_RETRY_STATUSES = {429, 502, 503, 504}
_ATTEMPTS = 4
_UUID = re.compile(r"^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$")
_MAX_BODY = 4 * 1024 * 1024


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str, request_id: str | None = None) -> None:
        super().__init__(message)
        self.status, self.code, self.message, self.request_id = status, code, message, request_id


class NetworkError(Exception):
    pass


class _NoRedirect(urlrequest.HTTPRedirectHandler):
    """A redirect would send the credential to another address."""

    def redirect_request(self, *_args, **_kwargs):
        return None


def check_url(url: str, *, internal: bool = False) -> str:
    """Allow https, or http on this machine. internal also allows http inside a private network."""
    parsed = parse.urlsplit(url)
    local = parsed.hostname in {"localhost", "127.0.0.1", "::1"} or (
        internal and (parsed.hostname or "").endswith(".svc.cluster.local"))
    if (parsed.scheme != "https" and not (parsed.scheme == "http" and local)) or not parsed.hostname:
        raise ValueError("The API address must use https.")
    if parsed.username or parsed.password or parsed.query or parsed.fragment or parsed.path not in {"", "/"}:
        raise ValueError("The API address must not contain a path, query or password.")
    return url.rstrip("/")


_NAME = re.compile(r"[a-z0-9]([a-z0-9-]{0,48}[a-z0-9])?")


# The database API sends a code without a sentence.
_MESSAGES = {
    "lab_capacity_reached": "This project already has the maximum number of databases of this type: one, plus one restored copy.",
    "engine_unavailable": "This database type is not available. Run \"ezytech db types PROJECT\" to see the types.",
    "backup_unsupported": "This database is a cache. It has no backups.",
    "engine_capacity_reached": "No place is free for a new cache right now. Try again later or contact support.",
    "name_in_use": "This project already has a database with that name.",
    "operation_conflict": "Another change to this database is still running. Try again when it is ready.",
}


class Client:
    def __init__(self, token: str | None = None, *, url: str = DEFAULT_URL, agent: str = "ezytech-cli",
                 timeout: float = 30, sleep: Callable[[float], None] = time.sleep,
                 headers: dict[str, str] | None = None, internal: bool = False,
                 database_url: str | None = None) -> None:
        self.url, self._token, self._timeout, self._sleep = check_url(url, internal=internal), token, timeout, sleep
        # The database API is a separate service; the public address routes to both.
        self._database_url = check_url(database_url, internal=internal) if database_url else None
        self._headers = dict(headers or {})
        self._agent = f"{agent}/{__version__}"
        self._opener = urlrequest.build_opener(_NoRedirect)
        self._self: dict | None = None
        self._database_token: tuple[str, float] | None = None

    # --- transport

    def call(self, method: str, path: str, body: Any = None, *, token: str | None = None,
             anonymous: bool = False, retry: bool = True, database: bool = False) -> Any:
        """Send one logical request.

        Retries reuse the same Idempotency-Key, so a lost answer never causes a
        second deployment.
        """
        headers = {"Accept": "application/json", "User-Agent": self._agent}
        base = self.url
        if database and self._database_url:
            base = self._database_url  # the extra headers are not for this service
        else:
            headers.update(self._headers)
        if not anonymous:
            if not (token or self._token):
                raise ApiError(401, "not_signed_in", "You are not signed in. Run: ezytech login")
            headers["Authorization"] = f"Bearer {token or self._token}"
        if method != "GET":
            headers["Content-Type"] = "application/json"
            headers["Idempotency-Key"] = secrets.token_urlsafe(24)
        data = None if body is None else json.dumps(body).encode("utf-8")
        for attempt in range(_ATTEMPTS if retry else 1):
            last = attempt == _ATTEMPTS - 1 or not retry
            try:
                with self._opener.open(
                    urlrequest.Request(base + path, data, headers, method=method), timeout=self._timeout
                ) as response:
                    return self._decode(response.read(_MAX_BODY))
            except urlerror.HTTPError as failure:
                with failure:
                    error = self._error(failure)
                # An answer with a code is a decision, not a transport problem.
                temporary = failure.code == 429 or (failure.code in _RETRY_STATUSES and error.code == "unavailable")
                if last or not temporary:
                    raise error from None
                self._sleep(self._delay(failure.headers.get("Retry-After"), attempt))
            except (urlerror.URLError, TimeoutError, ConnectionError) as failure:
                if last:
                    raise NetworkError("Ezytech could not be reached. Check your connection and try again.") from failure
                self._sleep(self._delay(None, attempt))
        raise AssertionError("unreachable")

    @staticmethod
    def _delay(retry_after: str | None, attempt: int) -> float:
        if retry_after and retry_after.isdigit():
            return min(int(retry_after), 60)
        return 2 ** attempt

    @staticmethod
    def _decode(raw: bytes) -> Any:
        if not raw:
            return None
        try:
            return json.loads(raw)
        except ValueError:
            raise NetworkError("Ezytech returned an unexpected answer. Try again.") from None

    @staticmethod
    def _error(failure: urlerror.HTTPError) -> ApiError:
        try:
            payload = json.loads(failure.read(65536))
        except (ValueError, OSError):
            payload = None
        if not isinstance(payload, dict):
            payload = {}
        # The database API wraps its code in "error".
        inner = payload["error"] if isinstance(payload.get("error"), dict) else payload
        code = inner.get("code")
        if not isinstance(code, str):
            code = "rate_limited" if failure.code == 429 else "unavailable"
        message = inner.get("message") or _MESSAGES.get(code)
        return ApiError(
            failure.code, code,
            message if isinstance(message, str) else f"The request failed ({code.replace('_', ' ')}).",
            payload.get("requestId") if isinstance(payload.get("requestId"), str) else None,
        )

    # --- sign-in

    def start_sign_in(self, *, source: str, scope: str, label: str) -> dict:
        return self.call("POST", "/v1/tools/authorizations",
                         {"source": source, "scope": scope, "label": label}, anonymous=True)

    def wait_for_approval(self, started: dict) -> dict:
        """Poll until the member decides. Returns the credential once."""
        interval = max(1, int(started["interval"]))
        deadline = time.monotonic() + int(started["expiresIn"])
        while time.monotonic() < deadline:
            self._sleep(interval)
            try:
                # Not retried: the credential is delivered only once.
                return self.call("POST", "/v1/tools/token", {"deviceCode": started["deviceCode"]},
                                 anonymous=True, retry=False)
            except ApiError as error:
                if error.code in {"slow_down", "rate_limited"}:
                    interval += 5
                elif error.code not in {"authorization_pending", "unavailable"}:
                    raise
            except NetworkError:
                continue
        raise ApiError(400, "expired_token", "The sign-in request has expired. Start again.")

    def whoami(self) -> dict:
        if self._self is None:
            self._self = self.call("GET", "/v1/tools/self")
        return self._self

    def sign_out(self) -> None:
        self.call("DELETE", "/v1/tools/self")

    # --- workspace

    def _path(self, *parts: str) -> str:
        return "/".join(["/v1/workspaces", self.whoami()["workspace"]["workspaceId"],
                         *(parse.quote(str(part), safe="") for part in parts)])

    def workspaces(self) -> list[dict]:
        return self.call("GET", "/v1/workspaces")["items"]

    def usage(self, days: int = 7) -> dict:
        """Daily usage. A value of None means it was not measured, not zero."""
        return self.call("GET", self._path("usage") + f"?days={int(days)}")

    def budget(self) -> dict:
        """This month's budget. An owner or admin changes it in the console."""
        return self.call("GET", self._path("budget"))

    def projects(self) -> list[dict]:
        return self.call("GET", self._path("projects"))["items"]

    def project(self, reference: str) -> dict:
        return _pick(self.projects(), reference, "projectId", "name", "project")

    def create_project(self, name: str) -> dict:
        return self._create(self._path("projects"), {"name": name}, name)

    def _create(self, path: str, body: dict, name: str) -> dict:
        try:
            return self.call("POST", path, body)
        except ApiError as error:
            if error.status == 409:
                error.message = f"{name} already exists."
            elif error.status == 422 and not _NAME.fullmatch(body["name"]):
                error.message = "Names use lowercase letters, digits and hyphens, up to 50 characters."
            error.args = (error.message,)
            raise

    def services(self, project: str) -> list[dict]:
        return self.call("GET", self._path("projects", self.project(project)["projectId"], "services"))["items"]

    def service(self, reference: str) -> dict:
        """Find a service by PROJECT/SERVICE."""
        project, separator, name = reference.partition("/")
        if not separator or not project or not name:
            raise ApiError(422, "invalid_reference", "Name a service as PROJECT/SERVICE, for example shop/web.")
        return _pick(self.services(project), name, "serviceId", "name", "service")

    def create_service(self, reference: str, *, port: int, health_path: str = "/") -> dict:
        project, separator, name = reference.partition("/")
        if not separator or not name:
            raise ApiError(422, "invalid_reference", "Name a service as PROJECT/SERVICE, for example shop/web.")
        return self._create(self._path("projects", self.project(project)["projectId"], "services"),
                            {"name": name, "containerPort": port, "healthPath": health_path}, reference)

    # --- deployments

    def deployments(self, reference: str) -> list[dict]:
        return self.call("GET", self._path("services", self.service(reference)["serviceId"], "deployments"))["items"]

    def deploy(self, reference: str, image: str, replicas: int = 1) -> dict:
        return self.call("POST", self._path("services", self.service(reference)["serviceId"], "deployments"),
                         {"image": image, "replicas": replicas})

    def rollback(self, reference: str) -> dict:
        return self.call("POST", self._path("services", self.service(reference)["serviceId"], "rollback"))

    def stop(self, reference: str) -> dict:
        return self.call("POST", self._path("services", self.service(reference)["serviceId"], "stop"))

    def wait(self, reference: str, deployment_id: str, *, timeout: float = 900) -> Iterator[dict]:
        """Yield the deployment whenever its state changes, until it settles."""
        deadline, previous = time.monotonic() + timeout, None
        while True:
            current = next((item for item in self.deployments(reference) if item["deploymentId"] == deployment_id), None)
            if current is None:
                raise ApiError(404, "not_found", "The deployment no longer exists.")
            state = (current["status"], current.get("reason"))
            if state != previous:
                previous = state
                yield current
            if current["status"] in {"ready", "failed", "stopped"}:
                return
            if time.monotonic() >= deadline:
                raise ApiError(408, "timeout", "Still in progress. Check it with: ezytech status " + reference)
            self._sleep(5)

    def build(self, reference: str) -> dict:
        """Build the newest commit of the connected GitHub branch, then deploy it."""
        path = self._path("services", self.service(reference)["serviceId"], "builds")
        try:
            return self.call("POST", path)
        except ApiError as error:
            if error.status == 404:
                error.args = (f"No GitHub repository is connected to {reference}. "
                              f"Connect one with: ezytech github connect {reference} OWNER/REPOSITORY",)
                error.message = error.args[0]
            raise

    def failure(self, reference: str, *, limit: int = 15) -> dict | None:
        """The newest deployment when it failed or keeps crashing, with its last output."""
        newest = max(self.deployments(reference), key=lambda item: item["revision"], default=None)
        if newest is None or not (newest["status"] == "failed" or newest.get("reason") == "workload_failed"):
            return None
        return {"deployment": newest, "lines": self.logs(reference, deployment_id=newest["deploymentId"], limit=limit)}

    def logs(self, reference: str, *, deployment_id: str | None = None, limit: int = 100) -> list[dict]:
        """Return the newest lines, oldest first."""
        if deployment_id is None:
            service = self.service(reference)
            deployment_id = service.get("activeDeploymentId")
            if deployment_id is None:
                items = self.call("GET", self._path("services", service["serviceId"], "deployments"))["items"]
                if not items:
                    return []
                deployment_id = max(items, key=lambda item: item["revision"])["deploymentId"]
        lines: list[dict] = []
        before = None
        while len(lines) < limit:
            query = {"limit": min(50, limit - len(lines)), **({"before": before} if before else {})}
            page = self.call("GET", f"{self._path('deployments', deployment_id, 'logs')}?{parse.urlencode(query)}")
            lines += page["items"]
            before = page.get("nextCursor")
            if not before:
                break
        return lines[::-1]

    # --- variables

    def variables(self, reference: str) -> dict:
        return self.call("GET", self._path("services", self.service(reference)["serviceId"], "variables"))

    def set_variable(self, reference: str, name: str, value: str) -> None:
        self.call("PUT", self._path("services", self.service(reference)["serviceId"], "variables", name),
                  {"value": value})

    # --- what only the member can finish, in the console

    def request_action(self, kind: str, **target: Any) -> dict:
        """Ask the member to finish something in the console. Returns the link and when it expires.

        Deletions, restores and secrets work this way: the link opens the
        member's own session, works once and is limited to this one action.
        """
        return self.call("POST", self._path("tool-actions"), {"kind": kind, "target": target})

    def action(self, action_id: str) -> dict:
        """pending, done, declined or expired; for databases also confirmed or unknown. Never a value."""
        if _UUID.fullmatch(action_id) is None:
            raise ApiError(422, "invalid_reference", "Use the request ID that came with the console link.")
        return self.call("GET", self._path("tool-actions", action_id))

    def wait_for_action(self, action: dict, *, timeout: float = 900, ongoing: tuple = ("pending", "confirmed")) -> dict:
        deadline = time.monotonic() + timeout
        while True:
            current = self.action(action["actionId"])
            if current["status"] not in ongoing or time.monotonic() >= deadline:
                return current
            self._sleep(4)

    def request_topup(self, amount_usd: str) -> dict:
        """A console link where an owner or admin confirms and pays. Nothing is charged by this call."""
        amount = str(amount_usd).strip().lstrip("$")
        if re.fullmatch(r"\d{1,4}(\.\d{1,2})?", amount) is None:
            raise ApiError(422, "invalid_amount", "Give the amount in US dollars, such as 10 or 12.50.")
        return self.request_action("topup", amountUsd=amount)

    def claim_registry_login(self, action_id: str) -> dict:
        """The push credential for this computer, given once after the member confirmed. Contains a password."""
        if _UUID.fullmatch(action_id) is None:
            raise ApiError(422, "invalid_reference", "Use the request ID that came with the console link.")
        return self.call("POST", self._path("tool-actions", action_id, "claim"), retry=False)

    def request_variable(self, reference: str, name: str, *, generate: bool = False) -> dict:
        return self.request_action("variable_generate" if generate else "variable_input",
                                   serviceId=self.service(reference)["serviceId"], name=name)

    def request_variable_delete(self, reference: str, name: str) -> dict:
        return self.request_action("variable_delete", serviceId=self.service(reference)["serviceId"], name=name)

    def request_domain_removal(self, hostname: str) -> dict:
        return self.request_action("domain_delete", domainId=self.domain(hostname)["domainId"])

    def request_database_delete(self, project: str, name: str) -> dict:
        return self.request_action("database_delete", projectId=self.project(project)["projectId"],
                                   databaseId=self.database(project, name)["databaseId"])

    def request_restore(self, project: str, backup_id: str, name: str) -> dict:
        if not any(item["backupId"] == backup_id for item in self.backups(project)):
            raise ApiError(404, "not_found", f"No backup {backup_id} in {project}.")
        return self.request_action("database_restore", projectId=self.project(project)["projectId"],
                                   backupId=backup_id, name=name)

    def request_disconnect(self, reference: str) -> dict:
        return self.request_action("github_disconnect", serviceId=self.service(reference)["serviceId"])

    def request_unlink(self, account: str) -> dict:
        return self.request_action("github_unlink", installationId=self._installation(account)["installationId"])

    # --- GitHub

    def github(self) -> dict:
        """Linked GitHub accounts, connected repositories and the last 20 builds."""
        return self.call("GET", self._path("github"))

    def repositories(self) -> list[dict]:
        """Repositories the linked accounts allow Ezytech to read, refreshed every ten minutes."""
        return self.call("GET", self._path("github", "repositories"))["installations"]

    def _installation(self, account: str) -> dict:
        for item in self.github()["installations"]:
            if account.lower() in ((item["account"] or "").lower(), str(item["installationId"])):
                return item
        raise ApiError(404, "not_found", f"{account} is not linked to this workspace on GitHub.")

    def connect_repository(self, reference: str, repository: str, *, branch: str = "main", folder: str = ".",
                           dockerfile: str | None = None, replicas: int = 1) -> dict:
        service = self.service(reference)
        owner = repository.partition("/")[0]
        installation = self._installation(owner)
        if installation["status"] != "active":
            raise ApiError(409, "github_not_ready", f"The GitHub account {owner} is not connected yet "
                                                    f"({installation['status']}).")
        self.call("PUT", self._path("services", service["serviceId"], "github"), {
            "installationId": installation["installationId"], "repository": repository, "branch": branch,
            "contextPath": folder, "replicas": replicas, **({"dockerfilePath": dockerfile} if dockerfile else {})})
        return {"service": reference, "repository": repository, "branch": branch, "folder": folder,
                "dockerfile": dockerfile or f"{folder.rstrip('/')}/Dockerfile"}

    def builds(self, reference: str | None = None) -> list[dict]:
        """The newest builds of a service, or of the whole workspace."""
        items = self.github()["builds"]
        if reference is None:
            return items
        service_id = self.service(reference)["serviceId"]
        return [item for item in items if item["serviceId"] == service_id]

    # --- the workspace, for reading

    def registry(self) -> dict:
        return self.call("GET", self._path("registry-credentials"))

    def activity(self, *, source: str | None = None, days: int | None = None, failed: bool = False,
                 limit: int = 50) -> list[dict]:
        """Recent events, newest first. Needs an owner or admin."""
        query = {"limit": limit, **({"source": source} if source else {}), **({"days": days} if days else {}),
                 **({"failed": "true"} if failed else {})}
        return self.call("GET", self._path("activity") + "?" + parse.urlencode(query))["items"]

    def billing(self) -> dict:
        return self.call("GET", self._path("billing"))

    # --- domains

    def domains(self, project: str) -> list[dict]:
        return self.call("GET", self._path("projects", self.project(project)["projectId"], "domains"))["items"]

    def add_domain(self, reference: str, hostname: str | None = None) -> dict:
        """Connect a hostname the customer owns, or create the service's Ezytech address."""
        service = self.service(reference)
        try:
            return self.call("POST", self._path("projects", service["projectId"], "domains"),
                             {"serviceId": service["serviceId"], **({"hostname": hostname} if hostname else {})})
        except ApiError as error:
            if error.status == 409:
                error.args = (f"{hostname} is already in use." if hostname
                              else f"{reference} already has an Ezytech address.",)
                error.message = error.args[0]
            raise

    def addresses(self, reference: str) -> list[dict]:
        """Every hostname of a service, with its state."""
        service = self.service(reference)
        items = self.call("GET", self._path("projects", service["projectId"], "domains"))["items"]
        return [item for item in items if item["serviceId"] == service["serviceId"]]

    def domain(self, hostname: str) -> dict:
        for project in self.projects():
            for item in self.call("GET", self._path("projects", project["projectId"], "domains"))["items"]:
                if hostname.lower() == item["hostname"] or hostname == item["domainId"]:
                    return item
        raise ApiError(404, "not_found", f"No domain named {hostname} in this workspace.")

    def verify_domain(self, hostname: str) -> dict:
        return self.call("POST", self._path("domains", self.domain(hostname)["domainId"], "verify"))

    # --- databases

    def _database(self, method: str, project: str, path: str, body: Any = None) -> Any:
        if self._database_token is None or self._database_token[1] < time.monotonic():
            issued = self.call("POST", "/v1/auth/access-tokens", {
                "workspaceId": self.whoami()["workspace"]["workspaceId"], "audience": DATABASE_AUDIENCE})
            self._database_token = (issued["access_token"], time.monotonic() + max(0, int(issued["expires_in"]) - 20))
        project_id = self.project(project)["projectId"]
        for attempt in range(5):
            try:
                return self.call(method, f"/v1/projects/{parse.quote(project_id, safe='')}/{path}", body,
                                 token=self._database_token[0], database=True)
            except ApiError as error:
                # A new project reaches the database service a few seconds after it is created.
                if error.status != 404 or path not in ("databases", "database-backups", "database-engines"):
                    raise
                if attempt == 4:
                    raise ApiError(404, "not_ready", f"Databases for {project} are not ready yet. "
                                   "Try again in a minute.", error.request_id) from None
            self._sleep(3)
        raise AssertionError("unreachable")

    def databases(self, project: str) -> list[dict]:
        # Internal references are of no use to a customer.
        return [{key: value for key, value in item.items() if key != "secretRef"}
                for item in self._database("GET", project, "databases")["items"]]

    def database_types(self, project: str) -> list[dict]:
        """The types this workspace can create, the variable each one arrives in, and whether it has backups."""
        return self._database("GET", project, "database-engines")["items"]

    def create_database(self, project: str, name: str, engine: str = "postgresql") -> dict:
        body = {"engine": engine, "name": name}
        if engine == "postgresql":
            body["version"] = "18.7"  # servers before other types existed need it
        created = self._database("POST", project, "databases", body)
        return {key: value for key, value in created.items() if key != "secretRef"}

    def database(self, project: str, name: str) -> dict:
        return _pick([item for item in self.databases(project) if item["status"] != "deleted"],
                     name, "databaseId", "name", "database")

    def database_delivery(self, project: str, name: str) -> dict:
        """A database, and which services must be deployed again before they receive its connection."""
        item, waiting, connected = self.database(project, name), [], []
        changed = item.get("connectionChangedAt")
        for service in self.services(project):
            active = service.get("activeDeploymentId")
            if not active or not changed:
                waiting.append(service["name"])
                continue
            deployment = next((d for d in self.deployments(f"{project}/{service['name']}")
                               if d["deploymentId"] == active), None)
            newer = deployment is not None and _moment(deployment["createdAt"]) > _moment(changed)
            (connected if newer else waiting).append(service["name"])
        return {"database": item, "servicesWithConnection": connected, "servicesToDeploy": waiting}

    def _database_id(self, project: str, name: str) -> str:
        return parse.quote(self.database(project, name)["databaseId"], safe="")

    def database_usage(self, project: str, name: str) -> dict:
        """The measured size, or None when it was not measured yet."""
        item = self.database(project, name)
        return {"name": item["name"], "usedBytes": item.get("dataBytes"), "limitBytes": item.get("limitBytes") or 1024 ** 3}

    def back_up_database(self, project: str, name: str) -> dict:
        return self._database("POST", project, f"databases/{self._database_id(project, name)}/backups")

    def backups(self, project: str) -> list[dict]:
        return self._database("GET", project, "database-backups")["items"]


def _moment(value: str) -> datetime:
    # Python 3.10 reads only three or six digits after the second.
    value = re.sub(r"\.(\d+)", lambda match: "." + match[1][:6].ljust(6, "0"), value.replace("Z", "+00:00"))
    moment = datetime.fromisoformat(value)
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def _pick(items: list[dict], reference: str, id_key: str, name_key: str, kind: str) -> dict:
    for item in items:
        if reference in (item[id_key], item[name_key]):
            return item
    raise ApiError(404, "not_found", f"No {kind} named {reference}.")
