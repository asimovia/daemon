#!/usr/bin/env bash
# Renew the loopback TLS bundle.
#
# Usage:   ./daemon/tls/renew.sh
# Run as:  cron, every 60 days, or manually before a daemon release.
#
# Reads the Cloudflare API token from
# .meshkore/credentials/cloudflare-token.txt (zone:read + dns:write
# on meshkore.com).
#
# On success:
#   - daemon/tls/fullchain.pem and daemon/tls/privkey.pem updated in place
#   - 0 exit code
#   - operator should commit + push so users pick up the new cert
#     on their next daemon upgrade
#
# On failure: prints what certbot said and exits non-zero.

set -euo pipefail

# TLS1 — the monorepo root (daemon/ is its own git repo now, so
# `git rev-parse` lands inside daemon/ and every path below broke).
cd "$(dirname "$(realpath "$0")")/../.."

TOKEN_FILE=".meshkore/credentials/cloudflare-token.txt"
if [ ! -r "$TOKEN_FILE" ]; then
  echo "renew.sh: cannot read $TOKEN_FILE" >&2
  exit 1
fi

CERTBOT_BIN="${CERTBOT_BIN:-$(command -v certbot || echo /opt/homebrew/bin/certbot)}"
if [ ! -x "$CERTBOT_BIN" ]; then
  echo "renew.sh: certbot not found. Install with 'brew install certbot' (macOS)." >&2
  exit 1
fi

WORK_DIR=".meshkore/credentials/daemon-tls"
mkdir -p "$WORK_DIR"
CREDS_INI="$WORK_DIR/cloudflare-credentials.ini"
printf 'dns_cloudflare_api_token = %s\n' "$(cat "$TOKEN_FILE")" > "$CREDS_INI"
chmod 600 "$CREDS_INI"

# ACME account contact: CERTBOT_EMAIL env var (not committed). The
# account already registered under $WORK_DIR/certbot is reused either way.
if [ -n "${CERTBOT_EMAIL:-}" ]; then EMAIL_ARGS=(--email "$CERTBOT_EMAIL"); else EMAIL_ARGS=(--register-unsafely-without-email); fi

"$CERTBOT_BIN" certonly \
  --dns-cloudflare \
  --dns-cloudflare-credentials "$CREDS_INI" \
  --dns-cloudflare-propagation-seconds 30 \
  -d 'daemon.meshkore.com' \
  -d '*.daemon.meshkore.com' \
  --agree-tos \
  "${EMAIL_ARGS[@]}" \
  --non-interactive \
  --config-dir "$WORK_DIR/certbot" \
  --work-dir "$WORK_DIR/certbot/work" \
  --logs-dir "$WORK_DIR/certbot/logs" \
  --key-type ecdsa \
  --preferred-chain "ISRG Root X1"

LIVE="$WORK_DIR/certbot/live/daemon.meshkore.com"
cp "$LIVE/fullchain.pem" daemon/tls/fullchain.pem
cp "$LIVE/privkey.pem"   daemon/tls/privkey.pem
chmod 644 daemon/tls/fullchain.pem
chmod 600 daemon/tls/privkey.pem

# TLS1 — publish next to the daemon bundle: every daemon fetches
# <update-source>/tls/*.pem when its own cert is within 21 days of expiry.
PUB="architect/public/reference/cluster/scripts/tls"
mkdir -p "$PUB"
cp daemon/tls/fullchain.pem "$PUB/fullchain.pem"
cp daemon/tls/privkey.pem   "$PUB/privkey.pem"

echo
echo "renew.sh: cert bundle refreshed."
openssl x509 -in daemon/tls/fullchain.pem -noout -subject -dates
echo
echo "Next: deploy the cockpit (npm run deploy:prod in architect/) so the CDN serves it,"
echo "      then commit daemon/tls/*.pem and architect/public/reference/cluster/scripts/tls/*.pem."
