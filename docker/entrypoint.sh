#!/usr/bin/env bash
set -euo pipefail

# Bring up an initial PIA WireGuard tunnel if creds are present. The Python
# app can later rotate regions itself by re-invoking /opt/pia/run_setup.sh.
if [[ -n "${MEGADUCK_PIA_USER:-}" && -n "${MEGADUCK_PIA_PASS:-}" ]]; then
  echo "[entrypoint] starting PIA WireGuard…"
  (
    cd /opt/pia
    PIA_USER="${MEGADUCK_PIA_USER}" \
    PIA_PASS="${MEGADUCK_PIA_PASS}" \
    PREFERRED_REGION="${MEGADUCK_PIA_INITIAL_REGION:-us_atlanta}" \
    VPN_PROTOCOL="wireguard" \
    DISABLE_IPV6="no" \
    PIA_DNS="${MEGADUCK_PIA_DNS:-true}" \
    PIA_PF="false" \
    AUTOCONNECT="false" \
    MAX_LATENCY="2" \
    ./run_setup.sh
  ) || echo "[entrypoint] PIA setup failed; continuing without VPN"
else
  echo "[entrypoint] No PIA creds set; running without VPN (dev mode)"
fi

exec "$@"
