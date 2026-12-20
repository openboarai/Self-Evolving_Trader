import base64
import hmac
import json
import httpx
from fastapi import FastAPI
from fastapi.testclient import TestClient
from web import okx


def test_okx(monkeypatch):
    app = FastAPI()
    app.include_router(okx.router)
    origin = "http://127.0.0.1:8777"
    client = TestClient(app, base_url=origin, client=("127.0.0.1", 50000))
    calls = []

    def fake(method, url, content, headers, **kwargs):
        path = url.split(".com")[1]
        msg = headers["OK-ACCESS-TIMESTAMP"] + method + path + content
        assert headers["OK-ACCESS-SIGN"] == base64.b64encode(hmac.digest(b"secret", msg.encode(), "sha256")).decode()
        calls.append((headers, path, json.loads(content or "{}")))
        return httpx.Response(200, json={"code": "0", "data": [{"ordId": "123", "sCode":"0"}]})

    monkeypatch.setattr(okx.httpx, "request", fake)
    monkeypatch.setattr(okx, "sessions", {"live": (("ONE", "secret", "test"), "L"),
                                          "demo": (("TWO", "secret", "test"), "D")})
    body = dict(mode="live", action="place", instrument="BTC-USDT", price="1", size="0.1",
                revision="L")
    def post(**changes):
        return client.post("/api/okx", json={**body, **changes}, headers={"origin": origin})

    assert client.post("/api/okx", json={**body, "mode":"demo"}).status_code == 403
    assert post(confirmation="实盘确认").status_code == 403
    body["live_enabled"] = True
    assert post().status_code == 403
    assert post(mode="demo", size="-1").status_code == 400
    assert post(action="account", revision="").status_code == 403
    assert not calls
    assert post(mode="demo", action="probe").status_code == 403
    assert post(action="probe").is_success
    assert post(mode="demo", revision="D", action="probe").is_success
    assert [c[0]["OK-ACCESS-KEY"] for c in calls] == ["ONE", "TWO"]
    assert [c[0]["x-simulated-trading"] for c in calls] == ["0","1"]
    assert post(price="1000",confirmation="实盘确认").status_code == 400
    assert post(mode="demo", revision="D").json()["id"] == "123"
    headers, path, order = calls[-1]
    assert headers["x-simulated-trading"] == "1" and headers["OK-ACCESS-KEY"] == "TWO"
    assert order["tdMode"] == "cash" and order["ordType"] == "limit"
    assert post(action="cancel", order_id="123", confirmation="实盘确认").is_success
    assert calls[-1][0]["x-simulated-trading"] == "0" and calls[-1][1].endswith("cancel-order")
    assert post(action="account").is_success
    assert "orders-pending" in calls[-1][1]
    monkeypatch.setattr(okx.httpx, "request", lambda *a, **kw: httpx.Response(200, json={
        "code":"1", "data":[{"sCode":"51000", "sMsg":"invalid"}]}))
    assert post(mode="demo", revision="D").status_code == 502

def test_contract_directions():
    for intent, side, position in [
        ("openLong", "buy", "long"), ("closeLong", "sell", "long"),
        ("openShort", "sell", "short"), ("closeShort", "buy", "short"),
    ]:
        a = okx.Action(mode="demo", action="place", instrument="BTC-USDT-SWAP",
                       intent=intent, margin="cross")
        assert okx.contract_fields(a, "long_short_mode") == {
            "side": side, "posSide": position, "tdMode": "cross"}
        net = okx.contract_fields(a, "net_mode")
        assert net["side"] == side and net["posSide"] == "net"
        assert net.get("reduceOnly", False) == intent.startswith("close")


def test_paper(monkeypatch, tmp_path):
    from web import paper
    import time
    monkeypatch.setattr(paper, "FILE", tmp_path / "book.json")
    monkeypatch.setattr(paper, "unit", lambda symbol: 0.01)
    tick = dict(askPx="100", bidPx="99", ts=str(time.time()*1000).split(".")[0])
    tick.update(markPx=100, unit=.01, tiers=[dict(mmr=.004, maxSz=1000, maxLever=100)])
    monkeypatch.setattr(paper, "market", lambda symbol: tick)
    a = okx.Action(action="place", mode="paper", instrument="BTC-USDT-SWAP",
                   price="101", size="10", intent="openLong")
    paper.paper(a, "1")
    assert round(paper.read()["cash"], 6) == 99997.995
    a.intent = "closeLong"
    paper.paper(a, "2")
    assert len(paper.read()["orders"]) == 1
    tick["bidPx"] = "110"
    b = paper.read()
    paper.match(b, a.instrument, tick)
    assert round(b["cash"], 6) == 100000.09298
    assert b["fills"][0]["kind"] == "maker" and b["fills"][0]["fill"] == 101
    assert not b["orders"] and not b["positions"]

def test_okx_diagnostics(monkeypatch):
    import pytest
    from fastapi import HTTPException, Response

    def timeout(*args, **kwargs):
        raise httpx.ConnectTimeout("sensitive")

    monkeypatch.setattr(httpx, "request", timeout)
    for method in ("GET", "POST"):
        with pytest.raises(HTTPException) as error:
            okx.request_rows(method, "/api/v5/account/balance", "", {})
        detail = error.value.detail
        assert "balance 连接超时" in detail and "sensitive" not in detail
        assert ("核对" in detail) == (method == "POST")

    monkeypatch.setattr(httpx, "request", lambda *a, **kw: httpx.Response(403, text="<html>"))
    with pytest.raises(HTTPException) as error:
        okx.connectivity(Response())
    assert "HTTP 403" in error.value.detail


def test_vault():
    import pytest
    pytest.importorskip("Cryptodome")
    keys = ("example-key", "example-secret", "phrase")
    token = okx.vault("example-password", keys=keys)
    assert keys[0] not in token
    assert okx.vault("example-password", token=token) == keys
    with pytest.raises(okx.HTTPException):
        okx.vault("other-password", token=token)


def test_auto_demo(monkeypatch):
    from web import okx_auto as auto
    from types import SimpleNamespace as Obj
    import threading
    import time
    pos = Obj(side="buy", half_closed=False)
    engine = Obj(lock=threading.Lock(), source="binance", symbol="BTCUSDT", interval="1m",
                 paused=False, switch_req=None, queue=[], forming={"time": time.time()}, tf_sec=60,
                 runner=Obj(done=False, state=Obj(position=pos)))
    monkeypatch.setattr(auto, "target", 0)
    monkeypatch.setattr(auto, "status", "")
    monkeypatch.setattr(auto.time, "sleep", lambda _: None)
    orders = []
    held = 0

    def exchange(mode, path, order=None):
        nonlocal held
        assert mode == "demo"
        if "positions" in path:
            return [dict(pos=str(held), mgnMode="isolated", posSide="net")]
        if "orders-pending" in path:
            return []
        orders.append(order)
        held += float(order["sz"]) * (1 if order["side"] == "buy" else -1)
        return [{"ordId": "test"}]

    auto.sync(engine, "1m", exchange)
    auto.sync(engine, "1m", exchange)
    pos.half_closed = True
    auto.sync(engine, "1m", exchange)
    engine.runner.done = True
    auto.sync(engine, "1m", exchange)
    assert [(o["side"], o["sz"], o["reduceOnly"]) for o in orders] == [
        ("buy", "0.02", False), ("sell", "0.01", True), ("sell", "0.01", True)]
    assert held == 0


def test_environment_isolation(monkeypatch):
    import pytest
    monkeypatch.setattr(okx, "sessions", {})
    def call(env, action, **kw):
        return okx.private_action(okx.Action(mode=env, action=action, instrument="BTC-USDT", **kw))
    demo = call("demo", "save", keys=["demo", "s", "p"])
    live = call("live", "save", keys=["live", "s", "p"])
    with pytest.raises(okx.HTTPException):
        call("live", "clear", revision=demo["revision"])
    with pytest.raises(okx.HTTPException):
        call("live", "stop", revision=live["revision"])
    call("live", "clear", revision=live["revision"])
    assert okx.sessions["demo"] == (("demo", "s", "p"), demo["revision"])
    assert not okx.sessions["live"][0]
    assert call("demo", "status", revision=demo["revision"])["running"] is False


def test_bound_vault(monkeypatch):
    import pytest
    pytest.importorskip("Cryptodome")
    monkeypatch.setattr(okx, "sessions", {})
    a = okx.Action(mode="demo", action="save", instrument="BTC-USDT",
                   keys=["dummy", "test", "fake"], password="test-password")
    a.token = okx.private_action(a)["token"]
    a.mode, a.action, a.keys = "live", "unlock", None
    with pytest.raises(okx.HTTPException):
        okx.private_action(a)
    assert "live" not in okx.sessions
    a.mode = "demo"
    assert okx.private_action(a)["configured"]


def test_local_follow(monkeypatch, tmp_path):
    from web import paper
    import time
    import threading
    import pytest
    from types import SimpleNamespace as Obj
    token = object()
    monkeypatch.setattr(paper, "FILE", tmp_path / "local.json")
    monkeypatch.setattr(paper, "follower", token)
    monkeypatch.setattr(paper, "follow_status", "")
    monkeypatch.setattr(paper, "unit", lambda symbol: 0.01)
    monkeypatch.setattr(paper, "market", lambda symbol: dict(askPx="100", bidPx="99", ts=int(time.time()*1000),
                        unit=.01, markPx=100, tiers=[dict(mmr=.004, maxSz=1000, maxLever=100)]))
    pos = Obj(side="sell", half_closed=False)
    engine = Obj(lock=threading.Lock(), source="binance", symbol="BTCUSDT", interval="1m",
                 paused=False, switch_req=None, queue=[], forming={"time": time.time()}, tf_sec=60,
                 runner=Obj(done=False, state=Obj(position=pos)))
    a = okx.Action(mode="paper", action="reset", instrument=paper.instrument)
    with pytest.raises(okx.HTTPException):
        paper.paper(a, "1")
    assert paper.follow_step(engine, "1m", 0, token) == -2
    assert paper.follow_step(engine, "1m", -2, token) == -2
    pos.half_closed = True
    assert paper.follow_step(engine, "1m", -2, token) == -1
    engine.runner.done = True
    assert paper.follow_step(engine, "1m", -1, token) == 0
    assert not paper.read()["positions"] and len(paper.read()["fills"]) == 3
    a.action = "pause"
    assert paper.paper(a, "1")["paused"] and not paper.follower
    a.action = "reset"
    paper.paper(a, "1")
    assert paper.read()["paused"]
    a.action = "resume"
    assert not paper.paper(a, "1")["paused"]
