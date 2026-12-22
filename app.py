import os, re, secrets, shlex, time, threading
from datetime import datetime
from flask import Flask, render_template, request, redirect, url_for, flash, abort, jsonify
from flask_sqlalchemy import SQLAlchemy
from flask_login import LoginManager, UserMixin, login_user, logout_user, login_required, current_user
from flask_socketio import SocketIO, emit, join_room
from werkzeug.security import generate_password_hash, check_password_hash
import docker
from docker.errors import DockerException, NotFound, APIError

BASE = os.path.dirname(os.path.abspath(__file__))
app = Flask(__name__)
app.config.update(SECRET_KEY=os.environ.get("MPANEL_SECRET", secrets.token_urlsafe(48)),
                  SQLALCHEMY_DATABASE_URI="sqlite:///" + os.path.join(BASE, "mpanel.db"),
                  SQLALCHEMY_TRACK_MODIFICATIONS=False)
db = SQLAlchemy(app)
socketio = SocketIO(app, cors_allowed_origins=[], async_mode="eventlet")
login = LoginManager(app); login.login_view = "login"
try:
    dock = docker.from_env()
except DockerException:
    dock = None

class User(UserMixin, db.Model):
    id=db.Column(db.Integer, primary_key=True); name=db.Column(db.String(80),nullable=False)
    email=db.Column(db.String(160),unique=True,nullable=False); password=db.Column(db.String(255),nullable=False)
    is_admin=db.Column(db.Boolean,default=False); created_at=db.Column(db.DateTime,default=datetime.utcnow)

class VPS(db.Model):
    id=db.Column(db.Integer,primary_key=True); name=db.Column(db.String(50),unique=True,nullable=False)
    owner_id=db.Column(db.Integer,db.ForeignKey("user.id"),nullable=False)
    container_id=db.Column(db.String(80),nullable=False); ram_mb=db.Column(db.Integer,nullable=False)
    disk_gb=db.Column(db.Integer,nullable=False); cpu_count=db.Column(db.Integer,default=1)
    status=db.Column(db.String(30),default="Created"); sshx_url=db.Column(db.Text,default="")
    created_at=db.Column(db.DateTime,default=datetime.utcnow)
    owner=db.relationship("User",backref="vps_list")

class Setting(db.Model):
    key=db.Column(db.String(80),primary_key=True); value=db.Column(db.String(255),nullable=False)

@login.user_loader
def load_user(uid): return db.session.get(User,int(uid))

def brand():
    x=db.session.get(Setting,"site_name")
    return x.value if x else "MPanel"

@app.context_processor
def inject(): return {"site_name":brand()}

def admin_only():
    if not current_user.is_authenticated or not current_user.is_admin: abort(403)

def owned_vps(vps_id):
    v=db.get_or_404(VPS,vps_id)
    if v.owner_id != current_user.id and not current_user.is_admin: abort(403)
    return v

def container_for(v):
    if not dock: raise RuntimeError("Docker daemon unavailable. Check Docker socket access.")
    return dock.containers.get(v.container_id)

def host_stats():
    if not dock: return {"ram_total":0,"ram_used":0,"disk_total":0,"disk_used":0,"containers":0}
    info=dock.info()
    mem_total=info.get("MemTotal",0)/1024**3
    try:
        df=dock.df()
        images=df.get("Images") or []
        disk_used=sum(x.get("Size",0) for x in images)/1024**3
    except Exception: disk_used=0
    return {"ram_total":round(mem_total,2),"ram_used":round(info.get("MemTotal",0)/1024**3-info.get("MemAvailable",0)/1024**3,2),
            "disk_total":0,"disk_used":round(disk_used,2),"containers":len(dock.containers.list(all=True))}

@app.route("/")
def home():
    return redirect(url_for("dashboard")) if current_user.is_authenticated else render_template("home.html")

@app.route("/register",methods=["GET","POST"])
def register():
    if request.method=="POST":
        name=request.form.get("name","").strip(); email=request.form.get("email","").strip().lower()
        pw=request.form.get("password",""); confirm=request.form.get("confirm","")
        if not name or len(pw)<10 or pw!=confirm: flash("Enter a name, matching passwords, and a password of at least 10 characters.","error")
        elif User.query.filter_by(email=email).first(): flash("Email already registered.","error")
        else:
            u=User(name=name,email=email,password=generate_password_hash(pw))
            db.session.add(u); db.session.commit(); login_user(u); return redirect(url_for("dashboard"))
    return render_template("auth.html",mode="register")

@app.route("/login",methods=["GET","POST"])
def login():
    if request.method=="POST":
        u=User.query.filter_by(email=request.form.get("email","").strip().lower()).first()
        if u and check_password_hash(u.password,request.form.get("password","")):
            login_user(u); return redirect(url_for("dashboard"))
        flash("Incorrect email or password.","error")
    return render_template("auth.html",mode="login")

@app.route("/logout")
@login_required
def logout(): logout_user(); return redirect(url_for("home"))

@app.route("/dashboard")
@login_required
def dashboard():
    return render_template("dashboard.html",vps=VPS.query.filter_by(owner_id=current_user.id).order_by(VPS.id.desc()).all())

@app.route("/vps/<int:vps_id>")
@login_required
def vps_detail(vps_id):
    v=owned_vps(vps_id)
    try: status=container_for(v).status
    except Exception: status="Unavailable"
    return render_template("vps.html",v=v,status=status)

@app.route("/admin")
@login_required
def admin():
    admin_only()
    stats=host_stats()
    return render_template("admin.html",users=User.query.order_by(User.id.desc()).all(),
                           vps=VPS.query.order_by(VPS.id.desc()).all(),stats=stats)

@app.route("/admin/create-vps",methods=["POST"])
@login_required
def create_vps():
    admin_only()
    if not dock: flash("Docker daemon is not available to MPanel.","error"); return redirect(url_for("admin"))
    try:
        owner=db.get_or_404(User,int(request.form["owner_id"]))
        name=re.sub(r"[^a-z0-9-]","-",request.form["name"].lower()).strip("-")[:45]
        ram=int(request.form["ram"]); disk=int(request.form["disk"]); cpu=int(request.form["cpu"])
        if not name or VPS.query.filter_by(name=name).first(): raise ValueError("Name is invalid or already used.")
        if len(owner.vps_list)>=50: raise ValueError("This account already has 50 VPS.")
        if ram<256 or ram>65536 or disk<1 or disk>500 or cpu<1 or cpu>16: raise ValueError("Resource values are outside allowed limits.")
        # Docker container is an isolated container, not a full virtual machine.
        container=dock.containers.run("ubuntu:24.04",command="bash -lc 'apt-get update -qq && apt-get install -y -qq openssh-server curl ca-certificates bash >/dev/null 2>&1; mkdir -p /run/sshd; exec /usr/sbin/sshd -D'",
             name="mpanel-"+name,detach=True,mem_limit=f"{ram}m",nano_cpus=cpu*1_000_000_000,
             storage_opt={"size":f"{disk}G"},init=True,restart_policy={"Name":"unless-stopped"},
             labels={"mpanel.owner":str(owner.id),"mpanel.managed":"true"},
             security_opt=["no-new-privileges:true"],cap_drop=["ALL"],cap_add=["CHOWN","SETUID","SETGID","NET_BIND_SERVICE"],
             ports={"22/tcp":None})
        v=VPS(name=name,owner_id=owner.id,container_id=container.id,ram_mb=ram,disk_gb=disk,cpu_count=cpu,status="Running")
        db.session.add(v); db.session.commit()
        flash("Container VPS created and assigned. SSH port is dynamically mapped; see details.","success")
    except Exception as e:
        db.session.rollback(); flash("Could not create VPS: "+str(e)[:220],"error")
    return redirect(url_for("admin"))

@app.route("/admin/settings",methods=["POST"])
@login_required
def settings():
    admin_only(); name=request.form.get("site_name","MPanel").strip()[:60] or "MPanel"
    x=db.session.get(Setting,"site_name")
    if x:x.value=name
    else:db.session.add(Setting(key="site_name",value=name))
    db.session.commit(); flash("Site name updated.","success"); return redirect(url_for("admin"))

@app.route("/vps/<int:vps_id>/action/<action>",methods=["POST"])
@login_required
def vps_action(vps_id,action):
    v=owned_vps(vps_id)
    try:
        c=container_for(v)
        if action=="start": c.start()
        elif action=="stop": c.stop(timeout=10)
        elif action=="restart": c.restart(timeout=10)
        else: abort(400)
        flash("Container "+action+" command sent.","success")
    except Exception as e: flash("Action failed: "+str(e)[:180],"error")
    return redirect(url_for("vps_detail",vps_id=v.id))

@app.route("/vps/<int:vps_id>/sshx",methods=["POST"])
@login_required
def create_sshx(vps_id):
    v=owned_vps(vps_id)
    try:
        c=container_for(v)
        if c.status!="running": c.start()
        # SSHX creates a shareable collaborative terminal URL. Only run on explicit owner click.
        cmd="sh -lc 'command -v curl >/dev/null || (apt-get update -qq && apt-get install -y -qq curl ca-certificates); curl -sSf https://sshx.io/get | sh; nohup sshx > /tmp/mpanel-sshx.log 2>&1 &'"
        c.exec_run(cmd,detach=True,user="root")
        url=""
        for _ in range(20):
            time.sleep(1)
            result=c.exec_run("sh -lc \"grep -Eo 'https://sshx.io/s/[^ ]+' /tmp/mpanel-sshx.log | tail -1\"")
            url=result.output.decode(errors="ignore").strip()
            if url: break
        if not url: raise RuntimeError("SSHX link not detected yet. Open terminal and check /tmp/mpanel-sshx.log.")
        v.sshx_url=url; db.session.commit()
        flash("SSHX session created. Anyone with this link may access the shared terminal; share carefully.","success")
    except Exception as e: flash("SSHX creation failed: "+str(e)[:220],"error")
    return redirect(url_for("vps_detail",vps_id=v.id))

@socketio.on("terminal_command")
def terminal_command(data):
    if not current_user.is_authenticated: emit("terminal_output",{"text":"Authentication required."}); return
    try:
        v=owned_vps(int(data.get("vps_id")))
        command=str(data.get("command","")).strip()
        if not command or len(command)>2000: return
        c=container_for(v)
        if c.status!="running": emit("terminal_output",{"text":"Container is stopped."}); return
        # Commands run only inside the user's own container, never on the MPanel host.
        result=c.exec_run(["/bin/bash","-lc",command],demux=True,stdout=True,stderr=True)
        out,err=result.output or (b"",b"")
        emit("terminal_output",{"text":(out or b"").decode(errors="replace")+(err or b"").decode(errors="replace") or f"Command exited with code {result.exit_code}\n"})
    except Exception as e: emit("terminal_output",{"text":"Terminal error: "+str(e)[:250]})

with app.app_context(): db.create_all()

if __name__=="__main__": socketio.run(app,host="0.0.0.0",port=int(os.getenv("PORT","3002")))
