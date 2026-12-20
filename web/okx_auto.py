"""Mirror a single running BTC strategy into OKX demo. Never route to live."""
import time
import threading
from decimal import Decimal
from uuid import uuid4
from fastapi import HTTPException
from web import okx_store

instrument = "BTC-USDT-SWAP"
binding = None
status = "未开启"
target = 0
journal = None


def stop(reason="已停止，请在模拟账户核对剩余仓位"):
    global binding, status, journal
    if journal is not None:
        okx_store.write("follow", {"enabled": False})
        journal = None
    binding = None
    status = reason


class SyncPending(HTTPException):
    """Temporary strategy state; local followers can wait without trading."""

    def __init__(self, reason, reconnect=False):
        self.reconnect = reconnect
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
            raise SyncPending(f"策略正在处理 {len(engine.queue)} 根 K 线，同步后自动继续", len(engine.queue) > 1)
        if not engine.forming or not -5 <= time.time() - engine.forming["time"] <= engine.tf_sec + 15:
            raise SyncPending("等待最新行情，恢复后自动继续", True)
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


def checkpoint(**updates):
    global journal
    if journal is not None:
        updated = dict(journal, **updates)
        okx_store.write("follow", updated)
        journal = updated


def episode(engine):
    return getattr(engine.runner, "episode_id", None)


def restore(engine, exchange, guard, configured):
    global journal, status, binding, target
    try:
        saved = okx_store.load("follow")
        if not saved or not saved["enabled"]:
            if saved and saved.get("blocked"):
                journal = saved
                status = "已暂停，请核对模拟订单和仓位后点停止跟单解除保护"
            return
        journal = saved
        if not configured or engine is None:
            status = "已暂停，缺少模拟密钥或单市场策略"
            return
        target = saved["target"]
        status = "正在核对模拟账户和策略持仓"
        binding = object()
        threading.Thread(target=monitor, args=(binding, engine, saved["interval"], exchange, guard, True),
                         daemon=True).start()
    except Exception:
        binding = None
        journal = {"blocked": True}
        status = "恢复记录不可用，已暂停。核对后点停止跟单解除保护"


def reconcile(engine, interval, exchange):
    global target, status
    current, held = snapshot(engine, local=True)
    if current != interval:
        raise HTTPException(409, "策略周期已变更")
    config = exchange("demo", "/api/v5/account/config")[0]
    if config.get("uid") != journal["uid"] or config.get("posMode") != "net_mode":
        raise HTTPException(409, "模拟账户或持仓模式变化")
    pending = journal.get("pending")
    expected = journal["target"]
    if pending:
        row = exchange("demo", "/api/v5/trade/order?instId=" + instrument + "&clOrdId=" + pending["id"])[0]
        if (row.get("clOrdId") != pending["id"] or row.get("instId") != instrument
                or row.get("state") != "filled"
                or Decimal(row["accFillSz"]) != Decimal(pending["size"])):
            raise HTTPException(409, "上次订单未确认完全成交，禁止重发")
        expected = pending["desired"]
    check(exchange, expected or 0)
    if snapshot(engine, local=True) != (current, held):
        raise SyncPending("等待策略状态稳定")
    if expected and (held != expected or not journal.get("episode") or episode(engine) != journal["episode"]):
        raise HTTPException(409, "策略与模拟持仓不一致")
    target = expected or (None if held else 0)
    checkpoint(target=target, pending=None)
    status = "已重连 · 仓位已核对" if target is not None else "已重连 · 等待策略空仓"


def start(engine, exchange, guard, *, durable=False):
    global binding, target, status, journal
    if journal is not None:
        raise HTTPException(409, "跟单已开启或存在待核对记录，请先核对并停止跟单")
    if binding:
        raise HTTPException(409, "已在跟单")
    interval, held = snapshot(engine)
    config = exchange("demo", "/api/v5/account/config")[0]
    if config["posMode"] != "net_mode":
        raise HTTPException(409, "模拟账户需使用单向持仓模式")
    check(exchange, 0)
    current, held = snapshot(engine)
    if current != interval:
        raise HTTPException(409, "策略已变化，请重新开启")
    target = None if held or engine.queue or not engine.runner else 0
    if durable:
        if not config.get("uid"):
            raise HTTPException(409, "无法确认模拟账户")
        record = dict(enabled=True, interval=interval, uid=config["uid"], target=target, pending=None, episode=None)
        okx_store.write("follow", record)
        journal = record
    binding = object()
    status = "已开启 · 等待策略空仓，再跟下一笔新仓" if target is None else f"运行中 · BTCUSDT {interval} · 等待新仓"
    threading.Thread(target=monitor, args=(binding, engine, interval, exchange, guard), daemon=True).start()


def sync(engine, interval, exchange):
    global target, status
    if len(engine.queue) == 1 and not engine.paused and not engine.switch_req:
        return
    current, desired = snapshot(engine, local=True)
    if target is None and current == interval:
        if not desired and not engine.queue:
            checkpoint(target=0)
            target = 0
            status = f"运行中 · BTCUSDT {interval} · 等待新仓"
        return
    if current != interval or target * desired < 0 or (target and abs(desired) > abs(target)):
        raise HTTPException(409, "周期或持仓方向变化")
    if target == desired:
        return
    check(exchange, target)
    if snapshot(engine, local=True) != (current, desired):
        raise HTTPException(409, "下单前策略已变化")
    order = dict(instId=instrument, tdMode="isolated", posSide="net", ordType="market",
                 side="buy" if desired > target else "sell", reduceOnly=bool(target),
                 sz=str(Decimal(abs(desired-target))/100), clOrdId="ai"+uuid4().hex[:28])
    checkpoint(pending=dict(id=order["clOrdId"], desired=desired, size=order["sz"]), episode=episode(engine))
    result = exchange("demo", "/api/v5/trade/order", order)[0]
    status = f"运行中 · 已提交 {order['side']} {order['sz']} 张 · {result['ordId']}"
    time.sleep(0.6)
    check(exchange, desired)
    checkpoint(target=desired, pending=None)
    target = desired


def transient(exc):
    if not isinstance(exc, HTTPException) or exc.status_code != 502:
        return False
    code = str(exc.detail).split(" ")[1:2]
    return not code or not code[0].isdigit() or code[0] in ("50011", "50013", "50026")


def monitor(token, engine, interval, exchange, guard, recovering=False):
    global status, binding
    delay = 1
    next_check = time.monotonic() + 30
    while token is binding:
        time.sleep(delay)
        with guard:
            if token is not binding:
                return
            try:
                if recovering:
                    reconcile(engine, interval, exchange)
                    recovering = False
                elif time.monotonic() >= next_check:
                    check(exchange, target or 0)
                    next_check = time.monotonic() + 30
                else:
                    sync(engine, interval, exchange)
                delay = 1
            except SyncPending as exc:
                recovering = recovering or exc.reconnect
                status = "等待同步 · " + exc.detail
                delay = 1
            except Exception as exc:
                if transient(exc) and journal is not None:
                    recovering = True
                    delay = min(30, delay * 2)
                    status = f"连接中断 · {delay} 秒后重连并核对持仓"
                    continue
                reason = exc.detail if isinstance(exc, HTTPException) else "状态异常"
                binding = None
                status = f"已暂停 · {reason}，请核对模拟订单和仓位后点停止跟单"
                checkpoint(enabled=False, blocked=True)
                return
