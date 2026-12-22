import os, re, secrets, subprocess, shlex, ipaddress, time
from pathlib import Path
from functools import wraps
from flask import Flask, render_template, request, redirect, url_for, flash, session, abort
from flask_sqlalchemy import SQLAlchemy
from flask_wtf.csrf import CSRFProtect
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address
from werkzeug.security import check_password_hash, generate_password_hash
from sqlalchemy import text

BASE = Path(__file__).resolve().parent
DATA = Path(os.getenv("MPANEL_DATA", "/var/lib/mpanel"))
IMAGE_DIR = Path(os.getenv("MPANEL_IMAGE_DIR", "/var/lib/libvirt/images/mpanel"))
KEY_DIR = DATA / "keys"
CLOUD_DIR = DATA / "cloud-init"
for p in (DATA, IMAGE_DIR, KEY_DIR, CLOUD_DIR):
    p.mkdir(parents=True, exist_ok=True)

app = Flask(__name__)
app.config.update(
    SECRET_KEY=os.environ["MPANEL_SECRET"],
    SQLALCHEMY_DATABASE_URI=f"sqlite:///{DATA / 'mpanel.db'}",
    SQLALCHEMY_TRACK_MODIFICATIONS=False,
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=os.getenv("HTTPS_ONLY", "0") == "1",
    MAX_CONTENT_LENGTH=1024 * 1024,
)
db = SQLAlchemy(app)
CSRFProtect(app)
limiter = Limiter(get_remote_address, app=app, default_limits=["300 per hour"])

class User(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(80), nullable=False)
    email = db.Column(db.String(160), unique=True, nullable=False, index=True)
    password_hash = db.Column(db.String(255), nullable=False)
    is_admin = db.Column(db.Boolean, default=False, nullable=False)
    created_at = db.Column(db.DateTime, server_default=db.func.now())

class VM(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(50), unique=True, nullable=False)
    owner_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)
    ram_mb = db.Column(db.Integer, nullable=False)
    vcpus = db.Column(db.Integer, nullable=False)
    disk_gb = db.Column(db.Integer, nullable=False)
    guest_ip = db.Column(db.String(45), nullable=False)
    ssh_port = db.Column(db.Integer, unique=True, nullable=False)
    ssh_user = db.Column(db.String(32), default="mpanel")
    key_path = db.Column(db.String(255), nullable=False)
    status = db.Column(db.String(30), default="provisioning")
    sshx_url = db.Column(db.Text, nullable=True)
    created_at = db.Column(db.DateTime, server_default=db.func.now())
    owner = db.relationship("User", backref="vms")

with app.app_context():
    db.create_all()
    # Lightweight migration for existing SQLite installations.
    columns = {row[1] for row in db.session.execute(text("PRAGMA table_info(vm)")).all()}
    if "sshx_url" not in columns:
        db.session.execute(text("ALTER TABLE vm ADD COLUMN sshx_url TEXT"))
        db.session.commit()

def run(cmd, timeout=120, check=True, input_text=None):
    p = subprocess.run(cmd, text=True, capture_output=True, timeout=timeout, input=input_text)
    if check and p.returncode:
        raise RuntimeError((p.stderr or p.stdout or "Command failed")[-1800:])
    return p.stdout.strip()

def current_user():
    uid = session.get("uid")
    return db.session.get(User, uid) if uid else None

@app.context_processor
def inject_user():
    return {"me": current_user(), "site_name": os.getenv("MPANEL_SITE_NAME", "MPanel")}

def login_required(fn):
    @wraps(fn)
    def wrapped(*a, **kw):
        if not current_user():
            return redirect(url_for("login"))
        return fn(*a, **kw)
    return wrapped

def admin_required(fn):
    @wraps(fn)
    def wrapped(*a, **kw):
        u = current_user()
        if not u:
            return redirect(url_for("login"))
        if not u.is_admin:
            abort(403)
        return fn(*a, **kw)
    return wrapped

def vm_visible(vm):
    u = current_user()
    if not u or (not u.is_admin and vm.owner_id != u.id):
        abort(404)
    return vm

def vm_state(name):
    try:
        return run(["virsh", "domstate", name], timeout=10).lower()
    except Exception:
        return "unknown"

def host_ip():
    return os.getenv("MPANEL_PUBLIC_IP", "YOUR_PUBLIC_IP")

def setup_nat_forward(ip, port):
    # Forward only the VM's SSH service; VM public services need separately approved mappings.
    nat_rule = ["iptables", "-t", "nat", "-C", "PREROUTING", "-p", "tcp", "--dport", str(port),
                "-j", "DNAT", "--to-destination", f"{ip}:22"]
    if subprocess.run(nat_rule, capture_output=True).returncode != 0:
        run(["iptables", "-t", "nat", "-I", "PREROUTING", "1", "-p", "tcp", "--dport", str(port),
             "-j", "DNAT", "--to-destination", f"{ip}:22"])
    fwd_rule = ["iptables", "-C", "FORWARD", "-p", "tcp", "-d", ip, "--dport", "22",
                "-m", "conntrack", "--ctstate", "NEW,ESTABLISHED,RELATED", "-j", "ACCEPT"]
    if subprocess.run(fwd_rule, capture_output=True).returncode != 0:
        run(["iptables", "-I", "FORWARD", "1", "-p", "tcp", "-d", ip, "--dport", "22",
             "-m", "conntrack", "--ctstate", "NEW,ESTABLISHED,RELATED", "-j", "ACCEPT"])

def remove_nat_forward(ip, port):
    run(["iptables", "-t", "nat", "-D", "PREROUTING", "-p", "tcp", "--dport", str(port),
         "-j", "DNAT", "--to-destination", f"{ip}:22"], check=False)
    run(["iptables", "-D", "FORWARD", "-p", "tcp", "-d", ip, "--dport", "22",
         "-m", "conntrack", "--ctstate", "NEW,ESTABLISHED,RELATED", "-j", "ACCEPT"], check=False)

def ensure_network():
    state = run(["virsh", "net-info", "default"], timeout=15)
    if "Active:         yes" not in state and "Active:        yes" not in state:
        run(["virsh", "net-start", "default"])
    run(["virsh", "net-autostart", "default"], check=False)

def provision_vm(vm, initial_password):
    ensure_network()
    image = IMAGE_DIR / "noble-server-cloudimg-amd64.img"
    if not image.exists():
        run(["curl", "-fL", "--retry", "3", "-o", str(image),
             "https://cloud-images.ubuntu.com/noble/current/noble-server-cloudimg-amd64.img"], timeout=600)
    disk = IMAGE_DIR / f"{vm.name}.qcow2"
    seed = IMAGE_DIR / f"{vm.name}-seed.iso"
    userdata = CLOUD_DIR / f"{vm.name}-user-data"
    metadata = CLOUD_DIR / f"{vm.name}-meta-data"
    key = Path(vm.key_path)
    pubkey = Path(str(key) + ".pub").read_text().strip()
    # Password login is disabled; initial password is not retained or displayed after provisioning.
    cloud = f"""#cloud-config
hostname: {vm.name}
users:
  - default
  - name: {vm.ssh_user}
    groups: [sudo]
    shell: /bin/bash
    sudo: ["ALL=(ALL) NOPASSWD:ALL"]
    lock_passwd: true
    ssh_authorized_keys:
      - {pubkey}
ssh_pwauth: false
disable_root: true
package_update: true
packages: [openssh-server, curl, ca-certificates]
"""
    userdata.write_text(cloud)
    metadata.write_text(f"instance-id: {vm.name}\nlocal-hostname: {vm.name}\n")
    run(["qemu-img", "create", "-f", "qcow2", "-F", "qcow2", "-b", str(image), str(disk), f"{vm.disk_gb}G"])
    run(["chgrp", "libvirt-qemu", str(disk)])
    run(["chmod", "660", str(disk)])
    run(["cloud-localds", str(seed), str(userdata), str(metadata)])
    run(["chmod", "644", str(seed)])
    run(["chgrp", "libvirt-qemu", str(seed)])
    try:
        run(["virt-install", "--name", vm.name, "--memory", str(vm.ram_mb), "--vcpus", str(vm.vcpus),
             "--disk", f"path={disk},format=qcow2,bus=virtio",
             "--disk", f"path={seed},device=cdrom",
             "--os-variant", "ubuntu24.04", "--network", "network=default,model=virtio",
             "--graphics", "none", "--import", "--noautoconsole"], timeout=180)
        # Fixed DHCP lease keeps the host-port mapping stable.
        mac = run(["virsh", "domiflist", vm.name]).splitlines()
        mac_addr = next((x.split()[4] for x in mac if "network" in x and len(x.split()) > 4), None)
        if not mac_addr:
            raise RuntimeError("Could not determine VM network MAC address.")
        host_xml = f"<host mac='{mac_addr}' name='{vm.name}' ip='{vm.guest_ip}'/>"
        run(["virsh", "net-update", "default", "add", "ip-dhcp-host", host_xml, "--live", "--config"])
        # Restart once so the guest obtains its reserved DHCP address before forwarding is installed.
        run(["virsh", "destroy", vm.name], check=False)
        run(["virsh", "start", vm.name])
        setup_nat_forward(vm.guest_ip, vm.ssh_port)
        vm.status = "running"
        db.session.commit()
    except Exception:
        run(["virsh", "destroy", vm.name], check=False)
        run(["virsh", "undefine", vm.name, "--remove-all-storage"], check=False)
        raise
    finally:
        userdata.unlink(missing_ok=True)
        metadata.unlink(missing_ok=True)
        seed.unlink(missing_ok=True)

def ssh_for_vm(vm, remote_script, timeout=35):
    # Run a fixed MPanel-managed script inside this VM over its private key.
    return subprocess.run(
        ["ssh", "-i", vm.key_path, "-p", "22", "-o", "BatchMode=yes",
         "-o", "StrictHostKeyChecking=accept-new", "-o", "ConnectTimeout=12",
         "-o", "ServerAliveInterval=5", "-o", "ServerAliveCountMax=2",
         f"{vm.ssh_user}@{vm.guest_ip}", f"bash -lc {shlex.quote(remote_script)}"],
        capture_output=True, text=True, timeout=timeout
    )

def stop_sshx(vm):
    # The session process is isolated in its own process group on the guest.
    script = r'''p="$HOME/.mpanel-sshx/pid"; if [ -s "$p" ]; then pid="$(cat "$p")"; kill -TERM "$pid" 2>/dev/null || true; pkill -TERM -P "$pid" 2>/dev/null || true; rm -f "$p"; fi'''
    try:
        ssh_for_vm(vm, script, timeout=15)
    except Exception:
        pass
    vm.sshx_url = None
    db.session.commit()

def start_sshx(vm):
    if vm_state(vm.name) != "running":
        raise RuntimeError("VM is not running. Start the VM first.")
    # Reuse an existing session only if its process is still alive and its URL is saved.
    check = r'''p="$HOME/.mpanel-sshx/pid"; if [ -s "$p" ] && kill -0 "$(cat "$p")" 2>/dev/null; then echo ACTIVE; fi'''
    chk = ssh_for_vm(vm, check, timeout=15)
    if chk.returncode == 0 and "ACTIVE" in chk.stdout and vm.sshx_url:
        return vm.sshx_url
    stop_sshx(vm)
    # Install the official SSHX CLI only inside this customer's guest VM.
    script = r'''set -eu
mkdir -p "$HOME/.mpanel-sshx"
if ! command -v sshx >/dev/null 2>&1; then
  curl -fsSL https://sshx.io/get | sh
fi
SSHX_BIN="$(command -v sshx || true)"
if [ -z "$SSHX_BIN" ]; then
  for candidate in "$HOME/.local/bin/sshx" "$HOME/.cargo/bin/sshx" /usr/local/bin/sshx; do
    if [ -x "$candidate" ]; then SSHX_BIN="$candidate"; break; fi
  done
fi
[ -n "$SSHX_BIN" ] || { echo 'SSHX binary was not found after installation.' >&2; exit 21; }
rm -f "$HOME/.mpanel-sshx/session.log" "$HOME/.mpanel-sshx/pid"
# util-linux script gives sshx a PTY while the session remains detached.
command -v script >/dev/null 2>&1 || { echo 'The script utility is missing in this guest.' >&2; exit 22; }
cd "$HOME"
nohup script -q -c "$SSHX_BIN" /dev/null > "$HOME/.mpanel-sshx/session.log" 2>&1 < /dev/null &
echo $! > "$HOME/.mpanel-sshx/pid"
sleep 1
'''
    launched = ssh_for_vm(vm, script, timeout=50)
    if launched.returncode != 0:
        raise RuntimeError((launched.stderr or launched.stdout or "Could not start SSHX")[-1200:])
    # Poll the guest log for the actual URL; never fabricate a link.
    poll = r'''for n in $(seq 1 20); do
  if [ -s "$HOME/.mpanel-sshx/session.log" ]; then
    grep -Eo 'https://sshx\.io/s/[^[:space:]\x1b]+' "$HOME/.mpanel-sshx/session.log" | head -n1 && exit 0
  fi
  sleep 1
done
cat "$HOME/.mpanel-sshx/session.log" 2>/dev/null || true
exit 23'''
    result = ssh_for_vm(vm, poll, timeout=30)
    match = re.search(r'https://sshx\.io/s/[^\s\x1b]+', result.stdout or "")
    if result.returncode != 0 or not match:
        raise RuntimeError("SSHX started, but its real share URL was not detected. Check guest internet access and SSHX output.")
    url = match.group(0).rstrip(".,;)")
    vm.sshx_url = url
    db.session.commit()
    return url

@app.get("/")
def index():
    return redirect(url_for("dashboard") if current_user() else url_for("login"))

@app.route("/login", methods=["GET", "POST"])
@limiter.limit("10 per minute")
def login():
    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")
        u = User.query.filter_by(email=email).first()
        if u and check_password_hash(u.password_hash, password):
            session.clear()
            session["uid"] = u.id
            return redirect(url_for("dashboard"))
        flash("Email or password is incorrect.", "error")
    return render_template("login.html")

@app.post("/logout")
@login_required
def logout():
    session.clear()
    return redirect(url_for("login"))

@app.get("/dashboard")
@login_required
def dashboard():
    u = current_user()
    vms = VM.query.order_by(VM.id.desc()) if u.is_admin else VM.query.filter_by(owner_id=u.id).order_by(VM.id.desc())
    return render_template("dashboard.html", vms=vms.all(), users=User.query.order_by(User.id.desc()).all() if u.is_admin else [], host_ip=host_ip())

@app.post("/admin/users")
@admin_required
def create_user():
    name = request.form.get("name", "").strip()
    email = request.form.get("email", "").strip().lower()
    password = request.form.get("password", "")
    if not name or not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email) or len(password) < 12:
        flash("Enter a name, valid email, and password of at least 12 characters.", "error")
    elif User.query.filter_by(email=email).first():
        flash("That email already exists.", "error")
    else:
        db.session.add(User(name=name[:80], email=email, password_hash=generate_password_hash(password)))
        db.session.commit()
        flash("Customer account created.", "success")
    return redirect(url_for("dashboard"))

@app.post("/admin/vms")
@admin_required
def create_vm():
    try:
        owner_id = int(request.form["owner_id"])
        owner = db.session.get(User, owner_id)
        name = request.form.get("name", "").strip().lower()
        ram = int(request.form["ram_mb"])
        cpu = int(request.form["vcpus"])
        disk = int(request.form["disk_gb"])
        if not owner or owner.is_admin:
            raise ValueError("Choose a customer account.")
        if not re.fullmatch(r"[a-z][a-z0-9-]{2,29}", name):
            raise ValueError("VM name must be 3-30 lowercase letters, numbers or hyphens, starting with a letter.")
        if VM.query.filter_by(name=name).first():
            raise ValueError("VM name already exists.")
        if not (512 <= ram <= 6144 and 1 <= cpu <= 2 and 5 <= disk <= 40):
            raise ValueError("Allowed per-VM limits: RAM 512-6144 MB, CPU 1-2, disk 5-40 GB.")
        used_ram = db.session.query(db.func.sum(VM.ram_mb)).scalar() or 0
        used_cpu = db.session.query(db.func.sum(VM.vcpus)).scalar() or 0
        used_disk = db.session.query(db.func.sum(VM.disk_gb)).scalar() or 0
        if used_ram + ram > 6500 or used_cpu + cpu > 3 or used_disk + disk > 42:
            raise ValueError("Host allocation safety limit reached. Reduce resources or remove an existing VM.")
        existing_ports = {x[0] for x in db.session.query(VM.ssh_port).all()}
        port = next(p for p in range(2200, 3000) if p not in existing_ports)
        existing_ips = {x[0] for x in db.session.query(VM.guest_ip).all()}
        ip = next(f"192.168.122.{n}" for n in range(50, 240) if f"192.168.122.{n}" not in existing_ips)
        key_path = KEY_DIR / f"{name}"
        run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(key_path)])
        vm = VM(name=name, owner_id=owner.id, ram_mb=ram, vcpus=cpu, disk_gb=disk,
                guest_ip=ip, ssh_port=port, key_path=str(key_path), status="provisioning")
        db.session.add(vm)
        db.session.commit()
        provision_vm(vm, "")
        flash(f"VM {name} created. SSH: {host_ip()}:{port} (Ubuntu user: mpanel).", "success")
    except Exception as e:
        db.session.rollback()
        flash(f"VM creation failed: {str(e)}", "error")
    return redirect(url_for("dashboard"))

@app.post("/vm/<int:vm_id>/<action>")
@login_required
def vm_action(vm_id, action):
    vm = vm_visible(db.session.get(VM, vm_id) or abort(404))
    commands = {"start": ["virsh", "start", vm.name], "shutdown": ["virsh", "shutdown", vm.name],
                "reboot": ["virsh", "reboot", vm.name]}
    if action == "delete":
        stop_sshx(vm)
        remove_nat_forward(vm.guest_ip, vm.ssh_port)
        run(["virsh", "destroy", vm.name], check=False)
        run(["virsh", "undefine", vm.name, "--remove-all-storage", "--nvram"], check=False)
        Path(vm.key_path).unlink(missing_ok=True)
        Path(vm.key_path + ".pub").unlink(missing_ok=True)
        db.session.delete(vm)
        db.session.commit()
        flash("VM deleted.", "success")
    elif action in commands:
        try:
            if action in ("shutdown", "reboot"):
                stop_sshx(vm)
            elif action == "start":
                vm.sshx_url = None
                db.session.commit()
            run(commands[action])
            flash(f"VM {action} request sent.", "success")
        except Exception as e:
            flash(str(e), "error")
    else:
        abort(400)
    return redirect(url_for("dashboard"))

@app.post("/vm/<int:vm_id>/sshx/start")
@login_required
def vm_sshx_start(vm_id):
    vm = vm_visible(db.session.get(VM, vm_id) or abort(404))
    try:
        link = start_sshx(vm)
        flash("SSHX session is ready. Anyone with this link can access the shared terminal.", "success")
    except Exception as e:
        flash(f"SSHX could not start: {str(e)}", "error")
    return redirect(url_for("dashboard"))

@app.post("/vm/<int:vm_id>/sshx/stop")
@login_required
def vm_sshx_stop(vm_id):
    vm = vm_visible(db.session.get(VM, vm_id) or abort(404))
    stop_sshx(vm)
    flash("SSHX session stopped.", "success")
    return redirect(url_for("dashboard"))

@app.errorhandler(403)
def forbidden(_): return "Forbidden", 403

if __name__ == "__main__":
    app.run(host="127.0.0.1", port=3002)
