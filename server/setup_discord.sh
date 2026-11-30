#!/usr/bin/env bash
# Connects the daily heartbeat and stale-data alerts to a Discord channel (setup_discord.bat runs this).
# The webhook URL is stored only in the server's .env file (readable by the kalshi user only).
set -euo pipefail
APP_DIR="/home/kalshi/kalshi-logger"
ENV_FILE="${APP_DIR}/.env"

echo "Paste the Discord webhook URL (SERVER.md, 'Discord heartbeat'). It won't show on screen; that's normal."
read -r -s -p "Webhook URL: " url; echo
case "${url}" in
    https://discord.com/api/webhooks/*|https://discordapp.com/api/webhooks/*) ;;
    *) echo "That doesn't look like a Discord webhook URL (it should start with https://discord.com/api/webhooks/)."
       exit 1 ;;
esac
touch "${ENV_FILE}"
chmod 600 "${ENV_FILE}"
grep -v '^DISCORD_WEBHOOK_URL=' "${ENV_FILE}" > "${ENV_FILE}.new" || true
printf 'DISCORD_WEBHOOK_URL=%s\n' "${url}" >> "${ENV_FILE}.new"
chmod 600 "${ENV_FILE}.new"
mv "${ENV_FILE}.new" "${ENV_FILE}"
cd "${APP_DIR}"
echo "Sending a test message..."
.venv/bin/python -m kalshi_logger heartbeat test
echo "Sending today's heartbeat now as well..."
.venv/bin/python -m kalshi_logger heartbeat daily >/dev/null && echo "Sent. Check your Discord channel."
