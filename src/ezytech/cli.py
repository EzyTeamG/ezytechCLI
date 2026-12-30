"""The ezytech command."""

from __future__ import annotations

import argparse
import getpass
import json
import os
import platform
import re
import sys
import webbrowser

from . import __version__
from . import containers
from .client import DEFAULT_URL, ApiError, Client, NetworkError
from .store import CredentialStore, StoreError

_DIGEST_IMAGE = re.compile(r"^\S+@sha256:[0-9a-f]{64}$")
# Terminal control sequences in app logs could rewrite what you see.
_CONTROL = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|[\x00-\x08\x0b-\x1f\x7f-\x9f]")
_REASONS = {
    "waiting_for_capacity": "waiting for a server to start",
    "workspace_full": "the workspace limit is in use; stop a service or lower its replicas",
    "image_pull_failed": "the image could not be pulled",
    "workload_failed": "the app stopped or failed its health check",
    "deployment_timeout": "the app did not answer its health check in time",
    "reconcile_error": "an Ezytech error; it is retried",
    "registry_not_allowed": "this image registry is not enabled",
}


_ACCESS = {"read": "read only", "deploy": "read and deploy", "manage": "read, deploy and manage"}


def clean(value) -> str:
    return _CONTROL.sub("", "" if value is None else str(value)).replace("\t", " ")


def table(rows: list[list], headers: list[str]) -> None:
    if not rows:
        print("Nothing here yet.")
        return
    cells = [[clean(cell).replace("\n", " ") for cell in row] for row in [headers, *rows]]
    widths = [max(len(row[index]) for row in cells) for index in range(len(headers))]
    for row in cells:
        print("  ".join(cell.ljust(width) for cell, width in zip(row, widths)).rstrip())


def _between(low: int, high: int):
    def number(text: str) -> int:
        if not (text.isascii() and text.isdigit() and low <= int(text) <= high):
            raise argparse.ArgumentTypeError(f"must be a number from {low} to {high}")
        return int(text)
    return number


def state(item: dict) -> str:
    reason = item.get("reason")
    return f"{item['status']} ({_REASONS.get(reason, reason)})" if reason else item["status"]


class App:
    def __init__(self, args, client: Client, store: CredentialStore) -> None:
        self.args, self.client, self.store = args, client, store

    def show(self, data, render) -> None:
        if self.args.json:
            print(json.dumps(data, ensure_ascii=False, indent=2))
        else:
            render(data)

    def opened(self, action: dict) -> None:
        # Never open an address outside the API's own site.
        if not self.args.no_browser and action["url"].startswith(self.client.url + "/"):
            webbrowser.open(action["url"])

    def confirm(self, action: dict, what: str) -> None:
        """Hand over to the console: deletions, restores and shared secrets are finished there."""
        if not self.args.wait:
            def render(_data) -> None:
                print(f"{what}\nOpen {clean(action['url'])}\nThe link works once, until {action['expiresAt'][11:16]} UTC.")
                self.opened(action)
            return self.show(action, render)
        print(f"{what}\nOpen {clean(action['url'])}\nWaiting…", file=sys.stderr)
        self.opened(action)
        result = self.client.wait_for_action(action)
        if result["status"] in ("confirmed", "unknown"):
            raise ApiError(409, "not_verified", "You confirmed it, but the result is not known yet. Check it with: ezytech db list PROJECT")
        if result["status"] != "done":
            raise ApiError(409, "not_confirmed", f"Nothing was changed: the request is {result['status']}.")
        self.said(result, "Confirmed in the console.")

    def said(self, data, message: str) -> None:
        self.show(data, lambda _data: print(message))

    # --- account

    def login(self) -> None:
        if os.environ.get("EZYTECH_TOKEN"):
            raise ApiError(400, "token_in_environment", "EZYTECH_TOKEN is set and would hide this sign-in. Unset it first.")
        label = self.args.name or re.sub(r"[^A-Za-z0-9 ._-]", "-", platform.node())[:60].lstrip(" ._-") or "terminal"
        started = self.client.start_sign_in(
            source="cli", scope="read" if self.args.read_only else "deploy" if self.args.deploy_only else "manage",
            label=label)
        address = started["verificationUri"]
        print(f"Open {address}\nand enter this code: {started['userCode']}\n", file=sys.stderr)
        print("Approve it only in your own console. Waiting…", file=sys.stderr)
        # Never open an address outside the API's own site.
        if not self.args.no_browser and address.startswith(self.client.url + "/"):
            webbrowser.open(address)
        approved = self.client.wait_for_approval(started)
        previous = self.store.load() if self.store.path.exists() else None
        self.store.save(approved.pop("accessToken"))
        if previous:
            try:
                Client(previous, url=self.client.url).sign_out()
            except (ApiError, NetworkError):
                pass
        self.show(approved, self._identity)

    @staticmethod
    def _identity(data: dict) -> None:
        workspace = data["workspace"]
        access = _ACCESS.get(data["scope"], data["scope"])
        print(f"{clean(data['email'])}\nWorkspace: {clean(workspace['name'])} ({workspace['role']})\n"
              f"Access: {access}, until {data['expiresAt'][:10]}")

    def logout(self) -> None:
        if os.environ.get("EZYTECH_TOKEN"):
            raise ApiError(400, "token_in_environment", "The credential comes from EZYTECH_TOKEN. Unset it, and remove the tool in the console.")
        if self.store.load() is None:
            return self.said({"signedOut": True}, "You are not signed in.")
        try:
            self.client.sign_out()
        except ApiError as error:
            if error.status != 401:
                raise
        self.store.delete()
        self.said({"signedOut": True}, "Signed out. This computer no longer has access.")

    def whoami(self) -> None:
        self.show(self.client.whoami(), self._identity)

    def workspaces(self) -> None:
        self.show(self.client.workspaces(), lambda items: table(
            [[i["name"], i["role"], "suspended" if i["suspended"] else "active"] for i in items],
            ["WORKSPACE", "ROLE", "STATE"]))

    # --- projects and services

    def projects(self) -> None:
        self.show(self.client.projects(), lambda items: table(
            [[i["name"], i["createdAt"][:10], i["projectId"]] for i in items], ["PROJECT", "CREATED", "ID"]))

    def projects_create(self) -> None:
        self.said(self.client.create_project(self.args.name), f"Created project {self.args.name}.")

    def services(self) -> None:
        names = [self.args.project] if self.args.project else [i["name"] for i in self.client.projects()]
        items = [{"project": name, **item} for name in names for item in self.client.services(name)]
        self.show(items, lambda rows: table(
            [[f"{i['project']}/{i['name']}", state(i), i["containerPort"], i["healthPath"]] for i in rows],
            ["SERVICE", "STATUS", "PORT", "HEALTH"]))

    def services_create(self) -> None:
        self.said(self.client.create_service(self.args.service, port=self.args.port, health_path=self.args.health_path),
                  f"Created service {self.args.service}.")

    # --- deployments

    def _follow(self, deployment: dict) -> None:
        if not self.args.wait:
            return self.said(deployment, f"Deployment {deployment['revision']} accepted. "
                                         f"Follow it with: ezytech status {self.args.service}")
        for deployment in self.client.wait(self.args.service, deployment["deploymentId"], timeout=self.args.timeout):
            if not self.args.json:
                print(f"Deployment {deployment['revision']}: {state(deployment)}", flush=True)
        if self.args.json:
            self.show(deployment, None)
        if deployment["status"] != "ready":
            if not self.args.json and deployment["status"] == "failed":
                self._failure()
            raise ApiError(409, "deployment_failed", f"Not deployed. See all output with: ezytech logs {self.args.service} "
                                                    f"--deployment {deployment['deploymentId']}")
        if not self.args.json:
            self._addresses(self.client.addresses(self.args.service))

    def _failed(self, limit: int) -> dict | None:
        try:
            return self.client.failure(self.args.service, limit=limit)
        except (ApiError, NetworkError):
            return None  # extra help only; the command itself has its answer

    def _failure(self) -> None:
        failure = self._failed(15)
        if failure is None or not failure["lines"]:
            return
        print(f"\nLast output of deployment {failure['deployment']['revision']}:")
        for line in failure["lines"]:
            print(f"  {line['observedAt'][:19]}  {clean(line['message'])}")

    @staticmethod
    def _addresses(items: list[dict]) -> None:
        for item in items:
            print(f"Address: https://{clean(item['hostname'])}" + ("" if item["status"] == "active" else f" ({state(item)})"))

    def build(self) -> None:
        self.said(self.client.build(self.args.service),
                  f"Build queued. It is deployed when it finishes; follow it with: ezytech status {self.args.service}")

    def deploy(self) -> None:
        if _DIGEST_IMAGE.fullmatch(self.args.image) is None:
            raise ApiError(422, "invalid_image_reference",
                           "Use the image with its digest: PATH/web@sha256:… "
                           "Print it with: docker buildx imagetools inspect PATH/web:TAG")
        self._follow(self.client.deploy(self.args.service, self.args.image, self.args.replicas))

    def rollback(self) -> None:
        self._follow(self.client.rollback(self.args.service))

    def stop(self) -> None:
        self.said(self.client.stop(self.args.service), f"Stopping {self.args.service}. Its settings are kept.")

    def status(self) -> None:
        service = self.client.service(self.args.service)
        items = sorted(self.client.deployments(self.args.service), key=lambda item: -item["revision"])
        addresses = self.client.addresses(self.args.service)

        def render(_data) -> None:
            print(f"{self.args.service}: {state(service)}")
            self._addresses(addresses)
            print()
            table([[i["revision"], "active" if i["deploymentId"] == service["activeDeploymentId"] else "",
                    state(i), i["replicas"], i["createdAt"][:16].replace("T", " "), i["deploymentId"]] for i in items[:10]],
                  ["REVISION", "", "STATUS", "REPLICAS", "CREATED (UTC)", "ID"])
            self._failure()
        self.show({"service": service, "deployments": items, "addresses": addresses}, render)

    def logs(self) -> None:
        lines = self.client.logs(self.args.service, deployment_id=self.args.deployment, limit=self.args.lines)
        if self.args.deployment is None and not self.args.json:
            failure = self._failed(1)
            if failure is not None:
                failed = failure["deployment"]
                print(f"Deployment {failed['revision']} failed. See its output with: ezytech logs {self.args.service} "
                      f"--deployment {failed['deploymentId']}", file=sys.stderr)

        def render(items) -> None:
            if not items:
                print("No log lines in the last 24 hours.", file=sys.stderr)
            for line in items:
                print(f"{line['observedAt'][:19]}  {clean(line['message'])}")
        self.show(lines, render)

    # --- variables

    def env(self) -> None:
        def render(data) -> None:
            table([[i["name"], i["updatedAt"][:16].replace("T", " ")] for i in data["items"]], ["VARIABLE", "UPDATED (UTC)"])
            if data["deploymentNeeded"]:
                print("\nDeploy again for the running app to receive the latest values.")
        self.show(self.client.variables(self.args.service), render)

    def env_set(self) -> None:
        # The value is never an argument: arguments end up in shell history and process lists.
        if sys.stdin.isatty():
            value = getpass.getpass(f"Value for {self.args.name} (hidden): ")
        else:
            value = sys.stdin.read()
            value = value[:-1] if value.endswith("\n") else value
        self.client.set_variable(self.args.service, self.args.name, value)
        self.said({"name": self.args.name, "saved": True}, f"Saved {self.args.name}. It applies from the next deployment.")

    def env_unset(self) -> None:
        self.confirm(self.client.request_variable_delete(self.args.service, self.args.name),
                     f"Confirm in the console that {self.args.name} should be deleted from {self.args.service}.")

    def env_generate(self) -> None:
        self.confirm(self.client.request_variable(self.args.service, self.args.name, generate=True),
                     f"Ezytech generates {self.args.name} when you confirm, and shows it once in the console.")

    # --- GitHub

    def github(self) -> None:
        def render(data) -> None:
            table([[i["account"] or i["installationId"], i["status"]] for i in data["installations"]], ["GITHUB ACCOUNT", "STATUS"])
            print()
            table([[i["service"], i["repository"], i["branch"], i["contextPath"], i.get("dockerfilePath") or "Dockerfile in the folder"]
                   for i in data["sources"]], ["SERVICE", "REPOSITORY", "BRANCH", "FOLDER", "DOCKERFILE"])
            if not data["installations"]:
                print("\nLink your GitHub account in the console: https://ezytech.dev/console/#/developers")
        self.show(self.client.github(), render)

    def github_repositories(self) -> None:
        self.show(self.client.repositories(), lambda items: table(
            [[r["repository"], r["defaultBranch"], "private" if r["private"] else "public"]
             for i in items for r in i["repositories"]], ["REPOSITORY", "DEFAULT BRANCH", ""]))

    def github_connect(self) -> None:
        self.said(self.client.connect_repository(
            self.args.service, self.args.repository, branch=self.args.branch, folder=self.args.folder,
            dockerfile=self.args.dockerfile, replicas=self.args.replicas),
            f"Connected. Push to {self.args.branch}, or run: ezytech build {self.args.service}")

    def github_disconnect(self) -> None:
        self.confirm(self.client.request_disconnect(self.args.service),
                     f"Confirm in the console that {self.args.service} should stop following its repository.")

    def github_unlink(self) -> None:
        self.confirm(self.client.request_unlink(self.args.account),
                     f"Confirm in the console that {self.args.account} should be unlinked from this workspace.")

    def builds(self) -> None:
        items = self.client.builds(self.args.service)

        def render(rows) -> None:
            table([[i["createdAt"][:16].replace("T", " "), state(i), (i["commit"] or "")[:8], i["trigger"], i["buildId"]]
                   for i in rows], ["STARTED (UTC)", "STATUS", "COMMIT", "TRIGGER", "ID"])
            if self.args.log and rows:
                print()
                print("\n".join(clean(line) for line in (rows[0].get("log") or "No output yet.").splitlines()))
        self.show(items, render)

    # --- workspace, for reading

    def registry(self) -> None:
        self.show(self.client.registry(), lambda data: table(
            [[i["username"], i.get("label") or "-", i["createdAt"][:10], i["credentialId"]] for i in data["items"]],
            ["USERNAME", "COMPUTER OR TOOL", "CREATED", "ID"]))

    def registry_login(self) -> None:
        engine = containers.find_engine()
        action = self.client.request_action("registry_login")
        print(f"Confirm in the console that this computer may push images.\nOpen {clean(action['url'])}\nWaiting…", file=sys.stderr)
        self.opened(action)
        status = self.client.wait_for_action(action, ongoing=("pending",))["status"]
        if status != "confirmed":
            raise ApiError(409, "not_confirmed", f"Nothing was changed: the request is {status}.")
        result = containers.sign_in(engine, self.client.claim_registry_login(action["actionId"]), site=self.client.url)

        def render(_data) -> None:
            print(f"{engine} on this computer can now push to {clean(result['imagePrefix'])}")
            if result["passwordStoredIn"] == "file":
                print(f"Note: {engine} keeps the password in a file of your user account. A system keychain is safer: "
                      "https://docs.docker.com/go/credential-store/")
            print("End it with: ezytech registry logout")
        self.show(result, render)

    def registry_logout(self) -> None:
        data = self.client.registry()
        containers.sign_out(containers.find_engine(), data["registry"])
        self.said({"registry": data["registry"], "signedOut": True},
                  "Signed out on this computer. To end the credential itself, run: ezytech registry revoke ID "
                  "(find it with ezytech registry), or ezytech logout.")

    def registry_create(self) -> None:
        self.confirm(self.client.request_action("registry_create"),
                     "Confirm in the console. The password is shown there once.")

    def registry_revoke(self) -> None:
        self.confirm(self.client.request_action("registry_revoke", credentialId=self.args.credential),
                     "Confirm in the console that this push access should end.")

    def activity(self) -> None:
        def result(item: dict) -> str:
            reason = item.get("reason")
            return f"{item['outcome']} ({_REASONS.get(reason, reason.replace('_', ' '))})" if reason else item["outcome"]
        items = self.client.activity(source=self.args.source, days=self.args.days, failed=self.args.failed, limit=self.args.limit)
        self.show(items, lambda items: table(
            [[i["occurredAt"][:16].replace("T", " "), i["event"].replace("_", " "), i.get("service") or "", i["memberName"],
              i["source"], result(i)] for i in items], ["TIME (UTC)", "EVENT", "SERVICE", "MEMBER", "FROM", "RESULT"]))
        if len(items) == self.args.limit:
            more = " Use --limit, up to 500." if self.args.limit < 500 else " Use --days or --source to narrow them."
            print(f"These are the newest {self.args.limit}; there may be older ones.{more}", file=sys.stderr)

    def billing(self) -> None:
        def render(data) -> None:
            if not data["collectionEnabled"]:
                print("Nothing is charged during the pilot. Invoices are examples.")
            table([[i["number"], i["period"] or i["issuedAt"][:10], i["total"], i["status"]] for i in data["invoices"]],
                  ["INVOICE", "PERIOD OR DAY", f"TOTAL ({data['currency']})", "STATUS"])
        self.show(self.client.billing(), render)

    def balance(self) -> None:
        data = self.client.billing()

        def render(data) -> None:
            balance = data.get("balance")
            if balance is None:
                return print("This workspace has no prepaid balance. Nothing is charged during the pilot.")
            print(f"Balance: {balance['available']} {data['currency']} (paid {balance['paid']}, extra {balance['bonus']}, offers {balance['offer']})")
            auto = balance["auto"]
            print(f"Automatic top-up: ${auto['amountUsd']} when the balance falls below ${auto['belowUsd']}" if auto["enabled"]
                  else "Automatic top-up: off. Turn it on in the console.")
            if data.get("stoppedForPayment"):
                print("Your apps are stopped because the balance is used up. Add balance with: ezytech topup 10")
        self.show({key: data.get(key) for key in ("currency", "displayCurrency", "balance", "topups", "stoppedForPayment")}, render)

    def topup(self) -> None:
        action = self.client.request_topup(self.args.amount)
        what = f"Confirm the ${self.args.amount} top-up in the console, then pay on PayPal's page."
        if not self.args.wait:
            return self.confirm(action, what)
        print(f"{what}\nOpen {clean(action['url'])}\nWaiting…", file=sys.stderr)
        self.opened(action)
        status = self.client.wait_for_action(action)["status"]
        if status in ("confirmed", "unknown"):
            raise ApiError(409, "not_verified", "The payment has not arrived yet. Check later with: ezytech balance")
        if status != "done":
            raise ApiError(409, "not_confirmed", f"Nothing was charged: the request is {status}.")
        self.balance()

    # --- domains

    @staticmethod
    def _records(item: dict) -> None:
        print(f"{item['hostname']}: {state(item)}")
        if item.get("kind") == "platform":
            print("No DNS records are needed. It opens once a deployment is ready.")
            return
        records = [item.get("ownershipVerification"), item.get("cloudflareOwnershipVerification")]
        for validation in item.get("sslValidationRecords") or []:
            if validation.get("txt_name"):
                records.append({"type": "TXT", "name": validation["txt_name"], "value": validation.get("txt_value")})
        if item["status"] != "active":
            records.append({"type": "CNAME", "name": item["hostname"], "value": item.get("customerCnameTarget")})
        rows = [[r["type"], r["name"], r["value"]] for r in records if r]
        if rows:
            print("Add these records at your DNS provider, then run: ezytech domains verify " + item["hostname"])
            table(rows, ["TYPE", "NAME", "VALUE"])

    def domains(self) -> None:
        self.show(self.client.domains(self.args.project), lambda items: table(
            [[i["hostname"], state(i)] for i in items], ["DOMAIN", "STATUS"]))

    def domains_add(self) -> None:
        self.show(self.client.add_domain(self.args.service, self.args.hostname), self._records)

    def domains_verify(self) -> None:
        self.show(self.client.verify_domain(self.args.hostname), self._records)

    def domains_remove(self) -> None:
        self.confirm(self.client.request_domain_removal(self.args.hostname),
                     f"Confirm in the console that {self.args.hostname} should be disconnected.")

    # --- usage

    def usage(self) -> None:
        def unknown(value, render):
            return "unknown" if value is None else render(value)

        def size(value):
            for unit in ("B", "KB", "MB", "GB"):
                if value < 1000:
                    return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
                value /= 1000
            return f"{value:.1f} TB"

        def render(data):
            table([[d["date"], unknown(d["cpuCoreHours"], lambda v: f"{v:.3f}"),
                    unknown(d["memoryGibHours"], lambda v: f"{v:.2f}"), unknown(d["ingressBytes"], size),
                    unknown(d["egressBytes"], size), f"{d['computeCoverage']:.0%} / {d['networkCoverage']:.0%}"]
                   for d in reversed(data["days"])],
                  ["DAY (UTC)", "CPU CORE-H", "MEMORY GIB-H", "IN", "OUT", "MEASURED"])
            print("unknown = not measured (not zero). Nothing is charged during the pilot.")

        self.show(self.client.usage(self.args.days), render)

    def budget(self) -> None:
        def render(data):
            print(f"{data['period']}: {data['spent']} of {data['monthlyBudget']} {data['currency']} used "
                  f"({data['usedPercent']}%), VAT included")
            if data["state"] == "reached":
                print("The budget is used up and your apps are stopped. Raise it in the console to start them again.")
            elif data["state"] == "warning":
                print("Over 80% is used. At 100% your apps stop; nothing is deleted.")
            print(f"Resets {data['resetsAt'][:10]}. Apps may run up to {data['maxDelayMinutes']} minutes past the limit.")
            names = {"projects": "projects", "services": "services", "instances": "running instances",
                     "cpuCores": "CPU cores at once", "memoryGib": "GiB memory at once"}
            print()
            table([[names.get(key, key), "-" if item["used"] is None else item["used"], item["limit"]]
                   for key, item in data["quotas"].items()], ["LIMIT", "USED", "MAX"])

        self.show(self.client.budget(), render)

    # --- databases

    def db(self) -> None:
        self.show(self.client.databases(self.args.project), lambda items: table(
            [[i["name"], f"{i['engine']} {i['version']}", i["status"]] for i in items], ["DATABASE", "ENGINE", "STATUS"]))

    def db_create(self) -> None:
        engine = self.args.type
        kind = None if engine == "postgresql" else next(
            (i for i in self.client.database_types(self.args.project) if i["engine"] == engine), None)
        if kind and not kind["backups"] and not self.args.yes:
            print(f"{kind['label']} is a cache of {kind['limitBytes'] // 1048576} MiB. It has no backups and no restore, and a "
                  "restart empties it. When it is full, it removes the keys used least recently.", file=sys.stderr)
            if not sys.stdin.isatty() or input("Create it? [y/N] ").strip().lower() not in ("y", "yes"):
                raise ApiError(400, "not_confirmed", "Nothing was created. Add --yes to accept this without a question.")
        self.said(self.client.create_database(self.args.project, self.args.name, engine),
                  f"Creating {self.args.name}. Your app receives {_connection({'engine': engine})} on its next deployment "
                  "after it is ready.")

    def db_types(self) -> None:
        self.show(self.client.database_types(self.args.project), lambda items: table(
            [[i["engine"], i["version"], i["variable"], "yes" if i["backups"] else "no",
              f"{i['limitBytes'] // 1048576} MiB"] for i in items], ["TYPE", "VERSION", "VARIABLE", "BACKUPS", "LIMIT"]))

    def db_usage(self) -> None:
        def render(data):
            if data["usedBytes"] is None:
                print("Not measured yet. A new database is measured within a minute of being ready.")
                return
            print(f"{data['usedBytes'] / 1048576:.1f} MiB of {data['limitBytes'] // 1048576} MiB used")
        self.show(self.client.database_usage(self.args.project, self.args.name), render)

    def db_backup(self) -> None:
        self.said(self.client.back_up_database(self.args.project, self.args.name), "Backup started.")

    def db_backups(self) -> None:
        self.show(self.client.backups(self.args.project), lambda items: table(
            [[i["backupId"], i["status"], i["createdAt"][:16].replace("T", " ")] for i in items],
            ["BACKUP", "STATUS", "CREATED (UTC)"]))

    def db_restore(self) -> None:
        self.confirm(self.client.request_restore(self.args.project, self.args.backup, self.args.name),
                     f"Confirm the restore in the console. It creates a new database named {self.args.name}; "
                     "the original stays, and your app's connection moves to the copy on the next deployment.")

    def db_delete(self) -> None:
        self.confirm(self.client.request_database_delete(self.args.project, self.args.name),
                     f"Confirm in the console that {self.args.name} and all its data should be deleted.")

    def db_status(self) -> None:
        def render(data) -> None:
            variable = _connection(data["database"])
            print(f"{data['database']['name']}: {data['database']['status']}")
            if data["servicesWithConnection"]:
                print(f"Has {variable}: " + ", ".join(clean(i) for i in data["servicesWithConnection"]))
            if data["servicesToDeploy"]:
                print(f"Deploy to receive {variable}: " + ", ".join(clean(i) for i in data["servicesToDeploy"]))
        self.show(self.client.database_delivery(self.args.project, self.args.name), render)


def _connection(database: dict) -> str:
    """The variable an app receives. The server names it; the rule covers a database that was only just asked for."""
    engine = database.get("engine") or "postgresql"
    return database.get("variable") or ("DATABASE_URL" if engine == "postgresql" else f"{engine.upper()}_URL")


def build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="print JSON")
    parser = argparse.ArgumentParser(prog="ezytech", description="Run and manage your services on Ezytech.")
    parser.add_argument("--version", action="version", version=f"ezytech {__version__}")
    parser.add_argument("--json", action="store_true", help="print JSON")
    top = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")

    def add(parent, name, handler, summary, *arguments):
        item = parent.add_parser(name, help=summary, description=summary, parents=[common])
        item.set_defaults(handler=handler)
        for names, options in arguments:
            item.add_argument(*names, **options)
        return item

    def group(name, summary, default, *arguments):
        """A noun. Without an action it lists, when listing needs no argument."""
        bare = all(options.get("nargs") == "?" for _, options in arguments)
        item = top.add_parser(name, help=summary, description=summary, parents=[common] if bare else [])
        if bare:
            item.set_defaults(handler=default, **{names[0]: None for names, _ in arguments})
        actions = item.add_subparsers(dest="action", required=not bare, metavar="ACTION")
        add(actions, "list", default, "List", *arguments)
        return actions

    def arg(*names, **options):
        return names, options

    service = arg("service", metavar="PROJECT/SERVICE")
    project = arg("project", metavar="PROJECT")
    wait = [arg("--wait", action="store_true", help="wait until the deployment is ready or fails"),
            arg("--timeout", type=int, default=900, metavar="SECONDS", help="how long --wait waits (default 900)")]

    console = [arg("--wait", action="store_true", help="wait until you confirm in the console"),
               arg("--no-browser", action="store_true", help="do not open the browser")]

    add(top, "login", App.login, "Connect this computer. You approve it in the console, and can lower the access there.",
        arg("--read-only", action="store_true", help="ask for reading only"),
        arg("--deploy-only", action="store_true", help="ask for reading and deploying, not databases, variables, GitHub or domains"),
        arg("--name", help="name shown in the console (default: this computer's name)"),
        arg("--no-browser", action="store_true", help="do not open the browser"))
    add(top, "logout", App.logout, "Remove this computer's access")
    add(top, "whoami", App.whoami, "Show the account, workspace and access")
    add(top, "workspaces", App.workspaces, "List the workspace this computer can use")

    projects = group("projects", "List or create projects", App.projects)
    add(projects, "create", App.projects_create, "Create a project", arg("name"))
    services = group("services", "List or create services", App.services, arg("project", nargs="?", metavar="PROJECT"))
    add(services, "create", App.services_create, "Create a service", service,
        arg("--port", type=int, required=True, help="port the app listens on"),
        arg("--health-path", default="/", metavar="PATH", help="path that answers when the app is ready (default /)"))

    add(top, "deploy", App.deploy, "Deploy an image", service,
        arg("--image", required=True, help="image with its digest: PATH/web@sha256:…"),
        arg("--replicas", type=int, default=1, choices=(1, 2, 3)), *wait)
    add(top, "status", App.status, "Show a service and its deployments", service)
    add(top, "logs", App.logs, "Show recent output", service,
        arg("--lines", type=int, default=100, choices=range(1, 1001), metavar="1-1000"),
        arg("--deployment", metavar="ID", help="a specific deployment (default: the active one)"))
    add(top, "build", App.build, "Build the connected GitHub repository and deploy it", service)
    add(top, "rollback", App.rollback, "Return to the previous working deployment", service, *wait)
    add(top, "stop", App.stop, "Stop a service and keep its settings", service)

    env = group("env", "Variables and secrets of a service", App.env, service)
    add(env, "set", App.env_set, "Save a value. It is asked for, or read from standard input.", service, arg("name", metavar="NAME"))
    add(env, "unset", App.env_unset, "Delete a variable", service, arg("name", metavar="NAME"), *console)
    add(env, "generate", App.env_generate, "Save a random secret, shown once in the console", service,
        arg("name", metavar="NAME"), *console)

    domains = group("domains", "Custom domains", App.domains, project)
    add(domains, "add", App.domains_add, "Connect your domain, or create an Ezytech address", service,
        arg("hostname", nargs="?", help="a subdomain you own; leave it out to get an Ezytech address"))
    add(domains, "verify", App.domains_verify, "Check DNS and the certificate", arg("hostname"))
    add(domains, "remove", App.domains_remove, "Disconnect a domain", arg("hostname"), *console)

    add(top, "budget", App.budget, "Show this month's budget and the workspace limits")
    add(top, "usage", App.usage, "Show daily CPU, memory and data transfer",
        arg("--days", type=int, default=7, choices=range(1, 32), metavar="1-31"))

    database = group("db", "Databases", App.db, project)
    add(database, "create", App.db_create, "Create a database", project, arg("name"),
        arg("--type", default="postgresql", help="database type; \"ezytech db types PROJECT\" lists them (default: postgresql)"),
        arg("--yes", action="store_true", help="accept that a type without backups can lose its data"))
    add(database, "types", App.db_types, "List the database types you can create", project)
    add(database, "usage", App.db_usage, "Show storage use", project, arg("name"))
    add(database, "backup", App.db_backup, "Back up now", project, arg("name"))
    add(database, "backups", App.db_backups, "List backups", project)
    add(database, "restore", App.db_restore, "Restore a backup into a new database", project,
        arg("backup", metavar="BACKUP_ID"), arg("name", metavar="NEW_NAME"), *console)
    add(database, "status", App.db_status, "Show a database and which services have its connection", project, arg("name"))
    add(database, "delete", App.db_delete, "Delete a database", project, arg("name"), *console)

    github = group("github", "GitHub accounts and repositories", App.github)
    add(github, "repositories", App.github_repositories, "List repositories you can connect")
    add(github, "connect", App.github_connect, "Build a service from a repository", service,
        arg("repository", metavar="OWNER/REPOSITORY"), arg("--branch", default="main"),
        arg("--folder", default=".", help="build folder (default: the repository root)"),
        arg("--dockerfile", metavar="PATH", help="path from the repository root (default: Dockerfile in the folder)"),
        arg("--replicas", type=int, default=1, choices=(1, 2, 3)))
    add(github, "disconnect", App.github_disconnect, "Stop following a repository", service, *console)
    add(github, "unlink", App.github_unlink, "Unlink a GitHub account from this workspace", arg("account"), *console)
    add(top, "builds", App.builds, "Show recent builds", arg("service", nargs="?", metavar="PROJECT/SERVICE"),
        arg("--log", action="store_true", help="also print the output of the newest build"))

    registry = group("registry", "Image push access", App.registry)
    add(registry, "login", App.registry_login, "Sign Docker in on this computer after you confirm in the console",
        arg("--no-browser", action="store_true", help="do not open the browser"))
    add(registry, "logout", App.registry_logout, "Sign Docker out on this computer")
    add(registry, "create", App.registry_create, "Create push access; the password appears in the console", *console)
    add(registry, "revoke", App.registry_revoke, "End push access", arg("credential", metavar="ID"), *console)
    add(top, "activity", App.activity, "Show recent activity (owners and admins)",
        arg("--source", choices=("console", "cli", "mcp", "platform"), help="only what came from here"),
        arg("--days", type=_between(1, 365), metavar="N", help="only the last N days"),
        arg("--failed", action="store_true", help="only what failed, with the reason"),
        arg("--limit", type=_between(1, 500), default=50, metavar="N", help="how many to show, up to 500 (default: 50)"))
    add(top, "billing", App.billing, "Show invoices")
    add(top, "balance", App.balance, "Show the prepaid balance")
    add(top, "topup", App.topup, "Add balance: you confirm and pay in the browser",
        arg("amount", help="US dollars, 5 or more"), *console)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    as_json = args.json
    try:
        store = CredentialStore()
        token = None if args.handler is App.login else os.environ.get("EZYTECH_TOKEN") or store.load()
        client = Client(token, url=os.environ.get("EZYTECH_API_URL") or DEFAULT_URL)
        args.handler(App(args, client, store))
        return 0
    except ApiError as error:
        code, message, request_id = error.code, error.message, error.request_id
        if code == "tool_credential_invalid":
            message = "Your access has ended. Run: ezytech login"
        elif code == "insufficient_scope":
            message = "This computer's access does not include that. Run: ezytech login"
    except (NetworkError, StoreError, ValueError) as error:
        code, message, request_id = "error", str(error), None
    except KeyboardInterrupt:
        print("Stopped waiting.", file=sys.stderr)
        return 130
    except BrokenPipeError:
        sys.stderr.close()
        return 0
    if as_json:
        print(json.dumps({"error": {"code": code, "message": message, "requestId": request_id}}), file=sys.stderr)
    else:
        print(f"Error: {clean(message)}" + (f" (request {clean(request_id)})" if request_id else ""), file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
