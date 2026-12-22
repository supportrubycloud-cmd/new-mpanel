# MPanel — Docker edition

This repository is a starter VPS/container management panel for a Docker-capable Ubuntu host.

## Install
```bash
git clone https://github.com/YOUR_ACCOUNT/MPanel-VPS-Management.git
cd MPanel-VPS-Management
sudo bash install.sh
```
Installer creates the first admin account and starts MPanel on TCP 3002.

## Features
- Signup/login and password hashing
- Admin user list/search and site-name setting
- Admin creates Ubuntu 24.04 containers and assigns them to users
- Per-container RAM, CPU and storage limit requests
- Owner-only command runner inside the assigned container
- Explicit-click SSHX session creation, URL display and copy
- Start/stop/restart container controls

## Docker prerequisite
This must run on a Docker host where the Docker daemon is available. Check:
```bash
docker info
```
The web app uses the Docker API and creates containers. If MPanel itself is deployed inside a Docker container, the Docker socket must be deliberately provided by the host administrator. Do not expose the Docker socket to an untrusted app or public users.

## SSHX
The Create SSHX button runs the official Linux installer and launches an SSHX client inside that customer's assigned container. Official upstream install command: `curl -sSf https://sshx.io/get | sh`.
SSHX links are bearer links: anyone possessing a link may be able to join the shared terminal. Share only with trusted people. Revoke a session by stopping its SSHX process/container or recreating the container.

## Important limitations and security
- Docker containers are **not full KVM virtual machines**. They share the host kernel. This edition does not provide KVM guests.
- The terminal is a per-command runner, not a full interactive PTY terminal. Interactive programs such as editors, `top`, or `tmux` are not supported in this MVP.
- Docker socket access is effectively host-root. This app is a development MVP and must not be exposed to the public internet as-is.
- Before production: add CSRF protection, rate limits, HTTPS, audit logs, strict resource quotas, persistent volume quotas, guest SSH key provisioning, network isolation, terminal PTY proxy, and a privilege-separated Docker controller.
- The SSHX share URL is stored in the database. Protect the database and never publish the URL in logs/screenshots.
- This version does not automatically create public SSH port forwarding or assign public IPs.
