# -*- coding: utf-8 -*-
from typing import List, Dict
import math

def _ema(vals: List[float], period: int) -> List[float]:
    n = len(vals)
    if n == 0:
        return []
    period = max(1, int(period))
    out = [0.0] * n
    m0_len = min(period, n)
    s = sum(vals[:m0_len]) / float(m0_len)
    k = 2.0 / (period + 1.0)
    for i in range(m0_len):
        out[i] = s
    for i in range(m0_len, n):
        s = vals[i] * k + s * (1 - k)
        out[i] = s
    return out

def _true_range(h: List[float], l: List[float], c: List[float]) -> List[float]:
    n = len(c)
    if n == 0:
        return []
    tr = [0.0] * n
    prev = c[0]
    tr[0] = max(h[0] - l[0], abs(h[0] - prev), abs(l[0] - prev))
    for i in range(1, n):
        tr[i] = max(h[i] - l[i], abs(h[i] - prev), abs(l[i] - prev))
        prev = c[i]
    return tr

def _atr(h: List[float], l: List[float], c: List[float], period: int) -> List[float]:
    return _ema(_true_range(h, l, c), max(1, period))

def _adx(h: List[float], l: List[float], c: List[float], period: int) -> List[float]:
    n = len(c)
    if n == 0:
        return []
    period = max(1, period)
    plus_dm = [0.0] * n
    minus_dm = [0.0] * n
    tr = _true_range(h, l, c)
    for i in range(1, n):
        up = h[i] - h[i-1]
        dn = l[i-1] - l[i]
        plus_dm[i] = up if (up > dn and up > 0) else 0.0
        minus_dm[i] = dn if (dn > up and dn > 0) else 0.0
    atr = _ema(tr, period)
    plus_di = [0.0]*n
    minus_di = [0.0]*n
    for i in range(n):
        d = atr[i] if atr[i] > 0 else 1e-12
        plus_di[i] = 100.0 * ( _ema(plus_dm, period)[i] / d )
        minus_di[i] = 100.0 * ( _ema(minus_dm, period)[i] / d )
    dx = [0.0]*n
    for i in range(n):
        denom = (plus_di[i] + minus_di[i])
        dx[i] = 0.0 if denom == 0 else 100.0 * abs(plus_di[i] - minus_di[i]) / denom
    return _ema(dx, period)

def _supertrend(h: List[float], l: List[float], c: List[float], period: int, mult: float):
    """
    Возвращает:
    trend_up(bool), last_upper(float), last_lower(float), last_band(float)
    Алгоритм по классике: basic bands = (high+low)/2 ± mult*ATR, затем финальные полосы.
    """
    n = len(c)
    if n == 0:
        return False, 0.0, 0.0, 0.0
    atr = _atr(h, l, c, period)
    hl2 = [(h[i] + l[i]) / 2.0 for i in range(n)]
    upper_basic = [hl2[i] + mult * atr[i] for i in range(n)]
    lower_basic = [hl2[i] - mult * atr[i] for i in range(n)]
    upper = [0.0]*n
    lower = [0.0]*n
    trend = [True]*n  # True=up, False=down
    upper[0] = upper_basic[0]; lower[0] = lower_basic[0]
    for i in range(1, n):
        upper[i] = min(upper_basic[i], upper[i-1]) if c[i-1] > upper[i-1] else upper_basic[i]
        lower[i] = max(lower_basic[i], lower[i-1]) if c[i-1] < lower[i-1] else lower_basic[i]
        trend[i] = True if c[i] > upper[i-1] else (False if c[i] < lower[i-1] else trend[i-1])
        if trend[i]:
            upper[i] = float('inf')  # не используется в ап-тренде
        else:
            lower[i] = -float('inf') # не используется в даун-тренде
    # финальные видимые полосы:
    last_upper = upper_basic[-1] if math.isfinite(upper[-1]) else upper_basic[-1]
    last_lower = lower_basic[-1] if math.isfinite(lower[-1]) else lower_basic[-1]
    last_band = (lower_basic[-1] if trend[-1] else upper_basic[-1])
    return trend[-1], last_upper, last_lower, last_band

def _donchian(h: List[float], l: List[float], period: int):
    n = len(h)
    p = max(2, int(period))
    if n < p:
        hi = max(h) if n else 0.0
        lo = min(l) if n else 0.0
        return hi, lo, hi, lo
    upper_prev = max(h[-(p+1):-1])
    lower_prev = min(l[-(p+1):-1])
    upper = max(h[-p:])
    lower = min(l[-p:])
    return upper, lower, upper_prev, lower_prev

def compute_indicators(ohlcv: List[List[float]], stg: Dict, filters: Dict) -> Dict[str, float]:
    """
    ohlcv: закрытые бары [[ts,o,h,l,c,v],...]
    Возвращает набор индикаторов для универсального использования.
    """
    highs = [x[2] for x in ohlcv]
    lows  = [x[3] for x in ohlcv]
    closes= [x[4] for x in ohlcv]

    # ATR
    atr_period = int(stg.get("atr_period", 14))
    atr_vals = _atr(highs, lows, closes, atr_period)
    atr_last = max(atr_vals[-1], 1e-12)

    # Supertrend + ADX для тренда
    st_p = int(stg.get("supertrend_period", 10))
    st_m = float(stg.get("supertrend_mult", 3.0))
    trend_up, st_up, st_lo, st_band = _supertrend(highs, lows, closes, st_p, st_m)

    adx_p = int(stg.get("adx_period", 14))
    adx_vals = _adx(highs, lows, closes, adx_p)
    adx_last = float(adx_vals[-1]) if adx_vals else 0.0

    # Donchian для входа
    dc_p = int(stg.get("donchian_period", 20))
    dc_up, dc_lo, dc_up_prev, dc_lo_prev = _donchian(highs, lows, dc_p)

    return {
        "close": closes[-1],
        "atr": atr_last,
        "trend_up": trend_up,
        "adx": adx_last,
        "st_band": st_band,
        "donchian_up": dc_up,
        "donchian_lo": dc_lo,
        "donchian_up_prev": dc_up_prev,
        "donchian_lo_prev": dc_lo_prev,
    }

def atr_pct(atr_val: float, price: float) -> float:
    return float(atr_val / price) if price > 0 else 0.0
