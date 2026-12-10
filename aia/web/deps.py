"""TarelGo AIA — element dependency map (v0.4.0).

Answers "what references this element and what breaks if it is deleted" with
real panel links: AIKI bindings (agents holding the connect), templates and
tasks whose action trees address the connect by label. The panel shows the
map in the Connects list (Used by column) and inside the block message that
refuses a delete — every dependent element is a clickable link, so cleaning
up many connects no longer means hunting references by hand.
"""
import json

from .. import config, db
from .app import PANEL

# Action params that may address a connect (core rides the binding; several
# plugin actions take an explicit connect/endpoint label instead).
_CONNECT_PARAM_KEYS = {"connect", "endpoint", "connect_label", "endpoint_label"}


def _walk(node, label_lower: str, hits: list) -> None:
    if isinstance(node, dict):
        for k, v in node.items():
            if (str(k).lower() in _CONNECT_PARAM_KEYS and isinstance(v, str)
                    and v.strip().lower() == label_lower):
                hits.append(v.strip())
            else:
                _walk(v, label_lower, hits)
    elif isinstance(node, list):
        for item in node:
            _walk(item, label_lower, hits)


def tree_mentions(tree_json: str, label: str) -> bool:
    """True if any action inside the tree passes this connect by label."""
    try:
        data = json.loads(tree_json or "{}")
    except ValueError:
        return False
    hits: list = []
    _walk(data, (label or "").strip().lower(), hits)
    return bool(hits)


def connect_dependencies(ep) -> list[dict]:
    """All elements that reference this connect, each with a panel URL."""
    out: list[dict] = []
    label = ep["label"]
    for b in db.q(
            "SELECT b.id bid, b.agent_id, b.window_start, b.window_end, a.name, a.breed "
            "FROM bindings b JOIN agents a ON a.id=b.agent_id WHERE b.endpoint_id=? "
            "ORDER BY b.id", [ep["id"]]):
        out.append({
            "kind": "binding",
            "label": f"{b['name']} ({config.BREEDS[b['breed']]})",
            "url": f"{PANEL}/agents/{b['agent_id']}",
            "detail": f"binding #{b['bid']} {b['window_start']}-{b['window_end']}",
        })
    for t in db.q("SELECT id, name, tree FROM templates ORDER BY id"):
        if tree_mentions(t["tree"], label):
            out.append({"kind": "template", "label": t["name"],
                        "url": f"{PANEL}/templates/{t['id']}/edit",
                        "detail": "action tree addresses this connect"})
    for t in db.q("SELECT t.id, t.name, t.agent_id, t.tree, a.name aname FROM tasks t "
                  "LEFT JOIN agents a ON a.id=t.agent_id ORDER BY t.id"):
        if tree_mentions(t["tree"], label):
            name = (f"{t['aname']} - {t['name']}" if t["aname"] else t["name"])
            out.append({"kind": "task", "label": name,
                        "url": f"{PANEL}/agents/{t['agent_id']}" if t["agent_id"] else PANEL + "/registry",
                        "detail": "action tree addresses this connect"})
    return out


def template_dependencies(tpl_id: int) -> list[dict]:
    """Tasks created from this template (the task keeps its own tree copy,
    so deletion is safe — the column just tells where it is used)."""
    out: list[dict] = []
    for t in db.q("SELECT t.id, t.name, t.agent_id, a.name aname FROM tasks t "
                  "LEFT JOIN agents a ON a.id=t.agent_id WHERE t.template_id=? "
                  "ORDER BY t.id", [tpl_id]):
        out.append({
            "kind": "task",
            "label": (f"{t['aname']} - {t['name']}" if t["aname"] else t["name"]),
            "url": f"{PANEL}/agents/{t['agent_id']}" if t["agent_id"] else PANEL + "/registry",
            "detail": "task created from this template",
        })
    return out
