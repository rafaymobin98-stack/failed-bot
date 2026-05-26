"""
check_signals.py — See exactly why every pair is rejected
Run: python check_signals.py
"""
from dotenv import load_dotenv
load_dotenv()

from data_collector import DataCollector
from rule_engine import RuleEngine
from macro_analyst import MacroAnalyst

dc      = DataCollector()
engine  = RuleEngine()
macro   = MacroAnalyst()

symbols, tier_map, spike_map = dc.get_symbols()
macro_result                 = macro.assess()

print(f"Session:    {macro_result.get('session')}")
print(f"Risk level: {macro_result.get('risk_level')}")
print(f"Fear&Greed: {macro_result.get('fear_greed_value')}")
print(f"Scanning:   {len(symbols)} pairs")
print()
print(f"{'Symbol':<25} {'Tier':<7} {'Reason'}")
print("-" * 80)

trade_signals   = []
reason_counts   = {}

for symbol in symbols[:30]:
    try:
        data     = dc.collect(symbol)
        tier     = data.get("tier", "SMALL")
        decision = engine.analyse(data, macro_result)
        action   = decision.get("action", "NO_TRADE")
        reason   = decision.get("reasoning", "")
        conf     = decision.get("confidence", 0)

        short_reason = reason[:55] if reason else "unknown"
        reason_key   = reason.split(":")[0].split("—")[0].strip()[:40]
        reason_counts[reason_key] = reason_counts.get(reason_key, 0) + 1

        if action in ("LONG", "SHORT"):
            trade_signals.append({
                "symbol": symbol,
                "action": action,
                "conf":   conf,
                "tier":   tier,
                "reason": reason,
            })
            print(f"  {'>>> SIGNAL':<23} {tier:<7} {action} conf={conf:.2f} {reason[:40]}")
        else:
            print(f"  {symbol:<25} {tier:<7} {short_reason}")

    except Exception as e:
        print(f"  {symbol:<25} ERROR: {str(e)[:50]}")

print()
print("=" * 80)
print("REJECTION REASONS SUMMARY")
print("=" * 80)
for reason, count in sorted(reason_counts.items(), key=lambda x: -x[1]):
    print(f"  {count:>3}x  {reason}")

print()
if trade_signals:
    print(f"SIGNALS FOUND: {len(trade_signals)}")
    for s in trade_signals:
        print(f"  {s['symbol']} {s['action']} conf={s['conf']:.2f} [{s['tier']}]")
else:
    print("NO SIGNALS — Diagnosing market conditions:")
    print()

    from data_collector import DataCollector as DC
    dc2  = DC()
    data = dc2.collect("BTC/USDT:USDT")
    tf1h = data["timeframes"].get("1h", {})
    tf4h = data["timeframes"].get("4h", {})

    print(f"  BTC price:    ${data['current_price']:,.2f}")
    print(f"  Weekly cycle: {data.get('weekly_cycle')}")
    print(f"  BTC bias:     {data.get('btc_bias')}")
    print()
    print(f"  4H EMA trend: {tf4h.get('ema_trend')}")
    print(f"  4H ADX:       {tf4h.get('adx', 0):.1f}")
    print(f"  4H Structure: {tf4h.get('market_structure')}")
    print()
    print(f"  1H EMA trend: {tf1h.get('ema_trend')}")
    print(f"  1H ADX:       {tf1h.get('adx', 0):.1f}")
    print(f"  1H Structure: {tf1h.get('market_structure')}")
    print(f"  1H RSI:       {tf1h.get('rsi', 0):.1f}")
    print(f"  1H Volume:    {tf1h.get('volume_relative', 0):.2f}x")
    print()

    ema21 = tf4h.get("ema21", 0)
    ema50 = tf4h.get("ema50", 0)
    if ema21 and ema50:
        sep = abs(ema21 - ema50) / ema50 * 100
        print(f"  4H EMA separation: {sep:.2f}% (need > 0.1%)")
        if sep < 0.1:
            print("  MAIN BLOCKER: EMAs too close — no clear trend")