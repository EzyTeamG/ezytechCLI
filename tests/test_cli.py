from __future__ import annotations

import contextlib
import io
import json
import os
from pathlib import Path
import stat
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock
from urllib.error import HTTPError

from ezytech import cli, containers, client as client_module
from ezytech.client import ApiError, Client, check_url
from ezytech.store import CredentialStore, StoreError

TOKEN = "ezt_" + "t" * 43
WORKSPACE = "10000000-0000-4000-8000-000000000001"
PROJECT = "20000000-0000-4000-8000-000000000001"
SERVICE = "30000000-0000-4000-8000-000000000001"
DEPLOYMENT = "40000000-0000-4000-8000-000000000001"
IMAGE = "registry.example/app@sha256:" + "a" * 64
BASE = f"/v1/workspaces/{WORKSPACE}"


class FakeApi:
    """A local server with scripted answers. Each route is a list consumed in order; the last repeats."""

    def __init__(self) -> None:
        self.requests: list[dict] = []
        self.routes: dict[tuple[str, str], list] = {
            ("GET", "/v1/tools/self"): [(200, {
                "email": "dev@example.test", "scope": "deploy", "label": "laptop", "source": "cli",
                "expiresAt": "2030-01-01T00:00:00Z",
                "workspace": {"workspaceId": WORKSPACE, "name": "Team", "role": "developer"}})],
            ("GET", f"{BASE}/projects"): [(200, {"items": [
                {"projectId": PROJECT, "name": "shop", "createdAt": "2026-01-01T00:00:00Z"}]})],
            ("GET", f"{BASE}/projects/{PROJECT}/services"): [(200, {"items": [self.service()]})],
            ("GET", f"{BASE}/projects/{PROJECT}/domains"): [(200, {"items": [
                {"hostname": "web-k7m2xq.example.test", "kind": "platform", "status": "active", "reason": None,
                 "serviceId": SERVICE},
                {"hostname": "other.example.test", "kind": "platform", "status": "active", "reason": None,
                 "serviceId": DEPLOYMENT}]})],
        }
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def handle_any(self):
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                path = self.path.split("?")[0]
                outer.requests.append({"method": self.command, "path": self.path, "headers": dict(self.headers),
                                       "body": json.loads(body) if body else None})
                answers = outer.routes.get((self.command, path), [(404, {"code": "not_found", "message": "Not found."})])
                answer = answers.pop(0) if len(answers) > 1 else answers[0]
                if answer == "drop":
                    self.connection.close()
                    return
                status, payload, *headers = answer
                raw = payload if isinstance(payload, bytes) else b"" if payload is None else json.dumps(payload).encode()
                self.send_response(status)
                for name, value in (headers[0] if headers else {}).items():
                    self.send_header(name, value)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            do_GET = do_POST = do_PUT = do_DELETE = handle_any

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    @staticmethod
    def service(**changes) -> dict:
        return {"serviceId": SERVICE, "projectId": PROJECT, "name": "web", "status": "running", "reason": None,
                "activeDeploymentId": DEPLOYMENT, "containerPort": 8080, "healthPath": "/", **changes}

    @staticmethod
    def deployment(status="ready", **changes) -> dict:
        return {"deploymentId": DEPLOYMENT, "revision": 3, "status": status, "reason": None, "replicas": 1,
                "image": IMAGE, "createdAt": "2026-01-01T00:00:00Z", **changes}

    def sent(self, method: str, path: str) -> list[dict]:
        return [item for item in self.requests if item["method"] == method and item["path"].split("?")[0] == path]


class CliTests(unittest.TestCase):
    def setUp(self) -> None:
        self.api = FakeApi()
        self.addCleanup(self.api.server.server_close)
        self.addCleanup(self.api.server.shutdown)
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.store = CredentialStore(Path(directory.name) / "ezytech" / "credentials.json")
        for patcher in (
            mock.patch.dict(os.environ, {"EZYTECH_API_URL": self.api.url, "EZYTECH_CONFIG_DIR": str(self.store.path.parent)}),
            mock.patch.object(client_module.Client.__init__, "__kwdefaults__",
                              {**client_module.Client.__init__.__kwdefaults__, "sleep": lambda _seconds: None}),
            mock.patch.object(cli.webbrowser, "open"),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        os.environ.pop("EZYTECH_TOKEN", None)

    def run_cli(self, *argv: str, stdin: str | None = None, signed_in: bool = True) -> tuple[int, str, str]:
        if signed_in:
            self.store.save(TOKEN)
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), \
                mock.patch("sys.stdin", io.StringIO(stdin or "")):
            code = cli.main(list(argv))
        self.assertNotIn(TOKEN, out.getvalue() + err.getvalue())
        return code, out.getvalue(), err.getvalue()

    def test_login_waits_for_approval_and_saves_a_private_file(self):
        self.api.routes[("POST", "/v1/tools/authorizations")] = [(201, {
            "deviceCode": "d" * 43, "userCode": "BCDF-GHJK", "verificationUri": self.api.url + "/console/?connect=1",
            "expiresIn": 600, "interval": 5})]
        self.api.routes[("POST", "/v1/tools/token")] = [
            (400, {"code": "authorization_pending", "message": "Waiting."}),
            (400, {"code": "slow_down", "message": "Slower."}),
            (200, {"accessToken": TOKEN, **self.api.routes[("GET", "/v1/tools/self")][0][1]})]
        code, out, err = self.run_cli("login", "--read-only", "--name", "laptop", signed_in=False)
        self.assertEqual(code, 0, err)
        self.assertIn("BCDF-GHJK", err)
        self.assertIn("Team", out)
        self.assertEqual(self.store.load(), TOKEN)
        if os.name == "posix":
            self.assertEqual(stat.S_IMODE(self.store.path.stat().st_mode), 0o600)
        self.assertEqual(self.api.sent("POST", "/v1/tools/authorizations")[0]["body"],
                         {"source": "cli", "scope": "read", "label": "laptop"})
        self.assertNotIn("Authorization", self.api.requests[0]["headers"])
        self.assertNotIn("d" * 43, out + err)

    def test_login_opens_only_the_api_site(self):
        self.api.routes[("POST", "/v1/tools/authorizations")] = [(201, {
            "deviceCode": "d", "userCode": "BCDF-GHJK", "verificationUri": "https://other.example/console/",
            "expiresIn": 600, "interval": 5})]
        self.api.routes[("POST", "/v1/tools/token")] = [(400, {"code": "access_denied", "message": "Declined."})]
        code, _out, err = self.run_cli("login", signed_in=False)
        self.assertEqual(code, 1)
        self.assertIn("Declined.", err)
        cli.webbrowser.open.assert_not_called()
        self.assertFalse(self.store.path.exists())

    def test_logout_removes_the_file_even_if_access_already_ended(self):
        self.api.routes[("DELETE", "/v1/tools/self")] = [(401, {"code": "tool_credential_invalid", "message": "x"})]
        self.assertEqual(self.run_cli("logout")[0], 0)
        self.assertFalse(self.store.path.exists())

    def test_commands_need_sign_in_and_explain_lost_access(self):
        code, _out, err = self.run_cli("whoami", signed_in=False)
        self.assertEqual(code, 1)
        self.assertIn("ezytech login", err)
        self.assertEqual(self.api.requests, [])
        self.api.routes[("GET", "/v1/tools/self")] = [(401, {"code": "tool_credential_invalid", "message": "x", "requestId": "r"})]
        code, _out, err = self.run_cli("--json", "whoami")
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(err)["error"]["code"], "tool_credential_invalid")

    def test_a_lost_answer_is_retried_with_the_same_key(self):
        path = f"{BASE}/services/{SERVICE}/deployments"
        self.api.routes[("POST", path)] = ["drop", (502, b"<html>bad gateway</html>"), (202, self.api.deployment("queued"))]
        code, _out, err = self.run_cli("deploy", "shop/web", "--image", IMAGE)
        self.assertEqual(code, 0, err)
        keys = {item["headers"]["Idempotency-Key"] for item in self.api.sent("POST", path)}
        self.assertEqual((len(self.api.sent("POST", path)), len(keys)), (3, 1))

    def test_a_refusal_is_not_retried(self):
        path = f"{BASE}/services/{SERVICE}/deployments"
        self.api.routes[("POST", path)] = [(503, {"code": "deployments_disabled", "message": "Disabled."})]
        code, _out, err = self.run_cli("deploy", "shop/web", "--image", IMAGE)
        self.assertEqual((code, len(self.api.sent("POST", path))), (1, 1))
        self.assertIn("Disabled.", err)

    def test_activity_filters_and_shows_why_something_failed(self) -> None:
        path = f"/v1/workspaces/{WORKSPACE}/activity"
        event = {"event": "deployment_queued", "outcome": "failure", "occurredAt": "2031-01-02T10:00:00Z", "memberName": "Sam",
                 "source": "mcp", "service": "shop/web", "reason": "image_pull_failed"}
        self.api.routes[("GET", path)] = [(200, {"items": [event]})]
        code, out, err = self.run_cli("activity", "--source", "mcp", "--days", "7", "--failed", "--limit", "1")
        self.assertEqual(code, 0)
        self.assertIn("shop/web", out)
        self.assertIn("failure (the image could not be pulled)", out)
        self.assertIn("newest 1", err)
        self.assertEqual(self.api.sent("GET", path)[-1]["path"], path + "?limit=1&source=mcp&days=7&failed=true")
        # A server that does not send the newer fields still works, and JSON stays clean.
        self.api.routes[("GET", path)] = [(200, {"items": [{k: v for k, v in event.items() if k not in ("service", "reason")}]})]
        code, out, err = self.run_cli("activity", "--json")
        self.assertEqual((code, err, len(json.loads(out))), (0, "", 1))
        self.assertEqual(self.api.sent("GET", path)[-1]["path"], path + "?limit=50")
        for bad in (("--days", "0"), ("--limit", "501"), ("--source", "github")):
            with self.assertRaises(SystemExit):
                self.run_cli("activity", *bad)

    def test_usage_shows_unknown_apart_from_zero(self):
        self.api.routes[("GET", f"{BASE}/usage")] = [(200, {"days": [
            {"date": "2031-01-01", "cpuCoreHours": None, "memoryGibHours": None, "ingressBytes": None,
             "egressBytes": None, "computeCoverage": 0, "networkCoverage": 0},
            {"date": "2031-01-02", "cpuCoreHours": 0.0, "memoryGibHours": 1.5, "ingressBytes": 0,
             "egressBytes": 2500000, "computeCoverage": 1, "networkCoverage": 0.5}], "billing": "none"})]
        code, out, _err = self.run_cli("usage", "--days", "2")
        self.assertEqual(code, 0)
        lines = out.splitlines()
        self.assertIn("unknown", next(line for line in lines if line.startswith("2031-01-01")))
        today = next(line for line in lines if line.startswith("2031-01-02"))
        self.assertIn("0.000", today)
        self.assertIn("2.5 MB", today)
        self.assertNotIn("unknown", today)

    def test_budget_shows_the_stop_and_the_limits(self):
        self.api.routes[("GET", f"{BASE}/budget")] = [(200, {
            "period": "2031-01", "resetsAt": "2031-02-01T00:00:00Z", "currency": "SAR", "monthlyBudget": "10.00",
            "spent": "10.05", "usedPercent": 100, "state": "reached", "maxDelayMinutes": 5,
            "quotas": {"projects": {"used": 2, "limit": 20}, "instances": {"used": None, "limit": 6}}})]
        code, out, _err = self.run_cli("budget")
        self.assertEqual(code, 0)
        self.assertIn("10.05 of 10.00 SAR", out)
        self.assertIn("apps are stopped", out)
        self.assertIn("running instances", out)

    def test_deploy_refuses_a_tag_before_sending(self):
        code, _out, err = self.run_cli("deploy", "shop/web", "--image", "registry.example/app:latest")
        self.assertEqual((code, self.api.requests), (1, []))
        self.assertIn("digest", err)

    def test_deploy_wait_reports_progress_and_failure(self):
        path = f"{BASE}/services/{SERVICE}/deployments"
        self.api.routes[("POST", path)] = [(202, self.api.deployment("queued"))]
        self.api.routes[("GET", path)] = [
            (200, {"items": [self.api.deployment("provisioning", reason="waiting_for_capacity")]}),
            (200, {"items": [self.api.deployment("provisioning", reason="waiting_for_capacity")]}),
            (200, {"items": [self.api.deployment("ready")]})]
        code, out, _err = self.run_cli("deploy", "shop/web", "--image", IMAGE, "--wait")
        self.assertEqual(code, 0)
        self.assertEqual(out.count("waiting for a server"), 1)
        self.assertIn("ready", out)
        self.api.routes[("GET", path)] = [(200, {"items": [self.api.deployment("failed", reason="workload_failed")]})]
        self.api.routes[("GET", f"{BASE}/deployments/{DEPLOYMENT}/logs")] = [(200, {"nextCursor": None, "items": [
            {"observedAt": "2026-01-01T00:00:00Z", "message": "PermissionError: clients.json\x1b[2J"}]})]
        code, out, err = self.run_cli("deploy", "shop/web", "--image", IMAGE, "--wait")
        self.assertEqual(code, 1)
        self.assertIn("ezytech logs", err)
        for command in (out, self.run_cli("status", "shop/web")[1]):
            self.assertIn("PermissionError: clients.json", command)
            self.assertNotIn("\x1b", command)
        self.assertIn("--deployment " + DEPLOYMENT, self.run_cli("logs", "shop/web")[2])

    def test_logs_are_ordered_paged_and_free_of_terminal_codes(self):
        path = f"{BASE}/deployments/{DEPLOYMENT}/logs"
        line = lambda number: {"observedAt": "2026-01-01T00:00:00Z", "message": f"line {number} \x1b[2J\x1b]0;x\x07\r"}
        self.api.routes[("GET", path)] = [
            (200, {"items": [line(3), line(2)], "nextCursor": "2"}), (200, {"items": [line(1)], "nextCursor": None})]
        code, out, _err = self.run_cli("logs", "shop/web")
        self.assertEqual(code, 0)
        self.assertLess(out.index("line 1"), out.index("line 3"))
        self.assertFalse(set("\x1b\x07\r") & set(out))
        self.assertIn("before=2", self.api.sent("GET", path)[1]["path"])

    def test_variable_values_come_from_standard_input_and_are_not_printed(self):
        path = f"{BASE}/services/{SERVICE}/variables/API_KEY"
        self.api.routes[("PUT", path)] = [(204, None)]
        code, out, err = self.run_cli("env", "set", "shop/web", "API_KEY", stdin="s3cret value\n")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.api.sent("PUT", path)[0]["body"], {"value": "s3cret value"})
        self.assertNotIn("s3cret", out + err)
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
            cli.main(["env", "set", "shop/web", "API_KEY", "s3cret"])

    def test_databases_use_a_short_token_and_hide_internal_references(self):
        self.api.routes[("POST", "/v1/auth/access-tokens")] = [(200, {"access_token": "short", "expires_in": 60})]
        self.api.routes[("GET", f"/v1/projects/{PROJECT}/databases")] = [(200, {"items": [{
            "databaseId": DEPLOYMENT, "name": "main", "engine": "postgresql", "version": "18.7", "status": "ready",
            "secretRef": "secret-ref:x"}]})]
        code, out, err = self.run_cli("db", "list", "shop", "--json")
        self.assertEqual(code, 0, err)
        self.assertNotIn("secret-ref", out)
        self.assertEqual(self.api.sent("GET", f"/v1/projects/{PROJECT}/databases")[0]["headers"]["Authorization"], "Bearer short")
        self.api.routes[("GET", f"/v1/projects/{PROJECT}/databases")] = [(403, {"error": {"code": "insufficient_scope"}})]
        self.assertIn("does not include", self.run_cli("db", "list", "shop")[2])

    ACTION = "50000000-0000-4000-8000-000000000001"

    def action(self, kind="variable_delete", status="pending"):
        self.api.routes[("POST", f"{BASE}/tool-actions")] = [(201, {
            "actionId": self.ACTION, "kind": kind, "status": "pending", "expiresAt": "2030-01-01T10:15:00Z",
            "url": f"{self.api.url}/console/#/confirm/{self.ACTION}"})]
        self.api.routes[("GET", f"{BASE}/tool-actions/{self.ACTION}")] = [
            (200, {"actionId": self.ACTION, "kind": kind, "status": "pending", "expiresAt": "x"}),
            (200, {"actionId": self.ACTION, "kind": kind, "status": status, "expiresAt": "x"})]

    def test_deletions_and_secrets_are_finished_in_the_console(self):
        self.api.routes[("POST", "/v1/auth/access-tokens")] = [(200, {"access_token": "short", "expires_in": 60})]
        self.api.routes[("GET", f"/v1/projects/{PROJECT}/databases")] = [(200, {"items": [
            {"databaseId": DEPLOYMENT, "name": "main", "status": "ready"}]})]
        self.api.routes[("GET", f"/v1/projects/{PROJECT}/database-backups")] = [(200, {"items": [{"backupId": DEPLOYMENT}]})]
        self.api.routes[("GET", f"{BASE}/projects/{PROJECT}/domains")] = [(200, {"items": [
            {"hostname": "app.example.test", "domainId": DEPLOYMENT, "serviceId": SERVICE}]})]
        for argv, body in (
                (("env", "unset", "shop/web", "MODE"), {"kind": "variable_delete", "target": {"serviceId": SERVICE, "name": "MODE"}}),
                (("env", "generate", "shop/web", "ADMIN_TOKEN"),
                 {"kind": "variable_generate", "target": {"serviceId": SERVICE, "name": "ADMIN_TOKEN"}}),
                (("db", "delete", "shop", "main"),
                 {"kind": "database_delete", "target": {"projectId": PROJECT, "databaseId": DEPLOYMENT}}),
                (("db", "restore", "shop", DEPLOYMENT, "copy"),
                 {"kind": "database_restore", "target": {"projectId": PROJECT, "backupId": DEPLOYMENT, "name": "copy"}}),
                (("domains", "remove", "app.example.test"), {"kind": "domain_delete", "target": {"domainId": DEPLOYMENT}}),
                (("github", "disconnect", "shop/web"), {"kind": "github_disconnect", "target": {"serviceId": SERVICE}}),
                (("registry", "create"), {"kind": "registry_create", "target": {}})):
            with self.subTest(argv=argv):
                self.action()
                code, out, err = self.run_cli(*argv)
                self.assertEqual(code, 0, err)
                self.assertIn(f"/console/#/confirm/{self.ACTION}", out)
                self.assertEqual(self.api.sent("POST", f"{BASE}/tool-actions")[-1]["body"], body)
        self.assertFalse([r for r in self.api.requests if r["method"] == "DELETE"])
        cli.webbrowser.open.assert_called()

    def test_docker_signs_in_after_confirmation_and_the_password_is_never_shown(self):
        self.action(kind="registry_login", status="confirmed")
        credential = {"registry": "registry.127.0.0.1", "repositoryPrefix": "customers/x/", "username": "ws-1", "password": "pw-synthetic"}
        self.api.routes[("POST", f"{BASE}/tool-actions/{self.ACTION}/claim")] = [(200, credential)]
        done = mock.Mock(returncode=0, stdout="", stderr="")
        with mock.patch("ezytech.containers.shutil.which", return_value="/usr/bin/docker"), \
                mock.patch("ezytech.containers.subprocess.run", return_value=done) as run:
            for argv in (("registry", "login"), ("registry", "login", "--json")):
                code, out, err = self.run_cli(*argv)
                self.assertEqual(code, 0, err)
                self.assertNotIn("pw-synthetic", out + err)
            self.assertNotIn("pw-synthetic", str(run.call_args.args))
            self.assertEqual(run.call_args.kwargs["input"], "pw-synthetic")
            run.reset_mock()
            self.action(kind="registry_login", status="declined")
            self.assertEqual(self.run_cli("registry", "login")[0], 1)
            run.assert_not_called()

    def test_a_top_up_is_confirmed_and_paid_in_the_browser(self):
        bill = {"currency": "SAR", "collectionEnabled": False, "invoices": [], "topups": [], "stoppedForPayment": True, "balance": {
            "available": "37.50", "paid": "37.50", "bonus": "0.00", "offer": "0.00", "auto": {"enabled": False, "belowUsd": None, "amountUsd": None}}}
        self.api.routes[("GET", f"{BASE}/billing")] = [(200, bill)]
        self.action(kind="topup")
        code, out, err = self.run_cli("topup", "10")
        self.assertEqual((code, self.api.sent("POST", f"{BASE}/tool-actions")[-1]["body"]), (0, {"kind": "topup", "target": {"amountUsd": "10"}}), err)
        self.assertIn(f"/console/#/confirm/{self.ACTION}", out)
        self.action(kind="topup", status="done")
        code, out, err = self.run_cli("topup", "10", "--wait")
        self.assertEqual(code, 0, err)
        self.assertIn("Balance: 37.50 SAR", out)
        self.assertIn("ezytech topup 10", self.run_cli("balance")[1])
        for status, message in (("declined", "Nothing was charged"), ("unknown", "has not arrived yet")):
            self.action(kind="topup", status=status)
            code, _, err = self.run_cli("topup", "10", "--wait")
            self.assertEqual(code, 1)
            self.assertIn(message, err)
        self.assertEqual(self.run_cli("topup", "ten")[0], 1)
        self.api.routes[("GET", f"{BASE}/billing")] = [(200, {**bill, "balance": None})]
        self.assertIn("no prepaid balance", self.run_cli("balance")[1])

    def test_a_docker_refusal_is_retried_and_hides_the_password(self):
        credential = {"registry": "registry.example.test", "username": "ws-1", "password": "pw-synthetic"}
        early = mock.Mock(returncode=1, stdout="", stderr="401 Unauthorized")
        with mock.patch("ezytech.containers.subprocess.run", side_effect=[early, mock.Mock(returncode=0)]):
            self.assertEqual(containers.sign_in("docker", credential, site="https://example.test", sleep=lambda _s: None)["username"], "ws-1")
        broken = mock.Mock(returncode=1, stdout="", stderr="cannot save pw-synthetic")
        with mock.patch("ezytech.containers.subprocess.run", return_value=broken), self.assertRaises(ApiError) as caught:
            containers.sign_in("docker", credential, site="https://example.test")
        self.assertNotIn("pw-synthetic", caught.exception.message)
        for bad in ({**credential, "registry": "--help"}, {**credential, "registry": "docker.io"}, {**credential, "username": "-x"}, {**credential, "password": ""}):
            with self.assertRaises(ApiError):
                containers.sign_in("docker", bad, site="https://example.test")

    def test_a_confirmed_database_change_is_still_waited_for(self):
        self.action(status="confirmed")
        self.api.routes[("GET", f"{BASE}/tool-actions/{self.ACTION}")].append(
            (200, {"actionId": self.ACTION, "kind": "database_delete", "status": "done", "expiresAt": "x"}))
        self.assertEqual(self.run_cli("registry", "create", "--wait")[0], 0)
        self.assertEqual(len(self.api.sent("GET", f"{BASE}/tool-actions/{self.ACTION}")), 3)

    def test_a_full_project_is_explained(self):
        error = Client._error(HTTPError("u", 409, "x", {}, io.BytesIO(b'{"error": {"code": "lab_capacity_reached"}}')))
        self.assertIn("maximum number of databases", error.message)

    def test_waiting_reports_what_the_member_decided(self):
        self.action(status="done")
        self.assertEqual(self.run_cli("env", "unset", "shop/web", "MODE", "--wait")[0], 0)
        self.action(status="declined")
        code, _out, err = self.run_cli("env", "unset", "shop/web", "MODE", "--wait")
        self.assertEqual(code, 1)
        self.assertIn("Nothing was changed: the request is declined", err)
        cli.webbrowser.open.reset_mock()
        self.api.routes[("POST", f"{BASE}/tool-actions")][0][1]["url"] = "https://other.example/console/"
        self.run_cli("env", "unset", "shop/web", "MODE")
        cli.webbrowser.open.assert_not_called()

    def test_github_connects_builds_and_shows_output(self):
        self.api.routes[("GET", f"{BASE}/github")] = [(200, {
            "installations": [{"installationId": 7, "account": "Octo", "status": "active"}], "sources": [],
            "builds": [{"buildId": "b", "serviceId": SERVICE, "commit": "c" * 40, "status": "failed", "reason": "build_failed",
                        "trigger": "push", "createdAt": "2026-01-01T00:00:00Z", "log": "step \x1b[31m1"},
                       {"buildId": "z", "serviceId": DEPLOYMENT, "commit": None, "status": "queued", "reason": None,
                        "trigger": "push", "createdAt": "2026-01-01T00:00:00Z", "log": None}]})]
        path = f"{BASE}/services/{SERVICE}/github"
        self.api.routes[("PUT", path)] = [(204, None)]
        code, _out, err = self.run_cli("github", "connect", "shop/web", "octo/app", "--branch", "dev", "--folder", "apps/web",
                                       "--dockerfile", "docker/web.Dockerfile")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.api.sent("PUT", path)[0]["body"], {
            "installationId": 7, "repository": "octo/app", "branch": "dev", "contextPath": "apps/web", "replicas": 1,
            "dockerfilePath": "docker/web.Dockerfile"})
        self.assertIn("not linked", self.run_cli("github", "connect", "shop/web", "someone/app")[2])
        code, out, _err = self.run_cli("builds", "shop/web", "--log")
        self.assertEqual(code, 0)
        self.assertIn("step 1", out)
        self.assertNotIn("queued", out)

    def test_a_database_says_which_services_to_deploy(self):
        self.api.routes[("POST", "/v1/auth/access-tokens")] = [(200, {"access_token": "short", "expires_in": 60})]
        database = {"databaseId": DEPLOYMENT, "name": "main", "status": "ready", "connectionChangedAt": "2026-01-01T00:00:00.5Z"}
        self.api.routes[("GET", f"/v1/projects/{PROJECT}/databases")] = [(200, {"items": [database]})]
        self.api.routes[("GET", f"{BASE}/services/{SERVICE}/deployments")] = [(200, {"items": [self.api.deployment()]})]
        self.assertIn("Deploy to receive DATABASE_URL: web", self.run_cli("db", "status", "shop", "main")[1])
        database["connectionChangedAt"] = "2025-12-31T23:00:00Z"
        self.assertIn("Has DATABASE_URL: web", self.run_cli("db", "status", "shop", "main")[1])
        database.update(engine="other", variable="OTHER_URL", dataBytes=3 * 1048576, limitBytes=256 * 1048576)
        self.assertIn("Has OTHER_URL: web", self.run_cli("db", "status", "shop", "main")[1])
        self.assertIn("3.0 MiB of 256 MiB", self.run_cli("db", "usage", "shop", "main")[1])
        database["dataBytes"] = None
        self.assertIn("Not measured yet", self.run_cli("db", "usage", "shop", "main")[1])

    def test_a_database_type_is_chosen_from_the_servers_list(self):
        self.api.routes[("POST", "/v1/auth/access-tokens")] = [(200, {"access_token": "short", "expires_in": 60})]
        self.api.routes[("GET", f"/v1/projects/{PROJECT}/database-engines")] = [(200, {"items": [
            {"engine": "mysql", "version": "8.4", "variable": "MYSQL_URL", "backups": True, "limitBytes": 1073741824}]})]
        self.assertIn("MYSQL_URL", self.run_cli("db", "types", "shop")[1])
        path = f"/v1/projects/{PROJECT}/databases"
        self.api.routes[("POST", path)] = [(202, {"databaseId": DEPLOYMENT, "operationId": DEPLOYMENT, "status": "queued"})]
        self.assertIn("MYSQL_URL", self.run_cli("db", "create", "shop", "main", "--type", "mysql")[1])
        self.assertIn("DATABASE_URL", self.run_cli("db", "create", "shop", "main")[1])
        self.assertEqual([call["body"] for call in self.api.sent("POST", path)],
                         [{"engine": "mysql", "name": "main"}, {"engine": "postgresql", "name": "main", "version": "18.7"}])
        engines = f"/v1/projects/{PROJECT}/database-engines"
        self.api.routes[("GET", engines)] = [(200, {"items": [
            {"engine": "store", "label": "Store", "version": "1", "variable": "STORE_URL", "backups": False, "limitBytes": 268435456}]})]
        code, _, said = self.run_cli("db", "create", "shop", "tmp", "--type", "store")
        self.assertTrue(code and "no backups" in said and "--yes" in said, said)
        self.assertEqual(len(self.api.sent("POST", path)), 2)
        self.assertIn("STORE_URL", self.run_cli("db", "create", "shop", "tmp", "--type", "store", "--yes")[1])
        self.api.routes[("POST", path)] = [(422, {"error": {"code": "engine_unavailable"}})]
        self.assertIn("db types", self.run_cli("db", "create", "shop", "main", "--type", "nope")[2])

    def test_domains_show_the_records_to_add(self):
        self.api.routes[("POST", f"{BASE}/projects/{PROJECT}/domains")] = [(201, {
            "hostname": "app.example.test", "status": "pending_validation", "reason": None,
            "ownershipVerification": {"type": "TXT", "name": "_ezytech.app.example.test", "value": "proof"},
            "customerCnameTarget": "customers.example.test", "sslValidationRecords": []})]
        code, out, err = self.run_cli("domains", "add", "shop/web", "app.example.test")
        self.assertEqual(code, 0, err)
        for text in ("proof", "CNAME", "customers.example.test", "domains verify app.example.test"):
            self.assertIn(text, out)

    def test_a_service_address_needs_no_hostname_and_no_records(self):
        self.api.routes[("POST", f"{BASE}/projects/{PROJECT}/domains")] = [(201, {
            "hostname": "web-k7m2xq.example.test", "kind": "platform", "status": "provisioning",
            "reason": None, "customerCnameTarget": None, "sslValidationRecords": []})]
        code, out, err = self.run_cli("domains", "add", "shop/web")
        self.assertEqual(code, 0, err)
        self.assertIn("web-k7m2xq.example.test", out)
        self.assertIn("No DNS records", out)
        self.assertNotIn("CNAME", out)

    def test_status_shows_only_this_services_address_and_build_queues(self):
        self.api.routes[("GET", f"{BASE}/services/{SERVICE}/deployments")] = [(200, {"items": [self.api.deployment()]})]
        code, out, err = self.run_cli("status", "shop/web")
        self.assertEqual(code, 0, err)
        self.assertIn("https://web-k7m2xq.example.test", out)
        self.assertNotIn("other.example.test", out)
        self.api.routes[("POST", f"{BASE}/services/{SERVICE}/builds")] = [(202, {"buildId": "b", "status": "queued"})]
        code, out, err = self.run_cli("build", "shop/web")
        self.assertEqual(code, 0, err)
        self.assertIn("Build queued", out)

    def test_a_noun_alone_lists_when_it_needs_no_argument(self):
        for command, expected in (("projects", "shop"), ("services", "shop/web")):
            with self.subTest(command=command):
                code, out, err = self.run_cli(command)
                self.assertEqual(code, 0, err)
                self.assertIn(expected, out)
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            cli.build_parser().parse_args(["domains"])

    def test_common_refusals_say_what_to_do(self):
        refused = {"code": "x", "message": "The requested resource was not found."}
        self.api.routes[("POST", f"{BASE}/services/{SERVICE}/builds")] = [(404, refused)]
        code, _out, err = self.run_cli("build", "shop/web")
        self.assertEqual(code, 1)
        self.assertIn("No GitHub repository is connected to shop/web", err)
        self.api.routes[("POST", f"{BASE}/projects/{PROJECT}/domains")] = [(409, refused)]
        code, _out, err = self.run_cli("domains", "add", "shop/web")
        self.assertEqual(code, 1)
        self.assertIn("already has an Ezytech address", err)

    def test_a_new_project_waits_for_the_database_service(self):
        self.api.routes[("POST", "/v1/auth/access-tokens")] = [(200, {"access_token": "short", "expires_in": 60})]
        missing = (404, {"error": {"code": "not_found"}})
        self.api.routes[("GET", f"/v1/projects/{PROJECT}/databases")] = [missing, missing, (200, {"items": []})]
        code, _out, err = self.run_cli("db", "list", "shop")
        self.assertEqual(code, 0, err)
        self.api.routes[("GET", f"/v1/projects/{PROJECT}/databases")] = [missing]
        code, _out, err = self.run_cli("db", "list", "shop")
        self.assertEqual(code, 1)
        self.assertIn("not ready yet", err)

    def test_a_separate_database_address_gets_no_extra_headers(self):
        other = FakeApi()
        self.addCleanup(other.server.server_close)
        self.addCleanup(other.server.shutdown)
        self.api.routes[("POST", "/v1/auth/access-tokens")] = [(200, {"access_token": "short", "expires_in": 60})]
        other.routes[("GET", f"/v1/projects/{PROJECT}/databases")] = [(200, {"items": []})]
        client = Client(TOKEN, url=self.api.url, database_url=other.url, headers={"X-Server-Key": "k"})
        self.assertEqual(client.databases("shop"), [])
        self.assertEqual(self.api.sent("GET", "/v1/tools/self")[0]["headers"]["X-Server-Key"], "k")
        sent = other.sent("GET", f"/v1/projects/{PROJECT}/databases")[0]["headers"]
        self.assertNotIn("X-Server-Key", sent)
        self.assertEqual(sent["Authorization"], "Bearer short")

    def test_creating_twice_or_with_a_bad_name_says_so(self):
        self.api.routes[("POST", f"{BASE}/projects")] = [(409, {"code": "conflict", "message": "x"})]
        self.assertIn("shop already exists", self.run_cli("projects", "create", "shop")[2])
        self.api.routes[("POST", f"{BASE}/projects")] = [(422, {"code": "invalid_request", "message": "x"})]
        self.assertIn("lowercase letters", self.run_cli("projects", "create", "Bad Name")[2])

    def test_the_credential_is_never_sent_through_a_redirect_or_plain_http(self):
        elsewhere = FakeApi()
        self.addCleanup(elsewhere.server.server_close)
        self.addCleanup(elsewhere.server.shutdown)
        self.api.routes[("GET", "/v1/tools/self")] = [(302, None, {"Location": elsewhere.url + "/v1/tools/self"})]
        with self.assertRaises(ApiError):
            Client(TOKEN, url=self.api.url).whoami()
        self.assertEqual(elsewhere.requests, [])
        for url in ("http://example.test", "https://user:pass@example.test", "https://example.test/path", "ftp://x"):
            with self.assertRaises(ValueError):
                check_url(url)

    @unittest.skipUnless(os.name == "posix", "file modes")
    def test_a_readable_credential_file_is_refused(self):
        self.store.save(TOKEN)
        self.store.path.chmod(0o644)
        with self.assertRaises(StoreError):
            self.store.load()

    def test_names_must_be_exact(self):
        self.assertIn("No service named wbe", self.run_cli("status", "shop/wbe")[2])
        self.assertIn("PROJECT/SERVICE", self.run_cli("status", "web")[2])


if __name__ == "__main__":
    unittest.main()
