# tunnel-keeper — SSH port forwarding supervisor for TarelGo AIA

**Version:** 1.0.1 · **License:** MIT · **Author:** TarelGo

Official TarelGo Development plugin for [TarelGo AIA](https://github.com/TarelGo/tarelgo-aia).

The **domain-free way to reach admin panels that live on plain ports**. Nest 1.1
already ships *port mode* (every instance admin panel is its own PORT — 8001-8099
on one local IP of the VPS — explicitly designed for SSH tunnels, no domains, no
subdomains, no reverse proxy). Tunnel Keeper turns that manual
`ssh -L 8001:127.0.0.1:8001 user@vps` into a **managed setting**: configured once
in the panel, kept up by a supervisor, journaled, verified with real TCP probes,
and reachable from the browser with one-click open links.

Ships **disabled** — enable from **Settings -> Plugins**, then run the sidecar
panel (`tunnel_board.py`) and add your first tunnel.

## The model — one owner, one deck, no races

```
   admin browser ──► tunnel_board.py (sidecar, 127.0.0.1:8750, token)
                          │  writes ops rows / reads state
                          ▼
                 data/plugins/tunnel-keeper/tunnels.db   ◄── ONE SQLite deck (fs jail)
                          ▲  drains ops, spawns/stops, reconciles
   AIA kernel ───► tunnel-keeper plugin (supervisor daemon thread)
                          │  ONE owner of ssh children (argv LIST, no shell)
                          ▼
                 ssh -N -L 127.0.0.1:8001:127.0.0.1:8001 ... user@vps
```

- The plugin's supervisor thread inside the kernel process is the **ONLY spawner**.
  Trees (`tunnel_up`...) act in-process; the panel (a separate process) only
  writes `ops` rows — the supervisor drains and executes them.
- The sidecar imports `plugin.py` itself: **one contract** (validators, argv
  builder, snapshot codec) shared by the action layer, the panel and the tests —
  the same single-source-of-truth move as the task-composer board.
- After a hard kernel kill on Windows, surviving ssh children are **adopted by
  pid** on the next start instead of double-spawning over the same local port.

## Actions

| Action | What it does |
| --- | --- |
| `tunnel_list` | every tunnel with mappings and live status; `params.json=true` → machine JSON in `detail` |
| `tunnel_add` | name + ssh host/port/user + identity key + `mappings: [{local_port, remote_host, remote_port, label, open_path}]` |
| `tunnel_edit` | partial edit by id/name; `mappings` replaces the whole list |
| `tunnel_remove` | delete (double-confirm `confirm='DELETE'`) |
| `tunnel_up` | start now; `{persist: true}` also flips `auto_up` |
| `tunnel_down` | stop the ssh child |
| `tunnel_restart` | down + up in one node |
| `tunnel_status` | stopped / starting / up / failed / waiting per tunnel, pid, restarts, last error |
| `tunnel_check` | REAL TCP probe of every local end (2 s) — "up" becomes a fact |
| `tunnel_command` | the exact copy-paste ssh command (phone, another machine) |
| `tunnel_export` | snapshot of the address book into the fs-jail `exports/` (no secrets inside) |
| `tunnel_import` | restore from snapshot (`merge`/`replace`, `confirm='IMPORT'`) — same gates as `tunnel_add` |

## Security posture

- **argv barrier** (the Nest 1.1 discipline, the fix for CodeQL
  `py/command-line-injection`): every value that reaches an ssh argv passes a
  strict fullmatch gate — `_gate_host` (DNS name / IPv4 / bare IPv6 literal),
  `_gate_port` (digits, range), `_gate_user`, `_gate_identity` (control chars
  refused), and the COMPOSED strings (`user@host`, the `-L`
  `bind:lp:rh:rp` spec) are gated again. ssh is spawned as an argv **list**,
  never through a shell.
- **Key auth only**: `-o BatchMode=yes` — a missing/broken key fails loudly
  instead of hanging on a password prompt; **no password ever enters the deck**.
- `-o ExitOnForwardFailure=yes`: a refused local bind or a dead forward is a
  FAILED tunnel, not a half-up process pretending otherwise.
- `-o StrictHostKeyChecking=accept-new`: first contact pins the host key (TOFU);
  a later MITM attempt fails the tunnel loudly instead of silently trusting it.
- **Remote end loopback-only by default** (`allow_remote_any=0`): forwards point
  at `127.0.0.1` of the remote server (where admin panels live); anything else
  is refused by the gate.
- The panel binds `127.0.0.1`, requires a token (auto-generated to
  `board-token.txt`, 32 url-safe bytes) on every `/api/*` call, caps bodies at
  256 KB, and is pure stdlib (no new dependencies).
- Every transition lands in the flat grep-first journal
  (`ts tunnel op actor detail`) and the `custom.tunnel.up/down/failed/denied`
  event families; `bind_local=0.0.0.0` (LAN exposure) is journaled as a warning
  every time it is used.

## Resilience

- `auto_up` tunnels: the supervisor reconciles every `check_interval_sec`
  (default 15), restarts crashed children with a fixed backoff up to
  `max_restarts` (default 3), then marks `failed` and waits for a human —
  **silence never heals a broken key**.
- Manual `tunnel_up` starts the tunnel for the current session; it survives an
  AIA restart only with `auto_up=1`.
- Adoption: state rows with a live pid but no live child handle are re-adopted
  (Windows children survive a killed parent); `tunnel_down` terminates adopted
  processes properly (TerminateProcess on Windows, SIGTERM on POSIX).

## The sidecar panel

```bash
python3 plugins/tunnel-keeper/tunnel_board.py serve \
    --data-dir data/plugins/tunnel-keeper --port 8750
```

- Dark single-page UI: tunnel table with status dots, Up/Down/Restart/Check
  buttons, add/edit dialog with port-mapping rows, one-click **open links**
  (`http://127.0.0.1:8001/<panel-path>/`) built from each mapping's `open_path`,
  live last-error display, summary counters. Token asked once, kept in
  localStorage. Bilingual labels (EN headers, RU hints).
- Shows a supervisor hint: ops are executed by the kernel — run AIA first.

## Windows 10 (the offline bundle)

The TarelGo AIA Windows bundle ships `START-AIA.bat` (the kernel) and
`START-TUNNELS-PANEL.bat` (this panel) — Windows 10 1809+ includes the OpenSSH
client at `C:\Windows\System32\OpenSSH\ssh.exe`, which the plugin auto-detects
when config `ssh_binary` is empty. Generate a key once
(`ssh-keygen -t ed25519`), put the public key into the VPS `authorized_keys`,
and every admin panel of the Nest becomes a localhost link.

## Config (admin-editable on the Plugins page)

| Key | Default | Meaning |
| --- | --- | --- |
| `ssh_binary` | *(auto)* | path to ssh; empty = `shutil.which` + the Windows 10 OpenSSH dir |
| `supervisor_enabled` | `1` | 0 = manual only, no background thread |
| `check_interval_sec` | `15` | reconcile cadence (5-600) |
| `ops_poll_sec` | `1.0` | how fast panel ops are picked up (0.2-10) |
| `bind_local` | `127.0.0.1` | local bind IP of the forwards (`0.0.0.0` = LAN, warned) |
| `allow_remote_any` | `0` | 1 = allow remote ends beyond the remote loopback |
| `max_tunnels` | `20` | tunnel cap (1-100) |
| `max_mappings` | `10` | mappings per tunnel (1-25) |
| `restart_backoff_sec` | `30` | pause before an auto-restart |
| `max_restarts` | `3` | consecutive auto-restarts before `failed` |

## Trail examples

Night patrol: every tunnel checked, failures announced

```json
[{"act": "tunnel_check", "params": {"all": "1"}},
 {"act": "condition", "params": {"if_false": "halt"}},
 {"act": "notify_admin", "params": {"message": "tunnels: {text}"}}]
```

Morning recall — print the open links for the Nest panels:

```json
[{"act": "tunnel_list", "params": {"json": "1"}},
 {"act": "notify_admin", "params": {"message": "admin links: {text}"}}]
```

## The seven words

Tunnel Keeper speaks one new word: **portal** — a local port that IS a remote
admin panel. Everything else (pride, trail, patrol, NULL1, temple, nest) is
untouched.
