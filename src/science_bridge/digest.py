"""Per-workstream digest: what finished, what's running, what's blocked on you, cost."""

from __future__ import annotations

import json
import sqlite3
import time

from . import conductor, db, paths

DAY_MS = 86_400_000


def _state_path():
    return paths.state_dir() / "digest-state.json"


def _load_state() -> dict:
    try:
        return json.loads(_state_path().read_text())
    except (OSError, json.JSONDecodeError):
        return {}


def _brief(s: db.Session) -> dict:
    return {"id": s.id[:8], "name": s.name or "untitled session",
            "doing": (s.status_description or "")[:160] or None}


def build(conn: sqlite3.Connection, *, since_ms: int | None = None, mark: bool = False,
          now_ms: int | None = None) -> dict:
    """Digest since the last marked digest (or the last 24 h). With mark=True, this digest
    becomes the new baseline for the next one (the hub does that for the scheduled digests)."""
    now = now_ms or int(time.time() * 1000)
    state = _load_state()
    since = since_ms or state.get("last_ms") or now - DAY_MS
    costs_then: dict = state.get("costs") or {}
    ws = conductor.seed_workstreams(conn)
    sessions = db.list_sessions(conn, limit=100_000)
    cards = db.pending_cards(conn)

    groups: dict[str, dict] = {}

    def group(w: dict | None) -> dict:
        key = w["id"] if w else "_unassigned"
        if key not in groups:
            groups[key] = {
                "id": key, "name": w["name"] if w else "Not in any workstream",
                "goal": (w or {}).get("goal") or None, "status": (w or {}).get("status", "active"),
                "next": (w or {}).get("next") or None, "blocked_on": (w or {}).get("blocked_on") or None,
                "finished": [], "failed": [], "running": [], "waiting_on_you": [], "open_cards": [],
                "cost_usd": 0.0, "cost_partial": False,
            }
        return groups[key]

    for w in ws:
        group(w)
    for s in sessions:
        w = conductor.workstream_for(ws, s.id, s.project_id)
        g = group(w)
        cost = float(s.total_cost or 0)
        if s.id in costs_then:
            g["cost_usd"] += max(0.0, cost - float(costs_then[s.id]))
        elif s.created_at >= since:
            g["cost_usd"] += cost
        elif s.updated_at >= since and cost:
            g["cost_partial"] = True  # no baseline yet for an older session that changed
        if s.status == "completed" and (s.completed_at or s.updated_at) >= since:
            g["finished"].append(_brief(s))
        elif s.status in db.TERMINAL_BAD and s.updated_at >= since:
            g["failed"].append({**_brief(s), "status": s.status})
        elif s.status == "processing":
            g["running"].append({**_brief(s), "subagents": s.active_children,
                                 "last_update": db.iso(s.updated_at)})
        elif s.status in db.NEEDS_YOU:
            g["waiting_on_you"].append({**_brief(s), "status": s.status})
    by_id = {s.id: s for s in sessions}
    for c in cards:
        s = by_id.get(c["session_id"])
        g = group(conductor.workstream_for(ws, c["session_id"], s.project_id if s else None))
        g["open_cards"].append({"request_id": str(c["request_id"])[:12], "session": c["session_id"][:8],
                                "summary": c["summary"][:200], "since": c.get("created_at")})

    auto = [a for a in conductor.read_audit(since) if a.get("action") == "card_auto_answered"]

    active, quiet = [], []
    for g in groups.values():
        g["cost_usd"] = round(g["cost_usd"], 2)
        busy = any(g[k] for k in ("finished", "failed", "running", "waiting_on_you", "open_cards")) or g["cost_usd"]
        (active if busy else quiet).append(g)
    active.sort(key=lambda g: (-len(g["open_cards"]) - len(g["waiting_on_you"]), -len(g["running"])))

    out = {
        "since": db.iso(since),
        "now": db.iso(now),
        "totals": {
            "finished": sum(len(g["finished"]) for g in active),
            "failed": sum(len(g["failed"]) for g in active),
            "running": sum(len(g["running"]) for g in active),
            "blocked_on_you": sum(len(g["waiting_on_you"]) + len(g["open_cards"]) for g in active),
            "cost_usd": round(sum(g["cost_usd"] for g in active), 2),
            "cost_partial": any(g["cost_partial"] for g in active),
            "auto_answered_cards": len(auto),
        },
        "workstreams": active,
        "quiet_workstreams": [g["name"] for g in quiet if g["status"] == "active" and g["id"] != "_unassigned"],
        "auto_answered": [{k: a.get(k) for k in ("ts", "rule", "kind", "summary", "session", "decision")}
                          for a in auto][-30:],
        "paused": conductor.load_config().get("paused", False),
    }
    if mark:
        p = _state_path()
        p.write_text(json.dumps({"last_ms": now, "costs": {s.id: float(s.total_cost or 0) for s in sessions}}))
        p.chmod(0o600)
    return out


def blocked_on_me(conn: sqlite3.Connection) -> list[dict]:
    """Everything waiting on the user right now, oldest first."""
    ws = conductor.load_workstreams()
    out = []
    for c in db.pending_cards(conn):
        s = db.get_session(conn, c["session_id"])
        w = conductor.workstream_for(ws, c["session_id"], s.project_id if s else None)
        out.append({"type": "card", "workstream": w["name"] if w else None, "session": c["session_id"][:8],
                    "session_name": c["session_name"], "request_id": str(c["request_id"])[:12],
                    "kind": c["kind"], "summary": c["summary"][:240], "since": c.get("created_at")})
    carded = {c["session"] for c in out}
    for s in db.list_sessions(conn, status="active", limit=500):
        if s.status in db.NEEDS_YOU and s.id[:8] not in carded:
            w = conductor.workstream_for(ws, s.id, s.project_id)
            out.append({"type": "plan" if s.status == "awaiting_plan_approval" else "question",
                        "workstream": w["name"] if w else None, "session": s.id[:8], "session_name": s.name,
                        "summary": (s.status_description or "")[:240], "since": db.iso(s.updated_at)})
    return sorted(out, key=lambda x: x.get("since") or "")
