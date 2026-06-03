import os
import statistics
import datetime as dt
from typing import Any

import httpx
import uvicorn
from mcp.server.fastmcp import FastMCP
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse

CONGRESS_BASE_URL = os.environ.get(
    "CONGRESS_BASE_URL", "http://congress-api.congress-trades.svc.cluster.local:8000"
)
MCP_TOKEN = os.environ.get("MCP_TOKEN")
PORT = int(os.environ.get("PORT", "8080"))

INSTRUCTIONS = """\
Tools for the self-hosted US congressional stock-trading tracker (congress.white.fm).

Data is self-parsed from House Clerk + Senate eFD disclosures plus a live feed. Everything is
informational, NOT investment advice: members disclose trades up to 45 days late (STOCK Act), so
returns are measured from the disclosure date, not the trade date, and are benchmarked vs SPY.

Typical flows:
  - "How has <member> done?"  -> search_members(q=...) to get the id, then member_track_record(id).
  - "Why is this trade interesting?" -> trade_dossier(trade_id=...) for provenance, member,
    ticker, SEC, policy context, price bars, and a transparent conflict score.
  - "What are people buying?"  -> trade_ideas() or market_overview() (hot tickers / net pressure).
  - "Any strong signals?"  -> recent_signals() (cluster buys, large, options, late, conflicts).
  - "What is unusually active?" -> unusual_activity() ranks first-time, large, clustered, late,
    policy-adjacent, and SEC-adjacent activity.
  - "Which follow-strategy beats SPY?"  -> strategies(), then follow_strategy(key) for the curve.
  - "What does the AI make of it?"  -> ai_summary() (grounded summary + watchlist candidates).
Conviction is a 0-100 score; treat >=50 as high. Amounts are disclosed as ranges.
"""

mcp = FastMCP("congress-trades", instructions=INSTRUCTIONS, host="0.0.0.0", port=PORT)

_client = httpx.AsyncClient(base_url=CONGRESS_BASE_URL, timeout=60.0)


async def _get(path: str, params: dict | None = None) -> Any:
    clean = {k: v for k, v in (params or {}).items() if v is not None}
    resp = await _client.get(path, params=clean)
    if resp.status_code >= 400:
        raise RuntimeError(f"congress GET {path} -> {resp.status_code}: {resp.text[:500]}")
    return resp.json()


def _items(payload: Any) -> list[dict]:
    if isinstance(payload, dict) and isinstance(payload.get("items"), list):
        return payload["items"]
    if isinstance(payload, list):
        return payload
    return []


def _amount_mid(row: dict) -> float:
    if row.get("amount_mid") is not None:
        return float(row.get("amount_mid") or 0)
    lo = row.get("amount_min") or 0
    hi = row.get("amount_max")
    if hi is None:
        hi = lo
    return float(lo or 0) + (float(hi or 0) - float(lo or 0)) / 2


def _signal_types(row: dict) -> set[str]:
    out: set[str] = set()
    for sig in row.get("signals") or []:
        if isinstance(sig, dict) and sig.get("signal_type"):
            out.add(sig["signal_type"])
        elif isinstance(sig, str):
            out.add(sig)
    if row.get("signal_type"):
        out.add(row["signal_type"])
    return out


def _date_prefix(value: Any) -> str | None:
    if not value:
        return None
    return str(value)[:10]


def _start_date(days: int) -> str:
    bounded = max(1, min(days, 3650))
    return (dt.date.today() - dt.timedelta(days=bounded)).isoformat()


def _compact_trade(row: dict) -> dict:
    return {
        "id": row.get("id"),
        "ticker": row.get("ticker"),
        "member": row.get("member") or row.get("member_name"),
        "member_id": row.get("member_id"),
        "party": row.get("party"),
        "chamber": row.get("chamber"),
        "transaction_type": row.get("transaction_type"),
        "transaction_date": _date_prefix(row.get("transaction_date")),
        "disclosure_date": _date_prefix(row.get("disclosure_date")),
        "amount_mid": _amount_mid(row),
        "conviction": row.get("conviction"),
        "return_pct": row.get("return_pct"),
        "bench_return_pct": row.get("bench_return_pct"),
        "signals": sorted(_signal_types(row)),
    }


def _conflict_score(trade: dict, member: dict | None, policy_events: list[dict], sec_events: list[dict]) -> dict:
    signals = _signal_types(trade)
    score = 0
    reasons: list[str] = []

    if member and member.get("committees"):
        score += 10
        reasons.append("member has committee assignments available for oversight context")
    if policy_events:
        vote_events = [e for e in policy_events if "vote" in str(e.get("event_type", ""))]
        score += 25 if vote_events else 15
        reasons.append(f"{len(policy_events)} nearby Congress.gov policy event(s)")
    if sec_events:
        score += 15
        reasons.append(f"{len(sec_events)} nearby SEC event(s) for the ticker")
    if "conflict" in signals or "legislative_context" in signals:
        score += 20
        reasons.append("trade already carries a conflict/policy-context signal")
    if "late_disclosure" in signals:
        score += 10
        reasons.append("late disclosure signal")
    if "large" in signals:
        score += 10
        reasons.append("large trade signal")
    if trade.get("conviction") is not None:
        conviction = int(trade.get("conviction") or 0)
        if conviction >= 60:
            score += 10
            reasons.append(f"high conviction score ({conviction})")
        elif conviction >= 35:
            score += 5
            reasons.append(f"moderate conviction score ({conviction})")

    score = max(0, min(100, score))
    if score >= 70:
        label = "high"
    elif score >= 40:
        label = "medium"
    elif score > 0:
        label = "low"
    else:
        label = "none"
    return {"score": score, "level": label, "reasons": reasons}


def _unusual_score(row: dict, member_history: list[dict] | None = None) -> dict:
    signals = _signal_types(row)
    score = 0
    reasons: list[str] = []
    if row.get("conviction") is not None:
        conviction = int(row.get("conviction") or 0)
        score += min(25, max(0, conviction // 4))
        if conviction >= 50:
            reasons.append(f"conviction {conviction}")
    signal_weights = {
        "cluster_buy": 20,
        "cluster_sell": 18,
        "large": 18,
        "options": 15,
        "late_disclosure": 12,
        "anomaly": 18,
        "conflict": 20,
        "corp_event": 15,
        "legislative_context": 18,
    }
    for sig in sorted(signals):
        weight = signal_weights.get(sig, 5)
        score += weight
        reasons.append(sig.replace("_", " "))
    amount = _amount_mid(row)
    if amount >= 1_000_000:
        score += 15
        reasons.append("million-dollar disclosed range midpoint")
    elif amount >= 250_000:
        score += 8
        reasons.append("large disclosed range midpoint")
    if member_history:
        same_ticker = [t for t in member_history if t.get("ticker") == row.get("ticker") and t.get("id") != row.get("id")]
        if not same_ticker:
            score += 12
            reasons.append("first observed trade in this ticker for member sample")
        mids = [_amount_mid(t) for t in member_history if t.get("id") != row.get("id")]
        if mids and amount > max(statistics.median(mids) * 3, 100_000):
            score += 10
            reasons.append("much larger than member median trade")
    return {"score": min(100, score), "reasons": reasons}


@mcp.tool()
async def query_trades(
    ticker: str | None = None,
    member_id: int | None = None,
    party: str | None = None,
    chamber: str | None = None,
    state: str | None = None,
    transaction_type: str | None = None,
    signal: str | None = None,
    min_amount: int | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
    q: str | None = None,
    sort: str = "transaction_date",
    limit: int = 50,
) -> Any:
    """Search disclosed congressional trades. Filter by ticker, member_id, party
    (Democrat|Republican|Independent), chamber (house|senate), state, transaction_type
    (purchase|sale|exchange), signal (cluster_buy|large|options|late_disclosure|anomaly|conflict),
    min_amount (USD), and a date range on the transaction date (YYYY-MM-DD). `q` is free-text over
    asset/member/ticker. sort is transaction_date|disclosure_date|amount. Returns enriched rows with
    conviction, return_pct and excess vs SPY."""
    return await _get("/api/trades", {
        "ticker": ticker, "member_id": member_id, "party": party, "chamber": chamber,
        "state": state, "transaction_type": transaction_type, "signal": signal,
        "min_amount": min_amount, "start_date": start_date, "end_date": end_date, "q": q,
        "sort": sort, "order": "desc", "limit": min(limit, 500),
    })


@mcp.tool()
async def trade_provenance(trade_id: int) -> Any:
    """Full row-level provenance for a trade: filing metadata, parse status, source URL,
    signal details, source priority, and reconciliation issues."""
    return await _get(f"/api/trades/{trade_id}")


@mcp.tool()
async def trade_dossier(trade_id: int, price_days: int = 180, context_days: int = 120) -> Any:
    """Analyst-style dossier for one trade. Combines row provenance, member profile, ticker
    detail, price bars, SEC 8-K/Form 4 events, Congress.gov policy context, and a transparent
    conflict score. Best first tool when asking "why is this trade notable?"."""
    trade = await _get(f"/api/trades/{trade_id}")
    row = trade.get("trade") if isinstance(trade, dict) and isinstance(trade.get("trade"), dict) else trade
    member_id = row.get("member_id") if isinstance(row, dict) else None
    ticker = (row.get("ticker") or "").upper() if isinstance(row, dict) else ""

    member = await _get(f"/api/members/{member_id}") if member_id else {}
    ticker_payload = await _get(f"/api/tickers/{ticker}") if ticker else {}
    policy = await _get("/api/legislative-events", {
        "ticker": ticker or None,
        "member_id": member_id,
        "days": context_days,
        "limit": 25,
    })
    sec_events = await _get(f"/api/tickers/{ticker}/events") if ticker else {"items": []}
    bars = await _get(f"/api/tickers/{ticker}/bars", {"days": min(price_days, 730)}) if ticker else {"items": []}

    member_obj = member.get("member") if isinstance(member, dict) else None
    policy_items = _items(policy)
    sec_items = _items(sec_events)
    return {
        "trade": row,
        "provenance": trade.get("provenance") if isinstance(trade, dict) else None,
        "member": member_obj,
        "ticker": ticker_payload,
        "policy_context": policy_items,
        "sec_events": sec_items,
        "price_bars": _items(bars),
        "conflict_score": _conflict_score(row, member_obj, policy_items, sec_items) if isinstance(row, dict) else None,
        "interpretation": {
            "disclaimer": "Context only; not investment advice and not evidence of causality.",
            "timing_note": "Congressional disclosures can be filed up to 45 days after transaction date.",
        },
    }


@mcp.tool()
async def conflict_score(trade_id: int, context_days: int = 120) -> Any:
    """Transparent 0-100 conflict/context score for one trade. Uses committee availability,
    nearby Congress.gov events, SEC events, existing signals, late disclosure, trade size, and
    conviction. Returns reasons, not accusations."""
    dossier = await trade_dossier(trade_id=trade_id, price_days=30, context_days=context_days)
    return {
        "trade": _compact_trade(dossier.get("trade") or {}),
        "conflict_score": dossier.get("conflict_score"),
        "policy_context_count": len(dossier.get("policy_context") or []),
        "sec_event_count": len(dossier.get("sec_events") or []),
        "disclaimer": dossier.get("interpretation", {}).get("disclaimer"),
    }


@mcp.tool()
async def search_members(
    q: str | None = None,
    party: str | None = None,
    chamber: str | None = None,
    state: str | None = None,
    limit: int = 25,
) -> Any:
    """Find members of Congress by name (`q`), party, chamber, or state. Returns each member's id
    (use it with member_track_record), party, district, net worth, and trade counts."""
    return await _get("/api/members", {
        "q": q, "party": party, "chamber": chamber, "state": state, "limit": min(limit, 1000),
    })


@mcp.tool()
async def member_track_record(member_id: int) -> Any:
    """Full profile + trading history for one member: party/state/district, committees, estimated
    net worth, disclosure-lag stats, sector mix, recent trades, and weighted excess return vs SPY.
    Get the id from search_members first."""
    return await _get(f"/api/members/{member_id}")


@mcp.tool()
async def top_performers(metric: str = "performance", min_trades: int = 5, limit: int = 25) -> Any:
    """Leaderboard of members. metric = performance (weighted excess vs SPY) | volume | activity |
    late (worst disclosure lag). min_trades filters out small samples."""
    return await _get("/api/leaderboard", {
        "metric": metric, "min_trades": min_trades, "limit": min(limit, 200),
    })


@mcp.tool()
async def trade_ideas(window: int = 90, party: str | None = None, chamber: str | None = None) -> Any:
    """Ranked, disclaimer-wrapped 'ideas' derived from recent disclosures over the last `window`
    days (most-bought, cluster accumulation, high conviction). Informational only — not advice."""
    return await _get("/api/ideas", {"window": min(window, 365), "party": party, "chamber": chamber})


@mcp.tool()
async def recent_signals(signal_type: str | None = None, limit: int = 50) -> Any:
    """Recent trades carrying notable signals, highest summed score first. signal_type =
    cluster_buy | cluster_sell | large | options | late_disclosure | anomaly | conflict |
    corp_event. Omit to get all signal types."""
    return await _get("/api/signals", {"signal_type": signal_type, "limit": min(limit, 300)})


@mcp.tool()
async def unusual_activity(
    days: int = 90,
    ticker: str | None = None,
    party: str | None = None,
    chamber: str | None = None,
    limit: int = 25,
) -> Any:
    """Rank recent trades by unusualness: existing signals, high conviction, large ranges,
    first observed ticker in the member sample, and size vs member median. This is a triage
    queue for research, not a buy/sell recommendation."""
    trades = await _get("/api/trades", {
        "ticker": ticker,
        "party": party,
        "chamber": chamber,
        "start_date": _start_date(days),
        "sort": "disclosure_date",
        "order": "desc",
        "limit": 300,
    })
    rows = _items(trades)
    ranked = []
    member_cache: dict[int, list[dict]] = {}
    for row in rows:
        member_id = row.get("member_id")
        history = None
        if member_id:
            if member_id not in member_cache:
                member_rows = await _get("/api/trades", {"member_id": member_id, "limit": 200})
                member_cache[member_id] = _items(member_rows)
            history = member_cache[member_id]
        unusual = _unusual_score(row, history)
        if unusual["score"] <= 0:
            continue
        ranked.append({"unusual_score": unusual["score"], "reasons": unusual["reasons"], "trade": _compact_trade(row)})
    ranked.sort(key=lambda x: x["unusual_score"], reverse=True)
    return {
        "window_days": days,
        "items": ranked[: min(limit, 100)],
        "disclaimer": "Unusual means worth researching; it does not imply misconduct or investment merit.",
    }


@mcp.tool()
async def alert_candidates(
    ticker: str | None = None,
    member_id: int | None = None,
    min_score: int = 50,
    days: int = 90,
    limit: int = 50,
) -> Any:
    """Generate candidate alerts without persisting anything: high-conviction trades, watched
    ticker/member activity, late disclosures, SEC-adjacent trades, and policy-adjacent trades.
    Use this to decide what should become a notification rule."""
    rows = _items(await _get("/api/trades", {
        "ticker": ticker,
        "member_id": member_id,
        "start_date": _start_date(days),
        "sort": "disclosure_date",
        "order": "desc",
        "limit": 300,
    }))
    out = []
    for row in rows:
        score = int(row.get("conviction") or 0)
        signals = _signal_types(row)
        reasons = []
        if score >= min_score:
            reasons.append(f"conviction {score}")
        for sig in ("late_disclosure", "corp_event", "legislative_context", "conflict", "cluster_buy", "cluster_sell"):
            if sig in signals:
                reasons.append(sig.replace("_", " "))
        if ticker and row.get("ticker") == ticker.upper():
            reasons.append(f"watched ticker {ticker.upper()}")
        if member_id and row.get("member_id") == member_id:
            reasons.append(f"watched member {member_id}")
        if reasons:
            out.append({"reasons": reasons, "trade": _compact_trade(row)})
    return {"window_days": days, "items": out[: min(limit, 200)]}


@mcp.tool()
async def ticker_detail(symbol: str) -> Any:
    """Everything disclosed about one ticker: company/sector, live price + retail sentiment, party
    split of traders, and the full list of congressional trades in that name."""
    return await _get(f"/api/tickers/{symbol.upper()}")


@mcp.tool()
async def ticker_price_context(symbol: str, days: int = 365) -> Any:
    """Daily price bars and disclosure markers for a ticker. Disclosure markers are public
    disclosure dates, not transaction dates."""
    return await _get(f"/api/tickers/{symbol.upper()}/bars", {"days": days})


@mcp.tool()
async def ticker_sec_events(symbol: str) -> Any:
    """Recent SEC 8-K and Form 4 events matched to a tracked ticker by CIK."""
    return await _get(f"/api/tickers/{symbol.upper()}/events")


@mcp.tool()
async def ticker_research_brief(symbol: str, days: int = 180) -> Any:
    """Research brief for a ticker: congressional trading detail, policy context, SEC 8-K/Form 4
    events, price context, top unusual trades, and party/member participation."""
    sym = symbol.upper()
    ticker = await _get(f"/api/tickers/{sym}")
    policy = await _get("/api/legislative-events", {"ticker": sym, "days": days, "limit": 50})
    sec = await _get(f"/api/tickers/{sym}/events")
    bars = await _get(f"/api/tickers/{sym}/bars", {"days": min(days, 730)})
    unusual = await unusual_activity(days=days, ticker=sym, limit=10)
    return {
        "ticker": ticker,
        "policy_context": _items(policy),
        "sec_events": _items(sec),
        "price_bars": _items(bars),
        "unusual_trades": unusual.get("items", []),
        "disclaimer": "Brief is informational context only, not investment advice.",
    }


@mcp.tool()
async def ai_summary(window: int = 7) -> Any:
    """LLM-generated, source-grounded summary of insider activity over the last `window` days, with
    observations and a watchlist of accumulation candidates. Generated by the local Ollama model."""
    return await _get("/api/ai/summary", {"window": window})


@mcp.tool()
async def strategies() -> Any:
    """List backtested follow-strategies (All Congress, Democrats, Republicans, Top performers,
    High-conviction basket) with total return and excess vs SPY. Entry = first close on/after the
    disclosure date, so the 45-day STOCK Act lag is baked in."""
    return await _get("/api/strategies")


@mcp.tool()
async def follow_strategy(key: str) -> Any:
    """Detail for one strategy: equity curve vs SPY, current holdings, and metrics. key = all |
    democrat | republican | top_performers | high_conviction."""
    return await _get(f"/api/strategies/{key}")


@mcp.tool()
async def portfolio_overlap() -> Any:
    """Compare the user's paper portfolio against congressional activity: which of your holdings
    members are buying or selling, and net pressure on each."""
    return await _get("/api/portfolio/overlap")


@mcp.tool()
async def market_overview() -> Any:
    """Dashboard snapshot: total/recent trade counts and volume with deltas, house/senate split,
    hot tickers (last 7d, buy/sell pressure), most-active traders, and most-traded tickers."""
    return await _get("/api/stats")


@mcp.tool()
async def data_freshness() -> Any:
    """Ingest health: last successful run per source, stale-source flags, latest disclosure date,
    and source row counts."""
    return await _get("/api/status")


@mcp.tool()
async def committee_exposure() -> Any:
    """Committee-level exposure view: member counts, traded volume, trade counts, and oversight
    sectors inferred from committee assignments."""
    return await _get("/api/committees")


@mcp.tool()
async def policy_context(ticker: str | None = None, member_id: int | None = None, days: int = 120) -> Any:
    """Congress.gov legislative context near trading activity. Filter by ticker sector or member.
    Context only; does not imply causality."""
    return await _get("/api/legislative-events", {"ticker": ticker, "member_id": member_id, "days": days})


@mcp.tool()
async def policy_event_search(
    ticker: str | None = None,
    member_id: int | None = None,
    event_type: str | None = None,
    days: int = 120,
    limit: int = 100,
) -> Any:
    """Search Congress.gov context with event-type filters. event_type examples:
    member_house_vote, house_vote, hearing, committee_meeting, bill, amendment."""
    return await _get("/api/legislative-events", {
        "ticker": ticker,
        "member_id": member_id,
        "event_type": event_type,
        "days": min(days, 730),
        "limit": min(limit, 500),
    })


@mcp.tool()
async def data_reconciliation() -> Any:
    """Parser/comparison-feed data-quality canaries: missing primary rows and unparsed filings."""
    return await _get("/api/reconciliation")


@mcp.tool()
async def disclosure_lag_analytics(days: int = 365) -> Any:
    """Disclosure-lag analytics: histogram, late rate, slowest members, chamber/party splits,
    and recent 45+ day lag trades."""
    return await _get("/api/analytics/disclosure-lag", {"days": days})


class TokenAuth(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        if MCP_TOKEN and request.url.path != "/healthz":
            if request.headers.get("authorization", "") != f"Bearer {MCP_TOKEN}":
                return JSONResponse({"error": "unauthorized"}, status_code=401)
        return await call_next(request)


def main() -> None:
    app = mcp.streamable_http_app()
    app.add_middleware(TokenAuth)
    app.add_route("/healthz", lambda _req: PlainTextResponse("ok"), methods=["GET"])
    uvicorn.run(app, host="0.0.0.0", port=PORT)


if __name__ == "__main__":
    main()
