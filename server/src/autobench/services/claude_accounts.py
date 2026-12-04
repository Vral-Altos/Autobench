"""Which Claude account a run from the Claude page uses (operator, 05/12/26: "let autobench also be able to rotate
its claude account automatically similar to how VA/Genie does. Have a manual account picker for me to use via the
UI when the automatic mechanism fails").

The accounts are the Vral Altos pool: `agent_mesh/state` in the platform database (written by the agent mesh; read
here, never written). Each account is the host's own Claude login (`tokenRef` null) or an entry of the
`claude-tokens` secret (a `claude setup-token` subscription token), handed to `claude` as CLAUDE_CODE_OAUTH_TOKEN so
sessions stay in the same Claude home. Usage seen by Autobench's own runs (`rate_limit_event`) is kept in Autobench's
state and merged with the mesh's (the newer measurement wins).

Choice, as the mesh's AccountPool does for light work: the manual pin (the UI picker), even over a recorded limit;
else among accounts not refused and not near a limit, the one whose 5-hour window resets soonest with at least 30%
headroom left (spend capacity about to reset), else the most headroom; when every account is near a limit, the most
headroom. A run refused for usage is retried once on each other account.
"""

from __future__ import annotations

import base64
import json
import logging
import re
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .. import db
from ..config import get_settings
from .events import bus

log = logging.getLogger(__name__)

_KEY = "claude:accounts"  # Autobench's own pin and usage observations
POOL_DOC = "agent_mesh/state"
SECRET = "claude-tokens"
OAUTH_TOKEN_PREFIX = "sk-ant-oat"
NEAR_LIMIT = 0.85
LIGHT_MIN_HEADROOM = 0.3
RECHECK_AFTER = timedelta(minutes=10)
LIMIT_TEXT = re.compile(r"usage limit|hit your (\S+ )?limit|limit reached|rate.?limit", re.I)
HOST = {"id": "host", "label": "This machine's Claude login", "tokenRef": None}

_cache: dict[str, tuple[float, Any]] = {}
_lock = threading.Lock()
_state_lock = threading.Lock()  # runs finish on their own threads


class AccountError(ValueError):
    def __init__(self, message: str, status: int = 400, code: str | None = None):
        super().__init__(message)
        self.status = status
        self.code = code


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _time(v: Any) -> datetime | None:
    if not v:
        return None
    try:
        t = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
    except ValueError:
        return None
    # the mesh writes some times without an offset (Dart's local toIso8601String): those are the host's local time
    return t.astimezone(timezone.utc)


def _iso(t: datetime | None) -> str | None:
    return t.astimezone(timezone.utc).isoformat().replace("+00:00", "Z") if t else None


def _cached(key: str, ttl: float, load):
    with _lock:
        hit = _cache.get(key)
        if hit and time.time() - hit[0] < ttl:
            return hit[1]
    value = load()
    with _lock:
        _cache[key] = (time.time(), value)
    return value


def _project() -> str:
    """The Vral Altos platform project that holds the pool and the `claude-tokens` secret."""
    s = get_settings()
    return (s.autobench_state_project or s.autobench_firebase_project or s.autobench_cloud_sync_project
            or "vral-altos")


# ------------------------------------------------------------------------------------------- sources


def _fetch_pool() -> dict:
    """The mesh state ({accounts, usage, pin}); {} when off or unreachable."""
    s = get_settings()
    if not s.autobench_claude_pool or not _project():
        return {}
    import httpx

    from . import gcp

    try:
        with httpx.Client(timeout=10) as c:
            doc = gcp.get_document(c, _project(), "platform", POOL_DOC)
        raw = gcp.decode(doc["json"]) if doc and "json" in doc else None
        return json.loads(raw) if isinstance(raw, str) else {}
    except Exception as e:  # the pool is optional: the host login still works
        log.warning("Claude account pool unavailable: %s", e)
        return {}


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
    if not s.autobench_claude_pool or not _project():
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


def pool() -> dict:
    return _cached("pool", 60, _fetch_pool)


def token(ref: str) -> str | None:
    """The subscription token for [ref]; None if missing or not a `claude setup-token` token (API keys refused)."""
    t = _cached("tokens", 300, _fetch_tokens).get(ref)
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


# ------------------------------------------------------------------------------------------- state


def _local() -> dict:
    return db.state_get(_KEY) or {"usage": {}, "pin": None}


def accounts() -> list[dict]:
    """The pool's accounts; with no pool, the one account this server is configured for."""
    listed = [a for a in pool().get("accounts") or [] if isinstance(a, dict) and a.get("id")]
    if listed:
        return listed
    ref = get_settings().autobench_claude_token_ref
    return [{"id": ref, "label": ref, "tokenRef": ref}] if ref else [HOST]


def _usable(a: dict) -> bool:
    """A host-login account needs this machine's own login: not on a server signed in by token only."""
    return bool(a.get("tokenRef")) or not get_settings().autobench_claude_token_ref


def usage(account_id: str) -> dict | None:
    mesh = (pool().get("usage") or {}).get(account_id)
    mine = _local()["usage"].get(account_id)
    have = [u for u in (mesh, mine) if isinstance(u, dict)]
    return max(have, key=lambda u: _time(u.get("updatedAt")) or datetime.min.replace(tzinfo=timezone.utc)) if have else None


def _window(u: dict | None, name: str) -> dict | None:
    w = (u or {}).get(name)
    return w if isinstance(w, dict) else None


def _left(w: dict | None, now: datetime) -> float:
    if not w:
        return 1.0
    r = _time(w.get("resetsAt"))
    if r and now >= r:
        return 1.0
    return min(max(1 - float(w.get("utilization") or 0), 0.0), 1.0)


def headroom(account_id: str, now: datetime) -> float:
    u = usage(account_id)
    five, seven = _left(_window(u, "fiveHour"), now), _left(_window(u, "sevenDay"), now)
    return min(five, seven * 2)


def _near(w: dict | None, now: datetime) -> bool:
    if not w:
        return False
    r = _time(w.get("resetsAt"))
    if r and now >= r:
        return False
    return w.get("status", "allowed") != "allowed" or float(w.get("utilization") or 0) >= NEAR_LIMIT


def near_limit(account_id: str, now: datetime) -> bool:
    u = usage(account_id)
    return _near(_window(u, "fiveHour"), now) or _near(_window(u, "sevenDay"), now)


def limited_until(account_id: str, now: datetime) -> datetime | None:
    until = _time((usage(account_id) or {}).get("limitedUntil"))
    return until if until and now < until else None


def available(account_id: str, now: datetime) -> bool:
    """Not refused for usage, or refused long enough ago that it is worth asking again."""
    u = usage(account_id)
    if not limited_until(account_id, now):
        return True
    updated = _time((u or {}).get("updatedAt"))
    return updated is None or now >= updated + RECHECK_AFTER


def _reset_in(account_id: str, now: datetime) -> float:
    r = _time((_window(usage(account_id), "fiveHour") or {}).get("resetsAt"))
    return (r - now).total_seconds() if r and now < r else 0.0


def pin() -> dict | None:
    p = _local().get("pin")
    if not isinstance(p, dict):
        return None
    until = _time(p.get("until"))
    if until and _now() >= until:
        return None
    return p if any(a["id"] == p.get("accountId") for a in accounts()) else None


def choose(exclude: set[str] = frozenset()) -> dict:
    """The account for the next run (see the module doc). AccountError when none can run."""
    now = _now()
    # the manual pick wins even over a recorded limit: it is how the operator overrides a stale or wrong choice
    p = pin()
    pinned = next((a for a in accounts() if p and a["id"] == p.get("accountId") and a["id"] not in exclude
                   and _usable(a)), None)
    if pinned:
        return pinned
    ok = [a for a in accounts() if a["id"] not in exclude and _usable(a) and available(a["id"], now)]
    if not ok:
        resets = [t for a in accounts() if (t := limited_until(a["id"], now))]
        when = f" The first resets at {_iso(min(resets))}." if resets else ""
        raise AccountError(f"Every Claude account is at its usage limit.{when} Pick an account on the Claude page "
                           "to try one anyway.", 429, "limited")
    def most_room(a: dict) -> tuple:
        return (-headroom(a["id"], now), _reset_in(a["id"], now))

    fresh = [a for a in ok if not near_limit(a["id"], now)]
    if not fresh:
        return min(ok, key=most_room)
    soon = [a for a in fresh if headroom(a["id"], now) >= LIGHT_MIN_HEADROOM]
    if soon:
        return min(soon, key=lambda a: (_reset_in(a["id"], now) or float("inf"), *most_room(a)))
    return min(fresh, key=most_room)


def env_for(account: dict) -> dict[str, str]:
    """What `claude` needs to run as [account]: its token, or nothing (the host login)."""
    ref = account.get("tokenRef")
    if not ref:
        return {}
    t = token(ref)
    if not t:
        raise AccountError(f"No usable token for Claude account {account['id']} ({ref}) in `claude-tokens`.", 503, "token")
    return {"CLAUDE_CODE_OAUTH_TOKEN": t}


# ------------------------------------------------------------------------------------------- outcomes


def window(raw: Any) -> dict | None:
    """A `rate_limit_event` window as the mesh stores it."""
    if not isinstance(raw, dict):
        return None
    u = float(raw.get("utilization") or 0)
    if u > 1:
        u /= 100
    r = raw.get("resetsAt")
    return {"utilization": u,
            "resetsAt": _iso(datetime.fromtimestamp(r, timezone.utc)) if isinstance(r, (int, float)) else None,
            "status": str(raw.get("status") or "allowed")}


def record(account_id: str, five: dict | None, seven: dict | None, rejected: bool, failed: bool) -> None:
    """Keeps what a run on [account_id] showed: its windows, and whether it was refused for usage."""
    with _state_lock:
        _record(account_id, five, seven, rejected, failed)
    bus.publish("claude.accounts", {"account": account_id})


def _record(account_id: str, five: dict | None, seven: dict | None, rejected: bool, failed: bool) -> None:
    now = _now()
    prev = usage(account_id) or {}
    five = five or _window(prev, "fiveHour")
    seven = seven or _window(prev, "sevenDay")
    until = limited_until(account_id, now)
    if not rejected and not failed:
        until = None
    if rejected:
        resets = sorted(t for w in (five, seven) if w and w.get("status") == "rejected" and (t := _time(w.get("resetsAt"))))
        until = resets[-1] if resets else _time((five or {}).get("resetsAt")) or now + timedelta(hours=1)
    state = _local()
    state.setdefault("usage", {})[account_id] = {
        "accountId": account_id, "fiveHour": five, "sevenDay": seven, "limitedUntil": _iso(until),
        "updatedAt": _iso(now)}
    db.state_set(_KEY, state)


# ------------------------------------------------------------------------------------------- picker


def status(current: str | None = None) -> dict:
    now = _now()
    p = pin()
    mesh_pin = pool().get("pin") if isinstance(pool().get("pin"), dict) else None
    try:
        nxt = choose()["id"]
    except AccountError as e:
        nxt = None
        blocked = str(e)
    else:
        blocked = None

    def win(w: dict | None) -> dict | None:
        return None if not w else {"used": round(float(w.get("utilization") or 0) * 100), "resetsAt": w.get("resetsAt"),
                                   "status": w.get("status")}

    return {
        "pool": bool(pool().get("accounts")),
        "accounts": [{
            "id": a["id"], "label": a.get("label") or a["id"],
            "credentials": "stored token" if a.get("tokenRef") else "host login",
            "usable": _usable(a), "canRun": _usable(a) and available(a["id"], now),
            "nearLimit": near_limit(a["id"], now), "headroom": round(headroom(a["id"], now) * 100),
            "limitedUntil": _iso(limited_until(a["id"], now)),
            "fiveHour": win(_window(usage(a["id"]), "fiveHour")), "sevenDay": win(_window(usage(a["id"]), "sevenDay")),
            "measuredAt": (usage(a["id"]) or {}).get("updatedAt"),
            **({"current": True} if a["id"] == current else {}),
        } for a in accounts()],
        "mode": "pinned" if p else "auto",
        "pin": p,
        "meshPin": mesh_pin.get("accountId") if mesh_pin else None,
        "next": nxt,
        "blocked": blocked,
    }


def use(who: str, hours: float | None = None, by: str = "user", reason: str | None = None) -> dict:
    """Pins [who] (an account's id or label; `auto` clears the pin) for [hours] or until changed."""
    q = (who or "").strip().lower()
    with _state_lock:
        state = _pinned(q, who, hours, by, reason)
    bus.publish("claude.accounts", {"pin": state["pin"]})
    return status()


def _pinned(q: str, who: str, hours: float | None, by: str, reason: str | None) -> dict:
    state = _local()
    if q in ("", "auto"):
        state["pin"] = None
    else:
        match = [a for a in accounts() if a["id"].lower() == q] or \
                [a for a in accounts() if str(a.get("label") or "").lower() == q]
        if len(match) != 1:
            raise AccountError(f'No single account matches "{who}". Accounts: '
                               + ", ".join(f"{a['id']} ({a.get('label') or a['id']})" for a in accounts()))
        if not _usable(match[0]):
            raise AccountError(f"{match[0]['id']} is this machine's own login, which this server does not have.")
        if hours is not None and not 0 < hours <= 192:
            raise AccountError("hours must be between 0 and 192")
        now = _now()
        state["pin"] = {"accountId": match[0]["id"], "until": _iso(now + timedelta(hours=hours)) if hours else None,
                        "setBy": by, "reason": reason, "setAt": _iso(now)}
    db.state_set(_KEY, state)
    return state
