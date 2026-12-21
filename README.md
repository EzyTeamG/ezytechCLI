# ezytech

Command line tool for [Ezytech](https://ezytech.dev). Deploy container images, follow them, and manage variables, domains and PostgreSQL databases.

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

The command prints a code. Enter it in your console, choose the access and how long it lasts, and confirm with a new code from your authenticator app. Use `--read-only` on computers that should not change anything.

Access covers one workspace and never exceeds your role there. `ezytech logout` ends it, and you can remove it from the console at any time.

## Use

A service is written as `PROJECT/SERVICE`.

```bash
ezytech projects create shop
ezytech services create shop/web --port 8080 --health-path /healthz
ezytech deploy shop/web --image PATH/web@sha256:… --wait
ezytech build shop/web                    # or build the GitHub repository connected in the console
ezytech status shop/web
ezytech logs shop/web
ezytech rollback shop/web --wait
ezytech stop shop/web
```

Pushing images needs a push credential from the console, under Image registry.

```bash
ezytech env set shop/web API_KEY          # asks for the value without showing it
ezytech env set shop/web CERT < cert.pem  # or reads it from a file
ezytech env list shop/web                 # names only; saved values cannot be read

ezytech domains add shop/web                  # an Ezytech address; new services already have one
ezytech domains add shop/web app.example.com  # your own domain
ezytech domains verify app.example.com

ezytech db create shop main
ezytech db backups shop
ezytech db restore shop BACKUP_ID main-restored

ezytech usage --days 7                    # CPU, memory and data transfer per day
ezytech budget                            # this month's budget and the workspace limits
```

In `ezytech usage`, `unknown` means the day was not measured, which is not the same as zero. Ezytech does not charge yet.

When the monthly budget is used up, Ezytech stops your apps and deletes nothing. An owner or admin raises the budget in the console; the CLI can only read it.

Deleting a database, managing members and creating push credentials are done in the console.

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
