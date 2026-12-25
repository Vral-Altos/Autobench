"""Which Claude account an Autobench run uses: the Vral Altos account machinery, not a copy of it (operator, 22/12/26:
"move Autobench, especially the Autobench agent, onto the same Claude account machinery the rest of Vral Altos uses").

One source of truth: the agent mesh's state document `agent_mesh/state` in the platform database (a `json` field
holding MeshState: `accounts`, `usage`, `pin`, ...). Autobench reads it for every choice, writes each run's usage into
`usage` (so `claude_accounts` in Genie, its meters and rotation all count Autobench's work), and its account picker
sets the same pool-wide `pin` as `claude_account_use` with scope "all". Writes are transactions on the document's
update time, as FirestoreStateStore (meshes/agent_mesh/lib/src/firestore_state_store.dart) does; every other key of
the state is kept as read. Which accounts are a last resort is in a document of its own, `agent_mesh/account_policy`
(mesh builds from before 25/12/26 would drop it from the state); Autobench only reads it, into `lastResort`. Tokens come from the shared `claude-tokens` secret (mounted file in the cloud).

The selection rule is a faithful port of AccountPool (meshes/agent_mesh/lib/src/account_pool.dart) — keep the two in
step. Autobench's runs are agent turns: Workload.light, preferring the account the session last ran on.

Without the pool (AUTOBENCH_CLAUDE_POOL=0: tests, a machine with no platform access) the same MeshState-shaped
document lives in Autobench's own state, so there is still one code path.
"""

from __future__ import annotations

import base64
import json
import logging
import re
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

from .. import db
from ..config import get_settings
from .events import bus

log = logging.getLogger(__name__)

POOL_DOC = "agent_mesh/state"
POLICY_DOC = "agent_mesh/account_policy"  # {lastResort: [account ids]}, written by the mesh (`setLastResort`)
DATABASE = "platform"
_LOCAL_KEY = "claude:mesh-state"  # the stand-in document without the pool
SECRET = "claude-tokens"
OAUTH_TOKEN_PREFIX = "sk-ant-oat"

# AccountPool's constants (account_pool.dart)
NEAR_LIMIT = 0.85  # nearLimitAt: of the 7-day window
SWITCH_AT = 0.96  # switchAt: of the 5-hour window
RECHECK_AFTER = timedelta(minutes=10)
EXPIRING_WITHIN = timedelta(hours=1)
EXPIRING_HEADROOM = 0.5
LIGHT_MIN_HEADROOM = 0.3
RETURN_FIVE_HOUR_LEFT = 0.25
RETURN_SEVEN_DAY_LEFT = 0.02
CURRENT_LOGIN = {"id": "default", "label": "Current Claude login", "tokenRef": None}

LIMIT_TEXT = re.compile(r"usage limit|hit your (\S+ )?limit|limit reached|rate.?limit", re.I)

_cache: dict[str, tuple[float, Any]] = {}
_lock = threading.Lock()
_state_lock = threading.Lock()  # runs finish on their own threads
_last: dict[str, str] = {}  # session id -> the account it last ran on (AccountPool.choose's `prefer`)


class AccountError(ValueError):
    def __init__(self, message: str, status: int = 400, code: str | None = None):
        super().__init__(message)
        self.status = status
        self.code = code


class AllAccountsLimited(AccountError):
    """Every account is at or past a usage limit (account_pool.dart's AllAccountsLimited)."""

    def __init__(self, earliest_reset: datetime | None, labels: list[str]):
        when = f"; the earliest resets at {_iso(earliest_reset)}" if earliest_reset else ""
        msg = f"Every Claude account is at its usage limit{when}."
        if len(labels) == 1:
            msg += (f" Only one Claude account ({labels[0]}) is registered, so there is no other account to rotate to.")
        super().__init__(msg, 429, "limited")
        self.earliest_reset = earliest_reset


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _time(v: Any) -> datetime | None:
    if not v:
        return None
    try:
        t = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
    except ValueError:
        return None
    # times written before 13/12/26 have no offset (the Mac's local time)
    return t.astimezone(timezone.utc)


def _iso(t: datetime | None) -> str | None:
    return t.astimezone(timezone.utc).isoformat().replace("+00:00", "Z") if t else None


def _project() -> str:
    s = get_settings()
    return (s.autobench_state_project or s.autobench_firebase_project or s.autobench_cloud_sync_project
            or "vral-altos")


def _pooled() -> bool:
    return bool(get_settings().autobench_claude_pool and _project())


# ------------------------------------------------------------------------------------------- the store


class StoreConflict(RuntimeError):
    pass


def _firestore_load() -> tuple[dict, str | None]:
    """The mesh state, with the policy document's `lastResort`, and the state document's update time (None: no
    document yet)."""
    import httpx

    from . import gcp

    with httpx.Client(timeout=10) as c:
        def get(path: str) -> dict:
            r = c.get(f"{gcp.firestore_base(_project(), DATABASE)}/{path}", headers=gcp.headers(c, _project()))
            if r.status_code == 404:
                return {}
            if r.status_code >= 400:
                raise gcp.GcpError(f"Firestore read of {path} failed ({r.status_code})")
            return r.json()

        body, policy = get(POOL_DOC), get(POLICY_DOC)
    raw = (body.get("fields") or {}).get("json")
    text = gcp.decode(raw) if raw else None
    state = json.loads(text) if isinstance(text, str) else {}
    marked = (policy.get("fields") or {}).get("lastResort")
    state["lastResort"] = (gcp.decode(marked) if marked else None) or []
    return state, body.get("updateTime")


def _firestore_save(state: dict, update_time: str | None) -> bool:
    """Writes [state] if the document is still at [update_time]; False when someone else wrote first."""
    import httpx

    from . import gcp

    state = {k: v for k, v in state.items() if k != "lastResort"}  # not this document's
    write = {"update": {"name": gcp.doc_name(_project(), DATABASE, POOL_DOC),
                        "fields": {"json": gcp.encode(json.dumps(state)), "updatedAt": gcp.encode(_now())}},
             "updateMask": {"fieldPaths": ["json", "updatedAt"]},
             "currentDocument": {"updateTime": update_time} if update_time else {"exists": False}}
    with httpx.Client(timeout=10) as c:
        r = c.post(f"{gcp.firestore_base(_project(), DATABASE)}:commit", json={"writes": [write]},
                   headers=gcp.headers(c, _project()))
    if r.status_code in (400, 409) and ("FAILED_PRECONDITION" in r.text or "ALREADY_EXISTS" in r.text
                                         or r.status_code == 409):
        return False
    if r.status_code >= 400:
        raise gcp.GcpError(f"Firestore write of {POOL_DOC} failed ({r.status_code}): {r.text[:200]}")
    return True


def _load() -> tuple[dict, str | None]:
    if not _pooled():
        return db.state_get(_LOCAL_KEY) or {}, "local"
    return _firestore_load()


def _save(state: dict, version: str | None) -> bool:
    if not _pooled():
        db.state_set(_LOCAL_KEY, state)
        return True
    return _firestore_save(state, version)


def read() -> dict:
    """The mesh state, at most a few seconds old; {} when the pool is unreachable (the host login still works)."""
    with _lock:
        hit = _cache.get("state")
        if hit and time.time() - hit[0] < 5:
            return hit[1]
    try:
        state = _load()[0]
    except Exception as e:
        log.warning("Claude account pool unavailable: %s", e)
        state = {}
    with _lock:
        _cache["state"] = (time.time(), state)
    return state


def transaction(body: Callable[[dict], Any]) -> Any:
    """Runs [body] on a fresh copy of the state and writes it back unless someone else wrote first (then again)."""
    for _ in range(8):
        try:
            state, version = _load()
            result = body(state)
            saved = _save(state, version)
        except AccountError:
            raise
        except Exception as e:
            raise AccountError(f"The Vral Altos account state is unreachable: {e}", 503, "unreachable") from e
        if saved:
            with _lock:
                _cache["state"] = (time.time(), state)
            return result
    raise StoreConflict("The Claude account state kept changing under this write; try again.")


def _fetch_tokens() -> dict:
    """tokenRef -> token: the mounted `claude-tokens` file (the cloud), else Secret Manager (the Mac)."""
    s = get_settings()
    path = Path(s.autobench_claude_tokens_file)
    if path.is_file():
        try:
            data = json.loads(path.read_text())
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError) as e:
            log.warning("claude-tokens unavailable at %s: %s", path, e)
            return {}
    if not _pooled():
        return {}
    import httpx

    from . import gcp

    url = f"https://secretmanager.googleapis.com/v1/projects/{_project()}/secrets/{SECRET}/versions/latest:access"
    try:
        with httpx.Client(timeout=10) as c:
            r = c.get(url, headers=gcp.headers(c, _project()))
        if r.status_code >= 400:
            log.warning("claude-tokens secret unavailable (%s)", r.status_code)
            return {}
        data = json.loads(base64.b64decode(r.json()["payload"]["data"]))
        return data if isinstance(data, dict) else {}
    except Exception as e:
        log.warning("claude-tokens secret unavailable: %s", e)
        return {}


def token(ref: str) -> str | None:
    """The subscription token for [ref]; None if missing or not a `claude setup-token` token (API keys refused).
    Read again when missing (an account added since, as SecretTokenStore does) and at least every 5 minutes."""
    with _lock:
        hit = _cache.get("tokens")
    tokens = hit[1] if hit and time.time() - hit[0] < 300 else None
    if tokens is None or ref not in tokens:
        tokens = _fetch_tokens()
        with _lock:
            _cache["tokens"] = (time.time(), tokens)
    t = tokens.get(ref)
    if not t:
        log.warning("claude-tokens has no entry %r", ref)
        return None
    if not str(t).startswith(OAUTH_TOKEN_PREFIX):
        log.warning("claude-tokens entry %r is not a subscription token (claude setup-token); not used", ref)
        return None
    return str(t)


def refresh() -> None:
    with _lock:
        _cache.clear()


# ------------------------------------------------------------------------------------------- AccountPool


def accounts(s: dict) -> list[dict]:
    """The registered accounts with a token; none: the login Claude Code already has (AccountPool.accounts)."""
    listed = [a for a in s.get("accounts") or [] if isinstance(a, dict) and a.get("id") and a.get("tokenRef")]
    return listed or [CURRENT_LOGIN]


def _usable(a: dict) -> bool:
    """The current login needs this machine's own login: not on a server signed in by token only."""
    return bool(a.get("tokenRef")) or not get_settings().autobench_claude_token_ref


def _usage(s: dict, account_id: str) -> dict | None:
    u = (s.get("usage") or {}).get(account_id)
    return u if isinstance(u, dict) else None


def _window(u: dict | None, name: str) -> dict | None:
    w = (u or {}).get(name)
    return w if isinstance(w, dict) else None


def _ahead(t: datetime | None, now: datetime) -> bool:
    return t is not None and now < t


def is_available(s: dict, account_id: str, now: datetime) -> bool:
    u = _usage(s, account_id)
    until = _time((u or {}).get("limitedUntil"))
    if not _ahead(until, now):
        return True
    updated = _time(u.get("updatedAt"))
    return updated is None or now >= updated + RECHECK_AFTER


def switch_due(w: dict | None, now: datetime) -> bool:
    if not w or (_time(w.get("resetsAt")) and not _ahead(_time(w.get("resetsAt")), now)):
        return False
    return w.get("status") == "rejected" or float(w.get("utilization") or 0) >= SWITCH_AT


def _near(w: dict | None, now: datetime) -> bool:
    if not w or (_time(w.get("resetsAt")) and not _ahead(_time(w.get("resetsAt")), now)):
        return False
    return w.get("status", "allowed") != "allowed" or float(w.get("utilization") or 0) >= NEAR_LIMIT


def is_near_limit(s: dict, account_id: str, now: datetime) -> bool:
    u = _usage(s, account_id)
    return bool(u) and (switch_due(_window(u, "fiveHour"), now) or _near(_window(u, "sevenDay"), now))


def can_take(s: dict, account_id: str, now: datetime) -> bool:
    """Not refused, its 5-hour window under SWITCH_AT and its 7-day one not used up. Near the 7-day limit still
    counts: work must not wait while such an account could run it (AccountPool.canTake)."""
    u = _usage(s, account_id) or {}
    if _ahead(_time(u.get("limitedUntil")), now) or switch_due(_window(u, "fiveHour"), now):
        return False
    week = _window(u, "sevenDay")
    return not week or used(week, now) < 1


def last_resort(s: dict) -> set[str]:
    """The marked accounts; none when every account is marked (AccountPool.lastResort)."""
    ids = {a["id"] for a in accounts(s) if _usable(a)}
    marked = ids & set(s.get("lastResort") or [])
    return set() if marked == ids else marked


def has_real_room(s: dict, account_id: str, now: datetime) -> bool:
    """Enough left for work on a last resort to go back to it (AccountPool.hasRealRoom)."""
    u = _usage(s, account_id)
    return (can_take(s, account_id, now) and _left(_window(u, "fiveHour"), now) >= RETURN_FIVE_HOUR_LEFT
            and _left(_window(u, "sevenDay"), now) >= RETURN_SEVEN_DAY_LEFT)


def has_room(s: dict, now: datetime) -> bool:
    return any(can_take(s, a["id"], now) for a in accounts(s) if _usable(a))


def used(w: dict, now: datetime) -> float:
    r = _time(w.get("resetsAt"))
    if r and not _ahead(r, now):
        return 0.0
    u = float(w.get("utilization") or 0)
    return 1.0 if w.get("status") == "rejected" and u < 1 else u


def _left(w: dict | None, now: datetime) -> float:
    return 1.0 if not w else min(max(1 - used(w, now), 0.0), 1.0)


def _hours_to_reset(w: dict | None, now: datetime) -> float:
    r = _time((w or {}).get("resetsAt"))
    return (r - now).total_seconds() // 60 / 60 if _ahead(r, now) else 0.0


def headroom(s: dict, account_id: str, now: datetime) -> float:
    u = _usage(s, account_id)
    five, seven = _left(_window(u, "fiveHour"), now), _left(_window(u, "sevenDay"), now)
    return five if five < seven * 2 else seven * 2


def pin_for(s: dict, now: datetime) -> dict | None:
    p = s.get("pin")
    if not isinstance(p, dict):
        return None
    until = _time(p.get("until"))
    if until and not _ahead(until, now):
        return None
    return p if any(a["id"] == p.get("accountId") for a in accounts(s)) else None


def earliest_reset(s: dict, now: datetime) -> datetime | None:
    times = sorted(t for a in accounts(s) if _ahead(t := _time((_usage(s, a["id"]) or {}).get("limitedUntil")), now))
    return times[0] if times else None


def _expiring(s: dict, now: datetime, among: list[dict]) -> dict | None:
    out = []
    for a in among:
        r = _time((_window(_usage(s, a["id"]), "fiveHour") or {}).get("resetsAt"))
        if _ahead(r, now) and r - now <= EXPIRING_WITHIN and headroom(s, a["id"], now) >= EXPIRING_HEADROOM:
            out.append(a)
    out.sort(key=lambda a: _hours_to_reset(_window(_usage(s, a["id"]), "fiveHour"), now))
    return out[0] if out else None


def choose_in(s: dict, now: datetime, exclude: set[str] = frozenset(), prefer: str | None = None,
              heavy: bool = False) -> dict:
    """AccountPool.choose: the pin while it can run and its 5-hour window is under SWITCH_AT; else a last-resort
    account only when no other can take work (work already on it stays until another has real room); among accounts not
    near a limit, [prefer] (prompt cache) unless another's capacity is about to go unused; for light work the
    soonest reset with LIGHT_MIN_HEADROOM, else the most headroom; when every account is near a limit, the most
    headroom. AllAccountsLimited when none is available."""
    ok = [a for a in accounts(s) if a["id"] not in exclude and _usable(a) and is_available(s, a["id"], now)]
    if not ok:
        raise AllAccountsLimited(earliest_reset(s, now), [a.get("label") or a["id"] for a in accounts(s)])
    p = pin_for(s, now)
    pinned = next((a for a in ok if p and a["id"] == p.get("accountId")), None)
    if pinned and not switch_due(_window(_usage(s, pinned["id"]), "fiveHour"), now):
        return pinned

    last = last_resort(s)
    if last:
        able = [a for a in ok if can_take(s, a["id"], now)]
        ordinary = [a for a in able if a["id"] not in last]
        home = next((a for a in able if a["id"] == prefer and a["id"] in last), None)
        if home:
            roomy = [a for a in ordinary if has_real_room(s, a["id"], now)]
            if not roomy:
                return home
            ok = roomy
        else:
            ok = ordinary or able or ok

    def room(a: dict) -> float:
        return headroom(s, a["id"], now)

    def reset_in(a: dict) -> float:
        return _hours_to_reset(_window(_usage(s, a["id"]), "fiveHour"), now)

    def most_room(a: dict) -> tuple:
        return (-room(a), reset_in(a))

    fresh = [a for a in ok if not is_near_limit(s, a["id"], now)]
    if not fresh:
        return min(ok, key=most_room)
    kept = next((a for a in fresh if a["id"] == prefer), None)
    if kept:
        soonest = _expiring(s, now, fresh)
        if soonest is None or soonest["id"] == kept["id"] or reset_in(kept) <= reset_in(soonest):
            return kept
        return soonest
    if not heavy:
        soon = [a for a in fresh if room(a) >= LIGHT_MIN_HEADROOM]
        if soon:
            return min(soon, key=lambda a: (reset_in(a), *most_room(a)))
    return min(fresh, key=most_room)


def choose(exclude: set[str] = frozenset(), session: str | None = None, fresh: bool = False) -> dict:
    """The account for the next run of [session]. [fresh]: read the state now rather than within seconds."""
    if fresh:
        refresh()
    return choose_in(read(), _now(), set(exclude), prefer=_last.get(session) if session else None)


def env_for(account: dict) -> dict[str, str]:
    """What `claude` needs to run as [account]: its token, or nothing (the current login)."""
    ref = account.get("tokenRef")
    if not ref:
        return {}
    t = token(ref)
    if not t:
        raise AccountError(f"No usable token for Claude account {account['id']} ({ref}) in `claude-tokens`.", 503, "token")
    return {"CLAUDE_CODE_OAUTH_TOKEN": t}


# ------------------------------------------------------------------------------------------- outcomes


def window(raw: Any) -> dict | None:
    """A `rate_limit_event` window as the mesh stores it (UsageWindow)."""
    if not isinstance(raw, dict):
        return None
    u = float(raw.get("utilization") or 0)
    if u > 1:
        u /= 100
    r = raw.get("resetsAt")
    return {"utilization": u,
            "resetsAt": _iso(datetime.fromtimestamp(r, timezone.utc)) if isinstance(r, (int, float)) else None,
            "status": str(raw.get("status") or "allowed")}


def newer(recorded: dict | None, reported: dict | None) -> dict | None:
    """AccountPool.newer: the fresher of two readings of one window."""
    if reported is None:
        return recorded
    if recorded is None:
        return reported
    a, b = _time(recorded.get("resetsAt")), _time(reported.get("resetsAt"))
    if a and b and a != b:
        return reported if b > a else recorded
    if a is None or b is None:
        return reported
    return {"utilization": max(float(reported.get("utilization") or 0), float(recorded.get("utilization") or 0)),
            "resetsAt": _iso(b), "status": reported.get("status") or "allowed"}


def record_in(s: dict, account_id: str, five: dict | None, seven: dict | None, rejected: bool, failed: bool,
              cancelled: bool, now: datetime) -> None:
    """AccountPool.record: keeps what a run on [account_id] showed."""
    prev = _usage(s, account_id) or {}
    five = newer(_window(prev, "fiveHour"), five)
    seven = newer(_window(prev, "sevenDay"), seven)
    until = _time(prev.get("limitedUntil"))
    if until and not _ahead(until, now):
        until = None
    if not rejected and not failed and not cancelled:
        until = None
    if rejected:
        resets = sorted(t for w in (five, seven) if w and w.get("status") == "rejected" and (t := _time(w.get("resetsAt"))))
        until = resets[-1] if resets else _time((five or {}).get("resetsAt")) or now + timedelta(hours=1)
    s.setdefault("usage", {})[account_id] = {
        "accountId": account_id, "fiveHour": five, "sevenDay": seven, "limitedUntil": _iso(until),
        "updatedAt": _iso(now)}


def record(account_id: str, five: dict | None, seven: dict | None, rejected: bool, failed: bool,
           cancelled: bool = False, session: str | None = None) -> None:
    """Writes a run's usage into the shared state, so Genie's meters and every rotation see it."""
    if session and not rejected:
        _last[session] = account_id
    if not five and not seven and not rejected and (failed or cancelled):
        return  # nothing learned: the run never reached Claude, or was stopped
    with _state_lock:
        transaction(lambda s: record_in(s, account_id, five, seven, rejected, failed, cancelled, _now()))
    bus.publish("claude.accounts", {"account": account_id})


# ------------------------------------------------------------------------------------------- picker


def status(current: str | None = None) -> dict:
    """As AccountControl.status, plus what the picker needs."""
    s = read()
    now = _now()
    last = last_resort(s)
    p = pin_for(s, now)
    try:
        nxt = choose_in(s, now)["id"]
        blocked = None
    except AccountError as e:
        nxt, blocked = None, str(e)

    def win(w: dict | None) -> dict | None:
        return None if not w else {"used": round(used(w, now) * 100), "resetsAt": w.get("resetsAt"),
                                   "status": w.get("status")}

    def acct(a: dict) -> dict:
        u = _usage(s, a["id"])
        until = _time((u or {}).get("limitedUntil"))
        return {
            "id": a["id"], "label": a.get("label") or a["id"],
            "credentials": "stored token" if a.get("tokenRef") else "host login",
            "usable": _usable(a), "canRun": _usable(a) and is_available(s, a["id"], now),
            "lastResort": a["id"] in last,
            "nearLimit": is_near_limit(s, a["id"], now), "headroom": round(max(0, min(1, headroom(s, a["id"], now))) * 100),
            "limitedUntil": _iso(until) if _ahead(until, now) else None,
            "fiveHour": win(_window(u, "fiveHour")), "sevenDay": win(_window(u, "sevenDay")),
            "measuredAt": (u or {}).get("updatedAt"),
            **({"current": True} if a["id"] == current else {}),
        }

    return {
        "pool": bool(s.get("accounts")),
        "shared": _pooled(),
        "accounts": [acct(a) for a in accounts(s)],
        "mode": "pinned" if p else "auto",
        "pin": p,
        "next": nxt,
        "blocked": blocked,
        "earliestReset": _iso(earliest_reset(s, now)),
    }


def use(who: str, hours: float | None = None, by: str = "user", reason: str | None = None) -> dict:
    """AccountControl.use with scope "all": pins [who] (an id or label; `auto` clears the pin; `next` = the best other
    account) for all Vral Altos work, for [hours] or until changed."""
    q = (who or "").strip().lower()
    if hours is not None and not 0 < hours <= 192:
        raise AccountError("hours must be between 0 and 192")
    s = read()
    now = _now()
    account = None
    if q in ("next", "other"):
        cur = (pin_for(s, now) or {}).get("accountId")
        try:
            account = choose_in(s, now, exclude={cur} if cur else set(), heavy=True)
        except AllAccountsLimited as e:
            raise AccountError(f"No other account can run now: {e}") from e
        last = last_resort(s)
        if cur and account["id"] in last and cur not in last and can_take(s, cur, now):
            raise AccountError(f"Only {account['id']} ({account.get('label') or account['id']}) has room besides {cur}, "
                               "and it is a last resort. To use it all the same, name it.")
    elif q not in ("", "auto"):
        match = [a for a in accounts(s) if a["id"].lower() == q] or \
                [a for a in accounts(s) if str(a.get("label") or "").lower() == q]
        if len(match) != 1:
            raise AccountError(f'No single account matches "{who}". Accounts: '
                               + ", ".join(f"{a['id']} ({a.get('label') or a['id']})" for a in accounts(s)))
        account = match[0]
        if not _usable(account):
            raise AccountError(f"{account['id']} is this machine's own login, which this server does not have.")
    pin = None if account is None else {
        "accountId": account["id"], **({"until": _iso(now + timedelta(minutes=round(hours * 60)))} if hours else {}),
        "setBy": by, **({"reason": reason} if reason else {}), "setAt": _iso(now)}

    def put(st: dict) -> None:
        st["pin"] = pin

    with _state_lock:
        transaction(put)
    bus.publish("claude.accounts", {"pin": pin})
    return status()
