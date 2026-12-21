"""nest/issuer_client.py — the HTTP client to the Temple Issuer.

stdlib urllib only (zero deps), Bearer key, short timeout, fail-closed:
every problem raises IssuerError with a clear reason — Nest never
silently invents a NULL1 when the registry is down.
"""
import json
import urllib.error
import urllib.request


class IssuerError(Exception):
    pass


class IssuerUnreachable(IssuerError):
    pass


class IssuerAuthError(IssuerError):
    pass


class IssuerClient:
    def __init__(self, base_url, key, timeout=6):
        self.base = (base_url or "").rstrip("/")
        self.key = str(key or "")
        self.timeout = int(timeout)
        if not self.base:
            raise IssuerError("issuer_url is empty")
        if not self.key:
            raise IssuerError("issuer_key is empty — refusing (fail-closed)")

    def _call(self, method, path, body=None):
        req = urllib.request.Request(
            self.base + path, method=method,
            data=json.dumps(body, ensure_ascii=False).encode()
            if body is not None else None,
            headers={"Authorization": "Bearer %s" % self.key,
                     "Content-Type": "application/json"})
        try:
            if not self.base_url.startswith(("http://", "https://")):
                raise IssuerError("issuer base_url must be http(s)")
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                return json.loads(r.read().decode() or "{}")
        except urllib.error.HTTPError as exc:
            if exc.code in (401, 403):
                raise IssuerAuthError("issuer rejected the key (%d)" % exc.code)
            detail = ""
            try:
                detail = json.loads(exc.read().decode() or "{}").get("error", "")
            except Exception:
                pass
            raise IssuerError("issuer HTTP %d %s" % (exc.code, detail))
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise IssuerUnreachable("issuer unreachable: %s" % exc) from exc

    def issue(self, issuer, cls, agent_id="", workspace="", owner_null1="",
              tga=""):
        out = self._call("POST", "/issue", {
            "issuer": issuer, "class": cls, "agent_id": agent_id,
            "workspace": workspace, "owner_null1": owner_null1, "tga": tga})
        if not out.get("sigil"):
            raise IssuerError("issuer returned no sigil")
        return out["sigil"], out.get("serial", ""), bool(out.get("created"))

    def resolve(self, agent_id, workspace=""):
        out = self._call("POST", "/resolve",
                         {"agent_id": agent_id, "workspace": workspace})
        return out.get("sigil") or ""

    def lookup(self, sigil):
        return self._call("POST", "/lookup", {"sigil": sigil})

    def validate(self, sigil):
        return self._call("POST", "/validate", {"sigil": sigil})

    def stats(self):
        return self._call("GET", "/stats")

    def ping(self):
        return self._call("GET", "/health")
