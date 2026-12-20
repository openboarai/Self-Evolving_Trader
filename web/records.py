"""按模拟局整理订单生命周期和已确认的交易，不读取模型推理内容。"""
import json
from functools import lru_cache


def summarize(eid, steps, finished, outcome, result):
    orders, trade, pending = [], None, None
    for step in steps:
        decision = step.get("decision") or {}
        action = decision.get("action")
        extra = step.get("extra") or {}
        pos = step.get("position") or {}
        t = extra.get("settled_at") or step.get("t")
        if action in ("place_stop", "place_limit") and extra.get("applied") is not False:
            if pending:
                pending.update(status="已替换", end=t)
            order = step.get("pending") or decision
            pending = {k: order.get(k) for k in ("side", "entry", "sl", "tp1", "tp2")}
            pending.update(ep=eid, t=t, status="挂单中", kind="突破" if action == "place_stop" else "限价",
                           reverse=bool(extra.get("reverse_exit")), reason=decision.get("reason"))
            orders.append(pending)
        elif action == "cancel" and pending and extra.get("applied") is not False:
            pending.update(status="已撤单", end=t, note=decision.get("reason"))
            pending = None
        elif action == "filled":
            trade = dict(ep=eid, t=t, side=pos.get("side") or (pending or {}).get("side"),
                         entry=extra.get("filled_at") or pos.get("entry"), status="持仓中",
                         reason=(pending or {}).get("reason"))
            if pending:
                pending.update(status="已成交", end=t)
                pending = None
        if trade and pos:
            trade.update({k: pos.get(k) for k in ("sl", "tp1", "tp2", "half_closed")})
        if action == "auto_exit" and trade:
            trade.update(exit=extra.get("exit"), end=t, note=extra.get("outcome"))
    if finished:
        last = steps[-1] if steps else {}
        end = (last.get("extra") or {}).get("settled_at") or last.get("t")
        if pending:
            triggered = pending["reverse"] and "反向" in (outcome or "")
            pending.update(status="已触发" if triggered else "已失效", end=end, note=outcome)
        if trade:
            trade.update(status="已平仓" if result is not None else "未结算", R=result, note=outcome or trade.get("note"))
            if outcome in ("超时平仓", "数据结束平仓") and last.get("bar"):
                trade.update(exit=last["bar"][3], end=end)
    return orders, trade


@lru_cache(maxsize=4096)
def archived(path, mtime_ns):
    # 修改时间参与缓存键，避免每次打开都解析完整的图表与 trace。
    data = json.loads(path.read_text(encoding="utf-8"))
    meta = data.get("meta", {})
    market = (meta.get("source"), data.get("symbol"), meta.get("interval", "15m"))
    return market, summarize(data["episode_id"], data["steps"], True, data.get("outcome"), data.get("result_R"))
