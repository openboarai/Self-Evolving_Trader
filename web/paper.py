"""Independent paper ledger for linear USDT contracts and spot."""
import json
import os
import threading
import time
from pathlib import Path
from functools import lru_cache

import httpx
from web.okx_network import okx_options
from fastapi import HTTPException

FILE = Path(os.getenv("LOCALAPPDATA") or Path.home()) / "SelfEvolvingTrader" / "paper.json"
if os.name != "nt":
    FILE = Path(__file__).resolve().parents[1] / "data" / "okx-paper.json"
lock = threading.RLock()


def public(path):
    try:
        r = httpx.get("https://www.okx.com/api/v5/" + path, timeout=5, **okx_options())
        r.raise_for_status()
        return r.json()["data"][0]
    except (httpx.HTTPError, ValueError, IndexError, KeyError, TypeError):
        raise HTTPException(502, "无法读取 OKX 公共行情或合约规格，请核对产品 ID") from None


@lru_cache(maxsize=128)
def unit(symbol):
    if symbol.endswith("-USDT"):
        return 1
    if "-USDT-" not in symbol:
        raise HTTPException(400, "目前仅支持 USDT 计价")
    kind = "SWAP" if symbol.endswith("-SWAP") else "FUTURES"
    spec = public(f"public/instruments?instType={kind}&instId={symbol}")
    if spec["ctValCcy"] != symbol.split("-")[0] or spec["ctType"] != "linear":
        raise HTTPException(400, "仅支持正向合约")
    return float(spec["ctVal"]) * float(spec.get("ctMult") or 1)


def fresh(capital=100000, leverage=5):
    return dict(capital=capital, cash=capital, leverage=leverage, positions={}, orders=[], fills=[])


def read():
    return json.loads(FILE.read_text(encoding="utf8")) if FILE.exists() else fresh()


def save(book):
    FILE.parent.mkdir(parents=True, exist_ok=True)
    temp = FILE.with_suffix(".tmp")
    temp.write_text(json.dumps(book, allow_nan=False), encoding="utf8")
    temp.replace(FILE)


def match(book, symbol, ticker):
    if abs(time.time() - int(ticker["ts"])/1000) > 30:
        raise HTTPException(502, "行情已过期，暂停撮合")
    for o in book["orders"][:]:
        if o["instId"] != symbol:
            continue
        buy = o["side"] == "buy"
        px = float(ticker["askPx" if buy else "bidPx"] or 0)
        if px <= 0 or (px > o["px"] if buy else px < o["px"]):
            continue
        key = o["key"]
        q = o["sz"]
        p = book["positions"].setdefault(key, dict(pos=0, avgPx=0, cost=0, lever=o["lever"]))
        if o["close"]:
            ratio = q / p["pos"]
            gain = (px - p["avgPx"]) * q * o["unit"] * (-1 if buy else 1)
            book["cash"] += p["cost"] * ratio + gain
            p["cost"] *= 1 - ratio
            p["pos"] -= q
            if p["pos"] <= 0:
                del book["positions"][key]
        else:
            p["avgPx"] = (p["avgPx"] * p["pos"] + px * q) / (p["pos"] + q)
            p["pos"] += q
            cost = px * q * o["unit"] / o["lever"]
            p["cost"] += cost
            book["cash"] -= cost
        book["orders"].remove(o)
        book["fills"] = [dict(o, fill=px)] + book["fills"][:19]


def available(book):
    return book["cash"] - sum(o["reserve"] for o in book["orders"])


def paper(a, oid):
    symbol = a.instrument
    if not (symbol.endswith("-USDT") or "-USDT-" in symbol):
        raise HTTPException(400, "模拟账户仅支持 USDT")
    ticker = public("market/ticker?instId=" + symbol) if a.action == "place" else None
    factor = unit(symbol) if ticker else None
    with lock:
        b = read()
        if a.action == "reset":
            save(fresh(a.capital, a.leverage))
            return {"id":"模拟账户已重置"}
        if a.action == "account":
            return dict(enabled=True, equity=b["cash"] + sum(p["cost"] for p in b["positions"].values()),
                        cash=available(b), capital=b["capital"], leverage=b["leverage"],
                        positions=b["positions"], orders=b["orders"], fills=b["fills"][:5])
        if a.action == "cancel":
            for o in b["orders"]:
                if o["ordId"] == a.order_id and o["instId"] == symbol:
                    b["orders"].remove(o)
                    save(b)
                    return {"id":a.order_id}
            raise HTTPException(409, "模拟挂单已成交或不存在")
        intent = a.intent or ("openLong" if a.side == "buy" else "closeLong")
        closing = intent.startswith("close")
        long = intent.endswith("Long")
        buy = long != closing
        key = symbol + (" 多" if long else " 空")
        q, px = float(a.size), float(a.price)
        lever = b["leverage"] if a.intent else 1
        reserve = 0 if closing else px * q * factor / lever
        if closing:
            held = b["positions"].get(key, {}).get("pos", 0)
            pending = sum(o["sz"] for o in b["orders"] if o["key"] == key and o["close"])
            if q > (held - pending) * (1 + 1e-12) or held <= pending:
                raise HTTPException(400, "可平模拟持仓不足")
            q = min(q, held - pending)
        elif reserve > available(b):
            raise HTTPException(400, "模拟可用资金不足")
        b["orders"].append(dict(ordId=oid, instId=symbol, key=key, side="buy" if buy else "sell",
                                close=closing, sz=q, px=px, unit=factor, lever=lever, reserve=reserve))
        match(b, symbol, ticker)
        save(b)
        return {"id":oid}


def monitor():
    while True:
        time.sleep(3)
        with lock:
            symbols = {o["instId"] for o in read()["orders"]}
        for symbol in symbols:
            try:
                tick = public("market/ticker?instId=" + symbol)
                with lock:
                    b = read()
                    count = len(b["orders"])
                    match(b, symbol, tick)
                    if len(b["orders"]) != count:
                        save(b)
            except (HTTPException, ValueError, KeyError, TypeError):
                continue
