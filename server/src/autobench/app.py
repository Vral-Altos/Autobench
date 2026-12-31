"""FastAPI application: REST API for the web UI, WebSocket event stream, and the MCP endpoint
(/mcp, streamable HTTP) served from the same process so agent actions reach the UI instantly."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from typing import Any
from urllib.parse import urlparse

from fastapi import Body, Depends, FastAPI, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import db, iap, state_store
from .config import REPO_DIR, get_settings
from .mcp_server import mcp
from .providers.base import ProviderError
from .services.broker import BrokerError
from .schemas import AccountSelect, AnalysisIn, AnnotationIn, AnnotationPatch, BrokerConnection, ChartView, ClosePosition, NoteIn
from .schemas import OrderModify, OrderSpec
from .services import alerts as alerts_svc
from .services import claude_accounts, claude_code
from .services import financier as financier_svc
from .services import journal, portfolio, portfolio_metrics
from .services.statements import StatementError
from .services import analyses, annotations, backtest, fundamentals, macro, market, market_context, screener
from .services import scheduler, technicals, workspace
from .services import indicators as ind
from .services import news as news_svc
from .services import options as options_svc
from .services.events import bus
from .services.trading import trading
from .services.qbench import confluence as qconf
from .services.qbench import factors as qfactors
from .services.qbench import hedge as qhedge
from .services.qbench import lab as qlab
from .services.qbench import pairs as qpairs
from .services.qbench import profile as qprofile
from .services.qbench import strategies as qstrat
from .services.qbench import xsection as qxs
from .timeutil import get_interval, resolve_range

log = logging.getLogger(__name__)


# --- request bodies (module level so FastAPI can resolve the annotations) ---


class IndicatorItem(BaseModel):
    name: str
    params: dict[str, Any] = Field(default_factory=dict)


class IndicatorQuery(BaseModel):
    interval: str = "1d"
    lookback: str | None = None
    start: str | None = None
    end: str | None = None
    indicators: list[IndicatorItem]


class BacktestBody(BaseModel):
    symbol: str
    entry: str
    exit: str | None = None
    interval: str = "1d"
    lookback: str = "5y"
    side: str = "long"
    stop_loss_pct: float | None = None
    take_profit_pct: float | None = None
    stop_atr: float | None = None
    target_atr: float | None = None
    max_hold_bars: int | None = None


class StudyBody(BaseModel):
    symbol: str
    condition: str
    interval: str = "1d"
    lookback: str = "10y"
    horizons: list[int] = [5, 10, 20]


class ScreenBody(BaseModel):
    universe: str | None = "all"
    filters: list[dict[str, Any]] = Field(default_factory=list)
    expression: str | None = None
    signal: str | None = None
    search: str | None = None
    sort: str | None = None
    view: str | None = "overview"
    columns: list[str] | None = None
    offset: int = Field(0, ge=0)
    limit: int = Field(50, ge=1, le=500)


class StatementUpload(BaseModel):
    text: str
    filename: str | None = None


class FlexSettings(BaseModel):
    token: str | None = None
    query_id: str | None = None
    auto_sync: bool | None = None
    clear_token: bool = False


class InboxBody(BaseModel):
    ids: list[str] | None = None  # None = every entry
    read: bool = True


class AlertBody(BaseModel):
    symbol: str
    kind: str
    value: float | None = None
    expression: str | None = None
    interval: str = "1d"
    message: str | None = None
    repeat: bool = False
    annotation_id: str | None = None


class LayoutBody(BaseModel):
    data: dict[str, Any]
    summary: str | None = None


class ArmBody(BaseModel):
    confirm: str


class HaltBody(BaseModel):
    flatten: bool = False
    reason: str | None = None


class RejectBody(BaseModel):
    reason: str | None = None


class SimPriceBody(BaseModel):
    symbol: str
    price: float | None = None


_LOCAL_HOSTS = {"127.0.0.1", "localhost", "[::1]", "::1", "testserver", "testclient"}


class IapMiddleware:
    """Cloud Run: every HTTP and WebSocket request must carry a verified IAP identity of an owner (iap.py).
    Only the container's own health probe path is exempt; it is still behind IAP from outside."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] not in ("http", "websocket") or not iap.enabled() or scope.get("path") == "/api/health":
            return await self.app(scope, receive, send)
        headers = {k.decode().lower(): v.decode() for k, v in scope.get("headers") or []}
        if iap.internal_ok(headers.get(iap.INTERNAL_HEADER)):
            # Claude Code inside the container calling Autobench's MCP (token from the workspace .mcp.json)
            return await self.app(scope, receive, send)
        try:
            email = await asyncio.to_thread(iap.verify, headers.get(iap.HEADER))
        except iap.Denied as e:
            if scope["type"] == "websocket":
                await send({"type": "websocket.close", "code": 1008})
                return
            await JSONResponse({"detail": str(e)}, status_code=401)(scope, receive, send)
            return
        scope.setdefault("state", {})["owner"] = email
        return await self.app(scope, receive, send)


def _verified_owner(scope_state) -> bool:
    return iap.enabled() and bool((scope_state or {}).get("owner"))


def trading_guard(request: Request) -> None:
    """Trading writes: only from this machine's UI (or, on Cloud Run, from the owner verified by IAP). The custom
    header cannot be sent cross-site without a CORS preflight (which other origins fail), and the Host check
    defeats DNS rebinding."""
    host = request.url.hostname or ""
    if not _verified_owner(request.scope.get("state")) and host not in _LOCAL_HOSTS and host != get_settings().autobench_host:
        raise HTTPException(403, "Trading requests must come from the local UI")
    if request.headers.get("x-autobench") != "1":
        raise HTTPException(403, "Missing X-Autobench header")


class ClaudeMessage(BaseModel):
    text: str = Field(..., max_length=100_000)
    view: dict[str, Any] | None = None  # what the user has open in the app
    fork: bool = False


class QSymbols(BaseModel):
    symbols: list[str] | None = None
    watchlist: str | None = None

    def resolve(self, minimum: int = 1) -> list[str]:
        syms = list(self.symbols or [])
        if self.watchlist:
            syms += workspace.get_watchlist(self.watchlist)["symbols"]
        syms = list(dict.fromkeys(s.upper() for s in syms if s and not s.startswith("###")))  # skip section headers
        if len(syms) < minimum:
            raise ValueError(f"Give at least {minimum} symbol(s) or a watchlist")
        return syms


class QLabBody(BaseModel):
    strategies: list[str] | None = None
    lookback: str = "15y"
    cost_bps: float = Field(5.0, ge=0, le=100)
    allow_short: bool = False


class QRunBody(BaseModel):
    symbol: str
    strategy: str
    params: dict[str, Any] | None = None
    lookback: str = "10y"
    cost_bps: float = Field(5.0, ge=0, le=100)
    allow_short: bool = False


class QScreenBody(QSymbols):
    weights: dict[str, float] | None = None
    universe: str = "all"
    sector_neutral: bool = False
    sector: str | None = None
    min_score: float | None = None
    limit: int = Field(30, ge=1, le=200)


class QFactorBtBody(QSymbols):
    factor: str = "momentum_12_1"
    top_k: int = Field(5, ge=1, le=50)
    lookback: str = "8y"
    cost_bps: float = Field(10.0, ge=0, le=100)


class QPairsBody(QSymbols):
    lookback: str = "2y"
    min_corr: float = Field(0.6, ge=-1, le=1)
    limit: int = Field(20, ge=1, le=100)


class QAllocBody(QSymbols):
    method: str = "risk_parity"
    lookback: str = "1y"
    max_weight: float | None = Field(None, gt=0, le=1)
    capital: float | None = Field(None, gt=0)


class QHedgeBody(BaseModel):
    positions: dict[str, float] | None = None
    instruments: list[str] | None = None
    lookback: str = "1y"


class ClaudeNew(BaseModel):
    cwd: str
    text: str = Field(..., max_length=100_000)
    name: str | None = None
    view: dict[str, Any] | None = None
    agent: bool = False


class ClaudePrompt(BaseModel):
    text: str = Field("", max_length=claude_code.PROMPT_MAX + 1000)
    note: str | None = None


class ClaudeAgent(BaseModel):
    session: str | None = None


class ClaudeAccountPick(BaseModel):
    account: str = Field(..., max_length=200, description='An account id or label; "auto" lets Autobench choose')
    hours: float | None = Field(None, gt=0, le=192)


class WatchlistPatch(BaseModel):
    add: list[str] | None = None
    remove: list[str] | None = None
    replace: list[str] | None = None


def create_app() -> FastAPI:
    settings = get_settings()
    db.init_db()
    mcp_app = mcp.streamable_http_app(streamable_http_path="/mcp", host=settings.autobench_host)

    @contextlib.asynccontextmanager
    async def lifespan(_app: FastAPI):
        bus.bind_loop(asyncio.get_running_loop())
        if settings.autobench_workspace:
            from pathlib import Path

            iap.write_workspace_mcp(Path(settings.autobench_workspace), settings.autobench_port)
        if settings.autobench_background:
            scheduler.start()
            await asyncio.to_thread(trading.start)
        async with mcp.session_manager.run():
            yield
        scheduler.stop()
        await asyncio.to_thread(trading.stop)
        from .services.broker.gateway import gateway

        if gateway.enabled:
            await asyncio.to_thread(gateway.stop, "Server shutting down")

    app = FastAPI(title="Autobench", version="0.1.0", lifespan=lifespan)
    app.add_middleware(CORSMiddleware, allow_origins=settings.cors_origins, allow_methods=["*"], allow_headers=["*"])
    app.add_middleware(IapMiddleware)  # outermost: nothing runs for a request without an owner identity (Cloud Run)

    @app.exception_handler(ValueError)
    async def _value_error(_r: Request, e: ValueError):
        return JSONResponse({"detail": str(e)}, status_code=400)

    @app.exception_handler(KeyError)
    async def _key_error(_r: Request, e: KeyError):
        return JSONResponse({"detail": str(e).strip("'\"")}, status_code=404)

    @app.exception_handler(ProviderError)
    async def _provider_error(_r: Request, e: ProviderError):
        return JSONResponse({"detail": str(e)}, status_code=502)

    @app.exception_handler(state_store.Superseded)
    async def _superseded(_r: Request, e: state_store.Superseded):
        return JSONResponse({"detail": str(e)}, status_code=503)

    # --- meta -----------------------------------------------------------------------------

    @app.get("/api/health")
    def health():
        from . import state_store

        m = state_store.active()
        return {"ok": True, **market.provider_status(), "alpaca_configured": settings.alpaca_enabled,
                "state": m.status() if m else {"store": "local"}}

    # --- market data ----------------------------------------------------------------------

    @app.get("/api/symbols/search")
    def search(q: str, limit: int = Query(10, ge=1, le=50)):
        return market.search_symbols(q, limit)

    @app.get("/api/quote/{symbol}")
    def quote(symbol: str):
        return market.get_quote(symbol)

    @app.get("/api/bars/{symbol}")
    def bars(symbol: str, interval: str = "1d", lookback: str | None = None, start: str | None = None, end: str | None = None):
        b = market.get_bars(symbol, interval, start=start, end=end, lookback=lookback)
        return {"symbol": b.symbol, "interval": b.interval.name, "source": b.source, "bars": market.bars_to_records(b.df)}

    @app.get("/api/indicators")
    def indicator_list():
        return ind.list_indicators()

    @app.post("/api/indicators/{symbol}")
    def compute_indicators(symbol: str, q: IndicatorQuery):
        """Indicator series aligned to the bars of the requested range (warm-up is fetched separately)."""
        iv = get_interval(q.interval)
        start_ts, end_ts = resolve_range(q.start, q.end, q.lookback, "1y" if not iv.intraday else "5d")
        specs = [(ind.get_spec(i.name), i.params) for i in q.indicators]
        resolved = [(s, ind.resolve_params(s, p)) for s, p in specs]
        warm = max([s.warmup(p) for s, p in resolved] + [0])
        extra = warm * iv.seconds * (1.6 if iv.name == "1d" else 1.0) if not iv.intraday else warm * iv.seconds * 4
        b = market.get_bars(symbol, iv.name, start=int(start_ts - extra), end=end_ts)
        df = b.df
        mask = df.index >= start_ts
        out = []
        for spec, p in resolved:
            res = ind.compute(df, spec.name, p)[mask]
            out.append({"name": spec.name, "label": ind.label(spec, p), "params": p, "overlay": spec.overlay,
                        "outputs": spec.outputs, "levels": spec.levels,
                        "values": {c: [None if v != v else float(v) for v in res[c]] for c in res.columns}})
        return {"symbol": b.symbol, "interval": iv.name, "time": [int(t) for t in df.index[mask]], "results": out}

    @app.get("/api/summary/{symbol}")
    def summary(symbol: str, interval: str = "1d"):
        return technicals.technical_summary(symbol, interval)

    @app.get("/api/multi-timeframe/{symbol}")
    def mtf(symbol: str):
        return technicals.multi_timeframe(symbol)

    @app.get("/api/fundamentals/{symbol}")
    def fund(symbol: str):
        return fundamentals.get_fundamentals(symbol)

    @app.get("/api/statements/{symbol}")
    def statements(symbol: str, statement: str = "income", period: str = "quarterly"):
        return fundamentals.get_financial_statements(symbol, statement, period)

    @app.get("/api/earnings/{symbol}")
    def earnings(symbol: str):
        return fundamentals.get_earnings(symbol)

    @app.get("/api/analysts/{symbol}")
    def analysts(symbol: str):
        return fundamentals.get_analyst_ratings(symbol)

    @app.get("/api/options/{symbol}")
    def options(symbol: str):
        return options_svc.options_overview(symbol)

    @app.get("/api/news")
    def news(symbol: str | None = None, limit: int = Query(15, ge=1, le=50), days: int = 14):
        return news_svc.get_news(symbol, limit, days)

    @app.get("/api/market/overview")
    def overview():
        return market_context.market_overview()

    # --- quant ----------------------------------------------------------------------------

    @app.post("/api/backtest")
    def run_bt(b: BacktestBody):
        return backtest.run_backtest(**b.model_dump())

    @app.post("/api/signal-study")
    def run_study(b: StudyBody):
        return backtest.signal_study(b.symbol, b.condition, b.interval, b.lookback, b.horizons)

    # --- QBench (quant workstation) -------------------------------------------------------

    @app.get("/api/qbench/strategies")
    def q_strategies(kind: str | None = None, family: str | None = None):
        return {"strategies": qstrat.catalog(kind, family, full=True)}

    @app.post("/api/qbench/strategy-run")
    def q_strategy_run(b: QRunBody):
        return qlab.run_strategy(b.symbol, b.strategy, b.params, b.lookback, b.cost_bps, b.allow_short)

    @app.post("/api/qbench/lab/{symbol}")
    def q_lab_run(symbol: str, b: QLabBody = Body(default_factory=QLabBody)):
        res = qlab.run_lab(symbol, b.strategies, b.lookback, b.cost_bps, b.allow_short)
        bus.publish("qbench.lab", {"symbol": res["symbol"], "author": "user", "best": res["best"]})
        return res

    @app.get("/api/qbench/lab/{symbol}")
    def q_lab_last(symbol: str):
        return {"result": qlab.last_lab(symbol)}

    @app.get("/api/qbench/profile/{symbol}")
    def q_profile(symbol: str, lookback: str = "5y"):
        return qprofile.quant_profile(symbol, lookback)

    @app.get("/api/qbench/factors/{symbol}")
    def q_factors(symbol: str):
        return qfactors.factor_scores(symbol)

    @app.post("/api/qbench/factor-screen")
    def q_factor_screen(b: QScreenBody):
        syms = b.resolve() if (b.symbols or b.watchlist) else None
        return qfactors.factor_screen(b.weights, b.universe, b.sector_neutral, b.min_score, b.sector, b.limit, syms)

    @app.post("/api/qbench/factor-backtest")
    def q_factor_backtest(b: QFactorBtBody):
        return qxs.run_factor_backtest(b.resolve(b.top_k + 2), b.factor, b.top_k, b.lookback, b.cost_bps)

    @app.post("/api/qbench/pairs")
    def q_pairs(b: QPairsBody):
        return qpairs.find_pairs(b.resolve(2), b.lookback, b.min_corr, b.limit)

    @app.get("/api/qbench/pair")
    def q_pair(a: str, b: str, lookback: str = "5y", entry_z: float = 2.0, exit_z: float = 0.0, stop_z: float = 4.0,
               notional: float | None = None):
        return qpairs.analyze_pair(a, b, lookback, entry_z=entry_z, exit_z=exit_z, stop_z=stop_z, notional=notional)

    @app.post("/api/qbench/allocate")
    def q_allocate(b: QAllocBody):
        return qhedge.optimize_allocation(b.resolve(2), b.method, b.lookback, b.max_weight, b.capital)

    @app.post("/api/qbench/hedge")
    def q_hedge(b: QHedgeBody):
        return qhedge.hedge_plan(b.positions, b.instruments, b.lookback)

    @app.get("/api/qbench/confluence/{symbol}")
    def q_confluence(symbol: str, run_lab: bool = False):
        return qconf.confluence(symbol, run_lab=run_lab)

    @app.post("/api/qbench/rank")
    def q_rank(b: QSymbols):
        return qconf.rank(b.resolve(0))  # an empty watchlist is a valid (empty) ranking

    # --- annotations ----------------------------------------------------------------------

    @app.get("/api/annotations")
    def ann_list(symbol: str, interval: str | None = None):
        return annotations.list_(symbol, interval)

    @app.post("/api/annotations/{symbol}")
    def ann_create(symbol: str, item: AnnotationIn):
        return annotations.create(symbol, [item], author="user")[0]

    @app.patch("/api/annotations/{annotation_id}")
    def ann_update(annotation_id: str, patch: AnnotationPatch):
        return annotations.update(annotation_id, patch)

    @app.delete("/api/annotations/{annotation_id}")
    def ann_delete(annotation_id: str):
        res = annotations.delete_([annotation_id])
        if not res["deleted"]:
            raise HTTPException(404, f"Annotation {annotation_id} not found")
        return res

    @app.delete("/api/annotations")
    def ann_delete_filtered(symbol: str, tag: str | None = None, author: str | None = None, layer: str | None = None):
        return annotations.delete_(symbol=symbol, tag=tag, author=author, layer=layer)

    # --- analyses / notes / watchlists / view ---------------------------------------------

    @app.get("/api/analyses")
    def an_list(symbol: str | None = None, limit: int = 50):
        return analyses.list_(symbol, limit)

    @app.post("/api/analyses")
    def an_create(a: AnalysisIn):
        return analyses.save(a, author="user")

    @app.get("/api/analyses/{analysis_id}")
    def an_get(analysis_id: str):
        a = analyses.get(analysis_id)
        a["evaluation"] = analyses.evaluate(analysis_id)
        return a

    @app.get("/api/track-record")
    def track(symbol: str | None = None):
        return analyses.track_record(symbol)

    @app.get("/api/notes")
    def notes(symbol: str | None = None, q: str | None = None, limit: int = 50):
        return workspace.list_notes(symbol, query=q, limit=limit)

    @app.post("/api/notes")
    def note_create(n: NoteIn):
        return workspace.save_note(n, author="user")

    @app.put("/api/notes/{note_id}")
    def note_update(note_id: str, n: NoteIn):
        return workspace.save_note(n, note_id, author="user")

    @app.delete("/api/notes/{note_id}")
    def note_delete(note_id: str):
        return workspace.delete_note(note_id)

    @app.get("/api/watchlists")
    def wl_list():
        return workspace.list_watchlists()

    @app.put("/api/watchlists/{name}")
    def wl_update(name: str, p: WatchlistPatch):
        return workspace.update_watchlist(name, p.add, p.remove, p.replace)

    @app.delete("/api/watchlists/{name}")
    def wl_delete(name: str):
        return workspace.delete_watchlist(name)

    @app.get("/api/view")
    def view_get():
        return workspace.get_view()

    @app.put("/api/view")
    def view_set(v: ChartView):
        return workspace.set_view(v, author="user")

    # --- quotes, screener, heatmap, breadth -------------------------------------------------

    @app.get("/api/quotes")
    def quotes(symbols: str):
        syms = [x for x in symbols.split(",") if x.strip()][:300]
        return market.get_quotes(syms)

    @app.get("/api/screener/meta")
    def screener_meta():
        return screener.meta()

    @app.post("/api/screener")
    def screener_run(b: ScreenBody):
        return screener.screen(b.filters, b.expression, b.signal, b.universe, b.sort, b.columns, b.view, b.offset, b.limit,
                               b.search)

    @app.get("/api/screens")
    def screens_list():
        return screener.list_screens()

    @app.put("/api/screens/{name}")
    def screens_save(name: str, spec: dict = Body(...)):
        return screener.save_screen(name, spec)

    @app.delete("/api/screens/{name}")
    def screens_delete(name: str):
        return screener.delete_screen(name)

    @app.get("/api/snapshot/{symbol}")
    def snapshot(symbol: str):
        return screener.snapshot(symbol)

    @app.get("/api/heatmap")
    def heatmap(universe: str = "sp500", period: str = "1d", limit: int = Query(1500, ge=10, le=6000)):
        return screener.heatmap(universe, period, limit=limit)

    @app.get("/api/breadth")
    def breadth(universe: str = "all"):
        return screener.breadth(universe)

    @app.get("/api/universe/status")
    def universe_status():
        from .services.universe import universe as u

        return u.status()

    @app.post("/api/universe/refresh")
    def universe_refresh(parts: str | None = None):
        from .services.universe import universe as u

        wanted = [p for p in (parts or "listings,fundamentals,bars,quotes").split(",") if p]
        bad = [p for p in wanted if p not in u.layers()]
        if bad:
            raise HTTPException(400, f"unknown parts: {', '.join(bad)}")
        u.ensure(wanted)
        return u.status()

    # --- macro, cross-asset, calendars ------------------------------------------------------

    @app.get("/api/macro")
    def macro_dash():
        return macro.macro_dashboard()

    @app.get("/api/macro/series/{series_id}")
    def macro_series(series_id: str, start: str | None = None):
        return macro.macro_series(series_id, start)

    @app.get("/api/markets")
    def markets(groups: str | None = None):
        return macro.markets_board(groups.split(",") if groups else None)

    @app.get("/api/calendar/earnings")
    def cal_earnings(days: int = Query(7, ge=1, le=31), start: str | None = None, universe: str = "all",
                     symbols: str | None = None, min_market_cap: float = 0):
        return macro.earnings_calendar(days, start, universe, symbols.split(",") if symbols else None, min_market_cap)

    @app.get("/api/calendar/economic")
    def cal_economic(days: int = Query(7, ge=1, le=31), start: str | None = None, country: str | None = "United States"):
        return macro.economic_calendar(days, start, country or None)

    # --- alerts -----------------------------------------------------------------------------

    @app.get("/api/alerts")
    def alerts_list(symbol: str | None = None, status: str | None = None):
        return alerts_svc.list_(symbol, status)

    @app.post("/api/alerts")
    def alerts_create(b: AlertBody):
        return alerts_svc.create(**b.model_dump(), author="user")

    @app.patch("/api/alerts/{alert_id}")
    def alerts_update(alert_id: str, patch: dict = Body(...)):
        return alerts_svc.update(alert_id, patch)

    @app.delete("/api/alerts/{alert_id}")
    def alerts_delete(alert_id: str):
        return alerts_svc.delete(alert_id)

    # --- journal ------------------------------------------------------------------------------
    @app.get("/api/journal/trades")
    def journal_trades(symbol: str | None = None, status: str | None = None, limit: int = 100):
        return journal.trades(symbol, status, limit)

    @app.get("/api/journal/trades/{trade_id}")
    def journal_trade(trade_id: str):
        return journal.trade_detail(trade_id)

    @app.get("/api/journal/drawings")
    def journal_drawings(days: int = 30, symbol: str | None = None, author: str | None = None):
        return journal.drawings(days, symbol, author)

    @app.get("/api/journal/performance")
    def journal_performance(days: int = 365):
        return journal.performance(days)

    @app.get("/api/journal/notes")
    def journal_notes(symbol: str | None = None):
        return journal.notes(symbol)

    @app.get("/api/inbox")
    def inbox_list(limit: int = 100, unread: bool = False):
        return alerts_svc.inbox(limit, unread)

    @app.post("/api/inbox/read")
    def inbox_read(b: InboxBody):
        return alerts_svc.mark_read(b.ids, b.read)

    @app.post("/api/inbox/clear")
    def inbox_clear(b: InboxBody):
        return alerts_svc.clear_inbox(b.ids)

    @app.post("/api/alerts/check")
    def alerts_check():
        return alerts_svc.check()

    # --- layouts & UI state -----------------------------------------------------------------

    @app.get("/api/layouts")
    def layouts_list():
        return workspace.list_layouts()

    @app.get("/api/layouts/{name}")
    def layouts_get(name: str):
        return workspace.get_layout(name)

    @app.put("/api/layouts/{name}")
    def layouts_save(name: str, b: LayoutBody):
        return workspace.save_layout(name, b.data, b.summary)

    @app.delete("/api/layouts/{name}")
    def layouts_delete(name: str):
        return workspace.delete_layout(name)

    @app.get("/api/ui-state")
    def ui_state_get():
        return workspace.get_ui_state()

    @app.put("/api/ui-state")
    def ui_state_set(data: dict = Body(...)):
        return workspace.set_ui_state(data)

    @app.post("/api/ui-state")
    async def ui_state_beacon(request: Request):
        """Same as PUT, for navigator.sendBeacon (which can only POST) when the page is closing."""
        import json as _json

        return workspace.set_ui_state(_json.loads(await request.body() or b"{}"))

    @app.get("/api/chart-config")
    def chart_configs():
        return workspace.list_chart_configs()

    @app.get("/api/chart-config/{symbol}")
    def chart_config_get(symbol: str):
        cfg = workspace.get_chart_config(symbol)
        return cfg if cfg is not None else {"layers": None}

    @app.put("/api/chart-config/{symbol}")
    def chart_config_put(symbol: str, data: dict = Body(...)):
        return workspace.save_chart_config(symbol, data)

    @app.post("/api/chart-config/{symbol}")
    async def chart_config_beacon(symbol: str, request: Request):
        import json as _json

        return workspace.save_chart_config(symbol, _json.loads(await request.body() or b"{}"))

    @app.delete("/api/chart-config/{symbol}")
    def chart_config_delete(symbol: str):
        return workspace.delete_chart_config(symbol)

    # --- trading ----------------------------------------------------------------------------
    guard = [Depends(trading_guard)]

    # --- portfolio history (broker statements) -------------------------------------------------
    @app.exception_handler(StatementError)
    async def _statement_error(_r: Request, e: StatementError):
        return JSONResponse({"detail": str(e)}, status_code=400)

    @app.get("/api/portfolio/accounts")
    def portfolio_accounts():
        return {"accounts": portfolio.accounts(), "default": portfolio.default_account()}

    @app.get("/api/portfolio/overview")
    def portfolio_overview(account: str | None = None):
        return portfolio.overview(account)

    @app.get("/api/portfolio/performance")
    def portfolio_performance(account: str | None = None, period: str | None = "all", start: str | None = None,
                              end: str | None = None):
        return portfolio.performance(account, period, start, end)

    @app.get("/api/portfolio/cash-flows")
    def portfolio_cash_flows(account: str | None = None, kind: str | None = None, start: str | None = None,
                             end: str | None = None, limit: int = 1000):
        return {"account": account or portfolio.default_account(),
                "items": portfolio.cash_flows(account, kind, start, end, limit)}

    @app.get("/api/portfolio/metrics")
    def portfolio_metrics_all(account: str | None = None, period: str | None = "all"):
        return portfolio_metrics.metrics(account, period)

    @app.get("/api/portfolio/settings")
    def portfolio_settings():
        return portfolio_metrics.settings().model_dump()

    @app.post("/api/portfolio/settings", dependencies=guard)
    def portfolio_settings_set(body: dict):
        return portfolio_metrics.update_settings(body).model_dump()

    @app.get("/api/portfolio/imports")
    def portfolio_imports():
        return {"imports": portfolio.imports()}

    @app.post("/api/portfolio/import", dependencies=guard)
    def portfolio_import(body: StatementUpload):
        return portfolio.import_statement(body.text, body.filename)

    @app.delete("/api/portfolio/imports/{import_id}", dependencies=guard)
    def portfolio_import_delete(import_id: str):
        try:
            return portfolio.delete_import(import_id)
        except KeyError:
            raise HTTPException(404, "No such import") from None

    @app.get("/api/portfolio/flex")
    def portfolio_flex():
        return portfolio.flex_settings()

    @app.post("/api/portfolio/flex", dependencies=guard)
    def portfolio_flex_set(body: FlexSettings):
        return portfolio.set_flex_settings(body.token, body.query_id, body.auto_sync, body.clear_token)

    @app.post("/api/portfolio/flex/sync", dependencies=guard)
    def portfolio_flex_sync():
        return portfolio.flex_sync()

    @app.exception_handler(BrokerError)
    async def _broker_error(_r: Request, e: BrokerError):
        return JSONResponse({"detail": str(e)}, status_code=503)

    @app.get("/api/trading/status")
    def trading_status():
        trading.start()
        return trading.status()

    @app.post("/api/trading/gateway/start", dependencies=guard)
    def trading_gateway_start():
        """User only: start the managed IB Gateway (Cloud Run) now rather than on the first trading call."""
        from .services.broker.gateway import gateway

        if not gateway.enabled:
            raise HTTPException(400, "IB Gateway is not managed here: start IB Gateway/TWS yourself")
        st = gateway.ensure_running()
        trading.start()
        return st

    @app.post("/api/trading/gateway/stop", dependencies=guard)
    def trading_gateway_stop():
        from .services.broker.gateway import gateway

        if not gateway.enabled:
            raise HTTPException(400, "IB Gateway is not managed here")
        return gateway.stop("Stopped from the Trading page")

    @app.post("/api/trading/gateway/2fa", dependencies=guard)
    def trading_gateway_2fa(body: dict = Body(...)):
        """User only: the one-time code from the owner's authenticator app, typed into IB Gateway's 2FA dialog.
        Never an agent tool."""
        from .services.broker.gateway import gateway

        if not gateway.enabled:
            raise HTTPException(400, "IB Gateway is not managed here")
        try:
            return gateway.submit_2fa_code(str(body.get("code", "")))
        except ValueError as e:
            raise HTTPException(400, str(e)) from e

    @app.get("/api/trading/gateway/screen", dependencies=guard)
    def trading_gateway_screen():
        """User only: a PNG of the managed IB Gateway's screen, to see a login dialog (2FA choice) IBC cannot answer."""
        from fastapi import Response

        from .services.broker.gateway import gateway

        try:
            png = gateway.screenshot()
        except ValueError as e:
            raise HTTPException(400, str(e)) from e
        return Response(png, media_type="image/png", headers={"Cache-Control": "no-store"})

    @app.post("/api/trading/connect", dependencies=guard)
    def trading_connect(body: BrokerConnection):
        return trading.reconnect(body.broker, body.host, body.port, body.client_id, body.account)

    @app.post("/api/trading/account", dependencies=guard)
    def trading_account(body: AccountSelect):
        return trading.select_account(body.account)

    @app.get("/api/trading/overview")
    def trading_overview():
        return trading.overview()

    @app.get("/api/trading/orders")
    def trading_orders(include_done: bool = False, symbol: str | None = None):
        return trading.orders(include_done, symbol)

    @app.post("/api/trading/preview")
    def trading_preview(spec: OrderSpec):
        return trading.preview(spec, "user")

    @app.post("/api/trading/orders", dependencies=guard)
    def trading_submit(spec: OrderSpec):
        return trading.submit(spec, "user")

    @app.patch("/api/trading/orders/{order_id}", dependencies=guard)
    def trading_modify(order_id: str, patch: OrderModify):
        return trading.modify_order(order_id, patch, "user")

    @app.delete("/api/trading/orders/{order_id}", dependencies=guard)
    def trading_cancel(order_id: str):
        return trading.cancel_order(order_id, "user")

    @app.post("/api/trading/positions/{symbol}/close", dependencies=guard)
    def trading_close(symbol: str, body: ClosePosition):
        return trading.close_position(symbol, body, "user")

    @app.get("/api/trading/tickets")
    def trading_tickets(status: str | None = None, symbol: str | None = None, limit: int = Query(100, ge=1, le=1000)):
        return trading.tickets(status, symbol, limit)

    @app.post("/api/trading/tickets/{ticket_id}/approve", dependencies=guard)
    def trading_approve(ticket_id: str):
        return trading.approve(ticket_id)

    @app.post("/api/trading/tickets/{ticket_id}/reject", dependencies=guard)
    def trading_reject(ticket_id: str, body: RejectBody | None = None):
        return trading.reject(ticket_id, body.reason if body else None, "user")

    @app.get("/api/trading/fills")
    def trading_fills(symbol: str | None = None, since: int | None = None, limit: int = Query(500, ge=1, le=20000)):
        return trading.fills(symbol, since, limit)

    @app.get("/api/trading/trades")
    def trading_trades(symbol: str | None = None, status: str | None = None, limit: int = Query(200, ge=1, le=5000)):
        return trading.trades(symbol, status, limit)

    @app.get("/api/trading/equity")
    def trading_equity(days: int = Query(365, ge=1, le=3650)):
        return trading.equity(days)

    @app.get("/api/trading/chart/{symbol}")
    def trading_chart(symbol: str):
        return trading.chart(symbol)

    @app.get("/api/trading/settings")
    def trading_settings():
        return trading.settings().model_dump()

    @app.put("/api/trading/settings", dependencies=guard)
    def trading_settings_put(data: dict = Body(...)):
        return trading.update_settings(data).model_dump()

    @app.post("/api/trading/halt", dependencies=guard)
    def trading_halt(body: HaltBody):
        return trading.halt("user", body.flatten, body.reason)

    @app.post("/api/trading/resume", dependencies=guard)
    def trading_resume():
        return trading.resume()

    @app.post("/api/trading/arm", dependencies=guard)
    def trading_arm(body: ArmBody):
        return trading.arm(body.confirm)

    @app.post("/api/trading/disarm", dependencies=guard)
    def trading_disarm():
        return trading.disarm()

    @app.get("/api/trading/audit")
    def trading_audit(limit: int = Query(200, ge=1, le=5000)):
        return trading.audit(limit)

    @app.post("/api/trading/sim/price", dependencies=guard)
    def trading_sim_price(body: SimPriceBody):
        trading.sim().set_price(body.symbol.upper(), body.price)
        return {"symbol": body.symbol.upper(), "price": body.price}

    @app.post("/api/trading/sim/reset", dependencies=guard)
    def trading_sim_reset(cash: float = Query(100_000, gt=0)):
        sim = trading.sim()
        sim.reset(cash)
        trading.reset_local_history()
        return trading.status()

    # --- Claude Code sessions on this machine. Reading transcripts is as sensitive as writing, so every
    # route takes the local-UI guard.

    @app.exception_handler(claude_code.ClaudeError)
    async def _claude_error(_r: Request, e: claude_code.ClaudeError):
        return JSONResponse({"detail": str(e), "code": e.code}, status_code=e.status)

    @app.get("/api/claude/status", dependencies=guard)
    def claude_status():
        return claude_code.status()

    @app.get("/api/claude/sessions", dependencies=guard)
    def claude_sessions(q: str | None = None, limit: int = Query(100, ge=1, le=1000)):
        return {"sessions": claude_code.sessions(q, limit)}

    @app.post("/api/claude/sessions", dependencies=guard)
    def claude_create(body: ClaudeNew):
        return claude_code.create(body.cwd, body.text, body.name, body.view, body.agent)

    @app.get("/api/claude/sessions/{ref}", dependencies=guard)
    def claude_session(ref: str):
        return claude_code.session(ref)

    @app.get("/api/claude/sessions/{ref}/messages", dependencies=guard)
    def claude_messages(ref: str, limit: int = Query(60, ge=1, le=500)):
        return claude_code.messages(ref, limit)

    @app.post("/api/claude/sessions/{ref}/messages", dependencies=guard)
    def claude_send(ref: str, body: ClaudeMessage):
        return claude_code.send(ref, body.text, body.view, body.fork)

    @app.get("/api/claude/system-prompt", dependencies=guard)
    def claude_prompt_get():
        return claude_code.system_prompt()

    @app.put("/api/claude/system-prompt", dependencies=guard)
    def claude_prompt_put(body: ClaudePrompt):
        return claude_code.set_system_prompt(body.text, "user", body.note)

    @app.exception_handler(claude_accounts.AccountError)
    async def _account_error(_r: Request, e: claude_accounts.AccountError):
        return JSONResponse({"detail": str(e), "code": e.code}, status_code=e.status)

    @app.get("/api/claude/accounts", dependencies=guard)
    def claude_accounts_get(refresh: bool = False):
        if refresh:
            claude_accounts.refresh()
        return claude_accounts.status()

    @app.put("/api/claude/accounts", dependencies=guard)
    def claude_accounts_pick(body: ClaudeAccountPick):
        return claude_accounts.use(body.account, body.hours, by="user")

    @app.put("/api/claude/agent", dependencies=guard)
    def claude_agent_set(body: ClaudeAgent):
        return claude_code.set_agent_session(body.session)

    @app.post("/api/claude/agent/messages", dependencies=guard)
    def claude_agent_send(body: ClaudeMessage):
        return claude_code.send_agent(body.text, body.view)

    @app.post("/api/claude/sessions/{ref}/stop", dependencies=guard)
    def claude_stop(ref: str):
        return claude_code.stop(ref)

    @app.post("/api/events/relay")
    def relay(request: Request, msg: dict = Body(...)):
        """Re-broadcast events from a separate (stdio) MCP process. Local clients only."""
        if request.client and request.client.host not in ("127.0.0.1", "::1", "localhost", "testclient"):
            raise HTTPException(403, "relay is local-only")
        if not isinstance(msg.get("type"), str):
            raise HTTPException(400, "type required")
        bus.publish(msg["type"], msg.get("data"))
        return {"ok": True}

    @app.websocket("/ws")
    async def ws(socket: WebSocket):
        # browsers let any site open a WebSocket to localhost, and the stream carries Claude chat text:
        # only this machine's UI (or a non-browser client, which sends no Origin) may listen
        local = _LOCAL_HOSTS | {settings.autobench_host}
        if _verified_owner(socket.scope.get("state")):
            local = local | {socket.url.hostname or ""}  # the service's own host, reached through IAP
        origin = socket.headers.get("origin")
        if (socket.url.hostname or "") not in local or (origin and (urlparse(origin).hostname or "") not in local):
            await socket.close(code=1008)
            return
        await socket.accept()
        q = bus.subscribe()
        try:
            await socket.send_json({"type": "hello", "data": {"view": workspace.get_view()}})
            while True:
                msg = await q.get()
                await socket.send_json(msg)
        except (WebSocketDisconnect, RuntimeError):
            pass
        finally:
            bus.unsubscribe(q)

    # --- Financier mode ---------------------------------------------------------------------
    # Financier's web console (Flutter build) at /financier/, framed by the Mode selector, and its
    # data (vral-altos Firestore, read-only) for the links between the two modes.

    @app.get("/api/financier/status")
    def financier_status():
        return financier_svc.status()

    @app.get("/api/financier/summary")
    def financier_summary(refresh: bool = False):
        # an optional link: no Google login / no access is a state to show, not a failed request
        try:
            return {"available": True, **financier_svc.summary(refresh=refresh)}
        except ProviderError as e:
            return {"available": False, "error": str(e), "project": financier_svc.project()}

    @app.get("/financier", include_in_schema=False)
    def financier_root():
        return RedirectResponse(financier_svc.external_url() or "/financier/")

    @app.get("/financier/{path:path}", include_in_schema=False)
    def financier_files(path: str = ""):
        if url := financier_svc.external_url():
            return RedirectResponse(url)
        if financier_svc.ui_dir() is None:
            return HTMLResponse(
                "<!doctype html><meta charset=utf-8><title>Financier</title>"
                "<body style='font:13px system-ui;background:#0f1218;color:#8b93a5;display:grid;place-items:center;height:100vh;margin:0'>"
                "<div>Financier is not built. Run <code>flutter build web --release --dart-define-from-file=.env</code> "
                "in tools/Financier/app.</div>", status_code=404)
        f = financier_svc.ui_file(path)
        if f is not None and f.name != "index.html":
            # bootstrap and service-worker files pin the build, so they must never be stale
            fresh = f.name in ("flutter_bootstrap.js", "flutter_service_worker.js", "version.json")
            return FileResponse(f, headers={"Cache-Control": "no-cache" if fresh else "public, max-age=3600, must-revalidate"})
        if f is None and "." in path.rsplit("/", 1)[-1]:
            raise HTTPException(404, "Not found")
        # the console itself (and any of its in-app routes)
        return HTMLResponse(financier_svc.index_html(), headers={"Cache-Control": "no-cache"})

    # MCP streamable-HTTP endpoint at /mcp
    app.router.routes.extend(mcp_app.routes)

    ui = REPO_DIR / "app" / "build"
    if ui.is_dir():
        app.mount("/", _UiFiles(directory=ui, html=True), name="web")
    return app


class _UiFiles(StaticFiles):
    """The compiled web UI. Responses are revalidated (ETag) so a rebuild shows up on reload."""

    async def get_response(self, path, scope):
        response = await super().get_response(path, scope)
        response.headers["Cache-Control"] = "no-cache"
        return response
