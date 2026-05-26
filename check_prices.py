import json
from datetime import datetime, timezone

STATE_FILE = "cache/state.json"

with open(STATE_FILE, "r") as f:
    state = json.load(f)

trades = state.get("open_trades", [])
if not trades:
    print("No open trades")
else:
    for t in trades:
        print("=" * 60)
        print("Symbol     : " + str(t["symbol"]))
        print("Action     : " + str(t["action"]))
        print("Entry      : " + str(t["entry_price"]))
        print("Current SL : " + str(t["stop_loss"]))
        print("Original SL: " + str(t["stop_loss_original"]))
        print("Breakeven  : " + str(t["breakeven_set"]))
        print("TP1 Hit    : " + str(t["tp1_hit"]))
        print("TP2 Hit    : " + str(t["tp2_hit"]))
        print("TP3 Hit    : " + str(t["tp3_hit"]))
        print("TP4 Hit    : " + str(t["tp4_hit"]))
        print("TP5 Hit    : " + str(t["tp5_hit"]))
        print("TPs Hit    : " + str(t["tps_hit_count"]) + "/5")
        print("Take Profits:")
        for i, tp in enumerate(t["take_profits"], 1):
            print("  TP" + str(i) + " : " + str(tp))
        print("Unreal PnL : $" + str(round(t["unrealised_pnl_usd"], 2)))
        print("Realised   : $" + str(round(t["realised_pnl_usd"], 2)))
        print("Fees Paid  : $" + str(round(t["total_fees_paid"], 4)))
        print("Position   : $" + str(round(t["position_size_usd"], 2)))
        print("Slot       : " + str(t["trade_slot"]))
        if t.get("open_time"):
            opened = datetime.fromisoformat(t["open_time"].replace("Z", "+00:00"))
            hours = (datetime.now(timezone.utc) - opened).total_seconds() / 3600
            print("Hours open : " + str(round(hours, 1)) + "h")
            print("Time left  : " + str(round(max(0, 48 - hours), 1)) + "h remaining")
        print()