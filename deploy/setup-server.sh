#!/usr/bin/env bash
# Run on the fresh Oracle Ubuntu server as a sudo user, from inside the copied kai-desk folder.
# Installs Kai Desk (PAPER ONLY) to /opt/kai-desk as a systemd service that restarts on crash/reboot.
set -euo pipefail
SRC="$(cd "$(dirname "$0")/.." && pwd)"
sudo apt-get update -y
sudo apt-get install -y python3 python3-venv python3-pip rsync
id kaidesk >/dev/null 2>&1 || sudo useradd --system --create-home --shell /usr/sbin/nologin kaidesk
sudo mkdir -p /opt/kai-desk
sudo rsync -a --exclude venv --exclude __pycache__ --exclude kai-desk.pid "$SRC"/ /opt/kai-desk/
sudo python3 -m venv /opt/kai-desk/venv
sudo /opt/kai-desk/venv/bin/pip install -q -r /opt/kai-desk/requirements.txt
sudo chown -R kaidesk:kaidesk /opt/kai-desk
sudo cp /opt/kai-desk/deploy/kai-desk.service /etc/systemd/system/kai-desk.service
sudo timedatectl set-timezone America/New_York || true
sudo systemctl daemon-reload
sudo systemctl enable --now kai-desk
sleep 5
systemctl --no-pager status kai-desk | head -15
