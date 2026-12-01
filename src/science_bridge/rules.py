"""Standing rules for routine approval cards.

Deterministic matching only. A card is answered automatically when, and only
when, a rule the user wrote matches fields that are actually present on the
card. Anything unclear goes to the user. Hard limits, enforced here regardless
of what rules.yaml says:

  * question cards and settings/customization, email, host-folder and
    credential-creation cards are never auto-answered;
  * the only automatic decisions are allow_once, allow for this conversation,
    and deny; never project-wide or "always" grants;
  * nothing is answered while rules are disabled or the Conductor is paused.

rules.yaml:

    enabled: false            # nothing happens until this is true
    rules:
      - id: public-science-data
        kind: network
        hosts: ["*.gov", "data.example.org"]     # "*.x" also matches "x"
        decide: allow_once
      - id: data-api-keys
        kind: credential_access
        names: [MY_API_KEY]                 # every credential on the card must be listed
        decide: allow_once
      - id: package-installs
        kind: local_exec
        tools: [manage_packages]
        decide: allow_once
      - id: small-spend
        kind: usage_checkpoint
        max_usd: 20                         # only if the card states a dollar amount
        decide: allow_once
    # optional on any rule: workstreams: [workstream-id, ...]
"""

from __future__ import annotations

import fnmatch
import json
import sqlite3
from collections import Counter
from urllib.parse import urlparse

from . import paths
from .conductor import _load_yaml, _save_yaml, audit

NEVER_AUTO = frozenset({"ask", "customize_mutation", "contact_email", "credential_request", "host"})
RULE_KINDS = ("network", "credential_access", "local_exec", "usage_checkpoint")
DECIDES = ("allow_once", "allow_conversation", "deny")

_HOST_FIELDS = ("target", "host", "hostname", "domain", "url")
_NAME_FIELDS = ("credential_name", "secret_name", "credential", "credentials", "names", "secret_names", "name")
_USD_FIELDS = ("cost_usd", "spent_usd", "amount_usd", "projected_usd", "estimate_usd", "threshold_usd",
               "cost", "spent", "amount", "estimate")


HEADER = ("# Standing rules for routine Claude Science approval cards (see science_bridge/rules.py).\n"
          "# Nothing is answered automatically while `enabled: false`. Test with: scb rules test\n")


def _path():
    return paths.state_dir() / "rules.yaml"


def load() -> dict:
    data = _load_yaml(_path(), {}) or {}
    return {"enabled": bool(data.get("enabled")), "rules": list(data.get("rules") or [])}


def save(cfg: dict) -> None:
    _save_yaml(_path(), {"enabled": bool(cfg.get("enabled")), "rules": list(cfg.get("rules") or [])}, HEADER)


def add(rule: dict) -> dict:
    validate_rule(rule)
    cfg = load()
    ids = {r.get("id") for r in cfg["rules"]}
    n = len(cfg["rules"]) + 1
    while f"{rule['kind']}-{n}" in ids:
        n += 1
    rule = {"id": rule.get("id") or f"{rule['kind']}-{n}", **{k: v for k, v in rule.items() if k != "id"}}
    cfg["rules"].append(rule)
    save(cfg)
    audit("rule_added", rule=rule)
    return rule


def set_enabled(enabled: bool) -> dict:
    cfg = load()
    cfg["enabled"] = bool(enabled)
    save(cfg)
    audit("rules_enabled" if enabled else "rules_disabled")
    return cfg


def validate_rule(r: dict) -> None:
    kind = r.get("kind")
    if kind in NEVER_AUTO:
        raise ValueError(f"cards of kind {kind!r} always go to you; they can't have rules")
    if kind not in RULE_KINDS:
        raise ValueError(f"kind must be one of {RULE_KINDS}")
    if r.get("decide") not in DECIDES:
        raise ValueError(f"decide must be one of {DECIDES}")
    need = {"network": "hosts", "credential_access": "names", "local_exec": "tools", "usage_checkpoint": "max_usd"}[kind]
    if not r.get(need) and r.get(need) != 0:
        raise ValueError(f"a {kind} rule needs `{need}`")
    if kind == "usage_checkpoint" and not isinstance(r["max_usd"], (int, float)):
        raise ValueError("max_usd must be a number")


# ----------------------------------------------------------------- extraction

def card_host(card: dict) -> str | None:
    for k in _HOST_FIELDS:
        v = card.get(k)
        if isinstance(v, str) and v.strip():
            v = v.strip()
            host = urlparse(v).hostname if "://" in v else v.split("/")[0].split(":")[0]
            return (host or "").lower() or None
    return None


def card_names(card: dict) -> list[str]:
    names: list[str] = []
    for k in _NAME_FIELDS:
        v = card.get(k)
        if isinstance(v, str) and v.strip():
            names.append(v.strip())
        elif isinstance(v, list):
            names += [x.strip() for x in v if isinstance(x, str) and x.strip()]
        if names:
            break
    return names


def card_usd(card: dict) -> float | None:
    for k in _USD_FIELDS:
        v = card.get(k)
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            return float(v)
    return None


def host_matches(host: str, patterns: list[str]) -> bool:
    host = host.lower().rstrip(".")
    for p in patterns:
        p = str(p).lower().strip()
        if fnmatch.fnmatchcase(host, p) or (p.startswith("*.") and host == p[2:]):
            return True
    return False


# ------------------------------------------------------------------- matching

def match(card: dict, rule: dict, workstream_id: str | None = None) -> bool:
    kind = card.get("kind")
    if kind in NEVER_AUTO or kind != rule.get("kind"):
        return False
    if rule.get("workstreams") and workstream_id not in rule["workstreams"]:
        return False
    if kind == "network":
        h = card_host(card)
        return bool(h) and host_matches(h, list(rule.get("hosts") or []))
    if kind == "credential_access":
        names = card_names(card)
        allowed = set(rule.get("names") or [])
        return bool(names) and all(n in allowed for n in names)
    if kind == "local_exec":
        tool = card.get("tool")
        return isinstance(tool, str) and tool in (rule.get("tools") or [])
    if kind == "usage_checkpoint":
        usd = card_usd(card)
        return usd is not None and usd <= float(rule.get("max_usd", -1))
    return False


def evaluate(card: dict, cfg: dict, *, workstream_id: str | None = None, paused: bool = False) -> dict | None:
    """The first valid enabled rule matching this card, or None (= ask the user)."""
    if paused or not cfg.get("enabled"):
        return None
    for r in cfg.get("rules") or []:
        try:
            validate_rule(r)
        except ValueError:
            continue  # a broken rule never matches
        if r.get("enabled", True) and match(card, r, workstream_id):
            return r
    return None


def response_for(rule: dict, card_entry: dict) -> dict:
    """The resolve-input response a rule's decision maps to."""
    d = rule["decide"]
    resp: dict = ({"action": "allow_once"} if d == "allow_once" else
                  {"action": "allow", "scope": "conversation"} if d == "allow_conversation" else
                  {"action": "deny"})
    if card_entry.get("tool_id"):
        resp["tool_id"] = card_entry["tool_id"]
    rid = (card_entry.get("card") or {}).get("requestId")
    if rid:
        resp["requestId"] = rid
    return resp


# ------------------------------------------------------------------- backtest

def history_cards(conn: sqlite3.Connection) -> list[dict]:
    """Past cards the user had to deal with (answered on a card, or left to time out / be
    cancelled), rebuilt from the approval log plus the tool call that raised each one.
    Fields Claude Science doesn't log (e.g. which credential) come back missing, so those
    cards can't match a rule in the backtest."""
    rows = conn.execute(
        "SELECT frame_id, payload FROM events WHERE event_type = 'approval_decision'").fetchall()
    wanted: dict[str, list[dict]] = {}
    for r in rows:
        try:
            p = json.loads(r["payload"])
        except (TypeError, json.JSONDecodeError):
            continue
        if p.get("resolution_source") in ("standing_grant",):
            continue
        wanted.setdefault(r["frame_id"], []).append(p)
    out = []
    for fid, ps in wanted.items():
        tools: dict[str, tuple] = {}
        ids = {p.get("tool_id") for p in ps if p.get("tool_id")}
        if ids:
            for (m,) in conn.execute("SELECT msg_json FROM frame_messages WHERE frame_id = ?", [fid]):
                try:
                    blocks = json.loads(m).get("content") or []
                except (TypeError, json.JSONDecodeError, AttributeError):
                    continue
                for b in blocks:
                    if isinstance(b, dict) and b.get("type") == "tool_use" and b.get("id") in ids:
                        tools[b["id"]] = (b.get("name"), b.get("input") or {})
        for p in ps:
            card = {"kind": p.get("kind")}
            name, inp = tools.get(p.get("tool_id"), (None, {}))
            if card["kind"] == "network" and inp.get("domain"):
                card["target"] = inp["domain"]
            if card["kind"] == "local_exec" and name:
                card["tool"] = name
            card["_outcome"] = p.get("resolution_source")
            card["_approved"] = p.get("approved")
            out.append(card)
    return out


def backtest(conn: sqlite3.Connection, cfg: dict) -> dict:
    cfg = {**cfg, "enabled": True}  # evaluate the draft as if switched on
    cards = history_cards(conn)
    auto, ask = Counter(), Counter()
    by_rule: Counter = Counter()
    asked_hosts: Counter = Counter()
    denied_but_auto = []
    for c in cards:
        r = evaluate(c, cfg)
        if r:
            auto[c["kind"]] += 1
            by_rule[r.get("id", "?")] += 1
            if c.get("_approved") is False and r["decide"] != "deny" and c.get("_outcome") == "user_card":
                denied_but_auto.append({"kind": c["kind"], "target": c.get("target") or c.get("tool")})
        else:
            ask[c["kind"]] += 1
            if c["kind"] == "network" and c.get("target"):
                asked_hosts[c["target"]] += 1
    return {
        "cards": len(cards),
        "auto": sum(auto.values()),
        "ask": sum(ask.values()),
        "auto_by_kind": dict(auto.most_common()),
        "ask_by_kind": dict(ask.most_common()),
        "auto_by_rule": dict(by_rule.most_common()),
        "network_hosts_still_asked": sorted(asked_hosts),
        "you_denied_but_rule_would_allow": denied_but_auto,
    }
