"""
check_capacity.py — Check current risk deployment and trade capacity
"""
import json
from dotenv import load_dotenv
load_dotenv()

with open("cache/state.json") as f:
    s = json.load(f)

balance     = float(s.get("account_balance", 10000))
open_trades = s.get("open_trades", [])
cap         = balance * 0.04

print(f"Account:     ${balance:,.2f}")
print(f"4% cap:      ${cap:.2f}")
print(f"Open trades: {len(open_trades)}")
print()

total_risk = 0
for t in open_trades:
    risk_pct = float(t.get("risk_pct", 0))
    risk_usd = balance * risk_pct / 100
    total_risk += risk_usd
    symbol = t.get("symbol", "unknown")
    action = t.get("action", "")
    print(f"  {symbol:25} risk={risk_pct:.3f}% = ${risk_usd:.2f}")

print()
print(f"Total risk deployed: ${total_risk:.2f} ({total_risk/balance*100:.2f}%)")
print(f"Remaining capacity:  ${cap-total_risk:.2f} ({(cap-total_risk)/balance*100:.2f}%)")
print()

if total_risk < cap * 0.5:
    print("STATUS: Much capacity available — new trades can open")
elif total_risk < cap * 0.9:
    print("STATUS: Some capacity available")
else:
    print("STATUS: Near cap — no new trades until existing ones close")

print()
print("=== TRADE COUNT GATE CHECK ===")

import inspect
from risk_manager import RiskManager
src = inspect.getsource(RiskManager.validate)

if "max_open_trades" in src:
    lines = [l for l in src.split("\n") if "max_open_trades" in l]
    print("WARNING: Hard trade count gate still exists:")
    for l in lines:
        print(f"  {l.strip()}")
    print()
    print("This may be blocking trades even when risk cap has space")
else:
    print("PASS: No hard trade count gate found")
    print("Only the 4% risk cap controls trade count")