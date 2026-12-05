#!/bin/sh
set -eu
config=/etc/nvda/alertmanager-offline.yml
if [ -n "${SLACK_WEBHOOK_URL:-}" ]; then
    umask 077
    printf '%s' "$SLACK_WEBHOOK_URL" > /tmp/slack-webhook
    unset SLACK_WEBHOOK_URL
    config=/etc/nvda/alertmanager.yml
fi
exec /bin/alertmanager --config.file="$config" --storage.path=/alertmanager
