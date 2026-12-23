#!/usr/bin/env bash
# Updates this copy of Median from its git repository. Runs on the machine that
# holds the containers, started by systemd (see install.sh), never by the site.
#
# The site can only leave an empty file in request/, and read what is written
# to status/. It has no way to say what gets installed: that is always the
# branch this folder is on.
#
#   request/check          look for a newer version
#   request/update         install it
#   request/update-fresh   install it and rebuild everything, for a new yt-dlp
set -uo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
REQUEST="$ROOT/updater/request"
STATUS="$ROOT/updater/status"
WAIT_SECONDS="${MEDIAN_UPDATE_WAIT:-180}"

# One "name=value" per line; "change=" repeats. Replaced whole, so the site
# never reads half of it.
report() {   # report STATE [STEP] [ERROR]
  local count
  count=$(git rev-list --count "HEAD..@{upstream}" 2>/dev/null || echo 0)
  {
    echo "state=$1"
    echo "step=${2:-}"
    echo "error=${3:-}"
    echo "current=$(git rev-parse --short HEAD)"
    echo "latest=$(git rev-parse --short '@{upstream}' 2>/dev/null)"
    echo "behind=$count"
    echo "checked_at=$checked_at"
    git log --no-merges --format='change=%s' -n 20 "HEAD..@{upstream}" 2>/dev/null
  } > "$STATUS/.new"
  chmod 644 "$STATUS/.new"
  mv -f "$STATUS/.new" "$STATUS/status"
}

fetch() {
  timeout 120 git fetch --quiet || return 1
  checked_at=$(date +%s)
}

running_image() { docker inspect -f '{{.Image}}' "$(docker compose ps -aq median)"; }

# Up, healthy, and really the version that was built. nginx looks the app's
# address up once, when it starts, so it is restarted after the app moved.
start() {   # start COMMIT
  docker compose up -d --no-build --wait --wait-timeout "$WAIT_SECONDS" || return 1
  docker compose restart nginx || return 1
  local _
  for _ in 1 2 3 4 5 6 7 8 9 10; do
    if docker compose exec -T nginx wget -qO- http://127.0.0.1/api/health | grep -q "\"build\":\"$1\""; then
      return 0
    fi
    sleep "${MEDIAN_UPDATE_PAUSE:-2}"
  done
  return 1
}

back_up_database() {
  docker compose exec -T median python - <<'PY'
import glob, os, sqlite3, time
folder = os.environ['BACKUP_FOLDER']
target = os.path.join(folder, time.strftime('median-before-update-%Y%m%d-%H%M%S.db'))
source, copy = sqlite3.connect(os.environ['DATABASE_PATH']), sqlite3.connect(target)
source.backup(copy)
copy.close()
for old in sorted(glob.glob(os.path.join(folder, 'median-before-update-*.db')))[:-3]:
    os.remove(old)
PY
}

install_latest() {   # install_latest [BUILD OPTION...]
  local old new image name spare
  old=$(git rev-parse --short HEAD)

  report working "Getting the new version"
  fetch || { report failed "" "The new version couldn't be fetched. Check the server's connection."; return 1; }
  image=$(running_image) && name=$(docker inspect -f '{{.Config.Image}}' "$(docker compose ps -aq median)") \
    || { report failed "" "Median's container wasn't found."; return 1; }

  report working "Saving a copy of the database"
  back_up_database || { report failed "" "The database couldn't be copied, so nothing was changed."; return 1; }

  # Only forward, and never over a file somebody edited here.
  git merge --quiet --ff-only '@{upstream}' \
    || { report failed "" "Files in Median's folder were changed by hand, so nothing was updated."; return 1; }
  new=$(git rev-parse --short HEAD)

  # The running version keeps a name of its own to come back to.
  spare=$(docker image inspect -f '{{.Id}}' "$name:previous" 2>/dev/null)
  docker tag "$image" "$name:previous"

  report working "Building it. The site keeps working meanwhile"
  if GIT_COMMIT="$new" docker compose build "$@" median; then
    report working "Restarting"
    if start "$new"; then
      [ -n "$spare" ] && [ "$spare" != "$image" ] && docker image rm "$spare" >/dev/null 2>&1
      report done
      return 0
    fi
    git reset --quiet --keep "$old"
    docker tag "$name:previous" "$name"
    if start "$old"; then
      report failed "" "The new version didn't start, so the one before it was put back."
    else
      report failed "" "The new version didn't start, and neither did the one before it. See: docker compose logs median"
    fi
    return 1
  fi
  git reset --quiet --keep "$old"
  docker tag "$name:previous" "$name"
  report failed "" "The new version couldn't be built. The site is still on the one before it."
  return 1
}

# Everything sits in functions so bash has read this file whole before an
# update replaces it.
main() {
  cd "$ROOT" || exit 1
  mkdir -p "$REQUEST" "$STATUS"
  exec 9> "$STATUS/.lock"
  flock 9

  checked_at=$(sed -n 's/^checked_at=//p' "$STATUS/status" 2>/dev/null)
  local update='' fresh=''
  [ -e "$REQUEST/update" ] && update=1
  [ -e "$REQUEST/update-fresh" ] && update=1 fresh=1
  [ -n "$update" ] && report working "Starting"
  rm -rf "${REQUEST:?}"/*

  if [ -n "$update" ]; then
    install_latest ${fresh:+--no-cache}
    exit
  fi

  # A plain look keeps the result of the last update until it is out of date.
  if fetch; then
    report idle
  else
    report idle "" "Couldn't look for a newer version. Check the server's connection."
  fi
}

main "$@"; exit
