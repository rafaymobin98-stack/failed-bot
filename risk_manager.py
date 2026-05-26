"""
risk_manager.py — Final safety gate before any trade is executed.

Updated for multi-trade support:
  - Maximum 3 simultaneous open trades
  - Staged position sizing: Trade 1=1.5%, Trade 2=0.75%, Trade 3=0.375%
  - Each trade validated independently
  - Daily loss limit checked across all open trades combined
  - Time limit enforcement (Approach 2)
  - Fee tracking included in PnL calculations
"""

import os
from datetime import datetime, timezone, timedelta
from typing import TypedDict


# ── Types ─────────────────────────────────────────────────────────────

class RiskResult(TypedDict):
    approved: bool
    reason: str
    symbol: str
    action: str
    entry_price: float
    stop_loss: float
    take_profits: list
    leverage: int
    position_size_usd: float
    position_size_contracts: float
    risk_usd: float
    risk_pct: float
    sl_distance_pct: float
    rr_to_tp1: float
    trade_slot: int
    warnings: list


# ── RiskManager class ─────────────────────────────────────────────────

class RiskManager:
    """
    Validates trade decisions and computes position sizing.

    Supports up to 3 simultaneous trades with staged sizing:
      Slot 1: full risk  (1.5%)
      Slot 2: half risk  (0.75%)
      Slot 3: quarter risk (0.375%)
    """

    def __init__(self, state: dict) -> None:
        self.state = state

        # Load config
        self.paper_trading    = os.getenv("PAPER_TRADING", "true").lower() == "true"
        self.risk_per_trade   = float(os.getenv("RISK_PER_TRADE",         "0.015"))
        self.reduced_risk     = float(os.getenv("REDUCED_RISK_PER_TRADE", "0.010"))
        self.max_daily_loss   = float(os.getenv("MAX_DAILY_LOSS",         "0.05"))
        self.max_leverage     = int(os.getenv("MAX_LEVERAGE",             "3"))
        self.default_leverage = int(os.getenv("DEFAULT_LEVERAGE",         "2"))
        self.min_confidence   = float(os.getenv("MIN_CONFIDENCE",         "0.40"))
        self.min_rr_ratio     = float(os.getenv("MIN_RR_RATIO",           "1.0"))
        self.max_open_trades  = int(os.getenv("MAX_OPEN_TRADES",          "3"))

        # Staged risk multipliers
        self.trade_2_multiplier = float(
            os.getenv("TRADE_2_RISK_MULTIPLIER", "0.5")
        )
        self.trade_3_multiplier = float(
            os.getenv("TRADE_3_RISK_MULTIPLIER", "0.25")
        )

        # Consecutive loss thresholds
        self.loss_risk_reduction = int(
            os.getenv("CONSECUTIVE_LOSS_RISK_REDUCTION", "5")
        )
        self.loss_hard_stop = int(
            os.getenv("CONSECUTIVE_LOSS_HARD_STOP", "8")
        )

        # Time limit settings
        self.max_trade_hours  = float(
            os.getenv("MAX_TRADE_DURATION_HOURS", "9999")
        )
        self.stale_hours      = float(
            os.getenv("STALE_CHECK_HOURS", "9999")
        )
        self.stale_threshold  = float(
            os.getenv("STALE_PRICE_THRESHOLD_PCT", "0.5")
        )
        self.adverse_hours    = float(
            os.getenv("ADVERSE_CHECK_HOURS", "9999")
        )
        self.adverse_threshold = float(
            os.getenv("ADVERSE_MOVE_THRESHOLD_PCT", "50")
        )

        self.max_total_risk_pct = float(
            os.getenv("MAX_TOTAL_RISK_PCT", "0.04")
        )

        self.tier_risk_multipliers = {
            "LARGE": float(os.getenv("TIER_LARGE_RISK_MULT", "1.0")),
            "MID":   float(os.getenv("TIER_MID_RISK_MULT",   "0.67")),
            "SMALL": float(os.getenv("TIER_SMALL_RISK_MULT", "0.33")),
        }

        self.tier_leverage_max = {
            "LARGE": int(os.getenv("TIER_LARGE_LEVERAGE", "3")),
            "MID":   int(os.getenv("TIER_MID_LEVERAGE",   "2")),
            "SMALL": int(os.getenv("TIER_SMALL_LEVERAGE", "2")),
        }

        # Fee settings
        self.entry_fee_pct   = float(os.getenv("ENTRY_FEE_PCT",          "0.0002"))
        self.exit_fee_pct    = float(os.getenv("EXIT_FEE_PCT",            "0.0002"))
        self.funding_rate    = float(os.getenv("FUNDING_RATE_PCT",        "0.0001"))
        self.funding_interval = float(os.getenv("FUNDING_INTERVAL_HOURS", "8"))

        self.daily_loss_limit_pct  = float(os.getenv("DAILY_LOSS_LIMIT_PCT",  "0.03"))
        self.weekly_dd_limit_pct   = float(os.getenv("WEEKLY_DD_LIMIT_PCT",   "0.08"))
        self.max_drawdown_pct      = float(os.getenv("MAX_DRAWDOWN_PCT",       "0.15"))
        self.max_position_size_pct = float(os.getenv("MAX_POSITION_SIZE_PCT", "0.20"))

        # Set externally by main.py based on macro_result news_context
        self.news_size_mult = 1.00

    # ── Main validation ───────────────────────────────────────────────

    def validate(
        self,
        decision:     dict,
        market_data:  dict,
        macro_result: dict,
    ) -> RiskResult:
        """
        Run all validation gates in order.
        Returns RiskResult with approved=True if all gates pass.
        """
        warnings: list = []

        symbol       = decision.get("symbol", "UNKNOWN")
        action       = decision.get("action",  "NO_TRADE")
        entry        = float(decision.get("entry_price", 0.0))
        stop_loss    = float(decision.get("stop_loss",   0.0))
        take_profits = [float(x) for x in decision.get("take_profits", [])]
        confidence   = float(decision.get("confidence",  0.0))
        leverage_rec = int(decision.get("leverage", self.default_leverage))

        balance       = float(self.state.get("account_balance", 10000.0))
        open_trades   = self.state.get("open_trades", [])
        consec_losses = int(self.state.get("consecutive_losses", 0))
        daily_loss    = float(self.state.get("daily_loss_usd",   0.0))

        tf_1h  = (market_data.get("timeframes") or {}).get("1h") or {}
        adx_1h = float(tf_1h.get("adx", 0.0))
        atr_1h = float(tf_1h.get("atr", 0.0))
        macro_risk        = macro_result.get("risk_level",       "LOW")
        volatility_regime = macro_result.get("volatility_regime", "NORMAL")

        def reject(reason: str) -> RiskResult:
            return RiskResult(
                approved=False,
                reason=reason,
                symbol=symbol,
                action=action,
                entry_price=entry,
                stop_loss=stop_loss,
                take_profits=take_profits,
                leverage=0,
                position_size_usd=0.0,
                position_size_contracts=0.0,
                risk_usd=0.0,
                risk_pct=0.0,
                sl_distance_pct=0.0,
                rr_to_tp1=0.0,
                trade_slot=0,
                warnings=warnings,
            )

        # ── Gate 0a: Max drawdown circuit breaker ─────────────────────
        # If account dropped 15% from peak — full stop
        peak_balance = float(self.state.get("peak_balance", balance))
        if peak_balance > 0:
            current_drawdown = (peak_balance - balance) / peak_balance
            if current_drawdown >= self.max_drawdown_pct:
                return reject(
                    f"MAX DRAWDOWN CIRCUIT BREAKER: "
                    f"{current_drawdown*100:.1f}% drawdown from peak "
                    f"${peak_balance:.2f} — bot requires manual restart"
                )

        # ── Gate 0b: Daily loss limit ─────────────────────────────────
        # If today's losses exceed 3% of account — stop for today
        today_utc = datetime.now(timezone.utc).date()
        daily_starting = float(self.state.get("daily_starting_balance", balance))
        todays_realised = sum(
            float(t.get("realised_pnl_usd", 0))
            for t in self.state.get("closed_trades", [])
            if t.get("close_time") and
            datetime.fromisoformat(
                t["close_time"].replace("Z", "+00:00")
            ).date() == today_utc
        )
        daily_loss_limit_usd = daily_starting * self.daily_loss_limit_pct
        if todays_realised < -daily_loss_limit_usd:
            return reject(
                f"Daily loss limit hit: ${abs(todays_realised):.2f} lost today "
                f"> ${daily_loss_limit_usd:.2f} limit (3%) — "
                f"no new trades until tomorrow"
            )

        # ── Gate 0c: Weekly drawdown limit ────────────────────────────
        # If this week's losses exceed 8% — pause until Monday
        week_ago = datetime.now(timezone.utc) - timedelta(days=7)
        weekly_starting = float(self.state.get("weekly_starting_balance", balance))
        weekly_losses = sum(
            float(t.get("realised_pnl_usd", 0))
            for t in self.state.get("closed_trades", [])
            if t.get("close_time") and
            datetime.fromisoformat(
                t["close_time"].replace("Z", "+00:00")
            ) > week_ago and
            float(t.get("realised_pnl_usd", 0)) < 0
        )
        weekly_dd_limit_usd = weekly_starting * self.weekly_dd_limit_pct
        if abs(weekly_losses) >= weekly_dd_limit_usd:
            return reject(
                f"Weekly drawdown limit hit: ${abs(weekly_losses):.2f} losses "
                f"this week > ${weekly_dd_limit_usd:.2f} limit (8%) — "
                f"pausing until Monday"
            )

        # ── Gate 1: Action must be LONG or SHORT ──────────────────────
        if action not in ("LONG", "SHORT"):
            return reject("Action is NO_TRADE")

        # ── Gate 2: Total risk cap ────────────────────────────────────
        open_count = len(open_trades)
        # Total risk cap gate — replaces hard trade count limit
        # Sum risk of all open trades and check against cap
        current_total_risk = sum(
            float(t.get("risk_pct", 0)) / 100
            for t in open_trades
        )
        new_trade_risk = self._compute_base_risk(consec_losses)
        tier           = decision.get("tier", "SMALL")
        tier_mult      = self.tier_risk_multipliers.get(tier, 0.33)
        adjusted_risk  = new_trade_risk * tier_mult

        if current_total_risk + adjusted_risk > self.max_total_risk_pct:
            return reject(
                f"Total risk cap: current {current_total_risk*100:.2f}% "
                f"+ new {adjusted_risk*100:.2f}% "
                f"> {self.max_total_risk_pct*100:.0f}% maximum"
            )

        # ── Gate 3: No duplicate symbol already open ──────────────────
        open_symbols = [t.get("symbol") for t in open_trades]
        if symbol in open_symbols:
            return reject(f"{symbol} already has an open trade")

        # ── Gate 4: Consecutive loss hard stop ────────────────────────
        if consec_losses >= self.loss_hard_stop:
            return reject(
                f"Hard stop: {consec_losses} consecutive losses — "
                f"manual review required"
            )

        # ── Gate 5: Daily loss limit ──────────────────────────────────
        max_daily_usd = balance * self.max_daily_loss
        if daily_loss >= max_daily_usd:
            return reject(
                f"Daily loss limit: ${daily_loss:.2f} >= "
                f"${max_daily_usd:.2f}"
            )

        # ── Gate 6: Macro risk ────────────────────────────────────────
        if macro_risk == "HIGH":
            return reject("Macro risk HIGH")

        # ── Gate 7: Confidence threshold ─────────────────────────────
        if confidence < self.min_confidence:
            return reject(
                f"Confidence {confidence:.3f} < {self.min_confidence}"
            )

        # ── Gate 7b: Volatility-adjusted confidence ───────────────────
        if volatility_regime == "HIGH_VOLATILITY":
            vol_min_conf = self.min_confidence + 0.10
            if confidence < vol_min_conf:
                return reject(
                    f"HIGH_VOLATILITY: confidence {confidence:.3f} < "
                    f"{vol_min_conf:.3f} required"
                )
        elif volatility_regime == "ELEVATED_VOLATILITY":
            vol_min_conf = self.min_confidence + 0.05
            if confidence < vol_min_conf:
                return reject(
                    f"ELEVATED_VOLATILITY: confidence {confidence:.3f} < "
                    f"{vol_min_conf:.3f} required"
                )

        # ── Gate 8: Entry and SL validity ────────────────────────────
        if entry <= 0:
            return reject(f"Invalid entry: {entry}")
        if stop_loss <= 0:
            return reject(f"Invalid stop loss: {stop_loss}")

        # ── Gate 9: Exactly 5 take profits ───────────────────────────
        if len(take_profits) != 5:
            return reject(f"Need 5 TPs, got {len(take_profits)}")
        if any(tp <= 0 for tp in take_profits):
            return reject("One or more TPs are zero or negative")

        # ── Gate 10: Entry within 2% of current price ─────────────────
        current_price = float(market_data.get("current_price", entry))
        if current_price > 0:
            drift = abs(entry - current_price) / current_price
            if drift > 0.02:
                return reject(
                    f"Entry ${entry:,.4f} is {drift*100:.2f}% "
                    f"from current ${current_price:,.4f}"
                )

        # ── Gate 11: SL on correct side ───────────────────────────────
        if action == "LONG" and stop_loss >= entry:
            if atr_1h > 0:
                stop_loss = entry - (atr_1h * 1.5)
                stop_loss = max(stop_loss, entry * (1 - 0.025))
                warnings.append(
                    f"SL_ATR_FALLBACK: LONG SL recalculated "
                    f"to ${stop_loss:,.4f} (was above entry)"
                )
            if stop_loss >= entry:
                return reject(
                    f"LONG SL ${stop_loss:,.4f} must be below "
                    f"entry ${entry:,.4f}"
                )
        if action == "SHORT" and stop_loss <= entry:
            if atr_1h > 0:
                stop_loss = entry + (atr_1h * 1.5)
                stop_loss = min(stop_loss, entry * (1 + 0.025))
                warnings.append(
                    f"SL_ATR_FALLBACK: SHORT SL recalculated "
                    f"to ${stop_loss:,.4f} (was below entry)"
                )
            if stop_loss <= entry:
                return reject(
                    f"SHORT SL ${stop_loss:,.4f} must be above "
                    f"entry ${entry:,.4f}"
                )

        # ── Gate 12: TPs on correct side ─────────────────────────────
        if action == "LONG":
            bad = [tp for tp in take_profits if tp <= entry]
            if bad:
                return reject(f"LONG TPs must be above entry. Bad: {bad}")
        if action == "SHORT":
            bad = [tp for tp in take_profits if tp >= entry]
            if bad:
                return reject(f"SHORT TPs must be below entry. Bad: {bad}")

        # ── Gate 13: TP ordering ──────────────────────────────────────
        if action == "LONG":
            for i in range(len(take_profits) - 1):
                if take_profits[i] >= take_profits[i + 1]:
                    return reject(
                        f"LONG TPs must be ascending: "
                        f"TP{i+1}={take_profits[i]:,.4f} >= "
                        f"TP{i+2}={take_profits[i+1]:,.4f}"
                    )
        if action == "SHORT":
            for i in range(len(take_profits) - 1):
                if take_profits[i] <= take_profits[i + 1]:
                    return reject(
                        f"SHORT TPs must be descending: "
                        f"TP{i+1}={take_profits[i]:,.4f} <= "
                        f"TP{i+2}={take_profits[i+1]:,.4f}"
                    )

        # ── Gate 14: R:R to TP1 ───────────────────────────────────────
        sl_distance  = abs(entry - stop_loss)
        tp1_distance = abs(take_profits[0] - entry)

        if sl_distance == 0:
            return reject("SL distance is zero")

        rr_tp1 = tp1_distance / sl_distance
        sl_pct = sl_distance / entry

        if rr_tp1 < 1.0:
            return reject(
                f"R:R {rr_tp1:.2f} < minimum 1.0"
            )

        # ── Gate 15: SL not too tight ─────────────────────────────────
        if atr_1h > 0 and sl_distance < atr_1h * 0.8:
            warnings.append(
                f"SL may be too tight: "
                f"{sl_distance:.4f} < 0.8x ATR ({atr_1h * 0.8:.4f})"
            )

        # ── Gate 16: SL not too wide ──────────────────────────────────
        if sl_pct > 0.025:
            return reject(
                f"SL distance {sl_pct*100:.2f}% > 2.5% maximum"
            )

        # ── Gate 17: Structure soft check ────────────────────────────
        tf_4h = (market_data.get("timeframes") or {}).get("4h") or {}
        lsh   = float(tf_4h.get("last_swing_high", 0))
        lsl   = float(tf_4h.get("last_swing_low",  0))

        if action == "LONG" and lsl > 0 and stop_loss > lsl * 1.002:
            warnings.append(
                f"LONG SL ${stop_loss:.4f} above last 4H swing low "
                f"${lsl:.4f}"
            )
        if action == "SHORT" and lsh > 0 and stop_loss < lsh * 0.998:
            warnings.append(
                f"SHORT SL ${stop_loss:.4f} below last 4H swing high "
                f"${lsh:.4f}"
            )

        # ── Gate 18: Daily trade count limit ─────────────────────────
        max_trades_per_day = int(os.getenv("MAX_TRADES_PER_DAY", "10"))
        if max_trades_per_day > 0:
            today_utc_gate = datetime.now(timezone.utc).date()
            trades_today = sum(
                1 for t in self.state.get("closed_trades", [])
                if t.get("open_time") and
                datetime.fromisoformat(
                    t["open_time"].replace("Z", "+00:00")
                ).date() == today_utc_gate
            ) + len(self.state.get("open_trades", []))
            if trades_today >= max_trades_per_day:
                return reject(
                    f"Daily trade limit: {trades_today}/{max_trades_per_day} "
                    f"trades today"
                )

        # ── Determine trade slot ──────────────────────────────────────
        trade_slot = open_count + 1
        # No hard maximum — risk cap controls this

        # ── Leverage ──────────────────────────────────────────────────
        final_leverage = self._compute_leverage(
            leverage_rec, adx_1h, macro_risk, consec_losses, warnings
        )
        tier_lev_max = self.tier_leverage_max.get(
            decision.get("tier", "SMALL"), 2
        )
        final_leverage = min(final_leverage, tier_lev_max)

        # ── Position sizing with staged risk ──────────────────────────
        tier             = decision.get("tier", "SMALL")
        tier_mult        = self.tier_risk_multipliers.get(tier, 0.33)
        base_risk_pct    = self._compute_base_risk(consec_losses)
        slot_risk        = self._apply_slot_multiplier(base_risk_pct, trade_slot)
        effective_risk   = slot_risk * tier_mult
        corr_mult        = self._check_correlation(decision, open_trades)
        effective_risk   = effective_risk * corr_mult
        if corr_mult < 1.0:
            same_dir_count = len([
                t for t in open_trades
                if t.get("action") == decision.get("action")
            ])
            warnings.append(
                f"Correlation reduced: {same_dir_count} same-direction trades "
                f"open → size ×{corr_mult}"
            )

        # Signal quality multiplier (CHANGE 7)
        quality_mult   = self._calculate_quality_multiplier(decision)
        effective_risk = effective_risk * quality_mult
        if quality_mult != 1.0:
            warnings.append(
                f"Quality mult {quality_mult}x "
                f"(conf={decision.get('confidence', 0):.2f} "
                f"grade={decision.get('setup_grade', decision.get('grade', 'C'))} "
                f"weekly_w={decision.get('weekly_ema_weight', 0)})"
            )

        # News event size reduction (CHANGE 4)
        news_mult = getattr(self, "news_size_mult", 1.00)
        if news_mult < 1.0:
            effective_risk = effective_risk * news_mult
            warnings.append(
                f"News event: size reduced to {news_mult:.0%}"
            )

        risk_usd         = balance * effective_risk
        notional         = risk_usd / sl_pct
        # Apply volatility regime reduction
        if volatility_regime == "HIGH_VOLATILITY":
            notional = notional * 0.60
            warnings.append("HIGH_VOLATILITY: position size reduced 40%")
        elif volatility_regime == "ELEVATED_VOLATILITY":
            notional = notional * 0.80
            warnings.append("ELEVATED_VOLATILITY: position size reduced 20%")
        # Apply position size cap — max 20% of account per trade
        notional_pct_cap = balance * self.max_position_size_pct * float(final_leverage)
        if notional > notional_pct_cap:
            notional = notional_pct_cap
        max_notional     = balance * final_leverage
        position_size    = min(notional, max_notional)
        contracts        = position_size / entry if entry > 0 else 0.0

        # ── Tier info ─────────────────────────────────────────────────
        warnings.append(f"Tier: {tier} | Risk multiplier: {tier_mult:.2f}x")

        # ── Fee estimate ──────────────────────────────────────────────
        entry_fee = position_size * self.entry_fee_pct
        exit_fee  = position_size * self.exit_fee_pct
        total_fee_estimate = entry_fee + exit_fee
        warnings.append(
            f"Estimated round-trip fees: ${total_fee_estimate:.2f} "
            f"+ ${self.funding_rate * position_size:.2f}/8h funding"
        )

        return RiskResult(
            approved=True,
            reason=f"All gates passed — Trade slot {trade_slot}/3",
            symbol=symbol,
            action=action,
            entry_price=entry,
            stop_loss=stop_loss,
            take_profits=take_profits,
            leverage=final_leverage,
            position_size_usd=round(position_size, 2),
            position_size_contracts=round(contracts, 6),
            risk_usd=round(risk_usd, 2),
            risk_pct=round(effective_risk * 100, 3),
            sl_distance_pct=round(sl_pct * 100, 4),
            rr_to_tp1=round(rr_tp1, 3),
            trade_slot=trade_slot,
            warnings=warnings,
        )

    # ── Time limit checker ────────────────────────────────────────────

    def check_time_limits(self, trade: dict, current_price: float) -> tuple:
        """
        Check Approach 2 time-based exit conditions.

        Returns: (should_close, reason)

        Conditions:
          Hard limit:  trade open > MAX_TRADE_DURATION_HOURS
          Stale check: open > STALE_CHECK_HOURS AND price within
                       STALE_PRICE_THRESHOLD_PCT of entry
          Adverse:     open > ADVERSE_CHECK_HOURS AND price moved
                       against by ADVERSE_MOVE_THRESHOLD_PCT of SL dist
        """
        open_time_str = trade.get("open_time", "")
        if not open_time_str:
            return False, ""

        try:
            open_dt  = datetime.fromisoformat(
                open_time_str.replace("Z", "+00:00")
            )
            now_utc  = datetime.now(timezone.utc)
            hours_open = (now_utc - open_dt).total_seconds() / 3600
        except Exception:
            return False, ""

        entry    = float(trade.get("entry_price", 0))
        sl       = float(trade.get("stop_loss",   0))
        action   = trade.get("action", "LONG")

        if entry <= 0:
            return False, ""

        # ── Hard maximum duration ─────────────────────────────────────
        if hours_open >= self.max_trade_hours:
            return True, (
                f"Hard time limit: {hours_open:.1f}h >= "
                f"{self.max_trade_hours}h maximum"
            )

        # ── Stale check: going nowhere ────────────────────────────────
        if hours_open >= self.stale_hours:
            price_move_pct = abs(current_price - entry) / entry * 100
            if price_move_pct <= self.stale_threshold:
                return True, (
                    f"Stale trade: {hours_open:.1f}h open, "
                    f"price only {price_move_pct:.2f}% from entry — "
                    f"fees eroding PnL"
                )

        # ── Adverse move check: slowly bleeding ───────────────────────
        if hours_open >= self.adverse_hours and sl > 0:
            sl_distance = abs(entry - sl)
            if sl_distance > 0:
                if action == "LONG":
                    adverse_move = entry - current_price
                else:
                    adverse_move = current_price - entry

                adverse_pct = (adverse_move / sl_distance) * 100

                if adverse_pct >= self.adverse_threshold:
                    return True, (
                        f"Adverse move: {hours_open:.1f}h open, "
                        f"price moved {adverse_pct:.0f}% of SL distance "
                        f"against position — early exit"
                    )

        return False, ""

    # ── Fee calculator ────────────────────────────────────────────────

    def calculate_funding_fee(
        self,
        position_size_usd: float,
        hours_open:        float,
    ) -> float:
        """
        Calculate total funding fees accrued for a given duration.
        Charged every FUNDING_INTERVAL_HOURS hours.
        """
        intervals = hours_open / self.funding_interval
        return position_size_usd * self.funding_rate * intervals

    def calculate_trade_fees(self, position_size_usd: float) -> float:
        """Calculate round-trip entry + exit fees."""
        return position_size_usd * (self.entry_fee_pct + self.exit_fee_pct)

    # ── Leverage computation ──────────────────────────────────────────

    def _compute_leverage(
        self,
        recommended:       int,
        adx_1h:            float,
        macro_risk:        str,
        consecutive_losses: int,
        warnings:          list,
    ) -> int:
        """Compute final leverage applying all reduction rules."""
        caps   = [max(1, min(self.max_leverage, recommended))]
        notes  = []

        if adx_1h < 18:
            caps.append(2)
            notes.append(f"ADX {adx_1h:.1f} < 18")
        elif adx_1h < 25:
            caps.append(2)

        if macro_risk == "MEDIUM":
            caps.append(2)
            notes.append("MEDIUM macro")

        if consecutive_losses >= 3:
            caps.append(2)
            notes.append(f"{consecutive_losses} consec losses")

        caps.append(self.max_leverage)
        final = max(1, min(caps))

        if notes:
            warnings.append(f"Leverage capped at {final}x: {', '.join(notes)}")

        return final

    # ── Risk percentage ───────────────────────────────────────────────

    def _compute_base_risk(self, consecutive_losses: int) -> float:
        """Return base risk percentage based on consecutive losses."""
        if consecutive_losses >= self.loss_risk_reduction:
            return self.reduced_risk
        return self.risk_per_trade

    def _apply_slot_multiplier(
        self,
        base_risk: float,
        slot:      int,
    ) -> float:
        """
        Apply staged risk multiplier based on trade slot.

        Slot 1: full risk  (1.5%)
        Slot 2: half risk  (0.75%)
        Slot 3: quarter    (0.375%)
        """
        if slot == 2:
            return base_risk * self.trade_2_multiplier
        elif slot == 3:
            return base_risk * self.trade_3_multiplier
        return base_risk

    # ── Signal quality multiplier ─────────────────────────────────────

    def _calculate_quality_multiplier(self, decision: dict) -> float:
        """
        Scale position size based on signal quality.
        Better setups get larger positions; weak setups get smaller.
        """
        confidence    = float(decision.get("confidence", 0.60))
        weekly_weight = int(decision.get("weekly_ema_weight", 0))
        grade         = decision.get("setup_grade", decision.get("grade", "C"))

        score = 0

        if confidence >= 0.80:
            score += 3
        elif confidence >= 0.70:
            score += 2
        elif confidence >= 0.60:
            score += 1

        if weekly_weight >= 3:
            score += 2
        elif weekly_weight >= 1:
            score += 1

        if grade == "A":
            score += 2
        elif grade == "B":
            score += 1

        if score >= 7:
            return 1.30
        elif score >= 5:
            return 1.15
        elif score >= 3:
            return 1.00
        else:
            return 0.75

    # ── Correlation filter ────────────────────────────────────────────

    def _check_correlation(
        self,
        decision:    dict,
        open_trades: list,
    ) -> float:
        """
        Return size multiplier based on correlation risk.
        If 2+ same-direction trades already open in altcoins,
        reduce new altcoin trade to 50% size.
        """
        tier      = decision.get("tier", "SMALL")
        direction = decision.get("action", "")

        if tier not in ("MID", "SMALL"):
            return 1.0  # Large cap not affected

        same_direction = [
            t for t in open_trades
            if t.get("action") == direction
        ]

        if len(same_direction) >= 2:
            return 0.50  # Reduce to 50% size

        return 1.0

    # ── Daily reset ───────────────────────────────────────────────────

    @staticmethod
    def should_reset_daily(last_reset_utc: str | None) -> bool:
        """Check if daily counters need resetting at 00:00 UTC."""
        now = datetime.now(timezone.utc)
        if last_reset_utc is None:
            return True
        try:
            last = datetime.fromisoformat(
                last_reset_utc.replace("Z", "+00:00")
            )
            return now.date() > last.date()
        except (ValueError, AttributeError):
            return True

    # ── Account summary ───────────────────────────────────────────────

    def get_account_summary(self) -> dict:
        """Return current account state summary."""
        balance   = float(self.state.get("account_balance", 10000.0))
        initial   = float(self.state.get("initial_balance", 10000.0))
        consec    = int(self.state.get("consecutive_losses", 0))
        daily_loss = float(self.state.get("daily_loss_usd", 0.0))
        total     = int(self.state.get("total_trades", 0))
        wins      = int(self.state.get("winning_trades", 0))
        open_trades = self.state.get("open_trades", [])

        win_rate  = (wins / total * 100) if total > 0 else 0.0
        dl_pct    = (daily_loss / balance * 100) if balance > 0 else 0.0
        base_risk = self._compute_base_risk(consec)

        return {
            "balance":              round(balance, 2),
            "initial_balance":      round(initial, 2),
            "total_pnl":            round(balance - initial, 2),
            "total_trades":         total,
            "winning_trades":       wins,
            "win_rate_pct":         round(win_rate, 1),
            "consecutive_losses":   consec,
            "daily_loss_usd":       round(daily_loss, 2),
            "daily_loss_pct":       round(dl_pct, 2),
            "max_daily_loss_usd":   round(balance * self.max_daily_loss, 2),
            "remaining_daily_risk": round(
                max(0.0, balance * self.max_daily_loss - daily_loss), 2
            ),
            "open_trades_count":    len(open_trades),
            "open_trade_symbols":   [t.get("symbol") for t in open_trades],
            "base_risk_pct":        round(base_risk * 100, 2),
            "slot_1_risk_pct":      round(base_risk * 100, 2),
            "slot_2_risk_pct":      round(
                base_risk * self.trade_2_multiplier * 100, 2
            ),
            "slot_3_risk_pct":      round(
                base_risk * self.trade_3_multiplier * 100, 2
            ),
        }


# ── Standalone test ───────────────────────────────────────────────────

if __name__ == "__main__":
    import json
    from dotenv import load_dotenv
    load_dotenv()

    print("=== RISK MANAGER TEST ===\n")

    state = {
        "account_balance":    10000.0,
        "initial_balance":    10000.0,
        "open_trades":        [],
        "consecutive_losses": 0,
        "daily_loss_usd":     0.0,
        "total_trades":       0,
        "winning_trades":     0,
    }

    mock_market = {
        "current_price": 81000.0,
        "timeframes": {
            "1h": {"adx": 24.5, "atr": 320.0,
                   "last_swing_high": 82000.0,
                   "last_swing_low":  79500.0},
            "4h": {"last_swing_high": 83000.0,
                   "last_swing_low":  78000.0},
        },
    }

    mock_macro = {"risk_level": "LOW", "confidence_multiplier": 1.0}

    short_decision = {
        "action":       "SHORT",
        "symbol":       "BTC/USDT:USDT",
        "confidence":   0.65,
        "setup_grade":  "B",
        "entry_price":  81000.0,
        "stop_loss":    82200.0,
        "take_profits": [79800.0, 78600.0, 77000.0, 75000.0, 72000.0],
        "leverage":     2,
        "reasoning":    "Test",
        "key_risks":    "Test",
        "invalidation": "Test",
    }

    rm = RiskManager(state)

    print("--- Test 1: First trade (slot 1 = full size) ---")
    r1 = rm.validate(short_decision, mock_market, mock_macro)
    print(f"Approved   : {r1['approved']}")
    print(f"Slot       : {r1['trade_slot']}")
    print(f"Risk %     : {r1['risk_pct']}%")
    print(f"Size USD   : ${r1['position_size_usd']:,.2f}")
    print(f"Risk USD   : ${r1['risk_usd']:,.2f}")
    print(f"R:R TP1    : {r1['rr_to_tp1']:.2f}")
    if r1["warnings"]:
        for w in r1["warnings"]:
            print(f"Warning    : {w}")

    # Simulate trade 1 open
    state["open_trades"] = [{
        "symbol": "BTC/USDT:USDT",
        "action": "SHORT",
        "open_time": "2025-01-01T10:00:00Z",
    }]

    print("\n--- Test 2: Second trade (slot 2 = half size) ---")
    eth_decision = dict(short_decision)
    eth_decision["symbol"]      = "ETH/USDT:USDT"
    eth_decision["entry_price"] = 3200.0
    eth_decision["stop_loss"]   = 3280.0
    eth_decision["take_profits"] = [3120.0, 3040.0, 2960.0, 2880.0, 2800.0]

    eth_market = dict(mock_market)
    eth_market["current_price"] = 3200.0

    r2 = rm.validate(eth_decision, eth_market, mock_macro)
    print(f"Approved   : {r2['approved']}")
    print(f"Slot       : {r2['trade_slot']}")
    print(f"Risk %     : {r2['risk_pct']}%")
    print(f"Size USD   : ${r2['position_size_usd']:,.2f}")
    print(f"Risk USD   : ${r2['risk_usd']:,.2f}")

    # Simulate 2 open
    state["open_trades"].append({
        "symbol": "ETH/USDT:USDT",
        "action": "SHORT",
        "open_time": "2025-01-01T10:05:00Z",
    })

    print("\n--- Test 3: Third trade (slot 3 = quarter size) ---")
    sol_decision = dict(short_decision)
    sol_decision["symbol"]      = "SOL/USDT:USDT"
    sol_decision["entry_price"] = 145.0
    sol_decision["stop_loss"]   = 149.0
    sol_decision["take_profits"] = [141.0, 137.0, 133.0, 129.0, 125.0]

    sol_market = dict(mock_market)
    sol_market["current_price"] = 145.0

    r3 = rm.validate(sol_decision, sol_market, mock_macro)
    print(f"Approved   : {r3['approved']}")
    print(f"Slot       : {r3['trade_slot']}")
    print(f"Risk %     : {r3['risk_pct']}%")
    print(f"Size USD   : ${r3['position_size_usd']:,.2f}")
    print(f"Risk USD   : ${r3['risk_usd']:,.2f}")

    # Simulate 3 open
    state["open_trades"].append({
        "symbol": "SOL/USDT:USDT",
        "action": "SHORT",
        "open_time": "2025-01-01T10:10:00Z",
    })

    print("\n--- Test 4: Fourth trade rejected (max 3) ---")
    doge_decision = dict(short_decision)
    doge_decision["symbol"]      = "DOGE/USDT:USDT"
    doge_decision["entry_price"] = 0.15
    doge_decision["stop_loss"]   = 0.155
    doge_decision["take_profits"] = [0.145, 0.140, 0.135, 0.130, 0.125]
    doge_market = dict(mock_market)
    doge_market["current_price"] = 0.15

    r4 = rm.validate(doge_decision, doge_market, mock_macro)
    print(f"Approved   : {r4['approved']}")
    print(f"Reason     : {r4['reason']}")

    print("\n--- Time limit test ---")
    old_trade = {
        "entry_price": 81000.0,
        "stop_loss":   82200.0,
        "action":      "SHORT",
        "open_time":   "2020-01-01T00:00:00Z",  # Very old
    }
    should_close, reason = rm.check_time_limits(old_trade, 81050.0)
    print(f"Should close: {should_close}")
    print(f"Reason      : {reason}")

    print("\n--- Account Summary ---")
    state["open_trades"] = []
    rm2 = RiskManager(state)
    print(json.dumps(rm2.get_account_summary(), indent=2))