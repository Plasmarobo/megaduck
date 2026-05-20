#!/usr/bin/env bash
# Install megaduck as a system service that comes up on boot.
#
# What this does:
#   * Templates systemd/megaduck.service with the absolute path of this repo.
#   * Installs it to /etc/systemd/system/megaduck.service.
#   * Ensures /mnt/bulk/downloads exists (creating it if not).
#   * Reloads systemd, enables and starts the unit.
#
# What this does NOT do:
#   * Touch your host's networking, DNS, or routing. The container runs on
#     Docker's default bridge with its own netns; its WireGuard interface,
#     iptables rules, and resolv.conf are confined to that namespace. The
#     only host-visible side effect is the published TCP port 8765.
#   * Configure or interfere with any VPN on the host. Container-side PIA
#     wraps egress before it reaches the host's default route, so if the
#     host itself runs a VPN you simply get nested encapsulation.

set -euo pipefail

if [[ $EUID -ne 0 ]]; then
  echo "Please run as root (sudo $0)" >&2
  exit 1
fi

REPO_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
UNIT_SRC="${REPO_DIR}/systemd/megaduck.service"
UNIT_DST="/etc/systemd/system/megaduck.service"
DOWNLOAD_DIR="${MEGADUCK_DOWNLOAD_DIR:-/mnt/bulk/downloads/megaduck}"

command -v podman >/dev/null 2>&1 || { echo "podman not found in PATH"; exit 1; }
command -v podman-compose >/dev/null 2>&1 || {
  echo "podman-compose not installed; apt install podman-compose"; exit 1;
}

if [[ ! -d "${DOWNLOAD_DIR}" ]]; then
  echo "Creating ${DOWNLOAD_DIR}"
  mkdir -p "${DOWNLOAD_DIR}"
fi
# Inherit group ownership of the parent (e.g. bulk-storage group) so the
# invoking user can still browse/manage downloads outside the container.
# Tolerate failures on NFS / root_squash mounts where chown is forbidden.
parent_owner="$(stat -c '%U:%G' "$(dirname "${DOWNLOAD_DIR}")")"
chown "${parent_owner}" "${DOWNLOAD_DIR}" 2>/dev/null || \
  echo "  (skipping chown: filesystem rejects it, e.g. NFS root_squash)"
chmod 02775 "${DOWNLOAD_DIR}" 2>/dev/null || chmod 0777 "${DOWNLOAD_DIR}" || true

if [[ ! -f "${REPO_DIR}/.env" ]]; then
  echo "WARNING: ${REPO_DIR}/.env not found — service will run without VPN."
  echo "         Copy .env.example to .env and set PIA_USER/PIA_PASS before reboot."
fi

echo "Installing unit → ${UNIT_DST}"
sed "s|__PROJECT_DIR__|${REPO_DIR}|g" "${UNIT_SRC}" > "${UNIT_DST}"
chmod 644 "${UNIT_DST}"

systemctl daemon-reload
systemctl enable megaduck.service
echo "Starting megaduck…"
systemctl restart megaduck.service
sleep 2
systemctl --no-pager --full status megaduck.service || true

echo
echo "Done. The service will start automatically on boot."
echo "  Logs:    journalctl -u megaduck -f"
echo "  Compose: cd ${REPO_DIR} && podman-compose logs -f"
echo "  Web UI:  http://$(hostname -I | awk '{print $1}'):8080"
