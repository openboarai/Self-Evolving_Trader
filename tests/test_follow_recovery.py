"""Recovery tests use temporary ledgers and simulated exchange responses only."""
import threading
import time
from types import SimpleNamespace as NS

import pytest
from fastapi import HTTPException
from web import okx, okx_auto as auto, okx_store as store, paper


@pytest.fixture
def sandbox(tmp_path, monkeypatch):
    pytest.importorskip("Cryptodome")
    monkeypatch.delenv("TRADER_MASTER_FILE", raising=False)
    monkeypatch.setattr(store, "DATA", tmp_path/"vault")
    monkeypatch.setattr(store, "MASTER", tmp_path/"private"/"key")
    for key in ("sessions", "stored", "store_errors"):
        monkeypatch.setattr(okx, key, set() if key == "store_errors" else {})
    for key, value in dict(binding=None, journal=None, status="", target=0).items():
        monkeypatch.setattr(auto, key, value)
    monkeypatch.setattr(paper, "FILE", tmp_path/"book.json")
    monkeypatch.setattr(paper, "follower", None)
    monkeypatch.setattr(paper, "follow_status", "")
    threads = []
    monkeypatch.setattr(threading, "Thread", lambda **kw: NS(start=lambda: threads.append(kw)))
    engine = NS(lock=threading.RLock(), source="binance", symbol="BTCUSDT", interval="1m",
                paused=False, switch_req=None, queue=[], forming={"time":time.time()}, tf_sec=60,
                runner=NS(episode_id="episode-1", done=False, state=NS(position=None)))
    return engine, threads


def api(action, **kw):
    return okx.private_action(okx.Action(mode="demo", instrument=auto.instrument, action=action, **kw))


def test_vault_restart_and_clear(sandbox):
    password = "example-admin-password"
    keys = ["example-api-key","example-secret","example-passphrase"]
    first = api("save", persist=True, password=password, keys=keys)
    assert first["saved"] and not first["token"]
    raw = (store.DATA/"demo.sealed").read_bytes()
    assert all(item.encode() not in raw for item in keys+[password])
    okx.sessions.clear()
    okx.stored.clear()
    okx.restore_service(sandbox[0])
    assert okx.sessions["demo"][0] == tuple(keys)
    assert not api("storage", revision=first["revision"])["authorized"]
    for action,kw in (("save",dict(keys=keys)),("unlock",dict(password="another-password")),
                      ("clear",dict(revision=first["revision"]))):
        with pytest.raises(HTTPException):
            api(action, **kw)
    unlocked = api("unlock", password=password)
    api("clear", revision=unlocked["revision"])
    assert store.load("demo") is None


def test_tampered_store_fails_closed(sandbox):
    store.write("demo", {"keys":["example"], "token":"testing"})
    (store.DATA/"live.sealed").write_bytes((store.DATA/"demo.sealed").read_bytes())
    with pytest.raises(ValueError):
        store.load("live")
    store.MASTER.unlink()
    okx.restore_service(sandbox[0])
    assert api("storage")["error"] and not okx.sessions
    assert not store.MASTER.exists()


def test_local_restart(sandbox):
    engine, threads = sandbox
    def call(action):
        return paper.paper(okx.Action(mode="paper", instrument=auto.instrument, action=action), "t", engine)
    call("start")
    paper.follower = None
    paper.restore(engine)
    paper.restore(engine)
    assert len(threads) == 2 and threads[-1]["args"][-1] is True
    token = paper.follower
    engine.runner.state.position = NS(side="buy",half_closed=False)
    assert paper.reconcile(engine, "1m", token) is None
    b = paper.read()
    b["follow"].update(expected=2, episode="episode-1")
    b["positions"][auto.instrument+" 多"] = dict(pos=.02)
    paper.save(b)
    assert paper.reconcile(engine,"1m",token) == 2
    engine.runner.episode_id = "different"
    with pytest.raises(HTTPException):
        paper.reconcile(engine,"1m",token)
    call("stop")
    paper.restore(engine)
    assert not paper.follower and not paper.read()["follow"]["enabled"]


def test_unknown_submission_never_repeated(sandbox, monkeypatch):
    engine, threads = sandbox
    submitted = []
    state = dict(uid="a", pending=False, pos="0", order="filled")
    def exchange(env, path, body=None):
        assert env == "demo"
        if path.endswith("config"):
            return [dict(uid=state["uid"],posMode="net_mode")]
        if "orders-pending" in path:
            return [{}] if state["pending"] else []
        if "positions?" in path:
            return [dict(pos=state["pos"],mgnMode="isolated",posSide="net")]
        if body:
            assert store.load("follow")["pending"]["id"] == body["clOrdId"]
            submitted.append(body)
            state["pos"] = ".02"
            raise HTTPException(502, "OKX order 请求超时")
        assert submitted[0]["clOrdId"] in path
        return [dict(clOrdId=submitted[0]["clOrdId"],instId=auto.instrument,
                     state=state["order"],accFillSz="0.02")]
    auto.start(engine,exchange,okx.guard,durable=True)
    engine.runner.state.position = NS(side="buy",half_closed=False)
    with pytest.raises(HTTPException):
        auto.sync(engine,"1m",exchange)
    auto.binding = auto.journal = None
    auto.restore(engine,exchange,okx.guard,True)
    assert threads[-1]["args"][-1] is True
    for field, invalid in (("uid","b"),("pos","0"),("pending",True),("order","partially_filled")):
        old = state[field]
        state[field] = invalid
        with pytest.raises(HTTPException):
            auto.reconcile(engine,"1m",exchange)
        state[field] = old
    auto.reconcile(engine,"1m",exchange)
    auto.sync(engine,"1m",exchange)
    assert len(submitted) == 1 and auto.target == 2
    assert store.load("follow")["pending"] is None
    auto.stop()
    assert not store.load("follow")["enabled"]


def test_demo_backoff_recovers_without_chasing_entry(sandbox, monkeypatch):
    engine, threads = sandbox
    calls, delays = [], []
    def exchange(env, path, body=None):
        assert env == "demo" and body is None
        calls.append(path)
        if path.endswith("config"):
            return [dict(uid="user",posMode="net_mode")]
        return []
    auto.start(engine,exchange,okx.guard,durable=True)
    calls.clear()
    engine.runner.state.position = NS(side="buy",half_closed=False)
    def offline(env, path, body=None):
        if len(delays) <= 2:
            raise HTTPException(502, "OKX positions 连接超时")
        return exchange(env, path, body)
    def sleep(seconds):
        delays.append(seconds)
        if len(delays) == 5:
            auto.binding = None
        assert len(delays) <= 5
    monkeypatch.setattr(auto.time,"sleep",sleep)
    auto.monitor(auto.binding, engine,"1m",offline,okx.guard)
    assert delays == [1,2,4,1,1]
    assert auto.target is None and store.load("follow")["target"] is None
    assert any("positions?" in path for path in calls)


def test_pause_prevents_local_restart(sandbox):
    engine, threads = sandbox
    for action in ("start", "pause"):
        paper.paper(okx.Action(mode="paper", action=action, instrument=auto.instrument), "test", engine)
    assert paper.read()["paused"] and not paper.read()["follow"]["enabled"]
    paper.restore(engine)
    assert paper.follower is None and len(threads) == 1


def test_nas_credentials_without_admin_password(sandbox):
    keys = ["test-key", "test-secret", "test-passphrase"]
    first = api("save", persist=True, keys=keys)
    assert first["saved"] and not first["token"]
    assert "token" not in store.load("demo")
    okx.sessions.clear()
    okx.stored.clear()
    okx.restore_service(sandbox[0])
    for action, args in [("unlock", {"keys": keys[:2]+["wrong"]}),
                         ("unlock", {"token": okx.vault("example-password", keys=keys), "password": "example-password"}),
                         ("save", {"keys": keys}), ("clear", {})]:
        with pytest.raises(HTTPException):
            api(action, **args)
    current = api("unlock", keys=keys)["revision"]
    assert current != first["revision"]
    assert api("storage", revision=current)["authorized"]
    api("clear", revision=current)
    assert store.load("demo") is None
