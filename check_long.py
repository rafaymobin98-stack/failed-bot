"""
check_long.py — Diagnose counter-trend LONG setups across all pairs.
Run with: python check_long.py
"""

from dotenv import load_dotenv
load_dotenv()

import sys
from data_collector import DataCollector
from rule_engine import counter_trend_signal

dc = DataCollector()

# ── Quick BTC diagnosis ───────────────────────────────────────────────

print("=" * 60)
print("BTC COUNTER-TREND DIAGNOSIS")
print("=" * 60)

data  = dc.collect("BTC/USDT:USDT")
tf1h  = data["timeframes"].get("1h", {})
tf4h  = data["timeframes"].get("4h", {})
price = data["current_price"]

print(f"BTC price:   ${price:,.2f}")
print(f"RSI 1H:      {tf1h.get('rsi', 0):.1f}")
print(f"Divergence:  {tf1h.get('rsi_divergence')} {tf1h.get('rsi_divergence_strength')}")
print(f"Volume 1H:   {tf1h.get('volume_relative', 0):.3f}x")
print(f"Structure:   {tf1h.get('market_structure')}")
print(f"4H EMA:      {tf4h.get('ema_trend')}")
print(f"4H ADX:      {tf4h.get('adx', 0):.1f}")
print()

signal, bonus, reason = counter_trend_signal(
    direction="BEARISH",
    tf_1h=tf1h,
    tf_4h=tf4h,
    current_price=price,
    tier="LARGE"
)

print(f"CT Signal:   {signal}")
print(f"Bonus:       {bonus}")
print(f"Reason:      {reason if reason else 'No signal'}")

if signal == "NONE":
    print()
    print("Why no LONG:")
    rsi  = tf1h.get("rsi", 0)
    div  = tf1h.get("rsi_divergence")
    vol  = tf1h.get("volume_relative", 0)
    wick = tf1h.get("wick_rejection", {})
    sup4 = tf4h.get("support_levels", [])
    sup1 = tf1h.get("support_levels", [])
    adx  = tf4h.get("adx", 0)

    print(f"  RSI {rsi:.1f}    {'PASS' if rsi < 35 else 'FAIL (need < 35)'}")
    print(f"  Vol {vol:.3f}x  {'PASS' if vol > 0.25 else 'FAIL (need > 0.25)'}")
    print(f"  ADX {adx:.1f}   {'PASS' if adx > 20 else 'FAIL (need > 20)'}")
    print(f"  Wick: {list(wick.keys()) or 'none'}")

    all_sup = sup4 if sup4 else sup1
    if all_sup:
        for s in all_sup:
            pct = abs(price - s) / s * 100
            status = "PASS" if pct < 2.5 else "FAIL"
            print(f"  Support ${s:,.2f} — {pct:.2f}% away — {status}")
    else:
        print("  No support levels found")

# ── Scan all pairs ────────────────────────────────────────────────────

print()
print("=" * 60)
print("ALL PAIRS — COUNTER-TREND LONG SCAN")
print("=" * 60)

symbols, tier_map, _spike_map = dc.get_symbols()
limit   = int(sys.argv[1]) if len(sys.argv) > 1 else 20
symbols = symbols[:limit]

print(f"Scanning first {limit} pairs...")
print()

candidates = []

for symbol in symbols:
    try:
        d     = dc.collect(symbol)
        t1h   = d["timeframes"].get("1h", {})
        t4h   = d["timeframes"].get("4h", {})
        tier  = d.get("tier", "SMALL")
        p     = d["current_price"]

        if not t1h or not t4h:
            continue

        sig, bon, rea = counter_trend_signal(
            direction="BEARISH",
            tf_1h=t1h,
            tf_4h=t4h,
            current_price=p,
            tier=tier
        )

        rsi = t1h.get("rsi", 0)
        vol = t1h.get("volume_relative", 0)
        div = t1h.get("rsi_divergence", "NONE")

        if sig != "NONE":
            candidates.append(symbol)
            print(f">>> LONG SETUP: {symbol} [{tier}]")
            print(f"    Signal: {sig}  Bonus: {bon:.3f}")
            print(f"    RSI: {rsi:.1f}  Vol: {vol:.2f}x")
            print(f"    {rea}")
            print()
        else:
            print(f"  {symbol:25} RSI={rsi:.0f} Vol={vol:.2f}x Div={div[:6] if div else 'NONE'}")

    except Exception:
        print(f"  {symbol}: error fetching")

print()
if candidates:
    print(f"Found {len(candidates)} LONG setups: {candidates}")
else:
    print("No counter-trend LONG setups found right now")
    print("Market needs to be oversold for LONGs to appear")