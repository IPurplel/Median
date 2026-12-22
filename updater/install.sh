#!/usr/bin/env bash
# Turns on the update button. Run once, as root, on the machine that holds
# Median's containers, from the folder Median was cloned to:
#
#   bash updater/install.sh
#   bash updater/install.sh --remove
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
UNIT=median-update
cd "$ROOT"

[ "$(id -u)" = 0 ] || { echo "Run this as root."; exit 1; }

if [ "${1:-}" = --remove ]; then
  systemctl disable --now "$UNIT.path" "$UNIT.timer" 2>/dev/null || true
  rm -rf "/etc/systemd/system/$UNIT".{service,path,timer} updater/request updater/status
  systemctl daemon-reload
  echo "The update button is off."
  exit 0
fi

git rev-parse --verify --quiet '@{upstream}' >/dev/null \
  || { echo "This folder isn't on a branch that follows a git repository."; exit 1; }

# The site writes to request/ under a user of its own, and only reads status/.
mkdir -p updater/request updater/status
chmod 777 updater/request
chmod 755 updater/status

cat > "/etc/systemd/system/$UNIT.service" <<UNIT_FILE
[Unit]
Description=Look for a new Median version, and install it when the site asks
After=docker.service network-online.target
Wants=network-online.target

[Service]
Type=oneshot
ExecStart=/usr/bin/env bash "$ROOT/updater/update.sh"
TimeoutStartSec=45min
UNIT_FILE

cat > "/etc/systemd/system/$UNIT.path" <<UNIT_FILE
[Unit]
Description=Watch for Median's update button

[Path]
PathExistsGlob=$ROOT/updater/request/*
MakeDirectory=no

[Install]
WantedBy=multi-user.target
UNIT_FILE

cat > "/etc/systemd/system/$UNIT.timer" <<UNIT_FILE
[Unit]
Description=Look for a new Median version every half hour

[Timer]
OnBootSec=3min
OnUnitInactiveSec=30min

[Install]
WantedBy=timers.target
UNIT_FILE

systemctl daemon-reload
systemctl enable --now "$UNIT.path" "$UNIT.timer"
systemctl start "$UNIT.service" || true
sed -n 's/^error=\(..*\)/\1/p' updater/status/status
echo "The update button is on. If the site was already running, restart it once: docker compose up -d"
