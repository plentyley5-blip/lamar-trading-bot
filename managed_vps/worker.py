"""Isolated MT5 trading worker. One process and one portable terminal per account.

This file is imported only by the Windows managed VPS service. It is not loaded
by the Vercel serverless functions.
"""
from __future__ import annotations

import faulthandler
import math
import time
from datetime import datetime, timezone
from typing import Any

import MetaTrader5 as mt5

from .strategy import (
    account_tier_slots_used,
    balance_equity_entry_plan,
    basket_exit_reason,
    basket_profit_exit_allowed,
    direction_from_confirmed_scores,
    direction_from_scores,
    entry_spread_allowed,
    ENTRY_CONFIRMATION_SECONDS,
    ENTRY_CONFIRMATION_MIN_SAMPLES,
    ENTRY_PRICE_CONFIRMATION_SECONDS,
    ENTRY_PRICE_MIN_MOVE_ATR,
    MAX_ENTRY_SPREAD_ATR,
    direction_from_recent_price_drift,
    EXIT_TREND_LOOKBACK_SECONDS,
    EXIT_TREND_MIN_MOVE_ATR,
    BASKET_MIN_HOLD_SECONDS,
    BASKET_LOSS_INVALIDATION_SECONDS,
    market_scores,
)

MAGIC = 26112701
DECISION_INTERVAL = 0.25
REENTRY_COOLDOWN = 1.0
MAX_SLIPPAGE_POINTS = 25


def _as_dict(value: Any) -> dict:
    if value is None:
        return {}
    if isinstance(value, dict):
        return value
    try:
        return dict(value._asdict())
    except Exception:
        return {}


class GoldScalperWorker:
    def __init__(self, account: dict, password: str, terminal_path: str,
                 live_authorized: bool, risk_config: dict):
        self.account = dict(account)
        self.password = password
        self.terminal_path = terminal_path
        self.live_authorized = bool(live_authorized)
        self.risk = self._validate_risk(risk_config)
        self.symbol = ""
        self.gold_symbol_error = ""
        self.session_active = False
        self.session_started = None
        self.session_target_hit = False
        self.daily_loss_hit = False
        self.session_stop_reason = ""
        self.day_start = datetime.now().astimezone().replace(hour=0, minute=0, second=0, microsecond=0)
        self.last_entry = 0.0
        self.last_exit = 0.0
        self.last_exit_history_check = 0.0
        self.last_seen_exit_deal_epoch = 0
        self.stopout_cooldown_until = 0.0
        self.last_decision = 0.0
        self.last_heartbeat = 0.0
        self.previous_bid = 0.0
        self.previous_delta = 0.0
        self.entry_signal_samples = []
        self.exit_price_samples = []
        self.peak_profit = {}
        self.peak_basket_profit = {}
        self.entry_commission_cache = {}
        self.disconnect_pending = False
        self.disconnected = False
        self.last_error = ""
        self.last_market_scan = {
            "buy_score": 0, "sell_score": 0, "atr": 0.0,
            "spread_points": 0.0, "signal": "WAIT",
            "entry_block": "Waiting for first market data sample",
        }
        self._connect()

    @staticmethod
    def _validate_risk(value: dict) -> dict:
        if not isinstance(value, dict):
            value = {}
        limits = {
            "risk_per_trade": (0.1, 1.0, 0.25, float),
            "max_daily_loss_percent": (0.5, 5.0, 2.0, float),
            "max_open_positions": (1, 10, 7, int),
            "max_trades_per_day": (1, 50, 20, int),
            "max_lot": (0.01, 5.00, 1.00, float),
            "profit_target_usd": (5, 100, 50, float),
        }
        result = {}
        for key, (minimum, maximum, default, convert) in limits.items():
            raw = value.get(key, default)
            if isinstance(raw, bool):
                raise ValueError("Invalid risk setting: " + key)
            try:
                number = convert(raw)
            except (TypeError, ValueError, OverflowError) as exc:
                raise ValueError("Invalid risk setting: " + key) from exc
            if not math.isfinite(float(number)) or number < minimum or number > maximum:
                raise ValueError("Risk setting {} must be between {} and {}.".format(key, minimum, maximum))
            if convert is int and float(raw) != number:
                raise ValueError("Risk setting {} must be a whole number.".format(key))
            result[key] = number
        return result

    def _connect(self):
        login = int(self.account["account_login"])
        server = str(self.account["broker_server"])
        print(
            "LM MT5 WORKER STARTUP: attaching to the already authenticated MT5 desktop session",
            flush=True,
        )
        # The installed terminal has already been logged in by the Windows user.
        # Do not pass login/password/server here: doing so forces a second broker
        # authentication and can fail with MT5 error -6 even while the terminal
        # is connected. The account returned by account_info() is checked against
        # the requested login and exact server immediately below before trading.
        terminal_path = self.terminal_path.replace(chr(92), "/")
        ok = mt5.initialize(
            path=terminal_path,
            timeout=40000,
            portable=False,
        )
        if not ok:
            code, detail = mt5.last_error()
            print("LM MT5 WORKER STARTUP: attach failed: {} {}".format(code, detail), flush=True)
            raise RuntimeError(
                "MT5 attach failed ({}): {}. Log into the selected account in the MT5 desktop terminal, then reconnect.".format(
                    code, detail
                )
            )

        print(
            "LM MT5 WORKER STARTUP: attached successfully; verifying active account identity",
            flush=True,
        )
        info = mt5.account_info()
        if info is None:
            code, detail = mt5.last_error()
            mt5.shutdown()
            raise RuntimeError("MT5 account information unavailable ({}): {}".format(code, detail))
        print("LM MT5 WORKER STARTUP: account information received; verifying login and server", flush=True)
        actual_login = int(info.login)
        actual_server = str(info.server)
        if actual_login != login or actual_server.casefold() != server.casefold():
            mt5.shutdown()
            raise RuntimeError("The connected MT5 account does not match the submitted login and exact server.")
        actual_mode = "real" if int(info.trade_mode) == int(mt5.ACCOUNT_TRADE_MODE_REAL) else "demo"
        requested_mode = str(self.account.get("account_mode", "auto")).lower()
        if requested_mode in ("demo", "real") and actual_mode != requested_mode:
            mt5.shutdown()
            raise RuntimeError("Account type mismatch: selected {} but MT5 reports {}.".format(requested_mode, actual_mode))
        # In auto mode the authenticated broker account_info() is the source
        # of truth; the dashboard reports the detected account mode.
        print("LM MT5 WORKER STARTUP: account verified; checking broker connection", flush=True)
        terminal = mt5.terminal_info()
        if not terminal or not terminal.connected:
            mt5.shutdown()
            raise RuntimeError("MT5 terminal is not connected to the broker.")
        print("LM MT5 WORKER STARTUP: broker connected; resolving Gold symbol", flush=True)
        self.symbol = self._resolve_gold_symbol()
        if not self.symbol:
            mt5.shutdown()
            raise RuntimeError(
                self.gold_symbol_error
                or "This broker terminal does not expose a tradable XAUUSD/Gold symbol."
            )
        return True

    def _resolve_gold_symbol(self) -> str:
        """Resolve the broker's real Gold contract without guessing across CFDs."""
        self.gold_symbol_error = ""
        symbols = mt5.symbols_get() or []
        print(
            "LM MT5 WORKER STARTUP: broker returned {} symbols".format(len(symbols)),
            flush=True,
        )
        if not symbols:
            # Some terminals have not populated the full catalogue yet. Ask
            # MT5 for the two common Gold naming patterns before failing.
            symbols = mt5.symbols_get("*XAU*") or mt5.symbols_get("*GOLD*") or []

        names = [str(getattr(item, "name", "")) for item in symbols]
        gold_names = [
            name for name in names
            if name and (name.upper().startswith("XAUUSD") or "GOLD" in name.upper())
        ]
        candidates = []
        disabled_mode = int(getattr(mt5, "SYMBOL_TRADE_MODE_DISABLED", 0))

        for name in gold_names:
            info = mt5.symbol_info(name)
            if info is None:
                continue
            try:
                tick_size = float(info.trade_tick_size or 0)
                trade_mode = int(info.trade_mode)
            except (TypeError, ValueError, AttributeError):
                continue
            if tick_size <= 0 or trade_mode == disabled_mode:
                continue
            candidates.append({
                "name": name,
                "visible": bool(getattr(info, "visible", False)),
            })

        if not candidates:
            found = ", ".join(gold_names[:12]) if gold_names else "none"
            self.gold_symbol_error = (
                "MT5 returned no tradable XAUUSD/Gold contract. "
                "Gold-like symbols found: {}. Check that the broker has enabled "
                "Gold trading and loaded its symbol catalogue.".format(found)
            )
            print("LM MT5 SYMBOL RESOLUTION: " + self.gold_symbol_error, flush=True)
            return ""

        # Exact broker names take precedence. XAUUSDm is the known symbol
        # used by this installation when the broker appends its suffix.
        candidate_names = [item["name"] for item in candidates]
        exact = [name for name in candidate_names if name.upper() == "XAUUSD"]
        preferred_suffix = [name for name in candidate_names if name.upper() == "XAUUSDM"]

        if exact:
            candidate = exact[0]
        elif preferred_suffix:
            candidate = preferred_suffix[0]
        else:
            visible = [item["name"] for item in candidates if item["visible"]]
            pool = visible if visible else candidate_names
            if len(pool) == 1:
                candidate = pool[0]
            else:
                self.gold_symbol_error = (
                    "MT5 found multiple tradable Gold symbols and could not safely "
                    "choose one: {}. The connector needs the exact broker Gold "
                    "symbol because contract sizes and margin rules can differ.".format(
                        ", ".join(pool[:12])
                    )
                )
                print("LM MT5 SYMBOL RESOLUTION: " + self.gold_symbol_error, flush=True)
                return ""

        if not mt5.symbol_select(candidate, True):
            self.gold_symbol_error = (
                "MT5 found Gold symbol {} but could not add it to Market Watch "
                "(MT5 error {}).".format(candidate, mt5.last_error())
            )
            print("LM MT5 SYMBOL RESOLUTION: " + self.gold_symbol_error, flush=True)
            return ""

        info = mt5.symbol_info(candidate)
        if (
            info is None
            or not bool(getattr(info, "visible", False))
            or float(getattr(info, "trade_tick_size", 0) or 0) <= 0
        ):
            self.gold_symbol_error = (
                "MT5 selected Gold symbol {} but its pricing/trading details "
                "are unavailable.".format(candidate)
            )
            print("LM MT5 SYMBOL RESOLUTION: " + self.gold_symbol_error, flush=True)
            return ""

        print("LM MT5 SYMBOL RESOLUTION: using broker Gold symbol " + candidate, flush=True)
        return candidate

    def command(self, action: str, payload: dict | None = None) -> dict:
        payload = payload if isinstance(payload, dict) else {}
        if action == "dashboard":
            return {"ok": True, "data": self.dashboard()}
        if action == "shutdown":
            self.session_active = False
            self.close()
            return {"ok": True, "data": {"shutdown": True}, "shutdown": True}
        if action == "configure":
            self.risk = self._validate_risk({**self.risk, **payload})
            return {"ok": True, "data": {
                "saved": True,
                "risk_config": dict(self.risk),
                "daily_loss_hit": False,
                "session": {
                    "status": "active" if self.session_active else "stopped",
                    "active": bool(self.session_active),
                    "stop_reason": self.session_stop_reason,
                },
                "message": (
                    "Settings saved. LM AUTO TRADER uses fixed-size basket entries; "
                    "the legacy per-trade and daily risk settings do not block execution."
                ),
            }}
        if action == "start":
            if "live_authorized" in payload:
                self.live_authorized = bool(payload.get("live_authorized"))
            info = mt5.account_info()
            if info is None:
                raise RuntimeError("The MT5 account feed is unavailable.")
            if int(info.trade_mode) == int(mt5.ACCOUNT_TRADE_MODE_REAL) and not self.live_authorized:
                raise RuntimeError("Real-account execution is still disabled by the LM Analyzer server.")
            terminal = mt5.terminal_info()
            if terminal is None or not terminal.connected:
                raise RuntimeError("The MT5 terminal has lost its broker connection.")
            if not bool(getattr(terminal, "trade_allowed", False)):
                raise RuntimeError("MT5 Algo Trading permission is OFF. Enable it in the MT5 terminal.")
            if bool(getattr(terminal, "tradeapi_disabled", False)):
                raise RuntimeError("MT5 external Python trading permission is OFF. Check Tools > Options > Expert Advisors.")
            if not bool(getattr(info, "trade_allowed", False)):
                raise RuntimeError("The broker account does not permit trading.")
            if not bool(getattr(info, "trade_expert", True)):
                raise RuntimeError("The broker account has disabled automated trading.")

            # No application-side daily-loss latch or session-profit conversion
            # is used to prevent Start. Broker permissions remain authoritative.
            self.daily_loss_hit = False
            self.session_target_hit = False
            self.session_active = True
            self.session_started = datetime.now(timezone.utc)
            self.session_stop_reason = ""
            self.last_error = ""
            return {"ok": True, "data": {"session": {"status": "active", "active": True},
                                          "message": "LM AUTO TRADER aggressive Gold basket session started and verified."}}
        if action == "stop":
            self.session_active = False
            self.session_stop_reason = "Stopped by user."
            return {"ok": True, "data": {"session": {"status": "stopped", "active": False},
                                          "message": "New entries stopped. Existing LM Gold positions remain under basket profit-recovery management."}}
        if action == "disconnect":
            self.session_active = False
            if self.disconnected:
                return {"ok": True, "data": {"disconnect_pending": False, "message": "MT5 account disconnected."}, "shutdown": True}
            positions = self._managed_positions()
            if positions:
                self.disconnect_pending = True
                return {"ok": True, "data": {"disconnect_pending": True,
                                              "message": "New entries stopped. The VPS will continue managing existing Gold positions until they are flat; the MT5 connection remains active for protection."}}
            return {"ok": True, "data": {"disconnect_pending": False, "message": "MT5 account disconnected."},
                    "shutdown": True}
        raise ValueError("Unknown managed VPS account action.")

    def _usd_to_account(self, usd_value: float) -> float | None:
        info = mt5.account_info()
        if info is None:
            return None
        currency = str(info.currency).upper()
        if currency == "USD":
            return usd_value
        if currency == "USC":
            return usd_value * 100.0
        direct = currency + "USD"
        inverse = "USD" + currency
        for name, invert in ((direct, True), (inverse, False)):
            symbol = mt5.symbol_info(name)
            tick = mt5.symbol_info_tick(name) if symbol else None
            if tick and tick.bid > 0:
                rate = float(tick.bid)
                if invert and rate > 0:
                    return usd_value / rate
                return usd_value * rate
        return None

    def _money_to_usd(self, amount: float) -> float | None:
        info = mt5.account_info()
        if info is None:
            return None
        currency = str(info.currency).upper()
        if currency == "USD":
            return amount
        if currency == "USC":
            return amount / 100.0
        direct = currency + "USD"
        inverse = "USD" + currency
        for name, invert in ((direct, True), (inverse, False)):
            symbol = mt5.symbol_info(name)
            tick = mt5.symbol_info_tick(name) if symbol else None
            if tick and tick.bid > 0:
                rate = float(tick.bid)
                if invert:
                    return amount * rate
                return amount / rate
        return None

    def _managed_positions(self):
        return [
            position for position in (mt5.positions_get(symbol=self.symbol) or [])
            if int(position.magic) == MAGIC
        ]

    def _position_net(self, position) -> float:
        total = float(position.profit) + float(position.swap)
        try:
            deals = mt5.history_deals_get(position=int(position.identifier)) or []
            for deal in deals:
                if int(deal.entry) in (int(mt5.DEAL_ENTRY_IN), int(mt5.DEAL_ENTRY_INOUT)):
                    total += float(deal.commission)
        except Exception:
            pass
        return total

    def _session_pnl(self) -> float:
        if self.session_started is None:
            return sum(self._position_net(item) for item in self._managed_positions())
        # The MetaTrader5 Python bridge expects local naive datetimes.
        from_local = datetime.fromtimestamp(self.session_started.timestamp())
        deals = mt5.history_deals_get(from_local, datetime.now()) or []
        closed = sum(
            float(item.profit) + float(item.commission) + float(item.swap)
            for item in deals if int(item.magic) == MAGIC and str(item.symbol) == self.symbol
        )
        return closed + sum(self._position_net(item) for item in self._managed_positions())

    def _daily_pnl(self) -> tuple[float, float]:
        now_local = datetime.now().astimezone()
        day_start = now_local.replace(hour=0, minute=0, second=0, microsecond=0)
        deals = mt5.history_deals_get(day_start, datetime.now()) or []
        closed = sum(
            float(item.profit) + float(item.commission) + float(item.swap)
            for item in deals if int(item.magic) == MAGIC and str(item.symbol) == self.symbol
        )
        floating = sum(self._position_net(item) for item in self._managed_positions())
        info = mt5.account_info()
        balance = float(info.balance) if info else 0.0
        start_balance = max(0.0, balance - closed)
        return closed + floating, start_balance

    def _daily_entries(self) -> int:
        now = datetime.now().astimezone()
        start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        deals = mt5.history_deals_get(start, datetime.now()) or []
        return sum(
            1 for item in deals
            if int(item.magic) == MAGIC and str(item.symbol) == self.symbol
            and int(item.entry) in (int(mt5.DEAL_ENTRY_IN), int(mt5.DEAL_ENTRY_INOUT))
        )

    def _heartbeat(self):
        now = time.monotonic()
        if now - self.last_heartbeat < 5.0:
            return
        self.last_heartbeat = now
        scan = self.last_market_scan
        print(
            "LM SCALPER HEARTBEAT: session={} symbol={} BUY={} SELL={} signal={} "
            "spread_points={} spread_price={} entry_block={} error={}".format(
                "ACTIVE" if self.session_active else "STOPPED",
                self.symbol,
                scan.get("buy_score", 0),
                scan.get("sell_score", 0),
                scan.get("signal", "WAIT"),
                scan.get("spread_points", 0),
                scan.get("spread_price", 0),
                str(scan.get("entry_block", ""))[:220],
                str(self.last_error)[:220],
            ),
            flush=True,
        )

    def _calculate_volume(self, is_buy: bool, entry: float, stop: float, account=None) -> tuple[float, float]:
        """Choose a small-account tier from the lower USD value of balance/equity.

        Broker min/max/step constraints are applied without ever rounding the
        requested volume upward. If the broker minimum exceeds this account's
        tier, the entry is rejected rather than silently increasing its size.
        """
        info = mt5.symbol_info(self.symbol)
        if info is None:
            self.last_error = "Entry unavailable: broker Gold contract details are unavailable."
            return 0.0, 0.0

        account = account or mt5.account_info()
        if account is None:
            self.last_error = "Entry unavailable: MT5 account balance/equity is unavailable."
            return 0.0, 0.0

        balance = float(getattr(account, "balance", 0.0) or 0.0)
        equity = float(getattr(account, "equity", 0.0) or 0.0)
        balance_usd = self._money_to_usd(balance)
        equity_usd = self._money_to_usd(equity)
        if balance_usd is None or equity_usd is None:
            self.last_error = (
                "Entry unavailable: cannot convert {} account balance/equity to USD "
                "for the configured small-account sizing tiers."
            ).format(str(getattr(account, "currency", "unknown")))
            return 0.0, 0.0

        requested, max_positions = balance_equity_entry_plan(balance_usd, equity_usd)
        if requested <= 0.0 or max_positions <= 0:
            self.last_error = "Entry blocked: account balance/equity is below the $5 minimum sizing tier."
            self.last_market_scan.update({
                "entry_sizing_balance": balance,
                "entry_sizing_equity": equity,
                "entry_sizing_currency": str(getattr(account, "currency", "")),
                "entry_sizing_balance_usd": balance_usd,
                "entry_sizing_equity_usd": equity_usd,
                "entry_sizing_capital_usd": min(balance_usd, equity_usd),
                "entry_max_open_positions": 0,
                "entry_volume_requested": 0.0,
                "entry_volume_submitted": 0.0,
            })
            return 0.0, 0.0

        step = float(getattr(info, "volume_step", 0.0) or 0.0)
        minimum = float(getattr(info, "volume_min", 0.0) or 0.0)
        maximum = float(getattr(info, "volume_max", 0.0) or 0.0)
        if step <= 0 or minimum <= 0 or maximum < minimum:
            self.last_error = "Entry unavailable: broker returned invalid Gold volume rules."
            return 0.0, 0.0

        if minimum > requested + 1e-9:
            self.last_error = (
                "Entry blocked: broker minimum lot {:.2f} exceeds this account tier's "
                "{:.2f}-lot limit."
            ).format(minimum, requested)
            return 0.0, 0.0

        broker_requested = min(requested, maximum)
        volume = math.floor((broker_requested + 1e-12) / step) * step
        digits = max(0, min(8, len(str(step).split(".")[-1].rstrip("0"))))
        volume = round(volume, digits)
        if volume < minimum - 1e-9 or volume > maximum + 1e-9 or volume > requested + 1e-9:
            self.last_error = "Entry blocked: broker volume steps cannot honor the account tier without increasing lot size."
            return 0.0, 0.0

        self.last_market_scan.update({
            "entry_sizing_balance": balance,
            "entry_sizing_equity": equity,
            "entry_sizing_currency": str(getattr(account, "currency", "")),
            "entry_sizing_balance_usd": balance_usd,
            "entry_sizing_equity_usd": equity_usd,
            "entry_sizing_capital_usd": min(balance_usd, equity_usd),
            "entry_max_open_positions": max_positions,
            "entry_volume_requested": requested,
            "entry_volume_submitted": volume,
            "entry_volume_minimum": minimum,
            "entry_volume_step": step,
        })
        return volume, 0.0

    def _type_filling(self, info):
        flags = int(getattr(info, "filling_mode", 0))
        if flags & int(getattr(mt5, "SYMBOL_FILLING_IOC", 2)):
            return mt5.ORDER_FILLING_IOC
        if flags & int(getattr(mt5, "SYMBOL_FILLING_FOK", 1)):
            return mt5.ORDER_FILLING_FOK
        return mt5.ORDER_FILLING_RETURN

    def _send_market_order(self, is_buy: bool, volume: float,
                           position_ticket: int | None = None):
        tick = mt5.symbol_info_tick(self.symbol)
        info = mt5.symbol_info(self.symbol)
        if tick is None or info is None:
            return None
        order_type = mt5.ORDER_TYPE_BUY if is_buy else mt5.ORDER_TYPE_SELL
        price = float(tick.ask if is_buy else tick.bid)
        request = {
            "action": mt5.TRADE_ACTION_DEAL,
            "symbol": self.symbol,
            "volume": float(volume),
            "type": order_type,
            "price": price,
            "deviation": MAX_SLIPPAGE_POINTS,
            "magic": MAGIC,
            "comment": "LM-AUTO-GOLD-SCALPER",
            "type_time": mt5.ORDER_TIME_GTC,
            "type_filling": self._type_filling(info),
        }
        if position_ticket is not None:
            request["position"] = int(position_ticket)
        result = mt5.order_send(request)
        if result is not None and int(result.retcode) == int(mt5.TRADE_RETCODE_INVALID_FILL):
            for filling in (mt5.ORDER_FILLING_IOC, mt5.ORDER_FILLING_FOK, mt5.ORDER_FILLING_RETURN):
                request["type_filling"] = filling
                result = mt5.order_send(request)
                if result is not None and int(result.retcode) != int(mt5.TRADE_RETCODE_INVALID_FILL):
                    break
        return result

    def _close_position(self, position, reason: str) -> bool:
        is_buy = int(position.type) == int(mt5.POSITION_TYPE_SELL)
        result = self._send_market_order(
            is_buy=is_buy, volume=float(position.volume), position_ticket=int(position.ticket)
        )
        if result is None or int(result.retcode) not in (
            int(mt5.TRADE_RETCODE_DONE), int(mt5.TRADE_RETCODE_DONE_PARTIAL)
        ):
            code = getattr(result, "retcode", "NO_RESULT") if result else "NO_RESULT"
            self.last_error = "Position close rejected: {}".format(code)
            return False
        self.last_exit = time.monotonic()
        self.peak_profit.pop(int(position.ticket), None)
        if int(result.retcode) == int(mt5.TRADE_RETCODE_DONE):
            self.entry_commission_cache.pop(int(position.ticket), None)
        return True

    def _close_all(self, reason: str):
        for position in self._managed_positions():
            self._close_position(position, reason)

    def _position_entry_commission(self, position) -> float:
        """Read opening commission once per ticket to estimate round-trip costs."""
        ticket = int(position.ticket)
        if ticket in self.entry_commission_cache:
            return float(self.entry_commission_cache[ticket])
        total = 0.0
        try:
            deals = mt5.history_deals_get(position=int(position.identifier)) or []
            for deal in deals:
                if int(deal.entry) in (
                    int(mt5.DEAL_ENTRY_IN),
                    int(mt5.DEAL_ENTRY_INOUT),
                ):
                    total += abs(float(deal.commission))
        except Exception:
            # Keep the cache conservative if history is not yet available:
            # the fixed USD cushion below still applies.
            total = 0.0
        self.entry_commission_cache[ticket] = total
        return total

    def _position_close_floor(self, position) -> float:
        """Estimate remaining close-side commission without adding a per-ticket profit hurdle."""
        return self._position_entry_commission(position)

    def _manage_positions(
        self,
        buy_score: int,
        sell_score: int,
        atr: float,
        confirmed_direction: int = 0,
    ):
        positions = self._managed_positions()
        active_tickets = {int(position.ticket) for position in positions}
        for ticket in list(self.entry_commission_cache):
            if ticket not in active_tickets:
                self.entry_commission_cache.pop(ticket, None)
        grouped = {"BUY": [], "SELL": []}
        for position in positions:
            side = (
                "BUY" if int(position.type) == int(mt5.POSITION_TYPE_BUY)
                else "SELL"
            )
            grouped[side].append(position)

        tick = mt5.symbol_info_tick(self.symbol)
        now_epoch = time.time()
        for side, basket in grouped.items():
            if not basket:
                self.peak_basket_profit.pop(side, None)
                continue

            # Treat positions in the same direction as one basket. Include
            # commissions and swap in every position's net P/L.
            basket_net = sum(self._position_net(item) for item in basket)
            peak = max(
                float(self.peak_basket_profit.get(side, basket_net)),
                basket_net,
            )
            self.peak_basket_profit[side] = peak

            # A basket exit waits until its newest position has also had time
            # to develop, so a later add-on is not immediately closed with
            # older positions.
            ages = [
                max(0.0, now_epoch - float(getattr(item, "time", now_epoch)))
                for item in basket
            ]
            youngest_age = min(ages) if ages else 0.0

            adverse_move_atr = 0.0
            if tick is not None and atr > 0:
                for item in basket:
                    entry = float(item.price_open)
                    executable = float(
                        tick.bid if side == "BUY" else tick.ask
                    )
                    adverse_distance = (
                        max(0.0, entry - executable)
                        if side == "BUY"
                        else max(0.0, executable - entry)
                    )
                    adverse_move_atr = max(
                        adverse_move_atr,
                        adverse_distance / atr,
                    )

            # Keep the normal scalp target, but arm a separate small-profit
            # protection floor much earlier. Both values scale with basket
            # volume and are converted to the account currency.
            basket_volume = sum(max(0.0, float(item.volume)) for item in basket)
            # Bank a small net scalp as soon as it covers the close-cost estimate.
            # Keep the account-tier volume sizing; remove the larger
            # $0.50-per-0.01-lot target that delayed profit-taking.
            target_usd = max(0.10, basket_volume * 10.0)
            lock_usd = max(0.10, basket_volume * 10.0)
            target = self._usd_to_account(target_usd)
            lock_target = self._usd_to_account(lock_usd)
            profit_target = float(target) if target is not None else 0.0
            profit_lock_floor = float(lock_target) if lock_target is not None else float("inf")
            exit_reason = basket_exit_reason(
                side=side,
                age_seconds=youngest_age,
                net_profit=basket_net,
                peak_profit=peak,
                buy_score=buy_score,
                sell_score=sell_score,
                adverse_move_atr=adverse_move_atr,
                profit_target=profit_target,
                confirmed_direction=confirmed_direction,
            )

            if exit_reason:
                labels = {
                    "close_profitable_basket":
                        "combined basket reached its net scalp target",
                    "secure_basket_profit_on_reversal":
                        "confirmed opposing signal; secure combined basket profit",
                    "secure_basket_profit_after_giveback":
                        "combined basket profit protection after giveback",
                    "close_losing_basket_on_confirmed_reversal":
                        "sustained five-second adverse drift; cut the aged losing basket before changing direction",
                }
                reason = labels.get(exit_reason, exit_reason)
                total_close_floor = sum(
                    self._position_close_floor(position) for position in basket
                )
                force_loss_cut = exit_reason == "close_losing_basket_on_confirmed_reversal"
                # A full target exit still requires the full scalp target.
                # Reversal/giveback protection may bank a smaller gain, but
                # only after net P/L covers estimated close costs and the
                # volume-scaled small-profit floor.
                required_profit = (
                    profit_target
                    if exit_reason == "close_profitable_basket"
                    else profit_lock_floor
                )
                can_close = force_loss_cut or basket_profit_exit_allowed(
                    basket_net,
                    total_close_floor,
                    required_profit,
                )
                if can_close:
                    # A sustained adverse-drift loss cut is the one deliberate
                    # exception to waiting for a red basket to recover. Do not
                    # open the opposite direction until MT5 confirms this basket is flat.
                    for position in list(basket):
                        self._close_position(position, reason)

                    remaining_side = [
                        position for position in self._managed_positions()
                        if (
                            side == "BUY"
                            and int(position.type) == int(mt5.POSITION_TYPE_BUY)
                        ) or (
                            side == "SELL"
                            and int(position.type) == int(mt5.POSITION_TYPE_SELL)
                        )
                    ]
                    if not remaining_side:
                        self.peak_basket_profit.pop(side, None)
                        if force_loss_cut:
                            self.last_error = (
                                "Sustained adverse price drift confirmed: closed the {} basket at combined net P/L {:.2f}. "
                                "The opposite direction can enter after the 1-second entry pause."
                            ).format(side, basket_net)
                    elif force_loss_cut:
                        self.last_error = (
                            "Sustained reversal confirmed, but {} basket closure is incomplete. "
                            "No opposite-direction entry will be sent until all old positions are closed."
                        ).format(side)
                else:
                    account = mt5.account_info()
                    currency = account.currency if account is not None else ""
                    self.last_error = (
                        "Basket profit protection is armed; waiting for net P/L to cover "
                        "the required profit/cost floor: {:.2f} / {:.2f} {}."
                    ).format(basket_net, max(total_close_floor, required_profit), currency)

            # No per-ticket SL/TP is attached. Red baskets normally wait for
            # recovery, but a confirmed, aged, adverse M1 reversal cuts the
            # whole old-direction basket before an opposite entry is allowed.

    def _open_position(self, direction: int, atr: float) -> bool:
        """Add one balance/equity-sized order to the active directional basket.

        The account-tier position ceiling is enforced separately. Daily-loss
        locks, spread filters, virtual-stop sizing and margin pre-checks remain
        absent. Each order has no individual SL or TP. Broker permissions,
        contract volume rules and order_send acceptance remain authoritative.
        """
        if not self.session_active:
            return False

        account = mt5.account_info()
        info = mt5.symbol_info(self.symbol)
        tick = mt5.symbol_info_tick(self.symbol)
        if account is None or info is None or tick is None:
            self.last_error = "Entry unavailable: MT5 account, Gold contract or live tick is unavailable."
            return False

        terminal = mt5.terminal_info()
        if terminal is None or not terminal.connected:
            self.last_error = "Entry unavailable: MT5 terminal is not connected to the broker."
            return False
        if not bool(getattr(terminal, "trade_allowed", False)):
            self.last_error = "Broker/terminal rejected trading permission: enable MT5 Algo Trading."
            return False
        if not bool(getattr(account, "trade_allowed", False)) or not bool(getattr(account, "trade_expert", True)):
            self.last_error = "Broker account currently does not permit automated trading."
            return False

        trade_mode = int(getattr(info, "trade_mode", 0))
        disabled = int(getattr(mt5, "SYMBOL_TRADE_MODE_DISABLED", 0))
        close_only = int(getattr(mt5, "SYMBOL_TRADE_MODE_CLOSEONLY", 3))
        long_only = int(getattr(mt5, "SYMBOL_TRADE_MODE_LONGONLY", 1))
        short_only = int(getattr(mt5, "SYMBOL_TRADE_MODE_SHORTONLY", 2))
        is_buy = direction > 0
        if trade_mode in (disabled, close_only):
            self.last_error = "Broker currently disables new Gold entries for {}.".format(self.symbol)
            return False
        if is_buy and trade_mode == short_only:
            self.last_error = "Broker currently permits SELL only on {}.".format(self.symbol)
            return False
        if not is_buy and trade_mode == long_only:
            self.last_error = "Broker currently permits BUY only on {}.".format(self.symbol)
            return False

        managed = self._managed_positions()
        opposite_exists = any(
            (is_buy and int(position.type) == int(mt5.POSITION_TYPE_SELL))
            or (not is_buy and int(position.type) == int(mt5.POSITION_TYPE_BUY))
            for position in managed
        )
        if opposite_exists:
            self.last_error = (
                "Waiting for the existing opposite-direction basket to recover "
                "to a profitable exit before reversing."
            )
            return False

        same_side = [
            position for position in managed
            if (
                is_buy and int(position.type) == int(mt5.POSITION_TYPE_BUY)
            ) or (
                not is_buy and int(position.type) == int(mt5.POSITION_TYPE_SELL)
            )
        ]
        if same_side:
            existing_basket_net = sum(self._position_net(position) for position in same_side)
            if existing_basket_net <= 0.0:
                self.last_error = (
                    "Pyramiding paused: the existing {} basket is not yet net profitable. "
                    "No averaging down; waiting for recovery or a protected exit."
                ).format("BUY" if is_buy else "SELL")
                return False

        cooldown_left = REENTRY_COOLDOWN - (
            time.monotonic() - max(self.last_entry, self.last_exit)
        )
        if cooldown_left > 0:
            self.last_error = "Aggressive basket entry pacing: next add in {:.1f}s.".format(cooldown_left)
            return False

        volume, _ = self._calculate_volume(
            is_buy=is_buy,
            entry=float(tick.ask if is_buy else tick.bid),
            stop=0.0,
            account=account,
        )
        if volume <= 0:
            return False

        # Apply the account-tier cap to both hedging accounts (position count)
        # and netting accounts (aggregate open volume expressed as entry slots).
        max_positions = int(self.last_market_scan.get("entry_max_open_positions", 0) or 0)
        managed = self._managed_positions()
        open_volume = sum(float(position.volume) for position in managed)
        used_slots = account_tier_slots_used(len(managed), open_volume, volume)
        self.last_market_scan.update({
            "entry_open_positions": len(managed),
            "entry_open_volume": round(open_volume, 4),
            "entry_open_slots_used": used_slots,
        })
        if max_positions <= 0 or used_slots >= max_positions:
            self.last_error = (
                "Account-tier position limit reached: {} of {} allowed Gold positions/slots. "
                "Existing basket remains under normal management."
            ).format(used_slots, max_positions)
            return False

        # Intentionally omit both 'sl' and 'tp'. The broker decides whether
        # the requested market order can be accepted at the requested volume.
        result = self._send_market_order(is_buy=is_buy, volume=volume)
        accepted = (
            int(mt5.TRADE_RETCODE_DONE),
            int(mt5.TRADE_RETCODE_DONE_PARTIAL),
        )
        if result is None or int(result.retcode) not in accepted:
            code = getattr(result, "retcode", "NO_RESULT") if result else "NO_RESULT"
            comment = (
                str(getattr(result, "comment", ""))[:160]
                if result else str(mt5.last_error())
            )
            self.last_error = (
                "Broker did not accept the {} {:.2f}-lot Gold entry: "
                "retcode={} comment={}".format(
                    "BUY" if is_buy else "SELL", volume, code, comment
                )
            )
            return False

        self.last_entry = time.monotonic()
        self.last_market_scan["last_entry_volume"] = volume
        self.last_market_scan["last_entry_side"] = "BUY" if is_buy else "SELL"
        self.last_error = (
            "Aggressive {} Gold basket add accepted by broker: {:.2f} lot; "
            "no individual SL/TP; basket profit recovery management active."
        ).format("BUY" if is_buy else "SELL", volume)
        return True

    def _sync_broker_exit_history(self):
        """Observe broker-side closures so normal entry pacing stays accurate."""
        now_mono = time.monotonic()
        if now_mono - self.last_exit_history_check < 1.0:
            return
        self.last_exit_history_check = now_mono

        now_epoch = time.time()
        now_local = datetime.now()
        history_start = datetime.fromtimestamp(max(0.0, now_epoch - 180.0))
        deals = mt5.history_deals_get(history_start, now_local) or []
        closing_entries = {
            int(mt5.DEAL_ENTRY_OUT),
            int(getattr(mt5, "DEAL_ENTRY_OUT_BY", mt5.DEAL_ENTRY_OUT)),
            int(getattr(mt5, "DEAL_ENTRY_INOUT", -999)),
        }
        closing_deals = [
            deal for deal in deals
            if int(getattr(deal, "magic", -1)) == MAGIC
            and str(getattr(deal, "symbol", "")) == self.symbol
            and int(getattr(deal, "entry", -1)) in closing_entries
        ]
        if not closing_deals:
            return

        latest = max(closing_deals, key=lambda item: int(getattr(item, "time", 0)))
        exit_epoch = int(getattr(latest, "time", 0))
        if exit_epoch <= self.last_seen_exit_deal_epoch:
            return

        self.last_seen_exit_deal_epoch = exit_epoch
        seconds_since_exit = max(0.0, now_epoch - float(exit_epoch))
        self.last_exit = now_mono - seconds_since_exit
        stop_loss_reason = int(getattr(mt5, "DEAL_REASON_SL", -1001))
        if int(getattr(latest, "reason", -1)) == stop_loss_reason:
            self.last_error = (
                "Broker closed a managed position; the signal scanner continues "
                "under broker-controlled trading permissions."
            )

    def _refresh_day(self):
        now = datetime.now().astimezone()
        current_day = now.replace(hour=0, minute=0, second=0, microsecond=0)
        if current_day.date() != self.day_start.date():
            self.day_start = current_day
            self.daily_loss_hit = False
            self.session_stop_reason = ""

    def _apply_limits(self):
        """Publish account margin telemetry without imposing application-side guards."""
        account = mt5.account_info()
        if account is not None:
            margin = float(getattr(account, "margin", 0.0) or 0.0)
            if margin > 0:
                margin_level = float(account.equity) / margin * 100.0
                self.last_market_scan["margin_level_percent"] = round(margin_level, 2)

        # Deliberately do not stop the session, flatten baskets, enforce daily
        # loss limits, or reserve margin. Broker-side margin and stop-out rules
        # remain the only margin enforcement.

    def step(self):
        terminal = mt5.terminal_info()
        if terminal is None or not terminal.connected:
            self.last_error = "MT5 terminal connection lost; new entries paused."
            return
        self._refresh_day()
        self._sync_broker_exit_history()
        now = time.monotonic()
        if now - self.last_decision < DECISION_INTERVAL:
            return
        self.last_decision = now
        tick = mt5.symbol_info_tick(self.symbol)
        if tick is None:
            self.last_error = "Market data unavailable: MT5 has not supplied a live XAUUSD tick."
            self.last_market_scan["entry_block"] = self.last_error
            self._heartbeat()
            return

        # Keep short price history for both entry confirmation and basket exits.
        self.exit_price_samples.append((now, float(tick.bid)))
        history_cutoff = now - max(
            EXIT_TREND_LOOKBACK_SECONDS + 2.0,
            ENTRY_PRICE_CONFIRMATION_SECONDS + 1.0,
        )
        self.exit_price_samples = [
            sample for sample in self.exit_price_samples
            if sample[0] >= history_cutoff
        ]

        m1_raw = mt5.copy_rates_from_pos(self.symbol, mt5.TIMEFRAME_M1, 0, 120)
        m5_raw = mt5.copy_rates_from_pos(self.symbol, mt5.TIMEFRAME_M5, 0, 120)
        if m1_raw is None or m5_raw is None:
            self.last_error = "Market data unavailable: MT5 did not return both M1 and M5 Gold candles."
            self.last_market_scan["entry_block"] = self.last_error
            self._heartbeat()
            return
        m1 = [
            {"open": float(row["open"]), "high": float(row["high"]),
             "low": float(row["low"]), "close": float(row["close"])}
            for row in m1_raw
        ]
        m5 = [
            {"open": float(row["open"]), "high": float(row["high"]),
             "low": float(row["low"]), "close": float(row["close"])}
            for row in m5_raw
        ]
        score = market_scores(m1, m5, float(tick.bid), float(tick.ask),
                              self.previous_bid, self.previous_delta)
        if score is None:
            self.last_market_scan = {
                **self.last_market_scan,
                "entry_block": "Waiting for at least 40 M1 and 40 M5 candles plus valid M1 ATR/price data",
            }
            self._heartbeat()
            return
        buy, sell, atr, self.previous_bid, self.previous_delta = score
        info = mt5.symbol_info(self.symbol)
        spread_points = (
            (float(tick.ask) - float(tick.bid)) / float(info.point)
            if info is not None and float(info.point or 0) > 0 else 0.0
        )
        score_direction = direction_from_scores(
            buy, sell, minimum_entry_score=64, minimum_advantage=12
        )
        self.entry_signal_samples.append((now, score_direction))
        score_cutoff = now - (ENTRY_CONFIRMATION_SECONDS + 0.50)
        self.entry_signal_samples = [
            sample for sample in self.entry_signal_samples
            if sample[0] >= score_cutoff
        ]
        stable_direction = direction_from_confirmed_scores(
            self.entry_signal_samples,
            now=now,
            confirmation_seconds=ENTRY_CONFIRMATION_SECONDS,
            minimum_samples=ENTRY_CONFIRMATION_MIN_SAMPLES,
        )
        entry_price_direction = direction_from_recent_price_drift(
            self.exit_price_samples,
            now=now,
            lookback_seconds=ENTRY_PRICE_CONFIRMATION_SECONDS,
            minimum_move=float(atr) * ENTRY_PRICE_MIN_MOVE_ATR,
        )
        spread_price = float(tick.ask) - float(tick.bid)
        spread_ok = entry_spread_allowed(
            spread_price, float(atr), MAX_ENTRY_SPREAD_ATR
        )
        direction = (
            stable_direction
            if stable_direction != 0 and stable_direction == entry_price_direction and spread_ok
            else 0
        )
        exit_direction = direction_from_recent_price_drift(
            self.exit_price_samples,
            now=now,
            lookback_seconds=EXIT_TREND_LOOKBACK_SECONDS,
            minimum_move=float(atr) * EXIT_TREND_MIN_MOVE_ATR,
        )
        self.last_market_scan = {
            "buy_score": int(buy), "sell_score": int(sell),
            "signal_source": "M1_M5_scores_plus_stable_score_and_bid_confirmation",
            "score_candidate": "BUY" if score_direction > 0 else "SELL" if score_direction < 0 else "WAIT",
            "confirmed_score_signal": "BUY" if stable_direction > 0 else "SELL" if stable_direction < 0 else "WAIT",
            "entry_price_confirmation": "BUY" if entry_price_direction > 0 else "SELL" if entry_price_direction < 0 else "WAIT",
            "tick_delta": float(self.previous_delta),
            "signal_confirmation_seconds": ENTRY_CONFIRMATION_SECONDS,
            "entry_price_confirmation_seconds": ENTRY_PRICE_CONFIRMATION_SECONDS,
            "entry_pause_seconds": REENTRY_COOLDOWN,
            "exit_signal_source": "two_second_bid_price_drift",
            "exit_confirmation_seconds": EXIT_TREND_LOOKBACK_SECONDS,
            "exit_signal": "BUY" if exit_direction > 0 else "SELL" if exit_direction < 0 else "WAIT",
            "minimum_basket_hold_seconds": BASKET_MIN_HOLD_SECONDS,
            "loss_exit_minimum_age_seconds": BASKET_LOSS_INVALIDATION_SECONDS,
            "atr": float(atr), "spread_points": round(spread_points, 1),
            "spread_price": round(spread_price, 5),
            "spread_atr_ratio": round(spread_price / float(atr), 4) if atr > 0 else None,
            "spread_allowed": bool(spread_ok),
            "signal": "BUY" if direction > 0 else "SELL" if direction < 0 else "WAIT",
            "entry_block": (
                "Confirmed M1/M5 direction and one-second bid movement; submitting broker market order"
                if direction else
                "Waiting for aligned M1/M5 score consensus, one-second price confirmation, and acceptable spread"
            ),
        }
        self._manage_positions(buy, sell, atr, confirmed_direction=exit_direction)
        self._apply_limits()
        if self.disconnect_pending and not self._managed_positions():
            mt5.shutdown()
            self.disconnected = True
            return
        if self.session_active:
            if direction:
                opened = self._open_position(direction, atr)
                if not opened:
                    self.last_market_scan["entry_block"] = self.last_error or "Entry conditions not satisfied"
            else:
                self.last_error = (
                    "Waiting for confirmed M1/M5 directional scores and one-second Gold price movement. "
                    "BUY score {} / SELL score {}."
                ).format(buy, sell)
                self.last_market_scan["entry_block"] = self.last_error
        self._heartbeat()

    def dashboard(self) -> dict:
        if self.disconnected:
            return {
                "configured": True, "vps_configured": True, "vps_online": True,
                "vps_status": "ONLINE", "connected": False,
                "device": {"broker_name": self.account.get("broker_name", ""),
                           "broker_server": self.account.get("broker_server", ""),
                           "account_login": int(self.account["account_login"]),
                           "account_mode": str(self.account.get("account_mode", "real"))},
                "account": None,
                "session": {"status": "stopped"},
                "risk_config": dict(self.risk),
                "open_positions": [], "recent_deals": [],
                "disconnect_pending": True,
                "message": "MT5 account has been disconnected.",
            }
        account = mt5.account_info()
        terminal = mt5.terminal_info()
        positions = self._managed_positions()
        if account is None:
            raise RuntimeError("MT5 account telemetry is unavailable.")
        account_positions = []
        for position in positions:
            account_positions.append({
                "ticket": int(position.ticket),
                "symbol": str(position.symbol),
                "side": "BUY" if int(position.type) == int(mt5.POSITION_TYPE_BUY) else "SELL",
                "volume": float(position.volume),
                "open_price": float(position.price_open),
                "stop_loss": float(position.sl),
                "take_profit": float(position.tp),
                "profit": float(position.profit),
                "swap": float(position.swap),
                "magic_number": int(position.magic),
                "opened_at_epoch": int(position.time),
            })
        recent = []
        now = datetime.now()
        deals = mt5.history_deals_get(datetime.fromtimestamp(max(0, now.timestamp() - 30 * 86400)), now) or []
        for deal in sorted(deals, key=lambda item: int(item.time), reverse=True):
            if int(deal.magic) != MAGIC or str(deal.symbol) != self.symbol:
                continue
            recent.append({
                "deal_ticket": int(deal.ticket),
                "position_id": int(deal.position_id),
                "symbol": str(deal.symbol),
                "deal_entry": str(deal.entry),
                "deal_type": str(deal.type),
                "volume": float(deal.volume),
                "price": float(deal.price),
                "profit": float(deal.profit),
                "commission": float(deal.commission),
                "swap": float(deal.swap),
                "deal_time": datetime.fromtimestamp(int(deal.time), timezone.utc).isoformat(),
            })
            if len(recent) >= 50:
                break
        return {
            "configured": True,
            "vps_configured": True,
            "vps_online": bool(terminal and terminal.connected),
            "vps_status": "ONLINE" if terminal and terminal.connected else "OFFLINE",
            "connected": bool(terminal and terminal.connected),
            "device": {
                "broker_name": self.account.get("broker_name", ""),
                "broker_server": str(account.server),
                "account_login": int(account.login),
                "account_mode": "real" if int(account.trade_mode) == int(mt5.ACCOUNT_TRADE_MODE_REAL) else "demo",
                "symbol": self.symbol,
            },
            "account": {
                "balance": float(account.balance),
                "equity": float(account.equity),
                "margin": float(account.margin),
                "free_margin": float(account.margin_free),
                "floating_profit": float(account.profit),
                "currency": str(account.currency),
                "account_mode": "real" if int(account.trade_mode) == int(mt5.ACCOUNT_TRADE_MODE_REAL) else "demo",
                "positions": account_positions,
            },
            "session": {
                "status": "active" if self.session_active else "locked" if self.daily_loss_hit else "stopped",
                "active": bool(self.session_active),
                "target_hit": self.session_target_hit,
                "daily_loss_hit": self.daily_loss_hit,
                "stop_reason": self.session_stop_reason,
            },
            "risk_config": dict(self.risk),
            "open_positions": account_positions,
            "recent_deals": recent,
            "executions": [],
            "ai_decisions": [],
            "market_scan": dict(self.last_market_scan),
            "message": self.last_error or self.session_stop_reason or "Managed XAUUSD multi-scalper is connected and scanning live M1/M5 price movement.",
        }

    def close(self):
        mt5.shutdown()


def account_worker(connection, account, password, terminal_path, live_authorized, risk_config):
    engine = None
    faulthandler.dump_traceback_later(15, repeat=True)
    print("LM MT5 WORKER STARTUP: child process started", flush=True)
    try:
        engine = GoldScalperWorker(account, password, terminal_path, live_authorized, risk_config)
        faulthandler.cancel_dump_traceback_later()
        print("LM MT5 WORKER STARTUP: initialization complete; worker is ready", flush=True)
        connection.send({"kind": "ready", "ok": True, "data": engine.dashboard()})
        running = True
        while running:
            while connection.poll(0):
                message = connection.recv()
                request_id = message.get("id")
                action = str(message.get("action", ""))
                payload = message.get("payload") or {}
                try:
                    result = engine.command(action, payload)
                    connection.send({"id": request_id, **result})
                    if result.get("shutdown"):
                        running = False
                except Exception as exc:
                    connection.send({"id": request_id, "ok": False, "error": str(exc)})
            if not running:
                break
            try:
                engine.step()
            except Exception as exc:
                engine.last_error = "Scalper worker error: " + str(exc)[:240]
            if engine.disconnect_pending and not engine._managed_positions():
                running = False
            time.sleep(DECISION_INTERVAL)
    except Exception as exc:
        faulthandler.cancel_dump_traceback_later()
        print("LM MT5 WORKER STARTUP FAILED: {}".format(str(exc)[:400]), flush=True)
        try:
            connection.send({"kind": "ready", "ok": False, "error": str(exc)[:500]})
        except Exception:
            pass
    finally:
        faulthandler.cancel_dump_traceback_later()
        if engine is not None:
            try:
                engine.close()
            except Exception:
                pass
        try:
            connection.close()
        except Exception:
            pass
