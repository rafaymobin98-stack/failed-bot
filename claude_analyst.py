"""
claude_analyst.py — AI analysis pipeline for Week 2 onwards.

Only active when USE_CLAUDE=true in .env.
Week 1-3: Use rule_engine.py instead (zero cost).

Two-stage pipeline:
  Stage 1: Haiku filter (cheap) — TRADE or NO_TRADE
  Stage 2: Haiku full analysis (cheap) — complete JSON decision

Both stages use Haiku for cost efficiency.
Switch OPUS_MODEL to claude-sonnet-4-6 for better quality
after paper trading validates the strategy.

Includes trade history context — Claude learns from recent results.
"""

import json
import os
import time
from pathlib import Path

import anthropic
import jsonschema

from macro_analyst import get_session_info
from data_collector import SymbolData



# ── Response schema ───────────────────────────────────────────────────

TRADE_RESPONSE_SCHEMA = {
    "type": "object",
    "required": [
        "action", "symbol", "confidence", "setup_grade",
        "entry_price", "stop_loss", "take_profits",
        "leverage", "reasoning", "key_risks", "invalidation",
    ],
    "properties": {
        "action":       {"type": "string", "enum": ["LONG", "SHORT", "NO_TRADE"]},
        "symbol":       {"type": "string", "minLength": 1},
        "confidence":   {"type": "number", "minimum": 0.0, "maximum": 1.0},
        "setup_grade":  {"type": "string", "enum": ["A", "B", "C", "D"]},
        "entry_price":  {"type": "number", "minimum": 0.0},
        "stop_loss":    {"type": "number", "minimum": 0.0},
        "take_profits": {
            "type": "array",
            "items": {"type": "number", "minimum": 0.0},
            "minItems": 5,
            "maxItems": 5,
        },
        "leverage":     {"type": "integer", "minimum": 0, "maximum": 5},
        "reasoning":    {"type": "string", "minLength": 20},
        "key_risks":    {"type": "string"},
        "invalidation": {"type": "string"},
    },
    "additionalProperties": True,
}


# ── Prompt loader ─────────────────────────────────────────────────────

def load_system_prompt(prompt_path: str = "claude_prompt.md") -> str:
    """Load strategy system prompt from claude_prompt.md."""
    path = Path(prompt_path)
    if path.exists():
        content = path.read_text(encoding="utf-8").strip()
        if content.startswith("```"):
            lines = [
                l for l in content.split("\n")
                if not l.strip().startswith("```")
            ]
            content = "\n".join(lines)
        return content
    return (
        "You are a professional crypto futures trader. "
        "Analyse market data and return a trading decision as strict JSON. "
        "Fields: action (LONG/SHORT/NO_TRADE), symbol, confidence (0-1), "
        "setup_grade (A/B/C/D), entry_price, stop_loss, take_profits (5 values), "
        "leverage (1-3), reasoning, key_risks, invalidation. "
        "Return ONLY the JSON object."
    )


# ── Trade history builder ─────────────────────────────────────────────

def build_trade_history_context(state: dict, symbol: str) -> str:
    """
    Build recent trade history string for Claude's context.

    Gives Claude pattern recognition from real results:
    - What conditions previously won or lost
    - Which sessions performed best
    - Symbol-specific history

    This is in-context learning — Claude uses this to calibrate
    confidence without retraining.
    """
    closed = state.get("closed_trades", [])
    if not closed:
        return ""

    recent_all    = closed[-10:]
    symbol_trades = [
        t for t in closed if t.get("symbol") == symbol
    ][-5:]

    def fmt(t: dict) -> str:
        pnl     = float(t.get("realised_pnl_usd", 0))
        fees    = float(t.get("total_fees_paid",   0))
        net     = pnl
        result  = "WIN" if net > 0 else "LOSS" if net < 0 else "BREAKEVEN"
        action  = t.get("action", "?")
        entry   = t.get("entry_price", 0)
        sym     = t.get("symbol", "?").replace("/USDT:USDT", "")
        conf    = float(t.get("confidence", 0))
        grade   = t.get("setup_grade", "?")
        session = t.get("session", "?")
        cycle   = t.get("weekly_cycle", "?")
        reason  = ""
        portions = t.get("closed_portions", [])
        if portions:
            reason = portions[-1].get("reason", "")
        return (
            f"  {sym} {action} @ {entry:.2f} | "
            f"{result} ${net:+.2f} (fees ${fees:.2f}) | "
            f"conf={conf:.2f} grade={grade} "
            f"session={session} weekly={cycle} "
            f"exit={reason}"
        )

    lines = ["RECENT TRADE HISTORY — calibrate confidence from these results:\n"]

    lines.append("Last 10 trades (all symbols):")
    for t in reversed(recent_all):
        lines.append(fmt(t))

    if symbol_trades:
        sym_short = symbol.replace("/USDT:USDT", "")
        lines.append(f"\nLast {len(symbol_trades)} trades on {sym_short}:")
        for t in reversed(symbol_trades):
            lines.append(fmt(t))

    # Summary statistics
    total = len(recent_all)
    wins  = sum(
        1 for t in recent_all
        if float(t.get("realised_pnl_usd", 0)) > 0
    )
    if total > 0:
        win_rate = wins / total * 100
        lines.append(
            f"\nRecent win rate: {wins}/{total} ({win_rate:.0f}%). "
        )
        if win_rate < 35:
            lines.append(
                "Win rate below 35% — be more selective. "
                "Raise effective confidence threshold to 0.50."
            )
        elif win_rate > 60:
            lines.append(
                "Win rate above 60% — conditions are good. "
                "Maintain normal confidence thresholds."
            )

    # Session performance hint
    session_wins: dict = {}
    for t in recent_all:
        s   = t.get("session", "UNKNOWN")
        pnl = float(t.get("realised_pnl_usd", 0))
        if s not in session_wins:
            session_wins[s] = {"wins": 0, "total": 0}
        session_wins[s]["total"] += 1
        if pnl > 0:
            session_wins[s]["wins"] += 1

    best_session = max(
        session_wins,
        key=lambda s: (
            session_wins[s]["wins"] / session_wins[s]["total"]
            if session_wins[s]["total"] > 0 else 0
        ),
        default=None,
    )
    if best_session and session_wins[best_session]["total"] >= 2:
        sr = (
            session_wins[best_session]["wins"] /
            session_wins[best_session]["total"] * 100
        )
        lines.append(
            f"Best performing session: {best_session} "
            f"({sr:.0f}% win rate)."
        )

    return "\n".join(lines)


# ── Haiku filter prompt ───────────────────────────────────────────────

def format_haiku_prompt(data: SymbolData, session: str) -> str:
    """
    Format concise prompt for Stage 1 Haiku filter.

    Extremely biased toward TRADE in research mode.
    Only rejects completely flat, directionless markets.
    Gives concrete price vs EMA data to prevent missing SHORT signals.
    """
    tf_1h = data["timeframes"].get("1h") or {}
    tf_4h = data["timeframes"].get("4h") or {}
    tf_5m = data["timeframes"].get("5m") or {}

    price    = data["current_price"]
    ema21_1h = tf_1h.get("ema21", 0)
    ema50_1h = tf_1h.get("ema50", 0)
    ema21_4h = tf_4h.get("ema21", 0)

    vs_ema21_1h = "ABOVE" if price > ema21_1h else "BELOW"
    vs_ema50_1h = "ABOVE" if price > ema50_1h else "BELOW"
    vs_ema21_4h = "ABOVE" if price > ema21_4h else "BELOW"

    extra = ""
    if tf_1h.get("is_ranging") and tf_1h.get("range_zone") in (
        "NEAR_TOP", "NEAR_BOTTOM"
    ):
        extra += f"\nRANGE: {tf_1h.get('range_zone')}"
    if tf_1h.get("breakout_detected") or tf_5m.get("breakout_detected"):
        d = (
            tf_1h.get("breakout_direction") or
            tf_5m.get("breakout_direction")
        )
        extra += f"\nBREAKOUT: {d}"
    if tf_1h.get("rsi_divergence") != "NONE":
        extra += (
            f"\nDIVERGENCE: {tf_1h.get('rsi_divergence')} "
            f"({tf_1h.get('rsi_divergence_strength')})"
        )

    weekly = data.get("weekly_cycle", "UNKNOWN")

    return f"""Quick filter. Answer: TRADE or NO_TRADE only.

RESEARCH MODE: Be biased toward TRADE. Missing good trades costs data.

RULES:
- Falling market = SHORT = TRADE
- Rising market = LONG = TRADE
- Price below EMAs = bearish = TRADE
- Price above EMAs = bullish = TRADE
- Low RSI = TRADE (short or oversold long)
- High RSI = TRADE (overbought short)
- Range edge = TRADE
- Breakout = TRADE

Say NO_TRADE ONLY when ALL true simultaneously:
  RSI exactly 48-52 AND MACD NEUTRAL on both AND
  price within 0.1% of EMA21 AND no range/breakout/divergence AND
  ADX below 10 on both timeframes

SYMBOL: {data["symbol"]}
PRICE: ${price:,.4f}
SESSION: {session}
WEEKLY CYCLE: {weekly}

Price vs EMA21 1H: {vs_ema21_1h} (EMA21={ema21_1h:,.4f})
Price vs EMA50 1H: {vs_ema50_1h} (EMA50={ema50_1h:,.4f})
Price vs EMA21 4H: {vs_ema21_4h} (EMA21={ema21_4h:,.4f})

RSI 1H: {tf_1h.get("rsi", 50):.1f} | RSI 4H: {tf_4h.get("rsi", 50):.1f} | RSI 5m: {tf_5m.get("rsi", 50):.1f}
MACD 1H: {tf_1h.get("macd_label", "NEUTRAL")} | MACD 5m: {tf_5m.get("macd_label", "NEUTRAL")}
ADX 1H: {tf_1h.get("adx", 0):.1f} | ADX 4H: {tf_4h.get("adx", 0):.1f}
EMA Trend 1H: {tf_1h.get("ema_trend", "UNKNOWN")} | 4H: {tf_4h.get("ema_trend", "UNKNOWN")}
VWAP 1H: {tf_1h.get("vwap_position", "UNKNOWN")} | Volume 5m: {tf_5m.get("volume_relative", 1):.2f}x
BTC: {data["btc_bias"]} | Funding: {data["funding_rate"]:.4f} ({data["funding_risk"]}){extra}

TRADE or NO_TRADE:"""


# ── Full analysis prompt ──────────────────────────────────────────────

def format_full_prompt(
    data:    SymbolData,
    state:   dict,
) -> str:
    """
    Format complete data payload for full analysis.

    Includes:
    - All indicator data across 5 timeframes
    - Weekly cycle context
    - Recent trade history for calibration
    - Clear JSON-only instruction optimised for Haiku
    """
    tf_summary = {}
    for tf_key, ind in data["timeframes"].items():
        if ind is None:
            tf_summary[tf_key] = {"error": "unavailable"}
            continue
        tf_summary[tf_key] = {
            "close":  round(ind["close"], 6),
            "trend": {
                "ema21":     round(ind["ema21"], 6),
                "ema50":     round(ind["ema50"], 6),
                "ema200":    round(ind["ema200"], 6),
                "ema_trend": ind["ema_trend"],
            },
            "momentum": {
                "rsi":        round(ind["rsi"], 2),
                "rsi_label":  ind["rsi_label"],
                "macd_label": ind["macd_label"],
                "macd_hist":  round(ind["macd_histogram"], 6),
            },
            "strength": {
                "adx":      round(ind["adx"], 2),
                "adx_pos":  round(ind["adx_pos"], 2),
                "adx_neg":  round(ind["adx_neg"], 2),
                "strength": ind["adx_trend_strength"],
                "pressure": ind["adx_pressure"],
            },
            "volatility": {
                "atr":     round(ind["atr"], 6),
                "atr_pct": round(ind["atr_pct"], 4),
            },
            "volume": {
                "relative": round(ind["volume_relative"], 3),
                "trend":    ind["volume_trend"],
            },
            "institutional": {
                "vwap":     round(ind["vwap"], 6),
                "position": ind["vwap_position"],
                "dist_pct": round(ind["vwap_distance_pct"], 4),
            },
            "structure": {
                "market_structure": ind["market_structure"],
                "last_swing_high":  round(ind["last_swing_high"], 6),
                "last_swing_low":   round(ind["last_swing_low"],  6),
                "divergence":       ind["rsi_divergence"],
                "div_strength":     ind["rsi_divergence_strength"],
            },
            "levels": {
                "resistance":      [round(x, 6) for x in ind["resistance_levels"]],
                "support":         [round(x, 6) for x in ind["support_levels"]],
                "liquidity_above": round(ind["liquidity_above"], 6),
                "liquidity_below": round(ind["liquidity_below"], 6),
            },
            "range": {
                "is_ranging":   ind["is_ranging"],
                "zone":         ind["range_zone"],
                "position_pct": round(ind["range_position_pct"], 2),
            },
            "breakout": {
                "detected":  ind["breakout_detected"],
                "direction": ind["breakout_direction"],
            },
        }

    payload = {
        "symbol":        data["symbol"],
        "current_price": round(data["current_price"], 6),
        "candlestick_patterns": {
            "1h": {
                "patterns":       (data["timeframes"].get("1h") or {}).get("patterns", {}),
                "wick_rejection": (data["timeframes"].get("1h") or {}).get("wick_rejection", {}),
            },
            "4h": {
                "patterns":       (data["timeframes"].get("4h") or {}).get("patterns", {}),
                "wick_rejection": (data["timeframes"].get("4h") or {}).get("wick_rejection", {}),
            },
        },
        "weekly_cycle":  data.get("weekly_cycle", "UNKNOWN"),
        "weekly_ema50":  round(data.get("weekly_ema50", 0), 6),
        "btc_context": {
            "bias":   data["btc_bias"],
            "rsi_1h": round(data["btc_rsi_1h"], 2),
            "rsi_4h": round(data["btc_rsi_4h"], 2),
        },
        "market": {
            "funding_rate":    round(data["funding_rate"], 6),
            "funding_risk":    data["funding_risk"],
            "order_book_bias": data["order_book_bias"],
            "ob_ratio":        round(data["order_book_bid_ask_ratio"], 3),
        },
        "timeframes": tf_summary,
    }

    history = build_trade_history_context(state, data["symbol"])

    return (
        "Analyse this market data and return ONE JSON trading decision.\n\n"
        f"{history}\n\n"
        "RULES:\n"
        "- action: LONG, SHORT, or NO_TRADE\n"
        "- confidence: 0.0 to 1.0 (minimum 0.40 to trade)\n"
        "- setup_grade: A, B, C, or D\n"
        "- stop_loss: below entry for LONG, above entry for SHORT\n"
        "- take_profits: exactly 5 values, ascending LONG / descending SHORT\n"
        "- leverage: 1 to 3 maximum\n"
        "- reasoning: must include weekly cycle, ADX value, VWAP, structure, "
        "specific prices\n"
        "- falling market = SHORT opportunity, not NO_TRADE\n"
        "- NO_TRADE only if genuinely directionless or specific override met\n"
        "Return ONLY the JSON. No explanation. No markdown.\n\n"
        f"DATA:\n{json.dumps(payload, indent=2)}"
    )


# ── JSON extractor ────────────────────────────────────────────────────

def extract_json(text: str) -> dict | None:
    """Extract and parse JSON from Claude response."""
    text = text.strip()

    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass

    for fence in ("```json", "```JSON", "```"):
        if fence in text:
            start = text.find(fence) + len(fence)
            end   = text.rfind("```")
            if end > start:
                try:
                    return json.loads(text[start:end].strip())
                except json.JSONDecodeError:
                    pass

    start = text.find("{")
    end   = text.rfind("}")
    if start != -1 and end > start:
        try:
            return json.loads(text[start:end + 1])
        except json.JSONDecodeError:
            pass

    return None


# ── Main ClaudeAnalyst class ──────────────────────────────────────────

class ClaudeAnalyst:
    """
    Two-stage AI analysis pipeline.

    Stage 1: Haiku filter — TRADE or NO_TRADE (cheap, fast)
    Stage 2: Haiku full analysis — complete JSON decision

    Runs in all sessions except DEAD.
    Includes trade history for in-context learning.
    Switch USE_CLAUDE=true in .env to activate.

    Same interface as RuleEngine for drop-in compatibility.
    """

    def __init__(
        self,
        prompt_path: str = "claude_prompt.md",
        max_retries: int = 3,
        state:       dict = None,
    ) -> None:
        api_key = os.getenv("ANTHROPIC_API_KEY", "")
        if not api_key:
            raise ValueError(
                "ANTHROPIC_API_KEY not set in .env"
            )

        self.client      = anthropic.Anthropic(api_key=api_key)
        self.prompt_path = prompt_path
        self.max_retries = max_retries
        self._state      = state or {}

        self.haiku_model    = os.getenv(
            "HAIKU_MODEL", "claude-haiku-4-5-20251001"
        )
        self.opus_model     = os.getenv(
            "OPUS_MODEL", "claude-haiku-4-5-20251001"
        )
        self.min_confidence = float(os.getenv("MIN_CONFIDENCE", "0.40"))

        self.haiku_calls = 0
        self.opus_calls  = 0

    def analyse(
        self,
        data:         SymbolData,
        macro_result: dict = None,
    ) -> dict:
        """
        Run full two-stage analysis.
        Same interface as RuleEngine.analyse() for compatibility.
        """
        # Update state reference each call
        # (main.py updates analyst._state = state each cycle)

        symbol    = data["symbol"]
        price     = data["current_price"]
        macro_result = macro_result or {}

        session_info = get_session_info()
        session      = session_info["session"]
        macro_conf   = float(
            macro_result.get("confidence_multiplier", 1.0)
        )

        # Skip DEAD session only
        if session == "DEAD":
            return self._no_trade(
                symbol, price, "DEAD hours — skipping"
            )

        # Macro HIGH block
        if macro_result.get("risk_level") == "HIGH":
            return self._no_trade(
                symbol, price, "Macro risk HIGH"
            )

        # ── Stage 1: Haiku filter ─────────────────────────────────────
        haiku_decision, haiku_reason = self._run_haiku(data, session)

        if haiku_decision == "NO_TRADE":
            return self._no_trade(
                symbol, price,
                f"Haiku filter: {haiku_reason}",
            )

        # ── Stage 2: Full analysis ────────────────────────────────────
        raw = self._run_full_analysis(data)

        if raw is None:
            return self._no_trade(
                symbol, price,
                "Full analysis failed after retries",
            )

        # ── Timeframe conflict gate ───────────────────────────────────
        tf_1h = data["timeframes"].get("1h") or {}
        tf_4h = data["timeframes"].get("4h") or {}

        conflict = self._check_conflict(
            tf_1h.get("ema_trend", "RANGING"),
            tf_4h.get("ema_trend", "RANGING"),
        )
        breakout = (
            tf_1h.get("breakout_detected", False) or
            tf_4h.get("breakout_detected", False)
        )

        if conflict and not breakout:
            raw["action"]    = "NO_TRADE"
            raw["confidence"] = 0.0
            raw["reasoning"] = (
                f"[TF CONFLICT] 4H={tf_4h.get('ema_trend')} "
                f"vs 1H={tf_1h.get('ema_trend')}. "
                + raw.get("reasoning", "")
            )

        # ── Macro multiplier ──────────────────────────────────────────
        if raw["action"] != "NO_TRADE":
            adj = round(raw["confidence"] * macro_conf, 4)
            raw["confidence"] = adj
            if adj < self.min_confidence:
                raw["action"]    = "NO_TRADE"
                raw["reasoning"] = (
                    f"[BELOW THRESHOLD] conf={adj:.3f} "
                    f"after macro mult={macro_conf:.2f}. "
                    + raw.get("reasoning", "")
                )

        return raw

    # ── Stage 1: Haiku filter ─────────────────────────────────────────

    def _run_haiku(
        self,
        data:    SymbolData,
        session: str,
    ) -> tuple:
        """Run Stage 1 cheap filter. Returns (TRADE/NO_TRADE, reason)."""
        prompt = format_haiku_prompt(data, session)

        for attempt in range(self.max_retries):
            try:
                self.haiku_calls += 1
                resp = self.client.messages.create(
                    model=self.haiku_model,
                    max_tokens=10,
                    messages=[{"role": "user", "content": prompt}],
                )
                text = resp.content[0].text.strip().upper()

                if "NO_TRADE" in text or "NO TRADE" in text:
                    return "NO_TRADE", f"Haiku: {text[:50]}"
                else:
                    return "TRADE", f"Haiku passed: {text[:50]}"

            except anthropic.RateLimitError:
                time.sleep(2 ** attempt * 5)
            except anthropic.APIError as exc:
                if attempt < self.max_retries - 1:
                    time.sleep(2 ** attempt)
                else:
                    # Default to TRADE on API failure in research mode
                    return "TRADE", f"Haiku error (defaulting TRADE): {exc}"
            except Exception as exc:
                return "TRADE", f"Haiku exception (defaulting TRADE): {exc}"

        return "TRADE", "Haiku retries exceeded — defaulting TRADE"

    # ── Stage 2: Full analysis ────────────────────────────────────────

    def _run_full_analysis(self, data: SymbolData) -> dict | None:
        """Run Stage 2 full analysis. Returns parsed dict or None."""
        system_prompt = load_system_prompt(self.prompt_path)
        user_prompt   = format_full_prompt(data, self._state)

        for attempt in range(self.max_retries):
            try:
                self.opus_calls += 1
                resp = self.client.messages.create(
                    model=self.opus_model,
                    max_tokens=2000,
                    system=system_prompt,
                    messages=[{"role": "user", "content": user_prompt}],
                )

                text   = resp.content[0].text.strip()
                parsed = extract_json(text)

                if parsed is None:
                    if attempt < self.max_retries - 1:
                        time.sleep(2)
                        continue
                    return None

                try:
                    jsonschema.validate(
                        instance=parsed,
                        schema=TRADE_RESPONSE_SCHEMA,
                    )
                except jsonschema.ValidationError:
                    parsed = self._repair(parsed, data["symbol"])
                    try:
                        jsonschema.validate(
                            instance=parsed,
                            schema=TRADE_RESPONSE_SCHEMA,
                        )
                    except jsonschema.ValidationError:
                        if attempt < self.max_retries - 1:
                            time.sleep(2)
                            continue
                        return None

                parsed["symbol"] = data["symbol"]
                return parsed

            except anthropic.RateLimitError:
                time.sleep(2 ** attempt * 10)
            except anthropic.APIError as exc:
                if attempt < self.max_retries - 1:
                    time.sleep(2 ** attempt)
                else:
                    return None
            except Exception:
                if attempt < self.max_retries - 1:
                    time.sleep(2)
                else:
                    return None

        return None

    # ── Helpers ───────────────────────────────────────────────────────

    @staticmethod
    def _check_conflict(trend_1h: str, trend_4h: str) -> bool:
        """Check for direct bullish/bearish conflict between timeframes."""
        bull = {"STRONG_UPTREND", "UPTREND", "WEAK_UPTREND", "RANGING_BULLISH"}
        bear = {"STRONG_DOWNTREND", "DOWNTREND", "WEAK_DOWNTREND", "RANGING_BEARISH"}
        return (
            (trend_4h in bull and trend_1h in bear) or
            (trend_4h in bear and trend_1h in bull)
        )

    @staticmethod
    def _repair(parsed: dict, symbol: str) -> dict:
        """Repair common schema violations in Claude response."""
        action = str(parsed.get("action", "NO_TRADE")).upper()
        parsed["action"] = action if action in (
            "LONG", "SHORT", "NO_TRADE"
        ) else "NO_TRADE"

        if not parsed.get("symbol"):
            parsed["symbol"] = symbol

        try:
            parsed["confidence"] = max(
                0.0, min(1.0, float(parsed.get("confidence", 0.0)))
            )
        except (TypeError, ValueError):
            parsed["confidence"] = 0.0

        if parsed.get("setup_grade") not in ("A", "B", "C", "D"):
            parsed["setup_grade"] = "D"

        for field in ("entry_price", "stop_loss"):
            try:
                parsed[field] = max(0.0, float(parsed.get(field, 0.0)))
            except (TypeError, ValueError):
                parsed[field] = 0.0

        tps = parsed.get("take_profits", [])
        if not isinstance(tps, list):
            tps = []
        tps = [max(0.0, float(x)) for x in tps if x is not None]
        while len(tps) < 5:
            tps.append(0.0)
        parsed["take_profits"] = tps[:5]

        try:
            parsed["leverage"] = max(
                0, min(5, int(parsed.get("leverage", 1)))
            )
        except (TypeError, ValueError):
            parsed["leverage"] = 1

        for field in ("reasoning", "key_risks", "invalidation"):
            if not isinstance(parsed.get(field), str):
                parsed[field] = str(parsed.get(field, "N/A"))

        return parsed

    @staticmethod
    def _no_trade(symbol: str, price: float, reason: str) -> dict:
        """Return standardised NO_TRADE response."""
        return {
            "action":       "NO_TRADE",
            "symbol":       symbol,
            "confidence":   0.0,
            "setup_grade":  "D",
            "entry_price":  price,
            "stop_loss":    0.0,
            "take_profits": [0.0, 0.0, 0.0, 0.0, 0.0],
            "leverage":     0,
            "reasoning":    reason,
            "key_risks":    "N/A",
            "invalidation": "N/A",
        }

    def get_stats(self) -> dict:
        """Return API cost estimate for this session."""
        haiku_cost = self.haiku_calls * (
            (400 / 1000 * 0.00025) + (10 / 1000 * 0.00125)
        )
        full_cost = self.opus_calls * (
            (2000 / 1000 * 0.00025) + (500 / 1000 * 0.00125)
        )
        return {
            "haiku_calls":    self.haiku_calls,
            "full_calls":     self.opus_calls,
            "haiku_cost_usd": round(haiku_cost, 4),
            "full_cost_usd":  round(full_cost,  4),
            "total_cost_usd": round(haiku_cost + full_cost, 4),
            "engine":         "CLAUDE_ANALYST",
        }


# ── Standalone test ───────────────────────────────────────────────────

if __name__ == "__main__":
    from dotenv import load_dotenv
    from data_collector import DataCollector

    load_dotenv()

    print("=== CLAUDE ANALYST TEST ===\n")
    print("Fetching BTC data...")

    collector = DataCollector()
    data      = collector.collect("BTC/USDT:USDT")

    if not data["is_worth_analyzing"]:
        print(f"Pre-filter skip: {data['skip_reason']}")
    else:
        analyst = ClaudeAnalyst()
        macro_mock = {
            "risk_level":            "LOW",
            "session":               "LONDON",
            "confidence_multiplier": 1.0,
        }

        print("Running analysis...")
        result = analyst.analyse(data, macro_mock)

        print(f"\nAction     : {result['action']}")
        print(f"Confidence : {result['confidence']:.3f}")
        print(f"Grade      : {result['setup_grade']}")
        print(f"Reasoning  : {result['reasoning'][:300]}")
        print(f"\nCost: {analyst.get_stats()}")