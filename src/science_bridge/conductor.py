"""Conductor state: settings, workstreams, and the audit log.

Everything here is the user's private working data and lives in
~/.science-bridge/ (never in the repo):

    conductor.yaml    settings: paused, digest times, card-escalation thresholds
    workstreams.yaml  the user's workstreams (goal, projects, next step, ...)
    rules.yaml        standing rules for routine approval cards (see rules.py)
    audit.jsonl       one line per action the Conductor took on its own
"""

from __future__ import annotations

import json
import re
import sqlite3
import time
from datetime import datetime
from pathlib import Path

import yaml

from . import paths

LEVELS = ("watch", "propose", "act")
WS_STATUSES = ("active", "paused", "done", "archived")
WS_FIELDS = ("name", "goal", "projects", "sessions", "level", "status", "next", "blocked_on", "notes")

DEFAULT_CONFIG = {
    "paused": False,
    "digest_times": ["08:00", "18:00"],
    "escalate_after_min": [20, 60],
}


def _p(name: str) -> Path:
    return paths.state_dir() / name


def _load_yaml(path: Path, default):
    try:
        data = yaml.safe_load(path.read_text())
    except FileNotFoundError:
        return default
    return default if data is None else data


def _save_yaml(path: Path, data, header: str = "") -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(header + yaml.safe_dump(data, sort_keys=False, allow_unicode=True, width=100))
    tmp.chmod(0o600)
    tmp.replace(path)


# ------------------------------------------------------------------ settings

def load_config() -> dict:
    cfg = dict(DEFAULT_CONFIG)
    cfg.update(_load_yaml(_p("conductor.yaml"), {}) or {})
    return cfg


def save_config(cfg: dict) -> None:
    _save_yaml(_p("conductor.yaml"), cfg, "# Conductor settings. Times are local.\n")


def set_paused(paused: bool) -> dict:
    cfg = load_config()
    cfg["paused"] = bool(paused)
    save_config(cfg)
    audit("conductor_paused" if paused else "conductor_resumed")
    return cfg


# --------------------------------------------------------------- workstreams

_WS_HEADER = """\
# Your Claude Science workstreams. Edit freely, or ask the Conductor from your phone.
#   goal        one line: what "done" looks like
#   projects    Claude Science project ids whose sessions belong here
#   sessions    extra session ids (8-char prefixes are fine) from other projects
#   level       watch | propose | act   (only `watch` is active in this version)
#   status      active | paused | done | archived
#   next        the next step you expect
#   blocked_on  what it is waiting for, if anything
"""


def slug(name: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
    return s[:40].rstrip("-") or "workstream"


def load_workstreams() -> list[dict]:
    data = _load_yaml(_p("workstreams.yaml"), {}) or {}
    return list(data.get("workstreams") or [])


def save_workstreams(ws: list[dict]) -> None:
    _save_yaml(_p("workstreams.yaml"), {"workstreams": ws}, _WS_HEADER)


def _blank(ws_id: str, name: str, projects: list[str]) -> dict:
    return {"id": ws_id, "name": name, "goal": "", "projects": projects, "sessions": [],
            "level": "watch", "status": "active", "next": "", "blocked_on": "", "notes": ""}


def seed_workstreams(conn: sqlite3.Connection) -> list[dict]:
    """Create workstreams.yaml with one workstream per Claude Science project, if it doesn't exist.
    Afterwards, projects created later are added automatically (see sync_projects)."""
    if _p("workstreams.yaml").exists():
        return sync_projects(conn)
    ws, used = [], set()
    for pr in _projects(conn):
        i = slug(pr["name"])
        while i in used:
            i += "-2"
        used.add(i)
        ws.append(_blank(i, pr["name"], [pr["id"]]))
    save_workstreams(ws)
    return ws


def sync_projects(conn: sqlite3.Connection) -> list[dict]:
    """Add a workstream for any project that no workstream covers yet. Never removes anything."""
    ws = load_workstreams()
    covered = {p for w in ws for p in (w.get("projects") or [])}
    used = {w["id"] for w in ws}
    added = False
    for pr in _projects(conn):
        if pr["id"] in covered:
            continue
        i = slug(pr["name"])
        while i in used:
            i += "-2"
        used.add(i)
        ws.append(_blank(i, pr["name"], [pr["id"]]))
        added = True
    if added:
        save_workstreams(ws)
    return ws


def _projects(conn: sqlite3.Connection) -> list[dict]:
    return [dict(r) for r in conn.execute("SELECT id, name FROM projects ORDER BY updated_at DESC")]


def workstream_for(ws: list[dict], session_id: str | None, project_id: str | None) -> dict | None:
    """Explicit session assignment wins over project membership."""
    if session_id:
        for w in ws:
            if any(session_id.startswith(str(s)) for s in (w.get("sessions") or []) if s):
                return w
    if project_id:
        for w in ws:
            if project_id in (w.get("projects") or []):
                return w
    return None


def find_workstream(ws: list[dict], ref: str) -> dict:
    """Match by id, then by case-insensitive substring of id or name. Must be unique."""
    exact = [w for w in ws if w["id"] == ref]
    if exact:
        return exact[0]
    r = ref.lower()
    hits = [w for w in ws if r in w["id"] or r in (w.get("name") or "").lower()]
    if len(hits) != 1:
        raise ValueError(f"workstream {ref!r} matched {len(hits)}: {[w['id'] for w in hits][:8]}")
    return hits[0]


def update_workstream(ref: str, **fields) -> dict:
    ws = load_workstreams()
    w = find_workstream(ws, ref)
    for k, v in fields.items():
        if v is None:
            continue
        if k not in WS_FIELDS:
            raise ValueError(f"unknown field {k!r}; allowed: {WS_FIELDS}")
        if k == "level" and v not in LEVELS:
            raise ValueError(f"level must be one of {LEVELS}")
        if k == "status" and v not in WS_STATUSES:
            raise ValueError(f"status must be one of {WS_STATUSES}")
        w[k] = v
    save_workstreams(ws)
    audit("workstream_updated", workstream=w["id"], fields=sorted(k for k, v in fields.items() if v is not None))
    return w


def add_workstream(name: str, goal: str = "", projects: list[str] | None = None) -> dict:
    ws = load_workstreams()
    i, used = slug(name), {w["id"] for w in ws}
    while i in used:
        i += "-2"
    w = _blank(i, name, list(projects or []))
    w["goal"] = goal
    ws.append(w)
    save_workstreams(ws)
    audit("workstream_added", workstream=i)
    return w


def assign_session(session_id: str, ref: str) -> dict:
    """Pin a session to a workstream (removing it from any other workstream's explicit list)."""
    ws = load_workstreams()
    target = find_workstream(ws, ref)
    for w in ws:
        w["sessions"] = [s for s in (w.get("sessions") or []) if not session_id.startswith(str(s))]
    target.setdefault("sessions", []).append(session_id[:8])
    save_workstreams(ws)
    audit("session_assigned", workstream=target["id"], session=session_id[:8])
    return target


# --------------------------------------------------------------------- audit

def audit(action: str, **details) -> dict:
    rec = {"ts": datetime.now().astimezone().isoformat(timespec="seconds"), "ms": int(time.time() * 1000),
           "action": action, **details}
    p = _p("audit.jsonl")
    with p.open("a") as f:
        f.write(json.dumps(rec, ensure_ascii=False, default=str) + "\n")
    p.chmod(0o600)
    return rec


def read_audit(since_ms: int = 0, limit: int = 200) -> list[dict]:
    try:
        lines = _p("audit.jsonl").read_text().splitlines()
    except FileNotFoundError:
        return []
    out = []
    for line in lines[-5000:]:
        try:
            r = json.loads(line)
        except json.JSONDecodeError:
            continue
        if r.get("ms", 0) >= since_ms:
            out.append(r)
    return out[-limit:]
