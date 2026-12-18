"""Isolated MT5 trading worker. One process and one portable terminal per account.

This file is imported only by the Windows managed VPS service. It is not loaded
by the Vercel serverless functions.
"""
from __future__ import annotations

import faulthandler
import math
import time
from collections import deque
from datetime import datetime, timezone
from typing import Any

import MetaTrader5 as mt5

from .settings import validate_risk_settings
from .strategy import (
    balance_equity_entry_plan,
    basket_exit_reason,
    basket_profit_exit_allowed,
    broker_emergency_stop_price,
    confirmed_spike_entry_direction,
    entry_spread_allowed,
    direction_from_micro_spike,
    direction_from_recent_price_drift,
    consecutive_loss_streak,
    effective_basket_order_count,
    market_scores,
    pending_spike_entry_is_current,
    risk_limited_volume,
    direction_from_scores,
    m1_ema_rsi_momentum_signal,
    within_trading_hours,
)

MAGIC = 26112701
DECISION_INTERVAL = 0.25
REENTRY_COOLDOWN = 0.25
MAX_SLIPPAGE_POINTS = 25
RISK_CHECK_INTERVAL = 3.0
MAX_CONSECUTIVE_LOSING_BASKETS = 3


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
        self.last_risk_check = 0.0
        self.last_heartbeat = 0.0
        self.previous_bid = 0.0
        self.previous_delta = 0.0
        # Short rolling mid-price history for detecting distinct M1 micro-spikes.
        # A new same-direction entry is armed only after tick momentum goes neutral
        # or reverses, preventing repeated orders on every tick of one continuous burst.
        self.tick_samples = deque(maxlen=96)
        self.last_spike_direction = 0
        # Retain an opposite-direction spike briefly while the prior basket closes.
        # This allows the next basket to launch on the next scan instead of losing
        # the reversal event to the one-basket-at-a-time rule.
        self.pending_spike_direction = 0
        self.pending_spike_time = 0.0
        self.exit_price_samples = deque(maxlen=64)
        self.peak_profit = {}
        self.peak_basket_profit = {}
        self.entry_commission_cache = {}
        self.basket_reference_balance = 0.0
        self.active_basket_comment = ""
        self.last_entry_signal_bar = 0
        self.last_entry_signal_direction = 0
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
        return validate_risk_settings(value)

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
                "daily_loss_hit": self.daily_loss_hit,
                "session": {
                    "status": "active" if self.session_active else "stopped",
                    "active": bool(self.session_active),
                    "stop_reason": self.session_stop_reason,
                },
                "message": (
                    "Basket settings saved. New entries use the M1 signal and hard balance/equity "
                    "lot and ticket tiers; saved app sizing cannot exceed those limits. Dynamic exits are active."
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

            # A manual Start cannot bypass three consecutive losing baskets
            # during the same broker-local day. The legacy daily percentage
            # drawdown setting remains unused, but this streak lock is persistent
            # for the current broker day.
            self._refresh_day()
            if self.daily_loss_hit:
                message = self.session_stop_reason or (
                    "The Gold scalper has reached its three-loss daily pause. "
                    "New entries remain locked until broker-local midnight."
                )
                self.last_error = message
                return {
                    "ok": False,
                    "data": {"session": {"status": "stopped", "active": False}},
                    "message": message,
                }
            loss_streak = self._consecutive_losing_baskets_today()
            self.last_market_scan["consecutive_losing_baskets_today"] = loss_streak
            if loss_streak >= MAX_CONSECUTIVE_LOSING_BASKETS:
                self.daily_loss_hit = True
                self.session_active = False
                self.session_stop_reason = (
                    "Consecutive-loss circuit breaker: {} completed losing baskets today. "
                    "New entries are locked until broker-local midnight. Existing baskets remain managed."
                ).format(loss_streak)
                self.last_error = self.session_stop_reason
                return {
                    "ok": False,
                    "data": {"session": {"status": "stopped", "active": False}},
                    "message": self.session_stop_reason,
                }

            self.last_risk_check = 0.0
            self.session_target_hit = False
            self.session_active = True
            self.session_started = datetime.now(timezone.utc)
            self.session_stop_reason = ""
            self.last_error = ""
            self.last_decision = 0.0
            # Evaluate the live market immediately on the Start command. The
            # unchanged M1/M5 signal and broker checks still decide whether an
            # order is eligible. App-side spread/margin-reserve vetoes are disabled;
            # the account-tier lot and ticket caps remain mandatory. Never force a blind entry.
            try:
                self.step()
            except Exception as exc:
                self.last_error = "Immediate start scan failed: " + str(exc)[:200]
            return {"ok": True, "data": {"session": {"status": "active", "active": True},
                                          "message": "Gold Bot started. Immediate market scan requested; qualifying baskets open automatically."}}
        if action == "stop":
            self.session_active = False
            self.session_stop_reason = "Stopped by user."
            return {"ok": True, "data": {"session": {"status": "stopped", "active": False},
                                          "message": "New entries stopped. Existing LM Gold positions remain under dynamic scalping exit management."}}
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

    def _calculate_volume(self, is_buy: bool, entry: float, stop: float, account=None) -> tuple[float, int]:
        """Calculate one ticket from the hard balance/equity tier, never app-selected lot mode."""
        info = mt5.symbol_info(self.symbol)
        account = account or mt5.account_info()
        if info is None or account is None:
            self.last_error = "Entry unavailable: broker contract or account balance is missing."
            return 0.0, 0.0

        balance = float(getattr(account, "balance", 0.0) or 0.0)
        equity = float(getattr(account, "equity", 0.0) or 0.0)
        balance_usd = self._money_to_usd(balance)
        equity_usd = self._money_to_usd(equity)
        if balance_usd is None or equity_usd is None:
            self.last_error = (
                "Entry unavailable: cannot convert both account balance and equity to USD "
                "for the account-tier lot schedule."
            )
            return 0.0, 0

        # This is the final authority for BOTH lot size and ticket count.
        # Persisted app settings (including AUTO lot and basket_order_count)
        # cannot exceed the capital tier's limits.
        requested, tier_max_positions = balance_equity_entry_plan(
            balance_usd=balance_usd,
            equity_usd=equity_usd,
        )
        if requested <= 0.0 or tier_max_positions <= 0:
            self.last_error = (
                "Entry unavailable: account balance/equity must be positive for the "
                "minimum broker lot; broker margin acceptance is left to MT5."
            )
            return 0.0, 0
        requested = min(requested, float(self.risk["max_lot"]))
        step = float(getattr(info, "volume_step", 0.0) or 0.0)
        minimum = float(getattr(info, "volume_min", 0.0) or 0.0)
        maximum = float(getattr(info, "volume_max", 0.0) or 0.0)
        if step <= 0 or minimum <= 0 or maximum < minimum:
            self.last_error = "Entry unavailable: broker returned invalid Gold volume rules."
            return 0.0, 0.0
        if requested < minimum - 1e-9:
            self.last_error = (
                "Entry blocked: calculated lot {:.4f} is below broker minimum {:.4f}."
            ).format(requested, minimum)
            return 0.0, 0.0

        # Size against the broker's estimated loss at the actual emergency
        # stop, not merely a balance-to-lot tier. The tier is a hard ceiling.
        order_type = mt5.ORDER_TYPE_BUY if is_buy else mt5.ORDER_TYPE_SELL
        minimum_loss_account = mt5.order_calc_profit(
            order_type, self.symbol, minimum, float(entry), float(stop)
        )
        if (
            minimum_loss_account is None
            or not math.isfinite(float(minimum_loss_account))
            or float(minimum_loss_account) >= 0.0
        ):
            self.last_error = (
                "Entry blocked: MT5 could not calculate the minimum-lot loss at the 1.25 ATR stop. "
                "Risk sizing failed closed; no trade was sent."
            )
            return 0.0, 0

        minimum_lot_loss_usd = self._money_to_usd(abs(float(minimum_loss_account)))
        if minimum_lot_loss_usd is None or not math.isfinite(float(minimum_lot_loss_usd)):
            self.last_error = (
                "Entry blocked: minimum-lot stop risk could not be converted to USD. "
                "Risk sizing failed closed; no trade was sent."
            )
            return 0.0, 0

        capital_usd = min(balance_usd, equity_usd)
        risk_percent = float(self.risk.get("risk_per_trade", 0.25))
        basket_risk_budget_usd = capital_usd * risk_percent / 100.0
        per_ticket_risk_budget_usd = basket_risk_budget_usd / float(tier_max_positions)
        volume = risk_limited_volume(
            tier_volume=min(requested, float(self.risk["max_lot"])),
            minimum_volume=minimum,
            volume_step=step,
            maximum_volume=maximum,
            per_ticket_risk_budget_usd=per_ticket_risk_budget_usd,
            minimum_lot_stop_loss_usd=float(minimum_lot_loss_usd),
        )
        if volume <= 0.0:
            self.last_error = (
                "Entry blocked: broker minimum lot risks ${:.2f} at the 1.25 ATR stop, "
                "above the ${:.2f} per-ticket budget from {:.2f}% risk. "
                "The bot will not force an oversized position."
            ).format(
                float(minimum_lot_loss_usd),
                per_ticket_risk_budget_usd,
                risk_percent,
            )
            return 0.0, 0

        estimated_ticket_loss_usd = (
            float(minimum_lot_loss_usd) * volume / minimum
        )
        self.last_market_scan.update({
            "configured_risk_per_trade_percent": risk_percent,
            "basket_risk_budget_usd": round(basket_risk_budget_usd, 4),
            "per_ticket_risk_budget_usd": round(per_ticket_risk_budget_usd, 4),
            "estimated_stop_loss_usd_per_ticket": round(estimated_ticket_loss_usd, 4),
            "estimated_basket_stop_loss_usd": round(
                estimated_ticket_loss_usd * min(tier_max_positions, int(self.risk["basket_order_count"])),
                4,
            ),
        })

        self.last_market_scan.update({
            "entry_sizing_balance": balance,
            "entry_sizing_equity": equity,
            "entry_sizing_currency": str(getattr(account, "currency", "")),
            "entry_sizing_balance_usd": balance_usd,
            "entry_sizing_equity_usd": equity_usd,
            "account_tier_lot_per_order": requested,
            "account_tier_max_positions": tier_max_positions,
            "entry_volume_requested": requested,
            "entry_volume_submitted": volume,
            "auto_lot_enabled": False,
            "lot_sizing_mode": "BALANCE_EQUITY_ACCOUNT_TIERS",
        })
        return volume, tier_max_positions

    def _type_filling(self, info):
        flags = int(getattr(info, "filling_mode", 0))
        if flags & int(getattr(mt5, "SYMBOL_FILLING_IOC", 2)):
            return mt5.ORDER_FILLING_IOC
        if flags & int(getattr(mt5, "SYMBOL_FILLING_FOK", 1)):
            return mt5.ORDER_FILLING_FOK
        return mt5.ORDER_FILLING_RETURN

    def _send_market_order(self, is_buy: bool, volume: float,
                           position_ticket: int | None = None,
                           comment: str | None = None,
                           stop_loss: float | None = None):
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
            "comment": str(comment or "LM-AUTO-GOLD-SCALPER")[:31],
            "type_time": mt5.ORDER_TIME_GTC,
            "type_filling": self._type_filling(info),
        }
        if position_ticket is not None:
            request["position"] = int(position_ticket)
        elif stop_loss is not None:
            request["sl"] = float(stop_loss)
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

    def _basket_reference_balance(self, basket, account) -> float:
        """Recover the starting account balance from the shared basket comment."""
        for position in basket:
            comment = str(getattr(position, "comment", "") or "")
            parts = comment.split(":")
            if len(parts) >= 3 and parts[0] == "LMB":
                try:
                    value = float(parts[1])
                    if math.isfinite(value) and value > 0:
                        return value
                except (TypeError, ValueError, OverflowError):
                    pass
        balance = float(getattr(account, "balance", 0.0) or 0.0)
        return balance if math.isfinite(balance) and balance > 0 else 0.0

    def _manage_legacy_positions(
        self,
        positions,
        buy_score: int,
        sell_score: int,
        atr: float,
        confirmed_direction: int,
    ):
        """Keep the pre-basket rules for tickets opened before LMB balance tags existed."""
        grouped = {"BUY": [], "SELL": []}
        for position in positions:
            side = "BUY" if int(position.type) == int(mt5.POSITION_TYPE_BUY) else "SELL"
            grouped[side].append(position)

        tick = mt5.symbol_info_tick(self.symbol)
        now_epoch = time.time()
        for side, basket in grouped.items():
            if not basket:
                continue
            basket_net = sum(self._position_net(item) for item in basket)
            peak = max(float(self.peak_basket_profit.get(side, basket_net)), basket_net)
            self.peak_basket_profit[side] = peak
            ages = [
                max(0.0, now_epoch - float(getattr(item, "time", now_epoch)))
                for item in basket
            ]
            youngest_age = min(ages) if ages else 0.0

            adverse_move_atr = 0.0
            if tick is not None and atr > 0:
                basket_volume = sum(max(0.0, float(item.volume)) for item in basket)
                if basket_volume > 0:
                    weighted_entry = sum(
                        float(item.price_open) * max(0.0, float(item.volume))
                        for item in basket
                    ) / basket_volume
                    executable = float(tick.bid if side == "BUY" else tick.ask)
                    adverse_distance = (
                        max(0.0, weighted_entry - executable)
                        if side == "BUY"
                        else max(0.0, executable - weighted_entry)
                    )
                    adverse_move_atr = adverse_distance / atr

            basket_volume = sum(max(0.0, float(item.volume)) for item in basket)
            lock_target = self._usd_to_account(0.10)
            profit_lock_floor = float(lock_target) if lock_target is not None else 0.10

            exit_reason = basket_exit_reason(
                side=side,
                age_seconds=youngest_age,
                net_profit=basket_net,
                peak_profit=peak,
                buy_score=buy_score,
                sell_score=sell_score,
                adverse_move_atr=adverse_move_atr,
                profit_target=0.0,
                confirmed_direction=confirmed_direction,
            )
            if not exit_reason:
                continue

            total_close_floor = sum(self._position_close_floor(item) for item in basket)
            force_loss_cut = exit_reason.startswith("close_losing_basket_")
            required_profit = (
                profit_target if exit_reason == "close_profitable_basket"
                else profit_lock_floor
            )
            if not force_loss_cut and not basket_profit_exit_allowed(
                basket_net, total_close_floor, required_profit
            ):
                continue

            labels = {
                "close_profitable_basket": "legacy basket reached a dynamic scalp exit",
                "secure_basket_profit_on_weak_followthrough": "legacy basket follow-through faded; securing its net profit",
                "secure_basket_profit_after_giveback": "legacy basket profit protection after giveback",
                "close_losing_basket_on_confirmed_reversal": "legacy basket confirmed adverse reversal; cutting the loss",
                "close_losing_basket_hard_stop": "legacy basket ATR hard stop reached",
            }
            reason = labels.get(exit_reason, exit_reason)
            for position in list(basket):
                self._close_position(position, reason)
            remaining_side = [
                position for position in self._managed_positions()
                if (
                    side == "BUY" and int(position.type) == int(mt5.POSITION_TYPE_BUY)
                ) or (
                    side == "SELL" and int(position.type) == int(mt5.POSITION_TYPE_SELL)
                )
            ]
            if not remaining_side:
                self.peak_basket_profit.pop(side, None)
            elif force_loss_cut:
                self.last_error = (
                    "Legacy {} basket closure is incomplete. No new basket will open "
                    "until the old positions are closed."
                ).format(side)

    def _manage_positions(
        self,
        buy_score: int,
        sell_score: int,
        atr: float,
        current_signal: int = 0,
    ):
        """Run dynamic scalping exits; never use fixed basket TP/SL thresholds."""
        positions = self._managed_positions()
        active_tickets = {int(position.ticket) for position in positions}
        for ticket in list(self.entry_commission_cache):
            if ticket not in active_tickets:
                self.entry_commission_cache.pop(ticket, None)

        has_legacy_tickets = any(
            not str(getattr(position, "comment", "") or "").startswith("LMB:")
            for position in positions
        )
        if positions and has_legacy_tickets:
            self._manage_legacy_positions(
                positions, buy_score, sell_score, atr, confirmed_direction=current_signal
            )
            return

        grouped = {"BUY": [], "SELL": []}
        for position in positions:
            side = "BUY" if int(position.type) == int(mt5.POSITION_TYPE_BUY) else "SELL"
            grouped[side].append(position)

        if not positions:
            self.peak_basket_profit.clear()
            self.basket_reference_balance = 0.0
            self.active_basket_comment = ""
            return

        account = mt5.account_info()
        if account is None:
            self.last_error = "Dynamic basket management paused: MT5 account information is unavailable."
            return

        tick = mt5.symbol_info_tick(self.symbol)
        now_epoch = time.time()
        for side, basket in grouped.items():
            if not basket:
                self.peak_basket_profit.pop(side, None)
                continue

            reference_balance = self._basket_reference_balance(basket, account)
            if reference_balance <= 0:
                self.last_error = "Basket management paused: starting account balance could not be recovered."
                continue

            basket_net = sum(self._position_net(item) for item in basket)
            peak = max(float(self.peak_basket_profit.get(side, basket_net)), basket_net)
            self.peak_basket_profit[side] = peak
            close_costs = sum(self._position_close_floor(item) for item in basket)

            ages = [
                max(0.0, now_epoch - float(getattr(item, "time", now_epoch)))
                for item in basket
            ]
            basket_age = min(ages) if ages else 0.0

            adverse_move_atr = 0.0
            if tick is not None and atr > 0.0:
                basket_volume = sum(max(0.0, float(item.volume)) for item in basket)
                if basket_volume > 0.0:
                    weighted_entry = sum(
                        float(item.price_open) * max(0.0, float(item.volume))
                        for item in basket
                    ) / basket_volume
                    executable = float(tick.bid if side == "BUY" else tick.ask)
                    adverse_distance = (
                        max(0.0, weighted_entry - executable)
                        if side == "BUY"
                        else max(0.0, executable - weighted_entry)
                    )
                    adverse_move_atr = adverse_distance / float(atr)

            # A zero target disables fixed-profit take-profit behaviour.
            # Profits are banked dynamically on fading follow-through or
            # a meaningful giveback; losing baskets use ATR/reversal protection.
            exit_reason = basket_exit_reason(
                side=side,
                age_seconds=basket_age,
                net_profit=basket_net,
                peak_profit=peak,
                buy_score=buy_score,
                sell_score=sell_score,
                adverse_move_atr=adverse_move_atr,
                profit_target=0.0,
                confirmed_direction=current_signal,
            )

            self.basket_reference_balance = reference_balance
            self.active_basket_comment = str(getattr(basket[0], "comment", "") or "")
            self.last_market_scan.update({
                "basket_side": side,
                "basket_positions": len(basket),
                "basket_volume": round(sum(float(item.volume) for item in basket), 4),
                "basket_net_profit": round(basket_net, 2),
                "basket_peak_profit": round(peak, 2),
                "basket_age_seconds": round(basket_age, 1),
                "basket_adverse_move_atr": round(adverse_move_atr, 3),
                "basket_exit_policy": "5S_CONFIRMED_SWING_REVERSAL_8S_HOLD_30PCT_PROFIT_TRAIL_1_25ATR_BROKER_SL",
                "fixed_basket_tp_enabled": False,
                "broker_emergency_sl_enabled": True,
                "broker_stop_loss": round(float(getattr(basket[0], "sl", 0.0) or 0.0), 6),
            })

            if not exit_reason:
                continue

            labels = {
                "close_losing_basket_on_confirmed_reversal": "confirmed adverse momentum reversal; closing the losing basket",
                "close_losing_basket_on_micro_spike_reversal": "legacy micro-spike reversal exit",
                "close_losing_basket_on_confirmed_swing_reversal": "five-second adverse swing confirmed after the recovery window; closing the losing basket",
                "close_losing_basket_hard_stop": "dynamic ATR emergency protection reached; closing the losing basket",
                "close_profitable_basket": "dynamic scalp profit condition reached; closing the basket",
                "secure_basket_profit_on_weak_followthrough": "legacy weak-follow-through exit",
                "secure_basket_profit_on_confirmed_swing_reversal": "five-second opposite swing confirmed; securing the net basket profit",
                "secure_basket_profit_after_giveback": "basket gave back its protected profit; securing the remainder",
            }
            reason = labels.get(exit_reason, exit_reason)
            force_loss_cut = exit_reason.startswith("close_losing_basket_")
            if not force_loss_cut and not basket_profit_exit_allowed(
                basket_net, close_costs, minimum_profit=0.10
            ):
                continue

            for position in list(basket):
                self._close_position(position, reason)

            remaining = [
                item for item in self._managed_positions()
                if (
                    side == "BUY" and int(item.type) == int(mt5.POSITION_TYPE_BUY)
                ) or (
                    side == "SELL" and int(item.type) == int(mt5.POSITION_TYPE_SELL)
                )
            ]
            if remaining:
                self.last_error = (
                    "Dynamic basket exit started but MT5 has not confirmed all {} tickets closed. "
                    "No replacement basket will open until the old basket is flat."
                ).format(len(remaining))
            else:
                self.peak_basket_profit.pop(side, None)
                self.last_error = "{}. Basket P/L before final close costs: {:.2f} {}.".format(
                    reason, basket_net, str(getattr(account, "currency", ""))
                )

    def _open_basket(self, direction: int, signal_bar: int, atr: float) -> bool:
        """Open one batch of equal-size same-magic Gold trades; never grid or pyramid."""
        if not self.session_active:
            return False
        account = mt5.account_info()
        info = mt5.symbol_info(self.symbol)
        tick = mt5.symbol_info_tick(self.symbol)
        if account is None or info is None or tick is None:
            self.last_error = "Basket entry unavailable: MT5 account, Gold contract or live quote is missing."
            return False

        terminal = mt5.terminal_info()
        if terminal is None or not terminal.connected:
            self.last_error = "Basket entry unavailable: MT5 broker connection is offline."
            return False
        if not bool(getattr(terminal, "trade_allowed", False)):
            self.last_error = "MT5 Algo Trading permission is OFF. Enable it in the terminal."
            return False
        if not bool(getattr(account, "trade_allowed", False)) or not bool(getattr(account, "trade_expert", True)):
            self.last_error = "The broker account does not permit automated trading."
            return False

        hedging_mode = int(getattr(mt5, "ACCOUNT_MARGIN_MODE_RETAIL_HEDGING", 2))
        if int(getattr(account, "margin_mode", -1)) != hedging_mode:
            self.last_error = (
                "A multi-ticket basket requires an MT5 HEDGING account. "
                "This account is NETTING/EXCHANGE mode, where same-symbol entries merge into one position."
            )
            return False

        managed = self._managed_positions()
        if managed:
            self.last_error = (
                "One-basket rule active: {} managed position(s) are still open. "
                "No averaging, grid or same-direction add-ons are allowed."
            ).format(len(managed))
            return False

        current_signal_bar = int(signal_bar or 0)
        # Re-entry cadence is controlled by distinct tick-spike events plus the
        # cooldown below, not by a once-per-M1-candle lock. A new same-direction
        # entry can occur in the same candle after tick momentum resets/reverses.

        cooldown_left = REENTRY_COOLDOWN - (
            time.monotonic() - max(self.last_entry, self.last_exit)
        )
        if cooldown_left > 0:
            self.last_error = "Basket re-entry pause: {:.1f}s remaining.".format(cooldown_left)
            return False

        # Scalping is not viable when transaction spread consumes too much of
        # current M1 volatility. Use a relative threshold instead of fixed points.
        point = float(getattr(info, "point", 0.0) or 0.0)
        spread_price = float(tick.ask) - float(tick.bid)
        spread_points = spread_price / point if point > 0 else float("inf")
        atr_value = float(atr or 0.0)
        if not entry_spread_allowed(spread_price, atr_value):
            ratio = spread_price / atr_value if atr_value > 0.0 else float("inf")
            self.last_error = (
                "Entry blocked: live spread {:.4f} is {:.1%} of M1 ATR; maximum allowed is 35%."
            ).format(spread_price, ratio)
            self.last_market_scan.update({
                "spread_allowed": False,
                "spread_to_atr": round(ratio, 4) if math.isfinite(ratio) else None,
                "entry_block": self.last_error,
            })
            return False

        is_buy = int(direction) > 0
        entry_price = float(tick.ask if is_buy else tick.bid)
        stop_level_points = float(getattr(info, "trade_stops_level", 0.0) or 0.0)
        stop_loss = broker_emergency_stop_price(
            side="BUY" if is_buy else "SELL",
            entry_price=entry_price,
            atr_value=atr_value,
            point=point,
            stops_level_points=stop_level_points,
        )
        if stop_loss is None:
            self.last_error = (
                "Entry blocked: broker stop distance cannot honour the 1.25 ATR emergency stop. "
                "No unprotected Gold order was sent."
            )
            self.last_market_scan.update({
                "broker_stop_loss_required": True,
                "entry_block": self.last_error,
            })
            return False
        digits = max(0, min(8, int(getattr(info, "digits", 2) or 2)))
        stop_loss = round(float(stop_loss), digits)

        trade_mode = int(getattr(info, "trade_mode", 0))
        disabled = int(getattr(mt5, "SYMBOL_TRADE_MODE_DISABLED", 0))
        close_only = int(getattr(mt5, "SYMBOL_TRADE_MODE_CLOSEONLY", 3))
        long_only = int(getattr(mt5, "SYMBOL_TRADE_MODE_LONGONLY", 1))
        short_only = int(getattr(mt5, "SYMBOL_TRADE_MODE_SHORTONLY", 2))
        if trade_mode in (disabled, close_only):
            self.last_error = "Broker currently disables new Gold entries for {}.".format(self.symbol)
            return False
        if is_buy and trade_mode == short_only:
            self.last_error = "Broker currently permits SELL only on {}.".format(self.symbol)
            return False
        if not is_buy and trade_mode == long_only:
            self.last_error = "Broker currently permits BUY only on {}.".format(self.symbol)
            return False

        volume, tier_max_positions = self._calculate_volume(
            is_buy=is_buy,
            entry=entry_price,
            stop=stop_loss,
            account=account,
        )
        if volume <= 0 or tier_max_positions <= 0:
            return False

        configured_order_count = int(self.risk["basket_order_count"])
        order_count = effective_basket_order_count(
            configured_order_count,
            tier_max_positions,
        )
        if order_count <= 0:
            self.last_error = "Entry blocked: account tier does not permit a Gold order."
            return False
        self.last_market_scan.update({
            "basket_order_count_configured": configured_order_count,
            "basket_order_count_effective": order_count,
            "account_tier_max_positions": tier_max_positions,
            "basket_lot_per_order": volume,
        })
        # Do not pre-calculate margin or apply an application-side reserve.
        # Submit only the account-tier-approved ticket count and let MT5/the broker
        # accept or reject each order.

        reference_balance = float(account.balance)
        basket_tag = int(time.time() * 1000) % 100000000
        basket_comment = "LMB:{:.2f}:{:08d}".format(reference_balance, basket_tag)[:31]
        filled = 0
        failed = ""
        for _ in range(order_count):
            result = self._send_market_order(
                is_buy=is_buy,
                volume=volume,
                comment=basket_comment,
                stop_loss=stop_loss,
            )
            accepted = (
                int(mt5.TRADE_RETCODE_DONE),
                int(mt5.TRADE_RETCODE_DONE_PARTIAL),
            )
            if result is None or int(result.retcode) not in accepted:
                code = getattr(result, "retcode", "NO_RESULT") if result else "NO_RESULT"
                detail = str(getattr(result, "comment", ""))[:120] if result else str(mt5.last_error())
                failed = "retcode={} {}".format(code, detail)
                break
            filled += 1
            if int(result.retcode) == int(mt5.TRADE_RETCODE_DONE_PARTIAL):
                actual_volume = float(getattr(result, "volume", 0.0) or 0.0)
                failed = (
                    "Broker partially filled a ticket at {:.4f} lots; remaining basket orders were cancelled "
                    "to avoid deliberately mixing ticket sizes."
                ).format(actual_volume)
                break

        # Any accepted ticket establishes this basket; never top it up on later ticks.
        if filled > 0:
            self.last_entry = time.monotonic()
            self.last_entry_signal_bar = current_signal_bar
            self.last_entry_signal_direction = 1 if is_buy else -1
            self.basket_reference_balance = reference_balance
            self.active_basket_comment = basket_comment
            self.last_market_scan.update({
                "basket_side": "BUY" if is_buy else "SELL",
                "basket_requested_orders": order_count,
                "basket_filled_orders": filled,
                "basket_lot_per_order": volume,
                "basket_comment": basket_comment,
                "broker_stop_loss": stop_loss,
                "stop_distance_atr": 1.25,
                "entry_signal_source": "CONTEXT_CONFIRMED_M1_M5_EMA_RSI_TICK_SPIKE",
            })

        if filled == order_count:
            self.last_error = (
                "Complete {} basket opened: {} x {:.2f} lots, all with Magic {}. "
                "Broker-side 1.25 ATR emergency SL attached; dynamic basket exits manage earlier conditions."
            ).format("BUY" if is_buy else "SELL", filled, volume, MAGIC)
            return True

        self.last_error = (
            "PARTIAL {} basket: MT5 accepted {} of {} equal {:.2f}-lot tickets. "
            "The accepted positions are now managed as one basket; no add-on retry. {}"
        ).format("BUY" if is_buy else "SELL", filled, order_count, volume, failed or "Check broker order history.")
        return filled > 0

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
            self.last_risk_check = 0.0
            self.session_stop_reason = ""

    def _consecutive_losing_baskets_today(self) -> int:
        """Read completed LM basket outcomes since broker-local midnight."""
        now_local = datetime.now()
        history_start = datetime.fromtimestamp(self.day_start.timestamp())
        deals = mt5.history_deals_get(history_start, now_local) or []
        relevant = [
            deal for deal in deals
            if int(getattr(deal, "magic", -1)) == MAGIC
            and str(getattr(deal, "symbol", "")) == self.symbol
        ]

        entry_code = int(mt5.DEAL_ENTRY_IN)
        closing_codes = {
            int(mt5.DEAL_ENTRY_OUT),
            int(getattr(mt5, "DEAL_ENTRY_OUT_BY", mt5.DEAL_ENTRY_OUT)),
            int(getattr(mt5, "DEAL_ENTRY_INOUT", -999)),
        }
        grouped_positions = {}
        for deal in relevant:
            if int(getattr(deal, "entry", -1)) != entry_code:
                continue
            comment = str(getattr(deal, "comment", "") or "")
            if not comment.startswith("LMB:"):
                continue
            position_id = int(getattr(deal, "position_id", 0) or 0)
            if position_id:
                grouped_positions.setdefault(comment, set()).add(position_id)

        active_ids = {
            int(getattr(position, "identifier", getattr(position, "ticket", 0)) or 0)
            for position in self._managed_positions()
        }
        completed = []
        for basket_comment, position_ids in grouped_positions.items():
            if position_ids & active_ids:
                continue
            basket_deals = [
                deal for deal in relevant
                if int(getattr(deal, "position_id", 0) or 0) in position_ids
            ]
            closing = [
                deal for deal in basket_deals
                if int(getattr(deal, "entry", -1)) in closing_codes
            ]
            if not closing:
                continue
            net = sum(
                float(getattr(deal, "profit", 0.0) or 0.0)
                + float(getattr(deal, "commission", 0.0) or 0.0)
                + float(getattr(deal, "swap", 0.0) or 0.0)
                for deal in basket_deals
            )
            closed_at = max(int(getattr(deal, "time", 0) or 0) for deal in closing)
            completed.append((closed_at, net))

        completed.sort(key=lambda item: item[0])
        return consecutive_loss_streak([net for _, net in completed])

    def _apply_limits(self):
        """Use only the completed-basket streak guard; no daily percentage drawdown lock."""
        now = time.monotonic()
        if self.daily_loss_hit or now - self.last_risk_check < RISK_CHECK_INTERVAL:
            return
        self.last_risk_check = now

        # max_daily_loss_percent remains accepted for compatibility with older
        # app settings, but it is intentionally NOT used to stop this scalper.
        # Session Start/Stop remains under the user's manual control.
        # MT5/broker margin and stop-out rules remain broker-side.
        loss_streak = self._consecutive_losing_baskets_today()
        self.last_market_scan["consecutive_losing_baskets_today"] = loss_streak
        if loss_streak >= MAX_CONSECUTIVE_LOSING_BASKETS:
            self.daily_loss_hit = True
            self.session_active = False
            self.session_stop_reason = (
                "Consecutive-loss circuit breaker: {} completed losing baskets today. "
                "New entries are locked until broker-local midnight. Existing baskets remain managed."
            ).format(loss_streak)
            self.last_error = self.session_stop_reason
            self.last_market_scan["risk_circuit_breaker"] = "CONSECUTIVE_BASKET_LOSSES"

    def step(self):
        terminal = mt5.terminal_info()
        if terminal is None or not terminal.connected:
            self.last_error = "MT5 terminal connection lost; basket entries paused."
            return
        self._refresh_day()
        self._sync_broker_exit_history()
        now = time.monotonic()
        if now - self.last_decision < DECISION_INTERVAL:
            return
        self.last_decision = now

        tick = mt5.symbol_info_tick(self.symbol)
        if tick is None:
            self._manage_positions(0, 0, 0.0, current_signal=0)
            self.last_error = "Market data unavailable: MT5 has not supplied a live Gold quote."
            self.last_market_scan["entry_block"] = self.last_error
            self._heartbeat()
            return

        tick_mid = (float(tick.bid) + float(tick.ask)) / 2.0
        self.tick_samples.append((now, tick_mid))
        self.exit_price_samples.append((now, float(tick.bid)))

        m1_raw = mt5.copy_rates_from_pos(self.symbol, mt5.TIMEFRAME_M1, 0, 120)
        if m1_raw is None or len(m1_raw) < 20:
            self._manage_positions(0, 0, 0.0, current_signal=0)
            self.last_error = "M1 candle history is unavailable; existing basket exits remain active."
            self.last_market_scan["entry_block"] = self.last_error
            self._heartbeat()
            return

        m1 = [
            {
                "time": int(row["time"]),
                "open": float(row["open"]),
                "high": float(row["high"]),
                "low": float(row["low"]),
                "close": float(row["close"]),
            }
            for row in m1_raw
        ]
        tick_price = (float(tick.bid) + float(tick.ask)) / 2.0
        ema_rsi_direction = m1_ema_rsi_momentum_signal(
            m1,
            current_price=tick_price,
            ema_period=int(self.risk["entry_ema_period"]),
            rsi_period=int(self.risk["entry_rsi_period"]),
            buy_rsi=float(self.risk["entry_rsi_buy"]),
            sell_rsi=float(self.risk["entry_rsi_sell"]),
        )

        info = mt5.symbol_info(self.symbol)
        point = float(getattr(info, "point", 0.0) or 0.0) if info else 0.0
        spread_points = (
            (float(tick.ask) - float(tick.bid)) / point if point > 0 else float("inf")
        )
        m5_raw = mt5.copy_rates_from_pos(self.symbol, mt5.TIMEFRAME_M5, 0, 120)
        buy_score = 0
        sell_score = 0
        atr = 0.0
        if m5_raw is not None and len(m5_raw) >= 40 and len(m1) >= 40:
            m5 = [
                {
                    "open": float(row["open"]),
                    "high": float(row["high"]),
                    "low": float(row["low"]),
                    "close": float(row["close"]),
                }
                for row in m5_raw
            ]
            scored = market_scores(
                m1, m5, float(tick.bid), float(tick.ask),
                self.previous_bid, self.previous_delta,
            )
            if scored is not None:
                buy_score, sell_score, atr, current_bid, tick_delta = scored
                self.previous_bid = current_bid
                self.previous_delta = tick_delta

        # The M1/M5 score (or configured EMA/RSI fallback) supplies directional
        # context. A fresh market entry additionally needs a short, live tick
        # impulse in the same direction. This captures each distinct up/down
        # burst rather than repeatedly entering on a static candle score.
        score_direction = direction_from_scores(
            buy_score, sell_score,
            minimum_entry_score=60,
            minimum_advantage=5,
        )
        context_direction = score_direction if score_direction else ema_rsi_direction
        micro_direction = direction_from_micro_spike(
            list(self.tick_samples),
            now=now,
            lookback_seconds=0.75,
            minimum_move=max(point * 2.0, atr * 0.025),
        )
        # Exits use a separate five-second drift confirmation. A fast entry
        # spike therefore cannot immediately close a trade on the next flicker.
        exit_minimum_move = (
            max(point * 3.0, atr * 0.10)
            if point > 0.0 and atr > 0.0 else float("inf")
        )
        exit_direction = direction_from_recent_price_drift(
            list(self.exit_price_samples),
            now=now,
            lookback_seconds=5.0,
            minimum_move=exit_minimum_move,
        )
        spike_event, self.last_spike_direction = confirmed_spike_entry_direction(
            context_direction=context_direction,
            tick_direction=micro_direction,
            previous_spike_direction=self.last_spike_direction,
        )

        # The broad M1/M5 score is context only. A valid live micro-spike may be
        # counter to that context (for example, SELL the pullback before the
        # broader BUY trend resumes). Never discard that countertrend movement.
        positions_before_management = self._managed_positions()
        if spike_event:
            if not positions_before_management:
                self.pending_spike_direction = spike_event
                self.pending_spike_time = now
            else:
                current_side = (
                    1 if int(positions_before_management[0].type) == int(mt5.POSITION_TYPE_BUY)
                    else -1
                )
                if spike_event != current_side:
                    self.pending_spike_direction = spike_event
                    self.pending_spike_time = now
                else:
                    # Do not queue a same-direction add-on while its basket is open.
                    self.pending_spike_direction = 0
                    self.pending_spike_time = 0.0

        # Do not execute a stale reversal after the market has already changed direction.
        if self.pending_spike_direction and not pending_spike_entry_is_current(
            pending_direction=self.pending_spike_direction,
            tick_direction=micro_direction,
            age_seconds=now - self.pending_spike_time,
            maximum_age_seconds=1.5,
        ):
            self.pending_spike_direction = 0
            self.pending_spike_time = 0.0

        direction = self.pending_spike_direction
        signal_bar = int(m1_raw[-1]["time"])
        # Entry availability is not vetoed by application spread/hour filters.
        # Keep the actual spread visible in telemetry for transparency.
        allowed_hours = True
        spread_price = float(tick.ask) - float(tick.bid)
        spread_allowed = entry_spread_allowed(spread_price, atr)
        spread_to_atr = spread_price / atr if atr > 0.0 else float("inf")
        self.last_market_scan = {
            "buy_score": int(buy_score),
            "sell_score": int(sell_score),
            "signal_source": "CONTEXT_CONFIRMED_075S_M1_TICK_SPIKES",
            "score_direction": "BUY" if score_direction > 0 else "SELL" if score_direction < 0 else "WAIT",
            "ema_rsi_signal": "BUY" if ema_rsi_direction > 0 else "SELL" if ema_rsi_direction < 0 else "WAIT",
            "context_direction": "BUY" if context_direction > 0 else "SELL" if context_direction < 0 else "NEUTRAL",
            "tick_spike_direction": "BUY" if micro_direction > 0 else "SELL" if micro_direction < 0 else "WAIT",
            "exit_swing_direction": "BUY" if exit_direction > 0 else "SELL" if exit_direction < 0 else "WAIT",
            "signal": "BUY" if direction > 0 else "SELL" if direction < 0 else "WAIT",
            "m1_signal_bar": signal_bar,
            "spread_price": round(spread_price, 6),
            "spread_points": round(spread_points, 1) if math.isfinite(spread_points) else None,
            "spread_filter_points": int(self.risk["spread_filter_points"]),
            "spread_to_atr": round(spread_to_atr, 4) if math.isfinite(spread_to_atr) else None,
            "spread_limit_atr": 0.35,
            "spread_allowed": bool(spread_allowed),
            "trading_hours_allowed": bool(allowed_hours),
            "trading_hours_enabled": bool(self.risk["trading_hours_enabled"]),
            "atr": float(atr),
            "basket_order_count_setting": int(self.risk["basket_order_count"]),
            "basket_tp_mode": str(self.risk["basket_tp_mode"]),
            "basket_tp_usd": float(self.risk["basket_tp_usd"]),
            "basket_tp_percent": float(self.risk["basket_tp_percent"]),
            "basket_sl_percent": float(self.risk["basket_sl_percent"]),
            "auto_lot_enabled": bool(self.risk["auto_lot_enabled"]),
            "lot_sizing_mode": "AUTO_FORMULA" if self.risk["auto_lot_enabled"] else "MANUAL_BALANCE_STEPS",
            "pending_spike_direction": (
                "BUY" if self.pending_spike_direction > 0
                else "SELL" if self.pending_spike_direction < 0 else "WAIT"
            ),
            "entry_block": (
                "Spread exceeds 35% of current M1 ATR; waiting for better execution cost"
                if not spread_allowed else
                "M1 ATR is unavailable; new entries require a valid volatility estimate"
                if atr <= 0.0 else
                "Fresh 0.75-second spike confirmed by matching M1/M5 or EMA/RSI direction"
                if direction else
                "Waiting for a 0.75-second spike that agrees with M1/M5 or EMA/RSI direction"
            ),
        }

        # Dynamic exits use the slower five-second price swing, never the
        # 0.75-second entry spike. This lets normal pullbacks breathe while
        # preserving the independent fast entry engine.
        self._manage_positions(
            buy_score, sell_score, atr, current_signal=exit_direction
        )
        self._apply_limits()

        if self.disconnect_pending and not self._managed_positions():
            mt5.shutdown()
            self.disconnected = True
            return

        if self.session_active:
            if self._managed_positions():
                self.last_market_scan["entry_block"] = (
                    "One basket remains open; opposite spike is queued only until it closes."
                )
            elif self.pending_spike_direction:
                queued_direction = self.pending_spike_direction
                opened = self._open_basket(queued_direction, signal_bar, atr)
                if opened:
                    self.pending_spike_direction = 0
                    self.pending_spike_time = 0.0
                elif not self.last_error.startswith("Basket re-entry pause:"):
                    # Broker/terminal rejected this event; wait for the next distinct spike
                    # rather than hammering MT5 with repeated orders from one signal.
                    self.pending_spike_direction = 0
                    self.pending_spike_time = 0.0
                    self.last_market_scan["entry_block"] = self.last_error or "Spike basket entry was not accepted."
            else:
                self.last_error = "No fresh M1 micro-spike detected; continuously scanning both directions."
                self.last_market_scan["entry_block"] = self.last_error
        else:
            self.last_market_scan["entry_block"] = "Session stopped; existing basket exits remain active."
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
            "message": self.last_error or self.session_stop_reason or "Managed XAUUSD aggressive scalper is connected and scanning live M1/M5 momentum with dynamic exits.",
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
