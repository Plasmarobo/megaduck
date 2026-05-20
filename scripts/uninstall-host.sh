#!/usr/bin/env bash
# Uninstall the boot service. Leaves the repo, .env, downloads, and container
# state volume untouched.
set -euo pipefail

if [[ $EUID -ne 0 ]]; then
  echo "Please run as root (sudo $0)" >&2
  exit 1
fi

systemctl disable --now megaduck.service 2>/dev/null || true
rm -f /etc/systemd/system/megaduck.service
systemctl daemon-reload
echo "megaduck boot service removed. The container itself is still running"
echo "if you didn't 'podman-compose down' first."
