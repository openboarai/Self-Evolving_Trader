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
    monkeypatch.setattr(okx, "credentials", ("ONE", "secret", "test"))
    body = dict(mode="live", action="place", instrument="BTC-USDT", price="1", size="0.1",
                revision=okx.revision)
    def post(**changes):
        return client.post("/api/okx", json={**body, **changes}, headers={"origin": origin})

    assert client.post("/api/okx", json={**body, "mode":"demo"}).status_code == 403
    assert post(confirmation="实盘确认").status_code == 403
    body["live_enabled"] = True
    assert post().status_code == 403
    assert post(mode="demo", size="-1").status_code == 400
    assert post(action="account", revision="").status_code == 403
    assert not calls
    assert post(action="probe").json() == {"live":"余额查询通过", "demo":"余额查询通过"}
    assert [c[0]["x-simulated-trading"] for c in calls] == ["0","1"]
    assert post(price="1000",confirmation="实盘确认").status_code == 400
    assert post(mode="demo").json()["id"] == "123"
    headers, path, order = calls[-1]
    assert headers["x-simulated-trading"] == "1" and headers["OK-ACCESS-KEY"] == "ONE"
    assert order["tdMode"] == "cash" and order["ordType"] == "limit"
    assert post(action="cancel", order_id="123", confirmation="实盘确认").is_success
    assert calls[-1][0]["x-simulated-trading"] == "0" and calls[-1][1].endswith("cancel-order")
    assert post(action="account").is_success
    assert "orders-pending" in calls[-1][1]
    monkeypatch.setattr(okx.httpx, "request", lambda *a, **kw: httpx.Response(200, json={
        "code":"1", "data":[{"sCode":"51000", "sMsg":"invalid"}]}))
    assert post(mode="demo").status_code == 502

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
    monkeypatch.setattr(paper, "public", lambda path: tick)
    a = okx.Action(action="place", mode="paper", instrument="BTC-USDT-SWAP",
                   price="101", size="10", intent="openLong")
    paper.paper(a, "1")
    assert paper.read()["cash"] == 99998
    a.intent = "closeLong"
    paper.paper(a, "2")
    assert len(paper.read()["orders"]) == 1
    tick["bidPx"] = "110"
    b = paper.read()
    paper.match(b, a.instrument, tick)
    assert b["cash"] == 100001
    assert not b["orders"] and not b["positions"]
