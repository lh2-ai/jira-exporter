#!/usr/bin/env bash
# Install the Jira exporter on an EC2 instance (Amazon Linux 2023 or Ubuntu) and start the UI.
#
#   scp -r jira-exporter ec2-user@<ip>:~           # from your machine
#   ssh ec2-user@<ip> 'sudo bash ~/jira-exporter/ec2/setup.sh'
#
# The UI listens on 127.0.0.1:8805 on the instance only - reach it through an SSH tunnel:
#   ssh -L 8805:127.0.0.1:8805 ec2-user@<ip>   then open http://localhost:8805
# Exports live in /opt/jira-exporter/data and survive container restarts and re-runs.
set -euo pipefail
SRC="$(cd "$(dirname "$0")/.." && pwd)"
DATA=/opt/jira-exporter/data
PORT="${PORT:-8805}"

if ! command -v docker >/dev/null 2>&1; then
  if command -v dnf >/dev/null 2>&1; then
    dnf install -y docker
  elif command -v apt-get >/dev/null 2>&1; then
    apt-get update -y && apt-get install -y docker.io
  else
    echo "unsupported OS: install Docker yourself, then re-run" >&2; exit 1
  fi
fi
systemctl enable --now docker

mkdir -p "$DATA" && chown 1000:1000 "$DATA"
docker build -t jira-exporter "$SRC"
docker rm -f jira-exporter >/dev/null 2>&1 || true
docker run -d --name jira-exporter --restart unless-stopped \
  -p "127.0.0.1:${PORT}:8805" -v "$DATA:/data" \
  ${UI_PASSWORD:+-e UI_PASSWORD="$UI_PASSWORD"} \
  jira-exporter
sleep 2
curl -fsS -o /dev/null "http://127.0.0.1:${PORT}/" && echo "UI up on 127.0.0.1:${PORT} (tunnel: ssh -L ${PORT}:127.0.0.1:${PORT} <user>@<ip>)"
echo "exports: $DATA/jira-export/"
