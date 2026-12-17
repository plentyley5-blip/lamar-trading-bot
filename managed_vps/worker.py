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

from .strategy import basket_exit_reason, basket_profit_exit_allowed, direction_from_scores, market_scores

MAGIC = 26112701
DECISION_INTERVAL = 0.25
REENTRY_COOLDOWN = 8.0
STOP_OUT_REENTRY_COOLDOWN = 15.0
MAX_SPREAD_PRICE = 0.40
MAX_SPREAD_ATR_RATIO = 0.40
MAX_SLIPPAGE_POINTS = 25
VIRTUAL_RISK_ATR = 2.00  # sizing/portfolio guard only; never attached as a broker SL
MARGIN_LEVEL_EMERGENCY = 150.0
TRAIL_DISTANCE_ATR = 0.65
ENTRY_SPACING_ATR = 0.08
TRAIL_ARM_USD = 0.10
TRAIL_GIVEBACK_PERCENT = 40.0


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
        print("LM MT5 WORKER STARTUP: connecting through the authenticated MT5 installation", flush=True)
        # Attach to the already authenticated broker terminal in the desktop session.
        # The connector deliberately does not launch a fresh portable terminal copy.
        terminal_path = self.terminal_path.replace(chr(92), "/")
        ok = mt5.initialize(
            path=terminal_path,
            login=login,
            password=self.password,
            server=server,
            timeout=40000,
            portable=False,
        )
        if not ok:
            code, detail = mt5.last_error()
            print("LM MT5 WORKER STARTUP: initialize failed: {} {}".format(code, detail), flush=True)
            raise RuntimeError("MT5 initialize failed ({}): {}".format(code, detail))

        print("LM MT5 WORKER STARTUP: terminal initialize returned success; reading authenticated account", flush=True)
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

            # The daily-loss latch is intentionally sticky after a breach.
            # When the owner explicitly changes the existing Max Daily Loss
            # control, re-evaluate today's realized + floating LM P/L against
            # that new limit. Clear the latch only when the new limit genuinely
            # permits the current day's loss; otherwise keep entries locked.
            daily_lock_cleared = False
            if "max_daily_loss_percent" in payload and self.daily_loss_hit:
                self._refresh_day()
                daily_net, day_start_balance = self._daily_pnl()
                revised_limit = (
                    day_start_balance * float(self.risk["max_daily_loss_percent"]) / 100.0
                    if day_start_balance > 0 else 0.0
                )
                if day_start_balance > 0 and daily_net > -revised_limit:
                    self.daily_loss_hit = False
                    daily_lock_cleared = True
                    if self.session_stop_reason.startswith("Daily loss protection"):
                        self.session_stop_reason = ""
                    if self.last_error.startswith("Daily loss protection"):
                        self.last_error = ""
                else:
                    self.session_active = False
                    self.daily_loss_hit = True
                    self.session_stop_reason = (
                        "Daily loss lock remains active: today's LM AUTO TRADER net P/L "
                        "is {:.2f}; revised daily loss allowance is {:.2f}. "
                        "No new entries are allowed today.".format(
                            daily_net, revised_limit
                        )
                    )
                    self.last_error = self.session_stop_reason

            return {"ok": True, "data": {
                "saved": True,
                "risk_config": dict(self.risk),
                "daily_loss_hit": self.daily_loss_hit,
                "daily_lock_cleared": daily_lock_cleared,
                "session": {
                    "status": "locked" if self.daily_loss_hit else "active" if self.session_active else "stopped",
                    "active": bool(self.session_active),
                    "stop_reason": self.session_stop_reason,
                },
                "message": (
                    "Risk controls saved. Today's loss is now within the revised daily limit; "
                    "press START to begin a new session."
                    if daily_lock_cleared else
                    self.session_stop_reason if self.daily_loss_hit else
                    "All six risk controls were applied to the managed Gold engine."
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

            # Check the daily loss lock BEFORE acknowledging a successful start.
            # Previously the start command could return "started", then step()
            # immediately stopped the session in _apply_limits().
            self._refresh_day()
            daily_net, day_start_balance = self._daily_pnl()
            max_loss = day_start_balance * float(self.risk["max_daily_loss_percent"]) / 100.0
            if self.daily_loss_hit or (day_start_balance > 0 and daily_net <= -max_loss):
                self.daily_loss_hit = True
                self.session_active = False
                self.session_stop_reason = (
                    "Daily loss protection is active: today's LM AUTO TRADER loss is "
                    "{:.2f} against a {:.2f} daily limit. New entries are locked until "
                    "the next broker day.".format(abs(min(0.0, daily_net)), max_loss)
                )
                self.last_error = self.session_stop_reason
                raise RuntimeError(self.session_stop_reason)

            target_amount = self._usd_to_account(float(self.risk["profit_target_usd"]))
            if target_amount is None or not math.isfinite(float(target_amount)) or target_amount <= 0:
                raise RuntimeError(
                    "Cannot start scalping: the session profit target cannot be converted "
                    "to the MT5 account currency."
                )

            self.session_active = True
            self.session_started = datetime.now(timezone.utc)
            self.session_target_hit = False
            self.session_stop_reason = ""
            self.last_error = ""
            return {"ok": True, "data": {"session": {"status": "active", "active": True},
                                          "message": "LM AUTO TRADER Gold scalping session started and verified."}}
        if action == "stop":
            self.session_active = False
            self.session_stop_reason = "Stopped by user."
            return {"ok": True, "data": {"session": {"status": "stopped", "active": False},
                                          "message": "New entries stopped. Existing LM Gold positions remain under active profit and risk management."}}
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

    def _spread_ok(self, tick, info) -> bool:
        # Gold brokers use different quote precision (2 or 3 decimals).
        # A point-count ceiling incorrectly rejects the same $0.24 spread
        # on a 3-digit symbol while accepting it on a 2-digit symbol.
        point = float(info.point or 0)
        spread_price = float(tick.ask) - float(tick.bid)
        return point > 0 and 0 < spread_price <= MAX_SPREAD_PRICE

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

    def _calculate_volume(self, is_buy: bool, entry: float, stop: float) -> tuple[float, float]:
        """Size each basket ticket against a virtual adverse-price envelope.

        The returned price is used for risk sizing and MT5 OrderCheck only. It is
        deliberately NOT attached to the opened position as a fixed SL or TP.
        """
        account = mt5.account_info()
        info = mt5.symbol_info(self.symbol)
        if account is None or info is None:
            self.last_error = "Entry paused: MT5 account or Gold contract details are unavailable."
            return 0.0, stop
        equity_usd = self._money_to_usd(float(account.equity))
        if equity_usd is None or equity_usd < 5.0:
            self.last_error = "Entry paused: the backend minimum operating equity is $5 USD."
            return 0.0, stop

        # Risk scales with live equity and remains bounded. Use the configured
        # percentage directly, with a hard 1% equity ceiling per entry. Aggregate
        # basket risk is separately checked against remaining daily-loss capacity.
        configured_budget_usd = (
            equity_usd * float(self.risk["risk_per_trade"]) / 100.0
        )
        hard_budget_usd = equity_usd * 0.01
        risk_cash_usd = min(configured_budget_usd, hard_budget_usd)
        risk_cash = self._usd_to_account(risk_cash_usd)
        if risk_cash is None or not math.isfinite(float(risk_cash)) or risk_cash <= 0:
            self.last_error = "Entry paused: USD/account-currency risk conversion is unavailable."
            return 0.0, stop

        order_type = mt5.ORDER_TYPE_BUY if is_buy else mt5.ORDER_TYPE_SELL
        step = float(info.volume_step or 0)
        minimum = float(info.volume_min or 0)
        maximum = min(float(info.volume_max or 0), float(self.risk["max_lot"]))
        if step <= 0 or minimum <= 0 or maximum < minimum:
            self.last_error = "Entry paused: broker minimum lot exceeds the Maximum Lot Per Entry setting."
            return 0.0, stop

        one_lot_loss = mt5.order_calc_profit(order_type, self.symbol, 1.0, entry, stop)
        if one_lot_loss is None or not math.isfinite(float(one_lot_loss)) or float(one_lot_loss) >= 0:
            self.last_error = "Entry paused: broker could not calculate the virtual-risk calculation."
            return 0.0, stop

        requested = min(risk_cash / abs(float(one_lot_loss)), maximum)
        digits = max(0, min(8, len(str(step).split(".")[-1].rstrip("0"))))
        volume = round(math.floor((requested + 1e-10) / step) * step, digits)
        final_stop = stop

        # Do not leave a $5 account dormant just because its risk-sized volume
        # rounds below the broker minimum. Try the broker minimum lot with a
        # tighter SL, but never exceed the user's risk budget or broker stop level.
        if volume < minimum:
            volume = minimum
            probe_price = entry - 1.0 if is_buy else entry + 1.0
            probe_loss = mt5.order_calc_profit(order_type, self.symbol, volume, entry, probe_price)
            if probe_loss is None or not math.isfinite(float(probe_loss)) or float(probe_loss) >= 0:
                self.last_error = "Entry paused: broker minimum-lot risk could not be calculated."
                return 0.0, stop
            loss_per_price = abs(float(probe_loss))
            allowed_distance = float(risk_cash) / loss_per_price if loss_per_price > 0 else 0.0
            point = float(info.point or 0)
            risk_tick = mt5.symbol_info_tick(self.symbol)
            market_spread = (
                max(0.0, float(risk_tick.ask) - float(risk_tick.bid))
                if risk_tick is not None else 0.0
            )
            broker_min_distance = market_spread + max(
                float(info.trade_stops_level or 0) * point * 1.5,
                float(getattr(info, "trade_freeze_level", 0) or 0) * point,
                point * 2.0,
            )
            planned_distance = abs(entry - stop)
            # Never compress the planned virtual risk envelope into a tiny stop just
            # to force the broker minimum lot through. The minimum-lot fallback
            # must retain at least 75% of the planned distance and clear the
            # live spread plus the broker's stop/freeze constraints.
            minimum_quality_distance = max(
                broker_min_distance,
                planned_distance * 0.75,
            )
            adjusted_distance = min(planned_distance, allowed_distance)
            if point <= 0 or adjusted_distance < minimum_quality_distance:
                minimum_stop = (
                    entry - minimum_quality_distance
                    if is_buy else entry + minimum_quality_distance
                )
                minimum_loss = mt5.order_calc_profit(
                    order_type, self.symbol, minimum, entry, minimum_stop
                )
                minimum_loss_usd = (
                    self._money_to_usd(abs(float(minimum_loss)))
                    if minimum_loss is not None else None
                )
                required_text = (
                    "${:.2f}".format(minimum_loss_usd)
                    if minimum_loss_usd is not None else "unavailable"
                )
                self.last_error = (
                    "ENTRY BLOCKED BY RISK: broker minimum {} lot with a protective "
                    "stop retaining at least 75% of planned ATR distance requires about {}; "
                    "your saved per-trade budget is "
                    "${:.2f}. No order was sent. Change Risk Per Trade only if "
                    "that potential loss is acceptable for this account.".format(
                        minimum, required_text, risk_cash_usd
                    )
                )
                return 0.0, stop
            # Round the SL toward entry, never away from it. Normal round()
            # can widen the stop by half a quote increment and push the
            # projected loss above the configured budget on small accounts.
            price_scale = 10 ** int(info.digits)
            raw_stop = entry - adjusted_distance if is_buy else entry + adjusted_distance
            if is_buy:
                final_stop = math.ceil(raw_stop * price_scale - 1e-10) / price_scale
            else:
                final_stop = math.floor(raw_stop * price_scale + 1e-10) / price_scale

        projected_loss = mt5.order_calc_profit(order_type, self.symbol, volume, entry, final_stop)
        projected_loss_value = (
            float(projected_loss) if projected_loss is not None else None
        )
        if (
            projected_loss_value is None
            or not math.isfinite(projected_loss_value)
            or projected_loss_value >= 0
            or abs(projected_loss_value) > float(risk_cash) * 1.002
        ):
            loss_account = (
                abs(projected_loss_value)
                if projected_loss_value is not None and math.isfinite(projected_loss_value)
                else None
            )
            loss_usd = self._money_to_usd(loss_account) if loss_account is not None else None
            loss_text = (
                "{:.4f} {}".format(loss_account, account.currency)
                if loss_account is not None else "unavailable"
            )
            loss_usd_text = (
                " (${:.4f} USD)".format(loss_usd)
                if loss_usd is not None else ""
            )
            budget_text = "{:.4f} {}".format(float(risk_cash), account.currency)
            self.last_market_scan.update({
                "risk_budget_account": round(float(risk_cash), 6),
                "risk_budget_usd": round(float(risk_cash_usd), 6),
                "projected_virtual_loss_account": round(loss_account, 6) if loss_account is not None else None,
                "projected_virtual_loss_usd": round(loss_usd, 6) if loss_usd is not None else None,
                "entry_price": round(float(entry), int(info.digits)),
                "virtual_risk_price": round(float(final_stop), int(info.digits)),
                "volume_checked": float(volume),
            })
            self.last_error = (
                "ENTRY BLOCKED BY RISK CALCULATION: volume={} {}, entry={:.{digits}f}, "
                "virtual risk price={:.{digits}f}; MT5 projected virtual adverse loss={}{}; saved risk budget={}. "
                "No order was sent. Check broker contract size, quote precision and "
                "the saved Risk Per Trade setting.".format(
                    volume, self.symbol, entry, final_stop, loss_text, loss_usd_text,
                    budget_text, digits=int(info.digits)
                )
            )
            return 0.0, stop

        # OrderCalcMargin has returned None with an unhelpful IPC status on
        # this broker's XAUUSDm contract. OrderCheck evaluates the complete
        # market request against the authenticated account and returns the
        # projected post-trade margin and remaining free margin.
        check_request = {
            "action": mt5.TRADE_ACTION_DEAL,
            "symbol": self.symbol,
            "volume": float(volume),
            "type": order_type,
            "price": float(entry),
            "deviation": MAX_SLIPPAGE_POINTS,
            "magic": MAGIC,
            "comment": "LM-AUTO-GOLD-SCALPER-CHECK",
            "type_time": mt5.ORDER_TIME_GTC,
            "type_filling": self._type_filling(info),
            "sl": float(final_stop),
        }
        check_result = mt5.order_check(check_request)
        if check_result is None:
            self.last_error = (
                "ENTRY BLOCKED: MT5 order_check returned no result for {} lot on {}. "
                "MT5 last_error={} contract_size={} trade_calc_mode={} leverage={} "
                "equity={} free_margin={}. No order was sent.".format(
                    volume, self.symbol, mt5.last_error(),
                    getattr(info, "trade_contract_size", "unknown"),
                    getattr(info, "trade_calc_mode", "unknown"),
                    getattr(account, "leverage", "unknown"),
                    account.equity, account.margin_free
                )
            )
            return 0.0, stop

        check = _as_dict(check_result)
        check_retcode = int(check.get("retcode", -1))
        check_comment = str(check.get("comment", ""))[:180]
        total_margin_after = float(check.get("margin", 0.0) or 0.0)
        free_margin_after = float(check.get("margin_free", 0.0) or 0.0)
        current_margin = float(account.margin)
        free_margin_before = float(account.margin_free)
        additional_margin = max(0.0, total_margin_after - current_margin)
        reserved_free_margin = free_margin_before * 0.30

        self.last_market_scan.update({
            "margin_required": round(additional_margin, 2),
            "margin_total_after": round(total_margin_after, 2),
            "free_margin": round(free_margin_before, 2),
            "free_margin_after": round(free_margin_after, 2),
            "minimum_free_margin_reserve": round(reserved_free_margin, 2),
            "minimum_lot": float(minimum),
            "leverage": int(getattr(account, "leverage", 0) or 0),
            "margin_check_retcode": check_retcode,
            "margin_check_comment": check_comment,
        })

        if check_retcode != 0:
            self.last_error = (
                "BROKER ORDER CHECK REJECTED: retcode={} comment='{}'. "
                "Projected margin after request={:.2f} {}, projected free margin={:.2f} {}. "
                "Gold={} volume={} leverage={}x. MT5 did not receive an order.".format(
                    check_retcode, check_comment, total_margin_after, account.currency,
                    free_margin_after, account.currency, self.symbol, volume,
                    int(getattr(account, "leverage", 0) or 0)
                )
            )
            return 0.0, stop

        if not math.isfinite(total_margin_after) or not math.isfinite(free_margin_after):
            self.last_error = (
                "ENTRY BLOCKED: MT5 order_check returned invalid margin figures "
                "(margin={}, free_margin_after={}). No order was sent.".format(
                    total_margin_after, free_margin_after
                )
            )
            return 0.0, stop

        if free_margin_after < reserved_free_margin:
            shortfall = reserved_free_margin - free_margin_after
            self.last_error = (
                "ENTRY BLOCKED BY MARGIN RESERVE: {} lot {} leaves {:.2f} {} free margin; "
                "the 30% reserve requires {:.2f} {}. Reserve shortfall={:.2f} {}. "
                "Total margin after order={:.2f} {}; broker check='{}'. No order was sent.".format(
                    volume, self.symbol, free_margin_after, account.currency,
                    reserved_free_margin, account.currency, shortfall, account.currency,
                    total_margin_after, account.currency, check_comment
                )
            )
            return 0.0, stop
        self.last_market_scan["margin_shortfall"] = 0.0
        return volume, final_stop

    def _type_filling(self, info):
        flags = int(getattr(info, "filling_mode", 0))
        if flags & int(getattr(mt5, "SYMBOL_FILLING_IOC", 2)):
            return mt5.ORDER_FILLING_IOC
        if flags & int(getattr(mt5, "SYMBOL_FILLING_FOK", 1)):
            return mt5.ORDER_FILLING_FOK
        return mt5.ORDER_FILLING_RETURN

    def _send_market_order(self, is_buy: bool, volume: float, stop: float = 0.0,
                           take_profit: float = 0.0,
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
        if stop > 0:
            request["sl"] = float(stop)
        if take_profit > 0:
            request["tp"] = float(take_profit)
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
        """Minimum observed net P/L before the worker intentionally closes a ticket."""
        cushion = self._usd_to_account(0.25)
        cushion = float(cushion) if cushion is not None and cushion > 0 else 0.25
        # Net P/L already contains the opening commission; add an estimate of
        # the closing-side commission so the exit is not triggered at gross BE.
        return cushion + self._position_entry_commission(position)

    def _minimum_profit_stop(self, position) -> float | None:
        """Calculate a broker-side stop whose projected profit covers a net cushion."""
        info = mt5.symbol_info(self.symbol)
        if info is None:
            return None
        point = float(info.point or 0)
        if point <= 0:
            return None

        is_buy = int(position.type) == int(mt5.POSITION_TYPE_BUY)
        entry = float(position.price_open)
        order_type = mt5.ORDER_TYPE_BUY if is_buy else mt5.ORDER_TYPE_SELL
        probe = entry + 1.0 if is_buy else entry - 1.0
        probe_profit = mt5.order_calc_profit(
            order_type, self.symbol, float(position.volume), entry, probe
        )
        if (
            probe_profit is None
            or not math.isfinite(float(probe_profit))
            or float(probe_profit) <= 0
        ):
            return None

        # Position P/L already reflects recorded entry commission and swap.
        # Add a further buffer for likely close-side costs before moving SL.
        required_gross = (
            self._position_close_floor(position)
            + self._position_entry_commission(position)
            + max(0.0, -float(getattr(position, "swap", 0.0) or 0.0))
        )
        price_distance = required_gross / abs(float(probe_profit))
        broker_distance = max(
            point * 2.0,
            float(info.trade_stops_level or 0) * point,
            float(getattr(info, "trade_freeze_level", 0) or 0) * point,
        )
        distance = max(price_distance, broker_distance)
        scale = 10 ** int(info.digits)
        raw = entry + distance if is_buy else entry - distance
        return (
            math.ceil(raw * scale - 1e-10) / scale
            if is_buy else math.floor(raw * scale + 1e-10) / scale
        )

    def _move_to_break_even(self, position, net_profit: float) -> bool:
        """Move the broker-side SL beyond entry only after a net-profit buffer."""
        if net_profit < self._position_close_floor(position):
            return False

        info = mt5.symbol_info(self.symbol)
        tick = mt5.symbol_info_tick(self.symbol)
        if info is None or tick is None:
            return False
        point = float(info.point or 0)
        if point <= 0:
            return False

        is_buy = int(position.type) == int(mt5.POSITION_TYPE_BUY)
        target_sl = self._minimum_profit_stop(position)
        if target_sl is None or target_sl <= 0:
            return False
        current_price = float(tick.bid if is_buy else tick.ask)
        minimum_gap = max(
            float(info.trade_stops_level or 0),
            float(getattr(info, "trade_freeze_level", 0) or 0),
        ) * point
        if is_buy and current_price - target_sl < minimum_gap:
            return False
        if not is_buy and target_sl - current_price < minimum_gap:
            return False

        old_sl = float(position.sl or 0)
        if is_buy and old_sl >= target_sl - point:
            return True
        if not is_buy and old_sl > 0 and old_sl <= target_sl + point:
            return True

        request = {
            "action": mt5.TRADE_ACTION_SLTP,
            "symbol": self.symbol,
            "position": int(position.ticket),
            "sl": target_sl,
            "tp": float(position.tp or 0),
        }
        result = mt5.order_send(request)
        if result is not None and int(result.retcode) in (
            int(mt5.TRADE_RETCODE_DONE),
            int(getattr(mt5, "TRADE_RETCODE_NO_CHANGES", 10025)),
        ):
            return True
        if result is not None:
            self.last_error = "Break-even stop update rejected by MT5: {}".format(result.retcode)
        return False

    def _trail_position(self, position, atr: float, net_profit: float) -> bool:
        """Ratchet the broker-side stop behind favourable live price movement."""
        arm = self._usd_to_account(TRAIL_ARM_USD)
        if arm is None or net_profit < arm or atr <= 0:
            return False
        info = mt5.symbol_info(self.symbol)
        tick = mt5.symbol_info_tick(self.symbol)
        if info is None or tick is None:
            return False
        point = float(info.point or 0)
        if point <= 0:
            return False
        is_buy = int(position.type) == int(mt5.POSITION_TYPE_BUY)
        current = float(tick.bid if is_buy else tick.ask)
        gap = max(
            atr * TRAIL_DISTANCE_ATR,
            float(info.trade_stops_level or 0) * point,
            float(getattr(info, "trade_freeze_level", 0) or 0) * point,
        )
        candidate = current - gap if is_buy else current + gap
        minimum_profit_stop = self._minimum_profit_stop(position)
        if minimum_profit_stop is None:
            return False
        candidate = (
            max(candidate, minimum_profit_stop)
            if is_buy else min(candidate, minimum_profit_stop)
        )
        candidate = round(candidate, int(info.digits))
        old_sl = float(position.sl or 0)
        # A trailing stop may only tighten protection; it must never widen risk.
        if is_buy:
            if candidate <= 0 or candidate >= current or (old_sl > 0 and candidate <= old_sl + point):
                return False
        else:
            if candidate <= current or (old_sl > 0 and candidate >= old_sl - point):
                return False
        request = {
            "action": mt5.TRADE_ACTION_SLTP,
            "symbol": self.symbol,
            "position": int(position.ticket),
            "sl": candidate,
            "tp": float(position.tp or 0),
        }
        result = mt5.order_send(request)
        if result is not None and int(result.retcode) in (
            int(mt5.TRADE_RETCODE_DONE),
            int(getattr(mt5, "TRADE_RETCODE_NO_CHANGES", 10025)),
        ):
            return True
        if result is not None:
            self.last_error = "Trailing stop update rejected by MT5: {}".format(result.retcode)
        return False

    def _manage_positions(self, buy_score: int, sell_score: int, atr: float):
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

            # The basket target is a small USD amount converted to the
            # account currency. It is evaluated on aggregate net P/L, not
            # by closing one green position while the rest of the basket
            # remains red.
            target = self._usd_to_account(0.10)
            profit_target = float(target) if target is not None else 0.0
            exit_reason = basket_exit_reason(
                side=side,
                age_seconds=youngest_age,
                net_profit=basket_net,
                peak_profit=peak,
                buy_score=buy_score,
                sell_score=sell_score,
                adverse_move_atr=adverse_move_atr,
                profit_target=profit_target,
            )

            if exit_reason:
                labels = {
                    "close_profitable_basket":
                        "combined basket reached its net scalp target",
                    "secure_basket_profit_on_reversal":
                        "confirmed opposing signal; secure combined basket profit",
                    "secure_basket_profit_after_giveback":
                        "combined basket profit protection after giveback",
                }
                reason = labels.get(exit_reason, exit_reason)
                total_close_floor = sum(
                    self._position_close_floor(position) for position in basket
                )
                if basket_profit_exit_allowed(
                    basket_net,
                    total_close_floor,
                    profit_target,
                ):
                    # Close the whole same-direction group together. This
                    # prevents green tickets leaving isolated red leftovers.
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
                else:
                    account = mt5.account_info()
                    currency = account.currency if account is not None else ""
                    self.last_error = (
                        "Basket exit detected; waiting for combined net P/L to cover "
                        "estimated closing costs: {:.2f} / {:.2f} {}."
                    ).format(basket_net, total_close_floor, currency)

            # No fixed per-ticket SL/TP or broker-side break-even/trailing
            # orders are used. The worker manages the full basket through
            # net-profit, reversal and peak-giveback exits plus account guards.

    def _open_position(self, direction: int, atr: float) -> bool:
        if not self.session_active or self.session_target_hit or self.daily_loss_hit:
            return False
        account = mt5.account_info()
        info = mt5.symbol_info(self.symbol)
        tick = mt5.symbol_info_tick(self.symbol)
        if account is None or info is None or tick is None:
            self.last_error = "Entry blocked: MT5 account, Gold contract or live tick is unavailable."
            return False
        terminal = mt5.terminal_info()
        if terminal is None or not terminal.connected:
            self.last_error = "Entry blocked: MT5 terminal is not connected to the broker."
            return False
        if not bool(getattr(terminal, "trade_allowed", False)):
            self.last_error = "Entry blocked: MT5 terminal Algo Trading / external Python trading permission is OFF."
            return False
        if not bool(getattr(account, "trade_allowed", False)):
            self.last_error = "Entry blocked: broker account does not currently permit trading."
            return False
        if not bool(getattr(account, "trade_expert", True)):
            self.last_error = "Entry blocked: broker account has disabled expert/automated trading."
            return False
        trade_mode = int(getattr(info, "trade_mode", 0))
        disabled = int(getattr(mt5, "SYMBOL_TRADE_MODE_DISABLED", 0))
        close_only = int(getattr(mt5, "SYMBOL_TRADE_MODE_CLOSEONLY", 3))
        long_only = int(getattr(mt5, "SYMBOL_TRADE_MODE_LONGONLY", 1))
        short_only = int(getattr(mt5, "SYMBOL_TRADE_MODE_SHORTONLY", 2))
        if trade_mode in (disabled, close_only):
            self.last_error = "Entry blocked: broker currently disables new Gold entries for {}.".format(self.symbol)
            return False
        if direction > 0 and trade_mode == short_only:
            self.last_error = "Entry blocked: broker currently allows SELL only on {}.".format(self.symbol)
            return False
        if direction < 0 and trade_mode == long_only:
            self.last_error = "Entry blocked: broker currently allows BUY only on {}.".format(self.symbol)
            return False
        spread_price = float(tick.ask) - float(tick.bid)
        if not self._spread_ok(tick, info):
            spread_points = spread_price / max(float(info.point or 0), 1e-12)
            self.last_error = (
                "Entry blocked: Gold spread {:.5f} ({:.1f} points) exceeds the "
                "${:.2f} price limit.".format(spread_price, spread_points, MAX_SPREAD_PRICE)
            )
            return False
        if atr <= 0 or spread_price > atr * MAX_SPREAD_ATR_RATIO:
            self.last_error = (
                "Entry blocked: live Gold spread {:.5f} is too large relative to "
                "the current M1 ATR {:.5f}; waiting for a cleaner, lower-cost entry."
            ).format(spread_price, atr)
            return False
        managed = self._managed_positions()
        if len(managed) >= int(self.risk["max_open_positions"]):
            self.last_error = "Entry blocked: Maximum Open Positions limit ({}) reached.".format(self.risk["max_open_positions"])
            return False
        entries_today = self._daily_entries()
        if entries_today >= int(self.risk["max_trades_per_day"]):
            self.last_error = "Entry blocked: Maximum Trades Per Day limit ({}) reached.".format(self.risk["max_trades_per_day"])
            return False
        cooldown_left = max(
            REENTRY_COOLDOWN - (time.monotonic() - self.last_entry),
            REENTRY_COOLDOWN - (time.monotonic() - self.last_exit),
        )
        cooldown_left = max(
            cooldown_left,
            self.stopout_cooldown_until - time.monotonic(),
        )
        if cooldown_left > 0:
            self.last_error = (
                "Entry pacing: {:.1f}s cooldown after the previous entry/exit "
                "or broker stop-out.".format(cooldown_left)
            )
            return False
        is_buy = direction > 0
        # On netting accounts, an opposite order would reduce/reverse the same
        # broker position. Wait for the old side to flatten; hedging accounts
        # may hold both sides while an old losing trade remains protected.
        hedging = int(account.margin_mode) == int(mt5.ACCOUNT_MARGIN_MODE_RETAIL_HEDGING)
        if not hedging and any(
            (is_buy and int(p.type) == int(mt5.POSITION_TYPE_SELL))
            or (not is_buy and int(p.type) == int(mt5.POSITION_TYPE_BUY))
            for p in managed
        ):
            self.last_error = "Entry blocked: netting account must flatten the opposite Gold position first."
            return False

        # Respect the existing max-position and max-trades controls, but on
        # a hedging account place a same-direction batch from one confirmed
        # signal. This reproduces the basket-style execution visible in the
        # supplied video without bypassing per-order or aggregate daily risk.
        same_side = [
            p for p in managed
            if int(p.type) == (
                int(mt5.POSITION_TYPE_BUY)
                if is_buy else int(mt5.POSITION_TYPE_SELL)
            )
        ]
        if same_side:
            last = max(same_side, key=lambda item: int(item.time))
            if abs(
                (float(tick.ask if is_buy else tick.bid))
                - float(last.price_open)
            ) < atr * ENTRY_SPACING_ATR:
                self.last_error = (
                    "Entry pacing: price has not moved far enough from "
                    "the latest same-side basket entry."
                )
                return False

        position_slots = max(
            0,
            int(self.risk["max_open_positions"]) - len(managed),
        )
        trade_slots = max(
            0,
            int(self.risk["max_trades_per_day"]) - entries_today,
        )
        batch_limit = min(position_slots, trade_slots)
        if not hedging:
            # A netting account holds one symbol position, not separate
            # position tickets, so keep its execution to one order.
            batch_limit = min(batch_limit, 1)
        if batch_limit <= 0:
            self.last_error = "Entry blocked: no remaining position or daily trade slots."
            return False

        # Reserve daily risk for existing basket tickets using the same
        # virtual adverse-price envelope. Position.sl is intentionally zero.
        daily_net, day_start_balance = self._daily_pnl()
        daily_loss_limit = (
            day_start_balance
            * float(self.risk["max_daily_loss_percent"]) / 100.0
        )
        remaining_daily_risk = max(0.0, daily_loss_limit + daily_net)
        risk_info = mt5.symbol_info(self.symbol)
        risk_tick = mt5.symbol_info_tick(self.symbol)
        risk_gap = 0.0
        if risk_info is not None and risk_tick is not None:
            risk_point = float(risk_info.point or 0.0)
            risk_spread = max(0.0, float(risk_tick.ask) - float(risk_tick.bid))
            risk_gap = max(
                float(risk_info.trade_stops_level or 0) * risk_point * 1.5,
                float(getattr(risk_info, "trade_freeze_level", 0) or 0) * risk_point,
                risk_point * 2.0,
            ) + risk_spread
        virtual_distance = max(atr * VIRTUAL_RISK_ATR, risk_gap)
        for position in managed:
            position_is_buy = int(position.type) == int(mt5.POSITION_TYPE_BUY)
            virtual_exit = (
                float(position.price_open) - virtual_distance
                if position_is_buy
                else float(position.price_open) + virtual_distance
            )
            close_type = mt5.ORDER_TYPE_SELL if position_is_buy else mt5.ORDER_TYPE_BUY
            virtual_loss = mt5.order_calc_profit(
                close_type,
                self.symbol,
                float(position.volume),
                float(position.price_open),
                virtual_exit,
            )
            if virtual_loss is None or not math.isfinite(float(virtual_loss)):
                remaining_daily_risk = 0.0
                break
            if float(virtual_loss) < 0:
                remaining_daily_risk -= abs(float(virtual_loss))
        remaining_daily_risk = max(0.0, remaining_daily_risk)

        order_type = mt5.ORDER_TYPE_BUY if is_buy else mt5.ORDER_TYPE_SELL
        opened = 0
        total_projected_risk = 0.0
        for batch_index in range(batch_limit):
            live_tick = mt5.symbol_info_tick(self.symbol)
            live_info = mt5.symbol_info(self.symbol)
            if live_tick is None or live_info is None:
                self.last_error = "Basket paused: live Gold pricing became unavailable."
                break

            live_spread = float(live_tick.ask) - float(live_tick.bid)
            if (
                not self._spread_ok(live_tick, live_info)
                or atr <= 0
                or live_spread > atr * MAX_SPREAD_ATR_RATIO
            ):
                self.last_error = (
                    "Basket paused: Gold spread widened beyond the "
                    "price/ATR entry filter."
                )
                break

            entry = float(live_tick.ask if is_buy else live_tick.bid)
            point = float(live_info.point or 0)
            digits = int(live_info.digits)
            broker_gap = max(
                float(live_info.trade_stops_level or 0) * point * 1.5,
                float(getattr(live_info, "trade_freeze_level", 0) or 0) * point,
                point * 2.0,
            )
            # A virtual adverse-price envelope sizes the lot and reserves
            # portfolio risk. It is not attached to the broker position.
            virtual_risk_distance = max(
                atr * VIRTUAL_RISK_ATR,
                live_spread + broker_gap,
            )
            virtual_risk_price = round(
                entry - virtual_risk_distance if is_buy else entry + virtual_risk_distance,
                digits,
            )
            if virtual_risk_price <= 0:
                self.last_error = "Basket entry blocked: virtual risk envelope is invalid."
                break

            volume, virtual_risk_price = self._calculate_volume(
                is_buy, entry, virtual_risk_price
            )
            if volume <= 0:
                if not self.last_error:
                    self.last_error = (
                        "Basket entry blocked: no broker-valid minimum-lot size "
                        "fits the saved per-trade risk and margin settings."
                    )
                break

            projected = mt5.order_calc_profit(
                order_type, self.symbol, float(volume), entry, float(virtual_risk_price)
            )
            if (
                projected is None
                or not math.isfinite(float(projected))
                or float(projected) >= 0
            ):
                self.last_error = (
                    "Basket entry blocked: broker could not verify the "
                    "projected virtual adverse-loss amount."
                )
                break

            projected_risk = abs(float(projected))
            if total_projected_risk + projected_risk > remaining_daily_risk:
                self.last_error = (
                    "BASKET BLOCKED BY DAILY RISK: adding order {} would require "
                    "{:.2f} {} of projected stop risk; only {:.2f} {} remains "
                    "under the configured Max Daily Loss limit. No additional "
                    "order was sent.".format(
                        batch_index + 1,
                        total_projected_risk + projected_risk,
                        account.currency,
                        remaining_daily_risk,
                        account.currency,
                    )
                )
                break

            # Deliberately send no fixed stop-loss and no fixed take-profit.
            # Basket profit exits and account-level emergency guards manage it.
            result = self._send_market_order(
                is_buy, volume, 0.0, 0.0
            )
            if result is None or int(result.retcode) not in (
                int(mt5.TRADE_RETCODE_DONE),
                int(mt5.TRADE_RETCODE_DONE_PARTIAL),
            ):
                code = getattr(result, "retcode", "NO_RESULT") if result else "NO_RESULT"
                comment = (
                    str(getattr(result, "comment", ""))[:160]
                    if result else str(mt5.last_error())
                )
                self.last_error = (
                    "MT5 rejected basket order {}: retcode={} comment={}".format(
                        batch_index + 1, code, comment
                    )
                )
                break

            opened += 1
            total_projected_risk += projected_risk
            self.last_entry = time.monotonic()
            self.last_market_scan["basket_entries_opened"] = opened
            self.last_market_scan["basket_entries_limit"] = batch_limit
            self.last_market_scan["basket_projected_risk"] = round(
                total_projected_risk, 4
            )

        if opened:
            if opened < batch_limit and self.last_error:
                self.last_error = (
                    "Basket partially opened: {} of {} orders sent. {}".format(
                        opened, batch_limit, self.last_error
                    )
                )
            else:
                self.last_error = (
                    "Same-direction Gold basket opened: {} order(s); "
                    "aggregate basket profit/risk management is active.".format(
                        opened
                    )
                )
            return True

        return False

    def _sync_broker_exit_history(self):
        """Apply a cooldown when MT5 closes a managed position broker-side.

        A broker SL does not pass through _close_position(), so the old
        software-only last_exit timestamp missed it and allowed immediate
        re-entry after a stop-out.
        """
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
            remaining = max(0.0, STOP_OUT_REENTRY_COOLDOWN - seconds_since_exit)
            self.stopout_cooldown_until = max(
                self.stopout_cooldown_until,
                now_mono + remaining,
            )
            self.last_error = (
                "Broker stop-loss recorded. Re-entry is cooling down for {:.0f}s "
                "to prevent immediate repeat entries.".format(remaining)
            )

    def _refresh_day(self):
        now = datetime.now().astimezone()
        current_day = now.replace(hour=0, minute=0, second=0, microsecond=0)
        if current_day.date() != self.day_start.date():
            self.day_start = current_day
            self.daily_loss_hit = False
            self.session_stop_reason = ""

    def _apply_limits(self):
        daily_net, day_start_balance = self._daily_pnl()
        max_loss = day_start_balance * float(self.risk["max_daily_loss_percent"]) / 100.0
        if day_start_balance > 0 and daily_net <= -max_loss:
            self.daily_loss_hit = True
            self.session_active = False
            self.session_stop_reason = (
                "Daily loss guard reached: today's LM AUTO TRADER net loss is "
                "{:.2f}; configured limit is {:.2f}. The managed basket is "
                "being flattened and new entries are locked until the next broker day.".format(
                    abs(min(0.0, daily_net)), max_loss
                )
            )
            self.last_error = self.session_stop_reason
            self._close_all("daily loss emergency basket flatten")

        account = mt5.account_info()
        if account is not None and float(getattr(account, "margin", 0.0) or 0.0) > 0:
            margin_level = float(account.equity) / float(account.margin) * 100.0
            self.last_market_scan["margin_level_percent"] = round(margin_level, 2)
            if margin_level <= MARGIN_LEVEL_EMERGENCY and self._managed_positions():
                self.daily_loss_hit = True
                self.session_active = False
                self.session_stop_reason = (
                    "Emergency margin protection activated at {:.2f}% margin level. "
                    "Managed basket positions are being flattened; new entries are "
                    "locked until the next broker day.".format(margin_level)
                )
                self.last_error = self.session_stop_reason
                self._close_all("emergency margin protection")

        if self.session_target_hit:
            self.session_active = False
            self.session_stop_reason = "Session profit target reached; new entries are stopped."
            self.last_error = self.session_stop_reason
            # Leave remaining positions under profit-first management instead
            # of force-liquidating any red ticket.
        elif self.session_active and self.session_started is not None:
            session_net = self._session_pnl()
            target = self._usd_to_account(float(self.risk["profit_target_usd"]))
            if target is None:
                self.session_stop_reason = "Account-currency conversion for the USD session target is unavailable. New entries paused."
                self.last_error = self.session_stop_reason
                self.session_active = False
            elif session_net >= target:
                self.session_target_hit = True
                self.session_active = False
                self.session_stop_reason = "Session profit target reached; new entries are stopped."
                self.last_error = self.session_stop_reason
                # Existing positions continue under profit-first management.
                # Never force-close a ticket whose own net P/L is negative.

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
        direction = direction_from_scores(buy, sell)
        self.last_market_scan = {
            "buy_score": int(buy), "sell_score": int(sell),
            "atr": float(atr), "spread_points": round(spread_points, 1),
            "spread_price": round(float(tick.ask) - float(tick.bid), 5),
            "signal": "BUY" if direction > 0 else "SELL" if direction < 0 else "WAIT",
            "entry_block": "Signal found; evaluating broker, risk and position limits" if direction else
                "No directional edge yet; continuously scanning developing price movement",
        }
        self._manage_positions(buy, sell, atr)
        self._apply_limits()
        if self.disconnect_pending and not self._managed_positions():
            mt5.shutdown()
            self.disconnected = True
            return
        if self.session_active and not self.session_target_hit and not self.daily_loss_hit:
            direction = direction_from_scores(buy, sell)
            if direction:
                opened = self._open_position(direction, atr)
                if not opened:
                    self.last_market_scan["entry_block"] = self.last_error or "Entry conditions not satisfied"
            else:
                self.last_error = "Scanning: BUY {} / SELL {}. No developing directional edge yet.".format(buy, sell)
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
