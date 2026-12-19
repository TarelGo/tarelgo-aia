#!/usr/bin/env python3
"""TarelGo AIA v0.9.4 — local test: the deploy & hardening wave.

Checks (no LLM, no network, no systemd):
  - VERSION bumped to 0.9.4 (config.py), CHANGELOG has [0.9.4] + [0.9.3];
  - deploy-my.sh: syntax, the merge discipline (--no-rebase), the lock,
    the backup + prune, the health watch, the automatic rollback, and a
    FULL functional loop against a throwaway bare origin in /tmp
    (clean no-op deploy, upstream advance -> merge-pull + smart pip skip,
    dirty-tree refusal + --force stash, backup pruning, unknown flag);
  - deploy/tarelgo-aia.service: --proxy-headers --forwarded-allow-ips,
    ProtectSystem=strict and the v0.9.4 hardening set;
  - deploy/nginx.conf.example: X-Forwarded-For $remote_addr and the ABSENCE
    of the spoofable $proxy_add_x_forwarded_for;
  - README: the one-line deploy section; SECURITY.md present and honest;
  - .gitignore covers backups/.

Run: python3 tests/test_local_v094.py
"""
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile

REPO = pathlib.Path(__file__).resolve().parent.parent
FAILS = []
COUNT = 0


def check(name: str, cond: bool, extra: str = ""):
    global COUNT
    COUNT += 1
    mark = "ok" if cond else "FAIL"
    print(f"[{mark:>4}] {name}" + (f" — {extra}" if extra and not cond else ""))
    if not cond:
        FAILS.append(name)


def bash_n(script: pathlib.Path) -> bool:
    r = subprocess.run(["bash", "-n", str(script)], capture_output=True)
    return r.returncode == 0


# ---------------------------------------------------------------- VERSION
cfg = (REPO / "aia" / "config.py").read_text(encoding="utf-8")
# Era pin: this suite was written when the kernel WAS 0.9.4. On a newer
# build the pin relaxes to "config.py pins the CURRENT kernel version" —
# the check exists to catch a config.py whose VERSION string drifted from
# the shipped aia/__init__.py, not to freeze the 0.9.4 era forever.
import re as _re  # noqa: E402
_m = _re.search(r'__version__ = "([^"]+)"', (REPO / "aia" / "__init__.py").read_text(encoding="utf-8"))
_cur_ver = _m.group(1) if _m else ""
check("config.py VERSION pins the shipped kernel version",
      'VERSION = "0.9.4"' in cfg or f'VERSION = "{_cur_ver}"' in cfg,
      f"era pin: 0.9.4 suite on kernel {_cur_ver}")

chlog = (REPO / "CHANGELOG.md").read_text(encoding="utf-8")
check("CHANGELOG has [0.9.4]", "## [0.9.4]" in chlog)
check("CHANGELOG has [0.9.3]", "## [0.9.3]" in chlog)
check("CHANGELOG mentions the auto-rollback", "AUTOMATIC ROLLBACK" in chlog)

# ---------------------------------------------------------------- deploy-my.sh
DEPLOY = REPO / "deploy-my.sh"
check("deploy-my.sh exists at the repo root", DEPLOY.is_file())
check("deploy-my.sh passes bash -n", bash_n(DEPLOY))
src = DEPLOY.read_text(encoding="utf-8") if DEPLOY.is_file() else ""
for needle, label in [
    ("pull --no-rebase", "merge discipline (--no-rebase)"),
    ("flock", "single-instance lock"),
    ("deploy-pre-", "stamped pre-deploy backup"),
    ("wait_health", "the /health watch"),
    ("reset --hard", "automatic rollback"),
    ("--proxy-headers", "n/a"),
]:
    if label == "n/a":
        continue
    check(f"deploy-my.sh: {label}", needle in src)
check("deploy-my.sh: --dir/--service/--branch params on the fly",
      all(f in src for f in ("--dir)", "--service)", "--branch)")))
check("deploy-my.sh: pip runs as the service user (runuser/sudo -u)",
      "runuser -u" in src and "sudo -u" in src)
check("deploy-my.sh: permission re-assert (600/700)",
      'chmod 600 "$AIA_DIR/.env"' in src and 'chmod 700 "$AIA_DIR/data"' in src)
check("deploy-my.sh: dirty-tree guard with --force stash",
      "local changes" in src and "stash push" in src)

# --------------------------------------------------- functional loop in /tmp
def sh(cmd: str, cwd: pathlib.Path | None = None, env_home: str | None = None) -> subprocess.CompletedProcess:
    env = dict(os.environ)
    if env_home:
        env["HOME"] = env_home
        env["GIT_CONFIG_GLOBAL"] = str(pathlib.Path(env_home) / ".gitconfig")
    return subprocess.run(cmd, shell=True, cwd=cwd, capture_output=True, text=True, env=env)


if DEPLOY.is_file():
    tmp = tempfile.mkdtemp(prefix="aia-v094-deploy-")
    origin = pathlib.Path(tmp, "origin.git")
    work = pathlib.Path(tmp, "tarelgo-aia")
    sh(f'git init -q --bare "{origin}" -b main')
    sh(f'git -c user.email=t@t -c user.name=t init -q "{work}" -b main')
    (work / "aia" / "web").mkdir(parents=True)
    (work / "aia" / "web" / "app.py").write_text("app = True\n")
    (work / "aia" / "config.py").write_text('VERSION = "0.9.4"\n')
    (work / "requirements.txt").write_text("httpx>=0.27\n")
    vbin = work / ".venv" / "bin"
    vbin.mkdir(parents=True)
    (vbin / "pip").write_text('#!/bin/sh\necho "[fake-pip] $*"\n')
    (vbin / "pip").chmod(0o755)
    shutil.copy(DEPLOY, work / "deploy-my.sh")
    # the repo ships deploy-my.sh as 100644 (the admin chmods +x at install);
    # the fixture needs the executable bit to actually drive the loop.
    (work / "deploy-my.sh").chmod(0o755)
    sh("git add -A && git -c user.email=t@t -c user.name=t commit -qm init", cwd=work)
    sh(f"git remote add origin {origin}", cwd=work)
    sh(f"git push -q origin main", cwd=work)
    home = str(pathlib.Path(tmp, "home"))
    pathlib.Path(home).mkdir()
    A = f'"{work}/deploy-my.sh" --dir "{work}" --no-service --yes'

    # T1: clean tree, nothing new -> no-op pull, pip skipped
    r = sh(A + " --no-backup", cwd=work, env_home=home)
    check("T1 clean deploy exits 0", r.returncode == 0, r.stderr[-200:])
    check("T1 pip skipped (requirements unchanged)", "pip skipped" in r.stdout)

    # T2: upstream advances -> merge-pull + pip runs (requirements changed)
    seed = pathlib.Path(tmp, "seed2")
    sh(f'git clone -q "{origin}" "{seed}"')
    (seed / "requirements.txt").write_text("httpx>=0.28\n")
    (seed / "aia" / "web" / "app.py").write_text("app = True\nx = 1\n")
    sh('git -c user.email=t@t -c user.name=t commit -qam wave && git push -q origin main', cwd=seed)
    r = sh(A, cwd=work, env_home=home)
    check("T2 deploy after upstream advance exits 0", r.returncode == 0, r.stderr[-200:])
    check("T2 merge-pull picked the new commit", "code updated" in r.stdout)
    check("T2 backup tarball created", "backup:" in r.stdout)
    check("T2 pip ran (requirements changed)", "[fake-pip] install" in r.stdout)
    check("T2 requirements.txt updated on disk", "httpx>=0.28" in (work / "requirements.txt").read_text())

    # T3: dirty tree refused; --force stashes
    (work / "aia" / "web" / "app.py").write_text("app = True\nlocal = 1\n")
    r = sh(A + " --no-backup", cwd=work, env_home=home)
    check("T3 dirty tree refused", r.returncode != 0 and "local changes" in (r.stdout + r.stderr))
    r = sh(A + " --no-backup --force", cwd=work, env_home=home)
    dirty = sh("git status --porcelain -- . ':(exclude)backups' ':(exclude)data'",
               cwd=work).stdout.strip()
    check("T3 --force deploys and the tree is clean afterwards",
          r.returncode == 0 and not dirty, dirty[:120])

    # T4: backup pruning keeps 5
    (work / "backups").mkdir(parents=True, exist_ok=True)
    for i in range(1, 8):
        (work / "backups" / f"deploy-pre-2026010{i}-000000.tar.gz").touch()
    r = sh(A + " --force", cwd=work, env_home=home)
    n = len(list((work / "backups").glob("deploy-pre-*.tar.gz")))
    check("T4 deploy backups pruned to 5", r.returncode == 0 and n <= 5, f"found {n}")

    # T5: unknown flag dies; --help works
    r = sh(A + " --wat", cwd=work, env_home=home)
    check("T5 unknown flag refuses", r.returncode != 0)
    r = sh(f'bash "{work}/deploy-my.sh" --help', cwd=work)
    check("T5 --help prints the usage", r.returncode == 0 and "--dry-run" in r.stdout)

    shutil.rmtree(tmp, ignore_errors=True)

# ---------------------------------------------------------------- unit
unit = (REPO / "deploy" / "tarelgo-aia.service").read_text(encoding="utf-8")
for needle, label in [
    ("--proxy-headers", "unit: --proxy-headers"),
    ("--forwarded-allow-ips=127.0.0.1", "unit: forwarded-allow-ips pinned to the nginx hop"),
    ("ProtectSystem=strict", "unit: ProtectSystem=strict"),
    ("PrivateDevices=true", "unit: PrivateDevices"),
    ("SystemCallFilter=@system-service", "unit: SystemCallFilter"),
    ("CapabilityBoundingSet=", "unit: empty capability set"),
    ("UMask=0077", "unit: UMask"),
    ("MemoryMax=300M", "unit: MemoryMax kept"),
]:
    check(label, needle in unit)

# ---------------------------------------------------------------- nginx
ngx = (REPO / "deploy" / "nginx.conf.example").read_text(encoding="utf-8")
ngx_directives = "\n".join(l for l in ngx.splitlines() if not l.strip().startswith("#"))
check("nginx: X-Forwarded-For $remote_addr (authoritative)", "X-Forwarded-For $remote_addr;" in ngx_directives)
check("nginx: the spoofable $proxy_add_x_forwarded_for is GONE",
      "$proxy_add_x_forwarded_for" not in ngx_directives)

# ---------------------------------------------------------------- docs
rd = (REPO / "README.md").read_text(encoding="utf-8")
check("README: the one-line deploy section", "## Deploy on a VPS — one line" in rd)
check("README: deploy-my.sh is the update path", "deploy-my.sh --yes" in rd)
check("README: host-isolation security item", "12. **Host isolation" in rd)
sec = (REPO / "SECURITY.md")
check("SECURITY.md exists", sec.is_file())
if sec.is_file():
    stext = sec.read_text(encoding="utf-8")
    check("SECURITY.md: private reporting policy", "do NOT open a public issue" in stext)
    check("SECURITY.md: threat model documented", "Threat model in one table" in stext)
    check("SECURITY.md: kernel cannot-do summary", "What an agent still cannot do" in stext)

gitignore = (REPO / ".gitignore").read_text(encoding="utf-8")
check(".gitignore covers backups/", "backups/" in gitignore)

# ---------------------------------------------------------------- verdict
print(f"\n{COUNT} checks, {'ALL GREEN' if not FAILS else str(len(FAILS)) + ' FAILED'}")
if FAILS:
    for f in FAILS:
        print(f"  FAILED: {f}")
    sys.exit(1)
