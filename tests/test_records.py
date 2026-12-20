import json
from types import SimpleNamespace

from web import live
from web.records import summarize


def step(action, t, **extra):
    return dict(t=t, decision=dict(action=action, side="buy", entry=100), extra=extra)


def test_order_lifecycle():
    steps = [step("place_stop", 1), step("place_limit", 2, applied=False),
             step("place_stop", 3), step("cancel", 4), step("place_limit", 5)]
    orders, trade = summarize("a", steps, False, None, None)
    assert [o["status"] for o in orders] == ["已替换", "已撤单", "挂单中"]
    assert trade is None
    steps.extend([step("filled", 6, filled_at=100, settled_at=7),
                  dict(step("hold", 8), position={"side": "buy", "half_closed": True}),
                  step("place_stop", 9, reverse_exit=True),
                  step("auto_exit", 10, exit=102)])
    orders, trade = summarize("a", steps, True, "反向平仓", 0.8)
    assert [o["status"] for o in orders[-2:]] == ["已成交", "已触发"]
    assert trade["half_closed"] and trade["t"] == 7 and trade["exit"] == 102
    assert trade["R"] == 0.8


def test_abandoned_and_zero_return():
    steps = [dict(step("filled", 1, filled_at=100), bar=[100, 101, 99, 100])]
    assert summarize("a", steps, True, "切换", None)[1]["status"] == "未结算"
    trade = summarize("a", steps, True, "超时平仓", 0)[1]
    assert trade["exit"] == 100 and trade["status"] == "已平仓"


def test_records_market_and_archive(tmp_path, monkeypatch):
    monkeypatch.setattr(live, "LIVE_EP_DIR", tmp_path)
    engine = live.LiveEngine("BTCUSDT", "15m", instance_id="m2", settings_path=None)
    for i in range(14):
        eid = f'live_m{3 if i == 13 else 2}_{i}'
        data = dict(episode_id=eid, symbol=engine.symbol if i != 12 else "ETHUSDT",
                    meta=dict(source=engine.source + "_live", interval="15m"),
                    steps=[step("place_limit", 1), step("filled", 2, filled_at=100)],
                    result_R=1)
        (tmp_path / (eid + ".json")).write_text(json.dumps(data))
    (tmp_path / "live_m2_99.json").write_text("bad")
    ep = SimpleNamespace(episode_id="live_m2_11", steps=[step("place_limit", 1)], outcome=None, result_R=None)
    engine.runner = SimpleNamespace(ep=ep, done=False)
    result = engine.records()
    assert len(result["orders"]) == 12 and len(result["trades"]) == 11
    assert result["skipped"] == 1 and result["orders"][0]["status"] == "挂单中"
