#!/usr/bin/env bash
# CCTV Bridge installer - Linux (Ubuntu, Debian, Raspberry Pi OS, Fedora ...) and macOS.
# Open source (Apache-2.0). Read it before running: curl -fsSL <portal>/api/bridge/install.sh | less
#
#   curl -fsSL '<portal>/api/bridge/install.sh?code=123456' | sudo bash          install + pair
#   curl -fsSL '<portal>/api/bridge/install.sh' | sudo bash                       install; pair with the code it shows
#   sudo bash install.sh --uninstall [--purge]                                    remove (--purge: also its data)
#
# What it does: makes a service user, a Python environment in /opt/cctv-bridge (macOS: /usr/local/cctv-bridge),
# downloads the bridge release, checks its signature + SHA-256, installs a service that starts at boot and
# restarts by itself. Only outgoing HTTPS is used: nothing is opened on your router.
set -euo pipefail

SERVER="__SERVER_URL__"
CODE="__PAIR_CODE__"
SIGNING_PUB="__SIGNING_PUB__"
UNINSTALL=0
PURGE=0
while [ $# -gt 0 ]; do
  case "$1" in
    --code) CODE="$2"; shift 2 ;;
    --server) SERVER="$2"; shift 2 ;;
    --uninstall) UNINSTALL=1; shift ;;
    --purge) PURGE=1; shift ;;
    *) echo "Unknown option $1"; exit 2 ;;
  esac
done

say() { printf '\033[1;33m==>\033[0m %s\n' "$*"; }
die() { printf '\033[1;31mError:\033[0m %s\n' "$*" >&2; exit 1; }
[ "$(id -u)" = 0 ] || die "run as root: curl -fsSL ... | sudo bash"

OS="$(uname -s)"
if [ "$OS" = "Darwin" ]; then
  APP=/usr/local/cctv-bridge
  DATA="/Library/Application Support/CCTVBridge"
  # root: macOS lets only root launchd daemons reach the local network without a Local Network prompt
  # (a daemon running as a normal user is silently blocked and finds no cameras)
  RUNUSER=root
  PLIST=/Library/LaunchDaemons/org.cctvbridge.agent.plist
elif [ "$OS" = "Linux" ]; then
  APP=/opt/cctv-bridge
  DATA=/var/lib/cctv-bridge
  RUNUSER=cctvbridge
  UNIT=/etc/systemd/system/cctv-bridge.service
else
  die "unsupported system $OS (Windows: use install.ps1 from the portal)"
fi

if [ "$UNINSTALL" = 1 ]; then
  say "Removing CCTV Bridge"
  if [ "$OS" = "Darwin" ]; then
    launchctl bootout system "$PLIST" 2>/dev/null || true
    rm -f "$PLIST"
  else
    systemctl disable --now cctv-bridge 2>/dev/null || true
    rm -f "$UNIT"
    systemctl daemon-reload || true
  fi
  rm -rf "$APP" /usr/local/bin/cctv-bridge
  if [ "$PURGE" = 1 ]; then rm -rf "$DATA"; [ "$OS" = Linux ] && userdel cctvbridge 2>/dev/null || true; fi
  say "Removed.$( [ "$PURGE" = 1 ] || echo " Its data (pairing, log) is still in $DATA - add --purge to remove it too.")"
  say "Also remove the bridge in the portal (Bridges -> Remove) so its token stops working."
  exit 0
fi

# ---------------------------------------------------------------- Python 3.9+
PY=""
for c in python3.13 python3.12 python3.11 python3.10 python3 python3.9; do
  if command -v "$c" >/dev/null 2>&1 && "$c" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)' 2>/dev/null; then
    PY="$(command -v "$c")"; break
  fi
done
if [ -z "$PY" ] || ! "$PY" -c 'import venv, ensurepip' 2>/dev/null; then
  if command -v apt-get >/dev/null; then
    say "Installing Python"; apt-get update -qq && apt-get install -y -qq python3 python3-venv python3-pip >/dev/null
  elif command -v dnf >/dev/null; then dnf install -y -q python3 python3-pip
  elif command -v yum >/dev/null; then yum install -y -q python3 python3-pip
  elif command -v apk >/dev/null; then apk add --no-cache python3 py3-pip
  else die "Python 3.9 or newer is needed (macOS: install it from python.org)"; fi
  PY="$(command -v python3)"
fi
say "Using $("$PY" --version) at $PY"

# ---------------------------------------------------------------- user + folders
if [ "$OS" = "Linux" ] && ! id "$RUNUSER" >/dev/null 2>&1; then
  useradd --system --home-dir "$DATA" --shell /usr/sbin/nologin "$RUNUSER"
fi
[ "$OS" = "Linux" ] && getent group video >/dev/null && usermod -aG video "$RUNUSER" || true
mkdir -p "$APP/versions" "$DATA"

# ---------------------------------------------------------------- environment
if [ ! -x "$APP/venv/bin/python" ]; then
  say "Making the Python environment (first install takes a few minutes on a Raspberry Pi)"
  "$PY" -m venv "$APP/venv"
fi
"$APP/venv/bin/python" -m pip install -q --upgrade pip
"$APP/venv/bin/python" -m pip install -q "opencv-python-headless>=4.8" "numpy>=1.24" "requests>=2.31" "cryptography>=41" "psutil>=5.9"

# ---------------------------------------------------------------- release (signed)
say "Downloading the bridge from $SERVER"
TMP="$(mktemp -d)"; trap 'rm -rf "$TMP"' EXIT
curl -fsSL "$SERVER/api/bridge/releases" -o "$TMP/releases.json"
VER="$("$APP/venv/bin/python" -c 'import json,sys; print(json.load(open(sys.argv[1]))["releases"]["stable"]["version"])' "$TMP/releases.json")"
curl -fsSL "$SERVER/api/bridge/download/cctvbridge-$VER.json" -o "$TMP/manifest.json"
curl -fsSL "$SERVER/api/bridge/download/cctvbridge-$VER.zip" -o "$TMP/pkg.zip"
"$APP/venv/bin/python" - "$TMP/manifest.json" "$TMP/pkg.zip" "$SIGNING_PUB" "$VER" <<'PYEOF'
import base64, hashlib, json, sys
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
m, pkg, pub, ver = json.load(open(sys.argv[1])), sys.argv[2], sys.argv[3], sys.argv[4]
d = lambda s: base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))
data = json.dumps(m["doc"], sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
Ed25519PublicKey.from_public_bytes(d(pub)).verify(d(m["sig"]), data)          # raises if not signed by the portal
assert m["doc"]["version"] == ver, "version mismatch"
assert hashlib.sha256(open(pkg, "rb").read()).hexdigest() == m["doc"]["sha256"], "checksum mismatch"
print("Signature and checksum OK")
PYEOF
rm -rf "$APP/versions/$VER"
mkdir -p "$APP/versions/$VER"
"$APP/venv/bin/python" -c 'import sys, zipfile; zipfile.ZipFile(sys.argv[1]).extractall(sys.argv[2])' "$TMP/pkg.zip" "$APP/versions/$VER"
[ -s "$APP/versions/$VER/launcher.py" ] || die "launcher missing in the release"
cp "$APP/versions/$VER/launcher.py" "$APP/launcher.py"
[ -f "$APP/current" ] && cp "$APP/current" "$APP/previous" || true
echo "$VER" > "$APP/current"

# portal address remembered by the bridge
if [ ! -f "$DATA/identity.json" ]; then
  printf '{"server": "%s"}\n' "$SERVER" > "$DATA/identity.json"
fi
chown -R "$RUNUSER" "$DATA" "$APP/versions" "$APP/current" "$APP/launcher.py"
[ -f "$APP/previous" ] && chown "$RUNUSER" "$APP/previous"
chown "$RUNUSER" "$APP"
chmod 700 "$DATA"

cat > /usr/local/bin/cctv-bridge <<EOF
#!/bin/sh
# CCTV Bridge command line (runs as the service user)
V="\$(cat "$APP/current")"
if [ "\$(id -u)" = 0 ]; then
  exec sudo -u "$RUNUSER" env CCTV_BRIDGE_HOME="$DATA" PYTHONPATH="$APP/versions/\$V" "$APP/venv/bin/python" -m cctvbridge "\$@"
fi
exec env CCTV_BRIDGE_HOME="$DATA" PYTHONPATH="$APP/versions/\$V" "$APP/venv/bin/python" -m cctvbridge "\$@"
EOF
chmod 755 /usr/local/bin/cctv-bridge

# ---------------------------------------------------------------- pair (optional) + service
if [ -n "$CODE" ]; then
  say "Pairing with code $CODE"
  /usr/local/bin/cctv-bridge pair "$CODE" --server "$SERVER" || say "Pairing failed - the bridge will show a code to type in the portal instead"
fi

if [ "$OS" = "Linux" ]; then
  cat > "$UNIT" <<EOF
[Unit]
Description=CCTV Bridge (sends local cameras to the CCTV portal)
After=network-online.target
Wants=network-online.target

[Service]
User=$RUNUSER
Environment=CCTV_BRIDGE_HOME=$DATA
Environment=CCTV_SERVER=$SERVER
ExecStart=$APP/venv/bin/python $APP/launcher.py
Restart=always
RestartSec=5
Nice=5
NoNewPrivileges=yes
ProtectSystem=strict
ProtectHome=yes
PrivateTmp=yes
ReadWritePaths=$DATA $APP
ProtectKernelTunables=yes
ProtectControlGroups=yes
RestrictSUIDSGID=yes

[Install]
WantedBy=multi-user.target
EOF
  systemctl daemon-reload
  systemctl enable --now cctv-bridge
  systemctl restart cctv-bridge
else
  cat > "$PLIST" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>org.cctvbridge.agent</string>
  <key>ProgramArguments</key><array><string>$APP/venv/bin/python</string><string>$APP/launcher.py</string></array>
  <key>UserName</key><string>$RUNUSER</string>
  <key>EnvironmentVariables</key><dict><key>CCTV_BRIDGE_HOME</key><string>$DATA</string><key>CCTV_SERVER</key><string>$SERVER</string></dict>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>StandardErrorPath</key><string>$DATA/launcher.log</string>
</dict></plist>
EOF
  launchctl bootout system "$PLIST" 2>/dev/null || true
  launchctl bootstrap system "$PLIST"
fi

say "CCTV Bridge $VER is installed and running (starts at boot)."
sleep 6
/usr/local/bin/cctv-bridge status || true
echo
echo "  Status page (on this machine):  http://localhost:47652"
echo "  Command line:                   cctv-bridge status | scan | doctor"
echo "  Remove:                         curl -fsSL '$SERVER/api/bridge/install.sh' | sudo bash -s -- --uninstall"
