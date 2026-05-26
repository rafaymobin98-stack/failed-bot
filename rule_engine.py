"""
rule_engine.py — Pure rule-based trade decision engine.

Zero API calls. Zero cost. Completely deterministic.
Three non-overlapping signals decide direction.
ATR and structure calculate precise entry, SL, and TP levels.

FIXED: LONG SL calculation — swing low validated before use.
SL always placed below entry for LONG, above entry for SHORT.

Week 1: Run this alone — zero cost strategy validation.
Week 2+: Switch USE_CLAUDE=true for AI confidence layer.
"""

import os
from datetime import datetime, timezone


# ── Constants ─────────────────────────────────────────────────────────

MIN_SIGNALS_REQUIRED = 2
MIN_VOLUME_RELATIVE  = float(os.getenv("MIN_VOLUME_RELATIVE", "0.80"))
MIN_ATR_PCT          = float(os.getenv("MIN_ATR_PCT",         "0.30"))
MAX_ATR_PCT          = float(os.getenv("MAX_ATR_PCT",         "5.0"))
MIN_CONFIDENCE       = float(os.getenv("MIN_CONFIDENCE",      "0.40"))
MIN_RR_RATIO         = float(os.getenv("MIN_RR_RATIO",        "1.2"))


# ── Tier configuration ────────────────────────────────────────────────

TIER_CONFIG = {
    "LARGE": {
        "min_confidence":    0.55,
        "min_volume":        0.70,
        "min_adx":           20,
        "sl_atr_multiplier": 1.5,
        "sl_max_pct":        0.020,
        "sl_min_pct":        0.008,
        "tp1_rr":            1.2,
        "tp2_rr":            2.5,
        "tp3_rr":            4.0,
        "trail_atr_mult":    1.5,
        "tp1_close_pct":     0.30,
        "tp2_close_pct":     0.25,
        "tp3_close_pct":     0.20,
        "max_leverage":      3,
    },
    "MID": {
        "min_confidence":    0.60,
        "min_volume":        0.75,
        "min_adx":           22,
        "sl_atr_multiplier": 1.8,
        "sl_max_pct":        0.025,
        "sl_min_pct":        0.010,
        "tp1_rr":            1.0,
        "tp2_rr":            2.0,
        "tp3_rr":            3.5,
        "trail_atr_mult":    1.8,
        "tp1_close_pct":     0.35,
        "tp2_close_pct":     0.30,
        "tp3_close_pct":     0.20,
        "max_leverage":      2,
    },
    "SMALL": {
        "min_confidence":    0.70,
        "min_volume":        1.2,
        "min_adx":           20,
        "sl_atr_multiplier": 2.2,
        "sl_max_pct":        0.040,
        "sl_min_pct":        0.015,
        "tp1_rr":            0.8,
        "tp2_rr":            1.5,
        "tp3_rr":            2.5,
        "trail_atr_mult":    2.5,
        "tp1_close_pct":     0.40,
        "tp2_close_pct":     0.35,
        "tp3_close_pct":     0.20,
        "max_leverage":      2,
    },
}


# ── Signal 1: Trend ───────────────────────────────────────────────────

# Maps ema_trend field value → (direction, confidence_penalty)
_EMA_TREND_DIRECTION: dict = {
    "STRONG_UPTREND":   ("BULLISH", 0.00),
    "UPTREND":          ("BULLISH", 0.00),
    "WEAK_UPTREND":     ("BULLISH", 0.05),
    "RANGING_BULLISH":  ("BULLISH", 0.03),
    "RANGING_BEARISH":  ("BEARISH", 0.03),
    "WEAK_DOWNTREND":   ("BEARISH", 0.05),
    "DOWNTREND":        ("BEARISH", 0.00),
    "STRONG_DOWNTREND": ("BEARISH", 0.00),
}


def signal_trend(tf_4h: dict, tf_1d: dict, tier: str = "MID") -> tuple:
    """
    Question: What direction is the 4H trend?
    Uses EMA 21 vs EMA 50 on 4H with daily confirmation.
    Returns: (direction, trend_penalty)
      direction:    BULLISH / BEARISH / NEUTRAL
      trend_penalty: 0.0 / 0.03 / 0.05 confidence deduction
    """
    if not tf_4h:
        return "NEUTRAL", 0.0

    ema21 = float(tf_4h.get("ema21", 0))
    ema50 = float(tf_4h.get("ema50", 0))
    close = float(tf_4h.get("close", 0))

    if ema21 == 0 or ema50 == 0 or close == 0:
        return "NEUTRAL", 0.0

    ema_trend_field = tf_4h.get("ema_trend", "RANGING")

    # Tier-based EMA separation minimum
    min_sep = 0.0005 if tier == "LARGE" else 0.001
    ema_separation = abs(ema21 - ema50) / ema50 if ema50 > 0 else 0

    if ema_separation < min_sep:
        # EMAs compressed — rely entirely on ema_trend_field
        if ema_trend_field not in _EMA_TREND_DIRECTION:
            return "NEUTRAL", 0.0
        direction, penalty = _EMA_TREND_DIRECTION[ema_trend_field]
        if tf_1d:
            daily_trend = tf_1d.get("ema_trend", "RANGING")
            if direction == "BULLISH" and (
                "DOWNTREND" in daily_trend or "BEARISH" in daily_trend
            ):
                return "NEUTRAL", 0.0
            if direction == "BEARISH" and (
                "UPTREND" in daily_trend or "BULLISH" in daily_trend
            ):
                return "NEUTRAL", 0.0
        return direction, penalty

    # Non-compressed — determine direction from EMA cross + price position
    if ema21 > ema50 and close > ema21:
        trend_4h = "BULLISH"
        penalty  = 0.0
    elif ema21 < ema50 and close < ema21:
        trend_4h = "BEARISH"
        penalty  = 0.0
    else:
        # Mixed signals (e.g. price above EMA21 but EMA21 < EMA50) —
        # resolve via ema_trend_field classification
        if ema_trend_field not in _EMA_TREND_DIRECTION:
            return "NEUTRAL", 0.0
        trend_4h, penalty = _EMA_TREND_DIRECTION[ema_trend_field]

    if trend_4h == "NEUTRAL":
        return "NEUTRAL", 0.0

    # Daily confirmation gate
    if tf_1d:
        daily_trend = tf_1d.get("ema_trend", "RANGING")
        if trend_4h == "BULLISH" and daily_trend in (
            "STRONG_DOWNTREND", "DOWNTREND"
        ):
            return "NEUTRAL", 0.0
        if trend_4h == "BEARISH" and daily_trend in (
            "STRONG_UPTREND", "UPTREND"
        ):
            return "NEUTRAL", 0.0

    return trend_4h, penalty


# ── Signal 2: Volume ──────────────────────────────────────────────────

def signal_volume(tf_1h: dict, tf_5m: dict, min_vol: float = 0.70) -> str:
    """
    Question: Is there real energy behind this move?
    Returns: CONFIRMED / WEAK / DEAD
    """
    if not tf_1h:
        return "DEAD"

    vol_1h = float(tf_1h.get("volume_relative", 0))
    vol_5m = float(tf_5m.get("volume_relative", 0)) if tf_5m else vol_1h
    avg    = (vol_1h + vol_5m) / 2

    if avg >= min_vol:
        return "CONFIRMED"
    elif avg >= min_vol * 0.6:
        return "WEAK"
    else:
        return "DEAD"


# ── Signal 3: Momentum ────────────────────────────────────────────────

def signal_momentum(tf_1h: dict, direction: str) -> str:
    """
    Question: Is RSI momentum supporting the trade direction?
    Returns: SUPPORTING / NEUTRAL / OPPOSING
    """
    if not tf_1h:
        return "NEUTRAL"

    rsi = float(tf_1h.get("rsi", 50))

    if direction == "BULLISH":
        if 45 < rsi < 75:
            return "SUPPORTING"
        elif rsi >= 75:
            return "OPPOSING"
        return "NEUTRAL"

    elif direction == "BEARISH":
        if 25 < rsi < 55:
            return "SUPPORTING"
        elif rsi <= 25:
            return "OPPOSING"
        return "NEUTRAL"

    return "NEUTRAL"


# ── Level calculator ──────────────────────────────────────────────────

def calculate_levels(
    direction:         str,
    entry:             float,
    atr:               float,
    last_swing_high:   float,
    last_swing_low:    float,
    support_levels:    list,
    resistance_levels: list,
    tier:              str = "MID",
) -> dict:
    """
    Calculate SL and TP levels using volatility-adjusted
    parameters based on pair tier.

    LARGE cap: tighter SL, wider TPs, lower trail multiplier
    MID cap:   standard SL, standard TPs
    SMALL cap: wider SL, closer TPs, wider trail multiplier
    """
    if entry <= 0 or atr <= 0:
        return {}

    cfg = TIER_CONFIG.get(tier, TIER_CONFIG["MID"])

    sl_atr_mult = cfg["sl_atr_multiplier"]
    sl_max_pct  = cfg["sl_max_pct"]
    sl_min_pct  = cfg["sl_min_pct"]
    tp1_rr      = cfg["tp1_rr"]
    tp2_rr      = cfg["tp2_rr"]
    tp3_rr      = cfg["tp3_rr"]

    sl_source = "NORMAL"

    if direction in ("LONG", "BULLISH"):
        if last_swing_low > 0 and last_swing_low >= entry:
            last_swing_low = 0

        # Validate swing low is actually below entry
        if last_swing_low > 0 and last_swing_low >= entry:
            # Swing low is at or above entry — use ATR only
            stop_loss = entry - (atr * sl_atr_mult)
        elif last_swing_low > 0 and last_swing_low < entry:
            structure_sl = last_swing_low - (atr * 0.3)
            atr_sl       = entry - (atr * sl_atr_mult)
            stop_loss    = min(structure_sl, atr_sl)
        else:
            stop_loss = entry - (atr * sl_atr_mult)

        # Apply maximum SL distance cap
        stop_loss = max(stop_loss, entry * (1 - sl_max_pct))

        # Final safety check — SL must be below entry
        if stop_loss >= entry:
            stop_loss = entry - (atr * sl_atr_mult)
            stop_loss = max(stop_loss, entry * (1 - sl_max_pct))
            sl_source = "ATR_FALLBACK"
            print(
                f"[WARNING] SL_ATR_FALLBACK LONG: "
                f"entry={entry:.4f} fallback_sl={stop_loss:.4f}"
            )
            if stop_loss >= entry:
                return {}

        sl_dist = entry - stop_loss
        if sl_dist <= 0:
            return {}

        tp1 = entry + (sl_dist * tp1_rr)
        tp2 = entry + (sl_dist * tp2_rr)
        tp3 = entry + (sl_dist * tp3_rr)
        tp4 = entry + (sl_dist * tp3_rr * 1.4)
        tp5 = entry + (sl_dist * tp3_rr * 1.8)

        # CHANGE 6: cap TP1/TP2 at any resistance blocking the path
        if resistance_levels:
            for tp_idx, tp_val in [(0, tp1), (1, tp2)]:
                tp_dist   = tp_val - entry
                blockers  = [
                    r for r in resistance_levels
                    if entry < r < entry + tp_dist * 0.70
                    and abs(r - tp_val) / tp_val > 0.003
                ]
                if blockers:
                    snapped = min(blockers) * (1 - 0.003)
                    if snapped > entry:
                        if tp_idx == 0:
                            tp1 = round(snapped, 8)
                        else:
                            tp2 = round(snapped, 8)

        if resistance_levels:
            tps = [tp1, tp2, tp3, tp4, tp5]
            for i, tp in enumerate(tps[:3]):
                nearby = [
                    r for r in resistance_levels
                    if abs(r - tp) / tp < 0.015 and r > entry
                ]
                if nearby:
                    tps[i] = min(nearby)
            tp1, tp2, tp3, tp4, tp5 = tps

        tp1 = max(tp1, entry + sl_dist * tp1_rr)
        tp2 = max(tp2, tp1 * 1.001)
        tp3 = max(tp3, tp2 * 1.001)
        tp4 = max(tp4, tp3 * 1.001)
        tp5 = max(tp5, tp4 * 1.001)

    else:  # SHORT
        atr_sl = entry + (atr * sl_atr_mult)

        if (last_swing_high > 0 and
                last_swing_high > entry and
                last_swing_high < entry * (1 + sl_max_pct)):
            structure_sl = last_swing_high + (atr * 0.3)
            stop_loss    = max(structure_sl, atr_sl)
        else:
            stop_loss = atr_sl

        stop_loss = min(stop_loss, entry * (1 + sl_max_pct))

        if stop_loss <= entry:
            stop_loss = entry + (atr * sl_atr_mult)
            sl_source = "ATR_FALLBACK"
            print(
                f"[WARNING] SL_ATR_FALLBACK SHORT: "
                f"entry={entry:.4f} fallback_sl={stop_loss:.4f}"
            )
        if stop_loss <= entry:
            stop_loss = entry * (1 + sl_min_pct)
        if stop_loss <= entry:
            return {}

        sl_dist = stop_loss - entry
        if sl_dist <= 0:
            return {}

        tp1 = entry - (sl_dist * tp1_rr)
        tp2 = entry - (sl_dist * tp2_rr)
        tp3 = entry - (sl_dist * tp3_rr)
        tp4 = entry - (sl_dist * tp3_rr * 1.4)
        tp5 = entry - (sl_dist * tp3_rr * 1.8)

        # CHANGE 6: cap TP1/TP2 at any support blocking the path
        if support_levels:
            for tp_idx, tp_val in [(0, tp1), (1, tp2)]:
                tp_dist  = entry - tp_val
                blockers = [
                    s for s in support_levels
                    if entry - tp_dist * 0.70 < s < entry
                    and abs(s - tp_val) / tp_val > 0.003
                ]
                if blockers:
                    snapped = max(blockers) * (1 + 0.003)
                    if snapped < entry:
                        if tp_idx == 0:
                            tp1 = round(snapped, 8)
                        else:
                            tp2 = round(snapped, 8)

        if support_levels:
            tps = [tp1, tp2, tp3, tp4, tp5]
            for i, tp in enumerate(tps[:3]):
                nearby = [
                    s for s in support_levels
                    if abs(s - tp) / tp < 0.015 and s < entry
                ]
                if nearby:
                    tps[i] = max(nearby)
            tp1, tp2, tp3, tp4, tp5 = tps

        tp1 = min(tp1, entry - sl_dist * tp1_rr)
        tp2 = min(tp2, tp1 * 0.999)
        tp3 = min(tp3, tp2 * 0.999)
        tp4 = min(tp4, tp3 * 0.999)
        tp5 = min(tp5, tp4 * 0.999)

        tp1 = max(tp1, entry * 0.001)
        tp2 = max(tp2, entry * 0.001)
        tp3 = max(tp3, entry * 0.001)
        tp4 = max(tp4, entry * 0.001)
        tp5 = max(tp5, entry * 0.001)

    sl_dist = abs(entry - stop_loss)

    if direction in ("LONG", "BULLISH") and stop_loss >= entry:
        return {}
    if direction in ("SHORT", "BEARISH") and stop_loss <= entry:
        return {}
    if sl_dist <= 0:
        return {}

    rr_tp1 = abs(tp1 - entry) / sl_dist if sl_dist > 0 else 0

    return {
        "stop_loss":       round(stop_loss, 8),
        "take_profits":    [
            round(tp1, 8), round(tp2, 8), round(tp3, 8),
            round(tp4, 8), round(tp5, 8),
        ],
        "sl_distance":     round(sl_dist, 8),
        "sl_distance_pct": round(sl_dist / entry * 100, 4),
        "rr_to_tp1":       round(rr_tp1, 3),
        "tier":            tier,
        "trail_atr_mult":  cfg["trail_atr_mult"],
        "tp1_close_pct":   cfg["tp1_close_pct"],
        "tp2_close_pct":   cfg["tp2_close_pct"],
        "tp3_close_pct":   cfg["tp3_close_pct"],
        "sl_source":       sl_source,
    }


# ── Confidence scorer ─────────────────────────────────────────────────

def calculate_confidence(
    trend_signal:      str,
    volume_signal:     str,
    momentum_signal:   str,
    tf_4h:             dict,
    tf_1h:             dict,
    tf_1d:             dict,
    btc_bias:          str,
    direction:         str,
    structure_penalty: float = 0.0,
    trend_penalty:     float = 0.0,
    tf_1w:             dict  = None,
    current_price:     float = 0.0,
    macro_result:      dict  = None,
) -> float:
    """Score confidence 0.0 to 1.0 based on signal quality."""
    score = 0.0

    # Primary signals — max 0.50 so context bonuses determine final grade
    if trend_signal != "NEUTRAL":
        score += 0.22
    if volume_signal == "CONFIRMED":
        score += 0.14
    elif volume_signal == "WEAK":
        score += 0.04
    if momentum_signal == "SUPPORTING":
        score += 0.14
    elif momentum_signal == "NEUTRAL":
        score += 0.03

    # Bonus context
    adx_4h = float(tf_4h.get("adx", 0)) if tf_4h else 0
    if adx_4h > 30:
        score += 0.10
    elif adx_4h > 20:
        score += 0.05

    vwap_1h = tf_1h.get("vwap_position", "") if tf_1h else ""
    if direction == "BULLISH" and vwap_1h == "ABOVE":
        score += 0.07
    elif direction == "BEARISH" and vwap_1h == "BELOW":
        score += 0.07

    structure = tf_1h.get("market_structure", "") if tf_1h else ""
    if direction == "BULLISH" and structure == "BULLISH":
        score += 0.06
    elif direction == "BEARISH" and structure == "BEARISH":
        score += 0.06

    if tf_1d:
        dt = tf_1d.get("ema_trend", "")
        if direction == "BULLISH" and "UP" in dt:
            score += 0.05
        elif direction == "BEARISH" and "DOWN" in dt:
            score += 0.05

    if direction == "BULLISH" and btc_bias in ("STRONGLY_BULLISH", "BULLISH"):
        score += 0.05
    elif direction == "BEARISH" and btc_bias in ("STRONGLY_BEARISH", "BEARISH"):
        score += 0.05

    # Weekly EMA directional filter (CHANGE 1)
    weekly_bias  = get_weekly_ema_bias(tf_1w or {})
    weekly_bonus = 0.0
    if direction == "BULLISH":
        if weekly_bias["bias"] in ("BULLISH", "WEAK_BULLISH"):
            weekly_bonus = weekly_bias["bonus"]
            score += weekly_bonus
        elif weekly_bias["bias"] in ("BEARISH", "WEAK_BEARISH"):
            weekly_bonus = -0.06
            score += weekly_bonus
    elif direction == "BEARISH":
        if weekly_bias["bias"] in ("BEARISH", "WEAK_BEARISH"):
            weekly_bonus = weekly_bias["bonus"]
            score += weekly_bonus
        elif weekly_bias["bias"] in ("BULLISH", "WEAK_BULLISH"):
            weekly_bonus = -0.06
            score += weekly_bonus

    # Cycle/bias resolution — single multiplier replaces separate directional penalties
    cycle_conf_mult = float(
        macro_result.get("cycle_confidence_mult", 1.0) if macro_result else 1.0
    )
    if cycle_conf_mult < 1.0:
        score *= cycle_conf_mult

    # S/R proximity bonus using existing 4H + 1D levels (CHANGE 5)
    if current_price > 0:
        tf_1d_support    = tf_1d.get("support_levels",    []) if tf_1d else []
        tf_1d_resistance = tf_1d.get("resistance_levels", []) if tf_1d else []
        all_supports = (
            [(s, 2.0) for s in tf_1d_support] +
            [(s, 1.0) for s in (tf_4h.get("support_levels", []) if tf_4h else [])]
        )
        all_resistances = (
            [(r, 2.0) for r in tf_1d_resistance] +
            [(r, 1.0) for r in (tf_4h.get("resistance_levels", []) if tf_4h else [])]
        )
        proximity_threshold = 0.015
        sr_bonus = 0.0
        if direction == "BULLISH":
            for level, weight in all_supports:
                if level > 0 and abs(current_price - level) / level <= proximity_threshold:
                    sr_bonus = 0.05 * weight
                    break
        elif direction == "BEARISH":
            for level, weight in all_resistances:
                if level > 0 and abs(current_price - level) / level <= proximity_threshold:
                    sr_bonus = 0.05 * weight
                    break
        score += sr_bonus

    divergence = tf_1h.get("rsi_divergence", "NONE") if tf_1h else "NONE"
    div_str    = tf_1h.get("rsi_divergence_strength", "NONE") if tf_1h else "NONE"
    if direction == "BULLISH" and divergence == "BULLISH_DIVERGENCE":
        score += 0.08 if div_str == "STRONG" else 0.04
    elif direction == "BEARISH" and divergence == "BEARISH_DIVERGENCE":
        score += 0.08 if div_str == "STRONG" else 0.04

    # Penalties
    if direction == "BULLISH" and btc_bias == "STRONGLY_BEARISH":
        score -= 0.10
    if direction == "BEARISH" and btc_bias == "STRONGLY_BULLISH":
        score -= 0.10
    if direction == "BULLISH" and divergence == "BEARISH_DIVERGENCE":
        score -= 0.10 if div_str == "STRONG" else 0.05
    if direction == "BEARISH" and divergence == "BULLISH_DIVERGENCE":
        score -= 0.10 if div_str == "STRONG" else 0.05

    # Candlestick pattern scoring
    patterns_1h = tf_1h.get("patterns", {}) if tf_1h else {}
    patterns_4h = tf_4h.get("patterns", {}) if tf_4h else {}
    wick_1h     = tf_1h.get("wick_rejection", {}) if tf_1h else {}
    wick_4h     = tf_4h.get("wick_rejection", {}) if tf_4h else {}

    if direction == "BULLISH":
        be = patterns_1h.get("bullish_engulfing") or patterns_4h.get("bullish_engulfing")
        if be:
            score += 0.10 if be["strength"] == "STRONG" else 0.06
        be_opp = patterns_1h.get("bearish_engulfing") or patterns_4h.get("bearish_engulfing")
        if be_opp:
            score -= 0.10 if be_opp["strength"] == "STRONG" else 0.06
        pb = patterns_1h.get("bullish_pin_bar") or patterns_4h.get("bullish_pin_bar")
        if pb:
            score += 0.10 if pb["strength"] == "STRONG" else 0.05
        pb_opp = patterns_1h.get("bearish_pin_bar") or patterns_4h.get("bearish_pin_bar")
        if pb_opp:
            score -= 0.08 if pb_opp["strength"] == "STRONG" else 0.04
        wr = wick_1h.get("support_rejection") or wick_4h.get("support_rejection")
        if wr:
            score += 0.08 if wr["strength"] == "STRONG" else 0.04
        wr_opp = wick_1h.get("resistance_rejection") or wick_4h.get("resistance_rejection")
        if wr_opp:
            score -= 0.08 if wr_opp["strength"] == "STRONG" else 0.04
        exh_bad = patterns_1h.get("bullish_exhaustion") or patterns_4h.get("bullish_exhaustion")
        if exh_bad:
            score -= 0.05
        exh_good = patterns_1h.get("bearish_exhaustion") or patterns_4h.get("bearish_exhaustion")
        if exh_good:
            score += 0.05

    if direction == "BEARISH":
        be = patterns_1h.get("bearish_engulfing") or patterns_4h.get("bearish_engulfing")
        if be:
            score += 0.10 if be["strength"] == "STRONG" else 0.06
        be_opp = patterns_1h.get("bullish_engulfing") or patterns_4h.get("bullish_engulfing")
        if be_opp:
            score -= 0.10 if be_opp["strength"] == "STRONG" else 0.06
        pb = patterns_1h.get("bearish_pin_bar") or patterns_4h.get("bearish_pin_bar")
        if pb:
            score += 0.10 if pb["strength"] == "STRONG" else 0.05
        pb_opp = patterns_1h.get("bullish_pin_bar") or patterns_4h.get("bullish_pin_bar")
        if pb_opp:
            score -= 0.08 if pb_opp["strength"] == "STRONG" else 0.04
        wr = wick_1h.get("resistance_rejection") or wick_4h.get("resistance_rejection")
        if wr:
            score += 0.08 if wr["strength"] == "STRONG" else 0.04
        wr_opp = wick_1h.get("support_rejection") or wick_4h.get("support_rejection")
        if wr_opp:
            score -= 0.08 if wr_opp["strength"] == "STRONG" else 0.04
        exh_bad = patterns_1h.get("bearish_exhaustion") or patterns_4h.get("bearish_exhaustion")
        if exh_bad:
            score -= 0.05
        exh_good = patterns_1h.get("bullish_exhaustion") or patterns_4h.get("bullish_exhaustion")
        if exh_good:
            score += 0.05

    maru = patterns_1h.get("marubozu") or patterns_4h.get("marubozu")
    if maru:
        if direction == "BULLISH" and maru["type"] == "BULLISH":
            score += 0.06
        elif direction == "BEARISH" and maru["type"] == "BEARISH":
            score += 0.06
        elif direction == "BULLISH" and maru["type"] == "BEARISH":
            score -= 0.06
        elif direction == "BEARISH" and maru["type"] == "BULLISH":
            score -= 0.06

    # Retest and failed breakout scoring
    retest_1h = tf_1h.get("retest", {}) if tf_1h else {}
    retest_4h = tf_4h.get("retest", {}) if tf_4h else {}
    fb_1h_d   = tf_1h.get("failed_breakout", {}) if tf_1h else {}
    fb_4h_d   = tf_4h.get("failed_breakout", {}) if tf_4h else {}

    if direction == "BULLISH":
        rt = retest_1h.get("retest_long") or retest_4h.get("retest_long")
        if rt:
            score += 0.12 if rt["strength"] == "STRONG" else 0.07
        fb = fb_1h_d.get("failed_breakout_long") or fb_4h_d.get("failed_breakout_long")
        if fb:
            score += 0.14 if fb["strength"] == "STRONG" else 0.08
        rt_opp = retest_1h.get("retest_short") or retest_4h.get("retest_short")
        if rt_opp:
            score -= 0.08 if rt_opp["strength"] == "STRONG" else 0.04
        fb_opp = fb_1h_d.get("failed_breakout_short") or fb_4h_d.get("failed_breakout_short")
        if fb_opp:
            score -= 0.10 if fb_opp["strength"] == "STRONG" else 0.05

    if direction == "BEARISH":
        rt = retest_1h.get("retest_short") or retest_4h.get("retest_short")
        if rt:
            score += 0.12 if rt["strength"] == "STRONG" else 0.07
        fb = fb_1h_d.get("failed_breakout_short") or fb_4h_d.get("failed_breakout_short")
        if fb:
            score += 0.14 if fb["strength"] == "STRONG" else 0.08
        rt_opp = retest_1h.get("retest_long") or retest_4h.get("retest_long")
        if rt_opp:
            score -= 0.08 if rt_opp["strength"] == "STRONG" else 0.04
        fb_opp = fb_1h_d.get("failed_breakout_long") or fb_4h_d.get("failed_breakout_long")
        if fb_opp:
            score -= 0.10 if fb_opp["strength"] == "STRONG" else 0.05

    # Apply structure penalty if 1H market structure opposes trade direction
    if structure_penalty > 0:
        score -= structure_penalty

    # Apply trend penalty for weak/ranging trend classifications
    if trend_penalty > 0:
        score -= trend_penalty

    return round(min(max(score, 0.0), 1.0), 3)


# ── Setup grade ───────────────────────────────────────────────────────

def calculate_grade(confidence: float, adx: float, signals: int) -> str:
    if confidence >= 0.75 and adx > 25 and signals == 3:
        return "A"
    elif confidence >= 0.60 and adx > 20:
        return "B"
    elif confidence >= 0.40:
        return "C"
    return "D"


# ── Leverage calculator ───────────────────────────────────────────────

def calculate_leverage(adx: float, confidence: float) -> int:
    max_lev = int(os.getenv("MAX_LEVERAGE", "3"))
    if adx > 30 and confidence > 0.70:
        return min(3, max_lev)
    return min(2, max_lev)


# ── Counter-trend reversal detector ──────────────────────────────────

def counter_trend_signal(
    direction:     str,
    tf_1h:         dict,
    tf_4h:         dict,
    current_price: float,
    tier:          str = "MID",
    fear_greed:    int = 50,
) -> tuple:
    """
    Detect counter-trend reversal setup.
    Allows LONG in bear market and SHORT in bull market
    when price shows strong reversal evidence at key levels.

    Returns: (signal, confidence_bonus, reason)
    signal values: COUNTER_LONG / COUNTER_SHORT / NONE
    """
    if not tf_1h or not tf_4h:
        return "NONE", 0.0, ""

    # Dynamic RSI thresholds based on Fear & Greed
    if fear_greed <= 20:
        rsi_oversold_threshold   = 48
        rsi_overbought_threshold = 52
    elif fear_greed <= 30:
        rsi_oversold_threshold   = 42
        rsi_overbought_threshold = 58
    elif fear_greed <= 40:
        rsi_oversold_threshold   = 38
        rsi_overbought_threshold = 62
    else:
        rsi_oversold_threshold   = 35
        rsi_overbought_threshold = 65
    deeply_oversold_threshold   = rsi_oversold_threshold - 7
    deeply_overbought_threshold = rsi_overbought_threshold + 7

    rsi_1h        = float(tf_1h.get("rsi", 50))
    divergence    = tf_1h.get("rsi_divergence", "NONE")
    div_strength  = tf_1h.get("rsi_divergence_strength", "NONE")
    adx_4h        = float(tf_4h.get("adx", 0))
    support_4h    = tf_4h.get("support_levels", [])
    support_1h    = tf_1h.get("support_levels", [])
    support       = support_4h if support_4h else support_1h
    resistance_4h = tf_4h.get("resistance_levels", [])
    resistance_1h = tf_1h.get("resistance_levels", [])
    resistance    = resistance_4h if resistance_4h else resistance_1h
    wick_rej      = tf_1h.get("wick_rejection", {})
    vol_rel       = float(tf_1h.get("volume_relative", 0))

    # ── Counter-trend LONG in bear market ─────────────────────────────
    if direction == "BEARISH":
        has_divergence    = (divergence == "BULLISH_DIVERGENCE"
                             and div_strength == "STRONG")
        is_oversold       = rsi_1h < rsi_oversold_threshold
        deeply_oversold   = rsi_1h < deeply_oversold_threshold
        at_support        = any(
            abs(current_price - s) / s < 0.025
            for s in support if s > 0
        )
        support_rejection = "support_rejection" in wick_rej
        trend_weakening   = adx_4h < 30
        volume_ok         = vol_rel > 0.25
        base_bonus        = 0.15 if tier == "LARGE" else 0.18 if tier == "MID" else 0.22

        if has_divergence and at_support and trend_weakening and volume_ok:
            reason = (
                f"Counter-trend LONG: strong bullish divergence at support, "
                f"ADX={adx_4h:.1f} weakening"
            )
            return "COUNTER_LONG", base_bonus, reason

        if is_oversold and at_support and support_rejection and volume_ok:
            reason = (
                f"Counter-trend LONG: oversold RSI={rsi_1h:.1f} "
                f"with support rejection"
            )
            bonus = 0.12 if tier == "LARGE" else 0.14 if tier == "MID" else 0.18
            return "COUNTER_LONG", bonus, reason

        # RSI deeply oversold with strong wick rejection
        # Even without a confirmed support level in the list
        if deeply_oversold and support_rejection and trend_weakening and volume_ok:
            reason = (
                f"Counter-trend LONG: RSI deeply oversold "
                f"{rsi_1h:.1f} with strong support wick rejection"
            )
            bonus_small = base_bonus * 0.8
            return "COUNTER_LONG", round(bonus_small, 3), reason

    # ── Counter-trend SHORT in bull market ────────────────────────────
    if direction == "BULLISH":
        has_divergence    = (divergence == "BEARISH_DIVERGENCE"
                             and div_strength == "STRONG")
        is_overbought     = rsi_1h > rsi_overbought_threshold
        deeply_overbought = rsi_1h > deeply_overbought_threshold
        at_resistance     = any(
            abs(current_price - r) / r < 0.025
            for r in resistance if r > 0
        )
        resist_rejection  = "resistance_rejection" in wick_rej
        trend_weakening   = adx_4h < 30
        volume_ok         = vol_rel > 0.25
        base_bonus        = 0.15 if tier == "LARGE" else 0.18 if tier == "MID" else 0.22

        if has_divergence and at_resistance and trend_weakening and volume_ok:
            reason = (
                f"Counter-trend SHORT: strong bearish divergence at resistance, "
                f"ADX={adx_4h:.1f} weakening"
            )
            return "COUNTER_SHORT", base_bonus, reason

        if is_overbought and at_resistance and resist_rejection and volume_ok:
            reason = (
                f"Counter-trend SHORT: overbought RSI={rsi_1h:.1f} "
                f"with resistance rejection"
            )
            bonus = 0.12 if tier == "LARGE" else 0.14 if tier == "MID" else 0.18
            return "COUNTER_SHORT", bonus, reason

        # RSI deeply overbought with strong wick rejection
        # Even without a confirmed resistance level in the list
        if deeply_overbought and resist_rejection and trend_weakening and volume_ok:
            reason = (
                f"Counter-trend SHORT: RSI deeply overbought "
                f"{rsi_1h:.1f} with strong resistance wick rejection"
            )
            bonus_small = base_bonus * 0.8
            return "COUNTER_SHORT", round(bonus_small, 3), reason

    return "NONE", 0.0, ""


# ── Retest signal ────────────────────────────────────────────────────

def retest_signal(direction: str, tf_1h: dict, tf_4h: dict) -> tuple:
    """
    Check for retest of a broken key level.
    Returns: (signal_name, reason)
    signal values: RETEST_LONG / RETEST_SHORT / NONE
    """
    retest_1h = tf_1h.get("retest", {}) if tf_1h else {}
    retest_4h = tf_4h.get("retest", {}) if tf_4h else {}

    if direction == "BULLISH":
        rt = retest_1h.get("retest_long") or retest_4h.get("retest_long")
        if rt:
            return (
                "RETEST_LONG",
                f"Retest LONG: former resistance {rt['level']:.4f} now support ({rt['strength']})",
            )

    elif direction == "BEARISH":
        rt = retest_1h.get("retest_short") or retest_4h.get("retest_short")
        if rt:
            return (
                "RETEST_SHORT",
                f"Retest SHORT: former support {rt['level']:.4f} now resistance ({rt['strength']})",
            )

    return "NONE", ""


# ── Failed breakout signal ────────────────────────────────────────────

def failed_breakout_signal(direction: str, tf_1h: dict, tf_4h: dict) -> tuple:
    """
    Check for failed breakout (bull trap / bear trap).
    Returns: (signal_name, reason)
    signal values: FB_LONG / FB_SHORT / NONE
    """
    fb_1h = tf_1h.get("failed_breakout", {}) if tf_1h else {}
    fb_4h = tf_4h.get("failed_breakout", {}) if tf_4h else {}

    if direction == "BULLISH":
        fb = fb_1h.get("failed_breakout_long") or fb_4h.get("failed_breakout_long")
        if fb:
            return (
                "FB_LONG",
                f"Failed bearish breakout LONG: bear trap at {fb['level']:.4f} ({fb['strength']})",
            )

    elif direction == "BEARISH":
        fb = fb_1h.get("failed_breakout_short") or fb_4h.get("failed_breakout_short")
        if fb:
            return (
                "FB_SHORT",
                f"Failed bullish breakout SHORT: bull trap at {fb['level']:.4f} ({fb['strength']})",
            )

    return "NONE", ""


# ── Weekly EMA bias ───────────────────────────────────────────────────

def get_weekly_ema_bias(tf_1w: dict) -> dict:
    """
    Compute directional bias from weekly EMA21 vs EMA50.
    Returns bias label, weight and confidence bonus/penalty.
    """
    if not tf_1w:
        return {"bias": "NEUTRAL", "weight": 0, "bonus": 0.0}

    ema21_w = float(tf_1w.get("ema21", 0))
    ema50_w = float(tf_1w.get("ema50", 0))
    close_w = float(tf_1w.get("close", 0))

    if ema21_w <= 0 or ema50_w <= 0:
        return {"bias": "NEUTRAL", "weight": 0, "bonus": 0.0}

    separation = abs(ema21_w - ema50_w) / ema50_w

    if ema21_w > ema50_w and close_w > ema21_w and separation > 0.01:
        return {"bias": "BULLISH", "weight": 3, "bonus": 0.08}
    elif ema21_w < ema50_w and close_w < ema21_w and separation > 0.01:
        return {"bias": "BEARISH", "weight": 3, "bonus": 0.08}
    elif ema21_w > ema50_w:
        return {"bias": "WEAK_BULLISH", "weight": 1, "bonus": 0.03}
    elif ema21_w < ema50_w:
        return {"bias": "WEAK_BEARISH", "weight": 1, "bonus": 0.03}

    return {"bias": "NEUTRAL", "weight": 0, "bonus": 0.0}


# ── Main RuleEngine class ─────────────────────────────────────────────

class RuleEngine:
    """
    Pure rule-based trade decision engine.
    Zero API calls. Zero cost. Completely deterministic.
    Same interface as ClaudeAnalyst for drop-in compatibility.
    """

    def __init__(self) -> None:
        self.min_confidence   = MIN_CONFIDENCE
        self.min_rr           = MIN_RR_RATIO
        self.decisions_made   = 0
        self.trades_signalled = 0

    def analyse(
        self,
        market_data:  dict,
        macro_result: dict = None,
    ) -> dict:
        """Analyse market data and return trade decision."""
        self.decisions_made += 1

        symbol        = market_data.get("symbol", "UNKNOWN")
        tier          = market_data.get("tier", "SMALL")
        tier_cfg      = TIER_CONFIG.get(tier, TIER_CONFIG["MID"])
        min_conf      = tier_cfg["min_confidence"]
        min_vol       = tier_cfg["min_volume"]
        min_adx_t     = tier_cfg["min_adx"]
        current_price = float(market_data.get("current_price", 0))
        btc_bias      = market_data.get("btc_bias", "NEUTRAL")

        if current_price <= 0:
            return self._no_trade(symbol, 0, "Invalid price")

        tf_5m = market_data.get("timeframes", {}).get("5m") or {}
        tf_1h = market_data.get("timeframes", {}).get("1h") or {}
        tf_4h = market_data.get("timeframes", {}).get("4h") or {}
        tf_1d = market_data.get("timeframes", {}).get("1d") or {}
        tf_1w = market_data.get("timeframes", {}).get("1w") or {}

        # ATR sanity check
        atr_pct = float(tf_1h.get("atr_pct", 0))
        if atr_pct < MIN_ATR_PCT:
            return self._no_trade(
                symbol, current_price,
                f"Market too quiet: ATR={atr_pct:.2f}%"
            )
        if atr_pct > MAX_ATR_PCT:
            return self._no_trade(
                symbol, current_price,
                f"Market too volatile: ATR={atr_pct:.2f}%"
            )

        # Macro check
        if macro_result:
            if macro_result.get("risk_level") == "HIGH":
                return self._no_trade(symbol, current_price, "Macro HIGH")
            if macro_result.get("skip_cycle"):
                return self._no_trade(
                    symbol, current_price,
                    f"Skip: {macro_result.get('session')}"
                )

        # Signal 1: Trend
        trend, trend_penalty = signal_trend(tf_4h, tf_1d, tier=tier)
        if trend == "NEUTRAL":
            return self._no_trade(
                symbol, current_price,
                f"No clear 4H trend — "
                f"EMA21={tf_4h.get('ema21', 0):.4f} "
                f"EMA50={tf_4h.get('ema50', 0):.4f}"
            )

        direction = trend

        # Check for counter-trend reversal setup
        # Runs before ADX check so reversals can still trigger
        # even when primary trend has low ADX
        fear_greed_val = (
            int(macro_result.get("fear_greed_value",
                macro_result.get("fear_greed_score", 50)))
            if macro_result else 50
        )
        ct_signal, ct_bonus, ct_reason = counter_trend_signal(
            direction, tf_1h, tf_4h, current_price,
            tier=tier, fear_greed=fear_greed_val,
        )
        ct_active   = False
        ct_min_conf = min_conf + 0.10

        if ct_signal == "COUNTER_LONG" and direction == "BEARISH":
            direction   = "BULLISH"
            ct_active   = True
            ct_min_conf = 0.65
        elif ct_signal == "COUNTER_SHORT" and direction == "BULLISH":
            direction   = "BEARISH"
            ct_active   = True
            ct_min_conf = 0.65

        # Retest and failed breakout detection
        rt_signal, rt_reason = retest_signal(direction, tf_1h, tf_4h)
        fb_signal, fb_reason = failed_breakout_signal(direction, tf_1h, tf_4h)

        # Require minimum ADX — reject flat markets
        adx_4h = float(tf_4h.get("adx", 0))
        if adx_4h < min_adx_t:
            return self._no_trade(
                symbol, current_price,
                f"ADX {adx_4h:.1f} < {min_adx_t} minimum for {tier} cap"
            )
        # 1H structure check — opposing structure adds a confidence penalty instead of hard block
        # EXCEPTION: counter-trend signals are EXEMPT (they trade INTO opposing structure by design)
        structure_penalty = 0.0
        if not ct_active:
            structure_1h = tf_1h.get("market_structure", "RANGING")
            if (direction == "BEARISH" and structure_1h == "BULLISH") or \
               (direction == "BULLISH" and structure_1h == "BEARISH"):
                structure_penalty = 0.07

        # Hard block: strong opposing engulfing on 1H overrides everything
        patterns_1h_check = tf_1h.get("patterns", {}) if tf_1h else {}
        if direction == "BEARISH":
            bull_eng = patterns_1h_check.get("bullish_engulfing", {})
            if bull_eng.get("strength") == "STRONG":
                return self._no_trade(symbol, current_price, "Strong bullish engulfing on 1H opposing SHORT")
        if direction == "BULLISH":
            bear_eng = patterns_1h_check.get("bearish_engulfing", {})
            if bear_eng.get("strength") == "STRONG":
                return self._no_trade(symbol, current_price, "Strong bearish engulfing on 1H opposing LONG")

        # Signal 2: Volume
        volume = signal_volume(tf_1h, tf_5m, min_vol=min_vol)
        if volume == "DEAD":
            return self._no_trade(
                symbol, current_price,
                f"Volume dead: 1H={tf_1h.get('volume_relative', 0):.2f}x"
            )

        # Signal 3: Momentum
        momentum = signal_momentum(tf_1h, direction)
        if momentum == "OPPOSING":
            return self._no_trade(
                symbol, current_price,
                f"RSI opposing {direction}: RSI={tf_1h.get('rsi', 50):.1f}"
            )

        # Count signals
        signals_count = sum([
            trend    != "NEUTRAL",
            volume   == "CONFIRMED",
            momentum == "SUPPORTING",
        ])

        if signals_count < MIN_SIGNALS_REQUIRED:
            return self._no_trade(
                symbol, current_price,
                f"Only {signals_count}/{MIN_SIGNALS_REQUIRED} signals"
            )

        # Calculate levels
        atr             = float(tf_1h.get("atr", 0))
        last_swing_high = float(tf_4h.get("last_swing_high", 0))
        last_swing_low  = float(tf_4h.get("last_swing_low",  0))
        support         = tf_4h.get("support_levels",    [])
        resistance      = tf_4h.get("resistance_levels", [])

        if atr <= 0:
            atr = current_price * 0.008

        levels = calculate_levels(
            direction=direction,
            entry=current_price,
            atr=atr,
            last_swing_high=last_swing_high,
            last_swing_low=last_swing_low,
            support_levels=support,
            resistance_levels=resistance,
            tier=tier,
        )

        if not levels:
            return self._no_trade(
                symbol, current_price,
                "Could not calculate valid levels — SL on wrong side"
            )

        # R:R check
        if levels["rr_to_tp1"] < self.min_rr:
            return self._no_trade(
                symbol, current_price,
                f"R:R {levels['rr_to_tp1']:.2f} < {self.min_rr}"
            )

        # Confidence
        adx_4h      = float(tf_4h.get("adx", 0))
        weekly_bias = get_weekly_ema_bias(tf_1w)
        confidence  = calculate_confidence(
            trend_signal=trend,
            volume_signal=volume,
            momentum_signal=momentum,
            tf_4h=tf_4h,
            tf_1h=tf_1h,
            tf_1d=tf_1d,
            btc_bias=btc_bias,
            direction=direction,
            structure_penalty=structure_penalty,
            trend_penalty=trend_penalty,
            tf_1w=tf_1w,
            current_price=current_price,
            macro_result=macro_result,
        )

        # Build structure suffix for reasoning
        if structure_penalty > 0:
            structure_suffix = (
                f" [1H structure opposes {direction}: "
                f"-{structure_penalty:.2f} confidence penalty]"
            )
        else:
            structure_suffix = ""

        ema_trend_label = tf_4h.get("ema_trend", "")
        if trend_penalty > 0:
            trend_suffix = (
                f" [{ema_trend_label}: "
                f"-{trend_penalty:.2f} trend penalty]"
            )
        else:
            trend_suffix = ""

        # Session quality multiplier
        # ASIA has historically poor win rate — raise the bar
        # LONDON and NY are best — no penalty
        session = macro_result.get("session", "UNKNOWN") if macro_result else "UNKNOWN"
        session_multipliers = {
            "ASIA":       0.85,
            "LATE_NIGHT": 0.92,
            "LONDON":     1.00,
            "LONDON_NY":  1.00,
            "NEW_YORK":   1.00,
            "LATE_NY":    0.95,
            "WEEKEND":    0.80,
            "UNKNOWN":    0.90,
        }
        session_mult = session_multipliers.get(session, 0.90)
        if session_mult < 1.0:
            original_conf = confidence
            confidence    = round(confidence * session_mult, 3)

        if session_mult < 1.0:
            reasoning_suffix = (
                f" [{session} session multiplier {session_mult}x applied: "
                f"{original_conf:.3f} → {confidence:.3f}]"
            )
        else:
            reasoning_suffix = ""

        if confidence < min_conf:
            return self._no_trade(
                symbol, current_price,
                f"Confidence {confidence:.3f} < {min_conf} required for {tier} cap"
            )

        # Apply counter-trend confidence bonus and stricter threshold
        if ct_active:
            confidence = round(min(confidence + ct_bonus, 1.0), 3)
            if confidence < ct_min_conf:
                return self._no_trade(
                    symbol, current_price,
                    f"Counter-trend confidence {confidence:.3f} < {ct_min_conf:.2f} required"
                )

        # Apply macro multiplier
        if macro_result:
            mult       = float(macro_result.get("confidence_multiplier", 1.0))
            confidence = round(min(max(confidence * mult, 0.0), 1.0), 3)
            if confidence < min_conf:
                return self._no_trade(
                    symbol, current_price,
                    f"Confidence after macro {confidence:.3f} < {min_conf}"
                )

        leverage = calculate_leverage(adx_4h, confidence)
        grade    = calculate_grade(confidence, adx_4h, signals_count)
        action   = "LONG" if direction == "BULLISH" else "SHORT"

        reasoning = (
            f"Rule engine {action}. "
            f"Trend: {trend} "
            f"(4H EMA21={tf_4h.get('ema21',0):.4f} "
            f"EMA50={tf_4h.get('ema50',0):.4f} "
            f"close={current_price:.4f}). "
            f"Volume: {volume} "
            f"(1H rel={tf_1h.get('volume_relative',0):.2f}x). "
            f"Momentum: {momentum} "
            f"(RSI 1H={tf_1h.get('rsi',50):.1f}). "
            f"ADX 4H={adx_4h:.1f}. "
            f"VWAP 1H={tf_1h.get('vwap_position','N/A')}. "
            f"Structure={tf_1h.get('market_structure','N/A')}. "
            f"BTC={btc_bias}. "
            f"Weekly={market_data.get('weekly_cycle','UNKNOWN')}. "
            f"Signals={signals_count}/3. "
            f"SL dist={levels['sl_distance_pct']:.2f}%. "
            f"RR={levels['rr_to_tp1']:.2f}."
        )

        patterns_1h_info = tf_1h.get("patterns", {}) if tf_1h else {}
        patterns_4h_info = tf_4h.get("patterns", {}) if tf_4h else {}
        all_patterns = list(patterns_1h_info.keys()) + list(patterns_4h_info.keys())
        if all_patterns:
            reasoning += f" Patterns detected: {', '.join(all_patterns)}."

        if rt_signal != "NONE":
            reasoning += f" {rt_reason}."
        if fb_signal != "NONE":
            reasoning += f" {fb_reason}."

        if ct_active:
            reasoning = f"[COUNTER-TREND] {ct_reason}. " + reasoning

        reasoning += reasoning_suffix + structure_suffix + trend_suffix

        invalidation = (
            f"4H close below EMA50 {tf_4h.get('ema50',0):.4f}"
            if action == "LONG"
            else f"4H close above EMA50 {tf_4h.get('ema50',0):.4f}"
        )

        self.trades_signalled += 1

        return {
            "action":       action,
            "symbol":       symbol,
            "confidence":   confidence,
            "setup_grade":  grade,
            "entry_price":  current_price,
            "stop_loss":    levels["stop_loss"],
            "take_profits": levels["take_profits"],
            "leverage":     leverage,
            "reasoning":    reasoning,
            "key_risks":    f"ATR {atr_pct:.2f}%. Volume {volume}.",
            "invalidation": invalidation,
            "signals": {
                "trend":    trend,
                "volume":   volume,
                "momentum": momentum,
                "count":    signals_count,
            },
            "tier":             tier,
            "trail_atr_mult":   levels.get("trail_atr_mult", 1.8),
            "tp1_close_pct":    levels.get("tp1_close_pct", 0.40),
            "tp2_close_pct":    levels.get("tp2_close_pct", 0.30),
            "tp3_close_pct":    levels.get("tp3_close_pct", 0.20),
            "weekly_ema_bias":  weekly_bias.get("bias",   "NEUTRAL"),
            "weekly_ema_weight": weekly_bias.get("weight", 0),
        }

    @staticmethod
    def _no_trade(symbol: str, price: float, reason: str) -> dict:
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
        rate = (
            self.trades_signalled / self.decisions_made * 100
            if self.decisions_made > 0 else 0.0
        )
        return {
            "decisions_made":   self.decisions_made,
            "trades_signalled": self.trades_signalled,
            "signal_rate_pct":  round(rate, 1),
            "api_cost_usd":     0.0,
            "engine":           "RULE_ENGINE",
        }


# ── Standalone test ───────────────────────────────────────────────────

if __name__ == "__main__":
    from dotenv import load_dotenv
    from data_collector import DataCollector

    load_dotenv()

    print("=== RULE ENGINE TEST ===\n")

    # Quick SL validation test first
    print("--- SL Fix Validation ---")
    for direction, entry, swing_h, swing_l in [
        ("LONG",  81000.0, 85000.0, 76000.0),  # Normal
        ("LONG",  81000.0, 85000.0, 82000.0),  # Swing low ABOVE entry — bug case
        ("SHORT", 81000.0, 85000.0, 76000.0),  # Normal
        ("SHORT", 81000.0, 79000.0, 76000.0),  # Swing high BELOW entry — bug case
    ]:
        r = calculate_levels(direction, entry, 650.0, swing_h, swing_l, [], [])
        if r:
            sl_ok = (
                r["stop_loss"] < entry if direction == "LONG"
                else r["stop_loss"] > entry
            )
            print(
                f"{direction} entry={entry} swing_h={swing_h} swing_l={swing_l} "
                f"-> SL={r['stop_loss']:.2f} "
                f"{'CORRECT' if sl_ok else 'BUG'}"
            )
        else:
            print(f"{direction} -> returned empty (rejected)")

    print()

    # Live market test
    collector = DataCollector()
    engine    = RuleEngine()

    for symbol in ["BTC/USDT:USDT", "ETH/USDT:USDT", "SOL/USDT:USDT"]:
        print(f"Analysing {symbol}...")
        data     = collector.collect(symbol)

        if not data["is_worth_analyzing"]:
            print(f"  Skipped: {data['skip_reason']}\n")
            continue

        decision = engine.analyse(data)
        print(f"  Action    : {decision['action']}")
        print(f"  Confidence: {decision['confidence']:.3f}")
        print(f"  Grade     : {decision['setup_grade']}")

        if decision["action"] != "NO_TRADE":
            sl   = decision["stop_loss"]
            ep   = decision["entry_price"]
            tp1  = decision["take_profits"][0]
            side_ok = sl < ep if decision["action"] == "LONG" else sl > ep
            print(f"  Entry     : ${ep:,.4f}")
            print(f"  SL        : ${sl:,.4f}  {'OK' if side_ok else 'BUG'}")
            print(f"  TP1       : ${tp1:,.4f}")

        print(f"  Reason    : {decision['reasoning'][:100]}")
        print()

    print(f"Stats: {engine.get_stats()}")