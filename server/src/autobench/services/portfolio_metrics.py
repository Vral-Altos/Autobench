"""Is active trading beating an index bought with the same money on the same days, and at what risk?

- benchmark: every external flow (deposit, withdrawal, transfer; an opening balance counts as one on the
  first day) is applied to an index fund at that day's adjusted close and exchange rate (PME).
- risk: maximum drawdown and rolling volatility from flow-adjusted returns, so money put in or taken out
  is never a gain or a loss; per-trade R from the stop planned at entry.
- sleeves (core / satellite / untagged) with the satellite cap, and liquidity tiers.

A figure that cannot be worked out from what is stored is None with a `reason`, never an estimate."""

from __future__ import annotations

import math
from bisect import bisect_left, bisect_right
from collections import defaultdict
from datetime import UTC, date, datetime, timedelta

from sqlalchemy import select

from .. import db
from ..schemas import PortfolioSettings
from . import portfolio
from .market import get_bars
from .portfolio import _days, _dietz, _et_date, _r
from .statements import CONTRIBUTION_KINDS

SETTINGS_KEY = "portfolio.settings"
SLEEVES = ("core", "satellite", "untagged")
TIERS = ("now", "days", "weeks", "locked", "illiquid")
TIER_BY_CLASS = {"CASH": "now", "STK": "days", "ETF": "days", "FUND": "days", "OPT": "days", "FOP": "days",
                 "FUT": "days", "WAR": "days", "CFD": "days", "CMDTY": "days", "CRYPTO": "days",
                 "BILL": "weeks", "BOND": "weeks"}
MAX_PRICE_GAP = 7  # days a flow may wait for the next trading day, or a valuation reach back for a price
MAX_DAILY_GAP = 5  # a long weekend: beyond this, valuations are not daily
MIN_DRAWDOWN_RETURNS = 5
MIN_SLEEVE_VOL_RETURNS = 30


class Unavailable(Exception):
    """The figure cannot be worked out; the message says why."""


# ===================================================================================== settings

def settings() -> PortfolioSettings:
    return PortfolioSettings.model_validate(db.state_get(SETTINGS_KEY) or {})


def update_settings(data: dict) -> PortfolioSettings:
    """User only (no MCP tool). Tag maps are merged; a null value removes the entry."""
    merged = settings().model_dump()
    for key, value in data.items():
        if key.startswith(("sleeves_", "tiers_")) and isinstance(value, dict) and key in merged:
            for name, tag in value.items():
                acct, _, sym = name.rpartition(":")
                name = f"{acct}:{sym.strip().upper()}" if acct else sym.strip().upper()
                if tag is None or tag == "untagged" and key.endswith("symbol"):
                    merged[key].pop(name, None)
                else:
                    merged[key][name] = tag
        else:
            merged[key] = value
    new = PortfolioSettings.model_validate(merged)
    db.state_set(SETTINGS_KEY, new.model_dump())
    from .trading import trading

    trading._audit("user", "portfolio_settings", details=new.model_dump())
    return new


def sleeve_of(cfg: PortfolioSettings, account: str | None, symbol: str) -> str:
    return cfg.sleeves_by_position.get(f"{account}:{symbol}") or cfg.sleeves_by_symbol.get(symbol) or "untagged"


def tier_of(cfg: PortfolioSettings, account: str | None, symbol: str, asset_class: str) -> str:
    return (cfg.tiers_by_position.get(f"{account}:{symbol}") or cfg.tiers_by_symbol.get(symbol)
            or TIER_BY_CLASS.get((asset_class or "").upper(), "illiquid"))


# ===================================================================================== prices

class _Series:
    """Daily adjusted closes of a symbol, looked up by date."""

    def __init__(self, symbol: str, start: str):
        first = date.fromisoformat(start) - timedelta(days=MAX_PRICE_GAP + 3)
        try:
            df = get_bars(symbol, "1d", start=first.isoformat()).df
        except Exception as e:  # provider trouble is a stated reason, not an error page
            raise Unavailable(f"No prices for {symbol}: {e}") from e
        rows = [(datetime.fromtimestamp(int(t), UTC).date().isoformat(), float(c)) for t, c in df["c"].items()
                if c == c and c > 0]
        if not rows:
            raise Unavailable(f"No prices for {symbol}")
        self.symbol = symbol
        self.dates = [d for d, _ in rows]
        self.values = [c for _, c in rows]

    def on_or_after(self, day: str) -> tuple[str, float]:
        i = bisect_left(self.dates, day)
        if i == len(self.dates):
            raise Unavailable(f"No {self.symbol} price on or after {day}")
        if _days(day, self.dates[i]) > MAX_PRICE_GAP:
            raise Unavailable(f"No {self.symbol} price near {day}: the next one is {self.dates[i]}")
        return self.dates[i], self.values[i]

    def on_or_before(self, day: str) -> float:
        i = bisect_right(self.dates, day) - 1
        if i < 0 or _days(self.dates[i], day) > MAX_PRICE_GAP:
            raise Unavailable(f"No {self.symbol} price for {day}")
        return self.values[i]


class _Fx:
    """Units of the base currency per unit of `currency`."""

    def __init__(self, currency: str, base: str, start: str):
        self.series = None if currency == base else _Series(f"{currency}{base}=X", start)

    def on(self, day: str) -> float:
        return 1.0 if self.series is None else self.series.on_or_before(day)


# ===================================================================================== history

def base_currency(account: str) -> str:
    with db.session_scope() as s:
        cur = s.scalar(select(db.NavRow.currency).where(db.NavRow.account == account, db.NavRow.currency.is_not(None))
                       .order_by(db.NavRow.date.desc()).limit(1))
        if not cur:
            cur = s.scalar(select(db.EquityRow.currency).where(db.EquityRow.account == account,
                                                               db.EquityRow.currency.is_not(None))
                           .order_by(db.EquityRow.t.desc()).limit(1))
    return cur or "USD"


def _opening_from_statement(account: str, first: str) -> float | None:
    """A statement that starts on the first valuation day says what was there before it."""
    with db.session_scope() as s:
        for r in s.scalars(select(db.StatementImportRow).order_by(db.StatementImportRow.from_date)).all():
            ch = (r.summary or {}).get(account)
            if ch and r.from_date == first:
                return ch.get("startingValue")
    return None


def _history(account: str) -> tuple[list[tuple[str, float]], list[tuple[str, float]], str | None]:
    """(valuations, external flows in base currency, note). Valuations stop where the statements stop:
    after that, deposits and withdrawals are unknown."""
    from .trading import trading

    base = base_currency(account)
    with db.session_scope() as s:
        nav = sorted((r.date, r.total) for r in s.scalars(select(db.NavRow).where(db.NavRow.account == account)))
    note = None
    if not nav:
        st = trading.status()
        if not (st.get("kind") == "sim" and st.get("account") == account):
            raise Unavailable("Import a broker statement: without one, deposits and withdrawals are unknown")
        nav = [(d, v) for d, v in portfolio.nav_series(account)]  # the simulator has no external flows
        if not nav:
            raise Unavailable("No account history yet")
    elif (last := portfolio.nav_series(account)[-1][0]) > nav[-1][0]:
        note = (f"Up to the last statement ({nav[-1][0]}). Snapshots to {last} are left out: deposits and "
                "withdrawals after a statement are unknown")
    raw = [f for f in portfolio.cash_flows(account, limit=100000) if f["kind"] in CONTRIBUTION_KINDS]
    by_day: dict[str, float] = defaultdict(float)
    rates: dict[str, _Fx] = {}
    with db.session_scope() as s:  # CSV statements list foreign-currency flows without a rate
        unconverted = set(s.scalars(select(db.CashFlowRow.id).where(db.CashFlowRow.account == account,
                                                                    db.CashFlowRow.fx_rate.is_(None))))
    for f in raw:
        amount = f["amount"]
        if f["id"] in unconverted and f["currency"] and f["currency"] != base:
            fx = rates.get(f["currency"]) or _Fx(f["currency"], base, raw[-1]["date"])
            rates[f["currency"]] = fx
            amount = f["amount_local"] * fx.on(f["date"])
        if f["date"] <= nav[-1][0]:
            by_day[f["date"]] += amount
    first, v_first = nav[0]
    before = [d for d in by_day if d <= first]
    stated = _opening_from_statement(account, first)
    if stated:
        by_day[first] += stated
    elif not before and v_first:
        by_day[first] += v_first
    flows = sorted((d, v) for d, v in by_day.items() if abs(v) > 1e-9)
    if not flows:
        raise Unavailable("No money has gone into the account yet")
    return nav, flows, note


def _returns(points: list[tuple[str, float]], flows: list[tuple[str, float]], prev_d: str, prev_v: float) -> list[tuple[str, float]]:
    """Flow-adjusted return of each interval ending at a valuation."""
    out = []
    for d, v in points:
        sub = [(fd, a) for fd, a in flows if prev_d < fd <= d]
        r = _dietz(prev_v, v, prev_d, d, sub)
        out.append((d, r or 0.0))
        prev_d, prev_v = d, v
    return out


def _twr(points, flows) -> float:
    start = (date.fromisoformat(min(flows[0][0], points[0][0])) - timedelta(days=1)).isoformat()
    w = 1.0
    for _, r in _returns(points, flows, start, 0.0):
        w *= 1 + r
    return (w - 1) * 100


def _money_weighted(flows, end: str, end_value: float) -> tuple[float | None, float | None]:
    """(return over the whole period, annualised) in %. Solved over the period itself: annualising a few
    days first (as XIRR does) runs out of range."""
    days = _days(flows[0][0], end)

    def excess(rate: float) -> float:
        return sum(a * (1 + rate) ** (_days(d, end) / days) for d, a in flows) - end_value

    lo, hi = -0.999999, 1.0
    f_lo = excess(lo)
    while f_lo * excess(hi) > 0 and hi < 1e6:
        hi *= 4
    if f_lo * excess(hi) > 0:
        return None, None
    for _ in range(200):
        mid = (lo + hi) / 2
        if excess(mid) * f_lo > 0:
            lo = mid
        else:
            hi = mid
    rate = (lo + hi) / 2
    return rate * 100, (((1 + rate) ** (365.0 / days) - 1) * 100 if days >= 365 else None)


# ===================================================================================== benchmark

def _simulate(fund: str, currency: str, base: str, points, flows) -> tuple[list[float], list[dict]]:
    """The fund bought (and sold) with the same money on the same days; its value at each valuation."""
    prices = _Series(fund, flows[0][0])
    fx = _Fx(currency, base, flows[0][0])
    trades, moved = [], []
    for d, amount in flows:
        day, price = prices.on_or_after(d)
        if day != d:
            moved.append({"flow_date": d, "priced_on": day})
        trades.append((d, day, amount, amount / (price * fx.on(day))))
    values = []
    for d, _ in points:
        units = sum(u for _, day, _, u in trades if day <= d)
        waiting = sum(a for fd, day, a, _ in trades if fd <= d < day)  # not yet invested: cash
        values.append((units * prices.on_or_before(d) * fx.on(d) if abs(units) > 1e-12 else 0.0) + waiting)
    return values, moved


def benchmark_comparison(account: str | None = None, period: str | None = "all") -> dict:
    account = account or portfolio.default_account()
    cfg = settings()
    out: dict = {"account": account, "period": period or "all", "currency": None, "reason": None, "portfolio": None,
                 "benchmarks": {}, "series": [], "note": None}
    try:
        if not account:
            raise Unavailable("No account history yet")
        base = out["currency"] = base_currency(account)
        nav, flows, out["note"] = _history(account)
        start, _ = portfolio._range(period, None, nav[-1][0], nav[0][0])
        before = [p for p in nav if p[0] < start]
        if before:  # the value held at the start of the period is money put in then
            d0, v0 = before[-1]
            nav = [before[-1]] + [p for p in nav if p[0] > d0]
            flows = ([(d0, v0)] if v0 else []) + [f for f in flows if f[0] > d0]
        if len(nav) < 2 or not flows or _days(flows[0][0], nav[-1][0]) < 1:
            raise Unavailable("Too short a history: two valuations on different days are needed")
        points = nav
        end, v1 = points[-1]
        mwr, mwr_a = _money_weighted(flows, end, v1)
        twr = _twr(points, flows)
    except Unavailable as e:
        out["reason"] = str(e)
        return out
    out["from"], out["to"] = flows[0][0], end
    out["portfolio"] = {"end_value": _r(v1), "net_invested": _r(sum(a for _, a in flows)), "mwr_pct": _r(mwr),
                        "mwr_annualized_pct": _r(mwr_a), "twr_pct": _r(twr),
                        "mwr_reason": None if mwr is not None else "The cash flows have no single money-weighted return"}
    series: dict[str, list[float]] = {}
    for key, bench in (("sp500", cfg.sp500), ("global_equity", cfg.global_equity)):
        entry: dict = {"symbol": bench.symbol, "currency": bench.currency, "reason": None}
        out["benchmarks"][key] = entry
        try:
            values, entry["moved_flows"] = _simulate(bench.symbol, bench.currency, base, points, flows)
        except Unavailable as e:
            entry["reason"] = str(e)
            continue
        series[key] = values
        b_mwr, b_mwr_a = _money_weighted(flows, end, values[-1])
        # the same chain as the portfolio's, so the two compare like for like
        overdrawn = any(v < -1e-6 for v in values)
        b_twr = None if overdrawn else _twr([(d, v) for (d, _), v in zip(points, values)], flows)
        entry.update(end_value=_r(values[-1]), mwr_pct=_r(b_mwr), mwr_annualized_pct=_r(b_mwr_a), twr_pct=_r(b_twr),
                     difference_value=_r(v1 - values[-1]),
                     difference_mwr_pp=_r(mwr - b_mwr) if mwr is not None and b_mwr is not None else None,
                     difference_twr_pp=_r(twr - b_twr) if b_twr is not None else None)
        if overdrawn:
            entry["reason"] = "Withdrawals were more than the fund would have been worth: no time-weighted return"
        if entry["moved_flows"]:
            entry["moved_note"] = (f"{len(entry['moved_flows'])} flow(s) fell on a day without a {bench.symbol} price "
                                   "and were applied on the next trading day")
    invested, i = 0.0, 0
    for n, (d, v) in enumerate(points):
        while i < len(flows) and flows[i][0] <= d:
            invested += flows[i][1]
            i += 1
        out["series"].append({"date": d, "portfolio": _r(v), "contributed": _r(invested),
                              **{k: _r(vals[n]) for k, vals in series.items()}})
    return out


# ===================================================================================== risk

def _drawdown(index: list[tuple[str, float]]) -> dict:
    peak_i, worst, at = 0, 0.0, None
    for i, (_, w) in enumerate(index):
        if w > index[peak_i][1]:
            peak_i = i
        dd = w / index[peak_i][1] - 1 if index[peak_i][1] > 0 else 0.0
        if dd < worst - 1e-12:
            worst, at = dd, (peak_i, i)
    if at is None:
        return {"max_drawdown_pct": 0.0, "peak_date": None, "trough_date": None, "recovery_date": None}
    p, t = at
    recovered = next((d for d, w in index[t + 1:] if w >= index[p][1] * (1 - 1e-9)), None)
    return {"max_drawdown_pct": _r(worst * 100), "peak_date": index[p][0], "trough_date": index[t][0],
            "recovery_date": recovered}


def _volatility(rets: list[float]) -> float:
    mean = sum(rets) / len(rets)
    return math.sqrt(sum((r - mean) ** 2 for r in rets) / (len(rets) - 1) * 252) * 100


def risk(account: str | None = None, days: int | None = None) -> dict:
    """Drawdown and volatility of flow-adjusted daily returns (all history, or the last `days`)."""
    account = account or portfolio.default_account()
    out: dict = {"account": account, "reason": None, "note": None, "from": None, "to": None, "drawdown": None,
                 "drawdown_reason": None, "volatility": {}, "series": []}
    try:
        if not account:
            raise Unavailable("No account history yet")
        nav, flows, out["note"] = _history(account)
        if days:
            since = (date.today() - timedelta(days=days)).isoformat()
            nav = [p for p in nav if p[0] >= since]
        if len(nav) < 2:
            raise Unavailable("Too short a history: two valuations are needed")
    except Unavailable as e:
        out["reason"] = str(e)
        return out
    rets = _returns(nav[1:], flows, nav[0][0], nav[0][1])
    dates = [nav[0][0]] + [d for d, _ in rets]
    gaps = [_days(a, b) for a, b in zip(dates, dates[1:])]
    index, w = [(nav[0][0], 1.0)], 1.0
    for d, r in rets:
        w *= 1 + r
        index.append((d, w))
    out["from"], out["to"] = dates[0], dates[-1]
    if len(rets) < MIN_DRAWDOWN_RETURNS:
        out["drawdown_reason"] = f"Too short a history: {len(rets)} returns, {MIN_DRAWDOWN_RETURNS} needed"
    else:
        out["drawdown"] = _drawdown(index)
        # in money: the fall of the cumulative gain, which deposits and withdrawals do not move
        opening = flows[0][0]
        gain = [v - sum(a for fd, a in flows if opening <= fd <= d) for d, v in nav]
        peak, fall = gain[0], 0.0
        for g in gain:
            peak = max(peak, g)
            fall = min(fall, g - peak)
        out["drawdown"]["max_drawdown_value"] = _r(fall)
        if max(gaps) > MAX_DAILY_GAP:
            out["drawdown"]["note"] = "Valuations are not daily: falls between them are not seen"
    for window in (30, 90):
        reason = None
        if len(rets) < window:
            reason = f"Needs {window} daily returns; there are {len(rets)}"
        elif max(gaps[-window:]) > MAX_DAILY_GAP:
            reason = "Valuations are not daily"
        out["volatility"][f"d{window}"] = {
            "annualized_pct": None if reason else _r(_volatility([r for _, r in rets[-window:]])), "reason": reason}
    peak = 0.0
    for i, (d, wv) in enumerate(index):
        peak = max(peak, wv)
        row = {"date": d, "drawdown_pct": _r((wv / peak - 1) * 100) if peak else 0.0}
        for window in (30, 90):
            if i >= window and max(gaps[i - window:i]) <= MAX_DAILY_GAP:
                row[f"vol{window}_pct"] = _r(_volatility([r for _, r in rets[i - window:i]]))
        out["series"].append(row)
    return out


def trade_r(limit: int = 50) -> dict:
    from .trading import trading

    res = trading.trades(limit=100000)
    closed = [t for t in res["trades"] if t["status"] == "closed"]
    st = res["stats"]
    return {k: st.get(k) for k in ("closed_trades", "with_planned_stop", "without_planned_stop", "avg_r", "expectancy",
                                   "expectancy_with_stop", "expectancy_r")} | {
        "trades": [{k: t.get(k) for k in ("symbol", "side", "closed_at", "net_pnl", "planned_stop", "r_multiple")}
                   for t in sorted(closed, key=lambda t: -t["closed_at"])[:limit]]}


# ===================================================================================== holdings

def _latest_positions(account: str) -> tuple[str | None, list]:
    with db.session_scope() as s:
        rows = s.scalars(select(db.PositionSnapshotRow).where(db.PositionSnapshotRow.account == account)).all()
    if not rows:
        return None, []
    last = max(r.date for r in rows)
    return last, [r for r in rows if r.date == last]


def holdings(account: str | None = None) -> dict:
    """Current holdings in base currency: the connected account when it is this one, else the latest
    statement. `cash` is the account value that is not a holding (cash and accruals)."""
    from .trading import trading

    account = account or portfolio.default_account()
    out: dict = {"account": account, "source": None, "as_of": None, "currency": "USD", "total": None, "cash": None,
                 "holdings": [], "reason": None}
    if not account:
        out["reason"] = "No account history yet"
        return out
    out["currency"] = base = base_currency(account)
    live = None
    try:
        st = trading.status()
        if st.get("connected") and st.get("account") == account:
            live = trading.overview()
    except Exception:  # broker trouble must not hide the statement
        live = None
    day, rows = _latest_positions(account)
    rates: dict[str, _Fx] = {}

    def statement_row(r) -> dict:
        value = r.value_base
        if value is None and r.value is not None:
            try:
                cur = r.currency or base
                rates[cur] = rates.get(cur) or _Fx(cur, base, day)
                value = r.value * rates[cur].on(day)
            except Unavailable as e:
                out["reason"] = f"{r.symbol}: {e}"
        return {"symbol": r.symbol, "asset_class": r.asset_class, "qty": r.qty, "value": _r(value),
                "cost": _r(r.cost_basis * value / r.value) if r.cost_basis is not None and r.value and value is not None
                else None,
                "unrealized": _r(r.unrealized * value / r.value) if r.unrealized is not None and r.value and value is not None
                else None}

    if live and live["capital"] and live["capital"].get("net_liquidation"):
        fx = live["account"].get("usd_to_base") or 1.0
        out.update(source="live", as_of=datetime.now(UTC).date().isoformat(), total=live["capital"]["net_liquidation"],
                   currency=live["capital"].get("currency") or base)
        for p in live["positions"]:
            value = p["market_value"]
            if value is None:
                value = p["qty"] * (p.get("market_price") or p["avg_cost"])
            out["holdings"].append({"symbol": p["symbol"], "asset_class": "STK", "qty": p["qty"], "value": _r(value * fx),
                                    "cost": _r(p["avg_cost"] * p["qty"] * fx),
                                    "unrealized": _r(p["unrealized_pnl"] * fx) if p.get("unrealized_pnl") is not None else None})
        # the broker feed lists stocks only: keep what else the last statement held
        out["holdings"] += [statement_row(r) for r in rows if r.asset_class not in ("STK", "CASH")]
    elif rows:
        with db.session_scope() as s:
            nav = s.get(db.NavRow, (account, day))
        out["holdings"] = [statement_row(r) for r in rows if r.asset_class != "CASH"]
        cash_rows = [statement_row(r) for r in rows if r.asset_class == "CASH"]
        known = sum(h["value"] or 0 for h in out["holdings"] + cash_rows)
        out.update(source="statement", as_of=day, total=nav.total if nav else _r(known))
    else:
        out["reason"] = "No holdings known: import a statement with open positions, or connect the broker"
        return out
    out["cash"] = _r(out["total"] - sum(h["value"] or 0 for h in out["holdings"]))
    return out


# ===================================================================================== sleeves

def _sleeve_history(account: str, cfg: PortfolioSettings, sleeve: str) -> dict:
    """Time-weighted return of a sleeve (by today's tags) over the trailing run of daily position
    statements whose quantities reconcile with the recorded executions."""
    base = base_currency(account)
    with db.session_scope() as s:
        snaps: dict[str, dict[str, db.PositionSnapshotRow]] = defaultdict(dict)
        for r in s.scalars(select(db.PositionSnapshotRow).where(db.PositionSnapshotRow.account == account)):
            if r.asset_class != "CASH":
                snaps[r.date][r.symbol] = r
            else:
                snaps[r.date]  # a day with only cash is still a statement day
        fills = [(_et_date(f.time), f) for f in s.scalars(select(db.FillRow).where(db.FillRow.account == account))
                 if f.asset_class != "CASH"]
        income = [(c.date, c) for c in s.scalars(select(db.CashFlowRow).where(
            db.CashFlowRow.account == account, db.CashFlowRow.kind.in_(("dividend", "tax")),
            db.CashFlowRow.symbol.is_not(None)))]
    days = sorted(snaps)
    rets: list[tuple[str, float]] = []
    start, why = None, "Needs position statements on at least two days no more than a long weekend apart"
    for a, b in zip(days, days[1:]):
        try:
            if _days(a, b) > MAX_DAILY_GAP:
                raise Unavailable(f"No position statement between {a} and {b}")
            window = [f for d, f in fills if a < d <= b and sleeve_of(cfg, account, f.symbol) == sleeve]
            symbols = {x for x in {*snaps[a], *snaps[b]} if sleeve_of(cfg, account, x) == sleeve} | {f.symbol for f in window}
            v0 = v1 = buys = sells = 0.0
            for sym in symbols:
                p0, p1 = snaps[a].get(sym), snaps[b].get(sym)
                mine = [f for f in window if f.symbol == sym]
                net = sum(f.qty if f.side == "buy" else -f.qty for f in mine)
                if abs((p0.qty if p0 else 0) + net - (p1.qty if p1 else 0)) > 1e-6:
                    raise Unavailable(f"{sym}: holdings changed between {a} and {b} without matching executions "
                                      "(transfer, split or missing trades)")
                if any(p and p.value_base is None for p in (p0, p1)):
                    raise Unavailable(f"{sym}: no value in {base} on {b}")
                v0 += p0.value_base if p0 else 0
                v1 += p1.value_base if p1 else 0
                ref = next((p for p in (p1, p0) if p and p.value), None)
                for f in mine:
                    if (f.currency or base) == base:
                        rate = 1.0
                    elif ref:
                        rate = ref.value_base / ref.value
                    else:
                        raise Unavailable(f"{sym}: no exchange rate for its trades on {b}")
                    gross = f.qty * f.price * (f.multiplier or 1) * rate
                    comm = (f.commission or 0) * rate
                    if f.side == "buy":
                        buys += gross + comm
                    else:
                        sells += gross - comm
            paid = sum(c.amount for d, c in income if a < d <= b and sleeve_of(cfg, account, c.symbol) == sleeve)
            capital = v0 + buys
            if start is None:
                start = a
            rets.append((b, (v1 - v0 - buys + sells + paid) / capital if capital > 1e-9 else 0.0))
        except Unavailable as e:
            rets, start, why = [], None, str(e)
    out: dict = {"return_pct": None, "volatility_pct": None, "max_drawdown_pct": None, "from": start,
                 "to": rets[-1][0] if rets else None, "return_reason": None, "risk_reason": None}
    if not rets or not any(r for _, r in rets):
        out["return_reason"] = out["risk_reason"] = why if not rets else "Nothing held in this sleeve over those days"
        out["from"] = out["to"] = None
        return out
    index, w = [(start, 1.0)], 1.0
    for d, r in rets:
        w *= 1 + r
        index.append((d, w))
    out["return_pct"] = _r((w - 1) * 100)
    if len(rets) >= MIN_DRAWDOWN_RETURNS:
        out["max_drawdown_pct"] = _drawdown(index)["max_drawdown_pct"]
    if len(rets) >= MIN_SLEEVE_VOL_RETURNS:
        out["volatility_pct"] = _r(_volatility([r for _, r in rets]))
    else:
        out["risk_reason"] = f"Volatility needs {MIN_SLEEVE_VOL_RETURNS} daily returns; there are {len(rets)}"
    return out


def sleeves(account: str | None = None) -> dict:
    cfg = settings()
    h = holdings(account)
    acct, total = h["account"], h["total"]
    for x in h["holdings"]:
        x["sleeve"] = sleeve_of(cfg, acct, x["symbol"])
    rows = []
    for name in SLEEVES:
        mine = [x for x in h["holdings"] if x["sleeve"] == name]
        value = sum(x["value"] or 0 for x in mine)
        unvalued = [x["symbol"] for x in mine if x["value"] is None]
        with_cost = [x for x in mine if x["cost"] and x["unrealized"] is not None]
        cost = sum(abs(x["cost"]) for x in with_cost)
        row = {"sleeve": name, "value": _r(value), "share_pct": _r(value / total * 100) if total else None,
               "holdings": [x["symbol"] for x in mine],
               "open_return_pct": _r(sum(x["unrealized"] for x in with_cost) / cost * 100) if cost else None,
               "reason": f"No value for {', '.join(unvalued)}" if unvalued else None}
        if unvalued:
            row["value"] = row["share_pct"] = None
        row |= _sleeve_history(acct, cfg, name) if acct else {}
        rows.append(row)
    return {**h, "sleeves": rows, "cap": cap_status(cfg, h)}


def cap_status(cfg: PortfolioSettings, h: dict) -> dict:
    """Satellite plus untagged holdings against the cap (untagged counts until it is tagged core)."""
    out = {"warn_pct": cfg.satellite_warn_pct, "hard_pct": cfg.satellite_hard_pct, "enforce": cfg.satellite_enforce,
           "satellite_pct": None, "capped_pct": None, "level": None, "reason": None}
    total = h["total"]
    mine = [x for x in h["holdings"] if sleeve_of(cfg, h["account"], x["symbol"]) != "core"]
    if not total or total <= 0 or any(x["value"] is None for x in mine):
        out["reason"] = h["reason"] or "The account value or a holding's value is unknown"
        return out
    out["satellite_pct"] = _r(sum(abs(x["value"]) for x in mine
                                  if sleeve_of(cfg, h["account"], x["symbol"]) == "satellite") / total * 100)
    pct = sum(abs(x["value"]) for x in mine) / total * 100
    out["capped_pct"] = _r(pct)
    out["level"] = "over" if pct > cfg.satellite_hard_pct else "warning" if pct >= cfg.satellite_warn_pct else "ok"
    return out


def cap_context(symbol: str, account: dict, positions: list[dict], orders: list[dict], quote) -> dict:
    """What the risk check needs: the order's sleeve and the capped exposure already held or working
    (base currency; None when something cannot be valued)."""
    from .broker.base import OPEN_STATUSES

    cfg = settings()
    acct = account.get("account")
    fx = account.get("usd_to_base") or 1.0
    held = {p["symbol"]: p["qty"] for p in positions}
    capped: float | None = 0.0

    def add(value: float | None) -> None:
        nonlocal capped
        capped = None if value is None or capped is None else capped + value

    for p in positions:
        if sleeve_of(cfg, acct, p["symbol"]) != "core":
            price = p.get("market_price") or quote(p["symbol"]) or p.get("avg_cost")
            add(abs(p["market_value"]) * fx if p.get("market_value") is not None
                else abs(p["qty"]) * price * fx if price else None)
    for o in orders:
        opens = held.get(o["symbol"], 0) * (1 if o["side"] == "buy" else -1) >= 0
        if (opens and o.get("role") in (None, "entry") and o["status"] in OPEN_STATUSES and o.get("parent_id") is None
                and sleeve_of(cfg, acct, o["symbol"]) != "core"):
            price = o.get("limit_price") or o.get("stop_price") or quote(o["symbol"])
            add((o["qty"] - (o.get("filled_qty") or 0)) * price * fx if price else None)
    if capped is not None and acct:
        day, rows = _latest_positions(acct)
        for r in rows:
            if r.asset_class not in ("STK", "CASH") and sleeve_of(cfg, acct, r.symbol) != "core":
                add(abs(r.value_base) if r.value_base is not None else None)
    return {"sleeve": sleeve_of(cfg, acct, symbol), "capped_value": capped, "warn_pct": cfg.satellite_warn_pct,
            "hard_pct": cfg.satellite_hard_pct, "enforce": cfg.satellite_enforce}


# ===================================================================================== liquidity

def liquidity(account: str | None = None) -> dict:
    cfg = settings()
    h = holdings(account)
    rows = [{**x, "tier": tier_of(cfg, h["account"], x["symbol"], x["asset_class"]),
             "sleeve": sleeve_of(cfg, h["account"], x["symbol"])} for x in h["holdings"]]
    if h["cash"] is not None:
        rows.append({"symbol": "Cash", "asset_class": "CASH", "qty": None, "value": h["cash"], "tier": "now",
                     "sleeve": None, "cost": None, "unrealized": None})
    total = h["total"]
    tiers = []
    for name in TIERS:
        value = sum(x["value"] or 0 for x in rows if x["tier"] == name)
        tiers.append({"tier": name, "value": _r(value), "share_pct": _r(value / total * 100) if total else None})
    return {"account": h["account"], "as_of": h["as_of"], "currency": h["currency"], "total": total,
            "reason": h["reason"], "tiers": tiers, "holdings": rows}


def metrics(account: str | None = None, period: str | None = "all") -> dict:
    account = account or portfolio.default_account()
    s = sleeves(account)
    return {"account": account, "benchmark": benchmark_comparison(account, period), "sleeves": s, "cap": s["cap"],
            "risk": risk(account), "liquidity": liquidity(account), "trade_r": trade_r(),
            "settings": settings().model_dump()}
