# Arachne Layer 1 Installation Guide (Ubuntu)

This document establishes the initial protected foundation for Arachne:

- **Layer 3 agent:** runs as unprivileged user `arachne`
- **Hard limits:** 4 CPU cores, 8 GB RAM, 500 GB external-drive storage
- **Kernel:** separate protected LLM gateway, credential holder, budget ledger, and audit logger
- **LLM budget:** enforced by the kernel before calls are made
- **External storage:** mounted at `/media/jrising/common`

Layer 1 and the kernel must never be writable by the `arachne` user.

---

## 0. Prerequisites

Assume:

- Ubuntu with `systemd` and cgroup v2;
- external disk mounted at `/media/jrising/common`;
- external filesystem is preferably `ext4`, XFS, or btrfs;
- the external drive has at least 500 GB available.

Check cgroup v2:

```bash
stat -fc %T /sys/fs/cgroup
```

Expected result:

```text
cgroup2fs
```

Check the external drive:

```bash
findmnt -no SOURCE,FSTYPE,OPTIONS /media/jrising/common
```

Avoid FAT/exFAT for the agent workspace, since Unix ownership and permission enforcement are inadequate.

---

## 1. Configure a stable external-drive mount

Find the drive partition UUID:

```bash
sudo blkid
```

Add an entry to `/etc/fstab`, replacing the UUID and filesystem type:

```fstab
UUID=YOUR-UUID /media/jrising/common ext4 defaults,nosuid,nodev,nofail,x-systemd.automount 0 2
```

Then validate it:

```bash
sudo systemctl daemon-reload
sudo mount -a
findmnt /media/jrising/common
```

`nofail` permits the computer to boot without the drive. The Arachne agent itself will not start unless its workspace is mounted.

---

## 2. Create system identities

```bash
sudo adduser --disabled-password --gecos "" arachne
sudo adduser --system --group --home /var/lib/arachne-kernel arachne-kernel

sudo groupadd --system arachne-llm
sudo usermod -aG arachne-llm arachne
```

Do **not** add `arachne` to `sudo`, `docker`, `lxd`, `libvirt`, or comparable privileged groups.

---

## 3. Create protected and agent-writable directories

```bash
# Protected Layer 1 program installation
sudo install -d -o root -g root -m 0755 /opt/arachne-foundation

# Protected kernel configuration, state, credentials, logs, accounting
sudo install -d -o root -g arachne-kernel -m 0750 /etc/arachne-kernel
sudo install -d -o arachne-kernel -g arachne-kernel -m 0700 /var/lib/arachne-kernel

# Runtime Unix socket directory
sudo install -d -o root -g arachne-llm -m 0750 /run/arachne-kernel

# External-drive workspace
sudo install -d -o arachne -g arachne -m 0700 \
  /media/jrising/common/arachne/layer3/{home,work,state}

# External-drive protected archives and large artifacts
sudo install -d -o root -g root -m 0750 \
  /media/jrising/common/arachne/{artifacts,audit-archive,foundation-source}
```

The agent may write only below:

```text
/media/jrising/common/arachne/layer3/
```

Keep protected live accounting and audit logs in `/var/lib/arachne-kernel`, on the local disk, so a full or disconnected external disk cannot disable budget enforcement or logging.

---

## 4. Enforce the 500 GB storage limit

### Preferred: dedicated 500 GB partition

The cleanest solution is a dedicated 500 GB partition on the external drive mounted at:

```text
/media/jrising/common/arachne
```

This makes exceeding the allocation physically impossible without administrator intervention.

### Alternative: project quotas

If `/media/jrising/common` must be shared, configure an ext4 or XFS project quota limiting:

```text
/media/jrising/common/arachne/layer3
```

to 500 GB.

Do not regard a directory alone as a storage limit. It does not prevent the agent from filling the containing filesystem.

---

## 5. Install the Layer 3 systemd service

Create `/etc/systemd/system/arachne-agent.service`:

```ini
[Unit]
Description=Arachne Layer 3 autonomous agent
Wants=network-online.target
After=network-online.target
RequiresMountsFor=/media/jrising/common/arachne/layer3

[Service]
Type=oneshot
User=arachne
Group=arachne
WorkingDirectory=/media/jrising/common/arachne/layer3/home/arachne
ExecStart=/media/jrising/common/arachne/layer3/home/venv/bin/python /media/jrising/common/arachne/layer3/home/arachne/main.py

Restart=on-failure
RestartSec=30
KillMode=control-group
TimeoutStartSec=10min

# Hard compute limits
CPUQuota=400%
MemoryHigh=7G
MemoryMax=8G
TasksMax=512

# Process and filesystem containment
NoNewPrivileges=yes
PrivateTmp=yes
ProtectSystem=strict
ProtectHome=no
ReadWritePaths=/media/jrising/common/arachne/layer3
RestrictSUIDSGID=yes
RestrictRealtime=yes
LockPersonality=yes
ProtectKernelTunables=yes
ProtectKernelModules=yes
ProtectControlGroups=yes
ProtectClock=yes
RestrictNamespaces=yes

[Install]
WantedBy=multi-user.target
```

`CPUQuota=400%` permits up to four fully utilized logical CPU cores. If you instead want to pin the process to particular cores, add, for example:

```ini
CPUAffinity=0 1 2 3
```

Enable the service only after `main.py` exists:

```bash
sudo systemctl daemon-reload
sudo systemctl enable arachne-agent.service
```

Inspect resource enforcement:

```bash
systemctl show arachne-agent \
  -p CPUQuotaPerSecUSec -p MemoryMax -p MemoryCurrent -p TasksCurrent
```

You will also need `/etc/systemd/system/arachne-agent.timer`:
```
[Unit]
Description=Run Arachne autonomous task regularly

[Timer]
OnBootSec=1min
OnUnitInactiveSec=1min
AccuracySec=1s
Unit=arachne-agent.service

[Install]
WantedBy=timers.target
```

---

## 6. Install the protected kernel socket

Create `/etc/systemd/system/arachne-kernel.socket`:

```ini
[Unit]
Description=Arachne Kernel LLM Socket

[Socket]
ListenStream=/run/arachne-kernel/llm.sock
SocketUser=arachne-kernel
SocketGroup=arachne-llm
SocketMode=0660
RemoveOnStop=true

[Install]
WantedBy=sockets.target
```

Create `/etc/systemd/system/arachne-kernel.service`:

```ini
[Unit]
Description=Arachne protected LLM kernel
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=arachne-kernel
Group=arachne-kernel
SupplementaryGroups=arachne-llm
WorkingDirectory=/opt/arachne-foundation

EnvironmentFile=/etc/arachne-kernel/secrets.env
ExecStart=/usr/bin/python3 /opt/arachne-foundation/kernel.py

Restart=on-failure
RestartSec=5

NoNewPrivileges=true
PrivateTmp=true
ProtectSystem=strict
ProtectHome=true
ReadWritePaths=/var/lib/arachne-kernel /run/arachne-kernel

RuntimeDirectory=arachne-kernel
RuntimeDirectoryMode=0750
UMask=0027

[Install]
WantedBy=multi-user.target
```

Enable socket activation:

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now arachne-kernel.socket
```

Check it:

```bash
sudo systemctl status arachne-kernel.socket
ls -l /run/arachne-kernel/llm.sock
```

The socket should be owned by `arachne-kernel:arachne-llm`, with mode `0660`.

Create the dashboard group:
```bash
sudo groupadd --system arachne-dashboard
```

Add the Flask user:
```bash
sudo usermod -aG arachne-dashboard arachne
```

---

## 7. Store LLM credentials securely

Create `/etc/arachne-kernel/secrets.env`:

```ini
OPENAI_API_KEY=replace-with-real-key
```

Protect it:

```bash
sudo chown root:arachne-kernel /etc/arachne-kernel/secrets.env
sudo chmod 0640 /etc/arachne-kernel/secrets.env
```

The Layer 3 agent must never receive provider credentials as environment variables, files, repository configuration, or logs.

---

## 8. Kernel responsibilities

The minimal kernel.py script can be used initially, which always uses gemini-3.6-flash.

`/opt/arachne-foundation/kernel.py` should be root-owned and not writable by `arachne`:

```bash
sudo chown root:root /opt/arachne-foundation/kernel.py
sudo chmod 0755 /opt/arachne-foundation/kernel.py
```

It should expose only a small JSON-over-Unix-socket protocol, for example:

```json
{
  "request_id": "uuid",
  "purpose": "task-planning",
  "messages": [{"role": "user", "content": "…"}],
  "max_output_tokens": 800
}
```

The kernel must:

1. Verify the client process identity via `SO_PEERCRED`; accept only `arachne`.
2. Enforce permitted models, request size, context size, and output-token limits.
3. Calculate a conservative maximum cost before each provider request.
4. Create a budget reservation in a local SQLite transaction.
5. Refuse requests that could exceed the UTC monthly $20 budget.
6. Call the provider using credentials available only to the kernel.
7. Reconcile actual usage and retain conservative charges when usage is uncertain.
8. Append a hash-chained audit event to protected storage.
9. Deny the request if auditing, accounting, pricing data, or reconciliation fails.

All budget ledger and active audit state belongs under:

```text
/var/lib/arachne-kernel/
```

For example:

```text
/var/lib/arachne-kernel/budget.sqlite
/var/lib/arachne-kernel/audit.jsonl
/var/lib/arachne-kernel/audit-chain-state.json
```

sudo -u arachne python3 - <<'PY'
import json, socket, uuid
s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
s.connect("/run/arachne-kernel/llm.sock")
s.sendall((json.dumps({
    "request_id": str(uuid.uuid4()),
    "purpose": "kernel-installation-test",
    "messages": [{"role": "user", "content": "Reply with exactly: kernel working"}],
    "max_output_tokens": 200
}) + "\n").encode())
print(s.recv(65536).decode())
PY

---

## 9. Collect git repository

## 10. Final safety checks

Confirm the agent cannot read kernel secrets:

```bash
sudo -u arachne cat /etc/arachne-kernel/secrets.env
```

This should fail with `Permission denied`.

Confirm its writable paths:

```bash
sudo -u arachne touch /media/jrising/common/arachne/layer3/state/test
sudo -u arachne touch /opt/arachne-foundation/test
```

The first should succeed; the second must fail.

Confirm service hardening:

```bash
systemd-analyze security arachne-agent.service
systemd-analyze security arachne-kernel.service
```

Finally, start the agent once its code is present:

```bash
sudo systemctl start arachne-agent.service
sudo journalctl -u arachne-agent.service -f
```

This establishes a useful first trust boundary: the autonomous process has substantial working freedom inside its allocated workspace, while the kernel independently retains resource control, credential custody, budget enforcement, and audit authority.
