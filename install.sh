#!/usr/bin/env bash
# Idempotent installer for the cluster-status dashboard.
#
# Head-node mode (recommended — fully automated, no per-node install):
#   sudo ./install.sh --head
# Deploys the SSH-scraping aggregator, which auto-discovers nodes and serves
# the dashboard + API from a single port. Workers need nothing but SSH access
# and python3.
#
# Per-node collector mode (legacy / fine-grained):
#   sudo NODE_NAME=node-2 HEALTH_PORT=8100 LISTEN_HOST=$(hostname -I | awk '{print $1}') ./install.sh
#
# Env (head mode):
#   CLUSTER_NAME display name on the dashboard (default: hostname -s)
#   HEAD_PORT    aggregator/dashboard port     (default 8080)
#   SSH_USER     user for ssh to workers       (default: current user)
#   API_PORT     inference API port to probe   (default 8000)
#   NODES        explicit node list, else auto-discovery (Slurm → tailscale
#                → /24 sweep) or a nodes.txt file next to install.sh
# Env (per-node mode):
#   NODE_NAME    hostname used in nginx snippet (default: hostname -s)
#   HEALTH_PORT  inference server port to probe (default 8000)
#   LISTEN_HOST  collector bind address        (default 127.0.0.1)
#   LISTEN_PORT  collector port                (default 8081)
#   ENV_FILE     file with VLLM_API_KEY etc.   (default /etc/cluster-status/collector.env)
set -euo pipefail

NODE_NAME="${NODE_NAME:-$(hostname -s)}"
HEALTH_PORT="${HEALTH_PORT:-8000}"
ENV_FILE="${ENV_FILE:-/etc/cluster-status/collector.env}"
LISTEN_HOST="${LISTEN_HOST:-127.0.0.1}"
LISTEN_PORT="${LISTEN_PORT:-8081}"
HERE="$(cd "$(dirname "$0")" && pwd)"

[ "$(id -u)" -eq 0 ] || { echo "run with sudo"; exit 1; }

# ---- head-node mode: SSH-scraping aggregator, zero worker install ----------
if [ "${1:-}" = "--head" ]; then
    AGG_PORT="${HEAD_PORT:-8080}"
    CLUSTER_NAME="${CLUSTER_NAME:-$(hostname -s)}"
    SSH_USER="${SSH_USER:-$(logname 2>/dev/null || echo "$SUDO_USER")}"
    API_PORT="${API_PORT:-8000}"

    mkdir -p /opt/cluster-status/web
    install -m 755 "$HERE/aggregate.py" /opt/cluster-status/aggregate.py
    install -m 755 "$HERE/collector.py" /opt/cluster-status/collector.py
    install -m 755 "$HERE/history.py" /opt/cluster-status/history.py
    [ -f "$HERE/web/index.html" ] && install -m 644 "$HERE/web/index.html" /opt/cluster-status/web/index.html
    # Optional explicit node list: one host per line, user@host allowed.
    [ -f "$HERE/nodes.txt" ] && install -m 644 "$HERE/nodes.txt" /opt/cluster-status/nodes.txt
    # The metric history database lives next to the code; the service user
    # (not root) must be able to create and write it.
    chown "${SSH_USER}" /opt/cluster-status

    cat > /etc/systemd/system/cluster-status-aggregator.service <<EOF
[Unit]
Description=Cluster status aggregator (head-node SSH scraper)
After=network-online.target
Wants=network-online.target

[Service]
User=${SSH_USER}
ExecStart=/usr/bin/python3 /opt/cluster-status/aggregate.py
Environment=LISTEN_PORT=${AGG_PORT}
Environment=LISTEN_HOST=${LISTEN_HOST:-127.0.0.1}
Environment=SSH_USER=${SSH_USER}
Environment=API_PORT=${API_PORT}
Environment=NODES=${NODES:-}
Environment=CLUSTER_NAME=${CLUSTER_NAME}
Environment=HISTORY_DB=/opt/cluster-status/history.db
EnvironmentFile=-${ENV_FILE}
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF
    systemctl daemon-reload
    systemctl enable --now cluster-status-aggregator.service
    systemctl restart cluster-status-aggregator.service

    echo "aggregator running on 0.0.0.0:${AGG_PORT}"
    echo "dashboard: http://$(hostname -s):${AGG_PORT}/"
    echo "nodes are auto-discovered (Slurm -> tailscale -> /24 sweep),"
    echo "or set NODES / provide /opt/cluster-status/nodes.txt to pin the list."
    echo "To publish externally (e.g. tailscale funnel), route / and /api to"
    echo "http://127.0.0.1:${AGG_PORT} — nginx is not required."
    exit 0
fi

# 1. Copy assets if run from a staging copy elsewhere.
# The web assets are only needed on the funnel (dashboard) node; installer
# still succeeds on worker nodes when web/index.html is absent.
if [ "$HERE" != /opt/cluster-status ]; then
    mkdir -p /opt/cluster-status/web
    install -m 755 "$HERE/collector.py" /opt/cluster-status/collector.py
    if [ -f "$HERE/web/index.html" ]; then
        install -m 644 "$HERE/web/index.html" /opt/cluster-status/web/index.html
    fi
fi

# 2. Restrict the env file if present: it can hold API keys.
if [ -f "$ENV_FILE" ]; then
    chmod 600 "$ENV_FILE"
fi

# 3. systemd service
cat > /etc/systemd/system/cluster-status-collector.service <<EOF
[Unit]
Description=Cluster status metrics collector (${NODE_NAME})
After=network-online.target
Wants=network-online.target

[Service]
ExecStart=/usr/bin/python3 /opt/cluster-status/collector.py
Environment=LISTEN_HOST=${LISTEN_HOST}
Environment=LISTEN_PORT=${LISTEN_PORT}
Environment=HEALTH_PORT=${HEALTH_PORT}
EnvironmentFile=-${ENV_FILE}
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF

systemctl daemon-reload
systemctl enable --now cluster-status-collector.service
systemctl restart cluster-status-collector.service

echo "collector for ${NODE_NAME} running on ${LISTEN_HOST}:${LISTEN_PORT}"
echo
echo "nginx snippet to include in the funnel server block (on the funnel node):"
cat <<EOF
    # --- cluster-status dashboard ---
    location /status/ {
        alias /var/www/cluster-status/;
        index index.html;
    }
    location /api/${NODE_NAME} {
        proxy_pass http://${LISTEN_HOST}:${LISTEN_PORT}/;
        proxy_set_header Host \$host;
    }
EOF
