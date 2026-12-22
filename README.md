# MPanel KVM Edition — SSHX + Modern UI

A Flask/libvirt starter panel for provisioning Ubuntu 24.04 KVM guests on a shared public IPv4 using per-VM SSH port forwarding.

## Features
- Admin-created customer accounts and VM provisioning.
- Customer isolation: users only see their assigned VMs; administrators can manage all VMs.
- Start, shutdown, reboot and delete VM actions.
- Modern responsive dark dashboard, customer directory, resource cards and refreshed login page.
- Per-VM Ed25519 SSH keys and cloud-init provisioning.
- **SSHX Web Terminal:** customer/admin can explicitly start a session for a running VM; first use installs the official SSHX CLI inside that guest, captures the actual generated URL, displays Copy/Stop controls, and stops the session on VM shutdown/reboot/delete.
- SSHX link is a bearer credential: anyone possessing it can join the shared terminal. Do not publish it. SSHX uses its hosted service; self-hosting is not currently supported by the upstream project.

## Requirements
- Dedicated Ubuntu 24.04 host with root access, systemd, working `/dev/kvm`, nested virtualization, libvirt/QEMU, and sufficient resources.
- Provider firewall: TCP 3002 and TCP 2200–2999 for the initial direct-access setup.
- Guest outbound internet access for cloud-init and first-time SSHX installation.

## Install
```bash
unzip MPanel-KVM-Updated-SSHX-GUI.zip
cd MPanel-KVM
sudo bash install.sh
```
Installer asks for administrator details, panel name, and public IPv4. Open `http://PUBLIC-IP:3002` for initial testing. For public use, configure HTTPS/reverse proxy and restrict network access appropriately.

## SSHX flow
1. Start a VM and wait for Ubuntu/cloud-init/SSH to become ready.
2. Click **Start SSHX** on that VM's card.
3. MPanel installs SSHX in the guest if needed, starts a PTY-backed process, and saves the real URL returned by SSHX.
4. Use **Copy** to copy the URL. Anyone with it can access the shared terminal.
5. Click **Stop SSHX session** to terminate the guest session. VM shutdown, reboot, and deletion also clear the saved link and attempt to stop the session.

SSHX documentation: https://github.com/ekzhang/sshx

## Important security and limitations
- This is an MVP/starter, not a production-ready commercial hosting panel.
- The existing installer runs the Flask/Gunicorn web process as root because the app invokes libvirt, qemu and iptables. This is a major security risk for a multi-tenant public service. Move privileged operations to a narrowly scoped helper and complete an independent security review before hosting real customers.
- SSHX links are bearer access credentials. Anyone with a link can access the terminal while the session is alive. Protect the database and backups; links are stored in the VM table for the owner/admin dashboard.
- SSHX is a third-party hosted service. Upstream currently does not support self-hosting. Review its privacy and security model before use.
- The SSHX process lifecycle and URL capture are best-effort guest-side orchestration. Test on a disposable VM first; different guest images or shell environments may require adjustments.
- This starter does not include billing, snapshots, backups, 2FA, audit logs, quota enforcement at hypervisor level, or durable firewall reconciliation after host reboot.
- VM deletion permanently removes its disk. Back up first.
- KVM passthrough on a VPS does not guarantee nested virtualization is usable; provider restrictions can still prevent VM creation.

## Troubleshooting
```bash
systemctl status mpanel --no-pager
journalctl -u mpanel -n 100 --no-pager
virsh list --all
virsh net-list --all
ls -l /dev/kvm
```
