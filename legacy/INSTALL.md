# Autodeploy agent setup

Checks the registry every 5 minutes. When a new release is published, it sets the
version in the compose file and `APP_VERSION` in the app's `.env`, pulls the image
and restarts the container. If the new version is not healthy within 3 minutes, it
puts the old version back in both files.

If the image is already the newest but `APP_VERSION` in `.env` is missing or
different, it sets `APP_VERSION` and restarts the container.

It keeps 5 versions of the image: the running one and the 4 before it, so you
can roll back. Older versions are removed. Set `KEEP_IMAGES` in
`/etc/autodeploy-agent.env` to keep a different number.

## You need

- The API already running with `docker compose` (for example in `/srv/app`).
- Its compose file must keep the `healthcheck:` block.
- A GitHub token: **GitHub → Settings → Developer settings → Personal access
  tokens → Tokens (classic)**, with only the `read:packages` scope.

## Install

Run these in the folder you unzipped:

```bash
sudo install -m 755 autodeploy-agent.sh /usr/local/bin/autodeploy-agent
sudo install -m 600 autodeploy-agent.env.example /etc/autodeploy-agent.env
sudo nano /etc/autodeploy-agent.env   # set COMPOSE_DIR, IMAGE, GHCR_USER, GHCR_TOKEN
sudo cp autodeploy-agent.service autodeploy-agent.timer /etc/systemd/system/
sudo systemctl daemon-reload
```

Check it first. This prints what it would do and changes nothing:

```bash
sudo bash -c 'set -a; . /etc/autodeploy-agent.env; DRY_RUN=1 /usr/local/bin/autodeploy-agent'
```

Expect `Up to date (<version>)` or `Updating <old> -> <new>`. Then turn it on:

```bash
sudo systemctl enable --now autodeploy-agent.timer
```

### Moving from an install under an older name

If the script is already installed under another name, set `OLD` to that name,
remove the old units, keep the settings and state, then install as above, but
skip the two lines that create and edit `/etc/autodeploy-agent.env`: they would
overwrite your settings. Add `IMAGE=` to the settings file if it is missing:
the script no longer has a default image.

```bash
OLD=<old-name>
sudo systemctl disable --now "$OLD.timer"
sudo mv "/etc/$OLD.env" /etc/autodeploy-agent.env
sudo mv "/var/lib/$OLD" /var/lib/autodeploy-agent
sudo rm "/etc/systemd/system/$OLD.service" "/etc/systemd/system/$OLD.timer" "/usr/local/bin/$OLD"
sudo systemctl daemon-reload
```

## Everyday use

| Task | Command |
| --- | --- |
| See the log | `journalctl -u autodeploy-agent -n 50` |
| See the next check | `systemctl list-timers autodeploy-agent.timer` |
| Update now | `sudo systemctl start autodeploy-agent` |
| Pause updates | `sudo systemctl stop autodeploy-agent.timer` |
| Resume updates | `sudo systemctl start autodeploy-agent.timer` |
| Retry a version that failed | Remove it from `/var/lib/autodeploy-agent/failed-versions` |

Each update restarts the API. Requests still running after 310 s are cut off,
so avoid releasing during exams.

# Storage disk (`/app/data`)

The app stores images and JSON in `/app/data` (the `DATA_DIR` env var). On the
VM this is a 1 GB disk, so it survives restarts and new releases and can't fill
the VM's own disk.

Create it once:

```bash
# A 1 GB file, formatted as a disk (-m 0: the app gets the whole size)
mkdir -p /srv/app/data
sudo fallocate -l 1G /srv/app/data.img
sudo chmod 600 /srv/app/data.img
sudo mkfs.ext4 -q -m 0 /srv/app/data.img

# Mount it at every boot, before Docker starts
echo '/srv/app/data.img /srv/app/data ext4 loop,defaults,x-systemd.before=docker.service 0 2' | sudo tee -a /etc/fstab
sudo systemctl daemon-reload
sudo mount /srv/app/data

# Only the app's user (uid 1000) can read and write it
sudo chown 1000:1000 /srv/app/data
sudo chmod 700 /srv/app/data
df -h /srv/app/data   # about 974M
```

Run these once only: running them again adds a second line to `/etc/fstab`.

Then, in the compose file, under `api:`:

```yaml
    environment:
      DATA_DIR: /app/data
    volumes:
      - ./data:/app/data
```

Apply it and check it:

```bash
cd /srv/app && docker compose up -d
docker compose exec api sh -c 'df -h /app/data && touch /app/data/t && rm /app/data/t && echo writable'
```

Check how full it is: `df -h /srv/app/data`. When full, the app's
writes fail with `ENOSPC`.

To grow it (the API is down for a few seconds):

```bash
cd /srv/app && docker compose stop api
sudo umount /srv/app/data
sudo truncate -s 5G /srv/app/data.img
sudo e2fsck -f /srv/app/data.img && sudo resize2fs /srv/app/data.img
sudo mount /srv/app/data && docker compose start api
```

Nothing backs this disk up yet.
