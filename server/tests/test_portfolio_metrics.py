"""Portfolio metrics: the cash-flow-matched benchmark, flow-adjusted risk, sleeves and the satellite cap,
liquidity tiers and R. All data here is invented."""

import json
from datetime import date, timedelta

import pandas as pd
import pytest
from fastapi.testclient import TestClient
from mcp import Client

from autobench import db
from autobench.app import create_app
from autobench.mcp_server import mcp
from autobench.schemas import OrderSpec, TradingSettings
from autobench.services import cloud_sync, journal, portfolio_metrics as pm
from autobench.services.trading import check_order, trading

from conftest import make_bars

H = {"X-Autobench": "1"}
# Tue 2 Jan 2024 .. Mon 8 Jan 2024
DAYS = ["2024-01-02", "2024-01-03", "2024-01-04", "2024-01-05", "2024-01-08"]


@pytest.fixture
def prices(monkeypatch):
    """A fixed price table: symbol -> {date: close}. Anything else has no prices."""
    table: dict[str, dict[str, float]] = {"SPY": dict(zip(DAYS, [100, 110, 100, 125, 120])),
                                          "VT": {d: 50 for d in DAYS}}

    def get_bars(symbol, interval, start=None, **kw):
        rows = sorted((table.get(symbol) or {}).items())
        df = make_bars([v for _, v in rows]) if rows else make_bars([1.0]).iloc[:0]
        if rows:
            df.index = pd.Index([int(pd.Timestamp(d, tz="UTC").timestamp()) for d, _ in rows], name="t")
        return type("B", (), {"df": df})()

    monkeypatch.setattr(pm, "get_bars", get_bars)
    return table


def seed(account="U1", nav=(), flows=(), positions=(), currency="USD", fills=()):
    with db.session_scope() as s:
        for d, total in nav:
            s.add(db.NavRow(account=account, date=d, total=total, currency=currency))
        for i, (d, kind, amount, *rest) in enumerate(flows):
            s.add(db.CashFlowRow(id=f"{account}-{i}", account=account, date=d, kind=kind, amount=amount,
                                 amount_local=amount, currency=currency, fx_rate=1.0, symbol=rest[0] if rest else None,
                                 description="", import_id="t"))
        for d, sym, cls, qty, value in positions:
            s.add(db.PositionSnapshotRow(account=account, date=d, symbol=sym, asset_class=cls, qty=qty, mark=value / qty,
                                         value=value, value_base=value, cost_basis=value * 0.8, unrealized=value * 0.2,
                                         currency=currency, multiplier=1))


# The worked example, by hand. Flows: +1000 (2 Jan), +1100 (3 Jan), -500 (4 Jan), +1250 (5 Jan) = 2850 net.
# The account also receives a 40 dividend on 5 Jan (income, not a flow).
NAV = list(zip(DAYS, [1000, 2150, 1700, 2990, 3050]))
FLOWS = [(DAYS[0], "deposit", 1000), (DAYS[1], "deposit", 1100), (DAYS[2], "withdrawal", -500),
         (DAYS[3], "deposit", 1250), (DAYS[3], "dividend", 40, "XYZ")]


def test_worked_example(prices):
    seed(nav=NAV, flows=FLOWS)
    res = pm.benchmark_comparison("U1")
    assert res["reason"] is None and res["from"] == DAYS[0] and res["to"] == DAYS[-1]
    p, spy, vt = res["portfolio"], res["benchmarks"]["sp500"], res["benchmarks"]["global_equity"]
    assert p["end_value"] == 3050 and p["net_invested"] == 2850
    # SPY units: 1000/100 = 10, +1100/110 = 10, -500/100 = -5, +1250/125 = 10 -> 25 units x 120 = 3000
    assert [r["sp500"] for r in res["series"]] == [1000, 2200, 1500, 3125, 3000]
    assert spy["end_value"] == 3000 and spy["difference_value"] == 50
    # VT never moves, so it is worth what went in
    assert vt["end_value"] == 2850 and vt["difference_value"] == 200 and vt["mwr_pct"] == 0 and vt["twr_pct"] == 0
    # time-weighted, each day's flow counted at the start of the day:
    twr = (1 + 50 / 2100) * (1 + 50 / 1650) * (1 + 40 / 2950) * (1 + 60 / 2990) - 1
    assert p["twr_pct"] == pytest.approx(twr * 100, abs=0.006)
    b_twr = (1 + 100 / 2100) * (1 - 200 / 1700) * (1 + 375 / 2750) * (1 - 125 / 3125) - 1
    assert spy["twr_pct"] == pytest.approx(b_twr * 100, abs=0.006)
    assert spy["difference_twr_pp"] == pytest.approx((twr - b_twr) * 100, abs=0.011)
    # money-weighted: growing every flow at the reported rate over its share of the 6 days gives the end value
    for rate, end in ((p["mwr_pct"], 3050), (spy["mwr_pct"], 3000)):
        grown = sum(a * (1 + rate / 100) ** ((date(2024, 1, 8) - date.fromisoformat(d)).days / 6)
                    for d, k, a, *_ in FLOWS if k != "dividend")
        assert grown == pytest.approx(end, abs=0.5)
    assert spy["difference_mwr_pp"] == pytest.approx(p["mwr_pct"] - spy["mwr_pct"], abs=0.011)
    assert p["mwr_annualized_pct"] is None  # less than a year


def test_holding_only_the_benchmark_shows_no_difference(prices):
    seed(nav=zip(DAYS, [1000, 2200, 1500, 3125, 3000]), flows=FLOWS[:4])
    spy = pm.benchmark_comparison("U1")["benchmarks"]["sp500"]
    assert spy["difference_value"] == 0 and spy["difference_mwr_pp"] == 0 and spy["difference_twr_pp"] == 0


def test_flow_on_a_day_without_price_and_opening_balance(prices):
    # 500 was already there before the first statement; a deposit dated Saturday is applied on Monday
    seed(nav=[(DAYS[3], 500), (DAYS[4], 700)], flows=[("2024-01-06", "deposit", 200)])
    res = pm.benchmark_comparison("U1")
    spy = res["benchmarks"]["sp500"]
    assert spy["moved_flows"] == [{"flow_date": "2024-01-06", "priced_on": DAYS[4]}] and "next trading day" in spy["moved_note"]
    assert spy["end_value"] == pytest.approx(500 / 125 * 120 + 200)
    assert res["portfolio"]["net_invested"] == 700


def test_exchange_rate(prices):
    prices["USDSGD=X"] = {d: 1.25 for d in DAYS[:4]} | {DAYS[4]: 1.5}
    seed(nav=[(DAYS[0], 1250), (DAYS[4], 1800)], flows=[(DAYS[0], "deposit", 1250)], currency="SGD")
    res = pm.benchmark_comparison("U1")
    # 1250 SGD = 1000 USD = 10 units; 10 x 120 x 1.5 = 1800
    assert res["currency"] == "SGD" and res["benchmarks"]["sp500"]["end_value"] == 1800


def test_missing_data_gives_a_reason(prices):
    seed("A", nav=[(DAYS[0], 100)], flows=[(DAYS[0], "deposit", 100)])
    res = pm.benchmark_comparison("A")
    assert res["portfolio"] is None and "Too short" in res["reason"]
    seed("B", nav=NAV, flows=FLOWS)
    prices["SPY"] = {}
    res = pm.benchmark_comparison("B")
    assert res["benchmarks"]["sp500"].get("end_value") is None and "No prices for SPY" in res["benchmarks"]["sp500"]["reason"]
    assert res["benchmarks"]["global_equity"]["end_value"] == 2850  # the other one still works
    seed("C", nav=NAV, flows=FLOWS, currency="SGD")  # no USDSGD rate
    res = pm.benchmark_comparison("C")
    assert "USDSGD" in res["benchmarks"]["global_equity"]["reason"]
    r = pm.risk("A")
    assert r["drawdown"] is None and "Too short" in r["reason"]
    r = pm.risk("B")
    assert r["drawdown"] is None and "Too short" in r["drawdown_reason"]
    assert r["volatility"]["d30"]["annualized_pct"] is None and "30" in r["volatility"]["d30"]["reason"]
    assert "statement" in pm.risk("nobody")["reason"]


def _walk(returns, moves=None):
    """NAV rows and flows for a list of daily returns; `moves[i]` is money moved on day i."""
    d, v = date(2024, 1, 1), 10_000.0
    nav, flows = [(d.isoformat(), v)], [(d.isoformat(), "deposit", v)]
    for i, r in enumerate(returns):
        d += timedelta(days=1)
        while d.weekday() >= 5:
            d += timedelta(days=1)
        amount = (moves or {}).get(i, 0)
        v = (v + amount) * (1 + r)
        nav.append((d.isoformat(), v))
        if amount:
            flows.append((d.isoformat(), "deposit" if amount > 0 else "withdrawal", amount))
    return nav, flows


def test_deposits_and_withdrawals_change_neither_drawdown_nor_volatility():
    rets = [0.01, -0.02, 0.005, -0.01, 0.03] * 20
    a_nav, a_flows = _walk(rets)
    b_nav, b_flows = _walk(rets, {5: 50_000, 40: -30_000, 70: 1_000, 95: -5_000})
    seed("A", nav=a_nav, flows=a_flows)
    seed("B", nav=b_nav, flows=b_flows)
    a, b = pm.risk("A"), pm.risk("B")
    assert a["drawdown"]["max_drawdown_pct"] == b["drawdown"]["max_drawdown_pct"] < 0
    for w in ("d30", "d90"):
        assert a["volatility"][w]["annualized_pct"] == b["volatility"][w]["annualized_pct"] > 0


def test_drawdown_dates_and_journal(prices):
    nav, flows = _walk([0.10, -0.20, -0.05, 0.10, 0.25, 0.01], {2: -5_000})
    seed("A", nav=nav, flows=flows)
    dd = pm.risk("A")["drawdown"]
    assert dd["max_drawdown_pct"] == -24.0  # 0.8 x 0.95
    assert (dd["peak_date"], dd["trough_date"], dd["recovery_date"]) == (nav[1][0], nav[3][0], nav[5][0])
    assert dd["max_drawdown_value"] < 0


def test_journal_drawdown_ignores_deposits(monkeypatch):
    nav, flows = _walk([0.0] * 6, {2: -8_000, 4: 1_000})
    seed("A", nav=nav, flows=flows)
    monkeypatch.setattr(trading, "_account_filter", lambda: "A")
    eq = journal.performance(days=100_000)["equity"]
    assert eq["max_drawdown_pct"] == 0 and eq["max_drawdown"] == 0


# ------------------------------------------------------------------------------ sleeves, cap, tiers

def _book():
    pos = []
    for d in DAYS:
        pos += [(d, "CORE", "STK", 10, 6000), (d, "PUNT", "STK", 5, 1000), (d, "MYST", "STK", 2, 500),
                (d, "TBIL", "BILL", 1, 1500)]
    seed(nav=[(d, 10_000) for d in DAYS], flows=[(DAYS[0], "deposit", 10_000)], positions=pos)
    pm.update_settings({"sleeves_by_symbol": {"core": "core", "PUNT": "satellite", "TBIL": "core"}})


def test_sleeves_and_tiers(prices):
    _book()
    s = pm.sleeves("U1")
    rows = {r["sleeve"]: r for r in s["sleeves"]}
    assert [rows[k]["value"] for k in ("core", "satellite", "untagged")] == [7500, 1000, 500]
    assert rows["untagged"]["holdings"] == ["MYST"] and s["cash"] == 1000
    assert sum(r["value"] for r in rows.values()) + s["cash"] == s["total"]
    assert rows["core"]["open_return_pct"] == 25.0
    assert rows["core"]["return_pct"] == 0.0 or rows["core"]["return_reason"]
    assert rows["satellite"]["volatility_pct"] is None and rows["satellite"]["risk_reason"]
    assert s["cap"]["satellite_pct"] == 10 and s["cap"]["capped_pct"] == 15 and s["cap"]["level"] == "warning"
    tiers = {t["tier"]: t["value"] for t in pm.liquidity("U1")["tiers"]}
    assert tiers == {"now": 1000, "days": 7500, "weeks": 1500, "locked": 0, "illiquid": 0}
    # an exception for one position wins over the symbol
    pm.update_settings({"sleeves_by_position": {"U1:PUNT": "core"}, "tiers_by_symbol": {"PUNT": "locked"}})
    assert pm.sleeves("U1")["cap"]["capped_pct"] == 5
    assert {t["tier"]: t["value"] for t in pm.liquidity("U1")["tiers"]}["locked"] == 1000
    pm.update_settings({"sleeves_by_position": {"U1:PUNT": None}})
    assert pm.sleeves("U1")["cap"]["capped_pct"] == 15


def test_sleeve_return_needs_reconciling_holdings(prices):
    seed(nav=[(d, 10_000) for d in DAYS], flows=[(DAYS[0], "deposit", 10_000)],
         positions=[(d, "CORE", "STK", 10, v) for d, v in zip(DAYS, [1000, 1100, 1100, 1210, 1210])])
    pm.update_settings({"sleeves_by_symbol": {"CORE": "core"}})
    core = pm.sleeves("U1")["sleeves"][0]
    assert core["return_pct"] == 21.0
    with db.session_scope() as s:  # quantity changes with no execution: a transfer or split
        s.get(db.PositionSnapshotRow, ("U1", DAYS[-1], "CORE")).qty = 20
    core = pm.sleeves("U1")["sleeves"][0]
    assert core["return_pct"] is None and "without matching executions" in core["return_reason"]


def test_settings_are_validated():
    assert pm.settings().satellite_warn_pct == 15 and pm.settings().satellite_hard_pct == 20
    assert pm.settings().satellite_enforce is False
    with pytest.raises(ValueError):
        pm.update_settings({"satellite_warn_pct": 30})
    with pytest.raises(ValueError):
        pm.update_settings({"sleeves_by_symbol": {"AAPL": "moon"}})


ACCOUNT = {"net_liquidation": 100_000, "cash": 100_000, "available_funds": 100_000, "usd_to_base": 1.0, "account": "U1"}


def _check(positions=(), cap=None, **spec):
    return check_order(OrderSpec(**{"symbol": "AAPL", "side": "buy", "qty": 50, "limit_price": 100, "stop_loss": 95,
                                    **spec}), actor="user", account=ACCOUNT, positions=list(positions), open_orders=[],
                       settings=TradingSettings(), price=100.0, orders_today=0, halted=False, paper=True,
                       live_allowed=False, armed=False, connected=True, cap=cap)


def _cap(held, enforce=True, sleeve="satellite"):
    return {"sleeve": sleeve, "capped_value": held, "warn_pct": 15, "hard_pct": 20, "enforce": enforce}


def test_cap_in_the_risk_check():
    over = _check(cap=_cap(16_000))  # 16k + 5k = 21 %
    assert not over["ok"] and any("Satellite cap" in e and "21.0%" in e and "20%" in e for e in over["errors"])
    assert _check(cap=_cap(15_000))["ok"]  # exactly 20 % is allowed
    off = _check(cap=_cap(16_000, enforce=False))
    assert off["ok"] and any("Satellite cap" in w for w in off["warnings"])
    assert _check(cap=_cap(None, enforce=False))["ok"]
    assert not _check(cap=_cap(None))["ok"]  # cannot be checked: refused while enforcing
    assert _check(cap=_cap(50_000, sleeve="core"))["ok"]
    long = [{"symbol": "AAPL", "qty": 500}]
    assert _check(positions=long, cap=_cap(50_000), side="sell", limit_price=101, stop_loss=None)["ok"]  # reduces
    # the other limits are still applied alongside the cap
    assert len(_check(cap=_cap(16_000), qty=500)["errors"]) > 1


def test_cap_through_the_service():
    with TestClient(create_app()) as c:
        c.post("/api/trading/sim/price", json={"symbol": "AAPL", "price": 100}, headers=H)
        buy = {"symbol": "AAPL", "side": "buy", "qty": 50, "order_type": "limit", "limit_price": 99, "stop_loss": 95}
        equity = c.get("/api/trading/overview").json()["capital"]["net_liquidation"]
        level = round(buy["qty"] * 99 / equity * 100, 4)
        assert c.post("/api/portfolio/settings", json={"satellite_enforce": True}).status_code == 403  # no header
        r = c.post("/api/portfolio/settings", headers=H,
                   json={"satellite_enforce": True, "satellite_warn_pct": level * 1.2, "satellite_hard_pct": level * 1.5})
        assert r.status_code == 200, r.text
        assert c.post("/api/trading/orders", json=buy, headers=H).status_code == 200  # within: rests at 99
        order = next(o for o in trading.overview()["orders"] if o.get("role") in (None, "entry"))
        more = c.post("/api/trading/preview", json=buy, headers=H).json()
        assert not more["ok"] and any("Satellite cap" in e for e in more["errors"])  # the working order counts
        r = c.patch(f"/api/trading/orders/{order['id']}", json={"qty": 200}, headers=H)
        assert r.status_code == 400 and "Satellite cap" in r.text
        c.post("/api/portfolio/settings", headers=H, json={"sleeves_by_symbol": {"AAPL": "core"}})
        assert c.post("/api/trading/preview", json=buy, headers=H).json()["ok"]
        c.post("/api/portfolio/settings", headers=H, json={"sleeves_by_symbol": {"AAPL": None}, "satellite_enforce": False})
        assert c.post("/api/trading/preview", json={**buy, "qty": 90}, headers=H).json()["ok"]


# ------------------------------------------------------------------------------------------- R

def test_r_from_the_stop_planned_at_entry(monkeypatch):
    def f(i, side, qty, price, t, sym, ref):
        return {"exec_id": f"E{i}", "symbol": sym, "side": side, "qty": qty, "price": price, "time": t, "commission": 0,
                "ref": ref}

    fills = [f(1, "buy", 10, 100, 1, "A", "ab:T1:entry"), f(2, "sell", 10, 120, 2, "A", "ab:T1:exit"),  # +200, 2R
             f(3, "buy", 10, 50, 3, "B", "ab:T2:entry"), f(4, "sell", 10, 45, 4, "B", None),  # -50, -1R
             f(5, "buy", 10, 20, 5, "C", None), f(6, "sell", 10, 25, 6, "C", None)]  # +50, no planned stop
    monkeypatch.setattr(trading, "fills", lambda **kw: fills)
    monkeypatch.setattr(trading, "_ticket_stops", lambda ids: {"T1": 90, "T2": 45})
    r = pm.trade_r()
    assert (r["closed_trades"], r["with_planned_stop"], r["without_planned_stop"]) == (3, 2, 1)
    assert r["avg_r"] == r["expectancy_r"] == 0.5
    assert r["expectancy"] == pytest.approx(66.67) and r["expectancy_with_stop"] == 75


# ------------------------------------------------------------------------------- surfaces

@pytest.mark.anyio
async def test_rest_mcp_snapshot_and_an_existing_database(prices):
    _book()  # rows only in tables origin/main already has, plus one new app_state key
    with db.session_scope() as s:
        s.delete(s.get(db.StateRow, pm.SETTINGS_KEY))
    assert pm.sleeves("U1")["sleeves"][2]["value"] == 9000  # an existing database: everything untagged
    with TestClient(create_app()) as c:
        m = c.get("/api/portfolio/metrics?account=U1").json()
        assert {"benchmark", "risk", "sleeves", "cap", "liquidity", "trade_r", "settings"} <= set(m)
        assert c.get("/api/portfolio/overview?account=U1").status_code == 200
    async with Client(mcp) as client:
        res = await client.call_tool("get_portfolio_metrics", {"section": "sleeves", "account": "U1"})
        assert not res.is_error and json.loads(res.content[0].text)["sleeves"][2]["sleeve"] == "untagged"
        assert not {t.name for t in (await client.list_tools()).tools} & {"update_portfolio_settings", "set_sleeve"}
    snap = cloud_sync.build_snapshot()
    assert {"account", "live", "nav", "lifetime", "totals", "limits", "trade_stats", "open_trades"} <= set(snap)
    assert {"benchmark_comparison", "sleeves", "satellite_cap", "risk_metrics", "liquidity_tiers", "trade_r"} <= set(snap)
    assert "series" not in snap["benchmark_comparison"]
    cloud_sync.encode(snap)


@pytest.fixture
def anyio_backend():
    return "asyncio"
