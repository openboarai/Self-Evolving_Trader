import threading
import time
from types import SimpleNamespace as NS

import pytest

from web import okx_auto as demo, paper
from web.okx import Action
from web.paper_risk import match

SYMBOL = "BTC-USDT-SWAP"


def tick(price=100, **changes):
    return dict(dict(ts=int(time.time()*1000), askPx=price, bidPx=price, markPx=price, unit=.01,
                     tiers=[dict(maxSz=1000, mmr=.004, maxLever=100)]), **changes)


def engine():
    return NS(lock=threading.RLock(), source="binance", symbol="BTCUSDT", interval="1m",
              paused=False, switch_req=None, queue=[], forming={"time": time.time()}, tf_sec=60,
              runner=NS(done=False, state=NS(position=NS(side="sell", half_closed=False))))


@pytest.fixture
def local(monkeypatch, tmp_path):
    monkeypatch.setattr(paper, "FILE", tmp_path/"ledger.json")
    monkeypatch.setattr(paper, "follower", None)
    monkeypatch.setattr(paper, "warnings", {})
    monkeypatch.setattr(paper, "follow_status", "")
    monkeypatch.setattr(paper, "market", lambda *args: tick())
    return lambda action, **kwargs: paper.paper(Action(mode="paper", action=action, instrument=SYMBOL, **kwargs), "o")


def test_wait_for_flat(local, monkeypatch):
    e = engine()
    args = []
    monkeypatch.setattr(threading, "Thread", lambda **kw: NS(start=lambda: args.append(kw["args"])))
    a = Action(mode="paper", action="start", instrument=SYMBOL)
    result = paper.paper(a, "start", e)
    assert result["running"] and "等待策略空仓" in result["status"]
    _, interval, token, prev = args[0]
    assert prev is None
    for half in (False, True):
        e.runner.state.position.half_closed = half
        assert paper.follow_step(e, interval, prev, token) is None
        assert local("account")["fills"] == []
    e.runner.state.position = None
    assert paper.follow_step(e, interval, prev, token) == 0
    assert local("status")["running"]
    e.runner.state.position = NS(side="buy", half_closed=False)
    assert paper.follow_step(e, interval, 0, token) == 2
    assert len(local("account")["fills"]) == 1


def test_demo_wait(monkeypatch):
    e = engine()
    for name in ("binding","status","target"):
        monkeypatch.setattr(demo, name, getattr(demo,name))
    monkeypatch.setattr(threading, "Thread", lambda **kw: NS(start=lambda: None))
    def exchange(mode, path):
        assert mode == "demo" and "/trade/order" not in path.replace("orders-pending", "pending")
        return [dict(posMode="net_mode")] if path.endswith("config") else []
    demo.start(e, exchange, threading.Lock())
    demo.sync(e, "1m", exchange)
    assert demo.target is None
    e.runner.done = True
    demo.sync(e, "1m", exchange)
    assert demo.target == 0 and demo.binding


@pytest.mark.parametrize("intent,rate,amount", [
    ("openLong", .001, -.1), ("openShort", .001, .1),
    ("openLong", -.001, .1), ("openShort", -.001, -.1)])
def test_realized_funding_once(local, intent, rate, amount):
    local("place", intent=intent, price="100", size="100")
    b = paper.read()
    p = next(iter(b["positions"].values()))
    start = p["fundedThrough"]
    t = tick(100, ts=start+2, settlements=[(start-1, .3, 100), (start+1, rate, 100)])
    match(b, SYMBOL, t)
    paper.save(b)
    b = paper.read()
    match(b, SYMBOL, t)
    assert b["funding"] == pytest.approx(amount)
    assert next(iter(b["positions"].values()))["cost"] == pytest.approx(20+amount)
    assert b["fees"] == pytest.approx(.05)


@pytest.mark.parametrize("intent,mark", [("openLong", 79), ("openShort", 121)])
def test_liquidate_paused_and_no_quote(local, monkeypatch, intent, mark):
    local("place", intent=intent, price="100", size="100")
    local("pause")
    monkeypatch.setattr(paper, "market", lambda *args: tick(mark, askPx=100, bidPx=100))
    paper.monitor_once()
    b = local("account")
    assert not b["positions"] and b["liquidations"] == 1
    assert b["cash"] == pytest.approx(100000-20-.05)
    assert b["fills"][0]["kind"] == "liquidation"


def test_funding_can_trigger_liquidation(local):
    local("place", intent="openLong", price="100", size="100")
    b = paper.read()
    start = b["positions"][SYMBOL+" 多"]["markTime"]
    match(b, SYMBOL, tick(80.4, ts=start+1,settlements=[(start+1,.001,100)]))
    assert not b["positions"] and b["liquidations"] == 1


def test_spot_fee_and_paused_reset(local, monkeypatch):
    monkeypatch.setattr(paper,"market",lambda *args: tick(100,unit=1))
    a=Action(mode="paper",instrument="BTC-USDT",action="place",side="buy",price="100",size="1")
    paper.paper(a, "s")
    b = local("account")
    assert b["positions"]["BTC-USDT 多"]["pos"] == pytest.approx(.999)
    assert b["fees"] == pytest.approx(.1)
    assert b["equity"] == pytest.approx(99999.9)
    local("reset")
    assert local("account")["fees"] == 0


def test_tier_reduction_and_no_duplicate(local):
    local("place", intent="openLong", price="100", size="100")
    b=paper.read()
    t=tick(81,tiers=[dict(maxSz=50,mmr=.004),dict(maxSz=100,mmr=.014)])
    match(b, SYMBOL, t)
    assert b["positions"][SYMBOL+" 多"]["pos"] == 50
    assert b["liquidations"] == 1
    match(b, SYMBOL, t)
    assert b["liquidations"] == 1


@pytest.mark.parametrize("delay", ["queue", "missing", "expired", "paused", "startup"])
def test_follow_waits_for_strategy_sync(local, monkeypatch, delay):
    e = engine()
    if delay == "queue":
        e.queue = [1, 2]
    elif delay == "missing":
        e.forming = None
    elif delay == "expired":
        e.forming["time"] -= 120
    elif delay == "paused":
        e.paused = True
    else:
        e.runner = None
    args = []
    monkeypatch.setattr(threading, "Thread", lambda **kw: NS(start=lambda: args.append(kw["args"])))
    a = Action(mode="paper", action="start", instrument=SYMBOL)
    state = paper.paper(a, "start", e)
    assert state["running"] and "等待同步" in state["status"]
    assert paper.paper(a, "again", e)["running"] and len(args) == 1
    _, interval, token, prev = args[0]
    assert paper.follow_step(e, interval, prev, token) is None
    e = engine()
    assert paper.follow_step(e, interval, None, token) is None
    assert "等待策略空仓" in local("status")["status"]
    e.runner.done = True
    assert paper.follow_step(e, interval, None, token) == 0
    e.queue = [1, 2, 3]
    e.runner.done = False
    assert paper.follow_step(e, interval, 0, token) == 0
    assert local("status")["running"] and not paper.read()["fills"]
    e.queue.clear()
    assert paper.follow_step(e, interval, 0, token) == -2
    assert len(paper.read()["fills"]) == 1


def test_wrong_source_reports_actual_market(local):
    e = engine()
    e.source = "binance_spot"
    with pytest.raises(paper.HTTPException) as error:
        paper.paper(Action(mode="paper", action="start", instrument=SYMBOL), "start", e)
    assert "binance_spot" in error.value.detail and "无需币安密钥" in error.value.detail
    assert not local("status")["running"]
