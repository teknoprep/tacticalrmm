#!/bin/sh
set -eu
CHROME="/ms-playwright/chromium-1148/chrome-linux/chrome"
CDP_PORT="${PI_BROWSER_CDP_PORT:-9224}"
PROFILE_DIR="${PI_BROWSER_PROFILE:-/tmp/pi-browser-profile}"
mkdir -p "$PROFILE_DIR"
"$CHROME" --headless=new --no-sandbox --disable-gpu --disable-dev-shm-usage \
  --user-agent="Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36" \
  --disable-blink-features=AutomationControlled \
  --disable-popup-blocking \
  --remote-debugging-port="$CDP_PORT" --remote-debugging-address=127.0.0.1 \
  --user-data-dir="$PROFILE_DIR" --no-first-run --no-default-browser-check \
  --disable-features=msEdgeFirstRunExperience --window-size=1280,900 about:blank \
  >/tmp/pi-browser-chrome.log 2>&1 &
CHROME_PID=$!
trap 'kill $CHROME_PID 2>/dev/null || true' INT TERM EXIT
exec node /opt/browser/proxy.mjs
