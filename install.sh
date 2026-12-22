#!/usr/bin/env bash
set -Eeuo pipefail
[[ $EUID -eq 0 ]] || { echo "Run with: sudo bash install.sh"; exit 1; }
DIR="$(cd "$(dirname "$0")" && pwd)"
DATA="/var/lib/mpanel"

echo "=== MPanel KVM Edition installer ==="
echo "This installer configures KVM/libvirt and a shared-IP NAT network."
read -rp "Admin name: " ADMIN_NAME
read -rp "Admin email: " ADMIN_EMAIL
read -rsp "Admin password (12+ characters): " ADMIN_PASS; echo
[[ ${#ADMIN_PASS} -ge 12 ]] || { echo "Password must be at least 12 characters."; exit 1; }
read -rp "Panel/site name [MPanel]: " SITE_NAME
SITE_NAME="${SITE_NAME:-MPanel}"
read -rp "Public IPv4 address of this KVM host: " PUBLIC_IP
python3 - "$PUBLIC_IP" <<'PY'
import ipaddress,sys
try: ipaddress.IPv4Address(sys.argv[1])
except Exception: raise SystemExit("A valid public IPv4 address is required.")
PY

echo "[1/7] Checking KVM..."
[[ -c /dev/kvm ]] || { echo "ERROR: /dev/kvm not found. Enable KVM/nested virtualization with your provider."; exit 1; }
if ! grep -q '^Ubuntu' /etc/os-release || ! grep -q '24.04' /etc/os-release; then
  echo "WARNING: Tested target is Ubuntu 24.04. Continuing on this OS may fail."
fi

echo "[2/7] Installing packages..."
apt-get update
DEBIAN_FRONTEND=noninteractive apt-get install -y \
  qemu-kvm libvirt-daemon-system libvirt-clients virtinst qemu-utils \
  cloud-image-utils bridge-utils iptables curl ca-certificates \
  python3 python3-venv python3-pip openssh-client

echo "[3/7] Starting libvirt..."
systemctl enable --now libvirtd || systemctl enable --now virtqemud
systemctl enable --now virtnetworkd || true
virsh net-info default >/dev/null 2>&1 || {
  if [[ -f /usr/share/libvirt/networks/default.xml ]]; then virsh net-define /usr/share/libvirt/networks/default.xml; fi
}
virsh net-start default 2>/dev/null || true
virsh net-autostart default
virsh net-info default | grep -q 'Active:.*yes' || { echo "ERROR: libvirt default NAT network is not active."; exit 1; }

echo "[4/7] Creating application data..."
install -d -m 700 "$DATA" "$DATA/keys" "$DATA/cloud-init"
install -d -o root -g libvirt-qemu -m 0750 /var/lib/libvirt/images/mpanel
python3 -m venv "$DIR/.venv"
"$DIR/.venv/bin/pip" install --upgrade pip
"$DIR/.venv/bin/pip" install -r "$DIR/requirements.txt"
SECRET="$(python3 -c 'import secrets; print(secrets.token_urlsafe(48))')"
cat > "$DIR/.env" <<EOF
MPANEL_SECRET=$SECRET
MPANEL_DATA=$DATA
MPANEL_IMAGE_DIR=/var/lib/libvirt/images/mpanel
MPANEL_PUBLIC_IP=$PUBLIC_IP
MPANEL_SITE_NAME=$SITE_NAME
PORT=3002
EOF
chmod 600 "$DIR/.env"

echo "[5/7] Creating first administrator..."
cd "$DIR"
MPANEL_SECRET="$SECRET" MPANEL_DATA="$DATA" MPANEL_PUBLIC_IP="$PUBLIC_IP" MPANEL_SITE_NAME="$SITE_NAME" \
ADMIN_NAME="$ADMIN_NAME" ADMIN_EMAIL="$ADMIN_EMAIL" ADMIN_PASS="$ADMIN_PASS" \
"$DIR/.venv/bin/python" - <<'PY'
import os
from app import app,db,User
from werkzeug.security import generate_password_hash
with app.app_context():
    email=os.environ["ADMIN_EMAIL"].strip().lower()
    if User.query.filter_by(email=email).first():
        raise SystemExit("Admin email already exists.")
    db.session.add(User(name=os.environ["ADMIN_NAME"].strip()[:80], email=email,
                        password_hash=generate_password_hash(os.environ["ADMIN_PASS"]), is_admin=True))
    db.session.commit()
PY
unset ADMIN_PASS

echo "[6/7] Creating systemd service..."
cat > /etc/systemd/system/mpanel.service <<EOF
[Unit]
Description=MPanel KVM VPS Management Panel
After=network-online.target libvirtd.service
Wants=network-online.target
[Service]
Type=simple
WorkingDirectory=$DIR
EnvironmentFile=$DIR/.env
Environment=PATH=$DIR/.venv/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
ExecStart=$DIR/.venv/bin/gunicorn --workers 2 --bind 0.0.0.0:3002 --timeout 120 app:app
Restart=on-failure
RestartSec=5
User=root
UMask=0077
NoNewPrivileges=false
ProtectSystem=full
ReadWritePaths=$DATA $DIR
[Install]
WantedBy=multi-user.target
EOF
systemctl daemon-reload
systemctl enable --now mpanel

echo "[7/7] Opening panel and SSH port range..."
if command -v ufw >/dev/null 2>&1 && ufw status | grep -q "Status: active"; then
  ufw allow 3002/tcp
  ufw allow 2200:2999/tcp
fi
echo
echo "MPanel installed."
echo "Panel: http://$PUBLIC_IP:3002"
echo "Admin email: $ADMIN_EMAIL"
echo "SSH mapping range: $PUBLIC_IP:2200-2999"
echo "Provider firewall must allow TCP 3002 and TCP 2200-2999."
echo "NOTE: This is an MVP. Put it behind HTTPS/reverse proxy before public production use."
echo "SSHX is installed inside each guest only after its Start SSHX button is clicked."
echo "Anyone holding an SSHX link can access that shared terminal; protect the link."
