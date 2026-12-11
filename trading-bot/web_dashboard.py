# ============================================================
# WEB DASHBOARD — Real-time Trading Bot Dashboard
# http://localhost:5555
# Features: Start/Stop, Add/Remove coins, Manual order
# ============================================================
import threading
import logging
import json
import time
from datetime import datetime
from flask import Flask, jsonify, render_template_string, request, session, redirect, url_for
from functools import wraps

logger = logging.getLogger(__name__)

app = Flask(__name__)
app.config["TESTING"] = False
app.config["SECRET_KEY"] = "changeme"  # sẽ được override trong start_web_dashboard

# Set from bot.py
_state = None
_lock = None
_config = None
_exchange = None
_ledger = None
_protected_pending_file_lock = threading.Lock()
_runtime_settings_lock = threading.RLock()

def _persist_runtime_settings(updates: dict):
    """Persist first, then apply the same validated snapshot to runtime."""
    from runtime_settings import save_updates, apply
    with _runtime_settings_lock:
        saved = save_updates(updates)
        apply(_config, saved)
        return saved



def _normalize_protected_pending_symbol(raw: str) -> str:
    """Normalize BASE/BASEUSDT/quarterly futures input or raise ValueError."""
    import re
    symbol = str(raw or "").strip().upper()
    if not symbol:
        raise ValueError("Thiếu symbol")
    if "_" not in symbol and not symbol.endswith("USDT"):
        symbol += "USDT"
    if not re.fullmatch(r"[A-Z0-9]{1,20}USDT(?:_[0-9]{6})?", symbol):
        raise ValueError("Symbol không hợp lệ")
    return symbol


def _save_protected_pending_coins_unlocked(coins: list) -> bool:
    """Persist while caller owns ``_protected_pending_file_lock``."""
    import os
    path = os.path.join(
        os.path.dirname(os.path.abspath(__file__)),
        "protected_pending_order_coins.json",
    )
    tmp_path = f"{path}.tmp"
    try:
        with open(tmp_path, "w", encoding="utf-8") as fh:
            json.dump(coins, fh, ensure_ascii=False, indent=2)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
        return True
    except Exception as exc:
        logger.error(f"[OrderProtect] Save failed: {exc}")
        try:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
        except Exception:
            pass
        return False


def _save_protected_pending_coins(coins: list) -> bool:
    """Atomically persist protected symbols beside bot.py/config.py."""
    with _protected_pending_file_lock:
        return _save_protected_pending_coins_unlocked(coins)


def _web_is_protected_pending_symbol(symbol: str) -> bool:
    symbol = str(symbol or "").strip().upper()
    with _lock:
        protected = tuple(_state.get("protected_pending_order_coins", []))
    return any(
        symbol == base or symbol.startswith(f"{base}_")
        for base in protected
    )


def _web_order_is_reduce_only(order: dict) -> bool:
    value = order.get("reduceOnly", False)
    return value.lower() == "true" if isinstance(value, str) else bool(value)


def _web_guarded_symbol_cancel(symbol: str, close_cleanup: bool = False) -> bool:
    """Cancel entries only for explicit bulk actions; close removes exits only."""
    with _lock:
        protected = _web_is_protected_pending_symbol(symbol)
        if not close_cleanup:
            if protected:
                return False
            _exchange.cancel_all_orders(symbol)
            return True

        # A position close must never delete a manual pending entry, protected
        # or otherwise. Remove only stale reduce-only regular/algo exits.
        for order in _exchange._get(
            "/fapi/v1/openOrders", {"symbol": symbol}, signed=True
        ):
            if _web_order_is_reduce_only(order):
                _exchange._delete(
                    "/fapi/v1/order",
                    {"symbol": symbol, "orderId": order.get("orderId")},
                )
        algo_orders = _exchange._get("/fapi/v1/openAlgoOrders", signed=True)
        if isinstance(algo_orders, list):
            for order in algo_orders:
                if (
                    order.get("symbol") == symbol
                    and _web_order_is_reduce_only(order)
                    and order.get("algoId")
                ):
                    _exchange._delete(
                        "/fapi/v1/algoOrder",
                        {"symbol": symbol, "algoId": order.get("algoId")},
                    )
        return False


def _web_append_trade(trade: dict):
    """Append trade vào _state trade_log và save ngay — tránh mất khi restart."""
    from trade_history import save_history
    if _state is None or _lock is None:
        return
    with _lock:
        _state.setdefault("trade_log", []).append(trade)
        snapshot = list(_state["trade_log"])
    save_history(snapshot)


def _legacy_cycle(trade: dict) -> dict:
    """Adapt one legacy CLOSED row without mixing it into Binance data."""
    when = trade.get("close_time") or trade.get("time", "")
    try:
        closed_ms = int(datetime.strptime(when, "%Y-%m-%d %H:%M:%S").timestamp() * 1000)
    except Exception:
        closed_ms = 0
    pnl = float(trade.get("pnl_usdt", 0) or 0)
    return {
        "cycle_id": f"legacy:{trade.get('symbol', '')}:{when}",
        "symbol": trade.get("symbol", ""),
        "position_side": "BOTH",
        "side": trade.get("side", ""),
        "opened_at": trade.get("time", ""),
        "opened_at_ms": closed_ms,
        "closed_at": when,
        "closed_at_ms": closed_ms,
        "entry_price": float(trade.get("entry", 0) or 0),
        "close_price": float(trade.get("close", 0) or 0),
        "gross_realized_pnl": pnl,
        "commission": 0.0,
        "funding": 0.0,
        "net_pnl": pnl,
        "commission_complete": True,
        "funding_complete": True,
        "net_complete": True,
        "complete": False,
        "boundary_start": True,
    }


def _cycle_financial_event(cycle: dict) -> dict:
    """Legacy-only event adapter; Binance snapshots provide native events."""
    net = cycle.get("net_pnl")
    return {
        "event_id": f"legacy-event:{cycle.get('cycle_id', '')}",
        "event_type": "legacy_close",
        "time_ms": int(cycle.get("closed_at_ms", 0) or 0),
        "time": cycle.get("closed_at", ""),
        "symbol": cycle.get("symbol", ""),
        "gross": float(cycle.get("gross_realized_pnl", 0) or 0),
        "commission": float(cycle.get("commission", 0) or 0),
        "funding": float(cycle.get("funding", 0) or 0),
        "net": float(net or 0) if net is not None else None,
        "commission_complete": bool(cycle.get("commission_complete", True)),
        "net_complete": bool(cycle.get("net_complete", net is not None)),
        "allocation_status": "legacy",
    }


def _financial_snapshot(tlog: list, state_snapshot: dict) -> dict:
    """Return one unmixed financial dataset; this function never performs I/O."""
    cached = None
    if _ledger is not None:
        cached = _ledger.snapshot()
        if cached.get("ready"):
            return cached
    legacy_cycles = [
        _legacy_cycle(item) for item in tlog if item.get("status") == "CLOSED"
    ]
    legacy_events = [_cycle_financial_event(cycle) for cycle in legacy_cycles]
    legacy_net = sum(float(event["net"] or 0) for event in legacy_events)
    return {
        "ready": False,
        "source": "legacy",
        "stale": True,
        "syncing": bool(cached and cached.get("syncing")),
        "errors": list(cached.get("errors", [])) if cached else ["Binance ledger not started"],
        "synced_at": "",
        "window_start": "",
        "window_start_ms": 0,
        "window_clipped": False,
        "cycles": legacy_cycles,
        "financial_events": legacy_events,
        "transfers": [],
        "aggregate": {
            "gross": legacy_net,
            "commission": 0.0,
            "funding": 0.0,
            "net": legacy_net,
            "transfer": 0.0,
            "commission_complete": True,
            "net_complete": True,
            "incomplete_event_count": 0,
        },
        "non_usdt_commission_assets": [],
        "ambiguous_funding_event_ids": [],
        "financial_warnings": ["Legacy rows are excluded from canonical trade outcomes"],
        "account": {
            # Explicitly legacy/available only; the UI warning prevents this
            # fallback from being mistaken for canonical wallet equity.
            "wallet_balance": float(state_snapshot.get("balance", 0) or 0),
            "margin_balance": float(state_snapshot.get("balance", 0) or 0),
            "available_balance": float(state_snapshot.get("balance", 0) or 0),
            "positions": [],
        },
    }


def _financial_events(financial: dict) -> list:
    events = financial.get("financial_events")
    if isinstance(events, list):
        return sorted(
            [dict(event) for event in events],
            key=lambda event: (int(event.get("time_ms", 0) or 0), str(event.get("event_id", ""))),
        )
    return [_cycle_financial_event(cycle) for cycle in _closed_cycles(financial)]


def _closed_cycles(financial: dict) -> list:
    return sorted(
        [cycle for cycle in financial.get("cycles", []) if cycle.get("closed_at_ms")],
        key=lambda cycle: int(cycle.get("closed_at_ms", 0) or 0),
    )


def _complete_closed_cycles(financial: dict) -> list:
    """Only complete, financially classifiable cycles count as outcomes."""
    return [
        cycle for cycle in _closed_cycles(financial)
        if bool(cycle.get("complete", False))
        and bool(cycle.get("net_complete", cycle.get("net_pnl") is not None))
        and cycle.get("net_pnl") is not None
    ]


def _event_totals(events: list) -> dict:
    gross = sum(float(event.get("gross", 0) or 0) for event in events)
    commission = sum(float(event.get("commission", 0) or 0) for event in events)
    funding = sum(float(event.get("funding", 0) or 0) for event in events)
    net_complete = all(bool(event.get("net_complete", True)) for event in events)
    net = sum(float(event.get("net", 0) or 0) for event in events) if net_complete else None
    return {
        "gross": gross,
        "commission": commission,
        "funding": funding,
        "period_net_pnl": net,
        "commission_complete": all(bool(event.get("commission_complete", True)) for event in events),
        "net_complete": net_complete,
        "incomplete_event_count": sum(1 for event in events if not bool(event.get("net_complete", True))),
    }


def _transfer_totals(transfers: list) -> dict:
    unsupported_assets = sorted({
        str(event.get("asset") or "UNKNOWN").upper()
        for event in transfers
        if abs(float(event.get("amount", 0) or 0)) > 0
        and str(event.get("asset") or "UNKNOWN").upper() != "USDT"
    })
    transfer_usdt = sum(
        float(event.get("amount", 0) or 0) for event in transfers
        if str(event.get("asset") or "UNKNOWN").upper() == "USDT"
    )
    return {
        "transfer": transfer_usdt if not unsupported_assets else None,
        "transfer_excluding_unconverted": transfer_usdt,
        "transfer_complete": not unsupported_assets,
        "unsupported_transfer_assets": unsupported_assets,
    }


def _financial_totals(financial: dict, events: list = None, cycles: list = None) -> dict:
    selected_events = _financial_events(financial) if events is None else list(events)
    all_closed = _closed_cycles(financial)
    outcomes = _complete_closed_cycles(financial) if cycles is None else list(cycles)
    totals = _event_totals(selected_events)
    transfer_totals = _transfer_totals(list(financial.get("transfers", [])))
    wins = sum(1 for cycle in outcomes if float(cycle.get("net_pnl", 0)) > 0)
    losses = sum(1 for cycle in outcomes if float(cycle.get("net_pnl", 0)) < 0)
    totals.update({
        **transfer_totals,
        "closed_cycles": len(outcomes),
        "incomplete_cycles": len(all_closed) - len(_complete_closed_cycles(financial)),
        "wins": wins,
        "losses": losses,
        "win_rate": wins / len(outcomes) * 100 if outcomes else 0.0,
    })
    return totals

# ── Auth helpers ──────────────────────────────────────────────────────────────
def require_auth(f):
    """
    Decorator bảo vệ route — redirect về /login nếu chưa đăng nhập.

    Trước đây hàm này TỰ set session["authenticated"] = True rồi cho qua
    ("auto-authenticate"), nên dashboard mở cổng 5555 công khai không có
    mật khẩu: ai biết IP:port là vào vào lệnh / đổi config / tắt bot được.
    """
    @wraps(f)
    def decorated(*args, **kwargs):
        if not session.get("authenticated"):
            # Request từ JS (fetch) → trả 401 JSON để frontend tự redirect,
            # không trả HTML login vào chỗ đang chờ JSON.
            if request.path.startswith("/api/"):
                return jsonify({"ok": False, "error": "unauthorized",
                                "login_required": True}), 401
            return redirect(url_for("login"))
        return f(*args, **kwargs)
    return decorated


# Inline SVG favicon (data URI): no extra route, works before login.
FAVICON_TAG = (
    '<link rel="icon" type="image/svg+xml" href="data:image/svg+xml,'
    "%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 64 64'%3E"
    "%3Crect width='64' height='64' rx='14' fill='%230d1117'/%3E"
    "%3Cline x1='16' y1='18' x2='16' y2='50' stroke='%23f85149' stroke-width='3'/%3E"
    "%3Crect x='11' y='26' width='10' height='16' rx='2' fill='%23f85149'/%3E"
    "%3Cline x1='32' y1='12' x2='32' y2='46' stroke='%233fb950' stroke-width='3'/%3E"
    "%3Crect x='27' y='18' width='10' height='20' rx='2' fill='%233fb950'/%3E"
    "%3Cline x1='48' y1='6' x2='48' y2='40' stroke='%233fb950' stroke-width='3'/%3E"
    "%3Crect x='43' y='10' width='10' height='22' rx='2' fill='%233fb950'/%3E"
    "%3Cpath d='M8 56 L28 46 L38 50 L58 34' fill='none' stroke='%23f0b90b' stroke-width='4' stroke-linecap='round' stroke-linejoin='round'/%3E"
    '%3C/svg%3E">'
)

LOGIN_HTML = """<!DOCTYPE html>
<html lang="vi">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>Trading Bot — Login</title>
  """ + FAVICON_TAG + """
  <style>
    * { margin:0; padding:0; box-sizing:border-box; }
    body {
      background: #0d1117;
      min-height: 100vh;
      display: flex;
      align-items: center;
      justify-content: center;
      font-family: 'Segoe UI', sans-serif;
    }
    .card {
      background: linear-gradient(135deg, #161b22 0%, #0d1117 100%);
      border: 1px solid #30363d;
      border-radius: 16px;
      padding: 40px 36px;
      width: 100%;
      max-width: 380px;
      box-shadow: 0 8px 32px rgba(0,0,0,.6);
    }
    .logo {
      text-align: center;
      margin-bottom: 28px;
    }
    .logo .icon { font-size: 36px; }
    .logo h1 {
      color: #e6edf3;
      font-size: 20px;
      font-weight: 700;
      margin-top: 8px;
      letter-spacing: 1px;
    }
    .logo p { color: #484f58; font-size: 12px; margin-top: 4px; }
    .form-group { margin-bottom: 18px; }
    label { color: #8b949e; font-size: 12px; display: block; margin-bottom: 6px; }
    input[type=password] {
      width: 100%;
      background: #0d1117;
      border: 1px solid #30363d;
      border-radius: 8px;
      color: #e6edf3;
      font-size: 15px;
      padding: 10px 14px;
      outline: none;
      transition: border-color .2s;
    }
    input[type=password]:focus { border-color: #388bfd; }
    .btn-login {
      width: 100%;
      background: linear-gradient(135deg, #238636, #2ea043);
      color: #fff;
      border: none;
      border-radius: 8px;
      padding: 11px;
      font-size: 15px;
      font-weight: 700;
      cursor: pointer;
      transition: opacity .2s;
      letter-spacing: 1px;
    }
    .btn-login:hover { opacity: .88; }
    .error {
      background: rgba(248,81,73,.12);
      border: 1px solid rgba(248,81,73,.4);
      color: #f85149;
      border-radius: 6px;
      padding: 8px 12px;
      font-size: 12px;
      margin-bottom: 16px;
      text-align: center;
    }
    .dot {
      width: 8px; height: 8px; border-radius: 50%;
      background: #3fb950;
      display: inline-block;
      box-shadow: 0 0 6px #3fb950;
      margin-right: 6px;
    }
  </style>
</head>
<body>
  <div class="card">
    <div class="logo">
      <div class="icon">🤖</div>
      <h1><span class="dot"></span>Trading Bot</h1>
      <p>Nhập mật khẩu để truy cập dashboard</p>
    </div>
    {% if error %}
    <div class="error">❌ {{ error }}</div>
    {% endif %}
    <form method="POST" action="/login">
      <div class="form-group">
        <label>MẬT KHẨU</label>
        <input type="password" name="password" placeholder="••••••••••"
               autofocus autocomplete="current-password">
      </div>
      <button type="submit" class="btn-login">🔓 ĐĂNG NHẬP</button>
    </form>
  </div>
</body>
</html>"""


@app.route("/login", methods=["GET", "POST"])
def login():
    error = None
    if request.method == "POST":
        pwd = request.form.get("password", "")
        correct = getattr(_config, "WEB_PASSWORD", "Cr7naldojk")
        if pwd == correct:
            session["authenticated"] = True
            session.permanent = True
            return redirect("/")
        else:
            error = "Sai mật khẩu, thử lại."
    return render_template_string(LOGIN_HTML, error=error)


@app.route("/logout")
def logout():
    session.clear()
    return redirect("/login")

# Cache pending orders — fetch thường xuyên hơn để UI realtime
_pending_orders_cache = []
_pending_orders_last_fetch = 0
_PENDING_ORDERS_TTL = 30  # giây — tăng lên 30s để tránh rate limit

# ═══════════════════════════════════════════════════════════════
# TIN TỨC THỊ TRƯỜNG CRYPTO + MACRO (Fed, lãi suất, CPI...)
# ═══════════════════════════════════════════════════════════════
# Dùng RSS công khai — KHÔNG cần API key.
# Parse bằng xml.etree (stdlib) để không thêm dependency.
# Đã test 07/09/2026: coindesk 25 item, cointelegraph 30, decrypt 37, newsbtc OK.
NEWS_SOURCES = [
    ("CoinDesk",       "https://www.coindesk.com/arc/outboundfeeds/rss/"),
    ("Cointelegraph",  "https://cointelegraph.com/rss"),
    ("Decrypt",        "https://decrypt.co/feed"),
    ("NewsBTC",        "https://www.newsbtc.com/feed/"),
    # Nguồn macro kinh tế — đã test OK trên VPS (ForexLive/Reuters bị block CloudFront)
    ("Yahoo Finance",  "https://finance.yahoo.com/news/rssindex"),
    ("MarketWatch",    "https://feeds.content.dowjones.io/public/rss/mw_realtimeheadlines"),
    ("CNBC Markets",   "https://www.cnbc.com/id/100727362/device/rss/rss.html"),
]

# Từ khoá gắn nhãn. Ưu tiên theo thứ tự trong list (khớp trước thắng).
NEWS_TAG_RULES = [
    ("MACRO", [
        "fed", "federal reserve", "fomc", "powell", "jerome powell",
        "interest rate", "rate cut", "rate hike", "basis point",
        "inflation", "cpi", "ppi", "pce", "jobs report", "nonfarm",
        "unemployment", "treasury", "yield", "recession", "gdp",
        "monetary policy", "quantitative", "dollar index", "dxy",
        "central bank", "ecb", "boj", "tariff", "stimulus",
    ]),
    ("QUY ĐỊNH", [
        "sec ", "sec's", "cftc", "regulat", "lawsuit", "court", "judge",
        "ban ", "banned", "compliance", "mica", "legislation", "senate",
        "congress", "bill ", "law ", "sanction", "enforcement", "settle",
        "approve", "approval", "license", "framework", "treasury dept",
    ]),
    ("ETF", ["etf", "spot etf", "inflow", "outflow", "blackrock", "ishares",
             "grayscale", "fidelity", "ark invest", "aum"]),
    ("THANH LÝ", ["liquidat", "crash", "plunge", "plummet", "tumble", "selloff",
                  "sell-off", "capitulat", "flash crash", "wipeout", "dump"]),
    ("TĂNG MẠNH", ["surge", "soar", "rally", "all-time high", "ath",
                   "record high", "breakout", "skyrocket", "jump"]),
    ("HACK", ["hack", "exploit", "breach", "stolen", "drain", "rug pull",
              "scam", "phishing", "vulnerability"]),
]

# ── IMPACT SCORING ───────────────────────────────────────────
# HIGH  = sự kiện di chuyển thị trường ngay lập tức (CPI, FOMC, NFP...)
# MEDIUM = quan trọng nhưng không ngay lập tức
# LOW   = mặc định
_IMPACT_HIGH = [
    "cpi", "consumer price index",
    "fomc", "fed decision", "rate decision", "rate cut", "rate hike",
    "nonfarm", "nfp", "jobs report", "unemployment rate",
    "pce", "core pce",
    "gdp", "gross domestic product",
    "ppi", "producer price",
    "powell speech", "fed chair", "jerome powell",
    "ecb decision", "boj decision", "bank of england",
    "emergency", "flash crash", "black swan",
    "liquidat", "wipeout", "capitulat",
    "hack", "exploit", "stolen", "drained",
    "rug pull", "scam alert",
    "sec charges", "sec sues", "sec approves",
    "etf approved", "spot etf",
]

_IMPACT_MEDIUM = [
    "inflation", "interest rate", "monetary policy", "stimulus",
    "treasury yield", "dollar index", "dxy", "tariff",
    "retail sales", "ism ", "pmi ", "consumer confidence",
    "earnings", "revenue", "profit", "quarterly",
    "regulation", "congress", "legislation", "senate bill",
    "whale", "large transfer", "exchange outflow", "exchange inflow",
    "all-time high", "ath", "breakout", "record high",
    "etf", "grayscale", "blackrock", "fidelity",
]


def _news_impact(title: str, summary: str = "") -> str:
    """Tính mức impact: HIGH / MEDIUM / LOW dựa trên từ khoá."""
    blob = (title + " " + summary).lower()
    for kw in _IMPACT_HIGH:
        if kw in blob:
            return "HIGH"
    for kw in _IMPACT_MEDIUM:
        if kw in blob:
            return "MEDIUM"
    return "LOW"


# Coin phổ biến — để lọc theo coin
NEWS_COIN_WORDS = {
    "BTC": ["bitcoin", "btc"],
    "ETH": ["ethereum", "ether", "eth"],
    "SOL": ["solana", "sol"],
    "XRP": ["xrp", "ripple"],
    "BNB": ["bnb", "binance coin"],
    "DOGE": ["dogecoin", "doge"],
}

_news_cache = {"items": [], "ts": 0, "errors": []}
_news_lock = threading.Lock()
_NEWS_TTL = 300          # 5 phút — tin tức không cần realtime
_NEWS_MAX_ITEMS = 80     # tăng lên vì thêm nguồn macro


def _news_parse_date(s):
    """Parse pubDate RSS -> timestamp. Trả 0 nếu không parse được."""
    if not s:
        return 0
    try:
        from email.utils import parsedate_to_datetime
        return parsedate_to_datetime(s.strip()).timestamp()
    except Exception:
        pass
    for fmt in ("%a, %d %b %Y %H:%M:%S %z", "%a, %d %b %Y %H:%M:%S %Z",
                "%Y-%m-%dT%H:%M:%S%z", "%Y-%m-%dT%H:%M:%SZ",
                "%Y-%m-%d %H:%M:%S"):
        try:
            return datetime.strptime(s.strip(), fmt).timestamp()
        except Exception:
            continue
    return 0


def _news_tag(title, summary=""):
    """Gắn nhãn theo từ khoá. Trả list nhãn (có thể nhiều)."""
    blob = (title + " " + summary).lower()
    tags = []
    for tag, words in NEWS_TAG_RULES:
        if any(w in blob for w in words):
            tags.append(tag)
    coins = [c for c, words in NEWS_COIN_WORDS.items()
             if any(w in blob for w in words)]
    return tags, coins


def _news_fetch_one(name, url, out, errors):
    """Fetch + parse 1 nguồn RSS. Lỗi 1 nguồn không làm chết các nguồn khác."""
    import xml.etree.ElementTree as ET
    try:
        import requests
        r = requests.get(url, timeout=10, allow_redirects=True,
                         headers={"User-Agent": "Mozilla/5.0 (compatible; TradingBot/1.0)"})
        if r.status_code != 200:
            errors.append(f"{name}: HTTP {r.status_code}")
            return
        root = ET.fromstring(r.content)
        items = root.findall(".//item") or root.findall(
            ".//{http://www.w3.org/2005/Atom}entry")
        for it in items[:25]:
            title = (it.findtext("title")
                     or it.findtext("{http://www.w3.org/2005/Atom}title") or "").strip()
            if not title:
                continue
            link = (it.findtext("link") or "").strip()
            if not link:
                le = it.find("{http://www.w3.org/2005/Atom}link")
                if le is not None:
                    link = le.get("href", "")
            desc = (it.findtext("description")
                    or it.findtext("{http://www.w3.org/2005/Atom}summary") or "")
            # bỏ thẻ HTML trong description
            import re as _re
            desc = _re.sub(r"<[^>]+>", "", desc).strip()[:300]
            pub = (it.findtext("pubDate")
                   or it.findtext("published")
                   or it.findtext("{http://www.w3.org/2005/Atom}updated") or "")
            ts = _news_parse_date(pub)
            tags, coins = _news_tag(title, desc)
            impact = _news_impact(title, desc)
            out.append({
                "title": title, "link": link, "source": name,
                "summary": desc, "ts": ts, "tags": tags, "coins": coins,
                "impact": impact,
            })
    except Exception as e:
        errors.append(f"{name}: {type(e).__name__}")


def get_market_news(force=False):
    """Trả tin tức đã cache. Fetch song song 4 nguồn, cache 5 phút."""
    now = time.time()
    with _news_lock:
        fresh = (now - _news_cache["ts"]) < _NEWS_TTL
        if fresh and not force and _news_cache["items"]:
            return _news_cache["items"], _news_cache["ts"], _news_cache["errors"]

    out, errors, threads = [], [], []
    for name, url in NEWS_SOURCES:
        t = threading.Thread(target=_news_fetch_one,
                             args=(name, url, out, errors), daemon=True)
        t.start()
        threads.append(t)
    for t in threads:
        t.join(timeout=12)

    # Bỏ tin trùng tiêu đề (nhiều nguồn đưa cùng 1 tin)
    seen, uniq = set(), []
    for it in sorted(out, key=lambda x: x["ts"], reverse=True):
        key = it["title"].lower()[:70]
        if key in seen:
            continue
        seen.add(key)
        uniq.append(it)
    uniq = uniq[:_NEWS_MAX_ITEMS]

    with _news_lock:
        # Chỉ ghi đè cache khi lấy được tin — tránh mất tin cũ khi mạng lỗi
        if uniq:
            _news_cache["items"] = uniq
            _news_cache["ts"] = now
        _news_cache["errors"] = errors
        return _news_cache["items"], _news_cache["ts"], errors


HTML_TEMPLATE = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Trading Bot Dashboard</title>
""" + FAVICON_TAG + """
<style>
/* ── Base ── */
* { margin: 0; padding: 0; box-sizing: border-box; }
body { font-family: 'JetBrains Mono', 'Fira Code', monospace; background: #0d1117; color: #c9d1d9; min-height: 100vh; }
.container { max-width: 1200px; margin: 0 auto; padding: 16px; }
.header { display: flex; justify-content: space-between; align-items: center; padding: 16px 20px; background: #161b22; border: 1px solid #30363d; border-radius: 12px; margin-bottom: 16px; }
.header h1 { font-size: 18px; color: #58a6ff; }
.header .status { display: flex; gap: 12px; align-items: center; font-size: 13px; }
.dot { width: 8px; height: 8px; border-radius: 50%; display: inline-block; margin-right: 4px; }
.dot-green { background: #3fb950; box-shadow: 0 0 6px #3fb950; }
.dot-red { background: #f85149; box-shadow: 0 0 6px #f85149; }
.stats { display: grid; grid-template-columns: repeat(auto-fit, minmax(180px, 1fr)); gap: 12px; margin-bottom: 16px; }
.card { background: #161b22; border: 1px solid #30363d; border-radius: 10px; padding: 14px; text-align: center; }
.card .label { font-size: 11px; color: #8b949e; text-transform: uppercase; letter-spacing: 1px; }
.card .value { font-size: 22px; font-weight: bold; margin-top: 4px; }
.green { color: #3fb950; } .red { color: #f85149; } .blue { color: #58a6ff; } .yellow { color: #d29922; }
.section { background: #161b22; border: 1px solid #30363d; border-radius: 10px; padding: 16px; margin-bottom: 16px; }
.section h2 { font-size: 14px; color: #58a6ff; margin-bottom: 12px; padding-bottom: 8px; border-bottom: 1px solid #30363d; }
table { width: 100%; border-collapse: collapse; font-size: 12px; }
th { text-align: left; padding: 8px; color: #8b949e; border-bottom: 1px solid #30363d; }
td { padding: 6px 8px; border-bottom: 1px solid #21262d; }
tr:hover { background: #1c2128; }
.badge { display: inline-block; padding: 2px 8px; border-radius: 4px; font-size: 11px; font-weight: 600; }
.badge-long { background: rgba(63,185,80,0.15); color: #3fb950; }
.badge-short { background: rgba(248,81,73,0.15); color: #f85149; }
.prices-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(140px, 1fr)); gap: 8px; }
.price-item { background: #0d1117; border: 1px solid #21262d; border-radius: 8px; padding: 10px; text-align: center; }
.price-item .coin { font-size: 11px; color: #8b949e; }
.price-item .price { font-size: 15px; font-weight: bold; color: #c9d1d9; margin-top: 2px; }
/* PnL Stats */
.pnl-stats-tabs { display: flex; align-items: center; gap: 6px; margin-bottom: 12px; }
.pnl-tab { padding: 5px 16px; border-radius: 6px; border: 1px solid #30363d; background: #0d1117; color: #8b949e; cursor: pointer; font-size: 13px; transition: all .2s; }
.pnl-tab.active { background: #1f6feb; border-color: #1f6feb; color: #fff; font-weight: 600; }
.pnl-bar-row { display: flex; align-items: center; gap: 8px; margin-bottom: 6px; }
.pnl-bar-label { width: 90px; font-size: 12px; color: #8b949e; flex-shrink: 0; text-align: right; }
.pnl-bar-wrap { flex: 1; background: #161b22; border-radius: 4px; height: 20px; overflow: hidden; position: relative; }
.pnl-bar-fill { height: 100%; border-radius: 4px; transition: width .4s; }
.pnl-bar-val { position: absolute; right: 6px; top: 50%; transform: translateY(-50%); font-size: 12px; font-weight: 600; }
.pnl-bar-meta { width: 80px; font-size: 11px; color: #8b949e; flex-shrink: 0; text-align: right; }
.pnl-summary-row { display: flex; gap: 12px; margin-bottom: 12px; flex-wrap: wrap; }
.pnl-summary-card { flex: 1; min-width: 100px; background: #0d1117; border: 1px solid #21262d; border-radius: 8px; padding: 10px 14px; text-align: center; }
.pnl-summary-card .lbl { font-size: 11px; color: #8b949e; margin-bottom: 4px; }
.pnl-summary-card .val { font-size: 18px; font-weight: 700; }
/* ── Controls ── */
.btn { padding: 8px 16px; border: none; border-radius: 6px; cursor: pointer; font-size: 12px; font-weight: 600; transition: 0.2s; }
.btn-green { background: #238636; color: #fff; } .btn-green:hover { background: #2ea043; }
.btn-red { background: #da3633; color: #fff; } .btn-red:hover { background: #f85149; }
.btn-blue { background: #1f6feb; color: #fff; } .btn-blue:hover { background: #388bfd; }
.btn-sm { padding: 4px 10px; font-size: 11px; }
input, select { background: #0d1117; border: 1px solid #30363d; color: #c9d1d9; padding: 8px 12px; border-radius: 6px; font-size: 12px; font-family: inherit; }
input:focus, select:focus { outline: none; border-color: #58a6ff; }
.control-row { display: flex; gap: 8px; align-items: center; margin-bottom: 10px; flex-wrap: wrap; }
.coin-tag { display: inline-flex; align-items: center; gap: 4px; background: #21262d; border: 1px solid #30363d; border-radius: 6px; padding: 4px 10px; font-size: 12px; }
.coin-tag .remove { cursor: pointer; color: #f85149; font-weight: bold; margin-left: 4px; }
.coin-tag .remove:hover { color: #ff6b6b; }
.liq-bar { height: 6px; background: #21262d; border-radius: 3px; overflow: hidden; margin-top: 4px; }
.liq-fill { height: 100%; border-radius: 3px; transition: width 0.5s; }
.footer { text-align: center; color: #484f58; font-size: 11px; padding: 16px; }
.toast { position: fixed; top: 20px; right: 20px; padding: 12px 20px; border-radius: 8px; font-size: 13px; z-index: 9999; animation: fadeIn 0.3s; }
.toast-ok { background: #238636; color: #fff; } .toast-err { background: #da3633; color: #fff; }
@keyframes fadeIn { from { opacity: 0; transform: translateY(-10px); } to { opacity: 1; transform: translateY(0); } }
@media (max-width: 768px) {
  .stats { grid-template-columns: repeat(2, 1fr); }
  .prices-grid { grid-template-columns: repeat(2, 1fr); }
  .control-row { flex-wrap: wrap; gap: 4px; font-size: 11px; }
  .control-row span { min-width: 120px; }
  .btn { padding: 4px 8px; font-size: 11px; }
  .btn-sm { padding: 2px 6px; font-size: 10px; }
  .section { padding: 10px; margin-bottom: 8px; }
  table { font-size: 11px; }
  th, td { padding: 4px 6px; }
  #tv-chart-section { margin: 0 0 8px 0 !important; }
  .container { padding: 0 6px; }
  h2 { font-size: 13px; }
}
/* ── Pump Nhẹ Radar ── */
.pnhe-wrap { background: linear-gradient(135deg,#0d1117 0%,#0a0d14 100%); border: 1px solid #1a2a3d; border-radius: 12px; padding: 16px; }
.pnhe-header { display:flex; justify-content:space-between; align-items:center; margin-bottom:14px; flex-wrap:wrap; gap:10px; }
.pnhe-title { display:flex; align-items:center; gap:10px; }
.pnhe-dot { width:9px; height:9px; border-radius:50%; background:#388bfd; box-shadow:0 0 8px #388bfd; animation:pulseDot 1.4s ease-in-out infinite; }
.pnhe-coin-list { display:flex; flex-direction:column; gap:6px; }
.pnhe-card { background:#0d1117; border:1px solid #1a2a3d; border-radius:8px; padding:10px 12px; transition:border-color .3s; }
.pnhe-card:hover { border-color:#30363d; }
.pnhe-card.strong  { border-color:rgba(248,81,73,.45); background:rgba(248,81,73,.05); }
.pnhe-card.medium  { border-color:rgba(210,153,34,.45); background:rgba(210,153,34,.04); }
.pnhe-card.soft    { border-color:rgba(56,139,253,.4);  background:rgba(56,139,253,.04); }
.pnhe-card.dump    { border-color:rgba(139,73,248,.35); background:rgba(139,73,248,.04); }
.pnhe-card.flat    { border-color:#1a2a3d; }
.pnhe-bar-wrap { background:#0a1420; border-radius:3px; height:5px; overflow:hidden; margin-top:5px; }
.pnhe-bar-fill { height:100%; border-radius:3px; transition:width .5s; }
.pnhe-empty { text-align:center; padding:32px 16px; color:#1a3a5a; border:1px dashed #1a2a3d; border-radius:8px; font-size:12px; }
/* ── Pump Radar ── */
.pump-radar-wrap { background: linear-gradient(135deg,#0d1117 0%,#110a14 100%); border: 1px solid #3d1a1a; border-radius: 12px; padding: 16px; position: relative; overflow: hidden; }
.pump-radar-wrap::before { content:''; position:absolute; inset:0; background:radial-gradient(ellipse at top left,rgba(248,81,73,.04) 0%,transparent 70%); pointer-events:none; }
.pump-header-row { display:flex; justify-content:space-between; align-items:flex-start; flex-wrap:wrap; gap:12px; margin-bottom:14px; }
.pump-title-block { display:flex; align-items:center; gap:12px; }
.pump-controls { text-align:right; }
.pump-radar-icon { position:relative; }
.pump-radar-icon.spinning svg { animation: radarSpin 3s linear infinite; }
@keyframes radarSpin { from{transform:rotate(0deg)} to{transform:rotate(360deg)} }
.radar-arm { transform-origin:30px 30px; animation:armSpin 3s linear infinite; }
@keyframes armSpin { from{transform:rotate(0deg)} to{transform:rotate(360deg)} }
.pulse-dot { display:inline-block; width:7px; height:7px; background:#f85149; border-radius:50%; margin-left:4px; vertical-align:middle; animation:pulseDot 1s ease-in-out infinite; }
@keyframes pulseDot { 0%,100%{opacity:1;transform:scale(1)} 50%{opacity:.3;transform:scale(.6)} }
.scan-blink { animation:blinkAnim 1.2s step-end infinite; }
@keyframes blinkAnim { 0%,100%{opacity:1} 50%{opacity:0} }
.pump-alert-banner { background:rgba(248,81,73,.12); border:1px solid rgba(248,81,73,.4); border-radius:8px; padding:8px 12px; font-size:12px; color:#f85149; margin-bottom:12px; display:flex; align-items:center; flex-wrap:wrap; gap:8px; }
.pump-alert-tag { background:rgba(248,81,73,.2); border:1px solid #f85149; border-radius:4px; padding:2px 8px; font-size:11px; font-weight:700; }
.pump-coin-grid { display:grid; grid-template-columns:repeat(auto-fill,minmax(220px,1fr)); gap:10px; }
.pump-coin-card { background:#0d1117; border:1px solid #21262d; border-radius:10px; padding:12px; transition:border-color .3s; }
.pump-coin-card:hover { border-color:#30363d; }
.pump-coin-alert { border-color:rgba(248,81,73,.5)!important; background:rgba(248,81,73,.04)!important; animation:alertPulse 2s ease-in-out infinite; }
@keyframes alertPulse { 0%,100%{box-shadow:0 0 0 rgba(248,81,73,0)} 50%{box-shadow:0 0 12px rgba(248,81,73,.25)} }
@media (max-width:768px) { .pump-coin-grid{grid-template-columns:repeat(2,1fr)} .pump-header-row{flex-direction:column} .pump-controls{text-align:left} }
/* ── TradingAgents AI Analysis ── */
.ta-wrap { background: linear-gradient(135deg,#0d1117 0%,#0a1120 100%); border: 1px solid #1a3a5a; border-radius: 12px; padding: 16px; }
.ta-header { display:flex; align-items:center; gap:10px; margin-bottom:14px; }
.ta-dot { width:9px; height:9px; border-radius:50%; background:#58a6ff; box-shadow:0 0 8px #58a6ff; animation:pulseDot 1.4s ease-in-out infinite; }
.ta-form { display:flex; gap:8px; align-items:center; flex-wrap:wrap; margin-bottom:6px; }
.ta-result { background:#0d1117; border:1px solid #21262d; border-radius:8px; padding:14px; margin-top:10px; font-size:13px; line-height:1.7; }
.ta-rating-buy  { color:#3fb950; font-size:20px; font-weight:800; }
.ta-rating-sell { color:#f85149; font-size:20px; font-weight:800; }
.ta-rating-hold { color:#d29922; font-size:20px; font-weight:800; }
.ta-field { margin-bottom:8px; }
.ta-field .lbl { color:#8b949e; font-size:11px; text-transform:uppercase; letter-spacing:1px; }
.ta-field .val { color:#e6edf3; font-size:13px; margin-top:2px; }
.ta-spinner { display:inline-block; width:14px; height:14px; border:2px solid #30363d; border-top:2px solid #58a6ff; border-radius:50%; animation:spin .8s linear infinite; vertical-align:middle; margin-right:5px; }
@keyframes spin { to{transform:rotate(360deg)} }
.ta-progress { background:#161b22; border:1px solid #30363d; border-radius:6px; padding:8px 12px; font-size:12px; color:#8b949e; margin-top:8px; }
.ta-analyst-chip { padding:3px 10px; border-radius:20px; font-size:11px; font-weight:600; border:1px solid #30363d; background:#0d1117; color:#8b949e; cursor:pointer; transition:all .2s; user-select:none; display:inline-block; margin:3px 2px; }
.ta-analyst-chip.active { background:#1f3a5a; border-color:#58a6ff; color:#58a6ff; }
/* Macro economic calendar */
.macro-cal { border:1px solid #30363d; border-radius:10px; padding:12px; margin-bottom:16px; background:linear-gradient(135deg,rgba(88,166,255,.05),rgba(210,153,34,.04)); }
.macro-cal-head { display:flex; align-items:center; gap:8px; flex-wrap:wrap; margin-bottom:10px; }
.macro-cal-title { color:#e6edf3; font-size:13px; font-weight:700; }
.macro-cal-status { color:#6e7681; font-size:10px; }
.macro-cal-grid { display:grid; grid-template-columns:repeat(auto-fit,minmax(310px,1fr)); gap:8px; }
.macro-event { background:#0d1117; border:1px solid #21262d; border-left:3px solid #d29922; border-radius:8px; padding:10px; min-width:0; }
.macro-event.high { border-left-color:#f85149; box-shadow:inset 0 0 0 1px rgba(248,81,73,.12); }
.macro-event.released { opacity:.82; border-left-color:#6e7681; }
.macro-event.just-released { opacity:1; border-left-color:#58a6ff; box-shadow:inset 0 0 0 1px rgba(88,166,255,.2); }
.macro-result { margin-top:8px; padding:8px 9px; border-radius:7px; background:rgba(88,166,255,.08); border:1px solid rgba(88,166,255,.25); font-size:10px; color:#c9d1d9; }
.macro-result.up { border-color:rgba(63,185,80,.4); background:rgba(63,185,80,.08); }
.macro-result.down { border-color:rgba(248,81,73,.4); background:rgba(248,81,73,.08); }
.macro-result.waiting { border-color:rgba(210,153,34,.4); background:rgba(210,153,34,.07); color:#d29922; }
.macro-event-top { display:flex; gap:7px; align-items:flex-start; }
.macro-event-title { color:#e6edf3; font-size:12px; font-weight:700; line-height:1.35; flex:1; }
.macro-badge { display:inline-block; padding:2px 6px; border-radius:4px; font-size:9px; font-weight:800; letter-spacing:.4px; }
.macro-badge.high { color:#f85149; background:rgba(248,81,73,.15); }
.macro-badge.medium { color:#d29922; background:rgba(210,153,34,.15); }
.macro-meta { color:#8b949e; font-size:10px; line-height:1.55; margin-top:5px; }
.macro-values { display:grid; grid-template-columns:repeat(3,1fr); gap:5px; margin-top:8px; }
.macro-value { background:#161b22; border-radius:5px; padding:5px; text-align:center; min-width:0; }
.macro-value span { display:block; color:#6e7681; font-size:8px; text-transform:uppercase; }
.macro-value b { display:block; color:#c9d1d9; font-size:10px; overflow-wrap:anywhere; margin-top:2px; }
.macro-scenarios { margin-top:8px; display:flex; flex-direction:column; gap:4px; }
.macro-scenario { border-radius:5px; padding:6px 7px; background:#161b22; font-size:9.5px; color:#8b949e; line-height:1.4; }
.macro-scenario .bull { color:#3fb950; font-weight:800; }
.macro-scenario .bear { color:#f85149; font-weight:800; }
.macro-scenario .mixed { color:#d29922; font-weight:800; }
.macro-source { color:#58a6ff; text-decoration:none; }
.macro-source:hover { text-decoration:underline; }
.macro-more { width:100%; margin-top:8px; padding:5px; border:1px solid #30363d; border-radius:6px; background:#0d1117; color:#8b949e; cursor:pointer; font-family:inherit; font-size:10px; }
.macro-up { color:#3fb950; font-weight:800; }
.macro-down { color:#f85149; font-weight:800; }
.macro-flat { color:#8b949e; font-weight:700; }
.macro-mixed { color:#d29922; font-weight:700; }
.macro-event.lean-up { border-left-color:#3fb950; }
.macro-event.lean-down { border-left-color:#f85149; }
.macro-event.lean-flat { border-left-color:#8b949e; }
.macro-event.lean-balanced { border-left-color:#d29922; }
.macro-bias { margin-top:8px; background:#161b22; border:1px solid #21262d; border-radius:7px; padding:8px 9px; }
.macro-bias-head { display:flex; justify-content:space-between; align-items:center; gap:8px; color:#c9d1d9; font-size:10.5px; font-weight:700; flex-wrap:wrap; }
.macro-lean { padding:2px 9px; border-radius:10px; font-size:10px; font-weight:800; white-space:nowrap; }
.macro-lean.up { color:#3fb950; background:rgba(63,185,80,.16); }
.macro-lean.down { color:#f85149; background:rgba(248,81,73,.16); }
.macro-lean.flat { color:#c9d1d9; background:rgba(139,148,158,.18); }
.macro-lean.balanced { color:#d29922; background:rgba(210,153,34,.16); }
.macro-lean.none { color:#6e7681; background:#21262d; }
.macro-bar { display:flex; height:10px; border-radius:5px; overflow:hidden; margin:7px 0 4px; background:#21262d; }
.macro-bar .dn { background:#f85149; }
.macro-bar .fl { background:#6e7681; }
.macro-bar .upb { background:#3fb950; }
.macro-bar-legend { display:flex; justify-content:space-between; font-size:10px; gap:6px; }
.macro-rule { margin-top:7px; font-size:10px; color:#8b949e; }
.macro-next { margin-bottom:10px; padding:9px 11px; border-radius:8px; background:#0d1117; border:1px solid #30363d; border-left:4px solid #6e7681; font-size:11px; color:#c9d1d9; }
.macro-next.lean-up { border-left-color:#3fb950; background:rgba(63,185,80,.06); }
.macro-next.lean-down { border-left-color:#f85149; background:rgba(248,81,73,.06); }
.macro-next.lean-balanced { border-left-color:#d29922; }
details.macro-details { margin-top:6px; }
details.macro-details summary { cursor:pointer; color:#58a6ff; font-size:10px; list-style:none; }
details.macro-details summary::-webkit-details-marker { display:none; }
details.macro-details summary::before { content:'▸ '; }
details.macro-details[open] summary::before { content:'▾ '; }
.rss-news-head { display:flex;align-items:center;gap:8px;margin:4px 0 10px;color:#8b949e;font-size:11px;font-weight:700; }
@media (max-width:768px) { .macro-cal-grid{grid-template-columns:1fr}.macro-cal{padding:9px}.macro-event{padding:9px} }
.alq-grid { display:grid; grid-template-columns:repeat(auto-fit,minmax(320px,1fr)); gap:8px; }
.alq-card { background:#0d1117; border:1px solid #30363d; border-left:3px solid #58a6ff; border-radius:8px; padding:9px; }
.alq-card.off { opacity:.68; border-left-color:#6e7681; }
.alq-card.error { border-left-color:#f85149; }
.alq-card.pending { border-left-color:#d29922; }
.alq-card.protected { border-left-color:#3fb950; }
.alq-head { display:flex;align-items:center;gap:6px;margin-bottom:6px; }
.alq-title { flex:1;color:#e6edf3;font-size:12px;font-weight:800; }
.alq-side { padding:2px 7px;border-radius:10px;font-size:9px;font-weight:800; }
.alq-side.long { color:#3fb950;background:rgba(63,185,80,.15); }
.alq-side.short { color:#f85149;background:rgba(248,81,73,.15); }
.alq-zones { display:grid;grid-template-columns:1fr 1fr;gap:6px;margin:6px 0; }
.alq-zone { background:#161b22;border-radius:5px;padding:6px;font-size:9px;color:#8b949e; }
.alq-zone b { display:block;color:#c9d1d9;font-size:11px;margin:2px 0; }
.alq-zone.above b { color:#f85149; }.alq-zone.below b { color:#3fb950; }
.alq-target { font-size:10px;color:#c9d1d9;padding:6px;background:rgba(88,166,255,.06);border-radius:5px; }
.alq-actions { display:flex;flex-wrap:wrap;gap:5px;margin-top:7px;align-items:center; }
.alq-actions select { padding:3px 5px;font-size:10px; }
.alq-status { color:#8b949e;font-size:9px;margin-top:5px;overflow-wrap:anywhere; }

.news-filters { display:flex; flex-wrap:wrap; gap:6px; margin-bottom:10px; }
.news-chip { padding:3px 11px; border-radius:20px; font-size:11px; font-weight:600; cursor:pointer;
             border:1px solid #30363d; background:#0d1117; color:#8b949e; transition:all .2s;
             user-select:none; }
.news-chip:hover { border-color:#58a6ff; color:#58a6ff; }
.news-chip.active { background:#1f3a5a; border-color:#58a6ff; color:#58a6ff; }
.news-chip.impact-chip { border-color:rgba(248,81,73,.5); color:#f85149; }
.news-chip.impact-chip.active { background:rgba(248,81,73,.15); border-color:#f85149; color:#f85149; }
.news-list { display:flex; flex-direction:column; gap:1px; }
.news-item { display:flex; gap:10px; align-items:flex-start; padding:8px 10px; border-radius:6px;
             border-left:2px solid #21262d; background:#0d1117; transition:background .15s; }
.news-item:hover { background:#161b22; }
.news-item.macro  { border-left-color:#d29922; background:rgba(210,153,34,.05); }
.news-item.danger { border-left-color:#f85149; background:rgba(248,81,73,.05); }
/* HIGH IMPACT — nổi bật, có pulse border */
.news-item.high-impact {
    border-left: 3px solid #f85149;
    background: rgba(248,81,73,.08);
    box-shadow: inset 0 0 0 1px rgba(248,81,73,.2);
    animation: newsHighPulse 2.5s ease-in-out infinite;
}
.news-item.high-impact .news-title { color:#e6edf3; font-weight:600; }
@keyframes newsHighPulse {
    0%,100% { box-shadow: inset 0 0 0 1px rgba(248,81,73,.2); }
    50%      { box-shadow: inset 0 0 0 1px rgba(248,81,73,.55), 0 0 8px rgba(248,81,73,.15); }
}
/* HIGH IMPACT badge */
.news-impact-badge {
    display:inline-flex; align-items:center; gap:3px;
    font-size:9px; font-weight:800; padding:2px 7px;
    border-radius:4px; letter-spacing:.6px; text-transform:uppercase;
    flex-shrink:0;
}
.news-impact-badge.HIGH   { background:rgba(248,81,73,.2); color:#f85149;
                             border:1px solid rgba(248,81,73,.4); }
.news-impact-badge.MEDIUM { background:rgba(210,153,34,.15); color:#d29922;
                             border:1px solid rgba(210,153,34,.3); }
/* Pulse dot cho HIGH impact */
.impact-dot {
    width:6px; height:6px; border-radius:50%; background:#f85149;
    animation: impactDotPulse 1.2s ease-in-out infinite;
    flex-shrink:0;
}
@keyframes impactDotPulse {
    0%,100% { opacity:1; transform:scale(1); }
    50%      { opacity:.4; transform:scale(1.4); }
}
.news-time { font-size:11px; color:#484f58; min-width:44px; text-align:right; flex-shrink:0;
             padding-top:2px; font-variant-numeric:tabular-nums; }
.news-body { flex:1; min-width:0; }
.news-title { font-size:12.5px; color:#c9d1d9; text-decoration:none; line-height:1.45;
              display:block; }
.news-title:hover { color:#58a6ff; text-decoration:underline; }
.news-meta { display:flex; flex-wrap:wrap; gap:5px; align-items:center; margin-top:4px; }
.news-src { font-size:10px; color:#6e7681; }
.news-tag { font-size:9.5px; font-weight:700; padding:1px 6px; border-radius:4px;
            letter-spacing:.4px; }
.news-tag.MACRO   { background:rgba(210,153,34,.18); color:#d29922; }
.news-tag.REG     { background:rgba(88,166,255,.15); color:#58a6ff; }
.news-tag.ETF     { background:rgba(163,113,247,.15); color:#a371f7; }
.news-tag.DUMP    { background:rgba(248,81,73,.15); color:#f85149; }
.news-tag.PUMP    { background:rgba(63,185,80,.15); color:#3fb950; }
.news-tag.HACK    { background:rgba(219,109,40,.18); color:#db6d28; }
.news-tag.COIN    { background:#21262d; color:#8b949e; }
</style>
</head>
<body>
<div class="container" id="app">
    <div class="header">
        <h1>&#x1F916; Trading Bot</h1>
        <div class="status">
            <span id="bot-status"></span>
            <span id="clock">--:--:--</span>
            <a href="/logout" title="Đăng xuất"
               style="color:#484f58;text-decoration:none;border:1px solid #30363d;border-radius:5px;
                      padding:2px 8px;font-size:11px;margin-left:8px;transition:color .2s"
               onmouseover="this.style.color='#f85149';this.style.borderColor='#f85149'"
               onmouseout="this.style.color='#484f58';this.style.borderColor='#30363d'">
              🔓 Logout
            </a>
        </div>
    </div>
    <div id="content">Loading...</div>
    <div id="tv-chart-section" class="section" style="padding:12px;margin:0 12px 12px"></div>
</div>
<div id="toast-container"></div>

<script>
// ── Session hết hạn → tự về trang login ─────────────────────
// Bọc fetch một chỗ để mọi lời gọi API đều được xử lý, khỏi phải
// sửa từng hàm fetch rải khắp file.
(function(){
    const _origFetch = window.fetch;
    let _redirecting = false;
    window.fetch = async function(...args) {
        const res = await _origFetch.apply(this, args);
        if (res.status === 401 && !_redirecting) {
            _redirecting = true;
            window.location.href = '/login';
        }
        return res;
    };
})();

function fmt(n,d=2){return n===null||n===undefined||!Number.isFinite(Number(n))?'—':Number(n).toFixed(d)}
function fmtUsd(n){return n===null||n===undefined||!Number.isFinite(Number(n))?'—':'$'+Number(n).toLocaleString('en-US',{minimumFractionDigits:2,maximumFractionDigits:2})}
function pnlColor(n){return n===null||n===undefined?'muted':(Number(n)>=0?'green':'red')}
function sideHtml(s){return s==='LONG'?'<span class="badge badge-long">LONG</span>':'<span class="badge badge-short">SHORT</span>'}
function ppTierBadgeHtml(ppInfo) {
    if (!ppInfo) return '';
    const tier = Number(ppInfo.tier || 1);
    if (tier >= 5) return '<span style="color:#f0883e;font-size:10px">🔥T5</span>';
    if (tier === 4) return '<span style="color:#58a6ff;font-size:10px">⚡T4</span>';
    if (tier === 3) return '<span style="color:#3fb950;font-size:10px">🎯T3</span>';
    if (tier === 2) return '<span style="color:#d29922;font-size:10px">🛡T2</span>';
    return '<span style="color:#484f58;font-size:10px">T1</span>';
}

function toast(msg, ok=true) {
    const el = document.createElement('div');
    el.className = 'toast ' + (ok ? 'toast-ok' : 'toast-err');
    el.textContent = msg;
    document.getElementById('toast-container').appendChild(el);
    setTimeout(() => el.remove(), 3000);
}

async function apiPost(url, body={}) {
    try {
        const r = await fetch(url, {
            method:'POST',
            headers:{'Content-Type':'application/json'},
            body: JSON.stringify(body),
            signal: AbortSignal.timeout(15000)  // 15s timeout
        });
        const d = await r.json();
        if (d.ok) toast(d.msg || 'OK'); else toast(d.msg || 'Error', false);
        return d;
    } catch(e) {
        const msg = e.name === 'TimeoutError' ? 'Request timeout — thử lại' : 'Request failed';
        toast(msg, false);
        return {ok:false};
    }
}

async function toggleBot() { await apiPost('/api/toggle'); refresh(); }
async function quickShort() {
    const sym = document.getElementById('qs-symbol').value.trim().toUpperCase();
    if (!sym) { toast('Nhập coin!', false); return; }
    const r = await apiPost('/api/quick_trade', {symbol: sym, side: 'SHORT'});
    if (r && r.ok) { toast(r.msg); refresh(); } else { toast(r?.msg || 'Lỗi', false); }
}
async function quickLong() {
    const sym = document.getElementById('qs-symbol').value.trim().toUpperCase();
    if (!sym) { toast('Nhập coin!', false); return; }
    const r = await apiPost('/api/quick_trade', {symbol: sym, side: 'LONG'});
    if (r && r.ok) { toast(r.msg); refresh(); } else { toast(r?.msg || 'Lỗi', false); }
}
async function toggleOrphan(enabled) {
    await apiPost('/api/set_auto_cancel', {enabled: enabled});
    refresh();
}
async function toggleReversalMonitor(mode) {
    // mode: 'off' | 'alert' | 'auto'
    let payload = {};
    if (mode === 'off')   payload = {enabled: false, alert_only: false};
    if (mode === 'alert') payload = {enabled: true,  alert_only: true};
    if (mode === 'auto')  payload = {enabled: true,  alert_only: false};
    const r = await apiPost('/api/reversal_monitor', payload);
    if (r && r.msg) toast(r.msg, r.ok);
    refresh();
}
async function toggleScanProtector(enabled) {
    const r = await apiPost('/api/scan_protector', {enabled});
    if (r && r.msg) toast(r.msg, r.ok !== false);
    refresh();
}
async function setPumpReversalConfig() {
    const floor = parseFloat(document.getElementById('pump-rev-floor')?.value || 0.3);
    const r = await apiPost('/api/pump_reversal_config', {floor});
    if (r && r.msg) toast(r.msg, r.ok !== false);
    refresh();
}
async function setArmedTTL() {
    const el = document.getElementById('armed-ttl-mins');
    const mins = el ? parseInt(el.value) : 60;
    if (isNaN(mins) || mins < 10 || mins > 480) { toast('TTL phải 10-480 phút', false); return; }
    const r = await apiPost('/api/armed_ttl', {ttl_secs: mins * 60});
    if (r && r.msg) toast(r.msg, r.ok !== false);
    refresh();
}
async function toggleProfitLock(enabled) {
    const r = await apiPost('/api/profit_lock', {enabled});
    if (r && r.msg) toast(r.msg, r.ok !== false);
    refresh();
}
async function toggleTrailingLock(enabled) {
    const r = await apiPost('/api/trailing_lock', {enabled});
    if (r && r.msg) toast(r.msg, r.ok !== false);
    refresh();
}
async function toggleMfeScan(enabled) {
    const r = await apiPost('/api/mfe_scan', {enabled});
    if (r && r.msg) toast(r.msg, r.ok !== false);
    refresh();
}
let _chartInitialized = false;
function initTVChart(watchlist) {
    const el = document.getElementById('tv-chart-section');
    if (!el || el.dataset.loaded) return;
    el.dataset.loaded = '1';
    const chartSym = watchlist.length > 0 ? watchlist[0].replace('USDT','') + 'USDTPERP' : 'BTCUSDTPERP';
    const watchlistOpts = watchlist.map(s => `<option value="${s.replace('USDT','')+'USDTPERP'}" data-sym="${s}">${s.replace('USDT','')}</option>`).join('');
    el.innerHTML = `
      <div style="display:flex;align-items:center;gap:8px;margin-bottom:10px;flex-wrap:wrap">
        <span style="font-size:13px;color:#58a6ff;font-weight:600">📈 Chart</span>
        <select id="tv-symbol-select" onchange="updateTVChart()"
                style="background:#0d1117;border:1px solid #1a3a5a;color:#c9d1d9;font-size:12px;padding:3px 8px;border-radius:4px">
          ${watchlistOpts}
        </select>
        <select id="tv-interval-select" onchange="updateTVChart()"
                style="background:#0d1117;border:1px solid #1a3a5a;color:#c9d1d9;font-size:12px;padding:3px 8px;border-radius:4px">
          <option value="1">1m</option><option value="5">5m</option>
          <option value="15" selected>15m</option><option value="60">1h</option><option value="240">4h</option>
        </select>
        <span style="margin-left:auto;font-size:13px;color:#f85149;font-weight:600">⚡ Quick Trade</span>
        <select id="qs-symbol-select" onchange="document.getElementById('qs-symbol').value=this.value; document.getElementById('tv-symbol-select').value=this.value.replace('USDT','')+'USDTPERP'; updateTVChart();"
                style="background:#0d1117;border:1px solid #5a1a1a;color:#f85149;font-size:12px;padding:3px 8px;border-radius:4px">
          ${watchlist.map(s => `<option value="${s}">${s.replace('USDT','')}</option>`).join('')}
        </select>
        <input id="qs-symbol" placeholder="SYMBOL" value="${watchlist[0]||''}"
               style="background:#161b22;border:1px solid #30363d;border-radius:6px;padding:4px 8px;color:#e6edf3;font-size:12px;width:100px">
        <button onclick="quickShort()" style="background:#7a1a1a;color:#ff6b6b;border:1px solid #aa2a2a;border-radius:6px;padding:5px 12px;font-weight:700;font-size:12px;cursor:pointer">🔴 SHORT</button>
        <button onclick="quickLong()" style="background:#0d2a0d;color:#3fb950;border:1px solid #1a5a1a;border-radius:6px;padding:5px 12px;font-weight:700;font-size:12px;cursor:pointer">🟢 LONG</button>
      </div>
      <div style="background:#0d1117;border:1px solid #30363d;border-radius:8px;overflow:hidden;margin-bottom:20px">
        <iframe id="tv-chart-frame"
          src="https://s.tradingview.com/widgetembed/?frameElementId=tv-chart-frame&symbol=BINANCE:BTCUSDTPERP&interval=15&hidesidetoolbar=0&symboledit=1&theme=dark&style=1&timezone=Asia/Ho_Chi_Minh&withdateranges=1&locale=en"
          style="width:100%;height:500px;border:none" frameborder="0" allowtransparency="true" scrolling="no"></iframe>
      </div>`;
}
async function toggleEntryOffset(enabled) {
    const r = await apiPost('/api/entry_offset', {enabled});
    if (r && r.msg) toast(r.msg, r.ok !== false);
    refresh();
}
async function setEntryOffset() {
    const pct = parseFloat(document.getElementById('entry-offset-pct')?.value || 0.3);
    if (isNaN(pct) || pct < 0.1 || pct > 5.0) { toast('Offset phải 0.1-5.0%', false); return; }
    const r = await apiPost('/api/entry_offset', {pct: pct / 100});
    if (r && r.msg) toast(r.msg, r.ok !== false);
    refresh();
}
async function toggleProfitLock(enabled) {
    const r = await apiPost('/api/profit_lock', {enabled});
    if (r && r.msg) toast(r.msg, r.ok !== false);
    refresh();
}
async function togglePumpProfitLock(enabled) {
    const r = await apiPost('/api/profit_lock', {apply_pump: enabled});
    if (r && r.msg) toast(r.msg, r.ok !== false);
    refresh();
}
async function setProfitLock() {
    const minEl = document.getElementById('profit-lock-min');
    const highEl = document.getElementById('profit-lock-high');
    const speedEl = document.getElementById('profit-lock-speed');
    const minPct = minEl ? parseFloat(minEl.value) : 2.0;
    const highPct = highEl ? parseFloat(highEl.value) : 15.0;
    const speedPct = speedEl ? parseFloat(speedEl.value) : 1.5;
    if (isNaN(minPct) || minPct < 0.5 || minPct > 50) { toast('Min phải 0.5-50%', false); return; }
    if (isNaN(highPct) || highPct < 5 || highPct > 100) { toast('High phải 5-100%', false); return; }
    if (isNaN(speedPct) || speedPct < 0.1 || speedPct > 10) { toast('Speed phải 0.1-10%/s', false); return; }
    const r = await apiPost('/api/profit_lock', {min_pct: minPct, high_pct: highPct, speed_pct: speedPct});
    if (r && r.msg) toast(r.msg, r.ok !== false);
    refresh();
}
function updateTVChart() {
    const symRaw = document.getElementById('tv-symbol-select')?.value || 'BTCUSDTPERP';
    const interval = document.getElementById('tv-interval-select')?.value || '15';
    const tvFrame = document.getElementById('tv-chart-frame');
    if (tvFrame) {
        const tvInterval = interval.replace('m', '').replace('h', '');
        tvFrame.src = `https://s.tradingview.com/widgetembed/?frameElementId=tv-chart-frame&symbol=BINANCE:${symRaw}&interval=${tvInterval}&hidesidetoolbar=0&symboledit=1&theme=dark&style=1&timezone=Asia/Ho_Chi_Minh&withdateranges=1&locale=en`;
    }
}

// ══════════════════════════════════════════════════════════════════
async function toggleBreakevenExit(enabled) {
    const r = await apiPost('/api/breakeven_exit', {enabled});
    if (r && r.msg) toast(r.msg, r.ok !== false);
    refresh();
}
async function setBreakevenHold() {
    const pumpEl = document.getElementById('breakeven-pump-hold');
    const scanEl = document.getElementById('breakeven-scan-hold');
    const pump = pumpEl ? parseInt(pumpEl.value) : 180;
    const scan = scanEl ? parseInt(scanEl.value) : 300;
    if (isNaN(pump) || pump < 0 || pump > 3600 || isNaN(scan) || scan < 0 || scan > 3600) { toast('Delay phải 0-3600 giây', false); return; }
    const r1 = await apiPost('/api/breakeven_exit/hold', {pump_seconds: pump, scan_seconds: scan});
    if (r1 && r1.msg) toast(r1.msg, r1.ok !== false);
    refresh();
}
async function setBreakevenAdvanced() {
    const pumpPeak  = parseFloat(document.getElementById('be-pump-peak')?.value || 3.0);
    const pumpFloor = parseFloat(document.getElementById('be-pump-floor')?.value || 1.0);
    const scanPeak  = parseFloat(document.getElementById('be-scan-peak')?.value || 2.0);
    const scanFloor = parseFloat(document.getElementById('be-scan-floor')?.value || 0.7);
    const revN      = parseInt(document.getElementById('be-rev-confirm')?.value || 2);
    const r = await apiPost('/api/breakeven_exit/advanced', {
        pump_peak: pumpPeak, pump_floor: pumpFloor,
        scan_peak: scanPeak, scan_floor: scanFloor,
        reversal_confirm: revN
    });
    if (r && r.msg) toast(r.msg, r.ok !== false);
    refresh();
}
async function toggleMaxLoss(enabled) {
    const r = await apiPost('/api/max_loss', {enabled});
    if (r && r.msg) toast(r.msg, r.ok !== false);
    refresh();
}
async function setMaxLoss() {
    const val = parseFloat(document.getElementById('max-loss-input').value);
    if (!val || val < 1) { toast('Min $1', false); return; }
    const r = await apiPost('/api/max_loss', {enabled: true, value: val});
    if (r && r.msg) toast(r.msg, r.ok !== false);
    refresh();
}
async function cancelAllPending() {
    if (!confirm('Huỷ TẤT CẢ lệnh entry đang chờ (trừ coin được bảo vệ và Auto Liq)?')) return;
    await apiPost('/api/cancel_all_pending');
    refresh();
}

let _autoLiqZoneData = null;

function _alqFmtPrice(value) {
    const n = Number(value || 0);
    if (!n) return '—';
    if (n >= 1000) return '$' + n.toLocaleString('en-US', {maximumFractionDigits:2});
    if (n >= 1) return '$' + n.toFixed(4);
    return '$' + n.toPrecision(6);
}
function _alqFmtUsd(value) {
    const n = Number(value || 0);
    if (!n) return '—';
    return n >= 1e6 ? '$' + (n/1e6).toFixed(1) + 'M' : '$' + (n/1e3).toFixed(0) + 'K';
}
function _alqStatus(status) {
    const labels = {
        DUE:'Chờ tính vùng', CALCULATING:'Đang tính vùng', SUBMITTING:'Đang đặt lệnh',
        PENDING:'Lệnh đang chờ khớp', BLOCKED:'Bị chặn bởi position/pending/capacity',
        PROTECTING:'Đã khớp · đang đặt SL/TP', PROTECTED:'Đã khớp · có SL/TP',
        RECOVERED_FLAT:'SL lỗi · đã đóng khẩn cấp an toàn',
        DISABLED:'Đã tắt', DISABLING:'Đang tắt', DELETING:'Đang xóa',
        ERROR:'Lỗi', UNKNOWN:'Chưa xác định kết quả order', ADOPTED:'Đã khôi phục order sau restart'
    };
    return labels[status] || status || '—';
}
function renderAutoLiqZone(data) {
    _autoLiqZoneData = data || {items:[]};
    const root = document.getElementById('alq-list');
    const summary = document.getElementById('alq-summary');
    if (!root) return;
    const items = Array.isArray(_autoLiqZoneData.items) ? _autoLiqZoneData.items : [];
    if (summary) summary.textContent = `${_autoLiqZoneData.enabled ? 'Bot RUNNING' : 'Bot PAUSED — chỉ giám sát order đã đặt'} · ${_autoLiqZoneData.source || 'Binance OI'} · ${items.length} coin`;
    if (!items.length) {
        root.innerHTML = '<div style="font-size:11px;color:#6e7681">Chưa thêm coin.</div>';
        return;
    }
    root.innerHTML = '<div class="alq-grid">' + items.map(item => {
        const a = item.strongest_above, b = item.strongest_below, order = item.order || {};
        const cls = !item.enabled ? 'off' : (item.status === 'PROTECTED' ? 'protected' : (item.status === 'PENDING' ? 'pending' : (item.error ? 'error' : '')));
        const interval = Number(item.refresh_interval || 900);
        const next = item.enabled && item.next_update ? Math.max(0, Math.ceil(item.next_update - Date.now()/1000)) : 0;
        const orderText = order.order_id || order.client_order_id
            ? `Order ${_macroEsc(order.order_id || order.client_order_id)} @ ${_alqFmtPrice(order.price)} · ${_macroEsc(order.status || '')}` : 'Chưa có order';
        const zone = (z, side) => `<div class="alq-zone ${side}"><span>${side==='above'?'🔴 Cao nhất phía trên':'🟢 Thấp nhất phía dưới'}</span><b>${z ? _alqFmtPrice(z.price) : '—'}</b><span>${z ? _alqFmtUsd(z.usd) + ' · cách ' + Number(z.distance).toFixed(2) + '%' : 'Chưa có data'}</span></div>`;
        return `<div class="alq-card ${cls}">
          <div class="alq-head"><span class="alq-title">${_macroEsc(item.symbol)}</span><span class="alq-side ${item.side==='LONG'?'long':'short'}">${_macroEsc(item.side)}</span></div>
          <div class="alq-zones">${zone(a,'above')}${zone(b,'below')}</div>
          <div class="alq-target">Target ${item.side==='LONG'?'giá thấp nhất phía dưới':'giá cao nhất phía trên'} (khung 12h${item.frame_low && item.frame_high ? ' ' + _alqFmtPrice(item.frame_low) + '–' + _alqFmtPrice(item.frame_high) : ''}): <b>${_alqFmtPrice(item.target_price)}</b> · ${_alqFmtUsd(item.target_usd)}</div>
          <div class="alq-status">${_macroEsc(_alqStatus(item.status))} · ${orderText}${next ? ` · cập nhật sau ${Math.ceil(next/60)}p` : ''}${item.error ? '<br>⚠ ' + _macroEsc(item.error) : ''}</div>
          <div class="alq-actions">
            <select onchange="updateAutoLiqZone('${_macroEsc(item.id)}',this.value,null)" ${order.protection_started?'disabled':''}><option value="LONG" ${item.side==='LONG'?'selected':''}>LONG</option><option value="SHORT" ${item.side==='SHORT'?'selected':''}>SHORT</option></select>
            <select onchange="updateAutoLiqZone('${_macroEsc(item.id)}',null,this.value)"><option value="300" ${interval===300?'selected':''}>5 phút</option><option value="900" ${interval===900?'selected':''}>15 phút</option><option value="3600" ${interval===3600?'selected':''}>1 giờ</option></select>
            <button class="btn ${item.enabled?'btn-gray':'btn-green'} btn-sm" onclick="toggleAutoLiqZone('${_macroEsc(item.id)}',${!item.enabled})">${item.enabled?'Tắt':'Bật'}</button>
            <button class="btn btn-blue btn-sm" onclick="refreshAutoLiqZone('${_macroEsc(item.id)}')">↻</button>
            <button class="btn btn-red btn-sm" onclick="deleteAutoLiqZone('${_macroEsc(item.id)}','${_macroEsc(item.symbol)}')">Xóa</button>
          </div>
        </div>`;
    }).join('') + '</div>';
}
async function _alqPost(url, body) {
    const r = await apiPost(url, body);
    if (!r.ok && r.error) toast(r.error, false);
    await refresh();
    return r;
}
async function addAutoLiqZone() {
    const symbol = document.getElementById('alq-symbol')?.value.trim().toUpperCase();
    if (!symbol) { toast('Nhập coin', false); return; }
    const side = document.getElementById('alq-side')?.value || 'LONG';
    const refresh_interval = Number(document.getElementById('alq-interval')?.value || 900);
    const r = await _alqPost('/api/auto-liq-zone/add', {symbol, side, refresh_interval});
    if (r.ok) document.getElementById('alq-symbol').value = '';
}
async function updateAutoLiqZone(id, side, refreshInterval) {
    const body = {id};
    if (side) body.side = side;
    if (refreshInterval) body.refresh_interval = Number(refreshInterval);
    await _alqPost('/api/auto-liq-zone/update', body);
}
async function toggleAutoLiqZone(id, enabled) {
    await _alqPost('/api/auto-liq-zone/toggle', {id, enabled});
}
async function deleteAutoLiqZone(id, symbol) {
    if (!confirm(`Xóa ${symbol}? Lệnh pending do tính năng này tạo sẽ bị hủy; vị thế đã khớp và SL/TP được giữ nguyên.`)) return;
    await _alqPost('/api/auto-liq-zone/delete', {id});
}
async function refreshAutoLiqZone(id=null) {
    await _alqPost('/api/auto-liq-zone/refresh', id ? {id} : {});
}

let _intradayPaperData = {enabled:false,open:{},closed:[],status:{}};
function _intradayStateText(value) {
    const labels = {
      WAIT_SESSION:'Chờ 20:00 VN để tạo biên', BUILDING_RANGE:'Đang tạo biên 20:00–21:00 VN',
      WATCHING:'Đang canh phá biên 21:00–00:00 VN', WINDOW_CLOSED:'Hết giờ vào lệnh hôm nay',
      DONE_TODAY:'Đã dùng tín hiệu hôm nay', PAPER_OPEN:'Đang có lệnh PAPER', REAL_OPEN:'Đang có lệnh REAL',
      REAL_BLOCKED:'Có tín hiệu nhưng REAL bị chặn', SKIP_RISK:'Bỏ qua: khoảng SL quá rộng',
      CLOSED_TP:'Đã chốt TP', CLOSED_SL:'Đã chạm SL', CLOSED_TIME:'Đã hết 2 giờ',
      WAIT_BREAKOUT:'Đang canh phá biên', WAIT_RETEST:'Đã phá biên, chờ retest', STALE_RETEST:'Retest đã qua, bỏ',
      RETEST_CONFIRMED:'Có tín hiệu retest'
    };
    return labels[value] || value || 'Đang chờ dữ liệu';
}
function renderIntradayPaper(data, livePositions=[], botRunning=false) {
    _intradayPaperData = data || _intradayPaperData;
    const root = document.getElementById('intraday-paper-list');
    const summary = document.getElementById('intraday-paper-summary');
    const btn = document.getElementById('intraday-paper-toggle');
    const realBtn = document.getElementById('intraday-real-toggle');
    const modeLabel = document.getElementById('intraday-mode-label');
    const marginInput = document.getElementById('intraday-paper-margin');
    const leverageInput = document.getElementById('intraday-paper-leverage');
    const riskNote = document.getElementById('intraday-paper-risk');
    const candidateRoot = document.getElementById('intraday-candidates');
    const selectorStatus = document.getElementById('intraday-selector-status');
    const liveStatus = document.getElementById('intraday-live-status');
    if (!root) return;
    const margin = Number(_intradayPaperData.margin_usdt || 15);
    const leverage = Number(_intradayPaperData.leverage || 1);
    const notional = margin * leverage;
    if (marginInput && document.activeElement !== marginInput) marginInput.value = margin;
    if (leverageInput && document.activeElement !== leverageInput) leverageInput.value = leverage;
    if (riskNote) {
        const liqMove = Math.max(0.5, 100/leverage - 2);
        const col = leverage <= 3 ? '#3fb950' : leverage <= 5 ? '#d29922' : '#f85149';
        riskNote.innerHTML = `📐 Notional mỗi lệnh: <b>$${notional.toFixed(0)}</b> ($${margin} × ${leverage}x). `
          + `Retest OOS: +4.36%, PF 1.170, DD 4.32%, win 45.83%, 144 lệnh; không bảo đảm tương lai. `
          + `<span style="color:${col}">giá thanh lý lý thuyết khoảng ${liqMove.toFixed(1)}% ngược hướng</span>. `
          + `${margin===10 && leverage===5 ? '✅ Đúng cấu hình đã test.' : '⚠ Cấu hình này chưa được backtest.'} `
          + `Mốc tham chiếu: $10 margin, 5x; số vị thế theo MAX_OPEN_POSITIONS.`;
    }
    const symbols = Array.isArray(_intradayPaperData.symbols) ? _intradayPaperData.symbols : ['BTCUSDT','ETHUSDT','SOLUSDT'];
    const open = Object.values(_intradayPaperData.open || {});
    const closed = Array.isArray(_intradayPaperData.closed) ? _intradayPaperData.closed : [];
    const status = _intradayPaperData.status || {};
    const enabled = !!_intradayPaperData.enabled;
    const realEnabled = !!_intradayPaperData.real_enabled;
    const liveIntraday = (Array.isArray(livePositions)?livePositions:[]).filter(p => symbols.includes(p.symbol));
    if (liveStatus) {
        let text='', color='#d29922', bg='rgba(210,153,34,.10)';
        if (!realEnabled) {
            text='⚫ REAL đang Tắt — không có lệnh thật mới.';
        } else if (!botRunning) {
            text='⛔ REAL đang Bật nhưng Bot chính PAUSED — bấm Start Bot, hiện không thể vào lệnh.'; color='#f85149'; bg='rgba(248,81,73,.12)';
        } else if (liveIntraday.length) {
            const pnl=liveIntraday.reduce((a,p)=>a+Number(p.pnl||0),0);
            text=`🔴 ĐANG CÓ ${liveIntraday.length} VỊ THẾ REAL · PnL thật $${pnl.toFixed(2)} · xem card bên dưới/Binance.`; color=pnl>=0?'#3fb950':'#f85149'; bg=pnl>=0?'rgba(63,185,80,.10)':'rgba(248,81,73,.12)';
        } else {
            const states=Object.values(status).map(x=>x.state);
            const watching=['WATCHING','WAIT_BREAKOUT','WAIT_RETEST','STALE_RETEST','RETEST_CONFIRMED'];
            if (states.some(x=>watching.includes(x))) text='🟢 REAL đã sẵn sàng · đang canh phá biên 21:00–00:00 VN · chưa có tín hiệu nên chưa có lệnh.';
            else if (states.includes('BUILDING_RANGE')) text='🟡 REAL đã sẵn sàng · đang tạo biên 20:00–21:00 VN · chưa vào lệnh.';
            else if (states.includes('WAIT_SESSION')) text='⏳ REAL đã sẵn sàng · chờ 20:00 VN bắt đầu tạo biên.';
            else text='🌙 REAL đã sẵn sàng nhưng đã hết cửa sổ hôm nay · phiên tiếp theo bắt đầu 20:00 VN.';
            color='#3fb950'; bg='rgba(63,185,80,.08)';
        }
        // Why REAL did not open today: last blocked REAL signal + recent worker errors.
        const blocked=(_intradayPaperData.real_events||[]).filter(e=>!e.ok && Date.now()/1000-Number(e.time||0)<20*3600).slice(-3);
        const recentErr=(_intradayPaperData.errors||[]).filter(e=>e && typeof e==='object' && Date.now()/1000-Number(e.time||0)<1800).slice(-2);
        let extra='';
        for (const e of blocked) extra+=`\n⚠ ${new Date(e.time*1000).toLocaleTimeString('vi-VN',{hour:'2-digit',minute:'2-digit'})} ${e.symbol} ${e.side}: có tín hiệu nhưng REAL bị chặn: ${(e.result||{}).error||'không rõ lý do'}`;
        for (const e of recentErr) extra+=`\n⚠ ${new Date(e.time*1000).toLocaleTimeString('vi-VN',{hour:'2-digit',minute:'2-digit'})} ${e.symbol||'worker'}: lỗi dữ liệu, bỏ qua vòng này: ${e.error}`;
        if (extra) { text+=extra; color='#d29922'; bg='rgba(210,153,34,.10)'; }
        liveStatus.style.whiteSpace='pre-line';
        liveStatus.textContent=text; liveStatus.style.color=color; liveStatus.style.background=bg;
    }
    if (btn) {
        btn.className = `btn ${enabled?'btn-red':'btn-green'} btn-sm`;
        btn.textContent = enabled ? 'Tắt theo dõi' : 'Bật theo dõi';
    }
    if (realBtn) {
        realBtn.className = `btn ${realEnabled?'btn-red':'btn-gray'} btn-sm`;
        realBtn.textContent = realEnabled ? '🔴 REAL ĐANG BẬT — TẮT' : 'Bật REAL';
    }
    if (modeLabel) {
        modeLabel.textContent = realEnabled ? '🔴 REAL FUTURES ĐANG BẬT' : 'REAL TẮT';
        modeLabel.style.color = realEnabled ? '#f85149' : '#d29922';
    }
    if (summary) {
        const months = _intradayPaperData.monthly_pnl || {};
        const latestMonth = Object.keys(months).sort().pop();
        const monthText = latestMonth ? ` · ${latestMonth}: $${Number(months[latestMonth].pnl||0).toFixed(2)}` : '';
        const ev = _intradayPaperData.real_events || [];
        const okN = ev.filter(e=>e.ok).length, blockedN = ev.length - okN;
        summary.innerHTML = `${realEnabled?'🔴 REAL':'⚫ REAL tắt'} · ${(_intradayPaperData.real_symbols||[]).length} coin REAL ON · `
          + `Lệnh REAL đã vào <b>${okN}</b> · bị chặn <b style="color:${blockedN?'#f85149':'#8b949e'}">${blockedN}</b> (xem cột REAL bên dưới)`;
    }
    const candidates = _intradayPaperData.candidates || {};
    const realSymbols = new Set(_intradayPaperData.real_symbols || []);
    const selector = _intradayPaperData.selector || {};
    if (selectorStatus) selectorStatus.textContent = selector.running ? `⏳ ${selector.progress||'Đang lọc'}` : (selector.error ? `⚠ ${selector.error}` : selector.last_scan ? `Lọc gần nhất: ${new Date(selector.last_scan*1000).toLocaleString()}` : 'Chưa quét tự động');
    if (candidateRoot) {
        const rows = Object.entries(candidates).sort((a,b) => Number(b[1].eligible)-Number(a[1].eligible) || Number(b[1].return_pct||0)-Number(a[1].return_pct||0));
        candidateRoot.innerHTML = rows.slice(0,20).map(([sym,c]) => {
            const eligible=!!c.eligible && ['verified_1y_retest','auto_90d_retest'].includes(c.source), active=realSymbols.has(sym), seg=Array.isArray(c.segments)?c.segments.map(x=>typeof x==='object'?Number(x.return_pct||0).toFixed(1):Number(x).toFixed(1)).join('/'):'—';
            return `<span style="display:inline-flex;align-items:center;gap:4px;margin:2px;padding:3px 6px;border:1px solid ${eligible?'#238636':'#30363d'};border-radius:10px;color:${eligible?'#3fb950':'#8b949e'}">
              ${_macroEsc(sym.replace('USDT',''))} ${eligible?'PASS':'FAIL'} · ${Number(c.return_pct||0).toFixed(1)}% · seg ${seg}
              <button class="btn btn-sm ${active?'btn-red':'btn-green'}" style="padding:1px 5px" onclick="setIntradayRealSymbol('${_macroEsc(sym)}',${!active})">${active?'REAL ON':'REAL OFF'}</button>
            </span>`;
        }).join('') || '<span style="color:#6e7681">Chưa có kết quả lọc.</span>';
    }
    const realSet = new Set(_intradayPaperData.real_symbols || []);
    const liveBySymbol = Object.fromEntries((Array.isArray(livePositions)?livePositions:[]).map(p => [p.symbol,p]));
    const cards = symbols.map(sym => {
        const t = (_intradayPaperData.open||{})[sym];
        const live = liveBySymbol[sym];
        const s = status[sym] || {};
        if (t || live) {
            const pnl = Number(live ? live.pnl : t.unrealized||0), side = (live ? live.side : t.side) || '';
            const isReal = !!live || !!(t && t.real && t.real.ok);
            const realCritical = !!(t && t.real && t.real.result && t.real.result.critical);
            const realError = t && t.real && t.real.result ? (t.real.result.error || '') : '';
            const entry = live ? live.entry : t.entry, mark = live ? live.mark : t.mark;
            const rr = t && t.real ? (t.real.result||{}) : {};
            return `<div class="alq-card ${realCritical?'error':pnl>=0?'pending':'error'}">
              <div class="alq-head"><span class="alq-title">${_macroEsc(sym)}</span><span class="alq-side ${side==='LONG'?'long':'short'}">${realCritical?'🚨 REAL CHƯA CÓ SL':'🔴 REAL'} ${_macroEsc(side)}</span></div>
              <div class="alq-target">Entry thật <b>${_alqFmtPrice(entry)}</b> · Mark ${_alqFmtPrice(mark)} · Qty ${live?Number(live.qty||0):'—'} · ${live?Number(live.lev||0)+'x':''}<br>SL ${_alqFmtPrice(rr.sl || (t&&t.stop))} · TP ${_alqFmtPrice(rr.tp || (t&&t.target))} · ${rr.protected?'🛡 Đã đặt SL/TP':''}</div>
              <div class="alq-status">PnL THẬT <b style="color:${pnl>=0?'#3fb950':'#f85149'}">$${pnl.toFixed(2)}</b>${live?` · ROE ${Number(live.pct||0).toFixed(2)}%`:''}${realError?`<br><span style="color:#f85149">${_macroEsc(realError)}</span>`:''}</div>
            </div>`;
        }
        return `<div class="alq-card">
          <div class="alq-head"><span class="alq-title">${_macroEsc(sym)}</span><span><span style="font-size:10px;color:#6e7681">${_macroEsc(_intradayStateText(s.state))}</span> <button style="background:none;border:none;color:#f85149;cursor:pointer" onclick="removeIntradaySymbol('${_macroEsc(sym)}')">×</button></span></div>
          <div class="alq-target">Trend ${_macroEsc(s.trend||'—')} · Range ${_alqFmtPrice(s.range_low)}–${_alqFmtPrice(s.range_high)} · Mark ${_alqFmtPrice(s.mark)}</div>
          <div class="alq-status">Mỗi ngày tối đa 1 tín hiệu/coin · ${realSet.has(sym)&&realEnabled?'🔴 REAL ON — có tín hiệu là đặt lệnh Binance':'⚫ REAL OFF'} · canh 14:00–17:00 UTC</div>
        </div>`;
    }).join('');
    const realCell = t => {
        const r = t.real;
        if (!r) return '<span style="color:#6e7681">không vào (coin REAL OFF lúc đó)</span>';
        if (r.ok) return '<span style="color:#3fb950">🔴 ĐÃ VÀO Binance</span>';
        return `<span style="color:#f85149">⛔ bị chặn: ${_macroEsc((r.result||{}).error||'không rõ')}</span>`;
    };
    const recent = closed.slice(-8).reverse().map(t => `<tr>
      <td>${new Date(Number(t.closed_at||0)*1000).toLocaleString()}</td><td>${_macroEsc(t.symbol)}</td><td>${_macroEsc(t.side)}</td>
      <td>${_macroEsc(t.reason)}</td><td>${realCell(t)}</td><td style="color:${Number(t.net_pnl)>=0?'#3fb950':'#f85149'}">$${Number(t.net_pnl||0).toFixed(2)}</td></tr>`).join('');
    root.innerHTML = `<div class="alq-grid">${cards}</div>`
        + (recent ? `<table style="margin-top:8px"><tr><th>Đóng lúc</th><th>Coin</th><th>Side</th><th>Lý do</th><th>REAL</th><th>PnL ước tính</th></tr>${recent}</table>` : '');
}

let _crossSectionalData = {available:false,enabled:false,real_enabled:false,history:[]};
function _crossSectionalNumber(value, fallback=0) {
    const number = Number(value);
    return Number.isFinite(number) ? number : fallback;
}
function _crossSectionalTime(value) {
    const timestamp = _crossSectionalNumber(value);
    return timestamp > 0 ? new Date(timestamp * 1000).toLocaleString() : '—';
}
function renderFundingFade(d) {
    const root = document.getElementById('funding-fade-content');
    if (!root) return;
    if (!d || d.available === false) { root.textContent = 'Chưa chạy'; return; }
    const s = d.stats || {}, nm = x => (x||'').replace('USDT',''), sd = x => x < 0 ? 'SHORT' : 'LONG';
    const fmtT = ms => new Date(Number(ms)).toLocaleString('vi-VN',{day:'2-digit',month:'2-digit',hour:'2-digit',minute:'2-digit'});
    const armed = Object.values(d.armed||{}), open = Object.values(d.open||{}), closed = (d.closed||[]).slice(-10).reverse();
    let h = `<div style="margin:4px 0">Đã đóng <b>${s.trades||0}</b> · thắng <b>${s.wins||0}</b> (${Number(s.win_rate||0).toFixed(0)}%) · tổng <b style="color:${(s.sum_pct||0)>=0?'#3fb950':'#f85149'}">${Number(s.sum_pct||0).toFixed(2)}%</b> giá · TB ${Number(s.avg_pct||0).toFixed(2)}%/lệnh · đang canh ${armed.length} · đang giữ ${open.length}</div>`;
    if (armed.length) h += `<div>⏳ Đang canh: ${armed.map(a=>`${_macroEsc(nm(a.symbol))} ${sd(a.side)} (funding ${a.rates.map(r=>(r*100).toFixed(2)+'%').join(', ')})`).join(' · ')}</div>`;
    if (open.length) h += `<div>📄 Đang giữ (giấy): ${open.map(t=>`${_macroEsc(nm(t.symbol))} ${sd(t.side)} @ ${t.entry} từ ${fmtT(t.entry_ms)}`).join(' · ')}</div>`;
    if (closed.length) h += `<table style="margin-top:6px"><tr><th>Đóng lúc</th><th>Coin</th><th>Side</th><th>Lý do</th><th>PnL (% giá)</th></tr>` +
        closed.map(c=>`<tr><td>${fmtT(c.exit_ms)}</td><td>${_macroEsc(nm(c.symbol))}</td><td>${sd(c.side)}</td><td>${_macroEsc(c.reason)}</td><td style="color:${c.pnl_pct>=0?'#3fb950':'#f85149'}">${Number(c.pnl_pct).toFixed(2)}%</td></tr>`).join('') + `</table>`;
    root.innerHTML = h;
}
function renderCrossSectional(data) {
    _crossSectionalData = data || {available:false,enabled:false,real_enabled:false,history:[]};
    const root = document.getElementById('cross-sectional-content');
    if (!root) return;
    const available = _crossSectionalData.available !== false;
    const enabled = !!_crossSectionalData.enabled;
    const realEnabled = !!_crossSectionalData.real_enabled;
    const toggle = document.getElementById('cross-sectional-toggle');
    const realToggle = document.getElementById('cross-sectional-real-toggle');
    const mode = document.getElementById('cross-sectional-mode');
    const margin = document.getElementById('cross-sectional-margin');
    const leverage = document.getElementById('cross-sectional-leverage');
    const protection = document.getElementById('cross-sectional-protection');
    if (toggle) {
        toggle.disabled = !available;
        toggle.className = `btn ${enabled?'btn-red':'btn-green'} btn-sm`;
        toggle.textContent = enabled ? 'Tắt theo dõi' : 'Bật theo dõi';
    }
    if (realToggle) {
        realToggle.disabled = !available;
        realToggle.className = `btn ${realEnabled?'btn-red':'btn-gray'} btn-sm`;
        realToggle.textContent = realEnabled ? '🔴 REAL ĐANG BẬT — TẮT' : 'Bật REAL';
    }
    if (mode) {
        mode.textContent = !available ? 'KHÔNG KHẢ DỤNG' : realEnabled ? '🔴 REAL ĐANG BẬT' : 'REAL TẮT';
        mode.style.color = realEnabled ? '#f85149' : enabled ? '#3fb950' : '#d29922';
    }
    if (margin && document.activeElement !== margin) margin.value = _crossSectionalNumber(_crossSectionalData.margin_usdt, 10);
    if (leverage && document.activeElement !== leverage) leverage.value = _crossSectionalNumber(_crossSectionalData.leverage, 1);
    if (protection && document.activeElement !== protection) protection.checked = !!_crossSectionalData.protection_enabled;

    if (!available) {
        root.innerHTML = `<div style="color:#f85149;font-size:11px">${_macroEsc(_crossSectionalData.error || 'Dịch vụ Cross-Sectional chưa khởi động')}</div>`;
        return;
    }
    const trade = _crossSectionalData.current_trade;
    const history = Array.isArray(_crossSectionalData.history) ? _crossSectionalData.history : [];
    const pnl = _crossSectionalNumber(_crossSectionalData.net_pnl);
    const lb = _crossSectionalData.last_block;
    const blockTxt = lb ? `<br><span style="color:#f85149">⛔ ${_crossSectionalTime(lb.time)} ${_macroEsc(lb.side||'')} ${_macroEsc(lb.symbol||'')}: có tín hiệu nhưng KHÔNG vào được — ${_macroEsc(lb.error||'')}</span>` : '';
    const status = `<div style="font-size:11px;color:#8b949e;margin:7px 0">${realEnabled?'🔴 REAL đang chạy':'⚫ REAL tắt'} · `
      + `Lệnh REAL đã đóng ${history.length} · PnL ước tính <b style="color:${pnl>=0?'#3fb950':'#f85149'}">$${pnl.toFixed(2)}</b>${blockTxt}</div>`;
    let current = '<div style="font-size:11px;color:#6e7681">Chưa có lệnh hiện tại.</div>';
    if (trade && typeof trade === 'object') {
        const side = _macroEsc(trade.side || '');
        const symbol = _macroEsc(trade.symbol || '');
        const real = !!(trade.real && trade.real.ok);
        current = `<div class="alq-card ${side==='LONG'?'pending':'error'}">
          <div class="alq-head"><span class="alq-title">${symbol}</span><span class="alq-side ${side==='LONG'?'long':'short'}">🔴 REAL ${side}</span></div>
          <div class="alq-target">Entry <b>${_alqFmtPrice(trade.entry)}</b> · Notional $${_crossSectionalNumber(trade.notional).toFixed(2)} · ${_crossSectionalNumber(trade.leverage,1)}x · đóng dự kiến ${_macroEsc(_crossSectionalTime(trade.expires_at))}</div>
          <div class="alq-status">Score ${_crossSectionalNumber(trade.score).toFixed(3)} · Dispersion ${_crossSectionalNumber(trade.dispersion).toFixed(3)} · Protection ${trade.protection_enabled?'BẬT':'TẮT'}</div>
        </div>`;
    }
    const rows = history.slice(-8).reverse().map(item => {
        const itemPnl = _crossSectionalNumber(item.net_pnl);
        return `<tr><td>${_macroEsc(_crossSectionalTime(item.closed_at))}</td><td>${_macroEsc(item.symbol||'')}</td><td>${_macroEsc(item.side||'')}</td><td>${_macroEsc(item.close_reason||'')}</td><td style="color:${itemPnl>=0?'#3fb950':'#f85149'}">$${itemPnl.toFixed(2)}</td></tr>`;
    }).join('');
    root.innerHTML = status + current + (rows ? `<table style="margin-top:8px"><tr><th>Đóng lúc</th><th>Coin</th><th>Side</th><th>Lý do</th><th>Net PnL</th></tr>${rows}</table>` : '');
}
let _copyData = {enabled:false};
let _copyInputsInit = false;
function _usd(v){ const n=Number(v||0); return (n>=0?'+':'-')+'$'+Math.abs(n).toLocaleString(undefined,{maximumFractionDigits:0}); }
function renderCopyTrading(data, botRunning) {
    if (!data) return;
    _copyData = data;
    const esc = _macroEsc;
    const label = document.getElementById('copy-mode-label');
    const btn = document.getElementById('copy-toggle');
    const live = document.getElementById('copy-live-status');
    if (!label || !btn || !live) return;
    const on = !!data.enabled;
    label.textContent = on ? 'REAL ĐANG BẬT' : 'TẮT';
    label.style.color = on ? '#f85149' : '#d29922';
    btn.textContent = on ? 'Tắt Copy REAL' : 'Bật Copy REAL';
    if (!_copyInputsInit) {
        _copyInputsInit = true;
        const setv=(id,v)=>{const el=document.getElementById(id); if(el && v!=null) el.value=v;};
        setv('copy-margin', data.margin_usdt); setv('copy-lev', data.max_leverage);
        setv('copy-sl', data.sl_pct); setv('copy-max', data.max_copies);
    }
    const following = data.following || {};
    const copies = Object.values(data.copies || {});
    const pnl = copies.reduce((a,c)=>a+Number(c.pnl||0),0);
    const names = Object.values(following).map(f=>esc(f.nickname)).join(', ') || 'chưa chọn trader';
    live.style.color = on ? (botRunning ? '#3fb950' : '#d29922') : '#8b949e';
    live.innerHTML = (on ? (botRunning ? '🟢 Copy REAL đang chạy' : '⏸ Copy REAL bật nhưng bot đang Pause — bấm Start Bot') : '⚪ Copy REAL tắt (chỉ xem)')
        + ` · Theo: ${names} · Lệnh copy mở: ${copies.length} · PnL mở: <span style="color:${pnl>=0?'#3fb950':'#f85149'}">${pnl>=0?'+':''}$${pnl.toFixed(2)}</span>`;
    const scan = data.scan || {};
    const st = document.getElementById('copy-scan-status');
    if (st) st.textContent = scan.running ? (scan.progress || 'Đang quét...') : ((scan.last_scan ? 'Cập nhật: ' + new Date(Number(scan.last_scan)*1000).toLocaleString() + ' · ' : '') + (scan.error ? 'Lỗi: ' + scan.error : (scan.progress || '')));
    const openRoot = document.getElementById('copy-open');
    if (openRoot) {
        const fol = Object.entries(following).map(([id,f]) => {
            const lp = Object.values(f.last_positions || {});
            const base = new Set(f.baseline || []);
            const rows = lp.map(p => `${esc(p.side)} ${esc(p.symbol)} @${Number(p.entry).toPrecision(6)} ${p.leverage}x${base.has(p.symbol+'|'+p.side)?' <span style="color:#6e7681">(cũ, không copy)</span>':''}`).join('<br>') || '<span style="color:#6e7681">trader chưa có vị thế</span>';
            const act = f.active !== false;
            const myOpen = copies.filter(c => c.leader === id).length;
            const polled = f.last_poll ? new Date(Number(f.last_poll)*1000).toLocaleTimeString() : '-';
            let stt;
            if (!act) stt = `<span style="color:#d29922">⏹ Đã bỏ copy · không mở lệnh mới · ${myOpen} lệnh copy còn mở sẽ đóng khi trader đóng</span>`;
            else if (!on) stt = `<span style="color:#f85149">⚠ Copy REAL đang TẮT → trader mở lệnh mới bot sẽ KHÔNG vào. Bấm "Bật Copy REAL".</span>`;
            else if (!botRunning) stt = `<span style="color:#f85149">⚠ Bot đang Pause → chưa vào lệnh. Bấm Start Bot.</span>`;
            else stt = `<span style="color:#3fb950">🟢 Đang canh: trader mở lệnh MỚI là bot vào theo ngay (kiểm tra ~${f.poll_every ? Number(f.poll_every).toFixed(0) : '?'}s/lần — trader hay trade được hỏi dày hơn, lần cuối ${polled})</span>`;
            return `<div class="alq-card"><div class="alq-head"><span class="alq-title">${esc(f.nickname)}</span>${act ? `<button class="btn btn-gray btn-sm" onclick="followCopyLeader('${esc(id)}', false)">Bỏ copy</button>` : ''}</div>
              <div style="font-size:10px;margin-bottom:3px">${stt}</div>
              <div style="font-size:10px;color:#8b949e">Vị thế trader hiện tại:</div><div style="font-size:11px">${rows}</div>
              ${f.error ? `<div style="color:#f85149;font-size:10px">${esc(f.error)}</div>` : ''}</div>`;
        }).join('');
        const cps = Object.entries(data.copies || {}).map(([cid, c]) => `<div class="alq-card" style="border-left:3px solid ${Number(c.pnl||0)>=0?'#3fb950':'#f85149'}">
              <div class="alq-head"><span class="alq-title">${esc(c.symbol)} ${esc(c.side)}</span><span style="font-size:10px">${esc(c.nickname)} <button class="btn btn-red btn-sm" onclick="closeCopyTrade('${esc(cid)}', '${esc(c.symbol)}')">Đóng lệnh</button></span></div>
              <div style="font-size:11px">Entry ${Number(c.entry).toPrecision(6)} · Mark ${Number(c.mark||0).toPrecision(6)} · ${c.leverage}x · Qty ${c.qty}<br>
              SL ${Number(c.sl).toPrecision(6)} · PnL <b style="color:${Number(c.pnl||0)>=0?'#3fb950':'#f85149'}">${Number(c.pnl||0)>=0?'+':''}$${Number(c.pnl||0).toFixed(2)}</b>${c.protected===false?' <b style="color:#f85149">CHƯA CÓ SL</b>':''}</div></div>`).join('');
        openRoot.innerHTML = (fol || cps) ? `<div class="alq-grid">${cps}${fol}</div>` : '';
    }
    const stats = data.stats || {};
    const sr = document.getElementById('copy-stats');
    const money = v => { const n = Number(v||0); return `<b style="color:${n>=0?'#3fb950':'#f85149'}">${n>=0?'+':''}$${n.toFixed(2)}</b>`; };
    if (sr) {
        const leaders = Object.entries(stats.by_leader || {}).map(([n,r]) => `${esc(n)}: ${r.trades} lệnh, thắng ${r.wins}, ${money(r.net)}`).join(' · ');
        const days = Object.entries(stats.by_day || {}).sort((a,b)=>a[0]<b[0]?1:-1).slice(0,7).map(([d,v]) => `${esc(d.slice(5))} ${money(v)}`).join(' · ');
        sr.innerHTML = `<div style="background:#161b22;border:1px solid #30363d;border-radius:6px;padding:8px;font-size:12px">
            📊 <b>Kết quả copy (đã trừ phí + funding, số từ Binance)</b><br>
            Hôm nay ${money(stats.today)} · Tháng này ${money(stats.month)} · Tổng ${money(stats.net)} ·
            ${stats.trades||0} lệnh đã đóng · Thắng ${stats.wins||0} / Thua ${stats.losses||0} (${Number(stats.win_rate||0).toFixed(1)}%)
            ${stats.pending ? ` · ${stats.pending} lệnh đang chờ Binance chốt số` : ''} · Đang mở ${copies.length} (PnL mở ${money(pnl)})
            ${days ? `<div style="font-size:10px;color:#8b949e;margin-top:3px">Theo ngày: ${days}</div>` : ''}
            ${leaders ? `<div style="font-size:10px;color:#8b949e;margin-top:3px">Theo trader: ${leaders}</div>` : ''}</div>`;
    }
    const hr = document.getElementById('copy-history');
    if (hr) {
        const rows = (data.closed || []).slice().reverse().map(c => `<tr>
            <td>${new Date(Number(c.closed_at||0)*1000).toLocaleString()}</td><td>${esc(c.nickname)}</td><td>${esc(c.symbol)}</td><td>${esc(c.side)}</td>
            <td>${Number(c.entry||0).toPrecision(6)}</td><td>${c.exit ? Number(c.exit).toPrecision(6) : '-'}</td>
            <td>${c.pnl_final ? money(c.net_pnl) : '<span style="color:#8b949e">đang tính…</span>'}</td><td style="font-size:10px">${esc(c.close_reason||'')}</td></tr>`).join('');
        hr.innerHTML = rows ? `<b>Lịch sử lệnh copy</b><div style="overflow-x:auto"><table><tr><th>Đóng lúc</th><th>Trader</th><th>Coin</th><th>Side</th><th>Entry</th><th>Exit</th><th>Lời/lỗ ròng</th><th>Lý do</th></tr>${rows}</table></div>` : '';
    }
    const lr = document.getElementById('copy-leaders');
    if (lr) {
        const rows = (data.leaders || []).map(x => `<tr style="${x.pass?'':'opacity:.55'}">
            <td>${esc(x.nickname)}</td><td style="color:${x.copier_pnl>=0?'#3fb950':'#f85149'}">${_usd(x.copier_pnl)}</td>
            <td>${Number(x.roi).toFixed(0)}%</td><td>${Number(x.mdd).toFixed(1)}%</td><td>${Number(x.win_rate).toFixed(0)}%</td><td>${Number(x.days).toFixed(0)}</td><td>${x.copiers}</td>
            <td>${x.pass ? (following[x.id] && following[x.id].active !== false ? '<button class="btn btn-gray btn-sm" onclick="followCopyLeader(\\''+esc(x.id)+'\\', false)">Bỏ</button>' : '<button class="btn btn-green btn-sm" onclick="followCopyLeader(\\''+esc(x.id)+'\\', true)">Copy</button>') : '<span style="font-size:9px;color:#8b949e">'+esc((x.reasons||[]).join(', '))+'</span>'}</td></tr>`).join('');
        lr.innerHTML = rows ? `<b>Top trader</b><div style="overflow-x:auto"><table><tr><th>Trader</th><th>Người copy lời</th><th>ROI</th><th>MDD</th><th>Win</th><th>Ngày</th><th>Copy</th><th></th></tr>${rows}</table></div>` : '<span style="color:#6e7681">Chưa có dữ liệu — bấm Cập nhật top ngay</span>';
    }
    const br = document.getElementById('copy-bots');
    if (br) {
        const gridActive = new Set(Object.keys((_gridData && _gridData.grids) || {}));
        const reqAll = (_gridData && _gridData.requirements) || {};
        const reqs = reqAll.bots || {};
        const bal = (_gridData && _gridData.balance) || {};
        const avail = Number(bal.available ?? reqAll.available);
        const gs = (_gridData && _gridData.settings) || {};
        const levIn = Math.max(1, Math.min(5, Number(gs.leverage || 5)));
        const myMargin = Number(gs.margin_usdt || 0);
        const canUse = Number.isFinite(avail) ? avail * 0.90 : null;
        const needCell = b => {
            const q = reqs[String(b.id)];
            if (!q) return '<span style="color:#6e7681">đang tính…</span>';
            if (!q.ok) return `<span style="color:#f85149">${esc(q.reason || 'không copy được')}</span>`;
            const atLev = Number((q.margin_at || {})[String(levIn)] || q.need_notional / levIn);
            const at5 = Number((q.margin_at || {})['5'] || q.need_notional / 5);
            const ok = canUse !== null && atLev <= canUse;
            return `<b style="color:${ok ? '#3fb950' : '#f85149'}">$${atLev.toFixed(2)}</b> ở ${levIn}x`
                + (levIn < 5 ? ` <span style="color:#8b949e">($${at5.toFixed(2)} ở 5x)</span>` : '')
                + `<br><span style="font-size:9px;color:#8b949e">≥${q.grids_at_min} lưới · nấc ≤${Number(q.max_step).toFixed(1)}%</span>`;
        };
        const copyCell = b => {
            if (gridActive.has(b.symbol)) return '<span style="color:#3fb950">đang chạy</span>';
            const q = reqs[String(b.id)];
            if (!q || !q.ok) return '<span style="font-size:10px;color:#6e7681">—</span>';
            const atLev = Number((q.margin_at || {})[String(levIn)] || q.need_notional / levIn);
            const need = Math.ceil(atLev * 1.02 * 100) / 100;
            const use = Math.max(myMargin, need);
            if (canUse !== null && use > canUse) {
                const at5 = Math.ceil(Number((q.margin_at || {})['5'] || q.need_notional / 5) * 1.02 * 100) / 100;
                const hint = levIn < 5 && at5 <= canUse
                    ? `<br><button class="btn btn-green btn-sm" style="margin-top:3px" onclick="startGridCopy('${esc(b.id)}', '${esc(b.symbol)}', ${Math.max(myMargin, at5)}, 5)">Copy $${Math.max(myMargin, at5).toFixed(2)} · 5x</button>`
                    : '';
                return `<span style="font-size:10px;color:#f85149">Cần $${use.toFixed(2)} · có $${canUse.toFixed(2)}<br>thiếu $${(use - canUse).toFixed(2)}</span>${hint}`;
            }
            return `<button class="btn btn-green btn-sm" onclick="startGridCopy('${esc(b.id)}', '${esc(b.symbol)}', ${use})">Copy $${use.toFixed(2)} · ${levIn}x</button>`;
        };
        const rows = (data.bots || []).map(b => `<tr><td>${esc(b.symbol)}</td><td style="color:#3fb950">${Number(b.roi).toFixed(0)}%</td><td>${Number(b.days).toFixed(0)}</td><td>${Number(b.mdd_7d).toFixed(1)}%</td>
            <td>${esc(b.lower)}–${esc(b.upper)}</td><td>${esc(b.grids)}</td><td>${esc(b.leverage)}x</td>
            <td>${needCell(b)}</td>
            <td>${copyCell(b)}</td></tr>`).join('');
        br.innerHTML = rows ? `<b>Top Grid Bot Futures Binance</b> <span style="font-size:9px;color:#8b949e">Bấm Copy → bot đặt grid Neutral cùng coin/range/số lưới trên tài khoản của mày, dùng Margin/Lev/Stop/Max lỗ ở trên (không dùng Lev 50–75x của bot gốc). Vốn nhỏ thì số lưới tự giảm để mỗi lệnh đủ tối thiểu Binance.</span>
            <div style="overflow-x:auto"><table><tr><th>Coin</th><th>ROI</th><th>Ngày</th><th>MDD 7d</th><th>Range</th><th>Lưới</th><th>Lev gốc</th><th>Margin tối thiểu để copy</th><th></th></tr>${rows}</table></div>
            <div style="font-size:10px;color:#8b949e;margin-top:3px">Margin tối thiểu tính theo Lev đã lưu (${levIn}x), cập nhật mỗi 5 phút. Nút Copy ghi sẵn số tiền sẽ dùng = max(Margin đã lưu, mức tối thiểu).
            ${canUse !== null ? `Hiện mày dùng được tối đa <b>$${canUse.toFixed(2)}</b> cho grid (90% số dư khả dụng $${avail.toFixed(2)}): <b style="color:#3fb950">xanh</b> = đủ vốn, <b style="color:#f85149">đỏ</b> = chưa đủ.` : ''}</div>` : '';
    }
    const ev = document.getElementById('copy-events');
    if (ev) ev.innerHTML = (data.events || []).slice(-8).reverse().map(e => `${new Date(Number(e.ts)*1000).toLocaleTimeString()} · ${esc(e.msg)}`).join('<br>');
}
async function toggleCopyTrading() {
    const enabled = !_copyData.enabled;
    const r = await apiPost('/api/copy-trading/toggle', {enabled});
    if (r.ok) toast(enabled ? 'Đã bật Copy REAL' : 'Đã tắt Copy REAL', true);
    await refresh();
}
async function saveCopySettings() {
    const v = id => Number(document.getElementById(id)?.value || 0);
    const r = await apiPost('/api/copy-trading/settings', {margin_usdt:v('copy-margin'), max_leverage:v('copy-lev'), sl_pct:v('copy-sl'), max_copies:v('copy-max')});
    toast(r.ok ? 'Đã lưu cài đặt copy' : (r.error || 'Lỗi'), !!r.ok);
    await refresh();
}
async function followCopyLeader(id, enabled) {
    const r = await apiPost('/api/copy-trading/follow', {id, enabled});
    toast(r.ok ? (enabled ? `Đã copy · bỏ qua ${r.ignored_existing||0} vị thế cũ, chờ lệnh mới` : 'Đã bỏ copy') : (r.error || 'Lỗi'), !!r.ok);
    await refresh();
}
let _liqaLast = null;
let _liqaHtml = null;
function restoreLiqAnalysis() {
    if (!_liqaHtml) return;
    const root = document.getElementById('liqa-result'), st = document.getElementById('liqa-status'), inp = document.getElementById('liqa-symbol');
    if (root && !root.innerHTML) root.innerHTML = _liqaHtml[0];
    if (st && !st.textContent) st.textContent = _liqaHtml[1];
    if (inp && !inp.value) inp.value = _liqaHtml[2];
}
function _liqaPx(v) { const n = Number(v); return n >= 100 ? n.toFixed(2) : n >= 1 ? n.toFixed(4) : n.toPrecision(5); }
function _liqaUsd(v) { const n = Number(v||0); return n >= 1e6 ? '$' + (n/1e6).toFixed(2) + 'M' : '$' + Math.round(n/1e3) + 'k'; }
function _liqaTable(side, isAbove) {
    if (!side || !(side.zones || []).length) return '<span style="color:#6e7681;font-size:11px">Không có vùng</span>';
    const t = side.target || {}, st = side.strongest || {};
    const rows = side.zones.map(z => {
        const tag = (z.price === t.price ? (isAbove ? ' ← vùng cao nhất đủ ngưỡng' : ' ← vùng thấp nhất đủ ngưỡng') : '') + (z.price === st.price ? ' (lớn nhất)' : '');
        return `<tr style="${z.qualified ? '' : 'opacity:.5'}${z.price === t.price ? ';font-weight:700' : ''}"><td style="color:${isAbove ? '#f85149' : '#3fb950'}">${_liqaPx(z.price)}</td><td>${_liqaUsd(z.usd)}</td><td>${isAbove ? '+' : '-'}${Number(z.dist_pct).toFixed(2)}%</td><td style="font-size:10px">${tag}</td></tr>`;
    }).join('');
    return `<table><tr><th>Giá</th><th>Thanh khoản ước tính</th><th>Cách giá</th><th></th></tr>${rows}</table>`;
}
async function runLiqAnalysis() {
    let sym = (document.getElementById('liqa-symbol')?.value || '').trim().toUpperCase();
    if (!sym) return;
    if (!sym.endsWith('USDT')) sym += 'USDT';
    const st = document.getElementById('liqa-status'), root = document.getElementById('liqa-result');
    if (st) st.textContent = 'Đang tính...';
    try {
        const r = await fetch('/api/liq-analysis?symbol=' + encodeURIComponent(sym), {cache: 'no-store'}).then(x => x.json());
        if (!r.ok) { if (st) st.textContent = 'Lỗi: ' + (r.error || ''); return; }
        _liqaLast = r;
        if (st) st.textContent = `${r.symbol} · giá ${_liqaPx(r.mark)} · ${new Date(Number(r.ts)*1000).toLocaleTimeString()}`;
        root.innerHTML = '<div class="alq-grid">' + Object.entries(r.frames).map(([name, f]) => `<div class="alq-card">
            <div class="alq-head"><span class="alq-title">Khung ${_macroEsc(name)}</span><span style="font-size:10px;color:#8b949e">nến cao ${_liqaPx(f.candle_high)} · thấp ${_liqaPx(f.candle_low)}</span></div>
            <div style="font-size:11px;margin:3px 0">🔴 <b>Phía trên</b> (hút giá lên, vùng để SHORT): ${f.above.target ? `<b style="color:#f85149">${_liqaPx(f.above.target.price)}</b> (+${Number(f.above.target.dist_pct).toFixed(2)}%)` : '-'}</div>
            ${_liqaTable(f.above, true)}
            <div style="font-size:11px;margin:6px 0 3px">🟢 <b>Phía dưới</b> (hút giá xuống, vùng để LONG): ${f.below.target ? `<b style="color:#3fb950">${_liqaPx(f.below.target.price)}</b> (-${Number(f.below.target.dist_pct).toFixed(2)}%)` : '-'}</div>
            ${_liqaTable(f.below, false)}</div>`).join('') + '</div>';
        _liqaHtml = [root.innerHTML, st ? st.textContent : '', sym];
    } catch (e) { if (st) st.textContent = 'Lỗi: ' + e; }
}
let _riskData = {};
function renderRiskAlert(data) {
    const root = document.getElementById('risk-alert-panel');
    if (!root || !data) return;
    _riskData = data;
    const esc = _macroEsc;
    const st = data.settings || {};
    const r = data.last || {};
    const colors = ['#3fb950','#d29922','#f0883e','#f85149'];
    const lvl = Number(r.level || 0);
    if (!document.getElementById('risk-pos-lev')) {
        const inp = (id, v, w, step) => `<input id="${id}" type="number" step="${step}" value="${v}" style="width:${w}px;background:#161b22;border:1px solid #30363d;border-radius:4px;padding:3px;color:#e6edf3">`;
        root.innerHTML = `<div id="risk-summary"></div>
          <div style="display:flex;gap:6px;flex-wrap:wrap;align-items:center;font-size:11px;margin:6px 0">
            <button id="risk-toggle" class="btn btn-sm" onclick="toggleRiskAlert()"></button>
            Báo khi 1 lệnh > ${inp('risk-pos-lev', st.pos_lev_warn, 46, 0.5)}x vốn ·
            tổng lệnh > ${inp('risk-total-lev', st.total_lev_warn, 46, 0.5)}x vốn ·
            margin dùng > ${inp('risk-margin', st.margin_warn_pct, 46, 5)}% ·
            SL mất > ${inp('risk-sl', st.sl_risk_warn_pct, 46, 0.5)}% vốn ·
            đòn bẩy ≥ ${inp('risk-lev', st.leverage_warn, 42, 1)}x ·
            <span style="color:#8b949e">báo 1 lần khi vào mức cảnh báo, báo lại khi lên mức cao hơn</span>
            <button class="btn btn-blue btn-sm" onclick="saveRiskAlert()">Set</button>
            <button class="btn btn-gray btn-sm" onclick="testRiskAlert()">Gửi thử Tele</button>
          </div>
          <div style="font-size:10px;color:#8b949e">Thang %: 100% vốn = toàn bộ tài khoản. "Lệnh = 300% vốn" nghĩa là notional gấp 3 lần vốn → giá đi ngược 33% là mất 100% vốn, ngược 3.3% là mất 10% vốn.
          Mức: 🟢 ≤200% vốn · 🟡 ≤500% · 🟠 ≤1000% · 🔴 >1000% (giá ngược &lt;10% là cháy). Margin dùng: 🟢 ≤30% · 🟡 ≤60% · 🟠 ≤85% · 🔴 >85%. Rủi ro tại SL: 🟢 ≤2% vốn · 🟡 ≤5% · 🟠 ≤10% · 🔴 >10%.
          Áp dụng cho MỌI lệnh: bot, copy, grid và lệnh mày tự vào trên app.</div>
          <div id="risk-positions" style="margin-top:6px;font-size:11px"></div>`;
    }
    const tg = document.getElementById('risk-toggle');
    if (tg) { tg.textContent = st.enabled === false ? 'Bật cảnh báo' : 'Tắt cảnh báo'; tg.className = 'btn btn-sm ' + (st.enabled === false ? 'btn-green' : 'btn-gray'); }
    const sum = document.getElementById('risk-summary');
    if (sum) sum.innerHTML = r.ts ? `<div style="font-size:12px;font-weight:700;padding:7px 10px;border-radius:6px;background:#161b22;color:${colors[lvl]}">
        Rủi ro: ${esc(r.level_text||'')} · Vốn $${Number(r.equity||0).toFixed(2)} · Tổng lệnh ${Number(r.total_pct_equity||0).toFixed(0)}% vốn (${Number(r.total_eff_lev||0).toFixed(1)}x)
        · Margin dùng ${Number(r.margin_pct||0).toFixed(0)}% (gồm lệnh chờ) · Dính hết SL mất ${Number(r.sl_total_pct||0).toFixed(1)}% vốn
        ${r.wipe_move_pct ? ` · giá ngược ${Number(r.wipe_move_pct).toFixed(1)}% là mất 100% vốn` : ''}${(r.no_sl||[]).length ? ` · <span style="color:#f85149">chưa SL: ${esc(r.no_sl.join(', '))}</span>` : ''}</div>`
        : '<span style="font-size:11px;color:#6e7681">Đang tải...</span>';
    const pr = document.getElementById('risk-positions');
    if (pr) {
        const rows = (r.positions || []).map(p => `<tr><td>${esc(p.symbol)}</td><td>${esc(p.side)}</td><td>$${Number(p.notional).toFixed(2)}</td><td>${p.leverage}x</td>
          <td style="color:${colors[p.eff_lev<=2?0:p.eff_lev<=5?1:p.eff_lev<=10?2:3]}">${Number(p.pct_equity).toFixed(0)}%</td>
          <td>${Number(p.wipe_move_pct).toFixed(1)}%</td><td>${p.sl ? '$'+Number(p.sl_loss).toFixed(2)+' ('+Number(p.sl_loss_pct).toFixed(1)+'%)' : '<span style="color:#f85149">không SL</span>'}</td></tr>`).join('');
        pr.innerHTML = rows ? `<table><tr><th>Coin</th><th>Side</th><th>Notional</th><th>Lev</th><th>% vốn</th><th>Ngược bao nhiêu % thì mất hết</th><th>Mất nếu dính SL</th></tr>${rows}</table>` : '';
    }
}
async function toggleRiskAlert() {
    const enabled = (_riskData.settings || {}).enabled === false;
    const r = await apiPost('/api/risk-alert/settings', {enabled});
    toast(r.ok ? (enabled ? 'Đã bật cảnh báo rủi ro' : 'Đã tắt cảnh báo rủi ro') : (r.error || 'Lỗi'), !!r.ok);
    await refresh();
}
async function saveRiskAlert() {
    const v = id => document.getElementById(id)?.value;
    const r = await apiPost('/api/risk-alert/settings', {pos_lev_warn:v('risk-pos-lev'), total_lev_warn:v('risk-total-lev'), margin_warn_pct:v('risk-margin'), sl_risk_warn_pct:v('risk-sl'), leverage_warn:v('risk-lev')});
    toast(r.ok ? 'Đã lưu ngưỡng cảnh báo' : (r.error || 'Lỗi'), !!r.ok);
    await refresh();
}
async function testRiskAlert() {
    const r = await apiPost('/api/risk-alert/test', {});
    toast(r.ok ? 'Đã gửi thử Telegram' : (r.error || 'Lỗi'), !!r.ok);
}
let _gridData = {grids:{}, history:[], events:[]};
let _gridInputsInit = false;
function renderGridCopy(data) {
    if (!data) return;
    _gridData = data;
    const root = document.getElementById('grid-copy-panel');
    if (!root) return;
    const esc = _macroEsc;
    const money = v => { const n = Number(v||0); return `<b style="color:${n>=0?'#3fb950':'#f85149'}">${n>=0?'+':''}$${n.toFixed(2)}</b>`; };
    if (!document.getElementById('grid-margin')) {
        root.innerHTML = `<div style="background:#161b22;border:1px solid #30363d;border-radius:6px;padding:8px">
          <b>🔲 Grid copy của mày</b>
          <div style="display:flex;gap:6px;flex-wrap:wrap;align-items:center;font-size:11px;margin:5px 0">
            Margin $<input id="grid-margin" type="number" min="1" max="500" step="0.5" value="${Number((data.settings||{}).margin_usdt ?? 10)}" onchange="saveGridSettings()" style="width:52px;background:#0d1117;border:1px solid #30363d;border-radius:4px;padding:3px;color:#e6edf3">
            Lev <input id="grid-lev" type="number" min="1" max="5" step="1" value="${Number((data.settings||{}).leverage ?? 5)}" onchange="saveGridSettings()" style="width:40px;background:#0d1117;border:1px solid #30363d;border-radius:4px;padding:3px;color:#e6edf3">
            Dừng khi giá ra khỏi range % <input id="grid-stop" type="number" min="0.5" max="20" step="0.5" value="${Number((data.settings||{}).stop_pct ?? 2)}" onchange="saveGridSettings()" style="width:46px;background:#0d1117;border:1px solid #30363d;border-radius:4px;padding:3px;color:#e6edf3">
            Max lỗ $ <input id="grid-maxloss" type="number" min="0.5" max="500" step="0.5" value="${Number((data.settings||{}).max_loss_usdt ?? 2)}" onchange="saveGridSettings()" style="width:50px;background:#0d1117;border:1px solid #30363d;border-radius:4px;padding:3px;color:#e6edf3">
            <label style="display:flex;align-items:center;gap:3px"><input id="grid-trailing" type="checkbox" ${(data.settings||{}).trailing ? 'checked' : ''} onchange="saveGridSettings()"> Trailing (range dời theo giá)</label>
            <span style="font-size:9px;color:#f85149">⚠ test 30 ngày, 14 coin: Trailing −$126 vs cố định −$0.6 → nên TẮT</span>
            giới hạn ±<input id="grid-trail-limit" type="number" min="5" max="100" step="5" value="${Number((data.settings||{}).trail_limit_pct ?? 30)}" onchange="saveGridSettings()" style="width:44px;background:#0d1117;border:1px solid #30363d;border-radius:4px;padding:3px;color:#e6edf3">%
          </div>
          <span id="grid-settings-saved" style="font-size:10px;color:#3fb950"></span>
          <div id="grid-balance" style="font-size:11px;margin:4px 0"></div>
          <div style="font-size:10px;color:#8b949e">Thay đổi ô nào là tự LƯU (giữ sau khi restart). Tự dừng + đóng hết khi: giá ra khỏi range quá X% · lỗ (đã trừ phí, gồm lỗ đang mở) chạm Max lỗ · vị thế bị lệnh khác can thiệp. Bot Pause thì không đặt lệnh lưới mới nhưng vẫn canh dừng lỗ.</div>
          <div id="grid-last-attempt" style="margin-top:6px;font-size:11px"></div>
          <div id="grid-active" style="margin-top:6px"></div><div id="grid-history" style="margin-top:6px;font-size:11px"></div></div>`;
    }
    const st = data.settings || {};
    const tEl = document.getElementById('grid-trailing');
    if (tEl && document.activeElement !== tEl) tEl.checked = !!st.trailing;
    for (const [id, key] of [['grid-margin','margin_usdt'],['grid-lev','leverage'],['grid-stop','stop_pct'],['grid-maxloss','max_loss_usdt'],['grid-trail-limit','trail_limit_pct']]) {
        const el = document.getElementById(id);
        if (el && document.activeElement !== el && st[key] != null) el.value = st[key];
    }
    const b = data.balance || {};
    const balEl = document.getElementById('grid-balance');
    if (balEl && b.ts) balEl.innerHTML = `💰 Vốn $${Number(b.equity).toFixed(2)} · <b>khả dụng $${Number(b.available).toFixed(2)}</b>
        · lệnh chờ đang giữ $${Number(b.orders_margin).toFixed(2)} · vị thế đang giữ $${Number(b.positions_margin).toFixed(2)}
        → grid dùng được tối đa <b style="color:#3fb950">$${Number(b.grid_cap).toFixed(2)}</b> (90% khả dụng).
        <button class="btn btn-blue btn-sm" onclick="refreshGridBalance()">🔄 Cập nhật số dư</button>
        ${Number(b.orders_margin) > 0 ? '<span style="color:#d29922">Muốn thêm tiền cho grid: hủy bớt lệnh chờ (Auto Liq…) để trả margin.</span>' : ''}
        <span style="color:#6e7681">(${new Date(Number(b.ts)*1000).toLocaleTimeString()})</span>`;
    const la = data.last_attempt || {};
    const laEl = document.getElementById('grid-last-attempt');
    if (laEl) laEl.innerHTML = la.ts ? `<div style="padding:6px 8px;border-radius:5px;background:#0d1117;border:1px solid ${la.ok ? '#3fb950' : '#f85149'}">
        Lần bấm Copy gần nhất (${new Date(Number(la.ts)*1000).toLocaleTimeString()}): <b>${esc(la.symbol)}</b> · margin $${Number(la.margin||0)} × ${la.leverage}x →
        ${la.ok ? '<b style="color:#3fb950">ĐÃ CHẠY</b>' : `<b style="color:#f85149">KHÔNG CHẠY</b>: ${esc(la.error || '')}`}</div>` : '';
    const grids = Object.values(data.grids || {});
    const act = document.getElementById('grid-active');
    if (act) act.innerHTML = grids.length ? `<div class="alq-grid">${grids.map(g => `<div class="alq-card" style="border-left:3px solid ${Number(g.pnl||0)>=0?'#3fb950':'#f85149'}">
        <div class="alq-head"><span class="alq-title">${esc(g.symbol)} · ${esc(g.status)}${g.trailing ? ` · trailing (${g.trail_shifts||0} lần dời)` : ''}</span><button class="btn btn-red btn-sm" onclick="stopGridCopy('${esc(g.symbol)}')">Dừng & đóng</button></div>
        <div style="font-size:11px">Range ${Number(g.lower).toPrecision(6)}–${Number(g.upper).toPrecision(6)} · ${g.grids} lưới${g.grids < g.source_grids ? ` (gốc ${g.source_grids})` : ''} · qty ${g.qty}/lệnh · ${g.leverage}x · margin $${Number(g.margin).toFixed(2)}<br>
        Giá ${Number(g.mark||0).toPrecision(6)} · Vị thế ${Number(g.position||0)} · Lệnh chờ ${g.open_orders} · Khớp ${g.fills} (mua ${g.buys}/bán ${g.sells})<br>
        Đã chốt ${money(Number(g.realized||0)+Number(g.fee||0))} · Đang mở ${money(g.unrealized)} · <b>Tổng ${money(g.pnl)}</b> · Max lỗ $${Number(g.max_loss).toFixed(2)}<br>
        <span style="font-size:10px;color:#8b949e">Chạy từ ${new Date(Number(g.started_at)*1000).toLocaleString()}</span>
        ${g.error ? `<div style="color:#f85149;font-size:10px">${esc(g.error)}</div>` : ''}</div></div>`).join('')}</div>` : '<span style="font-size:11px;color:#6e7681">Chưa chạy grid nào — bấm Copy ở bảng Top Grid Bot bên dưới.</span>';
    const hist = document.getElementById('grid-history');
    if (hist) {
        const rows = (data.history || []).slice().reverse().map(g => `<tr><td>${new Date(Number(g.stopped_at||0)*1000).toLocaleString()}</td><td>${esc(g.symbol)}</td><td>${g.fills}</td>
            <td>${g.pnl_final ? money(g.final_pnl) : '<span style="color:#8b949e">đang tính…</span>'}</td><td style="font-size:10px">${esc(g.stop_reason||'')}</td></tr>`).join('');
        const total = (data.history || []).filter(g => g.pnl_final).reduce((a,g)=>a+Number(g.final_pnl||0),0);
        hist.innerHTML = rows ? `<b>Lịch sử grid</b> · tổng ${money(total)}<div style="overflow-x:auto"><table><tr><th>Dừng lúc</th><th>Coin</th><th>Khớp</th><th>Lời/lỗ ròng</th><th>Lý do</th></tr>${rows}</table></div>` : '';
    }
}
async function refreshGridBalance() {
    const r = await apiPost('/api/grid-copy/refresh-balance', {});
    toast(r.ok ? `Khả dụng $${Number(r.balance.available).toFixed(2)} · grid dùng được $${Number(r.balance.grid_cap).toFixed(2)}` : (r.error || 'Lỗi'), !!r.ok);
    await refresh();
}
async function saveGridSettings() {
    const v = id => Number(document.getElementById(id)?.value || 0);
    const r = await apiPost('/api/grid-copy/settings', {margin_usdt: v('grid-margin'), leverage: v('grid-lev'), stop_pct: v('grid-stop'), max_loss_usdt: v('grid-maxloss'),
        trailing: !!document.getElementById('grid-trailing')?.checked, trail_limit_pct: v('grid-trail-limit')});
    const el = document.getElementById('grid-settings-saved');
    if (el) { el.style.color = r.ok ? '#3fb950' : '#f85149'; el.textContent = r.ok ? '✓ Đã lưu' : ('Lỗi: ' + (r.error || '')); }
    if (r.ok && _gridData) { _gridData.settings = r.settings; await refresh(); }
}
async function startGridCopy(botId, sym, margin, lev) {
    const gs = (_gridData && _gridData.settings) || {};
    const body = {bot_id: botId, margin_usdt: margin, leverage: lev || gs.leverage, stop_pct: gs.stop_pct, max_loss_usdt: gs.max_loss_usdt,
        trailing: !!gs.trailing, trail_limit_pct: gs.trail_limit_pct};
    if (!confirm(`Chạy grid THẬT ${sym}: margin $${body.margin_usdt} × ${body.leverage}x, max lỗ $${body.max_loss_usdt}?`)) return;
    const r = await apiPost('/api/grid-copy/start', body);
    toast(r.ok ? `Đã chạy grid ${sym}: ${r.grids} lưới${r.reduced ? ' (giảm để đủ vốn)' : ''}, đặt ${r.placed} lệnh` : (r.error || 'Lỗi'), !!r.ok);
    await refresh();
}
async function stopGridCopy(sym) {
    if (!confirm(`Dừng grid ${sym}: hủy hết lệnh lưới và đóng vị thế MARKET?`)) return;
    const r = await apiPost('/api/grid-copy/stop', {symbol: sym});
    toast(r.ok ? `Đã dừng grid ${sym}` : (r.error || 'Lỗi'), !!r.ok);
    await refresh();
}
async function closeCopyTrade(id, sym) {
    if (!confirm(`Đóng lệnh copy ${sym} ngay bằng MARKET?`)) return;
    const r = await apiPost('/api/copy-trading/close', {id});
    toast(r.ok ? `Đã đóng ${sym}` : (r.error || 'Lỗi'), !!r.ok);
    await refresh();
}
async function scanCopyLeaders() {
    const r = await apiPost('/api/copy-trading/scan', {});
    toast(r.ok ? 'Đang cập nhật top trader & bot...' : (r.error || 'Lỗi'), !!r.ok);
}
async function toggleIntradayPaper() {
    const enabled = !_intradayPaperData.enabled;
    const r = await apiPost('/api/intraday-paper/toggle', {enabled});
    if (r.ok) toast(enabled ? 'Đã bật paper intraday — không đặt lệnh thật' : 'Đã tắt paper intraday', true);
    await refresh();
}
async function toggleIntradayReal() {
    const enabled = !_intradayPaperData.real_enabled;
    const r = await apiPost('/api/intraday-paper/real-toggle', {enabled});
    if (r.ok) toast(enabled ? '🔴 REAL đã bật — lệnh tiếp theo sẽ vào Binance' : 'Đã tắt REAL + toàn bộ theo dõi tín hiệu mới; SL/TP cũ vẫn giữ', true);
    else toast(r.error || 'Không thể đổi REAL mode', false);
    await refresh();
}
async function setIntradayPaperSettings() {
    const margin_usdt = Number(document.getElementById('intraday-paper-margin')?.value || 0);
    const leverage = Number(document.getElementById('intraday-paper-leverage')?.value || 0);
    if (!(margin_usdt >= 1 && margin_usdt <= 500 && leverage >= 1 && leverage <= 20)) {
        toast('Margin $1–500, leverage 1–20x', false); return;
    }
    const r = await apiPost('/api/intraday-paper/settings', {margin_usdt, leverage});
    if (r.ok) toast(`Paper: $${margin_usdt} × ${leverage}x (win rate không đổi)`, true);
    else toast(r.error || 'Không thể cập nhật', false);
    await refresh();
}
async function addIntradaySymbol() {
    let symbol = (document.getElementById('intraday-symbol')?.value || '').trim().toUpperCase();
    if (!symbol) { toast('Nhập coin', false); return; }
    if (!symbol.endsWith('USDT')) symbol += 'USDT';
    const r = await apiPost('/api/intraday-paper/symbol/add', {symbol});
    if (r.ok) { toast(`Đã thêm ${symbol} — REAL ON`, true); document.getElementById('intraday-symbol').value=''; }
    else toast(r.error || 'Không thể thêm coin', false);
    await refresh();
}
async function removeIntradaySymbol(symbol) {
    if (!confirm(`Xóa ${symbol} khỏi Intraday? REAL của coin này cũng tắt; vị thế đã mở giữ SL/TP.`)) return;
    const r = await apiPost('/api/intraday-paper/symbol/remove', {symbol});
    if (!r.ok) toast(r.error || 'Không thể xóa coin', false);
    await refresh();
}
async function setIntradayRealSymbol(symbol, enabled) {
    const r = await apiPost('/api/intraday-paper/real-symbol', {symbol, enabled});
    if (r.ok) toast(`${symbol}: REAL ${enabled?'ON':'OFF'}`, true);
    else toast(r.error || 'Coin chưa đủ điều kiện REAL', false);
    await refresh();
}
async function scanIntradayCandidates() {
    const r = await apiPost('/api/intraday-paper/auto-scan', {});
    if (r.ok) toast('Đã bắt đầu lọc top coin trong nền', true);
    else toast(r.error || 'Không thể chạy bộ lọc', false);
    await refresh();
}
async function resetIntradayPaper() {
    if (!confirm('Xóa toàn bộ lịch sử lệnh giấy?')) return;
    const r = await apiPost('/api/intraday-paper/reset', {});
    if (!r.ok) toast(r.error || 'Không thể xóa', false);
    await refresh();
}
async function toggleCrossSectional() {
    const enabled = !_crossSectionalData.enabled;
    const r = await apiPost('/api/cross-sectional/toggle', {enabled});
    toast(r.ok ? (enabled ? 'Đã bật theo dõi Cross-Sectional' : 'Đã tắt theo dõi Cross-Sectional') : (r.error || 'Không thể đổi trạng thái'), !!r.ok);
    await refresh();
}
async function toggleCrossSectionalReal() {
    const enabled = !_crossSectionalData.real_enabled;
    if (enabled && !confirm('Bật REAL Cross-Sectional? Lệnh tiếp theo có thể vào Binance. 20x có rủi ro thanh lý rất cao.')) return;
    const r = await apiPost('/api/cross-sectional/real-toggle', {enabled});
    toast(r.ok ? (enabled ? '🔴 Cross-Sectional REAL đã bật' : 'Cross-Sectional REAL đã tắt') : (r.error || 'Không thể đổi REAL mode'), !!r.ok);
    await refresh();
}
async function setCrossSectionalSettings() {
    const margin_usdt = Number(document.getElementById('cross-sectional-margin')?.value || 0);
    const leverage = Number(document.getElementById('cross-sectional-leverage')?.value || 0);
    const protection_enabled = !!document.getElementById('cross-sectional-protection')?.checked;
    if (!(margin_usdt > 0 && margin_usdt <= 500 && leverage >= 1 && leverage <= 20 && Number.isInteger(leverage))) {
        toast('Margin > $0 đến $500, leverage nguyên 1–20x', false); return;
    }
    const r = await apiPost('/api/cross-sectional/settings', {margin_usdt, leverage, protection_enabled});
    toast(r.ok ? `Cross-Sectional: $${margin_usdt} × ${leverage}x` : (r.error || 'Không thể cập nhật'), !!r.ok);
    await refresh();
}

let _protectedPendingCoins = [];

function renderProtectedPendingCoins(coins) {
    _protectedPendingCoins = Array.isArray(coins) ? coins : [];
    const root = document.getElementById('protected-pending-coins');
    if (!root) return;
    root.replaceChildren();
    if (_protectedPendingCoins.length === 0) {
        const empty = document.createElement('span');
        empty.style.cssText = 'font-size:11px;color:#f85149';
        empty.textContent = 'Chưa có coin bảo vệ';
        root.appendChild(empty);
        return;
    }
    _protectedPendingCoins.forEach(symbol => {
        const tag = document.createElement('span');
        tag.style.cssText = 'display:inline-flex;align-items:center;gap:4px;background:#2d2208;border:1px solid #6e550d;border-radius:12px;padding:3px 7px;color:#e3b341;font-size:10px;font-weight:700';
        const label = document.createElement('span');
        label.textContent = symbol;
        const remove = document.createElement('button');
        remove.type = 'button';
        remove.textContent = '×';
        remove.title = `Bỏ bảo vệ ${symbol}`;
        remove.style.cssText = 'background:none;border:0;color:#f85149;cursor:pointer;padding:0;font-size:14px;line-height:10px';
        remove.addEventListener('click', () => removeProtectedPendingCoin(symbol));
        tag.append(label, remove);
        root.appendChild(tag);
    });
}

async function fetchProtectedPendingCoins() {
    try {
        const response = await fetch('/api/protected-pending-coins');
        const data = await response.json();
        if (data.ok) renderProtectedPendingCoins(data.coins);
    } catch (e) {}
}

async function addProtectedPendingCoin() {
    const input = document.getElementById('protected-order-coin-input');
    const symbol = (input?.value || '').trim().toUpperCase();
    if (!symbol) { toast('Nhập coin cần bảo vệ', false); return; }
    const result = await apiPost('/api/protected-pending-coins/add', {symbol});
    if (result.ok) {
        input.value = '';
        delete _savedInputs['protected-order-coin-input'];
        renderProtectedPendingCoins(result.coins);
    }
}

async function removeProtectedPendingCoin(symbol) {
    if (!confirm(`Bỏ bảo vệ pending order của ${symbol}?`)) return;
    const result = await apiPost('/api/protected-pending-coins/remove', {symbol});
    if (result.ok) renderProtectedPendingCoins(result.coins);
}

async function addCoin() {
    const inp = document.getElementById('add-coin-input');
    let sym = inp.value.trim().toUpperCase();
    if (!sym) return;
    if (!sym.endsWith('USDT')) sym += 'USDT';
    const r = await apiPost('/api/coins/add', {symbol: sym});
    if (r.ok) { inp.value = ''; delete _savedInputs['add-coin-input']; }
    refresh();
}
async function removeCoin(sym) { await apiPost('/api/coins/remove', {symbol: sym}); refresh(); }
async function placeOrder() {
    const sym = document.getElementById('order-symbol').value;
    const side = document.getElementById('order-side').value;
    const usdt = parseFloat(document.getElementById('order-usdt').value);
    const sl = parseFloat(document.getElementById('order-sl').value) || 0;
    const tp = parseFloat(document.getElementById('order-tp').value) || 0;
    const lev = parseInt(document.getElementById('order-lev').value) || 10;
    if (!sym || !side || !usdt || usdt <= 0) { toast('Fill all fields', false); return; }
    await apiPost('/api/order', {symbol: sym, side: side, usdt: usdt, sl: sl, tp: tp, leverage: lev});
    refresh();
}
async function updateSettings() {
    const maxUsdt = parseFloat(document.getElementById('set-max-usdt').value);
    const lev = parseInt(document.getElementById('set-leverage').value);
    const maxPos = parseInt(document.getElementById('set-max-positions').value);
    if (!maxUsdt || maxUsdt <= 0 || !lev || lev < 1 || !maxPos || maxPos < 1) { toast('Invalid', false); return; }
    await apiPost('/api/settings', {max_order_usdt: maxUsdt, leverage: lev, max_open_positions: maxPos});
    refresh();
}
async function closePosition(sym) {
    if (!confirm('Close position ' + sym + '?')) return;
    await apiPost('/api/close', {symbol: sym});
    refresh();
}
async function runAI() {
    toast('AI Analysis started... (2-5 min per coin)');
    await apiPost('/api/ai/run');
    refresh();
}
async function cancelOrder(sym, orderId) {
    if (!confirm('Cancel order?')) return;
    await apiPost('/api/cancel_order', {symbol: sym, order_id: orderId});
    refresh();
}
async function autoSetSlTp(sym) {
    toast('Setting SL/TP for ' + sym + '...');
    const r = await apiPost('/api/auto_sltp', {symbol: sym});
    if (r && r.msg) toast(r.msg, r.ok);
    refresh();
}
async function autoSetSlTpAll() {
    toast('Setting SL/TP for ALL positions...');
    const r = await apiPost('/api/auto_sltp', {symbol: 'ALL'});
    if (r && r.msg) toast(r.msg, r.ok);
    refresh();
}

// ── TradingAgents AI Analysis ─────────────────────────────────────────────
const _taAnalysts = ['market', 'news', 'social', 'fundamentals'];
let _taActiveAnalysts = new Set(['market', 'news', 'social']);
let _taPolling = null;

// Model presets theo provider
const _taModelPresets = {
    'openrouter':  { deep: 'nvidia/nemotron-3-ultra-550b-a55b:free', quick: 'openai/gpt-oss-20b:free' },
    'groq':        { deep: 'llama-3.3-70b-versatile',                quick: 'llama-3.1-8b-instant' },
    'google':      { deep: 'gemini-2.0-flash',                       quick: 'gemini-2.0-flash' },
    'deepseek':    { deep: 'deepseek-v4-pro',                        quick: 'deepseek-v4-flash' },
    'openai':      { deep: 'gpt-4o',                                 quick: 'gpt-4o-mini' },
    'anthropic':   { deep: 'claude-opus-4-5',                        quick: 'claude-haiku-4-5' },
    'ollama':      { deep: 'llama3.2',                               quick: 'llama3.2' },
};

function taUpdateModels(provider) {
    const preset = _taModelPresets[provider] || { deep: '', quick: '' };
    document.getElementById('ta-deep-model').value  = preset.deep;
    document.getElementById('ta-quick-model').value = preset.quick;
}

// Per-slot model presets (quick model cho analyst/researcher, deep cho manager)
const _taSlotModels = {
    'deepseek':    { analyst: 'deepseek-v4-flash',      researcher: 'deepseek-v4-flash',      manager: 'deepseek-v4-pro' },
    'groq':        { analyst: 'openai/gpt-oss-20b',     researcher: 'openai/gpt-oss-20b',    manager: 'openai/gpt-oss-20b' },
    'google':      { analyst: 'gemini-3.6-flash',       researcher: 'gemini-3.6-flash',       manager: 'gemini-3.6-flash' },
    'openai':      { analyst: 'gpt-4o-mini',            researcher: 'gpt-4o-mini',            manager: 'gpt-4o' },
    'anthropic':   { analyst: 'claude-haiku-4-5',       researcher: 'claude-haiku-4-5',       manager: 'claude-sonnet-4-5' },
    'openrouter':  { analyst: 'openai/gpt-oss-20b:free',researcher: 'openai/gpt-oss-20b:free',manager: 'nvidia/nemotron-3-ultra-550b-a55b:free' },
};

function taUpdateSlotModel(slot, provider) {
    const presets = _taSlotModels[provider] || {};
    const modelEl = document.getElementById('ta-model-' + slot);
    if (modelEl && presets[slot]) modelEl.value = presets[slot];
}

function taToggleAnalyst(key) {
    if (_taActiveAnalysts.has(key)) {
        if (_taActiveAnalysts.size > 1) _taActiveAnalysts.delete(key);
        else { toast('Phải chọn ít nhất 1 analyst', false); return; }
    } else {
        _taActiveAnalysts.add(key);
    }
    document.querySelectorAll('.ta-analyst-chip').forEach(el => {
        el.classList.toggle('active', _taActiveAnalysts.has(el.dataset.key));
    });
}

function _taRatingClass(rating) {
    if (!rating) return '';
    const r = rating.toLowerCase();
    if (r.includes('buy') || r.includes('overweight')) return 'ta-rating-buy';
    if (r.includes('sell') || r.includes('underweight')) return 'ta-rating-sell';
    return 'ta-rating-hold';
}

function _taRatingIcon(rating) {
    if (!rating) return '⬜';
    const r = rating.toLowerCase();
    if (r.includes('buy')) return '🟢';
    if (r.includes('overweight')) return '🔼';
    if (r.includes('sell')) return '🔴';
    if (r.includes('underweight')) return '🔽';
    return '🟡';
}

async function taAnalyze() {
    const ticker = document.getElementById('ta-ticker').value.trim().toUpperCase() || 'BTC-USD';
    const dateEl = document.getElementById('ta-date');
    const date   = dateEl && dateEl.value ? dateEl.value : new Date().toISOString().slice(0,10);
    const analysts  = [..._taActiveAnalysts];

    // Multi-provider slots
    const analystProv  = document.getElementById('ta-prov-analyst')?.value    || 'deepseek';
    const analystModel = document.getElementById('ta-model-analyst')?.value   || 'deepseek-v4-flash';
    const resProv      = document.getElementById('ta-prov-researcher')?.value || 'groq';
    const resModel     = document.getElementById('ta-model-researcher')?.value|| 'llama-3.3-70b-versatile';
    const mgrProv      = document.getElementById('ta-prov-manager')?.value    || 'google';
    const mgrModel     = document.getElementById('ta-model-manager')?.value   || 'gemini-2.0-flash';

    const resultEl = document.getElementById('ta-result');
    resultEl.innerHTML = `<div class="ta-progress"><span class="ta-spinner"></span>Đang phân tích <b>${ticker}</b> ngày <b>${date}</b>...<br><span style="font-size:10px;color:#484f58">Analyst: ${analystProv}/${analystModel} · Researcher: ${resProv}/${resModel} · Manager: ${mgrProv}/${mgrModel}</span></div>`;

    const r = await apiPost('/api/ta/analyze', {
        ticker, date, analysts,
        multi_provider: {
            analyst:    { provider: analystProv, model: analystModel },
            researcher: { provider: resProv,     model: resModel },
            manager:    { provider: mgrProv,     model: mgrModel },
        },
    });
    if (!r || !r.ok) {
        resultEl.innerHTML = `<div style="color:#f85149">❌ ${r?.msg || 'Lỗi không xác định'}</div>`;
        return;
    }

    // bắt đầu poll status
    if (_taPolling) clearInterval(_taPolling);
    _taPolling = setInterval(async () => {
        try {
            const s = await fetch('/api/ta/status');
            const sd = await s.json();
            if (!sd.running) {
                clearInterval(_taPolling);
                _taPolling = null;
                _taShowResult(sd.last_result);
            } else {
                const elapsed = sd.elapsed_sec || 0;
                const mins = Math.floor(elapsed / 60);
                const secs = elapsed % 60;
                const timeStr = mins > 0 ? `${mins}m${secs}s` : `${secs}s`;
                const log = (sd.agent_log || []).slice(-4).join('<br>');
                resultEl.innerHTML = `
                    <div class="ta-progress">
                        <span class="ta-spinner"></span>
                        <span style="color:#58a6ff;font-weight:700">${sd.step || 'Đang chạy...'}</span>
                        <span style="color:#484f58;font-size:10px;margin-left:8px">⏱ ${timeStr}</span>
                    </div>
                    ${log ? `<div style="font-size:10px;color:#484f58;margin-top:6px;font-family:monospace;line-height:1.6">${log}</div>` : ''}`;
            }
        } catch(e) {}
    }, 3000);
}

function _taShowResult(res) {
    const el = document.getElementById('ta-result');
    if (!el) return;
    if (!res) { el.innerHTML = `<div style="color:#8b949e">Chưa có kết quả</div>`; return; }

    if (res.error) {
        el.innerHTML = `<div style="color:#f85149">❌ ${res.error}</div>`; return;
    }

    const ratingClass = _taRatingClass(res.rating);
    const ratingIcon  = _taRatingIcon(res.rating);

    let html = `<div class="ta-field">
        <div class="lbl">Phán quyết</div>
        <div class="${ratingClass}">${ratingIcon} ${res.rating || '—'}</div>
    </div>`;

    if (res.entry_price) html += `<div class="ta-field">
        <div class="lbl">Entry Price</div>
        <div class="val" style="color:#58a6ff;font-size:15px;font-weight:700">$${Number(res.entry_price).toLocaleString('en-US',{minimumFractionDigits:2,maximumFractionDigits:4})}</div>
    </div>`;

    if (res.stop_loss) html += `<div class="ta-field">
        <div class="lbl">Stop Loss</div>
        <div class="val" style="color:#f85149">$${Number(res.stop_loss).toLocaleString('en-US',{minimumFractionDigits:2,maximumFractionDigits:4})}</div>
    </div>`;

    if (res.price_target) html += `<div class="ta-field">
        <div class="lbl">Price Target</div>
        <div class="val" style="color:#3fb950">$${Number(res.price_target).toLocaleString('en-US',{minimumFractionDigits:2,maximumFractionDigits:4})}</div>
    </div>`;

    if (res.position_sizing) html += `<div class="ta-field">
        <div class="lbl">Position Sizing</div>
        <div class="val">${res.position_sizing}</div>
    </div>`;

    if (res.executive_summary) html += `<div class="ta-field">
        <div class="lbl">Tóm tắt</div>
        <div class="val" style="color:#c9d1d9">${res.executive_summary}</div>
    </div>`;

    if (res.investment_thesis) html += `<div class="ta-field" style="margin-top:8px;padding-top:8px;border-top:1px solid #21262d">
        <div class="lbl">Luận điểm</div>
        <div class="val" style="color:#8b949e;font-size:12px">${res.investment_thesis}</div>
    </div>`;

    if (res.time_horizon) html += `<div class="ta-field">
        <div class="lbl">Time Horizon</div>
        <div class="val">${res.time_horizon}</div>
    </div>`;

    if (res.ticker && res.date) html += `<div style="margin-top:10px;font-size:10px;color:#484f58">
        Phân tích: ${res.ticker} · ${res.date} · Analysts: ${(res.analysts||[]).join(', ')}
    </div>`;

    el.innerHTML = `<div class="ta-result">${html}</div>`;
}

async function taCheckLastResult() {
    try {
        const s = await fetch('/api/ta/status');
        const sd = await s.json();
        if (sd.running) {
            document.getElementById('ta-result').innerHTML =
                `<div class="ta-progress"><span class="ta-spinner"></span>${sd.step || 'Đang phân tích...'}</div>`;
            if (!_taPolling) {
                _taPolling = setInterval(async () => {
                    try {
                        const s2 = await fetch('/api/ta/status');
                        const sd2 = await s2.json();
                        if (!sd2.running) { clearInterval(_taPolling); _taPolling = null; _taShowResult(sd2.last_result); }
                        else {
                            const p = document.getElementById('ta-result');
                            if (p) p.innerHTML = `<div class="ta-progress"><span class="ta-spinner"></span>${sd2.step || '...'}</div>`;
                        }
                    } catch(e) {}
                }, 3000);
            }
        } else if (sd.last_result) {
            _taShowResult(sd.last_result);
        }
    } catch(e) {}
}

function _maxLossNoteHtml(d) {
                    const val = Number(d.max_loss_value || 20);
                    // Recalculated on every 5s refresh from the live config
                    // (USD/order, Leverage, Max Positions) and account equity.
                    const usd = Number((d.settings||{}).max_order_usdt || 0);
                    const lev = Number((d.settings||{}).leverage || 0);
                    const maxPos = Number((d.settings||{}).max_open_positions || 0);
                    const equity = Number(d.margin_balance || d.wallet_balance || 0);
                    const notional = usd * lev;
                    if (!(notional > 0)) return '';
                    // Cap 1 — liquidation. Distance ≈ 100/lev − maintenance
                    // margin. Bot alts use 1.5–5% MMR (BTC/ETH 0.4%), so assume
                    // 2% and keep 1.5% for MARKET slippage before liquidation.
                    const MMR = 2.0, SLIP = 1.5, TYPICAL_SL = 1.8;
                    const liqPct = Math.max(0.5, 100 / lev - MMR);
                    const liqUsd = notional * liqPct / 100;
                    const liqCap = notional * Math.max(0.5, liqPct - SLIP) / 100;
                    // Cap 2 — account risk. Professional desks risk 1–2% of
                    // equity per trade; a backstop above the SL allows ≤3%.
                    const eqCap = equity > 0 ? equity * 0.03 : liqCap;
                    const floor = notional * TYPICAL_SL / 100;   // median bot SL loss
                    const rec = Math.max(floor, Math.min(liqCap, eqCap));
                    const low = floor, high = Math.max(floor, Math.min(liqCap, equity > 0 ? equity * 0.05 : liqCap));
                    const move = val / notional * 100;
                    const overLiq = move >= liqPct;
                    const verdict = overLiq ? 'quá cao: vị thế bị THANH LÝ trước khi Max Loss kịp cắt'
                                  : val > high ? 'cao: lỗ quá lớn so với tài khoản hoặc sát thanh lý'
                                  : val < low ? 'thấp: cắt trước cả SL thường'
                                  : 'hợp lý';
                    const tone = overLiq ? '#f85149' : (val < low || val > high) ? '#d29922' : '#3fb950';
                    const pct = (x) => equity > 0 ? (x / equity * 100).toFixed(1) + '%' : '—';
                    const slRisk = floor;
                    const slTone = equity > 0 && slRisk / equity > 0.02 ? '#d29922' : '#3fb950';
                    const totalMargin = maxPos * usd;
                    const marginTone = equity > 0 && totalMargin / equity > 0.5 ? '#d29922' : '#3fb950';
                    const tooBig = equity > 0 && floor > equity * 0.03;
                    return `<div style="flex-basis:100%;font-size:10px;color:#8b949e;margin-top:4px;line-height:1.55">
                      📏 Lệnh bot = $${usd} × ${lev}x = <b>$${notional.toFixed(0)}</b> · vốn (Margin Equity) <b>$${equity.toFixed(0)}</b> · thanh lý khi giá chạy ngược ~${liqPct.toFixed(1)}% (≈ -$${liqUsd.toFixed(0)}).<br>
                      Max Loss $${val} = giá chạy ngược <b>${move.toFixed(2)}%</b> = ${pct(val)} vốn
                      → <span style="color:${tone}">${verdict}</span>.<br>
                      👉 Nên đặt: <b style="color:#3fb950">$${rec.toFixed(1)}</b> · khoảng an toàn $${low.toFixed(1)}–$${high.toFixed(1)}
                      (trên SL thường, dưới thanh lý, ≤3–5% vốn).<br>
                      📊 Chuẩn quản lý vốn: rủi ro 1–2% vốn/lệnh ·
                      lệnh dính SL thường mất ~$${slRisk.toFixed(1)} = <span style="color:${slTone}">${pct(slRisk)} vốn</span> ·
                      ${maxPos} lệnh × $${usd} margin = $${totalMargin.toFixed(0)} = <span style="color:${marginTone}">${pct(totalMargin)} vốn</span> (nên ≤50%).
                      ${tooBig ? '<br><span style="color:#f85149">⚠ Lệnh quá lớn so với vốn: giảm USD/order hoặc Leverage.</span>' : ''}<br>
                      Max Loss dùng chung cho lệnh tay: lệnh tay to (vd $1,890) với $${val} → giá chạy ngược ${(val/1890*100).toFixed(2)}% là cắt. Lệnh tay nên đặt SL riêng.
                    </div>`;
}

function renderDashboard(d) {
    // Bot status
    const running = d.running;
    document.getElementById('bot-status').innerHTML = running
        ? '<span class="dot dot-green"></span> Running'
        : '<span class="dot dot-red"></span> Paused';

    let html = '';

    // ── Quick SHORT/LONG — bấm 1 nút vào ngay ──
    // Control Panel
    html += `<div class="section"><h2>&#x2699; Controls</h2>
        <div class="control-row">
            <button id="toggle-bot-btn" class="btn ${running ? 'btn-red' : 'btn-green'}" onclick="toggleBot()">
                ${running ? '&#x23F8; Pause Bot' : '&#x25B6; Start Bot'}
            </button>
            <button class="btn btn-blue" style="display:none">&#x1F9E0; Run AI Analysis</button>
            <span id="scan-info" style="color:#8b949e;font-size:12px">Scan #${d.scan_no} | Last: ${d.last_scan}</span>
        </div>
        <div class="control-row" style="margin-top:8px;align-items:center;gap:8px;flex-wrap:wrap">
            <label style="font-size:12px;color:#8b949e;display:flex;align-items:center;gap:6px;cursor:pointer">
                <input type="checkbox" id="toggle-orphan" ${d.auto_cancel_orphan ? 'checked' : ''}
                    onchange="toggleOrphan(this.checked)"
                    style="width:14px;height:14px;cursor:pointer">
                <span>&#x1F9F9; Tự động huỷ lệnh entry chờ không có vị thế</span>
            </label>
            <button class="btn btn-red btn-sm" onclick="cancelAllPending()" style="margin-left:8px">
                &#x1F5D1; Huỷ tất cả lệnh chờ ngay
            </button>
        </div>
        <div class="control-row" style="margin-top:8px;align-items:center;gap:8px;flex-wrap:wrap">
            <span style="font-size:12px;color:#d29922">&#x1F6E1; Coin bảo vệ pending order:</span>
            <input id="protected-order-coin-input" placeholder="VD: ADA hoặc ADAUSDT"
                   onkeydown="if(event.key==='Enter') addProtectedPendingCoin()"
                   style="width:155px;background:#0d1117;border:1px solid #30363d;border-radius:5px;padding:5px 7px;color:#c9d1d9;font-size:11px">
            <button class="btn btn-green btn-sm" onclick="addProtectedPendingCoin()">+ Bảo vệ</button>
            <div id="protected-pending-coins" style="display:flex;gap:5px;flex-wrap:wrap;align-items:center">
                <span style="font-size:11px;color:#484f58">Đang tải...</span>
            </div>
            <div style="width:100%;font-size:10px;color:#6e7681">
                Bot không tự hủy order của các coin này khi restart, cleanup hoặc review 4h. Nút hủy từng order vẫn hoạt động.
            </div>
        </div>
        <div class="control-row" style="margin-top:8px;align-items:center;gap:8px;flex-wrap:wrap">
            <span style="font-size:12px;color:#8b949e">&#x1F504; Reversal Monitor:</span>
            ${(() => {
                const en  = d.reversal_monitor_enabled;
                const al  = d.reversal_alert_only;
                const mode = !en ? 'off' : (al ? 'alert' : 'auto');
                return `
                <button class="btn btn-sm ${mode==='auto'  ? 'btn-green' : ''}" onclick="toggleReversalMonitor('auto')"
                        style="${mode==='auto'  ? '' : 'background:#21262d;color:#8b949e'}">&#x2705; Tự đóng</button>
                <button class="btn btn-sm ${mode==='alert' ? 'btn-blue'  : ''}" onclick="toggleReversalMonitor('alert')"
                        style="${mode==='alert' ? '' : 'background:#21262d;color:#8b949e'}">&#x1F514; Chỉ alert</button>
                <button class="btn btn-sm ${mode==='off'   ? 'btn-red'   : ''}" onclick="toggleReversalMonitor('off')"
                        style="${mode==='off'   ? '' : 'background:#21262d;color:#8b949e'}">&#x23F8; Tắt</button>
                <span style="font-size:11px;color:${mode==='auto'?'#3fb950':mode==='alert'?'#58a6ff':'#f85149'}">
                    ${mode==='auto'?'Đang tự chốt lời khi đảo chiều':mode==='alert'?'Chỉ gửi alert':'Đã tắt'}
                </span>
                <span style="font-size:10px;color:#484f58;margin-left:8px">Floor≤</span>
                <input id="pump-rev-floor" type="number" min="0" max="5" step="0.1" value="${d.pump_reversal_floor_pct??0.3}"
                       style="width:40px;font-size:11px;background:#060d14;border:1px solid #1a2a3d;border-radius:4px;padding:2px 4px;color:#d29922;text-align:center">
                <span style="font-size:10px;color:#484f58">%</span>
                <button class="btn btn-sm" onclick="setPumpReversalConfig()" style="font-size:10px;padding:2px 6px;background:#0d2a1a;color:#3fb950;border:1px solid #1a4a2a">Set</button>`;
            })()}
        </div>
        <div class="control-row" style="margin-top:8px;align-items:center;gap:8px;flex-wrap:wrap">
            <span style="font-size:12px;color:#8b949e">&#x1F6E1; Scan Protector:</span>
            ${(() => {
                const en = d.scan_protect_enabled !== false;
                return `
                <button class="btn btn-sm ${en ? 'btn-green' : ''}" onclick="toggleScanProtector(true)"
                        style="${en ? '' : 'background:#21262d;color:#8b949e'}">&#x2705; Bật</button>
                <button class="btn btn-sm ${!en ? 'btn-red' : ''}" onclick="toggleScanProtector(false)"
                        style="${!en ? '' : 'background:#21262d;color:#8b949e'}">&#x23F8; Tắt</button>
                <span style="font-size:11px;color:${en?'#3fb950':'#f85149'}">
                    ${en?'Đang chốt lời sớm khi lệnh scan đảo chiều':'Đã tắt'}
                </span>`;
            })()}
        </div>
        <div class="control-row" style="margin-top:8px;align-items:center;gap:8px;flex-wrap:wrap">
            <span style="font-size:12px;color:#8b949e">&#x1F512; Profit Lock:</span>
            ${(() => {
                const en = d.profit_lock_enabled !== false;
                return `
                <button class="btn btn-sm ${en ? 'btn-green' : ''}" onclick="toggleProfitLock(true)"
                        style="${en ? '' : 'background:#21262d;color:#8b949e'}">&#x2705; Bật</button>
                <button class="btn btn-sm ${!en ? 'btn-red' : ''}" onclick="toggleProfitLock(false)"
                        style="${!en ? '' : 'background:#21262d;color:#8b949e'}">&#x23F8; Tắt</button>
                <span style="font-size:11px;color:${en?'#3fb950':'#f85149'}">
                    ${en?'Đang tự chốt lời khi coin bay mạnh mà TP xa':'Đã tắt'}
                </span>`;
            })()}
        </div>
        <div class="control-row">
            <span>&#x1F4C8; Trailing Lock:</span>
            ${(() => {
                const en = d.trailing_lock_enabled !== false;
                return `
                <button class="btn btn-sm ${en ? 'btn-green' : ''}" onclick="toggleTrailingLock(true)"
                        style="${en ? '' : 'background:#21262d;color:#8b949e'}">&#x2705; Bật</button>
                <button class="btn btn-sm ${!en ? 'btn-red' : ''}" onclick="toggleTrailingLock(false)"
                        style="${!en ? '' : 'background:#21262d;color:#8b949e'}">&#x23F8; Tắt</button>
                <span style="font-size:11px;color:${en?'#3fb950':'#f85149'}">
                    ${en?'Dời SL lên lock lãi khi gần TP':'Đã tắt'}
                </span>`;
            })()}
        </div>
        <div class="control-row">
            <span>&#x1F6A8; Max Loss:</span>
            ${(() => {
                const en = d.max_loss_enabled !== false;
                const val = d.max_loss_value || 20;
                return `
                <button class="btn btn-sm ${en ? 'btn-green' : ''}" onclick="toggleMaxLoss(true)"
                        style="${en ? '' : 'background:#21262d;color:#8b949e'}">&#x2705; Bật</button>
                <button class="btn btn-sm ${!en ? 'btn-red' : ''}" onclick="toggleMaxLoss(false)"
                        style="${!en ? '' : 'background:#21262d;color:#8b949e'}">&#x23F8; Tắt</button>
                <input id="max-loss-input" type="number" value="${val}" min="1" max="100" step="1"
                       style="width:60px;background:#161b22;border:1px solid #30363d;border-radius:4px;padding:2px 6px;color:#e6edf3;font-size:12px;margin-left:6px">
                <button class="btn btn-sm" onclick="setMaxLoss()" style="margin-left:4px;font-size:11px">Set $</button>
                <span style="font-size:11px;color:${en?'#f85149':'#8b949e'}">
                    ${en?'Tự đóng khi lỗ > $'+val:'Đã tắt'}
                </span>
                <div id="max-loss-note" style="flex-basis:100%">${_maxLossNoteHtml(d)}</div>`;
            })()}
        </div>
        <div class="control-row">
            <span>&#x1F4C8; Peak Profit Trailing:</span>
            ${(() => {
                const en = d.breakeven_exit_enabled !== false;
                const pumpSecs = d.breakeven_pump_hold_seconds ?? 180;
                const scanSecs = d.breakeven_scan_hold_seconds ?? 300;
                const pumpPeak = d.breakeven_pump_peak_pct ?? 3.0;
                const scanPeak = d.breakeven_scan_peak_pct ?? 2.0;
                const pumpFloor = d.breakeven_pump_pnl_floor ?? 1.0;
                const scanFloor = d.breakeven_scan_pnl_floor ?? 0.7;
                const revConfirm = d.breakeven_reversal_confirm ?? 2;
                return `
                <button class="btn btn-sm ${en ? 'btn-green' : ''}" onclick="toggleBreakevenExit(true)"
                        style="${en ? '' : 'background:#21262d;color:#8b949e'}">&#x2705; Bật</button>
                <button class="btn btn-sm ${!en ? 'btn-red' : ''}" onclick="toggleBreakevenExit(false)"
                        style="${!en ? '' : 'background:#21262d;color:#8b949e'}">&#x23F8; Tắt</button>
                <span style="font-size:11px;color:#484f58;margin-left:6px">Pump</span>
                <input id="breakeven-pump-hold" type="number" min="0" max="3600" value="${pumpSecs}"
                       style="width:40px;font-size:11px;background:#060d14;border:1px solid #1a2a3d;border-radius:4px;padding:2px 4px;color:#f85149;text-align:center"
                       title="Giây chờ sau khi vào lệnh pump">
                <span style="font-size:11px;color:#484f58">s Scan</span>
                <input id="breakeven-scan-hold" type="number" min="0" max="3600" value="${scanSecs}"
                       style="width:40px;font-size:11px;background:#060d14;border:1px solid #1a2a3d;border-radius:4px;padding:2px 4px;color:#58a6ff;text-align:center"
                       title="Giây chờ sau khi vào lệnh scan/armed">
                <span style="font-size:11px;color:#484f58">s</span>
                <button class="btn btn-sm" onclick="setBreakevenHold()" style="font-size:10px;padding:2px 6px;background:#0d1a2d;color:#58a6ff;border:1px solid #1a3a5a">Set</button>
                <br style="margin:4px 0">
                <span style="font-size:10px;color:#484f58">Peak Pump≥</span>
                <input id="be-pump-peak" type="number" min="0.5" max="20" step="0.5" value="${pumpPeak}"
                       style="width:36px;font-size:11px;background:#060d14;border:1px solid #1a2a3d;border-radius:4px;padding:2px 4px;color:#f85149;text-align:center">
                <span style="font-size:10px;color:#484f58">% Floor≤</span>
                <input id="be-pump-floor" type="number" min="0" max="10" step="0.1" value="${pumpFloor}"
                       style="width:36px;font-size:11px;background:#060d14;border:1px solid #1a2a3d;border-radius:4px;padding:2px 4px;color:#f85149;text-align:center">
                <span style="font-size:10px;color:#484f58">% | Peak Scan≥</span>
                <input id="be-scan-peak" type="number" min="0.5" max="20" step="0.5" value="${scanPeak}"
                       style="width:36px;font-size:11px;background:#060d14;border:1px solid #1a2a3d;border-radius:4px;padding:2px 4px;color:#58a6ff;text-align:center">
                <span style="font-size:10px;color:#484f58">% Floor≤</span>
                <input id="be-scan-floor" type="number" min="0" max="10" step="0.1" value="${scanFloor}"
                       style="width:36px;font-size:11px;background:#060d14;border:1px solid #1a2a3d;border-radius:4px;padding:2px 4px;color:#58a6ff;text-align:center">
                <span style="font-size:10px;color:#484f58">% Rev×</span>
                <input id="be-rev-confirm" type="number" min="1" max="5" value="${revConfirm}"
                       style="width:30px;font-size:11px;background:#060d14;border:1px solid #1a2a3d;border-radius:4px;padding:2px 4px;color:#d29922;text-align:center">
                <button class="btn btn-sm" onclick="setBreakevenAdvanced()" style="font-size:10px;padding:2px 6px;background:#1a1400;color:#d29922;border:1px solid #3a2a00">Set</button>
                <span style="font-size:11px;color:${en?'#3fb950':'#8b949e'}">
                    ${en?'Peak Profit Trailing':'Đã tắt'}
                </span>`;
            })()}
        </div>
        <div class="control-row">
            <span>&#x1F4CA; MFE Scan Exit:</span>
            ${(() => {
                const en2 = d.mfe_scan_enabled !== false;
                const pct = Math.round((d.mfe_retrace_pct || 0.40) * 100);
                return `
                <button class="btn btn-sm ${en2 ? 'btn-green' : ''}" onclick="toggleMfeScan(true)"
                        style="${en2 ? '' : 'background:#21262d;color:#8b949e'}">&#x2705; Bật</button>
                <button class="btn btn-sm ${!en2 ? 'btn-red' : ''}" onclick="toggleMfeScan(false)"
                        style="${!en2 ? '' : 'background:#21262d;color:#8b949e'}">&#x23F8; Tắt</button>
                <span style="font-size:11px;color:${en2?'#3fb950':'#8b949e'}">
                    ${en2?'Chốt lời scan/quick/app khi hồi '+pct+'% từ đỉnh':'Đã tắt'}
                </span>`;
            })()}
        </div>
        <div class="control-row">
            <span>&#x1F3AF; Entry Offset:</span>
            ${(() => {
                const eo = d.entry_offset_enabled === true;
                const pct = ((d.entry_offset_pct || 0.003) * 100).toFixed(1);
                return `
                <button class="btn btn-sm ${eo ? 'btn-green' : ''}" onclick="toggleEntryOffset(true)"
                        style="${eo ? '' : 'background:#21262d;color:#8b949e'}">&#x2705; Bật</button>
                <button class="btn btn-sm ${!eo ? 'btn-red' : ''}" onclick="toggleEntryOffset(false)"
                        style="${!eo ? '' : 'background:#21262d;color:#8b949e'}">&#x23F8; Tắt</button>
                <input id="entry-offset-pct" type="number" min="0.1" max="5.0" step="0.1" value="${pct}"
                       style="width:44px;font-size:11px;background:#060d14;border:1px solid #1a2a3d;border-radius:4px;padding:2px 4px;color:#d29922;text-align:center">
                <span style="font-size:11px;color:#484f58">%</span>
                <button class="btn btn-sm" onclick="setEntryOffset()" style="font-size:10px;padding:2px 6px;background:#1a1400;color:#d29922;border:1px solid #3a2a00">Set</button>
                <span style="font-size:11px;color:${eo?'#d29922':'#8b949e'}">
                    ${eo?'LONG −'+pct+'% | SHORT +'+pct+'%':'Đã tắt — vào đúng giá liq'}
                </span>`;
            })()}
        </div>
        <div class="control-row">
            <span>&#x23F0; Armed TTL:</span>
            ${(() => {
                const ttlSecs = d.armed_entry_ttl_secs || 3600;
                const ttlMins = Math.round(ttlSecs / 60);
                return `
                <input id="armed-ttl-mins" type="number" min="10" max="480" step="10" value="${ttlMins}"
                       style="width:50px;font-size:11px;background:#060d14;border:1px solid #1a2a3d;border-radius:4px;padding:2px 4px;color:#3fb950;text-align:center"
                       title="Thời gian hết hạn armed entry (phút)">
                <span style="font-size:11px;color:#484f58">phút</span>
                <button class="btn btn-sm" onclick="setArmedTTL()" style="font-size:10px;padding:2px 6px;background:#0d1a0d;color:#3fb950;border:1px solid #1a3a1a">Set</button>
                <span style="font-size:11px;color:#3fb950">Coin armed xóa sau ${ttlMins} phút</span>`;
            })()}
        </div>
        <div class="control-row">
            <span>&#x1F4B0; Profit Lock:</span>            ${(() => {
                const en = d.profit_lock_enabled !== false;
                const pumpEn = d.profit_lock_apply_pump === true;
                const minPct = (d.profit_lock_min_pct || 2.0).toFixed(1);
                const highPct = (d.profit_lock_high_pct || 15.0).toFixed(1);
                const speedPct = (d.profit_lock_speed_pct || 1.5).toFixed(1);
                return `
                <button class="btn btn-sm ${en ? 'btn-green' : ''}" onclick="toggleProfitLock(true)"
                        style="${en ? '' : 'background:#21262d;color:#8b949e'}">&#x2705; Bật</button>
                <button class="btn btn-sm ${!en ? 'btn-red' : ''}" onclick="toggleProfitLock(false)"
                        style="${!en ? '' : 'background:#21262d;color:#8b949e'}">&#x23F8; Tắt</button>
                <label style="display:inline-flex;align-items:center;gap:4px;margin-left:8px;font-size:11px;color:${pumpEn?'#f0883e':'#8b949e'};cursor:pointer"
                       title="Bật riêng Auto Profit Lock cho lệnh pump. Tắt để pump chỉ dùng SL/TP riêng.">
                  <input type="checkbox" ${pumpEn?'checked':''} onchange="togglePumpProfitLock(this.checked)">
                  Pump
                </label>
                <span style="font-size:11px;color:#484f58;margin-left:6px">Min</span>
                <input id="profit-lock-min" type="number" min="0.5" max="50" step="0.5" value="${minPct}"
                       style="width:44px;font-size:11px;background:#060d14;border:1px solid #1a2a3d;border-radius:4px;padding:2px 4px;color:#58a6ff;text-align:center"
                       title="Lời tối thiểu (%) để bắt đầu theo dõi dump/pump">
                <span style="font-size:11px;color:#484f58">% High</span>
                <input id="profit-lock-high" type="number" min="5" max="100" step="1" value="${highPct}"
                       style="width:40px;font-size:11px;background:#060d14;border:1px solid #1a2a3d;border-radius:4px;padding:2px 4px;color:#f85149;text-align:center"
                       title="Lời cao (%) → chốt ngay không cần check tốc độ">
                <span style="font-size:11px;color:#484f58">% Speed</span>
                <input id="profit-lock-speed" type="number" min="0.1" max="10" step="0.1" value="${speedPct}"
                       style="width:44px;font-size:11px;background:#060d14;border:1px solid #1a2a3d;border-radius:4px;padding:2px 4px;color:#d29922;text-align:center"
                       title="Tốc độ giá (%) thay đổi trong 1s → coi là dump/pump mạnh">
                <span style="font-size:11px;color:#484f58">%/s</span>
                <button class="btn btn-sm" onclick="setProfitLock()" style="font-size:10px;padding:2px 6px;background:#1a1400;color:#58a6ff;border:1px solid #1a3a5a">Set</button>
                <span style="font-size:11px;color:${en?'#58a6ff':'#8b949e'}">
                    ${en?'Min:'+minPct+'% High:'+highPct+'% Speed:'+speedPct+'%/s':'Đã tắt'}
                </span>`;
            })()}
        </div>
    </div>`;

    // ── TRADINGVIEW CHART ────────────────────────────────────
    // Chart render vào div cố định bên ngoài, không reload theo dashboard
    if (!_chartInitialized) {
        _chartInitialized = true;
        setTimeout(() => initTVChart(d.watchlist || []), 100);
    }

    // ── PUMP RADAR SECTION ──────────────────────────────────
    html += `<div class="section" style="padding:0;border-color:#3d1a1a">
      <div id="pump-radar-root" style="padding:16px">
        <div style="text-align:center;padding:24px;color:#484f58">
          <div style="font-size:28px;margin-bottom:6px">📡</div>
          <div>Đang tải Pump Radar...</div>
        </div>
      </div>
    </div>`;

    // ── PUMP NHẸ RADAR SECTION ───────────────────────────────
    html += `<div class="section" style="padding:0;border-color:#1a2a3d">
      <div id="pump-nhe-root" style="padding:16px">
        <div style="text-align:center;padding:24px;color:#484f58">
          <div style="font-size:24px;margin-bottom:6px">🔵</div>
          <div>Đang tải Pump Nhẹ Radar...</div>
        </div>
      </div>
    </div>`;

    // ── TRADINGAGENTS AI ANALYSIS SECTION ──────────────────────
    html += `<div class="section" style="padding:0;border-color:#1a3a5a">
      <div class="ta-wrap" id="ta-root">
        <div class="ta-header">
          <div class="ta-dot"></div>
          <span style="color:#58a6ff;font-size:14px;font-weight:700;letter-spacing:2px">&#x1F9E0; TRADINGAGENTS AI ANALYSIS</span>
          <span style="color:#1a3a5a;font-size:11px">Multi-agent · Multi-provider</span>
        </div>

        <!-- Row 1: ticker / date / analyze -->
        <div class="ta-form">
          <input id="ta-ticker" placeholder="BTC-USD / ETH-USD / NVDA" value="BTC-USD"
                 style="width:160px;background:#0d1117;border:1px solid #1a3a5a;color:#58a6ff;font-weight:700;letter-spacing:1px">
          <input id="ta-date" type="date" value="${new Date().toISOString().slice(0,10)}"
                 style="background:#0d1117;border:1px solid #1a3a5a;color:#c9d1d9">
          <button onclick="taAnalyze()"
                  style="background:linear-gradient(135deg,#1f6feb,#388bfd);color:#fff;border:none;border-radius:6px;
                         padding:8px 18px;font-size:13px;font-weight:700;cursor:pointer;letter-spacing:1px">
            &#x1F50D; Phân tích
          </button>
        </div>

        <!-- Multi-provider grid: 3 slots -->
        <div style="margin:8px 0 6px;font-size:11px;color:#388bfd;font-weight:700;letter-spacing:1px">
          &#x26A1; MULTI-PROVIDER ROUTING — tránh rate limit
        </div>
        <div style="display:grid;grid-template-columns:1fr 1fr 1fr;gap:6px;margin-bottom:10px">

          <!-- Slot 1: Analysts -->
          <div style="background:#0d1117;border:1px solid #1a3a5a;border-radius:6px;padding:6px 8px">
            <div style="font-size:10px;color:#388bfd;font-weight:700;margin-bottom:4px">
              &#x1F4CA; ANALYSTS <span style="color:#484f58;font-weight:400">(4 calls)</span>
            </div>
            <div style="font-size:9px;color:#484f58;margin-bottom:3px">market · social · news · fundamentals</div>
            <select id="ta-prov-analyst" onchange="taUpdateSlotModel('analyst',this.value)"
                    style="width:100%;background:#161b22;border:1px solid #21262d;color:#c9d1d9;font-size:11px;border-radius:3px;padding:2px 4px;margin-bottom:3px">
              <option value="google">Google (Free)</option>
              <option value="groq">Groq (Free)</option>
              <option value="deepseek">DeepSeek</option>
              <option value="openai">OpenAI</option>
              <option value="anthropic">Anthropic</option>
              <option value="openrouter">OpenRouter</option>
            </select>
            <input id="ta-model-analyst" placeholder="model" value="gemini-3.6-flash"
                   style="width:100%;background:#161b22;border:1px solid #21262d;color:#8b949e;font-size:10px;border-radius:3px;padding:2px 4px;box-sizing:border-box">
          </div>

          <!-- Slot 2: Researchers -->
          <div style="background:#0d1117;border:1px solid #1a3a5a;border-radius:6px;padding:6px 8px">
            <div style="font-size:10px;color:#f0883e;font-weight:700;margin-bottom:4px">
              &#x1F50D; RESEARCHERS <span style="color:#484f58;font-weight:400">(6 calls)</span>
            </div>
            <div style="font-size:9px;color:#484f58;margin-bottom:3px">bull · bear · trader · risk×3</div>
            <select id="ta-prov-researcher" onchange="taUpdateSlotModel('researcher',this.value)"
                    style="width:100%;background:#161b22;border:1px solid #21262d;color:#c9d1d9;font-size:11px;border-radius:3px;padding:2px 4px;margin-bottom:3px">
              <option value="google">Google (Free)</option>
              <option value="groq">Groq (Free)</option>
              <option value="deepseek">DeepSeek</option>
              <option value="openai">OpenAI</option>
              <option value="anthropic">Anthropic</option>
              <option value="openrouter">OpenRouter</option>
            </select>
            <input id="ta-model-researcher" placeholder="model" value="gemini-3.6-flash"
                   style="width:100%;background:#161b22;border:1px solid #21262d;color:#8b949e;font-size:10px;border-radius:3px;padding:2px 4px;box-sizing:border-box">
          </div>

          <!-- Slot 3: Managers -->
          <div style="background:#0d1117;border:1px solid #1a3a5a;border-radius:6px;padding:6px 8px">
            <div style="font-size:10px;color:#3fb950;font-weight:700;margin-bottom:4px">
              &#x1F9E0; MANAGERS <span style="color:#484f58;font-weight:400">(2 calls)</span>
            </div>
            <div style="font-size:9px;color:#484f58;margin-bottom:3px">research mgr · portfolio mgr</div>
            <select id="ta-prov-manager" onchange="taUpdateSlotModel('manager',this.value)"
                    style="width:100%;background:#161b22;border:1px solid #21262d;color:#c9d1d9;font-size:11px;border-radius:3px;padding:2px 4px;margin-bottom:3px">
              <option value="google">Google (Free)</option>
              <option value="groq">Groq (Free)</option>
              <option value="deepseek">DeepSeek</option>
              <option value="openai">OpenAI</option>
              <option value="anthropic">Anthropic</option>
              <option value="openrouter">OpenRouter</option>
            </select>
            <input id="ta-model-manager" placeholder="model" value="gemini-3.6-flash"
                   style="width:100%;background:#161b22;border:1px solid #21262d;color:#8b949e;font-size:10px;border-radius:3px;padding:2px 4px;box-sizing:border-box">
          </div>
        </div>

        <!-- Analysts selector -->
        <div style="margin-bottom:10px">
          <span style="font-size:11px;color:#484f58;margin-right:4px">Analysts:</span>
          <span class="ta-analyst-chip active" data-key="market" onclick="taToggleAnalyst('market')">&#x1F4C8; Market</span>
          <span class="ta-analyst-chip active" data-key="news"   onclick="taToggleAnalyst('news')">&#x1F4F0; News</span>
          <span class="ta-analyst-chip active" data-key="social" onclick="taToggleAnalyst('social')">&#x1F4AC; Social</span>
          <span class="ta-analyst-chip" data-key="fundamentals" onclick="taToggleAnalyst('fundamentals')">&#x1F4CA; Fundamentals</span>
        </div>

        <div id="ta-result" style="color:#484f58;font-size:12px;padding:10px 0">
          Mỗi slot dùng provider khác nhau → tránh rate limit. Mỗi lần chạy 3–10 phút.
        </div>
      </div>
    </div>`;

    // Watchlist Management
    html += `<div class="section"><h2>&#x1F4CB; Watchlist (${d.watchlist.length} coins)</h2>
        <div class="control-row">
            <input id="add-coin-input" placeholder="e.g. XRPUSDT" style="width:140px" onkeydown="if(event.key==='Enter')addCoin()">
            <button class="btn btn-blue btn-sm" onclick="addCoin()">+ Add</button>
        </div>
        <div style="display:flex;flex-wrap:wrap;gap:6px;margin-top:8px">`;
    d.watchlist.forEach(sym => {
        const name = sym.replace('USDT','');
        html += `<div class="coin-tag">${name} <span class="remove" onclick="removeCoin('${sym}')">x</span></div>`;
    });
    html += `</div></div>`;

    // Manual Order
    html += `<div class="section"><h2>&#x1F4B0; Manual Order</h2>
        <div class="control-row">
            <select id="order-symbol">`;
    d.watchlist.forEach(sym => { html += `<option value="${sym}">${sym.replace('USDT','')}</option>`; });
    html += `</select>
            <select id="order-side">
                <option value="LONG">LONG</option>
                <option value="SHORT">SHORT</option>
            </select>
            <input id="order-usdt" type="number" placeholder="Margin $" value="${d.settings.max_order_usdt}" style="width:80px">
            <input id="order-lev" type="number" placeholder="Lev" value="${d.settings.leverage}" style="width:55px">
        </div>
        <div class="control-row">
            <input id="order-sl" type="number" placeholder="SL price (optional)" style="width:150px" step="any">
            <input id="order-tp" type="number" placeholder="TP price (optional)" style="width:150px" step="any">
            <button class="btn btn-green" onclick="placeOrder()">Place Order</button>
        </div>
    </div>`;

    // Bot Settings
    html += `<div class="section"><h2>&#x2699; Bot Settings</h2>
        <div class="control-row">
            <label style="font-size:12px;color:#8b949e">USD/order:</label>
            <input id="set-max-usdt" type="number" value="${d.settings.max_order_usdt}" style="width:80px" step="any">
            <label style="font-size:12px;color:#8b949e">Leverage:</label>
            <input id="set-leverage" type="number" value="${d.settings.leverage}" style="width:55px">
            <label style="font-size:12px;color:#8b949e">Max Positions:</label>
            <input id="set-max-positions" type="number" value="${d.settings.max_open_positions || 6}" style="width:55px" min="1" max="20">
            <button class="btn btn-blue btn-sm" onclick="updateSettings()">Save</button>
            <span style="font-size:11px;color:#8b949e">Bot dùng giá trị này khi tự động vào lệnh</span>
        </div>
    </div>`;

    // Canonical Binance financial cards. Legacy is shown only as an explicit
    // temporary fallback while the first durable ledger snapshot is building.
    const ledgerOk = d.financial_source === 'binance';
    const syncState = d.syncing ? 'Syncing' : (d.stale ? 'Stale' : 'Fresh');
    const syncColor = !ledgerOk || d.stale ? '#d29922' : '#3fb950';
    const syncedLabel = d.synced_at ? new Date(d.synced_at).toLocaleString('vi-VN') : 'chưa sync';
    const financialWarning = (d.financial_warnings || []).join(' · ');
    html += `<div class="stats">
        <div class="card"><div class="label">Wallet</div><div id="stat-wallet" class="value blue">${fmtUsd(d.wallet_balance)}</div></div>
        <div class="card"><div class="label">Available</div><div id="stat-available" class="value blue">${fmtUsd(d.available_balance)}</div></div>
        <div class="card"><div class="label">Margin Equity</div><div id="stat-margin" class="value blue">${fmtUsd(d.margin_balance)}</div></div>
        <div class="card"><div class="label">Today Net</div><div id="stat-today-pnl" class="value ${pnlColor(d.today_net_pnl)}">${fmtUsd(d.today_net_pnl)}</div></div>
        <div class="card"><div class="label">Period Net</div><div id="stat-period-pnl" class="value ${pnlColor(d.period_net_pnl)}">${fmtUsd(d.period_net_pnl)}</div></div>
        <div class="card"><div class="label">Unrealized</div><div id="stat-unrealized" class="value ${pnlColor(d.unrealized)}">${fmtUsd(d.unrealized)}</div></div>
        <div class="card"><div class="label">Win Rate</div><div id="stat-winrate" class="value">${fmt(d.win_rate,0)}%</div></div>
        <div class="card"><div class="label">Closed Trades</div><div id="stat-trades" class="value">${d.closed_cycles}</div></div>
    </div>
    <div id="ledger-detail" class="section" style="padding:10px 14px;margin-top:-8px;font-size:11px;display:flex;gap:14px;flex-wrap:wrap;align-items:center">
        <span>Gross <b id="ledger-gross" class="${pnlColor(d.gross)}">${fmtUsd(d.gross)}</b></span>
        <span>Fees <b id="ledger-fees" class="red">-${fmtUsd(Math.abs(d.commission))}</b></span>
        <span>Funding <b id="ledger-funding" class="${pnlColor(d.funding)}">${fmtUsd(d.funding)}</b></span>
        <span>Transfers <b id="ledger-transfer" class="${pnlColor(d.transfer)}">${fmtUsd(d.transfer)}</b></span>
        <span id="ledger-sync" style="color:${syncColor}">${ledgerOk ? 'Binance ledger' : '⚠ LEGACY FALLBACK'} · ${syncState} · ${syncedLabel}${d.window_start ? ' · từ '+new Date(d.window_start).toLocaleDateString('vi-VN') : ''}${financialWarning ? ' · ⚠ '+financialWarning : ''}</span>
    </div>
    <div id="pnl-stats-section" style="margin-top:8px"><div style="color:#8b949e;font-size:13px">Đang tải PnL...</div></div>`;

    // Market News: macro calendar is cache-only and sits above the existing RSS feed.
    html += `<div class="section" id="news-section">
        <h2>&#x1F4F0; Tin Tức Thị Trường</h2>
        <div class="macro-cal">
          <div class="macro-cal-head">
            <span class="macro-cal-title">&#x1F4C5; Lịch vĩ mô sắp công bố</span>
            <span id="macro-calendar-updated" class="macro-cal-status"></span>
            <span style="flex:1"></span>
            <button onclick="refreshMacroCalendar()" id="macro-calendar-refresh-btn"
                    style="background:#0d1117;border:1px solid #30363d;color:#8b949e;border-radius:6px;padding:3px 10px;font-size:10px;cursor:pointer;font-family:inherit">
              &#x21BB; Cập nhật lịch
            </button>
          </div>
          <div id="macro-calendar-filters" class="news-filters"></div>
          <div class="macro-meta" style="margin:-3px 0 9px">&#x23F0; Telegram nhắc trước <b>1 giờ</b> (tin HIGH) · Tỷ lệ dự đoán là giá cược sống, tự đổi mỗi 15 phút · Actual kiểm tra mỗi phút quanh giờ ra tin · Nguồn lịch chính thức:
            <a class="macro-source" href="https://www.bls.gov/schedule/news_release/bls.ics" target="_blank" rel="noopener noreferrer">BLS</a> ·
            <a class="macro-source" href="https://www.bea.gov/news/schedule" target="_blank" rel="noopener noreferrer">BEA</a> ·
            <a class="macro-source" href="https://www.federalreserve.gov/monetarypolicy/fomccalendars.htm" target="_blank" rel="noopener noreferrer">Federal Reserve</a> ·
            <a class="macro-source" href="https://www.dol.gov/ui/data.pdf" target="_blank" rel="noopener noreferrer">DOL</a> ·
            <a class="macro-source" href="https://www.ismworld.org/supply-management-news-and-reports/reports/rob-report-calendar/" target="_blank" rel="noopener noreferrer">ISM</a> ·
            <a class="macro-source" href="https://www.census.gov/economic-indicators/calendar-listview.html" target="_blank" rel="noopener noreferrer">Census</a>
          </div>
          <div id="macro-calendar-list"><div style="color:#8b949e;font-size:12px">Đang tải lịch vĩ mô...</div></div>
        </div>
    </div>`;

    // Auto Liquidity Zone Orders — only user-selected symbols.
    html += `<div class="section" id="auto-liq-zone-section">
        <h2>💧 Auto Liquidity Zone Orders <span style="font-size:10px;color:#6e7681;font-weight:400">12h · Binance OI · khung 12h/mark ±4% · threshold 0.27</span></h2>
        <div style="font-size:10px;color:#d29922;margin-bottom:8px">⚠ Ước tính gần cách Coinglass hiển thị: bucket giá 0.05%, lọc vạch yếu bằng ngưỡng 0.27; SHORT lấy vùng cao nhất và LONG lấy vùng thấp nhất trong khung hiển thị 12h. Không phải dữ liệu thật của Coinglass.</div>
        <div class="control-row">
          <input id="alq-symbol" placeholder="BTC hoặc BTCUSDT" style="width:145px" onkeydown="if(event.key==='Enter')addAutoLiqZone()">
          <select id="alq-side"><option value="LONG">🟢 LONG · vùng dưới</option><option value="SHORT">🔴 SHORT · vùng trên</option></select>
          <select id="alq-interval"><option value="300">Cập nhật 5 phút</option><option value="900" selected>Cập nhật 15 phút</option><option value="3600">Cập nhật 1 giờ</option></select>
          <button class="btn btn-blue btn-sm" onclick="addAutoLiqZone()">+ Thêm coin</button>
          <button class="btn btn-gray btn-sm" onclick="refreshAutoLiqZone()">↻ Cập nhật ngay</button>
        </div>
        <div id="alq-summary" style="font-size:10px;color:#8b949e;margin:7px 0"></div>
        <div id="alq-list"><div style="font-size:11px;color:#6e7681">Chưa thêm coin.</div></div>
    </div>`;

    // Paper-only futures intraday monitor — never submits an exchange order.
    html += `<div class="section" id="intraday-paper-section">
        <h2>⚡ Futures Intraday <span id="intraday-mode-label" style="font-size:10px;color:#d29922;font-weight:400">REAL TẮT</span></h2>
        <div style="font-size:10px;color:#8b949e;margin-bottom:8px">
          Coin đã chọn · M5 · biên 13:00–14:00 UTC · phá biên rồi chờ retest theo trend 4h · SL mép đối diện · TP 2R · giữ tối đa 2h.<br>
          Chỉ chạy REAL, không còn lệnh nháp. <b>Bật REAL</b> = đặt lệnh thật cho MỌI coin đang theo dõi (trừ coin bấm REAL OFF). PASS/FAIL backtest chỉ để tham khảo.<br>
          Backtest 1 năm sau phí, vốn $100, $10 margin ×5, capacity theo config: train +9.33%, PF 1.152, DD 8.78%; OOS +4.36%, 144 lệnh, win 45.83%, PF 1.170, DD 4.32%, 3/4 tháng dương.<br>
          REAL vào lệnh cho TẤT CẢ coin đang theo dõi (tắt từng coin bằng nút REAL OFF). PASS/FAIL chỉ là kết quả backtest để tham khảo, không chặn lệnh. Kết quả lịch sử không đảm bảo tương lai.
        </div>
        <div id="intraday-live-status" style="font-size:12px;font-weight:700;padding:7px 10px;border-radius:6px;margin:6px 0;background:#161b22;color:#d29922">Đang tải trạng thái REAL...</div>
        <div class="control-row">
          <button id="intraday-paper-toggle" class="btn btn-gray btn-sm" style="display:none" onclick="toggleIntradayPaper()">Bật theo dõi giấy</button>
          <button id="intraday-real-toggle" class="btn btn-red btn-sm" onclick="toggleIntradayReal()">Bật REAL</button>
          <label style="font-size:11px;color:#8b949e">Margin $</label>
          <input id="intraday-paper-margin" type="number" min="1" max="500" step="1" value="10" style="width:62px;background:#161b22;border:1px solid #30363d;border-radius:4px;padding:3px;color:#e6edf3">
          <label style="font-size:11px;color:#8b949e">Leverage</label>
          <input id="intraday-paper-leverage" type="number" min="1" max="20" step="1" value="5" style="width:52px;background:#161b22;border:1px solid #30363d;border-radius:4px;padding:3px;color:#e6edf3">
          <button class="btn btn-blue btn-sm" onclick="setIntradayPaperSettings()">Set</button>
          
          <span id="intraday-paper-summary" style="font-size:11px;color:#8b949e"></span>
        </div>
        <div id="intraday-paper-risk" style="font-size:10px;color:#8b949e;margin:5px 0"></div>
        <div class="control-row" style="margin-top:5px">
          <input id="intraday-symbol" placeholder="LINK hoặc LINKUSDT" style="width:145px" onkeydown="if(event.key==='Enter')addIntradaySymbol()">
          <button class="btn btn-blue btn-sm" onclick="addIntradaySymbol()">+ Thêm theo dõi</button>
          <button class="btn btn-gray btn-sm" onclick="scanIntradayCandidates()">🔍 Quét & tự lọc top coin</button>
          <span id="intraday-selector-status" style="font-size:10px;color:#8b949e"></span>
        </div>
        <div id="intraday-candidates" style="font-size:10px;margin:5px 0"></div>
        <div id="intraday-paper-list" style="margin-top:8px"><span style="color:#6e7681;font-size:11px">Đang tải...</span></div>
    </div>`;
    html += `<div class="section" id="funding-fade-section">
        <h2>💸 Funding Fade <span style="font-size:10px;color:#d29922;font-weight:400">CHỈ THEO DÕI · không đặt lệnh thật</span></h2>
        <div style="font-size:10px;color:#8b949e;margin-bottom:6px">
          Funding ≥ +0.15% (hoặc ≤ −0.15%) 2 kỳ liên tiếp → chờ nến 1h quay đầu ngược phe đông (tối đa 12h) → vào giá open nến kế. TP 3% · SL 10% · giữ tối đa 48h · phí 0.08%/chiều + funding thật.
          Backtest 01–11/2026 (118 coin): thắng 72% / 75%, TB +0.25% / +0.37% mỗi lệnh. Chạy theo dõi 2–3 tuần rồi mới quyết định REAL.
        </div>
        <div id="funding-fade-content" style="font-size:11px;color:#8b949e">Đang tải...</div>
    </div>`;
    html += `<div class="section" id="cross-sectional-section">
        <h2>↕ Cross-Sectional 8H <span id="cross-sectional-mode" style="font-size:10px;color:#d29922;font-weight:400">TẮT · REAL TẮT</span></h2>
        <div style="font-size:10px;color:#8b949e;margin-bottom:7px">
          Mỗi 8 giờ xếp hạng 15 altcoin theo lợi suất 1H chuẩn hóa ATR14. Chỉ LONG coin mạnh nhất khi BTC trên EMA72 đang tăng, hoặc SHORT coin yếu nhất khi BTC dưới EMA72 đang giảm; giữ tối đa 8 giờ.<br>
          <b style="color:#f85149">Cảnh báo:</b> chỉ giai đoạn OOS lịch sử dương, train âm; không bảo đảm tương lai. <b style="color:#f85149">20x có rủi ro rất cao.</b>
        </div>
        <div class="control-row">
          <button id="cross-sectional-toggle" class="btn btn-green btn-sm" style="display:none" onclick="toggleCrossSectional()">Bật theo dõi</button>
          <button id="cross-sectional-real-toggle" class="btn btn-gray btn-sm" onclick="toggleCrossSectionalReal()">Bật REAL</button>
          <label style="font-size:11px;color:#8b949e">Margin $</label>
          <input id="cross-sectional-margin" type="number" min="0.01" max="500" step="0.01" value="10" style="width:70px;background:#161b22;border:1px solid #30363d;border-radius:4px;padding:3px;color:#e6edf3">
          <label style="font-size:11px;color:#8b949e">Leverage</label>
          <input id="cross-sectional-leverage" type="number" min="1" max="20" step="1" value="1" style="width:52px;background:#161b22;border:1px solid #30363d;border-radius:4px;padding:3px;color:#e6edf3">
          <label style="font-size:11px;color:#c9d1d9;display:inline-flex;align-items:center;gap:4px"><input id="cross-sectional-protection" type="checkbox"> Dùng Profit Protection + Trailing SL</label>
          <button class="btn btn-blue btn-sm" onclick="setCrossSectionalSettings()">Lưu</button>
        </div>
        <div id="cross-sectional-content" style="margin-top:7px"><span style="color:#6e7681;font-size:11px">Đang tải...</span></div>
    </div>`;
    html += `<div class="section" id="liq-analysis-section">
        <h2>🔎 Phân tích vùng thanh lý (12h / 24h)</h2>
        <div style="font-size:10px;color:#8b949e;margin-bottom:6px">Nhập coin → hiện các vùng thanh lý ước tính phía trên (short bị thanh lý → giá hay bị hút lên quét) và phía dưới. Cùng cách tính Auto Liquidity Zone (Binance OI, ngưỡng 0.27). <b>Chỉ để xem, không đặt lệnh.</b> Đây là ước tính, không phải đỉnh chắc chắn: pump mạnh có thể quét qua và chạy tiếp.</div>
        <div style="display:flex;gap:6px;align-items:center">
          <input id="liqa-symbol" placeholder="PORTAL hoặc PORTALUSDT" style="width:170px" onkeydown="if(event.key==='Enter')runLiqAnalysis()">
          <button class="btn btn-blue btn-sm" onclick="runLiqAnalysis()">Phân tích</button>
          <span id="liqa-status" style="font-size:10px;color:#8b949e"></span>
        </div>
        <div id="liqa-result" style="margin-top:8px"></div>
    </div>`;
    html += `<div class="section" id="risk-alert-section">
        <h2>🛡 Cảnh báo rủi ro / kỷ luật (Telegram)</h2>
        <div id="risk-alert-panel"></div>
    </div>`;
    html += `<div class="section" id="copy-trading-section">
        <h2>👥 Copy Trader Binance <span id="copy-mode-label" style="font-size:10px;color:#d29922;font-weight:400">TẮT</span></h2>
        <div style="font-size:10px;color:#8b949e;margin-bottom:6px">
          Mỗi ngày tự cập nhật top trader theo <b>lời/lỗ của người copy (180 ngày)</b>. PASS = công khai vị thế, chạy ≥90 ngày, MDD ≤30%, người copy đang lời, ≥20 người copy.
          Bấm <b>Copy</b> để bot vào lệnh theo khi trader <b>mở lệnh mới</b> (lệnh cũ của trader bỏ qua), tự đóng khi trader đóng, luôn đặt SL trên Binance.
          Các monitor bảo vệ lời/Max Loss hiện có vẫn áp dụng. Lời quá khứ không đảm bảo tương lai.
        </div>
        <div id="copy-live-status" style="font-size:12px;font-weight:700;padding:7px 10px;border-radius:6px;margin:6px 0;background:#161b22;color:#d29922">Đang tải...</div>
        <div style="display:flex;gap:6px;flex-wrap:wrap;align-items:center;font-size:11px">
          <button id="copy-toggle" class="btn btn-red btn-sm" onclick="toggleCopyTrading()">Bật Copy REAL</button>
          Margin $<input id="copy-margin" type="number" min="1" max="500" step="1" value="2" style="width:52px;background:#161b22;border:1px solid #30363d;border-radius:4px;padding:3px;color:#e6edf3">
          Lev tối đa <input id="copy-lev" type="number" min="1" max="50" step="1" value="5" style="width:44px;background:#161b22;border:1px solid #30363d;border-radius:4px;padding:3px;color:#e6edf3">
          SL % <input id="copy-sl" type="number" min="0.5" max="10" step="0.5" value="3" style="width:48px;background:#161b22;border:1px solid #30363d;border-radius:4px;padding:3px;color:#e6edf3">
          Số lệnh <input id="copy-max" type="number" min="1" max="10" step="1" value="3" style="width:40px;background:#161b22;border:1px solid #30363d;border-radius:4px;padding:3px;color:#e6edf3">
          <button class="btn btn-blue btn-sm" onclick="saveCopySettings()">Set</button>
          <button class="btn btn-gray btn-sm" onclick="scanCopyLeaders()">🔍 Cập nhật top ngay</button>
          <span id="copy-scan-status" style="font-size:10px;color:#8b949e"></span>
        </div>
        <div id="copy-stats" style="margin-top:8px"></div>
        <div id="copy-open" style="margin-top:8px"></div>
        <div id="copy-history" style="margin-top:8px;font-size:11px"></div>
        <div id="copy-leaders" style="margin-top:8px;font-size:11px"></div>
        <div id="grid-copy-panel" style="margin-top:10px"></div>
        <div id="copy-bots" style="margin-top:8px;font-size:11px"></div>
        <div id="copy-events" style="margin-top:8px;font-size:10px;color:#8b949e"></div>
    </div>`;

    // Open Positions
    html += `<div class="section"><h2>&#x1F4CC; Open Positions</h2>
        <button class="btn btn-green btn-sm" onclick="autoSetSlTpAll()" style="margin-bottom:8px">&#x1F6E1; Auto Set SL/TP ALL</button>
        <table>
        <tr><th>Coin</th><th>Side</th><th>Entry</th><th>Mark</th><th>PnL</th><th>%</th><th>Lev</th><th></th></tr>
        <tbody id="positions-body">`;
    if (d.open_positions && d.open_positions.length > 0) {
        d.open_positions.forEach(p => {
            const tierBadge = ppTierBadgeHtml(d.pp_state && d.pp_state[p.symbol]);
            html += `<tr><td><b>${p.symbol.replace('USDT','')}</b> ${tierBadge}</td><td>${sideHtml(p.side)}</td>
                <td>${fmtUsd(p.entry)}</td><td>${fmtUsd(p.mark)}</td>
                <td class="${pnlColor(p.pnl)}"><b>${fmtUsd(p.pnl)}</b></td>
                <td class="${pnlColor(p.pct)}">${fmt(p.pct,1)}%</td><td>${p.lev}x</td>
                <td><button class="btn btn-green btn-sm" onclick="autoSetSlTp('${p.symbol}')" title="Auto SL/TP">&#x1F6E1;</button>
                <button class="btn btn-red btn-sm" onclick="closePosition('${p.symbol}')">Close</button></td></tr>`;
        });
    } else {
        html += `<tr><td colspan="8" style="color:#484f58;text-align:center;padding:12px">Không có lệnh mở</td></tr>`;
    }
    html += `</tbody></table></div>`;

    // Pending Orders (lệnh chờ khớp)
    if (d.pending_orders && d.pending_orders.length > 0) {
        html += `<div class="section"><h2>&#x23F3; Pending Orders (${d.pending_orders.length})</h2><table>
            <tr><th>Coin</th><th>Side</th><th>Type</th><th>Price</th><th>Qty</th><th></th></tr>`;
        d.pending_orders.forEach(o => {
            const name = o.symbol.replace('USDT','');
            const pStr = o.price >= 1000 ? fmtUsd(o.price) : '$'+fmt(o.price, o.price>=1?3:5);
            const sideClass = o.side === 'BUY' ? 'green' : 'red';
            const isAutoLiq = String(o.client_order_id || '').startsWith('alqz_');
            html += `<tr>
                <td><b>${name}</b>${isAutoLiq?' <span style="color:#58a6ff;font-size:9px">AUTO LIQ</span>':''}</td>
                <td class="${sideClass}">${o.side}</td>
                <td>${o.type}</td>
                <td>${pStr}</td>
                <td>${o.qty}</td>
                <td>${isAutoLiq?'<span style="color:#6e7681;font-size:9px">quản lý ở Auto Liq</span>':`<button class="btn btn-red btn-sm" onclick="cancelOrder('${o.symbol}','${o.order_id}')">Cancel</button>`}</td>
            </tr>`;
        });
        html += `</table></div>`;
    }

    // ── TV CHART PLACEHOLDER (Open Positions nằm trên, chart nằm dưới) ──
    html += `<div id="tv-chart-placeholder"></div>`;

    // Signal candidates table
    if (d.candidates && d.candidates.length > 0) {
        html += `<div class="section"><table><tr><th>Coin</th><th>Signal</th><th>Score</th><th>Now</th><th>Entry Target</th><th>RSI</th><th>Reason</th></tr>`;
        d.candidates.forEach(c => {
            const filled = Math.round(c.score / 10);
            const bar = '&#x2588;'.repeat(filled) + '&#x2591;'.repeat(10 - filled);
            const pStr = c.price >= 1000 ? fmtUsd(c.price) : '$' + fmt(c.price, c.price >= 1 ? 3 : 5);
            const targets = (d.entry_targets || {})[c.symbol] || {};
            let entryStr = '-';
            if (c.signal === 'LONG' && targets.long_entry) {
                const ep = targets.long_entry >= 1000 ? fmtUsd(targets.long_entry) : '$'+fmt(targets.long_entry, targets.long_entry>=1?2:5);
                entryStr = `<span style="color:#3fb950">${ep}</span>`;
            } else if (c.signal === 'SHORT' && targets.short_entry) {
                const ep = targets.short_entry >= 1000 ? fmtUsd(targets.short_entry) : '$'+fmt(targets.short_entry, targets.short_entry>=1?2:5);
                entryStr = `<span style="color:#f85149">${ep}</span>`;
            }
            html += `<tr>
                <td><b>${c.symbol.replace('USDT','')}</b></td>
                <td>${sideHtml(c.signal)}</td>
                <td>${bar} <b>${fmt(c.score,0)}%</b></td>
                <td>${pStr}</td>
                <td><b>${entryStr}</b></td>
                <td>${fmt(c.rsi,0)}</td>
                <td style="font-size:11px;color:#8b949e;max-width:200px;overflow:hidden;text-overflow:ellipsis">${c.reason}</td>
            </tr>`;
        });
        html += `</table></div>`;
    }

    // ── PHỄU LỌC SCAN — coin đã quét nhưng chưa đủ điều kiện ──
    // Trước đây coin bị loại là mất hẳn khỏi web: khi siết gate thì bảng
    // trắng trơn, không biết bot có quét hay không, coin chết ở đâu.
    const rej = d.scan_rejected || [];
    if (rej.length > 0) {
        const byStage = {};
        rej.forEach(r => { byStage[r.stage] = (byStage[r.stage] || 0) + 1; });
        const stageInfo = {
            'TREND':      ['#8b949e', 'Trend 4H/1H chưa rõ'],
            'REGIME':     ['#a371f7', 'Sideway / chaos'],
            '15m':        ['#d29922', '15m chưa có entry'],
            'VOLUME':     ['#db6d28', 'Volume chưa xác nhận'],
            'LOCATION':   ['#58a6ff', 'Sát kháng cự / hỗ trợ'],
            'PENDING':    ['#3fb950', 'Chờ khớp đa khung'],
            'CONFLUENCE': ['#f85149', 'Chưa đủ tín hiệu'],
            'EDGE':       ['#f85149', 'Chưa vượt trội chiều ngược'],
        };
        const nPass = (d.candidates || []).length;
        html += `<div class="section" style="border-color:#21262d">
          <b style="font-size:12px;color:#8b949e">🔎 Đã quét ${rej.length + nPass} coin —
            <span style="color:#3fb950">${nPass} đủ điều kiện</span>,
            ${rej.length} chưa</b>
          <div style="display:flex;flex-wrap:wrap;gap:5px;margin:8px 0">`;
        Object.keys(byStage).sort((a,b) => byStage[b]-byStage[a]).forEach(st => {
            const inf = stageInfo[st] || ['#6e7681', st];
            html += `<span title="${inf[1]}" style="font-size:10px;font-weight:600;padding:2px 8px;
                     border-radius:10px;background:#0d1117;border:1px solid ${inf[0]}44;color:${inf[0]}">
                     ${st} ${byStage[st]}</span>`;
        });
        html += `</div>
          <div id="scan-rej-wrap" style="display:${_rejOpen?'block':'none'}">
          <table style="margin-top:4px"><tr><th>Coin</th><th>Hướng</th><th>Chặn ở</th><th>Lý do</th></tr>`;
        rej.slice(0, 50).forEach(r => {
            const inf = stageInfo[r.stage] || ['#6e7681', r.stage];
            html += `<tr>
                <td><b>${(r.symbol||'').replace('USDT','')}</b></td>
                <td style="font-size:11px;color:${r.signal==='LONG'?'#3fb950':(r.signal==='SHORT'?'#f85149':'#6e7681')}">${r.signal||'-'}</td>
                <td style="font-size:10px;font-weight:600;color:${inf[0]}">${r.stage}</td>
                <td style="font-size:11px;color:#8b949e">${(r.reason||'').replace(/</g,'&lt;')}</td>
            </tr>`;
        });
        html += `</table></div>
          <div style="text-align:center;margin-top:6px">
            <button onclick="toggleRej()" style="background:#0d1117;border:1px solid #30363d;color:#8b949e;
                    border-radius:6px;padding:3px 12px;font-size:11px;cursor:pointer;font-family:inherit">
              ${_rejOpen ? '▴ Ẩn chi tiết' : '▾ Xem chi tiết ' + rej.length + ' coin'}
            </button>
          </div>
        </div>`;
    }

    // Armed Entries — lệnh đang chờ giá tới zone
    const armed = d.armed_entries || {};
    const armedKeys = Object.keys(armed);
    if (armedKeys.length > 0) {
        const offsetOn  = d.entry_offset_enabled === true;
        const offsetPct = ((d.entry_offset_pct || 0.003) * 100).toFixed(1);
        html += `<div class="section">`;
        html += `<b style="font-size:12px;color:#58a6ff">🎯 ARMED — Chờ giá tới vùng liquidity (MARKET khi chạm + xác nhận lại trend):</b>`
              + (offsetOn ? `<span style="font-size:11px;color:#d29922;margin-left:8px">⚡ Entry Offset ${offsetPct}% bật — áp dụng sau vùng liquidity</span>` : '');
        html += `<table style="margin-top:6px"><tr><th>Coin</th><th>Signal</th><th>Entry</th><th>SL</th><th>TP</th><th>RR</th><th>TTL</th></tr>`;
        armedKeys.forEach(sym => {
            const a = armed[sym];
            const ttlMax = Number(d.armed_entry_ttl_secs || 3600);
            const serverNow = Number(d.server_ts || Date.now()/1000);
            const ttl = Math.max(0, Math.round(ttlMax - (serverNow - Number(a.ts || 0))));
            const ttlStr = ttl > 60 ? Math.floor(ttl/60)+'m' : ttl+'s';
            const ep  = a.entry_price >= 1 ? '$'+a.entry_price.toFixed(4) : '$'+a.entry_price.toFixed(6);
            const slp = a.sl >= 1 ? '$'+a.sl.toFixed(4) : '$'+a.sl.toFixed(6);
            const tpp = a.tp >= 1 ? '$'+a.tp.toFixed(4) : '$'+a.tp.toFixed(6);
            // Hiển thị giá gốc → giá sau offset
            const rawEp = (a.raw_entry || a.entry_price);
            const hasOffset = offsetOn && Math.abs(rawEp - a.entry_price) > 0.000001;
            const rawFmt = rawEp >= 1 ? '$'+rawEp.toFixed(4) : '$'+rawEp.toFixed(6);
            const entryDisplay = hasOffset
                ? `<span style="color:#8b949e;text-decoration:line-through;font-size:10px">${rawFmt}</span> <b style="color:#d29922">${ep}</b>`
                : `<b>${ep}</b>`;
            html += `<tr>
                <td><b>${sym.replace('USDT','')}</b></td>
                <td>${a.signal === 'LONG' ? '<span class="green">LONG</span>' : '<span class="red">SHORT</span>'}</td>
                <td>${entryDisplay}</td>
                <td style="color:#f85149">${slp}</td>
                <td style="color:#3fb950">${tpp}</td>
                <td>1:${a.rr.toFixed(1)}</td>
                <td style="color:#d29922">${ttlStr}</td>
            </tr>`;
        });
        html += `</table></div>`;
    }

    html += `<div class="footer">Auto-refresh 1s</div>`;

    // ── P0 SCAN SETTINGS ─────────────────────────────────────
    html += `
    <div class="section" id="p0-settings-section" style="margin-top:12px">
      <h2 style="cursor:pointer" onclick="toggleP0Settings()">
        &#x2699; Scan Engine P0 Settings
        <span id="p0-arrow" style="font-size:11px;color:#8b949e">&#x25BC;</span>
      </h2>
      <div id="p0-settings-body" style="display:none">
        <div style="display:grid;grid-template-columns:1fr 1fr;gap:12px;margin-top:10px">

          <!-- BTC Filter -->
          <div style="background:#0d1117;border:1px solid #21262d;border-radius:8px;padding:12px">
            <div style="font-size:12px;color:#58a6ff;margin-bottom:8px;font-weight:600">📡 BTC Context Filter</div>
            <label style="display:flex;align-items:center;gap:8px;font-size:12px;cursor:pointer;margin-bottom:6px">
              <input type="checkbox" id="p0-btc-enabled" style="width:14px;height:14px">
              <span style="color:#c9d1d9">Bật BTC Filter</span>
            </label>
            <label style="display:flex;align-items:center;gap:8px;font-size:12px;cursor:pointer;margin-bottom:6px">
              <input type="checkbox" id="p0-btc-block" style="width:14px;height:14px">
              <span style="color:#c9d1d9">Block cứng khi BTC strong ngược chiều</span>
            </label>
            <div style="font-size:11px;color:#484f58;margin-top:4px">Tắt nếu watchlist là coin dev/low cap</div>
          </div>

          <!-- Daily Kill Switch -->
          <div style="background:#0d1117;border:1px solid #21262d;border-radius:8px;padding:12px">
            <div style="font-size:12px;color:#f85149;margin-bottom:8px;font-weight:600">🛑 Daily Kill Switch</div>
            <label style="display:flex;align-items:center;gap:8px;font-size:12px;cursor:pointer;margin-bottom:6px">
              <input type="checkbox" id="p0-kill-enabled" style="width:14px;height:14px">
              <span style="color:#c9d1d9">Bật Kill Switch</span>
            </label>
            <div style="display:flex;align-items:center;gap:6px;margin-bottom:6px">
              <span style="font-size:12px;color:#8b949e;width:110px">Max loss/ngày:</span>
              <input type="number" id="p0-max-daily-loss" min="0.5" max="10" step="0.5"
                     style="width:60px;background:#161b22;border:1px solid #30363d;color:#e6edf3;border-radius:4px;padding:3px 6px;font-size:12px">
              <span style="font-size:11px;color:#484f58">% account</span>
            </div>
            <div style="display:flex;align-items:center;gap:6px">
              <span style="font-size:12px;color:#8b949e;width:110px">Lỗ liên tiếp:</span>
              <input type="number" id="p0-max-consec" min="2" max="10" step="1"
                     style="width:60px;background:#161b22;border:1px solid #30363d;color:#e6edf3;border-radius:4px;padding:3px 6px;font-size:12px">
              <span style="font-size:11px;color:#484f58">lần → pause</span>
            </div>
          </div>

          <!-- Position Sizing -->
          <div style="background:#0d1117;border:1px solid #21262d;border-radius:8px;padding:12px">
            <div style="font-size:12px;color:#3fb950;margin-bottom:8px;font-weight:600">📐 Position Sizing</div>
            <div style="display:flex;align-items:center;gap:6px;margin-bottom:6px">
              <span style="font-size:12px;color:#8b949e;width:110px">Risk/lệnh:</span>
              <input type="number" id="p0-risk-pct" min="0.1" max="3" step="0.1"
                     style="width:60px;background:#161b22;border:1px solid #30363d;color:#e6edf3;border-radius:4px;padding:3px 6px;font-size:12px"
                     oninput="updateRiskNote()">
              <span style="font-size:11px;color:#484f58">% balance</span>
            </div>
            <div style="display:flex;align-items:center;gap:6px;margin-bottom:8px">
              <span style="font-size:12px;color:#8b949e;width:110px">Max order:</span>
              <input type="number" id="p0-max-order" min="5" max="200" step="5"
                     style="width:60px;background:#161b22;border:1px solid #30363d;color:#e6edf3;border-radius:4px;padding:3px 6px;font-size:12px"
                     oninput="updateRiskNote()">
              <span style="font-size:11px;color:#484f58">USDT notional</span>
            </div>
            <div style="display:flex;align-items:center;gap:6px;margin-bottom:8px">
              <span style="font-size:12px;color:#8b949e;width:110px">Max positions:</span>
              <input type="number" id="p0-max-positions" min="1" max="20" step="1"
                     style="width:60px;background:#161b22;border:1px solid #30363d;color:#e6edf3;border-radius:4px;padding:3px 6px;font-size:12px">
              <span style="font-size:11px;color:#484f58">coin đồng thời</span>
            </div>
            <!-- Risk note realtime -->
            <div id="p0-risk-note" style="background:#161b22;border:1px solid #30363d;border-radius:6px;padding:8px;font-size:11px;color:#8b949e;line-height:1.6">
              —
            </div>
          </div>

          <!-- Regime + RR -->
          <div style="background:#0d1117;border:1px solid #21262d;border-radius:8px;padding:12px">
            <div style="font-size:12px;color:#d29922;margin-bottom:8px;font-weight:600">📊 Regime + RR</div>
            <div style="display:flex;align-items:center;gap:6px;margin-bottom:6px">
              <span style="font-size:12px;color:#8b949e;width:110px">Min RR:</span>
              <input type="number" id="p0-min-rr" min="1" max="5" step="0.1"
                     style="width:60px;background:#161b22;border:1px solid #30363d;color:#e6edf3;border-radius:4px;padding:3px 6px;font-size:12px">
              <span style="font-size:11px;color:#484f58">reward:risk</span>
            </div>
            <label style="display:flex;align-items:center;gap:8px;font-size:12px;cursor:pointer;margin-bottom:6px">
              <input type="checkbox" id="p0-sl-struct" style="width:14px;height:14px">
              <span style="color:#c9d1d9">SL theo structure (swing)</span>
            </label>
            <label style="display:flex;align-items:center;gap:8px;font-size:12px;cursor:pointer">
              <input type="checkbox" id="p0-kill-chaos" style="width:14px;height:14px">
              <span style="color:#c9d1d9">Skip CHAOS regime</span>
            </label>
          </div>

        </div>

        <!-- ══ GATE LỌC SCAN ══ -->
        <div style="background:#0d1117;border:1px solid #21262d;border-radius:8px;padding:12px;margin-top:12px">
          <div style="font-size:12px;color:#58a6ff;margin-bottom:4px;font-weight:600">
            🔎 Gate lọc scan — điều kiện coin phải vượt để vào ARMED
          </div>
          <div style="font-size:10.5px;color:#484f58;margin-bottom:10px;line-height:1.5">
            Đặt càng cao càng ít lệnh. Xem bảng "Đã quét N coin" phía trên để biết gate nào đang chặn nhiều nhất.
          </div>

          <!-- VOLUME -->
          <div style="border-left:2px solid #db6d28;padding-left:10px;margin-bottom:12px">
            <label style="display:flex;align-items:center;gap:8px;font-size:12px;cursor:pointer;margin-bottom:6px">
              <input type="checkbox" id="p0-vol-enabled" style="width:14px;height:14px">
              <span style="color:#db6d28;font-weight:600">Volume confirm</span>
            </label>
            <div style="display:flex;flex-wrap:wrap;gap:14px;align-items:flex-end">
              <div>
                <div style="font-size:10px;color:#8b949e;margin-bottom:2px">Entry — volume ≥ ? × MA20</div>
                <input type="number" id="p0-vol-ratio" min="0" max="3" step="0.05"
                       oninput="updateGateHints()"
                       style="width:74px;background:#161b22;border:1px solid #30363d;border-radius:4px;
                              padding:4px 6px;color:#e6edf3;font-size:12px">
                <span id="p0-vol-hint" style="font-size:10px;color:#484f58;margin-left:4px"></span>
              </div>
              <div>
                <div style="font-size:10px;color:#8b949e;margin-bottom:2px">Pullback — volume ≥ ? × MA20 <span style="color:#484f58">(0 = không check)</span></div>
                <input type="number" id="p0-pb-vol-ratio" min="0" max="3" step="0.05"
                       style="width:74px;background:#161b22;border:1px solid #30363d;border-radius:4px;
                              padding:4px 6px;color:#e6edf3;font-size:12px">
              </div>
            </div>
            <div style="font-size:10px;color:#484f58;margin-top:6px;line-height:1.5">
              Đo 8280 nến 15m / 46 coin: trung vị <b style="color:#8b949e">0.81×</b>, trung bình 1.03×.
              Nến qua được: <b style="color:#8b949e">0.8→50%</b> · 1.0→36% · 1.2→26%.
              Đặt 1.0 là đòi volume bùng nổ, không phải xác nhận.
            </div>
          </div>

          <!-- ENTRY FILTERS (ARMED) -->
          <div style="border-left:2px solid #f0883e;padding-left:10px;margin-bottom:12px">
            <label style="display:flex;align-items:center;gap:8px;font-size:12px;cursor:pointer;margin-bottom:6px">
              <input type="checkbox" id="p0-armed-dist-enabled" style="width:14px;height:14px">
              <span style="color:#f0883e;font-weight:600">Entry: bỏ vùng quá sát giá lúc ARMED</span>
            </label>
            <div style="font-size:10px;color:#8b949e;margin-bottom:2px">Vùng phải cách giá tối thiểu (%)</div>
            <input type="number" id="p0-armed-dist-pct" min="0" max="10" step="0.1"
                   style="width:74px;background:#161b22;border:1px solid #30363d;border-radius:4px;
                          padding:4px 6px;color:#e6edf3;font-size:12px">
            <label style="display:flex;align-items:center;gap:8px;font-size:12px;cursor:pointer;margin:10px 0 6px">
              <input type="checkbox" id="p0-armed-delay-enabled" style="width:14px;height:14px">
              <span style="color:#f0883e;font-weight:600">Entry: bỏ lệnh khi giá lao tới vùng quá nhanh</span>
            </label>
            <div style="font-size:10px;color:#8b949e;margin-bottom:2px">Chạm vùng trước số phút này → bỏ</div>
            <input type="number" id="p0-armed-delay-min" min="0" max="60" step="1"
                   style="width:74px;background:#161b22;border:1px solid #30363d;border-radius:4px;
                          padding:4px 6px;color:#e6edf3;font-size:12px">
            <div style="font-size:10px;color:#484f58;margin-top:6px;line-height:1.5">
              Backtest 47 lệnh ARMED cũ (có trailing): sát giá &lt;1% → +0.37% lên <b style="color:#8b949e">+0.52%/lệnh</b>;
              chạm trong 5 phút → <b style="color:#8b949e">+0.46%/lệnh</b>. Đổi lại ít lệnh hơn ~17%.
            </div>
          </div>

          <!-- LOCATION -->
          <div style="border-left:2px solid #58a6ff;padding-left:10px;margin-bottom:12px">
            <label style="display:flex;align-items:center;gap:8px;font-size:12px;cursor:pointer;margin-bottom:6px">
              <input type="checkbox" id="p0-loc-enabled" style="width:14px;height:14px">
              <span style="color:#58a6ff;font-weight:600">Location — room tới kháng cự/hỗ trợ 1H</span>
            </label>
            <div style="font-size:10px;color:#8b949e;margin-bottom:2px">Cần ít nhất ? × ATR 1H</div>
            <input type="number" id="p0-loc-room" min="0" max="5" step="0.1"
                   oninput="updateGateHints()"
                   style="width:74px;background:#161b22;border:1px solid #30363d;border-radius:4px;
                          padding:4px 6px;color:#e6edf3;font-size:12px">
            <span id="p0-loc-hint" style="font-size:10px;color:#484f58;margin-left:4px"></span>
            <div style="font-size:10px;color:#484f58;margin-top:6px;line-height:1.5">
              Đo thật 46 coin: room phân bố <b style="color:#8b949e">0.4–1.4× ATR</b>.
              Đặt 1.5 từng loại 18/46 coin và cho 0 PASS.
            </div>
          </div>

          <!-- CONFLUENCE -->
          <div style="border-left:2px solid #f85149;padding-left:10px;margin-bottom:12px">
            <div style="font-size:12px;color:#f85149;font-weight:600;margin-bottom:6px">Confluence — số tín hiệu đồng thuận</div>
            <div style="display:flex;flex-wrap:wrap;gap:14px;align-items:flex-end">
              <div>
                <div style="font-size:10px;color:#8b949e;margin-bottom:2px">Tối thiểu</div>
                <input type="number" id="p0-conf-min" min="0" max="10" step="1"
                       style="width:64px;background:#161b22;border:1px solid #30363d;border-radius:4px;
                              padding:4px 6px;color:#e6edf3;font-size:12px">
              </div>
              <div>
                <div style="font-size:10px;color:#8b949e;margin-bottom:2px">Cách chiều ngược ≥</div>
                <input type="number" id="p0-conf-edge" min="0" max="6" step="1"
                       style="width:64px;background:#161b22;border:1px solid #30363d;border-radius:4px;
                              padding:4px 6px;color:#e6edf3;font-size:12px">
              </div>
            </div>
          </div>

          <!-- PULLBACK ELIGIBILITY -->
          <div style="border-left:2px solid #3fb950;padding-left:10px;margin-bottom:12px">
            <div style="font-size:12px;color:#3fb950;font-weight:600;margin-bottom:6px">
              Đường pullback — coin nào được phép dùng
            </div>
            <label style="display:flex;align-items:center;gap:8px;font-size:12px;cursor:pointer;margin-bottom:6px">
              <input type="checkbox" id="p0-pb-self" style="width:14px;height:14px"
                     onchange="updateGateHints()">
              <span style="color:#c9d1d9">So với chính coin đó (khuyên dùng)</span>
            </label>
            <div style="display:flex;flex-wrap:wrap;gap:14px;align-items:flex-end">
              <div>
                <div style="font-size:10px;color:#8b949e;margin-bottom:2px">ATR ≥ ? × trung vị riêng</div>
                <input type="number" id="p0-pb-self-ratio" min="0" max="2" step="0.05"
                       oninput="updateGateHints()"
                       style="width:74px;background:#161b22;border:1px solid #30363d;border-radius:4px;
                              padding:4px 6px;color:#e6edf3;font-size:12px">
              </div>
              <div>
                <div style="font-size:10px;color:#8b949e;margin-bottom:2px">Ngưỡng tuyệt đối (cách cũ)</div>
                <input type="number" id="p0-pb-abs" min="0" max="20" step="0.5"
                       style="width:74px;background:#161b22;border:1px solid #30363d;border-radius:4px;
                              padding:4px 6px;color:#e6edf3;font-size:12px">
                <span style="font-size:10px;color:#484f58;margin-left:2px">%</span>
              </div>
            </div>
            <div id="p0-pb-hint" style="font-size:10px;color:#484f58;margin-top:6px;line-height:1.5"></div>
          </div>

          <!-- REGIME + TREND -->
          <div style="border-left:2px solid #a371f7;padding-left:10px">
            <label style="display:flex;align-items:center;gap:8px;font-size:12px;cursor:pointer;margin-bottom:6px">
              <input type="checkbox" id="p0-regime-enabled" style="width:14px;height:14px">
              <span style="color:#a371f7;font-weight:600">Regime — skip khi sideway (RANGE) / chaos</span>
            </label>
            <label style="display:flex;align-items:center;gap:8px;font-size:12px;cursor:pointer">
              <input type="checkbox" id="p0-trend-conflict" style="width:14px;height:14px">
              <span style="color:#c9d1d9">4H ngược 1H → bỏ coin luôn</span>
            </label>
            <div style="font-size:10px;color:#484f58;margin-top:6px;line-height:1.5">
              Tắt = vẫn theo hướng 4H nhưng hạ xuống MEDIUM. Bật thì loại thêm ~7/46 coin.
            </div>
          </div>
        </div>

        <div style="margin-top:10px;display:flex;align-items:center;gap:10px">
          <button class="btn btn-green" onclick="saveP0Settings()" style="font-size:13px">
            💾 Lưu Settings
          </button>
          <span id="p0-save-msg" style="font-size:12px;color:#3fb950"></span>
        </div>
      </div>
    </div>

    <!-- PARTIAL TP SECTION -->
    <div class="section" id="partial-tp-section" style="margin-top:12px">
      <h2 style="cursor:pointer" onclick="togglePartialTP()">
        💰 Partial TP — Chốt từng phần
        <span id="partial-tp-arrow" style="font-size:11px;color:#8b949e">▼</span>
      </h2>
      <div id="partial-tp-body" style="display:none">
        <div style="display:grid;grid-template-columns:1fr 1fr;gap:12px;margin-top:10px">

          <!-- TP1 -->
          <div style="background:#0d1117;border:1px solid #21262d;border-radius:8px;padding:12px">
            <div style="font-size:12px;color:#3fb950;margin-bottom:8px;font-weight:600">🎯 TP1 — Chốt lần đầu</div>
            <label style="display:flex;align-items:center;gap:8px;font-size:12px;cursor:pointer;margin-bottom:8px">
              <input type="checkbox" id="ptp-enabled" style="width:14px;height:14px">
              <span style="color:#c9d1d9">Bật Partial TP</span>
            </label>
            <div style="display:flex;align-items:center;gap:6px;margin-bottom:6px">
              <span style="font-size:12px;color:#8b949e;width:120px">Kích hoạt khi lời:</span>
              <input type="number" id="ptp-tp1-pct" min="0.5" max="20" step="0.5"
                     style="width:55px;background:#161b22;border:1px solid #30363d;color:#e6edf3;border-radius:4px;padding:3px 6px;font-size:12px">
              <span style="font-size:11px;color:#484f58">%</span>
            </div>
            <div style="display:flex;align-items:center;gap:6px;margin-bottom:6px">
              <span style="font-size:12px;color:#8b949e;width:120px">Đóng bao nhiêu:</span>
              <input type="number" id="ptp-tp1-close" min="10" max="90" step="10"
                     style="width:55px;background:#161b22;border:1px solid #30363d;color:#e6edf3;border-radius:4px;padding:3px 6px;font-size:12px">
              <span style="font-size:11px;color:#484f58">% vị thế</span>
            </div>
            <label style="display:flex;align-items:center;gap:8px;font-size:12px;cursor:pointer">
              <input type="checkbox" id="ptp-move-sl" style="width:14px;height:14px">
              <span style="color:#c9d1d9">Dời SL về breakeven sau TP1</span>
            </label>
          </div>

          <!-- TP2 -->
          <div style="background:#0d1117;border:1px solid #21262d;border-radius:8px;padding:12px">
            <div style="font-size:12px;color:#d29922;margin-bottom:8px;font-weight:600">🎯 TP2 — Chốt lần 2</div>
            <label style="display:flex;align-items:center;gap:8px;font-size:12px;cursor:pointer;margin-bottom:8px">
              <input type="checkbox" id="ptp-tp2-enabled" style="width:14px;height:14px">
              <span style="color:#c9d1d9">Bật TP2</span>
            </label>
            <div style="display:flex;align-items:center;gap:6px;margin-bottom:6px">
              <span style="font-size:12px;color:#8b949e;width:120px">Kích hoạt khi lời:</span>
              <input type="number" id="ptp-tp2-pct" min="1" max="30" step="0.5"
                     style="width:55px;background:#161b22;border:1px solid #30363d;color:#e6edf3;border-radius:4px;padding:3px 6px;font-size:12px">
              <span style="font-size:11px;color:#484f58">%</span>
            </div>
            <div style="display:flex;align-items:center;gap:6px;margin-bottom:6px">
              <span style="font-size:12px;color:#8b949e;width:120px">Đóng bao nhiêu:</span>
              <input type="number" id="ptp-tp2-close" min="10" max="90" step="10"
                     style="width:55px;background:#161b22;border:1px solid #30363d;color:#e6edf3;border-radius:4px;padding:3px 6px;font-size:12px">
              <span style="font-size:11px;color:#484f58">% vị thế còn lại</span>
            </div>
            <div style="display:flex;align-items:center;gap:6px">
              <label style="display:flex;align-items:center;gap:6px;font-size:12px;cursor:pointer">
                <input type="checkbox" id="ptp-apply-scan" style="width:14px;height:14px">
                <span style="color:#c9d1d9">Scan</span>
              </label>
              <label style="display:flex;align-items:center;gap:6px;font-size:12px;cursor:pointer;margin-left:10px">
                <input type="checkbox" id="ptp-apply-pump" style="width:14px;height:14px">
                <span style="color:#c9d1d9">Pump</span>
              </label>
            </div>
          </div>

        </div>
        <div style="margin-top:10px;display:flex;align-items:center;gap:10px">
          <button class="btn btn-green" onclick="savePartialTP()" style="font-size:13px">
            💾 Lưu Partial TP
          </button>
          <span id="ptp-save-msg" style="font-size:12px;color:#3fb950"></span>
        </div>
      </div>
    </div>

    <!-- PROFIT PROTECTION + TRAILING SL SECTION -->
    <div class="section" style="margin-top:12px">
      <h2 style="cursor:pointer" onclick="togglePP()">
        🛡 Profit Protection + Trailing SL
        <span id="pp-arrow" style="font-size:11px;color:#8b949e">▼</span>
      </h2>
      <div id="pp-body" style="display:none">
        <div style="font-size:11px;color:#8b949e;margin-bottom:10px">
          Flow: Initial SL → Protection SL (+0.6%) → Trailing SL (+1.0%) | SL chỉ dịch 1 chiều, không bao giờ lỗ khi đã có lợi nhuận
        </div>
        <div style="display:grid;grid-template-columns:1fr 1fr;gap:12px">

          <!-- Bật/tắt + Protection -->
          <div style="background:#0d1117;border:1px solid #21262d;border-radius:8px;padding:12px">
            <div style="font-size:12px;color:#58a6ff;margin-bottom:8px;font-weight:600">🛡 Profit Protection</div>
            <label style="display:flex;align-items:center;gap:8px;font-size:12px;cursor:pointer;margin-bottom:8px">
              <input type="checkbox" id="pp-enabled" style="width:14px;height:14px">
              <span style="color:#c9d1d9">Bật Profit Protection</span>
            </label>
            <div style="display:flex;align-items:center;gap:6px;margin-bottom:6px">
              <span style="font-size:12px;color:#8b949e;width:130px">Trigger lời:</span>
              <input type="number" id="pp-trigger-pct" min="0.1" max="5" step="0.1"
                     style="width:55px;background:#161b22;border:1px solid #30363d;color:#e6edf3;border-radius:4px;padding:3px 6px;font-size:12px">
              <span style="font-size:11px;color:#484f58">%</span>
            </div>
            <div style="display:flex;align-items:center;gap:6px;margin-bottom:6px">
              <span style="font-size:12px;color:#8b949e;width:130px">Timer xác nhận:</span>
              <input type="number" id="pp-timer" min="5" max="60" step="5"
                     style="width:55px;background:#161b22;border:1px solid #30363d;color:#e6edf3;border-radius:4px;padding:3px 6px;font-size:12px">
              <span style="font-size:11px;color:#484f58">giây</span>
            </div>
            <div style="display:flex;align-items:center;gap:6px">
              <span style="font-size:12px;color:#8b949e;width:130px">Fee buffer:</span>
              <input type="number" id="pp-fee-buf" min="0.05" max="0.5" step="0.05"
                     style="width:55px;background:#161b22;border:1px solid #30363d;color:#e6edf3;border-radius:4px;padding:3px 6px;font-size:12px">
              <span style="font-size:11px;color:#484f58">% (phí+slip)</span>
            </div>
            <div style="display:flex;align-items:center;gap:6px;margin-top:6px">
              <span style="font-size:12px;color:#8b949e;width:130px">Protection buffer:</span>
              <input type="number" id="pp-protection-buf" min="0" max="1" step="0.05"
                     style="width:55px;background:#161b22;border:1px solid #30363d;color:#e6edf3;border-radius:4px;padding:3px 6px;font-size:12px"
                     title="SL trên entry bao nhiêu % (0=sát entry, 0.2=an toàn)">
              <span style="font-size:11px;color:#484f58">% (SL+entry)</span>
            </div>
          </div>

          <!-- Trailing -->
          <div style="background:#0d1117;border:1px solid #21262d;border-radius:8px;padding:12px">
            <div style="font-size:12px;color:#3fb950;margin-bottom:8px;font-weight:600">📈 Trailing SL</div>
            <div style="display:flex;align-items:center;gap:6px;margin-bottom:6px">
              <span style="font-size:12px;color:#8b949e;width:130px">Trigger lời:</span>
              <input type="number" id="pp-trail-trigger" min="0.5" max="10" step="0.1"
                     style="width:55px;background:#161b22;border:1px solid #30363d;color:#e6edf3;border-radius:4px;padding:3px 6px;font-size:12px">
              <span style="font-size:11px;color:#484f58">%</span>
            </div>
            <div style="display:flex;align-items:center;gap:6px;margin-bottom:6px">
              <span style="font-size:12px;color:#8b949e;width:130px">Timer xác nhận:</span>
              <input type="number" id="pp-trail-timer" min="3" max="30" step="1"
                     style="width:55px;background:#161b22;border:1px solid #30363d;color:#e6edf3;border-radius:4px;padding:3px 6px;font-size:12px">
              <span style="font-size:11px;color:#484f58">giây</span>
            </div>
            <div style="display:flex;align-items:center;gap:6px;margin-bottom:6px">
              <span style="font-size:12px;color:#8b949e;width:130px">T3 distance:</span>
              <input type="number" id="pp-trail-dist" min="0.1" max="3" step="0.1"
                     style="width:55px;background:#161b22;border:1px solid #30363d;color:#e6edf3;border-radius:4px;padding:3px 6px;font-size:12px">
              <span style="font-size:11px;color:#484f58">%</span>
            </div>
            <div style="border-top:1px solid #21262d;margin:8px 0;padding-top:8px">
              <div style="font-size:11px;color:#58a6ff;margin-bottom:6px;font-weight:600">⚡ Tier 4 — Near TP</div>
              <div style="display:flex;align-items:center;gap:6px;margin-bottom:6px">
                <span style="font-size:12px;color:#8b949e;width:130px">Trigger lời:</span>
                <input type="number" id="pp-tier4-threshold" min="1" max="20" step="0.5"
                       style="width:55px;background:#161b22;border:1px solid #1a3a5a;color:#58a6ff;border-radius:4px;padding:3px 6px;font-size:12px"
                       title="Khi lời >= X% → vào Tier 4">
                <span style="font-size:11px;color:#484f58">%</span>
              </div>
              <div style="display:flex;align-items:center;gap:6px;margin-bottom:6px">
                <span style="font-size:12px;color:#8b949e;width:130px">Timer xác nhận:</span>
                <input type="number" id="pp-tier4-timer" min="1" max="30" step="1"
                       style="width:55px;background:#161b22;border:1px solid #1a3a5a;color:#58a6ff;border-radius:4px;padding:3px 6px;font-size:12px">
                <span style="font-size:11px;color:#484f58">giây</span>
              </div>
              <div style="display:flex;align-items:center;gap:6px">
                <span style="font-size:12px;color:#8b949e;width:130px">T4 distance:</span>
                <input type="number" id="pp-tier4-dist" min="0.05" max="2" step="0.05"
                       style="width:55px;background:#161b22;border:1px solid #1a3a5a;color:#58a6ff;border-radius:4px;padding:3px 6px;font-size:12px">
                <span style="font-size:11px;color:#484f58">%</span>
              </div>
            </div>
            <div style="border-top:1px solid #21262d;margin:8px 0;padding-top:8px">
              <div style="font-size:11px;color:#f0883e;margin-bottom:6px;font-weight:600">🔥 Tier 5 — Very Near TP</div>
              <div style="display:flex;align-items:center;gap:6px;margin-bottom:6px">
                <span style="font-size:12px;color:#8b949e;width:130px">Trigger lời:</span>
                <input type="number" id="pp-tier5-threshold" min="1" max="30" step="0.5"
                       style="width:55px;background:#161b22;border:1px solid #3a2a00;color:#f0883e;border-radius:4px;padding:3px 6px;font-size:12px"
                       title="Khi lời >= X% → vào Tier 5">
                <span style="font-size:11px;color:#484f58">%</span>
              </div>
              <div style="display:flex;align-items:center;gap:6px;margin-bottom:6px">
                <span style="font-size:12px;color:#8b949e;width:130px">Timer xác nhận:</span>
                <input type="number" id="pp-tier5-timer" min="1" max="30" step="1"
                       style="width:55px;background:#161b22;border:1px solid #3a2a00;color:#f0883e;border-radius:4px;padding:3px 6px;font-size:12px">
                <span style="font-size:11px;color:#484f58">giây</span>
              </div>
              <div style="display:flex;align-items:center;gap:6px">
                <span style="font-size:12px;color:#8b949e;width:130px">T5 distance:</span>
                <input type="number" id="pp-tier5-dist" min="0.05" max="1" step="0.05"
                       style="width:55px;background:#161b22;border:1px solid #3a2a00;color:#f0883e;border-radius:4px;padding:3px 6px;font-size:12px">
                <span style="font-size:11px;color:#484f58">%</span>
              </div>
            </div>
            <div style="display:flex;gap:10px;margin-top:8px">
              <label style="display:flex;align-items:center;gap:6px;font-size:12px;cursor:pointer">
                <input type="checkbox" id="pp-apply-scan" style="width:14px;height:14px">
                <span style="color:#c9d1d9">Scan</span>
              </label>
              <label style="display:flex;align-items:center;gap:6px;font-size:12px;cursor:pointer"
                     title="Bật riêng Profit Protection + Trailing SL cho lệnh pump">
                <input type="checkbox" id="pp-apply-pump" style="width:14px;height:14px">
                <span style="color:#f0883e">Pump (bật riêng)</span>
              </label>
            </div>
          </div>

        </div>
        <div style="margin-top:10px;display:flex;align-items:center;gap:10px">
          <button class="btn btn-green" onclick="savePP()" style="font-size:13px">
            💾 Lưu Profit Protection
          </button>
          <span id="pp-save-msg" style="font-size:12px;color:#3fb950"></span>
        </div>

        <!-- PP Monitor realtime -->
        <div id="pp-monitor" style="margin-top:14px">
          <div style="font-size:11px;color:#58a6ff;font-weight:600;margin-bottom:6px">📡 Monitor realtime</div>
          <div id="pp-monitor-table" style="font-size:11px;color:#8b949e">Chưa có position nào kích hoạt PP</div>
        </div>
      </div>
    </div>`;

    return html;
}

// ── PNL STATISTICS ───────────────────────────────────────────
let _pnlTab = 'daily';  // daily | weekly | monthly
let _pnlData = null;
let _pnlExpanded = false;        // false = chỉ hiện _PNL_ROW_LIMIT dòng gần nhất
const _PNL_ROW_LIMIT = 7;

async function fetchPnlStats() {
    try {
        const r = await fetch('/api/pnl_stats');
        _pnlData = await r.json();
        renderPnlStats();
    } catch(e) {
        const el = document.getElementById('pnl-stats-section');
        if (el) el.innerHTML = `<div style="color:#8b949e;font-size:13px">Không tải được dữ liệu</div>`;
    }
}

function renderPnlStats() {
    const el = document.getElementById('pnl-stats-section');
    if (!el) return;
    if (!_pnlData) { el.innerHTML = `<div style="color:#8b949e;font-size:13px">Đang tải...</div>`; return; }

    const rows = _pnlData[_pnlTab] || [];
    // Lọc ngày/tuần/tháng có trade
    const allActiveRows = rows.filter(r => r.trades > 0);
    // Chỉ hiện _PNL_ROW_LIMIT dòng đầu, còn lại ẩn sau nút "Xem thêm".
    // Trước đây render hết -> tab "Theo Ngày" dài cả 30 dòng, phải scroll mãi.
    const _limit = _pnlExpanded ? allActiveRows.length : _PNL_ROW_LIMIT;
    const activeRows = allActiveRows.slice(0, _limit);
    const hiddenCount = allActiveRows.length - activeRows.length;

    const totalPnl    = rows.reduce((s,r) => s + r.pnl, 0);
    const totalTrades = rows.reduce((s,r) => s + r.trades, 0);
    const totalWins   = rows.reduce((s,r) => s + r.wins, 0);
    const wr = totalTrades > 0 ? (totalWins / totalTrades * 100) : 0;
    const pnlColor = v => v >= 0 ? '#3fb950' : '#f85149';

    let html = `
    <div class="pnl-stats-tabs">
        <div class="pnl-tab ${_pnlTab==='equity'?'active':''}" onclick="setPnlTab('equity')">📈 Equity</div>
        <div class="pnl-tab ${_pnlTab==='daily'?'active':''}" onclick="setPnlTab('daily')">Theo Ngày</div>
        <div class="pnl-tab ${_pnlTab==='weekly'?'active':''}" onclick="setPnlTab('weekly')">Theo Tuần</div>
        <div class="pnl-tab ${_pnlTab==='monthly'?'active':''}" onclick="setPnlTab('monthly')">Theo Tháng</div>
        <div class="pnl-tab ${_pnlTab==='by_coin'?'active':''}" onclick="setPnlTab('by_coin')">Theo Coin</div>
        <div style="flex:1"></div>
        <button onclick="clearTradeHistory()" style="padding:5px 14px;border-radius:6px;border:1px solid #f85149;background:transparent;color:#f85149;cursor:pointer;font-size:12px;font-weight:600;transition:all .2s;" onmouseover="this.style.background='#f85149';this.style.color='#fff'" onmouseout="this.style.background='transparent';this.style.color='#f85149'">🗑 Clear Data</button>
    </div>`;

    // ── EQUITY CURVE TAB ─────────────────────────────────────
    if (_pnlTab === 'equity') {
        // Chỉ set innerHTML nếu chưa có wrap (tránh giật khi renderPnlStats gọi lại)
        if (!document.getElementById('equity-curve-wrap')) {
            el.innerHTML = html + '<div id="equity-curve-wrap"><div style="color:#8b949e;font-size:13px;padding:12px 0">Đang tải equity curve...</div></div>';
            fetchEquityCurve(_equityRange);
        } else {
            // Chỉ update tabs (active state) mà không xóa chart
            const tabsEl = el.querySelector('.pnl-stats-tabs');
            if (tabsEl) tabsEl.outerHTML = html.match(/<div class="pnl-stats-tabs">[^]*?<[/]div>/)?.[0] || tabsEl.outerHTML;
        }
        return;
    }

    html += `<div class="pnl-summary-row">
        <div class="pnl-summary-card">
            <div class="lbl">Tổng PnL</div>
            <div class="val" style="color:${pnlColor(totalPnl)}">${totalPnl>=0?'+':''}$${totalPnl.toFixed(2)}</div>
        </div>
        <div class="pnl-summary-card">
            <div class="lbl">Lệnh</div>
            <div class="val" style="color:#c9d1d9">${totalTrades}</div>
        </div>
        <div class="pnl-summary-card">
            <div class="lbl">Win Rate</div>
            <div class="val" style="color:${wr>=50?'#3fb950':'#f85149'}">${wr.toFixed(0)}%</div>
        </div>
        <div class="pnl-summary-card">
            <div class="lbl">Win / Loss</div>
            <div class="val" style="color:#c9d1d9"><span style="color:#3fb950">${totalWins}W</span> / <span style="color:#f85149">${totalTrades-totalWins}L</span></div>
        </div>
    </div>`;

    // Bar chart
    if (activeRows.length === 0) {
        html += `<div style="color:#8b949e;font-size:13px;padding:12px 0">📭 Chưa có lệnh nào được đóng</div>`;
    } else {
        const maxAbs = Math.max(...activeRows.map(r => Math.abs(r.pnl)), 0.01);
        html += `<div>`;
        activeRows.forEach(r => {
            const pct = Math.min(Math.abs(r.pnl) / maxAbs * 100, 100);
            const color = r.pnl >= 0 ? '#238636' : '#da3633';
            const textColor = r.pnl >= 0 ? '#3fb950' : '#f85149';
            const sign = r.pnl >= 0 ? '+' : '';
            const wrTxt = r.trades > 0 ? `${(r.wins/r.trades*100).toFixed(0)}% · ${r.trades}L` : '–';
            html += `
            <div class="pnl-bar-row">
                <div class="pnl-bar-label">${r.label}</div>
                <div class="pnl-bar-wrap">
                    <div class="pnl-bar-fill" style="width:${pct}%;background:${color}"></div>
                    <div class="pnl-bar-val" style="color:${textColor}">${sign}$${r.pnl.toFixed(2)}</div>
                </div>
                <div class="pnl-bar-meta">${wrTxt}</div>
            </div>`;
        });
        html += `</div>`;

        // Nút mở rộng — chỉ hiện khi thật sự có dòng bị ẩn
        if (hiddenCount > 0) {
            const hidPnl = allActiveRows.slice(_PNL_ROW_LIMIT)
                                        .reduce((s,r) => s + r.pnl, 0);
            html += `
            <div style="text-align:center;margin-top:8px">
              <button onclick="togglePnlExpand()"
                      style="background:#0d1117;border:1px solid #30363d;color:#8b949e;
                             border-radius:6px;padding:5px 16px;font-size:12px;cursor:pointer;
                             font-family:inherit;transition:all .2s"
                      onmouseover="this.style.borderColor='#58a6ff';this.style.color='#58a6ff'"
                      onmouseout="this.style.borderColor='#30363d';this.style.color='#8b949e'">
                &#x25BE; Xem thêm ${hiddenCount} dòng
                <span style="color:${pnlColor(hidPnl)}">(${hidPnl>=0?'+':''}$${hidPnl.toFixed(2)})</span>
              </button>
            </div>`;
        } else if (_pnlExpanded && allActiveRows.length > _PNL_ROW_LIMIT) {
            html += `
            <div style="text-align:center;margin-top:8px">
              <button onclick="togglePnlExpand()"
                      style="background:#0d1117;border:1px solid #30363d;color:#8b949e;
                             border-radius:6px;padding:5px 16px;font-size:12px;cursor:pointer;
                             font-family:inherit;transition:all .2s"
                      onmouseover="this.style.borderColor='#58a6ff';this.style.color='#58a6ff'"
                      onmouseout="this.style.borderColor='#30363d';this.style.color='#8b949e'">
                &#x25B4; Thu gọn
              </button>
            </div>`;
        }
    }

    el.innerHTML = html;
}

function togglePnlExpand() {
    _pnlExpanded = !_pnlExpanded;
    renderPnlStats();
}

function setPnlTab(tab) {
    _pnlTab = tab;
    _pnlExpanded = false;
    if (tab === 'equity') {
        fetchEquityCurve(_equityRange);
        renderPnlStats();  // render tabs + placeholder
    } else {
        renderPnlStats();
    }
}

async function clearTradeHistory() {
    if (!confirm('Xoá toàn bộ lịch sử lệnh? Không thể hoàn tác.')) return;
    try {
        const r = await fetch('/api/clear_trade_history', {method:'POST'});
        const d = await r.json();
        if (d.ok) {
            _pnlData = null;
            alert('✅ Đã xoá lịch sử lệnh');
            fetchPnlStats();
        }
    } catch(e) { alert('Lỗi: ' + e); }
}

// ── EQUITY CURVE ─────────────────────────────────────────────
let _equityRange = '30d';
let _equityData  = null;

async function fetchEquityCurve(range) {
    _equityRange = range || _equityRange;
    try {
        const r = await fetch('/api/equity_curve?range=' + _equityRange);
        _equityData = await r.json();
        renderEquityCurve();
    } catch(e) {
        const w = document.getElementById('equity-curve-wrap');
        if (w) w.innerHTML = '<div style="color:#f85149;font-size:12px">Lỗi tải equity curve</div>';
    }
}

function renderEquityCurve() {
    const wrap = document.getElementById('equity-curve-wrap');
    if (!wrap || !_equityData) return;
    const { points, start_balance, end_balance, change_usd, change_pct, period_net, trade_count, reconstructed, forced_reconstruction, source } = _equityData;

    const netAvailable = period_net !== null && period_net !== undefined;
    const displayedNet = netAvailable ? Number(period_net) : null;
    const isUp    = !netAvailable || displayedNet >= 0;
    const clrLine = isUp ? '#3fb950' : '#f85149';
    const clrText = isUp ? '#3fb950' : '#f85149';
    const sign    = displayedNet >= 0 ? '+' : '';
    const fmtMoney = v => v >= 1000 ? '$' + v.toLocaleString('en-US', {minimumFractionDigits:2,maximumFractionDigits:2}) : '$' + v.toFixed(2);

    // Range selector
    let rangeHtml = '<div style="display:flex;gap:6px;margin-bottom:12px">';
    ['1d','7d','30d','90d','all'].forEach(r => {
        const active = r === _equityRange;
        const label  = r === 'all' ? 'Tất cả' : r === '1d' ? '1 ngày' : r === '7d' ? '7 ngày' : r === '30d' ? '30 ngày' : '90 ngày';
        rangeHtml += `<div onclick="fetchEquityCurve('${r}')"
            style="padding:4px 14px;border-radius:6px;border:1px solid ${active?'#3fb950':'#30363d'};
                   background:${active?'rgba(63,185,80,0.12)':'transparent'};
                   color:${active?'#3fb950':'#8b949e'};cursor:pointer;font-size:12px;font-weight:${active?600:400};transition:all .2s">${label}</div>`;
    });
    rangeHtml += '</div>';

    if (!points || points.length < 1) {
        wrap.innerHTML = rangeHtml + '<div style="color:#8b949e;font-size:13px;padding:20px 0;text-align:center">📭 Chưa có đủ dữ liệu</div>';
        return;
    }

    const firstTime = points[0].time.substring(0, 10);
    const lastTime  = points[points.length-1].time.substring(0, 10);
    const fmt10 = s => s.substring(5).replace('-','/');

    // Header shows trading net; wallet transfers remain separate in the bridge.
    const headerHtml = `<div style="margin-bottom:12px">
        <div style="font-size:10px;color:#8b949e;text-transform:uppercase">Period Net PnL</div>
        <div style="font-size:30px;font-weight:700;color:${clrText};line-height:1.1">${sign}${fmtMoney(displayedNet)}</div>
        <div style="font-size:15px;color:${clrText};font-weight:600;margin-top:2px">${sign}${change_pct.toFixed(2)}%</div>
        <div style="font-size:10px;color:${source==='binance'?'#3fb950':'#d29922'};margin-top:4px">${source==='binance'?'Binance event ledger':'⚠ Legacy fallback'} · ${forced_reconstruction?'forced reconstruction from current wallet (not independently reconciled)':(reconstructed?'reconstructed wallet bridge':'estimated')}</div>
    </div>`;

    // SVG
    const W = 500, H = 160, PT = 16, PB = 28, PL = 8, PR = 48;
    const cW = W - PL - PR, cH = H - PT - PB;
    const vals = points.map(p => p.balance);
    const minV = Math.min(...vals), maxV = Math.max(...vals);
    const rng  = maxV - minV || 1;
    const xs   = points.map((_, i) => PL + (i / (points.length - 1)) * cW);
    const ys   = vals.map(v => PT + cH - ((v - minV) / rng) * cH);

    function bpath(xa, ya) {
        let d = 'M ' + xa[0].toFixed(1) + ' ' + ya[0].toFixed(1);
        for (let i = 1; i < xa.length; i++) {
            const cx = (xa[i-1] + xa[i]) / 2;
            d += ' C ' + cx.toFixed(1)+' '+ya[i-1].toFixed(1)+', '+cx.toFixed(1)+' '+ya[i].toFixed(1)+', '+xa[i].toFixed(1)+' '+ya[i].toFixed(1);
        }
        return d;
    }

    const linePath = bpath(xs, ys);
    const fillPath = linePath + ' L ' + xs[xs.length-1].toFixed(1) + ' ' + (PT+cH) + ' L ' + xs[0].toFixed(1) + ' ' + (PT+cH) + ' Z';

    let grid = '';
    for (let i = 0; i <= 2; i++) {
        const gy  = PT + (i / 2) * cH;
        const gv  = maxV - (i / 2) * rng;
        const gLbl = gv >= 1000 ? '$'+(gv/1000).toFixed(1)+'k' : '$'+gv.toFixed(0);
        grid += `<line x1="${PL}" y1="${gy.toFixed(1)}" x2="${W-PR}" y2="${gy.toFixed(1)}" stroke="#21262d" stroke-width="1" stroke-dasharray="3,3"/>
                 <text x="${W-PR+4}" y="${(gy+4).toFixed(1)}" fill="#484f58" font-size="9">${gLbl}</text>`;
    }

    const xLbl = `<text x="${xs[0].toFixed(1)}" y="${(PT+cH+14).toFixed(1)}" fill="#484f58" font-size="9" text-anchor="middle">${fmt10(firstTime)}</text>
                  <text x="${xs[xs.length-1].toFixed(1)}" y="${(PT+cH+14).toFixed(1)}" fill="#484f58" font-size="9" text-anchor="middle">${fmt10(lastTime)}</text>`;

    const uid = 'ec' + Date.now();
    const ptData = JSON.stringify(points.map((p,i) => ({x:xs[i],y:ys[i],balance:p.balance,pnl:p.pnl,pnl_pct:p.pnl_pct,symbol:p.symbol,side:p.side,time:p.time})));

    const svgHtml = `
    <div style="position:relative" id="${uid}wrap">
    <svg id="${uid}" viewBox="0 0 ${W} ${H}" style="width:100%;height:auto;display:block;cursor:crosshair"
         onmousemove="eqMM(event,'${uid}')" onmouseleave="eqML('${uid}')">
      <defs>
        <linearGradient id="${uid}g" x1="0" y1="0" x2="0" y2="1">
          <stop offset="0%" stop-color="${clrLine}" stop-opacity="0.22"/>
          <stop offset="100%" stop-color="${clrLine}" stop-opacity="0.01"/>
        </linearGradient>
      </defs>
      ${grid}${xLbl}
      <path d="${fillPath}" fill="url(#${uid}g)" stroke="none"/>
      <path d="${linePath}" fill="none" stroke="${clrLine}" stroke-width="2.2" stroke-linejoin="round" stroke-linecap="round"/>
      <circle cx="${xs[0].toFixed(1)}" cy="${ys[0].toFixed(1)}" r="5" fill="#0d1117" stroke="${clrLine}" stroke-width="2"/>
      <circle cx="${xs[xs.length-1].toFixed(1)}" cy="${ys[ys.length-1].toFixed(1)}" r="5.5" fill="${clrLine}" stroke="${clrLine}" stroke-width="2"/>
      <line id="${uid}x" x1="0" y1="${PT}" x2="0" y2="${PT+cH}" stroke="#484f58" stroke-width="1" stroke-dasharray="3,2" opacity="0"/>
      <circle id="${uid}d" r="5" fill="#0d1117" stroke="${clrLine}" stroke-width="2" opacity="0"/>
    </svg>
    <div style="position:absolute;left:${PL}px;top:2px;font-size:10px;color:#8b949e;line-height:1.4;pointer-events:none">
        <div>${fmt10(firstTime)}</div><div style="color:#c9d1d9;font-weight:600">${fmtMoney(start_balance)}</div>
    </div>
    <div style="position:absolute;right:${PR}px;top:2px;font-size:10px;color:#8b949e;text-align:right;line-height:1.4;pointer-events:none">
        <div>${fmt10(lastTime)}</div><div style="color:${clrLine};font-weight:700">${fmtMoney(end_balance)}</div>
    </div>
    <div id="${uid}t" style="position:absolute;display:none;background:#1c2128;border:1px solid #30363d;border-radius:8px;padding:8px 12px;font-size:12px;pointer-events:none;min-width:148px;box-shadow:0 4px 16px rgba(0,0,0,.5)"></div>
    </div>
    <script>(function(){var d=${ptData};window.__eq=window.__eq||{};window.__eq['${uid}']={pts:d,clr:'${clrLine}',W:${W},H:${H},PT:${PT},PB:${PB},PL:${PL},PR:${PR}};})();<${'/'}script>`;

    const statsHtml = `<div style="display:flex;gap:8px;margin-top:12px;flex-wrap:wrap">
        <div style="flex:1;min-width:70px;background:#0d1117;border:1px solid #21262d;border-radius:8px;padding:8px 10px;text-align:center">
            <div style="font-size:10px;color:#8b949e">Số lệnh</div>
            <div style="font-size:18px;font-weight:700;color:#c9d1d9">${trade_count ?? 0}</div>
        </div>
        <div style="flex:1;min-width:80px;background:#0d1117;border:1px solid #21262d;border-radius:8px;padding:8px 10px;text-align:center">
            <div style="font-size:10px;color:#8b949e">Balance đầu</div>
            <div style="font-size:13px;font-weight:700;color:#c9d1d9">${fmtMoney(start_balance)}</div>
        </div>
        <div style="flex:1;min-width:80px;background:#0d1117;border:1px solid #21262d;border-radius:8px;padding:8px 10px;text-align:center">
            <div style="font-size:10px;color:#8b949e">Hiện tại</div>
            <div style="font-size:13px;font-weight:700;color:${clrLine}">${fmtMoney(end_balance)}</div>
        </div>
        <div style="flex:1;min-width:80px;background:#0d1117;border:1px solid #21262d;border-radius:8px;padding:8px 10px;text-align:center">
            <div style="font-size:10px;color:#8b949e">Period Net</div>
            <div style="font-size:13px;font-weight:700;color:${clrText}">${sign}${fmtMoney(displayedNet)}</div>
        </div>
    </div>`;

    wrap.innerHTML = rangeHtml + headerHtml + svgHtml + statsHtml;
}

function eqMM(e, uid) {
    const info = window.__eq && window.__eq[uid];
    if (!info) return;
    const svg  = document.getElementById(uid);
    if (!svg) return;
    const rect = svg.getBoundingClientRect();
    const mx   = (e.clientX - rect.left) * (info.W / rect.width);
    let closest = 0, minD = Infinity;
    info.pts.forEach((p, i) => { const d = Math.abs(p.x - mx); if (d < minD) { minD = d; closest = i; } });
    const pt = info.pts[closest];
    const xh = document.getElementById(uid + 'x');
    const hd = document.getElementById(uid + 'd');
    if (xh) { xh.setAttribute('x1', pt.x); xh.setAttribute('x2', pt.x); xh.setAttribute('opacity', '1'); }
    if (hd) { hd.setAttribute('cx', pt.x); hd.setAttribute('cy', pt.y); hd.setAttribute('opacity', '1'); }
    const tip = document.getElementById(uid + 't');
    if (!tip) return;
    const fm  = v => v >= 1000 ? '$'+v.toLocaleString('en-US',{minimumFractionDigits:2,maximumFractionDigits:2}) : '$'+v.toFixed(2);
    const pc  = pt.pnl >= 0 ? '#3fb950' : '#f85149';
    const sg  = pt.pnl >= 0 ? '+' : '';
    let inner = `<div style="color:#8b949e;font-size:10px;margin-bottom:4px">${pt.time.substring(0,16)}</div>
        <div style="font-size:15px;font-weight:700;color:#c9d1d9;margin-bottom:4px">${fm(pt.balance)}</div>`;
    if (pt.symbol) inner += `<div style="font-size:11px;color:${pc}">${sg}${fm(pt.pnl)} (${sg}${pt.pnl_pct.toFixed(2)}%)</div>
        <div style="font-size:10px;color:#8b949e;margin-top:2px">${pt.symbol} ${pt.side}</div>`;
    tip.innerHTML = inner;
    const wEl = document.getElementById(uid + 'wrap');
    const wR  = wEl ? wEl.getBoundingClientRect() : rect;
    let tl = e.clientX - wR.left + 14;
    if (tl + 160 > wR.width) tl = e.clientX - wR.left - 162;
    tip.style.left = tl + 'px';
    tip.style.top  = (e.clientY - wR.top - 20) + 'px';
    tip.style.display = 'block';
}

function eqML(uid) {
    const xh = document.getElementById(uid + 'x');
    const hd = document.getElementById(uid + 'd');
    const tip = document.getElementById(uid + 't');
    if (xh) xh.setAttribute('opacity','0');
    if (hd) hd.setAttribute('opacity','0');
    if (tip) tip.style.display = 'none';
}

// ── MACRO ECONOMIC CALENDAR ─────────────────────────────────
let _macroCalendarData = null;
let _macroCalendarFilter = 'upcoming';
let _macroCalendarExpanded = false;
let _macroCalendarFetching = false;

function _macroEsc(value) {
    return String(value === null || value === undefined ? '' : value)
        .replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;')
        .replace(/"/g,'&quot;').replace(/'/g,'&#39;');
}
function _macroHttps(value) {
    try {
        const parsed = new URL(String(value || ''), window.location.href);
        return parsed.protocol === 'https:' ? parsed.href : null;
    } catch (_) { return null; }
}
function _macroDate(value) {
    const parsed = new Date(value || '');
    return Number.isNaN(parsed.getTime()) ? null : parsed;
}
function _macroVnTime(value) {
    const parsed = _macroDate(value);
    if (!parsed) return 'Chưa xác định';
    return new Intl.DateTimeFormat('vi-VN', {
        timeZone:'Asia/Ho_Chi_Minh', weekday:'short', day:'2-digit', month:'2-digit',
        year:'numeric', hour:'2-digit', minute:'2-digit', hour12:false
    }).format(parsed);
}
function _macroCountdown(value) {
    const parsed = _macroDate(value);
    if (!parsed) return 'Chưa xác định';
    const seconds = Math.floor((parsed.getTime() - Date.now()) / 1000);
    const past = seconds < 0;
    const absolute = Math.abs(seconds);
    const days = Math.floor(absolute / 86400);
    const hours = Math.floor((absolute % 86400) / 3600);
    const minutes = Math.floor((absolute % 3600) / 60);
    const secs = absolute % 60;
    const body = days > 0 ? `${days}ng ${hours}h` : (hours > 0 ? `${hours}h ${minutes}p` : `${minutes}p ${secs}gi`);
    return past ? `đã qua ${body}` : `còn ${body}`;
}
function _macroValue(event, key) {
    const value = event[key];
    if (value === null || value === undefined || value === '')
        return 'Chưa có';
    const text = String(value), unit = String(event.unit || '');
    return unit && text.trim().endsWith(unit) ? text : text + unit;
}
function _macroDirection(direction) {
    const value = String(direction || 'MIXED').toUpperCase();
    if (value === 'BULLISH') return {cls:'bull', icon:'↑', text:'BULLISH'};
    if (value === 'BEARISH') return {cls:'bear', icon:'↓', text:'BEARISH'};
    return {cls:'mixed', icon:'↕', text:'MIXED'};
}
function setMacroCalendarFilter(filter) {
    _macroCalendarFilter = filter;
    renderMacroCalendar();
}
function toggleMacroCalendarRange() {
    _macroCalendarExpanded = !_macroCalendarExpanded;
    renderMacroCalendar();
}
async function fetchMacroCalendar() {
    if (_macroCalendarFetching) return;
    _macroCalendarFetching = true;
    try {
        const response = await fetch('/api/macro-calendar');
        const data = await response.json();
        if (data && Array.isArray(data.events)) {
            _macroCalendarData = data;
            renderMacroCalendar();
        }
    } catch (_) {
        const el = document.getElementById('macro-calendar-list');
        if (el && !_macroCalendarData) el.textContent = 'Không đọc được cache lịch vĩ mô.';
    } finally { _macroCalendarFetching = false; }
}
async function refreshMacroCalendar() {
    const button = document.getElementById('macro-calendar-refresh-btn');
    if (button) { button.disabled = true; button.textContent = '⏳ Đã xếp lịch...'; }
    try {
        const response = await fetch('/api/macro-calendar/refresh', {
            method:'POST', headers:{'Content-Type':'application/json'}, body:'{}'
        });
        const data = await response.json();
        if (data && data.snapshot) _macroCalendarData = data.snapshot;
        renderMacroCalendar();
        toast(data.queued ? 'Đã yêu cầu cập nhật nền' : 'Đang có lượt cập nhật nền', true);
    } catch (_) { toast('Không thể yêu cầu cập nhật lịch', false); }
    finally {
        if (button) { button.disabled = false; button.innerHTML = '&#x21BB; Cập nhật lịch'; }
    }
}
function _updateMacroCountdowns() {
    document.querySelectorAll('[data-macro-time]').forEach(el => {
        el.textContent = _macroCountdown(el.getAttribute('data-macro-time'));
    });
}
function renderMacroCalendar() {
    const root = document.getElementById('macro-calendar-list');
    if (!root || !_macroCalendarData) return;
    const all = Array.isArray(_macroCalendarData.events) ? _macroCalendarData.events : [];
    const now = Date.now();
    const horizon = 14 * 86400000;
    const recentWindow = 24 * 3600000;
    const isRecentReleased = event => {
        if (event.status !== 'released') return false;
        const scheduled = _macroDate(event.scheduled_at_utc);
        if (!scheduled) return false;
        const age = now - scheduled.getTime();
        return age >= 0 && age < recentWindow;
    };
    // A release stays in the main list for 24h, then moves to the archive tab.
    const upcoming = all.filter(e => e.status !== 'released' || isRecentReleased(e));
    const released = all.filter(e => e.status === 'released' && !isRecentReleased(e));
    const counts = {upcoming:upcoming.length, released:released.length, high:all.filter(e => e.impact === 'HIGH').length};
    const filters = document.getElementById('macro-calendar-filters');
    if (filters) filters.innerHTML = [
        ['upcoming','Sắp tới / mới ra',counts.upcoming], ['released','Đã công bố >24h',counts.released], ['high','🔴 High',counts.high]
    ].map(([key,label,count]) => `<div class="news-chip ${key==='high'?'impact-chip':''} ${_macroCalendarFilter===key?'active':''}" onclick="setMacroCalendarFilter('${key}')">${label} <span style="opacity:.6">${count}</span></div>`).join('');

    let rows = all.filter(event => {
        const recent = isRecentReleased(event);
        if (_macroCalendarFilter === 'released' && (event.status !== 'released' || recent)) return false;
        if (_macroCalendarFilter === 'upcoming' && event.status === 'released' && !recent) return false;
        if (_macroCalendarFilter === 'high' && event.impact !== 'HIGH') return false;
        if (recent) return true;
        if (_macroCalendarExpanded) return true;
        const scheduled = _macroDate(event.scheduled_at_utc);
        if (!scheduled) return false;
        const delta = scheduled.getTime() - now;
        return event.status === 'released' ? delta >= -horizon : delta <= horizon && delta >= -3600000;
    }).sort((a,b) => {
        const ar = isRecentReleased(a), br = isRecentReleased(b);
        const at = _macroDate(a.scheduled_at_utc)?.getTime() || 0;
        const bt = _macroDate(b.scheduled_at_utc)?.getTime() || 0;
        if (ar !== br) return ar ? -1 : 1;
        return ar ? bt - at : at - bt;
    });

    const status = document.getElementById('macro-calendar-updated');
    if (status) {
        const age = _macroCalendarData.age_seconds;
        const ageLabel = age === null || age === undefined ? 'chưa có cache' : `cache ${_newsAgo(Math.floor(Date.now()/1000)-age)} trước`;
        const flags = [];
        const oddsAt = _macroDate(_macroCalendarData.odds_refreshed_at);
        if (oddsAt) flags.push(`tỷ lệ cược ${_newsAgo(Math.floor(oddsAt.getTime()/1000))} trước`);
        const actualAt = _macroDate(_macroCalendarData.actual_refreshed_at);
        if (actualAt) flags.push(`Actual kiểm tra ${_newsAgo(Math.floor(actualAt.getTime()/1000))} trước`);
        if (_macroCalendarData.refreshing) flags.push('đang cập nhật nền');
        if (_macroCalendarData.stale) flags.push('⚠ dữ liệu cũ');
        const errors = Object.keys(_macroCalendarData.source_errors || {}).length;
        if (errors) flags.push(`⚠ ${errors} nguồn lỗi`);
        status.textContent = [ageLabel, ...flags].join(' · ');
    }
    if (!rows.length) {
        const error = _macroCalendarData.error ? ` ${_macroCalendarData.error}` : '';
        root.innerHTML = `<div style="color:#8b949e;font-size:11px;padding:8px">Không có sự kiện trong phạm vi này.${_macroEsc(error)}</div>` +
            `<button class="macro-more" onclick="toggleMacroCalendarRange()">${_macroCalendarExpanded?'Chỉ xem 14 ngày':'Mở rộng toàn bộ cache'}</button>`;
        return;
    }
    const pct = p => (Number(p || 0) * 100).toFixed(0) + '%';
    const LEAN = {
        UP:{cls:'up', icon:'🟢', text:'BTC DỰ KIẾN TĂNG'}, DOWN:{cls:'down', icon:'🔴', text:'BTC DỰ KIẾN GIẢM'},
        FLAT:{cls:'flat', icon:'⚪', text:'BTC DỰ KIẾN ĐI NGANG'}, BALANCED:{cls:'balanced', icon:'🟡', text:'BTC CHƯA RÕ HƯỚNG'}
    };
    const leanOf = (up, down, flat) => flat > Math.max(up, down) ? 'FLAT'
        : (Math.abs(up - down) < 0.05 ? 'BALANCED' : (up > down ? 'UP' : 'DOWN'));
    const reactWord = d => d === 'BULLISH' ? '<span class="macro-up">BTC tăng</span>'
        : (d === 'BEARISH' ? '<span class="macro-down">BTC giảm</span>' : '<span class="macro-mixed">chưa rõ</span>');
    const ruleHtml = event => {
        if (event.category === 'FOMC_RATE')
            return 'Fed tăng lãi suất → <span class="macro-down">BTC giảm</span> · Fed hạ → <span class="macro-up">BTC tăng</span>';
        const s = event.scenarios || {};
        return `Ra cao hơn dự báo → ${reactWord((s.higher||{}).btc_direction)} · thấp hơn → ${reactWord((s.lower||{}).btc_direction)}`;
    };
    const pctParts = b => {
        const keys = ['down','flat','up'];
        const vals = keys.map(k => Math.max(0, Number(b[k] || 0)));
        const total = vals.reduce((a,v) => a+v, 0);
        if (!total) return {down:0,flat:0,up:0};
        const raw = vals.map(v => v / total * 100);
        const out = raw.map(Math.floor);
        let left = 100 - out.reduce((a,v) => a+v, 0);
        [...keys.keys()].sort((a,b) => (raw[b]-out[b])-(raw[a]-out[a])).slice(0,left).forEach(i => out[i]++);
        return Object.fromEntries(keys.map((k,i) => [k,out[i]]));
    };
    const splitHtml = b => {
        const p = pctParts(b);
        return `<div class="macro-bar"><div class="dn" style="width:${p.down}%"></div><div class="fl" style="width:${p.flat}%"></div><div class="upb" style="width:${p.up}%"></div></div>
          <div class="macro-bar-legend"><span class="macro-down">🔴 BTC giảm ${p.down}%</span><span class="macro-flat">⚪ Đi ngang ${p.flat}%</span><span class="macro-up">🟢 BTC tăng ${p.up}%</span></div>`;
    };
    const biasHtml = (event, bias) => {
        const title = _macroEsc(event.short_title || event.title || 'chỉ số');
        const heading = event.status === 'released' ? `Dự đoán trước tin — ${title}` : `Tác động riêng — ${title}`;
        if (!bias) return '';
        if (!bias.available)
            return `<div class="macro-bias"><div class="macro-bias-head"><span>🎯 ${heading}</span><span class="macro-lean none">—</span></div><div class="macro-meta" style="margin-top:4px">${_macroEsc(bias.reason || 'Chưa có dữ liệu')}</div></div>`;
        const l = LEAN[bias.lean] || LEAN.BALANCED;
        const basis = bias.basis === 'forecast'
            ? `Kalshi: ra cao hơn ${_macroEsc(bias.reference)} ${pct(bias.p_higher)}${bias.p_inline ? ' · đúng ' + pct(bias.p_inline) : ''} · thấp hơn ${pct(bias.p_lower)}${bias.approx ? ' (ước tính)' : ''}`
            : (bias.basis === 'outcomes' ? 'Kalshi: ' + (bias.outcomes || []).filter(o => o.prob >= 0.01).slice(0, 3).map(o =>
                _macroEsc(String(o.label).replace('Fed maintains rate','Fed giữ nguyên').replace('Hike','Fed tăng').replace('Cut','Fed hạ')) + ' ' + pct(o.prob)).join(' · ') : '');
        return `<div class="macro-bias"><div class="macro-bias-head"><span>🎯 ${heading}</span><span class="macro-lean ${l.cls}">${l.icon} ${l.text}</span></div>
          ${splitHtml(bias)}<div class="macro-meta" style="margin-top:4px">${basis}${bias.stale ? ' · tỷ lệ từ lần cập nhật trước' : ''}</div></div>`;
    };

    const actualDirection = event => {
        if (event.actual === null || event.actual === undefined || event.actual === '') return null;
        const direction = String(event.surprise_direction || '').toUpperCase();
        return direction === 'BULLISH' ? 'UP' : (direction === 'BEARISH' ? 'DOWN' : (direction === 'INLINE' ? 'FLAT' : null));
    };
    const actualResultHtml = event => {
        if (event.status !== 'released') return '';
        const direction = actualDirection(event);
        if (!direction)
            return `<div class="macro-result waiting">⏳ <b>Đang chờ kết quả Actual</b> · tự kiểm tra TradingView mỗi phút</div>`;
        const l = LEAN[direction];
        return `<div class="macro-result ${l.cls}"><b>${l.icon} KẾT QUẢ: ${l.text}</b><br>Actual <b>${_macroEsc(_macroValue(event,'actual'))}</b> so với Forecast <b>${_macroEsc(_macroValue(event,'forecast') !== 'Chưa có' ? _macroValue(event,'forecast') : (event.actual_forecast || 'Chưa có'))}</b></div>`;
    };

    // For 24h after release, the newest result replaces the upcoming banner.
    const recentEvents = all.filter(e => isRecentReleased(e) && e.category !== 'FED_PRESS_CONFERENCE')
        .sort((a,b) => (_macroDate(b.scheduled_at_utc)?.getTime() || 0) - (_macroDate(a.scheduled_at_utc)?.getTime() || 0));
    const nextEvents = all.filter(e => e.status !== 'released' && e.category !== 'FED_PRESS_CONFERENCE')
        .sort((a,b) => (_macroDate(a.scheduled_at_utc)?.getTime() || 0) - (_macroDate(b.scheduled_at_utc)?.getTime() || 0));
    let bannerHtml = '';
    const showActiveBanner = _macroCalendarFilter !== 'released';
    const recentHigh = showActiveBanner ? recentEvents[0] : null;
    const nextHigh = showActiveBanner ? (nextEvents.find(e => e.impact === 'HIGH') || nextEvents[0]) : null;
    const anchor = recentHigh || nextHigh;
    if (anchor) {
        const showingResult = Boolean(recentHigh);
        const when = anchor.scheduled_at_utc;
        const sourceRows = showingResult ? recentEvents : nextEvents;
        const group = sourceRows.filter(e => e.scheduled_at_utc === when);
        const names = group.map(e => _macroEsc(e.short_title || e.title)).join(' + ');
        if (showingResult) {
            let upWeight = 0, downWeight = 0, flatWeight = 0, known = 0;
            const resultRows = group.map(event => {
                const direction = actualDirection(event);
                const title = _macroEsc(event.short_title || event.title);
                if (!direction) return `<div>⏳ ${title}: đang chờ Actual</div>`;
                const weight = event.impact === 'HIGH' ? 2 : 1;
                if (direction === 'UP') upWeight += weight;
                else if (direction === 'DOWN') downWeight += weight;
                else flatWeight += weight;
                known += 1;
                const l = LEAN[direction];
                const comparisonForecast = _macroValue(event,'forecast') !== 'Chưa có' ? _macroValue(event,'forecast') : event.actual_forecast || 'Chưa có';
                return `<div>${l.icon} ${title}: Actual <b>${_macroEsc(_macroValue(event,'actual'))}</b> / Forecast ${_macroEsc(comparisonForecast)} → <b>${l.text}</b></div>`;
            }).join('');
            let resultKey = null;
            if (known) {
                if (flatWeight > Math.max(upWeight, downWeight)) resultKey = 'FLAT';
                else if (upWeight === downWeight) resultKey = 'BALANCED';
                else resultKey = upWeight > downWeight ? 'UP' : 'DOWN';
            }
            const resultBadge = resultKey
                ? `<span class="macro-lean ${LEAN[resultKey].cls}">${LEAN[resultKey].icon} ${LEAN[resultKey].text}</span>`
                : '<span class="macro-lean balanced">⏳ ĐANG CHỜ ACTUAL</span>';
            bannerHtml = `<div class="macro-next lean-${resultKey ? LEAN[resultKey].cls : 'balanced'}">
              <div class="macro-bias-head"><span>📣 <b>KẾT QUẢ VỪA CÔNG BỐ: ${names}</b> · ${_macroEsc(_macroVnTime(when))}</span>${resultBadge}</div>
              <div class="macro-result ${resultKey ? LEAN[resultKey].cls : 'waiting'}" style="margin-top:7px">${resultRows}</div>
              <div class="macro-meta" style="margin-top:5px">Tin này được giữ trên đầu 24 giờ, sau đó tự chuyển sang “Đã công bố &gt;24h”.</div></div>`;
        } else {
            let tw = 0, up = 0, down = 0, flat = 0;
            group.forEach(event => {
                const bias = event.btc_bias;
                if (!bias || !bias.available) return;
                const weight = event.impact === 'HIGH' ? 2 : 1;
                tw += weight; up += weight * bias.up; down += weight * bias.down; flat += weight * bias.flat;
            });
            let right = '<span class="macro-lean none">Chưa có tỷ lệ</span>';
            let cls = 'none', bar = '';
            if (tw > 0) {
                const aggregate = {up:up/tw, down:down/tw, flat:flat/tw};
                const lean = LEAN[leanOf(aggregate.up, aggregate.down, aggregate.flat)];
                cls = lean.cls;
                right = `<span class="macro-lean ${lean.cls}">${lean.icon} ${lean.text}</span>`;
                bar = splitHtml(aggregate);
            }
            const scope = group.length > 1 ? `DỰ ĐOÁN TỔNG HỢP ${group.length} CHỈ SỐ` : 'DỰ ĐOÁN BTC CHO CHỈ SỐ NÀY';
            const explanation = group.length > 1
                ? `<div class="macro-meta" style="margin-top:5px">${scope} = trung bình theo mức impact. Mỗi thẻ bên dưới là tác động riêng nên phần trăm có thể khác.</div>` : '';
            bannerHtml = `<div class="macro-next lean-${cls}">
              <div class="macro-bias-head"><span>⏭ Tin kế tiếp: <b>${names}</b> · ${_macroEsc(_macroVnTime(when))} · <span data-macro-time="${_macroEsc(when)}">${_macroEsc(_macroCountdown(when))}</span></span></div>
              <div class="macro-bias-head" style="margin-top:7px"><span>🎯 ${scope}</span>${right}</div>${bar}${explanation}</div>`;
        }
    }

    const cards = rows.map(event => {
        const high = event.impact === 'HIGH';
        const bias = event.btc_bias;
        const recentRelease = isRecentReleased(event);
        const leanCls = bias && bias.available ? 'lean-' + (LEAN[bias.lean] || LEAN.BALANCED).cls : '';
        const tentative = event.status === 'tentative' || event.timing_confirmed === false;
        const sourceUrl = _macroHttps(event.source_url);
        const source = sourceUrl
            ? `<a class="macro-source" target="_blank" rel="noopener noreferrer" href="${_macroEsc(sourceUrl)}">${_macroEsc(event.source || event.provider || 'Nguồn chính thức')}</a>`
            : `<span>${_macroEsc(event.source || 'Không có liên kết nguồn')}</span>`;
        const scenarios = event.scenarios || {};
        const scenarioHtml = ['higher','lower'].map(key => {
            const scenario = scenarios[key] || {};
            const label = key === 'higher' ? 'Ra cao hơn dự báo' : 'Ra thấp hơn dự báo';
            return `<div class="macro-scenario"><b>${label}</b> → ${reactWord(scenario.btc_direction)}<br>${_macroEsc(scenario.rationale || '')}</div>`;
        }).join('');
        const scheduleLabel = event.schedule_method === 'derived' ? 'giờ suy ra từ chính sách công bố' :
            (event.schedule_method === 'recurring' ? 'lịch định kỳ' : 'lịch chính thức');
        const extras = (event.consensus_extra || []).map(x =>
            `<div>${_macroEsc(x.label || '')}: dự báo <b>${_macroEsc(x.forecast || 'chưa có')}</b> · kỳ trước <b>${_macroEsc(x.previous || 'chưa có')}</b></div>`).join('');
        const oddsHtml = (event.market_odds || []).map(o => {
            const link = _macroHttps(o.url);
            const head = link
                ? `<a class="macro-source" target="_blank" rel="noopener noreferrer" href="${_macroEsc(link)}">${_macroEsc(o.question || 'Kalshi')}</a>`
                : _macroEsc(o.question || 'Kalshi');
            const body = o.kind === 'outcomes'
                ? (o.outcomes || []).slice(0, 4).map(x => `${_macroEsc(x.label)} <b>${pct(x.prob)}</b>`).join(' · ')
                : (o.thresholds || []).slice(0, 6).map(t => `${_macroEsc(t.label)} <b>${pct(t.prob)}</b>`).join(' · ');
            return `<div>🎲 ${head}: ${body}</div>`;
        }).join('');
        const consUrl = _macroHttps(event.enrichment_source_url);
        const consProvider = event.enrichment_provider
            ? (consUrl ? `<a class="macro-source" target="_blank" rel="noopener noreferrer" href="${_macroEsc(consUrl)}">${_macroEsc(event.enrichment_provider)}</a>` : _macroEsc(event.enrichment_provider))
            : '';
        const actualUrl = _macroHttps(event.actual_source_url);
        const actualSource = actualUrl ? `<a class="macro-source" target="_blank" rel="noopener noreferrer" href="${_macroEsc(actualUrl)}">TradingView</a>` : '';
        return `<article class="macro-event ${high?'high':''} ${leanCls} ${recentRelease?'just-released':(event.status==='released'?'released':'')}">
          <div class="macro-event-top"><div class="macro-event-title">${_macroEsc(event.short_title || event.title || 'Sự kiện')}</div><span class="macro-badge ${high?'high':'medium'}">${_macroEsc(event.impact || 'MEDIUM')}</span></div>
          <div class="macro-meta"><b>🇻🇳 ${_macroEsc(_macroVnTime(event.scheduled_at_utc))}</b> · <span data-macro-time="${_macroEsc(event.scheduled_at_utc || '')}">${_macroEsc(_macroCountdown(event.scheduled_at_utc))}</span>${tentative?' · <span class="macro-mixed">⚠ giờ dự kiến</span>':''}${recentRelease?' · <span class="macro-source">📣 vừa công bố · giữ trên đầu 24h</span>':(event.status==='released'?' · đã lưu trữ':'')}</div>
          <div class="macro-values"><div class="macro-value"><span>Dự báo</span><b>${_macroEsc(_macroValue(event,'forecast'))}</b></div><div class="macro-value"><span>Kỳ trước</span><b>${_macroEsc(_macroValue(event,'previous'))}</b></div><div class="macro-value"><span>Thực tế</span><b>${_macroEsc(_macroValue(event,'actual'))}</b></div></div>
          ${actualResultHtml(event)}
          ${biasHtml(event, bias)}
          <div class="macro-rule">${ruleHtml(event)}</div>
          <details class="macro-details"><summary>Chi tiết</summary>
            <div class="macro-meta">${_macroEsc(event.title || '')}${event.subtitle ? ' — ' + _macroEsc(event.subtitle) : ''}<br>${_macroEsc(scheduleLabel)} · Nguồn lịch: ${source}${consProvider ? ' · Dự báo: ' + consProvider : ''}${actualSource ? ' · Actual: ' + actualSource : ''}</div>
            ${extras ? `<div class="macro-meta">${extras}</div>` : ''}
            ${oddsHtml ? `<div class="macro-meta">${oddsHtml}</div>` : ''}
            <div class="macro-scenarios">${scenarioHtml}</div>
          </details>
        </article>`;
    }).join('');
    root.innerHTML = `${bannerHtml}<div class="macro-cal-grid">${cards}</div><div class="macro-meta" style="margin-top:6px">Tỷ lệ = giá cược Kalshi so với dự báo Forex Factory; hướng BTC là phản ứng thường gặp, không chắc chắn.</div><button class="macro-more" onclick="toggleMacroCalendarRange()">${_macroCalendarExpanded?'Chỉ xem 14 ngày':'Mở rộng toàn bộ cache'}</button>`;
    _updateMacroCountdowns();
}

// ── TIN TỨC THỊ TRƯỜNG ──────────────────────────────────────
let _newsFilter = 'all';
let _newsLimit = 12;

// map nhãn từ backend -> class CSS + chữ hiển thị
const _NEWS_TAG_MAP = {
    'MACRO':      {cls:'MACRO', txt:'FED / MACRO'},
    'QUY ĐỊNH':   {cls:'REG',   txt:'QUY ĐỊNH'},
    'ETF':        {cls:'ETF',   txt:'ETF'},
    'THANH LÝ':   {cls:'DUMP',  txt:'XẢ MẠNH'},
    'TĂNG MẠNH':  {cls:'PUMP',  txt:'TĂNG MẠNH'},
    'HACK':       {cls:'HACK',  txt:'HACK'},
};

// Thứ tự ưu tiên sort: HIGH trước MEDIUM trước LOW, cùng impact thì mới nhất trước
const _IMPACT_ORDER = {HIGH: 0, MEDIUM: 1, LOW: 2};

function _newsAgo(ts) {
    if (!ts) return '–';
    const s = Math.max(0, Math.floor(Date.now()/1000 - ts));
    if (s < 60)    return s + 'gi';
    if (s < 3600)  return Math.floor(s/60) + 'p';
    if (s < 86400) return Math.floor(s/3600) + 'h';
    return Math.floor(s/86400) + 'ng';
}

async function fetchNews(force) {
    try {
        const r = await fetch('/api/news' + (force ? '?force=1' : ''));
        const d = await r.json();
        if (d && d.items) { _newsData = d; renderNews(); }
    } catch(e) {
        const el = document.getElementById('news-list');
        if (el && !_newsData) el.innerHTML =
            `<div style="color:#8b949e;font-size:13px">Không tải được tin tức</div>`;
    }
}

async function refreshNews() {
    const btn = document.getElementById('news-refresh-btn');
    if (btn) { btn.textContent = '⏳ Đang tải...'; btn.disabled = true; }
    await fetchNews(true);
    if (btn) { btn.innerHTML = '&#x21BB; Làm mới'; btn.disabled = false; }
}

function setNewsFilter(f) {
    _newsFilter = f;
    _newsLimit = 12;
    renderNews();
}

function moreNews() { _newsLimit += 15; renderNews(); }

function renderNews() {
    const el = document.getElementById('news-list');
    if (!el || !_newsData) return;
    const all = _newsData.items || [];

    // Đếm cho từng filter
    const cnt = {
        all:    all.length,
        HIGH:   all.filter(n => n.impact === 'HIGH').length,
        MACRO:  all.filter(n => n.tags.includes('MACRO')).length,
        REG:    all.filter(n => n.tags.includes('QUY ĐỊNH')).length,
        ETF:    all.filter(n => n.tags.includes('ETF')).length,
        RISK:   all.filter(n => n.tags.includes('THANH LÝ') || n.tags.includes('HACK')).length,
        BTC:    all.filter(n => n.coins.includes('BTC')).length,
        ETH:    all.filter(n => n.coins.includes('ETH')).length,
    };

    const chips = [
        ['all',   'Tất cả',            cnt.all,   ''],
        ['HIGH',  '🔴 High Impact',     cnt.HIGH,  'impact-chip'],
        ['MACRO', '🏛 Fed/Macro',       cnt.MACRO, ''],
        ['REG',   '⚖️ Quy định',        cnt.REG,   ''],
        ['ETF',   '📊 ETF',             cnt.ETF,   ''],
        ['RISK',  '⚠️ Rủi ro',          cnt.RISK,  ''],
        ['BTC',   'BTC',               cnt.BTC,   ''],
        ['ETH',   'ETH',               cnt.ETH,   ''],
    ];
    const fEl = document.getElementById('news-filters');
    if (fEl) {
        fEl.innerHTML = chips.map(([k, label, c, extra]) =>
            `<div class="news-chip ${extra} ${_newsFilter===k?'active':''}"
                  onclick="setNewsFilter('${k}')">${label} <span style="opacity:.6">${c}</span></div>`
        ).join('');
    }

    // Lọc
    let rows = all;
    if      (_newsFilter === 'HIGH')  rows = all.filter(n => n.impact === 'HIGH');
    else if (_newsFilter === 'MACRO') rows = all.filter(n => n.tags.includes('MACRO'));
    else if (_newsFilter === 'REG')   rows = all.filter(n => n.tags.includes('QUY ĐỊNH'));
    else if (_newsFilter === 'ETF')   rows = all.filter(n => n.tags.includes('ETF'));
    else if (_newsFilter === 'RISK')  rows = all.filter(n => n.tags.includes('THANH LÝ') || n.tags.includes('HACK'));
    else if (_newsFilter === 'BTC' || _newsFilter === 'ETH')
        rows = all.filter(n => n.coins.includes(_newsFilter));

    // Sort: HIGH impact luôn lên đầu, cùng level thì mới nhất trước
    rows = [...rows].sort((a, b) => {
        const ia = _IMPACT_ORDER[a.impact] ?? 2;
        const ib = _IMPACT_ORDER[b.impact] ?? 2;
        if (ia !== ib) return ia - ib;
        return (b.ts || 0) - (a.ts || 0);
    });

    // Cập nhật thời điểm + cảnh báo nguồn lỗi
    const uEl = document.getElementById('news-updated');
    if (uEl) {
        let t = _newsData.updated ? ('cập nhật ' + _newsAgo(_newsData.updated) + ' trước') : '';
        if (_newsData.errors && _newsData.errors.length)
            t += ` · ⚠️ ${_newsData.errors.length} nguồn lỗi`;
        uEl.textContent = t;
    }

    if (rows.length === 0) {
        el.innerHTML = `<div style="color:#8b949e;font-size:13px;padding:10px 0">Không có tin nào khớp bộ lọc</div>`;
        return;
    }

    const shown = rows.slice(0, _newsLimit);
    let html = `<div class="news-list">`;
    shown.forEach(n => {
        const impact   = n.impact || 'LOW';
        const isMacro  = n.tags.includes('MACRO');
        const isDanger = n.tags.includes('THANH LÝ') || n.tags.includes('HACK');
        const isHigh   = impact === 'HIGH';

        // Class cho news-item: high-impact > danger > macro
        const cls = isHigh ? 'high-impact' : (isDanger ? 'danger' : (isMacro ? 'macro' : ''));

        // Impact badge — chỉ hiện HIGH và MEDIUM
        let impactBadge = '';
        if (impact === 'HIGH') {
            impactBadge = `<span class="news-impact-badge HIGH"><span class="impact-dot"></span>HIGH</span>`;
        } else if (impact === 'MEDIUM') {
            impactBadge = `<span class="news-impact-badge MEDIUM">MED</span>`;
        }

        let badges = n.tags.map(t => {
            const m = _NEWS_TAG_MAP[t];
            return m ? `<span class="news-tag ${m.cls}">${m.txt}</span>` : '';
        }).join('');
        badges += n.coins.map(c => `<span class="news-tag COIN">${c}</span>`).join('');

        const safeTitle = (n.title||'').replace(/</g,'&lt;').replace(/>/g,'&gt;');
        html += `
        <div class="news-item ${cls}">
            <div class="news-time">${_newsAgo(n.ts)}</div>
            <div class="news-body">
                <a class="news-title" href="${n.link}" target="_blank" rel="noopener noreferrer">${safeTitle}</a>
                <div class="news-meta">
                    <span class="news-src">${n.source}</span>
                    ${impactBadge}
                    ${badges}
                </div>
            </div>
        </div>`;
    });
    html += `</div>`;

    if (rows.length > shown.length) {
        html += `
        <div style="text-align:center;margin-top:8px">
          <button onclick="moreNews()"
                  style="background:#0d1117;border:1px solid #30363d;color:#8b949e;border-radius:6px;
                         padding:5px 16px;font-size:12px;cursor:pointer;font-family:inherit">
            &#x25BE; Xem thêm ${rows.length - shown.length} tin
          </button>
        </div>`;
    }
    el.innerHTML = html;
}

// ── PUMP NHẸ RADAR ──────────────────────────────────────────
let _pumpNheData = null;

async function togglePumpNheAutoShort(enabled) {
    const r = await apiPost('/api/pump-nhe/toggle_auto', {enabled: enabled});
    if (r && r.msg) toast(r.msg, r.ok);
    fetchPumpNhe();
}

async function savePumpNheConfig() {
    const score = parseInt(document.getElementById('pnhe-score-input')?.value || 60);
    const rise  = parseFloat(document.getElementById('pnhe-rise-input')?.value || 10);
    const r = await apiPost('/api/pump-nhe/config', {min_score: score, min_rise: rise});
    const msgEl = document.getElementById('pnhe-config-msg');
    if (msgEl) {
        msgEl.textContent = r.ok ? '✅ Đã lưu' : ('❌ ' + r.msg);
        msgEl.style.color = r.ok ? '#3fb950' : '#f85149';
        setTimeout(() => { if(msgEl) msgEl.textContent = ''; }, 3000);
    }
    if (r.ok) toast(r.msg, true);
    fetchPumpNhe();
}

async function fetchPumpNhe() {
    try {
        const r = await fetch('/api/pump-nhe/state');
        _pumpNheData = await r.json();
        renderPumpNhe(_pumpNheData);
    } catch(e) {}
}

async function addPumpNheCoin() {
    const inp = document.getElementById('pnhe-coin-input');
    let sym = (inp.value || '').trim().toUpperCase();
    if (!sym) return;
    if (!sym.endsWith('USDT')) sym += 'USDT';
    const r = await apiPost('/api/pump-nhe/add', {symbol: sym});
    if (r.ok) { inp.value = ''; fetchPumpNhe(); }
}

async function removePumpNheCoin(sym) {
    await apiPost('/api/pump-nhe/remove', {symbol: sym});
    fetchPumpNhe();
}

async function pumpNheManualLong(sym) {
    const coin = (_pumpNheData && _pumpNheData.coins || []).find(c => c.symbol === sym);
    const priceStr = coin && coin.price > 0 ? ` @ $${coin.price.toPrecision(5)}` : '';
    if (!confirm(`▲ LONG tay ${sym}${priceStr}?\nSL/TP tự động từ chart. Dùng MAX_ORDER_USDT + LEVERAGE từ config.`)) return;
    const r = await apiPost('/api/pump/coins/manual_long', {symbol: sym, usdt: 0, leverage: 0});
    if (r.ok) toast(r.msg, true);
}

async function pumpNheManualShort(sym) {
    const coin = (_pumpNheData && _pumpNheData.coins || []).find(c => c.symbol === sym);
    const priceStr = coin && coin.price > 0 ? ` @ $${coin.price.toPrecision(5)}` : '';
    if (!confirm(`▼ SHORT tay ${sym}${priceStr}?\nDùng MAX_ORDER_USDT + LEVERAGE từ config.`)) return;
    const r = await apiPost('/api/order', {symbol: sym, side: 'SHORT', usdt: 0, sl: 0, tp: 0, leverage: 0});
    if (r.ok) toast(r.msg, true);
}

function renderPumpNhe(d) {
    const el = document.getElementById('pump-nhe-root');
    if (!el || !d) return;

    const coins = d.coins || [];

    // level → màu / icon / text
    const meta = {
        strong: { col: '#f85149', bg: 'rgba(248,81,73,.1)',  icon: '🔴', txt: 'Pump mạnh'  },
        medium: { col: '#d29922', bg: 'rgba(210,153,34,.1)', icon: '🟡', txt: 'Pump vừa'   },
        soft:   { col: '#388bfd', bg: 'rgba(56,139,253,.1)', icon: '🔵', txt: 'Pump nhẹ'   },
        dump:   { col: '#a371f7', bg: 'rgba(163,113,247,.1)',icon: '🟣', txt: 'Đang dump'  },
        flat:   { col: '#484f58', bg: 'transparent',          icon: '⚫', txt: 'Đi ngang'   },
    };

    let html = `<div class="pnhe-wrap">`;

    // Header
    html += `
    <div class="pnhe-header">
      <div class="pnhe-title">
        <div class="pnhe-dot"></div>
        <span style="color:#388bfd;font-size:14px;font-weight:700;letter-spacing:2px">PUMP NHẸ RADAR</span>
        <span style="color:#1a3a5a;font-size:11px">${coins.length} coin · refresh 5s</span>
      </div>
      <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap">
        <label style="font-size:11px;display:flex;align-items:center;gap:5px;cursor:pointer">
          <input type="checkbox" id="pnhe-auto-short"
                 ${d.auto_short ? 'checked' : ''}
                 onchange="togglePumpNheAutoShort(this.checked)"
                 style="accent-color:#f85149">
          <span id="pnhe-auto-label" style="color:${d.auto_short ? '#f85149' : '#1a3a5a'}">
            ${d.auto_short ? '🔴 AUTO SHORT (nhẹ)' : '⏸ Alert only'}
          </span>
        </label>
        <span style="font-size:10px;color:#1a2a3d">score≥${d.min_score || 50} | rise≥${d.min_rise || 10}%</span>
        <input id="pnhe-coin-input" placeholder="BEATUSDT"
               style="width:110px;font-size:11px;background:#0a0d14;border-color:#1a2a3d;color:#388bfd"
               onkeydown="if(event.key==='Enter')addPumpNheCoin()">
        <button class="btn btn-sm" onclick="addPumpNheCoin()"
                style="background:#0d1a2a;color:#388bfd;border:1px solid #1a3a5a">+ Add</button>
      </div>
    </div>`;

    // Legend
    html += `
    <div style="display:flex;gap:10px;flex-wrap:wrap;margin-bottom:12px;font-size:10px">
      <span style="color:#f85149">🔴 ≥20% pump mạnh</span>
      <span style="color:#d29922">🟡 10-20% pump vừa</span>
      <span style="color:#388bfd">🔵 3-10% pump nhẹ</span>
      <span style="color:#a371f7">🟣 dump</span>
      <span style="color:#484f58">⚫ đi ngang</span>
    </div>

    <!-- Config panel -->
    <div style="background:#0a0d14;border:1px solid #1a2a3d;border-radius:7px;padding:8px 12px;
                margin-bottom:12px;display:flex;flex-wrap:wrap;align-items:center;gap:10px;font-size:11px">
      <span style="color:#484f58">⚙️ Config:</span>
      <label style="color:#1a3a5a;display:flex;align-items:center;gap:5px">
        Score ≥
        <input id="pnhe-score-input" type="number" min="30" max="90" value="${d.min_score || 60}"
               style="width:48px;background:#0d1117;border:1px solid #1a2a3d;color:#388bfd;
                      border-radius:4px;padding:2px 5px;font-size:11px;text-align:center">
      </label>
      <label style="color:#1a3a5a;display:flex;align-items:center;gap:5px">
        Rise ≥
        <input id="pnhe-rise-input" type="number" min="3" max="50" step="0.5" value="${d.min_rise || 10}"
               style="width:48px;background:#0d1117;border:1px solid #1a2a3d;color:#388bfd;
                      border-radius:4px;padding:2px 5px;font-size:11px;text-align:center">%
      </label>
      <button onclick="savePumpNheConfig()"
              style="background:#0d1a2a;color:#388bfd;border:1px solid #1a3a5a;border-radius:4px;
                     padding:2px 10px;font-size:11px;cursor:pointer;font-weight:700">💾 Lưu</button>
      <span id="pnhe-config-msg" style="font-size:10px;color:#3fb950"></span>
    </div>`;

    if (coins.length === 0) {
        html += `
        <div class="pnhe-empty">
          🔵 Thêm coin để theo dõi pump nhẹ<br>
          <span style="font-size:10px;color:#0d2040">BEAT · XRP · SOL · BNB · DOGE...</span>
        </div>`;
    } else {
        html += `<div class="pnhe-coin-list">`;

        coins.forEach(c => {
            const m        = meta[c.level] || meta.flat;
            const name     = c.symbol.replace('USDT', '');
            const pStr     = c.price > 0 ? (c.price >= 1 ? '$' + c.price.toFixed(4) : '$' + c.price.toFixed(6)) : '—';
            const chgSign  = c.change_pct >= 0 ? '+' : '';
            const chgStr   = `${chgSign}${c.change_pct.toFixed(2)}%`;
            const lowStr   = c.pump_from_low > 0 ? `↑${c.pump_from_low.toFixed(1)}% từ đáy` : '';
            // Bar width: dựa trên % thay đổi, max 50% → full bar
            const barPct   = Math.min(Math.abs(c.change_pct) / 50 * 100, 100);
            const barCol   = c.level === 'dump' ? '#a371f7' : m.col;
            const volStr   = c.volume_24h > 0
                ? (c.volume_24h >= 1e9 ? `$${(c.volume_24h/1e9).toFixed(1)}B`
                 : c.volume_24h >= 1e6 ? `$${(c.volume_24h/1e6).toFixed(0)}M`
                 : `$${(c.volume_24h/1e3).toFixed(0)}K`)
                : '';

            html += `
            <div class="pnhe-card ${c.level}">
              <div style="display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:6px">

                <!-- Left: coin info -->
                <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap">
                  <span style="font-size:13px;font-weight:700;color:${m.col};min-width:52px">${name}</span>
                  <span style="font-size:11px;color:#1a4a6a">${pStr}</span>
                  <span style="font-size:12px;font-weight:700;color:${m.col}">${chgStr}</span>
                  ${lowStr ? `<span style="font-size:10px;color:#1a5a3a">${lowStr}</span>` : ''}
                  <span style="font-size:10px;color:${m.col};background:${m.bg};padding:1px 6px;border-radius:3px">${m.icon} ${m.txt}</span>
                  ${volStr ? `<span style="font-size:10px;color:#1a3a5a">Vol ${volStr}</span>` : ''}
                </div>

                <!-- Right: buttons -->
                <div style="display:flex;align-items:center;gap:5px">
                  ${c.level !== 'dump' && c.level !== 'flat' ? `
                  <button onclick="pumpNheManualLong('${c.symbol}')"
                          style="background:#0d2a0d;color:#3fb950;border:1px solid #1a5a1a;border-radius:4px;
                                 padding:2px 8px;font-size:10px;font-weight:700;cursor:pointer">▲ LONG</button>` : ''}
                  <button onclick="pumpNheManualShort('${c.symbol}')"
                          style="background:#2a0d0d;color:#f85149;border:1px solid #5a1a1a;border-radius:4px;
                                 padding:2px 8px;font-size:10px;font-weight:700;cursor:pointer">▼ SHORT</button>
                  <button onclick="removePumpNheCoin('${c.symbol}')"
                          style="background:none;border:none;color:#1a3a5a;cursor:pointer;font-size:15px;padding:0 2px">×</button>
                </div>
              </div>

              <!-- Progress bar: % pump từ đáy -->
              <div class="pnhe-bar-wrap">
                <div class="pnhe-bar-fill" style="width:${barPct}%;background:${barCol}"></div>
              </div>

              <!-- 24h high/low -->
              <div style="display:flex;gap:10px;margin-top:4px;font-size:10px;color:#1a3a5a;flex-wrap:wrap">
                ${c.high_24h > 0 ? `<span>H: $${c.high_24h >= 1 ? c.high_24h.toFixed(4) : c.high_24h.toFixed(6)}</span>` : ''}
                ${c.low_24h  > 0 ? `<span>L: $${c.low_24h  >= 1 ? c.low_24h.toFixed(4)  : c.low_24h.toFixed(6)}</span>`  : ''}
              </div>
            </div>`;
        });

        html += `</div>`;
    }

    html += `</div>`;
    el.innerHTML = html;
}

// Pump Nhẹ Radar auto-refresh mỗi 10s
setInterval(fetchPumpNhe, 10000);
fetchPumpNhe();

// ── PUMP RADAR ───────────────────────────────────────────────
let _pumpData = null;
let _pumpRendered = false;  // track nếu đã render full lần đầu

async function fetchPump() {
    try {
        const r = await fetch('/api/pump');
        const data = await r.json();
        // Nếu API trả lỗi (unauthorized, server error) → không render, giữ nguyên UI cũ
        if (!data || data.ok === false) return;
        _pumpData = data;
        if (!_pumpRendered) {
            renderPumpRadar(_pumpData);
            _pumpRendered = true;
        } else {
            patchPumpRadar(_pumpData);  // chỉ update data, không rebuild SVG
        }
    } catch(e) {}
}

// Patch nhẹ — chỉ update giá + score + status từng coin card, không động SVG
function patchPumpRadar(d) {
    if (!d) return;
    const coins      = d.coins      || [];
    const minScore   = d.min_score  || 60;
    const status     = d.status     || {};
    const autoShort  = d.auto_short || false;
    const softShort  = d.soft_short || false;

    // Sort realtime: pump top → alert → score cao → pump_pct cao
    coins.sort((a, b) => {
        if (a.is_top !== b.is_top) return b.is_top - a.is_top;
        if (a.is_alert !== b.is_alert) return b.is_alert - a.is_alert;
        if (b.score !== a.score) return b.score - a.score;
        if ((b.change_24h||0) !== (a.change_24h||0)) return (b.change_24h||0) - (a.change_24h||0);
        return (b.pump_pct || 0) - (a.pump_pct || 0);
    });

    // Update scan counter + time
    const scanEl = document.getElementById('pump-scan-info');
    if (scanEl) scanEl.textContent = `Scan #${status.scan_count||0} · ${status.last_scan||'--:--'}`;

    // Update AUTO SHORT checkboxes
    const asCb = document.getElementById('pump-auto-short');
    if (asCb) asCb.checked = autoShort;
    const ssCb = document.getElementById('pump-soft-short');
    if (ssCb) ssCb.checked = softShort;
    const ssLbl = document.getElementById('pump-soft-label');
    if (ssLbl) {
        ssLbl.textContent = softShort ? '🟡 Nhẹ (bật)' : '🟡 Nhẹ (tắt)';
        ssLbl.style.color = softShort ? '#d29922' : '#2a5a3a';
    }

    // Update từng coin card
    let needFullRender = false;
    coins.forEach(c => {
        const card = document.getElementById('pump-card-' + c.symbol);
        if (!card) { needFullRender = true; return; }

        const pStr = c.price > 0 ? (c.price >= 1 ? '$'+c.price.toFixed(4) : '$'+c.price.toFixed(6)) : '—';
        const priceEl = document.getElementById('pump-price-' + c.symbol);
        if (priceEl && priceEl.textContent !== pStr) priceEl.textContent = pStr;

        // Update badge 24h
        const badgeEl = document.getElementById('pump-badge24h-' + c.symbol);
        if (badgeEl && c.change_24h !== undefined) {
            const chg = c.change_24h || 0;
            if (Math.abs(chg) >= 3) {
                badgeEl.textContent = (chg >= 0 ? '+' : '') + chg.toFixed(1) + '%';
                badgeEl.style.color = chg >= 0 ? '#3fb950' : '#f85149';
                badgeEl.style.background = chg >= 0 ? 'rgba(63,185,80,.12)' : 'rgba(248,81,73,.12)';
                badgeEl.style.display = 'inline-block';
            } else {
                badgeEl.style.display = 'none';
            }
        }

        const scoreEl = document.getElementById('pump-score-' + c.symbol);
        if (scoreEl) {
            const chg24p = c.change_24h || 0;
            const ds = c.score > 0 ? c.score : chg24p >= 30 ? 55 : chg24p >= 20 ? 40 : chg24p >= 10 ? 25 : chg24p >= 5 ? 12 : 0;
            const col = c.is_top ? '#f85149' : c.is_alert ? '#3fb950' : (ds >= minScore ? '#3fb950' : ds >= 40 ? '#d29922' : ds > 0 ? '#388bfd' : '#484f58');
            scoreEl.textContent = ds + '/100';
            scoreEl.style.color = col;
        }
        const barEl = document.getElementById('pump-bar-' + c.symbol);
        if (barEl) {
            const chg24p = c.change_24h || 0;
            const ds = c.score > 0 ? c.score : chg24p >= 30 ? 55 : chg24p >= 20 ? 40 : chg24p >= 10 ? 25 : chg24p >= 5 ? 12 : 0;
            const col = c.is_top ? '#f85149' : c.is_alert ? '#3fb950' : (ds >= minScore ? '#3fb950' : ds >= 40 ? '#d29922' : ds > 0 ? '#388bfd' : '#21262d');
            barEl.style.width = Math.min(ds, 100) + '%';
            barEl.style.background = col;
        }
        const statusEl = document.getElementById('pump-status-' + c.symbol);
        if (statusEl) {
            const chg24p = c.change_24h || 0;
            const isStale = c.is_stale || false;
            const isPumpingP = (c.pump_pct > 2 || chg24p >= 5) && !isStale && !c.is_alert && !c.is_top;
            const displayPct = c.pump_pct > 0 ? c.pump_pct : chg24p;
            if (c.is_top)                              statusEl.textContent = '🔴 ĐỈnh — SẮP SHORT';
            else if (c.is_alert && !isStale)           statusEl.textContent = '🚀 Đang pump!';
            else if (isPumpingP && !isStale)           statusEl.textContent = `🔵 Pump +${displayPct.toFixed(1)}%`;
            else if (isStale)                          statusEl.textContent = '⚫ Đã xả — theo dõi';
            else                                       statusEl.textContent = '⚫ Đang quét';
        }

        // Cập nhật pump alert banner bên dưới card nếu có
        const alertEl = document.getElementById('pump-alert-' + c.symbol);
        if (alertEl) {
            if (c.is_alert && c.alert_reason) {
                alertEl.style.display = 'block';
                alertEl.textContent   = '🚀 ' + c.alert_reason;
            } else {
                alertEl.style.display = 'none';
            }
        }
    });

    // Update blip positions trên SVG nếu score thay đổi
    coins.forEach((c, i) => {
        const blip = document.getElementById('pump-blip-' + c.symbol);
        if (!blip) return;
        const isAlert = c.score >= minScore;
        const isNear  = c.score >= 40 && !isAlert;
        const col = isAlert ? '#3fb950' : isNear ? '#d29922' : '#2d5a6a';
        blip.setAttribute('fill', col);
    });

    // Nếu có coin mới hoặc bị xóa → rebuild chỉ coin list (KHÔNG đụng SVG)
    if (needFullRender) {
        const listEl = document.getElementById('pump-coin-list');
        if (listEl) {
            // Re-render toàn bộ coin list (không đụng SVG cha)
            _pumpRendered = false;
            // Giữ nguyên SVG, chỉ cập nhật phần coin list
            const pumpRoot = document.getElementById('pump-radar-root');
            if (pumpRoot) {
                // Xóa nội dung cũ và render lại toàn bộ radar (SVG sẽ bị reset 1 lần, chấp nhận được khi có thay đổi coin)
                _pumpRendered = false;
            }
        }
    }
}

async function addPumpCoin() {
    const inp = document.getElementById('pump-coin-input');
    let sym = (inp.value || '').trim().toUpperCase();
    if (!sym) return;
    if (!sym.endsWith('USDT')) sym += 'USDT';
    const r = await apiPost('/api/pump/coins/add', {symbol: sym});
    toast(r.msg || (r.ok ? 'Đã thêm' : 'Lỗi'), r.ok);
    if (r.ok) {
        inp.value = '';
        // Fetch lại với delay nhỏ để backend kịp cập nhật state
        setTimeout(async () => {
            _pumpRendered = false;
            await fetchPump();
        }, 300);
    }
}

async function removePumpCoin(sym) {
    await apiPost('/api/pump/coins/remove', {symbol: sym});
    setTimeout(async () => {
        _pumpRendered = false;
        await fetchPump();
    }, 300);
}

async function pumpManualShort(sym) {
    // Lấy giá hiện tại từ state
    const price = (_pumpData && _pumpData.coins)
        ? ((_pumpData.coins.find(c=>c.symbol===sym)||{}).price || 0)
        : 0;
    const priceStr = price > 0 ? ` @ $${price.toPrecision(5)}` : '';
    if (!confirm(`SHORT tay ${sym}${priceStr}?\n\nDùng MAX_ORDER_USDT + LEVERAGE từ config.`)) return;
    const r = await apiPost('/api/order', {
        symbol: sym,
        side:   'SHORT',
        usdt:   0,   // 0 = dùng MAX_ORDER_USDT từ config
        sl:     0,
        tp:     0,
        leverage: 0  // 0 = dùng LEVERAGE từ config
    });
    if (r.ok) fetchPump();
}

async function pumpManualLong(sym) {
    const price = (_pumpData && _pumpData.coins)
        ? ((_pumpData.coins.find(c=>c.symbol===sym)||{}).price || 0)
        : 0;
    const priceStr = price > 0 ? ` @ $${price.toPrecision(5)}` : '';
    if (!confirm(`▲ LONG tay ${sym}${priceStr}?\n\nSL/TP tự động từ chart.\nDùng MAX_ORDER_USDT + LEVERAGE từ config.`)) return;
    const r = await apiPost('/api/pump/coins/manual_long', {
        symbol: sym, usdt: 0, leverage: 0
    });
    if (r.ok) fetchPump();
}

async function toggleAutoShort(enabled) {
    const r = await apiPost('/api/pump/toggle_auto', {enabled: enabled});
    if (r && r.msg) toast(r.msg, r.ok);
    // Nếu bật hard mode → tắt soft mode checkbox
    if (enabled) {
        const cb = document.getElementById('pump-soft-short');
        if (cb) cb.checked = false;
    }
}

async function toggleSoftShort(enabled) {
    const r = await apiPost('/api/pump/toggle_soft', {enabled: enabled});
    if (r && r.msg) toast(r.msg, r.ok);
    // Nếu bật soft mode → tắt hard mode checkbox
    if (enabled) {
        const cb = document.getElementById('pump-auto-short');
        if (cb) cb.checked = false;
    }
}
async function setPumpMinScore() {
    const val = parseInt(document.getElementById('pump-score-min-input')?.value || 50);
    if (val < 30 || val > 90) { toast('Score phải 30-90', false); return; }
    const r = await apiPost('/api/pump/set_min_score', {score: val});
    if (r && r.msg) toast(r.msg, r.ok !== false);
    fetchPumpData();
}

async function setPumpCooldown() {
    const val = parseInt(document.getElementById('pump-cooldown-input')?.value || 5);
    if (val < 1 || val > 300) { toast('Cooldown phải 1-300 giây', false); return; }
    const r = await apiPost('/api/pump/set_cooldown', {cooldown: val});
    if (r && r.msg) toast(r.msg, r.ok !== false);
    fetchPumpData();
}

function scoreColor(s) {
    if (s >= 80) return '#f85149';
    if (s >= 60) return '#ff9500';
    if (s >= 40) return '#d29922';
    return '#8b949e';
}

function renderPumpRadar(d) {
    const el = document.getElementById('pump-radar-root');
    if (!el || !d) return;

    const status    = d.status   || {};
    const coins     = d.coins    || [];
    const history   = d.history  || [];
    const autoShort = d.auto_short || false;
    const softShort = d.soft_short || false;
    const minScore  = d.min_score  || 60;
    const scanning  = status.scanning   || false;
    const scanCount = status.scan_count || 0;
    const lastScan  = status.last_scan  || '--:--';
    const alertCoins = coins.filter(c => c.score >= minScore);

    // Sort: pump top → alert → score cao → pump_pct cao → còn lại
    coins.sort((a, b) => {
        if (a.is_top !== b.is_top) return b.is_top - a.is_top;
        if (a.is_alert !== b.is_alert) return b.is_alert - a.is_alert;
        if (b.score !== a.score) return b.score - a.score;
        if ((b.change_24h||0) !== (a.change_24h||0)) return (b.change_24h||0) - (a.change_24h||0);
        return (b.pump_pct || 0) - (a.pump_pct || 0);
    });

    // Vị trí blip trên radar
    const CX = 110, CY = 110, R = 85;
    const blips = coins.map((c, i) => {
        const angle = (i / Math.max(coins.length, 1)) * 360 - 90;
        const rad   = angle * Math.PI / 180;
        const dist  = R * (0.3 + 0.7 * (1 - c.score / 100));
        const x = CX + dist * Math.cos(rad);
        const y = CY + dist * Math.sin(rad);
        const isAlert = c.score >= minScore;
        const isNear  = c.score >= 40 && !isAlert;
        const col = isAlert ? '#3fb950' : isNear ? '#d29922' : '#2d5a6a';
        const sz  = isAlert ? 7 : isNear ? 5 : 3.5;
        const lbl = c.symbol.replace('USDT','');
        const anim = isAlert ? `<animate attributeName="r" values="${sz};${sz+3};${sz}" dur="1.2s" repeatCount="indefinite"/>` : '';
        return `<g style="cursor:pointer" onclick="scrollToCoin('${c.symbol}')">
          <circle id="pump-blip-${c.symbol}" cx="${x.toFixed(1)}" cy="${y.toFixed(1)}" r="${sz}" fill="${col}" opacity="0.9">${anim}</circle>
          <text x="${(x+sz+3).toFixed(1)}" y="${(y+4).toFixed(1)}" font-size="9" fill="${col}" opacity="0.8" font-family="monospace">${lbl}</text>
        </g>`;
    }).join('');

    const sweepX = (CX + R * Math.sin(Math.PI * 0.3)).toFixed(0);
    const sweepY = (CY - R * Math.cos(Math.PI * 0.3)).toFixed(0);

    // Build SVG radar
    const svgRadar = `<svg width="220" height="220" viewBox="0 0 220 220" style="background:#060d14;border-radius:50%;border:1px solid #1a3a2a">
      <defs>
        <radialGradient id="swg" cx="50%" cy="50%" r="50%">
          <stop offset="0%" stop-color="#3fb950" stop-opacity="0.3"/>
          <stop offset="100%" stop-color="#3fb950" stop-opacity="0"/>
        </radialGradient>
      </defs>
      <circle cx="110" cy="110" r="90" fill="none" stroke="#1a3a2a" stroke-width="1"/>
      <circle cx="110" cy="110" r="60" fill="none" stroke="#1a3a2a" stroke-width="0.7" stroke-dasharray="4,4"/>
      <circle cx="110" cy="110" r="30" fill="none" stroke="#1a3a2a" stroke-width="0.7" stroke-dasharray="4,4"/>
      <line x1="110" y1="22" x2="110" y2="198" stroke="#1a3a2a" stroke-width="0.5"/>
      <line x1="22" y1="110" x2="198" y2="110" stroke="#1a3a2a" stroke-width="0.5"/>
      <g style="transform-origin:110px 110px;animation:armSpin 4s linear infinite">
        <path d="M110,110 L110,20 A90,90 0 0,1 ${sweepX},${sweepY} Z" fill="url(#swg)" opacity="0.7"/>
        <line x1="110" y1="110" x2="110" y2="22" stroke="#3fb950" stroke-width="1.5" stroke-linecap="round" opacity="0.9"/>
      </g>
      <circle cx="110" cy="110" r="3" fill="#3fb950"/>
      ${blips}
    </svg>`;

    let html = `
    <div style="background:#060d14;border:1px solid #1a3a2a;border-radius:12px;padding:16px">

      <!-- Top bar -->
      <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:14px;flex-wrap:wrap;gap:10px">
        <div style="display:flex;align-items:center;gap:10px">
          <div style="width:9px;height:9px;border-radius:50%;background:#3fb950;box-shadow:0 0 8px #3fb950;
                      animation:pulseDot 1.2s ease-in-out infinite"></div>
          <span style="color:#3fb950;font-size:14px;font-weight:700;letter-spacing:2px">PUMP RADAR</span>
          <span id="pump-scan-info" style="color:#1a4a2a;font-size:11px">Scan #${scanCount} · ${lastScan}</span>
        </div>
        <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap">
          <input id="pump-coin-input" placeholder="BANKUSDT"
                 style="width:110px;font-size:11px;background:#060d14;border-color:#1a3a2a;color:#3fb950"
                 onkeydown="if(event.key==='Enter')addPumpCoin()">
          <button class="btn btn-sm" onclick="addPumpCoin()"
                  style="background:#0d2a1a;color:#3fb950;border:1px solid #1a4a2a">+ Add</button>
          <label style="font-size:11px;display:flex;align-items:center;gap:5px;cursor:pointer">
            <input type="checkbox" id="pump-auto-short" ${autoShort?'checked':''}
                   onchange="toggleAutoShort(this.checked)" style="accent-color:#f85149">
            <span style="color:${autoShort?'#f85149':'#2a5a3a'}">${autoShort?'🔴 AUTO SHORT':'⏸ Alert only'}</span>
          </label>
          <label style="font-size:11px;display:flex;align-items:center;gap:5px;cursor:pointer;margin-left:4px">
            <input type="checkbox" id="pump-soft-short" ${softShort?'checked':''}
                   onchange="toggleSoftShort(this.checked)" style="accent-color:#d29922">
            <span id="pump-soft-label" style="color:${softShort?'#d29922':'#2a5a3a'}">${softShort?'🟡 Nhẹ (bật)':'🟡 Nhẹ (tắt)'}</span>
          </label>
          <span style="font-size:10px;color:#484f58;margin-left:8px">score≥</span>
          <input id="pump-score-min-input" type="number" min="30" max="90" value="${d.min_score || 50}"
                 style="width:40px;font-size:11px;background:#060d14;border:1px solid #1a3a2a;border-radius:4px;padding:2px 4px;color:#3fb950;text-align:center">
          <button class="btn btn-sm" onclick="setPumpMinScore()" style="font-size:10px;padding:2px 6px;background:#0d2a1a;color:#3fb950;border:1px solid #1a4a2a">Set</button>
          <span style="font-size:10px;color:#484f58;margin-left:8px">⏱cd</span>
          <input id="pump-cooldown-input" type="number" min="1" max="300" value="${d.pump_signal_cooldown || 5}"
                 style="width:42px;font-size:11px;background:#060d14;border:1px solid #1a3a2a;border-radius:4px;padding:2px 4px;color:#d29922;text-align:center"
                 title="Cooldown giây sau mỗi lần auto-short cùng coin">
          <span style="font-size:10px;color:#484f58">s</span>
          <button class="btn btn-sm" onclick="setPumpCooldown()" style="font-size:10px;padding:2px 6px;background:#1a1400;color:#d29922;border:1px solid #3a2a00">Set</button>
        </div>
      </div>

      <!-- Alert banner -->
      ${alertCoins.length > 0 ? `
      <div style="background:rgba(63,185,80,.1);border:1px solid rgba(63,185,80,.4);border-radius:6px;
                  padding:8px 12px;margin-bottom:12px;font-size:12px;color:#3fb950">
        🚨 <b>SẮP VÀO LỆNH:</b>
        ${alertCoins.map(c=>`<span style="background:rgba(63,185,80,.15);border:1px solid #3fb950;border-radius:4px;padding:2px 8px;margin-left:4px;font-weight:700">${c.symbol.replace('USDT','')} ${c.score}/100</span>`).join('')}
      </div>` : ''}

      <!-- Radar + Coin list -->
      <div style="display:flex;gap:16px;align-items:flex-start;flex-wrap:wrap">

        <!-- SVG Radar -->
        <div style="flex-shrink:0;text-align:center">
          ${svgRadar}
          <div style="font-size:10px;color:#1a4a2a;margin-top:4px">${coins.length} coin đang quét</div>
        </div>

        <!-- Coin list -->
        <div style="flex:1;min-width:220px;display:flex;flex-direction:column;gap:6px">
          ${coins.length === 0 ? `
            <div style="text-align:center;padding:40px 16px;color:#1a3a2a;border:1px dashed #1a3a2a;border-radius:8px;font-size:12px">
              📡 Thêm coin dev hay pump<br><span style="font-size:10px;color:#0d2a1a">BANK · LAB · SIREN · MAGMA...</span>
            </div>` :
          coins.map(c => {
            const name    = c.symbol.replace('USDT','');
            const isTop   = c.is_top;
            const isAlert = c.is_alert && !isTop;
            const isStale = c.is_stale || false;
            const isNear  = c.score >= 40 && !isTop && !isAlert && !isStale;

            // Màu theo trạng thái:
            // isTop   → đỏ (đỉnh pump, cần SHORT)
            // isAlert → xanh lá (đang pump, có thể LONG)
            // isNear  → vàng (gần ngưỡng) — CHỈ khi không stale
            const pStr = c.price > 0 ? (c.price >= 1 ? '$'+c.price.toFixed(4) : '$'+c.price.toFixed(6)) : '—';
            const chg24 = c.change_24h || 0;
            const isPumping = (c.pump_pct > 2 || chg24 >= 5) && !isStale && !isAlert && !isTop;
            // Score hiển thị: dùng score thật nếu có, fallback tính từ % 24h
            const displayScore = c.score > 0 ? c.score
                               : chg24 >= 30 ? 55
                               : chg24 >= 20 ? 40
                               : chg24 >= 10 ? 25
                               : chg24 >= 5  ? 12 : 0;
            const displayPumpPct = c.pump_pct > 0 ? c.pump_pct : (chg24 > 0 ? chg24 : 0);
            const col = isTop      ? '#f85149'
                      : isAlert    ? '#3fb950'
                      : isPumping && c.pump_pct > 5 ? '#d29922'
                      : isPumping  ? '#388bfd'
                      : isNear     ? '#d29922'
                      : c.score > 0 ? '#388bfd'
                      :              '#484f58';
            const bg  = isTop      ? 'rgba(248,81,73,.08)'
                      : isAlert    ? 'rgba(63,185,80,.08)'
                      : isPumping && c.pump_pct > 5 ? 'rgba(210,153,34,.07)'
                      : isPumping  ? 'rgba(56,139,253,.06)'
                      : isNear     ? 'rgba(210,153,34,.05)'
                      :              'transparent';
            const bdr = isTop      ? '1px solid rgba(248,81,73,.4)'
                      : isAlert    ? '1px solid rgba(63,185,80,.4)'
                      : isPumping && c.pump_pct > 5 ? '1px solid rgba(210,153,34,.4)'
                      : isPumping  ? '1px solid rgba(56,139,253,.3)'
                      : isNear     ? '1px solid rgba(210,153,34,.3)'
                      :              '1px solid #0d2020';
            const shadow = isTop     ? 'box-shadow:0 0 10px rgba(248,81,73,.2)'
                         : isAlert   ? 'box-shadow:0 0 10px rgba(63,185,80,.15)'
                         : isPumping ? 'box-shadow:0 0 8px rgba(56,139,253,.2)'
                         :             '';
            const statusTxt = isTop      ? '🔴 Đỉnh — Vào SHORT!'
                            : isAlert    ? '🚀 Đang pump!'
                            : isPumping  ? '🔵 Pump +' + displayPumpPct.toFixed(1) + '%'
                            : isNear     ? '🟡 Đang gần'
                            : isStale    ? '⚫ Đã xả — theo dõi'
                            :              '⚫ Đang quét';
            const ageSec = c.ts ? Math.round((Date.now()/1000) - c.ts) : null;
            const ageStr = ageSec !== null && ageSec < 3600 ? (ageSec<60?`${ageSec}s`:`${Math.floor(ageSec/60)}m`) : '';
            return `
            <div id="pump-card-${c.symbol}"
                 style="background:${bg};border:${bdr};border-radius:8px;padding:10px 12px;${shadow}">
              <div style="display:flex;justify-content:space-between;align-items:center">
                <div style="display:flex;align-items:center;gap:8px">
                  <span style="font-size:12px;font-weight:700;color:${col}">${name}</span>
                  <span id="pump-price-${c.symbol}" style="font-size:11px;color:#1a5a3a">${pStr}</span>
                  ${(c.change_24h && Math.abs(c.change_24h) >= 3) ? `<span id="pump-badge24h-${c.symbol}" style="font-size:10px;font-weight:700;color:${c.change_24h>=0?'#3fb950':'#f85149'};background:${c.change_24h>=0?'rgba(63,185,80,.12)':'rgba(248,81,73,.12)'};padding:1px 5px;border-radius:3px">${c.change_24h>=0?'+':''}${c.change_24h.toFixed(1)}%</span>` : `<span id="pump-badge24h-${c.symbol}" style="display:none"></span>`}
                  <span id="pump-status-${c.symbol}" style="font-size:10px;color:${col}">${statusTxt}</span>
                </div>
                <div style="display:flex;align-items:center;gap:5px">
                  ${ageStr ? `<span style="font-size:10px;color:#0d3a2a">${ageStr}</span>` : ''}
                  ${(isAlert && !isStale) ? `<button onclick="pumpManualLong('${c.symbol}')"
                          style="background:#0d2a0d;color:#3fb950;border:1px solid #1a5a1a;border-radius:4px;
                                 padding:2px 8px;font-size:10px;font-weight:700;cursor:pointer">▲ LONG</button>` : ''}
                  <button onclick="pumpManualShort('${c.symbol}')"
                          style="background:#7a1a1a;color:#ff6b6b;border:1px solid #aa2a2a;border-radius:4px;
                                 padding:2px 8px;font-size:10px;font-weight:700;cursor:pointer">▼ SHORT</button>
                  <button onclick="removePumpCoin('${c.symbol}')"
                          style="background:none;border:none;color:#1a4a3a;cursor:pointer;font-size:15px;padding:0">×</button>
                </div>
              </div>
              <div style="margin-top:6px">
                <div style="display:flex;justify-content:space-between;font-size:10px;margin-bottom:2px">
                  <span style="color:#0d3a2a">SCORE</span>
                  <span id="pump-score-${c.symbol}" style="color:${col};font-weight:700">${displayScore}/100</span>
                </div>
                <div style="background:#0a1a10;border-radius:3px;height:5px;overflow:hidden">
                  <div id="pump-bar-${c.symbol}" style="width:${Math.min(displayScore,100)}%;height:100%;background:${col};border-radius:3px;transition:width .6s;
                              ${(isTop||isAlert)?'box-shadow:0 0 5px '+col:''}"></div>
                </div>
              </div>
              <div style="display:flex;gap:8px;margin-top:5px;font-size:10px;flex-wrap:wrap">
                ${displayPumpPct > 0 ? `<span style="color:${isAlert?'#3fb950':isPumping?'#388bfd':'#d29922'}">↑${displayPumpPct.toFixed(1)}%</span>` : ''}
                ${c.rsi > 0 ? `<span style="color:${c.rsi>70?'#f85149':c.rsi>60?'#d29922':'#1a6a4a'}">RSI ${c.rsi.toFixed(0)}</span>` : ''}
                ${c.vol_ratio > 0 ? `<span style="color:#1a5a7a">Vol ${c.vol_ratio.toFixed(1)}×</span>` : ''}
                ${isTop && c.entry > 0 ? `
                  <span style="color:#f85149;font-weight:600">Entry $${c.entry.toPrecision(4)}</span>
                  <span style="color:#f85149">SL $${c.sl.toPrecision(4)}</span>
                  <span style="color:#3fb950">TP $${c.tp1.toPrecision(4)}</span>` : ''}
              </div>
              ${isAlert && c.alert_reason ? `
              <div id="pump-alert-${c.symbol}"
                   style="margin-top:6px;padding:4px 8px;background:rgba(63,185,80,.1);
                          border:1px solid rgba(63,185,80,.3);border-radius:4px;
                          font-size:10px;color:#3fb950;line-height:1.4">
                🚀 ${c.alert_reason}
              </div>` : `<div id="pump-alert-${c.symbol}" style="display:none"></div>`}
            </div>`;
          }).join('')}
        </div>
      </div>

      <!-- History -->
      ${history.filter(h=>h.is_pump_top).length > 0 ? `
      <div style="margin-top:12px;padding-top:10px;border-top:1px solid #0d2a1a">
        <div style="font-size:10px;color:#1a4a2a;margin-bottom:6px">📋 Tín hiệu gần nhất:</div>
        <div style="display:flex;flex-wrap:wrap;gap:5px">
          ${history.filter(h=>h.is_pump_top).slice(-6).reverse().map(h=>{
            const t=new Date(h.timestamp*1000);
            const tStr=t.toLocaleTimeString('vi-VN',{hour:'2-digit',minute:'2-digit',second:'2-digit'});
            const name=(h.symbol||'').replace('USDT','');
            return `<div style="background:rgba(63,185,80,.07);border:1px solid rgba(63,185,80,.25);border-radius:5px;padding:4px 8px;font-size:10px">
              <span style="color:#3fb950;font-weight:700">${name}</span>
              <span style="color:#d29922;margin-left:3px">+${(h.pump_pct||0).toFixed(1)}%</span>
              <span style="color:#1a5a3a;margin-left:3px">s=${h.score||0}</span>
              <span style="color:#0d3a2a;margin-left:3px">${tStr}</span>
            </div>`;
          }).join('')}
        </div>
      </div>` : ''}

    </div>`;

    // ── INLINE SCAN STATUS dưới pump radar ──────────────────
    const cands = window._dashData ? (window._dashData.candidates || []) : [];
    const etargets = window._dashData ? (window._dashData.entry_targets || {}) : {};
    if (cands.length > 0) {
        let scanHtml = '<div style="margin-top:16px;padding-top:12px;border-top:1px solid #0d2a1a">';
        scanHtml += '<div style="font-size:11px;color:#3fb950;font-weight:700;margin-bottom:8px">📊 SCAN STATUS</div>';
        scanHtml += '<div style="display:flex;flex-direction:column;gap:6px">';
        for (let i = 0; i < Math.min(cands.length, 8); i++) {
            const c = cands[i];
            const isLong = c.signal === 'LONG';
            const sigCol = isLong ? '#3fb950' : '#f85149';
            const sigTxt = isLong ? '▲ LONG' : '▼ SHORT';
            const pNow = c.price ? (c.price >= 1 ? '$' + c.price.toFixed(3) : '$' + c.price.toFixed(5)) : '—';
            const et = etargets[c.symbol] || {};
            const entryFinal = isLong ? (et.long_entry || 0) : (et.short_entry || 0);
            const pEntry = entryFinal > 0 ? (entryFinal >= 1 ? '$' + entryFinal.toFixed(3) : '$' + entryFinal.toFixed(5)) : '—';
            const scoreNum = Math.round(c.score || 0);
            const rsiVal = c.rsi ? c.rsi.toFixed(0) : '—';
            const rsiCol = c.rsi > 65 ? '#f85149' : (c.rsi < 35 ? '#3fb950' : '#d29922');
            const coinName = c.symbol.replace('USDT', '');
            const reasonText = (c.reason || '').split('|')[0].trim().slice(0, 60);

            scanHtml += '<div style="background:#0a1a10;border:1px solid #1a3a1a;border-radius:6px;padding:8px 10px">';
            scanHtml += '<div style="display:flex;align-items:center;gap:10px;flex-wrap:wrap">';
            scanHtml += '<span style="color:#e6edf3;font-weight:700;min-width:52px">' + coinName + '</span>';
            scanHtml += '<span style="color:' + sigCol + ';font-weight:700;min-width:58px">' + sigTxt + '</span>';
            scanHtml += '<div style="flex:1;min-width:80px"><div style="display:flex;align-items:center;gap:6px">';
            scanHtml += '<div style="flex:1;background:#0d2a1a;border-radius:3px;height:6px;min-width:60px">';
            scanHtml += '<div style="width:' + scoreNum + '%;height:100%;background:' + sigCol + ';border-radius:3px"></div>';
            scanHtml += '</div><span style="color:#d29922;font-size:11px;white-space:nowrap">' + scoreNum + '%</span>';
            scanHtml += '</div></div>';
            scanHtml += '<span style="color:#8b949e;font-size:11px">' + pNow + '</span>';
            scanHtml += '<span style="color:' + sigCol + ';font-weight:600;font-size:11px">' + pEntry + '</span>';
            scanHtml += '<span style="color:' + rsiCol + ';font-size:11px">RSI ' + rsiVal + '</span>';
            scanHtml += '</div>';
            if (reasonText) {
                scanHtml += '<div style="margin-top:4px;font-size:10px;color:#1a5a3a">' + reasonText + '</div>';
            }
            scanHtml += '</div>';
        }
        scanHtml += '</div></div>';
        html += scanHtml;
    }

    el.innerHTML = html;
}

function scrollToCoin(sym) {
    const el = document.getElementById('pump-card-'+sym);
    if (el) el.scrollIntoView({behavior:'smooth', block:'nearest'});
}

// Pump radar auto-refresh riêng — 5s
setInterval(fetchPump, 5000);
fetchPump();

// PnL stats refresh mỗi 30s (không cần nhanh)
setInterval(fetchPnlStats, 30000);
fetchPnlStats();
// Macro calendar: snapshot-only API every 60s, request coalescing, local countdown every second.
setInterval(fetchMacroCalendar, 60000);
fetchMacroCalendar();
setInterval(_updateMacroCountdowns, 1000);
// Tin RSS đã gỡ khỏi web theo yêu cầu: không còn polling /api/news.

// TradingAgents — check kết quả cũ khi load trang
taCheckLastResult();

function updateClock(){document.getElementById('clock').textContent=new Date().toLocaleTimeString()}

// Lưu state input để không bị reset khi refresh
let _savedInputs = {};
function saveInputs() {
    ['order-symbol','order-side','order-usdt','order-sl','order-tp','order-lev','set-max-usdt','set-leverage','set-max-positions','add-coin-input','pump-coin-input','protected-order-coin-input'].forEach(id => {
        const el = document.getElementById(id);
        if (el) _savedInputs[id] = el.value;
    });
}
function restoreInputs() {
    for (const [id, val] of Object.entries(_savedInputs)) {
        const el = document.getElementById(id);
        if (el && val !== undefined) el.value = val;
    }
}

let _firstRender = true;
let _refreshPaused = false;  // dừng refresh khi bot tắt
let _lastP0Load = 0;         // timestamp lần cuối load P0 settings
let _rejOpen = false;        // bảng phễu lọc scan đang mở hay thu gọn

// Đổi hiển thị bảng phễu lọc bằng DOM trực tiếp (không render lại cả dashboard)
function toggleRej() {
    _rejOpen = !_rejOpen;
    const w = document.getElementById('scan-rej-wrap');
    if (w) w.style.display = _rejOpen ? 'block' : 'none';
    const b = w && w.parentElement ? w.parentElement.querySelector('button') : null;
    if (b) {
        const n = w ? w.querySelectorAll('tr').length - 1 : 0;
        b.textContent = _rejOpen ? '▴ Ẩn chi tiết' : '▾ Xem chi tiết ' + n + ' coin';
    }
}

async function refresh(){
    try{
        const r = await fetch('/api/state');
        const d = await r.json();

        // Backend busy — nếu dashboard chưa render thì hiện waiting, nếu đã render thì skip
        if (d.error) {
            if (_firstRender) {
                document.getElementById('content').innerHTML =
                    '<p style="color:#8b949e;text-align:center;padding:40px">⏳ Đang kết nối...</p>';
            }
            return;
        }

        // Luôn render dashboard dù bot đang paused hay running
        if (_firstRender) {
            saveInputs();
            document.getElementById('content').innerHTML = renderDashboard(d);
            // Di chuyển TV chart vào placeholder (nằm ngay dưới Open Positions)
            (function() {
                const placeholder = document.getElementById('tv-chart-placeholder');
                const chartEl = document.getElementById('tv-chart-section');
                if (placeholder && chartEl) {
                    placeholder.appendChild(chartEl);
                    chartEl.style.margin = '0 0 12px 0';
                }
            })();
            _pumpRendered = false;  // pump-radar-root vừa được tạo lại → cần render lại
            restoreInputs();
            _firstRender = false;
            fetchProtectedPendingCoins();
            // Các section render riêng vừa bị dựng lại rỗng → vẽ lại từ data đã có,
            // không gọi API lần nữa (tránh chờ và tránh thêm tải).
            if (_macroCalendarData) renderMacroCalendar();
            renderAutoLiqZone(d.auto_liq_zone);
            renderIntradayPaper(d.intraday_paper, d.open_positions, d.running);
            renderCrossSectional(d.cross_sectional);
            renderFundingFade(d.funding_fade);
            renderGridCopy(d.grid_copy);
            renderRiskAlert(d.risk_alert);
            restoreLiqAnalysis();
            renderCopyTrading(d.copy_trading, d.running);
            if (_newsData) renderNews();
            if (_pnlData)  renderPnlStats();
            updatePPMonitor(d);  // vẽ tier progression ngay lần load đầu
        } else {
            _patchDashboard(d);
        }

        // Update trạng thái pause/resume
        if (!d.running) {
            _refreshPaused = true;
        } else if (_refreshPaused) {
            _refreshPaused = false;
        }
    }
    catch(e){
        // Không xóa dashboard khi 1 request fail — chỉ thử lại lần sau
    }
}

function _setText(id, val) {
    const el = document.getElementById(id);
    if (el && el.textContent !== val) el.textContent = val;
}
function _setHtml(id, val) {
    const el = document.getElementById(id);
    if (el && el.innerHTML !== val) el.innerHTML = val;
}

function _patchDashboard(d) {
    // Clock — đã update riêng bởi updateClock()

    // PP Monitor realtime
    updatePPMonitor(d);

    // Auto-refresh P0 Settings nếu panel đang mở (throttle mỗi 10 giây để tránh spam API)
    const p0Body = document.getElementById('p0-settings-body');
    const now = Date.now();
    if (p0Body && p0Body.style.display !== 'none' && now - _lastP0Load > 10000) {
        _lastP0Load = now;
        loadP0Settings();  // Tự động load P0 settings khi panel mở (10s/lần)
    }

    // Max Loss guidance follows live config/equity changes.
    _setHtml('max-loss-note', _maxLossNoteHtml(d));

    // Auto liquidity-zone cards (data is local service snapshot, no network call).
    renderAutoLiqZone(d.auto_liq_zone);
    renderIntradayPaper(d.intraday_paper, d.open_positions, d.running);
    renderCrossSectional(d.cross_sectional);
    renderFundingFade(d.funding_fade);
    renderGridCopy(d.grid_copy);
    renderRiskAlert(d.risk_alert);
    renderCopyTrading(d.copy_trading, d.running);

    // Bot status dot
    const running = d.running;
    document.getElementById('bot-status').innerHTML = running
        ? '<span class="dot dot-green"></span> Running'
        : '<span class="dot dot-red"></span> Paused';

    // Nút Pause/Start Bot
    const toggleBtn = document.getElementById('toggle-bot-btn');
    if (toggleBtn) {
        toggleBtn.className = 'btn ' + (running ? 'btn-red' : 'btn-green');
        toggleBtn.innerHTML = running ? '&#x23F8; Pause Bot' : '&#x25B6; Start Bot';
    }

    // Canonical account/PnL cards — patch textContent không flash.
    const statIds = ['stat-wallet','stat-available','stat-margin','stat-today-pnl','stat-period-pnl','stat-unrealized','stat-winrate','stat-trades'];
    const statVals = [
        fmtUsd(d.wallet_balance),
        fmtUsd(d.available_balance),
        fmtUsd(d.margin_balance),
        fmtUsd(d.today_net_pnl),
        fmtUsd(d.period_net_pnl),
        fmtUsd(d.unrealized),
        fmt(d.win_rate,0)+'%',
        String(d.closed_cycles)
    ];
    statIds.forEach((id,i) => _setText(id, statVals[i]));
    _setText('ledger-gross', fmtUsd(d.gross));
    _setText('ledger-fees', '-' + fmtUsd(Math.abs(d.commission)));
    _setText('ledger-funding', fmtUsd(d.funding));
    _setText('ledger-transfer', fmtUsd(d.transfer));
    const ledgerOk = d.financial_source === 'binance';
    const syncState = d.syncing ? 'Syncing' : (d.stale ? 'Stale' : 'Fresh');
    const syncedLabel = d.synced_at ? new Date(d.synced_at).toLocaleString('vi-VN') : 'chưa sync';
    const financialWarning = (d.financial_warnings || []).join(' · ');
    _setText('ledger-sync', `${ledgerOk ? 'Binance ledger' : '⚠ LEGACY FALLBACK'} · ${syncState} · ${syncedLabel}${d.window_start ? ' · từ '+new Date(d.window_start).toLocaleDateString('vi-VN') : ''}${financialWarning ? ' · ⚠ '+financialWarning : ''}`);

    // Scan info
    _setText('scan-info', `Scan #${d.scan_no} | Last: ${d.last_scan}`);

    // Open positions — rebuild nhỏ hơn
    const posEl = document.getElementById('positions-body');
    if (posEl) {
        let rows = '';
        if (d.open_positions && d.open_positions.length > 0) {
            d.open_positions.forEach(p => {
                const ppInfo = d.pp_state && d.pp_state[p.symbol];
                const tierBadge = ppTierBadgeHtml(ppInfo);
                rows += `<tr><td><b>${p.symbol.replace('USDT','')}</b> ${tierBadge}</td><td>${sideHtml(p.side)}</td>
                    <td>${fmtUsd(p.entry)}</td><td>${fmtUsd(p.mark)}</td>
                    <td class="${pnlColor(p.pnl)}"><b>${fmtUsd(p.pnl)}</b></td>
                    <td class="${pnlColor(p.pct)}">${fmt(p.pct,1)}%</td><td>${p.lev}x</td>
                    <td><button class="btn btn-green btn-sm" onclick="autoSetSlTp('${p.symbol}')">&#x1F6E1;</button>
                    <button class="btn btn-red btn-sm" onclick="closePosition('${p.symbol}')">Close</button></td></tr>`;
            });
        } else {
            rows = '<tr><td colspan="8" style="color:#484f58;text-align:center">Không có lệnh mở</td></tr>';
        }
        if (posEl.innerHTML !== rows) posEl.innerHTML = rows;
    }

    // Giá coin — patch từng ô
    if (d.prices) {
        Object.entries(d.prices).forEach(([sym, price]) => {
            const el = document.getElementById('price-'+sym);
            if (el) {
                const pStr = price >= 1000 ? fmtUsd(price) : '$' + fmt(price, price >= 1 ? 3 : 5);
                if (el.textContent !== pStr) el.textContent = pStr;
            }
        });
    }
}

setInterval(updateClock,1000);
setInterval(refresh, 5000);  // 5s - đủ nhanh, giảm tải browser
updateClock();
refresh();

// Init chart + WebSocket after DOM loaded
if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', () => updateTVChart());
} else {
    updateTVChart();
}

// ── P0 SETTINGS ──────────────────────────────────────────────
function toggleP0Settings() {
    const body  = document.getElementById('p0-settings-body');
    const arrow = document.getElementById('p0-arrow');
    if (!body) return;
    const hidden = body.style.display === 'none';
    body.style.display = hidden ? 'block' : 'none';
    if (arrow) arrow.innerHTML = hidden ? '&#x25B2;' : '&#x25BC;';
    if (hidden) loadP0Settings();
}

function togglePP() {
    const body = document.getElementById('pp-body');
    const arrow = document.getElementById('pp-arrow');
    if (!body) return;
    const hidden = body.style.display === 'none';
    body.style.display = hidden ? 'block' : 'none';
    if (arrow) arrow.textContent = hidden ? '▲' : '▼';
    if (hidden) loadPP();
}

async function loadPP() {
    try {
        const r = await fetch('/api/pp/settings');
        const d = await r.json();
        if (!d.ok) return;
        const s = d.settings;
        const set = (id, val) => { const el = document.getElementById(id); if (el) { if (el.type==='checkbox') el.checked=!!val; else el.value=val; } };
        set('pp-enabled',       s.enabled);
        set('pp-trigger-pct',   s.trigger_pct);
        set('pp-timer',         s.timer_secs);
        set('pp-fee-buf',       s.fee_buffer_pct);
        set('pp-protection-buf', s.protection_buffer_pct);
        set('pp-trail-trigger', s.trailing_trigger_pct);
        set('pp-trail-timer',   s.trailing_timer_secs);
        set('pp-trail-dist',    s.trailing_distance_pct);
        set('pp-tier4-threshold', s.tier4_trigger_pct);
        set('pp-tier4-timer',   s.tier4_timer_secs);
        set('pp-tier4-dist',    s.tier4_trail_dist_pct);
        set('pp-tier5-threshold', s.tier5_trigger_pct);
        set('pp-tier5-timer',   s.tier5_timer_secs);
        set('pp-tier5-dist',    s.tier5_trail_dist_pct);
        set('pp-apply-scan',    s.apply_scan);
        set('pp-apply-pump',    s.apply_pump);
    } catch(e) {}
}

function updatePPMonitor(d) {
    const el = document.getElementById('pp-monitor-table');
    if (!el) return;
    const ppState = d.pp_state || {};
    const positions = d.open_positions || [];
    const prices = d.prices || {};
    const cfg = d.pp_settings || {
        t2_trigger_pct:0.6, t2_timer_secs:5, t2_lock_pct:0.4,
        t3_trigger_pct:1.0, t3_timer_secs:3, t3_distance_pct:0.5,
        t4_trigger_pct:2.0, t4_timer_secs:3, t4_distance_pct:0.3,
        t5_trigger_pct:3.0, t5_timer_secs:3, t5_distance_pct:0.15
    };
    const serverTs = Number(d.server_ts || (Date.now()/1000));
    const tierDefs = {
        2:{label:'T2 Protection', icon:'🛡', color:'#d29922', trigger:Number(cfg.t2_trigger_pct), timer:Number(cfg.t2_timer_secs), distance:null},
        3:{label:'T3 Trailing',   icon:'🎯', color:'#3fb950', trigger:Number(cfg.t3_trigger_pct), timer:Number(cfg.t3_timer_secs), distance:Number(cfg.t3_distance_pct)},
        4:{label:'T4 Tight',      icon:'⚡', color:'#58a6ff', trigger:Number(cfg.t4_trigger_pct), timer:Number(cfg.t4_timer_secs), distance:Number(cfg.t4_distance_pct)},
        5:{label:'T5 Max',        icon:'🔥', color:'#f0883e', trigger:Number(cfg.t5_trigger_pct), timer:Number(cfg.t5_timer_secs), distance:Number(cfg.t5_distance_pct)}
    };

    if (!positions.length || !Object.keys(ppState).length) {
        el.innerHTML = '<span style="color:#484f58">Chưa có position nào kích hoạt PP</span>';
        return;
    }

    let rows = '';
    positions.forEach(p => {
        const ps = ppState[p.symbol];
        if (!ps) return;
        const mark = prices[p.symbol] || p.mark || 0;
        const entry = p.entry || 0;
        const isLong = p.side === 'LONG';
        const profit = entry > 0 ? ((isLong ? (mark - entry) : (entry - mark)) / entry * 100) : 0;

        const tier = ps.tier || 1;
        const tierColors = {1:'#484f58', 2:'#d29922', 3:'#3fb950', 4:'#58a6ff', 5:'#f0883e'};
        const tierIcons  = {1:'T1', 2:'T2🛡', 3:'T3🎯', 4:'T4⚡', 5:'T5🔥'};
        const tierColor  = tierColors[tier] || '#484f58';
        const tierLabel  = tierIcons[tier]  || `T${tier}`;
        const tierBadge  = `<span style="color:${tierColor};font-weight:700">${tierLabel}</span>`;

        const sl = ps.current_sl || 0;
        const peak = ps.peak || 0;
        const trailSL = ps.trailing_sl || 0;
        const profitColor = profit >= 0 ? '#3fb950' : '#f85149';

        const fmt = (v) => v >= 1 ? '$'+v.toFixed(4) : (v > 0 ? '$'+v.toFixed(6) : '-');

        // ── Current policy + exact progress to next tier ──
        const activeDef = tierDefs[tier];
        let activePolicy = 'Initial SL đang bảo vệ';
        if (tier === 2) {
            activePolicy = `Protection SL · khóa entry ${Number(cfg.t2_lock_pct).toFixed(2)}%`;
        } else if (tier >= 3 && activeDef) {
            activePolicy = `Trailing active · cách peak ${activeDef.distance.toFixed(2)}%`;
        }
        const lastUpdateAge = Number(ps.sl_last_update_ts || 0) > 0
            ? Math.max(0, serverTs - Number(ps.sl_last_update_ts)).toFixed(0)
            : null;
        const activeHtml = `
            <div style="font-size:10px;color:${tierColor};font-weight:700">${activePolicy}</div>
            ${lastUpdateAge !== null ? `<div style="font-size:9px;color:#6e7681">SL update ${lastUpdateAge}s trước</div>` : ''}`;

        let progressHtml = '';
        if (tier >= 5) {
            progressHtml = `
                <div style="font-size:10px;color:#f0883e;font-weight:700">🔥 MAX TIER — T5 đang chạy</div>
                <div style="font-size:9px;color:#8b949e">Trigger ${tierDefs[5].trigger.toFixed(2)}% · timer ${tierDefs[5].timer}s · dist ${tierDefs[5].distance.toFixed(2)}%</div>`;
        } else {
            const nextTier = tier + 1;
            const next = tierDefs[nextTier];
            const timerFields = {2:'protection_ts', 3:'trailing_ts', 4:'tier4_ts', 5:'tier5_ts'};
            const timerStarted = Number(ps[timerFields[nextTier]] || 0);
            const reached = profit >= next.trigger;
            const remaining = Math.max(0, next.trigger - profit);
            const profitPct = Math.max(0, Math.min(100, next.trigger > 0 ? profit / next.trigger * 100 : 0));
            const elapsed = timerStarted > 0 ? Math.max(0, serverTs - timerStarted) : 0;
            const timerPct = reached && timerStarted > 0
                ? Math.max(0, Math.min(100, next.timer > 0 ? elapsed / next.timer * 100 : 100)) : 0;
            let statusText = `Còn ${remaining.toFixed(2)}% lợi nhuận để kích hoạt`;
            let statusColor = profit >= 0 ? '#8b949e' : '#f85149';
            if (reached && timerStarted <= 0) {
                statusText = 'Đã đạt ngưỡng · chờ monitor bắt đầu timer';
                statusColor = '#d29922';
            } else if (reached && elapsed < next.timer) {
                statusText = `Đang xác nhận ${elapsed.toFixed(1)}s / ${next.timer}s`;
                statusColor = '#d29922';
            } else if (reached) {
                statusText = `Timer đủ ${next.timer}s · chờ SL mới hợp lệ để pass`;
                statusColor = '#3fb950';
            }
            const nextPolicy = nextTier === 2
                ? `Protection lock +${Number(cfg.t2_lock_pct).toFixed(2)}% trên entry`
                : `Trailing distance ${next.distance.toFixed(2)}% từ peak`;
            progressHtml = `
                <div style="min-width:210px">
                    <div style="display:flex;justify-content:space-between;gap:8px;font-size:10px">
                        <b style="color:${next.color}">${next.icon} Tiếp theo: ${next.label}</b>
                        <span style="color:#c9d1d9">${profit.toFixed(2)}% / ${next.trigger.toFixed(2)}%</span>
                    </div>
                    <div style="background:#21262d;border-radius:4px;height:6px;margin-top:3px;overflow:hidden">
                        <div style="background:${next.color};height:6px;width:${profitPct}%;transition:width .4s"></div>
                    </div>
                    <div style="font-size:9px;color:${statusColor};margin-top:3px">${statusText}</div>
                    ${reached ? `<div style="background:#21262d;border-radius:3px;height:3px;margin-top:2px;overflow:hidden"><div style="background:#d29922;height:3px;width:${timerPct}%"></div></div>` : ''}
                    <div style="font-size:9px;color:#6e7681;margin-top:2px">${nextPolicy}</div>
                </div>`;
        }

        rows += `<tr style="border-bottom:1px solid #21262d">
            <td style="padding:3px 6px"><b>${p.symbol.replace('USDT','')}</b></td>
            <td style="padding:3px 6px">${p.side === 'LONG' ? '<span style="color:#3fb950">LONG</span>' : '<span style="color:#f85149">SHORT</span>'}</td>
            <td style="padding:3px 6px;color:${profitColor}"><b>${profit.toFixed(2)}%</b></td>
            <td style="padding:5px 8px;min-width:155px">${tierBadge}${activeHtml}</td>
            <td style="padding:5px 8px;min-width:225px">${progressHtml}</td>
            <td style="padding:3px 6px;color:#f85149">${fmt(sl)}</td>
            <td style="padding:3px 6px;color:#58a6ff">${fmt(peak)}</td>
            <td style="padding:3px 6px;color:#d29922">${trailSL > 0 ? fmt(trailSL) : '-'}</td>
        </tr>`;
    });

    if (!rows) {
        el.innerHTML = '<span style="color:#484f58">Chưa có position nào kích hoạt PP</span>';
        return;
    }

    const ladderHtml = `<div style="display:flex;gap:6px;flex-wrap:wrap;margin-bottom:8px">
        ${[2,3,4,5].map(t => {
            const x = tierDefs[t];
            const policy = t === 2 ? `lock +${Number(cfg.t2_lock_pct).toFixed(2)}% entry` : `dist ${x.distance.toFixed(2)}%`;
            return `<span style="font-size:9px;padding:3px 6px;border:1px solid ${x.color}55;border-radius:5px;color:${x.color};background:${x.color}10"><b>${x.icon} T${t}</b> ≥${x.trigger.toFixed(2)}% · ${x.timer}s · ${policy}</span>`;
        }).join('')}
    </div>`;
    el.innerHTML = `${ladderHtml}<div style="overflow-x:auto;-webkit-overflow-scrolling:touch">
      <table style="width:100%;min-width:900px;border-collapse:collapse">
        <tr style="color:#484f58;font-size:10px">
            <th style="text-align:left;padding:2px 6px">Coin</th>
            <th style="padding:2px 6px">Side</th>
            <th style="padding:2px 6px">Lợi hiện tại</th>
            <th style="padding:2px 6px">Tier đang chạy</th>
            <th style="padding:2px 6px">Điều kiện pass tier kế</th>
            <th style="padding:2px 6px">SL hiện tại</th>
            <th style="padding:2px 6px">Peak</th>
            <th style="padding:2px 6px">Trailing SL</th>
        </tr>
        ${rows}
      </table>
    </div>`;
}

async function savePP() {
    const get = (id) => { const el = document.getElementById(id); return el ? (el.type==='checkbox' ? el.checked : el.value) : null; };
    const payload = {
        enabled:               get('pp-enabled'),
        trigger_pct:           parseFloat(get('pp-trigger-pct')),
        timer_secs:            parseInt(get('pp-timer')),
        fee_buffer_pct:        parseFloat(get('pp-fee-buf')),
        protection_buffer_pct: parseFloat(get('pp-protection-buf')),
        trailing_trigger_pct:  parseFloat(get('pp-trail-trigger')),
        trailing_timer_secs:   parseInt(get('pp-trail-timer')),
        trailing_distance_pct: parseFloat(get('pp-trail-dist')),
        tier4_trigger_pct:     parseFloat(get('pp-tier4-threshold')),
        tier4_timer_secs:      parseInt(get('pp-tier4-timer')),
        tier4_trail_dist_pct:  parseFloat(get('pp-tier4-dist')),
        tier5_trigger_pct:     parseFloat(get('pp-tier5-threshold')),
        tier5_timer_secs:      parseInt(get('pp-tier5-timer')),
        tier5_trail_dist_pct:  parseFloat(get('pp-tier5-dist')),
        apply_scan:            get('pp-apply-scan'),
        apply_pump:            get('pp-apply-pump'),
    };
    const r = await apiPost('/api/pp/settings', payload);
    const msg = document.getElementById('pp-save-msg');
    if (msg) {
        msg.textContent = r.ok ? '✅ Đã lưu' : '❌ ' + (r.msg || 'Lỗi');
        msg.style.color = r.ok ? '#3fb950' : '#f85149';
        setTimeout(() => { if (msg) msg.textContent = ''; }, 3000);
    }
}

function togglePartialTP() {
    const body  = document.getElementById('partial-tp-body');
    const arrow = document.getElementById('partial-tp-arrow');
    if (!body) return;
    const hidden = body.style.display === 'none';
    body.style.display = hidden ? 'block' : 'none';
    if (arrow) arrow.textContent = hidden ? '▲' : '▼';
    if (hidden) loadPartialTP();
}

async function loadPartialTP() {
    try {
        const r = await fetch('/api/partial_tp/settings');
        const d = await r.json();
        if (!d.ok) return;
        const s = d.settings;
        const set = (id, val) => { const el = document.getElementById(id); if (el) { if (el.type==='checkbox') el.checked=!!val; else el.value=val; } };
        set('ptp-enabled',    s.enabled);
        set('ptp-tp1-pct',    s.tp1_pct);
        set('ptp-tp1-close',  s.tp1_close_pct);
        set('ptp-move-sl',    s.move_sl_be);
        set('ptp-tp2-enabled',s.tp2_enabled);
        set('ptp-tp2-pct',    s.tp2_pct);
        set('ptp-tp2-close',  s.tp2_close_pct);
        set('ptp-apply-scan', s.apply_scan);
        set('ptp-apply-pump', s.apply_pump);
    } catch(e) {}
}

async function savePartialTP() {
    const get = (id) => { const el = document.getElementById(id); return el ? (el.type==='checkbox' ? el.checked : el.value) : null; };
    const payload = {
        enabled:       get('ptp-enabled'),
        tp1_pct:       parseFloat(get('ptp-tp1-pct')),
        tp1_close_pct: parseFloat(get('ptp-tp1-close')),
        move_sl_be:    get('ptp-move-sl'),
        tp2_enabled:   get('ptp-tp2-enabled'),
        tp2_pct:       parseFloat(get('ptp-tp2-pct')),
        tp2_close_pct: parseFloat(get('ptp-tp2-close')),
        apply_scan:    get('ptp-apply-scan'),
        apply_pump:    get('ptp-apply-pump'),
    };
    const r = await apiPost('/api/partial_tp/settings', payload);
    const msg = document.getElementById('ptp-save-msg');
    if (msg) {
        msg.textContent = r.ok ? '✅ Đã lưu' : '❌ ' + (r.msg || 'Lỗi');
        msg.style.color = r.ok ? '#3fb950' : '#f85149';
        setTimeout(() => { if (msg) msg.textContent = ''; }, 3000);
    }
}

async function loadP0Settings() {
    try {
        const r = await fetch('/api/p0/settings');
        const d = await r.json();
        if (!d.ok) return;
        const s = d.settings;
        const set = (id, val) => { const el = document.getElementById(id); if (el) { if (el.type === 'checkbox') el.checked = !!val; else el.value = val; } };
        set('p0-btc-enabled',    s.btc_filter_enabled);
        set('p0-btc-block',      s.btc_strong_block);
        set('p0-kill-enabled',   s.daily_kill_switch_enabled);
        set('p0-max-daily-loss', (s.max_daily_loss_pct * 100).toFixed(1));
        set('p0-max-consec',     s.max_consecutive_losses);
        set('p0-risk-pct',       (s.risk_per_trade_pct * 100).toFixed(1));
        set('p0-max-order',      s.risk_max_order_usdt);
        set('p0-max-positions',  s.max_open_positions || 6);
        set('p0-min-rr',         s.min_rr);
        set('p0-sl-struct',      s.sl_structure_enabled);
        set('p0-kill-chaos',     s.chaos_skip_enabled);
        // Gate lọc scan
        set('p0-vol-enabled',    s.entry_vol_confirm_enabled);
        set('p0-vol-ratio',      s.entry_min_vol_ratio);
        set('p0-pb-vol-ratio',   s.pullback_min_vol_ratio);
        set('p0-loc-enabled',    s.location_filter_enabled);
        set('p0-loc-room',       s.location_min_room_atr);
        set('p0-armed-dist-enabled',  s.armed_min_zone_dist_enabled);
        set('p0-armed-dist-pct',      s.armed_min_zone_dist_pct);
        set('p0-armed-delay-enabled', s.armed_min_touch_delay_enabled);
        set('p0-armed-delay-min',     s.armed_min_touch_delay_min);
        set('p0-regime-enabled', s.regime_filter_enabled);
        set('p0-trend-conflict', s.trend_conflict_skip);
        set('p0-conf-min',       s.entry_min_confluence);
        set('p0-conf-edge',      s.entry_min_confluence_edge);
        set('p0-pb-self',        s.pullback_self_relative);
        set('p0-pb-self-ratio',  s.pullback_self_min_ratio);
        set('p0-pb-abs',         s.pullback_vol_threshold);
        updateGateHints();
        updateRiskNote();
    } catch(e) {}
}

// Gợi ý theo số đo thật: đặt ngưỡng này thì bao nhiêu % nến / coin qua được
function updateGateHints() {
    // volume/MA20 — phân vị đo từ 8280 nến 15m trên 46 coin
    const volTable = [[0.5,79],[0.6,69],[0.7,60],[0.8,50],[0.9,43],[1.0,36],[1.2,26]];
    const v = parseFloat(document.getElementById('p0-vol-ratio')?.value);
    const vh = document.getElementById('p0-vol-hint');
    if (vh && !isNaN(v)) {
        let best = volTable[0];
        volTable.forEach(t => { if (Math.abs(t[0]-v) < Math.abs(best[0]-v)) best = t; });
        const warn = v >= 1.0;
        vh.innerHTML = `≈ <b style="color:${warn?'#d29922':'#3fb950'}">${best[1]}%</b> nến qua`
                     + (warn ? ' <span style="color:#d29922">(chặt)</span>' : '');
    }
    // room tới S/R — phân bố đo thật 0.4-1.4×ATR
    const rm = parseFloat(document.getElementById('p0-loc-room')?.value);
    const rh = document.getElementById('p0-loc-hint');
    if (rh && !isNaN(rm)) {
        if (rm >= 1.5)      rh.innerHTML = '<span style="color:#f85149">quá chặt — từng cho 0 PASS</span>';
        else if (rm >= 1.2) rh.innerHTML = '<span style="color:#d29922">chặt</span>';
        else if (rm >= 0.6) rh.innerHTML = '<span style="color:#3fb950">hợp lý</span>';
        else                rh.innerHTML = '<span style="color:#8b949e">lỏng</span>';
    }
    // pullback: giải thích chế độ đang chọn
    const selfOn = document.getElementById('p0-pb-self')?.checked;
    const ratio  = parseFloat(document.getElementById('p0-pb-self-ratio')?.value);
    const absv   = parseFloat(document.getElementById('p0-pb-abs')?.value);
    const ph = document.getElementById('p0-pb-hint');
    if (ph) {
        if (selfOn) {
            ph.innerHTML = `Đang so với <b style="color:#3fb950">chính coin đó</b>: `
              + `coin được dùng pullback nếu ATR hiện tại ≥ <b>${isNaN(ratio)?'?':ratio}</b>× `
              + `trung vị ATR riêng của nó. Ô tuyệt đối bên cạnh không dùng.<br>`
              + `Coin biến động thấp (TSLA 0.8%, XAU 1.1%, SPCX 1.2%) không còn bị khoá vĩnh viễn.`;
        } else {
            ph.innerHTML = `<span style="color:#d29922">Đang dùng ngưỡng tuyệt đối ${isNaN(absv)?'?':absv}%</span> `
              + `(cách cũ). Đo thật: khoá 8 coin, <b>5 con trong đó CÓ setup pullback hợp lệ</b>. `
              + `Coin ATR thấp bị khoá vĩnh viễn vì không bao giờ chạm nổi ngưỡng.`;
        }
    }
}

function updateRiskNote() {
    const note = document.getElementById('p0-risk-note');
    if (!note) return;
    const riskPct  = parseFloat(document.getElementById('p0-risk-pct')?.value) || 1.0;
    const maxOrder = parseFloat(document.getElementById('p0-max-order')?.value) || 50;
    // Lấy balance từ dashboard
    const balEl = document.getElementById('stat-wallet');
    const balStr = balEl ? balEl.textContent.replace(/[^0-9.]/g,'') : '0';
    const balance = parseFloat(balStr) || 0;

    if (balance <= 0) { note.innerHTML = '— (chưa có balance)'; return; }

    const riskUsdt   = balance * riskPct / 100;
    const sl2pct     = riskUsdt / 0.02;   // notional nếu SL=2%
    const autoMax    = balance * 0.5;     // max notional tự động = 50% balance
    const maxCap     = maxOrder > 0 ? Math.min(maxOrder, autoMax) : autoMax;
    const notional   = Math.min(sl2pct, maxCap);
    const lev        = parseInt(document.getElementById('set-leverage')?.value) || 5;
    const margin     = notional / lev;

    note.innerHTML =
        `💰 Balance: <b style="color:#e6edf3">$${balance.toFixed(2)}</b> &nbsp;|&nbsp; ` +
        `Risk ${riskPct}% = <b style="color:#f85149">$${riskUsdt.toFixed(2)}</b><br>` +
        `📐 Notional (SL=2%): <b style="color:#58a6ff">$${sl2pct.toFixed(1)}</b> → cap tại $${maxCap.toFixed(0)} (50% balance)<br>` +
        `🎯 Notional thực tế: <b style="color:#3fb950">$${notional.toFixed(1)}</b> &nbsp;|&nbsp; ` +
        `Margin (${lev}x): <b style="color:#3fb950">$${margin.toFixed(2)}</b><br>` +
        `<span style="color:${notional>=maxCap?'#d29922':'#484f58'}">` +
        `${notional>=maxCap?'⚠️ Đang bị cap — tự scale theo balance':'✅ Không bị cap'}</span>`;
}

async function saveP0Settings() {
    const get = (id) => { const el = document.getElementById(id); return el ? (el.type === 'checkbox' ? el.checked : el.value) : null; };
    const payload = {
        btc_filter_enabled:       get('p0-btc-enabled'),
        btc_strong_block:         get('p0-btc-block'),
        daily_kill_switch_enabled:get('p0-kill-enabled'),
        max_daily_loss_pct:       parseFloat(get('p0-max-daily-loss')) / 100,
        max_consecutive_losses:   parseInt(get('p0-max-consec')),
        risk_per_trade_pct:       parseFloat(get('p0-risk-pct')) / 100,
        risk_max_order_usdt:      parseFloat(get('p0-max-order')),
        max_open_positions:       parseInt(get('p0-max-positions')) || 6,
        min_rr:                   parseFloat(get('p0-min-rr')),
        sl_structure_enabled:     get('p0-sl-struct'),
        chaos_skip_enabled:       get('p0-kill-chaos'),
        // Gate lọc scan
        entry_vol_confirm_enabled: get('p0-vol-enabled'),
        entry_min_vol_ratio:       parseFloat(get('p0-vol-ratio')),
        pullback_min_vol_ratio:    parseFloat(get('p0-pb-vol-ratio')),
        location_filter_enabled:   get('p0-loc-enabled'),
        location_min_room_atr:     parseFloat(get('p0-loc-room')),
        armed_min_zone_dist_enabled:   get('p0-armed-dist-enabled'),
        armed_min_zone_dist_pct:       parseFloat(get('p0-armed-dist-pct')),
        armed_min_touch_delay_enabled: get('p0-armed-delay-enabled'),
        armed_min_touch_delay_min:     parseFloat(get('p0-armed-delay-min')),
        regime_filter_enabled:     get('p0-regime-enabled'),
        trend_conflict_skip:       get('p0-trend-conflict'),
        entry_min_confluence:      parseInt(get('p0-conf-min')),
        entry_min_confluence_edge: parseInt(get('p0-conf-edge')),
        pullback_self_relative:    get('p0-pb-self'),
        pullback_self_min_ratio:   parseFloat(get('p0-pb-self-ratio')),
        pullback_vol_threshold:    parseFloat(get('p0-pb-abs')),
    };
    // Bỏ field NaN để không ghi rác vào config khi input trống
    Object.keys(payload).forEach(k => {
        if (typeof payload[k] === 'number' && isNaN(payload[k])) delete payload[k];
    });
    const r = await apiPost('/api/p0/settings', payload);
    const msg = document.getElementById('p0-save-msg');
    if (msg) {
        msg.textContent = r.ok ? '✅ Đã lưu' : '❌ ' + (r.msg || 'Lỗi');
        msg.style.color = r.ok ? '#3fb950' : '#f85149';
        setTimeout(() => { if (msg) msg.textContent = ''; }, 3000);
    }
    if (r.ok) updateGateHints();
}

// ══════════════════════════════════════════════════════════════════
// COINGLASS LIQUIDATION HEATMAP
// ══════════════════════════════════════════════════════════════════

</script>
<div id="fb-bot-link" style="margin:24px auto 32px;max-width:900px;padding:16px;border:1px solid #30363d;border-radius:10px;background:#161b22;text-align:center">
  <div style="font-size:15px;font-weight:600;color:#e6edf3;margin-bottom:6px">📘 Bot Facebook Page "Nhật ký Trade crypto"</div>
  <div style="font-size:12px;color:#8b949e;margin-bottom:12px">Đăng bài tự động 7:00 sáng · đăng bài tự viết kèm ảnh · tải ảnh đại diện/ảnh bìa</div>
  <a id="fb-bot-href" href="#" target="_blank" rel="noopener" style="display:inline-block;padding:10px 20px;border-radius:8px;background:#1877f2;color:#fff;font-weight:600;text-decoration:none">Mở trang Bot Facebook ↗</a>
</div>
<script>document.getElementById('fb-bot-href').href = location.protocol + '//' + location.hostname + ':5556/';</script>
</body>
</html>"""


@app.after_request
def disable_dashboard_cache(response):
    """Always deliver the current embedded dashboard after a deployment."""
    if response.mimetype == "text/html" or request.path in {"/", "/login"}:
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
        response.headers["Pragma"] = "no-cache"
        response.headers["Expires"] = "0"
    return response


@app.before_request
def check_auth():
    """
    Chặn mọi request chưa đăng nhập (trừ /login, /logout, /static).

    Trước đây hàm này set session["authenticated"] = True cho MỌI request
    → mật khẩu vô hiệu hoàn toàn. Đây là lớp chặn chính, đặt ở đây để
    route nào quên gắn @require_auth vẫn được bảo vệ.
    """
    if session.get("authenticated"):
        return None
    p = request.path or "/"
    if p.startswith("/login") or p.startswith("/logout") or p.startswith("/static"):
        return None
    if p.startswith("/api/"):
        return jsonify({"ok": False, "error": "unauthorized",
                        "login_required": True}), 401
    return redirect(url_for("login"))
@app.route("/")
@require_auth
def index():
    # New pro UI is the default; the full legacy dashboard lives at /classic.
    from pro_dashboard import PRO_HTML
    return render_template_string(PRO_HTML)


@app.route("/classic")
@require_auth
def classic_index():
    return render_template_string(HTML_TEMPLATE)


@app.route("/api/state")
def api_state():
    if _state is None:
        return jsonify({"error": "not initialized"})

    # Dùng timeout để không block mãi khi bot đang giữ lock
    acquired = _lock.acquire(timeout=5)
    if not acquired:
        # Trả về data cũ từ cache nếu có, không để dashboard trắng
        return jsonify({"error": "not initialized"})
    try:
        s = dict(_state)
        tlog = list(_state.get("trade_log", []))
        open_pos = list(_state.get("open_positions", []))
        splits = dict(_state.get("split_positions", {}))
        prices = dict(_state.get("prices", {}))
        liq_data = dict(_state.get("liq_data", {}))
        watchlist = list(_state.get("_watchlist", []))
        candidates = list(_state.get("candidates", []))
    finally:
        _lock.release()

    financial = _financial_snapshot(tlog, s)
    all_closed = _closed_cycles(financial)
    outcomes = _complete_closed_cycles(financial)
    financial_events = _financial_events(financial)
    totals = _financial_totals(financial, financial_events, outcomes)
    today = datetime.now().strftime("%Y-%m-%d")
    today_events = [
        event for event in financial_events
        if str(event.get("time", "")).startswith(today)
    ]
    today_totals = _event_totals(today_events)
    today_net_pnl = today_totals["period_net_pnl"]
    unrealized = sum(p.get("_pnl", 0) for p in open_pos)
    account = financial.get("account", {})

    open_fmt = []
    for p in open_pos:
        amt = float(p.get("positionAmt", 0))
        open_fmt.append({"symbol": p.get("symbol",""), "side": "LONG" if amt > 0 else "SHORT",
            "entry": float(p.get("entryPrice",0)), "mark": p.get("_mark",0),
            "qty": abs(amt), "pnl": p.get("_pnl",0), "pct": p.get("_pct",0), "lev": p.get("_lev",10)})

    # Pending orders — đọc từ state cache (không cần lock riêng)
    pending_orders = list(s.get("pending_orders_cache", []))

    # Keep incomplete rows visible and labelled, but never include them in the
    # canonical complete-outcome denominator or win rate.
    recent = list(reversed(all_closed[-15:]))
    trades_fmt = [{
        "symbol": c.get("symbol", ""), "side": c.get("side", ""),
        "entry": c.get("entry_price", 0), "close": c.get("close_price", 0),
        "pnl": c.get("net_pnl"), "pct": 0,
        "time": c.get("closed_at", ""), "complete": bool(c.get("complete", False)),
        "net_complete": bool(c.get("net_complete", c.get("net_pnl") is not None)),
        "incomplete_reason": (
            "window_boundary" if c.get("boundary_start")
            else "funding_or_commission" if not c.get("net_complete", True)
            else ""
        ),
        "cycle_id": c.get("cycle_id", ""),
    } for c in recent]

    # Entry targets — vùng liq THẬT từ WS real-time (giống Coinglass)
    # Chỉ hiện khi liq tracker đã có đủ data thật, không fallback giá fake
    # Entry targets — cache 10s để không tính lại mỗi request 3s
    _et_cache = getattr(api_state, "_entry_targets_cache", {})
    _et_ts    = getattr(api_state, "_entry_targets_ts", 0)
    if time.time() - _et_ts > 10:
        entry_targets = {}
        liq_tracker = _state.get("liq_tracker") if _state else None
        for sym in watchlist:
            p = prices.get(sym, 0)
            if p <= 0:
                continue
            short_trigger = None
            long_trigger  = None
            has_real_data = False

            if liq_tracker and liq_tracker.total_liq_usd(sym) > 0:
                try:
                    heatmap = liq_tracker.get_liq_heatmap(sym) or {}
                    if heatmap:
                        above = [(pr, usd) for pr, usd in heatmap.items() if pr > p and usd >= 50_000]
                        below = [(pr, usd) for pr, usd in heatmap.items() if pr < p and usd >= 50_000]
                        if above:
                            short_trigger = max(above, key=lambda x: x[0])[0]
                        if below:
                            long_trigger = min(below, key=lambda x: x[0])[0]
                        has_real_data = True
                except Exception:
                    pass

            if not has_real_data:
                liq_api = _state.get("liq_api_cache") if _state else None
                if liq_api and liq_api.is_ready(sym):
                    try:
                        heatmap = liq_api.get_heatmap(sym) or {}
                        if heatmap:
                            above = [(pr, usd) for pr, usd in heatmap.items() if pr > p and usd >= 10_000]
                            below = [(pr, usd) for pr, usd in heatmap.items() if pr < p and usd >= 10_000]
                            if above:
                                short_trigger = max(above, key=lambda x: x[1])[0]
                            if below:
                                long_trigger = max(below, key=lambda x: x[1])[0]
                            has_real_data = True
                    except Exception:
                        pass

            if not has_real_data:
                short_trigger = round(p * 1.01, 2 if p >= 100 else 6)
                long_trigger  = round(p * 0.99, 2 if p >= 100 else 6)

            entry_targets[sym] = {
                "short_entry": float(short_trigger) if short_trigger else 0,
                "long_entry":  float(long_trigger)  if long_trigger  else 0,
                "has_real_data": has_real_data,
            }
        api_state._entry_targets_cache = entry_targets
        api_state._entry_targets_ts    = time.time()
    else:
        entry_targets = _et_cache

    resp = jsonify({
        "running": s.get("running", False) and not s.get("paused", False),
        "auto_cancel_orphan": s.get("auto_cancel_orphan", False),
        "balance": account.get("wallet_balance", 0),
        "wallet_balance": account.get("wallet_balance", 0),
        "margin_balance": account.get("margin_balance", 0),
        "available_balance": account.get("available_balance", 0),
        "today_pnl": today_net_pnl,
        "today_net_pnl": today_net_pnl,
        "total_pnl": totals["period_net_pnl"],
        "period_net_pnl": totals["period_net_pnl"],
        "gross": totals["gross"],
        "commission": totals["commission"],
        "funding": totals["funding"],
        "transfer": totals["transfer"],
        "unrealized": unrealized,
        "win_rate": totals["win_rate"],
        "wins": totals["wins"], "losses": totals["losses"],
        "total_trades": totals["closed_cycles"],
        "closed_cycles": totals["closed_cycles"],
        "incomplete_cycles": totals["incomplete_cycles"],
        "net_complete": totals["net_complete"],
        "commission_complete": totals["commission_complete"],
        "incomplete_financial_events": totals["incomplete_event_count"],
        "financial_source": financial.get("source", "legacy"),
        "source": financial.get("source", "legacy"),
        "synced_at": financial.get("synced_at", ""),
        "stale": bool(financial.get("stale", True)),
        "syncing": bool(financial.get("syncing", False)),
        "errors": financial.get("errors", []),
        "window_start": financial.get("window_start", ""),
        "window_clipped": bool(financial.get("window_clipped", False)),
        "non_usdt_commission_assets": financial.get("non_usdt_commission_assets", []),
        "ambiguous_funding_event_ids": financial.get("ambiguous_funding_event_ids", []),
        "financial_warnings": financial.get("financial_warnings", []),
        # Profit Protection presentation snapshot. This mirrors the exact
        # runtime config used by bot.py; it does not alter tier logic.
        "server_ts": time.time(),
        "pp_settings": {
            "t2_trigger_pct": getattr(_config, "PP_TRIGGER_PCT", 0.6),
            "t2_timer_secs": getattr(_config, "PP_TIMER_SECS", 5),
            "t2_lock_pct": (
                getattr(_config, "PP_FEE_BUFFER_PCT", 0.15)
                + getattr(_config, "PP_PROTECTION_BUFFER_PCT", 0.25)
            ),
            "t3_trigger_pct": getattr(_config, "PP_TRAILING_TRIGGER_PCT", 1.0),
            "t3_timer_secs": getattr(_config, "PP_TRAILING_TIMER_SECS", 3),
            "t3_distance_pct": getattr(_config, "PP_TRAILING_DISTANCE_PCT", 0.5),
            "t4_trigger_pct": getattr(_config, "PP_TIER4_TRIGGER_PCT", 2.0),
            "t4_timer_secs": getattr(_config, "PP_TIER4_TIMER_SECS", 3),
            "t4_distance_pct": getattr(_config, "PP_TIER4_TRAIL_DIST_PCT", 0.3),
            "t5_trigger_pct": getattr(_config, "PP_TIER5_TRIGGER_PCT", 3.0),
            "t5_timer_secs": getattr(_config, "PP_TIER5_TIMER_SECS", 3),
            "t5_distance_pct": getattr(_config, "PP_TIER5_TRAIL_DIST_PCT", 0.15),
        },
        "scan_no": s.get("scan_no", 0), "last_scan": s.get("last_scan", "--:--"),
        "liq_connected": s.get("liq_connected", False),
        "ai_analyzing": s.get("ai_analyzing", False),
        "ai_last_run": s.get("ai_last_run", ""),
        "open_positions": open_fmt, "pending_orders": pending_orders,
        "prices": prices,
        # Giảm liq_data: chỉ trả về top 10 coins có volume lớn nhất
        "liq_data": dict(sorted(liq_data.items(), key=lambda x: x[1].get("total_vol", 0), reverse=True)[:10]) if liq_data else {},
        "trades_history": trades_fmt,
        "watchlist": watchlist,
        "pp_state": {k: {"tier": v.get("tier",1), "current_sl": v.get("current_sl",0),
                         "trailing_sl": v.get("trailing_sl",0), "peak": v.get("peak_price",0),
                         "peak_price": v.get("peak_price",0),
                         "tp": v.get("tp", 0),
                         "protection_ts": v.get("protection_ts",0),
                         "trailing_ts": v.get("trailing_ts",0),
                         "tier4_ts": v.get("tier4_ts",0),
                         "tier5_ts": v.get("tier5_ts",0),
                         "sl_last_update_ts": v.get("sl_last_update_ts",0)}
                     for k, v in s.get("_pp_state", {}).items()},
        "settings": {
            "max_order_usdt": getattr(_config, "MAX_ORDER_USDT", 15),
            "leverage": getattr(_config, "LEVERAGE", 10),
            "max_open_positions": getattr(_config, "MAX_OPEN_POSITIONS", 6),
        },
        "reversal_monitor_enabled": getattr(_config, "REVERSAL_MONITOR_ENABLED", True),
        "reversal_alert_only":      getattr(_config, "REVERSAL_ALERT_ONLY", False),
        "pump_reversal_floor_pct":      getattr(_config, "PUMP_REVERSAL_FLOOR_PCT", 0.3),
        "scan_protect_enabled":     getattr(_config, "SCAN_PROTECT_ENABLED", True),
        "profit_lock_enabled":      getattr(_config, "PROFIT_LOCK_ENABLED", True),
        "trailing_lock_enabled":    getattr(_config, "TRAILING_LOCK_ENABLED", True),
        "mfe_scan_enabled":         getattr(_config, "MFE_SCAN_ENABLED", True),
        "mfe_retrace_pct":          getattr(_config, "MFE_RETRACE_PCT", 0.40),
        "entry_offset_enabled":     getattr(_config, "ENTRY_OFFSET_ENABLED", False),
        "entry_offset_pct":         getattr(_config, "ENTRY_OFFSET_PCT", 0.003),
        "armed_entry_ttl_secs":     getattr(_config, "ARMED_ENTRY_TTL_SECS", 3600),
        "breakeven_exit_enabled":     getattr(_config, "BREAKEVEN_EXIT_ENABLED", True),
        "breakeven_pump_hold_seconds": getattr(_config, "BREAKEVEN_PUMP_HOLD_SECONDS", 180),
        "breakeven_scan_hold_seconds": getattr(_config, "BREAKEVEN_SCAN_HOLD_SECONDS", 300),
        "breakeven_pump_peak_pct":    getattr(_config, "BREAKEVEN_PUMP_PEAK_PCT", 3.0),
        "breakeven_scan_peak_pct":    getattr(_config, "BREAKEVEN_SCAN_PEAK_PCT", 2.0),
        "breakeven_pump_pnl_floor":   getattr(_config, "BREAKEVEN_PUMP_PNL_FLOOR", 1.0),
        "breakeven_scan_pnl_floor":   getattr(_config, "BREAKEVEN_SCAN_PNL_FLOOR", 0.7),
        "breakeven_reversal_confirm": getattr(_config, "BREAKEVEN_REVERSAL_CONFIRM", 2),
        "profit_lock_enabled":        getattr(_config, "PROFIT_LOCK_ENABLED", True),
        "profit_lock_apply_pump":     getattr(_config, "PROFIT_LOCK_APPLY_PUMP", False),
        "profit_lock_min_pct":        getattr(_config, "PROFIT_LOCK_MIN_PCT", 15.0),
        "profit_lock_high_pct":       getattr(_config, "PROFIT_LOCK_HIGH_PCT", 30.0),
        "profit_lock_speed_pct":      getattr(_config, "PROFIT_LOCK_SPEED_PCT", 1.5),
        "max_loss_enabled":         getattr(_config, "MAX_LOSS_ENABLED", True),
        "max_loss_value":           getattr(_config, "MAX_LOSS_PER_POSITION", 20.0),
        "candidates": [{"symbol": c.symbol, "signal": c.signal, "score": c.score,
                         "rsi": c.rsi, "trend": c.trend, "reason": c.reason,
                         "price": prices.get(c.symbol, 0)}
                        for c in candidates[:10]] if candidates else [],
        # Phễu lọc: coin đã quét nhưng bị loại + lý do. Chỉ để xem.
        "scan_rejected": list(_state.get("scan_rejected", []))[:60],
        "pending_watch": _get_pending_watch_safe(),
        "armed_entries": {sym: {"signal": v["signal"], "entry_price": v["entry_price"],
                                "raw_entry": v.get("raw_entry", v["entry_price"]),
                                "sl": v["sl"], "tp": v["tp"], "rr": v["rr"],
                                "score": v["score"], "ts": v["ts"],
                                "reason": v.get("reason","")}
                          for sym, v in _state.get("armed_entries", {}).items()} if _state else {},        "split_positions_web": [{
            "symbol": sym, "direction": sp.direction,
            "entry1": sp.entry1, "entry2": sp.entry2,
            "sl": sp.sl, "tp": sp.tp,
            "filled1": sp.filled1, "filled2": sp.filled2,
        } for sym, sp in splits.items()],
        "entry_targets": entry_targets,
        "auto_liq_zone": _get_auto_liq_zone_safe(),
        "intraday_paper": _get_intraday_paper_safe(),
        "cross_sectional": _get_cross_sectional_safe(),
        "funding_fade": _get_funding_fade_safe(),
        "copy_trading": _get_copy_trading_safe(),
        "grid_copy": _get_grid_copy_safe(),
        "risk_alert": _get_risk_alert_safe(),
        "ai_bias": _get_ai_bias_safe(),
    })
    return resp


@app.route("/api/auto-liq-zone", methods=["GET"])
@require_auth
def api_auto_liq_zone():
    return jsonify(_get_auto_liq_zone_safe())


def _auto_liq_service_or_error():
    with _lock:
        service = _state.get("_auto_liq_service") if _state else None
    return service


@app.route("/api/auto-liq-zone/add", methods=["POST"])
@require_auth
def api_auto_liq_zone_add():
    service = _auto_liq_service_or_error()
    if service is None:
        return jsonify({"ok": False, "error": "Dịch vụ chưa khởi động"}), 503
    data = request.get_json() or {}
    result = service.add(data.get("symbol"), data.get("side"), data.get("refresh_interval"))
    return jsonify(result), (200 if result.get("ok") else 400)


@app.route("/api/auto-liq-zone/update", methods=["POST"])
@require_auth
def api_auto_liq_zone_update():
    service = _auto_liq_service_or_error()
    if service is None:
        return jsonify({"ok": False, "error": "Dịch vụ chưa khởi động"}), 503
    data = request.get_json() or {}
    result = service.update(data.get("id"), side=data.get("side"),
                            refresh_interval=data.get("refresh_interval"))
    return jsonify(result), (200 if result.get("ok") else 400)


@app.route("/api/auto-liq-zone/toggle", methods=["POST"])
@require_auth
def api_auto_liq_zone_toggle():
    service = _auto_liq_service_or_error()
    if service is None:
        return jsonify({"ok": False, "error": "Dịch vụ chưa khởi động"}), 503
    data = request.get_json() or {}
    result = service.toggle(data.get("id"), bool(data.get("enabled")))
    return jsonify(result), (200 if result.get("ok") else 409)


@app.route("/api/auto-liq-zone/delete", methods=["POST"])
@require_auth
def api_auto_liq_zone_delete():
    service = _auto_liq_service_or_error()
    if service is None:
        return jsonify({"ok": False, "error": "Dịch vụ chưa khởi động"}), 503
    result = service.delete((request.get_json() or {}).get("id"))
    return jsonify(result), (200 if result.get("ok") else 409)


@app.route("/api/auto-liq-zone/refresh", methods=["POST"])
@require_auth
def api_auto_liq_zone_refresh():
    service = _auto_liq_service_or_error()
    if service is None:
        return jsonify({"ok": False, "error": "Dịch vụ chưa khởi động"}), 503
    result = service.force_refresh((request.get_json() or {}).get("id"))
    return jsonify(result), (200 if result.get("ok") else 400)


@app.route("/api/intraday-paper/toggle", methods=["POST"])
@require_auth
def api_intraday_paper_toggle():
    with _lock:
        service = _state.get("_intraday_paper_service") if _state else None
    if service is None:
        return jsonify({"ok": False, "error": "Dịch vụ chưa khởi động"}), 503
    result = service.toggle(bool((request.get_json() or {}).get("enabled")))
    return jsonify(result)


@app.route("/api/intraday-paper/real-toggle", methods=["POST"])
@require_auth
def api_intraday_real_toggle():
    with _lock:
        service = _state.get("_intraday_paper_service") if _state else None
    if service is None:
        return jsonify({"ok": False, "error": "Dịch vụ chưa khởi động"}), 503
    data = request.get_json() or {}
    result = service.toggle_real(bool(data.get("enabled")))
    return jsonify(result), (200 if result.get("ok") else 409)


@app.route("/api/intraday-paper/settings", methods=["POST"])
@require_auth
def api_intraday_paper_settings():
    with _lock:
        service = _state.get("_intraday_paper_service") if _state else None
    if service is None:
        return jsonify({"ok": False, "error": "Dịch vụ chưa khởi động"}), 503
    data = request.get_json() or {}
    result = service.update_settings(data.get("margin_usdt"), data.get("leverage"))
    return jsonify(result), (200 if result.get("ok") else 409)


def _cross_sectional_service():
    with _lock:
        return _state.get("_cross_sectional_service") if _state else None


@app.route("/api/cross-sectional/toggle", methods=["POST"])
@require_auth
def api_cross_sectional_toggle():
    service = _cross_sectional_service()
    if service is None:
        return jsonify({"ok": False, "error": "Dịch vụ Cross-Sectional chưa khởi động"}), 503
    result = service.toggle(bool((request.get_json() or {}).get("enabled")))
    return jsonify(result), (200 if result.get("ok") else 409)


@app.route("/api/cross-sectional/real-toggle", methods=["POST"])
@require_auth
def api_cross_sectional_real_toggle():
    service = _cross_sectional_service()
    if service is None:
        return jsonify({"ok": False, "error": "Dịch vụ Cross-Sectional chưa khởi động"}), 503
    result = service.toggle_real(bool((request.get_json() or {}).get("enabled")))
    return jsonify(result), (200 if result.get("ok") else 409)


@app.route("/api/cross-sectional/settings", methods=["POST"])
@require_auth
def api_cross_sectional_settings():
    service = _cross_sectional_service()
    if service is None:
        return jsonify({"ok": False, "error": "Dịch vụ Cross-Sectional chưa khởi động"}), 503
    data = request.get_json() or {}
    result = service.update_settings(
        data.get("margin_usdt"), data.get("leverage"),
        protection_enabled=bool(data.get("protection_enabled")),
    )
    return jsonify(result), (200 if result.get("ok") else 409)


@app.route("/api/intraday-paper/symbol/add", methods=["POST"])
@require_auth
def api_intraday_symbol_add():
    with _lock:
        service = _state.get("_intraday_paper_service") if _state else None
    if service is None:
        return jsonify({"ok": False, "error": "Dịch vụ chưa khởi động"}), 503
    result = service.add_symbol((request.get_json() or {}).get("symbol"))
    return jsonify(result), (200 if result.get("ok") else 400)


@app.route("/api/intraday-paper/symbol/remove", methods=["POST"])
@require_auth
def api_intraday_symbol_remove():
    with _lock:
        service = _state.get("_intraday_paper_service") if _state else None
    if service is None:
        return jsonify({"ok": False, "error": "Dịch vụ chưa khởi động"}), 503
    result = service.remove_symbol((request.get_json() or {}).get("symbol"))
    return jsonify(result), (200 if result.get("ok") else 409)


@app.route("/api/intraday-paper/real-symbol", methods=["POST"])
@require_auth
def api_intraday_real_symbol():
    with _lock:
        service = _state.get("_intraday_paper_service") if _state else None
    if service is None:
        return jsonify({"ok": False, "error": "Dịch vụ chưa khởi động"}), 503
    data = request.get_json() or {}
    result = service.set_real_symbol(data.get("symbol"), bool(data.get("enabled")))
    return jsonify(result), (200 if result.get("ok") else 409)


@app.route("/api/intraday-paper/auto-scan", methods=["POST"])
@require_auth
def api_intraday_auto_scan():
    with _lock:
        service = _state.get("_intraday_paper_service") if _state else None
    if service is None:
        return jsonify({"ok": False, "error": "Dịch vụ chưa khởi động"}), 503
    result = service.start_auto_scan()
    return jsonify(result), (200 if result.get("ok") else 409)


@app.route("/api/intraday-paper/reset", methods=["POST"])
@require_auth
def api_intraday_paper_reset():
    with _lock:
        service = _state.get("_intraday_paper_service") if _state else None
    if service is None:
        return jsonify({"ok": False, "error": "Dịch vụ chưa khởi động"}), 503
    result = service.reset_history()
    return jsonify(result), (200 if result.get("ok") else 409)


@app.route("/api/protected-pending-coins", methods=["GET"])
@require_auth
def api_protected_pending_coins():
    """Return symbols whose manual pending orders automatic cleanup preserves."""
    if _state is None or _lock is None:
        return jsonify({"ok": False, "msg": "Bot chưa khởi động"}), 503
    with _lock:
        coins = list(_state.get("protected_pending_order_coins", []))
    return jsonify({"ok": True, "coins": coins})


@app.route("/api/protected-pending-coins/add", methods=["POST"])
@require_auth
def api_add_protected_pending_coin():
    if _state is None or _lock is None:
        return jsonify({"ok": False, "msg": "Bot chưa khởi động"}), 503
    try:
        symbol = _normalize_protected_pending_symbol(
            (request.get_json() or {}).get("symbol", "")
        )
    except ValueError as exc:
        return jsonify({"ok": False, "msg": str(exc)}), 400

    with _protected_pending_file_lock:
        with _lock:
            current = list(_state.get("protected_pending_order_coins", []))
            if symbol in current:
                return jsonify({"ok": False, "msg": f"{symbol} đã được bảo vệ"})
            updated = current + [symbol]
            if not _save_protected_pending_coins_unlocked(updated):
                return jsonify({"ok": False, "msg": "Không lưu được danh sách"}), 500
            _state["protected_pending_order_coins"] = updated
            _config.PROTECTED_PENDING_ORDER_COINS = list(updated)

    logger.info(f"[OrderProtect] Added {symbol}")
    return jsonify({"ok": True, "msg": f"🛡 Đã bảo vệ order {symbol}", "coins": updated})


@app.route("/api/protected-pending-coins/remove", methods=["POST"])
@require_auth
def api_remove_protected_pending_coin():
    if _state is None or _lock is None:
        return jsonify({"ok": False, "msg": "Bot chưa khởi động"}), 503
    try:
        symbol = _normalize_protected_pending_symbol(
            (request.get_json() or {}).get("symbol", "")
        )
    except ValueError as exc:
        return jsonify({"ok": False, "msg": str(exc)}), 400

    with _protected_pending_file_lock:
        with _lock:
            current = list(_state.get("protected_pending_order_coins", []))
            if symbol not in current:
                return jsonify({"ok": False, "msg": f"{symbol} không có trong danh sách"})
            updated = [coin for coin in current if coin != symbol]
            if not _save_protected_pending_coins_unlocked(updated):
                return jsonify({"ok": False, "msg": "Không lưu được danh sách"}), 500
            _state["protected_pending_order_coins"] = updated
            _config.PROTECTED_PENDING_ORDER_COINS = list(updated)

    logger.info(f"[OrderProtect] Removed {symbol}")
    return jsonify({"ok": True, "msg": f"Đã bỏ bảo vệ {symbol}", "coins": updated})


@app.route("/api/set_auto_cancel", methods=["POST"])
def api_set_auto_cancel():
    """Bật/tắt tự động huỷ lệnh entry chờ không có vị thế."""
    data = request.get_json() or {}
    enabled = bool(data.get("enabled", False))
    with _lock:
        _state["auto_cancel_orphan"] = enabled
    msg = "✅ Bật tự động huỷ lệnh chờ không có vị thế" if enabled else "⏸ Tắt tự động huỷ — lệnh manual được giữ"
    logger.info(f"[AutoCancel] {msg}")
    return jsonify({"ok": True, "msg": msg, "enabled": enabled})


@app.route("/api/cancel_all_pending", methods=["POST"])
def api_cancel_all_pending():
    """Huỷ ngay tất cả lệnh LIMIT entry đang chờ không có vị thế."""
    if not _exchange:
        return jsonify({"ok": False, "msg": "Exchange not connected"})
    try:
        # Lấy positions đang mở
        all_pos = _exchange._get("/fapi/v2/positionRisk", signed=True)
        open_syms = {p["symbol"] for p in all_pos
                     if abs(float(p.get("positionAmt", 0))) > 0}

        # Lấy tất cả lệnh đang chờ
        all_orders = _exchange._get("/fapi/v1/openOrders", signed=True)

        cancelled = []
        kept = []
        for o in all_orders:
            sym      = o.get("symbol", "")
            otype    = o.get("type", "")
            reduce   = o.get("reduceOnly", False)
            order_id = o.get("orderId")
            client_id = str(o.get("clientOrderId") or o.get("origClientOrderId") or "")

            # Auto-liquidity entries are managed by their own toggle/delete API.
            if client_id.startswith("alqz_"):
                kept.append(f"{sym} {otype} (auto-liq)")
                continue

            # Bulk cleanup never overrides the protected list. Exact row-level
            # cancel remains the explicit manual override.
            with _lock:
                if _web_is_protected_pending_symbol(sym):
                    kept.append(f"{sym} {otype} (protected)")
                    continue

                # Chỉ huỷ đúng ENTRY LIMIT không có vị thế. Keep the
                # protection lock held across check + destructive request so
                # an add request cannot return before an older delete finishes.
                if otype == "LIMIT" and not reduce and sym not in open_syms:
                    try:
                        _exchange._delete("/fapi/v1/order",
                                          {"symbol": sym, "orderId": order_id})
                        cancelled.append(f"{sym} {otype}")
                    except Exception as e:
                        logger.error(f"Cancel order {sym} {order_id}: {e}")
                else:
                    kept.append(f"{sym} {otype}")

        msg = (f"🗑 Đã huỷ {len(cancelled)} lệnh chờ:\n"
               + "\n".join(f"• {c}" for c in cancelled[:10])
               + (f"\n⚠️ Còn {len(cancelled)-10} lệnh..." if len(cancelled) > 10 else "")
               + (f"\n✅ Giữ lại {len(kept)} lệnh protected/có vị thế" if kept else ""))
        logger.info(f"[CancelPending] {msg}")
        return jsonify({"ok": True, "msg": msg, "cancelled": len(cancelled)})
    except Exception as e:
        logger.error(f"cancel_all_pending error: {e}")
        return jsonify({"ok": False, "msg": str(e)})


def _get_auto_liq_zone_safe():
    try:
        with _lock:
            service = _state.get("_auto_liq_service") if _state else None
        return service.snapshot() if service else {
            "enabled": False, "source": "Binance OI estimate (12h, 5m×144)",
            "warning": "Dịch vụ chưa khởi động.", "window": "12h", "items": [], "errors": [],
        }
    except Exception as exc:
        return {"enabled": False, "items": [], "errors": [str(exc)]}


@app.route("/api/liq-analysis", methods=["GET"])
@require_auth
def api_liq_analysis():
    """Read-only 12h/24h liquidity zones for one coin (no orders)."""
    symbol = (request.args.get("symbol") or "").strip().upper()
    import re as _re
    if not _re.match(r"^[A-Z0-9]{2,20}(USDT)?$", symbol):
        return jsonify({"ok": False, "error": "Symbol không hợp lệ"}), 400
    with _lock:
        ex = _state.get("_exchange") if _state else None
    if ex is None:
        return jsonify({"ok": False, "error": "Exchange chưa sẵn sàng"}), 503
    try:
        from liq_analysis import analyze
        return jsonify(analyze(ex, symbol))
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)[:200]}), 400


def _risk_service():
    with _lock:
        return _state.get("_risk_alert_service") if _state else None


def _get_risk_alert_safe():
    try:
        service = _risk_service()
        return service.snapshot() if service else {}
    except Exception as exc:
        return {"error": str(exc)}


@app.route("/api/risk-alert/settings", methods=["POST"])
@require_auth
def api_risk_alert_settings():
    service = _risk_service()
    if service is None:
        return jsonify({"ok": False, "error": "Dịch vụ chưa khởi động"}), 503
    result = service.update_settings(request.get_json() or {})
    return jsonify(result), (200 if result.get("ok") else 400)


@app.route("/api/risk-alert/test", methods=["POST"])
@require_auth
def api_risk_alert_test():
    service = _risk_service()
    if service is None:
        return jsonify({"ok": False, "error": "Dịch vụ chưa khởi động"}), 503
    report = service.check_once()
    lines = [f"🧪 <b>Kiểm tra rủi ro</b> · {report['level_text']}",
             f"Vốn ${report['equity']:.2f} · tổng lệnh {report['total_pct_equity']:.0f}% vốn · margin dùng {report['margin_pct']:.0f}%"]
    try:
        service.notifier.telegram.send("\n".join(lines))
    except Exception:
        pass
    return jsonify({"ok": True})


def _grid_service():
    with _lock:
        return _state.get("_grid_copy_service") if _state else None


def _get_grid_copy_safe():
    try:
        service = _grid_service()
        return service.snapshot() if service else {"grids": {}, "history": [], "events": []}
    except Exception as exc:
        return {"grids": {}, "history": [], "events": [], "error": str(exc)}


@app.route("/api/grid-copy/start", methods=["POST"])
@require_auth
def api_grid_copy_start():
    service = _grid_service()
    copy_service = _copy_service()
    if service is None or copy_service is None:
        return jsonify({"ok": False, "error": "Dịch vụ chưa khởi động"}), 503
    d = request.get_json() or {}
    bot_id = str(d.get("bot_id") or "")
    source = next((b for b in (copy_service.snapshot().get("bots") or [])
                   if str(b.get("id")) == bot_id), None)
    if source is None:
        return jsonify({"ok": False, "error": "Không tìm thấy bot trong danh sách, bấm Cập nhật top"}), 404
    try:
        result = service.start_grid(
            symbol=source.get("symbol"), lower=source.get("lower"), upper=source.get("upper"),
            grids=source.get("grids"), kind=source.get("type") or "ARITHMETIC",
            margin_usdt=d.get("margin_usdt"), leverage=d.get("leverage"),
            stop_pct=d.get("stop_pct", 2), max_loss_usdt=d.get("max_loss_usdt"),
            trailing=bool(d.get("trailing")), trail_limit_pct=float(d.get("trail_limit_pct") or 30),
            source={"bot_id": bot_id, "roi": source.get("roi"), "leverage": source.get("leverage")},
        )
    except Exception as exc:
        logger.error(f"[GridCopy] start failed: {exc}", exc_info=True)
        result = {"ok": False, "error": str(exc)[:200]}
    return jsonify(result), (200 if result.get("ok") else 409)


@app.route("/api/grid-copy/settings", methods=["POST"])
@require_auth
def api_grid_copy_settings():
    service = _grid_service()
    if service is None:
        return jsonify({"ok": False, "error": "Dịch vụ chưa khởi động"}), 503
    d = request.get_json() or {}
    result = service.update_settings(d.get("margin_usdt"), d.get("leverage"), d.get("stop_pct"), d.get("max_loss_usdt"),
                                     bool(d.get("trailing")), d.get("trail_limit_pct", 30))
    return jsonify(result), (200 if result.get("ok") else 400)


@app.route("/api/grid-copy/refresh-balance", methods=["POST"])
@require_auth
def api_grid_copy_refresh_balance():
    service = _grid_service()
    if service is None:
        return jsonify({"ok": False, "error": "Dịch vụ chưa khởi động"}), 503
    try:
        return jsonify({"ok": True, "balance": service.refresh_balance()})
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)[:200]}), 500


@app.route("/api/grid-copy/stop", methods=["POST"])
@require_auth
def api_grid_copy_stop():
    service = _grid_service()
    if service is None:
        return jsonify({"ok": False, "error": "Dịch vụ chưa khởi động"}), 503
    result = service.stop_grid((request.get_json() or {}).get("symbol"), "Dừng tay trên web")
    return jsonify(result), (200 if result.get("ok") else 409)


def _copy_service():
    with _lock:
        return _state.get("_copy_trading_service") if _state else None


def _get_copy_trading_safe():
    try:
        service = _copy_service()
        if service is None:
            return {"enabled": False, "leaders": [], "bots": [], "following": {}, "copies": {}}
        snap = service.snapshot()
        snap["leaders"] = (snap.get("leaders") or [])[:40]
        snap["closed"] = (snap.get("closed") or [])[-20:]
        snap["events"] = (snap.get("events") or [])[-20:]
        for info in (snap.get("following") or {}).values():
            info.pop("tried", None)
        return snap
    except Exception as exc:
        return {"enabled": False, "error": str(exc)}


@app.route("/api/copy-trading/toggle", methods=["POST"])
@require_auth
def api_copy_trading_toggle():
    service = _copy_service()
    if service is None:
        return jsonify({"ok": False, "error": "Dịch vụ chưa khởi động"}), 503
    return jsonify(service.toggle(bool((request.get_json() or {}).get("enabled"))))


@app.route("/api/copy-trading/settings", methods=["POST"])
@require_auth
def api_copy_trading_settings():
    service = _copy_service()
    if service is None:
        return jsonify({"ok": False, "error": "Dịch vụ chưa khởi động"}), 503
    d = request.get_json() or {}
    result = service.update_settings(d.get("margin_usdt"), d.get("max_leverage"), d.get("sl_pct"), d.get("max_copies"))
    return jsonify(result), (200 if result.get("ok") else 400)


@app.route("/api/copy-trading/follow", methods=["POST"])
@require_auth
def api_copy_trading_follow():
    service = _copy_service()
    if service is None:
        return jsonify({"ok": False, "error": "Dịch vụ chưa khởi động"}), 503
    d = request.get_json() or {}
    result = service.follow(d.get("id"), bool(d.get("enabled")))
    return jsonify(result), (200 if result.get("ok") else 409)


@app.route("/api/copy-trading/close", methods=["POST"])
@require_auth
def api_copy_trading_close():
    service = _copy_service()
    if service is None:
        return jsonify({"ok": False, "error": "Dịch vụ chưa khởi động"}), 503
    result = service.manual_close((request.get_json() or {}).get("id"))
    return jsonify(result), (200 if result.get("ok") else 409)


@app.route("/api/copy-trading/scan", methods=["POST"])
@require_auth
def api_copy_trading_scan():
    service = _copy_service()
    if service is None:
        return jsonify({"ok": False, "error": "Dịch vụ chưa khởi động"}), 503
    result = service.start_scan()
    return jsonify(result), (200 if result.get("ok") else 409)


def _get_intraday_paper_safe():
    try:
        with _lock:
            service = _state.get("_intraday_paper_service") if _state else None
        return service.snapshot() if service else {
            "enabled": False, "mode": "PAPER_ONLY", "symbols": [],
            "open": {}, "closed": [], "status": {}, "errors": [],
        }
    except Exception as exc:
        return {"enabled": False, "mode": "PAPER_ONLY", "errors": [str(exc)]}


def _get_funding_fade_safe():
    try:
        with _lock:
            service = _state.get("_funding_fade_service") if _state else None
        return service.snapshot() if service else {"available": False}
    except Exception as exc:
        return {"available": False, "error": str(exc)}


def _get_cross_sectional_safe():
    try:
        service = _cross_sectional_service()
        if service is None:
            return {
                "available": False, "enabled": False, "real_enabled": False,
                "margin_usdt": 10.0, "leverage": 1,
                "protection_enabled": False, "current_trade": None,
                "history": [], "net_pnl": 0.0,
                "error": "Dịch vụ Cross-Sectional chưa khởi động",
            }
        snapshot = service.snapshot()
        snapshot["available"] = True
        return snapshot
    except Exception as exc:
        logger.exception("[CrossSectional] dashboard snapshot failed")
        return {
            "available": False, "enabled": False, "real_enabled": False,
            "current_trade": None, "history": [], "net_pnl": 0.0,
            "error": str(exc),
        }


def _get_ai_bias_safe():
    try:
        from ai_analyzer import load_bias
        return load_bias()
    except Exception:
        return {}


def _get_pending_watch_safe():
    try:
        from scanner import _pending_watch
        return {sym: {"signal": v["signal"], "win_rate": v.get("win_rate", 0),
                      "retry": v.get("retry", 0), "score": v.get("score", 0)}
                for sym, v in _pending_watch.items()}
    except Exception:
        return {}


@app.route("/api/toggle", methods=["POST"])
def api_toggle():
    """Toggle trading only; process-lifetime protection workers stay alive."""
    from contextlib import nullcontext
    submit_lock = _state.get("_entry_submit_lock")
    with (submit_lock if submit_lock is not None else nullcontext()):
        with _lock:
            paused = bool(_state.get("paused", False))
            _state["running"] = True
            _state["paused"] = not paused
            now_paused = _state["paused"]
    logger.info(f"Bot {'paused' if now_paused else 'resumed'} via web")
    return jsonify({
        "ok": True,
        "msg": "Bot paused ⏸" if now_paused else "Bot resumed ✅",
        "running": not now_paused,
        "paused": now_paused,
    })

def _save_coins_to_config(coins: list):
    """Ghi danh sách coins vào watchlist.json để persist khi restart (không bị git pull ghi đè)."""
    import os, json
    wl_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "watchlist.json")
    try:
        with open(wl_path, "w", encoding="utf-8") as f:
            json.dump(coins, f)
        logger.info(f"Watchlist saved to watchlist.json: {coins}")
    except Exception as e:
        logger.error(f"Failed to save watchlist.json: {e}")


@app.route("/api/coins/add", methods=["POST"])
def api_add_coin():
    """Add coin to watchlist + save to config.py."""
    data = request.get_json() or {}
    symbol = data.get("symbol", "").upper().strip()
    if not symbol or not symbol.endswith("USDT"):
        return jsonify({"ok": False, "msg": "Symbol must end with USDT"})

    with _lock:
        wl = _state.get("_watchlist", [])
        if symbol in wl:
            return jsonify({"ok": False, "msg": f"{symbol} already in watchlist"})
        wl.append(symbol)
        _state["_watchlist"] = wl

    # Update scanner WATCHLIST
    try:
        from scanner import WATCHLIST
        if symbol not in WATCHLIST:
            WATCHLIST.append(symbol)
        # Cập nhật config.FIXED_COINS trong memory để scan_market dùng ngay
        if hasattr(_config, "FIXED_COINS") and symbol not in _config.FIXED_COINS:
            _config.FIXED_COINS.append(symbol)
    except Exception:
        pass

    # Save to config.py
    _save_coins_to_config(wl)

    logger.info(f"Coin added: {symbol}")
    return jsonify({"ok": True, "msg": f"Added {symbol}"})


@app.route("/api/coins/remove", methods=["POST"])
def api_remove_coin():
    """Remove coin from watchlist + save to config.py."""
    data = request.get_json() or {}
    symbol = data.get("symbol", "").upper().strip()

    with _lock:
        wl = _state.get("_watchlist", [])
        if symbol not in wl:
            return jsonify({"ok": False, "msg": f"{symbol} not in watchlist"})
        wl.remove(symbol)
        _state["_watchlist"] = wl

    try:
        from scanner import WATCHLIST
        if symbol in WATCHLIST:
            WATCHLIST.remove(symbol)
        # Cập nhật config.FIXED_COINS trong memory để scan_market dùng ngay
        import config as _cfg
        if hasattr(_cfg, "FIXED_COINS") and symbol in _cfg.FIXED_COINS:
            _cfg.FIXED_COINS.remove(symbol)
    except Exception:
        pass

    logger.info(f"Coin removed: {symbol}")
    _save_coins_to_config(wl)
    return jsonify({"ok": True, "msg": f"Removed {symbol}"})


@app.route("/api/quick_trade", methods=["POST"])
def api_quick_trade():
    """Quick SHORT/LONG — market order ngay, dùng config USDT + leverage."""
    data   = request.get_json() or {}
    symbol = data.get("symbol", "").upper().strip()
    side   = data.get("side", "").upper().strip()
    if not symbol or side not in ("LONG", "SHORT"):
        return jsonify({"ok": False, "msg": "Thiếu symbol hoặc side"})
    if not symbol.endswith("USDT"):
        symbol += "USDT"
    if _exchange is None:
        return jsonify({"ok": False, "msg": "Exchange not connected"})
    try:
        usdt = float(getattr(_config, "MAX_ORDER_USDT", 15))
        leverage = int(getattr(_config, "LEVERAGE", 15))
        price = _exchange.get_ticker_price(symbol)
        if not price or float(price) <= 0:
            return jsonify({"ok": False, "msg": f"Không lấy được giá {symbol}"})

        # Set leverage (tự giảm nếu coin không hỗ trợ)
        actual_lev = _exchange.set_leverage(symbol, leverage)
        if actual_lev and actual_lev < leverage:
            leverage = actual_lev

        # Tính qty giữ position size = usdt × config.LEVERAGE gốc
        from qty_utils import calc_qty_precise
        target_lev = int(getattr(_config, "LEVERAGE", 15))
        target_usdt = usdt * target_lev / leverage  # tăng margin nếu lev giảm
        qty, _ = calc_qty_precise(_exchange, symbol, target_usdt, leverage, price)
        if qty * price < 5.0:
            return jsonify({"ok": False, "msg": f"Qty quá nhỏ"})

        order_side = "BUY" if side == "LONG" else "SELL"
        _exchange.place_market_order(symbol, order_side, qty)

        # Auto SL/TP — cùng công thức lệnh scan (bot.py BƯỚC 7):
        # SL = max(2×ATR15m, 2%) từ entry, TP = 8×ATR15m.
        import time as _t; _t.sleep(0.5)
        sl = tp = 0
        try:
            from indicators import calculate_atr
            from scanner import _klines_to_df
            df15 = _klines_to_df(_exchange.get_klines(symbol, "15m", limit=20))
            atr_15m = float(calculate_atr(df15["high"], df15["low"], df15["close"]).iloc[-1])
            p = float(price)
            dist = max(atr_15m * 2.0, p * 0.02)
            if side == "LONG":
                sl, tp = p - dist, p + atr_15m * 8
            else:
                sl, tp = p + dist, p - atr_15m * 8
            sl, tp = round(sl, 8), round(tp, 8)
            if tp <= 0:
                raise ValueError("TP <= 0")
            logger.info(f"[QuickTrade] {symbol} {side} SL/TP như scan: entry={p:.6g} "
                        f"sl={sl:.6g}({dist/p*100:.2f}%) tp={tp:.6g} RR={abs(tp-p)/dist:.2f}")
            close_side = "SELL" if side == "LONG" else "BUY"
            try: _exchange.place_stop_loss_order(symbol, close_side, qty, sl)
            except: pass
            try: _exchange.place_take_profit_order(symbol, close_side, qty, tp)
            except: pass
        except: pass

        with _lock:
            _state["trade_log"].append({
                "time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "symbol": symbol, "side": side,
                "entry": price, "sl": sl, "tp": tp,
                "qty": qty, "status": "OPEN", "note": "quick_trade",
            })
        from trade_history import save_history
        save_history(list(_state.get("trade_log", [])))

        msg = f"{'🔴' if side=='SHORT' else '🟢'} {side} {symbol} @ ${price:.6g} qty={qty} lev={leverage}x"
        logger.info(f"[QuickTrade] {msg}")
        try:
            _noti = _state.get("_notifier") if _state else None
            if _noti:
                _noti.telegram.send(f"⚡ <b>QUICK {side}</b>\n🪙 {symbol} @ ${price:,.6g}\n📦 qty={qty} {leverage}x")
        except: pass
        return jsonify({"ok": True, "msg": msg})
    except Exception as e:
        logger.error(f"[QuickTrade] {symbol} {side}: {e}")
        return jsonify({"ok": False, "msg": str(e)[:200]})


@app.route("/api/order", methods=["POST"])
def api_place_order():
    """Manual order: LONG/SHORT a coin with X USDT margin, optional SL/TP/Leverage."""
    data = request.get_json() or {}
    symbol = data.get("symbol", "").upper()
    side = data.get("side", "").upper()  # LONG or SHORT
    usdt = float(data.get("usdt", 0))
    sl = float(data.get("sl", 0))
    tp = float(data.get("tp", 0))
    leverage = int(data.get("leverage", getattr(_config, "LEVERAGE", 10)))
    # 0 = dùng config mặc định
    if usdt <= 0:
        usdt = float(getattr(_config, "MAX_ORDER_USDT", 15))
    if leverage <= 0:
        leverage = int(getattr(_config, "LEVERAGE", 10))

    if not symbol or side not in ("LONG", "SHORT") or usdt <= 0:
        return jsonify({"ok": False, "msg": "Invalid params"})

    if _exchange is None:
        return jsonify({"ok": False, "msg": "Exchange not initialized"})

    try:
        price = _exchange.get_ticker_price(symbol)

        # Tính qty dùng stepSize thật từ Binance
        from qty_utils import calc_qty_precise
        qty, _qty_info = calc_qty_precise(_exchange, symbol, usdt, leverage, price)

        # Smart entry: tìm giá tốt hơn từ chart 1m
        from smart_entry import find_optimal_entry, place_smart_order
        entry_info = find_optimal_entry(_exchange, symbol, side, _config)

        # Override SL/TP nếu user nhập
        if sl > 0:
            entry_info["sl"] = sl
        if tp > 0:
            entry_info["tp"] = tp

        result = place_smart_order(_exchange, symbol, side, qty, entry_info, _config,
                                    bot_state=_state, bot_lock=_lock)

        with _lock:
            _state["trade_log"].append({
                "time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "symbol": symbol, "side": side,
                "entry": result["price"], "sl": entry_info["sl"], "tp": entry_info["tp"],
                "qty": qty, "status": "OPEN",
                "note": f"web_{result['type'].lower()}"
            })
        from trade_history import save_history
        save_history(list(_state.get("trade_log", [])))

        sl_tp_msg = ""
        if entry_info["sl"]: sl_tp_msg += f" SL=${entry_info['sl']:.4f}"
        if entry_info["tp"]: sl_tp_msg += f" TP=${entry_info['tp']:.4f}"
        order_type = "LIMIT (chờ khớp)" if result["type"] == "LIMIT" else "MARKET"

        logger.info(f"Smart order: {side} {symbol} qty={qty} {order_type}{sl_tp_msg}")
        return jsonify({"ok": True, "msg": f"{side} {symbol} @ ${result['price']:.4f} [{order_type}] qty={qty}{sl_tp_msg}"})

    except Exception as e:
        logger.error(f"Manual order failed: {e}")
        return jsonify({"ok": False, "msg": str(e)[:200]})


def _round_qty(symbol: str, qty: float, price: float) -> float:
    """Round qty theo stepSize — fallback khi không có exchange instance."""
    # Dùng price-based estimate nếu không có exchange
    if price >= 10000: return round(int(qty / 0.001) * 0.001, 3)
    if price >= 1000:  return round(int(qty / 0.001) * 0.001, 3)
    if price >= 100:   return round(int(qty / 0.01) * 0.01, 2)
    if price >= 10:    return round(int(qty / 0.1) * 0.1, 1)
    if price >= 1:     return float(int(qty))
    if price >= 0.01:  return float(int(qty))
    return float(int(qty))


@app.route("/api/ai/run", methods=["POST"])
def api_ai_run():
    """Manually trigger AI analysis."""
    import threading as _t

    def _run():
        try:
            from ai_analyzer import analyze_all
            with _lock:
                wl = list(_state.get("_watchlist", []))
                _state["ai_analyzing"] = True
            analyze_all(wl)
            with _lock:
                _state["ai_analyzing"] = False
                _state["ai_last_run"] = datetime.now().strftime("%H:%M")
        except Exception as e:
            logger.error(f"Manual AI analysis error: {e}")
            with _lock:
                _state["ai_analyzing"] = False

    _t.Thread(target=_run, daemon=True).start()
    return jsonify({"ok": True, "msg": "AI Analysis started (2-5 min/coin)..."})


@app.route("/api/cancel_order", methods=["POST"])
def api_cancel_order():
    """Cancel a specific pending order."""
    data = request.get_json() or {}
    symbol = data.get("symbol", "").upper()
    order_id = data.get("order_id", "")
    if not symbol or not order_id:
        return jsonify({"ok": False, "msg": "Missing symbol or order_id"})
    if _exchange is None:
        return jsonify({"ok": False, "msg": "Exchange not initialized"})
    try:
        current = _exchange._get(
            "/fapi/v1/order",
            {"symbol": symbol, "orderId": int(order_id)},
            signed=True,
        )
        client_id = str(current.get("clientOrderId") or current.get("origClientOrderId") or "")
        if client_id.startswith("alqz_"):
            return jsonify({
                "ok": False,
                "msg": "Order Auto Liq: hãy dùng nút Tắt hoặc Xóa trong mục Auto Liquidity Zone",
            }), 409
        _exchange._delete("/fapi/v1/order", {"symbol": symbol, "orderId": int(order_id)})
        return jsonify({"ok": True, "msg": f"Cancelled order {symbol}"})
    except Exception as e:
        return jsonify({"ok": False, "msg": str(e)[:200]})


@app.route("/api/close", methods=["POST"])
def api_close_position():
    """Close a specific position by symbol."""
    data = request.get_json() or {}
    symbol = data.get("symbol", "").upper()
    if not symbol:
        return jsonify({"ok": False, "msg": "No symbol"})
    if _exchange is None:
        return jsonify({"ok": False, "msg": "Exchange not initialized"})

    try:
        all_pos = _exchange._get("/fapi/v2/positionRisk", signed=True)
        pos = [p for p in all_pos if p["symbol"] == symbol and abs(float(p.get("positionAmt", 0))) > 0]
        if not pos:
            return jsonify({"ok": False, "msg": f"No open position for {symbol}"})

        p = pos[0]
        amt = float(p["positionAmt"])
        entry = float(p.get("entryPrice", 0))
        side_pos = "LONG" if amt > 0 else "SHORT"
        close_side = "SELL" if amt > 0 else "BUY"
        qty = abs(amt)
        if qty == int(qty):
            qty = int(qty)
        close_price = _exchange.get_ticker_price(symbol)

        # Binance MARKET_LOT_SIZE maxQty = 100000 cho một số coin
        # Chia nhỏ nếu qty > 100000
        max_market_qty = 100000
        remaining = qty
        while remaining > 0:
            batch = min(remaining, max_market_qty)
            if batch == int(batch):
                batch = int(batch)
            _exchange.place_market_order(
                symbol, close_side, batch, reduce_only=True
            )
            remaining -= batch

        broadly_cancelled = _web_guarded_symbol_cancel(
            symbol, close_cleanup=True
        )
        if not broadly_cancelled:
            logger.info(
                f"[WebClose] Preserved protected entries and cleaned stale exits for {symbol}"
            )

        # Tính PnL
        if side_pos == "LONG":
            pnl_usd = qty * (close_price - entry)
            pnl_pct = (close_price - entry) / entry * 100
        else:
            pnl_usd = qty * (entry - close_price)
            pnl_pct = (entry - close_price) / entry * 100

        # Ghi vào trade_log
        with _lock:
            # Tìm lệnh OPEN tương ứng và update
            found = False
            for t in reversed(_state.get("trade_log", [])):
                if t.get("symbol") == symbol and t.get("status") == "OPEN":
                    t.update({
                        "status": "CLOSED",
                        "close": close_price,
                        "pnl_usdt": round(pnl_usd, 2),
                        "pnl_pct": round(pnl_pct, 2),
                    })
                    found = True
                    break
            if not found:
                _state.setdefault("trade_log", []).append({
                    "time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                    "symbol": symbol, "side": side_pos,
                    "entry": entry, "close": close_price,
                    "qty": qty, "status": "CLOSED",
                    "pnl_usdt": round(pnl_usd, 2),
                    "pnl_pct": round(pnl_pct, 2),
                    "note": "closed_web"
                })
                from trade_history import save_history
                save_history(list(_state.get("trade_log", [])))

        # Save to file
        try:
            from trade_history import save_history
            save_history(_state["trade_log"])
        except Exception:
            pass

        icon = "✅" if pnl_usd >= 0 else "❌"
        logger.info(f"Closed position: {symbol} qty={qty} pnl=${pnl_usd:+.2f}")
        return jsonify({"ok": True, "msg": f"{icon} Closed {symbol} PnL: ${pnl_usd:+.2f} ({pnl_pct:+.1f}%)"})
    except Exception as e:
        logger.error(f"Close position failed: {e}")
        return jsonify({"ok": False, "msg": str(e)[:200]})


@app.route("/api/auto_sltp", methods=["POST"])
def api_auto_sltp():
    """Auto set SL/TP for a position (or ALL) using chart analysis."""
    data = request.get_json() or {}
    symbol = data.get("symbol", "").upper()
    if not symbol:
        return jsonify({"ok": False, "msg": "No symbol"})
    if _exchange is None:
        return jsonify({"ok": False, "msg": "Exchange not initialized"})

    try:
        from auto_sltp import get_positions_without_sltp, auto_set_sltp
        liq_tracker = _state.get("liq_tracker") if _state else None
        unprotected = get_positions_without_sltp(_exchange)
        # Grid coins manage their own exits (range stop / max loss); a per-order
        # SL/TP there would break the grid.
        grid_syms = set(_state.get("grid_copy_symbols", set())) if _state else set()
        unprotected = [p for p in unprotected if p.get("symbol") not in grid_syms]

        if symbol == "ALL":
            if not unprotected:
                return jsonify({"ok": True, "msg": "All positions already have SL/TP"})
            results = []
            for pos in unprotected:
                r = auto_set_sltp(_exchange, pos["symbol"], pos["side"],
                                  pos["entry"], pos["qty"], liq_tracker)
                results.append(f"{pos['symbol']}: {'OK' if r['ok'] else 'FAILED'}")
            msg = "Set SL/TP:\n" + "\n".join(results)
            return jsonify({"ok": True, "msg": msg})
        else:
            pos = next((p for p in unprotected if p["symbol"] == symbol), None)
            if not pos:
                return jsonify({"ok": True, "msg": f"{symbol} already has SL/TP or no position"})
            r = auto_set_sltp(_exchange, pos["symbol"], pos["side"],
                              pos["entry"], pos["qty"], liq_tracker)
            return jsonify({"ok": r["ok"], "msg": r["msg"]})

    except Exception as e:
        logger.error(f"Auto SL/TP failed: {e}")
        return jsonify({"ok": False, "msg": str(e)[:200]})


@app.route("/api/settings", methods=["POST"])
def api_settings():
    """Update bot settings: MAX_ORDER_USDT, LEVERAGE, MAX_OPEN_POSITIONS."""
    data = request.get_json() or {}
    max_usdt = data.get("max_order_usdt")
    leverage = data.get("leverage")
    max_positions = data.get("max_open_positions")

    msgs = []
    if max_usdt is not None and float(max_usdt) > 0:
        _config.MAX_ORDER_USDT = float(max_usdt)
        msgs.append(f"USD/order=${max_usdt}")
    if leverage is not None and 1 <= int(leverage) <= 125:
        _config.LEVERAGE = int(leverage)
        msgs.append(f"Leverage={leverage}x")
    if max_positions is not None and 1 <= int(max_positions) <= 20:
        _config.MAX_OPEN_POSITIONS = int(max_positions)
        msgs.append(f"Max Positions={max_positions}")

    if not msgs:
        return jsonify({"ok": False, "msg": "No valid settings"})

    # Persist so a restart/deploy keeps the user's sizing.
    try:
        import os as _os, re as _re
        config_path = _os.path.join(_os.path.dirname(_os.path.abspath(__file__)), "config.py")
        with open(config_path, "r", encoding="utf-8") as f:
            content = f.read()
        for key, val_str in (
            ("MAX_ORDER_USDT", repr(float(_config.MAX_ORDER_USDT))),
            ("LEVERAGE", str(int(_config.LEVERAGE))),
            ("MAX_OPEN_POSITIONS", str(int(_config.MAX_OPEN_POSITIONS))),
        ):
            content = _re.sub(rf"^({key}\s*=\s*)[^#\n]*", lambda m: m.group(1) + val_str + " ", content, count=1, flags=_re.MULTILINE)
        with open(config_path, "w", encoding="utf-8") as f:
            f.write(content)
    except Exception as _e:
        logger.warning(f"[Settings] Config write failed: {_e}")
    logger.info(f"Settings updated: {', '.join(msgs)}")
    return jsonify({"ok": True, "msg": f"Updated: {', '.join(msgs)}"})


@app.route("/api/pump", methods=["GET"])
def api_pump_state():
    """Trả về trạng thái pump radar: danh sách coin đang theo dõi + signals gần nhất."""
    if _state is None:
        return jsonify({"ok": False})
    try:
        return _api_pump_state_inner()
    except Exception as e:
        logger.error(f"[api/pump] Error: {e}", exc_info=True)
        return jsonify({"ok": True, "status": {}, "coins": [], "history": [],
                        "auto_short": False, "soft_short": False, "min_score": 60,
                        "pump_alerts": {}, "error": str(e)})

def _api_pump_state_inner():
    with _lock:
        watch   = list(_state.get("pump_watch_coins", []))
        signals = list(_state.get("pump_signals", []))
        status  = dict(_state.get("pump_scan_status", {}))
        prices  = dict(_state.get("prices", {}))
        pump_alerts = dict(_state.get("pump_alerts", {}))  # {symbol: {...}}

    # Lấy % thay đổi 24h cho tất cả pump coins (1 API call, cache 120s)
    # Chạy trong background thread — không block request handler
    _now = time.time()
    cache = getattr(_api_pump_state_inner, "_ticker_cache", {})
    cache_ts = getattr(_api_pump_state_inner, "_ticker_ts", 0)
    try_ts = getattr(_api_pump_state_inner, "_ticker_try_ts", 0)
    if (_now - cache_ts > 120 and _now - try_ts > 30
            and not getattr(_api_pump_state_inner, "_ticker_fetching", False)):
        _api_pump_state_inner._ticker_fetching = True
        _api_pump_state_inner._ticker_try_ts = _now
        def _fetch_ticker():
            try:
                import requests as _req
                base = getattr(_config, "LIVE_BASE_URL", "https://fapi.binance.com")
                resp = _req.get(f"{base}/fapi/v1/ticker/24hr", timeout=5)
                if resp.ok:
                    new_cache = dict(getattr(_api_pump_state_inner, "_ticker_cache", {}))
                    _w = set(getattr(_api_pump_state_inner, "_last_watch", []))
                    for t in resp.json():
                        s = t.get("symbol", "")
                        if not _w or s in _w:
                            new_cache[s] = {
                                "change_pct": float(t.get("priceChangePercent", 0)),
                                "low":        float(t.get("lowPrice", 0)),
                                "high":       float(t.get("highPrice", 0)),
                            }
                    _api_pump_state_inner._ticker_cache = new_cache
                    _api_pump_state_inner._ticker_ts    = time.time()
            except Exception:
                pass
            finally:
                _api_pump_state_inner._ticker_fetching = False
        import threading as _th
        _th.Thread(target=_fetch_ticker, daemon=True).start()
    _api_pump_state_inner._last_watch = watch

    # Build coin rows với pump score nếu có
    rows = []
    for sym in watch:
        price = prices.get(sym, 0)
        sig = next((item for item in reversed(signals) if item.get("symbol") == sym), None)
        alert = pump_alerts.get(sym)
        now = time.time()

        sig_stale = False
        if sig:
            sig_entry = float(sig.get("entry_price", 0) or 0)
            sig_age = (now - float(sig.get("timestamp", 0) or 0)) / 60
            sig_stale = (
                (sig_entry > 0 and price > 0 and price < sig_entry * 0.95)
                or (sig_age > 30 and not sig.get("is_pump_top", False))
            )
        alert_stale = False
        if alert:
            alert_price = float(alert.get("price", 0) or 0)
            alert_age = (now - float(alert.get("ts", 0) or 0)) / 60
            alert_stale = (
                (alert_price > 0 and price > 0 and price < alert_price * 0.95)
                or alert_age > 15
            )

        if sig_stale or alert_stale:
            with _lock:
                if sig_stale:
                    _state["pump_signals"] = [
                        item for item in _state.get("pump_signals", [])
                        if item.get("symbol") != sym
                    ]
                if alert_stale:
                    _state.get("pump_alerts", {}).pop(sym, None)
            if sig_stale:
                sig = None
            if alert_stale:
                alert = None

        candidates = []
        if sig:
            candidates.append((float(sig.get("timestamp", 0) or 0), "signal", sig))
        if alert:
            candidates.append((float(alert.get("ts", 0) or 0), "alert", alert))
        _event_ts, source, event = max(candidates, default=(0.0, "none", {}), key=lambda item: item[0])
        is_signal = source == "signal"
        rows.append({
            "symbol": sym,
            "price": price,
            "pump_pct": float(event.get("pump_pct", 0) or 0),
            "score": float(event.get("score", 0) or 0),
            "change_24h": cache.get(sym, {}).get("change_pct", 0),
            "change_raw": cache.get(sym, {}).get("change_pct", 0),
            "is_top": bool(event.get("is_pump_top", False)) if is_signal else False,
            "is_alert": bool(event) and not (is_signal and event.get("is_pump_top", False)),
            "is_stale": False,
            "rsi": float(event.get("rsi", 0) or 0),
            "vol_ratio": float(event.get("volume_ratio", event.get("vol_ratio", 0)) or 0),
            "entry": float(event.get("entry_price", event.get("price", 0)) or 0),
            "sl": float(event.get("sl_price", 0) or 0) if is_signal else 0,
            "tp1": float(event.get("tp1_price", 0) or 0) if is_signal else 0,
            "signals": list(event.get("signals", [])) if is_signal else ([event.get("reason", "")] if event else []),
            "ts": _event_ts,
            "alert_reason": event.get("reason", "") if source == "alert" else "",
            "event_source": source,
        })
    return jsonify({
        "ok":         True,
        "status":     status,
        "coins":      rows,
        "history":    signals[-20:],
        "auto_short": getattr(_config, "PUMP_AUTO_SHORT", False),
        "soft_short": getattr(_config, "PUMP_AUTO_SHORT_SOFT", False),
        "min_score":  getattr(_config, "PUMP_TOP_MIN_SCORE", 60),
        "pump_signal_cooldown": getattr(_config, "PUMP_SIGNAL_COOLDOWN_S", 5),
        "pump_alerts": pump_alerts,
    })


@app.route("/api/pump/coins/add", methods=["POST"])
def api_pump_add_coin():
    """Thêm coin vào danh sách pump watch (quét riêng, nhanh hơn)."""
    try:
        data   = request.get_json() or {}
        symbol = data.get("symbol", "").upper().strip()
        if not symbol:
            return jsonify({"ok": False, "msg": "Thiếu symbol"})
        if not symbol.endswith("USDT"):
            symbol += "USDT"

        # Validate coin tồn tại trên Binance Futures
        if _exchange:
            try:
                test_price = _exchange.get_ticker_price(symbol)
                if not test_price or float(test_price) <= 0:
                    return jsonify({"ok": False, "msg": f"❌ {symbol} không tồn tại trên Binance Futures"})
            except Exception:
                return jsonify({"ok": False, "msg": f"❌ {symbol} không có trên Futures — chỉ có Spot"})

        if _state is None or _lock is None:
            return jsonify({"ok": False, "msg": "Bot chưa khởi động"})

        with _lock:
            watch = _state.get("pump_watch_coins", [])
            if symbol in watch:
                return jsonify({"ok": False, "msg": f"⚠️ {symbol} đã có trong Pump Radar rồi"})
            watch.append(symbol)
            _state["pump_watch_coins"] = watch

        try:
            import config as _cfg
            if not hasattr(_cfg, "PUMP_WATCH_COINS"):
                _cfg.PUMP_WATCH_COINS = []
            if symbol not in _cfg.PUMP_WATCH_COINS:
                _cfg.PUMP_WATCH_COINS.append(symbol)
        except Exception:
            pass

        _save_pump_coins_to_config(watch)
        logger.info(f"[PumpRadar] Added pump coin: {symbol}")
        return jsonify({"ok": True, "msg": f"Đã thêm {symbol} vào Pump Radar ✅"})

    except Exception as e:
        logger.error(f"[PumpRadar] add_coin error: {e}")
        return jsonify({"ok": False, "msg": f"Lỗi: {str(e)[:100]}"})


@app.route("/api/pump/coins/remove", methods=["POST"])
def api_pump_remove_coin():
    """Xóa coin khỏi danh sách pump watch."""
    data   = request.get_json() or {}
    symbol = data.get("symbol", "").upper().strip()

    with _lock:
        watch = _state.get("pump_watch_coins", [])
        if symbol not in watch:
            return jsonify({"ok": False, "msg": f"{symbol} không có trong danh sách"})
        watch.remove(symbol)
        _state["pump_watch_coins"] = watch
        # Xóa signals cũ của coin này
        _state["pump_signals"] = [s for s in _state.get("pump_signals", [])
                                   if s.get("symbol") != symbol]

    try:
        import config as _cfg
        if hasattr(_cfg, "PUMP_WATCH_COINS") and symbol in _cfg.PUMP_WATCH_COINS:
            _cfg.PUMP_WATCH_COINS.remove(symbol)
    except Exception:
        pass

    _save_pump_coins_to_config(watch)
    logger.info(f"[PumpRadar] Removed pump coin: {symbol}")
    return jsonify({"ok": True, "msg": f"Đã xóa {symbol} khỏi Pump Radar"})


def _save_pump_coins_to_config(coins: list):
    """Ghi PUMP_WATCH_COINS vào config.py."""
    import os, re
    config_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.py")
    try:
        with open(config_path, "r", encoding="utf-8") as f:
            content = f.read()
        new_block = "PUMP_WATCH_COINS = [\n"
        for c in coins:
            new_block += f'    "{c}",\n'
        new_block += "]"
        content = re.sub(
            r'PUMP_WATCH_COINS\s*=\s*\[.*?\]',
            new_block,
            content,
            flags=re.DOTALL
        )
        with open(config_path, "w", encoding="utf-8") as f:
            f.write(content)
        logger.info(f"[PumpRadar] Config saved: PUMP_WATCH_COINS = {coins}")
    except Exception as e:
        logger.error(f"[PumpRadar] Save config failed: {e}")


@app.route("/api/pump/toggle_auto", methods=["POST"])
def api_pump_toggle_auto():
    """Bật/tắt PUMP_AUTO_SHORT."""
    data    = request.get_json() or {}
    enabled = bool(data.get("enabled", False))
    try:
        updates = {"PUMP_AUTO_SHORT": enabled}
        if enabled:
            updates["PUMP_AUTO_SHORT_SOFT"] = False
        _persist_runtime_settings(updates)
    except Exception as exc:
        return jsonify({"ok": False, "msg": f"Không thể lưu: {exc}"}), 500
    msg = "🔴 AUTO SHORT (Mạnh) bật — score≥75, pump≥20%, RSI≥72" if enabled \
          else "⏸ AUTO SHORT tắt — chỉ gửi Telegram alert"
    logger.info(f"[PumpRadar] PUMP_AUTO_SHORT = {enabled}")
    return jsonify({"ok": True, "msg": msg, "enabled": enabled})


@app.route("/api/pump/set_min_score", methods=["POST"])
@require_auth
def api_pump_set_min_score():
    """Set min score cho pump mạnh radar từ web UI."""
    data  = request.get_json() or {}
    score = int(data.get("score", 50))
    score = max(30, min(90, score))
    try:
        _persist_runtime_settings({"PUMP_TOP_MIN_SCORE": score})
    except Exception as exc:
        return jsonify({"ok": False, "msg": f"Không thể lưu: {exc}"}), 500
    return jsonify({"ok": True, "msg": f"Pump min score = {score}", "score": score})


@app.route("/api/pump/set_cooldown", methods=["POST"])
@require_auth
def api_pump_set_cooldown():
    """Set PUMP_SIGNAL_COOLDOWN_S — thời gian chờ trước khi auto-short lại cùng coin."""
    data     = request.get_json() or {}
    cooldown = int(data.get("cooldown", 5))
    cooldown = max(1, min(300, cooldown))
    try:
        import config as _cfg, os as _os, re as _re
        _cfg.PUMP_SIGNAL_COOLDOWN_S = cooldown
        # Ghi vào file để persist
        config_path = _os.path.join(_os.path.dirname(__file__), "config.py")
        with open(config_path, "r", encoding="utf-8") as f:
            content = f.read()
        content = _re.sub(r'PUMP_SIGNAL_COOLDOWN_S\s*=\s*\d+',
                         f'PUMP_SIGNAL_COOLDOWN_S = {cooldown}', content)
        with open(config_path, "w", encoding="utf-8") as f:
            f.write(content)
        logger.info(f"[PumpRadar] PUMP_SIGNAL_COOLDOWN_S = {cooldown}s")
    except Exception as e:
        return jsonify({"ok": False, "msg": f"❌ Lỗi: {e}"})
    return jsonify({"ok": True, "msg": f"⏱ Cooldown auto-short = {cooldown}s", "cooldown": cooldown})


@app.route("/api/pump/coins/manual_long", methods=["POST"])
def api_pump_manual_long():
    """Vào lệnh LONG tay từ Pump Radar — dùng MAX_ORDER_USDT + LEVERAGE từ config."""
    data   = request.get_json() or {}
    symbol = data.get("symbol", "").upper().strip()
    if not symbol:
        return jsonify({"ok": False, "msg": "Thiếu symbol"})
    if _exchange is None:
        return jsonify({"ok": False, "msg": "Exchange not connected"})

    try:
        usdt     = float(data.get("usdt", 0)) or float(getattr(_config, "MAX_ORDER_USDT", 15))
        leverage = int(data.get("leverage", 0)) or int(getattr(_config, "LEVERAGE", 10))

        price = _exchange.get_ticker_price(symbol)
        if not price or float(price) <= 0:
            return jsonify({"ok": False, "msg": f"Không lấy được giá {symbol}"})

        # Tính qty
        from qty_utils import calc_qty_precise
        qty, _info = calc_qty_precise(_exchange, symbol, usdt, leverage, price)

        # Smart entry (SL/TP tự động từ chart)
        from smart_entry import find_optimal_entry, place_smart_order
        entry_info = find_optimal_entry(_exchange, symbol, "LONG", _config)

        result = place_smart_order(
            _exchange, symbol, "LONG", qty, entry_info, _config,
            bot_state=_state, bot_lock=_lock
        )

        with _lock:
            from datetime import datetime as _dt
            _state["trade_log"].append({
                "time":   _dt.now().strftime("%Y-%m-%d %H:%M:%S"),
                "symbol": symbol, "side": "LONG",
                "entry":  result["price"],
                "sl":     entry_info.get("sl", 0),
                "tp":     entry_info.get("tp", 0),
                "qty":    qty, "status": "OPEN",
                "note":   f"pump_manual_long_{result['type'].lower()}",
            })
        from trade_history import save_history
        save_history(list(_state.get("trade_log", [])))

        order_type = "LIMIT (chờ khớp)" if result["type"] == "LIMIT" else "MARKET"
        sl_str = f" SL=${entry_info['sl']:.4f}" if entry_info.get("sl") else ""
        tp_str = f" TP=${entry_info['tp']:.4f}" if entry_info.get("tp") else ""
        logger.info(f"[PumpLONG] {symbol} @ ${result['price']:.4f} [{order_type}] qty={qty}{sl_str}{tp_str}")
        return jsonify({
            "ok":  True,
            "msg": f"▲ LONG {symbol} @ ${result['price']:.4f} [{order_type}] qty={qty}{sl_str}{tp_str}"
        })

    except Exception as e:
        logger.error(f"[PumpLONG] {symbol} failed: {e}")
        return jsonify({"ok": False, "msg": str(e)[:200]})


@app.route("/api/pump/toggle_soft", methods=["POST"])
def api_pump_toggle_soft():
    """Bật/tắt PUMP_AUTO_SHORT_SOFT — ngưỡng nhẹ hơn cho coin thường."""
    data    = request.get_json() or {}
    enabled = bool(data.get("enabled", False))
    try:
        updates = {"PUMP_AUTO_SHORT_SOFT": enabled}
        if enabled:
            updates["PUMP_AUTO_SHORT"] = False
        _persist_runtime_settings(updates)
    except Exception as exc:
        return jsonify({"ok": False, "msg": f"Không thể lưu: {exc}"}), 500
    msg = "🟡 AUTO SHORT (Nhẹ) bật — score≥60, pump≥15%, RSI≥65 — coin thường" if enabled \
          else "⏸ AUTO SHORT (Nhẹ) tắt"
    logger.info(f"[PumpRadar] PUMP_AUTO_SHORT_SOFT = {enabled}")
    return jsonify({"ok": True, "msg": msg, "enabled": enabled})


@app.route("/api/scan_protector", methods=["POST"])
def api_scan_protector():
    """Bật/tắt Scan Position Protector."""
    data    = request.get_json() or {}
    enabled = data.get("enabled", True)
    try:
        import config as _cfg
        _cfg.SCAN_PROTECT_ENABLED = bool(enabled)
    except Exception:
        pass
    status = "bật" if enabled else "tắt"
    return jsonify({
        "ok":  True,
        "msg": f"Scan Protector: {status}",
        "enabled": bool(enabled),
    })


@app.route("/api/breakeven_exit", methods=["POST"])
@require_auth
def api_breakeven_exit():
    """Bật/tắt Breakeven Exit — đóng sớm khi sắp về entry."""
    data    = request.get_json() or {}
    enabled = data.get("enabled", True)
    try:
        import config as _cfg
        _cfg.BREAKEVEN_EXIT_ENABLED = bool(enabled)
    except Exception:
        pass
    return jsonify({"ok": True, "msg": f"Breakeven Exit: {'bật' if enabled else 'tắt'}", "enabled": bool(enabled)})

@app.route("/api/breakeven_exit/hold", methods=["POST"])
@require_auth
def api_breakeven_exit_hold():
    """Set thời gian delay riêng cho pump và scan."""
    data = request.get_json() or {}
    pump_s = max(0, min(3600, int(data.get("pump_seconds", 180))))
    scan_s = max(0, min(3600, int(data.get("scan_seconds", 300))))
    try:
        import config as _cfg
        _cfg.BREAKEVEN_PUMP_HOLD_SECONDS = pump_s
        _cfg.BREAKEVEN_SCAN_HOLD_SECONDS = scan_s
    except Exception:
        pass
    return jsonify({"ok": True, "msg": f"Breakeven delay: Pump={pump_s}s Scan={scan_s}s"})

@app.route("/api/breakeven_exit/advanced", methods=["POST"])
@require_auth
def api_breakeven_exit_advanced():
    """Set Peak Profit Trailing params."""
    data = request.get_json() or {}
    try:
        import config as _cfg
        _cfg.BREAKEVEN_PUMP_PEAK_PCT    = float(data.get("pump_peak", 3.0))
        _cfg.BREAKEVEN_PUMP_PNL_FLOOR   = float(data.get("pump_floor", 1.0))
        _cfg.BREAKEVEN_SCAN_PEAK_PCT    = float(data.get("scan_peak", 2.0))
        _cfg.BREAKEVEN_SCAN_PNL_FLOOR   = float(data.get("scan_floor", 0.7))
        _cfg.BREAKEVEN_REVERSAL_CONFIRM = int(data.get("reversal_confirm", 2))
    except Exception:
        pass
    return jsonify({"ok": True, "msg": f"Breakeven advanced: Pump peak={data.get('pump_peak')}% floor={data.get('pump_floor')}% | Scan peak={data.get('scan_peak')}% floor={data.get('scan_floor')}% | Rev×{data.get('reversal_confirm')}"})

@app.route("/api/mfe_scan", methods=["POST"])
@require_auth
def api_mfe_scan():
    """Bật/tắt MFE Scan Exit cho lệnh scan/quick/app."""
    data    = request.get_json() or {}
    enabled = data.get("enabled", True)
    try:
        import config as _cfg
        _cfg.MFE_SCAN_ENABLED = bool(enabled)
    except Exception:
        pass
    status = "bật" if enabled else "tắt"
    return jsonify({"ok": True, "msg": f"MFE Scan: {status}", "enabled": bool(enabled)})

@app.route("/api/entry_offset", methods=["POST"])
@require_auth
def api_entry_offset():
    """Bật/tắt và set Entry Offset % cho scan engine."""
    data = request.get_json() or {}
    try:
        updates = {}
        if "enabled" in data:
            updates["ENTRY_OFFSET_ENABLED"] = bool(data["enabled"])
        if "pct" in data:
            updates["ENTRY_OFFSET_PCT"] = max(0.001, min(0.05, float(data["pct"])))
        if updates:
            _persist_runtime_settings(updates)
        enabled = getattr(_config, "ENTRY_OFFSET_ENABLED", False)
        pct     = getattr(_config, "ENTRY_OFFSET_PCT", 0.003)
        status  = f"bật {pct*100:.1f}%" if enabled else "tắt"
        return jsonify({"ok": True, "msg": f"Entry Offset: {status}", "enabled": enabled, "pct": pct})
    except Exception as e:
        return jsonify({"ok": False, "msg": str(e)})

@app.route("/api/armed_ttl", methods=["POST"])
@require_auth
def api_armed_ttl():
    """Config thời gian hết hạn Armed Entry (giây)."""
    data = request.get_json() or {}
    try:
        ttl = int(data.get("ttl_secs", 3600))
        ttl = max(600, min(28800, ttl))  # 10 phút → 8 giờ
        _config.ARMED_ENTRY_TTL_SECS = ttl
        # Persist vào config.py
        import os, re as _re
        config_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.py")
        try:
            with open(config_path, "r", encoding="utf-8") as f:
                content = f.read()
            content = _re.sub(r"(?m)^ARMED_ENTRY_TTL_SECS\s*=\s*.+$",
                               f"ARMED_ENTRY_TTL_SECS = {ttl}", content)
            with open(config_path, "w", encoding="utf-8") as f:
                f.write(content)
        except Exception as ex:
            logger.warning(f"[ArmedTTL] Cannot persist: {ex}")
        mins = ttl // 60
        return jsonify({"ok": True, "msg": f"⏰ Armed TTL: {mins} phút", "ttl_secs": ttl})
    except Exception as e:
        return jsonify({"ok": False, "msg": str(e)})

@app.route("/api/profit_lock", methods=["POST"])
@require_auth
def api_profit_lock():
    """Bật/tắt và config Profit Lock (min%, high%, speed%)."""
    data = request.get_json() or {}
    try:
        if "enabled" in data:
            _config.PROFIT_LOCK_ENABLED = bool(data["enabled"])
        if "apply_pump" in data:
            _config.PROFIT_LOCK_APPLY_PUMP = bool(data["apply_pump"])
        if "min_pct" in data:
            _config.PROFIT_LOCK_MIN_PCT = max(0.5, min(50.0, float(data["min_pct"])))
        if "high_pct" in data:
            _config.PROFIT_LOCK_HIGH_PCT = max(5.0, min(100.0, float(data["high_pct"])))
        if "speed_pct" in data:
            _config.PROFIT_LOCK_SPEED_PCT = max(0.1, min(10.0, float(data["speed_pct"])))
        
        # Ghi persistent vào config.py
        import os, re as _re
        config_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.py")
        try:
            with open(config_path, "r", encoding="utf-8") as f:
                content = f.read()
            for key, val_str in [
                ("PROFIT_LOCK_ENABLED",    str(_config.PROFIT_LOCK_ENABLED)),
                ("PROFIT_LOCK_APPLY_PUMP", str(_config.PROFIT_LOCK_APPLY_PUMP)),
                ("PROFIT_LOCK_MIN_PCT",    str(round(_config.PROFIT_LOCK_MIN_PCT, 1))),
                ("PROFIT_LOCK_HIGH_PCT",  str(round(_config.PROFIT_LOCK_HIGH_PCT, 1))),
                ("PROFIT_LOCK_SPEED_PCT", str(round(_config.PROFIT_LOCK_SPEED_PCT, 1))),
            ]:
                content = _re.sub(rf"(?m)^{key}\s*=\s*.+$", f"{key} = {val_str}", content)
            with open(config_path, "w", encoding="utf-8") as f:
                f.write(content)
            logger.info(f"[ProfitLock] Config saved to {config_path}")
        except Exception as ex:
            logger.warning(f"[ProfitLock] Cannot persist config: {ex}")
        
        enabled = getattr(_config, "PROFIT_LOCK_ENABLED", True)
        apply_pump = getattr(_config, "PROFIT_LOCK_APPLY_PUMP", False)
        min_pct = getattr(_config, "PROFIT_LOCK_MIN_PCT", 15.0)
        high_pct = getattr(_config, "PROFIT_LOCK_HIGH_PCT", 30.0)
        speed_pct = getattr(_config, "PROFIT_LOCK_SPEED_PCT", 1.5)
        status = f"bật Min:{min_pct:.1f}% High:{high_pct:.1f}% Speed:{speed_pct:.1f}%/s" if enabled else "tắt"
        return jsonify({"ok": True, "msg": f"Profit Lock: {status}", "enabled": enabled,
                        "apply_pump": apply_pump, "min_pct": min_pct,
                        "high_pct": high_pct, "speed_pct": speed_pct})
    except Exception as e:
        return jsonify({"ok": False, "msg": str(e)})

@app.route("/api/trailing_lock", methods=["POST"])
@require_auth
def api_trailing_lock():
    """Bật/tắt Trailing Profit Lock — dời SL lên lock lãi khi gần TP."""
    data    = request.get_json() or {}
    enabled = data.get("enabled", True)
    try:
        import config as _cfg
        _cfg.TRAILING_LOCK_ENABLED = bool(enabled)
    except Exception:
        pass
    status = "bật" if enabled else "tắt"
    return jsonify({"ok": True, "msg": f"Trailing Lock: {status}", "enabled": bool(enabled)})

@app.route("/api/max_loss", methods=["POST"])
@require_auth
def api_max_loss():
    """Bật/tắt Max Loss Safety Net + config số tiền."""
    data    = request.get_json() or {}
    enabled = data.get("enabled", True)
    value   = data.get("value", None)
    try:
        import config as _cfg
        _cfg.MAX_LOSS_ENABLED = bool(enabled)
        if value is not None:
            _cfg.MAX_LOSS_PER_POSITION = float(value)
        # Ghi persistent vào config.py
        import os, re as _re
        config_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.py")
        try:
            with open(config_path, "r", encoding="utf-8") as f:
                content = f.read()
            for key, val_str in [
                ("MAX_LOSS_ENABLED",      str(_cfg.MAX_LOSS_ENABLED)),
                ("MAX_LOSS_PER_POSITION", str(round(_cfg.MAX_LOSS_PER_POSITION, 1))),
            ]:
                pattern = rf'^({key}\s*=\s*).*$'
                new_content, n = _re.subn(pattern, f'{key:<28}= {val_str}', content, flags=_re.MULTILINE)
                if n > 0:
                    content = new_content
            with open(config_path, "w", encoding="utf-8") as f:
                f.write(content)
        except Exception as _e:
            logger.warning(f"[MaxLoss] Config write failed: {_e}")
    except Exception:
        pass
    val = getattr(_config, "MAX_LOSS_PER_POSITION", 20.0)
    status = f"bật (${val:.0f})" if enabled else "tắt"
    return jsonify({"ok": True, "msg": f"Max Loss: {status}", "enabled": bool(enabled), "value": val})

@app.route("/api/reversal_monitor", methods=["POST"])
def api_reversal_monitor():
    """Bật/tắt Position Reversal Monitor."""
    data       = request.get_json() or {}
    enabled    = data.get("enabled")     # True/False/None
    alert_only = data.get("alert_only")  # True/False/None
    try:
        import config as _cfg
        if enabled is not None:
            _cfg.REVERSAL_MONITOR_ENABLED = bool(enabled)
        if alert_only is not None:
            _cfg.REVERSAL_ALERT_ONLY = bool(alert_only)
    except Exception:
        pass
    mode = "tắt" if not getattr(_config, "REVERSAL_MONITOR_ENABLED", True) else \
           ("chỉ alert" if getattr(_config, "REVERSAL_ALERT_ONLY", False) else "tự động đóng")
    return jsonify({
        "ok": True,
        "msg": f"Reversal Monitor: {mode}",
        "enabled":    getattr(_config, "REVERSAL_MONITOR_ENABLED", True),
        "alert_only": getattr(_config, "REVERSAL_ALERT_ONLY", False),
    })

@app.route("/api/pump_reversal_config", methods=["POST"])
@require_auth
def api_pump_reversal_config():
    """Set Floor cho Pump Reversal Exit."""
    data = request.get_json() or {}
    try:
        import config as _cfg
        if "floor" in data:
            _cfg.PUMP_REVERSAL_FLOOR_PCT = max(0.0, min(5.0, float(data["floor"])))
    except Exception:
        pass
    return jsonify({"ok": True, "msg": f"Pump Reversal: Floor≤{getattr(_config,'PUMP_REVERSAL_FLOOR_PCT',0.3)}%"})


@app.route("/api/p0/settings", methods=["GET"])
def api_p0_settings_get():
    """Trả về P0 scan settings hiện tại."""
    try:
        import config as _cfg
        return jsonify({"ok": True, "settings": {
            "btc_filter_enabled":        getattr(_cfg, "BTC_FILTER_ENABLED",        True),
            "btc_strong_block":          getattr(_cfg, "BTC_STRONG_BLOCK",          True),
            "daily_kill_switch_enabled": getattr(_cfg, "DAILY_KILL_SWITCH_ENABLED", True),
            "max_daily_loss_pct":        getattr(_cfg, "MAX_DAILY_LOSS_PCT",        0.03),
            "max_consecutive_losses":    getattr(_cfg, "MAX_CONSECUTIVE_LOSSES",    3),
            "risk_per_trade_pct":        getattr(_cfg, "RISK_PER_TRADE_PCT",        0.01),
            "risk_max_order_usdt":       getattr(_cfg, "RISK_MAX_ORDER_USDT",       50.0),
            "max_open_positions":        getattr(_cfg, "MAX_OPEN_POSITIONS",        6),
            "min_rr":                    getattr(_cfg, "MIN_RR",                    1.5),
            "sl_structure_enabled":      getattr(_cfg, "SL_STRUCTURE_ENABLED",      True),
            "chaos_skip_enabled":        getattr(_cfg, "CHAOS_ATR_MULT",            2.5) > 0,
            # ── Gate lọc scan (chỉnh được từ web) ──
            "entry_vol_confirm_enabled": getattr(_cfg, "ENTRY_VOL_CONFIRM_ENABLED", True),
            "entry_min_vol_ratio":       getattr(_cfg, "ENTRY_MIN_VOL_RATIO",       0.8),
            "pullback_min_vol_ratio":    getattr(_cfg, "PULLBACK_MIN_VOL_RATIO",    0.8),
            "location_filter_enabled":   getattr(_cfg, "LOCATION_FILTER_ENABLED",   False),
            "location_min_room_atr":     getattr(_cfg, "LOCATION_MIN_ROOM_ATR",     0.8),
            "armed_min_zone_dist_enabled": getattr(_cfg, "ARMED_MIN_ZONE_DIST_ENABLED", True),
            "armed_min_zone_dist_pct":     getattr(_cfg, "ARMED_MIN_ZONE_DIST_PCT",     1.0),
            "armed_min_touch_delay_enabled": getattr(_cfg, "ARMED_MIN_TOUCH_DELAY_ENABLED", True),
            "armed_min_touch_delay_min":   getattr(_cfg, "ARMED_MIN_TOUCH_DELAY_SEC", 300) / 60,
            "regime_filter_enabled":     getattr(_cfg, "REGIME_FILTER_ENABLED",     True),
            "trend_conflict_skip":       getattr(_cfg, "TREND_CONFLICT_SKIP",       False),
            "entry_min_confluence":      getattr(_cfg, "ENTRY_MIN_CONFLUENCE",      4),
            "entry_min_confluence_edge": getattr(_cfg, "ENTRY_MIN_CONFLUENCE_EDGE", 2),
            # Điều kiện mở đường pullback
            "pullback_self_relative":    getattr(_cfg, "PULLBACK_SELF_RELATIVE",   True),
            "pullback_self_min_ratio":   getattr(_cfg, "PULLBACK_SELF_MIN_RATIO",  0.7),
            "pullback_vol_threshold":    getattr(_cfg, "PULLBACK_VOL_THRESHOLD",   4.0),
        }})
    except Exception as e:
        return jsonify({"ok": False, "msg": str(e)})


@app.route("/api/p0/settings", methods=["POST"])
@require_auth
def api_p0_settings_save():
    """Lưu P0 scan settings vào config runtime + ghi persistent vào config.py."""
    data = request.get_json() or {}
    try:
        import config as _cfg

        if "btc_filter_enabled" in data:
            _cfg.BTC_FILTER_ENABLED        = bool(data["btc_filter_enabled"])
        if "btc_strong_block" in data:
            _cfg.BTC_STRONG_BLOCK          = bool(data["btc_strong_block"])
        if "daily_kill_switch_enabled" in data:
            _cfg.DAILY_KILL_SWITCH_ENABLED = bool(data["daily_kill_switch_enabled"])
        if "max_daily_loss_pct" in data:
            _cfg.MAX_DAILY_LOSS_PCT        = max(0.005, min(0.2, float(data["max_daily_loss_pct"])))
        if "max_consecutive_losses" in data:
            _cfg.MAX_CONSECUTIVE_LOSSES    = max(1, min(10, int(data["max_consecutive_losses"])))
        if "risk_per_trade_pct" in data:
            _cfg.RISK_PER_TRADE_PCT        = max(0.001, min(0.05, float(data["risk_per_trade_pct"])))
        if "risk_max_order_usdt" in data:
            _cfg.RISK_MAX_ORDER_USDT       = max(0.0, min(500.0, float(data["risk_max_order_usdt"])))
        if "max_open_positions" in data:
            _cfg.MAX_OPEN_POSITIONS        = max(1, min(20, int(data["max_open_positions"])))
        if "min_rr" in data:
            _cfg.MIN_RR                    = max(1.0, min(5.0, float(data["min_rr"])))
        if "sl_structure_enabled" in data:
            _cfg.SL_STRUCTURE_ENABLED      = bool(data["sl_structure_enabled"])
        if "chaos_skip_enabled" in data:
            _cfg.CHAOS_ATR_MULT = 2.5 if bool(data["chaos_skip_enabled"]) else 999.0

        # ── Gate lọc scan ─────────────────────────────────────────────
        if "entry_vol_confirm_enabled" in data:
            _cfg.ENTRY_VOL_CONFIRM_ENABLED = bool(data["entry_vol_confirm_enabled"])
        if "entry_min_vol_ratio" in data:
            _cfg.ENTRY_MIN_VOL_RATIO    = max(0.0, min(3.0, float(data["entry_min_vol_ratio"])))
        if "pullback_min_vol_ratio" in data:
            _cfg.PULLBACK_MIN_VOL_RATIO = max(0.0, min(3.0, float(data["pullback_min_vol_ratio"])))
        if "location_filter_enabled" in data:
            _cfg.LOCATION_FILTER_ENABLED = bool(data["location_filter_enabled"])
        if "location_min_room_atr" in data:
            _cfg.LOCATION_MIN_ROOM_ATR  = max(0.0, min(5.0, float(data["location_min_room_atr"])))
        if "armed_min_zone_dist_enabled" in data:
            _cfg.ARMED_MIN_ZONE_DIST_ENABLED = bool(data["armed_min_zone_dist_enabled"])
        if "armed_min_zone_dist_pct" in data:
            _cfg.ARMED_MIN_ZONE_DIST_PCT = max(0.0, min(10.0, float(data["armed_min_zone_dist_pct"])))
        if "armed_min_touch_delay_enabled" in data:
            _cfg.ARMED_MIN_TOUCH_DELAY_ENABLED = bool(data["armed_min_touch_delay_enabled"])
        if "armed_min_touch_delay_min" in data:
            _cfg.ARMED_MIN_TOUCH_DELAY_SEC = int(max(0.0, min(60.0, float(data["armed_min_touch_delay_min"]))) * 60)
        if "regime_filter_enabled" in data:
            _cfg.REGIME_FILTER_ENABLED  = bool(data["regime_filter_enabled"])
        if "trend_conflict_skip" in data:
            _cfg.TREND_CONFLICT_SKIP    = bool(data["trend_conflict_skip"])
        if "entry_min_confluence" in data:
            _cfg.ENTRY_MIN_CONFLUENCE   = max(0, min(10, int(data["entry_min_confluence"])))
        if "entry_min_confluence_edge" in data:
            _cfg.ENTRY_MIN_CONFLUENCE_EDGE = max(0, min(6, int(data["entry_min_confluence_edge"])))
        if "pullback_self_relative" in data:
            _cfg.PULLBACK_SELF_RELATIVE  = bool(data["pullback_self_relative"])
        if "pullback_self_min_ratio" in data:
            _cfg.PULLBACK_SELF_MIN_RATIO = max(0.0, min(2.0, float(data["pullback_self_min_ratio"])))
        if "pullback_vol_threshold" in data:
            _cfg.PULLBACK_VOL_THRESHOLD  = max(0.0, min(20.0, float(data["pullback_vol_threshold"])))

        # ── Ghi persistent vào config.py ──────────────────────────────
        import os, re as _re
        config_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.py")
        p0_map = {
            "BTC_FILTER_ENABLED":        str(_cfg.BTC_FILTER_ENABLED),
            "BTC_STRONG_BLOCK":          str(_cfg.BTC_STRONG_BLOCK),
            "DAILY_KILL_SWITCH_ENABLED": str(_cfg.DAILY_KILL_SWITCH_ENABLED),
            "MAX_DAILY_LOSS_PCT":        str(round(_cfg.MAX_DAILY_LOSS_PCT, 4)),
            "MAX_CONSECUTIVE_LOSSES":    str(_cfg.MAX_CONSECUTIVE_LOSSES),
            "RISK_PER_TRADE_PCT":        str(round(_cfg.RISK_PER_TRADE_PCT, 4)),
            "RISK_MAX_ORDER_USDT":       str(round(_cfg.RISK_MAX_ORDER_USDT, 1)),
            "MAX_OPEN_POSITIONS":        str(getattr(_cfg, "MAX_OPEN_POSITIONS", 6)),
            "MIN_RR":                    str(round(_cfg.MIN_RR, 1)),
            "SL_STRUCTURE_ENABLED":      str(_cfg.SL_STRUCTURE_ENABLED),
            "CHAOS_ATR_MULT":            str(round(_cfg.CHAOS_ATR_MULT, 1)),
            # Gate lọc scan
            "ENTRY_VOL_CONFIRM_ENABLED": str(getattr(_cfg, "ENTRY_VOL_CONFIRM_ENABLED", True)),
            "ENTRY_MIN_VOL_RATIO":       str(round(getattr(_cfg, "ENTRY_MIN_VOL_RATIO", 0.8), 2)),
            "PULLBACK_MIN_VOL_RATIO":    str(round(getattr(_cfg, "PULLBACK_MIN_VOL_RATIO", 0.8), 2)),
            "LOCATION_FILTER_ENABLED":   str(getattr(_cfg, "LOCATION_FILTER_ENABLED", False)),
            "LOCATION_MIN_ROOM_ATR":     str(round(getattr(_cfg, "LOCATION_MIN_ROOM_ATR", 0.8), 2)),
            "ARMED_MIN_ZONE_DIST_ENABLED": str(getattr(_cfg, "ARMED_MIN_ZONE_DIST_ENABLED", True)),
            "ARMED_MIN_ZONE_DIST_PCT":   str(round(getattr(_cfg, "ARMED_MIN_ZONE_DIST_PCT", 1.0), 2)),
            "ARMED_MIN_TOUCH_DELAY_ENABLED": str(getattr(_cfg, "ARMED_MIN_TOUCH_DELAY_ENABLED", True)),
            "ARMED_MIN_TOUCH_DELAY_SEC": str(int(getattr(_cfg, "ARMED_MIN_TOUCH_DELAY_SEC", 300))),
            "REGIME_FILTER_ENABLED":     str(getattr(_cfg, "REGIME_FILTER_ENABLED", True)),
            "TREND_CONFLICT_SKIP":       str(getattr(_cfg, "TREND_CONFLICT_SKIP", False)),
            "ENTRY_MIN_CONFLUENCE":      str(getattr(_cfg, "ENTRY_MIN_CONFLUENCE", 4)),
            "ENTRY_MIN_CONFLUENCE_EDGE": str(getattr(_cfg, "ENTRY_MIN_CONFLUENCE_EDGE", 2)),
            "PULLBACK_SELF_RELATIVE":    str(getattr(_cfg, "PULLBACK_SELF_RELATIVE", True)),
            "PULLBACK_SELF_MIN_RATIO":   str(round(getattr(_cfg, "PULLBACK_SELF_MIN_RATIO", 0.7), 2)),
            "PULLBACK_VOL_THRESHOLD":    str(round(getattr(_cfg, "PULLBACK_VOL_THRESHOLD", 4.0), 2)),
        }
        try:
            with open(config_path, "r", encoding="utf-8") as f:
                content = f.read()
            for key, val in p0_map.items():
                # Nếu key đã tồn tại → replace, không thì append
                pattern = rf'^({key}\s*=\s*).*$'
                replacement = f'{key:<28}= {val}'
                new_content, n = _re.subn(pattern, replacement, content,
                                          flags=_re.MULTILINE)
                if n > 0:
                    content = new_content
                else:
                    content += f'\n{replacement}'
            with open(config_path, "w", encoding="utf-8") as f:
                f.write(content)
            logger.info(f"[P0] Settings persistent saved to config.py")
            msg = "✅ P0 settings đã lưu (runtime + config.py)"
        except Exception as _e:
            logger.warning(f"[P0] Config write failed: {_e}")
            msg = f"✅ Runtime saved (config.py write failed: {_e})"

        logger.info(f"[P0] Settings saved: {data}")
        return jsonify({"ok": True, "msg": msg})
    except Exception as e:
        return jsonify({"ok": False, "msg": str(e)})


@app.route("/api/partial_tp/settings", methods=["GET"])
def api_partial_tp_get():
    """Lấy Partial TP settings hiện tại."""
    try:
        import config as _cfg
        return jsonify({"ok": True, "settings": {
            "enabled":       getattr(_cfg, "PARTIAL_TP_ENABLED",      True),
            "tp1_pct":       getattr(_cfg, "PARTIAL_TP1_PCT",         2.0),
            "tp1_close_pct": getattr(_cfg, "PARTIAL_TP1_CLOSE_PCT",   50.0),
            "move_sl_be":    getattr(_cfg, "PARTIAL_TP_MOVE_SL_BE",   True),
            "tp2_enabled":   getattr(_cfg, "PARTIAL_TP2_ENABLED",     True),
            "tp2_pct":       getattr(_cfg, "PARTIAL_TP2_PCT",         4.0),
            "tp2_close_pct": getattr(_cfg, "PARTIAL_TP2_CLOSE_PCT",   30.0),
            "apply_scan":    getattr(_cfg, "PARTIAL_TP_APPLY_SCAN",   True),
            "apply_pump":    getattr(_cfg, "PARTIAL_TP_APPLY_PUMP",   True),
        }})
    except Exception as e:
        return jsonify({"ok": False, "msg": str(e)})


@app.route("/api/partial_tp/settings", methods=["POST"])
@require_auth
def api_partial_tp_save():
    """Lưu Partial TP settings vào config runtime + config.py."""
    data = request.get_json() or {}
    try:
        import config as _cfg
        if "enabled"       in data: _cfg.PARTIAL_TP_ENABLED      = bool(data["enabled"])
        if "tp1_pct"       in data: _cfg.PARTIAL_TP1_PCT         = max(0.5, min(20.0, float(data["tp1_pct"])))
        if "tp1_close_pct" in data: _cfg.PARTIAL_TP1_CLOSE_PCT   = max(10.0, min(90.0, float(data["tp1_close_pct"])))
        if "move_sl_be"    in data: _cfg.PARTIAL_TP_MOVE_SL_BE   = bool(data["move_sl_be"])
        if "tp2_enabled"   in data: _cfg.PARTIAL_TP2_ENABLED     = bool(data["tp2_enabled"])
        if "tp2_pct"       in data: _cfg.PARTIAL_TP2_PCT         = max(1.0, min(30.0, float(data["tp2_pct"])))
        if "tp2_close_pct" in data: _cfg.PARTIAL_TP2_CLOSE_PCT   = max(10.0, min(90.0, float(data["tp2_close_pct"])))
        if "apply_scan"    in data: _cfg.PARTIAL_TP_APPLY_SCAN   = bool(data["apply_scan"])
        if "apply_pump"    in data: _cfg.PARTIAL_TP_APPLY_PUMP   = bool(data["apply_pump"])

        # Ghi persistent vào config.py
        import os, re as _re
        config_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.py")
        ptp_map = {
            "PARTIAL_TP_ENABLED":    str(_cfg.PARTIAL_TP_ENABLED),
            "PARTIAL_TP1_PCT":       str(_cfg.PARTIAL_TP1_PCT),
            "PARTIAL_TP1_CLOSE_PCT": str(_cfg.PARTIAL_TP1_CLOSE_PCT),
            "PARTIAL_TP_MOVE_SL_BE": str(_cfg.PARTIAL_TP_MOVE_SL_BE),
            "PARTIAL_TP2_ENABLED":   str(_cfg.PARTIAL_TP2_ENABLED),
            "PARTIAL_TP2_PCT":       str(_cfg.PARTIAL_TP2_PCT),
            "PARTIAL_TP2_CLOSE_PCT": str(_cfg.PARTIAL_TP2_CLOSE_PCT),
            "PARTIAL_TP_APPLY_SCAN": str(_cfg.PARTIAL_TP_APPLY_SCAN),
            "PARTIAL_TP_APPLY_PUMP": str(_cfg.PARTIAL_TP_APPLY_PUMP),
        }
        try:
            with open(config_path, "r", encoding="utf-8") as f:
                content = f.read()
            for key, val in ptp_map.items():
                pattern = rf'^({key}\s*=\s*).*$'
                new_content, n = _re.subn(pattern, f'{key:<28}= {val}', content, flags=_re.MULTILINE)
                if n > 0:
                    content = new_content
                else:
                    content += f'\n{key:<28}= {val}'
            with open(config_path, "w", encoding="utf-8") as f:
                f.write(content)
        except Exception as _e:
            logger.warning(f"[PartialTP] Config write failed: {_e}")

        logger.info(f"[PartialTP] Settings saved: {data}")
        return jsonify({"ok": True, "msg": "✅ Partial TP đã lưu"})
    except Exception as e:
        return jsonify({"ok": False, "msg": str(e)})


@app.route("/api/pp/settings", methods=["GET"])
def api_pp_settings_get():
    """Lấy Profit Protection settings."""
    try:
        import config as _cfg
        return jsonify({"ok": True, "settings": {
            "enabled":               getattr(_cfg, "PROFIT_PROTECTION_ENABLED",  True),
            "trigger_pct":           getattr(_cfg, "PP_TRIGGER_PCT",             0.6),
            "timer_secs":            getattr(_cfg, "PP_TIMER_SECS",              15),
            "fee_buffer_pct":        getattr(_cfg, "PP_FEE_BUFFER_PCT",          0.15),
            "protection_buffer_pct": getattr(_cfg, "PP_PROTECTION_BUFFER_PCT",   0.25),
            "trailing_trigger_pct":  getattr(_cfg, "PP_TRAILING_TRIGGER_PCT",    1.0),
            "trailing_timer_secs":   getattr(_cfg, "PP_TRAILING_TIMER_SECS",     7),
            "trailing_distance_pct": getattr(_cfg, "PP_TRAILING_DISTANCE_PCT",   0.5),
            "tier4_trigger_pct":     getattr(_cfg, "PP_TIER4_TRIGGER_PCT",       2.0),
            "tier4_timer_secs":      getattr(_cfg, "PP_TIER4_TIMER_SECS",        3),
            "tier4_trail_dist_pct":  getattr(_cfg, "PP_TIER4_TRAIL_DIST_PCT",    0.3),
            "tier5_trigger_pct":     getattr(_cfg, "PP_TIER5_TRIGGER_PCT",       3.0),
            "tier5_timer_secs":      getattr(_cfg, "PP_TIER5_TIMER_SECS",        3),
            "tier5_trail_dist_pct":  getattr(_cfg, "PP_TIER5_TRAIL_DIST_PCT",   0.15),
            "apply_scan":            getattr(_cfg, "PP_APPLY_SCAN",              True),
            "apply_pump":            getattr(_cfg, "PP_APPLY_PUMP",              False),
        }})
    except Exception as e:
        return jsonify({"ok": False, "msg": str(e)})


@app.route("/api/pp/settings", methods=["POST"])
@require_auth
def api_pp_settings_save():
    """Lưu Profit Protection settings vào runtime + config.py."""
    data = request.get_json() or {}
    try:
        import config as _cfg
        if "enabled"               in data: _cfg.PROFIT_PROTECTION_ENABLED  = bool(data["enabled"])
        if "trigger_pct"           in data: _cfg.PP_TRIGGER_PCT             = max(0.1, min(5.0,  float(data["trigger_pct"])))
        if "timer_secs"            in data: _cfg.PP_TIMER_SECS              = max(5,   min(60,   int(data["timer_secs"])))
        if "fee_buffer_pct"        in data: _cfg.PP_FEE_BUFFER_PCT          = max(0.05,min(0.5,  float(data["fee_buffer_pct"])))
        if "protection_buffer_pct" in data: _cfg.PP_PROTECTION_BUFFER_PCT   = max(0.0, min(1.0,  float(data["protection_buffer_pct"])))
        if "trailing_trigger_pct"  in data: _cfg.PP_TRAILING_TRIGGER_PCT    = max(0.5, min(10.0, float(data["trailing_trigger_pct"])))
        if "trailing_timer_secs"   in data: _cfg.PP_TRAILING_TIMER_SECS     = max(3,   min(30,   int(data["trailing_timer_secs"])))
        if "trailing_distance_pct" in data: _cfg.PP_TRAILING_DISTANCE_PCT   = max(0.1, min(3.0,  float(data["trailing_distance_pct"])))
        if "tier4_trigger_pct"     in data: _cfg.PP_TIER4_TRIGGER_PCT       = max(0.5, min(20.0, float(data["tier4_trigger_pct"])))
        if "tier4_timer_secs"      in data: _cfg.PP_TIER4_TIMER_SECS        = max(1,   min(30,   int(data["tier4_timer_secs"])))
        if "tier4_trail_dist_pct"  in data: _cfg.PP_TIER4_TRAIL_DIST_PCT    = max(0.05,min(2.0,  float(data["tier4_trail_dist_pct"])))
        if "tier5_trigger_pct"     in data: _cfg.PP_TIER5_TRIGGER_PCT       = max(0.5, min(30.0, float(data["tier5_trigger_pct"])))
        if "tier5_timer_secs"      in data: _cfg.PP_TIER5_TIMER_SECS        = max(1,   min(30,   int(data["tier5_timer_secs"])))
        if "tier5_trail_dist_pct"  in data: _cfg.PP_TIER5_TRAIL_DIST_PCT    = max(0.05,min(1.0,  float(data["tier5_trail_dist_pct"])))
        if "apply_scan"            in data: _cfg.PP_APPLY_SCAN              = bool(data["apply_scan"])
        if "apply_pump"            in data: _cfg.PP_APPLY_PUMP              = bool(data["apply_pump"])

        # Ghi persistent
        import os, re as _re
        config_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.py")
        pp_map = {
            "PROFIT_PROTECTION_ENABLED":  str(_cfg.PROFIT_PROTECTION_ENABLED),
            "PP_TRIGGER_PCT":             str(round(_cfg.PP_TRIGGER_PCT, 2)),
            "PP_TIMER_SECS":              str(_cfg.PP_TIMER_SECS),
            "PP_FEE_BUFFER_PCT":          str(round(_cfg.PP_FEE_BUFFER_PCT, 3)),
            "PP_PROTECTION_BUFFER_PCT":   str(round(_cfg.PP_PROTECTION_BUFFER_PCT, 2)),
            "PP_TRAILING_TRIGGER_PCT":    str(round(_cfg.PP_TRAILING_TRIGGER_PCT, 2)),
            "PP_TRAILING_TIMER_SECS":     str(_cfg.PP_TRAILING_TIMER_SECS),
            "PP_TRAILING_DISTANCE_PCT":   str(round(_cfg.PP_TRAILING_DISTANCE_PCT, 2)),
            "PP_TIER4_TRIGGER_PCT":       str(round(_cfg.PP_TIER4_TRIGGER_PCT, 2)),
            "PP_TIER4_TIMER_SECS":        str(_cfg.PP_TIER4_TIMER_SECS),
            "PP_TIER4_TRAIL_DIST_PCT":    str(round(_cfg.PP_TIER4_TRAIL_DIST_PCT, 2)),
            "PP_TIER5_TRIGGER_PCT":       str(round(_cfg.PP_TIER5_TRIGGER_PCT, 2)),
            "PP_TIER5_TIMER_SECS":        str(_cfg.PP_TIER5_TIMER_SECS),
            "PP_TIER5_TRAIL_DIST_PCT":    str(round(_cfg.PP_TIER5_TRAIL_DIST_PCT, 2)),
            "PP_APPLY_SCAN":              str(_cfg.PP_APPLY_SCAN),
            "PP_APPLY_PUMP":              str(_cfg.PP_APPLY_PUMP),
        }
        try:
            with open(config_path, "r", encoding="utf-8") as f:
                content = f.read()
            for key, val in pp_map.items():
                pattern = rf'^({key}\s*=\s*).*$'
                new_content, n = _re.subn(pattern, f'{key:<32}= {val}', content, flags=_re.MULTILINE)
                content = new_content if n > 0 else content + f'\n{key:<32}= {val}'
            with open(config_path, "w", encoding="utf-8") as f:
                f.write(content)
        except Exception as _e:
            logger.warning(f"[PP] Config write failed: {_e}")

        logger.info(f"[PP] Settings saved: {data}")
        return jsonify({"ok": True, "msg": "✅ Profit Protection đã lưu"})
    except Exception as e:
        return jsonify({"ok": False, "msg": str(e)})



    """Ghi PUMP_WATCH_COINS vào config.py."""
    import os, re
    config_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.py")
    try:
        with open(config_path, "r", encoding="utf-8") as f:
            content = f.read()
        new_block = "PUMP_WATCH_COINS = [\n"
        for c in coins:
            new_block += f'    "{c}",\n'
        new_block += "]"
        content = re.sub(
            r'PUMP_WATCH_COINS\s*=\s*\[.*?\]',
            new_block,
            content,
            flags=re.DOTALL
        )
        with open(config_path, "w", encoding="utf-8") as f:
            f.write(content)
        logger.info(f"[PumpRadar] Config saved: PUMP_WATCH_COINS = {coins}")
    except Exception as e:
        logger.error(f"[PumpRadar] Save config failed: {e}")


# ============================================================
# PUMP NHẸ RADAR — API endpoints (hoàn toàn độc lập pump radar cũ)
# ============================================================

def _save_pump_nhe_coins(coins: list):
    """Ghi PUMP_NHE_COINS vào config.py để persist khi restart."""
    import os, re
    config_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.py")
    try:
        with open(config_path, "r", encoding="utf-8") as f:
            content = f.read()
        new_block = "PUMP_NHE_COINS = [\n"
        for c in coins:
            new_block += f'    "{c}",\n'
        new_block += "]"
        content = re.sub(
            r'PUMP_NHE_COINS\s*=\s*\[.*?\]',
            new_block,
            content,
            flags=re.DOTALL
        )
        with open(config_path, "w", encoding="utf-8") as f:
            f.write(content)
        logger.info(f"[PumpNhe] Config saved: PUMP_NHE_COINS = {coins}")
    except Exception as e:
        logger.error(f"[PumpNhe] Save config failed: {e}")


@app.route("/api/pump-nhe/state", methods=["GET"])
def api_pump_nhe_state():
    """
    Trả về danh sách coin pump nhẹ + % thay đổi 24h + giá realtime.
    Fetch ticker 24h từ Binance mỗi 30s (cache).
    """
    if _state is None:
        return jsonify({"ok": False, "coins": []})

    with _lock:
        coins = list(_state.get("pump_nhe_coins", []))
        prices = dict(_state.get("prices", {}))

    now_ts = time.time()
    cache    = getattr(api_pump_nhe_state, "_cache", {})
    cache_ts = getattr(api_pump_nhe_state, "_cache_ts", 0)

    if now_ts - cache_ts > 30:
        try:
            import requests as _req
            base = getattr(_config, "LIVE_BASE_URL", "https://fapi.binance.com")
            resp = _req.get(f"{base}/fapi/v1/ticker/24hr", timeout=6)
            if resp.ok:
                for t in resp.json():
                    s = t.get("symbol", "")
                    cache[s] = {
                        "change_pct": float(t.get("priceChangePercent", 0)),
                        "high":       float(t.get("highPrice", 0)),
                        "low":        float(t.get("lowPrice", 0)),
                        "volume":     float(t.get("quoteVolume", 0)),
                    }
                api_pump_nhe_state._cache    = cache
                api_pump_nhe_state._cache_ts = now_ts
        except Exception as e:
            logger.debug(f"[PumpNhe] ticker fetch error: {e}")

    api_pump_nhe_state._cache    = cache
    api_pump_nhe_state._cache_ts = cache_ts if now_ts - cache_ts <= 30 else now_ts

    rows = []
    for sym in coins:
        price   = prices.get(sym, 0)
        td      = cache.get(sym, {})
        chg_pct = td.get("change_pct", 0)
        high24  = td.get("high", 0)
        low24   = td.get("low", 0)
        vol24   = td.get("volume", 0)

        # Tính pump từ đáy 24h → giá hiện tại
        pump_from_low = 0.0
        if low24 > 0 and price > 0:
            pump_from_low = (price - low24) / low24 * 100

        # Phân loại mức pump
        if chg_pct >= 20:
            level = "strong"   # 🔴 pump mạnh
        elif chg_pct >= 10:
            level = "medium"   # 🟡 pump vừa
        elif chg_pct >= 3:
            level = "soft"     # 🔵 pump nhẹ
        elif chg_pct <= -5:
            level = "dump"     # 🟣 đang dump
        else:
            level = "flat"     # ⚫ đi ngang

        rows.append({
            "symbol":         sym,
            "price":          price,
            "change_pct":     round(chg_pct, 2),
            "pump_from_low":  round(pump_from_low, 2),
            "high_24h":       high24,
            "low_24h":        low24,
            "volume_24h":     vol24,
            "level":          level,
        })

    # Sort: pump mạnh nhất lên đầu
    rows.sort(key=lambda r: r["change_pct"], reverse=True)

    # ── Noti Telegram khi TOÀN BỘ coin trong list đều full đỏ (≥20%) ──
    # "Full đỏ" = tất cả coin ≥20%, không phải từng coin riêng lẻ
    if rows and all(r["change_pct"] >= 20 for r in rows):
        _noti_cache = getattr(api_pump_nhe_state, "_noti_cache", {})
        _last_full_red = _noti_cache.get("__full_red__", 0)
        if now_ts - _last_full_red > 1800:  # cooldown 30 phút
            _noti_cache["__full_red__"] = now_ts
            api_pump_nhe_state._noti_cache = _noti_cache
            try:
                notifier = _state.get("_notifier") if _state else None
                if notifier:
                    top3 = rows[:3]
                    coins_str = "\n".join(
                        f"🔴 {r['symbol'].replace('USDT','')} +{r['change_pct']:.1f}%"
                        for r in top3
                    )
                    notifier.telegram.send(
                        f"🔴 <b>PUMP NHẸ RADAR — FULL ĐỎ</b>\n"
                        f"━━━━━━━━━━━━━━━━━━━━━━━\n"
                        f"Tất cả {len(rows)} coin đều ≥20%\n\n"
                        f"{coins_str}\n"
                        f"⚠️ Thị trường đang pump mạnh — cân nhắc SHORT đỉnh"
                    )
            except Exception as _ne:
                logger.debug(f"[PumpNhe] full-red noti error: {_ne}")
    else:
        if not hasattr(api_pump_nhe_state, "_noti_cache"):
            api_pump_nhe_state._noti_cache = {}

    return jsonify({
        "ok":        True,
        "coins":     rows,
        "auto_short": getattr(_config, "PUMP_NHE_AUTO_SHORT", False),
        "min_score":  getattr(_config, "PUMP_NHE_MIN_SCORE", 50),
        "min_rise":   getattr(_config, "PUMP_NHE_PRICE_RISE_PCT", 10.0),
    })


@app.route("/api/pump-nhe/add", methods=["POST"])
def api_pump_nhe_add():
    """Thêm coin vào PUMP NHẸ RADAR."""
    data   = request.get_json() or {}
    symbol = data.get("symbol", "").upper().strip()
    if not symbol:
        return jsonify({"ok": False, "msg": "Thiếu symbol"})
    if not symbol.endswith("USDT"):
        symbol += "USDT"

    # Validate coin tồn tại trên Binance Futures
    if _exchange:
        try:
            p = _exchange.get_ticker_price(symbol)
            if not p or float(p) <= 0:
                return jsonify({"ok": False, "msg": f"❌ {symbol} không tồn tại trên Futures"})
        except Exception:
            return jsonify({"ok": False, "msg": f"❌ {symbol} không có trên Futures"})

    with _lock:
        coins = _state.get("pump_nhe_coins", [])
        if symbol in coins:
            return jsonify({"ok": False, "msg": f"⚠️ {symbol} đã có trong Pump Nhẹ Radar"})
        coins.append(symbol)
        _state["pump_nhe_coins"] = coins

    try:
        import config as _cfg
        if not hasattr(_cfg, "PUMP_NHE_COINS"):
            _cfg.PUMP_NHE_COINS = []
        if symbol not in _cfg.PUMP_NHE_COINS:
            _cfg.PUMP_NHE_COINS.append(symbol)
    except Exception:
        pass

    # Sync vào state pump_nhe_coins để pump_scan_engine đọc ngay
    if _state is not None and _lock is not None:
        with _lock:
            _state["pump_nhe_coins"] = coins

    _save_pump_nhe_coins(coins)
    logger.info(f"[PumpNhe] Added: {symbol}")
    return jsonify({"ok": True, "msg": f"Đã thêm {symbol} ✅"})


@app.route("/api/pump-nhe/config", methods=["POST"])
def api_pump_nhe_config():
    """Cập nhật config Pump Nhẹ: min_score và min_rise từ web UI."""
    data      = request.get_json() or {}
    min_score = data.get("min_score")
    min_rise  = data.get("min_rise")
    try:
        import config as _cfg
        if min_score is not None:
            _cfg.PUMP_NHE_MIN_SCORE = int(min_score)
        if min_rise is not None:
            _cfg.PUMP_NHE_PRICE_RISE_PCT = float(min_rise)
        # Persist vào file config.py
        import os, re
        config_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.py")
        with open(config_path, "r", encoding="utf-8") as f:
            content = f.read()
        if min_score is not None:
            content = re.sub(r'PUMP_NHE_MIN_SCORE\s*=\s*\d+',
                             f'PUMP_NHE_MIN_SCORE = {int(min_score)}', content)
        if min_rise is not None:
            content = re.sub(r'PUMP_NHE_PRICE_RISE_PCT\s*=\s*[\d.]+',
                             f'PUMP_NHE_PRICE_RISE_PCT = {float(min_rise)}', content)
        with open(config_path, "w", encoding="utf-8") as f:
            f.write(content)
        logger.info(f"[PumpNhe] Config updated: score={min_score} rise={min_rise}")
        return jsonify({"ok": True,
                        "msg": f"✅ Đã lưu: score≥{int(min_score) if min_score else '—'} | rise≥{float(min_rise) if min_rise else '—'}%"})
    except Exception as e:
        return jsonify({"ok": False, "msg": f"❌ Lỗi: {e}"})


@app.route("/api/pump-nhe/toggle_auto", methods=["POST"])
def api_pump_nhe_toggle_auto():
    """Bật/tắt PUMP_NHE_AUTO_SHORT — độc lập PUMP_AUTO_SHORT."""
    data    = request.get_json() or {}
    enabled = bool(data.get("enabled", False))
    try:
        _persist_runtime_settings({"PUMP_NHE_AUTO_SHORT": enabled})
    except Exception as exc:
        return jsonify({"ok": False, "msg": f"Không thể lưu: {exc}"}), 500
    msg = (f"🔴 PUMP NHẸ AUTO SHORT bật — score≥{getattr(_config,'PUMP_NHE_MIN_SCORE',50)}, "
           f"rise≥{getattr(_config,'PUMP_NHE_PRICE_RISE_PCT',10)}%") if enabled \
          else "⏸ PUMP NHẸ AUTO SHORT tắt — chỉ alert"
    logger.info(f"[PumpNhe] PUMP_NHE_AUTO_SHORT = {enabled}")
    return jsonify({"ok": True, "msg": msg, "enabled": enabled})


@app.route("/api/pump-nhe/remove", methods=["POST"])
def api_pump_nhe_remove():
    """Xóa coin khỏi PUMP NHẸ RADAR."""
    data   = request.get_json() or {}
    symbol = data.get("symbol", "").upper().strip()

    with _lock:
        coins = _state.get("pump_nhe_coins", [])
        if symbol not in coins:
            return jsonify({"ok": False, "msg": f"{symbol} không có trong danh sách"})
        coins.remove(symbol)
        _state["pump_nhe_coins"] = coins

    try:
        import config as _cfg
        if hasattr(_cfg, "PUMP_NHE_COINS") and symbol in _cfg.PUMP_NHE_COINS:
            _cfg.PUMP_NHE_COINS.remove(symbol)
    except Exception:
        pass

    # Sync vào state
    if _state is not None and _lock is not None:
        with _lock:
            _state["pump_nhe_coins"] = coins

    _save_pump_nhe_coins(coins)
    logger.info(f"[PumpNhe] Removed: {symbol}")
    return jsonify({"ok": True, "msg": f"Đã xóa {symbol}"})


def start_web_dashboard(state, lock, config, port=5555, exchange=None):
    """Start web dashboard and its Binance ledger background cache."""
    global _state, _lock, _config, _exchange, _ledger
    _state = state
    _lock = lock
    _config = config
    from runtime_settings import apply as _apply_saved_runtime_settings
    _apply_saved_runtime_settings(_config)
    _exchange = exchange

    # Start exactly one account/ledger worker. It serves any durable cache
    # immediately and performs all Binance history/account I/O off Flask threads.
    if exchange is not None:
        existing_ledger = state.get("_binance_ledger")
        if existing_ledger is None:
            from binance_trade_ledger import BinanceTradeLedger
            with lock:
                legacy_history = list(state.get("trade_log", []))
            existing_ledger = BinanceTradeLedger(
                exchange,
                legacy_history=legacy_history,
                refresh_seconds=getattr(config, "BINANCE_LEDGER_REFRESH_SECONDS", 60),
                retention_days=getattr(config, "BINANCE_LEDGER_RETENTION_DAYS", 365),
            )
            with lock:
                state["_binance_ledger"] = existing_ledger
        _ledger = existing_ledger
        _ledger.start()

    # Set secret key từ config — session hết hạn khi restart bot
    app.config["SECRET_KEY"] = getattr(config, "WEB_SECRET_KEY", "fallback-secret-key-change-me")
    # Session timeout 30 ngày — không bị mất khi đóng tab
    from datetime import timedelta
    app.permanent_session_lifetime = timedelta(days=365)
    app.config["SESSION_COOKIE_PERMANENT"] = True
    app.config["SESSION_REFRESH_EACH_REQUEST"] = True
    app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
    app.config["SESSION_COOKIE_SECURE"] = False  # HTTP không cần Secure
    app.config["SESSION_COOKIE_HTTPONLY"] = True

    # Store watchlist in state for web access
    from scanner import WATCHLIST
    with lock:
        state["_watchlist"] = list(WATCHLIST)
        # Khởi tạo pump watch list nếu chưa có
        if "pump_watch_coins" not in state:
            state["pump_watch_coins"] = list(getattr(config, "PUMP_WATCH_COINS", []))
        if "pump_nhe_coins" not in state:
            state["pump_nhe_coins"] = list(getattr(config, "PUMP_NHE_COINS", []))
        if "protected_pending_order_coins" not in state:
            state["protected_pending_order_coins"] = list(getattr(
                config, "PROTECTED_PENDING_ORDER_COINS",
                ["BTCUSDT", "ETHUSDT", "BNBUSDT", "XRPUSDT", "SOLUSDT"],
            ))
        if "pump_signals" not in state:
            state["pump_signals"] = []   # list PumpSignal gần nhất
        if "pump_scan_status" not in state:
            state["pump_scan_status"] = {"scanning": False, "last_scan": "--:--", "scan_count": 0}

    def run():
        log = logging.getLogger("werkzeug")
        log.setLevel(logging.WARNING)
        try:
            app.run(host="0.0.0.0", port=port, debug=False, use_reloader=False, threaded=True)
        except OSError as e:
            logger.warning(f"Web dashboard port {port} error: {e}")
        except Exception as e:
            logger.warning(f"Web dashboard error: {e}")

    t = threading.Thread(target=run, daemon=True)
    t.start()
    logger.info(f"Web dashboard started at http://localhost:{port}")
    return t


@app.route("/api/macro-calendar", methods=["GET"])
@require_auth
def api_macro_calendar():
    """Return the service's in-memory/disk snapshot; never perform network I/O."""
    with _lock:
        service = _state.get("_macro_calendar") if _state is not None else None
    if service is None:
        return jsonify({
            "schema_version": 1, "events": [], "enabled": False, "stale": True,
            "refreshing": False, "source_errors": {},
            "error": "Macro calendar service is not initialized",
        })
    return jsonify(service.snapshot())


@app.route("/api/macro-calendar/refresh", methods=["POST"])
@require_auth
def api_macro_calendar_refresh():
    """Coalesce an asynchronous refresh request and return the current snapshot."""
    with _lock:
        service = _state.get("_macro_calendar") if _state is not None else None
    if service is None:
        return jsonify({"ok": False, "queued": False, "error": "Macro calendar service is not initialized"}), 503
    queued = service.request_refresh()
    return jsonify({"ok": True, "queued": queued, "snapshot": service.snapshot()}), 202


@app.route("/api/news", methods=["GET"])
@require_auth
def api_news():
    """
    Tin tức crypto + macro (Fed, lãi suất, CPI...).
    Query: ?force=1 để bỏ qua cache.
    Trả: { items:[{title,link,source,summary,ts,tags,coins}], updated, errors }
    """
    try:
        force = request.args.get("force") == "1"
        items, ts, errors = get_market_news(force=force)
        return jsonify({
            "ok": True,
            "items": items,
            "updated": ts,
            "age_secs": int(time.time() - ts) if ts else None,
            "errors": errors,
            "sources": [n for n, _ in NEWS_SOURCES],
        })
    except Exception as e:
        logger.error(f"[News] api_news failed: {e}")
        return jsonify({"ok": False, "items": [], "error": str(e)}), 200


@app.route("/api/pnl_stats", methods=["GET"])
def api_pnl_stats():
    """Return event-basis PnL and complete-cycle outcome counts."""
    from datetime import datetime, timedelta
    import collections

    with _lock:
        tlog = list(_state.get("trade_log", []))
        state_snapshot = dict(_state)
    financial = _financial_snapshot(tlog, state_snapshot)
    events = _financial_events(financial)
    outcomes = _complete_closed_cycles(financial)

    def event_dt(event):
        timestamp_ms = int(event.get("time_ms", 0) or 0)
        return datetime.fromtimestamp(timestamp_ms / 1000) if timestamp_ms else None

    def cycle_dt(cycle):
        timestamp_ms = int(cycle.get("closed_at_ms", 0) or 0)
        return datetime.fromtimestamp(timestamp_ms / 1000) if timestamp_ms else None

    def build_stats(event_key, cycle_key, keys):
        buckets = collections.defaultdict(lambda: {
            "gross": 0.0, "commission": 0.0, "funding": 0.0,
            "net": 0.0, "net_complete": True, "trades": 0, "wins": 0,
        })
        for event in events:
            dt = event_dt(event)
            key = event_key(event, dt) if dt else None
            if key is None:
                continue
            bucket = buckets[key]
            bucket["gross"] += float(event.get("gross", 0) or 0)
            bucket["commission"] += float(event.get("commission", 0) or 0)
            bucket["funding"] += float(event.get("funding", 0) or 0)
            if bool(event.get("net_complete", True)):
                bucket["net"] += float(event.get("net", 0) or 0)
            else:
                bucket["net_complete"] = False
        for cycle in outcomes:
            dt = cycle_dt(cycle)
            key = cycle_key(cycle, dt) if dt else None
            if key is None:
                continue
            buckets[key]["trades"] += 1
            buckets[key]["wins"] += 1 if float(cycle.get("net_pnl", 0)) > 0 else 0
        result = []
        for key in keys(buckets):
            value = buckets[key]
            result.append({
                "key": key,
                "pnl": round(value["net"], 2) if value["net_complete"] else None,
                "gross": round(value["gross"], 2),
                "commission": round(value["commission"], 2),
                "funding": round(value["funding"], 2),
                "net_complete": value["net_complete"],
                "trades": value["trades"],
                "wins": value["wins"],
            })
        return result

    daily = build_stats(
        lambda _event, dt: dt.strftime("%Y-%m-%d"),
        lambda _cycle, dt: dt.strftime("%Y-%m-%d"),
        lambda buckets: sorted(buckets.keys(), reverse=True),
    )
    today_str = datetime.now().strftime("%Y-%m-%d")
    yesterday_str = (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d")
    for item in daily:
        key = item.pop("key")
        item["label"] = (
            "Hôm nay" if key == today_str else "Hôm qua" if key == yesterday_str
            else datetime.strptime(key, "%Y-%m-%d").strftime("%d/%m/%y")
        )

    weekly = build_stats(
        lambda _event, dt: dt.strftime("%G-W%V"),
        lambda _cycle, dt: dt.strftime("%G-W%V"),
        lambda buckets: sorted(buckets.keys())[-8:],
    )
    current_week = datetime.now().strftime("%G-W%V")
    for item in weekly:
        key = item.pop("key")
        item["label"] = "Tuần này" if key == current_week else f"T{key.split('W')[1]}/{key.split('-')[0][2:]}"

    monthly = build_stats(
        lambda _event, dt: dt.strftime("%Y-%m"),
        lambda _cycle, dt: dt.strftime("%Y-%m"),
        lambda buckets: sorted(buckets.keys())[-6:],
    )
    current_month = datetime.now().strftime("%Y-%m")
    for item in monthly:
        key = item.pop("key")
        year, month = key.split("-")
        item["label"] = "Tháng này" if key == current_month else f"T{int(month)}/{year[2:]}"

    by_coin = build_stats(
        lambda event, _dt: str(event.get("symbol") or "???"),
        lambda cycle, _dt: str(cycle.get("symbol") or "???"),
        lambda buckets: sorted(
            buckets.keys(),
            key=lambda key: buckets[key]["net"] if buckets[key]["net_complete"] else float("-inf"),
            reverse=True,
        ),
    )
    for item in by_coin:
        item["label"] = item.pop("key").replace("USDT", "")

    totals = _financial_totals(financial, events, outcomes)
    return jsonify({
        "daily": daily, "weekly": weekly, "monthly": monthly, "by_coin": by_coin,
        "period_net": totals["period_net_pnl"],
        "gross": totals["gross"],
        "commission": totals["commission"],
        "funding": totals["funding"],
        "net_complete": totals["net_complete"],
        "commission_complete": totals["commission_complete"],
        "incomplete_cycles": totals["incomplete_cycles"],
        "financial_warnings": financial.get("financial_warnings", []),
        "source": financial.get("source", "legacy"),
        "synced_at": financial.get("synced_at", ""),
        "stale": bool(financial.get("stale", True)),
        "errors": financial.get("errors", []),
        "trade_count": totals["closed_cycles"],
    })


@app.route("/api/equity_curve", methods=["GET"])
def api_equity_curve():
    """Build an explicitly forced wallet reconstruction from financial events."""
    from datetime import datetime

    range_param = request.args.get("range", "30d")
    range_days = {"1d": 1, "7d": 7, "30d": 30, "90d": 90}
    now_ms = int(time.time() * 1000)
    cutoff_ms = now_ms - range_days[range_param] * 86_400_000 if range_param in range_days else None

    with _lock:
        tlog = list(_state.get("trade_log", []))
        state_snapshot = dict(_state)
    financial = _financial_snapshot(tlog, state_snapshot)
    financial_events = [
        event for event in _financial_events(financial)
        if cutoff_ms is None or int(event.get("time_ms", 0) or 0) >= cutoff_ms
    ]
    transfers = [
        event for event in financial.get("transfers", [])
        if cutoff_ms is None or int(event.get("time_ms", 0) or 0) >= cutoff_ms
    ]
    outcomes = [
        cycle for cycle in _complete_closed_cycles(financial)
        if cutoff_ms is None or int(cycle.get("closed_at_ms", 0) or 0) >= cutoff_ms
    ]
    totals = _financial_totals(financial, financial_events, outcomes)
    period_net = totals["period_net_pnl"]
    selected_transfer_totals = _transfer_totals(transfers)
    transfer_total = selected_transfer_totals["transfer"]
    current_wallet = float(financial.get("account", {}).get("wallet_balance", 0) or 0)

    common = {
        "period_net": round(period_net, 8) if period_net is not None else None,
        "change_usd": round(period_net, 8) if period_net is not None else None,
        "transfer": round(transfer_total, 8) if transfer_total is not None else None,
        "transfer_complete": selected_transfer_totals["transfer_complete"],
        "unsupported_transfer_assets": selected_transfer_totals["unsupported_transfer_assets"],
        "gross": round(totals["gross"], 8),
        "commission": round(totals["commission"], 8),
        "funding": round(totals["funding"], 8),
        "net_complete": totals["net_complete"],
        "commission_complete": totals["commission_complete"],
        "trade_count": len(outcomes),
        "incomplete_cycles": totals["incomplete_cycles"],
        "source": financial.get("source", "legacy"),
        "synced_at": financial.get("synced_at", ""),
        "stale": bool(financial.get("stale", True)),
        "reconstructed": True,
        "estimated": True,
        "forced_reconstruction": True,
        "reconstruction_method": "backsolved_from_current_wallet",
        "independent_reconciliation": False,
        "reconciles_to_wallet": False,
        "financial_warnings": financial.get("financial_warnings", []),
    }
    if period_net is None or transfer_total is None:
        return jsonify({
            **common,
            "points": [], "point_count": 0,
            "start_balance": None, "end_balance": round(current_wallet, 2),
            "change_pct": None, "wallet_change": None,
        })

    start_wallet = current_wallet - period_net - transfer_total
    event_times = [int(event.get("time_ms", 0) or 0) for event in financial_events + transfers]
    start_time_ms = cutoff_ms if cutoff_ms is not None else (
        int(financial.get("window_start_ms", 0) or 0) or (min(event_times) if event_times else now_ms)
    )
    replay_events = [{
        "time_ms": int(event.get("time_ms", 0) or 0),
        "pnl": float(event.get("net", 0) or 0),
        "symbol": str(event.get("symbol", "")).replace("USDT", ""),
        "side": "",
        "event_type": str(event.get("event_type", "financial")),
        "event_id": str(event.get("event_id", "")),
    } for event in financial_events]
    replay_events.extend({
        "time_ms": int(event.get("time_ms", 0) or 0),
        "pnl": float(event.get("amount", 0) or 0),
        "symbol": "TRANSFER", "side": "", "event_type": "transfer",
        "event_id": str(event.get("event_id", "")),
    } for event in transfers)
    replay_events.sort(key=lambda item: (item["time_ms"], item["event_type"], item["event_id"]))

    running = start_wallet
    points = [{
        "time": datetime.fromtimestamp(start_time_ms / 1000).strftime("%Y-%m-%d %H:%M:%S"),
        "balance": round(start_wallet, 2), "pnl": 0.0, "symbol": "", "side": "",
        "pnl_pct": 0.0, "event_type": "forced_start",
    }]
    for event in replay_events:
        running += event["pnl"]
        points.append({
            "time": datetime.fromtimestamp(event["time_ms"] / 1000).strftime("%Y-%m-%d %H:%M:%S"),
            "balance": round(running, 2), "pnl": round(event["pnl"], 8),
            "symbol": event["symbol"], "side": event["side"], "pnl_pct": 0.0,
            "event_type": event["event_type"],
        })
    points.append({
        "time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "balance": round(current_wallet, 2), "pnl": 0.0, "symbol": "", "side": "",
        "pnl_pct": 0.0, "event_type": "current_wallet_anchor",
    })
    change_pct = period_net / start_wallet * 100 if start_wallet > 0 else 0.0
    return jsonify({
        **common,
        "points": points,
        "start_balance": round(start_wallet, 2),
        "end_balance": round(current_wallet, 2),
        "change_pct": round(change_pct, 2),
        "wallet_change": round(period_net + transfer_total, 8),
        "point_count": len(points),
    })


@app.route("/api/clear_trade_history", methods=["POST"])
def api_clear_trade_history():
    """Xoá toàn bộ trade log (closed trades). Open positions không bị ảnh hưởng."""
    try:
        with _lock:
            tlog = _state.get("trade_log", [])
            _state["trade_log"] = [t for t in tlog if t.get("status") != "CLOSED"]
        try:
            from trade_history import save_history
            with _lock:
                save_history(_state["trade_log"])
        except Exception:
            pass
        logger.info("[Dashboard] Trade history cleared by user")
        return jsonify({"ok": True, "msg": "Đã xoá lịch sử lệnh"})
    except Exception as e:
        return jsonify({"ok": False, "msg": str(e)})


# ── TradingAgents AI Analysis endpoints ──────────────────────────────────────
import threading as _threading
import time as _time

_ta_state = {
    "running": False,
    "step": "",
    "elapsed_sec": 0,
    "last_result": None,
    "start_ts": 0,
    "agent_log": [],   # list các bước đã qua
}
_ta_lock = _threading.Lock()


def _ta_run_analysis(ticker: str, date: str, analysts: list, multi_provider: dict):
    """Run TradingAgents analysis in background thread."""
    import sys, os

    # Point Python to TradingAgents-main sibling directory
    ta_path = os.path.abspath(
        os.path.join(os.path.dirname(__file__), "..", "..", "TradingAgents-main")
    )
    if ta_path not in sys.path:
        sys.path.insert(0, ta_path)

    # Load .env từ TradingAgents-main (chứa API keys)
    env_file = os.path.join(ta_path, ".env")
    if os.path.exists(env_file):
        with open(env_file) as _f:
            for _line in _f:
                _line = _line.strip()
                if _line and not _line.startswith("#") and "=" in _line:
                    _k, _v = _line.split("=", 1)
                    if _v.strip():
                        os.environ[_k.strip()] = _v.strip()

    # Kiểm tra API keys cho tất cả provider được dùng
    _api_key_map = {
        "openrouter": "OPENROUTER_API_KEY",
        "groq":       "GROQ_API_KEY",
        "deepseek":   "DEEPSEEK_API_KEY",
        "google":     "GOOGLE_API_KEY",
        "openai":     "OPENAI_API_KEY",
        "anthropic":  "ANTHROPIC_API_KEY",
    }
    seen_providers = set()
    for slot_name, slot_cfg in multi_provider.items():
        prov = slot_cfg.get("provider", "")
        if prov and prov not in seen_providers:
            seen_providers.add(prov)
            env_key = _api_key_map.get(prov)
            if env_key and not os.environ.get(env_key):
                raise ValueError(
                    f"Thiếu API key cho slot '{slot_name}' provider '{prov}'. "
                    f"Hãy điền {env_key} vào TradingAgents-main/.env"
                )

    def _set_step(msg):
        with _ta_lock:
            elapsed = int(_time.time() - _ta_state["start_ts"])
            _ta_state["step"] = f"{msg} ({elapsed}s)"
            _ta_state["elapsed_sec"] = elapsed
            _ta_state["agent_log"].append(f"[{elapsed:>4}s] {msg}")
            logger.info("[TradingAgents] %s (%ds)", msg, elapsed)

    try:
        slot_summary = " | ".join(
            f"{k}: {v['provider']}/{v['model']}" for k, v in multi_provider.items()
        )
        _set_step(f"Khởi tạo multi-provider LLMs")
        logger.info("[TradingAgents] Multi-provider: %s", slot_summary)

        from tradingagents.graph import TradingAgentsGraph
        from tradingagents.default_config import DEFAULT_CONFIG
        from langchain_core.callbacks import BaseCallbackHandler

        # Callback để track từng agent node đang chạy
        class _StepTracker(BaseCallbackHandler):
            _AGENT_LABELS = {
                "market":       "📈 Market Analyst",
                "social":       "💬 Social Analyst",
                "news":         "📰 News Analyst",
                "fundamentals": "📊 Fundamentals Analyst",
                "Bull":         "🐂 Bull Researcher",
                "Bear":         "🐻 Bear Researcher",
                "Research":     "🧠 Research Manager",
                "Trader":       "💹 Trader",
                "Aggressive":   "⚡ Risk (Aggressive)",
                "Conservative": "🛡️ Risk (Conservative)",
                "Neutral":      "⚖️ Risk (Neutral)",
                "Portfolio":    "📋 Portfolio Manager",
            }
            def on_chat_model_start(self, serialized, messages, **kwargs):
                # Đoán agent từ messages nếu có thể
                pass
            def on_llm_start(self, serialized, prompts, **kwargs):
                name = (serialized or {}).get("name", "")
                label = next((v for k, v in self._AGENT_LABELS.items() if k.lower() in name.lower()), f"🤖 {name}" if name else "🤖 LLM call")
                _set_step(label)

        tracker = _StepTracker()

        # Dùng analyst slot làm primary provider để backward compat
        analyst_cfg    = multi_provider.get("analyst",    {})
        researcher_cfg = multi_provider.get("researcher", {})
        manager_cfg    = multi_provider.get("manager",    {})

        primary_provider = analyst_cfg.get("provider", "deepseek")
        primary_quick    = analyst_cfg.get("model", "deepseek-v4-flash")
        primary_deep     = manager_cfg.get("model", primary_quick)

        config = DEFAULT_CONFIG.copy()
        config.update({
            "llm_provider":   primary_provider,
            "quick_think_llm": primary_quick,
            "deep_think_llm":  primary_deep,
            "max_debate_rounds": 1,
            "max_risk_discuss_rounds": 1,
            # Multi-provider slots — mỗi slot là 1 chain fallback
            # Thứ tự: provider được chọn trước, sau đó tự fallback sang provider kia
            "multi_provider": {
                "analyst": {
                    "chain": [
                        {"provider": analyst_cfg["provider"],    "model": analyst_cfg["model"]},
                        {"provider": researcher_cfg["provider"], "model": researcher_cfg["model"]},
                        {"provider": manager_cfg["provider"],    "model": manager_cfg["model"]},
                    ]
                },
                "researcher": {
                    "chain": [
                        {"provider": researcher_cfg["provider"], "model": researcher_cfg["model"]},
                        {"provider": manager_cfg["provider"],    "model": manager_cfg["model"]},
                        {"provider": analyst_cfg["provider"],    "model": analyst_cfg["model"]},
                    ]
                },
                "manager": {
                    "chain": [
                        {"provider": manager_cfg["provider"],    "model": manager_cfg["model"]},
                        {"provider": analyst_cfg["provider"],    "model": analyst_cfg["model"]},
                        {"provider": researcher_cfg["provider"], "model": researcher_cfg["model"]},
                    ]
                },
            },
        })

        ta = TradingAgentsGraph(
            selected_analysts=analysts,
            debug=False,
            config=config,
            callbacks=[tracker],
        )

        _set_step(f"Đang phân tích {ticker} ({', '.join(analysts)})...")
        _, decision = ta.propagate(ticker, date)

        # ── Parse kết quả từ decision string ─────────────────────────────────
        result = {
            "ticker": ticker,
            "date": date,
            "analysts": analysts,
            "raw": decision,
            "rating": None,
            "entry_price": None,
            "stop_loss": None,
            "price_target": None,
            "position_sizing": None,
            "executive_summary": None,
            "investment_thesis": None,
            "time_horizon": None,
        }

        import re

        def _extract(pattern, text, cast=None):
            m = re.search(pattern, text, re.IGNORECASE | re.DOTALL)
            if not m:
                return None
            val = m.group(1).strip()
            if cast:
                try:
                    return cast(val.replace(",", "").replace("$", ""))
                except Exception:
                    return None
            return val

        result["rating"]            = _extract(r"\*\*Rating\*\*[:\s]+([^\n]+)", decision)
        result["entry_price"]       = _extract(r"\*\*Entry Price\*\*[:\s]+\$?([\d,\.]+)", decision, float)
        result["stop_loss"]         = _extract(r"\*\*Stop Loss\*\*[:\s]+\$?([\d,\.]+)", decision, float)
        result["price_target"]      = _extract(r"\*\*Price Target\*\*[:\s]+\$?([\d,\.]+)", decision, float)
        result["position_sizing"]   = _extract(r"\*\*Position Sizing\*\*[:\s]+([^\n]+)", decision)
        result["time_horizon"]      = _extract(r"\*\*Time Horizon\*\*[:\s]+([^\n]+)", decision)
        result["executive_summary"] = _extract(r"\*\*Executive Summary\*\*[:\s]+(.+?)(?=\n\*\*|\Z)", decision)
        result["investment_thesis"] = _extract(r"\*\*Investment Thesis\*\*[:\s]+(.+?)(?=\n\*\*|\Z)", decision)

        # Fallback: tìm FINAL TRANSACTION PROPOSAL nếu không có Rating
        if not result["rating"]:
            m2 = re.search(r"FINAL TRANSACTION PROPOSAL.*?\*\*(BUY|SELL|HOLD)\*\*", decision, re.IGNORECASE)
            if m2:
                result["rating"] = m2.group(1).capitalize()

        with _ta_lock:
            _ta_state["last_result"] = result
            _ta_state["running"] = False
            _ta_state["step"] = "Hoàn thành"
            _ta_state["elapsed_sec"] = int(_time.time() - _ta_state["start_ts"])

        logger.info("[TradingAgents] Analysis done: %s %s → %s", ticker, date, result.get("rating"))

    except Exception as e:
        logger.error("[TradingAgents] Error: %s", e, exc_info=True)
        with _ta_lock:
            _ta_state["last_result"] = {"error": str(e)[:400], "ticker": ticker, "date": date}
            _ta_state["running"] = False
            _ta_state["step"] = f"Lỗi: {str(e)[:200]}"


@app.route("/api/ta/analyze", methods=["POST"])
@require_auth
def api_ta_analyze():
    """Kick off TradingAgents analysis for a ticker."""
    data = request.get_json() or {}
    ticker   = data.get("ticker", "BTC-USD").strip().upper()
    date     = data.get("date", "") or __import__("datetime").date.today().isoformat()
    analysts = data.get("analysts", ["market", "news", "social"])
    if not isinstance(analysts, list) or not analysts:
        analysts = ["market", "news", "social"]
    valid_analysts = {"market", "news", "social", "fundamentals"}
    analysts = [a for a in analysts if a in valid_analysts] or ["market", "news"]

    # Multi-provider slots — fallback về defaults nếu không truyền
    raw_mp = data.get("multi_provider") or {}
    _default_slots = {
        "analyst":    {"provider": "google", "model": "gemini-3.6-flash"},
        "researcher": {"provider": "google", "model": "gemini-3.6-flash"},
        "manager":    {"provider": "google", "model": "gemini-3.6-flash"},
    }
    multi_provider = {}
    for slot, default in _default_slots.items():
        slot_data = raw_mp.get(slot) or {}
        multi_provider[slot] = {
            "provider": (slot_data.get("provider") or default["provider"]).strip(),
            "model":    (slot_data.get("model")    or default["model"]).strip(),
        }

    with _ta_lock:
        if _ta_state["running"]:
            return jsonify({"ok": False, "msg": "Đang chạy phân tích, vui lòng đợi..."})
        _ta_state["running"] = True
        _ta_state["step"] = "Đang khởi động..."
        _ta_state["elapsed_sec"] = 0
        _ta_state["start_ts"] = _time.time()
        _ta_state["agent_log"] = []

    t = _threading.Thread(
        target=_ta_run_analysis,
        args=(ticker, date, analysts, multi_provider),
        daemon=True,
    )
    t.start()
    return jsonify({"ok": True, "msg": f"Bắt đầu phân tích {ticker} ({date})..."})


@app.route("/api/trade_history_file", methods=["GET"])
@require_auth
def api_trade_history_file():
    """Đọc trực tiếp file trade_history.json từ disk."""
    try:
        from trade_history import HISTORY_FILE
        import json
        if os.path.exists(HISTORY_FILE):
            with open(HISTORY_FILE, 'r') as f:
                history = json.load(f)
            return jsonify({
                "ok": True,
                "count": len(history),
                "trades": history,
                "file": HISTORY_FILE
            })
        else:
            return jsonify({"ok": False, "msg": "File không tồn tại", "file": HISTORY_FILE})
    except Exception as e:
        return jsonify({"ok": False, "msg": str(e)})


@app.route("/api/ta/status", methods=["GET"])
@require_auth
def api_ta_status():
    """Return current TradingAgents run status + last result."""
    with _ta_lock:
        return jsonify({
            "running":     _ta_state["running"],
            "step":        _ta_state["step"],
            "elapsed_sec": _ta_state["elapsed_sec"],
            "last_result": _ta_state["last_result"],
            "agent_log":   _ta_state["agent_log"][-8:],  # 8 bước gần nhất
        })


# ── Pro dashboard (/pro) + Strategy Lab API ─────────────────────────────────
from pro_dashboard import register as _register_pro_dashboard
_register_pro_dashboard(app)
