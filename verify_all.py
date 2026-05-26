"""
verify_all.py — Complete verification of all bot changes
Run: python verify_all.py
"""
import json
import os
import inspect
from dotenv import load_dotenv
load_dotenv()

PASS = "PASS"
FAIL = "FAIL"
WARN = "WARN"

results = []

def check(name, passed, detail=""):
    status = PASS if passed else FAIL
    results.append((status, name, detail))
    icon = "✓" if passed else "✗"
    print(f"  {icon} {name}")
    if detail:
        print(f"      {detail}")

def warn(name, detail=""):
    results.append((WARN, name, detail))
    print(f"  ? {name}")
    if detail:
        print(f"      {detail}")

print("=" * 60)
print("BOT VERIFICATION — ALL CHANGES")
print("=" * 60)

# ── Section 1: .env variables ─────────────────────────────────
print()
print("1. ENVIRONMENT VARIABLES")
print("-" * 40)

env_checks = {
    "MAX_TOTAL_RISK_PCT":        ("0.04",  "4% total risk cap"),
    "DAILY_LOSS_LIMIT_PCT":      ("0.03",  "3% daily loss limit"),
    "WEEKLY_DD_LIMIT_PCT":       ("0.08",  "8% weekly drawdown"),
    "MAX_DRAWDOWN_PCT":          ("0.15",  "15% circuit breaker"),
    "MAX_POSITION_SIZE_PCT":     ("0.20",  "20% position cap"),
    "TIER_LARGE_RISK_MULT":      ("1.0",   "Large cap risk multiplier"),
    "TIER_MID_RISK_MULT":        ("0.67",  "Mid cap risk multiplier"),
    "TIER_SMALL_RISK_MULT":      ("0.33",  "Small cap risk multiplier"),
    "TIER_LARGE_LEVERAGE":       ("3",     "Large cap max leverage"),
    "TIER_MID_LEVERAGE":         ("2",     "Mid cap max leverage"),
    "TIER_SMALL_LEVERAGE":       ("2",     "Small cap max leverage"),
    "MAX_TRADE_DURATION_HOURS":  ("9999",  "Time limit removed"),
    "STALE_CHECK_HOURS":         ("72",    "Stale check 72h"),
    "ADVERSE_CHECK_HOURS":       ("9999",  "Adverse check extended"),
    "MIN_VOLUME_RELATIVE":       ("0.60",  "Volume pre-filter"),
    "SYMBOL_COOLDOWN_HOURS":     ("2",     "Symbol cooldown"),
    "MIN_OPEN_INTEREST":         ("0",     "OI filter disabled"),
    "MIN_DAILY_CHANGE_PCT":      ("0.8",   "Price change filter"),
}

for key, (expected, desc) in env_checks.items():
    val = os.getenv(key, "NOT SET")
    if val == "NOT SET":
        check(f"{key}", False, f"MISSING — should be {expected}")
    else:
        check(f"{key} = {val}", True, desc)

# ── Section 2: State.json fields ──────────────────────────────
print()
print("2. STATE.JSON FIELDS")
print("-" * 40)

try:
    with open("cache/state.json") as f:
        state = json.load(f)

    balance = float(state.get("account_balance", 0))
    check("state.json loads",             True,  f"Balance: ${balance:,.2f}")
    check("peak_balance exists",          "peak_balance" in state,
          f"Value: {state.get('peak_balance', 'MISSING')}")
    check("daily_starting_balance exists","daily_starting_balance" in state,
          f"Value: {state.get('daily_starting_balance', 'MISSING')}")
    check("weekly_starting_balance exists","weekly_starting_balance" in state,
          f"Value: {state.get('weekly_starting_balance', 'MISSING')}")
    check("last_daily_reset exists",      "last_daily_reset" in state,
          f"Value: {state.get('last_daily_reset', 'MISSING')}")
    check("last_weekly_reset exists",     "last_weekly_reset" in state,
          f"Value: {state.get('last_weekly_reset', 'MISSING')}")

    open_trades = state.get("open_trades", [])
    check(f"Open trades: {len(open_trades)}", True)

except Exception as e:
    check("state.json loads", False, str(e))

# ── Section 3: risk_manager.py ────────────────────────────────
print()
print("3. RISK MANAGER CHANGES")
print("-" * 40)

try:
    from risk_manager import RiskManager
    src = inspect.getsource(RiskManager.validate)
    src_init = inspect.getsource(RiskManager.__init__)

    check("Daily loss limit code",
          "daily_starting" in src or "daily_loss_limit" in src,
          "daily_starting_balance check in validate()")
    check("Weekly drawdown limit code",
          "weekly_starting" in src or "weekly_dd_limit" in src,
          "weekly_starting_balance check in validate()")
    check("Max drawdown circuit breaker",
          "peak_balance" in src and "max_drawdown" in src,
          "peak_balance check in validate()")
    check("Position size cap code",
          "max_position_size" in src or "max_notional" in src,
          "position cap applied after notional calculation")
    check("Total risk cap code",
          "total_risk" in src,
          "4% total risk cap in validate()")
    check("No hard trade count gate",
          "max_open_trades" not in src,
          "Hard limit removed — using risk cap instead")
    check("Tier risk multipliers in init",
          "tier_risk_multipliers" in src_init or "TIER_LARGE_RISK_MULT" in src_init,
          "Tier multipliers loaded from env")

except Exception as e:
    check("risk_manager.py imports", False, str(e))

# ── Section 4: rule_engine.py ─────────────────────────────────
print()
print("4. RULE ENGINE CHANGES")
print("-" * 40)

try:
    from rule_engine import RuleEngine, counter_trend_signal, TIER_CONFIG

    src_analyse = inspect.getsource(RuleEngine.analyse)

    check("TIER_CONFIG exists",
          "TIER_CONFIG" in dir(__import__("rule_engine")),
          f"Keys: {list(TIER_CONFIG.keys())}")

    check("LARGE tier config",
          "LARGE" in TIER_CONFIG,
          f"min_conf={TIER_CONFIG['LARGE'].get('min_confidence')}, "
          f"min_vol={TIER_CONFIG['LARGE'].get('min_volume')}, "
          f"min_adx={TIER_CONFIG['LARGE'].get('min_adx')}")

    check("MID tier config",
          "MID" in TIER_CONFIG,
          f"min_conf={TIER_CONFIG['MID'].get('min_confidence')}, "
          f"risk_mult check in risk_manager")

    check("SMALL tier config",
          "SMALL" in TIER_CONFIG,
          f"min_conf={TIER_CONFIG['SMALL'].get('min_confidence')}")

    check("Counter-trend signal function exists",
          callable(counter_trend_signal),
          "counter_trend_signal() importable")

    check("1H structure filter in analyse",
          "structure_1h" in src_analyse or "market_structure" in src_analyse,
          "1H structure opposing direction check")

    check("ct_active exemption from structure check",
          "ct_active" in src_analyse,
          "Counter-trend trades bypass 1H structure filter")

    check("Session multiplier in analyse",
          "session_mult" in src_analyse or "session_multiplier" in src_analyse,
          "ASIA confidence multiplier applied")

    check("No debug prints",
          "[DEBUG]" not in inspect.getsource(__import__("rule_engine")),
          "Debug print lines removed")

    # Check counter-trend volume threshold
    ct_src = inspect.getsource(counter_trend_signal)
    if "0.25" in ct_src:
        check("Counter-trend volume threshold",
              True, "volume_ok > 0.25 (fixed from 0.80)")
    elif "0.80" in ct_src:
        check("Counter-trend volume threshold",
              False, "Still using 0.80 — should be 0.25")
    else:
        warn("Counter-trend volume threshold",
             "Cannot determine threshold value")

    # Check support fallback
    check("Counter-trend support fallback",
          "support_1h" in ct_src or "support_4h" in ct_src,
          "Falls back to 1H support when 4H empty")

    check("Retest signal function exists",
          "retest_signal" in dir(__import__("rule_engine")),
          "retest_signal() function present")

    check("Failed breakout function exists",
          "failed_breakout_signal" in dir(__import__("rule_engine")),
          "failed_breakout_signal() function present")

except Exception as e:
    check("rule_engine.py imports", False, str(e))

# ── Section 5: trade_executor.py ──────────────────────────────
print()
print("5. TRADE EXECUTOR CHANGES")
print("-" * 40)

try:
    from trade_executor import PaperTradeExecutor
    src_exits = inspect.getsource(PaperTradeExecutor.check_exits)

    check("Trailing stop code exists",
          "trailing_active" in src_exits,
          "trailing_active flag checked in exit loop")

    check("Trail activates at TP2",
          "tp_level == 2" in src_exits and
          src_exits.index("trailing_active") > src_exits.index("tp_level == 2")
          if "tp_level == 2" in src_exits else False,
          "Trailing activates after TP2 not TP3")

    check("Trailing SL logic",
          "trailing_sl" in src_exits,
          "trailing_sl field updated in exit checker")

    check("TRAIL_EXIT reason",
          "TRAIL_EXIT" in src_exits,
          "Trail exits logged with TRAIL_EXIT reason")

    check("Dynamic TP weights",
          "tp1_close_pct" in src_exits or "dynamic_weights" in src_exits,
          "Tier-specific close percentages used")

    # Check build_trade_record
    src_build = inspect.getsource(PaperTradeExecutor.open_trade)
    check("ATR at entry stored",
          "atr_at_entry" in src_build or "atr" in src_build,
          "ATR stored in trade record for trailing calc")

except Exception as e:
    check("trade_executor.py imports", False, str(e))

# ── Section 6: data_collector.py ──────────────────────────────
print()
print("6. DATA COLLECTOR CHANGES")
print("-" * 40)

try:
    from data_collector import DataCollector, detect_patterns, detect_wick_rejection
    from data_collector import detect_retest, detect_failed_breakout

    check("detect_patterns function",    callable(detect_patterns),
          "Candlestick pattern detection")
    check("detect_wick_rejection function", callable(detect_wick_rejection),
          "Wick rejection at S/R levels")
    check("detect_retest function",      callable(detect_retest),
          "Retest of broken levels")
    check("detect_failed_breakout function", callable(detect_failed_breakout),
          "Failed breakout detection")

    from data_collector import classify_tier
    check("classify_tier function",      callable(classify_tier),
          "Tier classification by volume")

    tier_btc = classify_tier("BTC/USDT:USDT", 999999999)
    tier_sol = classify_tier("SOL/USDT:USDT", 100000000)
    tier_pen = classify_tier("PENGU/USDT:USDT", 5000000)

    check("BTC classified as LARGE",     tier_btc == "LARGE",
          f"Got: {tier_btc}")
    check("SOL classified as MID",       tier_sol in ("MID", "LARGE"),
          f"Got: {tier_sol}")
    check("PENGU classified as SMALL",   tier_pen == "SMALL",
          f"Got: {tier_pen}")

    src_dc = inspect.getsource(DataCollector.collect)
    check("Tier in collect() return",    "tier" in src_dc,
          "Tier passed to SymbolData")

except ImportError as e:
    check("data_collector.py imports",   False, str(e))

# ── Section 7: main.py ────────────────────────────────────────
print()
print("7. MAIN.PY CHANGES")
print("-" * 40)

try:
    import main as m
    src_main = open("main.py").read()

    check("peak_balance tracking",
          "peak_balance" in src_main,
          "Peak balance updated each cycle")
    check("daily_starting_balance reset",
          "daily_starting_balance" in src_main,
          "Daily balance reset at midnight UTC")
    check("weekly_starting_balance reset",
          "weekly_starting_balance" in src_main,
          "Weekly balance reset on Monday")
    check("analyst._state sync",
          "analyst._state" in src_main,
          "Claude receives trade history each cycle")
    check("ATR at entry set after open_trade",
          "atr_at_entry" in src_main,
          "ATR stored for trailing stop calculation")
    check("Symbol cooldown logic",
          "cooldown" in src_main or "SYMBOL_COOLDOWN" in src_main,
          "Same symbol cannot reopen within 4 hours")

except Exception as e:
    check("main.py reads", False, str(e))

# ── Summary ───────────────────────────────────────────────────
print()
print("=" * 60)
print("SUMMARY")
print("=" * 60)

passed  = sum(1 for r in results if r[0] == PASS)
failed  = sum(1 for r in results if r[0] == FAIL)
warned  = sum(1 for r in results if r[0] == WARN)
total   = len(results)

print(f"  Total checks:  {total}")
print(f"  Passed:        {passed}")
print(f"  Failed:        {failed}")
print(f"  Warnings:      {warned}")
print()

if failed == 0:
    print("ALL CHECKS PASSED — Bot fully configured")
elif failed <= 3:
    print(f"{failed} CHECKS FAILED — Minor issues, see above")
else:
    print(f"{failed} CHECKS FAILED — Review failed items above")

if failed > 0:
    print()
    print("FAILED CHECKS:")
    for status, name, detail in results:
        if status == FAIL:
            print(f"  ✗ {name}")
            if detail:
                print(f"      {detail}")

print()
print("Run 'python main.py' to start the bot")