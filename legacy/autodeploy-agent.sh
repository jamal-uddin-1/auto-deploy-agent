#!/usr/bin/env bash
# Deploys the newest released image of the API on this VM.
#
# Checks GitHub Container Registry for the highest version tag (for example
# 1.2.0). If it is newer than the `image:` line in the compose file, it sets
# that line and APP_VERSION in the app's .env, pulls the image and restarts the
# container. If the new container does not become healthy, it puts the old
# version back in both files.
#
# It keeps KEEP_IMAGES (default 5) versions of the image on this machine: the
# running one and the ones just before it, for rollback. Older ones are removed.
#
# Run by autodeploy-agent.timer. Settings come from
# /etc/autodeploy-agent.env (see autodeploy-agent.env.example).
# Set DRY_RUN=1 to only print what it would do.
set -euo pipefail

: "${COMPOSE_DIR:?Set COMPOSE_DIR to the folder that holds the compose file}"
: "${GHCR_USER:?Set GHCR_USER to the GitHub user that owns GHCR_TOKEN}"
: "${GHCR_TOKEN:?Set GHCR_TOKEN to a GitHub token with read:packages}"
: "${IMAGE:?Set IMAGE to the image to watch, for example ghcr.io/your-org/your-app}"
SERVICE="${SERVICE:-api}"
HEALTH_TIMEOUT="${HEALTH_TIMEOUT:-180}"
STATE_DIR="${STATE_DIR:-/var/lib/autodeploy-agent}"
DRY_RUN="${DRY_RUN:-0}"
KEEP_IMAGES="${KEEP_IMAGES:-5}"
[[ "$KEEP_IMAGES" =~ ^[1-9][0-9]*$ ]] || { echo "KEEP_IMAGES must be 1 or more, not '$KEEP_IMAGES'"; exit 1; }

REPOSITORY="${IMAGE#ghcr.io/}"
FAILED_FILE="$STATE_DIR/failed-versions"

log() { echo "$*"; }

# The compose file can have any of the names docker compose accepts
COMPOSE_FILE="${COMPOSE_FILE:-}"
if [[ -z "$COMPOSE_FILE" ]]; then
  for name in docker-compose.yml docker-compose.yaml compose.yml compose.yaml; do
    if [[ -f "$COMPOSE_DIR/$name" ]]; then
      COMPOSE_FILE="$COMPOSE_DIR/$name"
      break
    fi
  done
fi
[[ -n "$COMPOSE_FILE" && -f "$COMPOSE_FILE" ]] || { log "No compose file found in $COMPOSE_DIR"; exit 1; }

# The app's env file (env_file: in the compose file). APP_VERSION in it must
# match the image tag: the app saves it with each archived request.
ENV_FILE="${ENV_FILE:-$COMPOSE_DIR/.env}"
[[ -f "$ENV_FILE" ]] || { log "No env file at $ENV_FILE. Set ENV_FILE to the app's .env."; exit 1; }

# One run at a time: a deploy can take minutes (110 s stop grace period)
mkdir -p "$STATE_DIR"
exec 9>"$STATE_DIR/lock"
if ! flock -n 9; then
  log "Another update is running. Skipping."
  exit 0
fi

compose() { docker compose --project-directory "$COMPOSE_DIR" -f "$COMPOSE_FILE" "$@"; }

current_version() {
  sed -nE "s#^[[:space:]]*image:[[:space:]]*\"?${IMAGE//./\\.}:([^\"[:space:]]+).*#\\1#p" "$COMPOSE_FILE" | head -n1
}

set_version() {
  sed -i -E "s#(image:[[:space:]]*\"?${IMAGE//./\\.}:)[^\"[:space:]]+#\\1$1#" "$COMPOSE_FILE"
}

env_version() {
  sed -nE 's/^[[:space:]]*APP_VERSION[[:space:]]*=[[:space:]]*"?([^"[:space:]]*).*/\1/p' "$ENV_FILE" | tail -n1
}

# Removes every APP_VERSION line and adds one with $1. sed -i and >> keep the
# file's owner and mode.
set_env_version() {
  sed -i -E '/^[[:space:]]*APP_VERSION[[:space:]]*=/d' "$ENV_FILE"
  # Do not glue the new line onto a last line that has no newline
  if [[ -s "$ENV_FILE" && -n "$(tail -c1 "$ENV_FILE")" ]]; then echo >>"$ENV_FILE"; fi
  echo "APP_VERSION=$1" >>"$ENV_FILE"
}

# Highest plain x.y.z tag in the registry. "latest" and pre-releases are ignored.
latest_version() {
  local response token tags
  response=$(curl -fsS --max-time 30 -u "$GHCR_USER:$GHCR_TOKEN" \
    "https://ghcr.io/token?scope=repository:$REPOSITORY:pull") ||
    { log "Registry refused the login. GHCR_TOKEN needs the read:packages scope and access to $IMAGE."; return 1; }
  token=$(sed -nE 's/.*"token":"([^"]+)".*/\1/p' <<<"$response")
  [[ -n "$token" ]] || { log "Registry sent no token."; return 1; }
  tags=$(curl -fsS --max-time 30 -H "Authorization: Bearer $token" \
    "https://ghcr.io/v2/$REPOSITORY/tags/list?n=1000") ||
    { log "Could not list the tags of $IMAGE."; return 1; }
  grep -oE '"[0-9]+\.[0-9]+\.[0-9]+"' <<<"$tags" | tr -d '"' | sort -V | tail -n1
}

is_newer() { # is $1 newer than $2?
  [[ "$1" != "$2" && "$(printf '%s\n%s\n' "$1" "$2" | sort -V | tail -n1)" == "$1" ]]
}

wait_healthy() {
  local id status=missing waited=0
  while ((waited < HEALTH_TIMEOUT)); do
    id=$(compose ps -q "$SERVICE")
    status=$([[ -n "$id" ]] && docker inspect -f '{{if .State.Health}}{{.State.Health.Status}}{{else}}{{.State.Status}}{{end}}' "$id" || echo missing)
    [[ "$status" == healthy ]] && return 0
    sleep 5
    waited=$((waited + 5))
  done
  log "Container status after ${HEALTH_TIMEOUT}s: $status"
  return 1
}

# Keeps $1 (the running version) and the KEEP_IMAGES - 1 versions before it,
# and removes older local x.y.z versions of $IMAGE. Of the newer versions, it
# removes the ones in FAILED_FILE: they are never deployed again. A version that a container still
# uses is not removed.
prune_old_images() {
  local running=$1 tags old version
  [[ "$running" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || return 0
  tags=$(docker image ls --format '{{.Tag}}' "$IMAGE" | grep -E '^[0-9]+\.[0-9]+\.[0-9]+$' | sort -V || true)
  old=$(
    # Older than the running version, except the newest KEEP_IMAGES - 1 of them
    for version in $tags; do is_newer "$running" "$version" && echo "$version"; done |
      head -n -"$((KEEP_IMAGES - 1))"
    # Newer versions that failed their health check
    for version in $tags; do
      if is_newer "$version" "$running" && grep -qxF "$version" "$FAILED_FILE" 2>/dev/null; then
        echo "$version"
      fi
    done
  )
  [[ -n "$old" ]] || return 0
  if [[ "$DRY_RUN" == 1 ]]; then
    log "DRY_RUN=1: would remove old images:" $old
    return 0
  fi
  for version in $old; do
    if docker image rm "$IMAGE:$version" >/dev/null 2>&1; then
      log "Removed old image $version."
    else
      log "Could not remove old image $version. A container may still use it."
    fi
  done
}

current=$(current_version)
[[ -n "$current" ]] || { log "No 'image: $IMAGE:<version>' line in $COMPOSE_FILE"; exit 1; }
latest=$(latest_version)
[[ -n "$latest" ]] || { log "No version tags found for $IMAGE"; exit 1; }

# "latest" or another non-version tag in the file: always move to a real version
if [[ "$current" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] && ! is_newer "$latest" "$current"; then
  env_current=$(env_version)
  if [[ "$env_current" == "$current" ]]; then
    log "Up to date ($current)."
    prune_old_images "$current"
    exit 0
  fi
  # The image is current but .env is not, for example after a manual update.
  # Fixing it recreates the container, so the same image restarts.
  log "Image is up to date ($current), but APP_VERSION in $ENV_FILE is '${env_current}'. Setting it to $current."
  if [[ "$DRY_RUN" == 1 ]]; then
    log "DRY_RUN=1: not changing anything."
    exit 0
  fi
  set_env_version "$current"
  compose up -d "$SERVICE"
  if wait_healthy; then
    log "APP_VERSION set to $current."
    prune_old_images "$current"
    exit 0
  fi
  log "Container is not healthy after setting APP_VERSION. Check the server."
  exit 1
fi
if grep -qxF "$latest" "$FAILED_FILE" 2>/dev/null; then
  log "$latest failed its health check before. Skipping it. Delete it from $FAILED_FILE to retry."
  exit 0
fi

# Without a healthcheck the container never reports "healthy", and every
# update would roll back
if ! compose config | grep -qE '^[[:space:]]+healthcheck:'; then
  log "$COMPOSE_FILE has no healthcheck for '$SERVICE'. Add the one from the repo's docker-compose.yml."
  exit 1
fi

log "Updating $current -> $latest ($COMPOSE_FILE)"
if [[ "$DRY_RUN" == 1 ]]; then
  log "DRY_RUN=1: not changing anything."
  exit 0
fi

docker login ghcr.io -u "$GHCR_USER" --password-stdin <<<"$GHCR_TOKEN" >/dev/null

backup="$STATE_DIR/$(basename "$COMPOSE_FILE").$current"
cp "$COMPOSE_FILE" "$backup"
# The env file holds secrets: keep its copy readable by root only
env_backup="$STATE_DIR/env.$current"
(umask 077 && cp "$ENV_FILE" "$env_backup")
set_version "$latest"
set_env_version "$latest"

if compose pull "$SERVICE" && compose up -d "$SERVICE" && wait_healthy; then
  docker image prune -f >/dev/null
  log "Deployed $latest."
  prune_old_images "$latest"
  exit 0
fi

log "$latest did not become healthy. Rolling back to $current."
compose logs --tail 50 "$SERVICE" || true
echo "$latest" >>"$FAILED_FILE"
cp "$backup" "$COMPOSE_FILE"
# cat > keeps the env file's owner and mode
cat "$env_backup" >"$ENV_FILE"
compose up -d "$SERVICE"
if wait_healthy; then
  log "Rolled back to $current."
else
  log "Rollback to $current is not healthy either. Check the server."
fi
exit 1
