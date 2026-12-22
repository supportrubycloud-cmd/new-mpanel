#!/usr/bin/env bash
set -Eeuo pipefail
[[ $EUID -eq 0 ]] || { echo "Run: sudo bash install.sh"; exit 1; }
DIR="$(cd "$(dirname "$0")" && pwd)"
echo "MPanel Docker installer"
read -rp "Admin name: " ADMIN_NAME
read -rp "Admin email: " ADMIN_EMAIL
read -rsp "Admin password (10+ chars): " ADMIN_PASS; echo
[[ ${#ADMIN_PASS} -ge 10 ]] || { echo "Password too short"; exit 1; }
read -rp "Site name [MPanel]: " SITE_NAME; SITE_NAME="${SITE_NAME:-MPanel}"
apt-get update
apt-get install -y python3 python3-venv python3-pip curl ca-certificates
python3 -m venv "$DIR/.venv"
"$DIR/.venv/bin/pip" install --upgrade pip
"$DIR/.venv/bin/pip" install -r "$DIR/requirements.txt"
SECRET="$(python3 -c 'import secrets;print(secrets.token_urlsafe(48))')"
cat > "$DIR/.env" <<EOF
MPANEL_SECRET=$SECRET
PORT=3002
EOF
chmod 600 "$DIR/.env"
cd "$DIR"
ADMIN_NAME="$ADMIN_NAME" ADMIN_EMAIL="$ADMIN_EMAIL" ADMIN_PASS="$ADMIN_PASS" SITE_NAME="$SITE_NAME" .venv/bin/python - <<'PY'
import os
from app import app,db,User,Setting
from werkzeug.security import generate_password_hash
with app.app_context():
 u=User.query.filter_by(email=os.environ["ADMIN_EMAIL"].lower()).first()
 if not u:
  u=User(name=os.environ["ADMIN_NAME"],email=os.environ["ADMIN_EMAIL"].lower(),password=generate_password_hash(os.environ["ADMIN_PASS"]),is_admin=True);db.session.add(u)
 else:
  u.name=os.environ["ADMIN_NAME"];u.password=generate_password_hash(os.environ["ADMIN_PASS"]);u.is_admin=True
 db.session.add(Setting(key="site_name",value=os.environ["SITE_NAME"]));db.session.commit()
PY
# Docker socket access gives this app extensive host control; run only on a dedicated trusted host.
docker info >/dev/null 2>&1 || { echo "Docker daemon unavailable. Install/start Docker and grant controlled socket access."; exit 1; }
cat > /etc/systemd/system/mpanel.service <<EOF
[Unit]
Description=MPanel Docker VPS Manager
After=network.target docker.service
Requires=docker.service
[Service]
WorkingDirectory=$DIR
EnvironmentFile=$DIR/.env
ExecStart=$DIR/.venv/bin/gunicorn --worker-class eventlet -w 1 -b 0.0.0.0:3002 app:app
Restart=always
User=root
[Install]
WantedBy=multi-user.target
EOF
systemctl daemon-reload
systemctl enable --now mpanel
sleep 2
systemctl is-active --quiet mpanel || { journalctl -u mpanel -n 60 --no-pager; exit 1; }
echo "MPanel installed. URL: http://SERVER-IP:3002"
echo "Admin email: $ADMIN_EMAIL"
echo "Admin password: the password you entered"
echo "Forwarded port: 3002"
echo "Open TCP 3002 in your provider firewall."
echo "IMPORTANT: this is a container manager, not KVM. Docker socket access is highly privileged."
