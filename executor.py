# -*- coding: utf-8 -*-
import math

def floor_step(v: float, step: float) -> float:
    if step and step > 0:
        return math.floor(v / step) * step
    return v

def size_from_quote(quote_usd: float, price: float,
                    step_size: float = 0.0, min_qty: float = 0.0,
                    min_notional: float = 0.0):
    """
    Возвращает (amount, ok). Учитывает stepSize, minQty, minNotional.
    """
    if price <= 0 or quote_usd <= 0:
        return 0.0, False

    amt = floor_step(quote_usd / price, step_size)
    if min_qty and amt < min_qty:
        amt = floor_step(min_qty, step_size)
    if amt <= 0:
        return 0.0, False

    notional = amt * price
    if min_notional and notional + 1e-9 < min_notional:
        need = min_notional / price
        amt = floor_step(need, step_size)

    ok = amt > 0 and (amt * price) + 1e-9 >= (min_notional or 0.0)
    return amt, ok
