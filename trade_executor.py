"""
trade_executor.py — Paper and live trade execution engine.

Updated for multi-trade support:
  - Tracks list of up to 3 open trades simultaneously
  - Each trade has independent SL, TP, and time limit tracking
  - Funding fees deducted automatically every 8 hours
  - Entry and exit fees tracked per trade
  - Approach 2 time limits enforced in exit checker
  - Breakeven SL move on TP1 hit per trade independently
"""

import os
import time
from datetime import datetime, timezone, timedelta

import ccxt


# ── TP allocation weights ─────────────────────────────────────────────

TP_WEIGHTS = [0.40, 0.30, 0.15, 0.10, 0.05]  # Must sum to 1.0

# ── Slippage model (adverse fill vs signal price) ─────────────────────
# LONG: fills slightly above signal; SHORT: fills slightly below signal

SLIPPAGE_MODEL = {"LARGE": 0.0002, "MID": 0.0004, "SMALL": 0.0008}

# ── Taker fee (MEXC perpetual, per side) ──────────────────────────────

TAKER_FEE_PCT = float(os.getenv("TAKER_FEE_PCT", "0.0006"))


# ── Fee calculator ────────────────────────────────────────────────────

def calculate_fees(
    position_size_usd: float,
    hours_open:        float,
    is_entry:          bool = False,
    is_exit:           bool = False,
) -> float:
    """
    Calculate total fees for a trade or partial close.

    Includes:
      Entry fee: charged once on open
      Exit fee:  charged on each close/partial close
      Funding:   charged every 8 hours while open
    """
    entry_fee_pct    = float(os.getenv("ENTRY_FEE_PCT",          "0.0002"))
    exit_fee_pct     = float(os.getenv("EXIT_FEE_PCT",            "0.0002"))
    funding_rate     = float(os.getenv("FUNDING_RATE_PCT",        "0.0001"))
    funding_interval = float(os.getenv("FUNDING_INTERVAL_HOURS",  "8"))

    total = 0.0

    if is_entry:
        total += position_size_usd * entry_fee_pct

    if is_exit:
        total += position_size_usd * exit_fee_pct

    # Funding fees accrued
    intervals = hours_open / funding_interval
    total += position_size_usd * funding_rate * intervals

    return round(total, 4)


def get_hours_open(open_time_str: str) -> float:
    """Calculate hours a trade has been open."""
    if not open_time_str:
        return 0.0
    try:
        open_dt  = datetime.fromisoformat(
            open_time_str.replace("Z", "+00:00")
        )
        now_utc  = datetime.now(timezone.utc)
        return (now_utc - open_dt).total_seconds() / 3600
    except Exception:
        return 0.0


# ── Trade record builder ──────────────────────────────────────────────

def build_trade_record(
    risk_result:   dict,
    decision:      dict,
    current_price: float,
    weekly_cycle:  str  = "",
    macro_result:  dict = None,
) -> dict:
    """
    Build complete trade record from risk result and decision.
    This is the canonical trade object stored in state.
    """
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    symbol      = risk_result["symbol"]
    size        = risk_result["position_size_usd"]
    action      = risk_result["action"]
    tier        = risk_result.get("tier", "SMALL")
    entry_raw   = float(risk_result["entry_price"])
    slippage_pct = SLIPPAGE_MODEL.get(tier, 0.0004)

    # Slippage always adverse: LONG fills above signal price, SHORT below
    if action == "LONG":
        entry_price = entry_raw * (1 + slippage_pct)
    else:
        entry_price = entry_raw * (1 - slippage_pct)
    slippage_cost_usd = size * slippage_pct

    # Entry fee deducted immediately
    entry_fee = size * float(os.getenv("ENTRY_FEE_PCT", "0.0002"))

    return {
        # Identity
        "trade_id": (
            f"{symbol.replace('/', '_').replace(':', '_')}"
            f"_{int(time.time())}"
        ),
        "symbol":   symbol,
        "action":   action,
        "status":   "OPEN",
        "trade_slot": risk_result.get("trade_slot", 1),

        # Prices (entry_price is slippage-adjusted; SL/TPs remain at signal levels)
        "entry_price":         entry_price,
        "effective_entry":     round(entry_price, 8),
        "entry_price_raw":     entry_raw,
        "slippage_pct":        slippage_pct,
        "slippage_cost_usd":   round(slippage_cost_usd, 4),
        "stop_loss":           risk_result["stop_loss"],
        "stop_loss_original":  risk_result["stop_loss"],
        "take_profits":        risk_result["take_profits"],
        "current_price":       current_price,

        # TP tracking
        "tp1_hit": False, "tp2_hit": False, "tp3_hit": False,
        "tp4_hit": False, "tp5_hit": False,
        "tps_hit_count": 0,
        "breakeven_set": False,

        # Tier config and trailing stop
        "tier":            risk_result.get("tier", "SMALL"),
        "trail_atr_mult":  decision.get("trail_atr_mult", 1.8),
        "tp1_close_pct":   decision.get("tp1_close_pct", 0.40),
        "tp2_close_pct":   decision.get("tp2_close_pct", 0.30),
        "tp3_close_pct":   decision.get("tp3_close_pct", 0.20),
        "trailing_active": False,
        "trailing_sl":     0.0,
        "tp3_hit_price":   0.0,
        "atr_at_entry":    0.0,

        # Position sizing
        "leverage":               risk_result["leverage"],
        "position_size_usd":      size,
        "position_size_contracts": risk_result["position_size_contracts"],
        "risk_usd":               risk_result["risk_usd"],
        "risk_pct":               risk_result["risk_pct"],

        # PnL and fee tracking
        "realised_pnl_usd":   -entry_fee,  # Entry fee immediately deducted
        "unrealised_pnl_usd": 0.0,
        "total_fees_paid":    entry_fee,
        "entry_fee_paid":     entry_fee,
        "funding_fees_paid":  0.0,
        "estimated_fees":     round(size * TAKER_FEE_PCT * 2, 4),
        "closed_portions":    [],

        # Time tracking
        "open_time":       now,
        "close_time":      None,
        "last_fee_update": now,

        # Metadata
        "setup_grade":  decision.get("setup_grade", "C"),
        "confidence":   decision.get("confidence",  0.0),
        "reasoning":    decision.get("reasoning",   ""),
        "key_risks":    decision.get("key_risks",   ""),
        "invalidation": decision.get("invalidation",""),
        "session":      "",
        "weekly_cycle": weekly_cycle,

        # Live order IDs (paper: all None)
        "entry_order_id": None,
        "sl_order_id":    None,
        "tp_order_ids":   [],

        # Quality metadata for post-analysis
        "quality_flags": {
            "adx_at_entry":        decision.get("signals", {}).get("adx_4h", 0),
            "confidence_at_entry": decision.get("confidence", 0),
            "market_mode":         (macro_result or {}).get("market_mode", {}).get("mode", "UNKNOWN"),
            "weekly_cycle":        weekly_cycle,
            "resolved_bias":       (macro_result or {}).get("resolved_bias", "NEUTRAL"),
            "session":             (macro_result or {}).get("session", "UNKNOWN"),
            "fear_greed":          (macro_result or {}).get("fear_greed_value", 50),
            "settings_version":    "v3.1_relaxed",
        },
    }


# ── PnL calculator ────────────────────────────────────────────────────

def calculate_pnl(
    action:            str,
    entry_price:       float,
    exit_price:        float,
    position_size_usd: float,
    leverage:          int,
) -> tuple:
    """
    Calculate PnL for a trade or partial close.
    Returns: (pnl_usd, pnl_pct)
    """
    if entry_price <= 0 or position_size_usd <= 0:
        return 0.0, 0.0

    change_pct = (exit_price - entry_price) / entry_price
    if action == "SHORT":
        change_pct = -change_pct

    pnl_usd = position_size_usd * change_pct
    capital  = position_size_usd / leverage if leverage > 0 else position_size_usd
    pnl_pct  = (pnl_usd / capital * 100) if capital > 0 else 0.0

    return round(pnl_usd, 4), round(pnl_pct, 4)


# ── Funding fee updater ───────────────────────────────────────────────

def update_funding_fees(trade: dict) -> dict:
    """
    Deduct funding fees that have accrued since last update.
    Called every exit check cycle to keep PnL accurate.
    """
    now_str       = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    last_update   = trade.get("last_fee_update", trade.get("open_time", ""))
    size          = float(trade.get("position_size_usd", 0))
    funding_rate  = float(os.getenv("FUNDING_RATE_PCT",       "0.0001"))
    funding_int   = float(os.getenv("FUNDING_INTERVAL_HOURS", "8"))

    if not last_update or size <= 0:
        return trade

    try:
        last_dt  = datetime.fromisoformat(
            last_update.replace("Z", "+00:00")
        )
        now_dt   = datetime.now(timezone.utc)
        hours    = (now_dt - last_dt).total_seconds() / 3600
        intervals = hours / funding_int

        if intervals >= 1.0:
            fee = size * funding_rate * int(intervals)
            trade["realised_pnl_usd"]  = round(
                float(trade.get("realised_pnl_usd", 0)) - fee, 4
            )
            trade["funding_fees_paid"] = round(
                float(trade.get("funding_fees_paid", 0)) + fee, 4
            )
            trade["total_fees_paid"]   = round(
                float(trade.get("total_fees_paid", 0)) + fee, 4
            )
            trade["last_fee_update"]   = now_str
    except Exception:
        pass

    return trade


# ── Close-based SL confirmation ──────────────────────────────────────

def is_sl_hit_confirmed(
    action:        str,
    stop_loss:     float,
    current_price: float,
    candle_close:  float,
    candle_low:    float,
    candle_high:   float,
    candle_open:   float,
) -> tuple:
    """
    Require candle CLOSE to confirm SL hit.
    Wick-only touches are filtered out.
    Returns (hit: bool, reason: str)
    """
    if stop_loss <= 0:
        return False, None

    if action == "LONG":
        if candle_low <= stop_loss:
            if candle_close <= stop_loss:
                return True, "SL_HIT_CLOSE_CONFIRMED"
            return False, "WICK_BELOW_SL_BODY_ABOVE"

    elif action == "SHORT":
        if candle_high >= stop_loss:
            if candle_close >= stop_loss:
                return True, "SL_HIT_CLOSE_CONFIRMED"
            return False, "WICK_ABOVE_SL_BODY_BELOW"

    return False, None


# ── Paper trading executor ────────────────────────────────────────────

class PaperTradeExecutor:
    """
    Simulates trade execution for paper trading research mode.

    Tracks up to 3 simultaneous trades independently.
    Deducts entry fees, exit fees, and funding fees automatically.
    Enforces Approach 2 time limits via check_exits.
    """

    def open_trade(
        self,
        risk_result:  dict,
        decision:     dict,
        session:      str  = "",
        weekly_cycle: str  = "",
        macro_result: dict = None,
    ) -> dict:
        """
        Open a simulated paper trade.
        Returns trade record to be appended to state["open_trades"].
        """
        trade            = build_trade_record(
            risk_result, decision, risk_result["entry_price"], weekly_cycle, macro_result
        )
        trade["session"] = session
        return trade

    def check_exits(
        self,
        trade:         dict,
        current_price: float,
        risk_manager=None,
    ) -> dict:
        """
        Check all exit conditions for a single trade.

        Checks in order:
          1. Time limits (Approach 2)
          2. Stop loss
          3. Take profits

        Also updates funding fees each call.

        Returns exit event dict:
          event:       TP_HIT / SL_HIT / TIME_EXIT / NONE
          tp_level:    1-5 if TP_HIT
          pnl_usd:     realised PnL from this event
          close_trade: True if trade should be fully closed
        """
        if trade.get("status") != "OPEN":
            return self._no_event(trade)

        # Update funding fees
        trade = update_funding_fees(trade)

        action    = trade["action"]
        entry     = float(trade["entry_price"])
        stop_loss = float(trade["stop_loss"])
        tps       = trade["take_profits"]
        size      = float(trade["position_size_usd"])
        leverage  = int(trade["leverage"])

        trade["current_price"] = current_price

        # Unrealised PnL
        unreal, _ = calculate_pnl(
            action, entry, current_price, size, leverage
        )
        trade["unrealised_pnl_usd"] = unreal

        # ── 1. Time limit check ───────────────────────────────────────
        if risk_manager:
            should_close, time_reason = risk_manager.check_time_limits(
                trade, current_price
            )
            if should_close:
                return self._close_at_market(
                    trade, current_price, "TIME_EXIT", time_reason
                )

        # ── 2. Stop loss check (close-based confirmation) ─────────────────
        # Fetch last 5m candle for wick-protection; fall back to current_price
        try:
            _sym    = trade.get("symbol", "")
            _candles = (
                self.exchange.fetch_ohlcv(_sym, timeframe="5m", limit=2)
                if hasattr(self, "exchange") and _sym
                else []
            )
            if _candles and len(_candles) >= 1:
                _lc     = _candles[-1]
                c_open  = float(_lc[1])
                c_high  = float(_lc[2])
                c_low   = float(_lc[3])
                c_close = float(_lc[4])
            else:
                c_open = c_high = c_low = c_close = current_price
        except Exception:
            c_open = c_high = c_low = c_close = current_price

        sl_hit, sl_reason = is_sl_hit_confirmed(
            action        = action,
            stop_loss     = stop_loss,
            current_price = current_price,
            candle_close  = c_close,
            candle_low    = c_low,
            candle_high   = c_high,
            candle_open   = c_open,
        )

        if sl_hit:
            return self._close_at_market(
                trade, current_price, "SL_HIT",
                sl_reason or f"SL hit at ${stop_loss:,.4f}"
            )

        # ── 3. Take profit checks ─────────────────────────────────────
        tp_keys = ["tp1_hit","tp2_hit","tp3_hit","tp4_hit","tp5_hit"]

        for i, (tp_price, tp_key) in enumerate(zip(tps, tp_keys)):
            if trade.get(tp_key):
                continue

            tp_hit = (
                (action == "LONG"  and current_price >= tp_price) or
                (action == "SHORT" and current_price <= tp_price)
            )

            if not tp_hit:
                continue

            tp_level    = i + 1
            dynamic_weights = [
                float(trade.get("tp1_close_pct", 0.40)),
                float(trade.get("tp2_close_pct", 0.30)),
                float(trade.get("tp3_close_pct", 0.20)),
                0.07,
                0.03,
            ]
            weight      = dynamic_weights[i]
            portion_usd = size * weight

            pnl_usd, pnl_pct = calculate_pnl(
                action, entry, tp_price, portion_usd, leverage
            )

            # Deduct exit fee on this portion
            exit_fee = portion_usd * float(
                os.getenv("EXIT_FEE_PCT", "0.0002")
            )
            pnl_usd -= exit_fee
            trade["total_fees_paid"] = round(
                float(trade.get("total_fees_paid", 0)) + exit_fee, 4
            )

            trade[tp_key]          = True
            trade["tps_hit_count"] += 1
            trade["realised_pnl_usd"] = round(
                float(trade.get("realised_pnl_usd", 0)) + pnl_usd, 4
            )
            trade["closed_portions"].append({
                "reason":    f"TP{tp_level}_HIT",
                "price":     tp_price,
                "portion":   weight,
                "pnl_usd":   pnl_usd,
                "pnl_pct":   pnl_pct,
                "exit_fee":  exit_fee,
                "timestamp": datetime.now(timezone.utc).strftime(
                    "%Y-%m-%dT%H:%M:%SZ"
                ),
            })

            # Move SL to breakeven on TP1
            if tp_level == 1 and not trade.get("breakeven_set"):
                trade["stop_loss"]    = entry
                trade["breakeven_set"] = True

            # Move SL to previous TP price after each TP hit
            if tp_level == 2:
                prev_tp = float(trade["take_profits"][0])
                if trade["action"] == "SHORT":
                    if prev_tp < trade["stop_loss"]:
                        trade["stop_loss"] = prev_tp
                else:
                    if prev_tp > trade["stop_loss"]:
                        trade["stop_loss"] = prev_tp
                # Activate trailing stop after TP2
                trade["trailing_active"] = True
                trade["tp3_hit_price"]   = tp_price

            if tp_level == 3:
                prev_tp = float(trade["take_profits"][1])
                if trade["action"] == "SHORT":
                    if prev_tp < trade["stop_loss"]:
                        trade["stop_loss"] = prev_tp
                else:
                    if prev_tp > trade["stop_loss"]:
                        trade["stop_loss"] = prev_tp
                # Trail already active from TP2 — no change needed here

            # Check if all TPs hit
            all_hit     = all(trade.get(k) for k in tp_keys)
            close_trade = all_hit

            if close_trade:
                # Final exit fee on remaining portion already paid above
                trade["status"]     = "CLOSED"
                trade["close_time"] = datetime.now(timezone.utc).strftime(
                    "%Y-%m-%dT%H:%M:%SZ"
                )
                trade["unrealised_pnl_usd"] = 0.0

            return {
                "trade":       trade,
                "event":       "TP_HIT",
                "tp_level":    tp_level,
                "pnl_usd":     pnl_usd,
                "close_trade": close_trade,
                "reason":      f"TP{tp_level} hit at ${tp_price:,.4f}",
            }

        # ── Trailing stop (activates after TP2) ──────────────────────
        if trade.get("trailing_active") and not trade.get("tp4_hit"):
            atr_1h     = float(
                trade.get("atr_at_entry", current_price * 0.008)
            )
            trail_mult = float(trade.get("trail_atr_mult", 1.8))
            trail_dist = atr_1h * trail_mult
            action     = trade["action"]

            if action == "SHORT":
                new_trail_sl  = current_price + trail_dist
                current_trail = float(trade.get("trailing_sl", 99999999))
                if trade["trailing_sl"] == 0.0:
                    trade["trailing_sl"] = new_trail_sl
                elif new_trail_sl < current_trail:
                    trade["trailing_sl"] = new_trail_sl
                if current_price >= trade["trailing_sl"]:
                    return self._close_at_market(
                        trade, current_price,
                        "TRAIL_EXIT",
                        f"Trailing stop hit at ${trade['trailing_sl']:,.4f}"
                    )
            else:
                new_trail_sl  = current_price - trail_dist
                current_trail = float(trade.get("trailing_sl", 0))
                if trade["trailing_sl"] == 0.0:
                    trade["trailing_sl"] = new_trail_sl
                elif new_trail_sl > current_trail:
                    trade["trailing_sl"] = new_trail_sl
                if current_price <= trade["trailing_sl"]:
                    return self._close_at_market(
                        trade, current_price,
                        "TRAIL_EXIT",
                        f"Trailing stop hit at ${trade['trailing_sl']:,.4f}"
                    )

        return self._no_event(trade)

    def _close_at_market(
        self,
        trade:         dict,
        exit_price:    float,
        event_type:    str,
        reason:        str,
    ) -> dict:
        """Close trade at given price and calculate final PnL."""
        action   = trade["action"]
        entry    = float(trade["entry_price"])
        size     = float(trade["position_size_usd"])
        leverage = int(trade["leverage"])

        # Account for already-closed portions using trade-specific weights
        tps_hit = int(trade.get("tps_hit_count", 0))
        _dw = [
            float(trade.get("tp1_close_pct", 0.40)),
            float(trade.get("tp2_close_pct", 0.30)),
            float(trade.get("tp3_close_pct", 0.20)),
            0.07,
            0.03,
        ]
        remaining = max(0.0, min(1.0, 1.0 - sum(_dw[:tps_hit])))
        close_size = size * remaining

        pnl_usd, pnl_pct = calculate_pnl(
            action, entry, exit_price, close_size, leverage
        )

        # Exit fee on remaining position
        exit_fee = close_size * float(os.getenv("EXIT_FEE_PCT", "0.0002"))
        pnl_usd -= exit_fee
        trade["total_fees_paid"] = round(
            float(trade.get("total_fees_paid", 0)) + exit_fee, 4
        )

        now_str = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

        trade["realised_pnl_usd"] = round(
            float(trade.get("realised_pnl_usd", 0)) + pnl_usd, 4
        )
        trade["unrealised_pnl_usd"] = 0.0
        trade["status"]             = "CLOSED"
        trade["close_time"]         = now_str
        trade["closed_portions"].append({
            "reason":    event_type,
            "price":     exit_price,
            "portion":   remaining,
            "pnl_usd":   pnl_usd,
            "pnl_pct":   pnl_pct,
            "exit_fee":  exit_fee,
            "timestamp": now_str,
        })

        result = {
            "trade":       trade,
            "event":       event_type,
            "tp_level":    0,
            "pnl_usd":     pnl_usd,
            "close_trade": True,
            "reason":      reason,
        }

        # Re-entry opportunity: SL hit at breakeven means TP1 was banked and trade
        # was protected — a new setup on the same symbol is worth re-scanning soon
        is_breakeven_exit = (
            event_type == "SL_HIT" and
            trade.get("tp1_hit") and
            abs(float(trade.get("stop_loss", 0)) -
                float(trade.get("entry_price_raw", trade.get("entry_price", 0)))) <
            0.0001 * float(trade.get("entry_price_raw", trade.get("entry_price", 1)))
        )

        if is_breakeven_exit or (event_type == "SL_HIT" and trade.get("breakeven_set")):
            cooldown_h = float(os.getenv("SYMBOL_COOLDOWN_HOURS", "2"))
            reentry_dt = datetime.now(timezone.utc) + timedelta(hours=cooldown_h)
            reentry_time_str = reentry_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
            # Set on trade dict so it persists in closed_trades
            trade["reentry_eligible"]        = True
            trade["reentry_symbol"]          = trade["symbol"]
            trade["reentry_direction"]       = trade["action"]
            trade["reentry_available_after"] = reentry_time_str
            # Also set on result dict for immediate queue processing in main.py
            result["reentry_eligible"]  = True
            result["reentry_symbol"]    = trade["symbol"]
            result["reentry_direction"] = trade["action"]
            result["reentry_after_time"] = reentry_time_str
        else:
            trade["reentry_eligible"] = False

        return result

    @staticmethod
    def _no_event(trade: dict) -> dict:
        """Return no-event response."""
        return {
            "trade":       trade,
            "event":       "NONE",
            "tp_level":    0,
            "pnl_usd":     0.0,
            "close_trade": False,
            "reason":      "",
        }


# ── Live trading executor ─────────────────────────────────────────────

class LiveTradeExecutor:
    """
    Places real orders on MEXC via ccxt.

    WARNING: Real money. Only activate after thorough
    paper trading validation with 50+ trades.
    """

    def __init__(self) -> None:
        self.exchange = ccxt.mexc({
            "apiKey":  os.getenv("MEXC_API_KEY", ""),
            "secret":  os.getenv("MEXC_SECRET_KEY", ""),
            "options": {"defaultType": "swap"},
            "enableRateLimit": True,
        })

    def open_trade(
        self,
        risk_result:  dict,
        decision:     dict,
        session:      str  = "",
        weekly_cycle: str  = "",
        macro_result: dict = None,
    ) -> dict | None:
        """Place real orders on MEXC."""
        symbol    = risk_result["symbol"]
        action    = risk_result["action"]
        stop_loss = risk_result["stop_loss"]
        tps       = risk_result["take_profits"]
        leverage  = risk_result["leverage"]
        contracts = risk_result["position_size_contracts"]
        side      = "buy" if action == "LONG" else "sell"

        trade            = build_trade_record(
            risk_result, decision, risk_result["entry_price"], weekly_cycle, macro_result
        )
        trade["session"] = session

        try:
            # Set leverage
            try:
                self.exchange.set_leverage(leverage, symbol)
            except Exception:
                pass

            # Market entry
            entry_order = self.exchange.create_order(
                symbol=symbol, type="market",
                side=side, amount=contracts,
            )
            trade["entry_order_id"] = entry_order.get("id")
            time.sleep(0.5)

            # Stop loss
            sl_side = "sell" if action == "LONG" else "buy"
            try:
                sl_order = self.exchange.create_order(
                    symbol=symbol, type="stop_market",
                    side=sl_side, amount=contracts,
                    price=stop_loss,
                    params={"stopPrice": stop_loss, "reduceOnly": True},
                )
                trade["sl_order_id"] = sl_order.get("id")
            except Exception:
                try:
                    self.exchange.cancel_order(
                        trade["entry_order_id"], symbol
                    )
                except Exception:
                    pass
                return None

            # TP limit orders
            tp_side = "sell" if action == "LONG" else "buy"
            tp_ids  = []
            for tp_price, weight in zip(tps, TP_WEIGHTS):
                tp_qty = contracts * weight
                if tp_qty <= 0:
                    continue
                try:
                    tp_order = self.exchange.create_order(
                        symbol=symbol, type="limit",
                        side=tp_side, amount=tp_qty,
                        price=tp_price,
                        params={"reduceOnly": True},
                    )
                    tp_ids.append(tp_order.get("id"))
                except Exception:
                    tp_ids.append(None)

            trade["tp_order_ids"] = tp_ids
            return trade

        except ccxt.InsufficientFunds:
            return None
        except ccxt.ExchangeError:
            return None
        except Exception:
            return None

    def check_exits(
        self,
        trade:         dict,
        current_price: float,
        risk_manager=None,
    ) -> dict:
        """Check order fill status for live trades."""
        if trade.get("status") != "OPEN":
            return {
                "trade": trade, "event": "NONE",
                "tp_level": 0, "pnl_usd": 0.0,
                "close_trade": False, "reason": "",
            }

        trade = update_funding_fees(trade)

        if risk_manager:
            should_close, time_reason = risk_manager.check_time_limits(
                trade, current_price
            )
            if should_close:
                return self._force_close(
                    trade, current_price, "TIME_EXIT", time_reason
                )

        symbol      = trade["symbol"]
        sl_order_id = trade.get("sl_order_id")
        tp_ids      = trade.get("tp_order_ids", [])

        try:
            if sl_order_id:
                sl_order = self.exchange.fetch_order(sl_order_id, symbol)
                if sl_order.get("status") == "closed":
                    fill  = float(sl_order.get("average", trade["stop_loss"]))
                    pnl, _ = calculate_pnl(
                        trade["action"], float(trade["entry_price"]),
                        fill, float(trade["position_size_usd"]),
                        int(trade["leverage"]),
                    )
                    trade["realised_pnl_usd"] = round(
                        float(trade.get("realised_pnl_usd", 0)) + pnl, 4
                    )
                    trade["status"]    = "CLOSED"
                    trade["close_time"] = datetime.now(timezone.utc).strftime(
                        "%Y-%m-%dT%H:%M:%SZ"
                    )
                    return {
                        "trade": trade, "event": "SL_HIT",
                        "tp_level": 0, "pnl_usd": pnl,
                        "close_trade": True,
                        "reason": f"SL filled at ${fill:,.4f}",
                    }

            tp_keys = ["tp1_hit","tp2_hit","tp3_hit","tp4_hit","tp5_hit"]
            for i, (oid, tp_key) in enumerate(zip(tp_ids, tp_keys)):
                if oid is None or trade.get(tp_key):
                    continue
                try:
                    tp_order = self.exchange.fetch_order(oid, symbol)
                    if tp_order.get("status") == "closed":
                        fill      = float(
                            tp_order.get("average", trade["take_profits"][i])
                        )
                        weight    = TP_WEIGHTS[i]
                        portion   = float(trade["position_size_usd"]) * weight
                        pnl, _ = calculate_pnl(
                            trade["action"],
                            float(trade["entry_price"]),
                            fill, portion, int(trade["leverage"]),
                        )
                        trade[tp_key]          = True
                        trade["tps_hit_count"] += 1
                        trade["realised_pnl_usd"] = round(
                            float(trade.get("realised_pnl_usd", 0)) + pnl, 4
                        )
                        if i == 0 and not trade.get("breakeven_set"):
                            trade["stop_loss"]    = float(trade["entry_price"])
                            trade["breakeven_set"] = True
                            self._move_sl_to_breakeven(trade)
                        all_hit = all(trade.get(k) for k in tp_keys)
                        if all_hit:
                            trade["status"]    = "CLOSED"
                            trade["close_time"] = datetime.now(
                                timezone.utc
                            ).strftime("%Y-%m-%dT%H:%M:%SZ")
                        return {
                            "trade": trade, "event": "TP_HIT",
                            "tp_level": i + 1, "pnl_usd": pnl,
                            "close_trade": all_hit,
                            "reason": f"TP{i+1} filled at ${fill:,.4f}",
                        }
                except Exception:
                    continue

        except Exception:
            pass

        unreal, _ = calculate_pnl(
            trade["action"], float(trade["entry_price"]),
            current_price, float(trade["position_size_usd"]),
            int(trade["leverage"]),
        )
        trade["unrealised_pnl_usd"] = unreal
        trade["current_price"]      = current_price

        return {
            "trade": trade, "event": "NONE",
            "tp_level": 0, "pnl_usd": 0.0,
            "close_trade": False, "reason": "",
        }

    def _force_close(
        self,
        trade:      dict,
        exit_price: float,
        event_type: str,
        reason:     str,
    ) -> dict:
        """Cancel all open orders and place a market close for time-based exits."""
        symbol     = trade["symbol"]
        action     = trade["action"]
        contracts  = float(trade.get("position_size_contracts", 0))
        sl_id      = trade.get("sl_order_id")
        tp_ids     = trade.get("tp_order_ids", [])
        close_side = "sell" if action == "LONG" else "buy"

        for oid in ([sl_id] if sl_id else []) + (tp_ids or []):
            if oid:
                try:
                    self.exchange.cancel_order(oid, symbol)
                except Exception:
                    pass

        fill_price = exit_price
        try:
            order = self.exchange.create_order(
                symbol=symbol, type="market",
                side=close_side, amount=contracts,
                params={"reduceOnly": True},
            )
            fill_price = float(order.get("average") or exit_price)
        except Exception:
            pass

        now_str    = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        tps_hit    = int(trade.get("tps_hit_count", 0))
        remaining  = max(0.0, min(1.0, 1.0 - sum(TP_WEIGHTS[:tps_hit])))
        close_size = float(trade["position_size_usd"]) * remaining

        pnl_usd, _ = calculate_pnl(
            action, float(trade["entry_price"]),
            fill_price, close_size, int(trade["leverage"]),
        )
        exit_fee = close_size * float(os.getenv("EXIT_FEE_PCT", "0.0002"))
        pnl_usd -= exit_fee

        trade["total_fees_paid"]    = round(float(trade.get("total_fees_paid", 0)) + exit_fee, 4)
        trade["realised_pnl_usd"]   = round(float(trade.get("realised_pnl_usd", 0)) + pnl_usd, 4)
        trade["unrealised_pnl_usd"] = 0.0
        trade["status"]             = "CLOSED"
        trade["close_time"]         = now_str
        trade["closed_portions"].append({
            "reason":    event_type,
            "price":     fill_price,
            "portion":   remaining,
            "pnl_usd":   pnl_usd,
            "exit_fee":  exit_fee,
            "timestamp": now_str,
        })

        return {
            "trade":       trade,
            "event":       event_type,
            "tp_level":    0,
            "pnl_usd":     pnl_usd,
            "close_trade": True,
            "reason":      reason,
        }

    def _move_sl_to_breakeven(self, trade: dict) -> None:
        """Move SL order to breakeven after TP1 hit."""
        symbol    = trade["symbol"]
        entry     = float(trade["entry_price"])
        contracts = float(trade["position_size_contracts"]) * 0.60
        sl_id     = trade.get("sl_order_id")
        action    = trade["action"]
        sl_side   = "sell" if action == "LONG" else "buy"

        try:
            if sl_id:
                self.exchange.cancel_order(sl_id, symbol)
        except Exception:
            pass

        try:
            new_sl = self.exchange.create_order(
                symbol=symbol, type="stop_market",
                side=sl_side, amount=contracts, price=entry,
                params={"stopPrice": entry, "reduceOnly": True},
            )
            trade["sl_order_id"] = new_sl.get("id")
        except Exception:
            pass


# ── Unified executor ──────────────────────────────────────────────────

class TradeExecutor:
    """
    Unified executor routing to paper or live based on .env config.

    Usage:
        executor = TradeExecutor()
        trade    = executor.open_trade(risk_result, decision, session)
        result   = executor.check_exits(trade, price, risk_manager)
    """

    def __init__(self) -> None:
        self.paper_mode = (
            os.getenv("PAPER_TRADING", "true").lower() == "true"
        )
        self._executor = (
            PaperTradeExecutor() if self.paper_mode
            else LiveTradeExecutor()
        )

    def open_trade(
        self,
        risk_result:  dict,
        decision:     dict,
        session:      str  = "",
        weekly_cycle: str  = "",
        macro_result: dict = None,
    ) -> dict | None:
        return self._executor.open_trade(risk_result, decision, session, weekly_cycle, macro_result)

    def check_exits(
        self,
        trade:        dict,
        current_price: float,
        risk_manager=None,
    ) -> dict:
        return self._executor.check_exits(
            trade, current_price, risk_manager
        )

    @property
    def is_paper(self) -> bool:
        return self.paper_mode


# ── Standalone test ───────────────────────────────────────────────────

if __name__ == "__main__":
    from dotenv import load_dotenv
    load_dotenv()

    print("=== TRADE EXECUTOR TEST (PAPER MODE) ===\n")

    mock_risk_1 = {
        "symbol":                  "BTC/USDT:USDT",
        "action":                  "SHORT",
        "entry_price":             81000.0,
        "stop_loss":               82200.0,
        "take_profits":            [79800.0, 78600.0, 77000.0, 75000.0, 72000.0],
        "leverage":                2,
        "position_size_usd":       5000.0,
        "position_size_contracts": 0.0617,
        "risk_usd":                150.0,
        "risk_pct":                1.5,
        "sl_distance_pct":         1.48,
        "rr_to_tp1":               1.0,
        "trade_slot":              1,
        "warnings":                [],
    }

    mock_risk_2 = {
        "symbol":                  "ETH/USDT:USDT",
        "action":                  "SHORT",
        "entry_price":             3200.0,
        "stop_loss":               3280.0,
        "take_profits":            [3120.0, 3040.0, 2960.0, 2880.0, 2800.0],
        "leverage":                2,
        "position_size_usd":       2500.0,
        "position_size_contracts": 0.781,
        "risk_usd":                75.0,
        "risk_pct":                0.75,
        "sl_distance_pct":         2.5,
        "rr_to_tp1":               1.0,
        "trade_slot":              2,
        "warnings":                [],
    }

    mock_decision = {
        "setup_grade":  "B",
        "confidence":   0.62,
        "reasoning":    "Rule engine test trade.",
        "key_risks":    "Test",
        "invalidation": "Test",
    }

    executor = TradeExecutor()
    print(f"Mode: {'PAPER' if executor.is_paper else 'LIVE'}\n")

    # Open trade 1
    trade1 = executor.open_trade(mock_risk_1, mock_decision, "LONDON")
    print(f"Trade 1 opened: {trade1['trade_id']}")
    print(f"  Symbol  : {trade1['symbol']}")
    print(f"  Action  : {trade1['action']}")
    print(f"  Entry   : ${trade1['entry_price']:,.2f}")
    print(f"  SL      : ${trade1['stop_loss']:,.2f}")
    print(f"  Slot    : {trade1['trade_slot']}")
    print(f"  Fees    : ${trade1['total_fees_paid']:.4f} (entry fee)")

    # Open trade 2
    trade2 = executor.open_trade(mock_risk_2, mock_decision, "LONDON")
    print(f"\nTrade 2 opened: {trade2['trade_id']}")
    print(f"  Symbol  : {trade2['symbol']}")
    print(f"  Slot    : {trade2['trade_slot']}")
    print(f"  Size    : ${trade2['position_size_usd']:,.2f}")

    # Simulate TP1 hit on trade 1
    print("\n--- Simulating TP1 hit on Trade 1 ---")
    result = executor.check_exits(trade1, 79800.0)
    print(f"Event       : {result['event']}")
    print(f"TP Level    : {result['tp_level']}")
    print(f"PnL         : ${result['pnl_usd']:,.4f}")
    print(f"Breakeven   : {trade1['breakeven_set']}")
    print(f"New SL      : ${trade1['stop_loss']:,.2f}")
    print(f"Total fees  : ${trade1['total_fees_paid']:.4f}")

    # Simulate SL hit at breakeven on trade 1
    print("\n--- Simulating SL hit at breakeven on Trade 1 ---")
    result2 = executor.check_exits(trade1, 81000.0)
    print(f"Event       : {result2['event']}")
    print(f"Status      : {trade1['status']}")
    print(f"Total PnL   : ${trade1['realised_pnl_usd']:,.4f}")
    print(f"Total Fees  : ${trade1['total_fees_paid']:.4f}")

    # Simulate time limit on trade 2
    print("\n--- Simulating time limit on Trade 2 ---")
    trade2["open_time"] = "2020-01-01T00:00:00Z"  # Very old

    from risk_manager import RiskManager
    mock_state = {
        "account_balance": 10000.0,
        "open_trades": [],
        "consecutive_losses": 0,
        "daily_loss_usd": 0.0,
    }
    rm = RiskManager(mock_state)
    result3 = executor.check_exits(trade2, 3180.0, rm)
    print(f"Event       : {result3['event']}")
    print(f"Reason      : {result3['reason']}")
    print(f"Status      : {trade2['status']}")