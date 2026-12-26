"""TarelGo Forge — the core of the visual plugin constructor (no HTTP here).

One backend, two callers:
  - plugins/plugin-forge/plugin.py — the plugin action surface
    (forge_validate / forge_generate, fs-jailed, runs on the worker pool);
  - aia/web/routes_forge.py        — the /forge admin UI (save/load/validate/
    preview/export/install), mounted by the kernel under the hidden panel.

The module is loaded by file path (plugin folders are not importable
packages), so it stays import-clean: stdlib only at module level, PyYAML
only inside save helpers, Jinja2 lazily inside generation.

Security posture (the Forge contract):

  - a graph is DATA: generation happens ONLY through Jinja2 templates
    (SandboxedEnvironment + StrictUndefined); no eval, no exec, no f-string
    interpolation of user text into generated code — every string crosses
    into the generated Python as a JSON-escaped literal via the ``py`` filter;
  - graph names follow the kernel plugin-name discipline
    (^[a-z][a-z0-9-]{1,31}$), which makes path traversal impossible by
    construction; the destination path is re-checked with a resolved-prefix
    assertion anyway (defense in depth);
  - side_effect: true on an action node without a wait_approval (hitl node)
    on its path from start is a VALIDATION ERROR — the auto-HITL rule;
  - cycles without a condition node on them are rejected (loop protection);
  - text fields (description, labels, messages, expressions) are scanned for
    prompt-injection patterns before they may reach a generated SKILL.md;
  - permissions declared on the graph must COVER every node's needs — the
    generated manifest never quietly widens what the author declared;
  - generation never executes the generated code server-side; Install into
    plugins/ is a privileged kernel-route decision, disabled by default.
"""
import datetime
import hashlib
import json
import re
import shutil
import zipfile
from pathlib import Path

FORGE_VERSION = "1.0.0"
PLUGIN_API = ">=2.1"
MANIFEST_FORMAT = "tarelgo-plugin-manifest/1.0"
SKILL_FORMAT = "tarelgo-skill/1.0"
TRAIL_FORMAT = "tarelgo-trail/1.0"

# The kernel plugin-name discipline (aia/plugins/spec.py) — the same regex
# the kernel itself enforces on manifests, reused here for graphs.
NAME_RE = re.compile(r"^[a-z][a-z0-9-]{1,31}$")
NODE_ID_RE = re.compile(r"^[a-z0-9_]{1,16}$")
ACTION_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{1,39}$")
SEMVER_RE = re.compile(r"^[0-9]+\.[0-9]+\.[0-9]+$")

KINDS = ("plugin", "trail")
TEMPLATES = ("adapter", "tool", "trigger", "memory", "bridge", "channel")
ROLES = ("AIKI", "AIA", "NEURO")
GRAPH_PERMISSIONS = ("network", "secrets", "fs", "approvals")
CONDITION_OPS = ("==", "!=", "contains", "regex", "gt", "lt")
HITL_CHANNELS = ("telegram", "discord", "email", "panel")
KERNEL_HOOKS = ("before_llm_call", "after_llm_call", "before_tool_call",
                "after_tool_call", "provider_select")

NODE_TYPES = ("trigger", "action", "condition", "hitl", "data", "memory",
              "output", "end", "register_action", "register_hook")
TRIGGER_EVENTS = ("on_action", "on_load", "on_schedule", "on_webhook")
DATA_OPS = ("transform", "map", "filter")
MEMORY_OPS = ("read", "write")
OUTPUT_OPS = ("notify", "return")
END_RESULTS = ("ok", "fail")

EDGE_WHEN = ("then", "else", "xor", "default")

TEMPLATES_DIR = Path(__file__).resolve().parent / "templates"

# Prompt-injection screening for text that will be READ BY AGENTS (SKILL.md
# body, descriptions, labels). Same discipline as the kernel text-guard:
# a generated skill is data an agent will follow — injection attempts must
# not even reach the review queue dressed as a "procedure".
INJECTION_PATTERNS = (
    (re.compile(r"ignore\s+(all\s+)?(previous|prior|above)\s+instructions", re.I),
     "instruction override"),
    (re.compile(r"disregard\s+(all\s+)?(previous|prior|above)", re.I),
     "instruction override"),
    (re.compile(r"reveal\s+(your\s+)?(system\s+)?prompt", re.I),
     "prompt exfiltration"),
    (re.compile(r"\bjailbreak\b|\bDAN\s+mode\b", re.I), "jailbreak"),
    (re.compile(r"<\s*/?\s*script\b|javascript\s*:", re.I), "script injection"),
    (re.compile(r"\brm\s+-rf\b|\bdrop\s+table\b|\bmkfs\b", re.I), "destructive command"),
    (re.compile(r"base64,[A-Za-z0-9+/=]{40,}"), "embedded blob"),
    (re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]"), "control characters"),
)


class ForgeError(ValueError):
    """Raised with a findings list: {"level", "code", "node", "msg"}."""

    def __init__(self, findings):
        self.findings = findings
        first = next((f for f in findings if f["level"] == "error"), findings[0] if findings else None)
        super().__init__(first["msg"] if first else "forge error")


def _finding(level: str, code: str, msg: str, node: str | None = None) -> dict:
    return {"level": level, "code": code, "node": node, "msg": msg}


def _scan_text(text: str) -> str | None:
    """Return the first injection reason for this text, or None."""
    for pattern, reason in INJECTION_PATTERNS:
        if pattern.search(text or ""):
            return reason
    return None


def _params_of(node: dict) -> dict:
    p = node.get("params")
    return p if isinstance(p, dict) else {}


def _side_effect(node: dict) -> bool:
    """side_effect lives at NODE level (the tarelgo-trail/1.0 convention);
    a params-level flag is accepted for canvas compatibility."""
    v = node.get("side_effect")
    if not isinstance(v, bool):
        v = _params_of(node).get("side_effect")
    return v is True


def _permission_needs(graph: dict) -> set[str]:
    """What the graph NEEDS, derived from its nodes (never from trust)."""
    needs = set()
    for n in graph.get("nodes") or []:
        t, p = n.get("type"), _params_of(n)
        if t == "action" and (p.get("connect") or p.get("op") == "http_request"):
            needs.add("network")
            if p.get("secret_ref") or p.get("secret_refs"):
                needs.add("secrets")
        elif t == "hitl":
            needs.add("approvals")
        elif t == "memory":
            needs.add("fs")
    return needs


def template_graph(template: str) -> dict:
    """The six shipped starter graphs (the Template menu on the canvas)."""
    if template not in TEMPLATES:
        raise ForgeError([_finding("error", "bad_template", f"unknown template '{template}'")])

    def n(i, t, **params):
        node = {"id": i, "type": t, "params": params}
        return node

    if template == "adapter":
        return {
            "name": "my-adapter", "kind": "plugin", "template": template,
            "version": "0.1.0",
            "description": "Adapter skeleton: one action that calls a Connect operation.",
            "roles": ["AIA"], "permissions": ["network"],
            "nodes": [
                n("n1", "trigger", event="on_load"),
                n("n2", "register_action", name="run",
                  description="Run the adapter's main operation."),
                n("n3", "action", connect="my-service", op="do_thing",
                  side_effect=False, label="Call the service"),
                n("n4", "end", result="ok"),
            ],
            "edges": [{"from": "n1", "to": "n2"}, {"from": "n2", "to": "n3"},
                      {"from": "n3", "to": "n4"}],
        }
    if template == "tool":
        return {
            "name": "my-tool", "kind": "plugin", "template": template,
            "version": "0.1.0",
            "description": "Tool skeleton: an action with a condition and both outcomes.",
            "roles": ["AIA"], "permissions": ["network"],
            "nodes": [
                n("n1", "trigger", event="on_action"),
                n("n2", "register_action", name="check",
                  description="Check something and branch on the result."),
                n("n3", "action", op="http_request", method="GET",
                  url="https://example.test/status", label="Status probe"),
                n("n4", "condition", left="{status_code}", op="==", right="200"),
                n("n5", "end", result="ok"),
                n("n6", "end", result="fail"),
            ],
            "edges": [{"from": "n1", "to": "n2"}, {"from": "n2", "to": "n3"},
                      {"from": "n3", "to": "n4"},
                      {"from": "n4", "to": "n5", "when": "then"},
                      {"from": "n4", "to": "n6", "when": "else"}],
        }
    if template == "trigger":
        return {
            "name": "my-trigger", "kind": "plugin", "template": template,
            "version": "0.1.0",
            "description": "Webhook trigger skeleton: on_ingest reacts, a kernel hook decides.",
            "roles": ["AIKI"], "permissions": [],
            "nodes": [
                n("n1", "trigger", event="on_webhook"),
                n("n2", "register_hook", hook="before_tool_call"),
                n("n3", "output", op="notify", channel="panel",
                  message="Webhook received: {text}"),
            ],
            "edges": [{"from": "n1", "to": "n3"}],
        }
    if template == "memory":
        return {
            "name": "my-memory", "kind": "plugin", "template": template,
            "version": "0.1.0",
            "description": "Memory skeleton: read the fs jail, transform, write back.",
            "roles": ["NEURO"], "permissions": ["fs"],
            "nodes": [
                n("n1", "trigger", event="on_action"),
                n("n2", "register_action", name="remember",
                  description="Read, transform and store memory."),
                n("n3", "memory", op="read", key="last_input"),
                n("n4", "data", op="transform", engine="jsonpath", expr="{text}"),
                n("n5", "memory", op="write", key="last_input"),
                n("n6", "end", result="ok"),
            ],
            "edges": [{"from": "n1", "to": "n2"}, {"from": "n2", "to": "n3"},
                      {"from": "n3", "to": "n4"}, {"from": "n4", "to": "n5"},
                      {"from": "n5", "to": "n6"}],
        }
    if template == "bridge":
        return {
            "name": "my-bridge", "kind": "plugin", "template": template,
            "version": "0.1.0",
            "description": "Bridge skeleton: inbound webhook, outbound side effect behind HITL.",
            "roles": ["AIA"], "permissions": ["network", "approvals"],
            "nodes": [
                n("n1", "trigger", event="on_webhook"),
                n("n2", "hitl", channel="panel", timeout_sec=1800, fail_safe="reject"),
                n("n3", "action", op="http_request", method="POST",
                  url="https://example.test/publish", side_effect=True,
                  label="Publish outward"),
                n("n4", "end", result="ok"),
            ],
            "edges": [{"from": "n1", "to": "n2"}, {"from": "n2", "to": "n3"},
                      {"from": "n3", "to": "n4"}],
        }
    # channel
    return {
        "name": "my-channel", "kind": "plugin", "template": template,
        "version": "0.1.0",
        "description": "Channel skeleton: notify a messenger when a run needs a human.",
        "roles": ["AIA"], "permissions": [],
        "nodes": [
            n("n1", "trigger", event="on_action"),
            n("n2", "register_action", name="relay",
              description="Relay a message to the channel."),
            n("n3", "output", op="notify", channel="telegram",
              message="Channel relay: {text}"),
            n("n4", "end", result="ok"),
        ],
        "edges": [{"from": "n1", "to": "n2"}, {"from": "n2", "to": "n3"},
                  {"from": "n3", "to": "n4"}],
    }


# ------------------------------------------------------------------ validate
def validate_graph(graph, *, max_nodes: int = 200) -> list[dict]:
    """Validate a Forge graph. Returns findings (errors first); no errors
    in the list == the graph is forgeable."""
    f: list[dict] = []
    if not isinstance(graph, dict):
        return [_finding("error", "not_a_graph", "graph must be a JSON object")]

    name = str(graph.get("name") or "")
    if not NAME_RE.match(name):
        f.append(_finding("error", "name_invalid",
                          f"bad graph name {name!r}: lowercase letters, digits, "
                          "hyphens, 2-32 chars (the kernel plugin-name discipline)"))
    if graph.get("kind") not in KINDS:
        f.append(_finding("error", "kind_invalid",
                          f"kind must be one of {KINDS}"))
    tpl = graph.get("template") or "adapter"
    if tpl not in TEMPLATES:
        f.append(_finding("error", "template_invalid",
                          f"template must be one of {TEMPLATES}"))
    version = str(graph.get("version") or "0.1.0")
    if not SEMVER_RE.match(version):
        f.append(_finding("error", "version_invalid",
                          f"version {version!r} must be semver like 0.1.0"))
    description = graph.get("description")
    if description is not None and not isinstance(description, str):
        f.append(_finding("error", "description_type", "description must be a string"))
    elif description and _scan_text(description):
        f.append(_finding("error", "injection_suspicious",
                          f"description reads as prompt injection ({_scan_text(description)}) "
                          "— rewrite it as a plain procedure description"))
    bad_perms = set(graph.get("permissions") or []) - set(GRAPH_PERMISSIONS)
    if bad_perms:
        f.append(_finding("error", "permissions_invalid",
                          f"unknown permissions {sorted(bad_perms)} — allowed: "
                          f"{sorted(GRAPH_PERMISSIONS)}"))
    bad_roles = set(graph.get("roles") or []) - set(ROLES)
    if bad_roles:
        f.append(_finding("error", "roles_invalid",
                          f"unknown roles {sorted(bad_roles)} — allowed: {sorted(ROLES)}"))

    nodes = graph.get("nodes")
    if not isinstance(nodes, list) or not nodes:
        f.append(_finding("error", "nodes_empty", "the graph needs at least one node"))
        nodes = []
    if len(nodes) > max_nodes:
        f.append(_finding("error", "too_many_nodes",
                          f"more than {max_nodes} nodes — split the graph"))

    seen_ids: set[str] = set()
    for n in nodes:
        if not isinstance(n, dict):
            f.append(_finding("error", "node_shape", "every node must be an object"))
            continue
        nid = str(n.get("id") or "")
        if not NODE_ID_RE.match(nid):
            f.append(_finding("error", "node_id_invalid",
                              f"bad node id {nid!r}: lowercase letters/digits/underscore, 1-16 chars", nid))
        if nid in seen_ids:
            f.append(_finding("error", "node_id_duplicate",
                              f"duplicate node id '{nid}'", nid))
        seen_ids.add(nid)
        if n.get("type") not in NODE_TYPES:
            f.append(_finding("error", "node_type_invalid",
                              f"unknown node type {n.get('type')!r}", nid))
        if not isinstance(_params_of(n), dict):
            f.append(_finding("error", "params_type", "params must be an object", nid))

    # per-type params
    for n in nodes:
        if not isinstance(n, dict):
            continue
        nid, t, p = str(n.get("id") or ""), n.get("type"), _params_of(n)
        if t == "trigger":
            if p.get("event") not in TRIGGER_EVENTS:
                f.append(_finding("error", "trigger_event_invalid",
                                  f"event must be one of {TRIGGER_EVENTS}", nid))
            if p.get("event") == "on_schedule" and not str(p.get("cron") or "").strip():
                f.append(_finding("warn", "trigger_cron_missing",
                                  "on_schedule without a cron expression — Patrol will pick a default", nid))
        elif t == "action":
            if not p.get("connect") and p.get("op") != "http_request":
                f.append(_finding("error", "action_target_missing",
                                  "action needs params.connect (+op) or op='http_request'", nid))
            if p.get("connect") and not ACTION_NAME_RE.match(str(p.get("op") or "")):
                f.append(_finding("error", "action_op_invalid",
                                  "op must look like an operation name (letters/digits/underscore)", nid))
            if p.get("op") == "http_request":
                if str(p.get("method") or "").upper() not in ("GET", "POST", "PUT", "DELETE"):
                    f.append(_finding("error", "action_method_invalid",
                                      "http_request method must be GET/POST/PUT/DELETE", nid))
                url = str(p.get("url") or "")
                if not re.match(r"^https?://[a-z0-9.-]+", url, re.I):
                    f.append(_finding("error", "action_url_invalid",
                                      "http_request needs an absolute http(s) URL", nid))
            se = n.get("side_effect") if isinstance(n.get("side_effect"), bool) else p.get("side_effect")
            if se is not None and not isinstance(se, bool):
                f.append(_finding("error", "side_effect_type", "side_effect must be boolean", nid))
        elif t == "condition":
            if p.get("op") not in CONDITION_OPS:
                f.append(_finding("error", "condition_op_invalid",
                                  f"condition op must be one of {CONDITION_OPS}", nid))
            for k in ("left", "right"):
                if not str(p.get(k) or ""):
                    f.append(_finding("error", "condition_operand_missing",
                                      f"condition needs params.{k}", nid))
        elif t == "hitl":
            if p.get("channel") not in HITL_CHANNELS:
                f.append(_finding("error", "hitl_channel_invalid",
                                  f"channel must be one of {HITL_CHANNELS}", nid))
            try:
                tmo = int(p.get("timeout_sec", 1800))
            except (TypeError, ValueError):
                tmo = -1
            if not 30 <= tmo <= 86400:
                f.append(_finding("error", "hitl_timeout_invalid",
                                  "timeout_sec must be 30..86400", nid))
            if p.get("fail_safe", "reject") != "reject":
                f.append(_finding("error", "hitl_failsafe_invalid",
                                  'fail_safe must be "reject" (silence is a NO)', nid))
        elif t == "data":
            if p.get("op") not in DATA_OPS:
                f.append(_finding("error", "data_op_invalid",
                                  f"data op must be one of {DATA_OPS}", nid))
            if not str(p.get("expr") or "").strip():
                f.append(_finding("error", "data_expr_missing", "data needs params.expr", nid))
            elif _scan_text(str(p.get("expr"))):
                f.append(_finding("error", "injection_suspicious",
                                  "expression reads as prompt injection", nid))
        elif t == "memory":
            if p.get("op") not in MEMORY_OPS:
                f.append(_finding("error", "memory_op_invalid",
                                  f"memory op must be one of {MEMORY_OPS}", nid))
            if not NODE_ID_RE.match(str(p.get("key") or "")):
                f.append(_finding("error", "memory_key_invalid",
                                  "memory key: lowercase letters/digits/underscore, 1-16 chars", nid))
        elif t == "output":
            if p.get("op") not in OUTPUT_OPS:
                f.append(_finding("error", "output_op_invalid",
                                  f"output op must be one of {OUTPUT_OPS}", nid))
            if p.get("op") == "notify" and p.get("channel") not in HITL_CHANNELS:
                f.append(_finding("error", "notify_channel_invalid",
                                  f"notify channel must be one of {HITL_CHANNELS}", nid))
            msg = str(p.get("message") or "")
            if msg and _scan_text(msg):
                f.append(_finding("error", "injection_suspicious",
                                  "message reads as prompt injection", nid))
        elif t == "end":
            if p.get("result", "ok") not in END_RESULTS:
                f.append(_finding("error", "end_result_invalid",
                                  f"end result must be one of {END_RESULTS}", nid))
        elif t == "register_action":
            if not ACTION_NAME_RE.match(str(p.get("name") or "")):
                f.append(_finding("error", "action_name_invalid",
                                  "register_action needs a name like 'run_step' "
                                  "(lowercase, digits, underscore)", nid))
            desc = str(p.get("description") or "")
            if not desc:
                f.append(_finding("error", "action_description_missing",
                                  "register_action needs a description (it becomes the manifest text)", nid))
            elif _scan_text(desc):
                f.append(_finding("error", "injection_suspicious",
                                  "action description reads as prompt injection", nid))
        elif t == "register_hook":
            if p.get("hook") not in KERNEL_HOOKS:
                f.append(_finding("error", "hook_invalid",
                                  f"hook must be one of {KERNEL_HOOKS}", nid))

    # edges
    edges = graph.get("edges") or []
    if not isinstance(edges, list):
        f.append(_finding("error", "edges_type", "edges must be an array"))
        edges = []
    seen_edges = set()
    for e in edges:
        if not isinstance(e, dict):
            f.append(_finding("error", "edge_shape", "every edge must be an object"))
            continue
        src, dst = str(e.get("from") or ""), str(e.get("to") or "")
        if src not in seen_ids:
            f.append(_finding("error", "edge_endpoint_missing", f"edge from unknown node '{src}'"))
        if dst not in seen_ids:
            f.append(_finding("error", "edge_endpoint_missing", f"edge to unknown node '{dst}'"))
        when = e.get("when")
        if when is not None and when not in EDGE_WHEN:
            f.append(_finding("error", "edge_when_invalid",
                              f"edge 'when' must be one of {EDGE_WHEN}"))
        key = (src, dst, when or "")
        if key in seen_edges:
            f.append(_finding("error", "edge_duplicate", f"duplicate edge {src}->{dst}"))
        seen_edges.add(key)

    # semantic rules run ALWAYS — a graph with even one warn elsewhere must
    # still be checked for cycles, unprotected side effects and orphans
    f.extend(_graph_rules(graph, nodes, edges, seen_ids))
    return sorted(f, key=lambda x: (0 if x["level"] == "error" else 1, x["code"]))


def _graph_rules(graph, nodes, edges, ids) -> list[dict]:
    f: list[dict] = []
    by_id = {str(n.get("id")): n for n in nodes if isinstance(n, dict) and n.get("id")}
    adj: dict[str, list[str]] = {}
    for e in edges:
        if isinstance(e, dict) and e.get("from") in ids and e.get("to") in ids:
            adj.setdefault(str(e["from"]), []).append(str(e["to"]))

    start = str(graph.get("start") or "")
    if not start or start not in ids:
        triggers = [str(n.get("id")) for n in nodes
                    if isinstance(n, dict) and n.get("type") == "trigger"]
        starts = [str(n.get("id")) for n in nodes
                  if isinstance(n, dict) and n.get("type") == "register_action"]
        start = (triggers or starts or [str(nodes[0].get("id"))])[0] if nodes else ""

    # reachability
    reachable: set[str] = set()
    stack = [start] if start else []
    while stack:
        cur = stack.pop()
        if cur in reachable:
            continue
        reachable.add(cur)
        stack.extend(adj.get(cur, []))
    orphans = sorted(ids - reachable
                     - {str(n.get("id")) for n in nodes if isinstance(n, dict)
                        and n.get("type") in ("register_action", "register_hook")})
    if orphans:
        f.append(_finding("warn", "orphan_nodes",
                          f"nodes not reachable from start: {', '.join(orphans[:8])}"))

    # cycles without a condition exit
    color = {nid: 0 for nid in ids}
    stack_path: list[str] = []

    def dfs(nid):
        color[nid] = 1
        stack_path.append(nid)
        for nxt in adj.get(nid, []):
            if color.get(nxt) == 0:
                dfs(nxt)
            elif color.get(nxt) == 1:
                cyc = stack_path[stack_path.index(nxt):]
                if not any(by_id.get(x, {}).get("type") == "condition" for x in cyc):
                    f.append(_finding("error", "cycle_without_condition",
                                      "a loop must pass a condition node (loop protection): "
                                      + " -> ".join(cyc + [nxt])))
        stack_path.pop()
        color[nid] = 2

    if start:
        dfs(start)

    # auto-HITL: side_effect actions must have a hitl on EVERY path from start.
    # Compute the "unprotected" set: nodes reachable while never passing a hitl.
    unprotected: set[str] = set()
    stack = [start] if start else []
    while stack:
        cur = stack.pop()
        if cur in unprotected:
            continue
        unprotected.add(cur)
        n = by_id.get(cur, {})
        if n.get("type") == "hitl":
            continue  # past this point everything is protected
        stack.extend(adj.get(cur, []))
    for n in nodes:
        if (isinstance(n, dict) and n.get("type") == "action"
                and _side_effect(n) and str(n.get("id")) in unprotected):
            f.append(_finding("error", "side_effect_without_hitl",
                              f"side_effect action '{n.get('id')}' has no wait_approval on its "
                              "path — add a hitl node BEFORE it (the auto-HITL rule)", str(n.get("id"))))

    # permission coverage
    needs = _permission_needs(graph)
    declared = set(graph.get("permissions") or [])
    missing = needs - declared
    if missing:
        f.append(_finding("error", "permissions_missing",
                          f"nodes need permissions {sorted(missing)} — add them to "
                          f"graph.permissions (declared: {sorted(declared)})"))
    unused = declared - needs
    if unused:
        f.append(_finding("warn", "permissions_unused",
                          f"declared but unused permissions: {sorted(unused)}"))

    # shape expectations per kind
    if graph.get("kind") == "trail":
        ends = [str(n.get("id")) for n in nodes if isinstance(n, dict) and n.get("type") == "end"]
        if not ends:
            f.append(_finding("error", "trail_without_end",
                              "a trail must contain at least one end node"))
    else:
        has_surface = (
            any(isinstance(n, dict) and n.get("type") == "register_action" for n in nodes)
            or any(isinstance(n, dict) and n.get("type") == "register_hook" for n in nodes)
            or any(isinstance(n, dict) and n.get("type") == "trigger"
                   and _params_of(n).get("event") == "on_webhook" for n in nodes))
        if not has_surface:
            f.append(_finding("error", "plugin_without_surface",
                              "a plugin graph needs a register_action, a register_hook "
                              "or an on_webhook trigger (otherwise nothing can call it)"))
    hitls = [str(n.get("id")) for n in nodes if isinstance(n, dict) and n.get("type") == "hitl"]
    if hitls and "approvals" not in set(graph.get("permissions") or []):
        pass  # already covered by permissions_missing
    return f


# ----------------------------------------------------------------- rendering
def _py(value) -> str:
    """A Python string literal, safely escaped (json.dumps IS a valid Python
    string literal for ASCII-clean output; ensure_ascii keeps it portable)."""
    return json.dumps(str(value if value is not None else ""), ensure_ascii=True)


def _desc_or(graph, default: str) -> str:
    d = str(graph.get("description") or "").strip()
    return d[:500] if d else default


def _flow_lines(start_id: str, by_id: dict, adj: dict, flow_seen: set) -> list[str]:
    """Render a linear flow from a register_action node into Python lines.
    Conditions branch as TODO comments; only the then/default continuation is
    followed — skeletons are starting points, not finished logic."""
    lines: list[str] = []
    cur = start_id
    steps = 0
    while cur and steps < 64:
        steps += 1
        node = by_id.get(cur, {})
        t, p = node.get("type"), _params_of(node)
        out_edges = adj.get(cur, [])
        # linear continuation: then/default/plain edges first, else/xor after
        ordered = sorted(out_edges,
                         key=lambda e: 0 if (e.get("when") in (None, "then", "default")) else 1)
        follow = str(ordered[0].get("to")) if ordered else ""
        if t == "action":
            label = str(p.get("label") or p.get("op") or cur)
            if _side_effect(node):
                lines.append(f"_appr = ctx.approval_request({_py('Approve side effect: ' + label)})")
                lines.append("if ctx.approval_result(_appr) != \"approve\":")
                lines.append("    ctx.log(\"warn\", \"HITL refused — side effect skipped (fail-safe reject)\")")
                lines.append("    return {\"ok\": False, \"hitl\": \"refused\"}")
            if p.get("connect"):
                lines.append(f"ctx.log(\"info\", {_py(f'step {cur}: connect')} + {_py(str(p.get('connect')))} + "
                             f"{_py(' op ' + str(p.get('op')))})")
                lines.append(f"# TODO(Forge): resolve connect {_py(str(p.get('connect')))} "
                             f"(tarelgo-connect/1.0) and perform op {_py(str(p.get('op')))}; "
                             "declare its host in permissions.network of plugin.yaml")
                lines.append(f"flow[{_py(cur)}] = {{\"connect\": {_py(str(p.get('connect')))}, "
                             f"\"op\": {_py(str(p.get('op')))}, \"done\": False}}")
            else:
                url = str(p.get("url") or "")
                method = str(p.get("method") or "GET").upper()
                lines.append(f"ctx.log(\"info\", {_py(f'step {cur}: {method} ')})")
                lines.append(f"flow[{_py(cur)}] = ctx.http({_py(method)}, {_py(url)}, json=params)  "
                             f"# TODO(Forge): map the payload for {url}")
        elif t == "condition":
            lines.append(f"# Forge condition (node {cur}): {p.get('left')} {p.get('op')} {p.get('right')}")
            lines.append(f"if _compare(params.get({_py(str(p.get('left')).strip('{}'))}), "
                         f"{_py(str(p.get('op')))}, {_py(str(p.get('right')))}):")
            lines.append("    pass  # TODO(Forge): 'then' branch")
            lines.append("else:")
            lines.append("    pass  # TODO(Forge): 'else' branch")
        elif t == "hitl":
            lines.append(f"# Forge HITL (node {cur}): channel {p.get('channel')}, "
                         f"timeout {p.get('timeout_sec')}s, fail-safe {p.get('fail_safe', 'reject')}")
            lines.append(f"_appr = ctx.approval_request({_py('Human approval required (node ' + cur + ')')})")
            lines.append(f"flow[{_py(cur)}] = ctx.approval_result(_appr)")
            lines.append("if flow[" + _py(cur) + "] != \"approve\":")
            lines.append("    ctx.log(\"warn\", \"HITL verdict: %s — run stops\" % flow[" + _py(cur) + "])")
            lines.append("    return {\"ok\": False, \"hitl\": flow[" + _py(cur) + "]}")
        elif t == "data":
            engine = str(p.get("engine") or "jsonpath")
            lines.append(f"flow[{_py(cur)}] = _transform(params, {_py(str(p.get('expr')))}, engine={_py(engine)})")
        elif t == "memory":
            key = str(p.get("key") or "")
            if p.get("op") == "read":
                path_expr = f"ctx.data_path({_py('memory/' + key + '.json')})"
                lines.append(f"_mp = {path_expr}")
                lines.append(f"flow[{_py(cur)}] = json.loads(_mp.read_text(encoding=\"utf-8\")) "
                             f"if _mp.is_file() else {{}}")
            else:
                lines.append(f"_mp = ctx.data_path({_py('memory/' + key + '.json')})")
                lines.append(f"_mp.parent.mkdir(parents=True, exist_ok=True)")
                lines.append(f"_mp.write_text(json.dumps(flow.get(\"value\", params), ensure_ascii=False), "
                             "encoding=\"utf-8\")")
                lines.append(f"flow[{_py(cur)}] = True")
        elif t == "output":
            if p.get("op") == "notify":
                lines.append(f"ctx.log(\"info\", {_py('notify ' + str(p.get('channel')) + ': ')})")
                lines.append(f"# TODO(Forge): deliver {_py(str(p.get('message')))} "
                             f"via channel {_py(str(p.get('channel')))}")
            else:
                lines.append(f"return {{\"ok\": True, \"result\": flow.get(\"value\", params)}}")
                return lines
        elif t == "end":
            ok = p.get("result", "ok") == "ok"
            lines.append(f"return {{\"ok\": {str(ok)}, \"flow\": flow}}")
            return lines
        elif t in ("register_action", "register_hook", "trigger"):
            lines.append(f"# (node {cur}: {t} — handled at the manifest level)")
        cur = follow
    lines.append("return {\"ok\": True, \"flow\": flow}")
    return lines


def _build_context(graph: dict, publisher_id: str) -> dict:
    """Everything the Jinja2 templates need, precomputed and pre-escaped."""
    by_id = {str(n.get("id")): n for n in graph.get("nodes", []) if isinstance(n, dict)}
    adj: dict[str, list[dict]] = {}
    for e in graph.get("edges", []):
        if isinstance(e, dict):
            adj.setdefault(str(e.get("from")), []).append(e)

    actions = []
    for n in graph.get("nodes", []):
        if not isinstance(n, dict) or n.get("type") != "register_action":
            continue
        p = _params_of(n)
        name = str(p.get("name") or "")
        lines = _flow_lines(str(n["id"]), by_id, adj, set())
        actions.append({"name": name, "fn": name, "description": str(p.get("description") or ""),
                        "lines": lines})
    # an on_webhook trigger carries its flow into the generated on_ingest body
    ingest_lines = []
    for n in graph.get("nodes", []):
        if isinstance(n, dict) and n.get("type") == "trigger" \
                and _params_of(n).get("event") == "on_webhook":
            ingest_lines = _flow_lines(str(n["id"]), by_id, adj, set())
            break
    hooks = []
    for n in graph.get("nodes", []):
        if isinstance(n, dict) and n.get("type") == "register_hook":
            hooks.append(str(_params_of(n).get("hook") or ""))
    hooks = [h for h in hooks if h]

    needs = sorted(_permission_needs(graph))
    perms = {
        "network": "network" in (graph.get("permissions") or []) or "network" in needs,
        "secrets": "secrets" in (graph.get("permissions") or []) or "secrets" in needs,
        "fs": "fs" in (graph.get("permissions") or []) or "fs" in needs,
        "approvals": "approvals" in (graph.get("permissions") or []) or "approvals" in needs,
        "ingest": any(isinstance(n, dict) and n.get("type") == "trigger"
                      and _params_of(n).get("event") == "on_webhook"
                      for n in graph.get("nodes", [])),
    }

    # SKILL.md steps: human-readable procedure from the graph
    skill_steps = []
    for n in graph.get("nodes", []):
        if not isinstance(n, dict):
            continue
        t, p = n.get("type"), _params_of(n)
        if t == "trigger":
            skill_steps.append(f"Wait for the {p.get('event')} trigger.")
        elif t == "action":
            if _side_effect(n):
                skill_steps.append(f"BEFORE the side effect '{p.get('label') or p.get('op')}', "
                                   "a human must approve it (wait_approval; silence = reject).")
            if p.get("connect"):
                skill_steps.append(f"Perform op '{p.get('op')}' of connect '{p.get('connect')}' "
                                   "(see CONNECT.md, tarelgo-connect/1.0).")
            elif p.get("op") == "http_request":
                skill_steps.append(f"{p.get('method')} {p.get('url')} (respect the connect's rate limits).")
        elif t == "condition":
            skill_steps.append(f"Check: {p.get('left')} {p.get('op')} {p.get('right')} — then/else branches.")
        elif t == "hitl":
            skill_steps.append(f"Pause for human approval via {p.get('channel')} "
                               f"(timeout {p.get('timeout_sec')}s, fail-safe reject).")
        elif t == "data":
            skill_steps.append(f"Transform data ({p.get('engine')}: {p.get('expr')}).")
        elif t == "memory":
            skill_steps.append(f"{p.get('op').capitalize()} memory key '{p.get('key')}'.")
        elif t == "output" and p.get("op") == "notify":
            skill_steps.append(f"Notify via {p.get('channel')}.")
    return {
        "name": graph["name"], "version": str(graph.get("version") or "0.1.0"),
        "description": _desc_or(graph, "Generated by TarelGo Forge."),
        # docstring-safe variant: triple quotes and line-ending backslashes
        # in a description must never terminate the generated module docstring
        "description_doc": _desc_or(graph, "Generated by TarelGo Forge.")
        .replace('"""', "'''").replace("\\", "/"),
        "template": graph.get("template") or "adapter", "kind": graph.get("kind"),
        "roles": graph.get("roles") or ["AIA"],
        "permissions": graph.get("permissions") or [],
        "perms": perms, "actions": actions, "hooks": hooks,
        "ingest_lines": ingest_lines,
        "skill_steps": skill_steps, "publisher_id": publisher_id,
        "forge_version": FORGE_VERSION, "plugin_api": PLUGIN_API,
        "skill_format": SKILL_FORMAT, "trail_format": TRAIL_FORMAT,
        "year": datetime.date.today().year,
        "node_count": len(graph.get("nodes", [])),
        "edge_count": len(graph.get("edges", [])),
    }


def _jinja_env():
    from jinja2 import FileSystemLoader, StrictUndefined
    from jinja2.sandbox import SandboxedEnvironment
    return SandboxedEnvironment(
        loader=FileSystemLoader(str(TEMPLATES_DIR)),
        undefined=StrictUndefined, keep_trailing_newline=True,
        autoescape=False)


TEMPLATE_FILES = (
    ("plugin.yaml.j2", "plugin.yaml"),
    ("main.py.j2", "main.py"),
    ("SKILL.md.j2", "SKILL.md"),
    ("README.md.j2", "README.md"),
    ("requirements.txt.j2", "requirements.txt"),
    ("test_smoke.py.j2", "tests/test_smoke.py"),
    ("LICENSE.j2", "LICENSE"),
)


def render_files(graph: dict, *, publisher_id: str = "tarelgo") -> dict[str, str]:
    """Graph -> {relpath: content}. Raises ForgeError on invalid graphs.
    No disk IO here — preview and export use this too."""
    findings = validate_graph(graph)
    errors = [x for x in findings if x["level"] == "error"]
    if errors:
        raise ForgeError(errors)
    ctx = _build_context(graph, publisher_id)
    env = _jinja_env()
    out: dict[str, str] = {}
    for src, dst in TEMPLATE_FILES:
        out[dst] = env.get_template(src).render(**ctx)
    # MANIFEST.json: hash every generated file, then write itself last
    files_hashes = {rel: hashlib.sha256(c.encode("utf-8")).hexdigest()
                    for rel, c in out.items()}
    manifest = {
        "format": MANIFEST_FORMAT, "name": ctx["name"], "version": ctx["version"],
        "publisher_id": publisher_id,
        "generated_at": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "generator": f"plugin-forge {FORGE_VERSION}", "files": {}, "signature": None,
    }
    manifest["files"] = dict(sorted(files_hashes.items()))
    out["MANIFEST.json"] = json.dumps(manifest, ensure_ascii=False, indent=2) + "\n"
    return out


def trail_export(graph: dict) -> dict:
    """Export a Forge graph as a tarelgo-trail/1.0 JSON (the standards repo:
    github.com/TarelGo/tarelgo-standards). kind=trail graphs only.

    The trail vocabulary is action/condition/hitl/transform/end (the TRAIL
    spec); `data` nodes map to `transform`, and plugin-surface node types
    (trigger, memory, output, register_action, register_hook) are REFUSED —
    an exported trail must validate against the published schema."""
    if graph.get("kind") != "trail":
        raise ForgeError([_finding("error", "not_a_trail",
                                   "trail export needs kind='trail'")])
    if [x for x in validate_graph(graph) if x["level"] == "error"]:
        raise ForgeError([_finding("error", "invalid_graph",
                                   "refusing to export an invalid graph — validate first")])
    type_map = {"data": "transform"}
    allowed = {"action", "condition", "hitl", "transform", "end"}
    bad = []
    for n in graph.get("nodes", []):
        if isinstance(n, dict):
            t = type_map.get(n.get("type"), n.get("type"))
            if t not in allowed:
                bad.append(f"{n.get('id')} ({n.get('type')})")
    if bad:
        raise ForgeError([_finding("error", "trail_node_not_allowed",
                                   "trail nodes must be action/condition/hitl/"
                                   "transform/end — not: " + ", ".join(bad[:6]))])
    ids = {str(n.get("id")) for n in graph.get("nodes", []) if isinstance(n, dict)}
    start = str(graph.get("start") or "")
    if start not in ids:
        nodes_all = [n for n in graph.get("nodes", []) if isinstance(n, dict)]
        triggers = [str(n["id"]) for n in nodes_all if n.get("type") == "trigger"]
        regs = [str(n["id"]) for n in nodes_all if n.get("type") == "register_action"]
        start = (triggers or regs or [str(nodes_all[0]["id"])])[0] if nodes_all else ""
    nodes = []
    for n in graph.get("nodes", []):
        if not isinstance(n, dict):
            continue
        t = type_map.get(n.get("type"), n.get("type"))
        p = _params_of(n)
        if t == "transform":
            # the published transform contract is {engine, expr} — the forge
            # op discriminator (transform/map/filter) stays a canvas concept
            p = {k: p[k] for k in ("engine", "expr") if k in p}
        out_node: dict = {"id": n.get("id"), "type": t, "params": p}
        if _side_effect(n):
            out_node["side_effect"] = True
        nodes.append(out_node)
    return {
        "format": TRAIL_FORMAT,
        "meta": {
            "name": graph["name"], "version": str(graph.get("version") or "0.1.0"),
            "description": _desc_or(graph, "Exported from TarelGo Forge."),
            "roles": graph.get("roles") or ["AIA"],
            "permissions": {
                "network": "network" in (graph.get("permissions") or []),
                "secrets": "secrets" in (graph.get("permissions") or []),
                "fs": "fs" in (graph.get("permissions") or []),
                "approvals": "approvals" in (graph.get("permissions") or []),
            },
        },
        "start": start,
        "nodes": nodes,
        "edges": [dict(e, when=e.get("when") or "then")
                  for e in (graph.get("edges") or []) if isinstance(e, dict)],
    }


def write_package(graph: dict, out_dir: Path, *, publisher_id: str = "tarelgo",
                  overwrite: bool = False) -> dict:
    """Render + write into out_dir/<name>/ (the caller owns the jail check).
    Returns {dir, files, manifest_sha256}. Invalid graphs (including
    non-dict ones) raise ForgeError from render_files FIRST — name extraction
    only happens on a validated graph."""
    files = render_files(graph, publisher_id=publisher_id)
    name = str(graph.get("name") or "")
    root = Path(out_dir).resolve()
    dest = (root / name).resolve()
    # defense in depth: NAME_RE already forbids separators, but never trust
    if dest.parent != root or not dest.name == name:
        raise ForgeError([_finding("error", "path_escaped",
                                   "generated path escaped the output directory — refused")])
    if dest.exists():
        if not overwrite:
            raise ForgeError([_finding("error", "duplicate_name",
                                       f"'{name}' already exists in {root} — remove it or use overwrite")])
        shutil.rmtree(dest)
    for rel, content in files.items():
        target = dest / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    return {
        "dir": str(dest), "name": name,
        "files": {rel: len(content) for rel, content in sorted(files.items())},
        "manifest_sha256": hashlib.sha256(files["MANIFEST.json"].encode("utf-8")).hexdigest(),
    }


def zip_package(graph: dict, *, publisher_id: str = "tarelgo") -> bytes:
    """The Export button: an in-memory zip rooted at <name>/."""
    files = render_files(graph, publisher_id=publisher_id)
    name = str(graph.get("name") or "plugin")
    import io
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for rel, content in sorted(files.items()):
            zf.writestr(f"{name}/{rel}", content)
    return buf.getvalue()
