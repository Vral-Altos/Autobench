"""Claude page: Claude Code sessions read from a fake ~/.claude and a fake `claude` command."""

import json
import os
import sys
import time

import pytest
from fastapi.testclient import TestClient

from autobench.app import create_app
from autobench.services import claude_code
from autobench.services.events import bus

SID = "11111111-2222-4333-8444-555555555555"
OTHER = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"
FORK = "99999999-8888-4777-8666-555555555555"

FAKE = r'''#!{python}
import json, sys, time, uuid
args = sys.argv[1:]
text = sys.stdin.read()
import os
open({log!r}, "a").write(json.dumps({{"args": args, "text": text, "token": os.environ.get("CLAUDE_CODE_OAUTH_TOKEN")}}) + "\n")
def out(m): print(json.dumps(m), flush=True)
if args[:2] == ["auth", "status"]:
    import os
    method = os.environ.get("FAKE_CLAUDE_AUTH", "claude.ai")
    print(json.dumps({{"loggedIn": method != "none", "authMethod": method, "subscriptionType": "pro", "email": "x@y"}}))
    sys.exit(0)
sid = args[args.index("--resume") + 1] if "--resume" in args else args[args.index("--session-id") + 1]
if "--fork-session" in args: sid = {fork!r}
out({{"type": "system", "subtype": "init", "session_id": sid, "cwd": "."}})
if os.environ.get("CLAUDE_CODE_OAUTH_TOKEN") == "sk-ant-oat-LIMITED":
    out({{"type": "rate_limit_event", "rate_limit_info": {{"status": "rejected", "unifiedWindows": {{
        "five_hour": {{"utilization": 1.0, "resetsAt": 4102444800, "status": "rejected"}}}}}}}})
    out({{"type": "result", "subtype": "success", "is_error": True, "result": "You've hit your usage limit"}})
    sys.exit(1)
if "SLOW" in text: time.sleep(30)
if "FAIL" in text:
    print("boom", file=sys.stderr); sys.exit(3)
out({{"type": "assistant", "message": {{"content": [{{"type": "tool_use", "id": "t1", "name": "Bash", "input": {{"command": "rm -rf build"}}}}]}}}})
out({{"type": "user", "message": {{"content": [{{"type": "tool_result", "tool_use_id": "t1", "is_error": True, "content": "Permission to use Bash was denied"}}]}}}})
out({{"type": "assistant", "message": {{"content": [{{"type": "text", "text": "You said: " + text}}]}}}})
# like the real CLI, the conversation is saved to the session's transcript
import glob
for f in glob.glob({home!r} + "/projects/*/" + sid + ".jsonl"):
    with open(f, "a") as t:
        t.write(json.dumps({{"type": "user", "origin": {{"kind": "human"}}, "message": {{"role": "user", "content": text}}}}) + "\n")
        t.write(json.dumps({{"type": "assistant", "message": {{"model": "m", "content": [{{"type": "text", "text": "You said: " + text}}]}}}}) + "\n")
out({{"type": "result", "subtype": "success", "is_error": False, "total_cost_usd": 0.01, "duration_ms": 5, "num_turns": 2,
     "permission_denials": [{{"tool_name": "Bash"}}]}})
'''


def _line(**r):
    return json.dumps(r) + "\n"


def _transcript(cwd, sid, name=None, extra=""):
    rows = [
        _line(type="user", cwd=str(cwd), sessionId=sid, origin={"kind": "human"}, timestamp="2026-10-20T01:00:00Z",
              message={"role": "user", "content": "fix the chart labels"}),
        _line(type="user", cwd=str(cwd), isMeta=True, message={"role": "user", "content": "<system-reminder>x"}),
        _line(type="assistant", cwd=str(cwd), timestamp="2026-10-20T01:00:05Z",
              message={"model": "m", "content": [{"type": "text", "text": "Looking at it."},
                                                 {"type": "tool_use", "id": "u1", "name": "Read",
                                                  "input": {"file_path": "/repo/web/chart.dart"}}]}),
        _line(type="user", cwd=str(cwd), message={"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "u1", "is_error": True, "content": "File does not exist"}]}),
        _line(type="assistant", cwd=str(cwd), message={"model": "m", "content": [{"type": "text", "text": "Done."}]}),
        _line(type="ai-title", aiTitle="Chart label fixes", sessionId=sid),
    ]
    if name:
        rows.append(_line(type="custom-title", customTitle=name, sessionId=sid))
    return "".join(rows) + extra


@pytest.fixture
def claude(tmp_path, monkeypatch):
    home = tmp_path / "claude-home"
    work = tmp_path / "work"
    work.mkdir()
    proj = home / "projects" / "-work"
    proj.mkdir(parents=True)
    (proj / f"{SID}.jsonl").write_text(_transcript(work, SID, name="Autobench main"))
    (proj / f"{OTHER}.jsonl").write_text(_transcript(work, OTHER))
    (proj / "not-a-session.jsonl").write_text("{}\n")
    (home / "sessions").mkdir()
    log = tmp_path / "calls.jsonl"
    fake = tmp_path / "claude"
    fake.write_text(FAKE.format(python=sys.executable, log=str(log), fork=FORK, home=str(home)))
    fake.chmod(0o755)
    monkeypatch.setenv("AUTOBENCH_CLAUDE_BIN", str(fake))
    monkeypatch.setenv("AUTOBENCH_SECRET_THING", "do-not-leak")
    from autobench.config import get_settings

    get_settings.cache_clear()
    claude_code._cache.clear()
    claude_code._auth = None
    return {"home": home, "work": work, "log": log}


H = {"X-Autobench": "1"}


@pytest.fixture
def client():
    with TestClient(create_app()) as c:
        yield c


def _wait(pred, timeout=10):
    end = time.time() + timeout
    while time.time() < end:
        if pred():
            return True
        time.sleep(0.05)
    return False


def _calls(claude):
    return [json.loads(l) for l in claude["log"].read_text().splitlines()] if claude["log"].exists() else []


def test_lists_sessions_with_names_titles_and_folders(claude, client):
    r = client.get("/api/claude/sessions", headers=H).json()["sessions"]
    assert {s["id"] for s in r} == {SID, OTHER}
    main = next(s for s in r if s["id"] == SID)
    assert main["name"] == "Autobench main" and main["title"] == "Chart label fixes"
    assert main["cwd"] == str(claude["work"]) and main["project"] == "work" and main["live"] is None
    assert [s["id"] for s in client.get("/api/claude/sessions", params={"q": "autobench"}, headers=H).json()["sessions"]] == [SID]


def test_routes_need_the_local_ui_header(claude, client):
    assert client.get("/api/claude/sessions").status_code == 403
    assert client.post(f"/api/claude/sessions/{SID}/messages", json={"text": "hi"}).status_code == 403


def test_resolves_by_id_prefix_and_name(claude):
    assert claude_code.resolve(SID) == SID
    assert claude_code.resolve("autobench MAIN") == SID
    assert claude_code.resolve("11111111-22") == SID
    with pytest.raises(claude_code.ClaudeError) as e:
        claude_code.resolve("nope")
    assert e.value.status == 404


def test_history_keeps_what_people_typed_and_the_tools_used(claude, client):
    r = client.get("/api/claude/sessions/Autobench main/messages", headers=H).json()
    msgs = r["messages"]
    assert [m["role"] for m in msgs] == ["user", "assistant"]
    assert msgs[0]["text"] == "fix the chart labels"
    parts = msgs[1]["parts"]
    assert parts[0] == {"kind": "text", "text": "Looking at it."}
    assert parts[1]["name"] == "Read" and parts[1]["summary"] == "/repo/web/chart.dart"
    assert parts[1]["error"] == "File does not exist"
    assert parts[2]["text"] == "Done."


def test_sending_resumes_the_session_and_streams_the_reply(claude, client):
    bus.history.clear()
    run = client.post(f"/api/claude/sessions/{SID}/messages", json={"text": "hello there"}, headers=H).json()
    assert run["state"] == "running" and run["session_id"] == SID
    assert _wait(lambda: any(m["type"] == "claude.run" and m["data"]["state"] == "done" for m in bus.history))
    call = _calls(claude)[-1]
    assert call["text"] == "hello there", "the prompt goes on stdin, not the command line"
    a = call["args"]
    assert a[:3] == ["-p", "--resume", SID] and "hello there" not in a
    assert "--dangerously-skip-permissions" in a and "--permission-mode" not in a
    events = [m["data"] for m in bus.history if m["type"] == "claude.event"]
    assert [e["kind"] for e in events] == ["tool", "tool_error", "text"]
    assert events[0]["summary"] == "rm -rf build" and events[2]["text"] == "You said: hello there"
    done = next(m["data"] for m in bus.history if m["type"] == "claude.run" and m["data"]["state"] == "done")
    assert done["result"]["denied"] == ["Bash"] and done["result"]["cost_usd"] == 0.01


def test_the_agent_does_not_get_this_apps_environment(claude, client, tmp_path, monkeypatch):
    env_dump = tmp_path / "env.json"
    fake = tmp_path / "claude"
    fake.write_text(fake.read_text().replace("args = sys.argv[1:]",
                                            f"import os; open({str(env_dump)!r}, 'w').write(json.dumps(dict(os.environ)))\nargs = sys.argv[1:]"))
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-not-used")
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://proxy.example")
    claude_code.send(SID, "hi")
    assert _wait(lambda: not claude_code.runs.active())
    env = json.loads(env_dump.read_text())
    assert not [k for k in env if k.startswith(("AUTOBENCH_", "ALPACA_", "ANTHROPIC_"))]


@pytest.mark.parametrize("method", ["none", "api_key", "apiKeyHelper"])
def test_only_runs_on_the_claude_ai_login(claude, client, monkeypatch, method):
    monkeypatch.setenv("FAKE_CLAUDE_AUTH", method)
    st = client.get("/api/claude/status", headers=H).json()
    assert st["auth"] == {"logged_in": method != "none", "method": method, "subscription": "pro", "ok": False}
    assert "email" not in json.dumps(st)
    r = client.post(f"/api/claude/sessions/{SID}/messages", json={"text": "hi"}, headers=H)
    assert r.status_code == 403 and r.json()["code"] == "auth"
    assert not [c for c in _calls(claude) if "-p" in c["args"]]


def test_runs_on_the_subscription_token(claude, client, monkeypatch):
    """The cloud signs in with the `claude setup-token` token: authMethod oauth_token, no API key."""
    monkeypatch.setenv("FAKE_CLAUDE_AUTH", "oauth_token")
    assert client.get("/api/claude/status", headers=H).json()["auth"]["ok"] is True


def test_refuses_a_token_entry_that_is_an_api_key(tmp_path, monkeypatch):
    f = tmp_path / "tokens.json"
    f.write_text(json.dumps({"good": "sk-ant-oat01-abc", "bad": "sk-ant-api03-abc"}))
    assert claude_code._account_token("good", str(f)) == "sk-ant-oat01-abc"
    assert claude_code._account_token("bad", str(f)) is None


def test_rejects_a_second_message_while_busy(claude, client):
    claude_code.send(SID, "SLOW please")
    try:
        r = client.post(f"/api/claude/sessions/{SID}/messages", json={"text": "again"}, headers=H)
        assert r.status_code == 409 and r.json()["code"] == "busy"
        assert client.get(f"/api/claude/sessions/{SID}", headers=H).json()["running"] is True
    finally:
        assert client.post(f"/api/claude/sessions/{SID}/stop", headers=H).json()["stopped"] == 1
    assert _wait(lambda: not claude_code.runs.active())


def test_a_session_open_in_a_terminal_is_only_continued_as_a_copy(claude, client):
    (claude["home"] / "sessions" / "123.json").write_text(json.dumps({"pid": os.getpid(), "sessionId": SID, "name": "x"}))
    assert client.get(f"/api/claude/sessions/{SID}", headers=H).json()["live"]["pid"] == os.getpid()
    r = client.post(f"/api/claude/sessions/{SID}/messages", json={"text": "hi"}, headers=H)
    assert r.status_code == 409 and r.json()["code"] == "live"
    bus.history.clear()
    run = client.post(f"/api/claude/sessions/{SID}/messages", json={"text": "hi", "fork": True}, headers=H).json()
    assert run["forked_from"] == SID and run["session_id"] is None
    assert _wait(lambda: any(m["type"] == "claude.run" and m["data"]["state"] == "done" for m in bus.history))
    assert "--fork-session" in _calls(claude)[-1]["args"]
    done = next(m["data"] for m in bus.history if m["type"] == "claude.run" and m["data"]["state"] == "done")
    assert done["session_id"] == FORK


def test_new_session_in_a_folder_and_failures_are_reported(claude, client):
    bus.history.clear()
    run = client.post("/api/claude/sessions", json={"cwd": str(claude["work"]), "text": "FAIL now", "name": "Probe"},
                      headers=H).json()
    runs = lambda: [c["args"] for c in _calls(claude) if "-p" in c["args"]]  # noqa: E731
    a = runs()[-1] if _wait(runs) else []
    assert "--session-id" in a and a[a.index("--name") + 1] == "Probe"
    assert _wait(lambda: any(m["type"] == "claude.run" and m["data"]["state"] == "error" for m in bus.history))
    err = next(m["data"] for m in bus.history if m["type"] == "claude.run" and m["data"]["state"] == "error")
    assert err["run_id"] == run["run_id"] and "boom" in err["error"]
    assert client.post("/api/claude/sessions", json={"cwd": "relative/dir", "text": "x"}, headers=H).status_code == 400


def test_missing_claude_command(client, tmp_path):
    r = client.get("/api/claude/status", headers=H).json()
    assert r["available"] is False
    (tmp_path / "claude-home" / "projects" / "-w").mkdir(parents=True)
    (tmp_path / "claude-home" / "projects" / "-w" / f"{SID}.jsonl").write_text(_transcript(tmp_path, SID))
    r = client.post(f"/api/claude/sessions/{SID}/messages", json={"text": "x"}, headers=H)
    assert r.status_code == 503 and r.json()["code"] == "missing"


def test_websocket_refuses_other_sites(client):
    from starlette.websockets import WebSocketDisconnect

    with pytest.raises(WebSocketDisconnect):
        with client.websocket_connect("/ws", headers={"origin": "https://evil.example"}) as ws:
            ws.receive_json()
    with client.websocket_connect("/ws", headers={"origin": "http://127.0.0.1:8000"}) as ws:
        assert ws.receive_json()["type"] == "hello"


def test_the_view_goes_with_the_message_and_is_shown_apart_in_history(claude, client):
    view = {"page": "chart", "symbol": "NVDA", "interval": "1d"}
    client.post(f"/api/claude/sessions/{SID}/messages", json={"text": "what do you see?", "view": view}, headers=H)
    assert _wait(lambda: not claude_code.runs.active())
    prompt = _calls(claude)[-1]["text"]
    assert prompt.startswith("<autobench-view>\n") and prompt.endswith("\n\nwhat do you see?")
    assert json.dumps(view, separators=(",", ":")) in prompt
    last = client.get(f"/api/claude/sessions/{SID}/messages", headers=H).json()["messages"][-2]
    assert last == {"role": "user", "text": "what do you see?", "view": view, "at": None}
    # long result lists are cut to fit
    big = {"page": "screener", "rows": [{"symbol": f"S{i}", "name": "x" * 200} for i in range(500)]}
    assert len(claude_code.with_view("hi", big)) < 13_000


def test_agent_session_is_chosen_and_quick_chat_goes_to_it(claude, client):
    r = client.post("/api/claude/agent/messages", json={"text": "hi"}, headers=H)
    assert r.status_code == 409 and r.json()["code"] == "no_agent"
    assert client.put("/api/claude/agent", json={"session": "Autobench main"}, headers=H).json() == {"session_id": SID}
    st = client.get("/api/claude/status", headers=H).json()
    assert st["agent"] == SID
    assert [s["id"] for s in client.get("/api/claude/sessions", headers=H).json()["sessions"] if s["agent"]] == [SID]
    run = client.post("/api/claude/agent/messages", json={"text": "hi", "view": {"page": "heatmap"}}, headers=H).json()
    assert run["session_id"] == SID
    assert _wait(lambda: not claude_code.runs.active())
    # open in a terminal: the quick chat continues a copy, which then becomes the agent session
    (claude["home"] / "sessions" / "1.json").write_text(json.dumps({"pid": os.getpid(), "sessionId": SID}))
    client.post("/api/claude/agent/messages", json={"text": "again"}, headers=H)
    assert _wait(lambda: not claude_code.runs.active())
    assert "--fork-session" in _calls(claude)[-1]["args"]
    assert client.get("/api/claude/status", headers=H).json()["agent"] == FORK
    assert client.put("/api/claude/agent", json={"session": None}, headers=H).json() == {"session_id": None}


def test_system_prompt_is_edited_versioned_and_appended_to_runs(claude, client):
    assert client.get("/api/claude/system-prompt").status_code in (400, 403)  # needs the UI header
    assert client.get("/api/claude/system-prompt", headers=H).json()["text"] == ""
    # no prompt: the flag is not passed
    client.post(f"/api/claude/sessions/{SID}/messages", json={"text": "one"}, headers=H)
    assert _wait(lambda: not claude_code.runs.active())
    assert "--append-system-prompt-file" not in _calls(claude)[-1]["args"]

    bus.history.clear()
    r = client.put("/api/claude/system-prompt", json={"text": "Lead with the recommendation.\r\n"}, headers=H).json()
    assert r["text"] == "Lead with the recommendation." and r["updated_by"] == "user" and r["history"] == []
    assert any(m["type"] == "claude.system_prompt" for m in bus.history)
    client.post(f"/api/claude/sessions/{SID}/messages", json={"text": "two"}, headers=H)
    assert _wait(lambda: not claude_code.runs.active())
    a = _calls(claude)[-1]["args"]
    path = a[a.index("--append-system-prompt-file") + 1]
    assert open(path).read() == "Lead with the recommendation."
    assert oct(os.stat(path).st_mode & 0o777) == "0o600"

    # the agent rewrites it through MCP; the user's version is kept in the history
    from autobench import mcp_server
    assert json.loads(mcp_server.get_system_prompt())["text"] == "Lead with the recommendation."
    with pytest.raises(Exception):
        mcp_server.update_system_prompt("x", reason=" ")
    mcp_server.update_system_prompt("Lead with the recommendation.\nAlways state the stop.", reason="User asked for stops")
    p = client.get("/api/claude/system-prompt", headers=H).json()
    assert p["updated_by"] == "agent" and p["note"] == "User asked for stops"
    assert [v["text"] for v in p["history"]] == ["Lead with the recommendation."] and p["history"][0]["by"] == "user"
    assert client.put("/api/claude/system-prompt", json={"text": "x" * (claude_code.PROMPT_MAX + 1)}, headers=H).status_code == 400


def test_cloud_account_token_and_home_reach_claude_but_secrets_do_not(tmp_path, monkeypatch):
    import json as _json

    from autobench.config import get_settings
    from autobench.services import claude_code

    tokens = tmp_path / "tokens.json"
    tokens.write_text(_json.dumps({"pers": "sk-ant-oat01-123", "other": "x"}))
    monkeypatch.setenv("AUTOBENCH_CLAUDE_TOKEN_REF", "pers")
    monkeypatch.setenv("AUTOBENCH_CLAUDE_TOKENS_FILE", str(tokens))
    monkeypatch.setenv("IBKR_PASSWORD", "s3cret")
    monkeypatch.setenv("ALPACA_API_SECRET_KEY", "k")
    get_settings.cache_clear()
    env = claude_code._env()
    assert env["CLAUDE_CODE_OAUTH_TOKEN"] == "sk-ant-oat01-123"
    assert env["CLAUDE_CONFIG_DIR"] == str(claude_code.home())
    assert "IBKR_PASSWORD" not in env and "ALPACA_API_SECRET_KEY" not in env
    monkeypatch.setenv("AUTOBENCH_CLAUDE_TOKEN_REF", "missing")
    get_settings.cache_clear()
    assert "CLAUDE_CODE_OAUTH_TOKEN" not in claude_code._env()


# --- account rotation: the Vral Altos account machinery (claude_accounts) ----------------------------------------


class FakeMeshDoc:
    """The platform `agent_mesh/state` document: versioned, so writes are transactions as in FirestoreStateStore."""

    def __init__(self, state):
        self.state, self.version, self.conflicts = state, 1, 0

    def load(self):
        return json.loads(json.dumps(self.state)), str(self.version)

    def save(self, state, version):
        if self.conflicts:  # another writer got there first
            self.conflicts -= 1
            self.version += 1
            return False
        if version != str(self.version):
            return False
        self.state, self.version = state, self.version + 1
        return True


@pytest.fixture
def pool(monkeypatch):
    from autobench.services import claude_accounts

    doc = FakeMeshDoc({"accounts": [{"id": "mac", "label": "OBSiD", "tokenRef": "account-mac"},
                                    {"id": "pers", "label": "SiD", "tokenRef": "account-pers"},
                                    {"id": "work", "label": "Work", "tokenRef": "account-work"},
                                    {"id": "old", "label": "Old host login", "tokenRef": None}],
                       "usage": {}, "pin": None, "sessions": [{"id": "s1", "keep": "me"}]})
    tokens = {"account-mac": "sk-ant-oat01-mac", "account-pers": "sk-ant-oat01-pers", "account-work": "sk-ant-oat01-work"}
    monkeypatch.setattr(claude_accounts, "_pooled", lambda: True)
    monkeypatch.setattr(claude_accounts, "_firestore_load", doc.load)
    monkeypatch.setattr(claude_accounts, "_firestore_save", doc.save)
    monkeypatch.setattr(claude_accounts, "_fetch_tokens", lambda: tokens)
    monkeypatch.setattr(claude_code, "WAIT_POLL", 0.05)
    claude_accounts.refresh()
    claude_accounts._last.clear()
    return {"doc": doc, "state": doc.state, "tokens": tokens}


def _usage(five, resets_in_h=2.0, status="allowed", seven=0.1):
    from datetime import datetime, timedelta, timezone

    now = datetime.now(timezone.utc)
    iso = lambda t: t.isoformat().replace("+00:00", "Z")
    return {"fiveHour": {"utilization": five, "resetsAt": iso(now + timedelta(hours=resets_in_h)), "status": status},
            "sevenDay": {"utilization": seven, "resetsAt": iso(now + timedelta(days=3)), "status": "allowed"},
            "limitedUntil": None, "updatedAt": iso(now)}


def _limited(u, minutes_ago=0):
    from datetime import datetime, timedelta, timezone

    u["fiveHour"]["status"] = "rejected"
    u["fiveHour"]["utilization"] = 1.0
    u["limitedUntil"] = u["fiveHour"]["resetsAt"]
    u["updatedAt"] = (datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)).isoformat().replace("+00:00", "Z")
    return u


def test_rotation_is_the_mesh_rule_and_honours_the_mesh_pin(pool):
    from autobench.services import claude_accounts as ca

    u = pool["doc"].state["usage"]
    assert [a["id"] for a in ca.accounts(pool["doc"].state)] == ["mac", "pers", "work"], "token-less entries are ignored"
    u["mac"] = _usage(0.97)  # at switchAt of its 5-hour window
    u["pers"] = _usage(0.5, resets_in_h=0.5)  # resets soon with room left: spend it
    u["work"] = _usage(0.1, resets_in_h=4)
    ca.refresh()
    assert ca.choose()["id"] == "pers"
    u["pers"] = _usage(0.8, resets_in_h=0.5)  # under 30% left: the most headroom instead
    ca.refresh()
    assert ca.choose()["id"] == "work"
    u["mac"] = _usage(0.9)  # near, not at switchAt: the 5-hour window is only left at 96%
    u["work"] = _usage(0.95, seven=0.9)  # its 7-day window is near
    u["pers"] = _usage(0.92, seven=0.9)
    ca.refresh()
    assert ca.choose()["id"] == "mac"
    # the operator's pool-wide pin (claude_account_use scope all) holds, until its 5-hour window reaches switchAt
    pool["doc"].state["pin"] = {"accountId": "work", "setBy": "operator", "setAt": "2026-12-22T00:00:00Z"}
    ca.refresh()
    assert ca.choose()["id"] == "work"
    u["work"] = _usage(0.97)
    ca.refresh()
    assert ca.choose()["id"] == "mac"
    # a session stays on the account it last ran on (prompt cache) while that is fresh
    pool["doc"].state["pin"] = None
    u.update(mac=_usage(0.2, resets_in_h=3), pers=_usage(0.2, resets_in_h=2), work=_usage(0.2, resets_in_h=4))
    ca.refresh()
    ca._last["sess"] = "work"
    assert ca.choose()["id"] == "pers" and ca.choose(session="sess")["id"] == "work"


def test_last_resort_is_the_mesh_rule(pool):
    """The table of meshes/agent_mesh/test/last_resort_test.dart: change both together."""
    from datetime import timedelta

    from autobench.services import claude_accounts as ca

    now = ca._now()

    def use(five, week=0.2, reset=4, refused=None):
        resets = ca._iso(now + timedelta(hours=reset))
        return {"fiveHour": {"utilization": five, "resetsAt": resets, "status": "allowed"},
                "sevenDay": {"utilization": week, "resetsAt": ca._iso(now + timedelta(days=3)), "status": "allowed"},
                "limitedUntil": None if refused is None else resets,
                "updatedAt": ca._iso(now - timedelta(minutes=refused or 0))}

    def state(x, y, z, marked=("z",), pin=None):
        return {"accounts": [{"id": i, "label": i.upper(), "tokenRef": f"account-{i}"} for i in "xyz"],
                "usage": {"x": x, "y": y, "z": z}, "lastResort": list(marked), "pin": pin}

    empty = use(0)
    soon = use(0, reset=0.5)
    cases = [
        ("ordinary first, though the last resort is empty and resets soon", state(use(0.6), use(0.9), soon), None, "x"),
        ("ordinary accounts near their 7-day limit come before it", state(use(0.1, week=0.95), use(0.97), empty), None, "x"),
        ("one at its 5-hour limit, one with its week used up", state(use(0.96), use(0.1, week=1), empty), None, "z"),
        ("refused a while ago is not room", state(use(0.1, refused=11), use(0.1, refused=11), empty), None, "z"),
        ("a last resort near its own 7-day limit", state(use(0.97), use(0.98), use(0.1, week=0.99)), None, "z"),
        ("work on it goes back once an ordinary account has real room", state(use(0.97), use(0.7), empty), "z", "y"),
        ("... though that one is near its 7-day limit", state(use(0.97), use(0.1, week=0.9), empty), "z", "y"),
        ("... not for a sliver of the 5-hour window", state(use(0.97), use(0.9), empty), "z", "z"),
        ("... nor of the 7-day one", state(use(0.97), use(0.1, week=0.99), empty), "z", "z"),
        ("but new work takes the sliver", state(use(0.97), use(0.9), empty), None, "y"),
        ("a warm session is not drawn to it", state(use(0.6), use(0.97), soon), "x", "x"),
        ("a pin to it wins", state(use(0), use(0), use(0.5, week=0.9), pin={"accountId": "z"}), None, "z"),
        ("all marked: as if none were", state(use(0.6), use(0.9), soon, marked="xyz"), None, "z"),
    ]
    for name, s, prefer, expected in cases:
        for heavy in (False, True):
            assert ca.choose_in(s, now, prefer=prefer, heavy=heavy)["id"] == expected, name

    s = state(use(1, refused=1), use(1, refused=1), empty)
    assert ca.has_room(s, now)
    s["usage"]["z"] = use(1, refused=1)
    assert not ca.has_room(s, now)
    with pytest.raises(ca.AllAccountsLimited):
        ca.choose_in(s, now)


def test_the_last_resort_mark_is_read_beside_the_state_and_never_written_into_it(monkeypatch):
    import httpx

    from autobench.services import claude_accounts as ca
    from autobench.services import gcp

    state = {"accounts": [{"id": i, "label": i, "tokenRef": f"account-{i}"} for i in ("obsid", "pers")], "usage": {}}
    wrote = []

    def handle(request):
        if request.method == "POST":
            wrote.append(json.loads(request.content)["writes"][0])
            return httpx.Response(200, json={})
        if request.url.path.endswith("/agent_mesh/account_policy"):
            return httpx.Response(200, json={"fields": {"lastResort": gcp.encode(["pers"])}})
        return httpx.Response(200, json={"fields": {"json": gcp.encode(json.dumps(state))},
                                         "updateTime": "2026-12-25T00:00:00Z"})

    real = httpx.Client
    monkeypatch.setattr(httpx, "Client", lambda **k: real(transport=httpx.MockTransport(handle)))
    monkeypatch.setattr(gcp, "headers", lambda *a: {})
    monkeypatch.setattr(ca, "_pooled", lambda: True)
    ca.refresh()
    assert ca.choose()["id"] == "obsid"
    assert [a["lastResort"] for a in ca.status()["accounts"]] == [False, True]
    ca.record("obsid", {"utilization": 0.5, "resetsAt": None, "status": "allowed"}, None, False, False)
    assert wrote[0]["update"]["name"].endswith("/agent_mesh/state")
    assert "lastResort" not in json.loads(gcp.decode(wrote[0]["update"]["fields"]["json"]))


def test_an_account_near_its_weekly_limit_still_takes_waiting_runs(claude, client, pool):
    from autobench.services import claude_accounts as ca

    now = ca._now()
    u = pool["doc"].state["usage"]
    u.update(mac=_limited(_usage(1.0)), work=_limited(_usage(1.0)), pers=_usage(0.0, seven=0.92))
    assert ca.is_near_limit(pool["doc"].state, "pers", now) and ca.has_room(pool["doc"].state, now)
    u["pers"] = _usage(0.0, seven=1.0)
    assert not ca.has_room(pool["doc"].state, now)


def test_runs_use_the_vral_altos_model_defaults(claude, client, pool):
    client.post(f"/api/claude/sessions/{SID}/messages", json={"text": "hi"}, headers=H)
    assert _wait(lambda: not claude_code.runs.active())
    a = [c for c in _calls(claude) if "-p" in c["args"]][-1]["args"]
    assert a[a.index("--model") + 1] == "claude-opus-5-6"
    assert a[a.index("--fallback-model") + 1] == "claude-sonnet-5-6"
    settings = json.loads(a[a.index("--settings") + 1])
    assert settings == {"effortLevel": "medium", "modelSettings": {"claude-opus-5-6": {"effortLevel": "medium"},
                                                                   "claude-sonnet-5-6": {"effortLevel": "high"}}}


def test_a_run_writes_its_usage_into_the_shared_state(claude, client, pool):
    doc = pool["doc"]
    r = client.post(f"/api/claude/sessions/{SID}/messages", json={"text": "hello"}, headers=H).json()
    assert _wait(lambda: claude_code.runs.get(r["run_id"]).state != "running")
    # the fake reports no windows on success: a run that went through clears nothing it did not see
    assert doc.state["usage"][r["account"]]["limitedUntil"] is None
    assert doc.state["sessions"] == [{"id": "s1", "keep": "me"}], "the rest of the mesh state is kept"


def test_a_run_refused_for_usage_continues_on_another_account(claude, client, pool):
    from autobench.services import claude_accounts as ca

    pool["tokens"]["account-pers"] = "sk-ant-oat-LIMITED"
    pool["doc"].state["usage"] = {"mac": _usage(0.99), "pers": _usage(0.2, resets_in_h=0.5), "work": _usage(0.4)}
    pool["doc"].conflicts = 1  # the mesh writes the state in between: the usage write retries
    ca.refresh()
    r = client.post(f"/api/claude/sessions/{SID}/messages", json={"text": "hello"}, headers=H).json()
    assert r["account"] == "pers"
    assert _wait(lambda: (run := claude_code.runs.get(r["run_id"])) and run.state != "running")
    run = claude_code.runs.get(r["run_id"])
    assert run.state == "done" and run.account == "work" and run.tried == ["pers", "work"]
    calls = [c for c in _calls(claude) if "-p" in c["args"]]
    assert [c["token"] for c in calls] == ["sk-ant-oat-LIMITED", "sk-ant-oat01-work"]
    assert calls[1]["args"][:4] == calls[0]["args"][:4] and calls[1]["text"] == "hello"
    # the refusal is in the shared state: Genie's claude_accounts and every rotation see it
    pers = pool["doc"].state["usage"]["pers"]
    assert pers["limitedUntil"] == "2100-01-01T00:00:00Z" and pers["fiveHour"]["status"] == "rejected"
    st = ca.status()
    assert not next(a for a in st["accounts"] if a["id"] == "pers")["canRun"] and st["next"] == "work"


def test_every_account_limited_waits_for_the_reset_instead_of_failing(claude, client, pool):
    from autobench.services import claude_accounts as ca

    u = pool["doc"].state["usage"]
    for a in ("mac", "pers", "work"):
        u[a] = _limited(_usage(1.0, resets_in_h=1 + len(a) / 10))
    ca.refresh()
    bus.history.clear()
    r = client.post(f"/api/claude/sessions/{SID}/messages", json={"text": "hi"}, headers=H)
    assert r.status_code == 200 and r.json()["state"] == "running" and r.json()["waiting_until"]
    run = claude_code.runs.get(r.json()["run_id"])
    time.sleep(0.3)
    assert run.state == "running" and not [c for c in _calls(claude) if "-p" in c["args"]], "nothing runs before the reset"
    assert any(m["type"] == "claude.event" and "usage limit" in m["data"].get("text", "") for m in bus.history)
    # the first account's limit passes: the run starts there
    pool["doc"].state["usage"]["mac"] = _usage(0.0, resets_in_h=5)
    assert _wait(lambda: run.state != "running")
    assert run.state == "done" and run.account == "mac" and run.waiting_until is None
    assert [c["token"] for c in _calls(claude) if "-p" in c["args"]] == ["sk-ant-oat01-mac"]


def test_a_refused_run_with_no_account_left_resumes_after_the_reset(claude, client, pool):
    from autobench.services import claude_accounts as ca

    pool["tokens"]["account-pers"] = "sk-ant-oat-LIMITED"
    u = pool["doc"].state["usage"]
    u.update(mac=_limited(_usage(1.0, resets_in_h=3)), work=_limited(_usage(1.0, resets_in_h=4)),
             pers=_usage(0.2, resets_in_h=0.5))
    ca.refresh()
    r = client.post(f"/api/claude/sessions/{SID}/messages", json={"text": "hello"}, headers=H).json()
    run = claude_code.runs.get(r["run_id"])
    assert _wait(lambda: run.waiting_until is not None)
    assert run.state == "running"
    pool["doc"].state["usage"]["work"] = _usage(0.1, resets_in_h=5)  # work's window resets
    assert _wait(lambda: run.state != "running")
    assert run.state == "done" and run.account == "work"
    calls = [c for c in _calls(claude) if "-p" in c["args"]]
    assert [c["token"] for c in calls] == ["sk-ant-oat-LIMITED", "sk-ant-oat01-work"]
    assert "--resume" in calls[1]["args"]


def test_a_waiting_run_can_be_stopped(claude, client, pool):
    from autobench.services import claude_accounts as ca

    for a in ("mac", "pers", "work"):
        pool["doc"].state["usage"][a] = _limited(_usage(1.0))
    ca.refresh()
    r = client.post(f"/api/claude/sessions/{SID}/messages", json={"text": "hi"}, headers=H).json()
    assert client.post(f"/api/claude/sessions/{SID}/stop", headers=H).json() == {"stopped": 1}
    time.sleep(0.2)
    assert claude_code.runs.get(r["run_id"]).state == "stopped"
    assert not [c for c in _calls(claude) if "-p" in c["args"]]


def test_the_picker_sets_the_vral_altos_pin_until_set_back_to_auto(claude, client, pool):
    doc = pool["doc"]
    st = client.get("/api/claude/accounts", headers=H).json()
    assert st["mode"] == "auto" and st["shared"]
    st = client.put("/api/claude/accounts", json={"account": "SiD", "hours": 2}, headers=H).json()
    assert st["mode"] == "pinned" and st["pin"]["accountId"] == "pers" and st["next"] == "pers"
    assert doc.state["pin"]["accountId"] == "pers" and doc.state["pin"]["setBy"] == "user" and doc.state["pin"]["until"]
    r = client.post(f"/api/claude/sessions/{SID}/messages", json={"text": "hi"}, headers=H).json()
    assert r["account"] == "pers"
    _wait(lambda: not claude_code.runs.active())
    # a limited pinned account gives way until it resets, as in the mesh
    doc.state["usage"]["pers"] = _limited(_usage(1.0))
    assert client.get("/api/claude/accounts?refresh=true", headers=H).json()["next"] != "pers"
    assert client.put("/api/claude/accounts", json={"account": "nobody"}, headers=H).status_code == 400
    assert client.put("/api/claude/accounts", json={"account": "auto"}, headers=H).json()["mode"] == "auto"
    assert doc.state["pin"] is None and doc.state["sessions"] == [{"id": "s1", "keep": "me"}]
    assert client.get("/api/claude/accounts").status_code in (401, 403), "the picker takes the local-UI guard"


def test_runs_get_autobench_and_financier_mcps(claude, client, tmp_path, monkeypatch):
    from autobench import iap
    from autobench.config import get_settings

    fin = tmp_path / "financier_mcp"
    fin.write_text("#!/bin/sh\n")
    monkeypatch.setenv("AUTOBENCH_FINANCIER_MCP", str(fin))
    get_settings.cache_clear()
    r = client.post(f"/api/claude/sessions/{SID}/messages", json={"text": "hi"}, headers=H).json()
    _wait(lambda: not claude_code.runs.active())
    args = [c for c in _calls(claude) if "-p" in c["args"]][-1]["args"]
    cfg = json.loads(open(args[args.index("--mcp-config") + 1]).read())["mcpServers"]
    assert cfg["autobench"]["url"].endswith("/mcp") and cfg["autobench"]["headers"][iap.INTERNAL_HEADER]
    assert cfg["financier"] == {"type": "stdio", "command": str(fin), "args": [], "env": {"VA_AGENT": "autobench"}}
    assert oct(os.stat(args[args.index("--mcp-config") + 1]).st_mode & 0o777) == "0o600"
    assert r["account"] == "default", "no pool: the current Claude login"


def test_agent_can_read_and_pick_accounts_over_mcp(pool):
    from autobench import mcp_server

    st = json.loads(mcp_server.claude_accounts_status())
    assert [a["id"] for a in st["accounts"]] == ["mac", "pers", "work"]
    assert "sk-ant" not in json.dumps(st), "tokens never leave the server"
    json.loads(mcp_server.claude_account_use("work", reason="user asked"))
    assert json.loads(mcp_server.claude_accounts_status())["pin"]["setBy"] == mcp_server.AUTHOR
    assert pool["doc"].state["pin"]["reason"] == "user asked"
