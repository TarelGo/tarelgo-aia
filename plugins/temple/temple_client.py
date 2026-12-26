"""temple_client.py — a dependency-free client for Temple's remote memory
contract (TEMPLE_REMOTE_API.md). Python stdlib only: urllib, json.

For external agents (LangChain, Ollama, any script) that want the SAME
memory plane as the pride:

    from temple_client import TempleClient
    t = TempleClient("http://127.0.0.1:9411", token="…")
    t.put("User prefers short answers", ns="agent:2", kind="preference")
    for hit in t.recall("answers style", ns="agent:2"):
        print(hit["content"], hit["meta"].get("confidence"))
    t.forget(hit["id"])

Fail-closed by contract: auth problems raise TempleAuthError, an
unreachable backend raises TempleUnreachable — a client never silently
falls back to "no memory".
"""
import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request


class TempleError(Exception):
    pass


class TempleAuthError(TempleError):
    pass


class TempleUnreachable(TempleError):
    pass


def _now_iso():
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _new_id():
    import os
    return "tm-" + os.urandom(8).hex()


class TempleClient:
    def __init__(self, base_url, token):
        self.base = (base_url or "").rstrip("/")
        self.token = token
        if not self.token:
            raise TempleAuthError("no token — refusing (fail-closed)")

    def _call(self, method, path, body=None, timeout=8):
        req = urllib.request.Request(
            self.base + path, method=method,
            data=json.dumps(body, ensure_ascii=False).encode() if body is not None else None,
            headers={"Authorization": f"Bearer {self.token}",
                     "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read().decode() or "{}")
        except urllib.error.HTTPError as exc:
            if exc.code in (401, 403):
                raise TempleAuthError(f"rejected the token ({exc.code})") from exc
            raise TempleError(f"memory backend error: HTTP {exc.code}") from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise TempleUnreachable(f"memory backend unreachable: {exc}") from exc

    # ---- the four contract ops ----
    def put(self, content, ns="", kind="fact", tags=None, confidence=0.7,
            ttl_seconds=0, meta=None, frag_id=None, created_at=None):
        rec = {"id": frag_id or _new_id(), "content": content,
               "meta": dict(meta or {}, ns=ns, kind=kind, tags=tags or [],
                            confidence=confidence),
               "created_at": created_at or _now_iso(),
               "expires_at": (_now_iso() if ttl_seconds >= 2**31 else "")}
        if ttl_seconds:
            import datetime
            exp = datetime.datetime.now(datetime.timezone.utc) + \
                datetime.timedelta(seconds=int(ttl_seconds))
            rec["expires_at"] = exp.strftime("%Y-%m-%dT%H:%M:%SZ")
        return self._call("PUT", "/mem", rec).get("id") or rec["id"]

    def recall(self, q, limit=50, ns=None, kind=None):
        params = {"q": q or "", "limit": int(limit)}
        if ns:
            params["ns"] = ns
        if kind:
            params["kind"] = kind
        out = self._call("GET", "/recall?" + urllib.parse.urlencode(params))
        return out.get("items") or []

    def forget(self, frag_id):
        out = self._call("DELETE", f"/mem/{urllib.parse.quote(str(frag_id))}")
        return bool(out.get("forgotten", True))

    def ping(self):
        return self._call("GET", "/ping")

    # ---- maintenance extensions ----
    def scan(self, ns=None, limit=1000):
        params = {"limit": int(limit)}
        if ns:
            params["ns"] = ns
        out = self._call("GET", "/mem?" + urllib.parse.urlencode(params))
        return out.get("items") or []

    def fetch(self, frag_id):
        out = self._call("GET", f"/mem/{urllib.parse.quote(str(frag_id))}")
        return out.get("mem")

    def wipe(self):
        return int(self._call("DELETE", "/mem?all=1").get("wiped") or 0)


if __name__ == "__main__":  # tiny smoke: python3 temple_client.py URL TOKEN
    import sys
    if len(sys.argv) >= 3:
        c = TempleClient(sys.argv[1], token=sys.argv[2])
        print("ping:", c.ping())
