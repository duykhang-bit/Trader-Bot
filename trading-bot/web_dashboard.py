# ============================================================
# WEB DASHBOARD — Real-time Trading Bot Dashboard
# http://localhost:5555
# Features: Start/Stop, Add/Remove coins, Manual order
# ============================================================
import os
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


# Legacy HTML_TEMPLATE removed 2026-12-11: the single UI lives in pro_dashboard.py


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
        "exit_policies": {
            sym: __import__("exit_controls").get_policy(sym) for sym in watchlist
        },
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
        "autopilot": _get_autopilot_safe(),
        "autopilot_v2": _get_autopilot_safe("_autopilot_v2_service"),
        "autopilot_bab": _get_autopilot_safe("_autopilot_bab_service"),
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
    result = service.update_settings(d.get("margin_usdt"), d.get("max_leverage"), d.get("sl_pct"), d.get("max_copies"), d.get("auto_exit_enabled"))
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


def _autopilot_service(key="_autopilot_service"):
    with _lock:
        return _state.get(key) if _state else None
def _get_autopilot_safe(key="_autopilot_service"):
    try:
        service = _autopilot_service(key)
        if service is None:
            return {"available": False}
        snap = service.snapshot()
        snap["available"] = True
        # Lời/lỗ đã chốt theo ngày & tháng (giờ VN, UTC+7), tính trên toàn bộ lịch sử
        days, months = {}, {}
        for c in snap.get("closed", []):
            t = datetime.utcfromtimestamp(float(c.get("closed_at") or 0) + 7 * 3600)
            for bucket, key in ((days, t.strftime("%Y-%m-%d")), (months, t.strftime("%Y-%m"))):
                row = bucket.setdefault(key, {"key": key, "pnl": 0.0, "trades": 0, "wins": 0})
                row["pnl"] += float(c.get("pnl") or 0)
                row["trades"] += 1
                row["wins"] += 1 if float(c.get("pnl") or 0) > 0 else 0
        snap["by_day"] = [dict(r, pnl=round(r["pnl"], 2)) for r in sorted(days.values(), key=lambda r: r["key"], reverse=True)[:14]]
        snap["by_month"] = [dict(r, pnl=round(r["pnl"], 2)) for r in sorted(months.values(), key=lambda r: r["key"], reverse=True)[:12]]
        # Lịch sử dài chỉ cần phần cuối cho UI (poll 5s)
        snap["closed"] = snap.get("closed", [])[-50:]
        snap["events"] = snap.get("events", [])[-40:]
        snap["equity"] = snap.get("equity", [])[-300:]
        return snap
    except Exception as exc:
        return {"available": False, "error": str(exc)}
@app.route("/api/autopilot/config", methods=["POST"])
@require_auth
def api_autopilot_config():
    service = _autopilot_service()
    if service is None:
        return jsonify({"ok": False, "error": "AutoPilot chưa khởi động"}), 503
    d = request.get_json() or {}
    try:
        result = service.set_config(
            enabled=(bool(d["enabled"]) if "enabled" in d else None),
            mode=(str(d["mode"]).upper() if d.get("mode") else None),
            real_capital=d.get("real_capital"),
            paper_capital=d.get("paper_capital"),
            leverage=d.get("leverage"),
            confirm=bool(d.get("confirm")),
        )
    except (TypeError, ValueError) as exc:
        result = {"ok": False, "error": f"Dữ liệu không hợp lệ: {exc}"}
    return jsonify(result), (200 if result.get("ok") else 400)
@app.route("/api/autopilot-v2/config", methods=["POST"])
@require_auth
def api_autopilot_v2_config():
    service = _autopilot_service("_autopilot_v2_service")
    if service is None:
        return jsonify({"ok": False, "error": "AutoPilot v2 chưa khởi động"}), 503
    d = request.get_json() or {}
    try:
        result = service.set_config(
            enabled=(bool(d["enabled"]) if "enabled" in d else None),
            mode=(str(d["mode"]).upper() if d.get("mode") else None),
            real_capital=d.get("real_capital"),
            paper_capital=d.get("paper_capital"),
            risk_pct=d.get("risk_pct"),
            pyramid=(bool(d["pyramid"]) if "pyramid" in d else None),
            leverage=d.get("leverage"),
            min_lot=(bool(d["min_lot"]) if "min_lot" in d else None),
            confirm=bool(d.get("confirm")),
        )
    except (TypeError, ValueError) as exc:
        result = {"ok": False, "error": f"Dữ liệu không hợp lệ: {exc}"}
    return jsonify(result), (200 if result.get("ok") else 400)
@app.route("/api/autopilot-bab/config", methods=["POST"])
@require_auth
def api_autopilot_bab_config():
    def bad(text, code=400):
        return jsonify({"ok": False, "error": text, "msg": text}), code
    service = _autopilot_service("_autopilot_bab_service")
    if service is None:
        return bad("BAB chưa khởi động", 503)
    d = request.get_json(silent=True)
    if not isinstance(d, dict):
        return bad("Dữ liệu không hợp lệ")
    if "enabled" in d and not isinstance(d["enabled"], bool):
        return bad("enabled phải là true/false")
    if "bab_pct" in d and (isinstance(d["bab_pct"], bool) or not isinstance(d["bab_pct"], (int, float))):
        return bad("% vốn phải là số")
    if "leverage" in d and (isinstance(d["leverage"], bool) or not isinstance(d["leverage"], (int, float))):
        return bad("Đòn bẩy phải là số")
    result = service.set_config(enabled=d.get("enabled"), bab_pct=d.get("bab_pct"),
                                leverage=d.get("leverage"), confirm=d.get("confirm") is True)
    return jsonify(result), (200 if result.get("ok") else 400)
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


def _order_reduce_only(order):
    value = order.get("reduceOnly", False)
    return value.lower() == "true" if isinstance(value, str) else bool(value)


def _orders_payload(value):
    if isinstance(value, list):
        return value
    if isinstance(value, dict) and isinstance(value.get("orders"), list):
        return value["orders"]
    return []


def _prepare_tp_only_activation(symbol):
    """Reconcile a live position before persisting TP-only policy."""
    if _exchange is None:
        return {"ok": False, "flat": False, "placed": False, "cancelled": 0,
                "error": "Exchange state is unavailable; retry when connected"}
    with _lock:
        classic_grid = symbol in _state.get("grids", {})
    if classic_grid:
        return {
            "ok": False, "flat": False, "placed": False, "cancelled": 0,
            "error": "Active classic Grid is incompatible with TP-only mode",
        }
    positions = _exchange._get(
        "/fapi/v2/positionRisk", {"symbol": symbol}, signed=True
    )
    if isinstance(positions, dict):
        positions = [positions]
    position = next((row for row in positions or [] if row.get("symbol") == symbol), None)
    amount = float((position or {}).get("positionAmt") or 0)
    if amount == 0:
        with _lock:
            managed_entries = {
                str(key): dict(value)
                for key, value in _state.get("pending_smart_orders", {}).items()
                if isinstance(value, dict)
            }
            active_grid = symbol in set(_state.get("grid_copy_symbols", set()))
            grid_service = _state.get("_grid_copy_service")
        if grid_service is not None:
            try:
                active_grid = active_grid or symbol in grid_service.active_symbols()
            except Exception:
                return {
                    "ok": False, "flat": True, "placed": False, "cancelled": 0,
                    "error": "Grid Copy state is unavailable; stop the grid before enabling TP-only",
                }
        from exit_controls import reconcile_flat_tp_only_exits
        return reconcile_flat_tp_only_exits(
            _exchange, symbol, managed_entries=managed_entries,
            active_grid=active_grid,
        )
    side = "LONG" if amount > 0 else "SHORT"
    close_side = "SELL" if amount > 0 else "BUY"
    quantity = abs(amount)
    regular = _orders_payload(_exchange._get(
        "/fapi/v1/openOrders", {"symbol": symbol}, signed=True
    ))
    algos = _orders_payload(_exchange._get(
        "/fapi/v1/openAlgoOrders", signed=True
    ))
    tp_price = 0.0
    with _lock:
        trade = next((row for row in reversed(_state.get("trade_log", []))
                      if row.get("symbol") == symbol
                      and row.get("status") == "OPEN"
                      and str(row.get("side") or "").upper() == side
                      and float(row.get("tp") or 0) > 0), None)
    if trade is not None:
        tp_price = float(trade["tp"])
    if tp_price <= 0:
        for order in regular + algos:
            order_type = str(order.get("type") or order.get("orderType") or "").upper()
            order_qty = float(order.get("origQty", order.get(
                "quantity", order.get("qty", 0)
            )) or 0)
            order_side = str(order.get("side") or "").upper()
            if (order.get("symbol") == symbol and _order_reduce_only(order)
                    and "TAKE_PROFIT" in order_type
                    and abs(order_qty - quantity) <= max(1e-12, quantity * 1e-8)
                    and order_side in ("", close_side)):
                tp_price = float(order.get(
                    "triggerPrice", order.get("stopPrice", 0)
                ) or 0)
                if tp_price > 0:
                    break
    if tp_price <= 0:
        return {"ok": False, "flat": False, "error": (
            "Open position has no configured full-quantity final TP"
        )}
    from exit_controls import reconcile_tp_only_exits
    return reconcile_tp_only_exits(
        _exchange, symbol, side, quantity, tp_price
    )


def _apply_tp_only_policy(symbol, enabled):
    """Serialize reconciliation and durable policy publication per symbol."""
    from exit_controls import set_tp_only_exit, symbol_close_lock
    with symbol_close_lock(symbol):
        reconciled = _prepare_tp_only_activation(symbol) if enabled else None
        if enabled and not reconciled.get("ok"):
            return None, reconciled
        return set_tp_only_exit(symbol, enabled), reconciled


@app.route("/api/coins/add", methods=["POST"])
def api_add_coin():
    """Add coin to watchlist + save to config.py."""
    data = request.get_json() or {}
    symbol = data.get("symbol", "").upper().strip()
    if not symbol or not symbol.endswith("USDT"):
        return jsonify({"ok": False, "msg": "Symbol must end with USDT"})
    tp_only = data.get("tp_only_exit", False)
    if not isinstance(tp_only, bool):
        return jsonify({"ok": False, "msg": "tp_only_exit must be boolean"}), 400
    # Reject duplicates before any exchange query, cancellation, or replacement.
    with _lock:
        if symbol in _state.get("_watchlist", []):
            return jsonify({"ok": False, "msg": f"{symbol} already in watchlist"})
    try:
        policy, reconciled = _apply_tp_only_policy(symbol, tp_only)
    except Exception as exc:
        logger.warning(f"[ExitControls] add activation {symbol}: {exc}")
        reconciled = {"ok": False, "error": str(exc)[:160]}
        policy = None
    if policy is None:
        return jsonify({
            "ok": False,
            "msg": reconciled.get("error") or "Final TP reconciliation failed",
            "reconciled": reconciled,
        }), 409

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

    # Save the watchlist after the exit policy is durable.
    _save_coins_to_config(wl)

    logger.info(f"Coin added: {symbol} tp_only_exit={tp_only}")
    return jsonify({"ok": True, "msg": f"Added {symbol}",
                    "tp_only_exit": tp_only})


@app.route("/api/coins/exit-policy", methods=["POST"])
def api_coin_exit_policy():
    """Update TP-only mode for an existing watchlist symbol."""
    data = request.get_json() or {}
    symbol = str(data.get("symbol") or "").strip().upper()
    enabled = data.get("tp_only_exit")
    if not symbol or not symbol.endswith("USDT"):
        return jsonify({"ok": False, "msg": "Symbol must end with USDT"}), 400
    if not isinstance(enabled, bool):
        return jsonify({"ok": False, "msg": "tp_only_exit must be boolean"}), 400
    with _lock:
        if symbol not in _state.get("_watchlist", []):
            return jsonify({"ok": False, "msg": f"{symbol} not in watchlist"}), 404
    from exit_controls import get_policy
    previous = get_policy(symbol)
    try:
        policy, reconciled = _apply_tp_only_policy(symbol, enabled)
    except Exception as exc:
        logger.warning(f"[ExitControls] activation {symbol}: {exc}")
        policy = None
        reconciled = {"ok": False, "error": str(exc)[:160]}
    if policy is None:
        return jsonify({
            "ok": False, "symbol": symbol, **previous,
            "msg": reconciled.get("error") or "Final TP reconciliation failed",
            "reconciled": reconciled,
        }), 409
    warning = (
        "TP-only: bot SL, liquidation protection, max-loss, strategy exits, "
        "partial TP, trailing and profit protection are disabled. Manual and "
        "exchange/liquidation closes remain possible."
    ) if enabled else "Normal bot exits restored."
    return jsonify({"ok": True, "symbol": symbol, **policy,
                    "warning": warning, "reconciled": reconciled})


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
    from exit_controls import is_tp_only, symbol_close_lock
    if is_tp_only(symbol):
        return jsonify({
            "ok": False,
            "msg": f"{symbol} is TP-only; Quick Trade cannot guarantee its final TP",
        }), 409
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
        # Ký quỹ không được vượt tiền khả dụng (coin không cho đủ đòn bẩy → lệnh nhỏ lại)
        available = float(_exchange.get_account_balance() or 0)
        shrunk = target_usdt > available * 0.95
        if shrunk:
            target_usdt = available * 0.95
        qty, _ = calc_qty_precise(_exchange, symbol, target_usdt, leverage, price)
        if qty * price < 5.0:
            return jsonify({"ok": False, "msg": f"Không đủ tiền: khả dụng ${available:.2f}, {symbol} chỉ cho {leverage}x "
                                                 f"→ lệnh ${qty*price:.2f} < $5 tối thiểu của sàn"})

        order_side = "BUY" if side == "LONG" else "SELL"
        with symbol_close_lock(symbol):
            if is_tp_only(symbol):
                return jsonify({
                    "ok": False,
                    "msg": f"{symbol} became TP-only before Quick Trade submission",
                }), 409
            _exchange.place_market_order(symbol, order_side, qty)
        # Trả lời web ngay khi lệnh đã khớp; SL/TP + nhật ký + Telegram chạy nền
        # (lấy nến 15m + đặt 2 lệnh mất 1–3s). AutoSLTP vẫn bắt lệnh nếu SL nền lỗi.
        def _qt_after(symbol=symbol, side=side, qty=qty, price=price, leverage=leverage):
            try:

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
                if shrunk:
                    msg += f" (thu nhỏ cho vừa khả dụng ${available:.2f})"
                logger.info(f"[QuickTrade] {msg}")
                try:
                    _noti = _state.get("_notifier") if _state else None
                    if _noti:
                        _noti.telegram.send(f"⚡ <b>QUICK {side}</b>\n🪙 {symbol} @ ${price:,.6g}\n📦 qty={qty} {leverage}x")
                except: pass
            except Exception as _bg:
                logger.error(f"[QuickTrade] {symbol} {side} SL/TP nền lỗi: {_bg}")
        msg = f"{'🔴' if side=='SHORT' else '🟢'} {side} {symbol} @ ${price:.6g} qty={qty} lev={leverage}x"
        if shrunk:
            msg += f" (thu nhỏ cho vừa khả dụng ${available:.2f})"
        threading.Thread(target=_qt_after, name=f"quicktrade-{symbol}", daemon=True).start()
        return jsonify({"ok": True, "msg": msg + " · đang đặt SL/TP"})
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
                symbol, close_side, batch, reduce_only=True,
                source="manual_web", reason="Explicit dashboard close",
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
    if max_positions is not None and 1 <= int(max_positions) <= 50:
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
            _config.PROFIT_LOCK_HIGH_PCT = max(5.0, float(data["high_pct"]))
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
            _cfg.MAX_OPEN_POSITIONS        = max(1, min(50, int(data["max_open_positions"])))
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
        if "tier4_trail_dist_pct"  in data: _cfg.PP_TIER4_TRAIL_DIST_PCT    = max(0.05,min(3.0,  float(data["tier4_trail_dist_pct"])))
        if "tier5_trigger_pct"     in data: _cfg.PP_TIER5_TRIGGER_PCT       = max(0.5, min(30.0, float(data["tier5_trigger_pct"])))
        if "tier5_timer_secs"      in data: _cfg.PP_TIER5_TIMER_SECS        = max(1,   min(30,   int(data["tier5_timer_secs"])))
        if "tier5_trail_dist_pct"  in data: _cfg.PP_TIER5_TRAIL_DIST_PCT    = max(0.05,min(3.0,  float(data["tier5_trail_dist_pct"])))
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
