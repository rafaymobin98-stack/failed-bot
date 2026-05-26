"""
logger.py — Structured logging system for the trading bot.

Writes to three separate JSON log files (NDJSON format):
  trade_log.json  : all trade events
  error_log.json  : exceptions and API failures
  system_log.json : cycle events, macro, filter decisions

Updated for multi-trade support:
  - Shows all open trades in cycle end summary
  - Tracks fees in trade events
  - Shows weekly cycle in trade logs
  - Shows engine mode (RULE_ENGINE vs CLAUDE)
"""

import json
import os
import sys
import traceback
from datetime import datetime, timezone
from pathlib import Path

from colours import Colour


# ── Helpers ───────────────────────────────────────────────────────────

def _utc_now() -> str:
    """Return current UTC timestamp as ISO 8601 string."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _ensure_dir(path: str) -> None:
    """Create directory if it does not exist."""
    Path(path).mkdir(parents=True, exist_ok=True)


def _append_json(filepath: str, entry: dict) -> None:
    """
    Append a JSON entry to a log file (NDJSON format).
    Each line is a standalone JSON object.
    Survives partial writes — safe for concurrent access.
    """
    try:
        with open(filepath, "a", encoding="utf-8") as f:
            f.write(
                json.dumps(entry, ensure_ascii=False, default=str) + "\n"
            )
    except OSError as exc:
        print(
            f"[LOGGER ERROR] Cannot write to {filepath}: {exc}",
            file=sys.stderr,
        )


def _load_all_entries(filepath: str) -> list:
    """
    Read all NDJSON entries from a log file.
    Skips malformed lines. Returns empty list if file missing.
    """
    entries = []
    if not os.path.exists(filepath):
        return entries
    with open(filepath, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                entries.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return entries


# ── Main Logger class ─────────────────────────────────────────────────

class Logger:
    """
    Central logger for the trading bot.

    Usage:
        log = Logger(log_dir="logs")
        log.info("CYCLE_START", {"cycle": 1})
        log.trade("TRADE_OPEN", {"symbol": "BTC/USDT:USDT"})
        log.error("API_FAILURE", {"error": str(e)}, exc=e)
    """

    def __init__(self, log_dir: str = "logs", level: str = "INFO") -> None:
        self.log_dir = log_dir
        _ensure_dir(log_dir)

        self.trade_file  = os.path.join(log_dir, "trade_log.json")
        self.error_file  = os.path.join(log_dir, "error_log.json")
        self.system_file = os.path.join(log_dir, "system_log.json")

        self._levels     = {"DEBUG": 0, "INFO": 1, "WARNING": 2, "ERROR": 3}
        self._min_level  = self._levels.get(level.upper(), 1)

        # Session counters (reset on restart)
        self._cycle_count  = 0
        self._trade_count  = 0
        self._error_count  = 0

    # ── Public methods ────────────────────────────────────────────────

    def info(
        self,
        event_type: str,
        data:       dict | None = None,
        symbol:     str = "",
    ) -> None:
        """Log an informational system event."""
        self._write("INFO", event_type, data or {}, symbol)

    def debug(
        self,
        event_type: str,
        data:       dict | None = None,
        symbol:     str = "",
    ) -> None:
        """Log a debug event (only written if LOG_LEVEL=DEBUG)."""
        self._write("DEBUG", event_type, data or {}, symbol)

    def warning(
        self,
        event_type: str,
        data:       dict | None = None,
        symbol:     str = "",
    ) -> None:
        """Log a warning."""
        self._write("WARNING", event_type, data or {}, symbol)

    def trade(
        self,
        event_type: str,
        data:       dict | None = None,
        symbol:     str = "",
    ) -> None:
        """Log a trade event. Always written regardless of log level."""
        self._trade_count += 1
        entry = self._build_entry("INFO", event_type, data or {}, symbol)
        _append_json(self.trade_file, entry)
        self._console_trade(event_type, data or {}, symbol)

    def error(
        self,
        event_type: str,
        data:       dict | None = None,
        symbol:     str = "",
        exc:        Exception | None = None,
    ) -> None:
        """Log an error with optional exception traceback."""
        self._error_count += 1
        payload = dict(data or {})
        if exc is not None:
            payload["exception_type"] = type(exc).__name__
            payload["exception_msg"]  = str(exc)
            payload["traceback"]      = traceback.format_exc()
        entry = self._build_entry("ERROR", event_type, payload, symbol)
        _append_json(self.error_file, entry)
        _append_json(self.system_file, entry)
        self._console_error(event_type, payload, symbol)

    # ── Structured console output ─────────────────────────────────────

    def cycle_start(
        self,
        cycle_num: int,
        symbols:   list,
        session:   str,
    ) -> None:
        """Print and log the start of a main cycle."""
        self._cycle_count = cycle_num
        self._divider("═", Colour.CYAN)
        self._print(
            f"  CYCLE {cycle_num:04d}  │  {_utc_now()}  │  {session}",
            Colour.CYAN + Colour.BOLD,
        )
        self._print(
            f"  Symbols (first 5): {', '.join(str(s) for s in symbols[:5])}...",
            Colour.DIM,
        )
        self._divider("─", Colour.CYAN)
        self.info("CYCLE_START", {
            "cycle":   cycle_num,
            "session": session,
            "symbols_shown": symbols[:5],
        })

    def cycle_end(
        self,
        cycle_num:    int,
        outcome:      str,
        balance:      float,
        total_trades: int,
        win_rate:     float,
        open_trades:  str | None,
    ) -> None:
        """Print and log the end of a main cycle."""
        self._divider("═", Colour.CYAN)
        colour = (
            Colour.GREEN if outcome == "TRADE_OPENED" else
            Colour.YELLOW if outcome == "MONITORING" else
            Colour.WHITE
        )
        self._print("  CYCLE COMPLETE", Colour.CYAN + Colour.BOLD)
        self._print(f"  Outcome  : {outcome}", colour)
        self._print(f"  Balance  : ${balance:,.2f}", Colour.WHITE)
        self._print(f"  Trades   : {total_trades}", Colour.WHITE)
        wr_col = Colour.GREEN if win_rate >= 50 else Colour.RED
        self._print(f"  Win Rate : {win_rate:.1f}%", wr_col)
        open_str = open_trades if open_trades else "None"
        self._print(f"  Open     : {open_str}", Colour.WHITE)
        self._divider("═", Colour.CYAN)
        self.info("CYCLE_END", {
            "cycle":        cycle_num,
            "outcome":      outcome,
            "balance":      balance,
            "total_trades": total_trades,
            "win_rate":     win_rate,
            "open_trades":  open_trades,
        })

    def macro_result(
        self,
        risk_level: str,
        session:    str,
        details:    dict,
    ) -> None:
        """Log macro risk assessment result."""
        colours = {
            "LOW":    Colour.GREEN,
            "MEDIUM": Colour.YELLOW,
            "HIGH":   Colour.RED,
        }
        colour = colours.get(risk_level, Colour.WHITE)
        engine = details.get("engine", "RULE_ENGINE")
        total  = details.get("total_symbols", "?")
        self._print(
            f"  MACRO  │ Risk={risk_level}  Session={session}  "
            f"Engine={engine}  Symbols={total}",
            colour,
        )
        reasons = details.get("reasons", [])
        for r in reasons[:3]:
            self._print(f"         │ {r[:80]}", Colour.DIM)
        self.info("MACRO_RESULT", {
            "risk_level": risk_level,
            "session":    session,
            **details,
        })

    def filter_result(
        self,
        symbol: str,
        passed: bool,
        reason: str,
    ) -> None:
        """Log pre-filter decision for a symbol."""
        colour = Colour.GREEN if passed else Colour.DIM
        status = "PASS" if passed else "SKIP"
        self._print(
            f"  FILTER │ {symbol:<22} {status}  {reason[:50]}",
            colour,
        )
        self.info("FILTER_RESULT", {
            "symbol": symbol,
            "passed": passed,
            "reason": reason,
        }, symbol=symbol)

    def haiku_result(
        self,
        symbol:   str,
        decision: str,
        reason:   str,
    ) -> None:
        """Log Haiku Stage 1 filter result."""
        colour = Colour.GREEN if decision == "TRADE" else Colour.DIM
        self._print(
            f"  HAIKU  │ {symbol:<22} {decision}  {reason[:60]}",
            colour,
        )
        self.info("HAIKU_RESULT", {
            "symbol":   symbol,
            "decision": decision,
            "reason":   reason,
        }, symbol=symbol)

    def opus_result(
        self,
        symbol:      str,
        action:      str,
        confidence:  float,
        setup_grade: str,
        reasoning:   str,
    ) -> None:
        """Log Claude full analysis result."""
        colours = {
            "LONG":     Colour.GREEN,
            "SHORT":    Colour.RED,
            "NO_TRADE": Colour.DIM,
        }
        colour = colours.get(action, Colour.WHITE)
        self._print(
            f"  CLAUDE │ {symbol:<22} {action:<8} "
            f"conf={confidence:.2f}  grade={setup_grade}",
            colour,
        )
        self._print(f"         │ {reasoning[:100]}", Colour.DIM)
        self.info("CLAUDE_RESULT", {
            "symbol":     symbol,
            "action":     action,
            "confidence": confidence,
            "grade":      setup_grade,
            "reasoning":  reasoning,
        }, symbol=symbol)

    def risk_result(
        self,
        symbol:        str,
        approved:      bool,
        reason:        str,
        position_size: float = 0.0,
        leverage:      int   = 0,
    ) -> None:
        """Log risk manager validation result."""
        colour = Colour.GREEN if approved else Colour.YELLOW
        status = "APPROVED" if approved else "REJECTED"
        self._print(
            f"  RISK   │ {symbol:<22} {status}  {reason[:50]}",
            colour,
        )
        if approved:
            self._print(
                f"         │ Size=${position_size:,.2f}  "
                f"Leverage={leverage}x",
                Colour.DIM,
            )
        self.info("RISK_RESULT", {
            "symbol":        symbol,
            "approved":      approved,
            "reason":        reason,
            "position_size": position_size,
            "leverage":      leverage,
        }, symbol=symbol)

    def sleep_message(self, minutes: int, next_time: str) -> None:
        """Print sleep message between cycles."""
        self._print(
            f"  Sleeping {minutes}min...  Next at: {next_time} UTC",
            Colour.DIM,
        )
        self._divider("─", Colour.DIM)

    def startup_banner(
        self,
        mode:    str,
        account: float,
        version: str = "3.0",
    ) -> None:
        """Print startup banner."""
        self._divider("═", Colour.MAGENTA)
        self._print(
            f"  AI CRYPTO FUTURES TRADING BOT  v{version}",
            Colour.MAGENTA + Colour.BOLD,
        )
        self._divider("─", Colour.MAGENTA)
        mode_col = (
            Colour.YELLOW if "PAPER" in mode
            else Colour.RED + Colour.BOLD
        )
        self._print(f"  Mode     : {mode}", mode_col)
        self._print(f"  Account  : ${account:,.2f}", Colour.WHITE)
        self._print(
            f"  Symbols  : AUTO mode (top {os.getenv('MAX_SYMBOLS','50')} by volume)",
            Colour.WHITE,
        )
        self._print(
            "  Strategy : EMA 21/50 + Volume + RSI + ATR + Structure",
            Colour.DIM,
        )
        self._print(
            "  Timeframes: 5m  1H  4H  Daily  Weekly",
            Colour.DIM,
        )
        self._print(
            "  Risk     : Slot1=1.5%  Slot2=0.75%  Slot3=0.375%",
            Colour.DIM,
        )
        self._divider("═", Colour.MAGENTA)
        self.info("BOT_START", {
            "mode":    mode,
            "account": account,
            "version": version,
        })

    def shutdown(self, reason: str = "User requested") -> None:
        """Log clean shutdown."""
        self._divider("═", Colour.MAGENTA)
        self._print(
            f"  SHUTDOWN  │  {reason}  │  {_utc_now()}",
            Colour.MAGENTA,
        )
        self._print(
            f"  Session: {self._cycle_count} cycles  "
            f"{self._trade_count} trade events  "
            f"{self._error_count} errors",
            Colour.DIM,
        )
        self._divider("═", Colour.MAGENTA)
        self.info("BOT_SHUTDOWN", {
            "reason":       reason,
            "cycles":       self._cycle_count,
            "trade_events": self._trade_count,
            "errors":       self._error_count,
        })

    # ── Internal helpers ──────────────────────────────────────────────

    def _write(
        self,
        level:      str,
        event_type: str,
        data:       dict,
        symbol:     str,
    ) -> None:
        """Write to system log and optionally console."""
        if self._levels.get(level, 1) < self._min_level:
            return
        entry = self._build_entry(level, event_type, data, symbol)
        _append_json(self.system_file, entry)

        if level == "WARNING":
            self._print(
                f"  WARN   │ {event_type}  {str(data)[:80]}",
                Colour.YELLOW,
            )

    def _build_entry(
        self,
        level:      str,
        event_type: str,
        data:       dict,
        symbol:     str,
    ) -> dict:
        """Build standard log entry dict."""
        return {
            "timestamp":  _utc_now(),
            "level":      level,
            "event_type": event_type,
            "symbol":     symbol,
            "data":       data,
        }

    def _console_trade(
        self,
        event_type: str,
        data:       dict,
        symbol:     str,
    ) -> None:
        """Print trade event to console with formatting."""
        colour_map = {
            "TRADE_OPEN":      Colour.GREEN  + Colour.BOLD,
            "TRADE_CLOSE":     Colour.WHITE  + Colour.BOLD,
            "TRADE_TP_HIT":    Colour.GREEN,
            "TRADE_SL_HIT":    Colour.RED    + Colour.BOLD,
            "TRADE_BREAKEVEN": Colour.CYAN,
            "TRADE_TIME_EXIT": Colour.YELLOW + Colour.BOLD,
            "TRADE_REJECTED":  Colour.YELLOW,
            "TRADE_CANCELLED": Colour.YELLOW,
        }
        colour = colour_map.get(event_type, Colour.WHITE)
        self._divider("─", colour)
        self._print(f"  ▶ {event_type}  │  {symbol}", colour)

        # Key fields to display
        display_fields = [
            ("action",           "Action"),
            ("entry_price",      "Entry"),
            ("stop_loss",        "Stop Loss"),
            ("leverage",         "Leverage"),
            ("position_size_usd","Size USD"),
            ("risk_pct",         "Risk %"),
            ("trade_slot",       "Trade Slot"),
            ("pnl_usd",          "PnL USD"),
            ("fees_paid",        "Fees Paid"),
            ("net_pnl",          "Net PnL"),
            ("tp_level",         "TP Level"),
            ("reason",           "Reason"),
            ("confidence",       "Confidence"),
            ("weekly_cycle",     "Weekly Cycle"),
            ("engine",           "Engine"),
        ]

        for key, label in display_fields:
            if key in data:
                val = data[key]
                if isinstance(val, float):
                    val = (
                        f"{val:,.4f}" if val < 1000
                        else f"{val:,.2f}"
                    )
                self._print(
                    f"    {label:<18}: {val}",
                    Colour.DIM,
                )

        self._divider("─", colour)

    def _console_error(
        self,
        event_type: str,
        data:       dict,
        symbol:     str,
    ) -> None:
        """Print error to console."""
        self._divider("─", Colour.RED)
        self._print(
            f"  ✖ ERROR │ {event_type}  {symbol}",
            Colour.RED + Colour.BOLD,
        )
        if "exception_msg" in data:
            self._print(
                f"    {data['exception_msg'][:120]}",
                Colour.RED,
            )
        if "reason" in data:
            self._print(f"    {data['reason'][:120]}", Colour.DIM)
        self._divider("─", Colour.RED)

    @staticmethod
    def _divider(char: str = "─", colour: str = "") -> None:
        print(f"{colour}  {char * 56}{Colour.RESET}")

    @staticmethod
    def _print(text: str, colour: str = "") -> None:
        print(f"{colour}{text}{Colour.RESET}")

    # ── Log reading utilities (used by results.py) ────────────────────

    def read_trades(self) -> list:
        """Return all entries from trade_log.json."""
        return _load_all_entries(self.trade_file)

    def read_errors(self) -> list:
        """Return all entries from error_log.json."""
        return _load_all_entries(self.error_file)

    def read_system(self) -> list:
        """Return all entries from system_log.json."""
        return _load_all_entries(self.system_file)

    def get_trade_events(self, event_type: str | None = None) -> list:
        """
        Return trade log entries filtered by event_type.
        Returns all entries if event_type is None.
        """
        entries = self.read_trades()
        if event_type is None:
            return entries
        return [
            e for e in entries
            if e.get("event_type") == event_type
        ]