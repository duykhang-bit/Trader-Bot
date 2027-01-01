# ============================================================
# MULTI-COIN TRADING BOT — Dashboard + Auto Trade
# ============================================================
import atexit
import hashlib
import time, logging, os, sys, threading

# Đảm bảo thư mục chứa bot.py luôn có trong sys.path
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import requests as _req
import pandas as pd
from datetime import datetime

# ── SINGLE INSTANCE LOCK — chỉ cho phép 1 bot chạy ──
_LOCK_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".bot.lock")
_lock_fp = None


def _release_single_instance():
    """Idempotently release the process lock without unlinking its inode."""
    global _lock_fp
    lock_fp, _lock_fp = _lock_fp, None
    if lock_fp is None or lock_fp.closed:
        return
    try:
        if sys.platform == "win32":
            import msvcrt
            lock_fp.seek(0)
            msvcrt.locking(lock_fp.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(lock_fp, fcntl.LOCK_UN)
    except (IOError, OSError):
        pass
    finally:
        lock_fp.close()


def _check_single_instance():
    global _lock_fp
    if sys.platform == "win32":
        # Windows: dùng msvcrt thay fcntl
        import msvcrt
        _lock_fp = open(_LOCK_FILE, 'w')
        try:
            msvcrt.locking(_lock_fp.fileno(), msvcrt.LK_NBLCK, 1)
            _lock_fp.write(str(os.getpid()))
            _lock_fp.flush()
        except OSError:
            _lock_fp.close()
            _lock_fp = None
            print("⚠️ Bot đã đang chạy (instance khác). Thoát.")
            sys.exit(0)
    else:
        # Linux/macOS: dùng fcntl
        import fcntl
        _lock_fp = open(_LOCK_FILE, 'w')
        try:
            fcntl.flock(_lock_fp, fcntl.LOCK_EX | fcntl.LOCK_NB)
            _lock_fp.write(str(os.getpid()))
            _lock_fp.flush()
        except IOError:
            _lock_fp.close()
            _lock_fp = None
            print("⚠️ Bot đã đang chạy (instance khác). Thoát.")
            sys.exit(0)

_check_single_instance()
atexit.register(_release_single_instance)

# Print server IP on startup (for Binance whitelist)
try:
    _my_ip = _req.get("https://ifconfig.me", timeout=5).text.strip()
    print(f"🌐 SERVER IP: {_my_ip}")
except:
    _my_ip = "unknown"
    print("⚠️ Could not detect server IP")

import config
from runtime_settings import apply as _apply_runtime_settings
_apply_runtime_settings(config)
from exchange import BinanceFutures
from indicators import calculate_atr, get_signal, calculate_rsi, calculate_ema
from scanner import scan_market, run_pump_scan, WATCHLIST, _klines_to_df, _pending_watch
from notifier import Notifier
from liquidation_tracker import LiquidationTracker
from liq_strategy import LiqStrategy, SplitPosition
from pump_entry_coordinator import (
    BearishBosResult,
    PumpEntryCoordinator,
    decide_short_entry,
    detect_bearish_bos_1m,
)
from order_ownership import load_records as _load_managed_entries
from order_ownership import save_records as _save_managed_entries

os.makedirs("logs", exist_ok=True)

# Rotating log: tối đa 5MB/file, giữ 2 file backup → tự xóa cũ
from logging.handlers import TimedRotatingFileHandler
_log_handler = TimedRotatingFileHandler(
    config.LOG_FILE,
    when="midnight",        # rotate lúc 00:00 mỗi ngày
    interval=1,
    backupCount=3,          # giữ 3 ngày, tự xóa cũ hơn
    encoding="utf-8"
)
_log_handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s"))

logging.basicConfig(
    level=logging.INFO,          # Chỉ INFO trở lên, bỏ DEBUG
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[_log_handler]
)
logger = logging.getLogger(__name__)

# ============================================================
# PROTECTED PENDING-ORDER COINS
# ============================================================
_PROTECTED_PENDING_DEFAULTS = [
    "BTCUSDT", "ETHUSDT", "BNBUSDT", "XRPUSDT", "SOLUSDT"
]
_PROTECTED_PENDING_PATH = os.path.join(
    os.path.dirname(os.path.abspath(__file__)),
    "protected_pending_order_coins.json",
)


def _normalize_protected_symbols(symbols) -> list:
    """Return canonical, deduplicated Binance Futures symbols."""
    normalized = []
    for raw in symbols or []:
        symbol = str(raw).strip().upper()
        if symbol and symbol not in normalized:
            normalized.append(symbol)
    return normalized


def _load_protected_pending_symbols() -> list:
    """Load JSON as authoritative, including an intentionally empty list."""
    import json
    try:
        with open(_PROTECTED_PENDING_PATH, "r", encoding="utf-8") as fh:
            saved = json.load(fh)
        if isinstance(saved, list):
            return _normalize_protected_symbols(saved)
        logger.warning("[OrderProtect] JSON is not a list; using config fallback")
    except FileNotFoundError:
        pass
    except Exception as exc:
        logger.warning(f"[OrderProtect] Load failed: {exc}; using config fallback")
    configured = getattr(
        config, "PROTECTED_PENDING_ORDER_COINS", _PROTECTED_PENDING_DEFAULTS
    )
    return _normalize_protected_symbols(configured)


# ============================================================
# SHARED STATE
# ============================================================
state = {
    "prices":         {},
    "balance":        0.0,
    "scan_no":        0,
    "last_scan":      "--:--",
    "position":       None,
    "symbol":         None,
    "entry":          0.0,
    "sl":             0.0,
    "tp":             0.0,
    "qty":            0.0,
    "candidates":     [],
    "trade_log":      [],
    "open_positions": [],
    "running":        False,   # mặc định tắt — bật thủ công trên dashboard
    "_watchlist":     list(WATCHLIST),  # sync với scanner WATCHLIST
    # --- Liquidation strategy state ---
    "split_positions": {},
    "liq_data":       {},
    "pending_smart_orders": _load_managed_entries(),
    # JSON-backed list loaded before startup cleanup, so protected app orders
    # survive process restarts as well as scheduled reviewers.
    "protected_pending_order_coins": _load_protected_pending_symbols(),
    # Strategies may opt out of Profit Protection while retaining their own
    # emergency exchange SL and global max-loss monitor.
    "profit_protection_excluded_symbols": set(),
}
lock = threading.RLock()  # RLock: cho phép cùng thread acquire lại (tránh deadlock _append_trade)
_pump_entry_coordinator = PumpEntryCoordinator(
    reservation_ttl_sec=getattr(config, "PUMP_ENTRY_RESERVATION_TTL_SEC", 20),
    watch_ttl_sec=getattr(config, "PUMP_BOS_WATCH_TTL_SEC", 180),
)


def _prepare_pump_short(exchange, symbol: str, source: str, peak_price: float,
                        current_price: float, planned_entry: float):
    """Revalidate closed-1m bearish BOS and reserve this symbol for entry."""
    if _pump_entry_coordinator.snapshot(symbol).value == "IN_TRADE":
        try:
            if _get_live_position_amt(exchange, symbol) != 0:
                return None
        except Exception as exc:
            logger.warning(f"[PumpCoord] {source} {symbol}: position reconcile failed: {exc}")
            return None
        _pump_entry_coordinator.mark_flat(
            symbol, getattr(config, "PUMP_ENTRY_COOLDOWN_SEC", 7)
        )
        return None
    _pump_entry_coordinator.observe_pump(symbol, peak_price, source)
    if not getattr(config, "PUMP_REQUIRE_BOS", False):
        # Như trước 26/09: coin pump đủ mức là SHORT ngay, không chờ nến 1m
        # thủng đáy (mất vài phút, giá đã rơi mất). Coordinator vẫn giữ
        # chống vào trùng lệnh / cooldown; SL trên sàn vẫn bắt buộc.
        bos = BearishBosResult(True, "bos_not_required", peak_price=peak_price)
        _pump_entry_coordinator.confirm_bos(symbol, bos)
        decision = decide_short_entry(
            current_price=current_price,
            planned_entry=planned_entry,
            market_proximity_pct=getattr(config, "PUMP_MARKET_ENTRY_PROXIMITY_PCT", 0.20),
            max_above_entry_pct=getattr(config, "PUMP_MAX_ABOVE_ENTRY_PCT", 0.75),
            max_retest_distance_pct=getattr(config, "PUMP_MAX_RETEST_DISTANCE_PCT", 5.0),
            market_when_below=getattr(config, "PUMP_SHORT_IMMEDIATE", True),
        )
        if decision.action == "REJECT":
            logger.info(f"[PumpCoord] {source} {symbol}: reject ({decision.reason})")
            return None
        reservation = _pump_entry_coordinator.reserve(symbol, source)
        if reservation is None:
            logger.info(f"[PumpCoord] {source} {symbol}: entry already reserved")
            return None
        return reservation, decision, bos
    try:
        from pump_detector import _to_df
        klines = exchange.get_klines(
            symbol, "1m", limit=getattr(config, "PUMP_BOS_LOOKBACK_CANDLES", 30)
        )
        bos = detect_bearish_bos_1m(
            _to_df(klines),
            now_ms=int(time.time() * 1000),
            lookback=getattr(config, "PUMP_BOS_LOOKBACK_CANDLES", 30),
        )
    except Exception as exc:
        logger.warning(f"[PumpCoord] {source} {symbol}: BOS revalidation failed: {exc}")
        return None
    if not _pump_entry_coordinator.confirm_bos(symbol, bos):
        logger.info(f"[PumpCoord] {source} {symbol}: WATCHING_TOP ({bos.reason})")
        return None

    decision = decide_short_entry(
        current_price=current_price,
        planned_entry=planned_entry,
        market_proximity_pct=getattr(config, "PUMP_MARKET_ENTRY_PROXIMITY_PCT", 0.20),
        max_above_entry_pct=getattr(config, "PUMP_MAX_ABOVE_ENTRY_PCT", 0.75),
        max_retest_distance_pct=getattr(config, "PUMP_MAX_RETEST_DISTANCE_PCT", 5.0),
        market_when_below=getattr(config, "PUMP_SHORT_IMMEDIATE", True),
    )
    if decision.action == "REJECT":
        logger.info(f"[PumpCoord] {source} {symbol}: reject ({decision.reason})")
        return None
    reservation = _pump_entry_coordinator.reserve(symbol, source)
    if reservation is None:
        logger.info(f"[PumpCoord] {source} {symbol}: entry already reserved")
        return None
    return reservation, decision, bos


def _finish_pump_reservation(prepared, *, placed: bool, in_trade: bool = True):
    """Always release failed placements; retain successful LIMIT reservations."""
    if not prepared:
        return
    reservation = prepared[0]
    if placed:
        _pump_entry_coordinator.placement_succeeded(reservation, in_trade=in_trade)
    else:
        _pump_entry_coordinator.placement_failed(reservation)


def _is_grid_symbol(symbol: str) -> bool:
    """Symbols owned by a self-managed strategy (GridCopyService or REAL
    AutoPilot): partial TP, profit lock, trailing and cleanup must not touch them."""
    symbol = str(symbol or "").strip().upper()
    with lock:
        if symbol in state.get("grid_copy_symbols", set()):
            return True
        # Entry in flight: AutoPilot records ownership only after the
        # callback returns, so keep the symbol fenced for a short window.
        if time.time() - state.get("autopilot_pending_symbols", {}).get(symbol, 0) < 120:
            return True
        services = (state.get("_autopilot_service"), state.get("_autopilot_v2_service"),
                    state.get("_autopilot_bab_service"))
    for service in services:
        if service is None:
            continue
        try:
            if symbol in service.owned_symbols():
                return True
        except Exception:
            pass
    return False


def _is_profit_protection_excluded(symbol: str) -> bool:
    """Whether optional MFE/profit trailing must leave this strategy alone."""
    symbol = str(symbol or "").strip().upper()
    with lock:
        return symbol in state.get("profit_protection_excluded_symbols", set())


def _profit_lock_applies_to_symbol(symbol: str,
                                   pump_symbols=None) -> bool:
    """Apply global Profit Lock, with an independent pump opt-in."""
    symbol = str(symbol or "").strip().upper()
    if pump_symbols is None:
        with lock:
            pump_symbols = set(state.get("pump_trade_symbols", set()))
    normalized_pumps = {str(item).strip().upper() for item in pump_symbols}
    if symbol in normalized_pumps:
        return bool(getattr(config, "PROFIT_LOCK_APPLY_PUMP", False))
    return True


def _profit_protection_applies_to_symbol(symbol: str,
                                         pump_symbols=None) -> bool:
    """Select the independent scan or pump Profit Protection switch."""
    symbol = str(symbol or "").strip().upper()
    if pump_symbols is None:
        with lock:
            pump_symbols = set(state.get("pump_trade_symbols", set()))
    normalized_pumps = {str(item).strip().upper() for item in pump_symbols}
    if symbol in normalized_pumps:
        return bool(getattr(config, "PP_APPLY_PUMP", False))
    return bool(getattr(config, "PP_APPLY_SCAN", True))


def _is_protected_pending_symbol(symbol: str) -> bool:
    """Whether automatic/bulk cleanup must preserve every order on symbol."""
    symbol = str(symbol or "").strip().upper()
    if _is_grid_symbol(symbol):
        return True
    with lock:
        protected = tuple(state.get("protected_pending_order_coins", []))
    return any(
        symbol == base or symbol.startswith(f"{base}_")
        for base in protected
    )


def _is_reduce_only_order(order: dict) -> bool:
    value = order.get("reduceOnly", False)
    if isinstance(value, str):
        return value.lower() == "true"
    return bool(value)


def _delete_entry_order_if_unprotected(exchange, endpoint: str,
                                         params: dict, symbol: str,
                                         source: str) -> bool:
    """Serialize protection check and exact entry-order deletion."""
    with lock:
        if _is_protected_pending_symbol(symbol):
            logger.info(f"[{source}] Preserved protected entry order for {symbol}")
            return False
        exchange._delete(endpoint, params)
        return True


def _bot_paused() -> bool:
    """Bot tắt trên web/Telegram = tắt hết tự động: không đặt/dời SL-TP, không Max Loss,
    không tự đóng/hủy lệnh. Chỉ chạy lại khi bấm Start Bot."""
    return bool(state.get("paused", False))


def _cancel_reduce_only_orders(exchange, symbol: str, source: str) -> int:
    """Delete stale exits exactly while preserving manual entry orders."""
    from exit_controls import is_tp_only
    if is_tp_only(symbol) and source not in {"ExternalClose", "StartupSync", "ManualClose"}:
        logger.info(f"[{source}] TP-only policy preserved final TP for {symbol}")
        return 0
    cancelled = 0
    try:
        for order in exchange._get(
            "/fapi/v1/openOrders", {"symbol": symbol}, signed=True
        ):
            if not _is_reduce_only_order(order):
                continue
            exchange._delete(
                "/fapi/v1/order",
                {"symbol": symbol, "orderId": order.get("orderId")},
            )
            cancelled += 1
    except Exception as exc:
        logger.warning(f"[{source}] Regular exit cleanup {symbol}: {exc}")
    try:
        algo_orders = exchange._get("/fapi/v1/openAlgoOrders", signed=True)
        if isinstance(algo_orders, list):
            for order in algo_orders:
                if (
                    order.get("symbol") != symbol
                    or not _is_reduce_only_order(order)
                    or not order.get("algoId")
                ):
                    continue
                exchange._delete(
                    "/fapi/v1/algoOrder",
                    {"symbol": symbol, "algoId": order.get("algoId")},
                )
                cancelled += 1
    except Exception as exc:
        logger.warning(f"[{source}] Algo exit cleanup {symbol}: {exc}")
    return cancelled


def _cancel_all_orders_if_unprotected(exchange, symbol: str, source: str) -> bool:
    """Cancel broadly while preserving protected and Auto Liq entries."""
    with lock:
        if _is_protected_pending_symbol(symbol):
            exits = _cancel_reduce_only_orders(exchange, symbol, source)
            logger.info(
                f"[{source}] Preserved protected entries for {symbol}; "
                f"removed {exits} stale reduce-only exits"
            )
            return False

        # Never use cancel_all_orders here: position-close cleanup must not
        # remove an alqz_ entry owned and scheduled by the Auto Liq service.
        # Preserve that exact order and retain the old behavior for all others.
        cancelled = 0
        preserved = 0
        for order in exchange._get(
            "/fapi/v1/openOrders", {"symbol": symbol}, signed=True
        ):
            if _is_auto_liq_zone_order(order) or _is_managed_entry_order(order):
                preserved += 1
                continue
            exchange._delete(
                "/fapi/v1/order",
                {"symbol": symbol, "orderId": order.get("orderId")},
            )
            cancelled += 1
        logger.info(
            f"[{source}] {symbol}: cancelled {cancelled} non-Auto-Liq orders; "
            f"preserved {preserved} alqz_ entries"
        )
        return True

# Serialize close/partial-close actions per symbol. The same lock is shared with
# TP-only reconciliation so stale-exit cleanup cannot race a close.
from exit_controls import symbol_close_lock as _exit_symbol_close_lock
_entry_capacity_lock = threading.Lock()  # serialize final account-wide entry checks


def _autopilot_v2_entry_enabled() -> bool:
    """Final-submit guard for the explicit AutoPilot v2 REAL switch."""
    with lock:
        runtime_on = bool(state.get("running")) and not bool(state.get("paused"))
        service = state.get("_autopilot_v2_service")
    return runtime_on and service is not None and service.entry_enabled()


def _position_close_lock(symbol: str) -> threading.RLock:
    """Return the shared close lock for one symbol."""
    return _exit_symbol_close_lock(symbol)


def _get_live_position_amt(exchange, symbol: str) -> float:
    """Fetch the current Binance one-way position amount for ``symbol``.

    A failed live read is deliberately allowed to raise: skipping a close is
    safer than acting on stale cached quantity and reversing the position.
    """
    positions = exchange._get(
        "/fapi/v2/positionRisk", {"symbol": symbol}, signed=True
    )
    if isinstance(positions, dict):
        positions = [positions]
    return float(next(
        (p.get("positionAmt", 0) for p in positions if p.get("symbol") == symbol),
        0,
    ))


def _cap_exempt_symbols() -> set:
    """Coin BAB đang giữ/chờ: BAB có ngân sách chỗ riêng, không tính vào MAX_OPEN_POSITIONS chung."""
    return set(state.get("bab_symbols") or ())


def _n_capped_open() -> int:
    """Số vị thế tính vào MAX_OPEN_POSITIONS (bỏ coin BAB)."""
    ex = _cap_exempt_symbols()
    return len([p for p in state.get("open_positions", []) if p.get("symbol") not in ex])


def _get_live_open_positions(exchange) -> list:
    """Return authoritative non-zero Binance positions."""
    positions = exchange._get("/fapi/v2/positionRisk", signed=True)
    if isinstance(positions, dict):
        positions = [positions]
    return [p for p in positions if abs(float(p.get("positionAmt", 0))) > 0]


class TPOnlyProtectionError(RuntimeError):
    """The entry filled, but its required final TP is not confirmed yet."""
    def __init__(self, symbol: str, order, final_tp_price: float, detail: str = ""):
        super().__init__(
            f"TP-only entry {symbol} has no confirmed final TP"
            + (f": {detail}" if detail else "")
        )
        self.symbol = symbol
        self.order = order
        self.final_tp_price = float(final_tp_price)


def _place_entry_order_safely(exchange, symbol: str, side: str, quantity: float,
                              order_type: str = "MARKET",
                              price: float = 0.0, *,
                              client_order_id: str = "",
                              post_only: bool = False,
                              submit_guard=None,
                              allow_existing_symbol: bool = False,
                              final_tp_price: float = 0.0,
                              enforce_final_tp: bool = False) -> dict | None:
    """Atomically enforce capacity and TP-only entry protection."""
    from exit_controls import is_tp_only
    tp_only = is_tp_only(symbol)
    final_tp_price = float(final_tp_price or 0)
    if tp_only and final_tp_price <= 0:
        logger.warning(
            f"[EntryGate] Skip {symbol}: TP-only entry has no configured final TP"
        )
        return False
    with _entry_capacity_lock:
        # Every caller is an automated producer. Recheck the live pause flag at
        # the serialized submit boundary so an in-flight scan cannot trade
        # after the user presses Pause. Isolated tests have no runtime exchange.
        if state.get("_exchange") is not None and (
            not state.get("running", False) or state.get("paused", False)
        ):
            logger.info(f"[EntryGate] Skip {symbol}: bot paused at submit boundary")
            return False
        live_positions = _get_live_open_positions(exchange)
        live_symbols = {p.get("symbol") for p in live_positions}
        pending_orders = exchange._get("/fapi/v1/openOrders", signed=True)
        pending_symbols = {
            o.get("symbol") for o in pending_orders
            if not o.get("reduceOnly", False)
        }
        occupied_symbols = live_symbols | pending_symbols
        if symbol in occupied_symbols and not allow_existing_symbol:
            logger.info(f"[EntryGate] Skip {symbol}: live/pending entry exists")
            return False
        # Adding a second managed leg to an already-open symbol does not consume
        # another position slot. A genuinely new symbol still obeys capacity.
        # BAB symbols use BAB's own slot budget: they neither count toward nor
        # are blocked by the shared MAX_OPEN_POSITIONS.
        exempt = _cap_exempt_symbols()
        capped = occupied_symbols - exempt
        if (len(capped) >= config.MAX_OPEN_POSITIONS
                and symbol not in occupied_symbols and symbol not in exempt):
            logger.info(
                f"[EntryGate] Skip {symbol}: capacity "
                f"{len(capped)}/{config.MAX_OPEN_POSITIONS}"
            )
            return False

        with _position_close_lock(symbol):
            tp_only = is_tp_only(symbol)
            if tp_only and final_tp_price <= 0:
                logger.warning(
                    f"[EntryGate] Skip {symbol}: TP-only enabled before submission "
                    "without a configured final TP"
                )
                return False
            # Recheck the symbol while serialized with close/partial actions.
            if (_get_live_position_amt(exchange, symbol) != 0
                    and not allow_existing_symbol):
                logger.info(f"[EntryGate] Skip {symbol}: live position appeared")
                return False
            symbol_orders = exchange._get(
                "/fapi/v1/openOrders", {"symbol": symbol}, signed=True
            )
            if any(not o.get("reduceOnly", False) for o in symbol_orders):
                logger.info(f"[EntryGate] Skip {symbol}: pending entry appeared")
                return False

            # Final caller/runtime guard after every network preflight and
            # immediately before the exchange submission.
            if state.get("_exchange") is not None and (
                not state.get("running", False) or state.get("paused", False)
            ):
                logger.info(f"[EntryGate] Skip {symbol}: paused at final submit")
                return False
            if submit_guard is not None and not bool(submit_guard()):
                logger.info(f"[EntryGate] Skip {symbol}: caller guard expired at final submit")
                return False

            if order_type == "LIMIT":
                kwargs = {}
                if post_only:
                    kwargs["post_only"] = True
                if client_order_id:
                    kwargs["client_order_id"] = client_order_id
                result = exchange.place_limit_order(
                    symbol, side, quantity, price, **kwargs
                )
            else:
                kwargs = ({"client_order_id": client_order_id}
                          if client_order_id else {})
                result = exchange.place_market_order(
                    symbol, side, quantity, **kwargs
                )
                if tp_only or enforce_final_tp:
                    from exit_controls import reconcile_tp_only_exits
                    protected = None
                    position_side = "LONG" if str(side).upper() == "BUY" else "SHORT"
                    for attempt in range(3):
                        protected = reconcile_tp_only_exits(
                            exchange, symbol, position_side, quantity, final_tp_price
                        )
                        if protected.get("ok"):
                            break
                        if not protected.get("flat") or attempt == 2:
                            break
                        time.sleep(0.2)
                    if not protected or not protected.get("ok"):
                        raise TPOnlyProtectionError(
                            symbol, result, final_tp_price,
                            (protected or {}).get("error", ""),
                        )
                    result = dict(result) if isinstance(result, dict) else {"accepted": True}
                    result["tp_only_protected"] = True
                    result["final_tp"] = final_tp_price
            return result if isinstance(result, dict) else {"accepted": True}


PUMP_LIMIT_CLIENT_PREFIX = "pump_retest_"
PUMP_MARKET_CLIENT_PREFIX = "pump_market_"
AUTO_LIQ_ZONE_CLIENT_PREFIX = "alqz_"
SCANNER_CLIENT_PREFIX = "scan_"
SPLIT_LIQ_CLIENT_PREFIX = "splitliq_"
TELEGRAM_CLIENT_PREFIX = "telemanual_"
_PUMP_ACTIVE_STATUSES = {"NEW", "PARTIALLY_FILLED", "FILLED"}
_PUMP_TERMINAL_STATUSES = {"CANCELED", "EXPIRED", "REJECTED"}


def _persist_managed_entries() -> None:
    with lock:
        snapshot = {
            str(key): dict(value)
            for key, value in state.get("pending_smart_orders", {}).items()
        }
    _save_managed_entries(snapshot)


def _managed_client_id(prefix: str, symbol: str, strategy: str,
                       timestamp: float | None = None) -> str:
    """Create a stable Binance-sized ID from the persisted order intent."""
    timestamp = time.time_ns() if timestamp is None else int(timestamp * 1_000_000_000)
    digest = hashlib.sha256(
        f"{prefix}|{symbol}|{strategy}|{timestamp}".encode("utf-8")
    ).hexdigest()[:16]
    return f"{prefix}{digest}"[:36]


_managed_missing_counts: dict = {}


def _remove_managed_entry(key: str) -> None:
    with lock:
        state.setdefault("pending_smart_orders", {}).pop(str(key), None)
    _persist_managed_entries()


def _drop_terminal_split_leg2(symbol: str, key: str, reason: str) -> None:
    """Stop tracking a canceled leg two without pretending it filled."""
    if key:
        _remove_managed_entry(key)
    with lock:
        state.setdefault("split_positions", {}).pop(symbol, None)
    logger.info(
        f"[LiqEngine] leg2 terminal {symbol}: {reason}; "
        "retaining already-protected leg1 only"
    )


def _submit_managed_limit(exchange, symbol: str, side: str, quantity: float,
                          price: float, sl: float, tp: float, strategy: str,
                          *, prefix: str = SCANNER_CLIENT_PREFIX,
                          submit_guard=None,
                          allow_existing_symbol: bool = False):
    """Persist intent before submitting one centrally gated LIMIT."""
    ts = time.time()
    client_id = _managed_client_id(prefix, symbol, strategy, ts)
    direction = "LONG" if side == "BUY" else "SHORT"
    record = {
        "symbol": symbol, "side": direction, "client_order_id": client_id,
        "order_id": None, "qty": float(quantity), "sl": float(sl),
        "tp": float(tp), "timestamp": ts, "strategy": strategy,
    }
    with lock:
        state.setdefault("pending_smart_orders", {})[client_id] = record
    _persist_managed_entries()
    try:
        result = _place_entry_order_safely(
            exchange, symbol, side, quantity, order_type="LIMIT", price=price,
            client_order_id=client_id, submit_guard=submit_guard,
            allow_existing_symbol=allow_existing_symbol,
            final_tp_price=tp,
        )
    except Exception as placement_exc:
        # Reconcile by deterministic ID before relinquishing ownership. An
        # inconclusive query retains durable intent so a late exchange ACK can
        # never become an orphaned entry.
        try:
            result = exchange._get(
                "/fapi/v1/order",
                {"symbol": symbol, "origClientOrderId": client_id}, signed=True,
            )
        except Exception as reconcile_exc:
            absent = _binance_order_absent(reconcile_exc)
            if absent:
                _remove_managed_entry(client_id)
                raise placement_exc
            logger.critical(
                f"[ManagedEntry] submit outcome unknown; retaining {client_id}: "
                f"{reconcile_exc}"
            )
            result = {
                "status": "UNKNOWN",
                "clientOrderId": client_id,
                "price": price,
            }
    status = str((result or {}).get("status", "")).upper() if isinstance(result, dict) else ""
    definitively_unfilled = status == "REJECTED"
    if status in {"CANCELED", "EXPIRED"} and isinstance(result, dict):
        executed = result.get("executedQty")
        if executed is not None:
            try:
                definitively_unfilled = float(executed) == 0
            except (TypeError, ValueError):
                pass
    if not result or definitively_unfilled:
        _remove_managed_entry(client_id)
        return False
    with lock:
        owned = state.setdefault("pending_smart_orders", {}).get(client_id)
        if owned is not None:
            owned["order_id"] = result.get("orderId")
            owned["price"] = float(result.get("price", 0) or price)
    try:
        _persist_managed_entries()
    except Exception as exc:
        # The pre-submit intent is already durable by client ID. Once Binance
        # accepted the LIMIT, an order-id update failure must not trigger a
        # second MARKET entry; startup can still reconcile by client ID.
        logger.critical(
            f"[ManagedEntry] accepted LIMIT ownership update failed; "
            f"retaining {client_id}: {exc}"
        )
    result = dict(result)
    result.setdefault("clientOrderId", client_id)
    return result


def _submit_tp_only_managed_market(exchange, symbol: str, side: str,
                                   quantity: float, sl: float, tp: float,
                                   strategy: str):
    """Persist a TP-only market entry until its final TP is confirmed."""
    from exit_controls import is_tp_only
    if not is_tp_only(symbol):
        raise ValueError("managed TP-only market entry requires TP-only policy")
    ts = time.time()
    client_id = _managed_client_id(TELEGRAM_CLIENT_PREFIX, symbol, strategy, ts)
    direction = "LONG" if side == "BUY" else "SHORT"
    record = {
        "symbol": symbol, "side": direction, "client_order_id": client_id,
        "order_id": None, "qty": float(quantity), "sl": float(sl),
        "tp": float(tp), "timestamp": ts, "strategy": strategy,
        "tp_only": True,
    }
    with lock:
        state.setdefault("pending_smart_orders", {})[client_id] = record
    _persist_managed_entries()
    try:
        result = _place_entry_order_safely(
            exchange, symbol, side, quantity, order_type="MARKET",
            client_order_id=client_id, final_tp_price=tp,
            enforce_final_tp=True,
        )
    except TPOnlyProtectionError as exc:
        accepted = dict(exc.order) if isinstance(exc.order, dict) else {}
        with lock:
            owned = state.setdefault("pending_smart_orders", {}).get(client_id)
            if owned is not None:
                owned["order_id"] = accepted.get("orderId")
        _persist_managed_entries()
        raise
    except Exception as placement_exc:
        try:
            accepted = exchange._get(
                "/fapi/v1/order",
                {"symbol": symbol, "origClientOrderId": client_id}, signed=True,
            )
        except Exception as reconcile_exc:
            if _binance_order_absent(reconcile_exc):
                _remove_managed_entry(client_id)
            raise placement_exc
        with lock:
            owned = state.setdefault("pending_smart_orders", {}).get(client_id)
            if owned is not None:
                owned["order_id"] = accepted.get("orderId")
        _persist_managed_entries()
        raise placement_exc
    if not result:
        _remove_managed_entry(client_id)
        return False
    _remove_managed_entry(client_id)
    return result


# Runtime-only callbacks let Telegram use the managed boundary without a
# circular module import.
state["_submit_managed_limit"] = _submit_managed_limit
state["_submit_tp_only_managed_market"] = _submit_tp_only_managed_market


def _managed_order_params(info: dict) -> dict:
    params = {"symbol": info["symbol"]}
    if info.get("order_id") is not None:
        params["orderId"] = info["order_id"]
    else:
        params["origClientOrderId"] = info["client_order_id"]
    return params


def _protect_managed_fill(exchange, notifier, key: str, info: dict,
                          order_state: dict | None = None) -> bool:
    """Cancel an exact remainder and protect authoritative live quantity."""
    params = _managed_order_params(info)
    status = str((order_state or {}).get("status", "")).upper()
    if status in {"NEW", "PARTIALLY_FILLED"}:
        try:
            reconciled = exchange._delete("/fapi/v1/order", params)
        except Exception:
            try:
                reconciled = exchange._get("/fapi/v1/order", params, signed=True)
            except Exception as exc:
                logger.critical(f"[ManagedEntry] unresolved remainder {key}: {exc}")
                return False
        status = str((reconciled or {}).get("status", "")).upper()
        if status in {"NEW", "PARTIALLY_FILLED"}:
            logger.critical(f"[ManagedEntry] remainder still active {key}")
            return False

    symbol = info["symbol"]
    live_amt = _get_live_position_amt(exchange, symbol)
    if live_amt == 0:
        if status in _PUMP_TERMINAL_STATUSES or status == "FILLED":
            _remove_managed_entry(key)
            return True
        return False
    expected_long = info["side"] == "LONG"
    if (live_amt > 0) != expected_long:
        logger.critical(f"[ManagedEntry] side mismatch {symbol}; flattening")
        if _recover_unprotected_position(exchange, notifier, symbol, "ManagedEntrySide"):
            _remove_managed_entry(key)
        return False

    qty = abs(live_amt)
    close_side = "SELL" if live_amt > 0 else "BUY"
    from exit_controls import is_tp_only, reconcile_tp_only_exits
    if is_tp_only(symbol):
        protected = reconcile_tp_only_exits(
            exchange, symbol, info["side"], qty, float(info.get("tp") or 0)
        )
        if not protected.get("ok"):
            logger.critical(
                f"[ManagedEntry] TP-only final TP missing {symbol}: {protected}"
            )
            return False
        with lock:
            state.setdefault("_sltp_cooldown", {})[symbol] = time.time()
        _remove_managed_entry(key)
        return True
    if str(info.get("strategy", "")).startswith("split_liq_"):
        _cancel_reduce_only_orders(exchange, symbol, "SplitLiqProtectionRefresh")
    sl_ok = bool(info.get("protection_verified", False))
    if not sl_ok:
        for _attempt in range(3):
            try:
                placed = exchange.place_stop_loss_order(
                    symbol, close_side, qty, float(info["sl"])
                )
                sl_ok = _order_was_accepted(placed)
                if sl_ok:
                    break
            except Exception as exc:
                logger.warning(f"[ManagedEntry] SL attempt {_attempt + 1} {symbol}: {exc}")
                time.sleep(0.3)
    if not sl_ok:
        if _recover_unprotected_position(exchange, notifier, symbol, "ManagedEntry"):
            _remove_managed_entry(key)
        return False

    tp_ok = False
    try:
        tp_result = exchange.place_take_profit_order(
            symbol, close_side, qty, float(info["tp"])
        )
        tp_ok = _order_was_accepted(tp_result)
    except Exception as exc:
        logger.warning(f"[ManagedEntry] TP pending repair {symbol}: {exc}")
    if not tp_ok:
        # The position has a verified SL, but retain durable ownership so the
        # monitor retries TP without suppressing repair via the cooldown.
        with lock:
            current = state.setdefault("pending_smart_orders", {}).get(key)
            if current is not None:
                current["protection_verified"] = True
                current["protected_qty"] = qty
        _persist_managed_entries()
        return True

    with lock:
        state.setdefault("_sltp_cooldown", {})[symbol] = time.time()
    _remove_managed_entry(key)
    return True


def _reconcile_managed_entries_on_startup(exchange, notifier) -> int:
    """Restore valid owned entries; protect fills and never touch manual IDs."""
    with lock:
        owned = dict(state.get("pending_smart_orders", {}))
    reconciled = 0
    for key, info in owned.items():
        try:
            order = exchange._get(
                "/fapi/v1/order", _managed_order_params(info), signed=True
            )
            executed = float(order.get("executedQty", 0) or 0)
            status = str(order.get("status", "")).upper()
            if executed > 0 or status == "FILLED":
                _protect_managed_fill(exchange, notifier, key, info, order)
            elif status in _PUMP_TERMINAL_STATUSES:
                _remove_managed_entry(key)
            else:
                reconciled += 1  # active, metadata remains durable
        except Exception as exc:
            # If the exact order vanished but exposure exists, metadata still
            # supplies the intended protection. Otherwise terminally remove it.
            try:
                if _get_live_position_amt(exchange, info["symbol"]) != 0:
                    _protect_managed_fill(exchange, notifier, key, info, {"status": "FILLED"})
                else:
                    _remove_managed_entry(key)
            except Exception:
                logger.critical(f"[ManagedEntry] startup unresolved {key}: {exc}")
                raise RuntimeError(f"unresolved managed entry {key}") from exc
    known_ids = {str(info.get("client_order_id", "")) for info in owned.values()}
    try:
        exchange_orders = exchange._get("/fapi/v1/openOrders", signed=True)
    except Exception as exc:
        raise RuntimeError("cannot enumerate managed entries at startup") from exc
    for order in exchange_orders:
        if not _is_managed_entry_order(order):
            continue
        client_id = str(order.get("clientOrderId") or order.get("origClientOrderId") or "")
        if client_id in known_ids:
            continue
        symbol = str(order.get("symbol", ""))
        logger.critical(
            f"[ManagedEntry] {symbol}/{client_id} lacks trustworthy metadata; exact cancel"
        )
        cancelled = exchange._delete(
            "/fapi/v1/order", {"symbol": symbol, "orderId": order.get("orderId")}
        )
        executed = float((cancelled or {}).get("executedQty", 0) or 0)
        if executed > 0 or _get_live_position_amt(exchange, symbol) != 0:
            if not _recover_unprotected_position(
                exchange, notifier, symbol, "ManagedStartupMetadata"
            ):
                raise RuntimeError(f"cannot flatten untrusted managed entry {symbol}")
    return reconciled


def _is_managed_entry_order(order: dict) -> bool:
    client_id = str(order.get("clientOrderId") or order.get("origClientOrderId") or "")
    return client_id.startswith((
        SCANNER_CLIENT_PREFIX, SPLIT_LIQ_CLIENT_PREFIX, TELEGRAM_CLIENT_PREFIX,
    ))


def _is_auto_liq_zone_order(order: dict) -> bool:
    """Whether an entry belongs to the isolated auto-liquidity service."""
    client_id = str(
        order.get("clientOrderId")
        or order.get("origClientOrderId")
        or ""
    )
    return client_id.startswith(AUTO_LIQ_ZONE_CLIENT_PREFIX)


def _pump_client_order_id(prepared, order_type: str) -> str:
    reservation = prepared[0]
    prefix = (PUMP_LIMIT_CLIENT_PREFIX if order_type == "LIMIT"
              else PUMP_MARKET_CLIENT_PREFIX)
    return f"{prefix}{reservation.token[:36 - len(prefix)]}"


def _binance_order_absent(exc) -> bool:
    """True when Binance says the order does not exist (-2013).
    requests.HTTPError text has no Binance body, so read the response too."""
    body = (getattr(getattr(exc, "response", None), "text", "") or "")
    text = f"{exc} {body}"
    return (
        "-2013" in text
        or "does not exist" in text.lower()
    )
def _query_order_by_client_id(exchange, symbol: str, client_order_id: str):
    return exchange._get(
        "/fapi/v1/order",
        {"symbol": symbol, "origClientOrderId": client_order_id},
        signed=True,
    )


def _pump_order_params(info: dict, symbol: str) -> dict:
    if info.get("order_id") is not None:
        return {"symbol": symbol, "orderId": info["order_id"]}
    return {
        "symbol": symbol,
        "origClientOrderId": info.get("client_order_id", ""),
    }


def _order_was_accepted(order: dict | None) -> bool:
    if not isinstance(order, dict):
        return False
    status = str(order.get("status", "")).upper()
    executed = float(order.get("executedQty", 0) or 0)
    if executed > 0:
        return True
    if status in _PUMP_TERMINAL_STATUSES:
        return False
    return (status in _PUMP_ACTIVE_STATUSES
            or bool(order.get("orderId")) or bool(order.get("algoId")))


def _place_reserved_pump_order(exchange, prepared, symbol: str, quantity: float,
                               *, order_type: str,
                               price: float = 0.0,
                               final_tp_price: float = 0.0,
                               limit_metadata: dict | None = None):
    """Place and reconcile one reserved pump order, completing ownership once.

    Every pump placement has a deterministic client ID. If submission raises,
    Binance is queried by that ID before the reservation can be released.
    Unknown LIMIT outcomes stay owned/monitored; unknown MARKET outcomes stay
    owned unless an authoritative flat-position check proves no fill.
    """
    if not prepared:
        return False
    client_order_id = _pump_client_order_id(prepared, order_type)
    required_tp = final_tp_price or float(
        (limit_metadata or {}).get("tp1_price") or 0
    )
    result = None
    accepted = False
    protection_pending = False
    try:
        result = _place_entry_order_safely(
            exchange, symbol, "SELL", quantity,
            order_type=order_type, price=price,
            client_order_id=client_order_id,
            post_only=(order_type == "LIMIT"),
            final_tp_price=required_tp,
        )
        accepted = _order_was_accepted(result)
    except TPOnlyProtectionError as protection_exc:
        # Submission already returned before final-TP confirmation failed. Keep
        # durable ownership and let startup/the managed monitor retry protection;
        # do not report this entry as successfully protected to the producer.
        result = (dict(protection_exc.order)
                  if isinstance(protection_exc.order, dict) else {})
        result.setdefault("origClientOrderId", client_order_id)
        accepted = True
        protection_pending = True
        record = {
            "symbol": symbol, "side": "SHORT",
            "client_order_id": client_order_id,
            "order_id": result.get("orderId"),
            "qty": float(quantity), "sl": 0.0,
            "tp": float(required_tp), "timestamp": time.time(),
            "strategy": "pump_market_tp_only_retry", "tp_only": True,
        }
        with lock:
            state.setdefault("pending_smart_orders", {})[client_order_id] = record
        _persist_managed_entries()
        logger.critical(
            f"[PumpOrder] {symbol} filled without confirmed final TP; "
            f"durable retry retained as {client_order_id}"
        )
    except Exception as placement_exc:
        # Local post-only quote validation proves no request was submitted.
        if isinstance(placement_exc, ValueError) and "post-only" in str(placement_exc):
            logger.info(f"[PumpOrder] {symbol} rejected before submit: {placement_exc}")
        else:
            try:
                result = _query_order_by_client_id(
                    exchange, symbol, client_order_id
                )
                accepted = _order_was_accepted(result)
                logger.warning(
                    f"[PumpOrder] {symbol} placement raised but reconciled "
                    f"clientId={client_order_id} status={result.get('status', '')}"
                )
            except Exception as reconcile_exc:
                absent = _binance_order_absent(reconcile_exc)
                if order_type == "MARKET":
                    try:
                        accepted = _get_live_position_amt(exchange, symbol) != 0
                    except Exception:
                        accepted = not absent
                else:
                    # An inconclusive LIMIT query must remain owned so a late
                    # exchange acknowledgement cannot become an orphan.
                    accepted = not absent
                if accepted:
                    result = {
                        "status": "UNKNOWN",
                        "origClientOrderId": client_order_id,
                    }
                logger.warning(
                    f"[PumpOrder] {symbol} reconciliation "
                    f"{'retained' if accepted else 'absent'}: {reconcile_exc}"
                )

    if accepted and order_type == "LIMIT":
        info = dict(limit_metadata or {})
        info.update({
            "entry_price": float((result or {}).get("price", 0) or price),
            "qty": quantity,
            "order_id": (result or {}).get("orderId"),
            "client_order_id": client_order_id,
            "ts": time.time(),
        })
        with lock:
            state.setdefault("pump_limit_orders", {})[symbol] = info

    _finish_pump_reservation(
        prepared,
        placed=accepted,
        in_trade=(order_type == "MARKET"),
    )
    if protection_pending:
        return False
    return result if accepted else False


def _emergency_flatten(exchange, symbol: str, attempts: int = 5) -> bool:
    """Retry a reduce-only flatten and verify Binance reports the symbol flat."""
    for attempt in range(1, attempts + 1):
        try:
            live_amt = _get_live_position_amt(exchange, symbol)
            if live_amt == 0:
                return True
            close_side = "SELL" if live_amt > 0 else "BUY"
            exchange.place_market_order(
                symbol, close_side, abs(live_amt), reduce_only=True
            )
            time.sleep(0.25)
        except Exception as exc:
            logger.error(
                f"[EmergencyClose] {symbol} attempt {attempt}/{attempts}: {exc}"
            )
            time.sleep(0.25)
    try:
        return _get_live_position_amt(exchange, symbol) == 0
    except Exception:
        return False


def _recover_unprotected_position(exchange, notifier, symbol: str,
                                  source: str) -> bool:
    """Flatten an entry whose SL failed; alert loudly if exposure remains."""
    flattened = _emergency_flatten(exchange, symbol)
    if flattened:
        _remove_entry_cache(symbol)
        _set_local_position_amt(symbol, 0.0)
        _pump_entry_coordinator.mark_flat(
            symbol, getattr(config, "PUMP_ENTRY_COOLDOWN_SEC", 7)
        )
        logger.error(f"[{source}] SL failed {symbol}; emergency position verified flat")
        return True

    # Keep entry cache/state so max-loss monitoring still sees the exposure.
    logger.critical(
        f"[{source}] UNPROTECTED POSITION {symbol}: emergency flatten unverified"
    )
    try:
        notifier.telegram.send(
            f"🚨 <b>KHẨN CẤP: {symbol} CHƯA CÓ SL</b>\n"
            f"Nguồn: {source}\n"
            f"Đóng reduce-only 5 lần nhưng chưa xác nhận flat.\n"
            f"Kiểm tra Binance ngay!\n"
            f"⏰ {datetime.now().strftime('%H:%M:%S')}"
        )
    except Exception:
        pass
    return False


def _cleanup_pump_limits_on_startup(exchange, notifier) -> int:
    """Cancel only pump-owned retest LIMITs before volatile metadata resets.

    Any partial fill is flattened after the exact remainder is cancelled. An
    unresolved cancellation aborts startup, which is safer than allowing an
    old order to fill without its SL/TP plan. Unrelated manual/scan LIMITs are
    deliberately untouched.
    """
    all_orders = exchange._get("/fapi/v1/openOrders", signed=True)
    owned = [
        order for order in all_orders
        if (
            not _is_reduce_only_order(order)
            and str(order.get("type", "")).upper() == "LIMIT"
            and str(order.get("clientOrderId", order.get("origClientOrderId", "")))
            .startswith(PUMP_LIMIT_CLIENT_PREFIX)
        )
    ]
    for order in owned:
        symbol = order.get("symbol", "")
        order_id = order.get("orderId")
        client_id = str(
            order.get("clientOrderId", order.get("origClientOrderId", ""))
        )
        try:
            reconciled = exchange._delete(
                "/fapi/v1/order", {"symbol": symbol, "orderId": order_id}
            )
        except Exception as cancel_exc:
            try:
                reconciled = _query_order_by_client_id(exchange, symbol, client_id)
            except Exception as query_exc:
                raise RuntimeError(
                    f"cannot reconcile pump LIMIT {symbol}/{client_id}: "
                    f"cancel={cancel_exc}; query={query_exc}"
                ) from query_exc

        status = str((reconciled or {}).get("status", "")).upper()
        executed = float((reconciled or {}).get("executedQty", 0) or 0)
        if status in {"NEW", "PARTIALLY_FILLED"}:
            raise RuntimeError(
                f"pump LIMIT remains open after startup cancel: {symbol}/{client_id}"
            )

        live_amt = _get_live_position_amt(exchange, symbol)
        if executed > 0 or live_amt != 0:
            logger.critical(
                f"[Startup] Pump LIMIT {symbol} had fill qty={executed}; "
                "flattening before startup"
            )
            flattened = _emergency_flatten(exchange, symbol)
            try:
                notifier.telegram.send(
                    f"🚨 <b>PUMP LIMIT RECOVERY: {symbol}</b>\n"
                    f"Startup found a partial/filled old pump order "
                    f"(qty={executed:g}). Remaining LIMIT was cancelled; "
                    f"position flatten={'OK' if flattened else 'FAILED'}."
                )
            except Exception:
                pass
            if not flattened:
                raise RuntimeError(
                    f"unprotected pump position could not be flattened: {symbol}"
                )
        logger.info(f"[Startup] Cancelled pump-owned LIMIT {symbol}/{client_id}")
    return len(owned)


def _set_local_position_amt(symbol: str, amount: float) -> None:
    """Immediately reflect a successful close instead of waiting for sync."""
    with lock:
        updated = []
        for pos in state.get("open_positions", []):
            if pos.get("symbol") != symbol:
                updated.append(pos)
                continue
            if abs(amount) > 0:
                current = dict(pos)
                current["positionAmt"] = str(amount)
                updated.append(current)
        state["open_positions"] = updated


def _append_trade(trade: dict):
    """
    Append trade vào trade_log và save_history ngay — không mất khi restart.
    Dùng RLock nên an toàn khi gọi từ bên trong with lock.
    save_history chạy NGOÀI lock (chỉ snapshot list), tránh block Flask.
    """
    from trade_history import save_history
    with lock:
        state["trade_log"].append(trade)
        snapshot = list(state["trade_log"])
    # save ngoài lock — trade_history.py có _history_lock riêng
    save_history(snapshot)

# Guard chống double entry — set các symbol đang trong quá trình xử lý order
_executing_symbols: set = set()

# ── ENTRY CACHE — lưu entry price ngay sau place_market_order ──
# open_positions được sync mỗi ~10-15s, trong khoảng đó WS max loss check
# không có data → lệnh có thể lỗ vượt ngưỡng mà không bị cắt.
# _entry_cache được set NGAY sau place_market_order, không cần đợi sync.
# {symbol: {"entry": float, "side": "LONG"/"SHORT", "qty": float}}
_entry_cache: dict = {}

def _cache_entry(symbol: str, side: str, entry: float, qty: float):
    """Ghi nhớ entry ngay sau khi đặt lệnh thành công."""
    _entry_cache[symbol] = {"entry": entry, "side": side, "qty": qty}

def _remove_entry_cache(symbol: str):
    """Xóa cache khi lệnh đóng."""
    _entry_cache.pop(symbol, None)

# ============================================================
# DASHBOARD
# ============================================================
# Bật ANSI escape codes trên Windows
if os.name == "nt":
    import ctypes
    kernel32 = ctypes.windll.kernel32
    kernel32.SetConsoleMode(kernel32.GetStdHandle(-11), 7)

_dashboard_initialized = False

def clear():
    os.system("cls" if os.name == "nt" else "clear")

def print_dashboard():
    import io
    _buf = io.StringIO()
    _real_stdout = sys.stdout
    sys.stdout = _buf
    with lock: s = dict(state); tlog = list(state["trade_log"]); grids = dict(state.get("grids", {}))
    W = 58
    def row(t=""): return f"║  {t:<{W-4}}║"
    now = datetime.now().strftime("%H:%M:%S")

    closed = [t for t in tlog if t["status"] == "CLOSED"]
    closed_real = [t for t in closed if abs(t.get("pnl_usdt", 0)) > 0.001]
    total_pnl = sum(t.get("pnl_usdt", 0) for t in closed_real)
    wins  = sum(1 for t in closed_real if t.get("pnl_usdt", 0) > 0)
    loss  = len(closed_real) - wins
    wr    = wins / len(closed_real) * 100 if closed_real else 0
    avg_win  = sum(t.get("pnl_usdt",0) for t in closed_real if t.get("pnl_usdt",0)>0) / max(wins,1)
    avg_loss = sum(t.get("pnl_usdt",0) for t in closed_real if t.get("pnl_usdt",0)<=0) / max(loss,1)
    pnl_icon = "📈" if total_pnl >= 0 else "📉"

    # Số coin đang scan
    from scanner import WATCHLIST as _wl
    n_scanning = len(_wl)

    clear()
    print("╔" + "═"*W + "╗")
    print("║" + " 🤖  MULTI-COIN BOT — BINANCE FUTURES ".center(W) + "║")
    print("╠" + "═"*W + "╣")
    print(row(f"🕐 {now}   💼 Balance: ${s['balance']:,.2f} USDT"))
    print(row(f"🔍 Scanning: {n_scanning} coins  |  Scan #{s['scan_no']}  ({s['last_scan']})"))
    print(row(f"{pnl_icon} PnL: ${total_pnl:+.2f}  |  ✅{wins}W ❌{loss}L  WR:{wr:.0f}%"))

    # Liq tracker status
    liq_data = s.get("liq_data", {})
    liq_ws   = s.get("liq_connected", False)
    ws_icon  = "🟢" if liq_ws else "🔴"
    if liq_data:
        liq_parts = [f"{sym.replace('USDT','')}:${v/1e6:.1f}M" for sym,v in list(liq_data.items())[:4]]
        print(row(f"{ws_icon} LiqWS  |  " + "  ".join(liq_parts)))
    else:
        print(row(f"{ws_icon} LiqWS: {'connected, warming up...' if liq_ws else 'connecting...'}"))

    # Split positions đang chờ/mở
    splits = s.get("split_positions", {})
    if splits:
        print("╠" + "═"*W + "╣")
        print("║" + " ⚡  SPLIT POSITIONS (LIQ STRATEGY) ".center(W) + "║")
        for sym_sp, sp in splits.items():
            f1 = "✅" if sp.filled1 else "⏳"
            f2 = "✅" if sp.filled2 else "⏳"
            icon = "🟢" if sp.direction == "LONG" else "🔴"
            print(row(
                f"{icon}{sym_sp:<10} {sp.direction:<5} "
                f"E1:{f1}${sp.entry1:.2f}  E2:{f2}${sp.entry2:.2f}  "
                f"SL:${sp.sl:.2f}  TP:${sp.tp:.2f}"
            ))
    if closed_real:
        rr_color = "🟢" if avg_win > abs(avg_loss) else "🔴"
        print(row(f"{rr_color} Avg Win: ${avg_win:+.2f}  |  Avg Loss: ${avg_loss:+.2f}  |  RR:{abs(avg_win/avg_loss):.1f}x" if avg_loss != 0 else f"Avg Win: ${avg_win:+.2f}"))
    print("╠" + "═"*W + "╣")

    # --- Tất cả positions đang mở (đọc từ Binance) ---
    open_positions = s.get("open_positions", [])
    if open_positions:
        total_unrealized = sum(p.get("_pnl", 0.0) for p in open_positions)
        pnl_icon2 = "📈" if total_unrealized >= 0 else "📉"
        print("║" + f" 📌  {len(open_positions)} LỆNH ĐANG MỞ  |  {pnl_icon2} Unrealized: ${total_unrealized:+.2f} ".center(W) + "║")
        print(row(f"{'Coin':<10} {'Side':<5} {'Entry':>8} {'Mark':>8} {'PnL$':>8} {'%':>6} {'Lev'}"))
        print(row("─"*(W-6)))
        for p in open_positions:
            sym   = p["symbol"]
            amt   = float(p["positionAmt"])
            entry = float(p["entryPrice"])
            mark  = p.get("_mark", s["prices"].get(sym, entry))
            pnl   = p.get("_pnl", 0.0)
            pct   = p.get("_pct", 0.0)
            lev   = p.get("_lev", config.LEVERAGE)
            side  = "LONG" if amt > 0 else "SHORT"
            icon  = "🟢" if side=="LONG" else "🔴"
            print(row(f"{icon}{sym:<9} {side:<5} ${entry:>7.4f} ${mark:>7.4f} ${pnl:>+7.2f} {pct:>+5.1f}% {lev}x"))
    elif s["position"]:
        # Fallback: dùng state nội bộ
        cp = s["prices"].get(s["symbol"], s["entry"])
        pnl_pct = (cp-s["entry"])/s["entry"]*100 if s["position"]=="LONG" else (s["entry"]-cp)/s["entry"]*100
        pnl_usd = pnl_pct/100*s["entry"]*config.LEVERAGE
        pnl_icon2 = "📈" if pnl_usd >= 0 else "📉"
        side_tag = "🟢 LONG" if s["position"]=="LONG" else "🔴 SHORT"
        sl_dist_pct = abs(cp-s["sl"])/cp*100 if cp else 0
        tp_dist_pct = abs(s["tp"]-cp)/cp*100 if cp else 0
        progress = min(abs(cp-s["entry"])/abs(s["tp"]-s["entry"]),1.0) if s["tp"]!=s["entry"] else 0
        prog_bar = "█"*int(progress*10) + "░"*(10-int(progress*10))
        print("║" + " 📌  LỆNH ĐANG MỞ (REALTIME) ".center(W) + "║")
        print(row(f"Coin     : {s['symbol']}   {side_tag}   {config.LEVERAGE}x"))
        print(row(f"Entry    : ${s['entry']:.4f}   ▶  Giá HT: ${cp:.4f}"))
        print(row(f"🛑 SL    : ${s['sl']:.4f}   (còn {sl_dist_pct:.2f}% đến SL)"))
        print(row(f"🎯 TP    : ${s['tp']:.4f}   (còn {tp_dist_pct:.2f}% đến TP)"))
        print(row(f"📦 Qty   : {s['qty']}   (~${s['qty']*s['entry']:,.2f} USDT)"))
        print(row(f"Progress : [{prog_bar}] {progress*100:.0f}%"))
        print(row(f"{pnl_icon2} PnL    : ${pnl_usd:+.2f}  ({pnl_pct:+.2f}%)  x{config.LEVERAGE}"))
    else:
        pass  # Sẽ hiện ở dưới cùng

    print("╠" + "═"*W + "╣")

    # --- Giá realtime 4 coin/dòng ---
    print("║" + " 💹  GIÁ REALTIME ".center(W) + "║")
    prices = s["prices"]
    for i in range(0, len(WATCHLIST), 4):
        parts = []
        for sym in WATCHLIST[i:i+4]:
            p = prices.get(sym, 0)
            name = sym.replace("USDT","")
            if p >= 1000:   parts.append(f"{name:<5}${p:>9,.0f}")
            elif p >= 1:    parts.append(f"{name:<5}${p:>8.3f}")
            else:           parts.append(f"{name:<5}${p:>9.5f}")
        print(row("  ".join(parts)))

    print("╠" + "═"*W + "╣")

    # --- Top signals ---
    print("║" + f" 📊  TOP SIGNALS (scan {s['last_scan']}) ".center(W) + "║")
    if s["candidates"]:
        for c in s["candidates"][:5]:
            filled  = int(c.score / 10)
            bar     = "█" * filled + "░" * (10 - filled)
            pct     = c.score          # score 0-100 = %
            if c.signal == "LONG":
                tag   = "\033[92m▲LONG \033[0m"   # xanh lá
                bar_c = f"\033[92m{bar}\033[0m"
                pct_c = f"\033[92m{pct:.0f}%\033[0m"
            else:
                tag   = "\033[91m▼SHORT\033[0m"   # đỏ
                bar_c = f"\033[91m{bar}\033[0m"
                pct_c = f"\033[91m{pct:.0f}%\033[0m"
            # RSI màu theo mức
            if c.rsi >= 65:
                rsi_c = f"\033[91mRSI={c.rsi}\033[0m"   # đỏ = overbought
            elif c.rsi <= 35:
                rsi_c = f"\033[92mRSI={c.rsi}\033[0m"   # xanh = oversold
            else:
                rsi_c = f"\033[93mRSI={c.rsi}\033[0m"   # vàng = neutral
            sym = c.symbol.replace("USDT", "")
            line = f"{sym:<10} {tag} [{bar_c}] {pct_c} {rsi_c}"
            print("║  " + line)
    else:
        print(row("Chưa có coin nào đủ điểm"))

    print("╠" + "═"*W + "╣")

    # --- Thống kê lãi lỗ ---
    closed    = [t for t in tlog if t["status"] == "CLOSED"]
    wins      = sum(1 for t in closed if t.get("pnl_usdt", 0) > 0)
    losses    = len(closed) - wins
    total_pnl = sum(t.get("pnl_usdt", 0) for t in closed)
    unrealized = sum(p.get("_pnl", 0) for p in s.get("open_positions", []))
    winrate   = wins / len(closed) * 100 if closed else 0
    pnl_icon  = "📈" if total_pnl >= 0 else "📉"

    print("║" + " 💰  THỐNG KÊ LÃI LỖ ".center(W) + "║")
    print(row(f"Realized : ${total_pnl:+.2f}   Unrealized: ${unrealized:+.2f}   Tổng: ${total_pnl+unrealized:+.2f}"))
    print(row(f"Lệnh: {len(closed)}  ✅{wins} win  ❌{losses} loss  WinRate: {winrate:.0f}%"))

    # Grid bots status
    grids_local = s.get("grids", {})
    if grids_local:
        grid_profit = sum(g.get_status()["total_profit"] for g in grids_local.values())
        grid_trades = sum(g.get_status()["trade_count"] for g in grids_local.values())
        print(row(f"🔲 Grid: {len(grids_local)} bots  {grid_trades} trades  Profit: ${grid_profit:+.4f}"))
        for sym_g, g in grids_local.items():
            st = g.get_status()
            print(row(f"  {sym_g:<12} ${st['lower']:.2f}-${st['upper']:.2f}  {st['trade_count']}t  ${st['total_profit']:+.4f}"))
    print("║" + " 📋  LỊCH SỬ LỆNH ".center(W) + "║")
    if closed:
        # Lọc lệnh có PnL thực (bỏ lệnh $0.00 từ Binance sync)
        closed_real = [t for t in closed if abs(t.get("pnl_usdt", 0)) > 0.001]
        # Sort gần nhất lên đầu
        closed_sorted = sorted(closed_real, key=lambda t: t.get("time", ""), reverse=True)
        wins_r  = sum(1 for t in closed_real if t.get("pnl_usdt", 0) > 0)
        loss_r  = sum(1 for t in closed_real if t.get("pnl_usdt", 0) <= 0)
        wr      = wins_r / len(closed_real) * 100 if closed_real else 0
        print(row(f"Tổng: {len(closed_real)}  ✅{wins_r}W ❌{loss_r}L  WR:{wr:.0f}%  PnL: ${total_pnl:+.2f}"))
        print(row("─"*(W-6)))
        print(row(f"{'#':<3} {'Coin':<10} {'Side':<5} {'Entry':>8} {'Close':>8} {'PnL$':>8} {'%':>6} {'Giờ':>5}"))
        print(row("─"*(W-6)))
        for i, t in enumerate(closed_sorted, 1):
            p       = t.get("pnl_usdt", 0)
            pct     = t.get("pnl_pct", 0)
            close_p = t.get("close", 0)
            icon    = "✅" if p > 0 else "❌"
            sym     = t['symbol'].replace("USDT","")
            # Màu % lời/lỗ
            if p > 0:
                pct_str = f"\033[92m+{pct:.1f}%\033[0m"
                pnl_str = f"\033[92m${p:+.2f}\033[0m"
            else:
                pct_str = f"\033[91m{pct:.1f}%\033[0m"
                pnl_str = f"\033[91m${p:+.2f}\033[0m"
            print("║  " + f"{icon}{i:<2} {sym:<9} {t['side']:<5} ${t['entry']:>7.4f} ${close_p:>7.4f} {pnl_str:>8} {pct_str:>6} {t['time'][11:16]}")
        # Dòng tổng kết avg %
        avg_win_pct  = sum(t.get("pnl_pct",0) for t in closed_real if t.get("pnl_pct",0)>0) / max(wins,1)
        avg_loss_pct = sum(t.get("pnl_pct",0) for t in closed_real if t.get("pnl_pct",0)<=0) / max(loss,1)
        print(row("─"*(W-6)))
        print("║  " + f"\033[92m✅ Avg lời: +{avg_win_pct:.2f}%\033[0m  |  \033[91m❌ Avg lỗ: {avg_loss_pct:.2f}%\033[0m  |  WR: {wr:.0f}%")
    else:
        print(row("Chưa có lệnh nào được đóng"))

    # --- Status dưới cùng ---
    print("╠" + "═"*W + "╣")
    if not s["position"] and not s.get("open_positions"):
        print("║" + " 💤  CHƯA CÓ LỆNH — Đang quét thị trường... ".center(W) + "║")
        print(row(f"  Last scan: {s['last_scan']}   |   Next scan: ~60s   |   Leverage: {config.LEVERAGE}x   |   Max: ${config.MAX_ORDER_USDT}"))
    else:
        print(row(f"  ✅ Bot đang chạy   |   Last scan: {s['last_scan']}   |   {config.LEVERAGE}x   |   Max ${config.MAX_ORDER_USDT}/lệnh"))

    print("╚" + "═"*W + "╝")
    print("  ⌨️  Ctrl+C để dừng  |  Telegram: /help")

    # Restore stdout trước, clear sau, rồi mới write — đúng thứ tự
    sys.stdout = _real_stdout
    output = _buf.getvalue()
    clear()
    sys.stdout.write(output)
    sys.stdout.flush()

# ============================================================
# THREAD 0: Dashboard refresh mỗi 1 giây (độc lập)
# ============================================================
def dashboard_updater():
    if not sys.stdout.isatty():
        return
    while state["running"]:
        try:
            print_dashboard()
        except Exception:
            pass
        time.sleep(1)  # Cập nhật mỗi 1 giây cho realtime

# ============================================================
# THREAD 1a: Giá realtime qua WebSocket (cập nhật mỗi 100ms)
# ============================================================
# THREAD 1a: Giá realtime qua WebSocket (cập nhật mỗi 100ms)
# + PUMP SPIKE DETECTOR gắn thẳng vào WS — phát hiện trong < 1s
# ============================================================

# ── Pump spike tracker — theo dõi % thay đổi giá theo thời gian ──
# {symbol: {"prices": [deque of (ts, price)], "alerted": bool, "alert_ts": float}}
_pump_spike_tracker: dict = {}
_SPIKE_WINDOW_SEC   = 5     # cửa sổ 5 giây — dev pump xảy ra trong vài giây
_SPIKE_MIN_PCT      = 3.0   # tăng >= 3% trong 5s → nghi ngờ pump
_SPIKE_CONFIRM_PCT  = 5.0   # tăng >= 5% trong 5s → xác nhận, SHORT ngay không cần indicators
_SPIKE_COOLDOWN_SEC = 120   # 2 phút không spam cùng coin
_SPIKE_WATCH_ALERT_COOLDOWN_SEC = 900   # tin "chỉ theo dõi": tối đa 1 lần / 15 phút / coin
_spike_watch_alert_last: dict = {}      # {symbol: (ts, tiers)}

# ── Dump detector — phát hiện dump nhanh để SHORT sớm ──
# Dùng chung WS price history, KHÔNG cần REST call thêm
_DUMP_WINDOW_SEC    = 30    # cửa sổ 30s để tính % drop
_DUMP_MIN_PCT       = 3.0   # drop >= 3% trong 30s → nghi ngờ dump
_DUMP_CONFIRM_PCT   = 5.0   # drop >= 5% → SHORT ngay (không cần indicators)
_DUMP_COOLDOWN_SEC  = 120   # 2 phút cooldown
_dump_tracker: dict = {}    # {symbol: {"alert_ts": float, "ws_low": float}}


def _ws_apply_exact_pump_high(sym: str, high_price: float, now: float,
                              exchange_ref, notifier_ref) -> bool:
    """Merge a live 1m-kline high into an already armed pump cycle.

    Binance updates kline highs about four times per second, which captures
    sub-second trade wicks that the 1-second mark-price stream can miss. This
    function never confirms a pullback or starts an entry by itself.
    """
    tracker = _pump_spike_tracker.get(sym)
    if not tracker or not tracker.get("active") or high_price <= 0:
        return False
    old_high = float(tracker.get("ws_high", 0.0))
    if high_price <= old_high:
        return False
    with lock:
        strong_symbols = set(state.get("pump_watch_coins", []))
    strong_threshold = getattr(config, "PUMP_WS_STRONG_RISE_PCT", 30.0)
    was_strong = sym in strong_symbols or float(
        tracker.get("pump_pct", 0.0)
    ) >= strong_threshold
    tracker["ws_high"] = high_price
    tracker["ws_high_ts"] = now
    tracker["below_peak_ticks"] = 0
    pump_low = float(tracker.get("pump_low", high_price))
    if pump_low > 0:
        tracker["pump_pct"] = (high_price - pump_low) / pump_low * 100
    is_strong_now = sym in strong_symbols or float(
        tracker.get("pump_pct", 0.0)
    ) >= strong_threshold
    if is_strong_now and not was_strong:
        tracker["analysis_ts"] = now
        tracker["last_analysis_tier"] = "strong"
        logger.info(
            f"[WS-Pump] {sym}: upgraded light→strong from exact kline high "
            f"+{tracker['pump_pct']:.1f}% high=${high_price:.8g}"
        )
        import threading as _th
        _th.Thread(
            target=_ws_spike_full_analysis,
            args=(sym, high_price, tracker["pump_pct"], exchange_ref, notifier_ref),
            daemon=True,
        ).start()
    return True


def _build_price_ws_streams(all_symbols, pump_symbols) -> str:
    """Build mark-price streams plus exact 1m highs for pump symbols."""
    all_syms = list(dict.fromkeys(str(s).lower() for s in all_symbols if s))
    pump_syms = list(dict.fromkeys(str(s).lower() for s in pump_symbols if s))
    streams = [f"{symbol}@markPrice@1s" for symbol in all_syms]
    streams.extend(f"{symbol}@kline_1m" for symbol in pump_syms)
    return "/".join(streams)


def _fresh_pump_cycle_high(symbol: str, now: float | None = None) -> float:
    """Return a cycle high only while it remains inside the WS lookback."""
    tracker = _pump_spike_tracker.get(symbol, {})
    high = float(tracker.get("ws_high", 0.0))
    high_ts = float(tracker.get("ws_high_ts", 0.0))
    if high <= 0 or high_ts <= 0:
        return 0.0
    current_time = time.time() if now is None else float(now)
    max_age = getattr(config, "PUMP_WS_LOOKBACK_SECONDS", 1200)
    return high if 0 <= current_time - high_ts <= max_age else 0.0


def _pump_peak_speed(prices, peak_ts: float, peak_price: float) -> float:
    """% giá bay lên trong PUMP_WS_SPEED_WINDOW_SEC giây ngay trước đỉnh.
    Đỉnh thật của pump thường là cú bay rất nhanh rồi rơi rất nhanh."""
    window = getattr(config, "PUMP_WS_SPEED_WINDOW_SEC", 60)
    lows = [p for t, p in prices if peak_ts - window <= t <= peak_ts]
    lo = min(lows) if lows else peak_price
    return (peak_price / lo - 1) * 100 if lo > 0 else 0.0


def _ws_pump_spike_check(sym: str, price: float, exchange_ref, notifier_ref):
    """Track pump cycles and trigger a realtime SHORT after a fresh pullback.

    The WS callback only performs in-memory calculations. Exchange calls run in
    a daemon thread so the price stream is never blocked.
    """
    from collections import deque
    import time as _t

    now = _t.time()
    with lock:
        nhe_symbols = set(state.get("pump_nhe_coins", []))
        strong_symbols = set(state.get("pump_watch_coins", []))
        has_open_position = any(
            p.get("symbol") == sym
            and abs(float(p.get("positionAmt", 0))) > 0
            for p in state.get("open_positions", [])
        )
    if sym not in nhe_symbols and sym not in strong_symbols:
        return

    tracker = _pump_spike_tracker.get(sym)
    if tracker is None:
        tracker = {
            "prices": deque(maxlen=1500),       # ~20-25 phút @ markPrice 1s
            "active": False,
            "alert_ts": 0.0,
            "analysis_ts": 0.0,
            "ws_high": price,
            "ws_high_ts": now,
            "pump_low": price,
            "pump_pct": 0.0,
            "below_peak_ticks": 0,
            "entry_pending": False,
            "rearm_high": 0.0,
            "last_short_ts": 0.0,
            "last_price": price,
            # Keep the rolling move across a rejected pullback. A stair-step
            # pump must not be split into several unrelated light pumps.
            "invalidated_high": 0.0,
            "last_analysis_tier": "",
        }
        _pump_spike_tracker[sym] = tracker

    prices = tracker["prices"]
    prices.append((now, price))
    lookback_sec = getattr(config, "PUMP_WS_LOOKBACK_SECONDS", 1200)
    cutoff = now - lookback_sec
    while prices and prices[0][0] < cutoff:
        prices.popleft()

    # While a position exists, only advance the re-arm reference. Never build
    # another entry trigger behind an already-open trade.
    if has_open_position:
        if price > float(tracker.get("ws_high", 0.0)):
            tracker["ws_high"] = price
            tracker["ws_high_ts"] = now
        tracker["rearm_high"] = max(
            float(tracker.get("rearm_high", 0.0)),
            float(tracker.get("ws_high", price)),
        )
        tracker["active"] = False
        tracker["below_peak_ticks"] = 0
        tracker["last_price"] = price
        return

    if len(prices) < 3:
        tracker["last_price"] = price
        return

    previous_price = float(tracker.get("last_price", price))
    tracker["last_price"] = price

    # A finished trade is only re-armed after a genuinely new pump high.
    rearm_high = float(tracker.get("rearm_high", 0.0))
    rearm_pct = getattr(config, "PUMP_WS_REARM_NEW_HIGH_PCT", 2.0)
    if not tracker.get("active") and rearm_high > 0:
        if price < rearm_high * (1 + rearm_pct / 100):
            return
        tracker["rearm_high"] = 0.0
        prices.clear()
        prices.append((now, price))
        tracker["pump_low"] = price
        tracker["ws_high"] = price
        tracker["ws_high_ts"] = now
        tracker["active"] = True
        tracker["below_peak_ticks"] = 0
        logger.info(
            f"[WS-Pump] {sym}: re-armed on new high ${price:.6g} "
            f"(+{rearm_pct:.1f}% above prior cycle)"
        )
        return

    if not tracker.get("active"):
        window_low = min(p for _, p in prices)
        window_high = max(p for _, p in prices)
        if window_low <= 0:
            return

        # Preserve the rolling low after an invalid pullback, but only re-arm
        # after a genuinely new high. This keeps stair-step pumps together
        # without repeatedly processing the same stale peak.
        invalidated_high = float(tracker.get("invalidated_high", 0.0))
        if invalidated_high > 0 and window_high <= invalidated_high:
            return

        pump_pct = (window_high - window_low) / window_low * 100
        rise_threshold = (
            getattr(config, "PUMP_PRICE_RISE_PCT", 15.0)
            if sym in strong_symbols
            else getattr(config, "PUMP_NHE_PRICE_RISE_PCT", 10.0)
        )
        near_high_pct = (window_high - price) / window_high * 100
        if pump_pct < rise_threshold or near_high_pct > 1.0:
            return

        high_ts = max(prices, key=lambda item: item[1])[0]
        is_strong_arm = sym in strong_symbols or pump_pct >= getattr(
            config, "PUMP_WS_STRONG_RISE_PCT", 30.0
        )
        arm_tier = "strong" if is_strong_arm else "light"
        tracker.update({
            "active": True,
            "pump_low": window_low,
            "pump_pct": pump_pct,
            "ws_high": window_high,
            "ws_high_ts": high_ts,
            "peak_speed": _pump_peak_speed(prices, high_ts, window_high),
            "below_peak_ticks": 1 if price < window_high else 0,
            "invalidated_high": 0.0,
        })
        logger.info(
            f"[WS-Pump] {sym}: armed {arm_tier} +{pump_pct:.1f}% "
            f"low=${window_low:.6g} high=${window_high:.6g}"
        )

        # Re-analyze immediately when one cumulative move upgrades from light
        # to strong, even if its light analysis ran less than 60 seconds ago.
        analysis_due = (
            now - tracker.get("analysis_ts", 0.0) >= 60
            or (
                arm_tier == "strong"
                and tracker.get("last_analysis_tier") != "strong"
            )
        )
        if analysis_due:
            tracker["analysis_ts"] = now
            tracker["last_analysis_tier"] = arm_tier
            import threading as _th
            _th.Thread(
                target=_ws_spike_full_analysis,
                args=(sym, price, pump_pct, exchange_ref, notifier_ref),
                daemon=True,
            ).start()
        return

    # Active cycle: every new high resets pullback confirmation.
    if price >= tracker.get("ws_high", price):
        strong_threshold = getattr(config, "PUMP_WS_STRONG_RISE_PCT", 30.0)
        was_strong = sym in strong_symbols or float(
            tracker.get("pump_pct", 0.0)
        ) >= strong_threshold
        tracker["ws_high"] = price
        tracker["ws_high_ts"] = now
        tracker["below_peak_ticks"] = 0
        tracker["peak_speed"] = _pump_peak_speed(prices, now, price)
        pump_low = float(tracker.get("pump_low", price))
        if pump_low > 0:
            tracker["pump_pct"] = (price - pump_low) / pump_low * 100

        is_strong_now = sym in strong_symbols or float(
            tracker.get("pump_pct", 0.0)
        ) >= strong_threshold
        if is_strong_now and not was_strong:
            tracker["analysis_ts"] = now
            tracker["last_analysis_tier"] = "strong"
            logger.info(
                f"[WS-Pump] {sym}: upgraded light→strong "
                f"+{tracker['pump_pct']:.1f}%"
            )
            import threading as _th
            _th.Thread(
                target=_ws_spike_full_analysis,
                args=(sym, price, tracker["pump_pct"], exchange_ref, notifier_ref),
                daemon=True,
            ).start()
        return

    ws_high = float(tracker.get("ws_high", price))
    drawdown_pct = (ws_high - price) / ws_high * 100 if ws_high > 0 else 0.0
    tracker["below_peak_ticks"] = tracker.get("below_peak_ticks", 0) + 1
    pump_pct = float(tracker.get("pump_pct", 0.0))

    # Strong-list coins and >=30% moves need more wick room than light pumps.
    is_strong = sym in strong_symbols or pump_pct >= getattr(
        config, "PUMP_WS_STRONG_RISE_PCT", 30.0
    )
    tier = "strong" if is_strong else "light"
    pullback_pct = getattr(
        config,
        "PUMP_WS_STRONG_PULLBACK_PCT" if is_strong else "PUMP_WS_LIGHT_PULLBACK_PCT",
        1.5 if is_strong else 0.6,
    )
    max_drop_pct = getattr(
        config,
        "PUMP_WS_STRONG_MAX_ENTRY_DROP_PCT" if is_strong else "PUMP_WS_LIGHT_MAX_ENTRY_DROP_PCT",
        6.0 if is_strong else 3.0,
    )
    max_peak_age = getattr(
        config,
        "PUMP_WS_STRONG_PEAK_MAX_AGE_SEC" if is_strong else "PUMP_WS_LIGHT_PEAK_MAX_AGE_SEC",
        12.0 if is_strong else 8.0,
    )
    peak_age = now - float(tracker.get("ws_high_ts", 0.0))

    if drawdown_pct > max_drop_pct or peak_age > max_peak_age:
        logger.info(
            f"[WS-Pump-Skip] {sym} {tier}: late entry "
            f"drop={drawdown_pct:.2f}% age={peak_age:.1f}s"
        )
        tracker["active"] = False
        tracker["below_peak_ticks"] = 0
        tracker["invalidated_high"] = ws_high
        # Keep the 20-minute price history. A later new high may turn this
        # rejected light leg into one cumulative strong stair-step pump.
        return

    auto_short = (
        getattr(config, "PUMP_AUTO_SHORT", False)
        if is_strong
        else getattr(config, "PUMP_NHE_AUTO_SHORT", False)
    )
    confirm_ticks = getattr(config, "PUMP_WS_CONFIRM_TICKS", 2)
    min_speed = getattr(
        config,
        "PUMP_WS_STRONG_MIN_SPEED_PCT" if is_strong else "PUMP_WS_LIGHT_MIN_SPEED_PCT",
        0.0,
    )
    if float(tracker.get("peak_speed", 0.0)) < min_speed:
        # Đỉnh lên chậm (pump bậc thang) → chưa phải đỉnh thật, không SHORT
        # nhịp giảm nhỏ; chờ cú bay nhanh tiếp theo.
        return
    if (
        not auto_short
        or tracker.get("entry_pending")
        or drawdown_pct < pullback_pct
        or tracker.get("below_peak_ticks", 0) < confirm_ticks
        or price > previous_price
    ):
        return

    with lock:
        open_syms = {
            p.get("symbol") for p in state.get("open_positions", [])
            if abs(float(p.get("positionAmt", 0))) > 0
        }
        if (
            sym in open_syms
            or sym in _executing_symbols
            or len(open_syms - _cap_exempt_symbols()) + len(_executing_symbols) >= config.MAX_OPEN_POSITIONS
        ):
            return
        _executing_symbols.add(sym)
        tracker["entry_pending"] = True

    logger.info(
        f"[WS-Pump-Trigger] {sym} {tier}: pump=+{pump_pct:.1f}% "
        f"pullback={drawdown_pct:.2f}% peak_age={peak_age:.1f}s"
    )
    import threading as _th
    _th.Thread(
        target=_ws_realtime_pump_short,
        args=(sym, price, ws_high, pump_pct, tier, exchange_ref, notifier_ref),
        daemon=True,
    ).start()


def _ws_realtime_pump_short(sym: str, entry_price: float, ws_high: float,
                             pump_pct: float, tier: str,
                             exchange_ref, notifier_ref):
    """Place one protected realtime pump SHORT after WS pullback confirmation."""
    import time as _t

    tracker = _pump_spike_tracker.get(sym, {})
    is_strong = tier == "strong"
    try:
        # Final authoritative check prevents races with REST/CTD/scanner entries.
        if _get_live_position_amt(exchange_ref, sym) != 0:
            logger.info(f"[WS-Pump-Skip] {sym}: live position already exists")
            return
        try:
            pending = exchange_ref._get(
                "/fapi/v1/openOrders", {"symbol": sym}, signed=True
            )
            if any(not o.get("reduceOnly", False) for o in pending):
                logger.info(f"[WS-Pump-Skip] {sym}: pending entry order exists")
                return
        except Exception as exc:
            logger.warning(f"[WS-Pump-Skip] {sym}: cannot verify pending orders: {exc}")
            return

        sl_buffer_pct = getattr(
            config,
            "PUMP_WS_STRONG_SL_BUFFER_PCT" if is_strong else "PUMP_WS_LIGHT_SL_BUFFER_PCT",
            6.0 if is_strong else 3.5,
        )
        light_fallback_pct = getattr(config, "PUMP_WS_LIGHT_TP_PCT", 8.0)
        strong_fallback_pct = getattr(config, "PUMP_WS_STRONG_TP_PCT", 15.0)
        pump_low = float(tracker.get("pump_low") or 0.0)
        from pump_detector import pump_retracement_targets
        light_tp, strong_tp, has_structure = pump_retracement_targets(
            entry_price,
            pump_low,
            light_fallback_pct=light_fallback_pct,
            strong_fallback_pct=strong_fallback_pct,
        )
        target_ratio = 0.786 if is_strong else 0.618
        tp_price = round(strong_tp if is_strong else light_tp, 8)
        sl_price = round(ws_high * (1 + sl_buffer_pct / 100), 8)
        risk = sl_price - entry_price
        reward = entry_price - tp_price
        rr = reward / risk if risk > 0 else 0.0
        min_rr = getattr(config, "PUMP_WS_MIN_RR", 1.5)
        if rr < min_rr:
            logger.info(
                f"[WS-Pump-Skip] {sym} {tier}: RR={rr:.2f}<{min_rr:.2f} "
                f"entry=${entry_price:.6g} high=${ws_high:.6g}"
            )
            return

        # Đòn bẩy riêng cho pump realtime (SL pump xa ~9% → 15x dễ thanh lý).
        pump_lev = int(getattr(config, "PUMP_WS_LEVERAGE", config.LEVERAGE))
        pump_lev = int(exchange_ref.set_leverage(sym, pump_lev) or pump_lev)
        qty = (config.MAX_ORDER_USDT * pump_lev) / entry_price
        try:
            step, _, decimals, _ = exchange_ref.get_qty_precision(sym)
            qty = max(round(int(qty / step) * step, decimals), step)
        except Exception:
            qty = round(qty, 3)
        if qty <= 0 or qty * entry_price < 5.0:
            logger.info(f"[WS-Pump-Skip] {sym}: order notional below $5")
            return

        try:
            revalidated_price = exchange_ref.get_ticker_price(sym)
        except Exception:
            revalidated_price = 0.0
        if not revalidated_price or revalidated_price <= 0:
            logger.info(f"[WS-Pump-Skip] {sym}: cannot revalidate current price")
            return
        prepared = _prepare_pump_short(
            exchange_ref, sym, f"ws_{tier}", ws_high,
            revalidated_price, entry_price,
        )
        if prepared and prepared[1].action == "LIMIT":
            # Giá đã rơi thấp hơn giá dự kiến = đúng chiều SHORT → vào MARKET
            # ở giá mới nếu chưa rơi quá xa đỉnh và RR vẫn đạt.
            max_drop_pct = getattr(
                config,
                "PUMP_WS_STRONG_MAX_ENTRY_DROP_PCT" if is_strong else "PUMP_WS_LIGHT_MAX_ENTRY_DROP_PCT",
                6.0 if is_strong else 3.0,
            )
            drop_now = (ws_high - revalidated_price) / ws_high * 100
            new_light_tp, new_strong_tp, new_has_structure = pump_retracement_targets(
                revalidated_price,
                pump_low,
                light_fallback_pct=light_fallback_pct,
                strong_fallback_pct=strong_fallback_pct,
            )
            new_tp = round(new_strong_tp if is_strong else new_light_tp, 8)
            new_rr = (revalidated_price - new_tp) / (sl_price - revalidated_price) \
                if sl_price > revalidated_price else 0.0
            if drop_now <= max_drop_pct and new_rr >= min_rr:
                entry_price, tp_price, rr = revalidated_price, new_tp, new_rr
                has_structure = new_has_structure
                prepared = (prepared[0], type(prepared[1])("MARKET", revalidated_price,
                            "falling_below_entry"), prepared[2])
            else:
                logger.info(f"[WS-Pump-Skip] {sym} {tier}: rơi {drop_now:.2f}% / RR={new_rr:.2f} sau khi kiểm tra lại giá")
        if not prepared or prepared[1].action != "MARKET":
            _finish_pump_reservation(prepared, placed=False)
            return
        placed_order = _place_reserved_pump_order(
            exchange_ref, prepared, sym, qty, order_type="MARKET",
            final_tp_price=tp_price,
        )
        if not placed_order:
            return
        _cache_entry(sym, "SHORT", entry_price, qty)
        _t.sleep(0.2)

        sl_ok = False
        for _attempt in range(3):
            try:
                exchange_ref.place_stop_loss_order(sym, "BUY", qty, sl_price)
                sl_ok = True
                break
            except Exception:
                _t.sleep(0.25)
        if not sl_ok:
            # Transition this cycle to the new-high barrier before releasing
            # reservations, even when emergency flattening encounters errors.
            tracker.update({
                "active": False,
                "entry_pending": False,
                "rearm_high": ws_high,
                "below_peak_ticks": 0,
            })
            flattened = _emergency_flatten(exchange_ref, sym, attempts=5)
            if flattened:
                _remove_entry_cache(sym)
                _set_local_position_amt(sym, 0.0)
                _pump_entry_coordinator.mark_flat(
                    sym, getattr(config, "PUMP_ENTRY_COOLDOWN_SEC", 7)
                )
                raise RuntimeError("SL placement failed; position verified flat")
            try:
                notifier_ref.telegram.send(
                    f"🚨 <b>KHẨN CẤP: {sym} SHORT CHƯA CÓ SL</b>\n"
                    f"Đã thử đóng reduce-only 5 lần nhưng chưa xác nhận flat.\n"
                    f"Kiểm tra Binance ngay!\n"
                    f"⏰ {datetime.now().strftime('%H:%M:%S')}"
                )
            except Exception:
                pass
            raise RuntimeError("SL failed and emergency flatten could not verify flat")

        try:
            exchange_ref.place_take_profit_order(sym, "BUY", qty, tp_price)
        except Exception as exc:
            logger.warning(f"[WS-Pump] TP {sym} failed, auto SL/TP will retry: {exc}")

        _set_sltp_cooldown(sym)
        with lock:
            _append_trade({
                "time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "symbol": sym,
                "side": "SHORT",
                "entry": entry_price,
                "sl": sl_price,
                "tp": tp_price,
                "qty": qty,
                "status": "OPEN",
                "note": f"ws_pump_{tier}_{pump_pct:.1f}pct",
            })
            state.setdefault("pump_trade_symbols", set()).add(sym)

        tracker.update({
            "active": False,
            "entry_pending": False,
            "last_short_ts": _t.time(),
            "rearm_high": ws_high,
            "below_peak_ticks": 0,
        })
        target_note = (
            f"Fib {target_ratio * 100:.1f}% về đáy ${pump_low:,.6g}"
            if has_structure else
            f"fallback -{(strong_fallback_pct if is_strong else light_fallback_pct):.1f}%"
        )
        notifier_ref.telegram.send(
            f"⚡ <b>REALTIME SHORT — PUMP {tier.upper()}</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━━━━\n"
            f"🪙 {sym}  📈 +{pump_pct:.1f}%\n"
            f"🔴 Entry : <b>${entry_price:,.6g}</b>\n"
            f"📍 WS high: <b>${ws_high:,.6g}</b>\n"
            f"🛑 SL    : <b>${sl_price:,.6g}</b> (+{sl_buffer_pct:.1f}% high)\n"
            f"🎯 TP    : <b>${tp_price:,.6g}</b> ({target_note})\n"
            f"📐 RR    : 1:{rr:.1f}   📦 Qty: {qty}\n"
            f"⏰ {datetime.now().strftime('%H:%M:%S')}"
        )
        logger.info(
            f"[WS-Pump] SHORT placed {sym} tier={tier} qty={qty} RR=1:{rr:.2f}"
        )
    except Exception as exc:
        logger.error(f"[WS-Pump] SHORT {sym} failed: {exc}")
    finally:
        tracker["entry_pending"] = False
        with lock:
            _executing_symbols.discard(sym)


def _ws_spike_full_analysis(sym: str, trigger_price: float, spike_pct: float,
                             exchange_ref, notifier_ref):
    """Run candle/order-book analysis for alerting and dashboard context.

    Realtime auto-entry is owned exclusively by ``_ws_realtime_pump_short``
    after tier-specific pullback confirmation.
    """
    from pump_detector import PumpDetector, _to_df
    from orderbook_detector import get_ob_tracker, confirm_pump_top

    try:
        # Analysis-only path; it must never place an early pre-pullback trade.
        # Lấy order book tracker (đã chạy sẵn)
        ob = get_ob_tracker(
            "wss://fstream.binance.com" if not config.USE_TESTNET
            else "wss://stream.binancefuture.com"
        )
        # Đảm bảo coin đang được track order book
        ob.add_symbols([sym])

        # Lấy klines
        klines_1m  = exchange_ref.get_klines(sym, "1m",  limit=60)
        klines_15m = exchange_ref.get_klines(sym, "15m", limit=30)
        df_1m  = _to_df(klines_1m)
        df_15m = _to_df(klines_15m)

        detector = PumpDetector(config)
        detector.cfg["PUMP_PRICE_RISE_PCT"] = max(spike_pct * 0.7, 5.0)

        # Lấy đỉnh realtime từ WS tracker nếu có — chính xác hơn klines
        ws_high = _pump_spike_tracker.get(sym, {}).get("ws_high", 0.0)
        sig = detector.analyze(sym, df_1m, df_15m, ws_high_override=ws_high)
        pump_score = sig.score if sig else 0

        # ── 3-TẦNG XÁC NHẬN ────────────────────────────────
        confirm = confirm_pump_top(
            symbol     = sym,
            spike_pct  = spike_pct,
            pump_score = pump_score,
            ob_tracker = ob,
        )

        logger.info(
            f"[WS-3Tier] {sym}: tiers={confirm['tiers_passed']}/3 "
            f"confidence={confirm['confidence']} | {confirm['reason']}"
        )

        # Lưu signal vào state (kể cả chưa đủ tầng — để web hiển thị)
        if sig:
            sig_dict = {
                "symbol": sig.symbol, "is_pump_top": sig.is_pump_top,
                "score": sig.score, "pump_pct": sig.pump_pct,
                "signals": sig.signals + [f"OB={confirm['ob_score']} {confirm['ob_trend']}"],
                "entry_price": sig.entry_price, "sl_price": sig.sl_price,
                "tp1_price": sig.tp1_price, "tp2_price": sig.tp2_price,
                "atr": sig.atr, "volume_ratio": sig.volume_ratio,
                "rsi": sig.rsi, "timestamp": sig.timestamp,
                "confidence": confirm["confidence"],
                "tiers": confirm["tiers_passed"],
            }
            with lock:
                signals = state.get("pump_signals", [])
                idx = next((i for i, s in enumerate(signals)
                            if s.get("symbol") == sym), None)
                if idx is not None:
                    signals[idx] = sig_dict
                else:
                    signals.append(sig_dict)
                state["pump_signals"] = signals[-100:]

        # ── ALERT: cần >= 2/3 tầng ─────────────────────────
        actionable = bool(sig and getattr(sig, "is_pump_top", False))
        should_alert = actionable or confirm["tiers_passed"] >= 2
        if should_alert and not actionable:
            # Tin "chỉ theo dõi" (chưa đủ tín hiệu SHORT): chống spam mỗi lần coin re-arm
            last_ts, last_tiers = _spike_watch_alert_last.get(sym, (0.0, 0))
            if (time.time() - last_ts < _SPIKE_WATCH_ALERT_COOLDOWN_SEC
                    and confirm["tiers_passed"] <= last_tiers):
                logger.info(f"[WS-3Tier] {sym}: alert theo dõi bị gộp (cooldown 15 phút)")
                should_alert = False
            else:
                _spike_watch_alert_last[sym] = (time.time(), confirm["tiers_passed"])

        if should_alert:
            _ws_spike_send_alert(
                sym, trigger_price, spike_pct, sig, notifier_ref,
                confirm=confirm
            )
        else:
            logger.info(
                f"[WS-3Tier] {sym}: chỉ {confirm['tiers_passed']}/3 tầng "
                f"— bỏ qua (confidence={confirm['confidence']})"
            )
            return

        # Auto-entry is intentionally handled only by the realtime pullback
        # state machine; this analysis path only updates alerts/dashboard.

    except Exception as e:
        logger.error(f"[WS-Spike] Full analysis {sym} error: {e}")


def _ws_spike_send_alert(sym: str, price: float, spike_pct: float,
                          sig, notifier_ref, confirm: dict = None):
    """Gửi Telegram alert pump spike với thông tin 3-tầng."""
    try:
        tiers    = confirm["tiers_passed"] if confirm else "?"
        conf_pct = confirm["confidence"]   if confirm else 0
        ob_score = confirm["ob_score"]     if confirm else 0
        ob_trend = confirm["ob_trend"]     if confirm else ""
        reason   = confirm["reason"]       if confirm else ""
        tier_bar = "🟢" * (tiers if isinstance(tiers, int) else 0) + "⚫" * (3 - (tiers if isinstance(tiers, int) else 0))

        if sig and sig.is_pump_top:
            # Full signal — thêm thông tin 3-tầng vào telegram
            base = sig.to_telegram()
            extra = (
                f"\n{'─'*34}\n"
                f"📊 <b>3-TẦNG XÁC NHẬN:</b> {tier_bar} {tiers}/3\n"
                f"🎯 Confidence: <b>{conf_pct}%</b>\n"
                f"📖 OB Score  : {ob_score} ({ob_trend})\n"
                f"🔍 {reason}"
            )
            notifier_ref.telegram.send(base + extra)
        else:
            score_str = f" | Score: {sig.score}/100" if sig else ""
            notifier_ref.telegram.send(
                f"⚡ <b>PUMP SPIKE</b> {tier_bar}\n"
                f"{'─'*30}\n"
                f"🪙 {sym}  📈 <b>+{spike_pct:.1f}%</b>\n"
                f"💰 ${price:,.6g}{score_str}\n"
                f"📊 Confidence: <b>{conf_pct}%</b>  OB={ob_score}\n"
                f"🔍 {reason}\n"
                f"⚠️ <i>Theo dõi — chưa đủ tín hiệu SHORT</i>\n"
                f"⏰ {__import__('datetime').datetime.now().strftime('%H:%M:%S')}"
            )
    except Exception as e:
        logger.warning(f"[WS-Spike] Alert failed: {e}")


def _handle_confirmed_top(sig, exchange_ref, notifier_ref):
    """
    Xử lý ConfirmedTopSignal — gửi alert + vào SHORT nếu bật AUTO SHORT.
    Chạy trong thread riêng, không block WS.
    """
    try:
        sym = sig.symbol
        logger.info(
            f"[CTD] CONFIRMED TOP: {sym} pump={sig.pump_pct:.0f}% "
            f"peak={sig.peak_price:,.6g} entry={sig.entry_price:,.6g} "
            f"SL={sig.sl_price:,.6g} TP={sig.tp_price:,.6g} "
            f"RR=1:{sig.rr} cond={sig.conditions_passed}/5"
        )

        # Lưu vào pump_signals cho web
        sig_dict = {
            "symbol":       sym,
            "is_pump_top":  True,
            "score":        min(sig.conditions_passed * 18, 100),
            "pump_pct":     sig.pump_pct,
            "signals":      sig.conditions,
            "entry_price":  sig.entry_price,
            "sl_price":     sig.sl_price,
            "tp1_price":    sig.tp_price,
            "tp2_price":    sig.tp_price,
            "atr":          0,
            "volume_ratio": 0,
            "rsi":          0,
            "timestamp":    sig.timestamp,
            "confidence":   min(sig.conditions_passed * 18, 95),
            "tiers":        sig.conditions_passed,
            "source":       "confirmed_top",
        }
        with lock:
            signals = state.get("pump_signals", [])
            idx = next((i for i, s in enumerate(signals)
                        if s.get("symbol") == sym), None)
            if idx is not None:
                signals[idx] = sig_dict
            else:
                signals.append(sig_dict)
            state["pump_signals"] = signals[-100:]

        # Telegram alert
        notifier_ref.telegram.send(sig.to_telegram())

        # Auto SHORT nếu bật
        auto_short = getattr(config, "PUMP_AUTO_SHORT", False)
        if not auto_short:
            return

        # Check max positions
        with lock:
            open_syms = {p["symbol"] for p in state.get("open_positions", [])
                         if abs(float(p.get("positionAmt", 0))) > 0}
            n_open = _n_capped_open()

        if sym in open_syms or n_open >= config.MAX_OPEN_POSITIONS:
            logger.info(f"[CTD] Skip SHORT {sym}: already has position or max reached")
            return

        # Tính qty theo config
        lev = int(exchange_ref.set_leverage(sym, config.LEVERAGE) or config.LEVERAGE)  # fallback may be lower
        qty = (config.MAX_ORDER_USDT * lev) / sig.entry_price
        try:
            step, _, decimals, _ = exchange_ref.get_qty_precision(sym)
            qty = max(round(int(qty / step) * step, decimals), step)
        except Exception:
            qty = round(qty, 3)

        if qty * sig.entry_price < 5.0:
            logger.warning(f"[CTD] {sym} qty too small")
            return

        try:
            current_price = exchange_ref.get_ticker_price(sym)
        except Exception:
            current_price = 0.0
        if not current_price or current_price <= 0:
            logger.info(f"[CTD] Skip SHORT {sym}: cannot revalidate current price")
            return
        prepared = _prepare_pump_short(
            exchange_ref, sym, "confirmed_top", sig.peak_price,
            current_price, sig.entry_price,
        )
        if not prepared or prepared[1].action != "MARKET":
            _finish_pump_reservation(prepared, placed=False)
            return
        # Vào lệnh SHORT qua coordinator + unified live/pending/capacity gate.
        placed_order = _place_reserved_pump_order(
            exchange_ref, prepared, sym, qty, order_type="MARKET",
            final_tp_price=sig.tp1_price,
        )
        if not placed_order:
            return
        _cache_entry(sym, "SHORT", sig.entry_price, qty)
        import time as _t; _t.sleep(0.3)
        sl_ok = False
        for _attempt in range(3):
            try:
                exchange_ref.place_stop_loss_order(sym, "BUY", qty, sig.sl_price)
                sl_ok = True
                break
            except Exception:
                _t.sleep(0.25)
        if not sl_ok:
            _recover_unprotected_position(
                exchange_ref, notifier_ref, sym, "CTD"
            )
            return
        try:
            exchange_ref.place_take_profit_order(sym, "BUY", qty, sig.tp_price)
        except Exception as e:
            logger.error(f"[CTD] TP failed {sym}: {e}")

        with lock:
            _append_trade({
                "time":   datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "symbol": sym, "side": "SHORT",
                "entry":  sig.entry_price,
                "sl":     sig.sl_price,
                "tp":     sig.tp_price,
                "qty":    qty, "status": "OPEN",
                "note":   f"confirmed_top_c{sig.conditions_passed}",
            })

        notifier_ref.telegram.send(
            f"🔴 <b>AUTO SHORT — CONFIRMED TOP</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━━━━\n"
            f"🪙 {sym}  📈 pump +{sig.pump_pct:.0f}%\n"
            f"💰 Entry : <b>${sig.entry_price:,.6g}</b>\n"
            f"🛑 SL    : <b>${sig.sl_price:,.6g}</b>\n"
            f"🎯 TP    : <b>${sig.tp_price:,.6g}</b>\n"
            f"📐 RR    : 1:{sig.rr}   📦 Qty: {qty}\n"
            f"✅ {sig.conditions_passed}/5 điều kiện pass\n"
            f"⏰ {datetime.now().strftime('%H:%M:%S')}"
        )
        logger.info(f"[CTD] SHORT placed: {sym} qty={qty} RR=1:{sig.rr}")

    except Exception as e:
        logger.error(f"[CTD] Handle confirmed top {sig.symbol} failed: {e}")


def _set_sltp_cooldown(symbol: str):
    """Set cooldown để auto_sltp không đặt trùng."""
    with lock:
        state.setdefault("_sltp_cooldown", {})[symbol] = time.time()


def _fetch_actual_pnl(exchange_ref, symbol: str, side: str,
                      qty: float, entry: float, cur_price: float,
                      open_time_ms: int = 0) -> float:
    """
    Lấy PnL thực tế sau khi đóng lệnh từ Binance /fapi/v1/income.
    Kết quả khớp với app Binance (đã tính phí).
    Fallback: tính thủ công nếu API lỗi hoặc trả về 0.
    """
    try:
        # Dùng open_time nếu có, không thì lùi 30 phút để chắc bắt được lệnh
        start_ms = open_time_ms if open_time_ms > 0 else int(time.time() * 1000) - 1_800_000
        realized = exchange_ref.get_realized_pnl(symbol, start_ms)
        if realized != 0:
            logger.debug(f"[PnL] {symbol} income API: ${realized:+.4f}")
            return round(realized, 4)
    except Exception as e:
        logger.debug(f"[PnL] income API failed {symbol}: {e}")

    # Fallback: qty × delta_price (không có phí — ước tính)
    if side == "LONG":
        return round(qty * (cur_price - entry), 4)
    else:
        return round(qty * (entry - cur_price), 4)


def _armed_is_expired(info: dict) -> bool:
    ttl = max(1, int(getattr(config, "ARMED_ENTRY_TTL_SECS", 3600)))
    return time.time() >= float(info.get("ts", 0) or 0) + ttl


def _trend_from_closed(frame) -> str:
    from indicators import calculate_ema
    close = frame["close"]
    fast = calculate_ema(close, 9).iloc[-1]
    slow = calculate_ema(close, 21).iloc[-1]
    trend = calculate_ema(close, 50).iloc[-1]
    price = close.iloc[-1]
    if fast > slow and price > trend:
        return "LONG"
    if fast < slow and price < trend:
        return "SHORT"
    return "NEUTRAL"


def _revalidate_armed_setup(exchange, symbol: str, expected: str):
    """Recheck closed HTF trend and regime immediately before delayed entry."""
    try:
        from scanner import _klines_to_df_closed, detect_regime
        df_4h = _klines_to_df_closed(exchange.get_klines(symbol, "4h", limit=100))
        df_1h = _klines_to_df_closed(exchange.get_klines(symbol, "1h", limit=100))
        trend_4h = _trend_from_closed(df_4h)
        trend_1h = _trend_from_closed(df_1h)
        opposite = "SHORT" if expected == "LONG" else "LONG"
        if trend_4h == opposite or trend_1h == opposite:
            return False, f"trend changed: 4h={trend_4h} 1h={trend_1h}"
        if expected not in {trend_4h, trend_1h}:
            return False, f"trend no longer confirms {expected}: 4h={trend_4h} 1h={trend_1h}"
        if getattr(config, "REGIME_FILTER_ENABLED", True):
            regime = detect_regime(df_4h, config)
            if regime.get("regime") in {"RANGE", "CHAOS"}:
                return False, f"regime={regime.get('regime')}"
            bias = regime.get("bias", "NEUTRAL")
            if bias not in {"NEUTRAL", expected}:
                return False, f"regime bias changed to {bias}"
        return True, f"4h={trend_4h} 1h={trend_1h}"
    except Exception as exc:
        # Fail closed: a delayed entry must not trade on unverifiable stale data.
        return False, f"revalidation failed: {exc}"


def _recalculate_armed_risk(exchange, symbol: str, signal: str, entry: float):
    """Re-anchor both SL and TP to executable price; return None if RR invalid."""
    try:
        from indicators import calculate_atr
        from scanner import _klines_to_df
        frame = _klines_to_df(exchange.get_klines(symbol, "15m", limit=50))
        atr = float(calculate_atr(frame["high"], frame["low"], frame["close"]).iloc[-1])
        distance = max(atr * 2.0, entry * 0.02)
        if signal == "LONG":
            sl, tp = entry - distance, entry + atr * 8.0
        else:
            sl, tp = entry + distance, entry - atr * 8.0
        risk, reward = abs(entry - sl), abs(tp - entry)
        rr = reward / risk if risk > 0 else 0.0
        if sl <= 0 or tp <= 0 or rr < getattr(config, "MIN_RR", 1.5):
            return None
        return round(sl, 8), round(tp, 8), rr
    except Exception:
        return None


def _armed_chase_reason(info, price: float) -> str:
    """Reject an ARMED fill when price already ran deep toward the planned SL.

    A touch that executes late (or gaps) far past the planned entry means the
    liquidity zone is being broken, not defended. Entering there is a chase.
    """
    try:
        entry = float(info.get("entry_price", 0) or 0)
        planned_sl = float(info.get("sl", 0) or 0)
        price = float(price or 0)
    except (TypeError, ValueError):
        return ""
    risk = abs(planned_sl - entry)
    if entry <= 0 or risk <= 0 or price <= 0:
        return ""
    adverse = price - entry if info.get("signal") == "SHORT" else entry - price
    limit = float(getattr(config, "ARMED_MAX_CHASE_RISK_FRACTION", 0.5))
    if adverse > risk * limit:
        return (
            f"price {price:.6g} đã chạy {adverse / risk:.0%} quãng entry→SL "
            f"(entry {entry:.6g}, SL {planned_sl:.6g}) — vùng bị phá, không đuổi"
        )
    return ""


def _armed_zone_too_close(entry: float, price: float) -> str:
    """Entry filter 1: skip zones inside normal noise of the current price."""
    if not getattr(config, "ARMED_MIN_ZONE_DIST_ENABLED", True):
        return ""
    try:
        entry, price = float(entry), float(price)
    except (TypeError, ValueError):
        return ""
    if entry <= 0 or price <= 0:
        return ""
    minimum = float(getattr(config, "ARMED_MIN_ZONE_DIST_PCT", 1.0))
    distance = abs(entry - price) / price * 100
    if distance < minimum:
        return f"vùng entry chỉ cách giá {distance:.2f}% < {minimum:.2f}%"
    return ""


def _armed_touched_too_early(info, now: float | None = None) -> str:
    """Entry filter 2: a zone hit within minutes is being broken, not defended."""
    until = float(info.get("no_touch_until", 0) or 0)
    if until <= 0:
        return ""
    now = time.time() if now is None else float(now)
    if now < until:
        age = now - float(info.get("ts", now) or now)
        return f"giá lao tới vùng chỉ sau {age/60:.1f} phút — vùng đang bị phá"
    return ""


def _new_armed_record(signal, entry_price, raw_entry, sl, tp, rr, score,
                      side, close_side) -> dict:
    now = time.time()
    record = {
        "signal": signal, "entry_price": entry_price,
        "raw_entry": raw_entry if raw_entry > 0 else entry_price,
        "sl": sl, "tp": tp, "rr": rr, "score": score,
        "side": side, "close_side": close_side, "ts": now,
    }
    if getattr(config, "ARMED_MIN_TOUCH_DELAY_ENABLED", True):
        delay = float(getattr(config, "ARMED_MIN_TOUCH_DELAY_SEC", 300))
        if delay > 0:
            record["no_touch_until"] = now + delay
    return record


def _armed_execute(sym, info, trigger_price):
    """Thực thi armed entry — chạy trong thread riêng, không block WS."""
    try:
        # FIX: trước đây đọc _ws_exchange_ref (biến local của price_ws_streamer)
        # → NameError mỗi tick, đường WS chưa bao giờ chạy, lệnh phải chờ REST
        # fallback ~60s và khớp trễ. Đọc thẳng từ shared state.
        exc  = state.get("_exchange")
        noti = state.get("_notifier")
        if not exc or not noti:
            return
        if not state.get("running", False) or state.get("paused", False):
            return

        # Remove khỏi armed ngay để không trigger lại
        with lock:
            armed = state.get("armed_entries", {})
            if sym not in armed:
                return  # Đã bị remove bởi thread khác
            if _armed_is_expired(armed[sym]):
                armed.pop(sym, None)
                logger.info(f"[Armed] ⏰ EXPIRED {sym} before WS execution")
                return
            armed.pop(sym, None)
            early = _armed_touched_too_early(info)
            if early:
                logger.info(f"[Armed] ❌ {sym} bỏ (WS): {early}")
                return
            chase = _armed_chase_reason(info, trigger_price)
            if chase:
                logger.info(f"[Armed] ❌ {sym} bỏ (WS): {chase}")
                return

            # Check max positions
            n_open = _n_capped_open()
            if n_open >= config.MAX_OPEN_POSITIONS:
                return
            open_syms = {p["symbol"] for p in state.get("open_positions", [])
                         if abs(float(p.get("positionAmt", 0))) > 0}
            if sym in open_syms:
                return

        valid, reason = _revalidate_armed_setup(exc, sym, info["signal"])
        if not valid:
            logger.info(f"[Armed] ❌ {sym} canceled before WS entry: {reason}")
            return

        try:
            exc.set_leverage(sym, config.LEVERAGE)
        except Exception:
            pass

        bal = exc.get_total_equity()
        risk_plan = _recalculate_armed_risk(exc, sym, info["signal"], trigger_price)
        if not risk_plan:
            logger.info(f"[Armed] ❌ {sym}: executable-price RR/SL/TP invalid")
            return
        actual_sl, actual_tp, actual_rr = risk_plan

        # Dùng executable SL để tính qty đúng risk.
        qty = calc_qty(bal, trigger_price, actual_sl, symbol=sym, exchange=exc)
        if qty * trigger_price < 5.0:
            qty = round(5.0 / trigger_price + 0.001, 3)

        if _armed_is_expired(info):
            logger.info(f"[Armed] ⏰ EXPIRED {sym} at WS submit boundary")
            return
        if not _place_entry_order_safely(
            exc, sym, info["side"], qty, order_type="MARKET",
            submit_guard=lambda: not _armed_is_expired(info),
            final_tp_price=actual_tp,
        ):
            return
        _cache_entry(sym, info["signal"], trigger_price, qty)
        time.sleep(0.5)

        # SL retry 3x
        sl_ok = False
        for _try in range(3):
            try:
                exc.place_stop_loss_order(sym, info["close_side"], qty, actual_sl)
                sl_ok = True
                break
            except Exception:
                time.sleep(0.3)
        if not sl_ok:
            flattened = _recover_unprotected_position(exc, noti, sym, "Armed")
            if noti and flattened:
                noti.telegram.send(
                    f"🚨 <b>ARMED SL FAILED</b>: {sym} {info['signal']}\n"
                    f"Emergency flat: True\n"
                    f"⏰ {datetime.now().strftime('%H:%M:%S')}"
                )
            return

        # TP
        try:
            exc.place_take_profit_order(sym, info["close_side"], qty, actual_tp)
        except Exception:
            pass

        with lock:
            _append_trade({
                "time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "symbol": sym, "side": info["signal"],
                "entry": trigger_price, "sl": actual_sl, "tp": actual_tp,
                "qty": qty, "status": "OPEN", "note": "armed_ws_trigger"
            })

        icon = "🟢" if info["signal"] == "LONG" else "🔴"
        rr = actual_rr
        noti.telegram.send(
            f"{icon} <b>⚡ ARMED TRIGGERED</b>: {sym} {info['signal']}\n"
            f"💰 Entry: {trigger_price:.6f}\n"
            f"🛑 SL: {actual_sl:.6f} | 🎯 TP: {actual_tp:.6f}\n"
            f"📐 RR: 1:{rr:.1f} | Score: {info['score']}\n"
            f"⏰ {datetime.now().strftime('%H:%M:%S')}"
        )
        logger.info(f"[Armed] ✅ WS TRIGGERED {sym} {info['signal']} @ {trigger_price:.6f}")

    except Exception as e:
        logger.error(f"[Armed] Execute {sym}: {e}")


def price_ws_streamer():
    """WebSocket stream giá realtime từ Binance — nhanh hơn REST 30 lần"""
    import websocket as ws_lib
    import json as _json

    initial_symbols = list(dict.fromkeys(
        list(WATCHLIST)
        + list(getattr(config, "PUMP_WATCH_COINS", []))
        + list(getattr(config, "PUMP_NHE_COINS", []))
    ))
    symbols = [s.lower() for s in initial_symbols]
    subscribed_syms = set(symbols)
    initial_pump_symbols = list(dict.fromkeys(
        list(getattr(config, "PUMP_WATCH_COINS", []))
        + list(getattr(config, "PUMP_NHE_COINS", []))
    ))
    streams = _build_price_ws_streams(symbols, initial_pump_symbols)

    # Binance retired legacy USD-M WebSocket URLs on 2026-04-23. markPrice is a
    # /market stream; the legacy root connects but never delivers it.
    base_ws = "wss://fstream.binance.com/market" if not config.USE_TESTNET else "wss://stream.binancefuture.com"
    url = f"{base_ws}/stream?streams={streams}"

    # Đặt exchange/notifier reference cho spike checker
    _ws_exchange_ref  = [None]
    _ws_notifier_ref  = [None]

    # Khởi tạo ScanPriceMonitor singleton cho scan coins
    from ws_price_monitor import get_scan_monitor
    _scan_monitor = get_scan_monitor(
        symbols     = list(getattr(config, "FIXED_COINS", WATCHLIST)),
        window_sec  = 30,    # cửa sổ 30s
        drop_pct    = 2.5,   # dump >= 2.5% → wake up LONG check
        bounce_pct  = 2.0,   # bounce >= 2.0% → wake up breakout check
        cooldown_sec = 90,   # 90s cooldown mỗi coin
    )

    def on_message(wsapp, message):
        try:
            data    = _json.loads(message)
            payload = data.get("data", {})
            sym     = payload.get("s", "")
            event_type = payload.get("e", "")

            # The 1m-kline stream carries the exact traded high and updates
            # about every 250ms. It only advances the pump peak; mark-price
            # ticks remain authoritative for pullback confirmation and entry.
            if event_type == "kline":
                kline = payload.get("k", {})
                high = float(kline.get("h", 0) or 0)
                exc = _ws_exchange_ref[0]
                noti = _ws_notifier_ref[0]
                if sym and high > 0 and exc and noti:
                    _ws_apply_exact_pump_high(
                        sym, high, time.time(), exc, noti
                    )
                return

            mark    = float(payload.get("p", 0))
            if sym and mark > 0:
                with lock:
                    state["prices"][sym] = mark
                    desired_stream_syms = {
                        s.lower() for s in (
                            list(WATCHLIST)
                            + list(state.get("pump_watch_coins", []))
                            + list(state.get("pump_nhe_coins", []))
                        )
                    }

                # Dashboard add/remove must take effect without waiting for an
                # unrelated network disconnect. Closing triggers the outer
                # reconnect loop, which rebuilds the combined stream URL.
                if desired_stream_syms != subscribed_syms:
                    logger.info("[PriceWS] Pump watchlist changed — reconnecting streams")
                    wsapp.close()
                    return

                # ── MAX LOSS REALTIME CHECK — check ngay trên WS tick ──
                # Grid symbols use the grid's own whole-grid max loss.
                if getattr(config, "MAX_LOSS_ENABLED", True) and not _is_grid_symbol(sym) and not _bot_paused():
                    max_loss = getattr(config, "MAX_LOSS_PER_POSITION", 20.0)
                    with lock:
                        open_pos_ws = list(state.get("open_positions", []))

                    # Tìm data từ open_positions (sau sync)
                    _amt   = 0.0
                    _entry = 0.0
                    for _p in open_pos_ws:
                        if _p.get("symbol") != sym:
                            continue
                        _amt   = float(_p.get("positionAmt", 0))
                        _entry = float(_p.get("entryPrice", 0))
                        break

                    # Khi Binance đã sync xong → xóa cache (không cần nữa)
                    if abs(_amt) > 0 and _entry > 0 and sym in _entry_cache:
                        _remove_entry_cache(sym)

                    # ── FALLBACK: dùng _entry_cache nếu open_positions chưa sync ──
                    # Trường hợp lệnh vừa đặt xong, Binance chưa kịp trả về trong
                    # vòng fetch tiếp theo → _entry = 0, bỏ qua → lỗ vượt ngưỡng
                    if (_entry <= 0 or abs(_amt) == 0) and sym in _entry_cache:
                        _cached = _entry_cache[sym]
                        _entry  = _cached["entry"]
                        _qty_c  = _cached["qty"]
                        _side_c = _cached["side"]
                        _amt    = _qty_c if _side_c == "LONG" else -_qty_c

                    if abs(_amt) > 0 and _entry > 0:
                        # Tính PnL realtime từ mark price WS — không dùng cached PnL
                        _pnl = (mark - _entry) * abs(_amt) if _amt > 0 else (_entry - mark) * abs(_amt)
                        if _pnl < -max_loss:
                            exc  = _ws_exchange_ref[0]
                            noti = _ws_notifier_ref[0]
                            if exc:
                                # Check chưa bị đóng trước đó (tránh double close)
                                _already_closing_key = f"_ml_closing_{sym}"
                                with lock:
                                    if state.get(_already_closing_key):
                                        pass
                                    else:
                                        state[_already_closing_key] = True
                                        import threading as _th_ml
                                        def _do_max_loss_close(_sym, _close_side, _qty, _pnl_val, _max_l):
                                            try:
                                                exc.place_market_order(
                                                    _sym, _close_side, _qty, reduce_only=True
                                                )
                                                _cancel_all_orders_if_unprotected(
                                                    exc, _sym, "MaxLossWS"
                                                )
                                                _remove_entry_cache(_sym)
                                                logger.info(f"[MAX LOSS WS] Closed {_sym} pnl=${_pnl_val:.2f}")
                                                if noti:
                                                    noti.telegram.send(
                                                        f"🚨 <b>MAX LOSS CẮT LỖ</b>: {_sym}\n"
                                                        f"💵 PnL: <b>${_pnl_val:.2f}</b> (vượt -${_max_l})\n"
                                                        f"⏰ {datetime.now().strftime('%H:%M:%S')}"
                                                    )
                                            except Exception as _e:
                                                logger.error(f"[MAX LOSS WS] {_sym}: {_e}")
                                            finally:
                                                with lock:
                                                    state.pop(f"_ml_closing_{_sym}", None)
                                        _close_side = "SELL" if _amt > 0 else "BUY"
                                        _qty = abs(_amt)
                                        _th_ml.Thread(
                                            target=_do_max_loss_close,
                                            args=(sym, _close_side, _qty, _pnl, max_loss),
                                            daemon=True
                                        ).start()

                # ── ARMED ENTRY CHECK — khớp ngay khi giá tới zone ──
                with lock:
                    armed = state.get("armed_entries", {})
                    armed_info = armed.get(sym)
                if armed_info and _armed_is_expired(armed_info):
                    with lock:
                        state.get("armed_entries", {}).pop(sym, None)
                    logger.info(f"[Armed] ⏰ EXPIRED {sym} before WS trigger")
                    armed_info = None
                if armed_info and not state.get("paused", False):
                    entry_p = armed_info["entry_price"]
                    triggered = False
                    if armed_info["signal"] == "LONG" and mark <= entry_p:
                        triggered = True
                    elif armed_info["signal"] == "SHORT" and mark >= entry_p:
                        triggered = True
                    if triggered:
                        # Spawn thread để không block WS
                        import threading as _th_armed
                        _th_armed.Thread(
                            target=_armed_execute,
                            args=(sym, armed_info, mark),
                            daemon=True
                        ).start()

                # ── SCAN PRICE MONITOR — phát hiện dump/bounce cho scan engine ──
                # Chỉ forward tick cho monitor, không chạy indicators ở đây
                _scan_monitor.on_price_tick(sym, mark)

                # ── PUMP SPIKE CHECK — track TOÀN BỘ watchlist, không chỉ pump_watch ──
                # Fix: trước chỉ check coin trong pump_watch_coins → miss pump ngoài list.
                # Giờ check TẤT CẢ coin trong FIXED_COINS → bắt pump realtime < 1s.
                exc  = _ws_exchange_ref[0]
                noti = _ws_notifier_ref[0]
                if exc and noti:
                    # 1. Spike detector — detect pump đang xảy ra (< 1s)
                    _ws_pump_spike_check(sym, mark, exc, noti)
                    
                    # 2. Confirmed top detector — chỉ chạy cho coin ĐANG PUMP (đã track)
                    with lock:
                        pump_watch     = set(state.get("pump_watch_coins", []))
                        pump_nhe_watch = set(state.get("pump_nhe_coins", []))
                    all_pump_coins = pump_watch | pump_nhe_watch
                    if sym in all_pump_coins:
                        try:
                            from confirmed_top_detector import get_ctd
                            from orderbook_detector import get_ob_tracker
                            _ctd = get_ctd(config)
                            _ob  = get_ob_tracker(
                                "wss://fstream.binance.com" if not config.USE_TESTNET
                                else "wss://stream.binancefuture.com"
                            )
                            _ct_sig = _ctd.on_price_tick(sym, mark, exc, _ob)
                            if _ct_sig:
                                import threading as _th
                                _th.Thread(
                                    target=_handle_confirmed_top,
                                    args=(_ct_sig, exc, noti),
                                    daemon=True
                                ).start()
                        except Exception as _cte:
                            logger.debug(f"[CTD] tick error: {_cte}")

        except Exception:
            pass

    def on_error(wsapp, error):
        logger.debug(f"Price WS error: {error}")

    def on_close(wsapp, close_code, close_msg):
        logger.debug("Price WS closed, reconnecting in 3s...")

    while state["running"]:
        try:
            # Lấy exchange/notifier từ state (được set sau khi bot start)
            with lock:
                _ws_exchange_ref[0]  = state.get("_exchange")
                _ws_notifier_ref[0]  = state.get("_notifier")

            # Rebuild stream URL mỗi lần reconnect (watchlist có thể thay đổi)
            with lock:
                pump_watch = list(state.get("pump_watch_coins", []))
                pump_nhe_watch = list(state.get("pump_nhe_coins", []))
            all_syms = list(dict.fromkeys(
                [s.lower() for s in WATCHLIST]
                + [s.lower() for s in pump_watch]
                + [s.lower() for s in pump_nhe_watch]
            ))
            subscribed_syms = set(all_syms)
            pump_stream_syms = list(dict.fromkeys(
                [s.lower() for s in pump_watch]
                + [s.lower() for s in pump_nhe_watch]
            ))
            streams = _build_price_ws_streams(all_syms, pump_stream_syms)
            url = f"{base_ws}/stream?streams={streams}"

            wsapp = ws_lib.WebSocketApp(
                url,
                on_message=on_message,
                on_error=on_error,
                on_close=on_close,
            )
            wsapp.run_forever(ping_interval=30, ping_timeout=10)
        except Exception as e:
            logger.debug(f"Price WS exception: {e}")
        if state["running"]:
            time.sleep(3)


# ============================================================
# THREAD 1b: Position/Balance updater mỗi 5 giây (REST)
# ============================================================
def price_updater(exchange):
    consecutive_errors = 0
    while state["running"]:
        try:
            # Fetch giá MỌI coin trong WATCHLIST mỗi lần (không check có sẵn nữa)
            new_prices = {}
            for sym in WATCHLIST:
                try:
                    new_prices[sym] = exchange.get_ticker_price(sym)
                except Exception:
                    pass
            # Cập nhật giá pump mạnh + pump nhẹ không có trong WATCHLIST
            with lock:
                pump_coins_extra = list(dict.fromkeys(
                    list(state.get("pump_watch_coins", []))
                    + list(state.get("pump_nhe_coins", []))
                ))
                pump_coins_extra = [s for s in pump_coins_extra if s not in WATCHLIST]
            for sym in pump_coins_extra:
                try:
                    new_prices[sym] = exchange.get_ticker_price(sym)
                except Exception:
                    pass
            consecutive_errors = 0

            # Lấy tất cả positions đang mở từ Binance
            try:
                all_pos = exchange._get("/fapi/v2/positionRisk", signed=True)
                open_pos = [p for p in all_pos if abs(float(p.get("positionAmt", 0))) > 0]
                logger.info(f"[PriceUpdater] Fetched {len(open_pos)} open positions from Binance: {[p['symbol'] for p in open_pos]}")
                for p in open_pos:
                    sym   = p["symbol"]
                    amt   = float(p.get("positionAmt", 0))
                    entry = float(p.get("entryPrice", 0))
                    mark  = float(p.get("markPrice", 0)) or new_prices.get(sym, entry)
                    lev   = int(float(p.get("leverage", config.LEVERAGE)))
                    side  = "LONG" if amt > 0 else "SHORT"
                    pnl   = abs(amt) * (mark - entry) if side == "LONG" else abs(amt) * (entry - mark)
                    pct   = ((mark - entry) / entry * 100 * lev) if side == "LONG" else ((entry - mark) / entry * 100 * lev)
                    p["_mark"] = mark
                    p["_pnl"]  = pnl
                    p["_pct"]  = pct
                    p["_lev"]  = lev
            except Exception as _pos_e:
                logger.warning(f"[PriceUpdater] positionRisk failed: {_pos_e} — giữ positions cũ")
                with lock:
                    open_pos = list(state.get("open_positions", []))

            # Lấy balance NGOÀI lock — tránh block Flask khi gọi Binance API
            new_balance = exchange.get_account_balance()

            with lock:
                state["prices"].update(new_prices)
                state["balance"] = new_balance

                # ── Detect positions closed externally (app/web Binance) ──
                prev_positions = {p["symbol"] for p in state.get("open_positions", [])
                                  if p.get("symbol")}  # dùng symbol thay vì positionAmt vì state dùng key "entry"/"side"
                curr_positions = {p["symbol"] for p in open_pos}
                closed_externally = prev_positions - curr_positions

                # Lấy thông tin cần thiết từ trade_log TRONG lock
                closed_ext_info = {}
                for sym in closed_externally:
                    for t in reversed(state.get("trade_log", [])):
                        if t.get("symbol") == sym and t.get("status") == "OPEN":
                            # Parse open_time → ms để query Binance income đúng lệnh
                            try:
                                from datetime import datetime as _dtp
                                _ot_str = t.get("time", "")
                                _ot_ms  = int(_dtp.strptime(_ot_str, "%Y-%m-%d %H:%M:%S").timestamp() * 1000) if _ot_str else 0
                            except Exception:
                                _ot_ms = 0
                            closed_ext_info[sym] = {
                                "entry": t.get("entry", 0),
                                "side":  t.get("side", "LONG"),
                                "qty":   t.get("qty", 0),
                                "close_price": state["prices"].get(sym, t.get("entry", 0)),
                                "sl": t.get("sl", 0),
                                "tp": t.get("tp", 0),
                                "open_time_ms": _ot_ms,
                            }
                            break

            # ── Xử lý closed_externally NGOÀI lock — tránh block Flask ──
            for sym, info in closed_ext_info.items():
                entry       = info["entry"]
                side        = info["side"]
                qty         = info["qty"]
                close_price = info["close_price"]
                pnl_usd     = 0.0
                pnl_pct     = 0.0

                # Huỷ SL/TP mồ côi
                try:
                    if not _bot_paused() and _cancel_all_orders_if_unprotected(
                        exchange, sym, "ExternalClose"
                    ):
                        logger.info(f"[Sync] Cancelled orphan orders for {sym}")
                except Exception:
                    pass

                # Lấy PnL thật từ Binance income (khớp với app Binance, đã trừ phí)
                try:
                    open_ms = info.get("open_time_ms", 0)
                    # Nếu không có open_time thì dùng 10 phút trước để an toàn
                    start_ms = open_ms if open_ms > 0 else int(time.time() * 1000) - 600_000
                    realized = exchange.get_realized_pnl(sym, start_ms)
                    if realized != 0:
                        pnl_usd = realized
                        pnl_pct = pnl_usd / (entry * qty / config.LEVERAGE) * 100 if entry > 0 and qty > 0 else 0
                        logger.info(f"[Sync] Binance income PnL for {sym}: ${pnl_usd:+.2f}")
                    else:
                        # Fallback: tính thủ công nếu income API trả về 0
                        if entry > 0:
                            pnl_pct = (close_price - entry) / entry * 100 if side == "LONG" else (entry - close_price) / entry * 100
                            pnl_usd = qty * (close_price - entry) if side == "LONG" else qty * (entry - close_price)
                            logger.info(f"[Sync] Fallback calc PnL for {sym}: ${pnl_usd:+.2f}")
                except Exception as _fe:
                    logger.debug(f"[Sync] get_realized_pnl failed {sym}: {_fe}")
                    if entry > 0:
                        pnl_pct = (close_price - entry) / entry * 100 if side == "LONG" else (entry - close_price) / entry * 100
                        pnl_usd = qty * (close_price - entry) if side == "LONG" else qty * (entry - close_price)

                # Attribute from durable bot ownership plus Binance fills/orders.
                # PnL sign and proximity to a configured price are not evidence
                # of why an exchange-side close happened.
                try:
                    from exit_controls import resolve_close_source
                    close_evidence = resolve_close_source(
                        exchange, sym, info.get("open_time_ms", 0)
                    )
                except Exception as _attr_exc:
                    logger.info(f"[Sync] close attribution failed {sym}: {_attr_exc}")
                    close_evidence = {
                        "source": "unknown", "reason": "Unknown exchange close"
                    }
                # Ghi lại state TRONG lock — chỉ một local OPEN record nhận
                # aggregate PnL. Các split/duplicate OPEN cũ hơn vẫn được giữ
                # nguyên metadata nhưng bị loại khỏi mọi thống kê local.
                history_snapshot = None
                with lock:
                    matching = [
                        t for t in state.get("trade_log", [])
                        if t.get("symbol") == sym and t.get("status") == "OPEN"
                    ]
                    if matching:
                        canonical_local = matching[-1]
                        canonical_ref = canonical_local.get("time", "")
                        canonical_local.update({
                            "status": "CLOSED",
                            "close": close_price,
                            "pnl_usdt": round(pnl_usd, 2),
                            "pnl_pct": round(pnl_pct, 2),
                            "note": "closed_external",
                            "close_source": close_evidence.get("source", "unknown"),
                            "close_reason": close_evidence.get("reason", "Unknown exchange close"),
                        })
                        for older in matching[:-1]:
                            older.update({
                                "status": "SUPERSEDED",
                                "superseded_by": canonical_ref,
                                "superseded_reason": "symbol_flat_external_close",
                            })
                        history_snapshot = list(state.get("trade_log", []))
                _remove_entry_cache(sym)  # xóa cache khi lệnh đóng
                _pump_entry_coordinator.mark_flat(
                    sym, getattr(config, "PUMP_ENTRY_COOLDOWN_SEC", 7)
                )

                # Reset pump lifecycle after app/TP/SL external close. Re-entry is
                # not immediate: the WS state machine requires a new high first.
                with lock:
                    state.get("pump_trade_symbols", set()).discard(sym)
                    state.pop(f"_pump_mfe_{sym}", None)
                    state.get("_pump_alert_cd", {}).pop(f"alert_{sym}", None)
                    for detector_key in ("_pump_detector", "_nhe_detector"):
                        detector_ref = state.get(detector_key)
                        if detector_ref is not None and hasattr(detector_ref, "_cooldown"):
                            detector_ref._cooldown.pop(sym, None)
                    tracker = _pump_spike_tracker.get(sym)
                    if tracker is not None:
                        tracker["active"] = False
                        tracker["entry_pending"] = False
                        tracker["below_peak_ticks"] = 0
                        tracker["rearm_high"] = max(
                            float(tracker.get("ws_high", 0.0)), close_price
                        )

                logger.info(f"[Sync] Detected external close: {sym} PnL=${pnl_usd:+.2f}")
                if history_snapshot is not None:
                    from trade_history import save_history
                    save_history(history_snapshot)

                # Notify
                try:
                    notifier_inst = state.get("_notifier")
                    if notifier_inst:
                        icon = "✅" if pnl_usd >= 0 else "❌"
                        close_source = close_evidence.get("source", "unknown")
                        close_icons = {
                            "bot_sl": "🛑", "final_tp": "🎯",
                            "copy_leader_request": "👥", "strategy_time_exit": "⏱",
                            "manual": "📱", "manual_web": "📱", "manual_ios": "📱",
                            "liquidation": "⚠️", "unknown": "❓",
                        }
                        reason_icon = close_icons.get(close_source, "🤖")
                        close_reason = close_evidence.get("reason") or "Unknown exchange close"
                        notifier_inst.telegram.send(
                            f"🔒 <b>LỆNH ĐÓNG (từ Binance)</b>\n"
                            f"━━━━━━━━━━━━━━━━━━━━━━━\n"
                            f"📊 {sym} {side} {reason_icon} {close_reason}\n"
                            f"💵 PnL: <b>{icon} ${pnl_usd:+.2f}</b> ({pnl_pct:+.1f}%)\n"
                            f"⏰ {datetime.now().strftime('%H:%M:%S')}"
                        )
                except Exception:
                    pass

            with lock:

                state["open_positions"] = open_pos

            # ── Max loss check: đóng lệnh nếu lỗ > threshold ──
            max_loss_enabled = getattr(config, "MAX_LOSS_ENABLED", True)
            max_loss = getattr(config, "MAX_LOSS_PER_POSITION", 20.0)
            if max_loss_enabled and not _bot_paused():
                for p in open_pos:
                    sym = p["symbol"]
                    amt = float(p.get("positionAmt", 0))
                    if abs(amt) == 0 or _is_grid_symbol(sym):
                        continue

                    # Tính PnL trực tiếp từ Binance (không dùng _pnl cache)
                    entry = float(p.get("entryPrice", 0))
                    mark = float(p.get("markPrice", 0)) or state.get("prices", {}).get(sym, 0)
                    if entry <= 0 or mark <= 0:
                        continue
                    if amt > 0:  # LONG
                        pnl = (mark - entry) * abs(amt)
                    else:  # SHORT
                        pnl = (entry - mark) * abs(amt)

                    if pnl < -max_loss:
                        # Max loss → đóng NGAY khi lỗ vượt ngưỡng
                        qty = abs(amt)
                        close_side = "SELL" if amt > 0 else "BUY"
                        if qty == int(qty):
                            qty = int(qty)
                        try:
                            remaining = qty
                            while remaining > 0:
                                batch = min(remaining, 100000)
                                if batch == int(batch):
                                    batch = int(batch)
                                exchange.place_market_order(
                                    sym, close_side, batch, reduce_only=True
                                )
                                remaining -= batch
                            _cancel_all_orders_if_unprotected(exchange, sym, "AutoCleanup")
                            logger.info(f"[MAX LOSS] Closed {sym} pnl=${pnl:.2f} exceeded -${max_loss}")
                            try:
                                notifier_inst = state.get("_notifier")
                                if notifier_inst:
                                    notifier_inst.telegram.send(
                                        f"🚨 <b>MAX LOSS SAFETY NET</b>\n"
                                        f"━━━━━━━━━━━━━━━━━━━━━━━\n"
                                        f"📊 {sym}\n"
                                        f"💵 PnL: <b>${pnl:.2f}</b> (vượt -${max_loss})\n"
                                        f"⏰ {datetime.now().strftime('%H:%M:%S')}"
                                    )
                            except Exception:
                                pass
                            with lock:
                                _ml_open_ms = 0
                                for t in reversed(state.get("trade_log", [])):
                                    if t.get("symbol") == sym and t.get("status") == "OPEN":
                                        try:
                                            from datetime import datetime as _dtp_ml
                                            _ml_open_ms = int(_dtp_ml.strptime(t["time"], "%Y-%m-%d %H:%M:%S").timestamp() * 1000)
                                        except Exception:
                                            pass
                                        break
                            time.sleep(0.5)
                            _ml_actual_pnl = _fetch_actual_pnl(exchange, sym, "LONG" if amt > 0 else "SHORT",
                                                               qty, entry, p.get("_mark", mark), _ml_open_ms)
                            with lock:
                                for t in reversed(state.get("trade_log", [])):
                                    if t.get("symbol") == sym and t.get("status") == "OPEN":
                                        t.update({"status": "CLOSED", "close": p.get("_mark", mark),
                                                  "pnl_usdt": round(_ml_actual_pnl, 2), "pnl_pct": round(p.get("_pct", 0), 2)})
                                        break
                            from trade_history import save_history
                            save_history(state["trade_log"])
                        except Exception as e:
                            logger.error(f"[MAX LOSS] Close failed {sym}: {e}")

        except Exception as e:
            consecutive_errors += 1
            wait = min(30, 5 * consecutive_errors)
            logger.error(f"Price updater: {e} — retry in {wait}s ({consecutive_errors} errors)")
            time.sleep(wait)
            continue
        time.sleep(3)  # update giá mỗi 3s

# ============================================================
# THREAD 2: Trade engine mỗi 60 giây
# ============================================================

def _get_daily_pnl() -> float:
    """Tính PnL trong ngày hôm nay từ trade_log."""
    from datetime import datetime as _dt
    today = _dt.now().strftime("%Y-%m-%d")
    with lock:
        logs = list(state.get("trade_log", []))
    daily = sum(
        t.get("pnl_usdt", 0)
        for t in logs
        if t.get("status") == "CLOSED"
        and t.get("time", "").startswith(today)
    )
    return float(daily)


def _get_consecutive_losses() -> int:
    """Đếm số lần thua liên tiếp gần nhất từ trade_log."""
    with lock:
        logs = list(state.get("trade_log", []))
    closed = [t for t in logs if t.get("status") == "CLOSED"]
    closed.sort(key=lambda t: t.get("time", ""), reverse=True)
    count = 0
    for t in closed:
        if (t.get("pnl_usdt", 0) or 0) < 0:
            count += 1
        else:
            break
    return count


def check_daily_kill_switch(balance: float) -> dict:
    """
    Kiểm tra Daily Kill Switch trước khi vào lệnh mới.

    Returns:
        {"ok": bool, "reason": str}
    """
    if not getattr(config, "DAILY_KILL_SWITCH_ENABLED", True):
        return {"ok": True, "reason": "kill switch disabled"}

    max_loss_pct   = getattr(config, "MAX_DAILY_LOSS_PCT",        0.03)
    max_consec     = getattr(config, "MAX_CONSECUTIVE_LOSSES",    3)
    pause_secs     = getattr(config, "CONSECUTIVE_LOSS_PAUSE_SECS", 1800)

    # Check daily loss %
    daily_pnl = _get_daily_pnl()
    max_loss_usdt = balance * max_loss_pct
    if daily_pnl <= -max_loss_usdt:
        return {
            "ok": False,
            "reason": f"Daily loss ${daily_pnl:.2f} >= limit ${max_loss_usdt:.2f} ({max_loss_pct*100:.0f}%)",
        }

    # Check consecutive losses → pause
    consec = _get_consecutive_losses()
    if consec >= max_consec:
        last_loss_ts = state.get("last_loss_time", 0)
        elapsed = time.time() - last_loss_ts
        if elapsed < pause_secs:
            remaining = int(pause_secs - elapsed)
            return {
                "ok": False,
                "reason": f"{consec} lỗ liên tiếp → pause còn {remaining//60}m{remaining%60:02d}s",
            }

    return {"ok": True, "reason": f"daily={daily_pnl:+.2f} consec={consec}"}


def calc_qty(balance, entry, sl, symbol="", exchange=None):
    """
    Tính qty theo Risk% / SL distance (P0 position sizing).
    Fallback về MAX_ORDER_USDT nếu SL không hợp lệ.
    """
    import math as _math

    # ── P0: Risk-based sizing ─────────────────────────────────
    risk_pct     = getattr(config, "RISK_PER_TRADE_PCT",  0.01)   # 1%
    # Max notional = balance × 50% (tự scale theo balance)
    # Có thể override bằng RISK_MAX_ORDER_USDT nếu set > 0
    _cfg_max     = getattr(config, "RISK_MAX_ORDER_USDT", 0)
    max_notional = _cfg_max if _cfg_max > 0 else balance * 0.5

    if entry > 0 and sl > 0 and abs(entry - sl) > 0:
        sl_dist_pct = abs(entry - sl) / entry          # e.g. 0.02 = 2%
        risk_usdt   = balance * risk_pct               # e.g. $100 × 1% = $1
        # notional = risk / sl_dist
        notional    = risk_usdt / sl_dist_pct          # e.g. $1 / 2% = $50
        notional    = min(notional, max_notional)      # hard cap
        qty         = notional / entry
        logger.debug(f"[SizeCalc] bal=${balance:.2f} risk={risk_pct*100:.1f}%=${risk_usdt:.3f} "
                    f"sl_dist={sl_dist_pct*100:.2f}% notional=${notional:.2f} "
                    f"max_notional=${max_notional:.2f} qty={qty:.4f}")
    else:
        # Fallback: dùng MAX_ORDER_USDT cố định
        notional    = min(config.MAX_ORDER_USDT, max_notional)
        qty         = (notional * config.LEVERAGE) / entry if entry > 0 else 1.0

    # ── Lấy stepSize + maxQty + min_notional từ Binance API ──
    step         = 1.0
    max_qty      = None
    decimals     = 0
    min_notional = 5.0
    if exchange and symbol:
        try:
            step, max_qty, decimals, min_notional = exchange.get_qty_precision(symbol)
        except Exception:
            pass

    if max_qty is None:
        if entry >= 10000:  max_qty = 100
        elif entry >= 1000: max_qty = 1000
        elif entry >= 100:  max_qty = 10000
        elif entry >= 10:   max_qty = 100000
        elif entry >= 1:    max_qty = 500000
        elif entry >= 0.1:  max_qty = 50000
        elif entry >= 0.01: max_qty = 20000
        else:               max_qty = 10000

    qty = min(qty, max_qty)

    # Hard cap notional
    max_notional_qty = max_notional / entry if entry > 0 else qty
    qty = min(qty, max_notional_qty)

    # Round theo stepSize
    if step >= 1:
        qty = int(qty // step) * int(step)
    else:
        qty = round(int(qty / step) * step, decimals)

    # Đảm bảo notional >= min_notional (tránh lỗi 400)
    min_qty_notional = min_notional / entry if entry > 0 else step
    if step >= 1:
        min_qty_notional = max(step, int(_math.ceil(min_qty_notional / step)) * int(step))
    else:
        min_qty_notional = max(step, round(_math.ceil(min_qty_notional / step) * step, decimals))
    qty = max(qty, min_qty_notional)

    return max(qty, step)

def trade_engine(exchange, notifier):
    # Startup noti — retry nếu bị rate limit
    for attempt in range(5):
        try:
            bal = exchange.get_account_balance()
            with lock: state["balance"] = bal
            notifier.telegram.send(
                f"🚀 <b>MULTI-COIN BOT STARTED</b>\n"
                f"💼 Balance: <b>${bal:,.2f} USDT</b>\n"
                f"⚡ Leverage: <b>{config.LEVERAGE}x</b>\n"
                f"📊 Scanning <b>{len(WATCHLIST)} coins</b> mỗi {config.LOOP_INTERVAL_SECONDS}s\n"
                f"⏰ {datetime.now().strftime('%H:%M:%S')}"
            )
            return
        except Exception as e:
            if "418" in str(e):
                wait = 30 * (attempt + 1)
                logger.warning(f"Rate limited (418), waiting {wait}s... (attempt {attempt+1}/5)")
                time.sleep(wait)
            else:
                logger.error(f"trade_engine startup error: {e}")
                return

# ============================================================
# THREAD 2a: Monitor SL/TP cho position đang mở (mỗi 5 giây)
# ============================================================
def monitor_engine(exchange, notifier):
    while state["running"]:
        try:
            with lock:
                pos   = state["position"]
                sym   = state["symbol"]
                entry = state["entry"]
                sl    = state["sl"]
                tp    = state["tp"]
                qty   = state["qty"]

            if not pos:
                time.sleep(5)
                continue

            cp = exchange.get_mark_price(sym)
            with lock: state["prices"][sym] = cp

            # SL/TP đã được đặt trên Binance → KHÔNG tự đóng lệnh ở đây
            # Chỉ cập nhật trailing stop để điều chỉnh SL order trên Binance nếu cần

            # Trailing stop — chỉ update state nội bộ, không đóng market
            if config.TRAILING_STOP:
                with lock:
                    trail = state.get("trail_ext", entry)
                if pos == "LONG" and cp > trail:
                    new_sl = cp * (1 - config.TRAILING_STOP_PCT)
                    with lock:
                        if new_sl > state["sl"]:
                            state["sl"] = new_sl
                            state["trail_ext"] = cp
                            logger.info(f"Trailing SL → ${new_sl:.4f}")
                elif pos == "SHORT" and cp < trail:
                    new_sl = cp * (1 + config.TRAILING_STOP_PCT)
                    with lock:
                        if new_sl < state["sl"]:
                            state["sl"] = new_sl
                            state["trail_ext"] = cp
                            logger.info(f"Trailing SL → ${new_sl:.4f}")

        except Exception as e:
            logger.error(f"Monitor engine: {e}", exc_info=True)
        time.sleep(3)

# ============================================================
# ============================================================
# THREAD 2a2: Position Reversal Monitor — chốt lời sớm khi đảo chiều
# Mỗi 10s: scan tất cả open positions
# Nếu đang có lời + xuất hiện dấu hiệu đảo chiều → đóng ngay
# ============================================================
def position_reversal_monitor(exchange, notifier):
    """
    Monitor tất cả open positions.
    Khi đang có lời mà phát hiện đảo chiều → đóng trước khi về entry / dính SL.
    Điều kiện đảo chiều (cần >= 2/3):
      1. RSI đảo chiều: SHORT đang lời mà RSI < 35 rồi bật lên > 40
      2. EMA cross ngược chiều lệnh
      3. Giá đã chạm TP 50%+ rồi quay đầu > 30% khoảng TP
    """
    import time as _time
    _time.sleep(15)  # Đợi bot ổn định
    logger.info("[ReversalMon] Started — monitoring all positions for early exit")

    # Track RSI trước đó cho từng symbol
    _prev_rsi = {}
    _min_price = {}  # SHORT: giá thấp nhất đạt được
    _max_price = {}  # LONG: giá cao nhất đạt được

    while state["running"]:
        if _bot_paused():  # bot tắt = không tự quản lý vị thế
            time.sleep(5)
            continue
        try:
            with lock:
                open_positions = list(state.get("open_positions", []))
                # Chỉ áp dụng reversal monitor cho lệnh do PUMP engine vào
                pump_trade_syms = set(state.get("pump_trade_symbols", set()))

            for pos in open_positions:
                symbol = pos.get("symbol", "")
                amt    = float(pos.get("positionAmt", 0))
                if amt == 0:
                    continue

                # ── CHỈ áp dụng cho lệnh pump — bỏ qua lệnh scan thường ──
                if symbol not in pump_trade_syms or _is_grid_symbol(symbol):
                    continue

                side       = "SHORT" if amt < 0 else "LONG"
                entry      = float(pos.get("entryPrice", 0))
                mark_price = pos.get("_mark", 0) or float(pos.get("markPrice", 0))
                pnl        = pos.get("_pnl", 0)
                pnl_pct    = pos.get("_pct", 0)

                if entry <= 0 or mark_price <= 0:
                    continue

                # Chỉ check khi đang có lời >= 0.3%
                if pnl_pct < 0.3:
                    continue

                # Lời >= 10% → để Trailing Lock lo, Reversal Monitor không đóng
                if pnl_pct >= 10.0:
                    continue

                # ── MFE Retracement logic ──
                mfe_key = f"_mfe_{symbol}"
                with lock:
                    if side == "SHORT":
                        mfe_price = state.get(mfe_key, mark_price)
                        if mark_price < mfe_price:
                            state[mfe_key] = mark_price
                            mfe_price = mark_price
                    else:
                        mfe_price = state.get(mfe_key, mark_price)
                        if mark_price > mfe_price:
                            state[mfe_key] = mark_price
                            mfe_price = mark_price

                if side == "SHORT":
                    mfe_pct = (entry - mfe_price) / entry * 100
                else:
                    mfe_pct = (mfe_price - entry) / entry * 100

                # ── Breakeven Exit: Peak Profit Trailing with Reversal Confirmation ──
                min_hold   = getattr(config, "BREAKEVEN_PUMP_HOLD_SECONDS", 180)
                peak_pct   = getattr(config, "BREAKEVEN_PUMP_PEAK_PCT", 3.0)
                pnl_floor  = getattr(config, "BREAKEVEN_PUMP_PNL_FLOOR", 1.0)

                entry_time = None
                with lock:
                    for t in reversed(state.get("trade_log", [])):
                        if t.get("symbol") == symbol and t.get("status") == "OPEN":
                            entry_time = t.get("time")
                            break
                held_secs = 0
                if entry_time:
                    try:
                        held_secs = (datetime.now() - datetime.strptime(entry_time, "%Y-%m-%d %H:%M:%S")).total_seconds()
                    except Exception:
                        pass
                else:
                    held_secs = 9999  # không tìm được → coi như đã hold đủ

                if not getattr(config, "BREAKEVEN_EXIT_ENABLED", True):
                    pass
                elif held_secs < min_hold:
                    pass  # chưa đủ thời gian hold — chưa kích hoạt
                elif mfe_pct < peak_pct:
                    pass  # chưa đạt peak profit tối thiểu — chưa kích hoạt trailing
                else:
                    # Đã hold đủ min_hold VÀ đạt peak_pct → trailing kích hoạt
                    if pnl_pct <= pnl_floor:
                        with lock:
                            state.pop(mfe_key, None)
                            state.pop(f"_be_rev_{symbol}", None)
                        qty = abs(amt)
                        close_side = "SELL" if side == "LONG" else "BUY"
                        try:
                            exchange.place_market_order(symbol, close_side, qty, reduce_only=True)
                            _cancel_all_orders_if_unprotected(exchange, symbol, "AutoCleanup")
                            notifier.telegram.send(
                                f"🔄 <b>⏱ HOLD EXIT (Pump)</b>: {symbol} {side}\n"
                                f"Hold {held_secs:.0f}s · lời rút về {pnl_pct:.1f}% ≤ floor {pnl_floor:.1f}% → chốt\n"
                                f"Peak đạt: {mfe_pct:.1f}%\n"
                                f"⏰ {datetime.now().strftime('%H:%M:%S')}"
                            )
                            logger.info(f"[ReversalMon] HOLD EXIT {symbol}: held={held_secs:.0f}s pnl={pnl_pct:.1f}% <= floor={pnl_floor:.1f}%")
                            continue
                        except Exception as e:
                            logger.error(f"[ReversalMon] HOLD EXIT close {symbol}: {e}")

                # ── MFE retracement >= 40% → đóng giữ lời ──
                if mfe_pct >= 3.0:
                    if side == "SHORT":
                        if entry - mfe_price > 0:
                            retracement = (mark_price - mfe_price) / (entry - mfe_price)
                        else:
                            retracement = 0
                    else:
                        if mfe_price - entry > 0:
                            retracement = (mfe_price - mark_price) / (mfe_price - entry)
                        else:
                            retracement = 0

                    if retracement >= 0.40 and pnl_pct > 0.3:
                        # Chỉ đóng khi còn lời thực tế (pnl_pct > 0.3%)
                        # Tránh MFE EXIT khi giá đã hồi vượt entry → lệnh đang lỗ
                        with lock:
                            state.pop(mfe_key, None)
                        qty = abs(amt)
                        close_side = "SELL" if side == "LONG" else "BUY"
                        try:
                            exchange.place_market_order(symbol, close_side, qty, reduce_only=True)
                            _cancel_all_orders_if_unprotected(exchange, symbol, "AutoCleanup")
                            notifier.telegram.send(
                                f"🔄 <b>MFE EXIT</b>: {symbol} {side}\n"
                                f"MFE={mfe_pct:.1f}% → hồi {retracement*100:.0f}% → lời {pnl_pct:.1f}%\n"
                                f"⏰ {datetime.now().strftime('%H:%M:%S')}"
                            )
                            logger.info(f"[ReversalMon] MFE EXIT {symbol}: mfe={mfe_pct:.1f}% retrace={retracement*100:.0f}%")
                        except Exception as e:
                            logger.error(f"[ReversalMon] MFE close {symbol}: {e}")
                        continue
                    elif retracement >= 0.40 and pnl_pct <= 0.3:
                        # Hồi đủ nhưng đang lỗ/hòa vốn → để SL lo, không đóng thêm lần
                        logger.info(f"[ReversalMon] MFE SKIP {symbol}: retrace={retracement*100:.0f}% nhưng pnl={pnl_pct:.1f}% — để SL xử lý")

                try:
                    # Lấy klines 1m để bắt đảo chiều nhanh
                    klines = exchange.get_klines(symbol, "1m", limit=30)
                    df = _klines_to_df(klines)
                    if df is None or len(df) < 10:
                        continue

                    rsi_series = calculate_rsi(df["close"], 14)
                    rsi_now    = rsi_series.iloc[-1]
                    rsi_prev   = _prev_rsi.get(symbol, rsi_now)

                    ema9  = calculate_ema(df["close"], 9).iloc[-1]
                    ema21 = calculate_ema(df["close"], 21).iloc[-1]
                    close = df["close"].iloc[-1]

                    # Track giá cực trị
                    if side == "SHORT":
                        if symbol not in _min_price or mark_price < _min_price[symbol]:
                            _min_price[symbol] = mark_price
                        min_reached = _min_price[symbol]
                        # % giá đã đi từ entry xuống đáy
                        profit_travel = (entry - min_reached) / entry * 100
                        # % giá đã quay đầu từ đáy lên
                        pullback = (mark_price - min_reached) / max(min_reached, 0.0001) * 100
                    else:
                        if symbol not in _max_price or mark_price > _max_price[symbol]:
                            _max_price[symbol] = mark_price
                        max_reached = _max_price[symbol]
                        profit_travel = (max_reached - entry) / entry * 100
                        pullback = (max_reached - mark_price) / max(max_reached, 0.0001) * 100

                    # ── Điều kiện đảo chiều ──────────────────
                    signals = []

                    # 1. RSI đảo chiều — ngưỡng chặt hơn để tránh false positive khi pump
                    if side == "SHORT":
                        # SHORT đang lời: RSI phải về oversold thật (<35) rồi mới bật
                        # Tránh bắt RSI dao động bình thường trong pump
                        if rsi_prev < 35 and rsi_now > rsi_prev + 5:
                            signals.append(f"RSI bounce {rsi_prev:.0f}→{rsi_now:.0f}")
                    else:
                        # LONG đang lời: RSI đã lên overbought cao (>70) rồi quay xuống rõ
                        if rsi_prev > 70 and rsi_now < rsi_prev - 6:
                            signals.append(f"RSI drop {rsi_prev:.0f}→{rsi_now:.0f}")

                    # 2. EMA cross ngược chiều — cần giá close ĐÃ vượt EMA21
                    # Tránh trigger khi EMA9 > EMA21 do đang giữa pump spike (giá chưa quay đầu)
                    if side == "SHORT" and ema9 > ema21 and close > ema21 * 1.003:
                        # SHORT bị đảo: giá close vẫn vọt cao hơn EMA21 rõ ràng — chưa phải reversal thật
                        # Chỉ tính signal khi close đã kéo EMA9 lên trên EMA21 VÀ profit_travel > 0
                        # (tức giá đã đi về hướng short rồi mới quay ngược lại)
                        if profit_travel > 0.5:
                            signals.append(f"EMA cross UP (9>{21:.0f}) sau lời {profit_travel:.1f}%")
                    elif side == "LONG" and ema9 < ema21 and close < ema21 * 0.997:
                        signals.append(f"EMA cross DOWN (9<21)")

                    # 3. Pullback mạnh sau khi đã đi được lời tốt
                    # Yêu cầu profit_travel >= 2% (đã lời thật, không phải vừa vào)
                    # và pullback >= 40% (hồi đáng kể)
                    if profit_travel >= 2.0 and pullback >= 40:
                        signals.append(f"Pullback {pullback:.0f}% sau khi profit_travel={profit_travel:.1f}%")

                    _prev_rsi[symbol] = rsi_now

                    # Luôn cần >= 2 tín hiệu — bỏ fast-path 1 signal
                    # Lệnh pump nhẹ chưa đủ lời không nên bị cắt chỉ vì 1 pullback ngắn
                    min_signals = 2
                    if len(signals) < min_signals:
                        continue

                    # Kiểm tra config có bật không
                    if not getattr(config, "REVERSAL_MONITOR_ENABLED", True):
                        continue

                    alert_only = getattr(config, "REVERSAL_ALERT_ONLY", False)

                    if alert_only:
                        # Chỉ gửi alert, không đóng
                        notifier.telegram.send(
                            f"⚠️ <b>REVERSAL ALERT</b> (chưa đóng)\n"
                            f"━━━━━━━━━━━━━━━━━━\n"
                            f"🪙 {symbol} {side} | Lời {pnl_pct:.1f}%\n"
                            f"📍 Entry: ${entry:.4f} | Mark: ${mark_price:.4f}\n"
                            f"⚠️ Dấu hiệu đảo chiều:\n"
                            + "\n".join([f"  • {s}" for s in signals]) + "\n"
                            f"⏰ {datetime.now().strftime('%H:%M:%S')}"
                        )
                        logger.info(f"[ReversalMon] ALERT ONLY {symbol}: {signals}")
                        continue

                    # ── Đóng position ────────────────────────
                    qty      = abs(amt)
                    close_side = "BUY" if side == "SHORT" else "SELL"
                    cur_price  = exchange.get_ticker_price(symbol)

                    exchange.place_market_order(symbol, close_side, qty, reduce_only=True)
                    _cancel_all_orders_if_unprotected(exchange, symbol, "AutoCleanup")

                    # Lấy open_time từ trade_log để query PnL đúng lệnh
                    _open_ms = 0
                    with lock:
                        for _t in reversed(state.get("trade_log", [])):
                            if _t.get("symbol") == symbol and _t.get("status") == "OPEN":
                                try:
                                    from datetime import datetime as _dtp2
                                    _open_ms = int(_dtp2.strptime(_t["time"], "%Y-%m-%d %H:%M:%S").timestamp() * 1000)
                                except Exception:
                                    pass
                                break
                    time.sleep(0.5)  # chờ Binance settle income record
                    actual_pnl = _fetch_actual_pnl(exchange, symbol, side, qty, entry, cur_price, _open_ms)
                    icon = "✅" if actual_pnl >= 0 else "⚠️"

                    # Ghi trade log
                    with lock:
                        for t in reversed(state.get("trade_log", [])):
                            if t.get("symbol") == symbol and t.get("status") == "OPEN":
                                t.update({
                                    "status":   "CLOSED",
                                    "close":    cur_price,
                                    "pnl_usdt": round(actual_pnl, 2),
                                    "pnl_pct":  round(pnl_pct, 2),
                                })
                                break
                        from trade_history import save_history
                        save_history(state["trade_log"])
                        # Reset price tracker
                        _min_price.pop(symbol, None)
                        _max_price.pop(symbol, None)

                    notifier.telegram.send(
                        f"🔄 <b>REVERSAL EXIT — Chốt lời sớm</b>\n"
                        f"━━━━━━━━━━━━━━━━━━\n"
                        f"🪙 {symbol} {side} | Lời {pnl_pct:.1f}%\n"
                        f"📍 Entry: ${entry:.4f} → Close: ${cur_price:.4f}\n"
                        f"⚠️ Tín hiệu đảo chiều:\n"
                        + "\n".join([f"  • {s}" for s in signals]) + "\n"
                        f"{icon} PnL: <b>${actual_pnl:+.2f}</b>\n"
                        f"⏰ {datetime.now().strftime('%H:%M:%S')}"
                    )
                    logger.info(
                        f"[ReversalMon] EXIT {symbol} {side} "
                        f"pnl={actual_pnl:+.2f} signals={signals}"
                    )

                except Exception as e:
                    logger.debug(f"[ReversalMon] {symbol}: {e}")

        except Exception as e:
            logger.error(f"[ReversalMon] Loop error: {e}")

        _time.sleep(10)


# ============================================================
# THREAD 2a3: Scan Position Protector — chốt lời sớm cho lệnh SCAN thường
# Mỗi 15s: check positions KHÔNG phải pump trade
# Nếu đang có lời + có dấu hiệu đảo chiều → đóng trước khi về entry
# Điều kiện nhẹ hơn pump reversal (scan coin không xả nhanh như pump)
# ============================================================
def scan_position_protector(exchange, notifier):
    """
    Bảo vệ lợi nhuận cho lệnh scan thường.
    Chỉ check coin KHÔNG trong pump_trade_symbols.
    Điều kiện đóng sớm (cần >= 2/3):
      1. RSI đảo chiều rõ trên 15m (không dùng 1m vì nhiều noise)
      2. EMA9 cross EMA21 ngược chiều lệnh trên 15m
      3. Giá đã đi được >= 1% lời rồi quay đầu >= 40% khoảng đó
    Fast-path 1m: khi pump ngắn hạn mà 15m chưa kịp phản ánh,
    check thêm 1m — cần >= 2/3 tín hiệu 1m để đóng sớm.
    """
    import time as _time
    _time.sleep(30)  # Đợi bot ổn định
    logger.info("[ScanProtector] Started — protecting scan positions")

    _prev_rsi      = {}     # RSI prev trên 15m
    _prev_rsi_1m   = {}     # RSI prev trên 1m
    _max_price     = {}     # LONG: giá cao nhất
    _min_price     = {}     # SHORT: giá thấp nhất
    _last_klines   = {}     # cache klines để giảm API calls

    while state["running"]:
        if _bot_paused():  # bot tắt = không tự quản lý vị thế
            time.sleep(5)
            continue
        try:
            with lock:
                open_positions = list(state.get("open_positions", []))
                pump_trade_syms = set(state.get("pump_trade_symbols", set()))

            for pos in open_positions:
                symbol = pos.get("symbol", "")
                amt    = float(pos.get("positionAmt", 0))
                if amt == 0:
                    continue

                # Chỉ xử lý lệnh SCAN thường — bỏ qua pump trades
                if symbol in pump_trade_syms or _is_grid_symbol(symbol):
                    continue

                side       = "LONG" if amt > 0 else "SHORT"
                entry      = float(pos.get("entryPrice", 0))
                mark_price = pos.get("_mark", 0) or float(pos.get("markPrice", 0))
                pnl_pct    = pos.get("_pct", 0)

                if entry <= 0 or mark_price <= 0:
                    continue

                # Chỉ check khi đang có lời >= 0.8% (lệnh scan cần lời nhiều hơn pump)
                if pnl_pct < 0.8:
                    continue

                # Không đóng nếu config tắt
                if not getattr(config, "SCAN_PROTECT_ENABLED", True):
                    continue

                # Không đóng nếu đang lỗ
                if pnl_pct <= 0:
                    continue

                # Lời >= 8% → để Trailing Lock / MFE lo, không cắt sớm
                # Tránh cắt SHORT giữa pump khi giá chưa kịp đảo chiều thật
                if pnl_pct >= 8.0:
                    continue

                # Track giá cực trị (dùng chung cho cả 15m và 1m)
                if side == "LONG":
                    if symbol not in _max_price or mark_price > _max_price[symbol]:
                        _max_price[symbol] = mark_price
                    max_reached   = _max_price[symbol]
                    profit_travel = (max_reached - entry) / entry * 100
                    pullback      = (max_reached - mark_price) / max(max_reached, 0.0001) * 100
                else:
                    if symbol not in _min_price or mark_price < _min_price[symbol]:
                        _min_price[symbol] = mark_price
                    min_reached   = _min_price[symbol]
                    profit_travel = (entry - min_reached) / entry * 100
                    pullback      = (mark_price - min_reached) / max(min_reached, 0.0001) * 100

                try:
                    from indicators import calculate_rsi, calculate_ema

                    # ── FAST PATH: check 1m trước — bắt pump ngắn hạn ──────
                    # Dùng khi 15m chưa kịp phản ánh (pump diễn ra trong 1-3 candle)
                    klines_1m = exchange.get_klines(symbol, "1m", limit=30)
                    df_1m = _klines_to_df(klines_1m)
                    closed_1m = False
                    if df_1m is not None and len(df_1m) >= 10:
                        rsi_1m     = calculate_rsi(df_1m["close"], 14)
                        rsi_1m_now = rsi_1m.iloc[-1]
                        rsi_1m_prev = _prev_rsi_1m.get(symbol, rsi_1m_now)
                        ema9_1m    = calculate_ema(df_1m["close"], 9).iloc[-1]
                        ema21_1m   = calculate_ema(df_1m["close"], 21).iloc[-1]

                        sigs_1m = []

                        # 1. RSI drop trên 1m
                        if side == "LONG":
                            if rsi_1m_prev > 65 and rsi_1m_now < rsi_1m_prev - 5:
                                sigs_1m.append(f"RSI1m drop {rsi_1m_prev:.0f}→{rsi_1m_now:.0f}")
                        else:
                            if rsi_1m_prev < 35 and rsi_1m_now > rsi_1m_prev + 5:
                                sigs_1m.append(f"RSI1m bounce {rsi_1m_prev:.0f}→{rsi_1m_now:.0f}")

                        # 2. EMA cross trên 1m
                        if side == "LONG" and ema9_1m < ema21_1m:
                            sigs_1m.append(f"EMA9<EMA21 1m (bearish)")
                        elif side == "SHORT" and ema9_1m > ema21_1m:
                            sigs_1m.append(f"EMA9>EMA21 1m (bullish)")

                        # 3. Pullback >= 40% trên 1m (cùng ngưỡng 15m, không hạ)
                        if profit_travel >= 1.0 and pullback >= 40:
                            sigs_1m.append(f"Pullback {pullback:.0f}% 1m (travel={profit_travel:.1f}%)")

                        _prev_rsi_1m[symbol] = rsi_1m_now

                        if len(sigs_1m) >= 2:
                            qty        = abs(amt)
                            close_side = "SELL" if side == "LONG" else "BUY"
                            cur_price  = exchange.get_ticker_price(symbol)

                            exchange.place_market_order(symbol, close_side, qty, reduce_only=True)
                            _cancel_all_orders_if_unprotected(exchange, symbol, "AutoCleanup")

                            _open_ms2 = 0
                            with lock:
                                for _t2 in reversed(state.get("trade_log", [])):
                                    if _t2.get("symbol") == symbol and _t2.get("status") == "OPEN":
                                        try:
                                            from datetime import datetime as _dtp3
                                            _open_ms2 = int(_dtp3.strptime(_t2["time"], "%Y-%m-%d %H:%M:%S").timestamp() * 1000)
                                        except Exception:
                                            pass
                                        break
                            time.sleep(0.5)
                            actual_pnl = _fetch_actual_pnl(exchange, symbol, side, qty, entry, cur_price, _open_ms2)
                            icon       = "✅" if actual_pnl >= 0 else "⚠️"

                            with lock:
                                for t in reversed(state.get("trade_log", [])):
                                    if t.get("symbol") == symbol and t.get("status") == "OPEN":
                                        t.update({
                                            "status":   "CLOSED",
                                            "close":    cur_price,
                                            "pnl_usdt": round(actual_pnl, 2),
                                            "pnl_pct":  round(pnl_pct, 2),
                                        })
                                        break
                                from trade_history import save_history
                                save_history(state["trade_log"])
                                _max_price.pop(symbol, None)
                                _min_price.pop(symbol, None)

                            notifier.telegram.send(
                                f"🛡 <b>SCAN PROTECT (1m fast)</b> — Chốt lời sớm\n"
                                f"━━━━━━━━━━━━━━━━━━\n"
                                f"🪙 {symbol} {side} | Lời {pnl_pct:.1f}%\n"
                                f"📍 Entry: ${entry:.6g} → Close: ${cur_price:.6g}\n"
                                f"⚠️ Tín hiệu 1m:\n"
                                + "\n".join([f"  • {s}" for s in sigs_1m]) + "\n"
                                f"{icon} PnL: <b>${actual_pnl:+.2f}</b>\n"
                                f"⏰ {datetime.now().strftime('%H:%M:%S')}"
                            )
                            logger.info(f"[ScanProtector] 1m EXIT {symbol} {side} pnl={actual_pnl:+.2f} sigs={sigs_1m}")
                            closed_1m = True

                    if closed_1m:
                        continue

                    # ── NORMAL PATH: check 15m ─────────────────────────────
                    klines = exchange.get_klines(symbol, "15m", limit=30)
                    df = _klines_to_df(klines)
                    if df is None or len(df) < 15:
                        continue

                    rsi_series = calculate_rsi(df["close"], 14)
                    rsi_now    = rsi_series.iloc[-1]
                    rsi_prev   = _prev_rsi.get(symbol, rsi_now)
                    ema9       = calculate_ema(df["close"], 9).iloc[-1]
                    ema21      = calculate_ema(df["close"], 21).iloc[-1]

                    signals = []

                    # 1. RSI đảo chiều trên 15m
                    if side == "LONG":
                        if rsi_prev > 65 and rsi_now < rsi_prev - 5:
                            signals.append(f"RSI15m drop {rsi_prev:.0f}→{rsi_now:.0f}")
                    else:
                        if rsi_prev < 35 and rsi_now > rsi_prev + 5:
                            signals.append(f"RSI15m bounce {rsi_prev:.0f}→{rsi_now:.0f}")

                    # 2. EMA cross ngược chiều
                    if side == "LONG" and ema9 < ema21:
                        signals.append(f"EMA9<EMA21 (bearish cross)")
                    elif side == "SHORT" and ema9 > ema21:
                        signals.append(f"EMA9>EMA21 (bullish cross)")

                    # 3. Pullback mạnh sau khi đã lời tốt
                    if profit_travel >= 1.0 and pullback >= 40:
                        signals.append(f"Pullback {pullback:.0f}% (profit_travel={profit_travel:.1f}%)")

                    _prev_rsi[symbol] = rsi_now

                    # Cần >= 2 tín hiệu
                    if len(signals) < 2:
                        continue

                    # ── Đóng position ──────────────────────────
                    qty        = abs(amt)
                    close_side = "SELL" if side == "LONG" else "BUY"
                    cur_price  = exchange.get_ticker_price(symbol)

                    exchange.place_market_order(symbol, close_side, qty, reduce_only=True)
                    _cancel_all_orders_if_unprotected(exchange, symbol, "AutoCleanup")

                    _open_ms3 = 0
                    with lock:
                        for _t3 in reversed(state.get("trade_log", [])):
                            if _t3.get("symbol") == symbol and _t3.get("status") == "OPEN":
                                try:
                                    from datetime import datetime as _dtp4
                                    _open_ms3 = int(_dtp4.strptime(_t3["time"], "%Y-%m-%d %H:%M:%S").timestamp() * 1000)
                                except Exception:
                                    pass
                                break
                    time.sleep(0.5)
                    actual_pnl = _fetch_actual_pnl(exchange, symbol, side, qty, entry, cur_price, _open_ms3)
                    icon       = "✅" if actual_pnl >= 0 else "⚠️"

                    with lock:
                        for t in reversed(state.get("trade_log", [])):
                            if t.get("symbol") == symbol and t.get("status") == "OPEN":
                                t.update({
                                    "status":   "CLOSED",
                                    "close":    cur_price,
                                    "pnl_usdt": round(actual_pnl, 2),
                                    "pnl_pct":  round(pnl_pct, 2),
                                })
                                break
                        from trade_history import save_history
                        save_history(state["trade_log"])
                        _max_price.pop(symbol, None)
                        _min_price.pop(symbol, None)

                    notifier.telegram.send(
                        f"🛡 <b>SCAN PROTECT — Chốt lời sớm</b>\n"
                        f"━━━━━━━━━━━━━━━━━━\n"
                        f"🪙 {symbol} {side} | Lời {pnl_pct:.1f}%\n"
                        f"📍 Entry: ${entry:.6g} → Close: ${cur_price:.6g}\n"
                        f"⚠️ Dấu hiệu đảo chiều:\n"
                        + "\n".join([f"  • {s}" for s in signals]) + "\n"
                        f"{icon} PnL: <b>${actual_pnl:+.2f}</b>\n"
                        f"⏰ {datetime.now().strftime('%H:%M:%S')}"
                    )
                    logger.info(f"[ScanProtector] EXIT {symbol} {side} pnl={actual_pnl:+.2f} signals={signals}")

                except Exception as e:
                    logger.debug(f"[ScanProtector] {symbol}: {e}")

        except Exception as e:
            logger.error(f"[ScanProtector] Loop error: {e}")

        _time.sleep(15)

# ── Interruptible sleep: wake up sớm khi phát hiện spike giá ──────────────
# Dùng giá WS đã có trong state["prices"] — không tốn API call
# Trả về symbol bị spike (để scan ngay), hoặc None nếu hết thời gian
_spike_price_baseline: dict = {}   # {symbol: (price, timestamp)}

# ============================================================
# THREAD: Auto Profit Lock — chốt lời khi coin bay mạnh mà TP còn xa
# ============================================================
def auto_profit_lock(exchange, notifier):
    """Chốt lời ngay khi coin dump/pump mạnh trong 1-2s + đang lời.
    Dùng mark price WS realtime (_mark) — không dùng klines, không cần đợi nến đóng.
    """
    import time as _t
    _t.sleep(20)

    _prev_price: dict = {}   # {symbol: (price, timestamp)}
    _closed_symbols: dict = {}  # {symbol: timestamp} — cooldown to prevent re-close

    while state["running"]:
        if _bot_paused():  # bot tắt = không tự quản lý vị thế
            time.sleep(5)
            continue
        try:
            if not getattr(config, "PROFIT_LOCK_ENABLED", True):
                _t.sleep(2)
                continue

            min_pct   = getattr(config, "PROFIT_LOCK_MIN_PCT",   1.0)
            high_pct  = getattr(config, "PROFIT_LOCK_HIGH_PCT",  5.0)
            speed_pct = getattr(config, "PROFIT_LOCK_SPEED_PCT", 1.0)
            now = _t.time()

            with lock:
                open_positions = list(state.get("open_positions", []))
                pump_symbols = set(state.get("pump_trade_symbols", set()))

            for pos in open_positions:
                sym     = pos.get("symbol", "")
                amt     = float(pos.get("positionAmt", 0))
                if (amt == 0 or _is_grid_symbol(sym)
                        or not _profit_lock_applies_to_symbol(sym, pump_symbols)):
                    continue

                entry      = float(pos.get("entryPrice", 0))
                mark_price = pos.get("_mark", 0) or float(pos.get("markPrice", 0))
                pnl_pct    = pos.get("_pct", 0)

                if entry <= 0 or mark_price <= 0:
                    _prev_price[sym] = (mark_price, now)
                    continue

                side = "SHORT" if amt < 0 else "LONG"

                should_lock = False
                reason = ""

                # Lời cao → chốt ngay không cần check tốc độ
                if pnl_pct >= high_pct:
                    should_lock = True
                    reason = f"lời cao {pnl_pct:.1f}% ≥ {high_pct:.1f}%"

                elif pnl_pct >= min_pct:
                    # Tính tốc độ giá thay đổi từ lần check trước (~1s)
                    prev = _prev_price.get(sym)
                    if prev:
                        prev_price, prev_ts = prev
                        elapsed = now - prev_ts
                        if 0 < elapsed <= 5 and prev_price > 0:
                            chg_pct = (mark_price - prev_price) / prev_price * 100
                            # SHORT đang lời = giá đang giảm nhanh (chg âm)
                            if side == "SHORT" and chg_pct <= -speed_pct:
                                should_lock = True
                                reason = f"SHORT: dump {abs(chg_pct):.2f}% trong {elapsed:.1f}s, lời {pnl_pct:.1f}%"
                            # LONG đang lời = giá đang tăng nhanh (chg dương)
                            elif side == "LONG" and chg_pct >= speed_pct:
                                should_lock = True
                                reason = f"LONG: pump {chg_pct:.2f}% trong {elapsed:.1f}s, lời {pnl_pct:.1f}%"

                # Cập nhật price track mỗi vòng
                _prev_price[sym] = (mark_price, now)

                if not should_lock:
                    continue

                # ═══ COOLDOWN: Tránh close 3 lần liên tục ═══
                if sym in _closed_symbols:
                    if now - _closed_symbols[sym] < 10:  # 10s cooldown
                        continue

                # Đóng lệnh. Re-read Binance under the shared symbol lock:
                # another monitor may already have reduced/closed this snapshot.
                cur_price = mark_price  # dùng mark price WS luôn, nhanh hơn REST

                try:
                    with _position_close_lock(sym):
                        live_amt = _get_live_position_amt(exchange, sym)
                        if live_amt == 0:
                            logger.info(f"[ProfitLock] Skip {sym}: position already closed")
                            _closed_symbols[sym] = now
                            _set_local_position_amt(sym, 0.0)
                            continue
                        if (live_amt > 0) != (amt > 0):
                            logger.warning(
                                f"[ProfitLock] Skip {sym}: side changed "
                                f"cached={amt:g}, live={live_amt:g}"
                            )
                            _set_local_position_amt(sym, live_amt)
                            continue

                        qty = abs(live_amt)
                        close_side = "SELL" if live_amt > 0 else "BUY"
                        exchange.place_market_order(
                            sym, close_side, qty, reduce_only=True
                        )
                        _cancel_all_orders_if_unprotected(exchange, sym, "AutoCleanup")
                        _closed_symbols[sym] = now
                        _set_local_position_amt(sym, 0.0)
                        _remove_entry_cache(sym)

                        # ═══ XÓA ARMED ENTRY nếu có ═══
                        with lock:
                            state.get("armed_entries", {}).pop(sym, None)
                            # Xóa pump trade symbol nếu có
                            pump_syms = state.get("pump_trade_symbols", set())
                            if sym in pump_syms:
                                pump_syms.discard(sym)

                    _t.sleep(0.5)
                    pnl = _fetch_actual_pnl(exchange, sym, side, qty, entry, cur_price, 0)
                    icon = "✅" if pnl >= 0 else "❌"

                    with lock:
                        for t in reversed(state.get("trade_log", [])):
                            if t.get("symbol") == sym and t.get("status") == "OPEN":
                                t.update({
                                    "status":   "CLOSED",
                                    "close":    cur_price,
                                    "pnl_usdt": round(pnl, 2),
                                    "pnl_pct":  round(pnl_pct, 2),
                                })
                                break
                        from trade_history import save_history
                        save_history(state["trade_log"])
                    notifier.telegram.send(
                        f"🔒 <b>PROFIT LOCK — Chốt lời</b>\n"
                        f"━━━━━━━━━━━━━━━━━━\n"
                        f"🪙 {sym} {side}\n"
                        f"📍 {reason}\n"
                        f"💰 Entry: ${entry:.6g} → Close: ${cur_price:.6g}\n"
                        f"{icon} PnL: <b>${pnl:+.2f}</b> ({pnl_pct:.1f}%)\n"
                        f"⏰ {datetime.now().strftime('%H:%M:%S')}"
                    )
                    logger.info(f"[ProfitLock] {sym} {side} closed: {reason} pnl=${pnl:+.2f}")
                    # Xóa track để không trigger lại
                    _prev_price.pop(sym, None)

                except Exception as e:
                    logger.error(f"[ProfitLock] close {sym}: {e}")

        except Exception as e:
            logger.debug(f"[ProfitLock] loop error: {e}")

        _t.sleep(1)  # check mỗi 1 giây — bắt dump trong 1-2s


# ============================================================
# THREAD: Trailing Profit Lock — dời SL lên theo lợi nhuận
# Khi lãi >= 3% → dời SL lên breakeven
# Khi giá đi 50% tới TP → lock 40% lợi nhuận
# Khi giá đi 70% tới TP → lock 60% lợi nhuận
# ============================================================
def mfe_scan_monitor(exchange, notifier):
    """
    MFE Retracement cho lệnh scan/quick (không phải pump).
    Khi lời >= 3% và hồi >= 40% từ MFE → đóng lệnh.
    Bật/tắt qua config.MFE_SCAN_ENABLED.
    """
    time.sleep(15)
    _mfe_prices = {}  # {symbol: mfe_price}

    while state["running"]:
        if _bot_paused():  # bot tắt = không tự quản lý vị thế
            time.sleep(5)
            continue
        try:
            if not getattr(config, "MFE_SCAN_ENABLED", True):
                time.sleep(10)
                continue

            all_pos = exchange._get("/fapi/v2/positionRisk", signed=True)
            open_pos = [p for p in all_pos if abs(float(p.get("positionAmt", 0))) > 0]

            with lock:
                pump_syms = set(state.get("pump_trade_symbols", set()))

            for pos in open_pos:
                sym  = pos["symbol"]
                amt  = float(pos.get("positionAmt", 0))
                if amt == 0:
                    continue

                # Chỉ áp dụng cho lệnh KHÔNG phải pump
                if (sym in pump_syms or _is_grid_symbol(sym)
                        or _is_profit_protection_excluded(sym)):
                    continue

                entry = float(pos.get("entryPrice", 0))
                mark  = float(pos.get("markPrice", 0)) or state.get("prices", {}).get(sym, 0)
                if entry <= 0 or mark <= 0:
                    continue

                is_long = amt > 0
                if is_long:
                    pnl_pct = (mark - entry) / entry * 100
                else:
                    pnl_pct = (entry - mark) / entry * 100

                # Track MFE — chỉ track từ lúc bot chạy, không init từ klines
                if is_long:
                    mfe = _mfe_prices.get(sym, mark)
                    if mark > mfe:
                        _mfe_prices[sym] = mark
                        mfe = mark
                else:
                    mfe = _mfe_prices.get(sym, mark)
                    if mark < mfe:
                        _mfe_prices[sym] = mark
                        mfe = mark

                # Tính MFE %
                if is_long:
                    mfe_pct = (mfe - entry) / entry * 100
                else:
                    mfe_pct = (entry - mfe) / entry * 100

                # ── Breakeven Exit: Peak Profit Trailing with Reversal Confirmation (Scan) ──
                peak_pct  = getattr(config, "BREAKEVEN_SCAN_PEAK_PCT", 2.0)
                if mfe_pct < peak_pct:
                    # chưa đủ peak → skip breakeven, chỉ MFE retracement mới check
                    pass
                else:
                    min_hold  = getattr(config, "BREAKEVEN_SCAN_HOLD_SECONDS", 300)
                    pnl_floor = getattr(config, "BREAKEVEN_SCAN_PNL_FLOOR", 0.7)
                    confirm_n = getattr(config, "BREAKEVEN_REVERSAL_CONFIRM", 2)
                    be_enabled = getattr(config, "BREAKEVEN_EXIT_ENABLED", True)
                    logger.debug(f"[MFEScan] {sym}: mfe={mfe_pct:.1f}% pnl={pnl_pct:.1f}% be_enabled={be_enabled} peak_ok={mfe_pct>=peak_pct}")

                    _entry_time = None
                    with lock:
                        for t in reversed(state.get("trade_log", [])):
                            if t.get("symbol") == sym and t.get("status") == "OPEN":
                                _entry_time = t.get("time")
                                break
                    _held_secs = 0
                    if _entry_time:
                        try:
                            _held_secs = (datetime.now() - datetime.strptime(_entry_time, "%Y-%m-%d %H:%M:%S")).total_seconds()
                        except Exception:
                            pass
                    else:
                        _held_secs = 9999  # không tìm được → coi như đã hold đủ

                    if getattr(config, "BREAKEVEN_EXIT_ENABLED", True) and _held_secs >= min_hold and mfe_pct >= peak_pct:
                        rev_key = f"_be_rev_{sym}"
                        is_reversing = False
                        if not is_long:
                            is_reversing = mark > mfe * 1.002
                        else:
                            is_reversing = mark < mfe * 0.998

                        with lock:
                            rev_count = state.get(rev_key, 0)
                            if is_reversing:
                                rev_count += 1
                                state[rev_key] = rev_count
                            else:
                                state[rev_key] = 0
                                rev_count = 0

                        if rev_count >= confirm_n and pnl_pct <= pnl_floor:
                            qty = abs(amt)
                            close_side = "SELL" if is_long else "BUY"
                            try:
                                exchange.place_market_order(sym, close_side, qty, reduce_only=True)
                                _cancel_all_orders_if_unprotected(exchange, sym, "AutoCleanup")
                                _mfe_prices.pop(sym, None)
                                with lock:
                                    state.pop(rev_key, None)
                                notifier.telegram.send(
                                    f"🔄 <b>📈 PEAK PROFIT EXIT (Scan)</b>: {sym} {'LONG' if is_long else 'SHORT'}\n"
                                    f"Peak {mfe_pct:.1f}% → reversal {rev_count}× → còn {pnl_pct:.1f}% → đóng\n"
                                    f"⏰ {datetime.now().strftime('%H:%M:%S')}"
                                )
                                continue
                            except Exception as e:
                                logger.error(f"[MFEScan] BE close {sym}: {e}")

                # Tính retracement
                retrace_pct = getattr(config, "MFE_RETRACE_PCT", 0.40)
                if is_long:
                    if mfe - entry <= 0:
                        continue
                    retracement = (mfe - mark) / (mfe - entry)
                else:
                    if entry - mfe <= 0:
                        continue
                    retracement = (mark - mfe) / (entry - mfe)

                logger.debug(f"[MFEScan] {sym}: mfe={mfe_pct:.1f}% retrace={retracement*100:.0f}% threshold={retrace_pct*100:.0f}%")

                if retracement >= retrace_pct:
                    qty = abs(amt)
                    close_side = "SELL" if is_long else "BUY"
                    try:
                        exchange.place_market_order(sym, close_side, qty, reduce_only=True)
                        _cancel_all_orders_if_unprotected(exchange, sym, "AutoCleanup")
                        _mfe_prices.pop(sym, None)
                        notifier.telegram.send(
                            f"🔄 <b>MFE EXIT (Scan)</b>: {sym} {'LONG' if is_long else 'SHORT'}\n"
                            f"MFE={mfe_pct:.1f}% → hồi {retracement*100:.0f}% → lời {pnl_pct:.1f}%\n"
                            f"⏰ {datetime.now().strftime('%H:%M:%S')}"
                        )
                        logger.info(f"[MFEScan] EXIT {sym}: mfe={mfe_pct:.1f}% retrace={retracement*100:.0f}%")
                    except Exception as e:
                        logger.error(f"[MFEScan] Close {sym}: {e}")

            # Dọn symbol không còn position
            open_syms = {p["symbol"] for p in open_pos if abs(float(p.get("positionAmt", 0))) > 0}
            for sym in list(_mfe_prices.keys()):
                if sym not in open_syms:
                    _mfe_prices.pop(sym, None)

        except Exception as e:
            logger.error(f"[MFEScan] Error: {e}", exc_info=True)

        time.sleep(5)


def trailing_profit_lock(exchange, notifier):
    """Dời SL lên theo lợi nhuận để không bị quay lại lỗ."""
    time.sleep(30)  # chờ bot khởi động

    while state["running"]:
        if _bot_paused():  # bot tắt = không tự quản lý vị thế
            time.sleep(5)
            continue
        try:
            if not getattr(config, "TRAILING_LOCK_ENABLED", True):
                time.sleep(10)
                continue

            # Lấy positions đang mở
            all_pos = exchange._get("/fapi/v2/positionRisk", signed=True)
            open_pos = [p for p in all_pos if abs(float(p.get("positionAmt", 0))) > 0]

            for pos in open_pos:
                sym = pos["symbol"]
                amt = float(pos.get("positionAmt", 0))
                entry = float(pos.get("entryPrice", 0))
                mark = float(pos.get("markPrice", 0))
                if (entry <= 0 or mark <= 0 or _is_grid_symbol(sym)
                        or _is_profit_protection_excluded(sym)):
                    continue

                is_long = amt > 0
                qty = abs(amt)

                # Tính % lợi nhuận hiện tại
                if is_long:
                    pnl_pct = (mark - entry) / entry * 100
                else:
                    pnl_pct = (entry - mark) / entry * 100

                # Chưa lãi đủ → skip
                min_pct = getattr(config, "PROFIT_LOCK_MIN_PCT", 3.0)
                if pnl_pct < min_pct:
                    continue

                # Lấy SL hiện tại
                all_orders = exchange._get("/fapi/v1/openOrders",
                                          {"symbol": sym}, signed=True)
                sl_orders = [o for o in all_orders
                             if o.get("type") in ("STOP_MARKET", "STOP")
                             and o.get("reduceOnly", False)]
                if not sl_orders:
                    continue

                current_sl = float(sl_orders[0].get("stopPrice", 0))
                if current_sl <= 0:
                    continue

                # Tính new SL dựa trên % progress tới TP
                # Lấy TP order
                tp_orders = [o for o in all_orders
                             if o.get("type") in ("TAKE_PROFIT_MARKET", "TAKE_PROFIT")
                             and o.get("reduceOnly", False)]
                tp_price = float(tp_orders[0].get("stopPrice", 0)) if tp_orders else 0

                # ── 3 State Trailing SL theo pnl_pct ──
                # State 1: lời >= 3% → dời SL về entry + buffer 0.3%
                # State 2: lời >= 6% → dời SL về entry + 2%
                # State 3: lời >= 10% → trailing SL cách giá 3%
                if pnl_pct >= 10.0:
                    # Trailing cách giá 3%
                    if is_long:
                        new_sl = round(mark * (1 - 0.03), 8)
                    else:
                        new_sl = round(mark * (1 + 0.03), 8)
                    lock_pct = 0.70   # lock ~70% lợi nhuận
                elif pnl_pct >= 6.0:
                    # SL về entry + 2%
                    if is_long:
                        new_sl = round(entry * 1.02, 8)
                    else:
                        new_sl = round(entry * 0.98, 8)
                    lock_pct = 0.33   # lock ~33%
                elif pnl_pct >= 3.0:
                    # SL về entry + buffer 0.3%
                    if is_long:
                        new_sl = round(entry * 1.003, 8)
                    else:
                        new_sl = round(entry * 0.997, 8)
                    lock_pct = 0.10   # lock ~10%
                else:
                    continue

                # Check: new_sl có tốt hơn current_sl không?
                if is_long and new_sl <= current_sl:
                    continue
                if not is_long and new_sl >= current_sl:
                    continue

                # Dời SL
                try:
                    # Cancel SL cũ
                    for o in sl_orders:
                        exchange._delete("/fapi/v1/order",
                                        {"symbol": sym, "orderId": o["orderId"]})

                    # Đặt SL mới
                    close_side = "SELL" if is_long else "BUY"
                    exchange.place_stop_loss_order(sym, close_side, qty, new_sl)

                    logger.info(
                        f"[TrailingLock] {sym} {'LONG' if is_long else 'SHORT'} | "
                        f"SL {current_sl:.6f} → {new_sl:.6f} | "
                        f"PnL={pnl_pct:.1f}% | lock={lock_pct*100:.0f}%"
                    )
                    notifier.telegram.send(
                        f"🔒 <b>PROFIT LOCK</b> {sym}\n"
                        f"SL dời: {current_sl:.6f} → <b>{new_sl:.6f}</b>\n"
                        f"💰 Lock {lock_pct*100:.0f}% lợi nhuận | PnL: +{pnl_pct:.1f}%"
                    )
                except Exception as e:
                    logger.error(f"[TrailingLock] Move SL {sym}: {e}")

        except Exception as e:
            logger.debug(f"[TrailingLock] Error: {e}")

        time.sleep(getattr(config, "PROFIT_LOCK_INTERVAL", 5))


def _wait_or_spike(total_seconds: float, check_interval: float = 2,
                   spike_pct: float = 3.0, dump_pct: float = 2.5):
    """
    Sleep tối đa total_seconds giây, nhưng wake up sớm nếu:
    - Có coin trong FIXED_COINS pump  >= spike_pct% so với baseline  -> SHORT alert
    - Có coin trong FIXED_COINS dump  >= dump_pct% so với baseline   -> LONG alert

    Baseline reset mỗi đầu chu kỳ scan.
    Trả về symbol bị spike/dump, hoặc None nếu hết giờ bình thường.
    """
    global _spike_price_baseline

    with lock:
        current_prices = dict(state.get("prices", {}))
        fixed_coins    = list(getattr(config, "FIXED_COINS", []))
        open_syms = {p["symbol"] for p in state.get("open_positions", [])
                     if abs(float(p.get("positionAmt", 0))) > 0}

    _spike_price_baseline = {
        sym: current_prices[sym]
        for sym in fixed_coins
        if sym in current_prices and sym not in open_syms
    }

    elapsed = 0.0
    while elapsed < total_seconds:
        time.sleep(check_interval)
        elapsed += check_interval

        with lock:
            latest_prices = dict(state.get("prices", {}))
            open_syms_now = {p["symbol"] for p in state.get("open_positions", [])
                             if abs(float(p.get("positionAmt", 0))) > 0}

        for sym, base_price in _spike_price_baseline.items():
            if sym in open_syms_now:
                continue
            cur = latest_prices.get(sym, 0)
            if base_price <= 0 or cur <= 0:
                continue
            chg_pct = (cur - base_price) / base_price * 100
            if chg_pct >= spike_pct:
                logger.info(f"[SpikeDet] {sym} pump +{chg_pct:.1f}% in {elapsed:.0f}s — wake up scan")
                return sym
            if chg_pct <= -dump_pct:
                logger.info(f"[SpikeDet] {sym} dump {chg_pct:.1f}% in {elapsed:.0f}s — wake up scan")
                return sym

    return None


def _fast_spike_scan(symbol: str, exchange, notifier) -> None:
    """
    Fast scan 1 coin khi spike detector wake up scan_engine sớm.
    - Pump >= 3%  → check SHORT (dùng pump_detector)
    - Dump >= 2.5% → check LONG (RSI oversold + volume spike + reversal candle)
    Chỉ tốn 2 API call klines — an toàn rate limit.
    """
    try:
        from pump_detector import PumpDetector, _to_df
        from indicators import calculate_rsi, calculate_atr, calculate_ema

        klines_1m  = exchange.get_klines(symbol, "1m",  limit=60)
        klines_15m = exchange.get_klines(symbol, "15m", limit=50)
        df_1m      = _to_df(klines_1m)
        df_15m     = _to_df(klines_15m)

        cur_price  = df_1m["close"].iloc[-1]
        base_price = _spike_price_baseline.get(symbol, cur_price)
        chg_pct    = (cur_price - base_price) / base_price * 100 if base_price > 0 else 0

        with lock:
            open_syms = {p["symbol"] for p in state.get("open_positions", [])
                         if abs(float(p.get("positionAmt", 0))) > 0}
        if symbol in open_syms:
            return

        # ── SHORT path: coin đang pump ──────────────────────────
        if chg_pct >= 3.0:
            detector = PumpDetector(config)
            sig = detector.analyze(symbol, df_1m, df_15m)
            if sig and sig.is_pump_top:
                logger.info(f"[FastSpike] SHORT {symbol} pump={chg_pct:.1f}% score={sig.score}")
                _execute_spike_short(symbol, sig, exchange, notifier)
            else:
                score = sig.score if sig else 0
                logger.info(f"[FastSpike] {symbol} pump +{chg_pct:.1f}% score={score} chua du")

        # ── LONG path: coin đang dump mạnh ──────────────────────
        elif chg_pct <= -2.5:
            rsi = calculate_rsi(df_1m["close"], 14).iloc[-1]
            vol = df_1m["volume"]
            vol_ma = vol.rolling(20).mean().iloc[-1]
            vol_ratio = vol.iloc[-1] / vol_ma if vol_ma > 0 else 1.0

            last = df_1m.iloc[-1]
            rng  = last["high"] - last["low"]
            lower_wick = min(last["close"], last["open"]) - last["low"]
            lower_wick_ratio = lower_wick / rng if rng > 0 else 0
            reversal_candle = (
                last["close"] > last["open"]
                or lower_wick_ratio >= 0.4
            )

            long_score = 0
            reasons = []
            if rsi <= 35:
                long_score += 40
                reasons.append(f"RSI={rsi:.0f} oversold")
            elif rsi <= 42:
                long_score += 20
                reasons.append(f"RSI={rsi:.0f} near oversold")
            if vol_ratio >= 2.0:
                long_score += 30
                reasons.append(f"Vol {vol_ratio:.1f}x spike")
            elif vol_ratio >= 1.5:
                long_score += 15
                reasons.append(f"Vol {vol_ratio:.1f}x")
            if reversal_candle:
                long_score += 20
                reasons.append("Reversal candle")
            if abs(chg_pct) >= 5.0:
                long_score += 10
                reasons.append(f"Dump {chg_pct:.1f}%")

            logger.info(f"[FastSpike] LONG check {symbol} dump={chg_pct:.1f}% RSI={rsi:.0f} vol={vol_ratio:.1f}x score={long_score}")

            if long_score >= 60:
                atr = calculate_atr(df_1m["high"], df_1m["low"], df_1m["close"], 14).iloc[-1]
                sl  = round(cur_price - atr * 2.0, 8)
                tp  = round(cur_price + atr * 4.0, 8)
                rr  = (tp - cur_price) / (cur_price - sl) if (cur_price - sl) > 0 else 0
                if rr >= 1.5:
                    _execute_spike_long(symbol, cur_price, sl, tp, long_score, reasons, exchange, notifier)
                else:
                    logger.info(f"[FastSpike] {symbol} LONG RR={rr:.1f} < 1.5, skip")
            else:
                logger.info(f"[FastSpike] {symbol} dump {chg_pct:.1f}% long_score={long_score} chua du 60")

    except Exception as e:
        logger.error(f"[FastSpike] {symbol} error: {e}")


def _execute_spike_short(symbol: str, sig, exchange, notifier) -> None:
    """Vào SHORT nhanh cho coin spike."""
    try:
        lev = int(exchange.set_leverage(symbol, config.LEVERAGE) or config.LEVERAGE)
        cur_price = exchange.get_ticker_price(symbol)
        if not cur_price or cur_price <= 0:
            logger.info(f"[FastSpike] Skip {symbol}: cannot revalidate current price")
            return

        from qty_utils import calc_qty_precise
        qty, _ = calc_qty_precise(exchange, symbol, config.MAX_ORDER_USDT, lev, cur_price)
        if qty * cur_price < 5.0:
            return

        prepared = _prepare_pump_short(
            exchange, symbol, "fast_spike", max(cur_price, sig.entry_price),
            cur_price, sig.entry_price,
        )
        if not prepared or prepared[1].action != "MARKET":
            _finish_pump_reservation(prepared, placed=False)
            return
        placed_order = _place_reserved_pump_order(
            exchange, prepared, symbol, qty, order_type="MARKET",
            final_tp_price=sig.tp1_price,
        )
        if not placed_order:
            return
        _cache_entry(symbol, "SHORT", cur_price, qty)
        time.sleep(0.8)

        sl_ok = False
        for _a in range(3):
            try:
                exchange.place_stop_loss_order(symbol, "BUY", qty, sig.sl_price)
                sl_ok = True
                break
            except Exception:
                time.sleep(0.5)
        if not sl_ok:
            _recover_unprotected_position(
                exchange, notifier, symbol, "PumpShort"
            )
            return

        with lock:
            _append_trade({
                "time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "symbol": symbol, "side": "SHORT",
                "entry": cur_price, "sl": sig.sl_price, "tp": sig.tp1_price,
                "qty": qty, "status": "OPEN", "note": f"spike_short_s{sig.score}",
            })
            state.setdefault("pump_trade_symbols", set()).add(symbol)

        notifier.telegram.send(
            f"⚡ <b>SPIKE SHORT — Fast Entry</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━━━━\n"
            f"🪙 {symbol}  📈 +{sig.pump_pct:.1f}%  Score {sig.score}/100\n"
            f"💰 Entry : <b>${cur_price:,.6g}</b>  [MARKET]\n"
            f"🛑 SL    : <b>${sig.sl_price:,.6g}</b>\n"
            f"🎯 TP    : <b>${sig.tp1_price:,.6g}</b>\n"
            f"⏰ {datetime.now().strftime('%H:%M:%S')}"
        )
        logger.info(f"[FastSpike] SHORT placed: {symbol} @ {cur_price}")
    except Exception as e:
        logger.error(f"[FastSpike] SHORT execute {symbol}: {e}")


def _execute_spike_long(symbol: str, cur_price: float, sl: float, tp: float,
                        score: int, reasons: list, exchange, notifier) -> None:
    """Vào LONG nhanh khi coin dump mạnh và đủ điều kiện bắt đáy."""
    try:
        lev = int(exchange.set_leverage(symbol, config.LEVERAGE) or config.LEVERAGE)

        from qty_utils import calc_qty_precise
        qty, _ = calc_qty_precise(exchange, symbol, config.MAX_ORDER_USDT, lev, cur_price)
        if qty * cur_price < 5.0:
            return

        with lock:
            open_syms = {p["symbol"] for p in state.get("open_positions", [])
                         if abs(float(p.get("positionAmt", 0))) > 0}
        if symbol in open_syms:
            return

        if not _place_entry_order_safely(
            exchange, symbol, "BUY", qty, order_type="MARKET",
            final_tp_price=tp,
        ):
            return
        _cache_entry(symbol, "LONG", cur_price, qty)
        time.sleep(0.8)

        sl_ok = False
        for _a in range(3):
            try:
                exchange.place_stop_loss_order(symbol, "SELL", qty, sl)
                sl_ok = True
                break
            except Exception:
                time.sleep(0.5)
        if not sl_ok:
            _recover_unprotected_position(
                exchange, notifier, symbol, "SpikeLong"
            )
            return

        try:
            exchange.place_take_profit_order(symbol, "SELL", qty, tp)
        except Exception:
            pass

        rr = (tp - cur_price) / (cur_price - sl) if (cur_price - sl) > 0 else 0
        with lock:
            _append_trade({
                "time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "symbol": symbol, "side": "LONG",
                "entry": cur_price, "sl": sl, "tp": tp,
                "qty": qty, "status": "OPEN", "note": f"spike_long_s{score}",
            })

        notifier.telegram.send(
            f"⚡ <b>SPIKE LONG — Bat Day Fast</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━━━━\n"
            f"🪙 {symbol}  Score {score}/100\n"
            f"📉 Dump manh — {' | '.join(reasons[:3])}\n"
            f"💰 Entry : <b>${cur_price:,.6g}</b>  [MARKET]\n"
            f"🛑 SL    : <b>${sl:,.6g}</b>\n"
            f"🎯 TP    : <b>${tp:,.6g}</b>\n"
            f"📐 RR    : 1:{rr:.1f}\n"
            f"⏰ {datetime.now().strftime('%H:%M:%S')}"
        )
        logger.info(f"[FastSpike] LONG placed: {symbol} @ {cur_price} SL={sl} TP={tp}")
    except Exception as e:
        logger.error(f"[FastSpike] LONG execute {symbol}: {e}")


# ============================================================
# LIQ SWEEP REVERSAL — vào lệnh khi giá quét hết liq 1 phía rồi đảo chiều
# Bypass trend filter: không cần EMA/MTF align, chỉ cần liq + price action
# ============================================================
def _liq_sweep_reversal_scan(exchange, config):
    """
    Confirmed liquidity-sweep reversal. A cluster is context, never an entry
    by itself. The scanner waits for a closed 15m candle to sweep through the
    full zone and reclaim it with wick/volume rejection, then requires MSS
    tier A/B and non-opposing orderflow. The existing liquidity entry stage
    subsequently places a LIMIT on the retest.

    Returns: confirmed CoinScore or None
    """
    from scanner import CoinScore, _klines_to_df_closed
    from indicators import calculate_rsi, calculate_atr
    from liquidity_reversal import confirm_liquidity_sweep
    from mss_engine import analyze_mss
    from quant_orderflow import get_orderflow_signal

    liq_inst = state.get("liq_tracker")
    liq_api  = state.get("liq_api_cache")

    # Chọn liq source
    liq_source = None
    if liq_inst and liq_inst.is_connected():
        liq_source = liq_inst
    elif liq_api:
        liq_source = liq_api

    if not liq_source:
        return None

    # Quét FIXED_COINS (hoặc active universe)
    try:
        import config as _cfg
        coins = list(getattr(_cfg, "FIXED_COINS", []))
        if not coins:
            from scanner import get_active_universe
            base_url = getattr(config, "LIVE_BASE_URL", "https://demo-fapi.binance.com")
            coins = get_active_universe(base_url, top_n=10)
    except Exception:
        return None

    # Skip coin đã có position hoặc pending order
    with lock:
        open_syms = {p["symbol"] for p in state.get("open_positions", [])
                     if abs(float(p.get("positionAmt", 0))) > 0}
    try:
        pending_orders = exchange._get("/fapi/v1/openOrders", signed=True)
        pending_syms = {o["symbol"] for o in pending_orders if not o.get("reduceOnly", False)}
    except Exception:
        pending_syms = set()

    best_candidate = None

    for symbol in coins:
        if symbol in open_syms or symbol in pending_syms:
            continue
        if not liq_source.is_ready(symbol) if hasattr(liq_source, 'is_ready') else liq_source.total_liq_usd(symbol) <= 0:
            continue

        try:
            cur_price = exchange.get_ticker_price(symbol)
            if cur_price <= 0:
                continue

            # Closed candles only: no repainting/current-candle fake reclaim.
            klines_15m = exchange.get_klines(symbol, "15m", limit=100)
            df = _klines_to_df_closed(klines_15m)
            close = df["close"]
            high = df["high"]
            low = df["low"]

            rsi = calculate_rsi(close, 14).iloc[-1]
            atr = calculate_atr(high, low, close).iloc[-1]
            atr_pct = (atr / cur_price) * 100

            orderflow = get_orderflow_signal(df)
            for direction in ("LONG", "SHORT"):
                cluster = liq_source.get_best_entry_cluster(
                    symbol=symbol, current_price=cur_price,
                    direction=direction, min_usd=30_000,
                    cluster_gap_pct=0.008,
                )
                if not cluster:
                    cluster = liq_source.get_best_entry_cluster(
                        symbol=symbol, current_price=cur_price,
                        direction=direction, min_usd=10_000,
                        cluster_gap_pct=0.012,
                    )
                if not cluster or cluster.get("dist_pct", 999) > 8.0:
                    continue

                confirmation = confirm_liquidity_sweep(df, cluster, direction)
                if not confirmation.get("confirmed"):
                    continue

                opposite_pressure = (
                    direction == "LONG" and orderflow.get("pressure") == "SELL"
                ) or (
                    direction == "SHORT" and orderflow.get("pressure") == "BUY"
                )
                if opposite_pressure:
                    logger.info(
                        "[LiqSweep] %s %s rejected: orderflow=%s score=%s",
                        symbol, direction, orderflow.get("pressure"),
                        orderflow.get("score"),
                    )
                    continue

                df_5m = None
                try:
                    klines_5m = exchange.get_klines(symbol, "5m", limit=100)
                    df_5m = _klines_to_df_closed(klines_5m)
                except Exception:
                    pass
                mss = analyze_mss(df, df_5m, direction, config)
                if mss.tier not in ("A", "B"):
                    logger.info(
                        "[LiqSweep] %s %s swept but MSS tier=%s; wait",
                        symbol, direction, mss.tier,
                    )
                    continue

                score = 72.0
                if cluster.get("total_usd", 0) >= 50_000:
                    score += 5
                score += min(5.0, confirmation.get("wick_ratio", 0) * 10)
                score += min(5.0, max(0.0, confirmation.get("volume_ratio", 1) - 1) * 5)
                score += 5 if mss.tier == "A" else 2
                if direction == "LONG" and rsi < 40:
                    score += 3
                elif direction == "SHORT" and rsi > 60:
                    score += 3

                candidate = CoinScore(
                    symbol=symbol,
                    signal=direction,
                    score=round(min(score, 95), 1),
                    rsi=round(rsi, 1),
                    trend="LIQ_SWEEP_MSS",
                    atr_pct=round(atr_pct, 2),
                    reason=(
                        f"LIQ SWEEP+RECLAIM {direction} | "
                        f"cluster ${cluster['total_usd']/1e3:.0f}k | "
                        f"wick={confirmation['wick_ratio']:.0%} "
                        f"vol={confirmation['volume_ratio']:.1f}x | "
                        f"MSS={mss.tier} OF={orderflow.get('pressure')}"
                    ),
                )
                if not best_candidate or candidate.score > best_candidate.score:
                    best_candidate = candidate

        except Exception as e:
            logger.debug(f"[LiqSweep] {symbol}: {e}")
            continue

    if best_candidate:
        logger.info(f"📍 [LiqSweepConfirmed] {best_candidate.symbol} {best_candidate.signal} "
                    f"score={best_candidate.score} | {best_candidate.reason}")

    return best_candidate


def scan_engine(exchange, notifier):
    _spike_symbol = None   # coin được wake up sớm bởi spike detector

    # Lấy ScanPriceMonitor (đã được khởi tạo trong price_ws_streamer)
    from ws_price_monitor import get_scan_monitor
    _scan_monitor = get_scan_monitor()

    while state["running"]:
        try:
            # ── Check paused ──
            if state.get("paused", False):
                _scan_monitor.wait_for_signal(timeout=5)
                continue

            with lock:
                last_loss_time = state.get("last_loss_time", 0)
            cooldown = getattr(config, "COOLDOWN_AFTER_LOSS", 180)
            if time.time() - last_loss_time < cooldown:
                wait = int(cooldown - (time.time() - last_loss_time))
                logger.info(f"Cooldown sau lỗ: còn {wait}s")
                _scan_monitor.wait_for_signal(timeout=min(wait, config.LOOP_INTERVAL_SECONDS))
                continue

            with lock:
                n_open = _n_capped_open()
            if n_open >= config.MAX_OPEN_POSITIONS:
                logger.info(f"Max positions ({n_open}/{config.MAX_OPEN_POSITIONS}), skip scan")
                _scan_monitor.wait_for_signal(timeout=config.LOOP_INTERVAL_SECONDS)
                continue

            with lock:
                state["scan_no"] += 1
                state["last_scan"] = datetime.now().strftime("%H:%M")

            # ── PROMOTE: đẩy armed lên LIMIT khi slot trống ──
            with lock:
                armed = state.get("armed_entries", {})
            if armed:
                try:
                    all_orders = exchange._get("/fapi/v1/openOrders", signed=True)
                    limit_count = len([o for o in all_orders if not o.get("reduceOnly", False) and o.get("type") == "LIMIT"])
                    if limit_count < 2:
                        # Có slot trống → đẩy armed lên LIMIT
                        ranked_armed = sorted(
                            list(armed.items()),
                            key=lambda pair: (-float(pair[1].get("score", 0)), -float(pair[1].get("ts", 0))),
                        )
                        for a_sym, a_info in ranked_armed:
                            if limit_count >= 2:
                                break
                            try:
                                if _armed_is_expired(a_info):
                                    with lock:
                                        state.get("armed_entries", {}).pop(a_sym, None)
                                    logger.info(f"[Armed] ⏰ EXPIRED {a_sym} before promote")
                                    continue
                                # ═══ CHECK: coin đã có position chưa? ═══
                                with lock:
                                    open_syms = {p["symbol"] for p in state.get("open_positions", [])
                                                 if abs(float(p.get("positionAmt", 0))) > 0}
                                if a_sym in open_syms:
                                    with lock:
                                        state.get("armed_entries", {}).pop(a_sym, None)
                                    logger.info(f"[Promote] ❌ Remove {a_sym}: đã có position")
                                    continue

                                # ═══ CHECK: coin đã có LIMIT order chưa? ═══
                                try:
                                    coin_orders = exchange._get("/fapi/v1/openOrders",
                                                               {"symbol": a_sym}, signed=True)
                                    has_limit = any(not o.get("reduceOnly", False) and o.get("type") == "LIMIT"
                                                   for o in coin_orders)
                                    if has_limit:
                                        with lock:
                                            state.get("armed_entries", {}).pop(a_sym, None)
                                        logger.info(f"[Promote] ❌ Remove {a_sym}: đã có LIMIT order")
                                        continue
                                except Exception:
                                    pass

                                # Filter 2: chưa qua thời gian chờ thì chưa đặt
                                # LIMIT lên sàn (LIMIT sẽ khớp ngay khi chạm sớm).
                                if time.time() < float(a_info.get("no_touch_until", 0) or 0):
                                    continue

                                # Kiểm tra entry còn hợp lệ với mark price (85%-115%)
                                cur_mark = exchange.get_ticker_price(a_sym)
                                entry_p  = a_info["entry_price"]
                                if cur_mark > 0:
                                    ratio = entry_p / cur_mark
                                    if ratio < 0.85 or ratio > 1.15:
                                        with lock:
                                            state.get("armed_entries", {}).pop(a_sym, None)
                                        logger.info(f"[Armed] ❌ Remove {a_sym}: entry {entry_p:.6f} xa mark {cur_mark:.6f} ({ratio*100:.0f}%)")
                                        continue
                                valid, reason = _revalidate_armed_setup(
                                    exchange, a_sym, a_info["signal"]
                                )
                                if not valid:
                                    with lock:
                                        state.get("armed_entries", {}).pop(a_sym, None)
                                    logger.info(f"[Promote] ❌ Remove {a_sym}: {reason}")
                                    continue
                                exchange.set_leverage(a_sym, config.LEVERAGE)
                                bal = exchange.get_total_equity()
                                final_entry = a_info["entry_price"]
                                final_sl    = a_info["sl"]
                                final_tp    = a_info["tp"]
                                qty = calc_qty(bal, final_entry, final_sl, symbol=a_sym, exchange=exchange)
                                if qty * final_entry < 5.0:
                                    qty = round(5.0 / final_entry + 0.001, 3)
                                if _armed_is_expired(a_info):
                                    with lock:
                                        state.get("armed_entries", {}).pop(a_sym, None)
                                    logger.info(f"[Armed] ⏰ EXPIRED {a_sym} at promote submit boundary")
                                    continue
                                placed_order = _submit_managed_limit(
                                    exchange, a_sym, a_info["side"], qty,
                                    final_entry, final_sl, final_tp,
                                    strategy="armed_promote",
                                    submit_guard=lambda info=a_info: not _armed_is_expired(info),
                                )
                                if not placed_order:
                                    continue
                                with lock:
                                    state.get("armed_entries", {}).pop(a_sym, None)
                                limit_count += 1
                                logger.info(f"[Promote] Armed→LIMIT: {a_sym} {a_info['signal']} @ {final_entry:.6f}")
                            except Exception as _e:
                                logger.debug(f"[Promote] {a_sym} failed: {_e}")
                except Exception:
                    pass

            # ── FAST CHECK: armed entries — giá tới zone chưa? ──
            with lock:
                armed = dict(state.get("armed_entries", {}))
            if armed:
                for a_sym, a_info in list(armed.items()):
                    try:
                        # Expiry theo config (default 1 giờ)
                        armed_ttl = getattr(config, "ARMED_ENTRY_TTL_SECS", 3600)
                        if time.time() - a_info["ts"] > armed_ttl:
                            with lock:
                                state.get("armed_entries", {}).pop(a_sym, None)
                            logger.info(
                                f"[Armed] ⏰ EXPIRED {a_sym} "
                                f"(>{armed_ttl/60:.0f}m)"
                            )
                            continue

                        # Skip nếu đã có position
                        with lock:
                            open_syms = {p["symbol"] for p in state.get("open_positions", [])
                                         if abs(float(p.get("positionAmt", 0))) > 0}
                            n_open = _n_capped_open()
                        if a_sym in open_syms or n_open >= config.MAX_OPEN_POSITIONS:
                            with lock:
                                state.get("armed_entries", {}).pop(a_sym, None)
                            continue

                        # Check giá
                        cur_p = exchange.get_ticker_price(a_sym)
                        entry_p = a_info["entry_price"]

                        # LONG: giá <= entry (dump xuống vùng liq)
                        # SHORT: giá >= entry (pump lên vùng liq)
                        hit = False
                        if a_info["signal"] == "LONG" and cur_p <= entry_p:
                            hit = True
                        elif a_info["signal"] == "SHORT" and cur_p >= entry_p:
                            hit = True

                        if hit:
                            early = _armed_touched_too_early(a_info)
                            if early:
                                with lock:
                                    state.get("armed_entries", {}).pop(a_sym, None)
                                logger.info(f"[Armed] ❌ {a_sym} bỏ (REST): {early}")
                                continue
                            chase = _armed_chase_reason(a_info, cur_p)
                            if chase:
                                with lock:
                                    state.get("armed_entries", {}).pop(a_sym, None)
                                logger.info(f"[Armed] ❌ {a_sym} bỏ (REST): {chase}")
                                continue
                            valid, reason = _revalidate_armed_setup(
                                exchange, a_sym, a_info["signal"]
                            )
                            if not valid:
                                with lock:
                                    state.get("armed_entries", {}).pop(a_sym, None)
                                logger.info(f"[Armed] ❌ Remove {a_sym} before REST entry: {reason}")
                                continue
                            risk_plan = _recalculate_armed_risk(
                                exchange, a_sym, a_info["signal"], cur_p
                            )
                            if not risk_plan:
                                with lock:
                                    state.get("armed_entries", {}).pop(a_sym, None)
                                logger.info(f"[Armed] ❌ Remove {a_sym}: executable-price RR/SL/TP invalid")
                                continue
                            actual_sl, actual_tp, actual_rr = risk_plan
                            # MARKET ORDER ngay
                            try:
                                exchange.set_leverage(a_sym, config.LEVERAGE)
                            except Exception:
                                pass
                            bal = exchange.get_total_equity()
                            qty = calc_qty(bal, cur_p, actual_sl, symbol=a_sym, exchange=exchange)
                            if qty * cur_p < 5.0:
                                qty = round(5.0 / cur_p + 0.001, 3)

                            if _armed_is_expired(a_info):
                                with lock:
                                    state.get("armed_entries", {}).pop(a_sym, None)
                                logger.info(f"[Armed] ⏰ EXPIRED {a_sym} at REST submit boundary")
                                continue
                            if not _place_entry_order_safely(
                                exchange, a_sym, a_info["side"], qty,
                                order_type="MARKET",
                                submit_guard=lambda info=a_info: not _armed_is_expired(info),
                                final_tp_price=actual_tp,
                            ):
                                continue
                            _cache_entry(a_sym, a_info["signal"], cur_p, qty)
                            time.sleep(0.5)

                            # SL
                            sl_ok = False
                            for _try in range(3):
                                try:
                                    exchange.place_stop_loss_order(a_sym, a_info["close_side"], qty, actual_sl)
                                    sl_ok = True
                                    break
                                except Exception:
                                    time.sleep(0.3)
                            if not sl_ok:
                                _recover_unprotected_position(
                                    exchange, notifier, a_sym, "Armed"
                                )
                                with lock:
                                    state.get("armed_entries", {}).pop(a_sym, None)
                                continue

                            # TP
                            try:
                                exchange.place_take_profit_order(a_sym, a_info["close_side"], qty, actual_tp)
                            except Exception:
                                pass

                            with lock:
                                state.get("armed_entries", {}).pop(a_sym, None)
                                _append_trade({
                                    "time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                                    "symbol": a_sym, "side": a_info["signal"],
                                    "entry": cur_p, "sl": actual_sl, "tp": actual_tp,
                                    "qty": qty, "status": "OPEN", "note": "armed_liq_entry"
                                })

                            notifier.telegram.send(
                                f"{'🟢' if a_info['signal']=='LONG' else '🔴'} <b>ARMED TRIGGERED</b>: {a_sym} {a_info['signal']}\n"
                                f"💰 Entry: {cur_p:.6f} | SL: {actual_sl:.6f} | TP: {actual_tp:.6f}\n"
                                f"📐 RR: 1:{actual_rr:.1f}\n"
                                f"⏰ {datetime.now().strftime('%H:%M:%S')}"
                            )
                            logger.info(f"[Armed] ✅ TRIGGERED {a_sym} {a_info['signal']} @ {cur_p:.6f}")
                            break  # 1 lệnh/loop

                    except Exception as _e:
                        logger.debug(f"[Armed] {a_sym}: {_e}")

            # ── Fast path: đã được thay bằng ScanPriceMonitor ở cuối vòng lặp ──
            # (wake up sớm qua ws_signal ở dưới)

            # ── MSS PENDING FAST-CHECK — xem setup nào đã confirm MSS ──────────
            # Chạy mỗi vòng scan_engine (~60s), check tất cả MSS pending
            # Nếu tier C → tier A/B đã upgrade → promote lên candidate
            try:
                from mss_engine import get_mss_pending, analyze_mss
                from scanner import _klines_to_df
                mss_mgr = get_mss_pending()
                mss_mgr.expire_old(max_age_minutes=getattr(config, "MSS_MAX_SETUP_AGE_MIN", 30))

                for mss_sym, mss_info in list(mss_mgr.all_pending().items()):
                    try:
                        direction = mss_info["direction"]
                        # Check không có open position
                        with lock:
                            open_syms_mss = {p["symbol"] for p in state.get("open_positions", [])
                                            if abs(float(p.get("positionAmt", 0))) > 0}
                        if mss_sym in open_syms_mss:
                            mss_mgr.remove(mss_sym)
                            continue

                        # Re-analyze với data mới nhất
                        kl_15m = exchange.get_klines(mss_sym, "15m", limit=100)
                        df_15m = _klines_to_df(kl_15m)
                        df_5m  = None
                        if getattr(config, "MSS_USE_5M_CONFIRM", True):
                            try:
                                kl_5m = exchange.get_klines(mss_sym, "5m", limit=20)
                                df_5m = _klines_to_df(kl_5m)
                            except Exception:
                                pass

                        new_result = analyze_mss(df_15m, df_5m, direction, config)

                        if new_result.tier in ("A", "B"):
                            # MSS đã confirm → tạo armed entry ngay
                            entry_p = new_result.entry_price
                            sl_p    = new_result.sl_price
                            cur_p   = exchange.get_ticker_price(mss_sym)

                            if entry_p <= 0 or sl_p <= 0:
                                continue

                            # Enforce SL floor 1% — MSS SL đôi khi quá gần
                            sl_min_pct = getattr(config, "SL_MIN_PCT", 0.01)
                            if direction == "LONG":
                                sl_floor = round(entry_p * (1 - sl_min_pct), 8)
                                if sl_p > sl_floor:
                                    logger.info(f"[MSS] {mss_sym} SL {sl_p:.6f} quá gần → enforce floor {sl_floor:.6f} ({sl_min_pct*100:.1f}%)")
                                    sl_p = sl_floor
                            else:
                                sl_floor = round(entry_p * (1 + sl_min_pct), 8)
                                if sl_p < sl_floor:
                                    logger.info(f"[MSS] {mss_sym} SL {sl_p:.6f} quá gần → enforce floor {sl_floor:.6f} ({sl_min_pct*100:.1f}%)")
                                    sl_p = sl_floor

                            # Tính TP từ structure
                            from scanner import calc_structure_sl_tp
                            sltp = calc_structure_sl_tp(df_15m, direction, entry_p, config)
                            tp_p = sltp["tp"]
                            rr   = sltp["rr"]

                            min_rr = getattr(config, "MIN_RR", 1.5)
                            if rr < min_rr:
                                logger.info(f"[MSS] {mss_sym} tier={new_result.tier} RR={rr:.2f} < {min_rr} → skip")
                                mss_mgr.remove(mss_sym)
                                continue

                            side       = "BUY"  if direction == "LONG" else "SELL"
                            close_side = "SELL" if direction == "LONG" else "BUY"

                            with lock:
                                n_open = _n_capped_open()
                                # Không tạo armed nếu coin đã có open position
                                open_syms_mss = {p["symbol"] for p in state.get("open_positions", [])
                                                 if abs(float(p.get("positionAmt", 0))) > 0}
                            if n_open >= config.MAX_OPEN_POSITIONS:
                                continue
                            if mss_sym in open_syms_mss:
                                logger.info(f"[MSS] {mss_sym} đã có position → skip armed")
                                mss_mgr.remove(mss_sym)
                                continue

                            # Check coin đã có LIMIT order chưa
                            try:
                                mss_coin_orders = exchange._get("/fapi/v1/openOrders",
                                                               {"symbol": mss_sym}, signed=True)
                                has_limit_mss = any(not o.get("reduceOnly", False) and o.get("type") == "LIMIT"
                                                   for o in mss_coin_orders)
                                if has_limit_mss:
                                    logger.info(f"[MSS] {mss_sym} đã có LIMIT order → skip armed")
                                    mss_mgr.remove(mss_sym)
                                    continue
                            except Exception:
                                pass

                            with lock:
                                armed_mss = state.setdefault("armed_entries", {})
                                armed_mss[mss_sym] = {
                                    "signal":      direction,
                                    "entry_price": entry_p,
                                    "sl":          sl_p,
                                    "tp":          tp_p,
                                    "rr":          rr,
                                    "score":       80 if new_result.tier == "A" else 70,
                                    "side":        side,
                                    "close_side":  close_side,
                                    "ts":          time.time(),
                                    "note":        f"mss_{new_result.tier}",
                                }
                            mss_mgr.remove(mss_sym)
                            logger.info(f"[MSS] ✅ PROMOTED {mss_sym} {direction} tier={new_result.tier} "
                                        f"entry={entry_p:.6f} sl={sl_p:.6f} RR={rr:.2f}")
                            # Không gửi telegram khi vào ARMED — tránh spam
                            # notifier.telegram.send(...)

                        elif new_result.tier == "D":
                            # Structure invalidated → remove pending
                            mss_mgr.remove(mss_sym)
                            logger.info(f"[MSS] ❌ INVALIDATED {mss_sym} → remove pending")

                        # tier C → giữ nguyên, check lại lần sau

                    except Exception as _mss_e:
                        logger.debug(f"[MSS] fast-check {mss_sym}: {_mss_e}")

            except Exception as _mss_outer:
                logger.debug(f"[MSS] fast-check outer: {_mss_outer}")

            best = scan_market(exchange, config, min_score=config.MIN_SCORE, notifier=notifier)
            with lock:
                state["candidates"] = list(getattr(scan_market, "_last_candidates", []))
                # Coin bị loại + lý do — CHỈ để dashboard hiển thị phễu lọc.
                # Không dùng cho bất kỳ quyết định vào lệnh nào.
                state["scan_rejected"] = list(getattr(scan_market, "_last_rejected", []))

            # ── Liq Sweep Reversal — vào lệnh counter-trend khi liq đã bị quét ──
            # Bypass trend filter: khi giá sweep hết liq 1 phía → đảo chiều
            # LONG: giá dump chạm cluster liq dưới + bounce (wick rejection)
            # SHORT: giá pump chạm cluster liq trên + reject (wick rejection)
            if not best:
                best = _liq_sweep_reversal_scan(exchange, config)

            if best:
                with lock:
                    open_syms = {p["symbol"] for p in state.get("open_positions", [])
                                 if abs(float(p.get("positionAmt", 0))) > 0}
                if best.symbol in open_syms:
                    logger.info(f"Skip {best.symbol}: already has open position")
                    _scan_monitor.wait_for_signal(timeout=config.LOOP_INTERVAL_SECONDS)
                    continue
                # Nếu coin đã có armed cùng chiều → skip, không tính lại entry
                with lock:
                    _existing_armed = state.get("armed_entries", {}).get(best.symbol)
                if _existing_armed and _existing_armed.get("signal") == best.signal:
                    logger.debug(f"[Scan] {best.symbol} đã có armed @ {_existing_armed['entry_price']:.6f} → skip recalc")
                    _scan_monitor.wait_for_signal(timeout=config.LOOP_INTERVAL_SECONDS)
                    continue
                # Guard double entry: nếu đang xử lý symbol này → skip
                if best.symbol in _executing_symbols:
                    logger.info(f"Skip {best.symbol}: đang trong quá trình đặt lệnh")
                    _scan_monitor.wait_for_signal(timeout=config.LOOP_INTERVAL_SECONDS)
                    continue
                _executing_symbols.add(best.symbol)
                try:
                    pending_orders = exchange._get("/fapi/v1/openOrders", signed=True)
                    pending_syms = {o["symbol"] for o in pending_orders if not o.get("reduceOnly", False)}
                    pending_entry_count = len([o for o in pending_orders if not o.get("reduceOnly", False)])
                    if best.symbol in pending_syms:
                        logger.info(f"Skip {best.symbol}: already has pending order")
                        _scan_monitor.wait_for_signal(timeout=config.LOOP_INTERVAL_SECONDS)
                        continue
                    # Max 2 pending LIMIT entry orders cùng lúc — vẫn chạy xuống để lưu armed
                    if pending_entry_count >= 2:
                        logger.info(f"Pending đầy ({pending_entry_count}/2) → lưu armed thay vì LIMIT")
                except Exception:
                    pass

                klines = exchange.get_klines(best.symbol, config.INTERVAL, limit=200)
                df     = _klines_to_df(klines)
                price  = df["close"].iloc[-1]
                atr    = calculate_atr(df["high"], df["low"], df["close"]).iloc[-1]
                bal    = exchange.get_total_equity()   # dùng equity gốc, không phải available
                try: exchange.set_leverage(best.symbol, config.LEVERAGE)
                except: pass

                liq_inst   = state.get("liq_tracker")
                side       = "BUY"  if best.signal == "LONG" else "SELL"
                close_side = "SELL" if best.signal == "LONG" else "BUY"
                entry_price = price
                sl = tp = 0.0
                order_type_used = "SKIP"
                skip_reason = None

                # ═══ BƯỚC 4: Score >= 70 ═══
                if not skip_reason and best.score < 70:
                    skip_reason = f"Score {best.score} < 70"

                # ═══ BƯỚC 5: Correlation — không vào 2 coin cùng nhóm ═══
                if not skip_reason:
                    try:
                        from quant_correlation import is_correlated_with_open
                        with lock:
                            open_pos = list(state.get("open_positions", []))
                        corr, corr_reason = is_correlated_with_open(
                            best.symbol, best.signal, open_pos
                        )
                        if corr:
                            skip_reason = f"Corr: {corr_reason}"
                    except Exception:
                        pass

                # ═══ BƯỚC 6: Liquidity Engine — xác định vùng entry ═══
                if not skip_reason:
                    cur_price = exchange.get_ticker_price(best.symbol)

                    # Fetch 15m để tính SL/TP
                    klines_15m_entry = exchange.get_klines(best.symbol, "15m", limit=20)
                    df_15m_entry = _klines_to_df(klines_15m_entry)

                    from liquidity_engine import get_best_entry
                    swing_low  = df_15m_entry["low"].iloc[-20:].min()
                    swing_high = df_15m_entry["high"].iloc[-20:].max()
                    swing_price = swing_low if best.signal == "LONG" else swing_high

                    liq_entry = get_best_entry(best.symbol, best.signal, cur_price, swing_price)
                    if liq_entry:
                        raw_entry = round(liq_entry["price"], 8)
                        if getattr(config, "ENTRY_OFFSET_ENABLED", False) and raw_entry > 0:
                            offset_pct = getattr(config, "ENTRY_OFFSET_PCT", 0.015)
                            if best.signal == "LONG":
                                entry_price = round(raw_entry * (1 - offset_pct), 8)
                            else:
                                entry_price = round(raw_entry * (1 + offset_pct), 8)
                            logger.info(
                                f"[EntryOffset] {best.symbol} {best.signal}: "
                                f"{raw_entry:.6f} → {entry_price:.6f} "
                                f"({offset_pct*100:.1f}%)"
                            )
                        else:
                            entry_price = raw_entry
                        logger.info(f"[LiqEngine] {best.symbol} {best.signal}: "
                                    f"entry={raw_entry:.6f} dist={liq_entry['dist_pct']:.1f}% "
                                    f"score={liq_entry['score']:.1f} | {liq_entry['reason']}")
                    else:
                        raw_entry = 0.0
                        skip_reason = "no_valid_liquidity_cluster"
                        logger.info(
                            f"[LiqEngine] {best.symbol} {best.signal}: no valid liquidity cluster → skip"
                        )

                # ═══ BƯỚC 7: Tính SL / TP + RR ═══
                if not skip_reason:
                    atr_15m = float(calculate_atr(
                        df_15m_entry["high"], df_15m_entry["low"], df_15m_entry["close"]
                    ).iloc[-1])
                    if best.signal == "LONG":
                        sl = round(entry_price - max(atr_15m * 2.0, entry_price * 0.02), 8)
                        tp = round(entry_price + atr_15m * 8, 8)
                    else:
                        sl = round(entry_price + max(atr_15m * 2.0, entry_price * 0.02), 8)
                        tp = round(entry_price - atr_15m * 8, 8)

                    risk   = abs(entry_price - sl)
                    reward = abs(tp - entry_price)
                    rr     = reward / risk if risk > 0 else 0.0
                    sl_pct = risk / entry_price * 100
                    logger.info(f"[SL/TP] {best.symbol} {best.signal}: "
                                f"entry={entry_price:.6f} sl={sl:.6f}({sl_pct:.2f}%) "
                                f"tp={tp:.6f} RR={rr:.2f}")

                    # RR check
                    min_rr = getattr(config, "MIN_RR", 1.5)
                    if rr < min_rr:
                        skip_reason = f"RR={rr:.2f} < {min_rr}"

                # ═══ Entry filter 1: vùng quá sát giá → giá dao động thường cũng quét SL ═══
                if not skip_reason:
                    too_close = _armed_zone_too_close(entry_price, cur_price)
                    if too_close:
                        skip_reason = f"entry_filter: {too_close}"

                # ═══ BƯỚC 8-9: Đặt LIMIT (max 2) hoặc lưu armed backup ═══
                if not skip_reason:
                    # ═══ CHECK: coin đã có position hoặc LIMIT order chưa? ═══
                    with lock:
                        open_syms = {p["symbol"] for p in state.get("open_positions", [])
                                     if abs(float(p.get("positionAmt", 0))) > 0}
                    
                    if best.symbol in open_syms:
                        logger.info(f"[Armed] SKIP {best.symbol}: đã có position")
                        skip_reason = "already_has_position"
                    
                    # Check coin đã có LIMIT order riêng chưa
                    has_limit_for_coin = False
                    try:
                        coin_orders = exchange._get("/fapi/v1/openOrders",
                                                    {"symbol": best.symbol}, signed=True)
                        has_limit_for_coin = any(
                            not o.get("reduceOnly", False) and o.get("type") == "LIMIT"
                            for o in coin_orders
                        )
                    except Exception:
                        pass
                    
                    if has_limit_for_coin:
                        logger.info(f"[Armed] SKIP {best.symbol}: đã có LIMIT order")
                        skip_reason = "already_has_limit"

                if not skip_reason:
                    with lock:
                        armed = state.setdefault("armed_entries", {})

                    # Check số LIMIT entry đang có trên Binance (tổng tất cả coins)
                    try:
                        all_orders = exchange._get("/fapi/v1/openOrders", signed=True)
                        limit_entry_count = len([o for o in all_orders
                                                 if not o.get("reduceOnly", False)
                                                 and o.get("type") == "LIMIT"])
                    except Exception:
                        limit_entry_count = 0

                    delay_on = (
                        getattr(config, "ARMED_MIN_TOUCH_DELAY_ENABLED", True)
                        and float(getattr(config, "ARMED_MIN_TOUCH_DELAY_SEC", 300)) > 0
                    )
                    if delay_on:
                        # Entry filter 2: giữ ARMED (WS theo dõi) trong thời gian
                        # chờ. Chạm sớm → bỏ. Qua thời gian chờ → Promote đặt LIMIT.
                        armed[best.symbol] = _new_armed_record(
                            best.signal, entry_price, raw_entry, sl, tp, rr,
                            best.score, side, close_side,
                        )
                        order_type_used = "ARMED"
                        logger.info(
                            f"[Armed] {best.symbol} {best.signal} entry={entry_price:.6f} "
                            f"sl={sl:.6f} — chờ "
                            f"{float(getattr(config, 'ARMED_MIN_TOUCH_DELAY_SEC', 300))/60:.0f} phút "
                            f"trước khi cho khớp"
                        )
                    elif limit_entry_count < 2:
                        # Đặt LIMIT trực tiếp trên Binance (khớp instant khi giá tới)
                        order_type_used = "LIMIT"
                        try:
                            qty = calc_qty(bal, entry_price, sl, symbol=best.symbol, exchange=exchange)
                            if qty * entry_price < 5.0:
                                qty = round(5.0 / entry_price + 0.001, 3)
                            placed = _submit_managed_limit(
                                exchange, best.symbol, side, qty, entry_price,
                                sl, tp, strategy="scanner_liquidity",
                            )
                            if not placed:
                                raise RuntimeError("central entry gate blocked LIMIT")

                            logger.info(f"[LiqLimit] LIMIT {side} {best.symbol} @ {entry_price:.6f} qty={qty}")
                        except Exception as e:
                            # LIMIT fail → lưu armed backup
                            armed[best.symbol] = _new_armed_record(
                                best.signal, entry_price, raw_entry, sl, tp, rr,
                                best.score, side, close_side,
                            )
                            order_type_used = "ARMED"
                            logger.info(f"[Armed] LIMIT failed, armed backup: {best.symbol} {e}")
                    else:
                        # Đã có 2 LIMIT → lưu armed (WS trigger khi giá tới)
                        armed[best.symbol] = _new_armed_record(
                            best.signal, entry_price, raw_entry, sl, tp, rr,
                            best.score, side, close_side,
                        )
                        order_type_used = "ARMED"
                        logger.info(f"[Armed] {best.symbol} {best.signal} entry={entry_price:.6f} sl={sl:.6f} (WS backup)")

                if skip_reason or order_type_used == "SKIP":
                    logger.info(f"[Sweep] SKIP {best.symbol} {best.signal}: {skip_reason}")
                    _executing_symbols.discard(best.symbol)
                    _scan_monitor.wait_for_signal(timeout=config.LOOP_INTERVAL_SECONDS)
                    continue

                # ═══ BƯỚC 10: ARMED — chỉ log, không notify (chờ trigger mới notify) ═══
                qty = calc_qty(bal, entry_price, sl, symbol=best.symbol, exchange=exchange)
                if qty * entry_price < 5.0:
                    qty = round(5.0 / entry_price + 0.001, 3)

                logger.info(f"[Scan] ARMED {best.symbol} {best.signal} entry={entry_price:.6f} "
                            f"SL={sl:.6f} TP={tp:.6f} RR=1:{rr:.1f} score={best.score}")
                _executing_symbols.discard(best.symbol)  # xong → cho phép scan lại
        except KeyboardInterrupt:
            break
        except Exception as e:
            logger.error(f"Scan engine: {e}", exc_info=True)
            _executing_symbols.discard(best.symbol if best else "")
            notifier.telegram.send(f"⚠️ Bot error: {e}")
            time.sleep(60)

        # ── Smart sleep: thay vì sleep 60s cứng,
        # dùng ScanPriceMonitor để wake up sớm khi có dump/bounce mạnh.
        # Pump spike checker (_wait_or_spike) vẫn giữ nguyên cho pump coins.
        # ScanPriceMonitor chỉ dành cho FIXED_COINS / scan thường.
        ws_signal = _scan_monitor.wait_for_signal(timeout=config.LOOP_INTERVAL_SECONDS)
        if ws_signal:
            sym_wake, direction_wake, chg_wake = ws_signal
            logger.info(
                f"[ScanEngine] ⚡ WS wake up: {sym_wake} {direction_wake} "
                f"{chg_wake:+.1f}% — fast scan ngay"
            )
            # Fast scan coin đó ngay (dùng lại _fast_spike_scan với logic LONG/dump)
            try:
                _fast_spike_scan(sym_wake, exchange, notifier)
            except Exception as _e:
                logger.debug(f"[ScanEngine] fast scan {sym_wake}: {_e}")
            # Reset cooldown để lần sau không bị block
            _scan_monitor.reset_cooldown(sym_wake)
        # Nếu hết timeout mà không có signal → vòng lặp tiếp theo (full scan)

# ============================================================
# THREAD 2c: Pump Scan Engine — quét đỉnh pump để SHORT
# Chạy song song với scan_engine, interval riêng
# - Có pump coins → quét mỗi 5s (bắt đỉnh kịp thời)
# - Không có pump coins → quét mỗi 30s (tiết kiệm API)
# ============================================================
def pump_scan_engine(exchange, notifier):
    """
    Mỗi PUMP_SCAN_INTERVAL_SECONDS (30s) hoặc 5s nếu có pump coins:
    1. Quét PUMP_WATCH_COINS + FIXED_COINS
    2. Nếu phát hiện đỉnh pump → gửi Telegram ngay
    3. Nếu config cho phép auto-short → vào lệnh SHORT luôn
    """
    # Đợi 10s cho bot ổn định trước
    time.sleep(10)
    logger.info("[PumpEngine] Started — watching for pump tops...")

    from pump_detector import PumpDetector, _to_df
    from orderbook_detector import OrderBookTracker

    detector   = PumpDetector(config)
    ob_tracker = OrderBookTracker()  # Real-time order book cho pump coins
    logger.info("[PumpEngine] OrderBook tracker initialized")

    while state["running"]:
        try:
            # ── Check paused: dừng scan pump khi bot pause ──
            if state.get("paused", False):
                time.sleep(2)
                continue
            # Lấy danh sách pump coins từ state (web có thể add/remove)
            with lock:
                pump_coins = list(state.get("pump_watch_coins", []))
                _nhe_coins_ob = list(state.get("pump_nhe_coins", []))
            if not _nhe_coins_ob:
                _nhe_coins_ob = list(getattr(config, "PUMP_NHE_COINS", []))

            # Sync ob_tracker với pump coins hiện tại
            # FIX: gộp cả coin PUMP NHẸ. Cũ chỉ add pump_coins (pump mạnh) nên
            # tracker không có sổ lệnh coin pump nhẹ → dù có truyền ob_tracker
            # vào nhe_detector.analyze() thì get_snapshot() vẫn trả None → mất
            # trọn 20đ bonus order book.
            _ob_syms = list(dict.fromkeys(pump_coins + _nhe_coins_ob))
            if _ob_syms:
                ob_tracker.add_symbols(_ob_syms)

            # Lấy config dynamic
            auto_short   = getattr(config, "PUMP_AUTO_SHORT", False)
            soft_short   = getattr(config, "PUMP_AUTO_SHORT_SOFT", False)
            min_score    = getattr(config, "PUMP_TOP_MIN_SCORE", 60)
            slow_interval = getattr(config, "PUMP_SCAN_INTERVAL_SECONDS", 30)

            # Soft mode dùng ngưỡng thấp hơn
            if soft_short and not auto_short:
                detector.cfg["PUMP_TOP_MIN_SCORE"] = getattr(config, "PUMP_TOP_MIN_SCORE", 50)
                detector.cfg["PUMP_PRICE_RISE_PCT"] = 15.0
                _soft_rsi_min = 65
            else:
                detector.cfg["PUMP_TOP_MIN_SCORE"] = getattr(config, "PUMP_TOP_MIN_SCORE", 75)
                detector.cfg["PUMP_PRICE_RISE_PCT"] = getattr(config, "PUMP_PRICE_RISE_PCT", 20.0)
                _soft_rsi_min = 72

            # Interval thông minh:
            # - Có pump coins → 5s (cần bắt đỉnh trong vài giây)
            # - Không có    → 30s (tiết kiệm API)
            interval = 5 if pump_coins else slow_interval

            # Update trạng thái scanning cho web dashboard
            with lock:
                state.setdefault("pump_scan_status", {})
                state["pump_scan_status"]["scanning"] = True

            # ── Dọn signal cũ: xóa nếu giá đã giảm và pump% < ngưỡng alert ──
            # Tránh trường hợp signal cũ còn hiện mãi trên web dù coin đã về bình thường
            with lock:
                current_prices = dict(state.get("prices", {}))
                clean_signals  = []
                for sig in state.get("pump_signals", []):
                    sym_s      = sig.get("symbol", "")
                    pump_pct_s = sig.get("pump_pct", 0)
                    sig_ts     = sig.get("timestamp", 0)
                    cur_p      = current_prices.get(sym_s, 0)
                    entry_p    = sig.get("entry_price", 0)

                    # Xóa nếu:
                    # 1. Signal cũ hơn 30 phút VÀ không phải confirmed top
                    # 2. Hoặc giá đã giảm về dưới entry - 5% (pump đã xả sâu)
                    age_min = (time.time() - sig_ts) / 60 if sig_ts else 999
                    is_top  = sig.get("is_pump_top", False)

                    price_dropped = (cur_p > 0 and entry_p > 0
                                     and cur_p < entry_p * 0.95)
                    expired = age_min > 30 and not is_top

                    if price_dropped or expired:
                        logger.debug(f"[PumpEngine] Clear stale signal: {sym_s} "
                                     f"age={age_min:.0f}m price_dropped={price_dropped}")
                        # Cũng xóa pump_alerts nếu có
                        state.get("pump_alerts", {}).pop(sym_s, None)
                        continue
                    clean_signals.append(sig)
                state["pump_signals"] = clean_signals

            confirmed_this_round = []

            # ── Quét từng pump coin riêng lẻ (nhanh, không bị block) ──
            for symbol in pump_coins:
                try:
                    klines_1m  = exchange.get_klines(symbol, "1m",  limit=200)
                    klines_15m = exchange.get_klines(symbol, "15m", limit=50)
                    df_1m      = _to_df(klines_1m)
                    df_15m     = _to_df(klines_15m)

                    # ── Patch nến 1m cuối với giá realtime từ WebSocket ──
                    # Nến đang hình thành chưa đóng → cập nhật close/high với giá hiện tại
                    # Giúp detector nhận ra đỉnh pump sớm hơn ~30-60s so với đợi nến đóng
                    with lock:
                        ws_price = state.get("prices", {}).get(symbol, 0)
                    if ws_price > 0 and len(df_1m) > 0:
                        last_close = float(df_1m.iloc[-1]["close"])
                        last_high  = float(df_1m.iloc[-1]["high"])
                        # Cập nhật close và high với giá WS mới nhất
                        df_1m.iloc[-1, df_1m.columns.get_loc("close")] = ws_price
                        if ws_price > last_high:
                            df_1m.iloc[-1, df_1m.columns.get_loc("high")] = ws_price

                    _cycle_high = _fresh_pump_cycle_high(symbol)
                    sig = detector.analyze(
                        symbol, df_1m, df_15m, ob_tracker=ob_tracker,
                        ws_high_override=_cycle_high,
                    )

                    # ── Tự clear signal cũ nếu coin không còn pump ───────
                    # Nếu pump_pct < 40% ngưỡng → coin đã về bình thường
                    # Xóa ngay khỏi state để web không hiện data cũ
                    pump_threshold = detector.cfg["PUMP_PRICE_RISE_PCT"] * 0.4
                    current_pump = sig.pump_pct if sig else 0
                    if current_pump < pump_threshold:
                        with lock:
                            state["pump_signals"] = [s for s in state.get("pump_signals", [])
                                                     if s.get("symbol") != symbol]
                            state.get("pump_alerts", {}).pop(symbol, None)
                            state.get("_pump_alert_cd", {}).pop(f"alert_{symbol}", None)
                        if sig is None:
                            continue

                    # ── PUMP ALERT: coin đang pump nhưng chưa đủ điều kiện SHORT ──
                    # Chạy song song với analyze() — check ngưỡng thấp hơn
                    try:
                        from pump_detector import PumpDetector as _PD
                        alert_sig = detector.check_pump_rising(
                            symbol, df_1m, df_15m,
                            alert_cooldown=state.setdefault("_pump_alert_cd", {})
                        )
                        if alert_sig is not None:
                            # Lưu alert vào state để web hiển thị
                            alert_dict = {
                                "symbol":       alert_sig.symbol,
                                "is_pump_top":  False,
                                "is_alert":     True,           # flag phân biệt alert vs confirmed
                                "score":        alert_sig.score,
                                "pump_pct":     alert_sig.pump_pct,
                                "signals":      [alert_sig.reason],
                                "entry_price":  alert_sig.price,
                                "sl_price":     0,
                                "tp1_price":    0,
                                "tp2_price":    0,
                                "atr":          0,
                                "volume_ratio": alert_sig.volume_ratio,
                                "rsi":          alert_sig.rsi,
                                "timestamp":    alert_sig.timestamp,
                            }
                            with lock:
                                sigs = state.get("pump_signals", [])
                                idx  = next((i for i, s in enumerate(sigs)
                                             if s.get("symbol") == symbol), None)
                                # Chỉ ghi alert nếu chưa có confirmed top cho coin này
                                if idx is None:
                                    sigs.append(alert_dict)
                                elif not sigs[idx].get("is_pump_top", False):
                                    sigs[idx] = alert_dict
                                state["pump_signals"] = sigs[-100:]

                                # Lưu riêng pump_alerts để web hiển thị banner
                                pa = state.setdefault("pump_alerts", {})
                                pa[symbol] = {
                                    "pump_pct":    alert_sig.pump_pct,
                                    "price":       alert_sig.price,
                                    "rsi":         alert_sig.rsi,
                                    "vol_ratio":   alert_sig.volume_ratio,
                                    "score":       alert_sig.score,
                                    "reason":      alert_sig.reason,
                                    "ts":          alert_sig.timestamp,
                                }

                            # Telegram alert
                            try:
                                notifier.telegram.send(alert_sig.to_telegram())
                                logger.info(f"[PumpAlert] Alert sent: {symbol} +{alert_sig.pump_pct:.1f}%")
                            except Exception as te:
                                logger.warning(f"[PumpAlert] Telegram failed: {te}")
                    except Exception as _ae:
                        logger.debug(f"[PumpAlert] {symbol}: {_ae}")

                    if sig is None:
                        continue

                    # Lưu signal vào state để web hiển thị (kể cả chưa đủ score)
                    sig_dict = {
                        "symbol":       sig.symbol,
                        "is_pump_top":  sig.is_pump_top,
                        "is_alert":     False,
                        "score":        sig.score,
                        "pump_pct":     sig.pump_pct,
                        "signals":      sig.signals,
                        "entry_price":  sig.entry_price,
                        "sl_price":     sig.sl_price,
                        "tp1_price":    sig.tp1_price,
                        "tp2_price":    sig.tp2_price,
                        "atr":          sig.atr,
                        "volume_ratio": sig.volume_ratio,
                        "rsi":          sig.rsi,
                        "timestamp":    sig.timestamp,
                    }
                    with lock:
                        signals = state.get("pump_signals", [])
                        # Cập nhật hoặc thêm mới — confirmed top ghi đè alert
                        existing = next((i for i, s in enumerate(signals)
                                         if s.get("symbol") == symbol), None)
                        if existing is not None:
                            signals[existing] = sig_dict
                        else:
                            signals.append(sig_dict)
                        # Giới hạn 100 entry
                        state["pump_signals"] = signals[-100:]

                        # Xóa pump_alert khi đã có confirmed top
                        if sig.is_pump_top:
                            state.get("pump_alerts", {}).pop(symbol, None)

                    if sig.is_pump_top:
                        confirmed_this_round.append(sig)
                        logger.info(
                            f"[PumpEngine] TOP: {symbol} score={sig.score} "
                            f"+{sig.pump_pct:.1f}%"
                        )
                        # Telegram alert — chỉ gửi khi chưa có vị thế coin này
                        try:
                            with lock:
                                _open_syms_pump = {
                                    p["symbol"] for p in state.get("open_positions", [])
                                    if abs(float(p.get("positionAmt", 0))) > 0
                                }
                            if symbol not in _open_syms_pump:
                                notifier.telegram.send(
                                    sig.to_telegram(),
                                    reply_markup=sig.to_telegram_markup()
                                )
                        except Exception as te:
                            logger.warning(f"[PumpEngine] Telegram failed: {te}")

                except Exception as e:
                    logger.debug(f"[PumpEngine] {symbol} scan error: {e}")

            # ── PUMP NHẸ RADAR scan — ngưỡng thấp hơn, độc lập pump cũ ──
            # Chạy mỗi slow_interval (30s), dùng detector riêng với cfg nhẹ hơn
            # Đọc từ state (được sync realtime khi add/remove qua web) thay vì config
            with lock:
                nhe_coins = list(state.get("pump_nhe_coins", []))
            # Fallback về config nếu state trống
            if not nhe_coins:
                nhe_coins = list(getattr(config, "PUMP_NHE_COINS", []))
            nhe_auto  = getattr(config, "PUMP_NHE_AUTO_SHORT", False)
            nhe_score = getattr(config, "PUMP_NHE_MIN_SCORE", 60)
            nhe_rise  = getattr(config, "PUMP_NHE_PRICE_RISE_PCT", 10.0)

            # Define should_scan_fixed sớm — dùng cho cả NHE block và fixed_coins block
            _scan_tick_now = state.get("_pump_tick", 0)
            _should_scan_fixed = (_scan_tick_now % max(1, slow_interval // interval) == 0)

            if nhe_coins and _should_scan_fixed:
                # Tạo detector riêng với ngưỡng nhẹ hơn — không ảnh hưởng detector cũ
                nhe_detector = PumpDetector(config)
                nhe_detector.cfg["PUMP_TOP_MIN_SCORE"] = nhe_score
                nhe_detector.cfg["PUMP_PRICE_RISE_PCT"] = nhe_rise
                nhe_detector.cfg["PUMP_ALERT_COOLDOWN_SECS"] = getattr(config, "PUMP_ALERT_COOLDOWN_SECS", 60)
                nhe_detector.cfg["PUMP_SIGNAL_COOLDOWN_S"] = getattr(config, "PUMP_NHE_SIGNAL_COOLDOWN_S", 7)
                # Lưu vào state để reset được từ bên ngoài
                state["_nhe_detector"] = nhe_detector

                for symbol in nhe_coins:
                    # Bỏ qua nếu đã là pump coin cũ (tránh scan 2 lần)
                    if symbol in pump_coins:
                        continue
                    try:
                        klines_1m  = exchange.get_klines(symbol, "1m",  limit=200)
                        klines_15m = exchange.get_klines(symbol, "15m", limit=50)
                        df_1m      = _to_df(klines_1m)
                        df_15m     = _to_df(klines_15m)

                        # ── Patch nến 1m cuối với giá realtime WS (giống pump mạnh) ──
                        with lock:
                            ws_price_nhe = state.get("prices", {}).get(symbol, 0)
                        if ws_price_nhe > 0 and len(df_1m) > 0:
                            df_1m.iloc[-1, df_1m.columns.get_loc("close")] = ws_price_nhe
                            if ws_price_nhe > float(df_1m.iloc[-1]["high"]):
                                df_1m.iloc[-1, df_1m.columns.get_loc("high")] = ws_price_nhe

                        # FIX: truyền ob_tracker như luồng pump mạnh (dòng ~3819).
                        # Cũ thiếu tham số này → ob_score luôn 0 → pump nhẹ mất
                        # 20đ bonus xác nhận ask wall đè, khó chạm ngưỡng.
                        _cycle_high_nhe = _fresh_pump_cycle_high(symbol)
                        sig = nhe_detector.analyze(
                            symbol, df_1m, df_15m, ob_tracker=ob_tracker,
                            ws_high_override=_cycle_high_nhe,
                        )
                        if sig is None:
                            continue

                        # Lưu vào state (tag riêng để web phân biệt)
                        sig_dict = {
                            "symbol":       sig.symbol,
                            "is_pump_top":  sig.is_pump_top,
                            "is_nhe":       True,          # flag phân biệt với pump cũ
                            "score":        sig.score,
                            "pump_pct":     sig.pump_pct,
                            "signals":      sig.signals,
                            "entry_price":  sig.entry_price,
                            "sl_price":     sig.sl_price,
                            "tp1_price":    sig.tp1_price,
                            "tp2_price":    sig.tp2_price,
                            "atr":          sig.atr,
                            "volume_ratio": sig.volume_ratio,
                            "rsi":          sig.rsi,
                            "timestamp":    sig.timestamp,
                        }
                        with lock:
                            nhe_sigs = state.setdefault("pump_nhe_signals", [])
                            idx = next((i for i, s in enumerate(nhe_sigs)
                                        if s.get("symbol") == symbol), None)
                            if idx is not None:
                                nhe_sigs[idx] = sig_dict
                            else:
                                nhe_sigs.append(sig_dict)
                            state["pump_nhe_signals"] = nhe_sigs[-50:]

                        if sig.is_pump_top:
                            logger.info(
                                f"[PumpNhe] TOP: {symbol} score={sig.score} "
                                f"+{sig.pump_pct:.1f}% (ngưỡng {nhe_score})"
                            )
                            # Telegram alert — chỉ gửi khi chưa có vị thế coin này
                            try:
                                with lock:
                                    _open_syms_alert = {
                                        p["symbol"] for p in state.get("open_positions", [])
                                        if abs(float(p.get("positionAmt", 0))) > 0
                                    }
                                if symbol not in _open_syms_alert:
                                    nhe_msg = (
                                        sig.to_telegram()
                                        .replace("PUMP TOP — SHORT SIGNAL",
                                                 "PUMP NHẸ TOP — SHORT SIGNAL")
                                        .replace("/100", f"/100 (ngưỡng {nhe_score})")
                                    )
                                    notifier.telegram.send(
                                        nhe_msg,
                                        reply_markup=sig.to_telegram_markup()
                                    )
                            except Exception as _te:
                                logger.warning(f"[PumpNhe] Telegram failed: {_te}")

                            # AUTO SHORT nếu bật
                            if nhe_auto:
                                try:
                                    with lock:
                                        open_syms_nhe = {
                                            p["symbol"] for p in state.get("open_positions", [])
                                            if abs(float(p.get("positionAmt", 0))) > 0
                                        }
                                        n_open_nhe = _n_capped_open()

                                    if (symbol not in open_syms_nhe
                                            and n_open_nhe < config.MAX_OPEN_POSITIONS):
                                        lev_nhe = int(exchange.set_leverage(symbol, config.LEVERAGE) or config.LEVERAGE)
                                        cur_p_nhe = exchange.get_ticker_price(symbol)
                                        if not cur_p_nhe or cur_p_nhe <= 0:
                                            logger.info(
                                                f"[PumpNhe] Skip {symbol}: cannot revalidate current price"
                                            )
                                            continue

                                        qty_nhe = (config.MAX_ORDER_USDT * lev_nhe) / cur_p_nhe
                                        try:
                                            step, _, decimals, _ = exchange.get_qty_precision(symbol)
                                            qty_nhe = max(
                                                round(int(qty_nhe / step) * step, decimals), step
                                            )
                                        except Exception:
                                            qty_nhe = round(qty_nhe, 3)

                                        if qty_nhe * cur_p_nhe >= 5.0:
                                            nhe_peak = max(
                                                cur_p_nhe,
                                                sig.entry_price / 0.995
                                                if getattr(sig, "entry_type", "MARKET") == "LIMIT"
                                                else sig.entry_price,
                                            )
                                            prepared = _prepare_pump_short(
                                                exchange, symbol, "pump_nhe", nhe_peak,
                                                cur_p_nhe, sig.entry_price,
                                            )
                                            if not prepared:
                                                continue
                                            decision_nhe = prepared[1]
                                            if decision_nhe.action == "LIMIT":
                                                placed_limit_nhe = _place_reserved_pump_order(
                                                    exchange, prepared, symbol, qty_nhe,
                                                    order_type="LIMIT",
                                                    price=decision_nhe.price,
                                                    limit_metadata={
                                                        "cycle_peak": nhe_peak,
                                                        "sl_price": sig.sl_price,
                                                        "tp1_price": sig.tp1_price,
                                                        "trade_note": f"pump_nhe_limit_s{sig.score}",
                                                    },
                                                )
                                                if not placed_limit_nhe:
                                                    continue
                                                actual_limit_nhe = float(
                                                    placed_limit_nhe.get("price", 0)
                                                    or decision_nhe.price
                                                )
                                                logger.info(
                                                    f"[PumpNhe] Retest GTX LIMIT SHORT placed: "
                                                    f"{symbol} @ {actual_limit_nhe:.6g}"
                                                )
                                                try:
                                                    notifier.telegram.send(
                                                        f"⏳ <b>PUMP NHẸ — LIMIT SHORT CHỜ RETEST</b>\n"
                                                        f"━━━━━━━━━━━━━━━━━━━━━━━\n"
                                                        f"🪙 {symbol}  📈 +{sig.pump_pct:.1f}%  "
                                                        f"Score {sig.score}/{nhe_score}\n"
                                                        f"📌 SELL LIMIT: <b>${actual_limit_nhe:.6g}</b>\n"
                                                        f"🛑 SL: <b>${sig.sl_price:.6g}</b>\n"
                                                        f"🎯 TP: <b>${sig.tp1_price:.6g}</b>\n"
                                                        f"⏰ {datetime.now().strftime('%H:%M:%S')}"
                                                    )
                                                except Exception:
                                                    pass
                                                continue
                                            if decision_nhe.action != "MARKET":
                                                _finish_pump_reservation(
                                                    prepared, placed=False
                                                )
                                                continue
                                            placed_order = _place_reserved_pump_order(
                                                exchange, prepared, symbol, qty_nhe,
                                                order_type="MARKET",
                                                final_tp_price=sig.tp1_price,
                                            )
                                            if not placed_order:
                                                continue
                                            _cache_entry(symbol, "SHORT", cur_p_nhe, qty_nhe)
                                            time.sleep(0.8)

                                            # SL với retry
                                            sl_ok_nhe = False
                                            for _a in range(3):
                                                try:
                                                    exchange.place_stop_loss_order(
                                                        symbol, "BUY", qty_nhe, sig.sl_price
                                                    )
                                                    sl_ok_nhe = True
                                                    break
                                                except Exception:
                                                    time.sleep(0.5)

                                            if not sl_ok_nhe:
                                                _recover_unprotected_position(
                                                    exchange, notifier, symbol, "PumpNhe"
                                                )
                                                continue
                                            else:
                                                try:
                                                    exchange.place_take_profit_order(
                                                        symbol, "BUY", qty_nhe, sig.tp1_price
                                                    )
                                                except Exception:
                                                    pass
                                                # Set cooldown — auto_sltp không đặt trùng
                                                _set_sltp_cooldown(symbol)

                                                rr_nhe = (
                                                    abs(cur_p_nhe - sig.tp1_price)
                                                    / abs(cur_p_nhe - sig.sl_price)
                                                    if abs(cur_p_nhe - sig.sl_price) > 0 else 0
                                                )
                                                with lock:
                                                    _append_trade({
                                                        "time":   datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                                                        "symbol": symbol, "side": "SHORT",
                                                        "entry":  cur_p_nhe,
                                                        "sl": sig.sl_price, "tp": sig.tp1_price,
                                                        "qty": qty_nhe, "status": "OPEN",
                                                        "note": f"pump_nhe_short_s{sig.score}",
                                                    })
                                                    state.setdefault("pump_trade_symbols", set()).add(symbol)

                                                notifier.telegram.send(
                                                    f"🔴 <b>AUTO SHORT — PUMP NHẸ</b>\n"
                                                    f"━━━━━━━━━━━━━━━━━━━━━━━\n"
                                                    f"🪙 {symbol}  📈 +{sig.pump_pct:.1f}%  "
                                                    f"Score {sig.score}/{nhe_score}\n"
                                                    f"💰 Entry : <b>${cur_p_nhe:,.6g}</b>\n"
                                                    f"🛑 SL    : <b>${sig.sl_price:,.6g}</b>\n"
                                                    f"🎯 TP    : <b>${sig.tp1_price:,.6g}</b>\n"
                                                    f"📐 RR    : 1:{rr_nhe:.1f}   📦 Qty: {qty_nhe}\n"
                                                    f"⏰ {datetime.now().strftime('%H:%M:%S')}"
                                                )
                                                logger.info(
                                                    f"[PumpNhe] SHORT placed: {symbol} "
                                                    f"score={sig.score} qty={qty_nhe}"
                                                )
                                except Exception as _nhe_e:
                                    logger.error(f"[PumpNhe] Short {symbol} failed: {_nhe_e}")

                    except Exception as _nhe_scan_e:
                        logger.debug(f"[PumpNhe] {symbol} scan error: {_nhe_scan_e}")

            # ── Cũng quét FIXED_COINS nhưng chậm hơn (mỗi slow_interval) ──
            # Chỉ chạy khi interval == slow_interval (không có pump coins)
            # hoặc mỗi 6 vòng (30s) khi đang chạy 5s
            with lock:
                _scan_tick = state.get("_pump_tick", 0) + 1
                state["_pump_tick"] = _scan_tick

            fixed_coins = [c for c in list(getattr(config, "FIXED_COINS", WATCHLIST))
                           if c not in pump_coins]
            should_scan_fixed = _should_scan_fixed

            if should_scan_fixed and fixed_coins:
                for symbol in fixed_coins:
                    try:
                        klines_1m  = exchange.get_klines(symbol, "1m",  limit=200)
                        klines_15m = exchange.get_klines(symbol, "15m", limit=50)
                        df_1m      = _to_df(klines_1m)
                        df_15m     = _to_df(klines_15m)
                        sig = detector.analyze(symbol, df_1m, df_15m, ob_tracker=ob_tracker)
                        if sig and sig.is_pump_top:
                            confirmed_this_round.append(sig)
                            logger.info(f"[PumpEngine] Fixed coin TOP: {symbol} score={sig.score}")
                            try:
                                notifier.telegram.send(
                                    sig.to_telegram(),
                                    reply_markup=sig.to_telegram_markup()
                                )
                            except Exception:
                                pass
                    except Exception as e:
                        logger.debug(f"[PumpEngine] fixed {symbol}: {e}")

            # ── PUMP REVERSAL EXIT ──────────────────────────
            # Chỉ áp dụng cho lệnh SHORT do pump engine vào (không đụng lệnh thường)
            try:
                with lock:
                    open_positions = list(state.get("open_positions", []))
                    # Chỉ những coin pump engine đã vào lệnh
                    pump_trade_syms = set(state.get("pump_trade_symbols", set()))
                    pump_shorts = {
                        p["symbol"]
                        for p in open_positions
                        if float(p.get("positionAmt", 0)) < 0  # đang SHORT
                        and p["symbol"] in pump_trade_syms      # do pump engine vào
                    }

                # Chỉ chạy khi Reversal Monitor đang bật VÀ không phải chỉ alert
                if not getattr(config, "REVERSAL_MONITOR_ENABLED", True):
                    pump_shorts = set()
                elif getattr(config, "REVERSAL_ALERT_ONLY", False):
                    pump_shorts = set()

                for symbol in pump_shorts:
                    # Chỉ apply pump reversal exit cho tier 1 (chưa có protection SL)
                    # Tier 2+ đã có SL bảo vệ → tin vào trailing SL logic
                    tier = 1
                    with lock:
                        pp_state = state.get("_pp_state", {})
                        ps = pp_state.get(symbol)
                        if ps:
                            tier = ps.get("tier", 1)
                    
                    if tier >= 2:
                        logger.debug(f"[PumpRevExit] {symbol} tier={tier} → skip (đã có protection SL)")
                        continue
                    
                    # Tính thời gian đã giữ lệnh
                    _min_hold_pump = getattr(config, "PUMP_REVERSAL_HOLD_SECONDS", 60)
                    _entry_time_pump = None
                    _held = 0
                    with lock:
                        for t in reversed(state.get("trade_log", [])):
                            if t.get("symbol") == symbol and t.get("status") == "OPEN":
                                _entry_time_pump = t.get("time")
                                break
                    if _entry_time_pump:
                        try:
                            _held = (datetime.now() - datetime.strptime(_entry_time_pump, "%Y-%m-%d %H:%M:%S")).total_seconds()
                        except Exception:
                            _held = 0

                    # Điều kiện đóng SHORT — Hướng A:
                    # - Nếu cur_pnl >= floor_pct → activate ngay dù chưa đủ 60s (bảo vệ lời)
                    # - Nếu chưa đủ 60s VÀ chưa lời >= floor_pct → bỏ qua, để SL lo
                    try:
                        cur_price = exchange.get_ticker_price(symbol)
                        pos_entry = next(
                            (float(p.get("entryPrice", 0)) for p in open_positions
                             if p["symbol"] == symbol), 0
                        )
                        floor_pct = getattr(config, "PUMP_REVERSAL_FLOOR_PCT", 1.0)

                        if pos_entry > 0:
                            cur_pnl_pct = (pos_entry - cur_price) / pos_entry * 100  # SHORT

                            # Track MFE cho pump reversal
                            mfe_key_pump = f"_pump_mfe_{symbol}"
                            with lock:
                                prev_mfe = state.get(mfe_key_pump, 0)
                                if cur_pnl_pct > prev_mfe:
                                    state[mfe_key_pump] = cur_pnl_pct
                                    prev_mfe = cur_pnl_pct

                            logger.debug(
                                f"[PumpRevExit] {symbol}: held={_held:.0f}s "
                                f"mfe={prev_mfe:.2f}% cur={cur_pnl_pct:.2f}% floor={floor_pct}%"
                            )

                            # Hướng A:
                            # Nếu prev_mfe >= floor_pct → đã từng lời đủ → theo dõi bất kể thời gian
                            # Nếu prev_mfe < floor_pct VÀ chưa đủ 60s → bỏ qua (noise đầu lệnh)
                            already_profitable = prev_mfe >= floor_pct
                            held_enough        = _held >= _min_hold_pump

                            if already_profitable and cur_pnl_pct <= floor_pct:
                                # Đã từng lời >= 1%, giờ rút về <= 1% → đóng
                                should_exit = True
                            elif not already_profitable and not held_enough:
                                # Chưa lời đủ 1% VÀ chưa đủ 60s → bỏ qua
                                should_exit = False
                            else:
                                should_exit = False
                        else:
                            should_exit = False
                    except Exception:
                        should_exit = False

                    if should_exit:
                        try:
                            all_pos = exchange._get("/fapi/v2/positionRisk", signed=True)
                            pos = next((p for p in all_pos
                                       if p["symbol"] == symbol
                                       and abs(float(p.get("positionAmt", 0))) > 0), None)
                            if not pos:
                                continue

                            amt   = float(pos["positionAmt"])
                            qty   = abs(amt)
                            entry = float(pos.get("entryPrice", 0))
                            close_price = exchange.get_ticker_price(symbol)

                            # Lấy open_time_ms từ trade_log trước khi đóng
                            _pr_open_ms = 0
                            with lock:
                                for _t_pr in reversed(state.get("trade_log", [])):
                                    if _t_pr.get("symbol") == symbol and _t_pr.get("status") == "OPEN":
                                        try:
                                            from datetime import datetime as _dtp_pr
                                            _pr_open_ms = int(_dtp_pr.strptime(_t_pr["time"], "%Y-%m-%d %H:%M:%S").timestamp() * 1000)
                                        except Exception:
                                            pass
                                        break

                            # Đóng SHORT → BUY, nhưng tuyệt đối không được đảo LONG
                            exchange.place_market_order(
                                symbol, "BUY", qty, reduce_only=True
                            )
                            _cancel_all_orders_if_unprotected(exchange, symbol, "AutoCleanup")

                            time.sleep(0.5)
                            pnl = _fetch_actual_pnl(exchange, symbol, "SHORT", qty, entry, close_price, _pr_open_ms)

                            # Ghi trade log
                            with lock:
                                for t in reversed(state.get("trade_log", [])):
                                    if t.get("symbol") == symbol and t.get("status") == "OPEN":
                                        t.update({
                                            "status": "CLOSED",
                                            "close": close_price,
                                            "pnl_usdt": round(pnl, 2),
                                            "pnl_pct": round((entry - close_price) / entry * 100, 2),
                                        })
                                        break
                                from trade_history import save_history
                                save_history(state["trade_log"])
                                # Xóa khỏi pump_trade_symbols sau khi đã đóng
                                state.get("pump_trade_symbols", set()).discard(symbol)
                                # Reset cooldown để có thể SHORT lại ngay nếu pump tiếp
                                if hasattr(detector, '_cooldown'):
                                    detector._cooldown.pop(symbol, None)
                                # Reset nhe_detector cooldown
                                nhe_det = state.get("_nhe_detector")
                                if nhe_det and hasattr(nhe_det, '_cooldown'):
                                    nhe_det._cooldown.pop(symbol, None)
                                # Reset alert cooldown để detector detect lại ngay
                                state.get("_pump_alert_cd", {}).pop(f"alert_{symbol}", None)
                                # BUG FIX: Reset MFE tracking để re-entry không bị đóng sớm
                                state.pop(f"_pump_mfe_{symbol}", None)

                            icon = "✅" if pnl >= 0 else "⚠️"
                            profit_tag = "Chốt lời" if pnl >= 0 else "Cắt lỗ sớm"
                            notifier.telegram.send(
                                f"🔄 <b>PUMP REVERSAL EXIT — {profit_tag}</b>\n"
                                f"━━━━━━━━━━━━━━━━━━\n"
                                f"🪙 {symbol} lời rút về {cur_pnl_pct:.1f}% ≤ floor {floor_pct:.1f}% (peak={prev_mfe:.1f}%)\n"
                                f"⚡ Đóng SHORT giữ lời\n"
                                f"💰 Entry: ${entry:.6f} → Close: ${close_price:.6f}\n"
                                f"{icon} PnL: <b>${pnl:+.2f}</b>\n"
                                f"⏰ {datetime.now().strftime('%H:%M:%S')}"
                            )
                            logger.info(
                                f"[PumpRevExit] REVERSAL EXIT: {symbol} "
                                f"mfe={prev_mfe:.1f}% cur={cur_pnl_pct:.1f}% floor={floor_pct:.1f}% pnl=${pnl:+.2f}"
                            )
                        except Exception as ex:
                            logger.error(f"[PumpEngine] Reversal exit {symbol}: {ex}")
            except Exception as ex:
                logger.error(f"[PumpEngine] Reversal check error: {ex}")

            # ── Update scan status cho web ──────────────────
            with lock:
                st = state.setdefault("pump_scan_status", {})
                st["scanning"]   = False
                st["last_scan"]  = datetime.now().strftime("%H:%M:%S")
                st["scan_count"] = st.get("scan_count", 0) + 1
                # Sync pump_watch_coins → config
                config.PUMP_WATCH_COINS = list(state.get("pump_watch_coins", []))

            # ── AUTO SHORT nếu bật (hard hoặc soft mode) ──────────────────────────────
            if (auto_short or soft_short) and confirmed_this_round:
                with lock:
                    n_open = _n_capped_open()
                if n_open >= config.MAX_OPEN_POSITIONS:
                    confirmed_this_round = []

                for sig in confirmed_this_round:
                    symbol = sig.symbol
                    try:
                        # Kiểm tra không có position / pending
                        with lock:
                            open_syms = {
                                p["symbol"] for p in state.get("open_positions", [])
                                if abs(float(p.get("positionAmt", 0))) > 0
                            }
                        if symbol in open_syms:
                            continue
                        try:
                            pending_orders = exchange._get("/fapi/v1/openOrders", signed=True)
                            if any(o["symbol"] == symbol and not o.get("reduceOnly")
                                   for o in pending_orders):
                                continue
                        except Exception:
                            pass

                        lev_pe = int(exchange.set_leverage(symbol, config.LEVERAGE) or config.LEVERAGE)

                        # Lấy giá market HIỆN TẠI để tính qty chính xác
                        try:
                            current_price = exchange.get_ticker_price(symbol)
                        except Exception as exc:
                            logger.info(
                                f"[PumpEngine] Skip {symbol}: current price revalidation failed: {exc}"
                            )
                            continue
                        if not current_price or current_price <= 0:
                            logger.info(
                                f"[PumpEngine] Skip {symbol}: invalid revalidation price"
                            )
                            continue

                        qty = (config.MAX_ORDER_USDT * lev_pe) / current_price
                        try:
                            step, max_qty, decimals, min_notional = exchange.get_qty_precision(symbol)
                            qty = max(round(int(qty / step) * step, decimals), step)
                        except Exception:
                            qty = round(qty, 3)

                        if qty * current_price < 5.0:
                            continue

                        pump_peak = (
                            sig.entry_price / 0.995
                            if getattr(sig, "entry_type", "MARKET") == "LIMIT"
                            else max(current_price, sig.entry_price)
                        )
                        prepared = _prepare_pump_short(
                            exchange, symbol, "pump_detector", pump_peak,
                            current_price, sig.entry_price,
                        )
                        if not prepared:
                            continue
                        decision = prepared[1]

                        if decision.action == "LIMIT":
                            placed_order = _place_reserved_pump_order(
                                exchange, prepared, symbol, qty,
                                order_type="LIMIT", price=decision.price,
                                limit_metadata={
                                    "cycle_peak": pump_peak,
                                    "sl_price": sig.sl_price,
                                    "tp1_price": sig.tp1_price,
                                },
                            )
                            if not placed_order:
                                continue
                            actual_price = float(
                                placed_order.get("price", 0) or decision.price
                            )
                            order_tag = f"LIMIT @ ${actual_price:.6g}"
                            logger.info(
                                f"[PumpEngine] Retest GTX LIMIT SHORT placed: "
                                f"{symbol} @ {actual_price:.6g}"
                            )
                            try:
                                notifier.telegram.send(
                                    f"⏳ <b>LIMIT SHORT CHỜ RETEST</b>\n"
                                    f"━━━━━━━━━━━━━━━━━━━━━━━\n"
                                    f"🪙 {symbol}  📈 +{sig.pump_pct:.1f}%\n"
                                    f"📌 SELL LIMIT phía trên market: <b>${actual_price:.6g}</b>\n"
                                    f"🛑 SL: <b>${sig.sl_price:.6g}</b>\n"
                                    f"🎯 TP: <b>${sig.tp1_price:.6g}</b>\n"
                                    f"⏰ {datetime.now().strftime('%H:%M:%S')}"
                                )
                            except Exception:
                                pass
                            continue

                        placed_order = _place_reserved_pump_order(
                            exchange, prepared, symbol, qty,
                            order_type="MARKET",
                            final_tp_price=sig.tp1_price,
                        )
                        if not placed_order:
                            continue
                        _cache_entry(symbol, "SHORT", current_price, qty)
                        order_tag = "MARKET (near revalidated entry)"

                        time.sleep(0.8)  # đợi lệnh fill trước khi đặt SL/TP

                        # Đặt SL với retry 3 lần — không có SL là nguy hiểm
                        sl_ok = False
                        for _attempt in range(3):
                            try:
                                exchange.place_stop_loss_order(symbol, "BUY", qty, sig.sl_price)
                                sl_ok = True
                                break
                            except Exception as e:
                                logger.debug(f"[PumpEngine] SL attempt {_attempt+1} {symbol}: {e}")
                                time.sleep(0.5)
                        if not sl_ok:
                            _recover_unprotected_position(
                                exchange, notifier, symbol, "PumpEngine"
                            )
                            continue

                        # Đặt TP (không bắt buộc, lỗi thì bỏ qua)
                        try:
                            exchange.place_take_profit_order(symbol, "BUY", qty, sig.tp1_price)
                        except Exception as e:
                            logger.warning(f"[PumpEngine] TP {symbol}: {e}")
                        # Set cooldown để auto_sltp không đặt trùng
                        _set_sltp_cooldown(symbol)

                        rr = abs(current_price - sig.tp1_price) / abs(current_price - sig.sl_price) if abs(current_price - sig.sl_price) > 0 else 0
                        with lock:
                            _append_trade({
                                "time":   datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                                "symbol": symbol, "side": "SHORT",
                                "entry":  sig.entry_price,
                                "sl": sig.sl_price, "tp": sig.tp1_price,
                                "qty": qty, "status": "OPEN",
                                "note": f"pump_short_s{sig.score}",
                            })
                            # Track lệnh này là do pump engine vào → dùng cho reversal exit
                            pump_trades = state.setdefault("pump_trade_symbols", set())
                            pump_trades.add(symbol)

                        notifier.telegram.send(
                            f"🔴 <b>AUTO SHORT — PUMP TOP</b>\n"
                            f"━━━━━━━━━━━━━━━━━━━━━━━\n"
                            f"🪙 {symbol}  📈 +{sig.pump_pct:.1f}%  Score {sig.score}/100\n"
                            f"💰 Entry : <b>${sig.entry_price:,.6g}</b>  [{order_tag}]\n"
                            f"🛑 SL    : <b>${sig.sl_price:,.6g}</b>\n"
                            f"🎯 TP1   : <b>${sig.tp1_price:,.6g}</b>\n"
                            f"📐 RR    : 1:{rr:.1f}   📦 Qty: {qty}\n"
                            f"⏰ {datetime.now().strftime('%H:%M:%S')}"
                        )
                        logger.info(f"[PumpEngine] SHORT placed: {symbol} score={sig.score}")

                    except Exception as e:
                        logger.error(f"[PumpEngine] Short {symbol} failed: {e}")

        except Exception as e:
            logger.error(f"[PumpEngine] Loop error: {e}", exc_info=True)
            with lock:
                state.setdefault("pump_scan_status", {})["scanning"] = False

        time.sleep(interval)


# THREAD 4: Liquidation Strategy Engine
# Mỗi 30s: phân tích liq data → vào 2 lệnh split nếu có setup
# Mỗi 5s : monitor các lệnh split đang chờ khớp + theo dõi SL/TP
# ============================================================
def liq_engine(exchange, notifier, liq_tracker: LiquidationTracker):
    """
    2 nhiệm vụ:
    A. Scan setup (30s): dùng LiqStrategy.analyze() tìm setup mới
    B. Monitor (5s)    : theo dõi lệnh split đang chờ, đặt SL/TP khi lệnh 1 khớp
    """
    # Kiểm tra có bật strategy này không
    if not getattr(config, "LIQ_STRATEGY_ENABLED", True):
        logger.info("[LiqEngine] LIQ_STRATEGY_ENABLED=False, thread idle")
        while state["running"]:
            time.sleep(30)
        return

    from liq_strategy import LiqStrategy
    strategy       = LiqStrategy(liq_tracker, config)
    min_confidence = getattr(config, "LIQ_MIN_CONFIDENCE", 40)
    timeout_hours  = getattr(config, "LIQ_SETUP_TIMEOUT_HOURS", 6)

    last_scan_time = 0
    SCAN_INTERVAL  = 30   # giây

    while state["running"]:
        now = time.time()

        # ── A. Scan setup mới ────────────────────────────────
        if now - last_scan_time >= SCAN_INTERVAL:
            last_scan_time = now

            # Cập nhật liq_data cho dashboard
            liq_data = {}
            for sym in WATCHLIST:
                total = liq_tracker.total_liq_usd(sym)
                if total > 0:
                    liq_data[sym] = total
            with lock:
                state["liq_data"]       = liq_data
                state["liq_connected"]  = liq_tracker.is_connected()

            # ── Check paused: vẫn update liq_data ở trên, nhưng skip scan setup mới ──
            if state.get("paused", False):
                time.sleep(5)
                continue

            # Kiểm tra số lệnh đang mở
            with lock:
                n_open   = _n_capped_open()
                n_splits = len(state.get("split_positions", {}))
            max_pos = getattr(config, "MAX_OPEN_POSITIONS", 3)

            if n_open + n_splits >= max_pos:
                logger.info(f"[LiqEngine] Max positions ({n_open}+{n_splits}/{max_pos}), skip scan")
                time.sleep(5)
                continue

            # Scan từng coin trong WATCHLIST
            for sym in WATCHLIST:
                with lock:
                    # Bỏ qua nếu đã có split position cho coin này
                    if sym in state.get("split_positions", {}):
                        continue
                    # Bỏ qua nếu đang có position thường cho coin này
                    if state["symbol"] == sym:
                        continue

                try:
                    price = exchange.get_ticker_price(sym)
                except Exception:
                    continue

                setup = strategy.analyze(sym, price)
                if setup is None:
                    continue

                # Bỏ qua nếu confidence không đủ
                if setup.confidence < min_confidence:
                    logger.info(f"[LiqEngine] {sym} confidence={setup.confidence:.0f} < {min_confidence}, skip")
                    continue

                # Tính qty
                with lock:
                    bal = state["balance"]
                qty1, qty2 = strategy.calc_quantities(setup, bal, config.LEVERAGE)

                # Tạo split position object
                sp = SplitPosition(
                    symbol    = sym,
                    direction = setup.direction,
                    entry1    = setup.entry1,
                    entry2    = setup.entry2,
                    sl        = setup.sl,
                    tp        = setup.tp,
                    qty1      = qty1,
                    qty2      = qty2,
                )
                with lock:
                    state["split_positions"][sym] = sp

                icon = "🟢" if setup.direction == "LONG" else "🔴"
                notifier.telegram.send(
                    f"⚡ <b>LIQ SETUP: {setup.direction} {sym}</b>\n"
                    f"{icon} Entry1 (35%): <b>${setup.entry1:.4f}</b>  qty={qty1}\n"
                    f"{icon} Entry2 (65%): <b>${setup.entry2:.4f}</b>  qty={qty2}\n"
                    f"🛑 SL     : <b>${setup.sl:.4f}</b>\n"
                    f"🎯 TP     : <b>${setup.tp:.4f}</b>\n"
                    f"💧 Liq1   : ${setup.liq1_usd/1e6:.2f}M  |  Liq2: ${setup.liq2_usd/1e6:.2f}M\n"
                    f"⭐ Conf   : {setup.confidence:.0f}  |  {setup.reason}\n"
                    f"⏰ {__import__('datetime').datetime.now().strftime('%H:%M:%S')}"
                )
                logger.info(f"[LiqEngine] Setup: {setup}")

        # ── B. Monitor split positions ───────────────────────
        with lock:
            splits_copy = dict(state.get("split_positions", {}))

        for sym, sp in splits_copy.items():
            try:
                price = exchange.get_ticker_price(sym)
            except Exception:
                continue

            side_market = "BUY"  if sp.direction == "LONG"  else "SELL"
            side_close  = "SELL" if sp.direction == "LONG"  else "BUY"

            # Each split leg is an exact, durable managed order. A partial
            # execution is treated as exposure immediately, never as "pending".
            if not sp.filled1:
                if not sp.leg1_client_id:
                    try:
                        exchange.set_leverage(sym, config.LEVERAGE)
                        placed = _submit_managed_limit(
                            exchange, sym, side_market, sp.qty1, sp.entry1,
                            sp.sl, sp.tp, strategy="split_liq_leg1",
                            prefix=SPLIT_LIQ_CLIENT_PREFIX,
                            submit_guard=lambda: not state.get("paused", False),
                        )
                        if placed:
                            sp.leg1_client_id = str(placed.get("clientOrderId", ""))
                            sp.leg1_order_id = placed.get("orderId")
                            with lock:
                                state["split_positions"][sym] = sp
                    except Exception as exc:
                        logger.error(f"[LiqEngine] leg1 submit failed {sym}: {exc}")
                if sp.leg1_client_id:
                    try:
                        key = sp.leg1_client_id
                        with lock:
                            info = dict(state.get("pending_smart_orders", {}).get(key, {}))
                        if info:
                            exact = exchange._get(
                                "/fapi/v1/order", _managed_order_params(info), signed=True
                            )
                            status = str(exact.get("status", "")).upper()
                            executed = float(exact.get("executedQty", 0) or 0)
                            if executed > 0 or status == "FILLED":
                                protected = _protect_managed_fill(
                                    exchange, notifier, key, info, exact
                                )
                                if protected and _get_live_position_amt(exchange, sym) != 0:
                                    sp.filled1 = True
                                    sp.sl_placed = True
                                    sp.tp_placed = True
                                    with lock:
                                        state["split_positions"][sym] = sp
                            elif status in _PUMP_TERMINAL_STATUSES:
                                _remove_managed_entry(key)
                                with lock:
                                    state["split_positions"].pop(sym, None)
                        elif _get_live_position_amt(exchange, sym) != 0:
                            sp.filled1 = True  # protection owner already completed
                    except Exception as exc:
                        logger.error(f"[LiqEngine] leg1 reconcile failed {sym}: {exc}")

            elif not sp.filled2:
                if not sp.leg2_client_id:
                    try:
                        placed = _submit_managed_limit(
                            exchange, sym, side_market, sp.qty2, sp.entry2,
                            sp.sl, sp.tp, strategy="split_liq_leg2",
                            prefix=SPLIT_LIQ_CLIENT_PREFIX,
                            submit_guard=lambda: not state.get("paused", False),
                            allow_existing_symbol=True,
                        )
                        if placed:
                            sp.leg2_client_id = str(placed.get("clientOrderId", ""))
                            sp.leg2_order_id = placed.get("orderId")
                            with lock:
                                state["split_positions"][sym] = sp
                    except Exception as exc:
                        logger.error(f"[LiqEngine] leg2 submit failed {sym}: {exc}")
                if sp.leg2_client_id:
                    try:
                        key = sp.leg2_client_id
                        with lock:
                            info = dict(state.get("pending_smart_orders", {}).get(key, {}))
                        if info:
                            exact = exchange._get(
                                "/fapi/v1/order", _managed_order_params(info), signed=True
                            )
                            status = str(exact.get("status", "")).upper()
                            executed = float(exact.get("executedQty", 0) or 0)
                            if executed > 0 or status == "FILLED":
                                protected = _protect_managed_fill(
                                    exchange, notifier, key, info, exact
                                )
                                if protected:
                                    sp.filled2 = True
                                    sp.sl_placed = True
                                    sp.tp_placed = True
                                    with lock:
                                        state["split_positions"][sym] = sp
                            elif status in _PUMP_TERMINAL_STATUSES:
                                _drop_terminal_split_leg2(sym, key, status)
                                continue
                        else:
                            _drop_terminal_split_leg2(
                                sym, key, "ownership record missing"
                            )
                            continue
                    except Exception as exc:
                        logger.error(f"[LiqEngine] leg2 reconcile failed {sym}: {exc}")

                # Explicit reversal policy: cancel only the exact owned leg two;
                # retain leg one only while its exchange protection remains.
                reversed_away = (
                    sp.direction == "SHORT" and price < sp.entry1 * 0.985
                ) or (
                    sp.direction == "LONG" and price > sp.entry1 * 1.015
                )
                if reversed_away and sp.leg2_client_id:
                    with lock:
                        info = dict(state.get("pending_smart_orders", {}).get(sp.leg2_client_id, {}))
                    if info:
                        try:
                            cancelled = exchange._delete(
                                "/fapi/v1/order", _managed_order_params(info)
                            )
                            executed = float(
                                (cancelled or {}).get("executedQty", 0) or 0
                            )
                            if executed > 0:
                                protected = _protect_managed_fill(
                                    exchange, notifier, sp.leg2_client_id,
                                    info, cancelled,
                                )
                                if protected:
                                    sp.filled2 = True
                                    sp.sl_placed = True
                                    sp.tp_placed = True
                                    with lock:
                                        state["split_positions"][sym] = sp
                            else:
                                _drop_terminal_split_leg2(
                                    sym, sp.leg2_client_id,
                                    "reversal cancellation",
                                )
                                continue
                        except Exception as exc:
                            logger.warning(f"[LiqEngine] exact leg2 cancel failed {sym}: {exc}")
            # ── Cả 2 lệnh đã khớp → Binance tự xử lý SL/TP, bot chỉ sync state ──
            elif sp.filled1 and sp.filled2:
                # SL/TP đã được đặt trên Binance sau khi order2 fill
                # Không tự đóng lệnh ở đây — để Binance xử lý
                # Khi Binance đóng, price_updater sẽ detect và sync trade log
                pass

            # ── Setup quá cũ → huỷ ──
            if not sp.filled1 and time.time() - sp.open_time > timeout_hours * 3600:
                logger.info(f"[LiqEngine] {sym} setup expired ({timeout_hours}h), exact cancel")
                key = sp.leg1_client_id
                with lock:
                    info = dict(state.get("pending_smart_orders", {}).get(key, {}))
                if info:
                    try:
                        cancelled = exchange._delete(
                            "/fapi/v1/order", _managed_order_params(info)
                        )
                        if float((cancelled or {}).get("executedQty", 0) or 0) > 0:
                            _protect_managed_fill(
                                exchange, notifier, key, info, cancelled
                            )
                        else:
                            _remove_managed_entry(key)
                    except Exception as exc:
                        logger.warning(f"[LiqEngine] expiry reconcile failed {sym}: {exc}")
                        continue
                with lock:
                    state["split_positions"].pop(sym, None)

        time.sleep(5)


def _cancel_split(sym, sp, exchange, notifier, side_close, reason):
    """Huỷ split setup: đóng lệnh 1 nếu đã khớp, xoá khỏi state."""
    if sp.filled1 and not sp.filled2:
        try:
            exchange.place_market_order(
                sym, side_close, sp.qty1, reduce_only=True
            )
        except Exception as e:
            logger.error(f"[LiqEngine] Cancel split close failed {sym}: {e}")
    with lock:
        state["split_positions"].pop(sym, None)
    notifier.telegram.send(
        f"⚠️ <b>LIQ SETUP CANCELLED: {sym}</b>\n"
        f"Lý do: {reason}"
    )


# ============================================================
# THREAD 6: Limit Order Monitor + Auto SL/TP cho positions mới
# Theo dõi pending limit orders, khi fill → đặt SL/TP
# CŨNG: mỗi 30s check positions chưa có SL/TP → tự đặt
# ============================================================
def _protect_pump_limit_fill_once(exchange, notifier, sym, info):
    """Cancel one pump LIMIT remainder, then protect its fresh live quantity."""
    _pump_entry_coordinator.mark_in_trade(sym)
    try:
        order_params = _pump_order_params(info, sym)
        if (order_params.get("orderId") is not None
                or order_params.get("origClientOrderId")):
            try:
                cancel_result = exchange._delete("/fapi/v1/order", order_params)
            except Exception:
                cancel_result = exchange._get(
                    "/fapi/v1/order", order_params, signed=True
                )
            status = str((cancel_result or {}).get("status", "")).upper()
            if status not in {"CANCELED", "FILLED", "EXPIRED", "REJECTED"}:
                cancel_result = exchange._get(
                    "/fapi/v1/order", order_params, signed=True
                )
                status = str((cancel_result or {}).get("status", "")).upper()
            if status in {"NEW", "PARTIALLY_FILLED"} or status not in {
                "CANCELED", "FILLED", "EXPIRED", "REJECTED"
            }:
                raise RuntimeError("LIMIT remainder cancellation is unconfirmed")
    except Exception as exc:
        logger.critical(
            f"[PumpLimit] Cannot cancel remainder {sym}: {exc}; "
            "flattening current exposure and retaining ownership"
        )
        if _recover_unprotected_position(
            exchange, notifier, sym, "PumpLimitCancel"
        ):
            with lock:
                state.get("pump_limit_orders", {}).pop(sym, None)
        return

    # Cancellation can race a final fill. Re-read authoritative live quantity
    # before placing protection; never use the pre-cancel snapshot/planned qty.
    all_pos = exchange._get("/fapi/v2/positionRisk", signed=True)
    pos = next((p for p in all_pos
                if p["symbol"] == sym
                and float(p.get("positionAmt", 0)) < 0), None)
    if not pos:
        with lock:
            state.get("pump_limit_orders", {}).pop(sym, None)
        _pump_entry_coordinator.mark_flat(
            sym, getattr(config, "PUMP_ENTRY_COOLDOWN_SEC", 7)
        )
        return

    qty = abs(float(pos["positionAmt"]))
    sl_price = info["sl_price"]
    tp_price = info["tp1_price"]
    fill_price = float(pos.get("entryPrice", info["entry_price"]))
    cur_mark = float(pos.get("markPrice", 0)) or exchange.get_ticker_price(sym)

    time.sleep(0.3)

    sl_ok = False
    for _sl_try in range(3):
        try:
            exchange.place_stop_loss_order(sym, "BUY", qty, sl_price)
            sl_ok = True
            break
        except Exception as exc:
            if "price" in str(exc).lower() or "400" in str(exc):
                new_sl = round(cur_mark * 1.03, 8)
                try:
                    exchange.place_stop_loss_order(sym, "BUY", qty, new_sl)
                    sl_price = new_sl
                    sl_ok = True
                    logger.warning(
                        f"[PumpLimit] SL adjusted: {sym} → ${new_sl:.6g} (giá đã bay)"
                    )
                    break
                except Exception:
                    pass
            time.sleep(0.5)

    if not sl_ok:
        if _recover_unprotected_position(exchange, notifier, sym, "PumpLimit"):
            with lock:
                state.get("pump_limit_orders", {}).pop(sym, None)
        return

    logger.info(f"[PumpLimit] SL placed: {sym} @ {sl_price}")
    try:
        exchange.place_take_profit_order(sym, "BUY", qty, tp_price)
        logger.info(f"[PumpLimit] TP placed: {sym} @ {tp_price}")
    except Exception as exc:
        logger.error(f"[PumpLimit] TP failed {sym}: {exc}")
    notifier.telegram.send(
        f"🔴 <b>PUMP LIMIT FILLED!</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━━━━\n"
        f"🪙 {sym} SHORT\n"
        f"💰 Fill: <b>${fill_price:.6g}</b>\n"
        f"🛑 SL set: <b>${sl_price:.6g}</b>\n"
        f"🎯 TP set: <b>${tp_price:.6g}</b>\n"
        f"⏰ {datetime.now().strftime('%H:%M:%S')}"
    )
    with lock:
        state.get("pump_limit_orders", {}).pop(sym, None)
        state.setdefault("pump_trade_symbols", set()).add(sym)
        _append_trade({
            "time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "symbol": sym, "side": "SHORT", "entry": fill_price,
            "sl": sl_price, "tp": tp_price, "qty": qty,
            "status": "OPEN",
            "note": info.get("trade_note", "pump_limit_filled"),
        })


def limit_order_monitor(exchange, notifier):
    """
    2 nhiệm vụ:
    A. Mỗi 5s check pending limit orders trong state → khi fill đặt SL/TP
    B. Mỗi 30s check positions chưa có SL/TP → tự đặt (backup cho case restart)
    """
    import time as _time
    last_auto_check = 0

    while state["running"]:
        try:
            # ── A. Check pending orders (mỗi 5s) ──
            with lock:
                pending = dict(state.get("pending_smart_orders", {}))
                pump_limits = dict(state.get("pump_limit_orders", {}))

            # ── Update pending orders cache for web dashboard (30s) ──
            if _time.time() - last_auto_check > 30:
                try:
                    all_orders = exchange._get("/fapi/v1/openOrders", signed=True)
                    pending_cache = [{
                        "symbol": o.get("symbol", ""),
                        "side": o.get("side", ""),
                        "type": o.get("type", ""),
                        "qty": float(o.get("origQty", 0)),
                        "price": float(o.get("price", 0) or o.get("stopPrice", 0)),
                        "order_id": str(o.get("orderId", "")),
                        "client_order_id": str(o.get("clientOrderId") or o.get("origClientOrderId") or ""),
                    } for o in all_orders]
                    with lock:
                        state["pending_orders_cache"] = pending_cache
                except Exception as e:
                    logger.warning(f"pending_orders_cache refresh failed: {e}")

            if _bot_paused():  # bot tắt = không bảo vệ fill, không AutoSLTP
                if _time.time() - last_auto_check > 30:
                    last_auto_check = _time.time()
                time.sleep(5)
                continue

            # ── A0. Check pump LIMIT SHORT orders ──────────────────
            if pump_limits:
                for sym, info in list(pump_limits.items()):
                    try:
                        # Timeout 10 phút — nếu không khớp thì huỷ
                        if (time.time() - info["ts"] > 600
                                and not info.get("cancelled_with_fill")):
                            order_id = info.get("order_id")
                            terminal = False
                            filled = False
                            if order_id is not None or info.get("client_order_id"):
                                order_params = _pump_order_params(info, sym)
                                try:
                                    cancel_result = exchange._delete(
                                        "/fapi/v1/order", order_params,
                                    )
                                    if not isinstance(cancel_result, dict) or "executedQty" not in cancel_result:
                                        cancel_result = exchange._get(
                                            "/fapi/v1/order", order_params,
                                            signed=True,
                                        )
                                    executed_qty = float(
                                        cancel_result.get("executedQty", 0) or 0
                                    )
                                    filled = executed_qty > 0
                                    terminal = not filled
                                    if filled:
                                        info["cancelled_with_fill"] = True
                                        with lock:
                                            state.setdefault("pump_limit_orders", {}).setdefault(
                                                sym, info
                                            )["cancelled_with_fill"] = True
                                        _pump_entry_coordinator.mark_in_trade(sym)
                                except Exception as exc:
                                    logger.warning(
                                        f"[PumpLimit] Exact cancel failed {sym}/{order_id}: {exc}"
                                    )
                                    try:
                                        order_state = exchange._get(
                                            "/fapi/v1/order", order_params,
                                            signed=True,
                                        )
                                        status = order_state.get("status", "")
                                        executed_qty = float(
                                            order_state.get("executedQty", 0) or 0
                                        )
                                        filled = status == "FILLED" or executed_qty > 0
                                        terminal = (
                                            status in {"CANCELED", "EXPIRED", "REJECTED"}
                                            and not filled
                                        )
                                        if filled:
                                            info["cancelled_with_fill"] = True
                                            with lock:
                                                state.setdefault("pump_limit_orders", {}).setdefault(
                                                    sym, info
                                                )["cancelled_with_fill"] = True
                                            _pump_entry_coordinator.mark_in_trade(sym)
                                    except Exception as state_exc:
                                        logger.warning(
                                            f"[PumpLimit] Reconcile failed "
                                            f"{sym}/{order_id}: {state_exc}"
                                        )
                                        # -2013: the order never existed on
                                        # Binance, so nothing can fill it.
                                        terminal = _binance_order_absent(state_exc)
                            else:
                                logger.warning(
                                    f"[PumpLimit] {sym} expired without exchange/client id; "
                                    "retaining metadata to avoid an untracked late fill"
                                )

                            if terminal:
                                with lock:
                                    state.get("pump_limit_orders", {}).pop(sym, None)
                                _pump_entry_coordinator.release_pending(sym)
                                logger.info(
                                    f"[PumpLimit] {sym} LIMIT expiry confirmed terminal"
                                )
                                continue
                            if not filled:
                                # Keep metadata and retry cancellation/reconciliation
                                # on the next monitor cycle.
                                continue

                        # Kiểm tra có position chưa (lệnh đã fill)
                        all_pos = exchange._get("/fapi/v2/positionRisk", signed=True)
                        pos = next((p for p in all_pos
                                    if p["symbol"] == sym
                                    and float(p.get("positionAmt", 0)) < 0), None)  # SHORT = âm

                        # A fresh high invalidates the old BOS/retest order. If it
                        # has not filled, cancel that exact order before re-arming.
                        cycle_peak = float(info.get("cycle_peak", 0.0))
                        with lock:
                            observed_price = float(state.get("prices", {}).get(sym, 0.0) or 0.0)
                        if (
                            not pos
                            and not info.get("cancelled_with_fill")
                            and cycle_peak > 0
                            and observed_price > cycle_peak
                        ):
                            order_id = info.get("order_id")
                            if order_id is not None or info.get("client_order_id"):
                                order_params = _pump_order_params(info, sym)
                                try:
                                    cancel_result = exchange._delete(
                                        "/fapi/v1/order", order_params,
                                    )
                                except Exception as exc:
                                    logger.warning(
                                        f"[PumpLimit] New-high cancel failed "
                                        f"{sym}/{order_id}: {exc}"
                                    )
                                    absent = _binance_order_absent(exc)
                                    if not absent:
                                        try:
                                            exchange._get(
                                                "/fapi/v1/order", order_params,
                                                signed=True,
                                            )
                                        except Exception as state_exc:
                                            absent = _binance_order_absent(state_exc)
                                    if absent:
                                        with lock:
                                            state.get("pump_limit_orders", {}).pop(sym, None)
                                        _pump_entry_coordinator.release_pending(sym)
                                    continue
                                if not isinstance(cancel_result, dict) or "executedQty" not in cancel_result:
                                    try:
                                        cancel_result = exchange._get(
                                            "/fapi/v1/order", order_params,
                                            signed=True,
                                        )
                                    except Exception as exc:
                                        logger.warning(
                                            f"[PumpLimit] New-high reconciliation failed "
                                            f"{sym}/{order_id}: {exc}; retaining metadata"
                                        )
                                        if _binance_order_absent(exc):
                                            with lock:
                                                state.get("pump_limit_orders", {}).pop(sym, None)
                                            _pump_entry_coordinator.release_pending(sym)
                                        continue
                                executed_qty = float(
                                    cancel_result.get("executedQty", 0) or 0
                                )
                                if executed_qty > 0:
                                    info["cancelled_with_fill"] = True
                                    with lock:
                                        state.setdefault("pump_limit_orders", {}).setdefault(
                                            sym, info
                                        )["cancelled_with_fill"] = True
                                    _pump_entry_coordinator.mark_in_trade(sym)
                                    logger.warning(
                                        f"[PumpLimit] {sym} new-high cancel had "
                                        f"partial fill qty={executed_qty}; retaining protection metadata"
                                    )
                                else:
                                    with lock:
                                        state.get("pump_limit_orders", {}).pop(sym, None)
                                    _pump_entry_coordinator.release_pending(sym)
                                    _pump_entry_coordinator.observe_pump(
                                        sym, observed_price, "new_high"
                                    )
                                    logger.info(
                                        f"[PumpLimit] {sym} new high ${observed_price:.6g} "
                                        f"> ${cycle_peak:.6g}; old retest LIMIT cancelled"
                                    )
                                    continue

                        if pos:
                            _protect_pump_limit_fill_once(
                                exchange, notifier, sym, info
                            )

                    except Exception as e:
                        logger.debug(f"[PumpLimit] Monitor {sym}: {e}")

            if pending:
                for ownership_key, info in list(pending.items()):
                    try:
                        if not info.get("client_order_id"):
                            logger.error(
                                f"[LimitMonitor] legacy ownership lacks client ID: {ownership_key}"
                            )
                            continue
                        result = exchange._get(
                            "/fapi/v1/order", _managed_order_params(info), signed=True
                        )
                        status = str(result.get("status", "")).upper()
                        executed = float(result.get("executedQty", 0) or 0)
                        if executed > 0 or status == "FILLED":
                            _protect_managed_fill(
                                exchange, notifier, ownership_key, info, result
                            )
                        elif status in _PUMP_TERMINAL_STATUSES:
                            _remove_managed_entry(ownership_key)
                        _managed_missing_counts.pop(ownership_key, None)
                    except Exception as e:
                        body = (getattr(getattr(e, "response", None), "text", "") or "").replace(" ", "")
                        if '"code":-2013' in body:
                            # Binance: order does not exist (never placed, or
                            # cancelled/expired with zero fill > 3 days ago).
                            # Nothing can fill, so stop polling it forever.
                            n = _managed_missing_counts.get(ownership_key, 0) + 1
                            _managed_missing_counts[ownership_key] = n
                            if n >= 3:
                                _remove_managed_entry(ownership_key)
                                _managed_missing_counts.pop(ownership_key, None)
                                logger.warning(
                                    f"[LimitMonitor] {ownership_key}: Binance -2013 x3 "
                                    f"(order does not exist) → stop tracking"
                                )
                            continue
                        logger.warning(
                            f"[LimitMonitor] Check managed order {ownership_key}: {e}"
                        )
            # ── B. Auto SL/TP cho positions mới (mỗi 30s) ──
            # Chỉ đặt nếu position THỰC SỰ không có SL/TP trên Binance
            # VÀ không có pending entry order chưa khớp (tránh đặt trùng)
            # VÀ chưa đặt trong 5 phút gần nhất (tránh duplicate)
            if _time.time() - last_auto_check > 30:
                last_auto_check = _time.time()
                try:
                    from auto_sltp import get_positions_without_sltp, auto_set_sltp
                    liq_tracker = state.get("liq_tracker")
                    # Bot tắt (paused) = không tự đặt SL/TP cho bất kỳ vị thế nào
                    unprotected = [] if state.get("paused", False) else get_positions_without_sltp(exchange)

                    # Lấy danh sách pending entry orders (chưa khớp)
                    try:
                        pending_entry_syms = {
                            o["symbol"] for o in exchange._get("/fapi/v1/openOrders", signed=True)
                            if not o.get("reduceOnly", False)
                               and o.get("type") == "LIMIT"
                        }
                    except Exception:
                        pending_entry_syms = set()

                    # Cooldown: không đặt SL/TP lại cho coin đã đặt trong 5 phút
                    _sltp_cooldown = state.setdefault("_sltp_cooldown", {})
                    now_ts = _time.time()

                    for pos in unprotected:
                        sym = pos["symbol"]
                        # Bỏ qua nếu còn pending entry order chưa khớp
                        if sym in pending_entry_syms or _is_grid_symbol(sym):
                            logger.debug(f"[AutoSLTP] Skip {sym}: còn pending entry order")
                            continue
                        # Cross-Sectional tự quản lý: SL khẩn cấp, không TP, đóng theo lịch rebalance
                        try:
                            _xs = state.get("_cross_sectional_service")
                            _xs_trade = (_xs.snapshot() or {}).get("current_trade") if _xs else None
                            if _xs_trade and str(_xs_trade.get("symbol", "")).upper() == sym:
                                logger.debug(f"[AutoSLTP] Skip {sym}: Cross-Sectional tự quản lý")
                                continue
                        except Exception:
                            pass
                        # Bỏ qua nếu đã đặt trong 5 phút gần đây
                        if sym in _sltp_cooldown and now_ts - _sltp_cooldown[sym] < 300:
                            continue

                        logger.info(f"[AutoSLTP] Detected unprotected: {sym} {pos['side']}")

                        # ── Risk validation: SL không được xa hơn risk 1% cho phép ──
                        # Nếu SL quá xa → điều chỉnh lại để risk <= 1% balance
                        _bal_sltp = exchange.get_total_equity()
                        _risk_max = _bal_sltp * getattr(config, "RISK_PER_TRADE_PCT", 0.01)
                        _notional = abs(float(pos["qty"])) * float(pos["entry"])
                        if _notional > 0:
                            _max_sl_dist_pct = _risk_max / _notional
                            # Cap: SL không xa hơn max_sl_dist từ entry
                            _entry_v = float(pos["entry"])
                            if pos["side"] == "LONG":
                                _sl_floor = round(_entry_v * (1 - _max_sl_dist_pct), 8)
                            else:
                                _sl_floor = round(_entry_v * (1 + _max_sl_dist_pct), 8)
                        else:
                            _sl_floor = None

                        from exit_controls import is_tp_only as _is_tp_only_exit
                        _tp_only_mode = _is_tp_only_exit(sym)
                        result = auto_set_sltp(exchange, sym, pos["side"],
                                               pos["entry"], pos["qty"], liq_tracker,
                                               sl_floor=_sl_floor,
                                               place_sl=(not _tp_only_mode and not pos["has_sl"]),
                                               place_tp=(_tp_only_mode or not pos["has_tp"]))
                        if result.get("stale_flat"):
                            logger.info(f"[AutoSLTP] Skip stale snapshot for {sym}: position is flat")
                            continue
                        _sltp_cooldown[sym] = now_ts  # Đánh dấu đã đặt
                        # Notify Telegram
                        try:
                            notifier_inst = state.get("_notifier")
                            if notifier_inst:
                                icon = "✅" if result["ok"] else "⚠️"
                                missing = []
                                if not pos["has_sl"]: missing.append("SL")
                                if not pos["has_tp"]: missing.append("TP")
                                notifier_inst.telegram.send(
                                    f"{icon} <b>AUTO SL/TP SET</b>\n"
                                    f"━━━━━━━━━━━━━━━━━━━━━━━\n"
                                    f"📊 {sym} {pos['side']} (thiếu: {', '.join(missing)})\n"
                                    f"{result['msg']}"
                                )
                        except Exception as _ne:
                            logger.debug(f"[AutoSLTP] Notify failed: {_ne}")
                except Exception as e:
                    logger.debug(f"[AutoSLTP] Check error: {e}")

        except Exception as e:
            logger.error(f"[LimitMonitor] Error: {e}")

        time.sleep(5)


# ============================================================
# THREAD 10b: Partial TP Monitor — chốt từng phần khi đạt % lời
# ============================================================
# ============================================================
# PROFIT PROTECTION + TRAILING SL MONITOR
# ============================================================
# Flow 3 tầng SL:
#   Tầng 1: Initial SL (đặt khi vào lệnh)
#   Tầng 2: Protection SL (khi lời >= 0.6%) → SL về breakeven + fee
#   Tầng 3: Trailing SL  (khi lời >= 1.0%) → trailing 0.5% theo peak
#
# Rule: SL chỉ được dịch theo hướng có lợi, KHÔNG BAO GIỜ nới rộng
# Khi đã có lợi nhuận → không bao giờ để lỗ → chỉ lời ít hơn thôi
# ============================================================
_PP_TIER_LABEL = {3: "🎯 T3 · TRAILING SL", 4: "⚡ T4 · TRAILING SL", 5: "🔥 T5 · TRAILING SL"}


def _pp_notify_tier(notifier, sym, side, tier, new_sl, entry, profit_pct, dist):
    """Telegram khi Profit Protection lên tier mới (T3/T4/T5)."""
    try:
        lock_pct = ((new_sl - entry) if side == "LONG" else (entry - new_sl)) / entry * 100
        notifier.telegram.send(
            f"<b>{_PP_TIER_LABEL.get(tier, f'T{tier} · TRAILING SL')}</b>: {sym} {side}\n"
            f"SL dời {'lên' if side == 'LONG' else 'xuống'} ${new_sl:.6f} (entry{lock_pct:+.2f}%)\n"
            f"Lời {profit_pct:.2f}% · trailing cách đỉnh {dist*100:.2f}%\n"
            f"⏰ {datetime.now().strftime('%H:%M:%S')}"
        )
    except Exception as e:
        logger.warning(f"[PP] notify tier {sym}: {e}")


def profit_protection_monitor(exchange, notifier):
    """
    Monitor mỗi 1s, check tất cả open positions.
    Áp dụng 3 tầng SL tự động.
    """
    logger.info("[PP] ========== FUNCTION CALLED ==========")
    
    # Per-position state
    # {symbol: {
    #   "side": LONG/SHORT,
    #   "entry": float,
    #   "tier": 1/2/3,           # tầng SL hiện tại
    #   "current_sl": float,     # SL đang đặt trên Binance
    #   "protection_ts": float,  # timestamp khi lời đạt 0.6%
    #   "trailing_ts": float,    # timestamp khi lời đạt 1.0%
    #   "peak_price": float,     # peak price kể từ trailing ON
    #   "trailing_sl": float,    # trailing SL hiện tại
    # }}
    _pp_state: dict = {}
    _sl_fail_count: dict = {}  # Track SL update fail count: {symbol: {"count": int, "last_fail_ts": float}}
    
    # Chia sẻ _pp_state với các thread khác qua state
    with lock:
        state["_pp_state"] = _pp_state

    logger.info("[PP] sleeping 5s for bot warmup...")
    time.sleep(5)
    logger.info("[PP] warmup complete, initializing state")
    
    try:
        # Expose state cho web dashboard
        with lock:
            state["_pp_state"] = _pp_state
        logger.info("[PP] state initialized in shared dict")
    except Exception as e:
        logger.error(f"[PP] FAILED to init state: {e}", exc_info=True)
        return

    _last_heartbeat = time.time()
    logger.info(f"[PP] ========== ENTERING MAIN LOOP ========== running={state.get('running', 'UNKNOWN')}")
    
    loop_count = 0
    while state.get("running", False):
        if _bot_paused():  # bot tắt = không tự quản lý vị thế
            time.sleep(5)
            continue
        try:
            loop_count += 1
            if loop_count <= 5:
                logger.info(f"[PP] loop iteration #{loop_count}")
            
            # Heartbeat mỗi 30s để biết thread còn sống
            now = time.time()
            if now - _last_heartbeat > 30:
                logger.info(f"[PP] ========== HEARTBEAT ========== loop_count={loop_count}, running={state.get('running')}")
                _last_heartbeat = now

            pp_enabled = getattr(config, "PROFIT_PROTECTION_ENABLED", True)
            if loop_count <= 3:
                logger.info(f"[PP] PP_ENABLED={pp_enabled}")
            
            if not pp_enabled:
                if loop_count <= 3:
                    logger.info("[PP] PP disabled, sleeping 5s")
                time.sleep(5)
                continue

            pp_trigger    = getattr(config, "PP_TRIGGER_PCT",           0.6)
            pp_timer      = getattr(config, "PP_TIMER_SECS",            15)
            fee_buf       = getattr(config, "PP_FEE_BUFFER_PCT",        0.15)
            trail_trigger = getattr(config, "PP_TRAILING_TRIGGER_PCT",  1.0)
            trail_timer   = getattr(config, "PP_TRAILING_TIMER_SECS",   7)
            trail_dist    = getattr(config, "PP_TRAILING_DISTANCE_PCT", 0.5) / 100

            if loop_count <= 3:
                logger.info(f"[PP] config loaded: trigger={pp_trigger}%, timer={pp_timer}s, trail={trail_trigger}%")

            try:
                with lock:
                    # Fix 4: open_positions trong state có thể là raw Binance data (có positionAmt)
                    # hoặc formatted data (có entry/side). Hỗ trợ cả 2 format.
                    open_pos   = [p for p in state.get("open_positions", [])
                                  if p.get("symbol") and (
                                      abs(float(p.get("positionAmt", 0))) > 0  # Binance raw format
                                      or p.get("entry", 0) > 0                 # formatted format
                                  )]
                    pump_syms  = set(state.get("pump_trade_symbols", set()))
                    pp_excluded = set(state.get("profit_protection_excluded_symbols", set()))
                    prices_now = dict(state.get("prices", {}))
                
                if loop_count <= 3:
                    logger.info(f"[PP] state read: {len(open_pos)} positions, {len(prices_now)} prices")
            except Exception as e:
                logger.error(f"[PP] FAILED to read state: {e}", exc_info=True)
                time.sleep(1)
                continue

            # Always log tick count so we know thread is alive
            if open_pos:
                logger.info(f"[PP] ✓ tick: {len(open_pos)} positions — {[p['symbol'] for p in open_pos]}")
            else:
                if loop_count % 10 == 0:  # Log every 10 loops when empty
                    logger.info(f"[PP] ✓ tick: 0 positions (loop #{loop_count})")  # Changed from debug to info

            # Cleanup state cho position đã đóng
            active_syms = {p["symbol"] for p in open_pos}
            for sym in list(_pp_state.keys()):
                if sym not in active_syms:
                    _pp_state.pop(sym, None)

            for pos in open_pos:
                sym    = pos["symbol"]
                if _is_grid_symbol(sym) or sym in pp_excluded:
                    continue
                # Fix 4: hỗ trợ cả Binance raw (positionAmt/entryPrice) và formatted (entry/side)
                _pos_amt = pos.get("positionAmt")
                if _pos_amt is not None:
                    amt  = float(_pos_amt)
                    side = "LONG" if amt > 0 else "SHORT"
                else:
                    side = pos.get("side", "LONG")
                    amt  = 1.0 if side == "LONG" else -1.0
                entry = float(pos.get("entryPrice", 0) or pos.get("entry", 0))
                if entry <= 0:
                    continue
                is_long = (amt > 0)

                if not _profit_protection_applies_to_symbol(sym, pump_syms):
                    continue

                # Lấy mark price từ WS (realtime)
                mark = prices_now.get(sym, 0)
                if mark <= 0:
                    # Coin không trong WATCHLIST → không có WS price → fetch trực tiếp
                    try:
                        mark = exchange.get_ticker_price(sym)
                        if mark > 0:
                            with lock:
                                state["prices"][sym] = mark
                    except Exception:
                        pass
                if mark <= 0:
                    continue

                # Tính profit % hiện tại (chưa trừ phí)
                if is_long:
                    profit_pct = (mark - entry) / entry * 100
                else:
                    profit_pct = (entry - mark) / entry * 100

                now = time.time()
                logger.debug(f"[PP] {sym} {side} profit={profit_pct:.2f}% mark={mark:.6f} entry={entry:.6f}")

                # Khởi tạo state nếu chưa có
                if sym not in _pp_state:
                    # Lấy SL hiện tại từ Binance
                    cur_sl = 0.0
                    try:
                        orders = exchange._get("/fapi/v1/openOrders",
                                               {"symbol": sym}, signed=True)
                        sl_orders = [o for o in orders
                                     if o.get("type") in ("STOP_MARKET", "STOP")
                                     and o.get("reduceOnly", False)]
                        if sl_orders:
                            cur_sl = float(sl_orders[0].get("stopPrice", 0))
                    except Exception:
                        pass

                    # Fix 5: peak_price lấy từ klines 1m để có đỉnh thực sau restart
                    # Fallback về mark nếu lấy klines lỗi
                    peak_init = mark
                    try:
                        klines = exchange.get_klines(sym, "1m", limit=60)
                        if klines:
                            if is_long:
                                peak_init = max(float(k[2]) for k in klines)  # high
                            else:
                                peak_init = min(float(k[3]) for k in klines)  # low
                    except Exception:
                        pass

                    # Suy ra tier từ SL hiện tại trên Binance khi restart
                    init_tier = 1
                    if cur_sl > 0 and entry > 0:
                        if is_long:
                            sl_vs_entry = (cur_sl - entry) / entry * 100
                            if sl_vs_entry >= 0:
                                # SL trên entry → đã tier 2+ (protection)
                                init_tier = 3 if sl_vs_entry > 0.3 else 2
                        else:
                            sl_vs_entry = (entry - cur_sl) / entry * 100
                            if sl_vs_entry >= 0:
                                init_tier = 3 if sl_vs_entry > 0.3 else 2

                    _pp_state[sym] = {
                        "side":              side,
                        "entry":             entry,
                        "tier":              init_tier,
                        "current_sl":        cur_sl,
                        "sl_last_updated":   cur_sl,
                        "protection_ts":     now if init_tier >= 2 else 0.0,
                        "trailing_ts":       now if init_tier >= 3 else 0.0,
                        "tier4_ts":          now if init_tier >= 4 else 0.0,
                        "tier5_ts":          now if init_tier >= 5 else 0.0,
                        "peak_price":        peak_init,
                        "trailing_sl":       cur_sl if init_tier >= 3 else 0.0,
                        "notified":          False,
                        "tp":                0.0,
                        "sl_last_update_ts": 0.0,
                        # Tracking orderId của PP trailing SL để cancel đúng lần sau
                        "pp_sl_order_id":    None,
                        "pp_sl_algo_id":     None,
                    }
                    logger.info(f"[PP] {sym} initialized tier={init_tier} sl={cur_sl:.6f} (inferred from Binance SL)")
                    # Lấy TP từ Binance open orders
                    try:
                        orders = exchange._get("/fapi/v1/openOrders", {"symbol": sym}, signed=True)
                        tp_orders = [o for o in orders
                                     if o.get("type") in ("TAKE_PROFIT_MARKET", "TAKE_PROFIT")
                                     and o.get("reduceOnly", False)]
                        if tp_orders:
                            _pp_state[sym]["tp"] = float(tp_orders[0].get("stopPrice", 0))
                    except Exception:
                        pass
                    continue  # skip vòng này, xử lý vòng sau

                ps = _pp_state[sym]

                # ── Cập nhật peak price ──────────────────────────────
                if is_long:
                    if mark > ps["peak_price"]:
                        ps["peak_price"] = mark
                else:
                    if mark < ps["peak_price"] or ps["peak_price"] == 0:
                        ps["peak_price"] = mark

                # ── TẦNG 2: PROTECTION SL ───────────────────────────
                if ps["tier"] < 2 and profit_pct >= pp_trigger:
                    if ps["protection_ts"] == 0.0:
                        ps["protection_ts"] = now
                        logger.debug(f"[PP] {sym} profit={profit_pct:.2f}% >= {pp_trigger}% → timer start")
                    elif now - ps["protection_ts"] >= pp_timer:
                        # Timer đủ → đặt Protection SL
                        # Protection SL = entry + fee_buffer + protection_buffer (an toàn hơn)
                        fee_total = fee_buf / 100  # 0.15% tổng phí
                        protection_buf = getattr(config, "PP_PROTECTION_BUFFER_PCT", 0.2) / 100  # 0.2% buffer
                        total_buf = fee_total + protection_buf
                        if is_long:
                            new_sl = round(entry * (1 + total_buf), 8)
                            # Chỉ update nếu tốt hơn SL cũ
                            if new_sl > ps["current_sl"]:
                                if _update_sl(exchange, sym, side, new_sl, abs(amt), pp_state=ps):
                                    ps["tier"]       = 2
                                    ps["current_sl"] = new_sl
                                    state.setdefault("_pp_last_sl", {})[sym] = {"tier": ps["tier"], "sl": ps["current_sl"], "ts": time.time()}
                                    logger.info(f"[PP] ✅ {sym} LONG tier2 Protection SL={new_sl:.6f} "
                                                f"(entry+{total_buf*100:.2f}%)")
                                    notifier.telegram.send(
                                        f"🛡 <b>T2 · PROTECTION SL</b>: {sym} {side}\n"
                                        f"SL dời lên ${new_sl:.6f} (entry+{total_buf*100:.2f}%)\n"
                                        f"Lời {profit_pct:.2f}% → an toàn\n"
                                        f"⏰ {datetime.now().strftime('%H:%M:%S')}"
                                    )
                        else:  # SHORT
                            new_sl = round(entry * (1 - total_buf), 8)
                            if new_sl < ps["current_sl"] or ps["current_sl"] == 0:
                                if _update_sl(exchange, sym, side, new_sl, abs(amt), pp_state=ps):
                                    ps["tier"]       = 2
                                    ps["current_sl"] = new_sl
                                    state.setdefault("_pp_last_sl", {})[sym] = {"tier": ps["tier"], "sl": ps["current_sl"], "ts": time.time()}
                                    logger.info(f"[PP] ✅ {sym} SHORT tier2 Protection SL={new_sl:.6f} (entry-{total_buf*100:.2f}%)")
                                    notifier.telegram.send(
                                        f"🛡 <b>T2 · PROTECTION SL</b>: {sym} {side}\n"
                                        f"SL dời xuống ${new_sl:.6f} (entry-{total_buf*100:.2f}%)\n"
                                        f"Lời {profit_pct:.2f}% → an toàn\n"
                                        f"⏰ {datetime.now().strftime('%H:%M:%S')}"
                                    )
                elif profit_pct < pp_trigger * 0.7:
                    # Reset timer nếu giá giảm rõ ràng
                    ps["protection_ts"] = 0.0

                # ── TẦNG 3/4/5: TRAILING SL ─────────────────────────────
                if ps["tier"] >= 2 and profit_pct >= trail_trigger:
                    if ps["trailing_ts"] == 0.0:
                        ps["trailing_ts"] = now
                        # Fix 1: KHÔNG reset peak_price — giữ giá trị đã init từ klines
                        # Chỉ update peak nếu mark tốt hơn peak hiện tại
                        if is_long:
                            if mark > ps["peak_price"]:
                                ps["peak_price"] = mark
                        else:
                            if mark < ps["peak_price"] or ps["peak_price"] == 0:
                                ps["peak_price"] = mark
                        logger.info(f"[PP] {sym} profit={profit_pct:.2f}% >= {trail_trigger}% → trailing timer START")
                    elif now - ps["trailing_ts"] >= trail_timer:
                        logger.info(f"[PP] {sym} trailing timer READY ({now - ps["trailing_ts"]:.1f}s >= {trail_timer}s) → update SL...")
                        peak = ps["peak_price"]

                        # ── Tính tp_progress: % đường entry → TP đã đi được ──
                        tp = ps.get("tp", 0.0)
                        tp_progress = 0.0
                        if tp > 0 and entry > 0:
                            total = abs(tp - entry)
                            done  = abs(peak - entry)
                            tp_progress = done / total if total > 0 else 0.0

                        # ── Xác định tier và trailing distance theo profit_pct (giống T3) ──
                        tier4_trigger = getattr(config, "PP_TIER4_TRIGGER_PCT", 2.0)
                        tier5_trigger = getattr(config, "PP_TIER5_TRIGGER_PCT", 3.0)
                        tier4_timer   = getattr(config, "PP_TIER4_TIMER_SECS",  3)
                        tier5_timer   = getattr(config, "PP_TIER5_TIMER_SECS",  3)
                        tier4_dist    = getattr(config, "PP_TIER4_TRAIL_DIST_PCT", 0.3)  / 100
                        tier5_dist    = getattr(config, "PP_TIER5_TRAIL_DIST_PCT", 0.15) / 100

                        # ── Timer T4/T5: khi profit >= threshold ──
                        if profit_pct >= tier5_trigger:
                            if ps.get("tier5_ts", 0.0) == 0.0:
                                ps["tier5_ts"] = now
                                logger.info(f"[PP] {sym} profit={profit_pct:.2f}% >= {tier5_trigger}% → T5 timer START")
                            if ps.get("tier4_ts", 0.0) == 0.0:
                                ps["tier4_ts"] = now
                        elif profit_pct >= tier4_trigger:
                            if ps.get("tier4_ts", 0.0) == 0.0:
                                ps["tier4_ts"] = now
                                logger.info(f"[PP] {sym} profit={profit_pct:.2f}% >= {tier4_trigger}% → T4 timer START")
                            ps["tier5_ts"] = 0.0  # reset T5 nếu profit giảm xuống dưới T5 trigger
                        else:
                            ps["tier4_ts"] = 0.0
                            ps["tier5_ts"] = 0.0

                        # ── Xác định target_tier dựa trên timer đủ chưa ──
                        tier5_ready = ps.get("tier5_ts", 0.0) > 0 and (now - ps["tier5_ts"]) >= tier5_timer
                        tier4_ready = ps.get("tier4_ts", 0.0) > 0 and (now - ps["tier4_ts"]) >= tier4_timer

                        if tier5_ready:
                            active_dist = tier5_dist
                            target_tier = 5
                        elif tier4_ready:
                            active_dist = tier4_dist
                            target_tier = 4
                        else:
                            active_dist = trail_dist
                            target_tier = 3

                        # active_dist luôn dùng dist của tier CAO NHẤT đã đạt
                        reached_tier = max(ps["tier"], target_tier)
                        if reached_tier >= 5:
                            active_dist = tier5_dist
                        elif reached_tier >= 4:
                            active_dist = tier4_dist

                        if is_long:
                            new_trail_sl = round(peak * (1 - active_dist), 8)
                            # Nếu SL tính từ peak cao hơn mark (giá bật ngược),
                            # dùng mark làm base + extra buffer để SL luôn dưới mark an toàn
                            if new_trail_sl >= mark * 0.9995:
                                new_trail_sl = round(mark * (1 - active_dist - 0.001), 8)
                                logger.debug(f"[PP] {sym} LONG SL từ peak quá cao, dùng mark={mark:.6f} → sl={new_trail_sl:.6f}")
                            if new_trail_sl > ps["current_sl"]:
                                # Fix 2: tránh min_change = 0 khi current_sl = 0
                                if ps["current_sl"] > 0 and ps["tier"] >= 3:
                                    # Tier 3+: check min_change tích lũy từ lần update cuối
                                    last_updated_sl = ps.get("sl_last_updated", ps["current_sl"])
                                    min_change = last_updated_sl * 0.0005
                                    accumulated_change = new_trail_sl - last_updated_sl
                                    
                                    if accumulated_change < min_change:
                                        logger.debug(f"[PP] {sym} LONG skip: accumulated {accumulated_change:.6f} < min {min_change:.6f}")
                                        # Reset trailing_ts NHƯNG chờ ngắn hơn (2s)
                                        ps["trailing_ts"] = now - (trail_timer - 2.0)
                                        continue
                                
                                # Check fail count trước khi retry
                                fail_info = _sl_fail_count.get(sym, {"count": 0, "last_fail_ts": 0})
                                if fail_info["count"] >= 3:
                                    cooldown = 60
                                    if now - fail_info["last_fail_ts"] < cooldown:
                                        logger.debug(f"[PP] {sym} LONG skip SL update: fail count {fail_info['count']}, cooldown {cooldown}s")
                                        ps["trailing_ts"] = now - (trail_timer - 2.0)
                                        continue
                                    else:
                                        _sl_fail_count[sym] = {"count": 0, "last_fail_ts": 0}
                                
                                if _update_sl(exchange, sym, side, new_trail_sl, abs(amt), pp_state=ps):
                                    prev_tier = ps["tier"]
                                    ps["tier"] = max(ps["tier"], target_tier)
                                    if ps["tier"] > prev_tier:
                                        logger.info(f"[PP] ✅ {sym} LONG tier{ps['tier']} "
                                                    f"peak={peak:.6f} sl={new_trail_sl:.6f} "
                                                    f"profit={profit_pct:.2f}% dist={active_dist*100:.2f}%")
                                        _pp_notify_tier(notifier, sym, side, ps["tier"], new_trail_sl,
                                                        entry, profit_pct, active_dist)
                                    else:
                                        logger.info(f"[PP] 📈 {sym} LONG tier{ps['tier']} UPDATE "
                                                    f"sl={new_trail_sl:.6f} profit={profit_pct:.2f}%")
                                    ps["current_sl"]  = new_trail_sl
                                    state.setdefault("_pp_last_sl", {})[sym] = {"tier": ps["tier"], "sl": ps["current_sl"], "ts": time.time()}
                                    ps["trailing_sl"] = new_trail_sl
                                    ps["sl_last_update_ts"] = now
                                    ps["sl_last_updated"] = new_trail_sl
                                    ps["trailing_ts"] = now  # Reset để chờ 3s rồi mới check tiếp
                                    _sl_fail_count.pop(sym, None)
                                else:
                                    if sym not in _sl_fail_count:
                                        _sl_fail_count[sym] = {"count": 0, "last_fail_ts": 0}
                                    _sl_fail_count[sym]["count"] += 1
                                    _sl_fail_count[sym]["last_fail_ts"] = now
                                    logger.error(f"[PP] ❌ {sym} LONG tier{ps['tier']} FAILED _update_sl (fail_count={_sl_fail_count[sym]['count']})")
                            else:
                                # new_trail_sl <= current_sl: giá đang giảm, SL không cần update
                                # Reset trailing_ts để tránh spam loop
                                ps["trailing_ts"] = now - (trail_timer - 2.0)
                        else:  # SHORT
                            new_trail_sl = round(peak * (1 + active_dist), 8)
                            
                            # Nếu SL tính từ peak thấp hơn mark (giá bật ngược),
                            # dùng mark làm base + extra buffer để SL luôn trên mark an toàn
                            if new_trail_sl <= mark * 1.0005:
                                new_trail_sl = round(mark * (1 + active_dist + 0.001), 8)
                                logger.debug(f"[PP] {sym} SHORT SL từ peak quá thấp, dùng mark={mark:.6f} → sl={new_trail_sl:.6f}")
                            
                            # FIX: Lần đầu T2→T3, FORCE update SL ngay cả khi new_trail_sl >= current_sl
                            # Vì current_sl có thể là initial SL rất xa (structure low), không phải protection SL
                            # Chỉ check direction khi ĐÃ tier>=3 (đã có trailing SL trước đó)
                            force_first_tier3 = (ps["tier"] == 2 and target_tier == 3)
                            # Chỉ force khi SL mới thực sự tốt hơn hoặc chưa có SL
                            if force_first_tier3:
                                force_first_tier3 = (new_trail_sl < ps["current_sl"] or ps["current_sl"] == 0)
                            
                            if force_first_tier3 or new_trail_sl < ps["current_sl"] or ps["current_sl"] == 0:
                                # Quyết định có check min_change không
                                skip_min_change = (ps["current_sl"] == 0 or ps["tier"] < 3)
                                
                                if not skip_min_change:
                                    # Đã tier>=3, check min_change tích lũy từ lần update cuối
                                    # Track SL lần update cuối thành công (khác current_sl khi bị skip)
                                    last_updated_sl = ps.get("sl_last_updated", ps["current_sl"])
                                    min_change = last_updated_sl * 0.0005
                                    accumulated_change = last_updated_sl - new_trail_sl
                                    
                                    if accumulated_change < min_change:
                                        logger.debug(f"[PP] {sym} SHORT skip: accumulated {accumulated_change:.6f} < min {min_change:.6f}")
                                        # Reset trailing_ts NHƯNG chờ ngắn hơn (2s) để check lại
                                        ps["trailing_ts"] = now - (trail_timer - 2.0)  # Chờ 2s thay vì 3s
                                        continue
                                
                                # Update SL
                                # Check fail count trước khi retry (tránh spam)
                                fail_info = _sl_fail_count.get(sym, {"count": 0, "last_fail_ts": 0})
                                if fail_info["count"] >= 3:
                                    cooldown = 60  # 60s cooldown sau 3 lần fail
                                    if now - fail_info["last_fail_ts"] < cooldown:
                                        logger.debug(f"[PP] {sym} SHORT skip SL update: fail count {fail_info['count']}, cooldown {cooldown}s")
                                        ps["trailing_ts"] = now - (trail_timer - 2.0)
                                        continue
                                    else:
                                        # Reset fail count sau cooldown
                                        _sl_fail_count[sym] = {"count": 0, "last_fail_ts": 0}
                                
                                update_ok = _update_sl(exchange, sym, side, new_trail_sl, abs(amt), pp_state=ps)
                                if update_ok:
                                    prev_tier = ps["tier"]
                                    ps["tier"] = max(ps["tier"], target_tier)
                                    if ps["tier"] > prev_tier:
                                        logger.info(f"[PP] ✅ {sym} SHORT tier{ps['tier']} peak={peak:.6f} sl={new_trail_sl:.6f} profit={profit_pct:.2f}% dist={active_dist*100:.2f}%")
                                        _pp_notify_tier(notifier, sym, side, ps["tier"], new_trail_sl,
                                                        entry, profit_pct, active_dist)
                                    else:
                                        logger.info(f"[PP] 📉 {sym} SHORT tier{ps['tier']} UPDATE sl={new_trail_sl:.6f} profit={profit_pct:.2f}%")
                                    ps["current_sl"]  = new_trail_sl
                                    state.setdefault("_pp_last_sl", {})[sym] = {"tier": ps["tier"], "sl": ps["current_sl"], "ts": time.time()}
                                    ps["trailing_sl"] = new_trail_sl
                                    ps["sl_last_update_ts"] = now
                                    ps["sl_last_updated"] = new_trail_sl  # Track để tích lũy change
                                    ps["trailing_ts"] = now  # Reset để chờ 3s rồi mới check tiếp
                                    # Reset fail count khi update thành công
                                    _sl_fail_count.pop(sym, None)
                                else:
                                    logger.error(f"[PP] ❌ {sym} SHORT T{ps['tier']}→T{target_tier} FAILED _update_sl")
                                    # Track fail count
                                    if sym not in _sl_fail_count:
                                        _sl_fail_count[sym] = {"count": 0, "last_fail_ts": 0}
                                    _sl_fail_count[sym]["count"] += 1
                                    _sl_fail_count[sym]["last_fail_ts"] = now
                            else:
                                # new_trail_sl >= current_sl: giá đang tăng lại (SHORT), SL không cần update
                                # Reset trailing_ts để tránh spam loop
                                ps["trailing_ts"] = now - (trail_timer - 2.0)

        except Exception as e:
            logger.error(f"[PP] ========== LOOP EXCEPTION ========== {e}", exc_info=True)

        # Log sleep before actually sleeping
        sleep_interval = getattr(config, "PP_CHECK_INTERVAL_SECS", 1)
        if loop_count <= 5:
            logger.info(f"[PP] sleeping {sleep_interval}s before next loop")
        time.sleep(sleep_interval)
    
    logger.warning(f"[PP] ========== EXITED MAIN LOOP ========== running={state.get('running')}")


def _update_sl(exchange, symbol: str, side: str, new_sl: float, qty: float,
               cancel_nearest: bool = False,
               pp_state: dict = None) -> bool:
    """
    Đặt thêm trailing/protection SL mới cho Profit Protection.

    Quy tắc bất biến:
    - SL/TP GỐC (do entry logic đặt lúc vào lệnh) KHÔNG BAO GIỜ bị cancel.
    - Chỉ cancel trailing SL do chính PP đặt lần trước (nhận biết qua
      pp_state["pp_sl_order_id"] / pp_state["pp_sl_algo_id"]).
    - Đặt SL mới TRƯỚC khi cancel cũ để không bao giờ có khoảng trống.
    """
    try:
        close_side = "SELL" if side == "LONG" else "BUY"

        # Validate SL price (tránh Binance reject -2021)
        try:
            mark_price = exchange.get_ticker_price(symbol)
            sl_distance_pct = abs(new_sl - mark_price) / mark_price * 100
            if sl_distance_pct > 10.0:
                logger.warning(f"[PP] _update_sl {symbol} SKIP: SL {new_sl:.6f} xa mark "
                                f"{mark_price:.6f} quá {sl_distance_pct:.1f}%")
                return False
            if close_side == "SELL" and new_sl >= mark_price * 0.9995:
                logger.warning(f"[PP] _update_sl {symbol} SKIP: LONG SL {new_sl:.6f} "
                                f">= mark {mark_price:.6f} → would trigger immediately")
                return False
            if close_side == "BUY" and new_sl <= mark_price * 1.0005:
                logger.warning(f"[PP] _update_sl {symbol} SKIP: SHORT SL {new_sl:.6f} "
                                f"<= mark {mark_price:.6f} → would trigger immediately")
                return False
        except Exception as exc:
            logger.debug(f"[PP] _update_sl {symbol} skip validation: {exc}")

        # ── Đặt SL mới TRƯỚC ──────────────────────────────────────────────
        result = exchange.place_stop_loss_order(symbol, close_side, qty, new_sl)

        # Ghi lại orderId của trailing SL vừa đặt để lần sau cancel đúng nó
        new_order_id  = None
        new_algo_id   = None
        if isinstance(result, dict):
            new_order_id = result.get("orderId") or result.get("clientOrderId")
            new_algo_id  = result.get("algoId")

        # ── Cancel trailing SL CŨ do PP đặt lần trước ────────────────────
        # Chỉ cancel đúng order mà PP đã ghi nhận, KHÔNG cancel SL gốc.
        if pp_state is not None:
            prev_algo_id  = pp_state.get("pp_sl_algo_id")
            prev_order_id = pp_state.get("pp_sl_order_id")

            if prev_algo_id:
                try:
                    exchange._delete("/fapi/v1/algoOrder",
                                     {"algoId": prev_algo_id, "symbol": symbol})
                    logger.debug(f"[PP] Cancelled prev PP algo SL algoId={prev_algo_id}")
                except Exception as exc:
                    logger.debug(f"[PP] Cancel prev PP algo SL failed: {exc}")
            elif prev_order_id:
                try:
                    exchange._delete("/fapi/v1/order",
                                     {"symbol": symbol, "orderId": prev_order_id})
                    logger.debug(f"[PP] Cancelled prev PP SL orderId={prev_order_id}")
                except Exception as exc:
                    logger.debug(f"[PP] Cancel prev PP SL failed: {exc}")

            # Cập nhật id mới vào pp_state để lần sau cancel đúng
            pp_state["pp_sl_algo_id"]  = new_algo_id
            pp_state["pp_sl_order_id"] = new_order_id

        return True
    except Exception as exc:
        logger.warning(f"[PP] _update_sl {symbol} failed: {exc}")
        return False


def partial_tp_monitor(exchange, notifier):
    """
    Mỗi 5s kiểm tra tất cả positions:
    - TP1: lời >= PARTIAL_TP1_PCT → đóng PARTIAL_TP1_CLOSE_PCT% vị thế
    - TP2: lời >= PARTIAL_TP2_PCT → đóng thêm PARTIAL_TP2_CLOSE_PCT%
    - Sau TP1: dời SL về breakeven (entry price)
    """
    # Track trạng thái partial TP cho từng position
    # {symbol: {"tp1_done": bool, "tp2_done": bool}}
    _partial_state: dict = {}

    time.sleep(15)  # đợi bot ổn định

    while state["running"]:
        if _bot_paused():  # bot tắt = không tự quản lý vị thế
            time.sleep(5)
            continue
        try:
            if not getattr(config, "PARTIAL_TP_ENABLED", True):
                time.sleep(10)
                continue

            tp1_pct       = getattr(config, "PARTIAL_TP1_PCT",       2.0)
            tp1_close_pct = getattr(config, "PARTIAL_TP1_CLOSE_PCT", 50.0)
            tp2_enabled   = getattr(config, "PARTIAL_TP2_ENABLED",   True)
            tp2_pct       = getattr(config, "PARTIAL_TP2_PCT",       4.0)
            tp2_close_pct = getattr(config, "PARTIAL_TP2_CLOSE_PCT", 30.0)
            move_sl_be    = getattr(config, "PARTIAL_TP_MOVE_SL_BE", True)
            apply_scan    = getattr(config, "PARTIAL_TP_APPLY_SCAN", True)
            apply_pump    = getattr(config, "PARTIAL_TP_APPLY_PUMP", True)

            with lock:
                open_pos = [p for p in state.get("open_positions", [])
                            if abs(float(p.get("positionAmt", 0))) > 0]
                pump_syms = set(state.get("pump_trade_symbols", set()))

            for pos in open_pos:
                symbol = pos["symbol"]
                amt    = float(pos.get("positionAmt", 0))
                entry  = float(pos.get("entryPrice", 0))
                if entry <= 0 or amt == 0 or _is_grid_symbol(symbol):
                    continue

                is_long  = amt > 0
                side_str = "LONG" if is_long else "SHORT"
                is_pump  = symbol in pump_syms

                # Check apply
                if is_pump and not apply_pump:
                    continue
                if not is_pump and not apply_scan:
                    continue

                # Lấy giá mark
                mark = state.get("prices", {}).get(symbol, 0)
                if mark <= 0:
                    try:
                        mark = exchange.get_ticker_price(symbol)
                    except Exception:
                        continue

                # Tính PnL %
                if is_long:
                    pnl_pct = (mark - entry) / entry * 100
                else:
                    pnl_pct = (entry - mark) / entry * 100

                position_key = (side_str, entry)
                ps = _partial_state.get(symbol)
                if not ps or ps.get("position_key") != position_key:
                    ps = {
                        "tp1_done": False,
                        "tp2_done": False,
                        "position_key": position_key,
                    }
                    _partial_state[symbol] = ps

                # ── TP1 ──────────────────────────────────────────
                if not ps["tp1_done"] and pnl_pct >= tp1_pct:
                    try:
                        with _position_close_lock(symbol):
                            # The cached snapshot can already be flat after
                            # ProfitLock/SL/TP. Never close from stale state.
                            live_amt = _get_live_position_amt(exchange, symbol)
                            if live_amt == 0:
                                logger.info(
                                    f"[PartialTP] Skip TP1 {symbol}: position already closed"
                                )
                                _partial_state.pop(symbol, None)
                                _set_local_position_amt(symbol, 0.0)
                                continue
                            if (live_amt > 0) != is_long:
                                logger.warning(
                                    f"[PartialTP] Skip TP1 {symbol}: side changed "
                                    f"cached={amt:g}, live={live_amt:g}"
                                )
                                _partial_state.pop(symbol, None)
                                _set_local_position_amt(symbol, live_amt)
                                continue

                            live_qty = abs(live_amt)
                            close_side = "SELL" if live_amt > 0 else "BUY"
                            qty_close = round(live_qty * tp1_close_pct / 100, 8)
                            try:
                                step, _, decimals, min_notional = exchange.get_qty_precision(symbol)
                                if step >= 1:
                                    qty_close = int(qty_close // step) * int(step)
                                else:
                                    qty_close = round(int(qty_close / step) * step, decimals)
                            except Exception:
                                pass

                            if qty_close <= 0 or qty_close * mark < 5.0:
                                logger.debug(f"[PartialTP] {symbol} TP1 qty too small, skip")
                                continue

                            exchange.place_market_order(
                                symbol, close_side, qty_close, reduce_only=True
                            )
                            ps["tp1_done"] = True
                            try:
                                remaining_amt = _get_live_position_amt(exchange, symbol)
                            except Exception:
                                remaining_qty = max(live_qty - qty_close, 0.0)
                                remaining_amt = remaining_qty if live_amt > 0 else -remaining_qty
                            remaining_qty = abs(remaining_amt)
                            _set_local_position_amt(symbol, remaining_amt)
                            logger.info(f"[PartialTP] ✅ TP1 {symbol} {side_str}: "
                                        f"đóng {tp1_close_pct:.0f}% ({qty_close}) @ lời {pnl_pct:.1f}%")

                            # Dời SL về breakeven cho đúng phần còn lại.
                            if move_sl_be and remaining_qty > 0:
                                be_sl = round(entry * (1.001 if is_long else 0.999), 8)
                                if _update_sl(
                                    exchange, symbol, side_str, be_sl,
                                    remaining_qty, pp_state=None,
                                ):
                                    logger.info(
                                        f"[PartialTP] SL dời về BE={be_sl:.6f} cho {symbol}"
                                    )

                        notifier.telegram.send(
                            f"💰 <b>PARTIAL TP1</b>: {symbol} {side_str}\n"
                            f"Chốt {tp1_close_pct:.0f}% vị thế @ lời {pnl_pct:.1f}%\n"
                            f"SL dời về breakeven {entry:.6f}\n"
                            f"⏰ {datetime.now().strftime('%H:%M:%S')}"
                        )
                    except Exception as e:
                        logger.error(f"[PartialTP] TP1 {symbol}: {e}")

                # ── TP2 ──────────────────────────────────────────
                elif tp2_enabled and ps["tp1_done"] and not ps["tp2_done"] and pnl_pct >= tp2_pct:
                    try:
                        with _position_close_lock(symbol):
                            live_amt = _get_live_position_amt(exchange, symbol)
                            if live_amt == 0:
                                logger.info(
                                    f"[PartialTP] Skip TP2 {symbol}: position already closed"
                                )
                                _partial_state.pop(symbol, None)
                                _set_local_position_amt(symbol, 0.0)
                                continue
                            if (live_amt > 0) != is_long:
                                logger.warning(
                                    f"[PartialTP] Skip TP2 {symbol}: side changed "
                                    f"cached={amt:g}, live={live_amt:g}"
                                )
                                _partial_state.pop(symbol, None)
                                _set_local_position_amt(symbol, live_amt)
                                continue

                            live_qty = abs(live_amt)
                            close_side = "SELL" if live_amt > 0 else "BUY"
                            qty_close2 = round(live_qty * tp2_close_pct / 100, 8)
                            try:
                                step, _, decimals, _ = exchange.get_qty_precision(symbol)
                                if step >= 1:
                                    qty_close2 = int(qty_close2 // step) * int(step)
                                else:
                                    qty_close2 = round(int(qty_close2 / step) * step, decimals)
                            except Exception:
                                pass

                            if qty_close2 <= 0 or qty_close2 * mark < 5.0:
                                logger.debug(f"[PartialTP] {symbol} TP2 qty too small, skip")
                                continue

                            exchange.place_market_order(
                                symbol, close_side, qty_close2, reduce_only=True
                            )
                            ps["tp2_done"] = True
                            try:
                                remaining_amt = _get_live_position_amt(exchange, symbol)
                            except Exception:
                                remaining_qty = max(live_qty - qty_close2, 0.0)
                                remaining_amt = remaining_qty if live_amt > 0 else -remaining_qty
                            remaining_qty = abs(remaining_amt)
                            _set_local_position_amt(symbol, remaining_amt)
                            logger.info(f"[PartialTP] ✅ TP2 {symbol} {side_str}: "
                                        f"đóng {tp2_close_pct:.0f}% @ lời {pnl_pct:.1f}%")

                        notifier.telegram.send(
                            f"💰 <b>PARTIAL TP2</b>: {symbol} {side_str}\n"
                            f"Chốt thêm {tp2_close_pct:.0f}% @ lời {pnl_pct:.1f}%\n"
                            f"⏰ {datetime.now().strftime('%H:%M:%S')}"
                        )
                    except Exception as e:
                        logger.error(f"[PartialTP] TP2 {symbol}: {e}")

            # Drop state for symbols no longer present in the latest snapshot.
            current_symbols = {p.get("symbol") for p in open_pos}
            for stale_symbol in list(_partial_state):
                if stale_symbol not in current_symbols:
                    _partial_state.pop(stale_symbol, None)

        except Exception as e:
            logger.debug(f"[PartialTP] monitor error: {e}")

        time.sleep(5)


# ============================================================
# THREAD 10: Position Advisory — mỗi 30 phút phân tích vị thế đang mở
# Gửi lời khuyên qua Telegram: giữ/đóng dựa trên xu hướng hiện tại
# ============================================================
def position_advisor(exchange, notifier):
    """
    Mỗi 30 phút:
    1. Lấy tất cả positions đang mở
    2. Phân tích xu hướng hiện tại (RSI, EMA, MTF)
    3. Gửi Telegram: coin nào nên giữ, coin nào nên đóng
    """
    from indicators import calculate_rsi, calculate_ema, calculate_atr
    from scanner import _klines_to_df

    # Đợi 5 phút sau khi bot start
    time.sleep(300)

    while state["running"]:
        try:
            # ── Check paused: không gửi phân tích khi bot pause (tránh spam) ──
            if state.get("paused", False):
                time.sleep(60)
                continue

            with lock:
                open_pos = [p for p in state.get("open_positions", [])
                           if abs(float(p.get("positionAmt", 0))) > 0]

            if not open_pos:
                time.sleep(14400)  # 4 tiếng
                continue

            advice_lines = ["📊 <b>PHÂN TÍCH VỊ THẾ (4 tiếng)</b>\n━━━━━━━━━━━━━━━━━━━━━━━\n"]

            for p in open_pos:
                sym = p["symbol"]
                amt = float(p.get("positionAmt", 0))
                entry = float(p.get("entryPrice", 0))
                side = "LONG" if amt > 0 else "SHORT"
                pnl = float(p.get("unRealizedProfit", 0))

                try:
                    # Lấy data
                    klines_15m = exchange.get_klines(sym, "15m", limit=50)
                    klines_1h = exchange.get_klines(sym, "1h", limit=50)
                    df_15m = _klines_to_df(klines_15m)
                    df_1h = _klines_to_df(klines_1h)

                    close_15m = df_15m["close"]
                    close_1h = df_1h["close"]
                    price = close_15m.iloc[-1]

                    # Indicators
                    rsi_15m = calculate_rsi(close_15m, 14).iloc[-1]
                    rsi_1h = calculate_rsi(close_1h, 14).iloc[-1]
                    ema9 = calculate_ema(close_15m, 9).iloc[-1]
                    ema21 = calculate_ema(close_15m, 21).iloc[-1]
                    ema50 = calculate_ema(close_1h, 50).iloc[-1]

                    # Phân tích xu hướng
                    bullish_signals = 0
                    bearish_signals = 0
                    reasons = []

                    # EMA trend
                    if ema9 > ema21:
                        bullish_signals += 1
                        reasons.append("EMA9>21 ↑")
                    else:
                        bearish_signals += 1
                        reasons.append("EMA9<21 ↓")

                    # Price vs EMA50
                    if price > ema50:
                        bullish_signals += 1
                        reasons.append("Trên EMA50")
                    else:
                        bearish_signals += 1
                        reasons.append("Dưới EMA50")

                    # RSI
                    if rsi_15m > 60:
                        bullish_signals += 1
                        reasons.append(f"RSI={rsi_15m:.0f}↑")
                    elif rsi_15m < 40:
                        bearish_signals += 1
                        reasons.append(f"RSI={rsi_15m:.0f}↓")
                    else:
                        reasons.append(f"RSI={rsi_15m:.0f}")

                    # RSI 1h
                    if rsi_1h > 65:
                        bullish_signals += 1
                    elif rsi_1h < 35:
                        bearish_signals += 1

                    # Quyết định
                    pnl_pct = (price - entry) / entry * 100 if side == "LONG" else (entry - price) / entry * 100
                    icon = "🟢" if side == "LONG" else "🔴"
                    pnl_icon = "📈" if pnl >= 0 else "📉"

                    if side == "LONG":
                        if bearish_signals >= 3:
                            verdict = "⚠️ NÊN ĐÓNG — xu hướng đảo chiều"
                        elif bearish_signals >= 2 and pnl > 0:
                            verdict = "💡 Chốt lời — tín hiệu yếu đi"
                        elif bullish_signals >= 3:
                            verdict = "✅ GIỮ — xu hướng tốt"
                        else:
                            verdict = "🔄 THEO DÕI — chưa rõ xu hướng"
                    else:  # SHORT
                        if bullish_signals >= 3:
                            verdict = "⚠️ NÊN ĐÓNG — xu hướng đảo chiều"
                        elif bullish_signals >= 2 and pnl > 0:
                            verdict = "💡 Chốt lời — tín hiệu yếu đi"
                        elif bearish_signals >= 3:
                            verdict = "✅ GIỮ — xu hướng tốt"
                        else:
                            verdict = "🔄 THEO DÕI — chưa rõ xu hướng"

                    name = sym.replace("USDT", "")
                    advice_lines.append(
                        f"{icon} <b>{name} {side}</b> | {pnl_icon} ${pnl:+.2f} ({pnl_pct:+.1f}%)\n"
                        f"   {' | '.join(reasons)}\n"
                        f"   👉 <b>{verdict}</b>\n"
                    )

                except Exception as e:
                    name = sym.replace("USDT", "")
                    advice_lines.append(f"❓ {name}: không phân tích được\n")

            advice_lines.append(f"\n⏰ {datetime.now().strftime('%H:%M:%S')}")
            notifier.telegram.send("\n".join(advice_lines))

        except Exception as e:
            logger.error(f"[PositionAdvisor] Error: {e}")

        time.sleep(14400)  # 4 tiếng


# ============================================================
# THREAD 11: Orphan Order Cleanup — mỗi 20 phút xóa SL/TP mồ côi
# ============================================================
def orphan_order_cleanup(exchange, notifier):
    """Every 2 minutes, remove true orphan orders except protected symbols."""
    time.sleep(60)  # Chờ 60s sau bot start rồi quét ngay

    while state["running"]:
        if _bot_paused():  # bot tắt = không tự quản lý vị thế
            time.sleep(5)
            continue
        try:
            all_pos = exchange._get("/fapi/v2/positionRisk", signed=True)
            open_syms = {p["symbol"] for p in all_pos
                        if abs(float(p.get("positionAmt", 0))) > 0}
            cancelled = []
            logger.debug(f"[OrphanCleanup] cycle done, cancelled={len(cancelled)}")

            # Algo orders — delete only the exact orphan algo order. Never use
            # symbol-wide cancellation here because it can erase manual LIMITs.
            try:
                algo_orders = exchange._get("/fapi/v1/openAlgoOrders", signed=True)
                if isinstance(algo_orders, list):
                    for o in algo_orders:
                        sym = o.get("symbol", "")
                        protected_entry = (
                            _is_protected_pending_symbol(sym)
                            and not _is_reduce_only_order(o)
                        )
                        if not sym or sym in open_syms or protected_entry:
                            continue
                        algo_id = o.get("algoId")
                        if not algo_id:
                            continue
                        try:
                            params = {"symbol": sym, "algoId": algo_id}
                            if _is_reduce_only_order(o):
                                exchange._delete("/fapi/v1/algoOrder", params)
                                was_deleted = True
                            else:
                                was_deleted = _delete_entry_order_if_unprotected(
                                    exchange, "/fapi/v1/algoOrder", params,
                                    sym, "OrphanCleanup",
                                )
                            if not was_deleted:
                                continue
                            cancelled.append(f"{sym} ({o.get('type', 'algo')})")
                            logger.info(
                                f"[OrphanCleanup] Cancelled exact algo {algo_id}: {sym}"
                            )
                        except Exception as _ae:
                            logger.warning(
                                f"[OrphanCleanup] Cancel algo {sym}/{algo_id} failed: {_ae}"
                            )
            except Exception as _algo_e:
                logger.warning(f"[OrphanCleanup] openAlgoOrders error: {_algo_e}")

            # Regular reduceOnly orders
            try:
                all_orders = exchange._get("/fapi/v1/openOrders", signed=True)
                for o in all_orders:
                    sym = o.get("symbol", "")
                    if sym and sym not in open_syms and _is_reduce_only_order(o):
                        try:
                            exchange._delete("/fapi/v1/order", {"symbol": sym, "orderId": o.get("orderId")})
                            cancelled.append(f"{sym} ({o.get('type', '')})")
                            logger.info(f"[OrphanCleanup] Cancelled SL/TP: {sym}")
                        except Exception as _e:
                            logger.debug(f"[OrphanCleanup] Cancel {sym} failed: {_e}")
            except Exception as _e:
                logger.debug(f"[OrphanCleanup] openOrders error: {_e}")

            # ── Huỷ entry LIMIT: trend đổi hoặc > 4h (chỉ khi nút bật) ──
            if state.get("auto_cancel_orphan", False):
                try:
                    all_orders = exchange._get("/fapi/v1/openOrders", signed=True)
                    for o in all_orders:
                        sym = o.get("symbol", "")
                        # Auto-liquidity entries own their refresh/cancel lifecycle.
                        if _is_auto_liq_zone_order(o):
                            continue
                        if _is_protected_pending_symbol(sym):
                            continue
                        if not (
                            sym
                            and sym not in open_syms
                            and o.get("type") == "LIMIT"
                            and not o.get("reduceOnly", False)
                        ):
                            continue
                        # Check thời gian
                        order_time_ms = int(o.get("time", 0))
                        order_age_sec = (time.time() * 1000 - order_time_ms) / 1000 if order_time_ms else 0

                        should_cancel = False
                        reason = ""

                        # Max 4h → huỷ
                        if order_age_sec > 14400:
                            should_cancel = True
                            reason = f">{order_age_sec/3600:.1f}h"
                        # > 1 tiếng → check trend (đồng bộ triết lý với scanner: AND, limit=100)
                        elif order_age_sec > 3600:
                            try:
                                from indicators import calculate_ema
                                kl_4h = exchange.get_klines(sym, "4h", limit=100)
                                df_4h = _klines_to_df(kl_4h)
                                ema9 = calculate_ema(df_4h["close"], 9).iloc[-1]
                                ema21 = calculate_ema(df_4h["close"], 21).iloc[-1]
                                price_4h = df_4h["close"].iloc[-1]
                                ema50 = calculate_ema(df_4h["close"], 50).iloc[-1]
                                order_side = o.get("side", "")
                                # AND: chỉ hủy khi trend 4h THẬT SỰ đổi (cả EMA cross VÀ giá qua EMA50)
                                # Giống điều kiện scanner dùng để vào lệnh → không hủy oan lệnh pullback
                                if order_side == "BUY" and (ema9 < ema21 and price_4h < ema50):
                                    should_cancel = True
                                    reason = "trend đổi bearish"
                                elif order_side == "SELL" and (ema9 > ema21 and price_4h > ema50):
                                    should_cancel = True
                                    reason = "trend đổi bullish"
                            except Exception:
                                pass

                        if should_cancel:
                            try:
                                was_deleted = _delete_entry_order_if_unprotected(
                                    exchange,
                                    "/fapi/v1/order",
                                    {"symbol": sym, "orderId": o.get("orderId")},
                                    sym,
                                    "OrphanCleanup",
                                )
                                if not was_deleted:
                                    continue
                                cancelled.append(f"{sym} (entry {reason})")
                                # Xóa đúng pending state của order vừa hủy.
                                with lock:
                                    psm = state.get("pending_smart_orders", {})
                                    order_key = str(o.get("orderId", ""))
                                    psm.pop(order_key, None)
                            except Exception:
                                pass
                except Exception:
                    pass

            if cancelled:
                notifier.telegram.send(
                    f"🧹 <b>DỌN LỆNH MỒ CÔI</b>\n"
                    f"Đã hủy {len(cancelled)} lệnh TP/SL không còn position:\n" +
                    "\n".join(f"• {c}" for c in cancelled) +
                    f"\n⏰ {datetime.now().strftime('%H:%M:%S')}"
                )
                logger.info(f"[OrphanCleanup] Cancelled {len(cancelled)} orphan orders")

        except Exception as e:
            logger.error(f"[OrphanCleanup] Error: {e}")

        time.sleep(120)  # 2 phút


def memory_cleanup():
    """Mỗi 30 phút: garbage collect + giới hạn trade_log + clear caches"""
    import gc
    while state["running"]:
        time.sleep(1800)  # 30 phút
        try:
            gc.collect()
            with lock:
                tlog = state.get("trade_log", [])
                if len(tlog) > 100:
                    state["trade_log"] = tlog[-100:]
                if len(state.get("candidates", [])) > 20:
                    state["candidates"] = state["candidates"][:20]
            if hasattr(scan_market, '_last_candidates'):
                scan_market._last_candidates = scan_market._last_candidates[:10]
            logger.info("[Cleanup] Memory freed, gc collected")
        except Exception:
            pass


# ============================================================
# THREAD 6b: Pending Order Review — mỗi 15 phút kiểm tra lệnh pending
# Nếu xu hướng đã đổi → hủy lệnh không còn hợp lý
# ============================================================
def pending_order_reviewer(exchange, notifier):
    """
    Mỗi 4 tiếng (nếu auto_cancel_orphan=True):
    1. Lấy tất cả pending limit orders
    2. Kiểm tra xu hướng hiện tại (EMA, RSI)
    3. Nếu lệnh LONG nhưng xu hướng BEARISH → hủy
    4. Nếu lệnh SHORT nhưng xu hướng BULLISH → hủy
    5. Nếu giá đã đi xa quá (>3%) khỏi entry → hủy

    CHÚ Ý: chỉ chạy khi state["auto_cancel_orphan"] = True
    Nếu False → giữ nguyên tất cả lệnh chờ (manual order mode)
    """
    from indicators import calculate_rsi, calculate_ema
    from scanner import _klines_to_df

    # Đợi 5 phút sau khi bot start
    time.sleep(300)

    while state["running"]:
        if _bot_paused():  # bot tắt = không tự quản lý vị thế
            time.sleep(5)
            continue
        try:
            # ── Chỉ chạy khi user bật toggle trên web ──────────
            if not state.get("auto_cancel_orphan", False):
                time.sleep(900)  # check lại sau 15 phút
                continue

            # Lấy pending orders
            all_orders = exchange._get("/fapi/v1/openOrders", signed=True)
            limit_orders = [o for o in all_orders if o.get("type") == "LIMIT"
                           and not o.get("reduceOnly", False)]

            if not limit_orders:
                time.sleep(14400)  # 4 tiếng
                continue

            cancelled = []
            for order in limit_orders:
                sym = order.get("symbol", "")
                side = order.get("side", "")
                order_price = float(order.get("price", 0))

                # This feature reprices/cancels only its own deterministic IDs.
                if _is_auto_liq_zone_order(order) or _is_managed_entry_order(order):
                    continue

                # Skip coin không bị auto cancel
                if _is_protected_pending_symbol(sym):
                    continue

                try:
                    current_price = exchange.get_ticker_price(sym)

                    # Check 1: giá đi xa quá 3%
                    dist_pct = abs(current_price - order_price) / order_price * 100
                    if dist_pct > 3:
                        was_deleted = _delete_entry_order_if_unprotected(
                            exchange,
                            "/fapi/v1/order",
                            {"symbol": sym, "orderId": order.get("orderId")},
                            sym,
                            "PendingReview",
                        )
                        if not was_deleted:
                            continue
                        with lock:
                            state.get("pending_smart_orders", {}).pop(
                                str(order.get("orderId", "")), None
                            )
                        cancelled.append(f"{sym} (giá xa {dist_pct:.1f}%)")
                        logger.info(f"[PendingReview] Cancelled {sym}: price moved {dist_pct:.1f}%")
                        continue

                    # Check 2: xu hướng ngược
                    klines = exchange.get_klines(sym, "15m", limit=50)
                    df = _klines_to_df(klines)
                    close = df["close"]
                    rsi = calculate_rsi(close, 14).iloc[-1]
                    ema9 = calculate_ema(close, 9).iloc[-1]
                    ema21 = calculate_ema(close, 21).iloc[-1]

                    should_cancel = False
                    cancel_reason = ""
                    if side == "BUY":
                        if rsi > 70 or (ema9 < ema21 and current_price < ema21):
                            should_cancel = True
                            cancel_reason = f"LONG (xu hướng bearish, RSI={rsi:.0f})"
                    else:
                        if rsi < 30 or (ema9 > ema21 and current_price > ema21):
                            should_cancel = True
                            cancel_reason = f"SHORT (xu hướng bullish, RSI={rsi:.0f})"

                    if should_cancel:
                        was_deleted = _delete_entry_order_if_unprotected(
                            exchange,
                            "/fapi/v1/order",
                            {"symbol": sym, "orderId": order.get("orderId")},
                            sym,
                            "PendingReview",
                        )
                        if not was_deleted:
                            continue
                        with lock:
                            state.get("pending_smart_orders", {}).pop(
                                str(order.get("orderId", "")), None
                            )
                        cancelled.append(f"{sym} {cancel_reason}")

                except Exception as e:
                    logger.debug(f"[PendingReview] Skip {sym}: {e}")

            if cancelled:
                notifier.telegram.send(
                    f"🔄 <b>PENDING ORDER REVIEW</b>\n"
                    f"━━━━━━━━━━━━━━━━━━━━━━━\n"
                    f"❌ Đã hủy {len(cancelled)} lệnh không còn hợp lý:\n" +
                    "\n".join(f"• {c}" for c in cancelled) +
                    f"\n⏰ {datetime.now().strftime('%H:%M:%S')}"
                )

        except Exception as e:
            logger.error(f"[PendingReview] Error: {e}")

        time.sleep(14400)  # 4 tiếng


# ============================================================
# THREAD 3: Grid Bot engine
# ============================================================
def grid_engine(exchange, notifier):
    """Chạy tất cả grid bots, check filled orders mỗi 10 giây"""
    while state["running"]:
        try:
            with lock:
                grids = dict(state.get("grids", {}))
            for sym, grid in grids.items():
                grid.check_filled()
        except Exception as e:
            logger.error(f"Grid engine: {e}")
        time.sleep(10)

# ============================================================
# MAIN
# ============================================================
if __name__ == "__main__":
    exchange = BinanceFutures(config.API_KEY, config.API_SECRET, config.USE_TESTNET)
    notifier = Notifier()

    state["_entry_submit_lock"] = _entry_capacity_lock
    # Lưu exchange/notifier vào state để Telegram commands dùng
    state["_exchange"] = exchange
    state["_notifier"] = notifier
    state["grids"]     = {}

    # Calendar infrastructure is independent of trading state['running'] so
    # dashboard data and reminders continue while the bot is PAUSED.
    from macro_calendar import MacroCalendarService
    macro_calendar = state.get("_macro_calendar")
    if macro_calendar is None:
        macro_calendar = MacroCalendarService(config, notifier)
        state["_macro_calendar"] = macro_calendar
    macro_calendar.start()  # idempotent; never duplicated by _restart_fn
    atexit.register(macro_calendar.stop)

    # User-selected auto liquidity-zone entries. The service monitors its own
    # exact client IDs even while PAUSED, but calculates/places only when RUNNING.
    from auto_liq_zone_orders import AutoLiqZoneOrderService

    def _auto_liq_recovery(symbol, source="AutoLiqZone"):
        return _recover_unprotected_position(
            exchange, notifier, symbol, source
        )

    def _auto_liq_trade(event):
        from trade_history import save_history
        event_id = str(event.get("event_id") or "")
        with lock:
            already_saved = any(
                row.get("auto_liq_event_id") == event_id
                for row in state.get("trade_log", [])
            )
            if not already_saved:
                state["trade_log"].append({
                    "time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                    "symbol": event["symbol"], "side": event["side"],
                    "entry": event.get("entry_price", 0), "sl": event.get("sl", 0),
                    "tp": event.get("tp", 0), "qty": event.get("quantity", 0),
                    "status": "OPEN", "note": "auto_liq_zone_12h",
                    "auto_liq_event_id": event_id,
                })
            snapshot = list(state["trade_log"])
        if not save_history(snapshot):
            raise RuntimeError("Auto Liq trade history was not persisted")

    auto_liq_service = AutoLiqZoneOrderService(
        config, exchange, notifier,
        entry_placer=_place_entry_order_safely,
        recovery_callback=_auto_liq_recovery,
        is_trading_enabled=lambda: bool(state.get("running")) and not bool(state.get("paused")),
        trade_callback=_auto_liq_trade,
    )
    state["_auto_liq_service"] = auto_liq_service
    auto_liq_service.start()
    atexit.register(auto_liq_service.stop)

    # Paper + explicitly confirmed REAL intraday futures monitor. REAL entries
    # still pass through the central capacity/same-symbol gate and get exchange
    # SL/TP immediately; an SL failure triggers emergency flattening.
    from intraday_paper import IntradayPaperService

    def _intraday_real_entry(signal):
        symbol = str(signal["symbol"])
        side = str(signal["side"])
        entry = float(signal["entry"])
        sl = float(signal["stop"])
        tp = float(signal["target"])
        margin = float(signal["margin_usdt"])
        requested_lev = int(signal["leverage"])
        # The user may choose 1–20x; only $10 margin × 5x has historical
        # validation, so the dashboard labels every other setting unverified.
        if not (1 <= requested_lev <= 20):
            return {"ok": False, "error": "Intraday REAL chỉ cho phép 1–20x"}
        available = float(exchange.get_account_balance() or 0)
        if available <= 0 or margin > available * 0.90:
            return {"ok": False, "error": f"Không đủ tiền: margin ${margin:.2f} > 90% khả dụng ${available:.2f}"}
        def _real_submit_guard():
            with lock:
                service = state.get("_intraday_paper_service")
                runtime_on = bool(state.get("running")) and not bool(state.get("paused"))
            try:
                real_on = bool(service and service.snapshot().get("real_enabled"))
            except Exception:
                real_on = False
            return runtime_on and real_on

        if not _real_submit_guard():
            return {"ok": False, "error": "Bot Pause hoặc REAL vừa tắt; entry bị chặn"}
        current = float(exchange.get_ticker_price(symbol) or 0)
        valid_geometry = (
            side == "LONG" and sl < current < tp
        ) or (
            side == "SHORT" and tp < current < sl
        )
        if current <= 0 or not valid_geometry:
            return {"ok": False, "error": "Giá đã rời setup trước khi submit"}
        risk = abs(current - sl)
        reward = abs(tp - current)
        if risk <= 0 or reward / risk < 1.5:
            return {"ok": False, "error": "RR theo giá submit dưới 1.5"}
        effective_lev = int(exchange.set_leverage(symbol, requested_lev) or 0)
        if effective_lev <= 0:
            return {"ok": False, "error": "Không xác nhận được leverage"}
        from qty_utils import calc_qty_precise
        qty, _ = calc_qty_precise(exchange, symbol, margin, effective_lev, current)
        requested_notional = margin * effective_lev
        actual_notional = qty * current
        if qty <= 0 or actual_notional < 5:
            return {"ok": False, "error": "Notional dưới minimum Binance"}
        if actual_notional > requested_notional * 1.05:
            return {"ok": False, "error": (
                f"Minimum quantity cần ${actual_notional:.2f}, vượt ngân sách "
                f"${requested_notional:.2f}"
            )}
        order_side = "BUY" if side == "LONG" else "SELL"
        close_side = "SELL" if side == "LONG" else "BUY"
        client_id = f"intr_{int(time.time()*1000):x}"[:36]
        placed = _place_entry_order_safely(
            exchange, symbol, order_side, qty, order_type="MARKET",
            client_order_id=client_id,
            submit_guard=_real_submit_guard,
            final_tp_price=tp,
        )
        if not placed:
            return {"ok": False, "error": "EntryGate chặn position/pending/capacity"}
        _cache_entry(symbol, side, current, qty)
        # Strategy was tested with fixed SL (range edge) / TP 2R / 2h exit.
        # Profit Protection trailing would cut winners before 2R.
        with lock:
            state.setdefault("profit_protection_excluded_symbols", set()).add(symbol)
        time.sleep(0.3)
        sl_ok = False
        for _ in range(3):
            try:
                exchange.place_stop_loss_order(symbol, close_side, qty, sl)
                sl_ok = True
                break
            except Exception:
                time.sleep(0.4)
        if not sl_ok:
            # User choice: never force-close. Keep the position, alert, and let
            # AutoSLTP (retries every 30s) and Max Loss protect it.
            try:
                notifier.telegram.send(
                    f"⚠️ <b>INTRADAY REAL {symbol} {side}: đặt SL lỗi</b>\n"
                    f"Vị thế vẫn giữ (không đóng khẩn cấp). Bot sẽ thử đặt lại SL mỗi 30s.\n"
                    f"SL dự kiến ${sl:.8g} · Entry ${current:.8g}"
                )
            except Exception:
                pass
            logger.warning("[IntradayREAL] SL failed %s, position kept open (no emergency close)", symbol)
            return {
                "ok": True, "protected": False, "critical": True,
                "exposure": True, "entry": current, "qty": qty,
                "leverage": effective_lev, "client_order_id": client_id,
                "error": "Vị thế REAL đang mở, SL chưa đặt được — bot đang thử lại",
            }
        try:
            exchange.place_take_profit_order(symbol, close_side, qty, tp)
        except Exception as exc:
            logger.warning("[IntradayREAL] TP %s failed, backup monitor will retry: %s", symbol, exc)
        _set_sltp_cooldown(symbol)
        with lock:
            _append_trade({
                "time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "symbol": symbol, "side": side, "entry": current,
                "sl": sl, "tp": tp, "qty": qty, "status": "OPEN",
                "note": "intraday_real_opening_range_retest",
            })
        notifier.telegram.send(
            f"⚡ <b>INTRADAY REAL</b> {symbol} {side}\n"
            f"Entry ${current:.8g} · SL ${sl:.8g} · TP ${tp:.8g}\n"
            f"Margin ${margin:.2f} · {effective_lev}x · Qty {qty}"
        )
        logger.info("[IntradayREAL] OPEN %s %s qty=%s entry=%.8g SL=%.8g TP=%.8g", symbol, side, qty, current, sl, tp)
        return {"ok": True, "protected": True,
                "order_id": placed.get("orderId") if isinstance(placed, dict) else None,
                "entry": current, "qty": qty, "leverage": effective_lev,
                "sl": sl, "tp": tp, "client_order_id": client_id}

    def _intraday_real_close(trade, reason):
        if _bot_paused():
            return {"ok": False, "error": "Bot đang tắt"}
        """Follow the strategy exit on Binance: flatten only OUR intraday
        position (same side, qty not larger than ours), then clean up."""
        symbol = str(trade["symbol"])
        side = str(trade["side"])
        our_qty = float(((trade.get("real") or {}).get("result") or {}).get("qty") or 0)
        try:
            position = exchange.get_position(symbol) or {}
            amount = float(position.get("positionAmt") or 0)
            same_side = (amount > 0 and side == "LONG") or (amount < 0 and side == "SHORT")
            closed_now = False
            if amount and same_side and our_qty > 0 and abs(amount) <= our_qty * 1.01 + 1e-12:
                exchange.place_market_order(
                    symbol, "SELL" if amount > 0 else "BUY", abs(amount), reduce_only=True
                )
                closed_now = True
                logger.info("[IntradayREAL] %s %s exit=%s → market close qty=%s", symbol, side, reason, abs(amount))
            elif amount:
                # Someone else's position on this symbol (or size changed): never touch.
                with lock:
                    state.get("profit_protection_excluded_symbols", set()).discard(symbol)
                return {"ok": True, "skipped": "position không phải của Intraday, không đụng"}
            _cancel_reduce_only_orders(exchange, symbol, "IntradayClose")
            _remove_entry_cache(symbol)
            with lock:
                state.get("profit_protection_excluded_symbols", set()).discard(symbol)
            return {"ok": True, "closed_now": closed_now, "reason": reason}
        except Exception as exc:
            return {"ok": False, "error": str(exc)[:200]}
    intraday_paper = IntradayPaperService(
        config, exchange, real_entry_callback=_intraday_real_entry,
        real_close_callback=_intraday_real_close,
    )
    # After a restart, keep open intraday REAL positions out of Profit Protection.
    for _sym, _t in (intraday_paper.snapshot().get("open") or {}).items():
        if ((_t or {}).get("real") or {}).get("ok"):
            with lock:
                state.setdefault("profit_protection_excluded_symbols", set()).add(_sym)
    state["_intraday_paper_service"] = intraday_paper
    intraday_paper.start()
    atexit.register(intraday_paper.stop)

    # Cross-sectional momentum is isolated from Intraday. REAL starts OFF and
    # keeps one position for exactly 8h. Profit Protection is opt-in per module;
    # a hard exchange SL and global max-loss monitor always remain active.
    from cross_sectional import CrossSectionalService
    def _cross_runtime_on():
        with lock:
            service = state.get("_cross_sectional_service")
            runtime_on = bool(state.get("running")) and not bool(state.get("paused"))
        try:
            return runtime_on and bool(service and service.snapshot().get("real_enabled"))
        except Exception:
            return False
    def _cross_real_entry(signal):
        symbol = str(signal["symbol"])
        side = str(signal["side"])
        margin = float(signal["margin_usdt"])
        leverage = int(signal["leverage"])
        if not (1 <= leverage <= 20):
            return {"ok": False, "error": "Leverage Cross-sectional phải 1–20x"}
        if not _cross_runtime_on():
            return {"ok": False, "error": "Bot Pause hoặc Cross REAL vừa tắt"}
        available = float(exchange.get_account_balance() or 0)
        if available <= 0 or margin > available * 0.25:
            return {"ok": False, "error": "Margin Cross mỗi lệnh phải <=25% available balance"}
        current = float(exchange.get_ticker_price(symbol) or 0)
        if current <= 0:
            return {"ok": False, "error": "Không lấy được giá"}
        effective = int(exchange.set_leverage(symbol, leverage) or 0)
        if effective <= 0:
            return {"ok": False, "error": "Không xác nhận được leverage"}
        from qty_utils import calc_qty_precise
        qty, _ = calc_qty_precise(exchange, symbol, margin, effective, current)
        requested = margin * effective
        actual = qty * current
        if qty <= 0 or actual < 5 or actual > requested * 1.05:
            return {"ok": False, "error": f"Quantity Binance ${actual:.2f} không khớp ngân sách ${requested:.2f}"}
        order_side = "BUY" if side == "LONG" else "SELL"
        close_side = "SELL" if side == "LONG" else "BUY"
        cid = f"cross_{int(time.time()*1000):x}"[:36]
        placed = _place_entry_order_safely(
            exchange, symbol, order_side, qty, order_type="MARKET",
            client_order_id=cid, submit_guard=_cross_runtime_on,
        )
        if not placed:
            return {"ok": False, "error": "EntryGate chặn position/pending/capacity"}
        _cache_entry(symbol, side, current, qty)
        protection = bool(signal.get("protection_enabled"))
        with lock:
            excluded = state.setdefault("profit_protection_excluded_symbols", set())
            if protection:
                excluded.discard(symbol)
            else:
                excluded.add(symbol)
        # Catastrophic stop is independent of optional profit trailing. At 20x
        # it is 4%; at lower leverage it is capped at 10%.
        stop_fraction = min(0.10, 0.80 / effective)
        stop = current * (1 - stop_fraction if side == "LONG" else 1 + stop_fraction)
        try:
            exchange.place_stop_loss_order(symbol, close_side, qty, stop)
        except Exception as exc:
            with lock:
                state.get("profit_protection_excluded_symbols", set()).discard(symbol)
            flattened = _recover_unprotected_position(exchange, notifier, symbol, "CrossSectional")
            return {"ok": False, "error": f"SL khẩn cấp lỗi; flatten={flattened}: {exc}"}
        with lock:
            _append_trade({
                "time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "symbol": symbol, "side": side, "entry": current,
                "sl": stop, "tp": 0, "qty": qty, "status": "OPEN",
                "note": "cross_sectional_8h",
            })
        try:
            notifier.telegram.send(
                f"📊 <b>CROSS REAL</b> {symbol} {side}\n"
                f"Entry ${current:.8g} · Emergency SL ${stop:.8g}\n"
                f"Margin ${margin:.2f} · {effective}x · PP {'ON' if protection else 'OFF'}"
            )
        except Exception as exc:
            # Notification failure must never turn a protected live entry into
            # real.ok=False, otherwise the service would skip its 8h close.
            logger.warning("[CrossSectional] entry notification failed: %s", exc)
        return {"ok": True, "entry": current, "qty": qty, "leverage": effective,
                "order_id": placed.get("orderId") if isinstance(placed, dict) else None,
                "emergency_sl": stop, "client_order_id": cid}
    def _cross_real_close(item):
        if _bot_paused():
            return {"ok": False, "error": "Bot đang tắt"}
        symbol = str(item["symbol"])
        try:
            position = exchange.get_position(symbol) or {}
            amount = float(position.get("positionAmt") or 0)
            if amount:
                exchange.place_market_order(
                    symbol, "SELL" if amount > 0 else "BUY", abs(amount), reduce_only=True,
                    source="strategy_time_exit", reason=str(item.get("exit_reason") or "TIME_8H"),
                )
            _cancel_reduce_only_orders(exchange, symbol, "CrossSectionalClose")
            _remove_entry_cache(symbol)
            with lock:
                state.get("profit_protection_excluded_symbols", set()).discard(symbol)
            return {"ok": True, "already_flat": not bool(amount)}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}
    cross_sectional = CrossSectionalService(
        config, exchange, entry_callback=_cross_real_entry,
        close_callback=_cross_real_close, is_trading_enabled=_cross_runtime_on,
    )
    state["_cross_sectional_service"] = cross_sectional
    _cross_saved = cross_sectional.snapshot().get("current_trade") or {}
    if (( _cross_saved.get("real") or {}).get("ok")
            and not _cross_saved.get("protection_enabled")):
        with lock:
            state.setdefault("profit_protection_excluded_symbols", set()).add(
                _cross_saved.get("symbol")
            )
    cross_sectional.start()
    # Funding-extreme fade: PAPER ONLY (theo dõi, không đặt lệnh thật).
    try:
        from funding_fade import FundingFadeService
        funding_fade = FundingFadeService(exchange)
        state["_funding_fade_service"] = funding_fade
        funding_fade.start()
        atexit.register(funding_fade.stop)
    except Exception as exc:
        logger.warning(f"[FundingFade] start failed: {exc}")
    atexit.register(cross_sectional.stop)

    # Copy Binance lead traders (public positions). Entries go through the
    # same EntryGate as every other strategy and always get an exchange SL.
    from copy_trading import CopyTradingService, HARD_MAX_LEVERAGE as _COPY_MAX_LEV

    def _copy_runtime_on():
        with lock:
            service = state.get("_copy_trading_service")
            runtime_on = bool(state.get("running")) and not bool(state.get("paused"))
        try:
            return runtime_on and bool(service and service.snapshot().get("enabled"))
        except Exception:
            return False

    def _copy_real_entry(signal):
        symbol = str(signal["symbol"])
        side = str(signal["side"])
        from exit_controls import is_tp_only
        if is_tp_only(symbol):
            return {"ok": False, "error": (
                "TP-only cần final TP; Copy Trade không cấu hình TP nên không vào lệnh"
            )}
        margin = float(signal["margin_usdt"])
        requested_lev = int(signal["leverage"])
        sl_pct = float(signal["sl_pct"]) / 100.0
        drift = float(signal.get("max_entry_drift_pct", 1.0)) / 100.0
        leader_entry = float(signal.get("leader_entry") or 0)
        if not (1 <= requested_lev <= _COPY_MAX_LEV):
            return {"ok": False, "error": f"Leverage copy tối đa {_COPY_MAX_LEV}x"}
        if not _copy_runtime_on():
            return {"ok": False, "error": "Bot Pause hoặc Copy vừa tắt"}
        available = float(exchange.get_account_balance() or 0)
        if available <= 0 or margin > available * 0.25:
            return {"ok": False, "error": "Margin copy mỗi lệnh phải <=25% available balance"}
        current = float(exchange.get_ticker_price(symbol) or 0)
        if current <= 0:
            return {"ok": False, "error": "Không lấy được giá"}
        if leader_entry > 0:
            worse = (current - leader_entry) / leader_entry if side == "LONG" else (leader_entry - current) / leader_entry
            if worse > drift:
                return {"ok": False, "error": f"Giá đã chạy {worse*100:.2f}% so với entry trader (> {drift*100:.1f}%)"}
        effective_lev = int(exchange.set_leverage(symbol, requested_lev) or 0)
        if effective_lev <= 0:
            return {"ok": False, "error": "Không xác nhận được leverage"}
        from qty_utils import calc_qty_precise
        qty, _ = calc_qty_precise(exchange, symbol, margin, effective_lev, current)
        if qty <= 0 or qty * current < 5:
            return {"ok": False, "error": "Notional dưới minimum Binance (coin giá cao cần margin lớn hơn)"}
        if effective_lev < requested_lev:
            return {"ok": False, "error": f"Binance chỉ cho {effective_lev}x với {symbol} (cài {requested_lev}x) — không vào để giữ đúng setup"}
        if qty * current > margin * effective_lev * 1.10:
            return {"ok": False, "error": f"Lệnh nhỏ nhất của {symbol} là ${qty*current:.2f}, vượt margin ${margin:.2f}×{effective_lev}x — không vào"}
        sl = current * (1 - sl_pct) if side == "LONG" else current * (1 + sl_pct)
        order_side = "BUY" if side == "LONG" else "SELL"
        close_side = "SELL" if side == "LONG" else "BUY"
        client_id = f"copy_{int(time.time()*1000):x}"[:36]
        placed = _place_entry_order_safely(
            exchange, symbol, order_side, qty, order_type="MARKET",
            client_order_id=client_id, submit_guard=_copy_runtime_on,
        )
        if not placed:
            return {"ok": False, "error": "EntryGate chặn (đã có vị thế/pending/đủ số lệnh)"}
        _cache_entry(symbol, side, current, qty)
        time.sleep(0.3)
        sl_order = None
        for _ in range(3):
            try:
                sl_order = exchange.place_stop_loss_order(symbol, close_side, qty, sl)
                break
            except Exception:
                time.sleep(0.4)
        if not _order_was_accepted(sl_order):
            if _recover_unprotected_position(exchange, notifier, symbol, "CopyTrade"):
                return {"ok": False, "error": "SL lỗi; vị thế đã được đóng khẩn cấp"}
            return {"ok": True, "protected": False, "entry": current, "qty": qty,
                    "leverage": effective_lev, "sl": sl, "client_order_id": client_id,
                    "error": "KHẨN CẤP: vị thế copy còn mở nhưng chưa có SL"}
        _set_sltp_cooldown(symbol)
        with lock:
            _append_trade({
                "time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "symbol": symbol, "side": side, "entry": current,
                "sl": sl, "tp": 0, "qty": qty, "status": "OPEN",
                "note": "copy_trade",
            })
        try:
            notifier.telegram.send(
                f"👥 <b>COPY TRADE</b> {symbol} {side}\n"
                f"Entry ${current:.8g} · SL ${sl:.8g}\n"
                f"Margin ${margin:.2f} · {effective_lev}x · Qty {qty}"
            )
        except Exception:
            pass
        logger.info("[CopyTrade] OPEN %s %s qty=%s entry=%.8g SL=%.8g", symbol, side, qty, current, sl)
        sl_ref = {}
        if isinstance(sl_order, dict):
            sl_ref = {k: sl_order.get(k) for k in ("algoId", "orderId") if sl_order.get(k)}
        return {"ok": True, "protected": True, "entry": current, "qty": qty,
                "leverage": effective_lev, "sl": sl, "client_order_id": client_id,
                "sl_order": sl_ref}

    def _copy_real_close(item):
        if _bot_paused():
            return {"ok": False, "error": "Bot đang tắt"}
        symbol = item["symbol"]
        live = exchange.get_position(symbol)
        amount = float((live or {}).get("positionAmt") or 0)
        same_side = (amount > 0 and item["side"] == "LONG") or (amount < 0 and item["side"] == "SHORT")
        if not live or amount == 0 or not same_side:
            from exit_controls import resolve_close_source
            evidence = resolve_close_source(
                exchange, symbol, int(float(item.get("opened_at") or 0) * 1000) - 5000
            )
            return {"ok": True, "already_closed": True,
                    "close_source": evidence.get("source", "unknown"),
                    "close_reason": evidence.get("reason", "Unknown exchange close")}
        qty = min(abs(amount), float(item.get("qty") or abs(amount)))
        close_side = "SELL" if amount > 0 else "BUY"
        close_source = str(item.get("_close_source") or "copy_leader_request")
        close_reason = str(item.get("_close_reason") or "Trader đã đóng")
        exchange.place_market_order(
            symbol, close_side, qty, reduce_only=True,
            source=close_source, reason=close_reason,
        )
        sl_ref = item.get("sl_order") or {}
        try:
            if sl_ref.get("algoId"):
                exchange._delete("/fapi/v1/algoOrder", {"algoId": sl_ref["algoId"], "symbol": symbol})
            elif sl_ref.get("orderId"):
                exchange._delete("/fapi/v1/order", {"symbol": symbol, "orderId": sl_ref["orderId"]})
        except Exception as exc:
            logger.info("[CopyTrade] SL cancel %s: %s (orphan cleanup will handle)", symbol, exc)
        remaining = abs(amount) - qty
        if remaining <= 0:
            _remove_entry_cache(symbol)
        _set_local_position_amt(symbol, (remaining if amount > 0 else -remaining))
        exit_price = float(exchange.get_ticker_price(symbol) or 0)
        try:
            notifier.telegram.send(f"👥 <b>COPY ĐÓNG</b> {symbol} {item['side']} · trader đã đóng · giá ${exit_price:.8g}")
        except Exception:
            pass
        logger.info("[CopyTrade] CLOSE %s %s qty=%s", symbol, item["side"], qty)
        return {"ok": True, "exit": exit_price, "close_source": close_source,
                "close_reason": close_reason}

    def _copy_realized_pnl(symbol, start_ms, end_ms):
        """Realized PnL + commission + funding for one copy window (Binance income)."""
        records = exchange._get("/fapi/v1/income", {
            "symbol": symbol, "startTime": int(start_ms), "endTime": int(end_ms), "limit": 1000,
        }, signed=True) or []
        realized = fee = 0.0
        count = 0
        for row in records:
            kind = str(row.get("incomeType", ""))
            value = float(row.get("income", 0) or 0)
            if kind == "REALIZED_PNL":
                realized += value
                count += 1
            elif kind in ("COMMISSION", "FUNDING_FEE", "INSURANCE_CLEAR"):
                fee += value
                count += 1
        return {"ok": True, "realized": realized, "fee": fee, "records": count}

    def _copy_close_source(item):
        from exit_controls import resolve_close_source
        evidence = resolve_close_source(
            exchange, item["symbol"], int(float(item.get("opened_at") or 0) * 1000) - 5000
        )
        return evidence

    copy_trading = CopyTradingService(
        config, exchange,
        open_callback=_copy_real_entry,
        close_callback=_copy_real_close,
        position_callback=exchange.get_position,
        pnl_callback=_copy_realized_pnl,
        close_source_callback=_copy_close_source,
        is_trading_enabled=lambda: bool(state.get("running")) and not bool(state.get("paused")),
    )
    state["_copy_trading_service"] = copy_trading
    copy_trading.start()
    # ── AutoPilot: bot EMA 10 coin (4h), mặc định PAPER; REAL chỉ khi người dùng bật ──
    def _ap_runtime_on():
        with lock:
            return bool(state.get("running")) and not bool(state.get("paused"))

    def _ap_enter(symbol, side, notional, lev, stop_of, tag, max_notional=None,
                  submit_guard=None):
        """Market entry LONG/SHORT + exchange SL. stop_of(fill_price) -> SL price."""
        try:
            entry_guard = submit_guard or _ap_runtime_on
            if not entry_guard():
                return {"ok": False, "error": "Bot hoặc chiến lược đang tắt"}
            if _get_live_position_amt(exchange, symbol) != 0:
                return {"ok": False, "error": "Coin đang có vị thế khác, không vào"}
            available = float(exchange.get_account_balance() or 0)
            eff = int(exchange.set_leverage(symbol, lev) or 0)
            if eff != lev:
                return {"ok": False, "error": f"Binance không cho {lev}x với {symbol} (được {eff}x)"}
            price = float(exchange.get_ticker_price(symbol) or 0)
            from qty_utils import calc_qty_precise
            qty, _ = calc_qty_precise(exchange, symbol, notional / lev, lev, price)
            actual = qty * price
            # calc_qty_precise nâng qty lên lệnh tối thiểu của sàn. Chỉ chấp nhận phần nâng
            # khi AutoPilot cho phép (max_notional = trần rủi ro của lệnh nâng).
            limit = max(notional * 1.10, float(max_notional or 0))
            if qty <= 0 or actual < 5 or actual > limit:
                return {"ok": False, "error": f"Lệnh tối thiểu của sàn ${actual:.2f} > cho phép ${limit:.2f} (vốn nhỏ)"}
            if actual / lev > available * 0.90:
                return {"ok": False, "error": f"Không đủ tiền: ký quỹ ${actual/lev:.2f} > 90% khả dụng ${available:.2f}"}
            cid = f"ap_{int(time.time()*1000):x}"[:36]
            with lock:
                state.setdefault("autopilot_pending_symbols", {})[symbol] = time.time()
            order_side, exit_side = ("BUY", "SELL") if side == "LONG" else ("SELL", "BUY")
            placed = _place_entry_order_safely(exchange, symbol, order_side, qty, order_type="MARKET",
                                               client_order_id=cid, submit_guard=entry_guard)
            if not placed:
                with lock:
                    state.get("autopilot_pending_symbols", {}).pop(symbol, None)
                return {"ok": False, "error": "EntryGate chặn (đã có vị thế/pending/đủ số lệnh)"}
            _cache_entry(symbol, side, price, qty)
            with lock:
                state.setdefault("profit_protection_excluded_symbols", set()).add(symbol)
            sl = stop_of(price)
            try:
                exchange.place_stop_loss_order(symbol, exit_side, qty, sl)
            except Exception as exc:
                flattened = _recover_unprotected_position(exchange, notifier, symbol, "AutoPilot")
                return {"ok": False, "error": f"SL lỗi, đã đóng={flattened}: {exc}"}
            with lock:
                _append_trade({"time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"), "symbol": symbol,
                               "side": side, "entry": price, "sl": sl, "tp": 0, "qty": qty,
                               "status": "OPEN", "note": tag})
            try:
                notifier.telegram.send(f"🤖 <b>AUTOPILOT REAL</b> {side} {symbol}\nEntry ${price:.6g} · SL ${sl:.6g} · {lev}x · giá trị ${qty*price:.2f}")
            except Exception:
                pass
            return {"ok": True, "qty": qty, "entry": price, "sl": sl}
        except Exception as exc:
            return {"ok": False, "error": str(exc)[:200]}

    def _ap_open(symbol, margin, lev, stop_pct):
        return _ap_enter(symbol, "LONG", margin * lev, lev, lambda px: px * (1 - stop_pct), "autopilot_ema")

    def _ap2_open(symbol, side, notional, lev, stop_price, max_notional=None):
        # SL giữ đúng khoảng cách đã tính trên giá tham chiếu, áp vào giá lúc vào lệnh
        ref = float(exchange.get_ticker_price(symbol) or 0)
        dist = abs(stop_price / ref - 1) if ref > 0 else 0.0
        if dist <= 0:
            return {"ok": False, "error": "Không lấy được giá để đặt SL"}
        sign = 1 if side == "LONG" else -1
        return _ap_enter(symbol, side, notional, lev, lambda px: px * (1 - sign * dist), "autopilot_v2",
                         max_notional=max_notional, submit_guard=_autopilot_v2_entry_enabled)

    def _ap_owned_amt(symbol, pos):
        """Lượng vị thế trên sàn nếu đúng chiều + khớp khối lượng AutoPilot, ngược lại None."""
        amt = float((exchange.get_position(symbol) or {}).get("positionAmt") or 0)
        sign = 1 if int(pos.get("side", 1)) > 0 else -1
        if amt * sign > 0 and abs(amt) <= float(pos.get("qty") or 0) * 1.01 + 1e-12:
            return amt
        return 0.0 if amt == 0 else None

    def _ap_close(symbol, pos):
        if _bot_paused():
            return {"ok": False, "error": "Bot đang tắt"}
        try:
            amt = _ap_owned_amt(symbol, pos)
            if amt is None:
                return {"ok": True, "note": "vị thế không phải của AutoPilot, không đụng"}
            if amt:
                exchange.place_market_order(
                    symbol, "SELL" if amt > 0 else "BUY", abs(amt), reduce_only=True,
                    source="autopilot_exit", reason=str(pos.get("exit_reason") or "AutoPilot strategy exit"),
                )
            _cancel_reduce_only_orders(exchange, symbol, "AutoPilotClose")
            _remove_entry_cache(symbol)
            with lock:
                state.get("profit_protection_excluded_symbols", set()).discard(symbol)
            return {"ok": True, "exit": float(exchange.get_ticker_price(symbol) or 0)}
        except Exception as exc:
            return {"ok": False, "error": str(exc)[:200]}

    def _ap_move_stop(symbol, pos, new_stop):
        if _bot_paused():
            return {"ok": False, "error": "Bot đang tắt"}
        """Trailing: thay SL trên sàn. Đặt SL mới lỗi thì đóng vị thế (không để trần)."""
        try:
            amt = _ap_owned_amt(symbol, pos)
            if not amt:
                return {"ok": False, "error": "không thấy vị thế AutoPilot trên sàn"}
            with _position_close_lock(symbol):
                _cancel_reduce_only_orders(exchange, symbol, "AutoPilotTrail")
                try:
                    exchange.place_stop_loss_order(symbol, "SELL" if amt > 0 else "BUY", abs(amt), new_stop)
                except Exception as exc:
                    flattened = _recover_unprotected_position(exchange, notifier, symbol, "AutoPilotTrail")
                    return {"ok": False, "error": f"SL mới lỗi, đã đóng={flattened}: {exc}"}
            return {"ok": True}
        except Exception as exc:
            return {"ok": False, "error": str(exc)[:200]}

    def _ap2_add(symbol, side, notional, lev, pos, new_stop):
        if _bot_paused():
            return {"ok": False, "error": "Bot đang tắt"}
        """Nhồi lệnh: vào thêm CÙNG CHIỀU trên coin AutoPilot đang giữ, rồi đặt lại SL cho cả lệnh."""
        try:
            if not _autopilot_v2_entry_enabled():
                return {"ok": False, "error": "Công tắc kiếm tiền đang tắt"}
            amt = _ap_owned_amt(symbol, pos)
            sign = 1 if side == "LONG" else -1
            if not amt or amt * sign <= 0:
                return {"ok": False, "error": "không thấy đúng vị thế AutoPilot trên sàn"}
            margin = notional / lev
            available = float(exchange.get_account_balance() or 0)
            if margin > available * 0.90:
                return {"ok": False, "error": f"Không đủ tiền: ký quỹ ${margin:.2f} > 90% khả dụng ${available:.2f}"}
            price = float(exchange.get_ticker_price(symbol) or 0)
            from qty_utils import calc_qty_precise
            qty, _ = calc_qty_precise(exchange, symbol, margin, lev, price)
            if qty <= 0 or qty * price < 5 or qty * price > notional * 1.10:
                return {"ok": False, "error": f"Khối lượng nhồi ${qty*price:.2f} không khớp ${notional:.2f}"}
            order_side, exit_side = ("BUY", "SELL") if side == "LONG" else ("SELL", "BUY")
            cid = f"apa_{int(time.time()*1000):x}"[:36]
            with lock:
                state.setdefault("autopilot_pending_symbols", {})[symbol] = time.time()
            placed = _place_entry_order_safely(exchange, symbol, order_side, qty, order_type="MARKET",
                                               client_order_id=cid, submit_guard=_autopilot_v2_entry_enabled,
                                               allow_existing_symbol=True)
            if not placed:
                return {"ok": False, "error": "EntryGate chặn lệnh nhồi"}
            with _position_close_lock(symbol):
                total = abs(float((exchange.get_position(symbol) or {}).get("positionAmt") or 0))
                _cancel_reduce_only_orders(exchange, symbol, "AutoPilotAdd")
                try:
                    exchange.place_stop_loss_order(symbol, exit_side, total, new_stop)
                except Exception as exc:
                    flattened = _recover_unprotected_position(exchange, notifier, symbol, "AutoPilotAdd")
                    return {"ok": False, "error": f"SL sau nhồi lỗi, đã đóng={flattened}: {exc}"}
            try:
                notifier.telegram.send(f"🤖 <b>AUTOPILOT REAL</b> nhồi {side} {symbol}\n+${qty*price:.2f} @ ${price:.6g} · SL cả lệnh ${new_stop:.6g}")
            except Exception:
                pass
            return {"ok": True, "qty": qty, "entry": price, "sl": new_stop}
        except Exception as exc:
            return {"ok": False, "error": str(exc)[:200]}

    try:
        from autopilot import AutoPilotService
        autopilot = AutoPilotService(exchange, open_callback=_ap_open, close_callback=_ap_close,
                                     position_fn=exchange.get_position)
        state["_autopilot_service"] = autopilot
        with lock:
            state.setdefault("profit_protection_excluded_symbols", set()).update(autopilot.owned_symbols())
        autopilot.start()
        atexit.register(autopilot.stop)
    except Exception as exc:
        logger.warning(f"[AutoPilot] start failed: {exc}")

    def _bab_share() -> float:
        svc = state.get("_autopilot_bab_service")   # single dict read, no bot lock (v2 calls this under v2._lock)
        if svc is None:
            return 0.0
        try:
            return float(svc.capital_share())
        except Exception:
            return 0.0

    # BAB is constructed and registered before autopilot_v2.start(), so v2's first run_once()
    # (called immediately by its worker) already sees the persisted BAB share.
    bab = None
    try:
        import autopilot_bab as autopilot_bab_mod
        from autopilot_bab import AutoPilotBABService

        def _bab_entry(symbol, order_side, qty, cid, allow_existing):
            return _place_entry_order_safely(exchange, symbol, order_side, qty, order_type="MARKET",
                                             client_order_id=cid, submit_guard=_ap_runtime_on,
                                             allow_existing_symbol=allow_existing)

        def _bab_capacity():
            # BAB has its own budget of 2*K slots outside the shared MAX_OPEN_POSITIONS.
            slots = 2 * autopilot_bab_mod.K
            return max(0, slots - len(_cap_exempt_symbols())), slots

        def _bab_symbols_changed(added=(), removed=()):
            with lock:
                ex = state.setdefault("profit_protection_excluded_symbols", set())
                ex.update(added)
                ex.difference_update(removed)
                own = set(state.get("bab_symbols") or ())
                own.update(added)
                own.difference_update(removed)
                state["bab_symbols"] = own       # replaced (not mutated) so lock-free readers see a stable set
            for s in removed:
                _remove_entry_cache(s)

        def _bab_trade_log(rec):
            _append_trade(rec)   # takes `lock` itself and saves history outside it

        def _bab_full_base():
            return state["_autopilot_v2_service"].full_base()   # lazy; KeyError if v2 failed -> sleeve_capital() = 0

        bab = AutoPilotBABService(
            exchange, entry_fn=_bab_entry, capacity_fn=_bab_capacity,
            position_fn=exchange.get_position, full_base_fn=_bab_full_base,
            can_trade_fn=_ap_runtime_on, close_lock_fn=_position_close_lock,
            symbols_changed_fn=_bab_symbols_changed,
            notify_fn=lambda text: notifier.telegram.send(text),
            trade_log_fn=_bab_trade_log)
        state["_autopilot_bab_service"] = bab
        with lock:
            state.setdefault("profit_protection_excluded_symbols", set()).update(bab.owned_symbols())
            state["bab_symbols"] = set(bab.owned_symbols())
    except Exception as exc:
        bab = None
        logger.warning(f"[AutoPilotBAB] init failed: {exc}")
    try:
        from autopilot_v2 import AutoPilotV2Service
        autopilot_v2 = AutoPilotV2Service(exchange, open_callback=_ap2_open, close_callback=_ap_close,
                                          move_stop_callback=_ap_move_stop, add_callback=_ap2_add,
                                          position_fn=exchange.get_position,
                                          equity_fn=exchange.get_total_equity,
                                          can_trade_fn=_ap_runtime_on,
                                          capital_share_fn=lambda: 1.0 - _bab_share(),
                                          control_lock=_entry_capacity_lock)
        state["_autopilot_v2_service"] = autopilot_v2
        with lock:
            state.setdefault("profit_protection_excluded_symbols", set()).update(autopilot_v2.owned_symbols())
        autopilot_v2.start()
        atexit.register(autopilot_v2.stop)
    except Exception as exc:
        logger.warning(f"[AutoPilotV2] start failed: {exc}")
    if bab is not None:
        try:
            bab.start()
            atexit.register(bab.stop)
        except Exception as exc:
            logger.warning(f"[AutoPilotBAB] start failed: {exc}")
    atexit.register(copy_trading.stop)

    # Neutral grid copying a Binance grid bot's range/grid count. Its symbols
    # are registered so every other monitor/cleanup leaves them alone.
    from grid_copy import GridCopyService

    def _grid_symbols_changed(symbols):
        with lock:
            state["grid_copy_symbols"] = set(symbols)

    grid_copy = GridCopyService(
        exchange, notifier=notifier, pnl_callback=_copy_realized_pnl,
        is_trading_enabled=lambda: bool(state.get("running")) and not bool(state.get("paused")),
        on_symbols_changed=_grid_symbols_changed,
        bots_provider=lambda: copy_trading.snapshot().get("bots") or [],
    )
    state["_grid_copy_service"] = grid_copy
    grid_copy.start()
    atexit.register(grid_copy.stop)

    # Fast Max Loss: Binance pushes fills (<1s) and every open position gets a
    # mark-price check each second. Same settings and close guard as the old
    # WS/REST Max Loss, which keeps running as a backup.
    from fast_max_loss import FastMaxLossGuard

    def _fast_max_loss_close(sym, amt, pnl, max_loss):
        key = f"_ml_closing_{sym}"
        with lock:
            if state.get(key):
                return None  # another Max Loss path is closing it
            state[key] = True
        try:
            with _position_close_lock(sym):
                exchange.place_market_order(sym, "SELL" if amt > 0 else "BUY", abs(amt), reduce_only=True)
            _cancel_all_orders_if_unprotected(exchange, sym, "FastMaxLoss")
            _remove_entry_cache(sym)
            logger.info(f"[FastMaxLoss] Closed {sym} pnl=${pnl:.2f} (max loss ${max_loss:.2f})")
            try:
                notifier.telegram.send(
                    f"🚨 <b>MAX LOSS CẮT LỖ</b>: {sym}\n"
                    f"💵 PnL lúc cắt: <b>${pnl:.2f}</b> (mức -${max_loss:.2f})\n"
                    f"⏰ {datetime.now().strftime('%H:%M:%S')}"
                )
            except Exception:
                pass
            return True
        except Exception as exc:
            logger.error(f"[FastMaxLoss] close {sym} failed: {exc}")
            return False
        finally:
            with lock:
                state.pop(key, None)

    fast_max_loss = FastMaxLossGuard(
        exchange, config, close_callback=_fast_max_loss_close,
        skip_symbol=lambda s: _bot_paused() or _is_grid_symbol(s),
    )
    state["_fast_max_loss"] = fast_max_loss
    if not config.USE_TESTNET:
        fast_max_loss.start()
    atexit.register(fast_max_loss.stop)

    # Telegram discipline alerts: position/account size vs equity (all sources).
    from risk_alert import RiskAlertService
    risk_alert = RiskAlertService(exchange, notifier)
    state["_risk_alert_service"] = risk_alert
    risk_alert.start()
    atexit.register(risk_alert.stop)
    # Reconcile scanner/ARMED/split ownership loaded at module import before
    # any generic cleanup can mistake an automated entry for a manual order.
    try:
        restored_managed = _reconcile_managed_entries_on_startup(exchange, notifier)
        logger.info(f"[Startup] Restored {restored_managed} active managed entries")
    except Exception as e:
        logger.critical(f"[Startup] Managed entry reconciliation failed: {e}")
        raise SystemExit(
            "Startup aborted: unresolved managed entry ownership"
        ) from e

    # Cancel/reconcile only deterministic pump-owned retest LIMITs. This runs
    # before pump_limit_orders is initialized so no old order can fill after
    # its SL/TP metadata has been discarded.
    try:
        cleaned = _cleanup_pump_limits_on_startup(exchange, notifier)
        if cleaned:
            print(f"🗑️  Reconciled {cleaned} old pump LIMIT orders", flush=True)
        else:
            logger.info("[Startup] No pump-owned LIMIT orders to clean")
    except Exception as e:
        logger.critical(f"[Startup] Unsafe pump LIMIT cleanup failure: {e}")
        raise SystemExit(
            "Startup aborted: unresolved pump LIMIT could fill without protection"
        ) from e

    # Khởi động Liquidation Tracker (websocket — tích lũy theo thời gian)
    from scanner import WATCHLIST as _wl
    liq_tracker = LiquidationTracker(
        symbols  = list(_wl),
        testnet  = config.USE_TESTNET,
        bucket_pct = getattr(config, "LIQ_BUCKET_PCT", 0.001),
    )
    liq_tracker.start()
    state["liq_tracker"] = liq_tracker

    # Khởi tạo pump state
    with lock:
        state["pump_watch_coins"]  = list(getattr(config, "PUMP_WATCH_COINS", []))
        state["pump_nhe_coins"]    = list(getattr(config, "PUMP_NHE_COINS", []))
        state["pump_signals"]      = []
        state["pump_nhe_signals"]  = []
        state["pump_alerts"]       = {}   # {symbol: {pump_pct, price, rsi, ...}}
        state["_pump_alert_cd"]    = {}   # cooldown dict cho pump alerts
        state["pump_limit_orders"] = {}   # {symbol: {entry_price, sl_price, tp1_price, qty, ts}}
        state["pump_scan_status"]  = {"scanning": False, "last_scan": "--:--", "scan_count": 0}
        state["_pump_tick"]        = 0

    # Khởi động Order Book Tracker cho pump coins
    try:
        from orderbook_detector import get_ob_tracker
        _ob_base_ws = "wss://fstream.binance.com" if not config.USE_TESTNET else "wss://stream.binancefuture.com"
        _ob = get_ob_tracker(_ob_base_ws)
        _pump_coins_init = list(getattr(config, "PUMP_WATCH_COINS", []))
        if _pump_coins_init:
            _ob.add_symbols(_pump_coins_init)
            logger.info(f"[OB] Tracker started for {_pump_coins_init}")
        print(f"✅ OrderBook Tracker started ({len(_pump_coins_init)} coins)", flush=True)
    except Exception as _e:
        print(f"⚠️ OrderBook Tracker failed: {_e}", flush=True)
        logger.warning(f"[OB] Tracker init failed: {_e}")

    # Khởi động LiqHeatmapCache (REST API — có data ngay lập tức)
    try:
        from liq_heatmap_api import LiqHeatmapCache
        print("🔄 Starting LiqHeatmapCache...", flush=True)
        liq_api_cache = LiqHeatmapCache(
            symbols  = list(_wl),
            interval = "1h",
            lookback = 24,
        )
        liq_api_cache.start()
        state["liq_api_cache"] = liq_api_cache
        print(f"✅ LiqHeatmapCache started for {len(_wl)} symbols", flush=True)
        logger.info(f"[LiqAPI] Heatmap cache started for {len(_wl)} symbols")
    except Exception as _e:
        print(f"⚠️ LiqAPI Cache start failed: {_e}", flush=True)
        logger.warning(f"[LiqAPI] Cache start failed: {_e}")
        state["liq_api_cache"] = None

    # Load lịch sử từ file (nếu có)
    from trade_history import load_history, save_history
    saved_history = load_history()
    with lock:
        state["trade_log"] = saved_history

    # Startup sync only repairs local metadata. Binance canonical ledger below
    # owns dashboard financials, so one latest OPEN row receives the approximate
    # aggregate and older same-symbol rows become SUPERSEDED (never duplicated).
    try:
        real_positions = exchange._get("/fapi/v2/positionRisk", signed=True)
        real_syms = {
            p["symbol"] for p in real_positions
            if abs(float(p.get("positionAmt", 0))) > 0
        }
        with lock:
            flat_symbols = sorted({
                t.get("symbol", "") for t in state["trade_log"]
                if t.get("status") == "OPEN"
                and t.get("symbol", "")
                and t.get("symbol", "") not in real_syms
            })

        needs_save = False
        for sym in flat_symbols:
            with lock:
                matching = [
                    t for t in state["trade_log"]
                    if t.get("symbol") == sym and t.get("status") == "OPEN"
                ]
                latest = dict(matching[-1]) if matching else None
            if latest is None:
                continue

            entry = float(latest.get("entry", 0) or 0)
            qty = float(latest.get("qty", 0) or 0)
            side = latest.get("side", "LONG")
            close_price = entry
            pnl_usd = 0.0
            try:
                from datetime import datetime as _dtp
                open_time_str = latest.get("time", "")
                open_ms = int(_dtp.strptime(open_time_str, "%Y-%m-%d %H:%M:%S").timestamp() * 1000) if open_time_str else 0
                start_ms = open_ms if open_ms > 0 else int(time.time() * 1000) - 86_400_000
                realized = exchange.get_realized_pnl(sym, start_ms)
                if realized != 0:
                    pnl_usd = realized
                elif entry > 0 and qty > 0:
                    trades = exchange._get(
                        "/fapi/v1/userTrades",
                        {"symbol": sym, "startTime": start_ms, "limit": 1000},
                        signed=True,
                    )
                    if trades:
                        close_price = float(trades[-1].get("price", entry))
                        pnl_usd = qty * (close_price - entry) if side == "LONG" else qty * (entry - close_price)
            except Exception as exc:
                logger.debug(f"[Startup] local metadata PnL {sym}: {exc}")
            pnl_pct = (
                pnl_usd / (entry * qty / config.LEVERAGE) * 100
                if entry > 0 and qty > 0 else 0.0
            )

            with lock:
                matching = [
                    t for t in state["trade_log"]
                    if t.get("symbol") == sym and t.get("status") == "OPEN"
                ]
                if not matching:
                    continue
                canonical_local = matching[-1]
                canonical_ref = canonical_local.get("time", "")
                canonical_local.update({
                    "status": "CLOSED",
                    "close": close_price,
                    "pnl_usdt": round(pnl_usd, 2),
                    "pnl_pct": round(pnl_pct, 2),
                    "note": "closed_startup_sync",
                })
                for older in matching[:-1]:
                    older.update({
                        "status": "SUPERSEDED",
                        "superseded_by": canonical_ref,
                        "superseded_reason": "symbol_flat_startup_sync",
                    })
                needs_save = True
            logger.info(
                f"[Startup] Local sync {sym}: one CLOSED, {max(0, len(matching)-1)} SUPERSEDED, pnl=${pnl_usd:+.2f}"
            )

        if needs_save:
            with lock:
                history_snapshot = list(state["trade_log"])
            save_history(history_snapshot)
            logger.info("[Startup] Saved non-duplicating local history sync")
    except Exception as _se:
        logger.warning(f"[Startup] Sync positions failed: {_se}")
    # Nếu muốn bật lại, uncomment block bên dưới
    """
    try:
        from datetime import timedelta
        import time as _time
        end_time = int(_time.time() * 1000)
        start_time = end_time - 7 * 24 * 60 * 60 * 1000
        all_trades = exchange._get("/fapi/v1/userTrades", {
            "startTime": start_time,
            "endTime": end_time,
            "limit": 500
        }, signed=True)

        from collections import defaultdict
        order_groups = defaultdict(list)
        for t in all_trades:
            order_groups[t["orderId"]].append(t)

        synced = []
        for order_id, trades in order_groups.items():
            sym   = trades[0]["symbol"]
            side  = trades[0]["side"]
            qty   = sum(float(t["qty"]) for t in trades)
            price = sum(float(t["price"]) * float(t["qty"]) for t in trades) / qty
            pnl   = sum(float(t.get("realizedPnl", 0)) for t in trades)
            ts    = datetime.fromtimestamp(trades[0]["time"] / 1000).strftime("%Y-%m-%d %H:%M:%S")

            if pnl != 0:
                synced.append({
                    "time":      ts,
                    "symbol":    sym,
                    "side":      "LONG" if side == "BUY" else "SHORT",
                    "entry":     price,
                    "close":     price,
                    "qty":       qty,
                    "pnl_usdt":  round(pnl, 2),
                    "pnl_pct":   round(pnl / (price * qty) * 100, 2),
                    "status":    "CLOSED",
                    "source":    "binance_sync"
                })

        if synced:
            existing_times = {t["time"] for t in saved_history}
            new_trades = [t for t in synced if t["time"] not in existing_times]
            with lock:
                state["trade_log"] = saved_history + new_trades
            save_history(state["trade_log"])
            logger.info(f"Synced {len(new_trades)} trades from Binance history")
            notifier.telegram.send(f"🔄 Đã sync {len(new_trades)} lệnh từ Binance history")

    except Exception as e:
        logger.warning(f"Binance history sync failed: {e}")
    """

    # Sync positions đang mở từ Binance khi khởi động
    try:
        all_pos = exchange._get("/fapi/v2/positionRisk", signed=True)
        open_pos = [p for p in all_pos if abs(float(p.get("positionAmt", 0))) > 0]
        if open_pos and len(open_pos) == 1:
            # Nếu chỉ có 1 position → restore vào state
            p = open_pos[0]
            amt   = float(p["positionAmt"])
            entry = float(p["entryPrice"])
            sym   = p["symbol"]
            side  = "LONG" if amt > 0 else "SHORT"
            # Tính lại SL/TP từ entry
            sl = entry * (1 - config.STOP_LOSS_PCT) if side == "LONG" else entry * (1 + config.STOP_LOSS_PCT)
            tp = entry * (1 + config.STOP_LOSS_PCT * 2) if side == "LONG" else entry * (1 - config.STOP_LOSS_PCT * 2)
            with lock:
                state["position"]   = side
                state["symbol"]     = sym
                state["entry"]      = entry
                state["sl"]         = sl
                state["tp"]         = tp
                state["qty"]        = abs(amt)
                state["trail_ext"]  = entry
            logger.info(f"Restored position: {side} {sym} entry={entry} SL={sl:.4f} TP={tp:.4f}")
            notifier.telegram.send(f"🔄 Restored {side} {sym} @ ${entry:.4f}\n🛑 SL: ${sl:.4f}\n🎯 TP: ${tp:.4f}")
    except Exception as e:
        logger.warning(f"Position restore failed: {e}")

    t0 = threading.Thread(target=dashboard_updater, daemon=True)
    t0.start()

    # Web Dashboard — mở http://localhost:5555
    try:
        from web_dashboard import start_web_dashboard
        WEB_PORT = getattr(config, "WEB_DASHBOARD_PORT", 5555)
        start_web_dashboard(state, lock, config, port=WEB_PORT, exchange=exchange)
        print(f"🌐 Web Dashboard: http://localhost:{WEB_PORT}")
    except Exception as e:
        logger.warning(f"Web dashboard disabled: {e}")

    def _start_worker_threads(announce=True):
        """Start each process-lifetime worker once; safe to call repeatedly."""

        _registry = state.setdefault("_worker_threads", {})

        def _ensure(name, target, args=()):
            """Tạo thread nếu chưa có hoặc đã chết."""
            old = _registry.get(name)
            if old is not None and old.is_alive():
                return  # còn sống → không tạo trùng
            th = threading.Thread(target=target, args=args, daemon=True)
            th.start()
            _registry[name] = th

        _ensure("price_updater",   price_updater,   (exchange,))
        _ensure("price_ws",        price_ws_streamer)
        _ensure("monitor",         monitor_engine,  (exchange, notifier))
        _ensure("scan",            scan_engine,     (exchange, notifier))
        _ensure("grid",            grid_engine,     (exchange, notifier))
        _ensure("pump",            pump_scan_engine,(exchange, notifier))
        _ensure("liq",             liq_engine,      (exchange, notifier, liq_tracker))
        _ensure("limit_monitor",   limit_order_monitor,(exchange, notifier))
        _ensure("pending_review",  pending_order_reviewer,(exchange, notifier))
        _ensure("position_advisor",position_advisor,(exchange, notifier))
        _ensure("orphan_cleanup",  orphan_order_cleanup,(exchange, notifier))
        _ensure("trailing",        trailing_profit_lock,(exchange, notifier))
        _ensure("profit_lock",     auto_profit_lock,(exchange, notifier))
        _ensure("mfe_scan",        mfe_scan_monitor,(exchange, notifier))
        _ensure("partial_tp",      partial_tp_monitor,(exchange, notifier))
        _ensure("profit_protect",  profit_protection_monitor,(exchange, notifier))

        # Restart Telegram command handler (tạo mới nếu đã chết)
        try:
            from telegram_commands import TelegramCommandHandler
            from notifier import NOTIFICATION_CONFIG
            _cmd = TelegramCommandHandler(
                bot_token=NOTIFICATION_CONFIG["telegram"]["bot_token"],
                chat_id=NOTIFICATION_CONFIG["telegram"]["chat_id"],
                state=state, state_lock=lock,
                watchlist=WATCHLIST, config=config
            )
            _tg = _registry.get("telegram")
            if _tg is None or not _tg.is_alive():
                th = threading.Thread(target=_cmd.run, daemon=True)
                th.start()
                _registry["telegram"] = th
        except Exception as _e:
            logger.warning(f"[Start] Telegram restart failed: {_e}")

        logger.info("✅ All worker threads started/verified")
        if announce:
            notifier.telegram.send("▶️ <b>Bot worker threads đã được kiểm tra</b>")

    # Đăng ký restart callback cho web dashboard
    with lock:
        state["_restart_fn"] = _start_worker_threads

    # ═══════════════════════════════════════════════════════════════
    # CRITICAL: Set running=True BEFORE starting ANY threads!
    # Many threads check while state["running"]: in their main loop
    # ═══════════════════════════════════════════════════════════════
    with lock:
        state["running"] = True
        state["paused"] = True
    logger.info("=== Bot khởi động PAUSED; protection workers remain active ===")
    print("🛑 Bot PAUSED on startup - click Start Bot from web dashboard", flush=True)

    trade_engine(exchange, notifier)  # gửi noti startup "BOT STARTED"
    print("✅ trade_engine done", flush=True)
    _start_worker_threads(announce=False)

    # Every worker now runs for the process lifetime. Trading producers observe
    # state['paused']; protection and reconciliation continue while paused.

    # AI Analyzer thread — chạy TradingAgents mỗi 4h
    def ai_analyzer_loop():
        import time as _t
        AI_INTERVAL = getattr(config, "AI_ANALYSIS_INTERVAL_HOURS", 4) * 3600
        # Chờ 5s sau khi bot start để ổn định (không block Telegram)
        _t.sleep(5)
        while state["running"]:
            try:
                from ai_analyzer import analyze_all
                from scanner import WATCHLIST as _wl
                logger.info("[AI Analyzer] Starting analysis...")
                with lock:
                    state["ai_analyzing"] = True
                results = analyze_all(list(_wl))
                with lock:
                    state["ai_analyzing"] = False
                    state["ai_last_run"] = datetime.now().strftime("%H:%M")
                # Notify — chỉ log, không gửi Telegram
                logger.info(f"[AI Analyzer] Done: {results}")
            except Exception as e:
                logger.error(f"[AI Analyzer] Error: {e}")
                with lock:
                    state["ai_analyzing"] = False
            _t.sleep(AI_INTERVAL)

    # AI Analyzer thread — chạy LLM (Groq/Gemini/DeepSeek) mỗi 12h
    def ai_analyzer_loop():
        import time as _t
        AI_INTERVAL = 12 * 3600  # 12 tiếng/lần
        _t.sleep(30)  # chờ bot ổn định
        while state["running"]:
            try:
                from ai_analyzer import analyze_all
                import config as _cfg
                coins = list(getattr(_cfg, "FIXED_COINS", []))[:8]  # top 8 coin
                logger.info(f"[AI Analyzer] Starting LLM analysis for {coins}...")
                with lock:
                    state["ai_analyzing"] = True
                results = analyze_all(coins)
                with lock:
                    state["ai_analyzing"] = False
                    state["ai_last_run"] = datetime.now().strftime("%H:%M")
                logger.info(f"[AI Analyzer] Done: { {s: r['bias'] for s,r in results.items()} }")
            except Exception as e:
                logger.error(f"[AI Analyzer] Error: {e}")
                with lock:
                    state["ai_analyzing"] = False
            _t.sleep(AI_INTERVAL)

    # AI Analyzer thread — tắt, dùng dashboard TradingAgents để chạy tay
    # if getattr(config, "AI_AUTO_ANALYSIS", True):
    #     t6 = threading.Thread(target=ai_analyzer_loop, daemon=True)
    #     t6.start()

    # Sync watchlist từ file khi startup (telegram thread sẽ tạo khi bấm Start Bot)
    try:
        from telegram_commands import TelegramCommandHandler
        from notifier import NOTIFICATION_CONFIG
        _cmd_init = TelegramCommandHandler(
            bot_token=NOTIFICATION_CONFIG["telegram"]["bot_token"],
            chat_id=NOTIFICATION_CONFIG["telegram"]["chat_id"],
            state=state, state_lock=lock,
            watchlist=WATCHLIST, config=config
        )
        if _cmd_init.watchlist:
            with lock:
                state["_watchlist"] = list(_cmd_init.watchlist)
            import scanner as _scanner_mod
            _scanner_mod.WATCHLIST[:] = _cmd_init.watchlist
        # Auto-start Telegram thread ngay khi bot khởi động
        _tg_th = threading.Thread(target=_cmd_init.run, daemon=True, name="telegram-cmd")
        _tg_th.start()
        with lock:
            state.setdefault("_thread_registry", {})["telegram"] = _tg_th
        logger.info("Telegram command thread started on boot")
    except Exception as e:
        logger.warning(f"Telegram init failed: {e}")

    # Grid auto-start TẮT — gây spam notification + lỗi 400 trên testnet
    # Muốn bật: dùng Telegram /grid hoặc uncomment bên dưới
    # GRID_COINS = ["BTCUSDT", "ETHUSDT", "SOLUSDT", "XRPUSDT", "BNBUSDT"]
    # for sym in GRID_COINS:
    #     try:
    #         price = exchange.get_ticker_price(sym)
    #         lower = round(price * 0.98, 4)
    #         upper = round(price * 1.02, 4)
    #         from grid_strategy import GridBot
    #         g = GridBot(sym, lower, upper, 10, 10, exchange, notifier)
    #         g.setup(price)
    #         state["grids"][sym] = g
    #     except Exception as e:
    #         logger.warning(f"Auto grid {sym} skipped: {e}")

    try:
        logger.info("=== Main loop started ===")
        while True: time.sleep(1)
    except KeyboardInterrupt:
        logger.info("KeyboardInterrupt received")
        state["_clean_exit"] = True
    except SystemExit as e:
        logger.error(f"SystemExit received: {e}")
    except Exception as e:
        logger.error(f"Main loop crashed: {e}", exc_info=True)
    finally:
        state["running"] = False
        try: clear()
        except: pass
        print("⛔ Bot dừng.")
        # Dừng liq tracker
        try: liq_tracker.stop()
        except: pass

        # Generate & send daily report
        try:
            from report_generator import generate_and_send
            from notifier import NOTIFICATION_CONFIG
            with lock:
                tlog = list(state["trade_log"])
                bal  = state["balance"]
                opos = list(state.get("open_positions", []))
                spos = dict(state.get("split_positions", {}))
            report_path = generate_and_send(
                trade_log       = tlog,
                balance         = bal,
                open_positions  = opos,
                split_positions = spos,
                bot_token       = NOTIFICATION_CONFIG["telegram"]["bot_token"],
                chat_id         = NOTIFICATION_CONFIG["telegram"]["chat_id"],
            )
            print(f"📊 Report saved: {report_path}")
        except Exception as e:
            print(f"⚠️ Report failed: {e}")
        # Dừng tất cả grids (silent)
        for sym, g in state.get("grids", {}).items():
            try:
                g.stop()
            except: pass
        # KHÔNG đóng position khi dừng bot — lệnh vẫn giữ trên Binance
        print("💡 Lệnh đang mở vẫn giữ trên Binance (SL/TP đã đặt sẵn)")

        # Nếu tắt chủ động (Telegram /stop hoặc Ctrl+C) → exit 0 → run_bot.bat không restart
        if state.get("_clean_exit") or isinstance(locals().get("e_main"), KeyboardInterrupt):
            sys.exit(0)
        # Nếu crash → exit 1 → run_bot.bat tự restart
