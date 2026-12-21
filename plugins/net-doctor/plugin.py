# Copyright (c) 2026 TarelGo. License: MIT.

"""TarelGo AIA — net-doctor: network & LLM connectivity diagnostics.

The eyes of the pride: is the network healthy, is DNS lying, are the LLM
APIs reachable — and is the DISK about to drown the audit journals? Five
actions, designed for scheduled patrol tasks:

    net_probe     — DNS + TCP (+ TLS certificate) per watched host
                    -> {probe.results}
    net_dns_check — system resolver vs public resolvers (catches a poisoned
                    or misconfigured VPS resolver) -> {dns.results}
    llm_ping      — is each LLM API reachable -> {llm_ping.results}
    disk_check    — free disk space with fail-closed thresholds
                    (default: warn below 10% free or below 500 MB)
                    -> {disk.results}
    net_report    — all of the above in one compact text -> {report.text}

Hosts are ADMIN-CONFIGURED (the `hosts` config field); a tree param can only
pick a subset by name, never add a target — the same trust model as
mcp-bridge. The plugin opens its own sockets/httpx connections instead of
ctx.http() because probe targets are configured at runtime and ctx.http can
only call statically whitelisted hosts.

llm_ping semantics (honest by design): without an API key the provider
endpoint answers 401 — that still proves DNS + TCP + TLS + HTTP all work,
so it counts as `up (auth required)`. Paste keys into the `llm_keys_json`
secret and 200 becomes the only `up`. TLS certificate expiry days are
reported so a forgotten cert never surprises a patrol.

disk_check semantics (the audit-wave rule): the journals of the security
wave are archived, never deleted by default — so the disk is their only
real ceiling. Below `disk_min_percent` (10%) or `disk_min_mb` (500 MB) of
free space the action turns unhealthy and shouts once per hour onto the
event bus (custom.disk.low), where security-audit records it. Wire the
action into a daily patrol to hear about the ceiling before the journals
do.

No background threads, no new dependencies (stdlib + httpx). Keep
`timeout_sec` small: one action call must fit inside the kernel's
AIA_PLUGIN_ACTION_TIMEOUT (default 20 s) — see README for sweep budgets.
"""
import ipaddress
import json
import os
import random
import re
import shutil
import socket
import ssl
import tempfile
import time
from urllib.parse import urlparse

import httpx

CTX = None

DEFAULT_HOSTS = ("api.groq.com,generativelanguage.googleapis.com,"
                 "openrouter.ai")
HOSTNAME_RE = re.compile(
    r"^[A-Za-z0-9]([A-Za-z0-9.-]{0,251}[A-Za-z0-9])?$")
MAX_HOSTS = 20
REPORT_HOST_CAP = 8          # hosts swept by one net_report call
DEFAULT_DNS_SERVERS = "1.1.1.1,8.8.8.8"
UA = "TarelGo-AIA-net-doctor/1.0"

# provider -> models endpoint. `endpoints_json` config can add or override.
BUILTIN_ENDPOINTS = {
    "gemini":     "https://generativelanguage.googleapis.com/v1beta/models",
    "groq":       "https://api.groq.com/openai/v1/models",
    "openrouter": "https://openrouter.ai/api/v1/models",
    "openai":     "https://api.openai.com/v1/models",
    "anthropic":  "https://api.anthropic.com/v1/models",
}
# how a provider wants its credential header
AUTH_STYLE = {
    "gemini": "goog", "groq": "bearer", "openrouter": "bearer",
    "openai": "bearer", "anthropic": "anthropic",
}
ANTHROPIC_VERSION = "2023-06-01"

# disk sensor: one audit event per hour at most (cooldown), the rest of
# the shouting happens in the action result / the patrol report
_DISK_WARN_COOLDOWN_S = 3600
_last_disk_warn = 0.0


# ------------------------------------------------------------- tiny helpers
def _cfg(key: str, default: str) -> str:
    if CTX is None:
        return default
    try:
        return (CTX.config(key) or "").strip() or default
    except Exception:  # noqa: BLE001 — config trouble must not kill a probe
        return default


def _secret(key: str) -> str:
    try:
        return (CTX.secret(key) or "").strip() if CTX else ""
    except Exception:  # noqa: BLE001 — unset secret == unauthenticated mode
        return ""


def _store(run_ctx: dict, var_name: str, value) -> None:
    try:
        run_ctx.setdefault("vars", {})[var_name] = value
    except Exception:  # noqa: BLE001 — a bad run ctx must not crash the action
        pass


def _int_param(value, fallback: int, lo: int, hi: int) -> int:
    try:
        return max(lo, min(hi, int(value)))
    except (TypeError, ValueError):
        return fallback


def _is_internal_host(host: str) -> bool:
    """Loopback / RFC1918 / link-local / .local targets are 'internal':
    TLS verification is skipped for them (self-hosted services)."""
    low = (host or "").lower()
    if not low:
        return False
    if low == "localhost" or low.endswith(".localhost") or low.endswith(".local"):
        return True
    try:
        ip = ipaddress.ip_address(low)
    except ValueError:
        return False
    return ip.is_loopback or ip.is_private or ip.is_link_local


# ----------------------------------------------------------------- targets
def _load_hosts(params: dict) -> list[str]:
    """Watched hosts from config; a `hosts` param may pick a SUBSET by
    name. Unknown names are an error, never silently added targets."""
    configured: list[str] = []
    seen = set()
    for part in _cfg("hosts", DEFAULT_HOSTS).split(","):
        h = part.strip().lower().rstrip(".")
        if not h:
            continue
        if not HOSTNAME_RE.match(h) or "/" in h:
            raise ValueError(f"bad host in config: {part.strip()[:60]!r}")
        if h not in seen:
            seen.add(h)
            configured.append(h)
    if not configured:
        raise ValueError("no hosts configured — fill the 'hosts' field on "
                         "the Plugins page (comma-separated hostnames)")
    if len(configured) > MAX_HOSTS:
        raise ValueError(f"too many hosts configured "
                         f"({len(configured)} > {MAX_HOSTS})")
    want = str((params or {}).get("hosts") or "").strip()
    if not want:
        return configured[:REPORT_HOST_CAP] if (params or {}).get("_report") \
            else configured
    picked: list[str] = []
    for part in want.split(","):
        h = part.strip().lower()
        if not h:
            continue
        if h not in seen:
            raise ValueError(f"unknown host '{h}' — configured: "
                             f"{', '.join(configured)}")
        picked.append(h)
    if not picked:
        raise ValueError("'hosts' param selected nothing — configured: "
                         f"{', '.join(configured)}")
    return picked


def _timeout(params: dict) -> float:
    return float(_int_param((params or {}).get("timeout_sec"),
                            _int_cfg("timeout_sec", 3), 1, 15))


def _int_cfg(key: str, default: int) -> int:
    try:
        return int(_cfg(key, str(default)))
    except ValueError:
        return default


# ------------------------------------------------------------------ probes
def _probe_dns(host: str, timeout: float) -> tuple[list[str], float, str]:
    """System resolver: (ips, ms, error)."""
    t0 = time.monotonic()
    try:
        infos = socket.getaddrinfo(host, None)
    except OSError as exc:
        return [], 0.0, f"DNS: {type(exc).__name__}: {exc}"
    ms = round((time.monotonic() - t0) * 1000, 1)
    ips = sorted({i[4][0] for i in infos
                  if i[0] in (socket.AF_INET, socket.AF_INET6)})
    return ips, ms, ""


def _cert_days(cert) -> int | None:
    """Days until the certificate expires (None when unknowable)."""
    try:
        if not cert:
            return None
        if isinstance(cert, dict) and cert.get("notAfter"):
            secs = ssl.cert_time_to_seconds(cert["notAfter"])
        else:  # DER form (unverified peer) — decode through a temp PEM file
            der = cert if isinstance(cert, bytes) else None
            if der is None:
                return None
            pem = ssl.DER_cert_to_PEM_cert(der)
            fd, path = tempfile.mkstemp(suffix=".pem")
            with os.fdopen(fd, "w") as fh:
                fh.write(pem)
            try:
                parsed = ssl._ssl._test_decode_cert(path)  # noqa: SLF001
            finally:
                os.unlink(path)
            secs = ssl.cert_time_to_seconds(parsed["notAfter"])
        return int((secs - time.time()) // 86400)
    except Exception:  # noqa: BLE001 — cert cosmetics must never fail a probe
        return None


def _probe_host(host: str, port: int, timeout: float,
                tls: bool, verify: bool) -> dict:
    """One host: DNS, TCP, optional TLS handshake. Never raises."""
    rec: dict = {"host": host, "port": port, "ok": False, "ips": [],
                 "dns_ms": None, "tcp_ms": None, "tls_ms": None,
                 "cert_days": None, "error": ""}
    ips, dns_ms, err = _probe_dns(host, timeout)
    rec["ips"], rec["dns_ms"] = ips, dns_ms
    if err:
        rec["error"] = err
        return rec
    if not ips:
        rec["error"] = "DNS: no addresses returned"
        return rec
    t0 = time.monotonic()
    try:
        sock = socket.create_connection((host, port), timeout=timeout)
    except OSError as exc:
        rec["error"] = f"TCP {port}: {type(exc).__name__}: {exc}"
        rec["tcp_ms"] = round((time.monotonic() - t0) * 1000, 1)
        return rec
    rec["tcp_ms"] = round((time.monotonic() - t0) * 1000, 1)
    if not tls:
        sock.close()
        rec["ok"] = True
        return rec
    try:
        if verify:
            ctx_ssl = ssl.create_default_context()
        else:
            ctx_ssl = ssl.create_default_context()
            ctx_ssl.check_hostname = False
            ctx_ssl.verify_mode = ssl.CERT_NONE
        t1 = time.monotonic()
        with ctx_ssl.wrap_socket(sock, server_hostname=host) as ss:
            rec["tls_ms"] = round((time.monotonic() - t1) * 1000, 1)
            if verify:
                rec["cert_days"] = _cert_days(ss.getpeercert())
            else:
                rec["cert_days"] = _cert_days(ss.getpeercert(binary_form=True))
        rec["ok"] = True
    except (OSError, ssl.SSLError) as exc:
        rec["error"] = f"TLS: {type(exc).__name__}: {exc}"
        try:
            sock.close()
        except OSError:
            pass
    return rec


# ------------------------------------------------------------ public DNS
def _dns_query_public(host: str, server: str, port: int,
                      timeout: float) -> list[str]:
    """Minimal UDP A-query against one resolver (server ip + port).
    Raises OSError on any transport/resolver problem — the caller turns it
    into a record."""
    tid = random.getrandbits(16)
    qname = b"".join(bytes([len(p)]) + p.encode("ascii")
                     for p in host.split(".")) + b"\x00"
    pkt = (tid.to_bytes(2, "big") + b"\x01\x00\x00\x01\x00\x00\x00\x00\x00\x00"
           + qname + b"\x00\x01\x00\x01")
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.settimeout(timeout)
        s.sendto(pkt, (server, port))
        data, _ = s.recvfrom(4096)
    if len(data) < 12 or data[:2] != tid.to_bytes(2, "big"):
        raise OSError("malformed DNS reply")
    rcode = data[3] & 0x0F
    if rcode != 0:
        raise OSError(f"resolver rcode {rcode} "
                      f"({'NXDOMAIN' if rcode == 3 else 'error'})")
    ancount = int.from_bytes(data[6:8], "big")
    i = 12
    while data[i] != 0:          # skip the question name
        i += 1 + data[i]
    i += 5                       # null byte + qtype + qclass
    ips: list[str] = []
    for _ in range(ancount):
        if data[i] & 0xC0 == 0xC0:
            i += 2               # compressed name pointer
        else:
            while data[i] != 0:
                i += 1 + data[i]
            i += 1
        rtype = int.from_bytes(data[i:i + 2], "big")
        rclass = int.from_bytes(data[i + 2:i + 4], "big")
        rdlen = int.from_bytes(data[i + 8:i + 10], "big")
        rdata = data[i + 10:i + 10 + rdlen]
        if rtype == 1 and rclass == 1 and rdlen == 4:
            ips.append(socket.inet_ntoa(rdata))
        i += 10 + rdlen
    return ips


def _public_resolvers() -> list[str]:
    """Configured resolvers as 'ip:port' strings (max 6)."""
    out = []
    for part in _cfg("dns_servers", DEFAULT_DNS_SERVERS).split(","):
        p = part.strip()
        if not p:
            continue
        host, _, port = p.partition(":")
        host = host.strip()
        if not host:
            continue
        out.append(f"{host}:{_int_param(port, 53, 1, 65535)}")
    return out[:6]


# ------------------------------------------------------------ LLM ping
def _endpoints() -> dict[str, str]:
    eps = dict(BUILTIN_ENDPOINTS)
    # v1.1: the LOCAL LLM server (Ollama / llama.cpp / vLLM / LM Studio)
    # joins llm_ping from the kernel env (LOCAL_LLM_BASE_URL, default stock
    # Ollama). endpoints_json below may override the "local" entry for
    # servers whose root is not a 200 (e.g. {"local": "http://127.0.0.1:8000/health"}).
    local = os.environ.get("LOCAL_LLM_BASE_URL", "").strip() \
        or "http://127.0.0.1:11434"
    eps["local"] = local.rstrip("/") + "/"
    raw = _cfg("endpoints_json", "")
    if raw:
        try:
            extra = json.loads(raw)
            if isinstance(extra, dict):
                for k, v in extra.items():
                    name = str(k).strip().lower()
                    url = str(v).strip()
                    if name and re.match(r"^https?://", url):
                        eps[name] = url
        except ValueError:
            pass  # bad JSON: built-ins stay, the action reports the skip
    return eps


def _llm_keys() -> dict[str, str]:
    raw = _secret("llm_keys_json")
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except ValueError:
        return {}
    if isinstance(data, dict):
        return {str(k).strip().lower(): str(v).strip()
                for k, v in data.items() if str(v).strip()}
    return {}


def _auth_headers(provider: str, key: str) -> dict:
    style = AUTH_STYLE.get(provider, "bearer")
    if style == "goog":
        return {"x-goog-api-key": key}
    if style == "anthropic":
        return {"x-api-key": key, "anthropic-version": ANTHROPIC_VERSION}
    return {"Authorization": f"Bearer {key}"}


def _ping_provider(provider: str, url: str, key: str,
                   timeout: float) -> dict:
    rec = {"provider": provider, "host": (urlparse(url).hostname or "?"),
           "status": None, "ms": None, "verdict": "down", "error": ""}
    t0 = time.monotonic()
    try:
        headers = {"User-Agent": UA, "Accept": "application/json"}
        if key:
            headers.update(_auth_headers(provider, key))
        r = httpx.get(url, headers=headers, timeout=timeout,
                      follow_redirects=False)
    except Exception as exc:  # noqa: BLE001 — network errors are verdicts
        rec["ms"] = round((time.monotonic() - t0) * 1000, 1)
        rec["error"] = f"{type(exc).__name__}: {exc}"[:160]
        return rec
    rec["ms"] = round((time.monotonic() - t0) * 1000, 1)
    rec["status"] = r.status_code
    if r.status_code == 200:
        rec["verdict"] = "up"
    elif r.status_code in (401, 403):
        rec["verdict"] = ("auth-failed" if key
                          else "up (auth required — endpoint reachable)")
        if key:
            rec["error"] = "the API rejected the key (401/403)"
    elif r.status_code in (301, 302, 307, 308):
        rec["error"] = "redirect — check the endpoint URL"
    else:
        rec["error"] = f"HTTP {r.status_code}: {r.text[:120]}"
    return rec


# ---------------------------------------------------------------- actions
def action_net_probe(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """DNS + TCP + TLS sweep over the watched hosts -> {probe.results}."""
    try:
        hosts = _load_hosts(params or {})
    except ValueError as exc:
        return False, f"net_probe: {exc}"[:300]
    timeout = _timeout(params)
    port = _int_param((params or {}).get("port"), _int_cfg("port", 443),
                      1, 65535)
    tls_flag = str((params or {}).get("tls") or "").strip().lower()
    tls = ({"1": True, "0": False}.get(tls_flag, port == 443))
    results = []
    for h in hosts:
        verify = (not _is_internal_host(h)
                  and _int_cfg("allow_insecure", 0) != 1)
        results.append(_probe_host(h, port, timeout, tls, verify))
        if not verify:
            # fail-closed hygiene: certificate verification is off for
            # this probe (internal host or allow_insecure=1) — say so,
            # every time, so the gap never hides in the journal
            CTX.log("warn", f"probe {h}:{port} ran WITHOUT certificate "
                            "verification (internal host or "
                            "allow_insecure=1)")
    up = sum(1 for r in results if r["ok"])
    var_name = str((params or {}).get("var_name")
                   or "probe").strip() or "probe"
    _store(run_ctx, var_name, {"results": results, "up": up,
                               "down": len(results) - up})
    if up == len(results):
        cert_note = ""
        low = min((r["cert_days"] for r in results
                   if r["cert_days"] is not None), default=None)
        if low is not None:
            cert_note = f", lowest cert expiry {low}d"
        return True, (f"net_probe: {up}/{len(results)} hosts healthy "
                      f"(port {port}){cert_note}")
    first = next(r for r in results if not r["ok"])
    return False, (f"net_probe: {up}/{len(results)} hosts up — "
                   f"{first['host']}: {first['error'][:140]} "
                   f"(full data in {{{var_name}.results}})")[:300]


def action_net_dns_check(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """Compare system answers with public resolvers -> {dns.results}."""
    try:
        hosts = _load_hosts(params or {})
    except ValueError as exc:
        return False, f"net_dns_check: {exc}"[:300]
    resolvers = _public_resolvers()
    if not resolvers:
        return False, "net_dns_check: no resolvers configured"
    timeout = _timeout(params)
    results = []
    for h in hosts:
        if _is_internal_host(h):
            results.append({"host": h, "match": None,
                            "note": "internal host — resolver check skipped"})
            continue
        sys_ips, _, err = _probe_dns(h, timeout)
        if err:
            results.append({"host": h, "match": False, "system": [],
                            "public": [], "note": err})
            continue
        pub_ips: list[str] = []
        for server in resolvers:
            srv_host, _, srv_port = server.partition(":")
            try:
                pub_ips += _dns_query_public(
                    h, srv_host, _int_param(srv_port, 53, 1, 65535), timeout)
            except OSError as exc:
                results.append({"host": h, "match": None, "system": sys_ips,
                                "note": f"{server}: {exc}"})
                break
        else:
            match = bool(set(sys_ips) & set(pub_ips))
            results.append({"host": h, "match": match, "system": sys_ips,
                            "public": sorted(set(pub_ips)),
                            "note": "" if match else
                            "system answer is NOT in the public answer set"})
    checked = [r for r in results if r.get("match") is not None]
    ok = not any(r.get("match") is False for r in results)
    skipped = sum(1 for r in results if r.get("match") is None)
    _store(run_ctx, "dns", {"results": results, "ok": ok})
    if ok and not checked:
        return True, (f"net_dns_check: nothing to cross-check "
                      f"({skipped} internal host(s) skipped) -> {{dns.results}}")
    if ok:
        return True, ("net_dns_check: system answers match public resolvers "
                      "for all checked hosts -> {dns.results}")
    bad = next((r for r in results if r.get("match") is False), results[0])
    return False, (f"net_dns_check: {bad['host']} — "
                   f"{bad.get('note') or 'mismatch'}")[:300]


def action_llm_ping(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """Liveness of the LLM APIs -> {llm_ping.results}."""
    eps = _endpoints()
    keys = _llm_keys()
    want = str((params or {}).get("providers") or "all").strip().lower()
    if want and want != "all":
        names = [p.strip() for p in want.split(",") if p.strip()]
        unknown = [p for p in names if p not in eps]
        if unknown:
            return False, (f"llm_ping: unknown provider(s) "
                           f"{', '.join(unknown)} — configured: "
                           f"{', '.join(sorted(eps))}")[:300]
    else:
        names = sorted(eps)
    timeout = _timeout(params)
    results = [_ping_provider(p, eps[p], keys.get(p, ""), timeout)
               for p in names[:8]]
    up = sum(1 for r in results if r["verdict"].startswith("up"))
    _store(run_ctx, "llm_ping", {"results": results, "up": up,
                                 "down": len(results) - up})
    if up == len(results):
        unauth = sum(1 for r in results if "auth required" in r["verdict"])
        note = (f" ({unauth} without a key — reachable, not authenticated)"
                if unauth else "")
        return True, f"llm_ping: {up}/{len(results)} provider(s) up{note}"
    bad = next(r for r in results if not r["verdict"].startswith("up"))
    return False, (f"llm_ping: {up}/{len(results)} up — {bad['provider']}: "
                   f"{bad['error'] or bad['verdict']}")[:300]


def action_net_report(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """One compact text: probe + DNS + LLM ping + disk -> {report.text}."""
    params = dict(params or {})
    params["_report"] = True
    ok1, msg1 = action_net_probe(params, run_ctx)
    ok2, msg2 = action_net_dns_check(params, run_ctx)
    ok3, msg3 = action_llm_ping(params, run_ctx)
    ok4, msg4 = action_disk_check(params, run_ctx)
    probe = (run_ctx.get("vars") or {}).get("probe") or {}
    llmp = (run_ctx.get("vars") or {}).get("llm_ping") or {}
    disk = (run_ctx.get("vars") or {}).get("disk") or {}
    lines = [f"net_report — {time.strftime('%Y-%m-%d %H:%M %Z')}",
             f"probe: {msg1}", f"dns: {msg2}", f"llm: {msg3}"]
    if disk.get("text"):
        lines.append(f"disk: {msg4}")
    for r in (probe.get("results") or []):
        state = "UP" if r["ok"] else "DOWN"
        extra = (f"{r['tcp_ms']}ms tcp"
                 + (f", cert {r['cert_days']}d"
                    if r["cert_days"] is not None else ""))
        lines.append(f"  {state:4} {r['host']}:{r['port']} — {extra}"
                     + (f" — {r['error'][:90]}" if r["error"] else ""))
    for r in (llmp.get("results") or []):
        lines.append(f"  {r['verdict']:>38} {r['provider']} ({r['ms']}ms)"
                     + (f" — {r['error'][:70]}" if r["error"] else ""))
    text = "\n".join(lines)
    ok = ok1 and ok2 and ok3 and ok4
    _store(run_ctx, "report", {"text": text, "ok": ok})
    return ok, (f"net_report: {'ALL GREEN' if ok else 'PROBLEMS FOUND'} "
                f"-> {{report.text}} ({len(text)} chars)")[:300]


# ------------------------------------------------------------------ disk
def _int_range(value: int, lo: int, hi: int) -> int:
    return max(lo, min(hi, value))


def _disk_thresholds() -> tuple[int, int]:
    """(min free percent, min free MB) — the audit-wave defaults."""
    try:
        pct = _int_range(int(_cfg("disk_min_percent", "10")), 1, 90)
    except (TypeError, ValueError):
        pct = 10
    try:
        mb = _int_range(int(_cfg("disk_min_mb", "500")), 50, 100_000)
    except (TypeError, ValueError):
        mb = 500
    return pct, mb


def action_disk_check(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """Free disk space on the AIA volume vs the audit-wave thresholds.
    Unhealthy below disk_min_percent (default 10%) or disk_min_mb
    (default 500 MB): the journals are archived, never deleted by
    default, so the disk is their ceiling. An unhealthy verdict also
    shouts onto the event bus (custom.disk.low, at most once per hour)
    where security-audit records it."""
    global _last_disk_warn
    where = str((params or {}).get("path") or "/")
    try:
        usage = shutil.disk_usage(where)
    except Exception as exc:  # noqa: BLE001 — a weird volume is a result
        _store(run_ctx, "disk", {"ok": False,
                                 "text": f"disk: cannot stat {where}"})
        return False, f"disk: cannot stat {where} ({type(exc).__name__})"
    free_mb = usage.free / 1_000_000
    total_mb = usage.total / 1_000_000
    free_pct = (usage.free / usage.total * 100.0) if usage.total else 0.0
    min_pct, min_mb = _disk_thresholds()
    ok = free_pct >= min_pct and free_mb >= min_mb
    text = (f"{free_mb:.0f} MB free ({free_pct:.1f}% of {total_mb:.0f} MB)"
            f" — thresholds {min_pct}% / {min_mb} MB — "
            f"{'OK' if ok else 'LOW: journals are archived, never deleted — free space or cap the archives'}")
    result = {"ok": ok, "free_mb": round(free_mb, 1),
              "free_pct": round(free_pct, 2),
              "total_mb": round(total_mb, 1), "path": where, "text": text}
    _store(run_ctx, "disk", result)
    if not ok:
        now = time.time()
        if now - _last_disk_warn >= _DISK_WARN_COOLDOWN_S:
            _last_disk_warn = now
            try:
                CTX.event_emit("custom.disk.low",
                               {"path": where, "free_mb": result["free_mb"],
                                "free_pct": result["free_pct"],
                                "thresholds": {"percent": min_pct,
                                               "mb": min_mb}})
            except Exception:  # noqa: BLE001 — the sensor never raises
                pass
            CTX.log("warn", f"disk low: {text}")
    return ok, text


def on_load(ctx) -> None:
    global CTX
    CTX = ctx
    try:
        hosts = _load_hosts({})
        ctx.log("info", f"net-doctor ready — {len(hosts)} host(s) watched: "
                        f"{', '.join(hosts[:6])}"
                        + ("…" if len(hosts) > 6 else ""))
    except Exception as exc:  # noqa: BLE001 — unconfigured still loads
        ctx.log("warn", f"net-doctor loaded without hosts: {exc}")


def on_unload(ctx) -> None:
    if CTX is not None:
        CTX.log("info", "net-doctor unloaded")
