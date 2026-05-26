"""
macro_analyst.py — Market-wide risk assessment before any trading decisions.

Research mode: Opus runs ALL sessions except DEAD hours.
Sessions only affect confidence multiplier, not whether analysis runs.
"""

import os
import requests
from datetime import datetime, timezone, timedelta
from typing import TypedDict


# ── Types ─────────────────────────────────────────────────────────────

class MacroResult(TypedDict):
    risk_level: str
    session: str
    session_quality: str
    confidence_multiplier: float
    fear_greed_score: int
    fear_greed_label: str
    fear_greed_risk: str
    fear_greed_value: int
    economic_event_active: bool
    economic_event_name: str
    btc_dominance: float
    btc_dominance_trend: str
    is_weekend: bool
    skip_cycle: bool
    reasons: list
    directional_bias: str
    news_context: dict
    weekly_cycle: str
    resolved_bias: str
    cycle_confidence_mult: float
    market_mode: dict


# ── Session definitions (UTC) ─────────────────────────────────────────
# Research mode: use_opus=True for ALL sessions except DEAD
# This means full analysis runs 22 hours a day

SESSIONS = {
    "DEAD":       {"start": 2,  "end": 4,  "quality": "SKIP",    "use_opus": False},
    "LATE_NIGHT": {"start": 0,  "end": 2,  "quality": "LOW",     "use_opus": True},
    "ASIA":       {"start": 4,  "end": 8,  "quality": "LOW",     "use_opus": True},
    "LONDON":     {"start": 8,  "end": 13, "quality": "HIGH",    "use_opus": True},
    "LONDON_NY":  {"start": 13, "end": 16, "quality": "HIGHEST", "use_opus": True},
    "NEW_YORK":   {"start": 16, "end": 21, "quality": "HIGH",    "use_opus": True},
    "LATE_NY":    {"start": 21, "end": 24, "quality": "MEDIUM",  "use_opus": True},
}


# ── Economic calendar ─────────────────────────────────────────────────

ECONOMIC_EVENTS = [
    # ── 2025 ──────────────────────────────────────────────────────────
    (2025, 1, 29, 19, 0,  "FOMC Rate Decision"),
    (2025, 3, 19, 18, 0,  "FOMC Rate Decision"),
    (2025, 5, 7,  18, 0,  "FOMC Rate Decision"),
    (2025, 6, 18, 18, 0,  "FOMC Rate Decision"),
    (2025, 7, 30, 18, 0,  "FOMC Rate Decision"),
    (2025, 9, 17, 18, 0,  "FOMC Rate Decision"),
    (2025, 10, 29, 18, 0, "FOMC Rate Decision"),
    (2025, 12, 10, 19, 0, "FOMC Rate Decision"),
    (2025, 1, 15, 13, 30, "CPI Release"),
    (2025, 2, 12, 13, 30, "CPI Release"),
    (2025, 3, 12, 13, 30, "CPI Release"),
    (2025, 4, 10, 13, 30, "CPI Release"),
    (2025, 5, 14, 13, 30, "CPI Release"),
    (2025, 6, 11, 13, 30, "CPI Release"),
    (2025, 7, 11, 13, 30, "CPI Release"),
    (2025, 8, 13, 13, 30, "CPI Release"),
    (2025, 9, 10, 13, 30, "CPI Release"),
    (2025, 10, 15, 13, 30, "CPI Release"),
    (2025, 11, 13, 13, 30, "CPI Release"),
    (2025, 12, 10, 13, 30, "CPI Release"),
    (2025, 1, 10, 13, 30, "NFP Release"),
    (2025, 2, 7,  13, 30, "NFP Release"),
    (2025, 3, 7,  13, 30, "NFP Release"),
    (2025, 4, 4,  13, 30, "NFP Release"),
    (2025, 5, 2,  13, 30, "NFP Release"),
    (2025, 6, 6,  13, 30, "NFP Release"),
    (2025, 7, 3,  13, 30, "NFP Release"),
    (2025, 8, 1,  13, 30, "NFP Release"),
    (2025, 9, 5,  13, 30, "NFP Release"),
    (2025, 10, 3, 13, 30, "NFP Release"),
    (2025, 11, 7, 13, 30, "NFP Release"),
    (2025, 12, 5, 13, 30, "NFP Release"),
    # ── 2026 ──────────────────────────────────────────────────────────
    (2026, 1, 28, 19, 0,  "FOMC Rate Decision"),
    (2026, 3, 18, 18, 0,  "FOMC Rate Decision"),
    (2026, 5, 6,  18, 0,  "FOMC Rate Decision"),
    (2026, 6, 17, 18, 0,  "FOMC Rate Decision"),
    (2026, 7, 29, 18, 0,  "FOMC Rate Decision"),
    (2026, 9, 16, 18, 0,  "FOMC Rate Decision"),
    (2026, 10, 28, 18, 0, "FOMC Rate Decision"),
    (2026, 12, 9,  19, 0, "FOMC Rate Decision"),
    (2026, 1, 14, 13, 30, "CPI Release"),
    (2026, 2, 11, 13, 30, "CPI Release"),
    (2026, 3, 11, 13, 30, "CPI Release"),
    (2026, 4, 10, 13, 30, "CPI Release"),
    (2026, 5, 13, 13, 30, "CPI Release"),
    (2026, 6, 10, 13, 30, "CPI Release"),
    (2026, 7, 10, 13, 30, "CPI Release"),
    (2026, 8, 12, 13, 30, "CPI Release"),
    (2026, 9, 9,  13, 30, "CPI Release"),
    (2026, 10, 14, 13, 30, "CPI Release"),
    (2026, 11, 12, 13, 30, "CPI Release"),
    (2026, 12, 9,  13, 30, "CPI Release"),
    (2026, 1, 9,  13, 30, "NFP Release"),
    (2026, 2, 6,  13, 30, "NFP Release"),
    (2026, 3, 6,  13, 30, "NFP Release"),
    (2026, 4, 3,  13, 30, "NFP Release"),
    (2026, 5, 1,  13, 30, "NFP Release"),
    (2026, 6, 5,  13, 30, "NFP Release"),
    (2026, 7, 2,  13, 30, "NFP Release"),
    (2026, 7, 31, 13, 30, "NFP Release"),
    (2026, 9, 4,  13, 30, "NFP Release"),
    (2026, 10, 2, 13, 30, "NFP Release"),
    (2026, 11, 6, 13, 30, "NFP Release"),
    (2026, 12, 4, 13, 30, "NFP Release"),
]

EVENT_BLOCK_BEFORE_HOURS = 2
EVENT_BLOCK_AFTER_HOURS  = 1


# ── Fear & Greed fetcher ──────────────────────────────────────────────

def fetch_fear_greed() -> tuple:
    """
    Fetch the current Crypto Fear & Greed Index.
    Returns (score, label). Returns (50, 'Neutral') on failure.
    """
    try:
        resp = requests.get(
            "https://api.alternative.me/fng/",
            timeout=8,
            headers={"User-Agent": "trading-bot/2.0"},
        )
        resp.raise_for_status()
        data  = resp.json()
        score = int(data["data"][0]["value"])
        label = data["data"][0]["value_classification"]
        return score, label
    except Exception:
        return 50, "Neutral"


def classify_fear_greed_risk(score: int) -> str:
    """Classify Fear & Greed score into macro risk level."""
    if score <= 15:
        return "MEDIUM"   # Extreme Fear
    elif score <= 40:
        return "LOW"      # Fear — actually good for trading
    elif score <= 75:
        return "LOW"      # Neutral to Greed — best conditions
    elif score <= 90:
        return "LOW"      # Greed — still tradeable
    else:
        return "MEDIUM"   # Extreme Greed — overheated


# ── Economic calendar checker ─────────────────────────────────────────

def check_economic_calendar(now_utc: datetime) -> tuple:
    """
    Check if current time falls within a high-impact event window.
    Returns (is_blocked, event_name).
    """
    use_calendar = os.getenv("USE_ECONOMIC_CALENDAR", "true").lower() == "true"
    if not use_calendar:
        return False, ""

    for year, month, day, hour, minute, name in ECONOMIC_EVENTS:
        try:
            event_dt    = datetime(year, month, day, hour, minute,
                                   tzinfo=timezone.utc)
            block_start = event_dt - timedelta(hours=EVENT_BLOCK_BEFORE_HOURS)
            block_end   = event_dt + timedelta(hours=EVENT_BLOCK_AFTER_HOURS)
            if block_start <= now_utc <= block_end:
                return True, name
        except ValueError:
            continue

    return False, ""


# ── Session detector ──────────────────────────────────────────────────

def detect_session(now_utc: datetime) -> tuple:
    """
    Detect the current trading session based on UTC hour.
    Returns (session_name, session_quality, use_opus).
    """
    if now_utc.weekday() >= 5:
        return "WEEKEND", "SKIP", False

    hour = now_utc.hour

    for name, cfg in SESSIONS.items():
        start = cfg["start"]
        end   = cfg["end"]
        if start < end:
            if start <= hour < end:
                return name, cfg["quality"], cfg["use_opus"]
        else:
            if hour >= start or hour < end:
                return name, cfg["quality"], cfg["use_opus"]

    return "UNKNOWN", "LOW", True


# ── BTC dominance fetcher ─────────────────────────────────────────────

def fetch_btc_dominance() -> tuple:
    """
    Fetch BTC dominance from CoinGecko free API.
    Returns (dominance_pct, trend_label). Returns (0.0, 'UNKNOWN') on failure.
    """
    use_dominance = os.getenv("USE_BTC_DOMINANCE", "true").lower() == "true"
    if not use_dominance:
        return 0.0, "UNKNOWN"

    try:
        resp = requests.get(
            "https://api.coingecko.com/api/v3/global",
            timeout=8,
            headers={"User-Agent": "trading-bot/2.0"},
        )
        resp.raise_for_status()
        data      = resp.json()
        dominance = float(
            data["data"]["market_cap_percentage"].get("btc", 0.0)
        )
        return dominance, "UNKNOWN"
    except Exception:
        return 0.0, "UNKNOWN"


# ── Main macro analyst ────────────────────────────────────────────────

class MacroAnalyst:
    """
    Assesses market-wide risk before each trading cycle.

    Research mode: more permissive than live mode.
    Only blocks on genuine high-risk conditions.
    """

    HIGH_IMPACT_KEYWORDS = [
        "FOMC", "FEDERAL RESERVE", "FED RATE", "INTEREST RATE",
        "CPI", "INFLATION", "NFP", "NON FARM", "UNEMPLOYMENT",
        "GDP", "RETAIL SALES", "PPI", "PCE", "JACKSON HOLE",
    ]

    def __init__(self) -> None:
        self._dominance_history: list = []
        self._state: dict = {}

    def assess(self) -> MacroResult:
        """
        Run full macro risk assessment.
        Returns MacroResult with risk_level (LOW/MEDIUM/HIGH).
        """
        now_utc     = datetime.now(timezone.utc)
        reasons:    list = []
        risk_votes: list = []

        # ── 1. Session ────────────────────────────────────────────────
        session, session_quality, _use_opus = detect_session(now_utc)
        is_weekend = now_utc.weekday() >= 5

        _empty_news = {"news_risk": False, "news_active": False,
                       "event_name": None, "minutes_until": None, "action": "NONE"}

        if is_weekend:
            return self._build_result(
                risk_level="HIGH",
                session=session,
                session_quality=session_quality,
                fear_greed_score=50,
                fear_greed_label="Neutral",
                fear_greed_risk="LOW",
                economic_event_active=False,
                economic_event_name="",
                btc_dominance=0.0,
                btc_dominance_trend="UNKNOWN",
                is_weekend=True,
                skip_cycle=True,
                reasons=["Weekend — trading skipped entirely"],
                fear_greed_value=50,
                directional_bias="NEUTRAL",
                news_context=_empty_news,
            )

        if session == "DEAD":
            return self._build_result(
                risk_level="HIGH",
                session=session,
                session_quality=session_quality,
                fear_greed_score=50,
                fear_greed_label="Neutral",
                fear_greed_risk="LOW",
                economic_event_active=False,
                economic_event_name="",
                btc_dominance=0.0,
                btc_dominance_trend="UNKNOWN",
                is_weekend=False,
                skip_cycle=True,
                reasons=["DEAD hours (02:00-04:00 UTC) — cycle skipped"],
                fear_greed_value=50,
                directional_bias="NEUTRAL",
                news_context=_empty_news,
            )

        # ── 2. Economic calendar ──────────────────────────────────────
        event_active, event_name = check_economic_calendar(now_utc)
        if event_active:
            reasons.append(f"High-impact event: {event_name}")
            risk_votes.append("HIGH")

        # ── 3. Fear & Greed ───────────────────────────────────────────
        fg_score, fg_label = fetch_fear_greed()
        fg_risk = classify_fear_greed_risk(fg_score)
        self._state["fear_greed_value"] = fg_score
        if fg_risk == "MEDIUM":
            risk_votes.append("MEDIUM")
            reasons.append(f"Fear & Greed elevated: {fg_score} ({fg_label})")
        else:
            reasons.append(f"Fear & Greed: {fg_score} ({fg_label})")

        # ── 4. Session quality ────────────────────────────────────────
        # Research mode: LOW sessions add only a small penalty, not MEDIUM
        if session_quality == "SKIP":
            risk_votes.append("MEDIUM")
            reasons.append(f"Low quality session: {session}")
        elif session_quality in ("LOW", "MEDIUM"):
            # Research mode: do not escalate to MEDIUM just for session
            reasons.append(f"Session: {session} ({session_quality}) — continuing in research mode")
        else:
            reasons.append(f"Good session: {session} ({session_quality})")

        # ── 5. BTC dominance (optional) ───────────────────────────────
        btc_dom, dom_trend = fetch_btc_dominance()
        if btc_dom > 0:
            self._dominance_history.append(btc_dom)
            if len(self._dominance_history) > 10:
                self._dominance_history.pop(0)
            dom_trend = self._compute_dominance_trend()
            if dom_trend == "RISING_FAST":
                reasons.append(
                    f"BTC dominance rising ({btc_dom:.1f}%) — noted, not blocking"
                )
            else:
                reasons.append(f"BTC dominance: {btc_dom:.1f}% ({dom_trend})")

        # ── 6. Directional bias ───────────────────────────────────────
        directional_bias = self.get_directional_bias()

        # ── 7. News risk from upcoming calendar events ────────────────
        upcoming_events: list = []
        for year, month, day, hour, minute, name in ECONOMIC_EVENTS:
            try:
                event_dt      = datetime(year, month, day, hour, minute,
                                         tzinfo=timezone.utc)
                minutes_until = int((event_dt - now_utc).total_seconds() / 60)
                if -60 <= minutes_until <= 180:
                    upcoming_events.append({
                        "name":          name,
                        "minutes_until": minutes_until,
                    })
            except ValueError:
                continue
        upcoming_events.extend(self._state.get("economic_events", []))
        news_context = self.check_news_risk(upcoming_events)

        # ── Aggregate risk ────────────────────────────────────────────
        # Research mode: need 2+ HIGH votes or 3+ MEDIUM to block
        final_risk = self._aggregate_risk(risk_votes)
        multiplier_map = {"LOW": 1.0, "MEDIUM": 0.92, "HIGH": 0.0}
        confidence_multiplier = multiplier_map.get(final_risk, 1.0)

        if not reasons:
            reasons.append("No elevated risk signals detected")

        return self._build_result(
            risk_level=final_risk,
            session=session,
            session_quality=session_quality,
            fear_greed_score=fg_score,
            fear_greed_label=fg_label,
            fear_greed_risk=fg_risk,
            economic_event_active=event_active,
            economic_event_name=event_name,
            btc_dominance=btc_dom,
            btc_dominance_trend=dom_trend,
            is_weekend=False,
            skip_cycle=False,
            reasons=reasons,
            confidence_multiplier=confidence_multiplier,
            fear_greed_value=fg_score,
            directional_bias=directional_bias,
            news_context=news_context,
        )

    @staticmethod
    def detect_volatility_regime(btc_data: dict) -> str:
        """
        Classify current market volatility regime from BTC 1H ATR.
        HIGH_VOLATILITY: atr_pct > 1.2%
        ELEVATED_VOLATILITY: atr_pct > 0.8%
        NORMAL: otherwise
        """
        if not btc_data:
            return "NORMAL"
        tf_1h = (btc_data.get("timeframes") or {}).get("1h") or {}
        atr_pct = float(tf_1h.get("atr_pct", 0))
        if atr_pct > 1.2:
            return "HIGH_VOLATILITY"
        elif atr_pct > 0.8:
            return "ELEVATED_VOLATILITY"
        return "NORMAL"

    @staticmethod
    def resolve_cycle_bias_conflict(weekly_cycle: str, btc_bias: str) -> dict:
        """
        When weekly cycle and short-term BTC bias conflict,
        weekly cycle wins for direction.
        Short-term bias only used for entry timing.

        Prevents double penalties that paralyse signal scoring.
        """
        bear_cycle = "BEAR" in weekly_cycle.upper()
        bull_cycle = "BULL" in weekly_cycle.upper()

        short_bullish = any(x in btc_bias.upper() for x in
                            ["BULLISH", "UPTREND", "LONG"])
        short_bearish = any(x in btc_bias.upper() for x in
                            ["BEARISH", "DOWNTREND", "SHORT"])

        if bear_cycle and short_bearish:
            return {
                "resolved_bias":     "STRONG_BEAR",
                "direction_penalty": 0.0,
                "confidence_mult":   1.0,
                "note": "Cycle and bias aligned bearish",
            }

        if bull_cycle and short_bullish:
            return {
                "resolved_bias":     "STRONG_BULL",
                "direction_penalty": 0.0,
                "confidence_mult":   1.0,
                "note": "Cycle and bias aligned bullish",
            }

        if bear_cycle and short_bullish:
            return {
                "resolved_bias":     "BEAR_CYCLE_SHORT_BOUNCE",
                "direction_penalty": 0.0,
                "confidence_mult":   0.90,
                "note": "Bear cycle with short bounce — neutral, slight penalty only",
            }

        if bull_cycle and short_bearish:
            return {
                "resolved_bias":     "BULL_CYCLE_SHORT_WEAK",
                "direction_penalty": 0.0,
                "confidence_mult":   0.90,
                "note": "Bull cycle with short weakness — neutral, slight penalty only",
            }

        return {
            "resolved_bias":     "NEUTRAL",
            "direction_penalty": 0.0,
            "confidence_mult":   0.95,
            "note": "Cycle unknown or transitioning",
        }

    @staticmethod
    def detect_market_mode(btc_data: dict) -> dict:
        """
        Classify market into TRENDING, RANGING, or VOLATILE.
        Informational only — does not block trades.
        """
        if not btc_data:
            return {"mode": "UNKNOWN", "note": "No BTC data"}

        tf_4h  = (btc_data.get("timeframes") or {}).get("4h") or {}
        tf_1h  = (btc_data.get("timeframes") or {}).get("1h") or {}

        adx_4h  = float(tf_4h.get("adx", 0))
        atr_pct = float(tf_1h.get("atr_pct", 0))
        ema50   = float(tf_4h.get("ema50", 1) or 1)
        ema_sep = abs(
            float(tf_4h.get("ema21", 0)) - float(tf_4h.get("ema50", 0))
        ) / ema50

        if atr_pct > 1.5:
            return {
                "mode": "VOLATILE",
                "adx":  adx_4h,
                "atr":  atr_pct,
                "note": f"High volatility ATR={atr_pct:.2f}%",
            }

        if adx_4h >= 25 and ema_sep >= 0.008:
            return {
                "mode": "TRENDING",
                "adx":  adx_4h,
                "atr":  atr_pct,
                "note": f"Strong trend ADX={adx_4h:.1f} sep={ema_sep:.2%}",
            }

        if adx_4h < 20:
            return {
                "mode": "RANGING",
                "adx":  adx_4h,
                "atr":  atr_pct,
                "note": f"Ranging market ADX={adx_4h:.1f} — fewer signals expected",
            }

        return {
            "mode": "TRANSITIONING",
            "adx":  adx_4h,
            "atr":  atr_pct,
            "note": f"Transitioning ADX={adx_4h:.1f} — wait for confirmation",
        }

    def _compute_dominance_trend(self) -> str:
        if len(self._dominance_history) < 3:
            return "UNKNOWN"
        recent = self._dominance_history[-3:]
        change = recent[-1] - recent[0]
        if change > 1.5:
            return "RISING_FAST"
        elif change > 0.5:
            return "RISING"
        elif change < -0.5:
            return "FALLING"
        else:
            return "STABLE"

    def check_news_risk(self, events: list) -> dict:
        """
        Check upcoming high-impact economic events.
        Returns action: NO_NEW_TRADES / REDUCE_SIZE_50PCT / NONE
        """
        empty = {
            "news_risk":     False,
            "news_active":   False,
            "event_name":    None,
            "minutes_until": None,
            "action":        "NONE",
        }

        if not events:
            return empty

        for event in events:
            event_name    = str(event.get("name", "")).upper()
            minutes_until = event.get("minutes_until", 999)

            is_high_impact = any(
                kw in event_name
                for kw in self.HIGH_IMPACT_KEYWORDS
            )
            if not is_high_impact:
                continue

            if -30 <= minutes_until <= 30:
                return {
                    "news_risk":     True,
                    "news_active":   True,
                    "event_name":    event_name,
                    "minutes_until": minutes_until,
                    "action":        "NO_NEW_TRADES",
                }

            if 0 < minutes_until <= 60:
                return {
                    "news_risk":     True,
                    "news_active":   False,
                    "event_name":    event_name,
                    "minutes_until": minutes_until,
                    "action":        "REDUCE_SIZE_50PCT",
                }

        return empty

    def get_directional_bias(self) -> str:
        """
        Combine Fear & Greed with BTC weekly cycle for directional bias.
        Used as additional context for confidence scoring.
        """
        try:
            fg  = int(self._state.get("fear_greed_value", 50) or 50)
            btc = str(self._state.get("weekly_cycle", "UNKNOWN") or "UNKNOWN")

            if fg <= 20 and "BEAR" in btc:
                return "LONG_BIAS"
            if fg >= 80 and "BULL" in btc:
                return "SHORT_BIAS"
            if "BULL" in btc:
                return "LONG_PREFERRED"
            if "BEAR" in btc:
                return "SHORT_PREFERRED"
        except Exception:
            pass
        return "NEUTRAL"

    @staticmethod
    def _aggregate_risk(votes: list) -> str:
        """
        Research mode aggregate risk.
        Requires 2 HIGH votes or 3 MEDIUM votes to block trading.
        Single HIGH vote from economic calendar still blocks.
        """
        if not votes:
            return "LOW"
        high_count   = votes.count("HIGH")
        medium_count = votes.count("MEDIUM")
        # Economic calendar HIGH is a hard block
        if high_count >= 1:
            return "HIGH"
        # Need 3 medium signals to escalate in research mode
        if medium_count >= 3:
            return "HIGH"
        if medium_count >= 1:
            return "MEDIUM"
        return "LOW"

    @staticmethod
    def _build_result(
        risk_level: str,
        session: str,
        session_quality: str,
        fear_greed_score: int,
        fear_greed_label: str,
        fear_greed_risk: str,
        economic_event_active: bool,
        economic_event_name: str,
        btc_dominance: float,
        btc_dominance_trend: str,
        is_weekend: bool,
        skip_cycle: bool,
        reasons: list,
        confidence_multiplier: float = 1.0,
        fear_greed_value: int = 50,
        directional_bias: str = "NEUTRAL",
        news_context: dict = None,
        weekly_cycle: str = "UNKNOWN",
        resolved_bias: str = "NEUTRAL",
        cycle_confidence_mult: float = 1.0,
        market_mode: dict = None,
    ) -> MacroResult:
        return MacroResult(
            risk_level=risk_level,
            session=session,
            session_quality=session_quality,
            confidence_multiplier=confidence_multiplier,
            fear_greed_score=fear_greed_score,
            fear_greed_label=fear_greed_label,
            fear_greed_risk=fear_greed_risk,
            fear_greed_value=fear_greed_value,
            economic_event_active=economic_event_active,
            economic_event_name=economic_event_name,
            btc_dominance=btc_dominance,
            btc_dominance_trend=btc_dominance_trend,
            is_weekend=is_weekend,
            skip_cycle=skip_cycle,
            reasons=reasons,
            directional_bias=directional_bias,
            news_context=news_context if news_context is not None else {},
            weekly_cycle=weekly_cycle,
            resolved_bias=resolved_bias,
            cycle_confidence_mult=cycle_confidence_mult,
            market_mode=market_mode if market_mode is not None else {},
        )


# ── Session utility (imported by claude_analyst.py) ───────────────────

def get_session_info(now_utc=None):
    """
    Return session info dict for use by other modules.
    Returns: {"session": str, "quality": str, "use_opus": bool}
    """
    if now_utc is None:
        now_utc = datetime.now(timezone.utc)
    session, quality, use_opus = detect_session(now_utc)
    return {
        "session": session,
        "quality": quality,
        "use_opus": use_opus,
    }


# ── Standalone test ───────────────────────────────────────────────────

if __name__ == "__main__":
    import json

    analyst = MacroAnalyst()
    result  = analyst.assess()

    print("\n=== MACRO ANALYST TEST ===")
    print(json.dumps(result, indent=2, default=str))
    print(f"\nRisk Level : {result['risk_level']}")
    print(f"Session    : {result['session']} ({result['session_quality']})")
    print(f"Skip Cycle : {result['skip_cycle']}")
    print(f"Multiplier : {result['confidence_multiplier']}")
    print("\nReasons:")
    for r in result["reasons"]:
        print(f"  - {r}")