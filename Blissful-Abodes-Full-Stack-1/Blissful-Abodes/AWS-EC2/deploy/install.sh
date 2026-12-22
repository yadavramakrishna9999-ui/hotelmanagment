#!/bin/bash
set -euo pipefail
: "${1:?region}" "${2:?table}" "${3:?SNS topic ARN}" "${4:?domain}"
[[ "$1" =~ ^[a-z0-9-]+$ && "$2" =~ ^[A-Za-z0-9_.-]+$ && "$3" =~ ^arn:aws:sns:[a-z0-9-]+:[0-9]+:[a-zA-Z0-9_-]+$ && "$4" =~ ^[a-zA-Z0-9.-]+$ ]]
apt-get update
apt-get install -y python3-venv caddy
id bliss &>/dev/null || useradd --system --home-dir /var/lib/bliss --shell /usr/sbin/nologin bliss
install -d /opt/bliss/instance
install -d -m 700 -o bliss -g bliss /var/lib/bliss
cp -r app.py requirements.txt static templates /opt/bliss/
cp instance/demo_data.json /opt/bliss/instance/
install -m 644 deploy/bliss.service /etc/systemd/system/
cd /opt/bliss
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
printf 'MODE=aws\nAWS_REGION=%s\nTABLE_NAME=%s\nSNS_TOPIC_ARN=%s\nSTATE_DIR=/var/lib/bliss\n' "$1" "$2" "$3" >/etc/bliss.conf
runuser -u bliss -- bash -c 'set -a; source /etc/bliss.conf; .venv/bin/flask --app app seed'
printf '%s {\n reverse_proxy 127.0.0.1:5000\n}\n' "$4" >/etc/caddy/Caddyfile
systemctl daemon-reload
systemctl enable bliss caddy
systemctl restart bliss caddy
