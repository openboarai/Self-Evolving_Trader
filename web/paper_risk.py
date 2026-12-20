"""Local USDT isolated-margin ledger. All amounts except spot size are in USDT."""
import math
import time
from fastapi import HTTPException


def fee_rate(symbol, maker=False):
    if symbol.endswith("-USDT"):
        return 0.0008 if maker else 0.001
    return 0.0002 if maker else 0.0005


def reserve_for(symbol, price, size, factor, lever):
    return price * size * factor * (1 / lever + (0 if symbol.endswith("-USDT") else fee_rate(symbol)))


def event(book, **data):
    book["fills"] = [data] + book["fills"][:99]


def tier_for(tiers, qty):
    for tier in tiers:
        if qty <= float(tier["maxSz"]):
            return tier
    raise HTTPException(400, "仓位超出 OKX 最大档位")


def settle(book, key, p, tick, direction):
    """Use realized settlements only. Cursor moves atomically with isolated margin."""
    for stamp, rate, mark in tick.get("settlements", ()):
        if stamp <= p["fundedThrough"]:
            continue
        amount = -direction * p["pos"] * p["unit"] * mark * rate
        p["cost"] += amount
        p["fundedThrough"] = stamp
        book["funding"] = book.get("funding", 0) + amount
        event(book, kind="funding", key=key, ts=stamp, rate=rate, fill=mark, amount=amount)


def risk(book, symbol, tick):
    """Revalue even when matching is paused. Never debit another isolated position."""
    liquidated = False
    stamp = int(tick["ts"])
    mark = float(tick["markPx"])
    for key, p in list(book["positions"].items()):
        if key.split()[0] != symbol or stamp < p.get("markTime", 0):
            continue
        direction = 1 if key.endswith(" 多") else -1
        p.setdefault("unit", tick["unit"])
        p.setdefault("fundedThrough", stamp)
        quantity = p["pos"] * p["unit"]
        p.update(mark=mark, markTime=stamp, upl=direction * quantity * (mark-p["avgPx"]))
        if symbol.endswith("-USDT"):
            continue
        if symbol.endswith("-SWAP"):
            settle(book, key, p, tick, direction)
            p.update(fundingRate=tick.get("fundingRate"), fundingTime=tick.get("fundingTime"))
        while p["pos"] > 0:
            tier = tier_for(tick["tiers"], p["pos"])
            mmr = float(tier["mmr"])
            rate = mmr + fee_rate(symbol)
            quantity = p["pos"] * p["unit"]
            equity = p["cost"] + p["upl"]
            required = quantity * mark * rate
            p.update(mmr=mmr, marginRatio=equity / required,
                     liqPx=max(0, (p["avgPx"] - direction*p["cost"]/quantity)/(1-direction*rate)))
            if equity > required:
                break
            # Cancel pending orders for this side. Reduce one tier at a time.
            liquidated = True
            book["orders"] = [o for o in book["orders"] if o["key"] != key]
            index = tick["tiers"].index(tier)
            keep = float(tick["tiers"][index-1]["maxSz"]) if index and equity > 0 else 0
            if keep >= p["pos"]:
                keep = 0
            size = p["pos"] - keep
            fraction = size / p["pos"]
            fee = size * p["unit"] * mark * fee_rate(symbol)
            released = max(0, equity * fraction - fee)
            book["cash"] += released
            book["fees"] = book.get("fees", 0) + fee
            book["liquidations"] = book.get("liquidations", 0) + 1
            event(book, kind="liquidation", key=key, ts=stamp, sz=size, fill=mark,
                  fee=fee, amount=released-p["cost"]*fraction)
            if not keep:
                del book["positions"][key]
                break
            p["cost"] *= 1 - fraction
            p["upl"] *= 1 - fraction
            p["pos"] = keep
    return liquidated


def match(book, symbol, tick, incoming=None):
    stamp = int(tick["ts"])
    if abs(time.time() - stamp/1000) > 30:
        raise HTTPException(502, "行情已过期，暂停撮合")
    if not math.isfinite(float(tick["markPx"])) or float(tick["markPx"]) <= 0:
        raise HTTPException(502, "标记价格无效")
    if any(k.split()[0] == symbol and p.get("markTime", 0) > stamp for k,p in book["positions"].items()):
        raise HTTPException(502, "行情已更新，请重试")
    liquidated = risk(book, symbol, tick)
    if book.get("paused") or liquidated:
        return liquidated
    for o in book["orders"][:]:
        if o["instId"] != symbol:
            continue
        buy = o["side"] == "buy"
        quote = float(tick["askPx" if buy else "bidPx"] or 0)
        if not math.isfinite(quote) or quote <= 0 or (quote > o["px"] if buy else quote < o["px"]):
            continue
        maker = o["ordId"] != incoming
        px = o["px"] if maker else quote
        key, q = o["key"], o["sz"]
        rate = fee_rate(symbol, maker)
        fee = px * q * o["unit"] * rate
        spot_buy = symbol.endswith("-USDT") and buy
        p = book["positions"].setdefault(key, dict(pos=0, avgPx=0, cost=0, lever=o["lever"],
                                                    unit=o["unit"], fundedThrough=stamp))
        if o["close"]:
            ratio = min(1, q/p["pos"])
            gain = (px - p["avgPx"]) * q * o["unit"] * (-1 if buy else 1)
            book["cash"] += max(0, p["cost"] * ratio + gain - fee)
            p["cost"] *= 1 - ratio
            p["pos"] -= q
            if p["pos"] <= 1e-12:
                del book["positions"][key]
        else:
            net = q*(1-rate) if spot_buy else q
            p["avgPx"] = (p["avgPx"]*p["pos"] + px*net) / (p["pos"]+net)
            p["pos"] += net
            cost = px * net * o["unit"] / o["lever"]
            p["cost"] += cost
            book["cash"] -= cost + fee
        book["fees"] = book.get("fees", 0) + fee
        book["orders"].remove(o)
        event(book, **o, kind="maker" if maker else "taker", ts=stamp, fill=px, fee=fee)
    return risk(book, symbol, tick)
