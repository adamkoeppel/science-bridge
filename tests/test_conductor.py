import json
import sqlite3
from datetime import datetime

import pytest

from science_bridge import conductor, paths, rules
from science_bridge.watch import card_step, digest_due


@pytest.fixture(autouse=True)
def state(tmp_path, monkeypatch):
    monkeypatch.setattr(paths, "STATE_DIR", tmp_path / "state")
    return tmp_path / "state"


RULES = {"enabled": True, "rules": [
    {"id": "sci", "kind": "network", "hosts": ["*.gov", "data.example.org"], "decide": "allow_once"},
    {"id": "keys", "kind": "credential_access", "names": ["A_KEY", "B_KEY"], "decide": "allow_once"},
    {"id": "pkgs", "kind": "local_exec", "tools": ["manage_packages"], "decide": "allow_once"},
    {"id": "spend", "kind": "usage_checkpoint", "max_usd": 20, "decide": "allow_once"},
    {"id": "scoped", "kind": "network", "hosts": ["*.example.org"], "decide": "allow_conversation",
     "workstreams": ["soil"]},
]}


@pytest.mark.parametrize("card,expect", [
    ({"kind": "network", "target": "quickstats.nass.usda.gov"}, "sci"),
    ({"kind": "network", "target": "data.example.org"}, "sci"),
    ({"kind": "network", "url": "https://data.noaa.gov/x?y=1"}, "sci"),
    ({"kind": "network", "target": "usda.gov.evil.com"}, None),
    ({"kind": "network", "target": "bucket.s3.amazonaws.com"}, None),
    ({"kind": "network"}, None),                                   # no host on the card -> ask
    ({"kind": "credential_access", "credential_name": "A_KEY"}, "keys"),
    ({"kind": "credential_access", "names": ["A_KEY", "B_KEY"]}, "keys"),
    ({"kind": "credential_access", "names": ["A_KEY", "GITHUB"]}, None),  # every name must be listed
    ({"kind": "credential_access"}, None),
    ({"kind": "local_exec", "tool": "manage_packages"}, "pkgs"),
    ({"kind": "local_exec", "tool": "bash"}, None),
    ({"kind": "usage_checkpoint", "cost_usd": 12.5}, "spend"),
    ({"kind": "usage_checkpoint", "cost_usd": 40}, None),
    ({"kind": "usage_checkpoint"}, None),                           # no amount -> ask
    ({"kind": "ask", "target": "x.gov"}, None),
])
def test_rule_matching(card, expect):
    r = rules.evaluate(card, RULES)
    assert (r or {}).get("id") == expect


def test_workstream_scoped_rule_and_kill_switches():
    card = {"kind": "network", "target": "api.example.org"}
    assert rules.evaluate(card, RULES, workstream_id="other") is None
    assert rules.evaluate(card, RULES, workstream_id="soil")["id"] == "scoped"
    assert rules.evaluate(card, {**RULES, "enabled": False}, workstream_id="soil") is None
    assert rules.evaluate(card, RULES, workstream_id="soil", paused=True) is None


def test_guardrails_reject_dangerous_rules():
    for bad in ({"kind": "ask", "decide": "allow_once"},
                {"kind": "customize_mutation", "decide": "allow_once"},
                {"kind": "network", "hosts": ["*"], "decide": "allow_always"},
                {"kind": "network", "decide": "allow_once"}):
        with pytest.raises(ValueError):
            rules.validate_rule(bad)
    # a broken rule in the file never matches anything
    assert rules.evaluate({"kind": "ask"}, {"enabled": True, "rules": [{"kind": "ask", "decide": "allow_once"}]}) is None


def test_response_shapes():
    entry = {"tool_id": "toolu_1", "card": {"requestId": "r1"}}
    assert rules.response_for({"decide": "allow_once"}, entry) == {"action": "allow_once", "tool_id": "toolu_1", "requestId": "r1"}
    assert rules.response_for({"decide": "allow_conversation"}, entry)["scope"] == "conversation"
    assert rules.response_for({"decide": "deny"}, {"card": {}}) == {"action": "deny"}


def test_add_rule_persists_disabled(state):
    r = rules.add({"kind": "network", "hosts": ["huggingface.co"], "decide": "allow_once"})
    cfg = rules.load()
    assert cfg["enabled"] is False and cfg["rules"][0]["id"] == r["id"] == "network-1"
    assert rules.set_enabled(True)["enabled"] is True
    actions = [a["action"] for a in conductor.read_audit()]
    assert actions == ["rule_added", "rules_enabled"]


def _card(rid, kind="network", **f):
    return {"request_id": rid, "tool_id": "t", "kind": kind, "summary": f"{kind}: x", "frame_id": "f",
            "session_id": "sess-123456", "session_name": "S", "project": None, "card": {"kind": kind, **f}}


def test_card_step_auto_escalate_and_cleanup():
    seen, answered = {}, []
    decide = lambda c: {"id": "sci", "decide": "allow_once"} if c["card"].get("target") == "x.gov" else None
    answer = lambda c, r: answered.append(c["request_id"])
    t0 = 1_000_000_000
    ev = card_step([_card("a", target="x.gov"), _card("b", target="y.com")], seen, t0,
                   escalate_min=[20, 60], decide=decide, answer=answer)
    assert [e.split()[0] for e in ev] == ["AUTO", "CARD"] and answered == ["a"]
    ev = card_step([_card("b")], seen, t0 + 21 * 60_000, escalate_min=[20, 60], decide=decide, answer=answer)
    assert [e.split()[0] for e in ev] == ["CARD_REMINDER"] and "a" not in seen
    assert card_step([_card("b")], seen, t0 + 30 * 60_000, escalate_min=[20, 60], decide=decide, answer=answer) == []
    ev = card_step([_card("b")], seen, t0 + 61 * 60_000, escalate_min=[20, 60], decide=decide, answer=answer)
    assert [e.split()[0] for e in ev] == ["CARD_URGENT"]
    card_step([], seen, t0 + 62 * 60_000, escalate_min=[20, 60], decide=decide, answer=answer)
    assert seen == {}


def test_card_step_failed_or_ineffective_auto_answer_goes_to_user():
    seen = {}
    def boom(c, r):
        raise RuntimeError("daemon said no")
    ev = card_step([_card("a")], seen, 0, escalate_min=[20], decide=lambda c: {"id": "r", "decide": "allow_once"}, answer=boom)
    assert ev[0].startswith("CARD ") and "answering failed" in ev[0]
    seen = {}
    card_step([_card("a")], seen, 0, escalate_min=[20], decide=lambda c: {"id": "r", "decide": "allow_once"},
              answer=lambda c, r: None)
    ev = card_step([_card("a")], seen, 4 * 60_000, escalate_min=[20], decide=lambda c: None, answer=None)
    assert ev[0].startswith("CARD ") and "still open" in ev[0]


def test_digest_due_once_per_slot():
    done = {}
    assert digest_due(datetime(2026, 11, 24, 7, 59), ["08:00", "18:00"], done) is None
    assert digest_due(datetime(2026, 11, 24, 8, 0), ["08:00", "18:00"], done) == "morning"
    assert digest_due(datetime(2026, 11, 24, 8, 30), ["08:00", "18:00"], done) is None
    assert digest_due(datetime(2026, 11, 24, 12, 0), ["08:00", "18:00"], done) is None  # window passed
    assert digest_due(datetime(2026, 11, 24, 18, 5), ["08:00", "18:00"], done) == "evening"
    assert digest_due(datetime(2026, 11, 25, 8, 1), ["08:00", "18:00"], done) == "morning"


def test_workstreams_seed_sync_and_mapping(tmp_path):
    c = sqlite3.connect(tmp_path / "p.db")
    c.row_factory = sqlite3.Row
    c.executescript("CREATE TABLE projects (id TEXT, name TEXT, updated_at INT);"
                    "INSERT INTO projects VALUES ('p1','Soil models',2),('p2','Yield',1);")
    ws = conductor.seed_workstreams(c)
    assert [w["id"] for w in ws] == ["soil-models", "yield"] and all(w["status"] == "active" for w in ws)
    conductor.update_workstream("soil", goal="v4 scorecard", status="paused")
    c.execute("INSERT INTO projects VALUES ('p3','New one',3)")
    ws = conductor.seed_workstreams(c)                      # adds, never removes or overwrites
    assert [w["id"] for w in ws] == ["soil-models", "yield", "new-one"] and ws[0]["goal"] == "v4 scorecard"
    assert conductor.workstream_for(ws, "abcdef12-x", "p2")["id"] == "yield"
    conductor.assign_session("abcdef12-xyz", "soil")
    ws = conductor.load_workstreams()
    assert conductor.workstream_for(ws, "abcdef12-xyz", "p2")["id"] == "soil-models"
    with pytest.raises(ValueError):
        conductor.update_workstream("soil", level="yolo")
    with pytest.raises(ValueError):
        conductor.find_workstream(ws, "e")                  # ambiguous
