"""Independent paper ledger for linear USDT contracts and spot."""
import json
import os
import threading
import time
from pathlib import Path
from functools import lru_cache

import httpx
from web.okx_network import okx_options
from web.okx_auto import snapshot, instrument
from uuid import uuid4
from fastapi import HTTPException

FILE = Path(os.getenv("LOCALAPPDATA") or Path.home()) / "SelfEvolvingTrader" / "paper.json"
if os.name != "nt":
    FILE = Path(__file__).resolve().parents[1] / "data" / "okx-paper.json"
lock = threading.RLock()
follower = None
follow_status = "未开启"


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


def stop_follow(message="已停止，已有持仓请手动处理"):
    global follower, follow_status
    follower = None
    follow_status = message


def follow_step(engine, interval, previous, token):
    global follow_status
    current, desired = snapshot(engine)
    if current != interval or desired * previous < 0 or (previous and abs(desired) > abs(previous)):
        raise HTTPException(409, "策略周期或方向已变化")
    if desired == previous or engine.queue:
        return previous
    factor = unit(instrument)
    tick = public("market/ticker?instId=" + instrument)
    buy = desired > previous
    price = float(tick["askPx" if buy else "bidPx"])
    with lock:
        if follower is not token:
            return previous
        if snapshot(engine) != (current, desired) or engine.queue:
            raise HTTPException(409, "策略状态已变化")
        b = read()
        key = instrument + (" 多" if (previous or desired) > 0 else " 空")
        held = b["positions"].get(key, {}).get("pos", 0)
        if b.get("paused") or held != abs(previous)/100 or not price > 0:
            raise HTTPException(409, "持仓或行情异常")
        size = abs(desired - previous)/100
        reserve = 0 if previous else price * size * factor / b["leverage"]
        if reserve > available(b):
            raise HTTPException(409, "可用资金不足")
        order = dict(ordId="ai"+uuid4().hex[:28], instId=instrument, key=key,
                     side="buy" if buy else "sell", close=bool(previous), sz=size,
                     px=price, unit=factor, lever=b["leverage"], reserve=reserve)
        b["orders"].append(order)
        match(b, instrument, tick)
        if order in b["orders"]:
            raise HTTPException(409, "本地撮合未成交")
        save(b)
        follow_status = f"跟单中 · {order['side']} {size} 张 · 成交价 {price}"
        return desired


def follow_loop(engine, interval, token):
    previous = 0
    while follower is token:
        time.sleep(1)
        try:
            previous = follow_step(engine, interval, previous, token)
        except Exception as exc:
            with lock:
                if follower is token:
                    reason = exc.detail if isinstance(exc, HTTPException) else "状态异常"
                    stop_follow(f"已停止 · {reason}，请核对本地持仓")
            return


def paper(a, oid, engine=None):
    global follower, follow_status
    symbol = a.instrument
    if not (symbol.endswith("-USDT") or "-USDT-" in symbol):
        raise HTTPException(400, "模拟账户仅支持 USDT")
    if a.action == "place":
        with lock:
            if read().get("paused"):
                raise HTTPException(409, "本地撮合已暂停")
    ticker = public("market/ticker?instId=" + symbol) if a.action == "place" else None
    factor = unit(symbol) if ticker else None
    with lock:
        b = read()
        if a.action in ("start", "stop", "status", "pause", "resume"):
            if a.action == "start":
                if not engine or follower or b.get("paused"):
                    raise HTTPException(409, "请确认单市场模式、撮合已开启且未跟单")
                interval, held = snapshot(engine)
                if (held or engine.queue or not engine.runner
                        or any(k.startswith(instrument + " ") for k in b["positions"])
                        or any(o["instId"] == instrument for o in b["orders"])):
                    raise HTTPException(409, "请等待策略与本地 BTC 永续均空仓、无本地挂单且同步完成")
                follower = object()
                follow_status = f"跟单中 · BTCUSDT {interval} · 等待新仓"
                threading.Thread(target=follow_loop, args=(engine, interval, follower), daemon=True).start()
            elif a.action in ("pause", "resume"):
                b["paused"] = a.action == "pause"
                save(b)
                if b["paused"]:
                    stop_follow()
            elif a.action == "stop":
                stop_follow()
            return dict(running=bool(follower), status=follow_status, paused=b.get("paused", False))
        if follower and (a.action == "reset" or (symbol == instrument and a.action in ("place", "cancel"))):
            raise HTTPException(409, "请先停止本地 AI 跟单")
        if b.get("paused") and a.action == "place":
            raise HTTPException(409, "本地撮合已暂停")
        if a.action == "reset":
            save(dict(fresh(a.capital, a.leverage), paused=b.get("paused", False)))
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
            book = read()
            symbols = set() if book.get("paused") else {o["instId"] for o in book["orders"]}
        for symbol in symbols:
            try:
                tick = public("market/ticker?instId=" + symbol)
                with lock:
                    b = read()
                    if b.get("paused"):
                        break
                    count = len(b["orders"])
                    match(b, symbol, tick)
                    if len(b["orders"]) != count:
                        save(b)
            except (HTTPException, ValueError, KeyError, TypeError):
                continue
