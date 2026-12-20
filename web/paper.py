"""Independent paper ledger for linear USDT contracts and spot."""
import json
import os
import threading
import time
from pathlib import Path
from functools import lru_cache

import httpx
from web.okx_network import okx_options
from web.okx_auto import snapshot, instrument, SyncPending, episode
from web.okx_store import atomic
from web.paper_risk import match, reserve_for, tier_for
from uuid import uuid4
from fastapi import HTTPException

FILE = Path(os.getenv("LOCALAPPDATA") or Path.home()) / "SelfEvolvingTrader" / "paper.json"
if os.name != "nt":
    FILE = Path(__file__).resolve().parents[1] / "data" / "okx-paper.json"
lock = threading.RLock()
follower = None
follow_status = "未开启"


warnings = {}


def public_rows(path):
    try:
        r = httpx.get("https://www.okx.com/api/v5/" + path, timeout=5, **okx_options())
        r.raise_for_status()
        rows = r.json()["data"]
        if not rows:
            raise ValueError()
        return rows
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
    atomic(FILE, json.dumps(book, allow_nan=False).encode())


def public(path):
    return public_rows(path)[0]


@lru_cache(maxsize=128)
def tiers(symbol, hour):
    kind = "SWAP" if symbol.endswith("-SWAP") else "FUTURES"
    family = symbol.rsplit("-", 1)[0]
    rows = public_rows(f"public/position-tiers?instType={kind}&tdMode=isolated&instFamily={family}")
    return sorted(rows, key=lambda row: float(row["maxSz"]))


@lru_cache(maxsize=128)
def funding_info(symbol, minute):
    return public("public/funding-rate?instId=" + symbol)


@lru_cache(maxsize=128)
def historical_mark(symbol, stamp):
    bar = public(f"market/history-mark-price-candles?instId={symbol}&bar=1m&after={stamp+1}&limit=1")
    if int(bar[0]) != stamp or float(bar[1]) <= 0:
        raise HTTPException(502, "资金费结算标记价格缺失")
    return float(bar[1])


def settlements(symbol, cursor, through):
    if cursor >= through:
        return []
    rates = {}
    before = through + 1
    while before > cursor:
        rows = public_rows(f"public/funding-rate-history?instId={symbol}&after={before}&limit=100")
        for row in rows:
            stamp = int(row["fundingTime"])
            if cursor < stamp <= through:
                rates[stamp] = float(row["realizedRate"] or row["fundingRate"])
        oldest = min(int(r["fundingTime"]) for r in rows)
        if len(rows) < 100 or oldest >= before:
            break
        before = oldest
    if through not in rates:
        raise HTTPException(502, "资金费尚未公布，稍后自动补算")
    return [(ts, rates[ts], historical_mark(symbol, ts)) for ts in sorted(rates)]


def market(symbol, need_quote=True):
    now = int(time.time())
    factor = unit(symbol)
    if symbol.endswith("-USDT"):
        quote = public("market/ticker?instId=" + symbol)
        return dict(quote, unit=factor, markPx=float(quote["last"]))
    kind = "SWAP" if symbol.endswith("-SWAP") else "FUTURES"
    data = dict(unit=factor, tiers=tiers(symbol, now//3600))
    if kind == "SWAP":
        try:
            info = funding_info(symbol, now//60)
            if int(info["fundingTime"]) <= now*1000:
                info = public("public/funding-rate?instId=" + symbol)
            data.update(fundingTime=int(info["fundingTime"]), fundingRate=float(info["fundingRate"]))
            with lock:
                cursor = min((p.get("fundedThrough", now*1000) for k,p in read()["positions"].items()
                              if k.split()[0] == symbol), default=now*1000)
            data["settlements"] = settlements(symbol, cursor, int(info["prevFundingTime"]))
        except (HTTPException, ValueError, KeyError, TypeError, IndexError):
            data["warning"] = "资金费数据暂缺，待补算"
    if need_quote:
        quote = public("market/ticker?instId=" + symbol)
        if abs(time.time() - int(quote["ts"])/1000) > 30:
            raise HTTPException(502, "买卖一价已过期")
        data.update(askPx=quote["askPx"], bidPx=quote["bidPx"])
    mark = public(f"public/mark-price?instType={kind}&instId={symbol}")
    return dict(data, markPx=float(mark["markPx"]), ts=int(mark["ts"]))


def check_open(book, symbol, key, size, tick):
    if symbol.endswith("-USDT"):
        return
    active = book["positions"].get(key, {}).get("pos", 0)
    pending = sum(o["sz"] for o in book["orders"] if o["key"] == key and not o["close"])
    tier = tier_for(tick["tiers"], active + pending + size)
    if book["leverage"] > float(tier["maxLever"]):
        raise HTTPException(400, "当前杠杆超过 OKX 该仓位档位上限")


def process(book, symbol, tick, incoming=None):
    if match(book, symbol, tick, incoming):
        if symbol == instrument and follower:
            stop_follow("已停止 · 本地仓位触发强平，请核对成交记录", book)
    if tick.get("warning"):
        warnings[symbol] = tick["warning"]
    else:
        warnings.pop(symbol, None)


def available(book):
    return book["cash"] - sum(o["reserve"] for o in book["orders"])


def stop_follow(message="已停止，已有持仓请手动处理", book=None):
    global follower, follow_status
    follower = None
    follow_status = message
    b = read() if book is None else book
    b["follow"] = dict(enabled=False, reason=message)
    if book is None:
        save(b)


def follow_step(engine, interval, previous, token):
    global follow_status
    try:
        current, desired = snapshot(engine, local=True)
    except SyncPending as exc:
        with lock:
            if follower is token:
                follow_status = "已开启 · 等待同步 · " + exc.detail
        return previous
    with lock:
        if follower is not token:
            return previous
        if follow_status.startswith("已开启 · 等待同步"):
            follow_status = ("已开启 · 等待策略空仓，再跟下一笔新仓" if previous is None
                             else "跟单中 · 策略已同步")
    if previous is None and current == interval:
        if desired or engine.queue:
            return None
        with lock:
            if follower is token:
                follow_status = f"跟单中 · BTCUSDT {interval} · 等待下一笔新仓"
        return 0
    if current != interval or desired * previous < 0 or (previous and abs(desired) > abs(previous)):
        raise HTTPException(409, "策略周期或方向已变化")
    if desired == previous or engine.queue:
        return previous
    tick = market(instrument)
    factor = tick["unit"]
    buy = desired > previous
    price = float(tick["askPx" if buy else "bidPx"])
    with lock:
        if follower is not token:
            return previous
        try:
            confirmed = snapshot(engine, local=True)
        except SyncPending:
            return previous
        if confirmed != (current, desired):
            return previous
        b = read()
        key = instrument + (" 多" if (previous or desired) > 0 else " 空")
        held = b["positions"].get(key, {}).get("pos", 0)
        if b.get("paused") or held != abs(previous)/100 or not price > 0:
            raise HTTPException(409, "持仓或行情异常")
        size = abs(desired - previous)/100
        if not previous:
            check_open(b, instrument, key, size, tick)
        reserve = 0 if previous else reserve_for(instrument, price, size, factor, b["leverage"])
        if reserve > available(b):
            raise HTTPException(409, "可用资金不足")
        order = dict(ordId="ai"+uuid4().hex[:28], instId=instrument, key=key,
                     side="buy" if buy else "sell", close=bool(previous), sz=size,
                     px=price, unit=factor, lever=b["leverage"], reserve=reserve)
        b["orders"].append(order)
        process(b, instrument, tick, order["ordId"])
        if follower is not token:
            save(b)
            return 0
        if order in b["orders"]:
            raise HTTPException(409, "本地撮合未成交")
        b["follow"] = dict(enabled=True, interval=interval, expected=desired, episode=episode(engine))
        save(b)
        follow_status = f"跟单中 · {order['side']} {size} 张 · 成交价 {price}"
        return desired


def restore(engine):
    global follower, follow_status
    with lock:
        if follower:
            return
        try:
            state = read().get("follow", {})
            if not state.get("enabled"):
                follow_status = state.get("reason", "未开启")
                return
            if engine is None:
                raise ValueError()
            interval = state["interval"]
            follow_status = "已开启 · 等待恢复核对"
            follower = object()
            threading.Thread(target=follow_loop, args=(engine, interval, follower, None, True), daemon=True).start()
        except Exception:
            follower = None
            follow_status = "恢复失败，请检查本地账本和单市场配置"


def reconcile(engine, interval, token):
    global follow_status
    current, desired = snapshot(engine, local=True)
    with lock:
        if follower is not token:
            return None
        book = read()
        state = book["follow"]
        expected = state["expected"] or 0
        held = {k: p["pos"] for k,p in book["positions"].items() if k.startswith(instrument+" ")}
        key = instrument + (" 多" if expected > 0 else " 空")
        wanted = {key: abs(expected)/100} if expected else {}
        if (not state["enabled"] or book.get("paused") or current != interval or interval != state["interval"]
                or held != wanted or any(o["instId"] == instrument for o in book["orders"])
                or (expected and (desired != expected or not state.get("episode")
                                  or episode(engine) != state["episode"]))):
            raise HTTPException(409, "重连核对失败，策略、本地仓位或委托不一致")
        if not expected and desired:
            follow_status = "已恢复 · 等待策略空仓，再跟下一笔新仓"
            return None
        follow_status = "已恢复 · 仓位和委托已核对"
        return expected


def follow_loop(engine, interval, token, previous, recovering=False):
    global follow_status
    delay = 1
    disconnected = False
    while follower is token:
        time.sleep(delay)
        if follower is not token:
            return
        try:
            if recovering:
                if disconnected:
                    market(instrument)
                previous = reconcile(engine, interval, token)
                recovering = disconnected = False
            else:
                snapshot(engine, local=True)
                previous = follow_step(engine, interval, previous, token)
            delay = 1
        except Exception as exc:
            with lock:
                if follower is not token:
                    return
                reason = exc.detail if isinstance(exc, HTTPException) else "状态异常"
                if isinstance(exc, SyncPending):
                    recovering = recovering or exc.reconnect
                    follow_status = "已开启 · 等待同步 · " + reason
                    delay = 2
                    disconnected = False
                elif isinstance(exc, HTTPException) and exc.status_code == 502:
                    recovering = disconnected = True
                    delay = min(30, 2*delay)
                    follow_status = f"已开启 · {reason}，{delay} 秒后重连核对"
                else:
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
    ticker = market(symbol) if a.action == "place" else None
    factor = ticker["unit"] if ticker else None
    with lock:
        b = read()
        if a.action in ("start", "stop", "status", "pause", "resume"):
            if a.action == "start":
                if not engine:
                    raise HTTPException(409, "本地跟单需要单市场模式")
                if b.get("paused"):
                    raise HTTPException(409, "请先恢复本地撮合")
                if follower:
                    return dict(running=True, status=follow_status, paused=False)
                pending = ""
                try:
                    interval, held = snapshot(engine, local=True)
                except SyncPending as exc:
                    interval, held = engine.interval, None
                    pending = "已开启 · 等待同步 · " + exc.detail
                if (any(k.startswith(instrument + " ") for k in b["positions"])
                        or any(o["instId"] == instrument for o in b["orders"])):
                    raise HTTPException(409, "本地 BTC 永续仍有持仓或挂单，请先处理本地仓位和挂单")
                initial = None if pending or held else 0
                b["follow"] = dict(enabled=True, interval=interval, expected=initial, episode=None)
                save(b)
                follower = object()
                follow_status = pending or ("已开启 · 等待策略空仓，再跟下一笔新仓" if initial is None
                                            else f"跟单中 · BTCUSDT {interval} · 等待新仓")
                threading.Thread(target=follow_loop, args=(engine, interval, follower, initial), daemon=True).start()
            elif a.action in ("pause", "resume"):
                b["paused"] = a.action == "pause"
                if b["paused"]:
                    stop_follow(book=b)
                save(b)
            elif a.action == "stop":
                stop_follow()
            return dict(running=bool(follower), status=follow_status, paused=b.get("paused", False))
        if follower and (a.action == "reset" or (symbol == instrument and a.action in ("place", "cancel"))):
            raise HTTPException(409, "请先停止本地 AI 跟单")
        if b.get("paused") and a.action == "place":
            raise HTTPException(409, "本地撮合已暂停")
        if a.action == "reset":
            warnings.clear()
            save(dict(fresh(a.capital, a.leverage), paused=b.get("paused", False)))
            return {"id":"模拟账户已重置"}
        if a.action == "account":
            upl = sum(p.get("upl", 0) for p in b["positions"].values())
            return dict(enabled=True, equity=b["cash"] + sum(p["cost"] for p in b["positions"].values()) + upl,
                        upl=upl, fees=b.get("fees", 0), funding=b.get("funding", 0),
                        liquidations=b.get("liquidations", 0), warnings=dict(warnings),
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
        if not closing:
            check_open(b, symbol, key, q, ticker)
        reserve_px = px if buy else max(px, float(ticker["bidPx"] or 0))
        reserve = 0 if closing else reserve_for(symbol, reserve_px, q, factor, lever)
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
        process(b, symbol, ticker, oid)
        save(b)
        return {"id":oid}


def monitor_once():
    with lock:
        book = read()
        pending = set() if book.get("paused") else {o["instId"] for o in book["orders"]}
        symbols = pending | {key.split()[0] for key in book["positions"]}
    for symbol in symbols:
        try:
            tick = market(symbol, symbol in pending)
            with lock:
                b = read()
                if symbol not in pending and any(o["instId"] == symbol for o in b["orders"]):
                    tick.update(bidPx=0, askPx=0)
                process(b, symbol, tick)
                if b != book:
                    save(b)
        except (HTTPException, ValueError, KeyError, TypeError, IndexError, OSError, ArithmeticError) as exc:
            with lock:
                warnings[symbol] = exc.detail if isinstance(exc, HTTPException) else "风险数据异常，正在重试"


def monitor():
    while True:
        time.sleep(3)
        try:
            monitor_once()
        except (OSError, ValueError, KeyError, TypeError):
            with lock:
                warnings["本地账本"] = "账本读写失败，正在重试"
