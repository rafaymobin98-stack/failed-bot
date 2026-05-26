import json
import ccxt
import os
from datetime import datetime, timezone
from dotenv import load_dotenv

load_dotenv()

with open("cache/state.json", "r") as f:
    state = json.load(f)

trades = state.get("open_trades", [])

if not trades:
    print("No open trades")
else:
    exchange = ccxt.mexc({
        "options": {"defaultType": "swap"},
        "enableRateLimit": True,
    })

    total_pnl = 0

    for trade in trades:
        sym    = trade["symbol"]
        entry  = float(trade["entry_price"])
        size   = float(trade["position_size_usd"])
        action = trade["action"]

        try:
            ticker = exchange.fetch_ticker(sym)
            price  = float(ticker["last"])
        except Exception:
            price = entry

        if action == "SHORT":
            pnl = size * ((entry - price) / entry)
        else:
            pnl = size * ((price - entry) / entry)

        trade["status"]             = "CLOSED"
        trade["close_time"]         = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        trade["unrealised_pnl_usd"] = 0.0
        trade["realised_pnl_usd"]   = round(pnl, 4)
        total_pnl += pnl

        if pnl > 0:
            state["winning_trades"]     = int(state.get("winning_trades", 0)) + 1
            state["consecutive_losses"] = 0
        else:
            state["losing_trades"]      = int(state.get("losing_trades", 0)) + 1
            state["consecutive_losses"] = int(state.get("consecutive_losses", 0)) + 1

        state["total_trades"] = int(state.get("total_trades", 0)) + 1
        print(f"Closed {sym} {action} at {price:.4f}  PnL: {pnl:+.2f}")

    closed = state.get("closed_trades", [])
    closed.extend(trades)
    state["closed_trades"]   = closed[-500:]
    state["open_trades"]     = []
    state["account_balance"] = round(float(state["account_balance"]) + total_pnl, 2)

    with open("cache/state.json", "w") as f:
        json.dump(state, f, indent=2, default=str)

    print(f"All trades closed. Total PnL: {total_pnl:+.2f}")
    print(f"New balance: {state['account_balance']}")