# ============================================================
# BINANCE FUTURES API WRAPPER
# ============================================================
import logging
import threading
import time
from typing import Optional
import requests
import hmac
import hashlib
from urllib.parse import urlencode

logger = logging.getLogger(__name__)


class BinanceFutures:
    def __init__(self, api_key: str, api_secret: str, testnet: bool = True):
        self.api_key = api_key
        self.api_secret = api_secret
        if testnet:
            self.base_url = "https://testnet.binancefuture.com"
        else:
            import config as _cfg
            self.base_url = getattr(_cfg, "LIVE_BASE_URL", "https://fapi.binance.com")
        self.session = requests.Session()
        self.session.headers.update({
            "X-MBX-APIKEY": self.api_key,
            "Content-Type": "application/json"
        })
        self._tick_cache: dict = {}   # symbol -> tick size (float), load 1 lần từ exchangeInfo

    def _sign(self, params: dict) -> dict:
        """Ký request với HMAC SHA256"""
        params["timestamp"] = int(time.time() * 1000)
        query_string = urlencode(params)
        signature = hmac.new(
            self.api_secret.encode("utf-8"),
            query_string.encode("utf-8"),
            hashlib.sha256
        ).hexdigest()
        params["signature"] = signature
        return params

    # Binance weight limits are per IP, so every thread/instance shares one
    # cooldown. Without it each thread keeps hitting the API during a 429 and
    # Binance escalates to a 418 IP ban.
    _rl_lock = threading.Lock()
    _rl_until = 0.0
    RL_MAX_PREWAIT = 120.0
    # Last X-MBX-USED-WEIGHT-1M seen on any response (IP-wide).
    used_weight_1m = 0
    used_weight_at = 0.0

    @classmethod
    def _rate_limit_wait(cls):
        with cls._rl_lock:
            wait = cls._rl_until - time.time()
        if wait > 0:
            time.sleep(min(wait, cls.RL_MAX_PREWAIT))

    @classmethod
    def _note_rate_limit(cls, resp, attempt: int) -> float:
        wait = min(60, 15 * (attempt + 1))
        try:
            header = float((resp.headers or {}).get("Retry-After") or 0) if resp is not None else 0.0
        except (TypeError, ValueError):
            header = 0.0
        wait = max(wait, header)
        with cls._rl_lock:
            cls._rl_until = max(cls._rl_until, time.time() + wait)
        return wait

    def _request(self, method: str, url: str, label: str, params: dict,
                 signed: bool, retries: int):
        """Shared request loop. Signed params are re-signed on every attempt
        so a retry after a rate-limit sleep does not fail with a stale
        timestamp (-1021 / 400 Bad Request)."""
        params = params or {}
        for attempt in range(retries):
            self._rate_limit_wait()
            req_params = self._sign(dict(params)) if signed else params
            try:
                resp = self.session.request(method, url, params=req_params, timeout=10)
                try:
                    weight = (resp.headers or {}).get("X-MBX-USED-WEIGHT-1M")
                    if weight is not None:
                        BinanceFutures.used_weight_1m = int(weight)
                        BinanceFutures.used_weight_at = time.time()
                except (TypeError, ValueError, AttributeError):
                    pass
                if resp.status_code in (418, 429):
                    wait = self._note_rate_limit(resp, attempt)
                    logger.warning(f"Rate limited{label} ({resp.status_code}), waiting {wait:.0f}s...")
                    continue
                if method != "GET" and resp.status_code != 200:
                    logger.error(f"{method} {url} failed ({resp.status_code}): {resp.text[:300]}")
                resp.raise_for_status()
                return resp.json()
            except requests.RequestException as e:
                # Use the real HTTP status. str(e) contains the signed URL, whose
                # hex signature/timestamp often contains "418"/"429" by chance and
                # used to trigger a fake global rate-limit pause for every caller.
                err_resp = getattr(e, "response", None)
                status = getattr(err_resp, "status_code", None)
                if status in (418, 429):
                    wait = self._note_rate_limit(err_resp, attempt)
                    logger.warning(f"Rate limited{label} ({status}), waiting {wait:.0f}s...")
                    continue
                logger.error(f"{method} {url} failed (attempt {attempt+1}/{retries}): {e}")
                # 4xx (bad params, order does not exist, margin insufficient...)
                # gives the same answer on retry; only timestamp errors are retried.
                body = (getattr(err_resp, "text", "") or "").replace(" ", "")
                if status is not None and 400 <= status < 500 and '"code":-1021' not in body:
                    raise
                if attempt < retries - 1:
                    time.sleep(2 ** attempt)
                else:
                    raise
        return None

    def _get(self, endpoint: str, params: dict = None, signed: bool = False, retries: int = 3):
        return self._request("GET", f"{self.base_url}{endpoint}", "", params, signed, retries)

    def _post(self, endpoint: str, params: dict = None, retries: int = 3):
        return self._request("POST", f"{self.base_url}{endpoint}", " POST", params, True, retries)

    def _post_url(self, url: str, params: dict = None, retries: int = 3):
        """POST to absolute URL (for Portfolio Margin papi.binance.com)"""
        return self._request("POST", url, " POST_URL", params, True, retries)

    def _delete(self, endpoint: str, params: dict = None, retries: int = 3):
        return self._request("DELETE", f"{self.base_url}{endpoint}", " DELETE", params, True, retries)

    # ---- Market Data ----

    def get_klines(self, symbol: str, interval: str, limit: int = 200) -> list:
        """Lấy candlestick data"""
        data = self._get("/fapi/v1/klines", {
            "symbol": symbol,
            "interval": interval,
            "limit": limit
        })
        return data

    def get_ticker_price(self, symbol: str) -> float:
        """Lấy giá hiện tại"""
        data = self._get("/fapi/v1/ticker/price", {"symbol": symbol})
        return float(data["price"])

    def get_mark_price(self, symbol: str) -> float:
        """Lấy mark price (dùng cho futures)"""
        data = self._get("/fapi/v1/premiumIndex", {"symbol": symbol})
        return float(data["markPrice"])

    # ---- Account ----

    def get_qty_precision(self, symbol: str) -> tuple:
        """Lấy stepSize và maxQty từ Binance API cho từng coin"""
        try:
            info = self._get("/fapi/v1/exchangeInfo")
            for s in info.get("symbols", []):
                if s["symbol"] == symbol:
                    step = 1.0
                    max_q = 10000.0
                    decimals = 0
                    min_notional = 5.0
                    for f in s.get("filters", []):
                        # LOT_SIZE: stepSize cho tất cả order types
                        if f["filterType"] == "LOT_SIZE":
                            step = float(f.get("stepSize", 1))
                            max_q = float(f.get("maxQty", 10000))
                            if step >= 1:
                                decimals = 0
                            else:
                                decimals = len(str(step).rstrip('0').split('.')[-1])
                        # MARKET_LOT_SIZE: giới hạn riêng cho market order — ưu tiên hơn
                        elif f["filterType"] == "MARKET_LOT_SIZE":
                            market_max = float(f.get("maxQty", 0))
                            if market_max > 0:
                                max_q = min(max_q, market_max)
                        # MIN_NOTIONAL: giá trị tối thiểu của lệnh
                        elif f["filterType"] == "MIN_NOTIONAL":
                            min_notional = float(f.get("notional", 5.0))
                    return step, max_q, decimals, min_notional
        except Exception:
            pass
        return 1.0, 10000.0, 0, 5.0  # fallback

    def get_account_balance(self) -> float:
        """Lấy số dư USDT available"""
        data = self._get("/fapi/v2/balance", signed=True)
        for asset in data:
            if asset["asset"] == "USDT":
                return float(asset["availableBalance"])
        return 0.0

    def get_total_equity(self) -> float:
        """Lấy Margin Balance từ Futures account
        = totalMarginBalance = walletBalance + unrealizedPnL
        Khớp với 'Số dư ký quỹ' hiển thị trên Binance Futures app"""
        try:
            data = self._get("/fapi/v2/account", signed=True)
            margin_bal = float(data.get("totalMarginBalance", 0))
            return margin_bal if margin_bal > 0 else self.get_account_balance()
        except Exception:
            return self.get_account_balance()

    def get_position(self, symbol: str) -> Optional[dict]:
        """Lấy thông tin position hiện tại"""
        data = self._get("/fapi/v2/positionRisk", {"symbol": symbol}, signed=True)
        for pos in data:
            if pos["symbol"] == symbol and float(pos["positionAmt"]) != 0:
                return pos
        return None

    def get_open_orders(self, symbol: str) -> list:
        """Lấy danh sách lệnh đang mở"""
        return self._get("/fapi/v1/openOrders", {"symbol": symbol}, signed=True)

    # ---- Trading ----

    def set_leverage(self, symbol: str, leverage: int):
        """Set đòn bẩy — tự động giảm nếu coin không hỗ trợ leverage yêu cầu.
        Returns: int — leverage thực tế được set."""
        try:
            result = self._post("/fapi/v1/leverage", {
                "symbol": symbol,
                "leverage": leverage
            })
            logger.info(f"Leverage set to {leverage}x for {symbol}")
            return int(result.get("leverage", leverage)) if isinstance(result, dict) else leverage
        except Exception as e:
            # Nếu leverage không hợp lệ → thử giảm dần
            err_str = str(e).lower()
            if "-4028" in str(e) or "not valid" in err_str or "400" in str(e) or "bad request" in err_str or "invalid" in err_str:
                for try_lev in [10, 7, 5, 3, 2, 1]:
                    if try_lev >= leverage:
                        continue
                    try:
                        result = self._post("/fapi/v1/leverage", {
                            "symbol": symbol,
                            "leverage": try_lev
                        })
                        logger.info(f"Leverage fallback to {try_lev}x for {symbol} (requested {leverage}x)")
                        return try_lev
                    except Exception:
                        continue
            # Nếu vẫn fail → set 1x và log warning
            try:
                result = self._post("/fapi/v1/leverage", {"symbol": symbol, "leverage": 1})
                logger.warning(f"Leverage forced to 1x for {symbol}")
                return 1
            except Exception:
                pass
            logger.error(f"set_leverage {symbol} failed completely: {e}")
            return 1  # default 1x nếu tất cả fail

    def set_margin_type(self, symbol: str, margin_type: str = "ISOLATED"):
        """Set margin type: ISOLATED hoặc CROSSED"""
        try:
            result = self._post("/fapi/v1/marginType", {
                "symbol": symbol,
                "marginType": margin_type
            })
            logger.info(f"Margin type set to {margin_type} for {symbol}")
            return result
        except Exception as e:
            # Binance trả lỗi nếu margin type đã được set rồi hoặc Demo không support
            err_str = str(e)
            if "No need to change margin type" in err_str or "400" in err_str:
                logger.debug(f"Margin type skipped: {e}")
            else:
                raise

    def place_market_order(self, symbol: str, side: str, quantity: float,
                           reduce_only: bool = False,
                           client_order_id: str = "", *,
                           source: str = "strategy_exit", reason: str = "") -> dict:
        """
        Đặt lệnh market.

        Args:
            side: ``BUY`` hoặc ``SELL``.
            reduce_only: Bắt buộc lệnh chỉ được giảm/đóng vị thế hiện tại.
                Dùng ``True`` cho mọi close path để dữ liệu quantity cũ không
                thể vô tình đảo SHORT thành LONG (hoặc ngược lại).
        """
        from contextlib import nullcontext
        from exit_controls import (
            make_client_id, register_accepted_exit, require_authorized_exit,
            symbol_close_lock,
        )
        policy_lock = symbol_close_lock(symbol) if reduce_only else nullcontext()
        with policy_lock:
            if reduce_only:
                require_authorized_exit(symbol, source)
                if not client_order_id:
                    client_order_id = make_client_id(source)
            # Convert to int if whole number (Binance rejects "113295.0" for some coins)
            if quantity == int(quantity):
                quantity = int(quantity)
            params = {
                "symbol": symbol,
                "side": side,
                "type": "MARKET",
                "quantity": quantity,
            }
            if reduce_only:
                params["reduceOnly"] = "true"
            if client_order_id:
                params["newClientOrderId"] = client_order_id
            result = self._post("/fapi/v1/order", params)
            if reduce_only:
                register_accepted_exit(
                    symbol, source, result, reason=reason, client_id=client_order_id
                )
            tag = " reduce-only" if reduce_only else ""
            logger.info(f"Market{tag} order placed: {side} {quantity} {symbol} @ market")
            return result

    def _round_price(self, price: float, symbol: str = "", *, round_up: bool = False) -> float:
        """Round to the symbol tick; ``round_up`` is safe for SELL maker orders."""
        import math

        tick = self._tick_cache.get(symbol) if symbol else None
        if tick is None and symbol:
            try:
                info = self._get("/fapi/v1/exchangeInfo", signed=False)
                for item in info.get("symbols", []):
                    for price_filter in item.get("filters", []):
                        if price_filter.get("filterType") == "PRICE_FILTER":
                            tick_size = float(price_filter.get("tickSize", 0))
                            if tick_size > 0:
                                self._tick_cache[item["symbol"]] = tick_size
                tick = self._tick_cache.get(symbol)
            except Exception:
                tick = None

        if not tick or tick <= 0:
            if price >= 10000:
                decimals = 1
            elif price >= 10:
                decimals = 2
            elif price >= 1:
                decimals = 3
            elif price >= 0.1:
                decimals = 4
            elif price >= 0.01:
                decimals = 5
            else:
                decimals = 6
            tick = 10 ** -decimals
        else:
            decimals = max(0, -int(math.floor(math.log10(tick))))

        units = price / tick
        rounded_units = math.ceil(units - 1e-12) if round_up else round(units)
        return round(rounded_units * tick, decimals)

    def place_limit_order(self, symbol: str, side: str, quantity: float,
                          price: float, *, post_only: bool = False,
                          client_order_id: str = "") -> dict:
        """Place a LIMIT, optionally as a Binance Futures post-only GTX order.

        Post-only SELLs are rounded upward and checked against a fresh best bid
        immediately before submission. Binance GTX is the final race-safe guard:
        a quote move that would make the order marketable causes rejection.
        """
        if quantity == int(quantity):
            quantity = int(quantity)
        side = side.upper()
        limit_price = self._round_price(
            price, symbol, round_up=post_only and side == "SELL"
        )
        if post_only:
            book = self._get("/fapi/v1/ticker/bookTicker", {"symbol": symbol})
            best_bid = float(book.get("bidPrice", 0) or 0)
            best_ask = float(book.get("askPrice", 0) or 0)
            if best_bid <= 0 or best_ask <= 0:
                raise ValueError(f"invalid fresh book for post-only {symbol}")
            if side == "SELL" and limit_price <= best_bid:
                raise ValueError(
                    f"post-only SELL {symbol} {limit_price} is marketable at bid {best_bid}"
                )
            if side == "BUY" and limit_price >= best_ask:
                raise ValueError(
                    f"post-only BUY {symbol} {limit_price} is marketable at ask {best_ask}"
                )

        params = {
            "symbol": symbol,
            "side": side,
            "type": "LIMIT",
            "quantity": quantity,
            "price": limit_price,
            "timeInForce": "GTX" if post_only else "GTC",
        }
        if client_order_id:
            params["newClientOrderId"] = client_order_id
        result = self._post("/fapi/v1/order", params)
        if isinstance(result, dict):
            result.setdefault("price", str(limit_price))
            result.setdefault("origClientOrderId", client_order_id)
        logger.info(
            f"Limit order placed: {side} {quantity} {symbol} @ {limit_price} "
            f"({'GTX' if post_only else 'GTC'})"
        )
        return result

    def place_stop_loss_order(self, symbol: str, side: str, quantity: float,
                              stop_price: float, *, source: str = "bot_sl",
                              reason: str = "") -> dict:
        """SL — dùng Algo Conditional Order API, fallback sang order thường."""
        from exit_controls import (
            authorize_bot_exit, make_client_id, register_accepted_exit,
            symbol_close_lock,
        )
        with symbol_close_lock(symbol):
            if not authorize_bot_exit(symbol, source, conditional_kind="stop_loss"):
                logger.info("TP-only policy skipped SL for %s (source=%s)", symbol, source)
                return {}
            client_id = make_client_id(source)
            price = self._round_price(stop_price, symbol)
            if quantity == int(quantity):
                quantity = int(quantity)
            try:
                result = self._post("/fapi/v1/algoOrder", {
                    "symbol": symbol, "side": side,
                    "algotype": "CONDITIONAL",
                    "type": "STOP_MARKET",
                    "triggerPrice": str(price),
                    "quantity": str(quantity),
                    "reduceOnly": "true",
                    "workingType": "MARK_PRICE",
                    "clientAlgoId": client_id,
                })
                register_accepted_exit(
                    symbol, source, result, reason=reason, client_id=client_id
                )
                logger.info(f"SL placed (algo): {side} {symbol} qty={quantity} @ {price}")
                return result
            except Exception as e:
                logger.debug(f"SL algo failed for {symbol}: {e} — fallback to regular order")
                result = self._post("/fapi/v1/order", {
                    "symbol": symbol, "side": side,
                    "type": "STOP_MARKET",
                    "stopPrice": str(price),
                    "quantity": str(quantity),
                    "reduceOnly": "true",
                    "workingType": "MARK_PRICE",
                    "timeInForce": "GTC",
                    "newClientOrderId": client_id,
                })
                register_accepted_exit(
                    symbol, source, result, reason=reason, client_id=client_id
                )
                logger.info(f"SL placed (regular): {side} {symbol} qty={quantity} @ {price}")
                return result

    def place_take_profit_order(self, symbol: str, side: str, quantity: float,
                                stop_price: float, *, source: str = "final_tp",
                                reason: str = "", _policy_reconciled: bool = False) -> dict:
        """Final full-position TP — conditional API with regular fallback."""
        from exit_controls import (
            is_tp_only, make_client_id, reconcile_tp_only_exits,
            register_accepted_exit, require_authorized_exit, symbol_close_lock,
        )
        with symbol_close_lock(symbol):
            require_authorized_exit(symbol, source, conditional_kind="take_profit")
            if is_tp_only(symbol) and not _policy_reconciled:
                position_side = "LONG" if str(side).upper() == "SELL" else "SHORT"
                reconciled = reconcile_tp_only_exits(
                    self, symbol, position_side, quantity, stop_price
                )
                return reconciled.get("order") or reconciled
            client_id = make_client_id(source)
            price = self._round_price(stop_price, symbol)
            if quantity == int(quantity):
                quantity = int(quantity)
            try:
                result = self._post("/fapi/v1/algoOrder", {
                    "symbol": symbol, "side": side,
                    "algotype": "CONDITIONAL",
                    "type": "TAKE_PROFIT_MARKET",
                    "triggerPrice": str(price),
                    "quantity": str(quantity),
                    "reduceOnly": "true",
                    "workingType": "MARK_PRICE",
                    "clientAlgoId": client_id,
                })
                register_accepted_exit(
                    symbol, source, result, reason=reason, client_id=client_id
                )
                logger.info(f"TP placed (algo): {side} {symbol} qty={quantity} @ {price}")
                return result
            except Exception as e:
                logger.debug(f"TP algo failed for {symbol}: {e} — fallback to regular order")
                result = self._post("/fapi/v1/order", {
                    "symbol": symbol, "side": side,
                    "type": "TAKE_PROFIT_MARKET",
                    "stopPrice": str(price),
                    "quantity": str(quantity),
                    "reduceOnly": "true",
                    "workingType": "MARK_PRICE",
                    "timeInForce": "GTC",
                    "newClientOrderId": client_id,
                })
                register_accepted_exit(
                    symbol, source, result, reason=reason, client_id=client_id
                )
                logger.info(f"TP placed (regular): {side} {symbol} qty={quantity} @ {price}")
                return result

    def cancel_all_orders(self, symbol: str):
        """Hủy tất cả lệnh đang mở — bao gồm cả algo orders (TP/SL Market)"""
        result = self._delete("/fapi/v1/allOpenOrders", {"symbol": symbol})
        # Cancel thêm algo orders (TP/SL Market) vì allOpenOrders không cancel được
        try:
            algo_orders = self._get("/fapi/v1/openAlgoOrders", signed=True)
            if isinstance(algo_orders, list):
                for o in algo_orders:
                    if o.get("symbol") == symbol:
                        try:
                            self._delete("/fapi/v1/algoOrder", {"algoId": o.get("algoId", ""), "symbol": symbol})
                        except Exception:
                            pass
        except Exception:
            pass
        logger.info(f"All open orders cancelled for {symbol}")
        return result

    def close_position(self, symbol: str, position: dict):
        """Đóng position hiện tại bằng market order"""
        amt = float(position["positionAmt"])
        if amt == 0:
            return
        side = "SELL" if amt > 0 else "BUY"
        quantity = abs(amt)
        return self.place_market_order(
            symbol, side, quantity, reduce_only=True,
            source="manual", reason="Explicit close_position call",
        )

    def get_realized_pnl(self, symbol: str, start_time_ms: int) -> float:
        """
        Lấy PnL realized chính xác từ Binance /fapi/v1/income.
        Đây là số liệu khớp với app Binance (đã trừ phí).

        Args:
            symbol: VD "BTCUSDT"
            start_time_ms: timestamp mở lệnh (milliseconds) để lọc đúng lệnh này

        Returns:
            float: tổng realized PnL (USDT), đã trừ phí
        """
        try:
            records = self._get("/fapi/v1/income", {
                "symbol":     symbol,
                "incomeType": "REALIZED_PNL",
                "startTime":  start_time_ms,
                "limit":      50,
            }, signed=True)

            if not records:
                return 0.0

            total = sum(float(r.get("income", 0)) for r in records)
            return total
        except Exception as e:
            logger.warning(f"get_realized_pnl {symbol} failed: {e}")
            return 0.0
