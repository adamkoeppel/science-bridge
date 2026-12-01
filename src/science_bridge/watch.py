"""Watch Claude Science and emit one line per event worth a human's attention.

Designed to be the command behind Claude Code's Monitor tool: each stdout line
becomes a notification in the hub session, which decides whether to push it to
the phone. Lines are prefixed with a severity so the hub can triage:

    CARD       an approval card / question opened (network, credential, exec, cost, ask_user…)
    CARD_REMINDER / CARD_URGENT   a card still unanswered after the escalation thresholds
    AUTO       a standing rule answered a routine card (no push needed; goes in the digest)
    DIGEST     time for the scheduled morning / evening digest
    NEEDS_YOU  a session's status became awaiting_user_response / awaiting_plan_approval
    FAILED     a session failed / errored / was cancelled
    DONE       a session finished
    STALLED    a running session hasn't changed in --stall-min minutes
    DAEMON     the Claude Science daemon went down or came back
    BACKUP     the nightly backup reported a failure

State persists in ~/.science-bridge/watch-state.json, so restarting the
watcher (Monitor expires every 30 min) never repeats an old event.
"""

from __future__ import annotations

import json
import re
import sqlite3
import sys
import time
from datetime import datetime, timedelta
from typing import Callable

from . import conductor, db, paths, rules
from .api import Client, DaemonError, daemon_status

BAD = set(db.TERMINAL_BAD)
NEEDS = set(db.NEEDS_YOU)


def _label(s: dict) -> str:
    name = s.get("name") or "untitled session"
    proj = s.get("project")
    return f'"{name}"' + (f" [{proj}]" if proj else "")


def diff(prev: dict[str, dict], cur: dict[str, dict], *, now_ms: int, stall_ms: int,
         activity: dict[str, int], stalled: set[str]) -> list[str]:
    """Pure function: events implied by moving from prev -> cur snapshots."""
    events: list[str] = []
    for fid, s in cur.items():
        p = prev.get(fid)
        old, new = (p or {}).get("status"), s["status"]
        short = fid[:8]
        if p is None:
            if new in NEEDS:
                events.append(f"NEEDS_YOU {_label(s)} ({short}) is waiting for you: {new}")
            continue
        if old != new:
            stalled.discard(fid)
            doing = f" — {s['doing'][:140]}" if s.get("doing") else ""
            if new in NEEDS:
                kind = "plan approval" if new == "awaiting_plan_approval" else "your answer / an approval card"
                events.append(f"NEEDS_YOU {_label(s)} ({short}) needs {kind}{doing}")
            elif new in BAD:
                events.append(f"FAILED {_label(s)} ({short}) is {new}{doing}")
            elif new == "completed" and old in ("processing", *NEEDS):
                events.append(f"DONE {_label(s)} ({short}) finished{doing}")
        if new == "processing" and fid not in stalled:
            last = activity.get(fid, s["updated_at"])
            if now_ms - last > stall_ms:
                stalled.add(fid)
                mins = (now_ms - last) // 60000
                events.append(f"STALLED {_label(s)} ({short}) running but no activity for {mins} min")
        elif new == "processing" and fid in stalled and activity.get(fid, 0) > now_ms - stall_ms:
            stalled.discard(fid)
    return events


# Only a FAILED line means the backup failed; e.g. a du warning in the summary is harmless.
_FAIL_RE = re.compile(r"\bFAILED\b")


def backup_events(state: dict) -> list[str]:
    """Report a failed nightly backup once per log modification."""
    log = paths.BACKUP_LOG
    if not log.exists():
        return []
    mtime = int(log.stat().st_mtime)
    if state.get("backup_mtime") == mtime:
        return []
    lines = log.read_text(errors="replace").splitlines()
    starts = [i for i, l in enumerate(lines) if l.startswith("=== ") and l.rstrip().endswith(")") and " start " in l]
    last_run = lines[starts[-1]:] if starts else lines[-15:]
    if not any(re.match(r"=== \S+ done", l) for l in last_run) and not any(_FAIL_RE.search(l) for l in last_run):
        return []  # run still in progress; look again when the log changes
    state["backup_mtime"] = mtime
    bad = [l for l in last_run if _FAIL_RE.search(l)]
    if bad:
        return [f"BACKUP nightly Claude Science backup reported a problem: {bad[0][:160]}"]
    return []


def _card_line(kind: str, c: dict, extra: str = "") -> str:
    name = c.get("session_name") or "untitled session"
    proj = f" [{c['project']}]" if c.get("project") else ""
    return (f'{kind} "{name}"{proj} ({str(c["session_id"])[:8]}) needs approval — {c["summary"][:220]} '
            f"(request {str(c['request_id'])[:12]}){extra}")


def card_step(cards: list[dict], seen: dict, now_ms: int, *, escalate_min: list[int],
              decide: Callable[[dict], dict | None], answer: Callable[[dict, dict], None]) -> list[str]:
    """Events for open approval cards; mutates `seen` ({request_id: {first, level, auto?}}).

    New card: if `decide` returns a rule, `answer` it (AUTO); otherwise CARD.
    Unanswered card: CARD_REMINDER / CARD_URGENT as it crosses each escalation threshold.
    An auto-answered card that is still open 3 min later is handed to the user."""
    events: list[str] = []
    open_ids = set()
    for c in cards:
        rid = str(c["request_id"])
        open_ids.add(rid)
        rec = seen.get(rid)
        if rec is None:
            rec = seen[rid] = {"first": now_ms, "level": 0}
            rule = decide(c)
            if rule:
                try:
                    answer(c, rule)
                    rec["auto"] = rule.get("id", "?")
                    events.append(f'AUTO rule "{rec["auto"]}" answered {rule["decide"]} — "{c.get("session_name") or "untitled session"}" '
                                  f'({str(c["session_id"])[:8]}): {c["summary"][:200]}')
                except Exception as e:  # noqa: BLE001 — fall back to asking the user
                    events.append(_card_line("CARD", c, f' [rule "{rule.get("id")}" matched but answering failed: {str(e)[:120]}]'))
            else:
                events.append(_card_line("CARD", c))
            continue
        age_min = (now_ms - rec["first"]) / 60_000
        if rec.get("auto"):
            if age_min >= 3:
                rule_id = rec.pop("auto")
                events.append(_card_line("CARD", c, f' [rule "{rule_id}" answered it but the card is still open]'))
            continue
        level = sum(1 for t in escalate_min if age_min >= t)
        if level > rec["level"]:
            rec["level"] = level
            kind = "CARD_URGENT" if level >= len(escalate_min) else "CARD_REMINDER"
            events.append(_card_line(kind, c, f" — still waiting after {int(age_min)} min"))
    for rid in list(seen):
        if rid not in open_ids:
            del seen[rid]
    return events


def card_events(cards: list[dict], seen: set[str]) -> tuple[list[str], set[str]]:
    """Plain CARD events for newly opened cards (no rules, no escalation)."""
    events = [_card_line("CARD", c) for c in cards if str(c["request_id"]) not in seen]
    return events, {str(c["request_id"]) for c in cards}


def digest_due(now: datetime, times: list[str], done: dict, window_h: float = 3) -> str | None:
    """Return 'morning'/'evening' (etc.) if a digest slot started within the last `window_h`
    hours and hasn't been sent today. Mutates `done` ({slot: date})."""
    today = now.date().isoformat()
    for t in times:
        try:
            hh, mm = (int(x) for x in str(t).split(":"))
        except ValueError:
            continue
        slot = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
        if slot <= now < slot + timedelta(hours=window_h) and done.get(str(t)) != today:
            done[str(t)] = today
            return "morning" if hh < 12 else "afternoon" if hh < 17 else "evening"
    return None


def run(*, interval: float = 20.0, stall_min: int = 45, once: bool = False, check_backup: bool = True) -> None:
    sp = paths.state_dir() / "watch-state.json"
    try:
        state = json.loads(sp.read_text())
    except (OSError, json.JSONDecodeError):
        state = {}
    prev: dict[str, dict] = state.get("sessions", {})
    stalled: set[str] = set(state.get("stalled", []))
    daemon_up = state.get("daemon_up", True)
    seen_cards = state.get("cards", {})
    if isinstance(seen_cards, list):  # pre-Conductor state: list of ids
        now0 = int(time.time() * 1000)
        seen_cards = {rid: {"first": now0, "level": 0} for rid in seen_cards}
    digests_done: dict = state.get("digests", {})
    first = not prev
    client: Client | None = None

    def emit(line: str) -> None:
        print(f"{datetime.now():%H:%M} {line}", flush=True)

    def answer(card: dict, rule: dict) -> None:
        nonlocal client
        client = client or Client()
        resp = rules.response_for(rule, card)
        client.resolve_input(card["frame_id"], [resp])
        conductor.audit("card_auto_answered", rule=rule.get("id"), kind=card["kind"], decision=rule["decide"],
                        summary=card["summary"][:200], session=str(card["session_id"])[:8],
                        session_name=card.get("session_name"), request_id=str(card["request_id"]))

    while True:
        cfg = conductor.load_config()
        up = bool(daemon_status().get("running"))
        if up != daemon_up:
            emit("DAEMON Claude Science daemon is back up" if up else
                 "DAEMON Claude Science daemon is DOWN — running sessions are paused")
            daemon_up = up
        try:
            with db.connect() as conn:
                cur = db.snapshot(conn)
                activity = {fid: db.latest_activity_ms(conn, fid)
                            for fid, s in cur.items() if s["status"] == "processing"}
                cards = db.pending_cards(conn)
                try:
                    ws = conductor.seed_workstreams(conn)
                except (OSError, ValueError, sqlite3.Error) as e:
                    print(f"watch: workstreams unavailable: {e}", file=sys.stderr, flush=True)
                    ws = []
            rules_cfg = rules.load()

            def decide(c: dict) -> dict | None:
                w = conductor.workstream_for(ws, c["session_id"], c.get("project_id"))
                return rules.evaluate({**(c.get("card") or {}), "kind": c["kind"]}, rules_cfg,
                                      workstream_id=w["id"] if w else None, paused=bool(cfg.get("paused")))

            for e in card_step(cards, seen_cards, int(time.time() * 1000),
                               escalate_min=list(cfg.get("escalate_after_min") or []),
                               decide=decide, answer=answer):
                emit(e)  # cards fire even on the first pass: an open card always needs you
            if not first:
                for e in diff(prev, cur, now_ms=int(time.time() * 1000),
                              stall_ms=stall_min * 60_000, activity=activity, stalled=stalled):
                    emit(e)
            prev, first = cur, False
        except (sqlite3.Error, DaemonError) as e:
            print(f"watch: read failed (will retry): {e}", file=sys.stderr, flush=True)
        slot = digest_due(datetime.now(), list(cfg.get("digest_times") or []), digests_done)
        if slot:
            emit(f"DIGEST {slot} digest is due — call digest(mark=True)")
        if check_backup:
            for e in backup_events(state):
                emit(e)
        state.update(sessions=prev, stalled=sorted(stalled), daemon_up=daemon_up, cards=seen_cards,
                     digests=digests_done)
        sp.write_text(json.dumps(state))
        if once:
            return
        time.sleep(interval)
