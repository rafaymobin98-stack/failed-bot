"""
data_collector.py — Fetches OHLCV data and computes all technical indicators.

Fetches live data from MEXC perpetual futures via ccxt.
Computes indicators across 5 timeframes: 5m, 1H, 4H, Daily, Weekly.
Weekly timeframe added for bull/bear cycle detection.
Computes BTC correlation context for altcoin filtering.
Detects trending vs ranging markets and breakout conditions.
Detects candlestick patterns: engulfing, pin bar, inside bar,
exhaustion, marubozu, doji, wick rejection at key levels.

Dynamic symbol fetching: when SYMBOLS=AUTO in .env, fetches all
qualifying MEXC perpetual futures pairs sorted by 24h volume.
"""

import os
import time
import warnings
from typing import TypedDict

import ccxt
import numpy as np
import pandas as pd

warnings.filterwarnings("ignore", category=FutureWarning)

try:
    import ta
    from ta.trend import EMAIndicator, MACD, ADXIndicator
    from ta.momentum import RSIIndicator, StochRSIIndicator
    from ta.volatility import BollingerBands, AverageTrueRange
    from ta.volume import VolumeWeightedAveragePrice
except ImportError as e:
    raise ImportError(
        "The 'ta' library is required. Install with: pip install ta\n"
        "Do NOT install pandas-ta — incompatible with Python 3.14."
    ) from e


# ── Types ─────────────────────────────────────────────────────────────

class IndicatorSet(TypedDict):
    timeframe: str
    candle_count: int
    open: float
    high: float
    low: float
    close: float
    volume: float
    ema9: float
    ema21: float
    ema50: float
    ema200: float
    ema_trend: str
    macd_line: float
    macd_signal: float
    macd_histogram: float
    macd_label: str
    rsi: float
    rsi_label: str
    stoch_rsi_k: float
    stoch_rsi_d: float
    bb_upper: float
    bb_mid: float
    bb_lower: float
    bb_width_pct: float
    bb_position_pct: float
    atr: float
    atr_pct: float
    adx: float
    adx_pos: float
    adx_neg: float
    adx_trend_strength: str
    adx_pressure: str
    vwap: float
    vwap_position: str
    vwap_distance_pct: float
    volume_current: float
    volume_avg_20: float
    volume_relative: float
    volume_trend: str
    market_structure: str
    last_swing_high: float
    last_swing_low: float
    swing_highs: list
    swing_lows: list
    rsi_divergence: str
    rsi_divergence_strength: str
    resistance_levels: list
    support_levels: list
    is_ranging: bool
    range_high: float
    range_low: float
    range_position_pct: float
    range_zone: str
    breakout_detected: bool
    breakout_direction: str
    liquidity_above: float
    liquidity_below: float
    round_numbers_near: list
    patterns: dict
    wick_rejection: dict
    retest: dict
    failed_breakout: dict


class SymbolData(TypedDict):
    symbol: str
    timestamp: str
    current_price: float
    timeframes: dict
    funding_rate: float
    funding_risk: str
    order_book_bid_ask_ratio: float
    order_book_bias: str
    open_interest: float
    btc_bias: str
    btc_rsi_1h: float
    btc_rsi_4h: float
    weekly_cycle: str
    weekly_ema50: float
    is_worth_analyzing: bool
    skip_reason: str
    tier: str
    volume_spike: bool


# ── Exchange factory ──────────────────────────────────────────────────

def build_exchange() -> ccxt.mexc:
    """Build and return configured MEXC ccxt exchange instance."""
    return ccxt.mexc({
        "apiKey":  os.getenv("MEXC_API_KEY", ""),
        "secret":  os.getenv("MEXC_SECRET_KEY", ""),
        "options": {"defaultType": "swap"},
        "enableRateLimit": True,
    })


# ── Dynamic symbol fetcher ────────────────────────────────────────────

def classify_tier(symbol: str, volume_24h: float) -> str:
    """
    Classify trading pair into tier based on symbol and 24h volume.

    Tier 1 Large Cap:  BTC, ETH — most predictable, institutional
    Tier 2 Mid Cap:    Major alts with >$50M daily volume
    Tier 3 Small Cap:  Everything else — high volatility, wide wicks

    Returns: "LARGE" / "MID" / "SMALL"
    """
    large_cap_symbols = {
        "BTC/USDT:USDT",
        "ETH/USDT:USDT",
    }

    mid_cap_symbols = {
        "SOL/USDT:USDT",
        "XRP/USDT:USDT",
        "BNB/USDT:USDT",
        "DOGE/USDT:USDT",
        "ADA/USDT:USDT",
        "AVAX/USDT:USDT",
        "LINK/USDT:USDT",
        "LTC/USDT:USDT",
        "BCH/USDT:USDT",
        "DOT/USDT:USDT",
        "NEAR/USDT:USDT",
        "ATOM/USDT:USDT",
        "UNI/USDT:USDT",
        "XLM/USDT:USDT",
        "AAVE/USDT:USDT",
    }

    if symbol in large_cap_symbols:
        return "LARGE"

    if symbol in mid_cap_symbols:
        return "MID"

    if volume_24h >= 50_000_000:
        return "MID"

    return "SMALL"


def fetch_all_symbols(exchange: ccxt.mexc) -> list:
    """
    Dynamically fetch all qualifying MEXC perpetual futures pairs.

    Filters by:
      - Minimum 24h volume (MIN_VOLUME_24H from .env)
      - Active markets only
      - Not in blacklist

    Sorts by 24h volume descending so highest liquidity
    pairs are assessed first each cycle.

    Returns list of symbol strings capped at MAX_SYMBOLS.
    """
    min_volume    = float(os.getenv("MIN_VOLUME_24H", "5000000"))
    max_symbols   = int(os.getenv("MAX_SYMBOLS", "50"))
    blacklist_raw = os.getenv(
        "SYMBOL_BLACKLIST",
        "LUNA/USDT:USDT,UST/USDT:USDT,LUNC/USDT:USDT"
    )
    blacklist = [s.strip() for s in blacklist_raw.split(",") if s.strip()]

    try:
        markets = exchange.load_markets()
        tickers = exchange.fetch_tickers()

        qualifying   = []
        oi_min       = float(os.getenv("MIN_OPEN_INTEREST",   "0"))
        min_change   = float(os.getenv("MIN_DAILY_CHANGE_PCT", "0.8"))
        count_vol_ok = 0

        for symbol, market in markets.items():
            if not market.get("swap"):
                continue
            if not market.get("active"):
                continue
            if symbol in blacklist:
                continue
            if not symbol.endswith(":USDT"):
                continue

            ticker      = tickers.get(symbol, {})
            volume_usdt = float(ticker.get("quoteVolume") or 0)

            if volume_usdt < min_volume:
                continue

            count_vol_ok += 1

            # Open interest filter — requires real market participation
            oi_usd = 0.0
            try:
                oi_data      = exchange.fetch_open_interest(symbol)
                oi_val       = float(oi_data.get("openInterestAmount", 0) or 0)
                ticker_price = float(ticker.get("last", 1) or 1)
                oi_usd       = oi_val * ticker_price
                if oi_usd < oi_min:
                    continue
            except Exception:
                pass  # OI fetch failed — skip filter for this pair

            # Minimum daily volatility — pair must be moving
            price_change_pct = abs(float(ticker.get("percentage", 0) or 0))
            if price_change_pct < min_change:
                continue

            tier = classify_tier(symbol, volume_usdt)

            volume_spike = False
            try:
                if oi_usd > 0:
                    vol_to_oi_ratio = volume_usdt / oi_usd
                    volume_spike    = vol_to_oi_ratio > 10
            except Exception:
                pass

            qualifying.append((symbol, volume_usdt, tier, volume_spike))

        qualifying.sort(key=lambda x: x[1], reverse=True)
        print(f"  Volume filter: {count_vol_ok} passed — after all filters: {len(qualifying)} pairs")
        symbols   = [s[0] for s in qualifying[:max_symbols]]
        tier_map  = {s[0]: s[2] for s in qualifying[:max_symbols]}
        spike_map = {s[0]: s[3] for s in qualifying[:max_symbols]}

        btc = "BTC/USDT:USDT"
        if btc in symbols:
            symbols.remove(btc)
        tier_map[btc] = "LARGE"

        spike_symbols  = [s for s in symbols if spike_map.get(s)]
        normal_symbols = [s for s in symbols if not spike_map.get(s)]
        symbols = [btc] + spike_symbols + normal_symbols

        return symbols, tier_map, spike_map

    except Exception as exc:
        print(f"  Dynamic symbol fetch failed: {exc}")
        print("  Falling back to default symbol list")
        fallback = [
            "BTC/USDT:USDT", "ETH/USDT:USDT", "SOL/USDT:USDT",
            "XRP/USDT:USDT", "DOGE/USDT:USDT", "AVAX/USDT:USDT",
            "LINK/USDT:USDT", "ADA/USDT:USDT", "LTC/USDT:USDT",
            "NEAR/USDT:USDT",
        ]
        return fallback, {s: classify_tier(s, 0) for s in fallback}, {}


# ── OHLCV fetcher ─────────────────────────────────────────────────────

def fetch_ohlcv(
    exchange:  ccxt.mexc,
    symbol:    str,
    timeframe: str,
    limit:     int,
    retries:   int = 3,
) -> pd.DataFrame | None:
    """
    Fetch OHLCV candles from MEXC and return as DataFrame.
    Returns None if fetch fails after all retries.
    """
    for attempt in range(retries):
        try:
            raw = exchange.fetch_ohlcv(
                symbol, timeframe=timeframe, limit=limit
            )
            if not raw or len(raw) < 20:
                return None

            df = pd.DataFrame(
                raw,
                columns=["timestamp", "open", "high", "low", "close", "volume"],
            )
            df["timestamp"] = pd.to_datetime(
                df["timestamp"], unit="ms", utc=True
            )
            for col in ("open", "high", "low", "close", "volume"):
                df[col] = pd.to_numeric(df[col], errors="coerce")
            df.dropna(inplace=True)
            df.reset_index(drop=True, inplace=True)
            return df

        except ccxt.NetworkError:
            if attempt < retries - 1:
                time.sleep(2 ** attempt)
        except ccxt.ExchangeError:
            return None
        except Exception:
            if attempt < retries - 1:
                time.sleep(1)
    return None


# ── Indicator helpers ─────────────────────────────────────────────────

def _safe_float(series: pd.Series, idx: int = -1) -> float:
    """Safely extract float from pandas Series."""
    try:
        val = series.iloc[idx]
        return 0.0 if pd.isna(val) else float(val)
    except Exception:
        return 0.0


def compute_ema_trend(
    close:  float,
    ema9:   float,
    ema21:  float,
    ema50:  float,
    ema200: float,
) -> str:
    """Classify EMA trend."""
    if ema9 == 0 or ema21 == 0 or ema50 == 0:
        if ema21 > 0 and ema50 > 0:
            if close > ema21 and close > ema50:
                return "WEAK_UPTREND"
            elif close < ema21 and close < ema50:
                return "WEAK_DOWNTREND"
        return "RANGING"

    if ema9 > ema21 > ema50 and ema200 > 0 and ema50 > ema200:
        return "STRONG_UPTREND"
    elif ema9 > ema21 > ema50:
        return "UPTREND"
    elif close > ema21 and close > ema50:
        return "WEAK_UPTREND"
    elif close > ema50 and close < ema21:
        return "RANGING_BULLISH"
    elif ema9 < ema21 < ema50 and ema200 > 0 and ema50 < ema200:
        return "STRONG_DOWNTREND"
    elif ema9 < ema21 < ema50:
        return "DOWNTREND"
    elif close < ema21 and close < ema50:
        return "WEAK_DOWNTREND"
    elif close < ema50 and close > ema21:
        return "RANGING_BEARISH"
    else:
        return "RANGING_BULLISH" if close > ema21 else "RANGING_BEARISH"


def compute_macd_label(histogram: float, prev_histogram: float) -> str:
    """Classify MACD histogram into directional label."""
    if histogram > 0 and prev_histogram <= 0:
        return "BULLISH_CROSS"
    elif histogram < 0 and prev_histogram >= 0:
        return "BEARISH_CROSS"
    elif histogram > 0 and histogram > prev_histogram:
        return "BULLISH_MOMENTUM"
    elif histogram < 0 and histogram < prev_histogram:
        return "BEARISH_MOMENTUM"
    elif histogram > 0:
        return "BULLISH_WEAKENING"
    elif histogram < 0:
        return "BEARISH_WEAKENING"
    return "NEUTRAL"


def compute_adx_strength(adx_val: float) -> str:
    """Classify ADX into trend strength label."""
    if adx_val < 15:   return "VERY_WEAK"
    elif adx_val < 20: return "WEAK"
    elif adx_val < 25: return "MODERATE"
    elif adx_val < 40: return "STRONG"
    else:              return "VERY_STRONG"


def compute_swing_points(df: pd.DataFrame, window: int = 5) -> tuple:
    """Identify swing highs and lows using rolling window."""
    swing_highs = []
    swing_lows  = []
    half = window // 2

    for i in range(half, len(df) - half):
        w_high = df["high"].iloc[i - half : i + half + 1]
        w_low  = df["low"].iloc[i - half : i + half + 1]
        if df["high"].iloc[i] == w_high.max():
            swing_highs.append(float(df["high"].iloc[i]))
        if df["low"].iloc[i] == w_low.min():
            swing_lows.append(float(df["low"].iloc[i]))

    return swing_highs, swing_lows


def compute_market_structure(
    swing_highs: list,
    swing_lows:  list,
) -> str:
    """Classify market structure from swing points."""
    if len(swing_highs) < 2 or len(swing_lows) < 2:
        return "INSUFFICIENT"

    rh = swing_highs[-3:]
    rl = swing_lows[-3:]

    hh = rh[-1] > rh[0]
    hl = rl[-1] > rl[0]
    lh = rh[-1] < rh[0]
    ll = rl[-1] < rl[0]

    if hh and hl:   return "BULLISH"
    elif lh and ll: return "BEARISH"
    elif lh and hl: return "CONSOLIDATING"
    elif hh and ll: return "MIXED_VOLATILE"
    return "RANGING"


def compute_rsi_divergence(
    df:         pd.DataFrame,
    rsi_series: pd.Series,
    lookback:   int = 20,
) -> tuple:
    """Detect RSI divergence over last lookback candles."""
    if len(df) < lookback or len(rsi_series) < lookback:
        return "NONE", "NONE"

    price_slice   = df["close"].iloc[-lookback:]
    rsi_slice     = rsi_series.iloc[-lookback:]
    current_price = float(price_slice.iloc[-1])
    current_rsi   = _safe_float(rsi_slice, -1)
    price_low     = float(price_slice.min())
    price_high    = float(price_slice.max())
    rsi_low       = float(rsi_slice.min())
    rsi_high      = float(rsi_slice.max())

    if (current_price <= price_low * 1.005 and
            current_rsi < 45 and
            current_rsi > rsi_low * 1.05):
        strength = "STRONG" if current_rsi < 35 else "MODERATE"
        return "BULLISH_DIVERGENCE", strength

    if (current_price >= price_high * 0.995 and
            current_rsi > 55 and
            current_rsi < rsi_high * 0.95):
        strength = "STRONG" if current_rsi > 65 else "MODERATE"
        return "BEARISH_DIVERGENCE", strength

    return "NONE", "NONE"


def compute_support_resistance(
    df:            pd.DataFrame,
    swing_highs:   list,
    swing_lows:    list,
    current_price: float,
    cluster_pct:   float = 0.002,
) -> tuple:
    """Compute S/R levels from swing points."""
    all_levels = swing_highs + swing_lows
    clustered: list = []
    used = set()

    for i, level in enumerate(sorted(all_levels)):
        if i in used:
            continue
        cluster = [level]
        for j in range(i + 1, len(all_levels)):
            if j not in used and abs(sorted(all_levels)[j] - level) / level <= cluster_pct:
                cluster.append(sorted(all_levels)[j])
                used.add(j)
        clustered.append(float(np.mean(cluster)))
        used.add(i)

    resistance = sorted(
        [l for l in clustered if l > current_price * 1.001]
    )[:3]
    support = sorted(
        [l for l in clustered if l < current_price * 0.999],
        reverse=True,
    )[:3]

    return resistance, support


def compute_liquidity_zones(
    df:            pd.DataFrame,
    current_price: float,
    lookback:      int = 50,
    scan_pct:      float = 0.01,
) -> tuple:
    """Identify round numbers and equal high/low liquidity zones."""
    round_numbers: list = []

    magnitude  = 10 ** (len(str(int(current_price))) - 2)
    low_bound  = current_price * (1 - scan_pct)
    high_bound = current_price * (1 + scan_pct)

    candidate = (int(low_bound / magnitude) - 1) * magnitude
    while candidate <= high_bound * 1.01:
        candidate += magnitude
        if low_bound <= candidate <= high_bound:
            round_numbers.append(round(float(candidate), 8))

    recent    = df.tail(lookback)
    tolerance = current_price * 0.002
    highs     = recent["high"].values
    lows      = recent["low"].values

    eq_highs = [float(h) for h in highs
                if sum(1 for h2 in highs if abs(h2 - h) <= tolerance) >= 2]
    eq_lows  = [float(lo) for lo in lows
                if sum(1 for l2 in lows if abs(l2 - lo) <= tolerance) >= 2]

    all_zones = list(set(round_numbers + eq_highs + eq_lows))
    above = sorted([z for z in all_zones if z > current_price])
    below = sorted([z for z in all_zones if z < current_price], reverse=True)

    return (
        above[0] if above else current_price * 1.005,
        below[0] if below else current_price * 0.995,
        round_numbers,
    )


def detect_range(
    df:            pd.DataFrame,
    adx_1h:        float,
    adx_4h:        float,
    swing_highs:   list,
    swing_lows:    list,
    current_price: float,
    min_range_pct: float = 0.008,
) -> tuple:
    """Detect tradeable range when ADX < 20 on both timeframes."""
    is_ranging = adx_1h < 20 and adx_4h < 20

    if not is_ranging or len(swing_highs) < 2 or len(swing_lows) < 2:
        return False, 0.0, 0.0, 50.0, "MIDDLE"

    range_high = max(swing_highs[-5:] if len(swing_highs) >= 5 else swing_highs)
    range_low  = min(swing_lows[-5:]  if len(swing_lows)  >= 5 else swing_lows)
    range_size = range_high - range_low

    if range_size / current_price < min_range_pct:
        return False, range_high, range_low, 50.0, "MIDDLE"

    pos_pct = ((current_price - range_low) / range_size) * 100
    zone    = (
        "NEAR_TOP"    if pos_pct >= 75 else
        "NEAR_BOTTOM" if pos_pct <= 25 else
        "MIDDLE"
    )
    return True, range_high, range_low, pos_pct, zone


def detect_breakout(
    df:              pd.DataFrame,
    ema21:           float,
    macd_label:      str,
    volume_relative: float,
) -> tuple:
    """Detect breakout: volume spike + EMA21 break + MACD confirm."""
    if len(df) < 3:
        return False, "NONE"

    current = float(df["close"].iloc[-1])
    prev    = float(df["close"].iloc[-2])

    if (volume_relative >= 1.5 and
            prev < ema21 and current > ema21 and
            macd_label in ("BULLISH_CROSS", "BULLISH_MOMENTUM")):
        return True, "BULLISH"

    if (volume_relative >= 1.5 and
            prev > ema21 and current < ema21 and
            macd_label in ("BEARISH_CROSS", "BEARISH_MOMENTUM")):
        return True, "BEARISH"

    return False, "NONE"


# ── Candlestick pattern detection ─────────────────────────────────────

def detect_patterns(df: pd.DataFrame) -> dict:
    """
    Detect candlestick patterns from OHLCV DataFrame.
    Uses last 5 candles for pattern detection.
    Returns dict of detected patterns with strength ratings.
    """
    if df is None or len(df) < 5:
        return {}

    patterns = {}

    # Extract raw values from last 5 rows
    rows = df.iloc[-5:].reset_index(drop=True)

    def row_vals(i):
        return (
            float(rows["open"].iloc[i]),
            float(rows["high"].iloc[i]),
            float(rows["low"].iloc[i]),
            float(rows["close"].iloc[i]),
            float(rows["volume"].iloc[i]),
        )

    o,  h,  l,  c,  v  = row_vals(4)  # current (last)
    o1, h1, l1, c1, v1 = row_vals(3)  # previous
    o2, h2, l2, c2, v2 = row_vals(2)  # two back
    o3, h3, l3, c3, v3 = row_vals(1)
    o4, h4, l4, c4, v4 = row_vals(0)

    avg_vol = (v + v1 + v2 + v3 + v4) / 5
    vol_ratio = v / avg_vol if avg_vol > 0 else 1.0

    # Current candle measurements
    body        = abs(c - o)
    total_range = h - l if h != l else 0.0001
    upper_wick  = h - max(o, c)
    lower_wick  = min(o, c) - l
    is_bullish  = c > o
    is_bearish  = c < o

    # Previous candle measurements
    body1       = abs(c1 - o1)
    total_range1 = h1 - l1 if h1 != l1 else 0.0001
    is_bullish1 = c1 > o1
    is_bearish1 = c1 < o1

    # ── Pattern 1: Engulfing ──────────────────────────────────────────
    if body > 0 and body1 > 0:
        if (is_bearish1 and is_bullish and
                c > o1 and o < c1 and body > body1):
            strength = "STRONG" if vol_ratio > 1.3 else "MODERATE"
            patterns["bullish_engulfing"] = {
                "type": "BULLISH", "strength": strength,
                "signal": "LONG", "vol_ratio": round(vol_ratio, 2),
            }

        if (is_bullish1 and is_bearish and
                c < o1 and o > c1 and body > body1):
            strength = "STRONG" if vol_ratio > 1.3 else "MODERATE"
            patterns["bearish_engulfing"] = {
                "type": "BEARISH", "strength": strength,
                "signal": "SHORT", "vol_ratio": round(vol_ratio, 2),
            }

    # ── Pattern 2: Pin bar ────────────────────────────────────────────
    if body > 0 and total_range > 0:
        uw_ratio = upper_wick / body if body > 0 else 0
        lw_ratio = lower_wick / body if body > 0 else 0
        body_pos = (min(o, c) - l) / total_range

        if lw_ratio >= 2.0 and uw_ratio < 0.5 and body_pos >= 0.5:
            strength = "STRONG" if lw_ratio >= 3.0 else "MODERATE"
            patterns["bullish_pin_bar"] = {
                "type": "BULLISH", "strength": strength,
                "signal": "LONG", "wick_ratio": round(lw_ratio, 2),
            }

        if uw_ratio >= 2.0 and lw_ratio < 0.5 and body_pos <= 0.5:
            strength = "STRONG" if uw_ratio >= 3.0 else "MODERATE"
            patterns["bearish_pin_bar"] = {
                "type": "BEARISH", "strength": strength,
                "signal": "SHORT", "wick_ratio": round(uw_ratio, 2),
            }

    # ── Pattern 3: Inside bar ─────────────────────────────────────────
    if h < h1 and l > l1:
        patterns["inside_bar"] = {
            "type": "NEUTRAL", "strength": "MODERATE",
            "signal": "BREAKOUT_PENDING",
            "parent_range": round(total_range1, 8),
        }

    # ── Pattern 4: Momentum exhaustion ───────────────────────────────
    bodies = [
        abs(float(rows["close"].iloc[i]) - float(rows["open"].iloc[i]))
        for i in range(5)
    ]

    all_up = all(
        float(rows["close"].iloc[i]) > float(rows["open"].iloc[i])
        for i in range(1, 5)
    )
    all_down = all(
        float(rows["close"].iloc[i]) < float(rows["open"].iloc[i])
        for i in range(1, 5)
    )

    if all_up and bodies[4] < bodies[3] < bodies[2] < bodies[1]:
        patterns["bullish_exhaustion"] = {
            "type": "BEARISH", "strength": "MODERATE",
            "signal": "REVERSAL_WARNING",
            "note": "4 bullish candles with shrinking bodies",
        }

    if all_down and bodies[4] < bodies[3] < bodies[2] < bodies[1]:
        patterns["bearish_exhaustion"] = {
            "type": "BULLISH", "strength": "MODERATE",
            "signal": "REVERSAL_WARNING",
            "note": "4 bearish candles with shrinking bodies",
        }

    # ── Pattern 5: Marubozu ───────────────────────────────────────────
    if total_range > 0:
        body_fill = body / total_range
        wick_fill = (upper_wick + lower_wick) / total_range
        if body_fill >= 0.85 and wick_fill <= 0.15:
            patterns["marubozu"] = {
                "type": "BULLISH" if is_bullish else "BEARISH",
                "strength": "STRONG",
                "signal": "LONG" if is_bullish else "SHORT",
                "body_fill": round(body_fill, 2),
                "note": "No wick — pure momentum candle",
            }

    # ── Pattern 6: Doji ──────────────────────────────────────────────
    if total_range > 0:
        if abs(c - o) <= total_range * 0.05:
            patterns["doji"] = {
                "type": "NEUTRAL", "strength": "MODERATE",
                "signal": "INDECISION",
                "note": "Open and close nearly equal",
            }

    return patterns


def detect_wick_rejection(
    df:                pd.DataFrame,
    support_levels:    list,
    resistance_levels: list,
    threshold_pct:     float = 0.003,
) -> dict:
    """
    Detect if current candle has a wick rejection at a key level.
    threshold_pct: how close wick must come to level (default 0.3%)
    """
    if df is None or len(df) < 1:
        return {}

    result = {}
    row    = df.iloc[-1]

    o     = float(row["open"])
    h     = float(row["high"])
    l     = float(row["low"])
    c     = float(row["close"])

    body       = abs(c - o)
    upper_wick = h - max(o, c)
    lower_wick = min(o, c) - l

    for level in (resistance_levels or []):
        if level <= 0:
            continue
        if (abs(h - level) / level <= threshold_pct and
                upper_wick > body * 1.5 and c < level):
            strength = "STRONG" if upper_wick > body * 2.5 else "MODERATE"
            result["resistance_rejection"] = {
                "type": "BEARISH", "strength": strength,
                "signal": "SHORT", "level": round(level, 8),
                "wick_size": round(upper_wick, 8),
            }
            break

    for level in (support_levels or []):
        if level <= 0:
            continue
        if (abs(l - level) / level <= threshold_pct and
                lower_wick > body * 1.5 and c > level):
            strength = "STRONG" if lower_wick > body * 2.5 else "MODERATE"
            result["support_rejection"] = {
                "type": "BULLISH", "strength": strength,
                "signal": "LONG", "level": round(level, 8),
                "wick_size": round(lower_wick, 8),
            }
            break

    return result


# ── Retest and failed breakout detection ─────────────────────────────

def detect_retest(
    df:                pd.DataFrame,
    support_levels:    list,
    resistance_levels: list,
    current_price:     float,
    atr:               float,
    lookback:          int   = 50,
    threshold_pct:     float = 0.008,
) -> dict:
    """
    Detect price retesting a broken level from the other side.

    Retest LONG: broken resistance now acting as support.
    Retest SHORT: broken support now acting as resistance.
    """
    if df is None or len(df) < lookback or atr <= 0:
        return {}

    result  = {}
    recent  = df.tail(lookback)
    tol_pct = 0.003

    # Retest LONG: current price just above a support level that was previously
    # hit from below (as resistance) — wick touched it but close was below
    for level in (support_levels or []):
        if level <= 0:
            continue
        if not (level < current_price <= level * (1 + threshold_pct)):
            continue
        near_highs = recent[
            (recent["high"] >= level * (1 - tol_pct)) &
            (recent["high"] <= level * (1 + tol_pct)) &
            (recent["close"] < level)
        ]
        if len(near_highs) >= 1:
            strength = "STRONG" if len(near_highs) >= 2 else "MODERATE"
            result["retest_long"] = {
                "type":    "BULLISH",
                "strength": strength,
                "signal":  "LONG",
                "level":   round(level, 8),
                "touches": len(near_highs),
                "note":    "Former resistance now acting as support",
            }
            break

    # Retest SHORT: current price just below a resistance level that was
    # previously hit from above (as support) — wick touched it but close was above
    for level in (resistance_levels or []):
        if level <= 0:
            continue
        if not (level * (1 - threshold_pct) <= current_price < level):
            continue
        near_lows = recent[
            (recent["low"] >= level * (1 - tol_pct)) &
            (recent["low"] <= level * (1 + tol_pct)) &
            (recent["close"] > level)
        ]
        if len(near_lows) >= 1:
            strength = "STRONG" if len(near_lows) >= 2 else "MODERATE"
            result["retest_short"] = {
                "type":    "BEARISH",
                "strength": strength,
                "signal":  "SHORT",
                "level":   round(level, 8),
                "touches": len(near_lows),
                "note":    "Former support now acting as resistance",
            }
            break

    return result


def detect_failed_breakout(
    df:                pd.DataFrame,
    support_levels:    list,
    resistance_levels: list,
    current_price:     float,
    atr:               float,
    lookback:          int   = 10,
    threshold_pct:     float = 0.005,
) -> dict:
    """
    Detect failed breakout (bull trap / bear trap).

    Failed bullish breakout → SHORT: recent candle wick above resistance,
    close back below — bull trap, trapped longs fuel the reversal.

    Failed bearish breakout → LONG: recent candle wick below support,
    close back above — bear trap, trapped shorts fuel the reversal.
    """
    if df is None or len(df) < lookback or atr <= 0:
        return {}

    result = {}
    recent = df.tail(lookback).reset_index(drop=True)
    n      = len(recent)
    check  = range(max(0, n - 3), n)

    # Failed bullish breakout → SHORT signal (bull trap)
    for level in (resistance_levels or []):
        if level <= 0:
            continue
        for i in check:
            h = float(recent["high"].iloc[i])
            c = float(recent["close"].iloc[i])
            if h > level * (1 + threshold_pct) and c < level:
                penetration = (h - level) / level * 100
                close_below = (level - c) / level * 100
                if close_below > 0.1:
                    strength = (
                        "STRONG"
                        if penetration > 0.3 and close_below > 0.3
                        else "MODERATE"
                    )
                    result["failed_breakout_short"] = {
                        "type":        "BEARISH",
                        "strength":    strength,
                        "signal":      "SHORT",
                        "level":       round(level, 8),
                        "high_reached": round(h, 8),
                        "note":        "Bull trap — breakout above resistance failed",
                    }
                    break
        if "failed_breakout_short" in result:
            break

    # Failed bearish breakout → LONG signal (bear trap)
    for level in (support_levels or []):
        if level <= 0:
            continue
        for i in check:
            lo = float(recent["low"].iloc[i])
            c  = float(recent["close"].iloc[i])
            if lo < level * (1 - threshold_pct) and c > level:
                penetration = (level - lo) / level * 100
                close_above = (c - level) / level * 100
                if close_above > 0.1:
                    strength = (
                        "STRONG"
                        if penetration > 0.3 and close_above > 0.3
                        else "MODERATE"
                    )
                    result["failed_breakout_long"] = {
                        "type":       "BULLISH",
                        "strength":   strength,
                        "signal":     "LONG",
                        "level":      round(level, 8),
                        "low_reached": round(lo, 8),
                        "note":       "Bear trap — breakdown below support failed",
                    }
                    break
        if "failed_breakout_long" in result:
            break

    return result


# ── Weekly cycle detector ─────────────────────────────────────────────

def compute_weekly_cycle(df_weekly: pd.DataFrame) -> tuple:
    """
    Detect bull or bear market cycle from weekly timeframe.
    Returns: (cycle_label, weekly_ema50)
    """
    if df_weekly is None or len(df_weekly) < 50:
        return "UNKNOWN", 0.0

    try:
        close     = df_weekly["close"]
        ema50_s   = EMAIndicator(close, window=50).ema_indicator()
        ema50_val = _safe_float(ema50_s)
        current   = float(close.iloc[-1])

        if ema50_val <= 0:
            return "UNKNOWN", 0.0

        distance_pct  = (current - ema50_val) / ema50_val * 100
        recent_closes = close.iloc[-4:].values
        above_count   = sum(1 for c in recent_closes if c > ema50_val)

        if above_count >= 3 and distance_pct > -2:
            cycle = "BULL_CYCLE"
        elif above_count <= 1 and distance_pct < 2:
            cycle = "BEAR_CYCLE"
        else:
            cycle = "TRANSITION"

        return cycle, round(ema50_val, 8)

    except Exception:
        return "UNKNOWN", 0.0


# ── Full indicator computation ────────────────────────────────────────

def compute_indicators(
    df:                pd.DataFrame,
    timeframe:         str,
    adx_from_other_tf: float = 0.0,
) -> IndicatorSet:
    """
    Compute complete indicator set for a single timeframe DataFrame.
    Now includes candlestick patterns and wick rejection detection.
    """
    close  = df["close"]
    high   = df["high"]
    low    = df["low"]
    volume = df["volume"]
    price  = float(close.iloc[-1])

    # ── EMAs ──────────────────────────────────────────────────────────
    ema9   = _safe_float(EMAIndicator(close, window=9).ema_indicator())
    ema21  = _safe_float(EMAIndicator(close, window=21).ema_indicator())
    ema50  = _safe_float(EMAIndicator(close, window=50).ema_indicator())
    ema200 = _safe_float(EMAIndicator(close, window=200).ema_indicator())
    ema_trend = compute_ema_trend(price, ema9, ema21, ema50, ema200)

    # ── MACD ──────────────────────────────────────────────────────────
    macd_obj   = MACD(close, window_slow=26, window_fast=12, window_sign=9)
    macd_hist  = macd_obj.macd_diff()
    macd_line  = _safe_float(macd_obj.macd())
    macd_sig   = _safe_float(macd_obj.macd_signal())
    macd_h     = _safe_float(macd_hist)
    macd_ph    = _safe_float(macd_hist, -2)
    macd_label = compute_macd_label(macd_h, macd_ph)

    # ── RSI ───────────────────────────────────────────────────────────
    rsi_s     = RSIIndicator(close, window=14).rsi()
    rsi_val   = _safe_float(rsi_s)
    rsi_label = (
        "OVERBOUGHT" if rsi_val >= 70 else
        "BULLISH"    if rsi_val >= 60 else
        "OVERSOLD"   if rsi_val <= 30 else
        "BEARISH"    if rsi_val <= 40 else
        "NEUTRAL"
    )

    # ── Stochastic RSI ────────────────────────────────────────────────
    try:
        sr  = StochRSIIndicator(close, window=14, smooth1=3, smooth2=3)
        stk = _safe_float(sr.stochrsi_k()) * 100
        std = _safe_float(sr.stochrsi_d()) * 100
    except Exception:
        stk = std = 50.0

    # ── Bollinger Bands ───────────────────────────────────────────────
    bb     = BollingerBands(close, window=20, window_dev=2)
    bb_up  = _safe_float(bb.bollinger_hband())
    bb_mid = _safe_float(bb.bollinger_mavg())
    bb_lo  = _safe_float(bb.bollinger_lband())
    bb_wid = ((bb_up - bb_lo) / bb_mid * 100) if bb_mid > 0 else 0.0
    bb_pos = (
        ((price - bb_lo) / (bb_up - bb_lo) * 100)
        if (bb_up - bb_lo) > 0 else 50.0
    )

    # ── ATR ───────────────────────────────────────────────────────────
    atr_val = _safe_float(
        AverageTrueRange(high, low, close, window=14).average_true_range()
    )
    atr_pct = (atr_val / price * 100) if price > 0 else 0.0

    # ── ADX ───────────────────────────────────────────────────────────
    try:
        adx_obj = ADXIndicator(high, low, close, window=14)
        adx_val = _safe_float(adx_obj.adx())
        adx_pos = _safe_float(adx_obj.adx_pos())
        adx_neg = _safe_float(adx_obj.adx_neg())
    except Exception:
        adx_val = adx_pos = adx_neg = 0.0

    adx_strength = compute_adx_strength(adx_val)
    adx_pressure = (
        "BULLISH" if adx_pos > adx_neg else
        "BEARISH" if adx_neg > adx_pos else
        "NEUTRAL"
    )

    # ── VWAP ──────────────────────────────────────────────────────────
    try:
        vwap_val = _safe_float(
            VolumeWeightedAveragePrice(
                high, low, close, volume, window=14
            ).volume_weighted_average_price()
        )
    except Exception:
        vwap_val = price

    vwap_pos  = "ABOVE" if price > vwap_val else "BELOW"
    vwap_dist = abs(price - vwap_val) / vwap_val * 100 if vwap_val > 0 else 0.0

    # ── Volume ────────────────────────────────────────────────────────
    vol_cur  = float(volume.iloc[-1])
    vol_avg  = float(volume.iloc[-20:].mean()) if len(volume) >= 20 else float(volume.mean())
    vol_rel  = vol_cur / vol_avg if vol_avg > 0 else 1.0
    r_avg    = float(volume.iloc[-5:].mean())   if len(volume) >= 5  else vol_avg
    o_avg    = float(volume.iloc[-15:-5].mean()) if len(volume) >= 15 else vol_avg
    vol_trend = (
        "INCREASING" if r_avg > o_avg * 1.1 else
        "DECREASING" if r_avg < o_avg * 0.9 else
        "STABLE"
    )

    # ── Market structure ──────────────────────────────────────────────
    sh, sl  = compute_swing_points(df, window=5)
    ms      = compute_market_structure(sh, sl)
    last_sh = sh[-1] if sh else price * 1.01
    last_sl = sl[-1] if sl else price * 0.99

    # ── Divergence ────────────────────────────────────────────────────
    div_type, div_str = compute_rsi_divergence(df, rsi_s)

    # ── S/R ───────────────────────────────────────────────────────────
    resistance, support = compute_support_resistance(df, sh, sl, price)

    # ── Liquidity ─────────────────────────────────────────────────────
    liq_above, liq_below, round_nums = compute_liquidity_zones(df, price)

    # ── Range ─────────────────────────────────────────────────────────
    is_range, r_high, r_low, r_pos, r_zone = detect_range(
        df,
        adx_1h=adx_val,
        adx_4h=adx_from_other_tf if adx_from_other_tf > 0 else adx_val,
        swing_highs=sh,
        swing_lows=sl,
        current_price=price,
    )

    # ── Breakout ──────────────────────────────────────────────────────
    breakout, breakout_dir = detect_breakout(df, ema21, macd_label, vol_rel)

    # ── Candlestick patterns ──────────────────────────────────────────
    candle_patterns  = detect_patterns(df)
    wick_rej         = detect_wick_rejection(df, support, resistance)

    # ── Retest and failed breakout ────────────────────────────────────
    retest_data    = detect_retest(df, support, resistance, price, atr_val)
    failed_bo_data = detect_failed_breakout(df, support, resistance, price, atr_val)

    return IndicatorSet(
        timeframe=timeframe,
        candle_count=len(df),
        open=float(df["open"].iloc[-1]),
        high=float(df["high"].iloc[-1]),
        low=float(df["low"].iloc[-1]),
        close=price,
        volume=vol_cur,
        ema9=ema9, ema21=ema21, ema50=ema50, ema200=ema200,
        ema_trend=ema_trend,
        macd_line=macd_line, macd_signal=macd_sig,
        macd_histogram=macd_h, macd_label=macd_label,
        rsi=rsi_val, rsi_label=rsi_label,
        stoch_rsi_k=stk, stoch_rsi_d=std,
        bb_upper=bb_up, bb_mid=bb_mid, bb_lower=bb_lo,
        bb_width_pct=bb_wid, bb_position_pct=bb_pos,
        atr=atr_val, atr_pct=atr_pct,
        adx=adx_val, adx_pos=adx_pos, adx_neg=adx_neg,
        adx_trend_strength=adx_strength, adx_pressure=adx_pressure,
        vwap=vwap_val, vwap_position=vwap_pos,
        vwap_distance_pct=vwap_dist,
        volume_current=vol_cur, volume_avg_20=vol_avg,
        volume_relative=vol_rel, volume_trend=vol_trend,
        market_structure=ms,
        last_swing_high=last_sh, last_swing_low=last_sl,
        swing_highs=sh[-3:] if len(sh) >= 3 else sh,
        swing_lows=sl[-3:]  if len(sl)  >= 3 else sl,
        rsi_divergence=div_type,
        rsi_divergence_strength=div_str,
        resistance_levels=resistance, support_levels=support,
        is_ranging=is_range, range_high=r_high, range_low=r_low,
        range_position_pct=r_pos, range_zone=r_zone,
        breakout_detected=breakout, breakout_direction=breakout_dir,
        liquidity_above=liq_above, liquidity_below=liq_below,
        round_numbers_near=round_nums,
        patterns=candle_patterns,
        wick_rejection=wick_rej,
        retest=retest_data,
        failed_breakout=failed_bo_data,
    )


# ── Funding rate ──────────────────────────────────────────────────────

def fetch_funding_rate(exchange: ccxt.mexc, symbol: str) -> tuple:
    """Fetch current funding rate. Returns (rate, risk_label)."""
    try:
        funding = exchange.fetch_funding_rate(symbol)
        rate    = float(funding.get("fundingRate", 0.0) or 0.0)
        risk    = (
            "EXTREME"  if abs(rate) > 0.05 else
            "HIGH"     if abs(rate) > 0.02 else
            "ELEVATED" if abs(rate) > 0.01 else
            "NORMAL"
        )
        return rate, risk
    except Exception:
        return 0.0, "UNKNOWN"


# ── Order book ────────────────────────────────────────────────────────

def fetch_order_book(exchange: ccxt.mexc, symbol: str) -> tuple:
    """Fetch order book imbalance. Returns (ratio, bias_label)."""
    if os.getenv("USE_ORDER_BOOK", "true").lower() != "true":
        return 1.0, "NEUTRAL"
    try:
        ob    = exchange.fetch_order_book(symbol, limit=10)
        bids  = ob.get("bids", [])
        asks  = ob.get("asks", [])
        if not bids or not asks:
            return 1.0, "NEUTRAL"
        bid_sz = sum(float(b[1]) for b in bids)
        ask_sz = sum(float(a[1]) for a in asks)
        if ask_sz == 0:
            return 1.0, "NEUTRAL"
        ratio = bid_sz / ask_sz
        bias  = (
            "STRONGLY_BULLISH" if ratio > 1.5  else
            "BULLISH"          if ratio > 1.2  else
            "STRONGLY_BEARISH" if ratio < 0.67 else
            "BEARISH"          if ratio < 0.8  else
            "NEUTRAL"
        )
        return ratio, bias
    except Exception:
        return 1.0, "NEUTRAL"


# ── BTC correlation ───────────────────────────────────────────────────

def compute_btc_bias(btc_1h, btc_4h) -> tuple:
    """Classify BTC bias. Returns (bias_label, rsi_1h, rsi_4h)."""
    if btc_1h is None or btc_4h is None:
        return "NEUTRAL", 50.0, 50.0

    bull = {"STRONG_UPTREND", "UPTREND", "WEAK_UPTREND", "RANGING_BULLISH"}
    bear = {"STRONG_DOWNTREND", "DOWNTREND", "WEAK_DOWNTREND", "RANGING_BEARISH"}

    b1h = btc_1h["ema_trend"] in bull
    r1h = btc_1h["ema_trend"] in bear
    b4h = btc_4h["ema_trend"] in bull
    r4h = btc_4h["ema_trend"] in bear

    bias = (
        "STRONGLY_BULLISH" if b4h and b1h else
        "BULLISH"          if b4h or  b1h else
        "STRONGLY_BEARISH" if r4h and r1h else
        "BEARISH"          if r4h or  r1h else
        "NEUTRAL"
        )
    return bias, btc_1h["rsi"], btc_4h["rsi"]


# ── Pre-filter ────────────────────────────────────────────────────────

def is_worth_analyzing(
    tf_5m:        IndicatorSet,
    tf_1h:        IndicatorSet,
    funding_risk: str,
) -> tuple:
    """Research mode pre-filter."""
    if funding_risk == "EXTREME":
        return False, "Funding rate extreme"

    avg_vol = (tf_5m["volume_relative"] + tf_1h["volume_relative"]) / 2
    if avg_vol < 0.08:
        return False, f"Volume completely dead: avg={avg_vol:.2f}"

    if tf_1h["is_ranging"] and tf_1h["range_zone"] in ("NEAR_TOP", "NEAR_BOTTOM"):
        return True, f"Range edge: {tf_1h['range_zone']}"

    if tf_1h["breakout_detected"] or tf_5m["breakout_detected"]:
        d = tf_1h.get("breakout_direction") or tf_5m.get("breakout_direction")
        return True, f"Breakout: {d}"

    if tf_1h.get("rsi_divergence") in ("BULLISH_DIVERGENCE", "BEARISH_DIVERGENCE"):
        return True, f"Divergence: {tf_1h['rsi_divergence']}"

    if tf_1h["adx"] < 10 and tf_5m["adx"] < 10:
        return False, f"Market dead: ADX 1H={tf_1h['adx']:.1f}"

    return True, "Passes pre-filter"


# ── Main DataCollector class ──────────────────────────────────────────

class DataCollector:
    """
    Fetches and computes all market data for a given symbol.
    Now includes candlestick pattern detection on all timeframes.
    """

    CANDLE_LIMITS = {
        "5m": 200,
        "1h": 200,
        "4h": 100,
        "1d": 60,
        "1w": 52,
    }

    def __init__(self) -> None:
        self.exchange = build_exchange()
        self._btc_cache:      dict  = {}
        self._btc_cache_time: float = 0.0
        self._btc_cache_ttl:  float = 300.0
        self._symbol_cache:      list  = []
        self._symbol_cache_time: float = 0.0
        self._symbol_cache_ttl:  float = 21600.0
        self._tier_map:          dict  = {}
        self._spike_map:         dict  = {}

    def get_symbols(self) -> tuple:
        """
        Return (symbol_list, tier_map).
        tier_map = {symbol: "LARGE"/"MID"/"SMALL"}
        """
        symbols_env = os.getenv("SYMBOLS", "AUTO").strip()

        if symbols_env.upper() != "AUTO":
            symbol_list = [s.strip() for s in symbols_env.split(",") if s.strip()]
            tier_map    = {s: classify_tier(s, 999_999_999) for s in symbol_list}
            self._tier_map = tier_map
            return symbol_list, tier_map, {}

        now = time.time()
        if (self._symbol_cache and
                now - self._symbol_cache_time < self._symbol_cache_ttl):
            return self._symbol_cache, self._tier_map, self._spike_map

        print("  Fetching all qualifying MEXC pairs...")
        symbols, tier_map, spike_map = fetch_all_symbols(self.exchange)
        self._symbol_cache      = symbols
        self._symbol_cache_time = now
        self._tier_map          = tier_map
        self._spike_map         = spike_map
        print(f"  Found {len(symbols)} qualifying pairs")
        return symbols, tier_map, spike_map

    def collect(self, symbol: str) -> SymbolData:
        """
        Fetch and compute all data for a single symbol.
        Includes weekly timeframe and candlestick patterns.
        """
        from datetime import datetime, timezone as tz
        timestamp = datetime.now(tz.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

        btc_bias, btc_rsi_1h, btc_rsi_4h = self._get_btc_context()

        dfs: dict         = {}
        current_price     = 0.0

        for tf_key, limit in self.CANDLE_LIMITS.items():
            df = fetch_ohlcv(self.exchange, symbol, tf_key, limit)
            dfs[tf_key] = df
            if df is not None and current_price == 0.0:
                current_price = float(df["close"].iloc[-1])

        if current_price == 0.0:
            return self._empty_result(symbol, timestamp, "Failed to fetch OHLCV")

        adx_4h_val = 0.0
        if dfs.get("4h") is not None:
            try:
                adx_4h_val = _safe_float(
                    ADXIndicator(
                        dfs["4h"]["high"],
                        dfs["4h"]["low"],
                        dfs["4h"]["close"],
                        window=14,
                    ).adx()
                )
            except Exception:
                pass

        timeframes_data: dict = {}
        for tf_key, df in dfs.items():
            if tf_key == "1w":
                continue
            if df is None:
                timeframes_data[tf_key] = None
                continue
            try:
                timeframes_data[tf_key] = compute_indicators(
                    df,
                    timeframe=tf_key,
                    adx_from_other_tf=adx_4h_val if tf_key == "1h" else 0.0,
                )
            except Exception:
                timeframes_data[tf_key] = None

        weekly_cycle = "UNKNOWN"
        weekly_ema50 = 0.0
        if dfs.get("1w") is not None:
            weekly_cycle, weekly_ema50 = compute_weekly_cycle(dfs["1w"])

        tf_5m = timeframes_data.get("5m")
        tf_1h = timeframes_data.get("1h")

        if tf_5m is None or tf_1h is None:
            return self._empty_result(
                symbol, timestamp,
                "Failed to compute required timeframe indicators"
            )

        funding_rate, funding_risk = fetch_funding_rate(self.exchange, symbol)
        ob_ratio, ob_bias          = fetch_order_book(self.exchange, symbol)

        open_interest = 0.0
        try:
            oi = self.exchange.fetch_open_interest(symbol)
            open_interest = float(oi.get("openInterestAmount", 0.0) or 0.0)
        except Exception:
            pass

        worth, skip_reason = is_worth_analyzing(tf_5m, tf_1h, funding_risk)

        return SymbolData(
            symbol=symbol,
            timestamp=timestamp,
            current_price=current_price,
            timeframes=timeframes_data,
            funding_rate=funding_rate,
            funding_risk=funding_risk,
            order_book_bid_ask_ratio=ob_ratio,
            order_book_bias=ob_bias,
            open_interest=open_interest,
            btc_bias=btc_bias,
            btc_rsi_1h=btc_rsi_1h,
            btc_rsi_4h=btc_rsi_4h,
            weekly_cycle=weekly_cycle,
            weekly_ema50=weekly_ema50,
            is_worth_analyzing=worth,
            skip_reason=skip_reason if not worth else "",
            tier=self._tier_map.get(symbol, "SMALL"),
            volume_spike=self._spike_map.get(symbol, False),
        )

    def collect_multiple(self, symbols: list) -> dict:
        """Collect data for multiple symbols with rate limit protection."""
        results: dict = {}
        for i, symbol in enumerate(symbols):
            if i > 0:
                time.sleep(0.3)
            try:
                results[symbol] = self.collect(symbol)
            except Exception as exc:
                results[symbol] = self._empty_result(
                    symbol, "", f"Exception: {exc}"
                )
        return results

    def _get_btc_context(self) -> tuple:
        """Return cached BTC bias, refreshing if stale."""
        now = time.time()
        if (self._btc_cache and
                now - self._btc_cache_time < self._btc_cache_ttl):
            return compute_btc_bias(
                self._btc_cache.get("1h"),
                self._btc_cache.get("4h"),
            )

        btc  = "BTC/USDT:USDT"
        df1h = fetch_ohlcv(self.exchange, btc, "1h", 100)
        df4h = fetch_ohlcv(self.exchange, btc, "4h", 100)

        btc_1h = compute_indicators(df1h, "1h") if df1h is not None else None
        btc_4h = compute_indicators(df4h, "4h") if df4h is not None else None

        self._btc_cache      = {"1h": btc_1h, "4h": btc_4h}
        self._btc_cache_time = now

        return compute_btc_bias(btc_1h, btc_4h)

    @staticmethod
    def _empty_result(symbol: str, timestamp: str, reason: str) -> SymbolData:
        """Return empty SymbolData for failed fetches."""
        return SymbolData(
            symbol=symbol,
            timestamp=timestamp,
            current_price=0.0,
            timeframes={},
            funding_rate=0.0,
            funding_risk="UNKNOWN",
            order_book_bid_ask_ratio=1.0,
            order_book_bias="NEUTRAL",
            open_interest=0.0,
            btc_bias="NEUTRAL",
            btc_rsi_1h=50.0,
            btc_rsi_4h=50.0,
            weekly_cycle="UNKNOWN",
            weekly_ema50=0.0,
            is_worth_analyzing=False,
            skip_reason=reason,
            tier="SMALL",
            volume_spike=False,
        )


# ── Standalone test ───────────────────────────────────────────────────

if __name__ == "__main__":
    from dotenv import load_dotenv
    load_dotenv()

    print("=== DATA COLLECTOR TEST ===\n")
    collector = DataCollector()

    print("Getting symbol list...")
    symbols, tier_map, spike_map = collector.get_symbols()
    print(f"Total symbols: {len(symbols)}")
    print(f"First 10: {symbols[:10]}")
    print(f"BTC tier: {tier_map.get('BTC/USDT:USDT', 'N/A')}")
    print(f"ETH tier: {tier_map.get('ETH/USDT:USDT', 'N/A')}")
    print(f"SOL tier: {tier_map.get('SOL/USDT:USDT', 'N/A')}")
    print(f"PEPE tier: {tier_map.get('PEPE/USDT:USDT', 'N/A')}")
    spike_count = sum(1 for v in spike_map.values() if v)
    print(f"Volume spikes: {spike_count}/{len(symbols)} symbols")
    if spike_count:
        spike_syms = [s for s, v in spike_map.items() if v]
        print(f"Spike symbols: {spike_syms[:5]}")
    print()

    print("Fetching BTC/USDT:USDT...")
    data = collector.collect("BTC/USDT:USDT")

    print(f"Symbol        : {data['symbol']}")
    print(f"Price         : ${data['current_price']:,.2f}")
    print(f"Tier          : {data.get('tier', 'N/A')}")
    print(f"Weekly Cycle  : {data['weekly_cycle']}")
    print(f"Weekly EMA50  : ${data['weekly_ema50']:,.2f}")
    print(f"BTC Bias      : {data['btc_bias']}")
    print(f"Funding       : {data['funding_rate']:.4f} ({data['funding_risk']})")
    print(f"Volume Spike  : {data.get('volume_spike', False)}")
    print(f"Worth Analyzing: {data['is_worth_analyzing']}")
    if not data["is_worth_analyzing"]:
        print(f"Skip Reason   : {data['skip_reason']}")

    for tf_key, ind in data["timeframes"].items():
        if ind is None:
            print(f"\n[{tf_key}] FAILED")
            continue
        print(f"\n[{tf_key}]")
        print(f"  EMA Trend  : {ind['ema_trend']}")
        print(f"  RSI        : {ind['rsi']:.1f} ({ind['rsi_label']})")
        print(f"  MACD       : {ind['macd_label']}")
        print(f"  ADX        : {ind['adx']:.1f} ({ind['adx_trend_strength']})")
        print(f"  VWAP       : {ind['vwap']:.2f} ({ind['vwap_position']})")
        print(f"  Volume Rel : {ind['volume_relative']:.2f}x")
        print(f"  Structure  : {ind['market_structure']}")
        print(f"  Divergence : {ind['rsi_divergence']}")
        print(f"  Ranging    : {ind['is_ranging']} ({ind['range_zone']})")
        print(f"  Breakout   : {ind['breakout_detected']} ({ind['breakout_direction']})")
        if ind.get("patterns"):
            print(f"  Patterns   : {list(ind['patterns'].keys())}")
        if ind.get("wick_rejection"):
            print(f"  Wick Reject: {list(ind['wick_rejection'].keys())}")
        if ind.get("retest"):
            print(f"  Retest     : {list(ind['retest'].keys())}")
        if ind.get("failed_breakout"):
            print(f"  Failed BO  : {list(ind['failed_breakout'].keys())}")