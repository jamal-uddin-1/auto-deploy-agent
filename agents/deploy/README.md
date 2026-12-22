# autodeploy-agent

Watches container registries and deploys new versions to Docker Compose
services on this machine. It checks every 5 minutes. When a new `x.y.z` tag
appears, it:

1. checks the rules: patch and minor updates go ahead, major updates wait for
   approval, and nothing happens inside a deny window (for example exams);
2. sets the version in the compose file (`image:` of one service) and
   `APP_VERSION` in the app's `.env`;
3. pulls the image, restarts the service and waits for it to be **healthy**;
4. if it isn't healthy in time, puts both files back, restarts the old
   version, marks the new one as failed and emails you the last log lines.

It keeps the running version and the 4 before it on disk, so you can roll
back, and removes older images. This is phase 1: no AI yet (see
[docs/PLAN.md](../../docs/PLAN.md)).

## You need

- Linux with Docker and the compose plugin, the app already running with
  `docker compose`, and a `healthcheck:` on the service.
- Python 3.12 or newer, and [uv](https://docs.astral.sh/uv/).
- A GitHub token for GHCR: **GitHub → Settings → Developer settings →
  Personal access tokens → Tokens (classic)**, with only `read:packages`.
- An SMTP account for the alert emails.

## Install

If the old bash script is installed, stop its timer **first**: the install
below replaces `/usr/local/bin/autodeploy-agent`, which was the script.
Then follow [Moving from the bash script](#moving-from-the-bash-script-legacy)
as well.

```bash
sudo systemctl disable --now autodeploy-agent.timer
```

On the server, in a copy of this repository:

```bash
uv build --all-packages -o dist
UV="$(command -v uv)"
sudo "$UV" venv /opt/autodeploy-agent --python ">=3.12"
sudo "$UV" pip install --python /opt/autodeploy-agent/bin/python dist/*.whl
sudo ln -sf /opt/autodeploy-agent/bin/autodeploy-agent /usr/local/bin/autodeploy-agent

sudo install -d -m 755 /etc/autodeploy-agent
sudo install -m 644 agents/deploy/deploy/config.example.yaml /etc/autodeploy-agent/config.yaml
sudo install -m 600 agents/deploy/deploy/secrets.env.example /etc/autodeploy-agent/secrets.env
sudo nano /etc/autodeploy-agent/config.yaml    # image, compose_dir, service, email, windows
sudo nano /etc/autodeploy-agent/secrets.env    # GHCR and SMTP logins
```

Check it before turning it on:

```bash
sudo autodeploy-agent validate          # config is valid
sudo autodeploy-agent notify-test       # an email arrives
sudo autodeploy-agent check --dry-run   # prints what it would do, changes nothing
sudo autodeploy-agent status
```

Expect `Up to date (<version>)` or `DRY RUN: would update <old> -> <new>`.

Then install the service. First edit `ReadWritePaths=` in the unit file:
list every `compose_dir` from your config. The agent can't write anywhere
else.

```bash
sudo cp agents/deploy/deploy/autodeploy-agent.service /etc/systemd/system/
sudo nano /etc/systemd/system/autodeploy-agent.service   # ReadWritePaths=
sudo systemctl daemon-reload
sudo systemctl enable --now autodeploy-agent
journalctl -u autodeploy-agent -f
```

### Moving from the bash script (legacy/)

The agent reads the same state folder (`/var/lib/autodeploy-agent`) and
imports the script's list of failed versions on its first start.

```bash
sudo grep -E '^(GHCR_USER|GHCR_TOKEN)=' /etc/autodeploy-agent.env   # copy these into secrets.env
```

Put the old settings into `config.yaml`:

| Old (`/etc/autodeploy-agent.env`) | New (`config.yaml`) |
| --- | --- |
| `COMPOSE_DIR` | `deploy.compose_dir` |
| `IMAGE` | `source.image` |
| `SERVICE` | `deploy.service` |
| `ENV_FILE` | `deploy.env_file` |
| `HEALTH_TIMEOUT=180` | `policy.health_timeout: 180s` |
| `KEEP_IMAGES` | `policy.keep_images` |

The script deployed **every** new version, majors included. To keep that,
set `allow_bumps: [patch, minor, major]`.

Run the checks above, then install the service. The old unit was also called
`autodeploy-agent.service`: copying the new unit file over it replaces it.
Once the agent works, remove the old timer and settings:

```bash
sudo rm /etc/systemd/system/autodeploy-agent.timer /etc/autodeploy-agent.env
sudo systemctl daemon-reload
```

## Everyday use

| Task | Command |
| --- | --- |
| See the log | `journalctl -u autodeploy-agent -n 100` |
| Versions, health, holds, failures | `sudo autodeploy-agent status` |
| Check now | `sudo autodeploy-agent check` |
| Deploy a held (major) version | `sudo autodeploy-agent approve <target> <version>` |
| Retry a version that failed | `sudo autodeploy-agent clear-failed <target> <version>` |
| Stop deploying to one app | `sudo autodeploy-agent pause <target>` |
| Start again | `sudo autodeploy-agent resume <target>` |
| Stop everything | `sudo systemctl stop autodeploy-agent` |

`check` and the service never run at the same time: whichever starts second
skips its run.

## Emails

| Event | When |
| --- | --- |
| rolled back | A new version wasn't healthy; the old one runs again |
| ROLLBACK FAILED | The old version isn't healthy either: check the server now |
| waiting for approval | A major update is available (sent once per version) |
| registry unreachable / reachable again | After 3 failed checks in a row, and on recovery |
| not healthy | Setting `APP_VERSION` restarted the app and it isn't healthy |
| deployed | Only with `notify.on_success: true` |

At most one email per app, event and version every 15 minutes (`rate_limit`).
A broken mail server never stops a deploy or a rollback; it is logged.

## Upgrading the agent

```bash
git pull && rm -rf dist && uv build --all-packages -o dist
sudo "$(command -v uv)" pip install --python /opt/autodeploy-agent/bin/python --reinstall dist/*.whl
sudo systemctl restart autodeploy-agent
```

A restart waits for a deploy in progress to finish or roll back.
