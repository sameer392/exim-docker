#!/bin/sh
# Refresh Google's published IPv4 ranges (gstatic goog.json) used to allow Gmail
# "Send mail as" SMTP connections for domains with Gmail access enabled.
# Run on the host (cron). Writes data/exim/google_ipv4.txt, which Exim reads as a host list.
set -eu

URL="https://www.gstatic.com/ipranges/goog.json"
REPO_DIR="${REPO_DIR:-/root/exim-docker}"
DEST="$REPO_DIR/data/exim/google_ipv4.txt"
TMP_JSON="$DEST.json.tmp"
TMP_TXT="$DEST.tmp"

mkdir -p "$(dirname "$DEST")"
trap 'rm -f "$TMP_JSON" "$TMP_TXT"' EXIT

curl -fsSL --max-time 60 "$URL" -o "$TMP_JSON"

python3 - "$TMP_JSON" "$TMP_TXT" <<'PY'
import ipaddress
import json
import sys
from datetime import datetime, timezone

src, dst = sys.argv[1], sys.argv[2]
with open(src, encoding="utf-8") as fh:
    data = json.load(fh)

nets = set()
for item in data.get("prefixes", []):
    value = item.get("ipv4Prefix")
    if value:
        nets.add(str(ipaddress.ip_network(value, strict=False)))

# Refuse to replace a good list with an empty or truncated one.
if len(nets) < 20:
    sys.exit(f"refusing to update: only {len(nets)} IPv4 prefixes found")

with open(dst, "w", encoding="utf-8") as fh:
    for net in sorted(nets, key=lambda n: ipaddress.ip_network(n)):
        fh.write(net + "\n")
print(f"{len(nets)} IPv4 prefixes written at {datetime.now(timezone.utc).isoformat()}")
PY

chmod 644 "$TMP_TXT"
mv "$TMP_TXT" "$DEST"

# Rebuild fail2ban ignoreip so the new Google ranges are exempt (no-op if nothing changed).
if [ -x /usr/local/sbin/exim-docker-firewall-sync ]; then
    /usr/local/sbin/exim-docker-firewall-sync || true
fi
