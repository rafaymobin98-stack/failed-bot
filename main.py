"""
main.py — Main orchestrator for the AI crypto futures trading bot.

Updated for:
  - Dynamic symbol fetching (SYMBOLS=AUTO)
  - Maximum 3 simultaneous open trades
  - Rule engine default (USE_CLAUDE=false)
  - Claude available via USE_CLAUDE=true after day 3-4
  - Approach 2 time limits enforced every 5 minutes
  - Fee tracking in state
  - Weekly cycle context in logs
  - Pairs sorted by volume, assessed in priority order
"""

import json
import os
import signal
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import schedule
from dotenv import load_dotenv

from logger import Logger
from macro_analyst import MacroAnalyst
from data_collector import DataCollector
from risk_manager import RiskManager
from trade_executor import TradeExecutor
from rule_engine import RuleEngine


# ── Constants ─────────────────────────────────────────────────────────

BOT_VERSION = "3.0"
STATE_FILE  = "cache/state.json"
LOG_DIR     = "logs"
CACHE_DIR   = "cache"

REQUIRED_ENV_VARS = ["ANTHROPIC_API_KEY"]


# ── Default state ─────────────────────────────────────────────────────

def default_state(account_size: float) -> dict:
    """Return fresh default state dict."""
    return {
        "account_balance":        account_size,
        "initial_balance":        account_size,
        "open_trades":            [],        # List of up to 3 trade dicts
        "closed_trades":          [],
        "total_trades":           0,
        "winning_trades":         0,
        "losing_trades":          0,
        "breakeven_trades":       0,
        "consecutive_losses":     0,
        "max_consecutive_losses": 0,
        "daily_loss_usd":         0.0,
        "daily_trade_count":      0,
        "total_fees_paid":        0.0,
        "last_daily_reset":       None,
        "cycle_count":            0,
        "last_cycle_time":        None,
        "bot_start_time":         datetime.now(timezone.utc).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        ),
        "engine_mode":            "RULE_ENGINE",
    }


# ── State persistence ─────────────────────────────────────────────────

def load_state(account_size: float, log: Logger) -> dict:
    """Load state from cache/state.json. Returns default if missing."""
    path = Path(STATE_FILE)
    if not path.exists():
        log.info("STATE_NEW", {"message": "No state file — starting fresh"})
        return default_state(account_size)

    try:
        with open(path, "r", encoding="utf-8") as f:
            state = json.load(f)

        # Migrate old single-trade format to list format
        if "open_trade" in state and "open_trades" not in state:
            old = state.pop("open_trade", None)
            state["open_trades"] = [old] if old else []
            log.info("STATE_MIGRATED", {
                "message": "Migrated open_trade to open_trades list"
            })

        open_count = len(state.get("open_trades", []))
        log.info("STATE_RESTORED", {
            "balance":      state.get("account_balance"),
            "total_trades": state.get("total_trades"),
            "open_trades":  open_count,
            "cycle_count":  state.get("cycle_count"),
        })
        print(
            f"\033[92m  STATE RESTORED  |  "
            f"Balance: ${state.get('account_balance', 0):,.2f}  |  "
            f"Trades: {state.get('total_trades', 0)}  |  "
            f"Open: {open_count}  |  "
            f"Cycles: {state.get('cycle_count', 0)}\033[0m"
        )
        return state

    except (json.JSONDecodeError, KeyError, TypeError) as exc:
        log.error("STATE_CORRUPT", {"error": str(exc)})
        return default_state(account_size)


def save_state(state: dict, log: Logger) -> None:
    """Save state atomically to prevent corruption on crash."""
    try:
        Path(CACHE_DIR).mkdir(parents=True, exist_ok=True)
        tmp = STATE_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(state, f, indent=2, default=str)
        os.replace(tmp, STATE_FILE)
    except OSError as exc:
        log.error("STATE_SAVE_FAILED", {"error": str(exc)})


# ── Environment validation ────────────────────────────────────────────

def validate_environment(log: Logger, use_claude: bool) -> bool:
    """Validate required environment variables."""
    missing = []

    if use_claude and not os.getenv("ANTHROPIC_API_KEY"):
        missing.append("ANTHROPIC_API_KEY")

    if not os.getenv("MEXC_API_KEY"):
        print(
            "\033[93m  WARNING: MEXC_API_KEY not set. "
            "Live trading disabled.\033[0m"
        )

    if missing:
        for var in missing:
            log.error("CONFIG_ERROR", {"missing": var})
        print(
            f"\033[91m  ERROR: Missing: {', '.join(missing)}\033[0m"
        )
        return False

    return True


# ── Daily reset ───────────────────────────────────────────────────────

def check_and_reset_daily(state: dict, log: Logger) -> None:
    """Reset daily counters at 00:00 UTC."""
    if RiskManager.should_reset_daily(state.get("last_daily_reset")):
        prev_loss  = state.get("daily_loss_usd", 0.0)
        prev_count = state.get("daily_trade_count", 0)
        state["daily_loss_usd"]    = 0.0
        state["daily_trade_count"] = 0
        state["last_daily_reset"]  = datetime.now(timezone.utc).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        )
        log.info("DAILY_RESET", {
            "prev_loss":  prev_loss,
            "prev_count": prev_count,
        })


# ── Trade closer ──────────────────────────────────────────────────────

def close_trade(
    state:   dict,
    trade:   dict,
    reason:  str,
    pnl_usd: float,
    log:     Logger,
) -> None:
    """
    Finalise a closed trade.
    Updates all state counters, moves trade to closed list.
    """
    symbol = trade.get("symbol", "UNKNOWN")
    trade["status"] = "CLOSED"

    # Update balance
    state["account_balance"] = round(
        float(state["account_balance"]) + pnl_usd, 2
    )

    # Update fee tracking
    trade_fees = float(trade.get("total_fees_paid", 0.0))
    state["total_fees_paid"] = round(
        float(state.get("total_fees_paid", 0.0)) + trade_fees, 4
    )

    # Update counters
    state["total_trades"]      = int(state.get("total_trades", 0)) + 1
    state["daily_trade_count"] = int(state.get("daily_trade_count", 0)) + 1

    won = pnl_usd > 0
    be  = abs(pnl_usd) < 0.01

    if won:
        state["winning_trades"]     = int(state.get("winning_trades",  0)) + 1
        state["consecutive_losses"] = 0
    elif be:
        state["breakeven_trades"]   = int(state.get("breakeven_trades", 0)) + 1
        state["consecutive_losses"] = 0
    else:
        state["losing_trades"]      = int(state.get("losing_trades",   0)) + 1
        state["consecutive_losses"] = int(
            state.get("consecutive_losses", 0)
        ) + 1
        state["daily_loss_usd"] = float(
            state.get("daily_loss_usd", 0.0)
        ) + abs(pnl_usd)

    state["max_consecutive_losses"] = max(
        int(state.get("max_consecutive_losses", 0)),
        int(state.get("consecutive_losses", 0)),
    )

    # Remove from open trades
    state["open_trades"] = [
        t for t in state.get("open_trades", [])
        if t.get("trade_id") != trade.get("trade_id")
    ]

    # Add to closed trades (keep last 500)
    closed = state.get("closed_trades", [])
    closed.append(trade)
    state["closed_trades"] = closed[-500:]

    # Win rate
    total    = int(state.get("total_trades", 1))
    wins     = int(state.get("winning_trades", 0))
    win_rate = wins / total * 100 if total > 0 else 0.0

    log.trade("TRADE_CLOSE", {
        "symbol":       symbol,
        "action":       trade.get("action"),
        "reason":       reason,
        "entry_price":  trade.get("entry_price"),
        "exit_price":   trade.get("current_price"),
        "pnl_usd":      pnl_usd,
        "fees_paid":    trade_fees,
        "net_pnl":      round(pnl_usd, 4),
        "new_balance":  state["account_balance"],
        "win_rate":     win_rate,
        "open_trades":  len(state.get("open_trades", [])),
        "consec_losses": state["consecutive_losses"],
    }, symbol=symbol)


# ── Exit checker (every 5 minutes) ───────────────────────────────────

def run_exit_checker(
    state:    dict,
    executor: TradeExecutor,
    log:      Logger,
    exchange,
) -> None:
    """
    Check all open trades for exit conditions every 5 minutes.

    Checks independently:
      - Time limits (Approach 2)
      - Stop loss hits
      - Take profit hits
    """
    open_trades = state.get("open_trades", [])
    if not open_trades:
        return

    # Build risk manager for time limit checks
    rm = RiskManager(state)

    # Fetch current prices for all open symbols using the shared exchange object
    prices: dict = {}
    try:
        for trade in open_trades:
            sym = trade.get("symbol", "")
            if sym and sym not in prices:
                try:
                    ticker = exchange.fetch_ticker(sym)
                    prices[sym] = float(ticker.get("last", 0.0))
                    time.sleep(0.1)
                except Exception:
                    pass
    except Exception as exc:
        log.error("EXIT_CHECK_PRICE_FETCH", {"error": str(exc)})
        return

    # Check each open trade
    trades_to_process = list(open_trades)  # Copy to avoid mutation during loop

    for trade in trades_to_process:
        sym           = trade.get("symbol", "")
        current_price = prices.get(sym, 0.0)

        if current_price <= 0:
            continue

        result = executor.check_exits(trade, current_price, rm)

        if result["event"] == "NONE":
            # Update trade in state with latest fees/price
            _update_trade_in_state(state, result["trade"])
            continue

        event    = result["event"]
        pnl_usd  = result["pnl_usd"]
        tp_level = result.get("tp_level", 0)

        if event == "TP_HIT":
            log.trade("TRADE_TP_HIT", {
                "symbol":       sym,
                "tp_level":     tp_level,
                "price":        current_price,
                "pnl_usd":      pnl_usd,
                "breakeven_set": trade.get("breakeven_set"),
                "fees_paid":    trade.get("total_fees_paid", 0),
            }, symbol=sym)

            if result["close_trade"]:
                close_trade(
                    state, result["trade"],
                    "ALL_TPS_HIT", result["trade"]["realised_pnl_usd"],
                    log,
                )
            else:
                _update_trade_in_state(state, result["trade"])
                if trade.get("breakeven_set") and tp_level == 1:
                    log.trade("TRADE_BREAKEVEN", {
                        "symbol": sym,
                        "new_sl": trade["stop_loss"],
                    }, symbol=sym)

        elif event == "SL_HIT":
            log.trade("TRADE_SL_HIT", {
                "symbol":        sym,
                "price":         current_price,
                "pnl_usd":       pnl_usd,
                "was_breakeven": trade.get("breakeven_set"),
                "fees_paid":     trade.get("total_fees_paid", 0),
            }, symbol=sym)
            close_trade(
                state, result["trade"], "SL_HIT",
                result["trade"]["realised_pnl_usd"], log,
            )
            if result.get("reentry_eligible"):
                reentry_info = {
                    "symbol":     result["reentry_symbol"],
                    "direction":  result["reentry_direction"],
                    "after_time": result["reentry_after_time"],
                }
                rq = state.get("reentry_queue", [])
                rq.append(reentry_info)
                state["reentry_queue"] = rq[-10:]
                log.info("REENTRY_QUEUED", reentry_info)

        elif event == "TIME_EXIT":
            log.trade("TRADE_TIME_EXIT", {
                "symbol":   sym,
                "price":    current_price,
                "pnl_usd":  pnl_usd,
                "reason":   result.get("reason", ""),
                "fees_paid": trade.get("total_fees_paid", 0),
            }, symbol=sym)
            close_trade(
                state, result["trade"], result.get("reason", "TIME_EXIT"),
                result["trade"]["realised_pnl_usd"], log,
            )

    save_state(state, log)


def _update_trade_in_state(state: dict, updated_trade: dict) -> None:
    """Update a single trade in the open_trades list."""
    trade_id = updated_trade.get("trade_id")
    trades   = state.get("open_trades", [])
    for i, t in enumerate(trades):
        if t.get("trade_id") == trade_id:
            trades[i] = updated_trade
            break
    state["open_trades"] = trades


# ── Main analysis cycle (every 30 minutes) ───────────────────────────

def run_cycle(
    state:     dict,
    collector: DataCollector,
    analyst:   Any,
    executor:  TradeExecutor,
    macro:     MacroAnalyst,
    log:       Logger,
    use_claude: bool,
) -> str:
    """
    Execute one full analysis and trading cycle.

    Returns outcome string for logging.
    """
    state["cycle_count"] = int(state.get("cycle_count", 0)) + 1
    cycle_num = state["cycle_count"]

    # Daily reset
    check_and_reset_daily(state, log)

    # Macro assessment
    try:
        macro_result = macro.assess()
    except Exception as exc:
        log.error("MACRO_ERROR", exc=exc)
        macro_result = {
            "risk_level":            "MEDIUM",
            "session":               "UNKNOWN",
            "session_quality":       "LOW",
            "confidence_multiplier": 0.88,
            "skip_cycle":            False,
            "reasons":               [f"Macro error: {exc}"],
        }

    session = macro_result.get("session", "UNKNOWN")

    # News risk check (CHANGE 4)
    news_context     = macro_result.get("news_context", {})
    news_action      = news_context.get("action", "NONE")
    news_block_active = news_action == "NO_NEW_TRADES"
    news_size_mult   = 0.50 if news_action == "REDUCE_SIZE_50PCT" else 1.00
    if news_block_active:
        log.info("NEWS_BLOCK", {
            "event":   news_context.get("event_name"),
            "minutes": news_context.get("minutes_until"),
            "message": "No new trades this cycle",
        })

    # Get current symbol list
    symbols, _tier_map, spike_map = collector.get_symbols()
    if spike_map:
        spike_pairs = [s for s, v in spike_map.items() if v]
        if spike_pairs:
            log.info("VOLUME_SPIKES", {"pairs": spike_pairs, "count": len(spike_pairs)})

    # Detect volatility regime, resolve cycle/bias conflict, detect market mode
    try:
        btc_market_data = collector.collect("BTC/USDT:USDT")
        macro_result["volatility_regime"] = macro.detect_volatility_regime(
            btc_market_data
        )
        _weekly_cycle = btc_market_data.get("weekly_cycle", "UNKNOWN")
        macro._state["weekly_cycle"] = _weekly_cycle
        macro_result["weekly_cycle"]  = _weekly_cycle

        _btc_bias = btc_market_data.get("btc_bias", "NEUTRAL")
        _resolved = MacroAnalyst.resolve_cycle_bias_conflict(_weekly_cycle, _btc_bias)
        macro_result["resolved_bias"]          = _resolved["resolved_bias"]
        macro_result["cycle_confidence_mult"]   = _resolved["confidence_mult"]

        macro_result["market_mode"] = MacroAnalyst.detect_market_mode(btc_market_data)
    except Exception:
        macro_result["volatility_regime"]      = "NORMAL"
        macro_result["resolved_bias"]          = "NEUTRAL"
        macro_result["cycle_confidence_mult"]   = 1.0
        macro_result["weekly_cycle"]           = "UNKNOWN"
        macro_result["market_mode"]            = {"mode": "UNKNOWN", "note": "No BTC data"}

    log.cycle_start(cycle_num, symbols[:5], session)  # Show first 5 in log
    log.macro_result(
        macro_result["risk_level"],
        session,
        {
            "reasons":       macro_result.get("reasons", []),
            "total_symbols": len(symbols),
            "engine":        "CLAUDE" if use_claude else "RULE_ENGINE",
        },
    )
    _mm = macro_result.get("market_mode", {})
    log.info("MARKET_MODE", {
        "mode":          _mm.get("mode", "UNKNOWN"),
        "adx":           _mm.get("adx",  0),
        "atr":           _mm.get("atr",  0),
        "note":          _mm.get("note", ""),
        "resolved_bias": macro_result.get("resolved_bias", "NEUTRAL"),
        "cycle_mult":    macro_result.get("cycle_confidence_mult", 1.0),
    })

    # Skip conditions
    if macro_result.get("skip_cycle"):
        outcome = (
            "SKIPPED_DEAD"
            if session in ("DEAD", "WEEKEND")
            else "SKIPPED_MACRO"
        )
        _log_cycle_end(state, cycle_num, outcome, log)
        return outcome

    if macro_result["risk_level"] == "HIGH":
        _log_cycle_end(state, cycle_num, "SKIPPED_MACRO", log)
        return "SKIPPED_MACRO"

    # Check current open trade count
    open_trades  = state.get("open_trades", [])
    open_count   = len(open_trades)
    max_trades   = int(os.getenv("MAX_OPEN_TRADES", "3"))

    if open_count >= max_trades:
        log.info("MAX_TRADES_OPEN", {
            "open": open_count,
            "max":  max_trades,
            "symbols": [t.get("symbol") for t in open_trades],
        })
        _log_cycle_end(state, cycle_num, "MONITORING", log)
        return "MONITORING"

    # How many slots available
    slots_available = max_trades - open_count
    trades_opened   = 0
    outcome         = "NO_TRADE"

    # Promote any eligible re-entry symbols to front of scan queue
    now_utc_re = datetime.now(timezone.utc)
    reentry_queue   = state.get("reentry_queue", [])
    eligible_re     = []
    remaining_re    = []
    for re_item in reentry_queue:
        try:
            after_dt = datetime.fromisoformat(
                re_item["after_time"].replace("Z", "+00:00")
            )
            if now_utc_re >= after_dt:
                eligible_re.append(re_item)
            else:
                remaining_re.append(re_item)
        except Exception:
            pass
    state["reentry_queue"] = remaining_re
    if eligible_re:
        reentry_syms = [e["symbol"] for e in eligible_re]
        in_list = [s for s in reentry_syms if s in symbols]
        if in_list:
            symbols = in_list + [s for s in symbols if s not in in_list]
            log.info("REENTRY_CANDIDATES", {"symbols": in_list})

    # Assess symbols in priority order (sorted by volume — already done in get_symbols)
    for symbol in symbols:
        # Stop if all slots filled
        if trades_opened >= slots_available:
            break

        # Skip if this symbol already has an open trade
        open_symbols = [t.get("symbol") for t in state.get("open_trades", [])]
        if symbol in open_symbols:
            continue

        # News block — no new trades during high-impact event window (CHANGE 4)
        if news_block_active:
            continue

        try:
            # Fetch market data
            market_data = collector.collect(symbol)

            # Pre-filter
            if not market_data["is_worth_analyzing"]:
                log.filter_result(
                    symbol, False, market_data["skip_reason"]
                )
                continue

            log.filter_result(symbol, True, "Passes pre-filter")

            # Log weekly cycle context
            weekly_cycle = market_data.get("weekly_cycle", "UNKNOWN")
            if weekly_cycle != "UNKNOWN":
                log.info("WEEKLY_CYCLE", {
                    "symbol":       symbol,
                    "cycle":        weekly_cycle,
                    "weekly_ema50": market_data.get("weekly_ema50", 0),
                }, symbol=symbol)

            # Analyse — rule engine or Claude
            decision = analyst.analyse(market_data, macro_result)

            if use_claude:
                log.opus_result(
                    symbol,
                    decision.get("action", "NO_TRADE"),
                    decision.get("confidence", 0.0),
                    decision.get("setup_grade", "D"),
                    decision.get("reasoning", ""),
                )
            else:
                log.info("RULE_ENGINE_RESULT", {
                    "symbol":     symbol,
                    "action":     decision.get("action"),
                    "confidence": decision.get("confidence"),
                    "grade":      decision.get("setup_grade"),
                    "signals":    decision.get("signals", {}),
                    "reasoning":  decision.get("reasoning", "")[:100],
                }, symbol=symbol)

            if decision.get("action") == "NO_TRADE":
                continue

            # Risk validation
            rm                = RiskManager(state)
            rm.news_size_mult = news_size_mult
            result            = rm.validate(decision, market_data, macro_result)

            log.risk_result(
                symbol,
                result["approved"],
                result["reason"],
                result.get("position_size_usd", 0.0),
                result.get("leverage", 0),
            )

            for w in result.get("warnings", []):
                log.warning("RISK_WARNING", {
                    "symbol":  symbol,
                    "warning": w,
                }, symbol=symbol)

            if not result["approved"]:
                log.trade("TRADE_REJECTED", {
                    "symbol":     symbol,
                    "reason":     result["reason"],
                    "action":     decision.get("action"),
                    "confidence": decision.get("confidence"),
                }, symbol=symbol)
                continue

            # Execute trade
            trade = executor.open_trade(result, decision, session=session, weekly_cycle=weekly_cycle, macro_result=macro_result)

            if trade is None:
                log.error("TRADE_OPEN_FAILED", {
                    "symbol": symbol,
                    "reason": "Executor returned None",
                }, symbol=symbol)
                continue

            trade["weekly_cycle"] = market_data.get("weekly_cycle", "UNKNOWN")
            tf_1h_data = market_data.get("timeframes", {}).get("1h") or {}
            trade["atr_at_entry"] = float(
                tf_1h_data.get("atr", float(market_data.get("current_price", 0)) * 0.008)
            )

            # Add to open trades list
            state["open_trades"].append(trade)
            trades_opened += 1
            outcome = "TRADE_OPENED"

            log.trade("TRADE_OPEN", {
                "symbol":            trade["symbol"],
                "action":            trade["action"],
                "entry_price":       trade["entry_price"],
                "stop_loss":         trade["stop_loss"],
                "take_profits":      trade["take_profits"],
                "leverage":          trade["leverage"],
                "position_size_usd": trade["position_size_usd"],
                "risk_usd":          trade["risk_usd"],
                "risk_pct":          trade["risk_pct"],
                "trade_slot":        trade["trade_slot"],
                "confidence":        trade["confidence"],
                "setup_grade":       trade["setup_grade"],
                "session":           session,
                "weekly_cycle":      weekly_cycle,
                "engine":            "CLAUDE" if use_claude else "RULE_ENGINE",
                "mode":              "PAPER" if executor.is_paper else "LIVE",
            }, symbol=symbol)

            save_state(state, log)

        except Exception as exc:
            log.error("CYCLE_SYMBOL_ERROR", {
                "symbol": symbol,
                "error":  str(exc),
            }, symbol=symbol, exc=exc)
            continue

    # ── Re-entry check after breakeven exits ─────────────────────────
    try:
        now_utc_rc    = datetime.now(timezone.utc)
        recent_closed = state.get("closed_trades", [])[-30:]
        open_symbols  = {t.get("symbol") for t in state.get("open_trades", [])}

        for closed_trade in recent_closed:
            if not closed_trade.get("reentry_eligible"):
                continue

            reentry_symbol = closed_trade.get("reentry_symbol")
            if not reentry_symbol or reentry_symbol in open_symbols:
                continue

            available_after = closed_trade.get("reentry_available_after", "")
            if available_after:
                try:
                    after_dt = datetime.fromisoformat(
                        available_after.replace("Z", "+00:00")
                    )
                    if now_utc_rc < after_dt:
                        continue
                except Exception:
                    continue

            closed_trade["reentry_eligible"] = False
            log.info("REENTRY_CHECK", {
                "symbol":    reentry_symbol,
                "direction": closed_trade.get("reentry_direction"),
                "note":      "Eligible for re-entry — will fire on signal",
            })
    except Exception as re_err:
        log.error("REENTRY_ERROR", {"error": str(re_err)})

    _log_cycle_end(state, cycle_num, outcome, log)
    save_state(state, log)
    return outcome


def _log_cycle_end(
    state:     dict,
    cycle_num: int,
    outcome:   str,
    log:       Logger,
) -> None:
    """Log cycle end summary."""
    balance      = float(state.get("account_balance", 0.0))
    total_trades = int(state.get("total_trades", 0))
    wins         = int(state.get("winning_trades", 0))
    win_rate     = (wins / total_trades * 100) if total_trades > 0 else 0.0
    open_trades  = state.get("open_trades", [])
    open_str     = (
        ", ".join(
            f"{t['symbol']} {t['action']}" for t in open_trades
        ) if open_trades else None
    )
    log.cycle_end(
        cycle_num, outcome, balance,
        total_trades, win_rate, open_str,
    )


# ── Sleep helper ──────────────────────────────────────────────────────

def get_next_run_time(interval_minutes: int) -> str:
    """Return HH:MM:SS UTC for next cycle."""
    now      = datetime.now(timezone.utc)
    next_run = now.timestamp() + interval_minutes * 60
    return datetime.fromtimestamp(
        next_run, tz=timezone.utc
    ).strftime("%H:%M:%S")


# ── Bot class ─────────────────────────────────────────────────────────

class TradingBot:
    """
    Main bot controller.

    Week 1-3: USE_CLAUDE=false — pure rule engine, zero cost
    Day 4-5+: USE_CLAUDE=true  — Claude adds confidence layer
    """

    def __init__(self) -> None:
        load_dotenv()

        Path(LOG_DIR).mkdir(parents=True, exist_ok=True)
        Path(CACHE_DIR).mkdir(parents=True, exist_ok=True)

        log_level  = os.getenv("LOG_LEVEL", "INFO")
        self.log   = Logger(log_dir=LOG_DIR, level=log_level)

        # Determine engine mode
        self.use_claude = os.getenv("USE_CLAUDE", "false").lower() == "true"

        if not validate_environment(self.log, self.use_claude):
            sys.exit(1)

        self.paper_mode    = os.getenv("PAPER_TRADING", "true").lower() == "true"
        self.account_size  = float(os.getenv("PAPER_ACCOUNT_SIZE", "10000"))
        self.interval      = int(os.getenv("RUN_INTERVAL_MINUTES",       "30"))
        self.exit_interval = int(os.getenv("EXIT_CHECK_INTERVAL_MINUTES", "5"))

        self.state = load_state(self.account_size, self.log)
        self.state["engine_mode"] = "CLAUDE" if self.use_claude else "RULE_ENGINE"

        # Initialise peak balance if not present
        if "peak_balance" not in self.state:
            self.state["peak_balance"] = float(
                self.state.get("account_balance", 10000)
            )

        # Initialise daily starting balance if not present
        if "daily_starting_balance" not in self.state:
            self.state["daily_starting_balance"] = float(
                self.state.get("account_balance", 10000)
            )

        # Initialise weekly starting balance if not present
        if "weekly_starting_balance" not in self.state:
            self.state["weekly_starting_balance"] = float(
                self.state.get("account_balance", 10000)
            )

        # Initialise components
        self.macro     = MacroAnalyst()
        self.collector = DataCollector()
        self.executor  = TradeExecutor()

        # Select analyst engine
        if self.use_claude:
            try:
                from claude_analyst import ClaudeAnalyst
                self.analyst = ClaudeAnalyst()
                engine_label = "CLAUDE (Haiku)"
            except ImportError:
                self.log.warning(
                    "CLAUDE_IMPORT_FAILED",
                    {"message": "Falling back to rule engine"},
                )
                self.analyst  = RuleEngine()
                self.use_claude = False
                engine_label  = "RULE_ENGINE (Claude import failed)"
        else:
            self.analyst  = RuleEngine()
            engine_label  = "RULE_ENGINE (zero cost)"

        self._shutdown = False

        signal.signal(signal.SIGINT,  self._handle_shutdown)
        signal.signal(signal.SIGTERM, self._handle_shutdown)

        # Startup banner
        mode_str = "PAPER TRADING" if self.paper_mode else "LIVE TRADING"
        self.log.startup_banner(
            mode=mode_str,
            account=float(self.state.get("account_balance", self.account_size)),
            version=BOT_VERSION,
        )

        print(f"\033[96m  Engine      : {engine_label}\033[0m")
        print(f"\033[96m  Risk Cap    : 4% max total risk (dynamic trade count)\033[0m")
        print(f"\033[96m  Risk Slots  : 1.5% / 0.75% / 0.375%\033[0m")
        print(f"\033[96m  Risk Cap    : {os.getenv('MAX_TOTAL_RISK_PCT', '0.04')} total risk\033[0m")
        print(f"\033[96m  Time Limit  : {os.getenv('MAX_TRADE_DURATION_HOURS', '9999')}h max, {os.getenv('STALE_CHECK_HOURS', '9999')}h stale check\033[0m")
        print(f"\033[96m  Symbols     : AUTO mode — top {os.getenv('MAX_SYMBOLS', '50')} by volume\033[0m")

    def _handle_shutdown(self, signum: int, frame: Any) -> None:
        """Handle Ctrl+C or SIGTERM gracefully."""
        print("\n")
        self.log.shutdown("Signal received — saving state")
        save_state(self.state, self.log)
        self._shutdown = True
        sys.exit(0)

    def _run_cycle(self) -> None:
        """Run one main cycle with error protection."""
        if self._shutdown:
            return

        balance = float(self.state.get("account_balance", 10000))

        # Update peak balance
        peak = float(self.state.get("peak_balance", balance))
        if balance > peak:
            self.state["peak_balance"] = balance

        # Reset daily starting balance at midnight UTC
        now_utc = datetime.now(timezone.utc)
        last_daily_reset = self.state.get("last_daily_reset", "")
        today_str = now_utc.strftime("%Y-%m-%d")
        if last_daily_reset != today_str:
            self.state["daily_starting_balance"] = balance
            self.state["last_daily_reset"]        = today_str

        # Reset weekly starting balance on Monday UTC
        last_weekly_reset = self.state.get("last_weekly_reset", "")
        week_str = now_utc.strftime("%Y-W%W")
        if now_utc.weekday() == 0 and last_weekly_reset != week_str:
            self.state["weekly_starting_balance"] = balance
            self.state["last_weekly_reset"]        = week_str

        try:
            if self.use_claude:
                self.analyst._state = self.state
            run_cycle(
                state=self.state,
                collector=self.collector,
                analyst=self.analyst,
                executor=self.executor,
                macro=self.macro,
                log=self.log,
                use_claude=self.use_claude,
            )
        except Exception as exc:
            self.log.error("UNHANDLED_CYCLE_ERROR", exc=exc)
            save_state(self.state, self.log)

    def _run_exit_checker(self) -> None:
        """Run exit checker with error protection."""
        if self._shutdown:
            return
        try:
            run_exit_checker(
                state=self.state,
                executor=self.executor,
                log=self.log,
                exchange=self.collector.exchange,
            )
        except Exception as exc:
            self.log.error("UNHANDLED_EXIT_ERROR", exc=exc)

    def run(self) -> None:
        """Start the bot."""
        print(
            "\033[96m  Running first cycle immediately...\033[0m"
        )

        self._run_cycle()

        schedule.every(self.interval).minutes.do(self._run_cycle)
        schedule.every(self.exit_interval).minutes.do(self._run_exit_checker)

        while not self._shutdown:
            schedule.run_pending()
            next_time = get_next_run_time(self.interval)
            self.log.sleep_message(self.interval, next_time)
            for _ in range(60):
                if self._shutdown:
                    break
                time.sleep(1)


# ── Entry point ───────────────────────────────────────────────────────

if __name__ == "__main__":
    bot = TradingBot()
    bot.run()