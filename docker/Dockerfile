FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

RUN apt-get update && apt-get install -y --no-install-recommends \
        curl ca-certificates iproute2 iptables wireguard-tools \
        jq git openresolv procps \
    && rm -rf /var/lib/apt/lists/* \
    # Podman mounts /proc/sys read-only; wg-quick's blanket
    # `sysctl src_valid_mark=1` therefore fails and tears down the tunnel.
    # We pre-set the value via the container sysctl flag, so neutralise the
    # offending wg-quick line.
    && sed -i 's@cmd sysctl -q net.ipv4.conf.all.src_valid_mark=1@true # patched: sysctl pre-applied via container sysctls@' /usr/bin/wg-quick

# pia-foss/manual-connections — provides run_setup.sh for WireGuard
RUN git clone --depth 1 https://github.com/pia-foss/manual-connections.git /opt/pia \
    && chmod +x /opt/pia/*.sh

WORKDIR /app
COPY pyproject.toml README.md /app/
COPY megaduck /app/megaduck
RUN pip install --no-cache-dir .

VOLUME ["/mnt/bulk/downloads/megaduck", "/var/lib/megaduck"]
EXPOSE 8765

# Entry point: bring up VPN (if PIA creds present), then launch app
COPY docker/entrypoint.sh /usr/local/bin/entrypoint.sh
RUN chmod +x /usr/local/bin/entrypoint.sh

ENTRYPOINT ["/usr/local/bin/entrypoint.sh"]
CMD ["megaduck"]
