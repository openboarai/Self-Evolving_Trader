"""Mirror a single running BTC strategy into OKX demo. Never route to live."""
import time
import threading
from decimal import Decimal
from uuid import uuid4
from fastapi import HTTPException

instrument = "BTC-USDT-SWAP"
binding = None
status = "未开启"
target = 0


def stop(reason="已停止，请在模拟账户核对剩余仓位"):
    global binding, status
    binding = None
    status = reason


class SyncPending(HTTPException):
    """Temporary strategy state; local followers can wait without trading."""

    def __init__(self, reason):
        super().__init__(409, reason)


def snapshot(engine, *, local=False):
    with engine.lock:
        if engine.source != "binance" or engine.symbol != "BTCUSDT":
            raise HTTPException(409, f"当前为 {engine.source} {engine.symbol}，请在策略设置选择币安合约 BTCUSDT，无需币安密钥")
        if engine.paused:
            raise SyncPending("AI 策略已暂停，点击顶部 AI 按钮恢复")
        if engine.switch_req:
            raise SyncPending("正在切换策略，等待同步")
        if len(engine.queue) > (0 if local else 1):
            raise SyncPending(f"策略正在处理 {len(engine.queue)} 根 K 线，同步后自动继续")
        if not engine.forming or not -5 <= time.time() - engine.forming["time"] <= engine.tf_sec + 15:
            raise SyncPending("等待最新行情，恢复后自动继续")
        runner = engine.runner
        if local and runner is None:
            raise SyncPending("等待 AI 策略初始化")
        pos = None if not runner or runner.done else runner.state.position
        if pos and pos.side not in ("buy", "sell"):
            raise HTTPException(409, "未知持仓方向")
        return engine.interval, (0 if not pos else (1 if pos.side == "buy" else -1)
                                 * (1 if pos.half_closed else 2))


def check(exchange, expected):
    if exchange("demo", "/api/v5/trade/orders-pending?instType=SWAP&instId=" + instrument):
        raise HTTPException(409, "存在未完成模拟委托")
    rows = exchange("demo", "/api/v5/account/positions?instId=" + instrument)
    active = [r for r in rows if Decimal(r["pos"])]
    if (any(r["mgnMode"] != "isolated" or r["posSide"] != "net" for r in active)
            or sum(Decimal(r["pos"]) for r in active) != Decimal(expected)/100):
        raise HTTPException(409, "模拟仓位与预期不符")


def start(engine, exchange, guard):
    global binding, target, status
    if binding:
        raise HTTPException(409, "已在跟单")
    interval, held = snapshot(engine)
    if exchange("demo", "/api/v5/account/config")[0]["posMode"] != "net_mode":
        raise HTTPException(409, "模拟账户需使用单向持仓模式")
    check(exchange, 0)
    current, held = snapshot(engine)
    if current != interval:
        raise HTTPException(409, "策略已变化，请重新开启")
    binding = object()
    target = None if held or engine.queue or not engine.runner else 0
    status = "已开启 · 等待策略空仓，再跟下一笔新仓" if target is None else f"运行中 · BTCUSDT {interval} · 等待新仓"
    threading.Thread(target=monitor, args=(binding, engine, interval, exchange, guard), daemon=True).start()


def sync(engine, interval, exchange):
    global target, status
    if len(engine.queue) == 1 and not engine.paused and not engine.switch_req:
        return
    current, desired = snapshot(engine)
    if target is None and current == interval:
        if not desired and not engine.queue:
            target = 0
            status = f"运行中 · BTCUSDT {interval} · 等待新仓"
        return
    if current != interval or target * desired < 0 or (target and abs(desired) > abs(target)):
        raise HTTPException(409, "周期或持仓方向变化")
    if target == desired:
        return
    check(exchange, target)
    if snapshot(engine) != (current, desired):
        raise HTTPException(409, "下单前策略已变化")
    order = dict(instId=instrument, tdMode="isolated", posSide="net", ordType="market",
                 side="buy" if desired > target else "sell", reduceOnly=bool(target),
                 sz=str(Decimal(abs(desired-target))/100), clOrdId="ai"+uuid4().hex[:28])
    result = exchange("demo", "/api/v5/trade/order", order)[0]
    status = f"运行中 · 已提交 {order['side']} {order['sz']} 张 · {result['ordId']}"
    target = desired
    time.sleep(0.6)
    check(exchange, target)


def monitor(token, engine, interval, exchange, guard):
    while token is binding:
        time.sleep(1)
        with guard:
            if token is not binding:
                return
            try:
                sync(engine, interval, exchange)
            except Exception as exc:
                reason = exc.detail if isinstance(exc, HTTPException) else "状态异常"
                stop(f"已停止 · {reason}，请核对模拟订单和仓位")
