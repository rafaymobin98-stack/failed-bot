"""
results.py — Standalone results dashboard for the trading bot.

Run manually at any time: python results.py

Updated for:
  - Multi-trade tracking (up to 3 simultaneous)
  - Fee tracking and net PnL display
  - Weekly cycle performance breakdown
  - Engine mode comparison (RULE_ENGINE vs CLAUDE)
  - Trade slot performance (slot 1/2/3 win rates)
  - Time exit analysis
"""

import json
import os
from datetime import datetime, timezone
from pathlib import Path
from collections import defaultdict

from dotenv import load_dotenv

from colours import Colour as C


# ── Helpers ───────────────────────────────────────────────────────────

def _col(text: str, colour: str) -> str:
    return f"{colour}{text}{C.RESET}"


def _divider(char: str = "─", colour: str = C.DIM, width: int = 62) -> None:
    print(_col(char * width, colour))


def _header(title: str, colour: str = C.CYAN) -> None:
    _divider("═", colour)
    print(_col(f"  {title}", colour + C.BOLD))
    _divider("─", colour)


def _row(
    label: str,
    value: str,
    value_colour: str = C.WHITE,
    width: int = 28,
) -> None:
    print(
        f"  {_col(label.ljust(width), C.DIM)}  "
        f"{_col(value, value_colour)}"
    )


def _pnl_col(pnl: float) -> str:
    return C.GREEN if pnl > 0 else C.RED if pnl < 0 else C.DIM


# ── Data loaders ──────────────────────────────────────────────────────

def load_state(state_file: str = "cache/state.json") -> dict:
    """Load bot state from JSON file."""
    path = Path(state_file)
    if not path.exists():
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def load_ndjson(log_file: str) -> list:
    """Load all entries from an NDJSON log file."""
    path = Path(log_file)
    if not path.exists():
        return []
    entries = []
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                entries.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return entries


# ── Trade extraction ──────────────────────────────────────────────────

def extract_closed_trades(state: dict) -> list:
    """Extract all closed trades from state."""
    return [
        t for t in state.get("closed_trades", [])
        if t.get("status") == "CLOSED"
    ]


def get_exit_reason(trade: dict) -> str:
    """Get the final exit reason from closed portions."""
    portions = trade.get("closed_portions", [])
    if portions:
        return portions[-1].get("reason", "UNKNOWN")
    return "UNKNOWN"


# ── Core metrics ──────────────────────────────────────────────────────

def compute_metrics(trades: list, initial_balance: float) -> dict:
    """Compute comprehensive performance metrics."""
    if not trades:
        return {"no_trades": True}

    pnls      = [float(t.get("realised_pnl_usd", 0.0)) for t in trades]
    fees      = [float(t.get("total_fees_paid",   0.0)) for t in trades]
    net_pnls  = pnls  # PnL already includes fees deducted in executor

    wins      = [p for p in net_pnls if p > 0]
    losses    = [p for p in net_pnls if p < 0]
    breakevens = [p for p in net_pnls if p == 0]

    total  = len(net_pnls)
    n_wins = len(wins)
    n_loss = len(losses)
    n_be   = len(breakevens)

    win_rate      = (n_wins / total * 100) if total > 0 else 0.0
    total_pnl     = sum(net_pnls)
    total_fees    = sum(fees)
    avg_pnl       = total_pnl / total if total > 0 else 0.0
    avg_win       = sum(wins)   / n_wins if n_wins > 0 else 0.0
    avg_loss      = sum(losses) / n_loss if n_loss > 0 else 0.0
    best_trade    = max(net_pnls) if net_pnls else 0.0
    worst_trade   = min(net_pnls) if net_pnls else 0.0

    profit_factor = (
        abs(sum(wins) / sum(losses))
        if losses and sum(losses) != 0
        else float("inf")
    )

    loss_rate  = n_loss / total if total > 0 else 0.0
    expectancy = (win_rate / 100 * avg_win) + (loss_rate * avg_loss)

    # Max drawdown
    running = peak = max_dd = 0.0
    for p in net_pnls:
        running += p
        if running > peak:
            peak = running
        dd = peak - running
        if dd > max_dd:
            max_dd = dd

    # Consecutive losses
    max_cl = cur_cl = 0
    max_cw = cur_cw = 0
    for p in net_pnls:
        if p < 0:
            cur_cl += 1
            max_cl  = max(max_cl, cur_cl)
            cur_cw  = 0
        else:
            cur_cw += 1
            max_cw  = max(max_cw, cur_cw)
            cur_cl  = 0

    roa_pct = (total_pnl / initial_balance * 100) if initial_balance > 0 else 0.0

    # Exit reason breakdown
    exit_reasons: dict = defaultdict(int)
    for t in trades:
        exit_reasons[get_exit_reason(t)] += 1

    return {
        "no_trades":      False,
        "total":          total,
        "wins":           n_wins,
        "losses":         n_loss,
        "breakevens":     n_be,
        "win_rate":       win_rate,
        "total_pnl":      total_pnl,
        "total_fees":     total_fees,
        "avg_pnl":        avg_pnl,
        "avg_win":        avg_win,
        "avg_loss":       avg_loss,
        "best_trade":     best_trade,
        "worst_trade":    worst_trade,
        "profit_factor":  profit_factor,
        "expectancy":     expectancy,
        "max_drawdown":   max_dd,
        "max_consec_loss": max_cl,
        "max_consec_win":  max_cw,
        "roa_pct":        roa_pct,
        "exit_reasons":   dict(exit_reasons),
    }


# ── Breakdown computers ───────────────────────────────────────────────

def breakdown_by(trades: list, key_fn) -> dict:
    """
    Generic breakdown by any key function.
    Returns dict of {key: {total, wins, win_rate, total_pnl, avg_pnl}}
    """
    groups: dict = defaultdict(list)
    for t in trades:
        k   = key_fn(t)
        pnl = float(t.get("realised_pnl_usd", 0.0))
        groups[k].append(pnl)

    result = {}
    for k, pnls in groups.items():
        wins  = sum(1 for p in pnls if p > 0)
        total = len(pnls)
        result[k] = {
            "total":     total,
            "wins":      wins,
            "win_rate":  (wins / total * 100) if total > 0 else 0.0,
            "total_pnl": sum(pnls),
            "avg_pnl":   sum(pnls) / total if total > 0 else 0.0,
        }
    return result


def compute_daily_performance(trades: list) -> list:
    """Compute daily PnL summary."""
    by_day: dict = defaultdict(list)
    for t in trades:
        close_time = t.get("close_time") or t.get("open_time") or ""
        day        = close_time[:10] if close_time else "UNKNOWN"
        pnl        = float(t.get("realised_pnl_usd", 0.0))
        by_day[day].append(pnl)

    daily = []
    for day in sorted(by_day.keys()):
        pnls  = by_day[day]
        wins  = sum(1 for p in pnls if p > 0)
        total = len(pnls)
        daily.append({
            "date":     day,
            "trades":   total,
            "wins":     wins,
            "win_rate": (wins / total * 100) if total > 0 else 0.0,
            "pnl":      sum(pnls),
            "fees":     sum(
                float(t.get("total_fees_paid", 0))
                for t in trades
                if (t.get("close_time") or "")[:10] == day
            ),
        })
    return daily


def estimate_api_cost(system_log: list) -> dict:
    """Estimate API costs from system log."""
    haiku_calls = sum(
        1 for e in system_log
        if e.get("event_type") == "HAIKU_RESULT"
    )
    claude_calls = sum(
        1 for e in system_log
        if e.get("event_type") == "CLAUDE_RESULT"
    )

    haiku_cost  = haiku_calls  * ((400  / 1000 * 0.00025) + (10  / 1000 * 0.00125))
    claude_cost = claude_calls * ((2000 / 1000 * 0.00025) + (500 / 1000 * 0.00125))

    return {
        "haiku_calls":    haiku_calls,
        "claude_calls":   claude_calls,
        "haiku_cost_usd": round(haiku_cost,  4),
        "claude_cost_usd": round(claude_cost, 4),
        "total_cost_usd": round(haiku_cost + claude_cost, 4),
        "cost_per_trade": round(
            (haiku_cost + claude_cost) / max(claude_calls, 1), 4
        ),
    }


# ── Display functions ─────────────────────────────────────────────────

def display_overview(state: dict, metrics: dict) -> None:
    """Display high-level account overview."""
    _header("ACCOUNT OVERVIEW", C.CYAN)

    initial   = float(state.get("initial_balance",  10000.0))
    balance   = float(state.get("account_balance",  initial))
    pnl       = balance - initial
    pnl_pct   = (pnl / initial * 100) if initial > 0 else 0.0
    fees_paid = float(state.get("total_fees_paid",  0.0))
    mode      = "PAPER" if os.getenv("PAPER_TRADING", "true").lower() == "true" else "LIVE"
    engine    = state.get("engine_mode", "RULE_ENGINE")
    start     = state.get("bot_start_time", "N/A")
    cycles    = int(state.get("cycle_count", 0))
    consec    = int(state.get("consecutive_losses", 0))

    _row("Mode",           mode,
         C.YELLOW if mode == "PAPER" else C.RED + C.BOLD)
    _row("Engine",         engine, C.CYAN)
    _row("Start Time",     start[:19].replace("T", " ") + " UTC", C.DIM)
    _row("Total Cycles",   str(cycles))
    _row("Initial Balance", f"${initial:,.2f}")
    _row("Current Balance", f"${balance:,.2f}", _pnl_col(pnl))
    _row("Total PnL",      f"${pnl:+,.2f} ({pnl_pct:+.2f}%)", _pnl_col(pnl))
    _row("Total Fees Paid", f"${fees_paid:,.4f}", C.YELLOW)
    _row("Consec. Losses", str(consec),
         C.RED if consec >= 3 else C.WHITE)

    # Open trades
    open_trades = state.get("open_trades", [])
    if open_trades:
        _row("Open Trades", f"{len(open_trades)}/3", C.CYAN)
        for i, t in enumerate(open_trades, 1):
            unreal = float(t.get("unrealised_pnl_usd", 0.0))
            fees   = float(t.get("total_fees_paid",    0.0))
            _row(
                f"  Slot {i}",
                f"{t.get('symbol','?')} {t.get('action','?')} "
                f"@ ${t.get('entry_price', 0):,.2f}  "
                f"uPnL=${unreal:+,.2f}  fees=${fees:.2f}",
                _pnl_col(unreal),
            )
    else:
        _row("Open Trades", "None", C.DIM)


def display_performance(metrics: dict) -> None:
    """Display core performance metrics."""
    _header("PERFORMANCE METRICS", C.MAGENTA)

    if metrics.get("no_trades"):
        print(_col("  No closed trades yet.", C.DIM))
        return

    _row("Total Trades",    str(metrics["total"]))
    _row("Wins / Losses",
         f"{metrics['wins']} / {metrics['losses']}  "
         f"(BE: {metrics['breakevens']})")
    _row("Win Rate",
         f"{metrics['win_rate']:.1f}%",
         C.GREEN if metrics["win_rate"] >= 50 else C.RED)
    _row("Total PnL (net)",
         f"${metrics['total_pnl']:+,.2f}",
         _pnl_col(metrics["total_pnl"]))
    _row("Total Fees Paid",
         f"${metrics['total_fees']:,.4f}", C.YELLOW)
    _row("Return on Account",
         f"{metrics['roa_pct']:+.2f}%",
         _pnl_col(metrics["roa_pct"]))
    _row("Avg PnL / Trade",
         f"${metrics['avg_pnl']:+,.2f}",
         _pnl_col(metrics["avg_pnl"]))
    _row("Avg Win",    f"${metrics['avg_win']:+,.2f}",  C.GREEN)
    _row("Avg Loss",   f"${metrics['avg_loss']:+,.2f}",  C.RED)
    _row("Best Trade", f"${metrics['best_trade']:+,.2f}", C.GREEN)
    _row("Worst Trade",f"${metrics['worst_trade']:+,.2f}",C.RED)
    _row("Profit Factor",
         f"{metrics['profit_factor']:.2f}"
         if metrics["profit_factor"] != float("inf") else "inf",
         C.GREEN if metrics["profit_factor"] > 1 else C.RED)
    _row("Expectancy",
         f"${metrics['expectancy']:+,.2f}",
         _pnl_col(metrics["expectancy"]))
    _row("Max Drawdown",
         f"${metrics['max_drawdown']:,.2f}",
         C.RED if metrics["max_drawdown"] > 0 else C.DIM)
    _row("Max Consec. Losses",
         str(metrics["max_consec_loss"]),
         C.RED if metrics["max_consec_loss"] >= 3 else C.WHITE)
    _row("Max Consec. Wins",
         str(metrics["max_consec_win"]), C.GREEN)

    # Exit reason breakdown
    exits = metrics.get("exit_reasons", {})
    if exits:
        print()
        print(_col("  Exit Reasons:", C.DIM))
        for reason, count in sorted(
            exits.items(), key=lambda x: x[1], reverse=True
        ):
            print(_col(f"    {reason:<20} : {count}", C.DIM))


def display_breakdown(
    data:    dict,
    title:   str,
    colour:  str = C.BLUE,
    sort_by: str = "total_pnl",
) -> None:
    """Generic breakdown display — session, symbol, direction, grade, etc."""
    if not data:
        return
    _header(title, colour)
    print(
        f"  {'Category':<22} {'Trades':>6} {'Wins':>5} "
        f"{'Win%':>6} {'Total PnL':>11} {'Avg PnL':>9}"
    )
    _divider("─", C.DIM)

    sorted_items = sorted(
        data.items(),
        key=lambda x: x[1].get(sort_by, 0),
        reverse=True,
    )

    for cat, d in sorted_items:
        wr_col  = C.GREEN if d["win_rate"] >= 50 else C.RED
        pnl_col = _pnl_col(d["total_pnl"])
        wr_str  = f"{d['win_rate']:>5.1f}%"
        pnl_str = f"${d['total_pnl']:>+9,.2f}"
        avg_str = f"${d['avg_pnl']:>+7,.2f}"
        cat_str = str(cat).replace("/USDT:USDT", "")[:22]
        print(
            f"  {cat_str:<22} "
            f"{d['total']:>6} "
            f"{d['wins']:>5} "
            f"{_col(wr_str, wr_col)} "
            f"{_col(pnl_str, pnl_col)} "
            f"{_col(avg_str, pnl_col)}"
        )


def display_slot_performance(trades: list) -> None:
    """Display performance breakdown by trade slot (1/2/3)."""
    by_slot = breakdown_by(
        trades, lambda t: f"Slot {t.get('trade_slot', 1)}"
    )
    if not by_slot:
        return
    _header("BY TRADE SLOT", C.BLUE)
    print(
        f"  {'Slot':<10} {'Trades':>6} {'Wins':>5} "
        f"{'Win%':>6} {'Total PnL':>11} {'Risk%':>8}"
    )
    _divider("─", C.DIM)

    risk_map = {"Slot 1": "1.50%", "Slot 2": "0.75%", "Slot 3": "0.375%"}

    for slot in sorted(by_slot.keys()):
        d      = by_slot[slot]
        wr_col = C.GREEN if d["win_rate"] >= 50 else C.RED
        pc     = _pnl_col(d["total_pnl"])
        wr_str = f"{d['win_rate']:>5.1f}%"
        pstr   = f"${d['total_pnl']:>+9,.2f}"
        risk   = risk_map.get(slot, "?")
        print(
            f"  {slot:<10} "
            f"{d['total']:>6} "
            f"{d['wins']:>5} "
            f"{_col(wr_str, wr_col)} "
            f"{_col(pstr, pc)} "
            f"{risk:>8}"
        )


def display_weekly_cycle_performance(trades: list) -> None:
    """Display performance breakdown by weekly market cycle."""
    by_cycle = breakdown_by(
        trades,
        lambda t: t.get("weekly_cycle", "UNKNOWN"),
    )
    if not by_cycle:
        return
    display_breakdown(by_cycle, "BY WEEKLY CYCLE", C.BLUE)


def display_engine_comparison(trades: list) -> None:
    """
    Display performance comparison between RULE_ENGINE and CLAUDE.
    Only useful after switching engines mid-research.
    """
    by_engine = breakdown_by(
        trades,
        lambda t: t.get("engine", "RULE_ENGINE"),
    )
    if not by_engine or len(by_engine) < 2:
        return
    display_breakdown(by_engine, "ENGINE COMPARISON", C.MAGENTA)


def display_daily_performance(daily: list) -> None:
    """Display daily PnL breakdown (last 30 days)."""
    if not daily:
        return
    _header("DAILY PERFORMANCE (last 30 days)", C.BLUE)
    print(
        f"  {'Date':<12} {'Trades':>6} {'Win%':>6} "
        f"{'Daily PnL':>11} {'Fees':>8}"
    )
    _divider("─", C.DIM)
    for day in daily[-30:]:
        pc     = _pnl_col(day["pnl"])
        wc     = C.GREEN if day["win_rate"] >= 50 else C.RED
        wr_str = f"{day['win_rate']:>5.1f}%"
        pstr   = f"${day['pnl']:>+9,.2f}"
        fstr   = f"${day.get('fees', 0):>6.2f}"
        bar_l  = min(int(abs(day["pnl"]) / 10), 20)
        bar    = ("+" if day["pnl"] >= 0 else "-") * bar_l
        bc     = C.GREEN if day["pnl"] >= 0 else C.RED
        print(
            f"  {day['date']:<12} "
            f"{day['trades']:>6} "
            f"{_col(wr_str, wc)} "
            f"{_col(pstr, pc)} "
            f"{_col(fstr, C.YELLOW)}  "
            f"{_col(bar, bc)}"
        )


def display_recent_trades(trades: list, n: int = 15) -> None:
    """Display the most recent N closed trades."""
    if not trades:
        return
    _header(f"RECENT TRADES (last {min(n, len(trades))})", C.CYAN)
    print(
        f"  {'#':<3} {'Symbol':<10} {'Dir':<5} "
        f"{'Slot':>4} {'Grade':<5} {'Conf':>5} "
        f"{'Net PnL':>9} {'Fees':>7} {'Exit':<16}"
    )
    _divider("─", C.DIM)

    for i, t in enumerate(reversed(trades[-n:]), 1):
        pnl    = float(t.get("realised_pnl_usd", 0.0))
        fees   = float(t.get("total_fees_paid",   0.0))
        pc     = _pnl_col(pnl)
        sym    = (t.get("symbol") or "").replace("/USDT:USDT", "")[:10]
        action = t.get("action", "?")
        slot   = t.get("trade_slot", 1)
        grade  = t.get("setup_grade", "?")
        conf   = float(t.get("confidence", 0.0))
        ac     = C.GREEN if action == "LONG" else C.RED
        exit_r = get_exit_reason(t)[:16]
        pstr   = f"${pnl:>+7,.2f}"
        fstr   = f"${fees:>5.2f}"

        print(
            f"  {i:<3} "
            f"{sym:<10} "
            f"{_col(action, ac):<14} "
            f"{slot:>4} "
            f"{grade:<5} "
            f"{conf:>5.2f} "
            f"{_col(pstr, pc)} "
            f"{_col(fstr, C.YELLOW)} "
            f"{exit_r:<16}"
        )


def display_api_costs(cost: dict) -> None:
    """Display estimated API cost summary."""
    _header("ESTIMATED API COSTS", C.YELLOW)
    _row("Haiku filter calls",  str(cost["haiku_calls"]))
    _row("Claude full calls",   str(cost["claude_calls"]))
    _row("Haiku cost",          f"${cost['haiku_cost_usd']:.4f}")
    _row("Claude cost",         f"${cost['claude_cost_usd']:.4f}")
    _row("Total cost",          f"${cost['total_cost_usd']:.4f}", C.YELLOW)
    _row("Cost per trade",      f"${cost['cost_per_trade']:.4f}")

    if cost["total_cost_usd"] > 0:
        days = 7
        weekly = cost["total_cost_usd"] * days
        _row("Projected weekly",    f"${weekly:.2f}", C.YELLOW)


def display_health_check(state: dict, metrics: dict) -> None:
    """Display bot health indicators and warnings."""
    _header("HEALTH CHECK", C.MAGENTA)

    goods    = []
    warnings = []

    consec  = int(state.get("consecutive_losses", 0))
    balance = float(state.get("account_balance",  10000))
    initial = float(state.get("initial_balance",  10000))
    dd_pct  = ((initial - balance) / initial * 100) if initial > 0 else 0.0
    engine  = state.get("engine_mode", "RULE_ENGINE")

    # Engine status
    goods.append(f"  Engine: {engine}")

    # Consecutive losses
    if consec >= 5:
        warnings.append(
            f"  {consec} consecutive losses — risk reduced to 1%"
        )
    elif consec >= 3:
        warnings.append(
            f"  {consec} consecutive losses — leverage capped 2x"
        )
    else:
        goods.append(f"  Consecutive losses: {consec}")

    # Drawdown
    if dd_pct > 15:
        warnings.append(
            f"  Drawdown {dd_pct:.1f}% — review strategy immediately"
        )
    elif dd_pct > 8:
        warnings.append(f"  Drawdown {dd_pct:.1f}% — monitor closely")
    else:
        goods.append(f"  Drawdown: {dd_pct:.1f}%")

    if not metrics.get("no_trades"):
        # Win rate
        if metrics["win_rate"] < 35:
            warnings.append(
                f"  Win rate {metrics['win_rate']:.1f}% — below viable threshold"
            )
        elif metrics["win_rate"] >= 50:
            goods.append(f"  Win rate: {metrics['win_rate']:.1f}%")

        # Profit factor
        if metrics["profit_factor"] < 1.0:
            warnings.append(
                f"  Profit factor {metrics['profit_factor']:.2f} < 1.0"
            )
        elif metrics["profit_factor"] >= 1.5:
            goods.append(
                f"  Profit factor: {metrics['profit_factor']:.2f}"
            )

        # Fee drag
        if metrics["total_fees"] > 0 and metrics["total_pnl"] != 0:
            fee_pct = (
                metrics["total_fees"] /
                abs(metrics["total_pnl"]) * 100
            )
            if fee_pct > 20:
                warnings.append(
                    f"  Fees are {fee_pct:.0f}% of gross PnL — "
                    f"time limits reducing this"
                )

        # Time exits
        exits = metrics.get("exit_reasons", {})
        time_exits = sum(
            v for k, v in exits.items()
            if "TIME" in k or "STALE" in k or "ADVERSE" in k
        )
        if time_exits > 0:
            time_pct = time_exits / metrics["total"] * 100
            if time_pct > 30:
                warnings.append(
                    f"  {time_pct:.0f}% of trades closed by time limit — "
                    f"consider tightening entry criteria"
                )
            else:
                goods.append(
                    f"  Time exits: {time_exits} ({time_pct:.0f}%) — normal"
                )

    # Ready for live trading check
    print()
    if (not metrics.get("no_trades") and
            metrics["total"] >= 50 and
            metrics["profit_factor"] >= 1.4 and
            metrics["win_rate"] >= 42):
        goods.append(
            "  Strategy may be ready for live testing — "
            "review all metrics carefully"
        )
    elif not metrics.get("no_trades") and metrics["total"] >= 50:
        warnings.append(
            f"  50+ trades complete but profit factor "
            f"{metrics.get('profit_factor', 0):.2f} or win rate "
            f"{metrics.get('win_rate', 0):.1f}% not yet at threshold"
        )

    # Daily loss status
    today_utc = datetime.now(timezone.utc).date()
    todays_pnl = sum(
        float(t.get("realised_pnl_usd", 0))
        for t in state.get("closed_trades", [])
        if t.get("close_time") and
        datetime.fromisoformat(
            t["close_time"].replace("Z", "+00:00")
        ).date() == today_utc
    )
    daily_limit = balance * 0.03
    if todays_pnl < -daily_limit * 0.8:
        print(_col(
            f"  WARNING: Today PnL ${todays_pnl:.2f} approaching daily limit ${-daily_limit:.2f}",
            C.YELLOW,
        ))
    else:
        print(_col(
            f"  Today PnL: ${todays_pnl:+.2f} (daily limit: ${-daily_limit:.2f})",
            C.GREEN if todays_pnl >= 0 else C.WHITE,
        ))

    # Peak balance and drawdown
    peak = float(state.get("peak_balance", balance))
    current_dd = (peak - balance) / peak * 100 if peak > 0 else 0
    print(_col(f"  Peak balance: ${peak:.2f}", C.DIM))
    if current_dd > 10:
        print(_col(
            f"  WARNING: Drawdown {current_dd:.1f}% approaching 15% circuit breaker",
            C.YELLOW,
        ))
    else:
        print(_col(f"  Drawdown from peak: {current_dd:.1f}%", C.DIM))

    for g in goods:
        print(_col(g, C.GREEN))
    for w in warnings:
        print(_col(w, C.YELLOW))

    if not goods and not warnings:
        print(_col("  No data yet.", C.DIM))


# ── Main entry point ──────────────────────────────────────────────────

def main() -> None:
    """Run the complete results dashboard."""
    load_dotenv()

    _divider("═", C.MAGENTA, 62)
    print(_col(
        "  AI CRYPTO FUTURES BOT — RESULTS DASHBOARD v3.0",
        C.MAGENTA + C.BOLD,
    ))
    now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    print(_col(f"  Generated: {now_str} UTC", C.DIM))
    _divider("═", C.MAGENTA, 62)

    # Load data
    state      = load_state()
    system_log = load_ndjson("logs/system_log.json")

    if not state:
        print(_col(
            "\n  No state file found. Has the bot run yet?\n"
            "  Expected: cache/state.json",
            C.YELLOW,
        ))
        return

    closed_trades   = extract_closed_trades(state)
    initial_balance = float(state.get("initial_balance", 10000.0))

    # Compute all metrics
    metrics  = compute_metrics(closed_trades, initial_balance)
    daily    = compute_daily_performance(closed_trades)
    api_cost = estimate_api_cost(system_log)

    # Breakdowns
    by_session  = breakdown_by(
        closed_trades, lambda t: t.get("session", "UNKNOWN")
    )
    by_symbol   = breakdown_by(
        closed_trades,
        lambda t: t.get("symbol", "UNKNOWN"),
    )
    by_direction = breakdown_by(
        closed_trades, lambda t: t.get("action", "UNKNOWN")
    )
    by_grade    = breakdown_by(
        closed_trades, lambda t: t.get("setup_grade", "?")
    )
    by_cycle    = breakdown_by(
        closed_trades, lambda t: t.get("weekly_cycle", "UNKNOWN")
    )
    by_engine   = breakdown_by(
        closed_trades, lambda t: t.get("engine", "RULE_ENGINE")
    )

    # Display all sections
    print()
    display_overview(state, metrics)
    print()
    display_performance(metrics)
    print()
    display_slot_performance(closed_trades)
    print()
    display_breakdown(by_direction, "BY DIRECTION", C.BLUE)
    print()
    display_breakdown(by_grade,     "BY SETUP GRADE", C.BLUE)
    print()
    display_weekly_cycle_performance(closed_trades)
    print()
    display_breakdown(by_session,   "BY SESSION", C.BLUE)
    print()
    display_breakdown(
        by_symbol, "BY SYMBOL (top 15 by PnL)",
        C.BLUE, sort_by="total_pnl",
    )
    print()
    display_engine_comparison(closed_trades)
    print()
    display_daily_performance(daily)
    print()
    display_recent_trades(closed_trades, n=15)
    print()
    display_api_costs(api_cost)
    print()
    display_health_check(state, metrics)
    print()
    _divider("═", C.MAGENTA, 62)
    print(_col(
        "  Run 'python main.py' to start the bot.  "
        "  USE_CLAUDE=true to activate AI on day 4.",
        C.DIM,
    ))
    _divider("═", C.MAGENTA, 62)
    print()


if __name__ == "__main__":
    main()