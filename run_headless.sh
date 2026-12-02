#!/usr/bin/env bash
# Export Jira, then push the export to S3. No UI. Re-run to resume.
#
# Required: JIRA_SITE, JIRA_EMAIL, JIRA_API_TOKEN
# Optional: S3_BUCKET (skip the push if unset), S3_PREFIX (default jira-exports), AWS_REGION,
#           EXPORT_ARGS (extra jira_export.py flags: --refresh, --workers N, --max-rps N; there are
#           no filter flags, every run exports everything),
#           DATALABS_OUTPUTS_DIR (default ./outputs; /data in Docker)
# AWS credentials: the instance role on EC2, or the usual AWS_* variables.
set -euo pipefail
cd "$(dirname "$0")"
: "${JIRA_SITE:?set JIRA_SITE}" "${JIRA_EMAIL:?set JIRA_EMAIL}" "${JIRA_API_TOKEN:?set JIRA_API_TOKEN}"
PY="${PYTHON:-python3}"

case "$JIRA_SITE" in *://*) ;; *.*) JIRA_SITE="https://$JIRA_SITE" ;; *) JIRA_SITE="https://$JIRA_SITE.atlassian.net" ;; esac
HOST="$(echo "$JIRA_SITE" | sed -E 's#^[a-z]+://##; s#[:/].*$##')"
OUT="${DATALABS_OUTPUTS_DIR:-$PWD/outputs}/jira-export/$HOST"

# shellcheck disable=SC2086
"$PY" jira_export.py --site "$JIRA_SITE" --out "$OUT" ${EXPORT_ARGS:-}

if [ -n "${S3_BUCKET:-}" ]; then
  PREFIX="${S3_PREFIX-jira-exports}"
  "$PY" s3_sync.py "$OUT" "s3://$S3_BUCKET/${PREFIX:+$PREFIX/}$HOST"
else
  echo "S3_BUCKET not set - export left at $OUT"
fi
