# ezytech

Command line tool for [Ezytech](https://ezytech.dev). Deploy container images, follow them, and manage GitHub builds, variables, domains and databases.

Ezytech is open by invitation, so you need an account first.

## Install

Python 3.10 or later. There are no other dependencies.

```bash
pipx install git+https://github.com/EzyTeamG/ezytechCLI.git
```

## Connect

```bash
ezytech login
```

The command prints a code. Enter it in your console, choose the access and how long it lasts, and confirm with a new code from your authenticator app. There are three levels: read; deploy, which also deploys, builds, rolls back and stops; and manage, which also changes variables, databases, GitHub links and domains. `ezytech login` asks for manage, and you can lower it in the console. Use `--read-only` or `--deploy-only` to ask for less, for example in CI.

Access covers one workspace and never exceeds your role there. `ezytech logout` ends it, and you can remove it from the console at any time.

## Use

A service is written as `PROJECT/SERVICE`.

```bash
ezytech projects create shop
ezytech services create shop/web --port 8080 --health-path /healthz
ezytech deploy shop/web --image PATH/web@sha256:… --wait
ezytech build shop/web                    # or build the connected GitHub repository
ezytech status shop/web
ezytech logs shop/web                     # a failed deployment shows its last output in status
ezytech rollback shop/web --wait
ezytech stop shop/web
```

To push images, sign Docker (or Podman) in on this computer:

```bash
ezytech registry login
```

You confirm in the console, and Docker receives its own credential. Nobody sees or copies a password. Each computer has
its own, listed by `ezytech registry` and ended by `ezytech registry revoke ID` or `ezytech logout`. Without a system
keychain, Docker keeps the password in a file of your user account. For CI, use `ezytech registry create` instead.

```bash
ezytech github                            # linked accounts and connected repositories
ezytech github repositories
ezytech github connect shop/web OWNER/REPOSITORY --branch main --folder apps/web
ezytech builds shop/web --log
```

Linking a GitHub account happens once, in the console. `--dockerfile PATH` names a Dockerfile outside the build folder; the path starts at the repository root.

```bash
ezytech env set shop/web API_KEY          # asks for the value without showing it
ezytech env set shop/web CERT < cert.pem  # or reads it from a file
ezytech env generate shop/web ADMIN_TOKEN # a random value, shown once in the console
ezytech env unset shop/web OLD_NAME
ezytech env list shop/web                 # names only; saved values cannot be read

ezytech domains add shop/web                  # an Ezytech address; new services already have one
ezytech domains add shop/web app.example.com  # your own domain
ezytech domains verify app.example.com

ezytech db create shop main
ezytech db status shop main                   # and which services to deploy again
ezytech db backups shop
ezytech db restore shop BACKUP_ID main-restored

ezytech usage --days 7                    # CPU, memory and data transfer per day
ezytech budget                            # this month's budget and the workspace limits
ezytech billing                           # invoices
ezytech balance                           # prepaid balance
ezytech topup 10 --wait                   # add $10: you confirm and pay in the browser
ezytech activity                          # who did what, for owners and admins
ezytech activity --source mcp --days 7    # what AI tools did this week
ezytech activity --failed                 # deployments and builds that failed, and why
```

`ezytech activity` does not hold builds started by a push to GitHub; `ezytech builds` does.

In `ezytech usage`, `unknown` means the day was not measured, which is not the same as zero. Ezytech does not charge yet.

When the monthly budget is used up, Ezytech stops your apps and deletes nothing. An owner or admin raises the budget in the console; the CLI can only read it.

Your app receives a database's connection by itself on its next deployment, in the variable that `ezytech db types PROJECT` shows, such as `DATABASE_URL`. You never need to copy it. `ezytech db create PROJECT NAME --type TYPE` chooses the type; the default is PostgreSQL.

## Confirm in the console

Deleting, restoring, unlinking, creating push credentials and generating a secret end in your console. The command prints a link that names exactly what will change, works once and lasts 15 minutes. Add `--wait` to wait for your decision.

Passwords, two-factor settings, members, ownership, payment, the budget and account deletion stay in the console.

## Scripts

- `--json` prints JSON. Errors go to standard error and the exit code is 1.
- `EZYTECH_TOKEN` supplies the credential instead of the saved file. Keep it in your CI system's secret store.
- A request that is interrupted is retried with the same key, so it does not deploy twice.

The credential is saved in `~/.config/ezytech/credentials.json`, readable only by you. Treat the file like a password.

## Develop

```bash
python -m pip install -e .
python -m unittest discover -s tests
```

Licensed under [Apache-2.0](LICENSE).
