"""Local-only OKX V5 spot and derivatives console. No strategy execution."""
import base64
import hashlib
import hmac
import json
import threading
from pathlib import Path
from decimal import Decimal
from web.paper import paper, unit
import re
from datetime import datetime, timezone
from typing import Literal
from uuid import uuid4

import httpx
from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, Field

router = APIRouter(prefix="/api/okx")


guard = threading.Lock()
credentials = ()
revision = uuid4().hex


class Action(BaseModel):
    mode: Literal["demo", "live", "paper"]
    action: Literal["account", "place", "cancel", "reset", "save", "clear", "probe"]
    keys: list[str] | None = None
    capital: int = Field(default=100000, ge=1, le=1000000000)
    leverage: int = Field(default=5, ge=1, le=125)
    live_enabled: bool = False
    revision: str = ""
    max_order: int = Field(default=50, ge=1, le=1000000)
    max_leverage: int = Field(default=2, ge=1, le=125)
    instrument: str = Field(pattern=r"^[A-Z0-9]{1,20}-[A-Z0-9]{1,20}(-SWAP|-[0-9]{6})?$")
    side: Literal["buy", "sell"] = "buy"
    margin: Literal["cross", "isolated"] = "isolated"
    intent: Literal["openLong", "openShort", "closeLong", "closeShort"] | None = None
    price: str = ""
    size: str = ""
    order_id: str = ""
    confirmation: str = ""


def exchange(mode, path, payload=None):
    if not credentials:
        raise HTTPException(409, "请先编辑并应用 API 密钥")
    key, secret, phrase = credentials
    stamp = datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    method = "GET" if payload is None else "POST"
    body = "" if payload is None else json.dumps(payload, separators=(",", ":"))
    signature = hmac.new(secret.encode(), (stamp + method + path + body).encode(),
                         hashlib.sha256).digest()
    headers = {"OK-ACCESS-KEY": key, "OK-ACCESS-PASSPHRASE": phrase,
               "OK-ACCESS-TIMESTAMP": stamp, "Content-Type": "application/json",
               "OK-ACCESS-SIGN": base64.b64encode(signature).decode(),
               "x-simulated-trading": "1" if mode == "demo" else "0"}
    try:
        res = httpx.request(method, "https://www.okx.com" + path, content=body,
                            headers=headers, timeout=10, follow_redirects=False)
        data = res.json()
        rows = data.get("data") or []
        first = rows[0] if rows else {}
        if not res.is_success or data.get("code") != "0" or first.get("sCode", "0") != "0":
            code = first.get("sCode") or data.get("code")
            raise HTTPException(502, f"OKX {code} {first.get('sMsg') or data.get('msg', '')}")
        if not rows and "orders-pending" not in path and "/account/positions?" not in path:
            raise ValueError()
        return rows
    except (httpx.HTTPError, ValueError, AttributeError, TypeError, KeyError):
        raise HTTPException(502, "OKX 响应异常，请核对交易所订单记录后再操作") from None


def contract_fields(a, position_mode):
    if not a.intent:
        raise HTTPException(400, "请指定开平仓方向")
    closing = a.intent.startswith("close")
    long = a.intent.endswith("Long")
    fields = {"tdMode": a.margin, "side": "buy" if long != closing else "sell"}
    if position_mode == "long_short_mode":
        fields["posSide"] = "long" if long else "short"
    elif position_mode == "net_mode":
        fields["posSide"] = "net"
        if closing:
            fields["reduceOnly"] = True
    else:
        raise HTTPException(409, "无法确认 OKX 持仓模式")
    return fields


@router.post("")
def console(a: Action, request: Request, response: Response):
    host = request.headers.get("host", "")
    origin = request.headers.get("origin", "")
    if origin not in ("http://" + host, "https://" + host):
        raise HTTPException(403, "需要同源访问")
    access = Path(__file__).resolve().parents[1] / "data" / "okx-access.txt"
    if access.exists():
        allowed, _, token = access.read_text(encoding="utf8").strip().partition("\n")
        supplied = request.headers.get("x-trader-access", "")
        if origin != allowed or len(token) < 32 or not hmac.compare_digest(token.encode(), supplied.encode()):
            raise HTTPException(403, "请核对 NAS 地址和访问码（data/okx-access.txt 第二行）")
    elif host not in ("localhost:8777", "127.0.0.1:8777") or not request.client or request.client.host not in ("127.0.0.1", "::1"):
        raise HTTPException(403, "未启用 NAS 访问")
    response.headers["Cache-Control"] = "no-store"
    if a.action == "place":
        if not all(re.fullmatch(r"[0-9]{1,16}(?:\.[0-9]{1,18})?", x) and Decimal(x) > 0
                   for x in (a.price, a.size)):
            raise HTTPException(400, "价格和数量须为正数")
        if bool(a.intent) != (a.instrument.count("-") == 2):
            raise HTTPException(400, "合约方向与产品不匹配")
    if a.mode == "paper" and a.action in ("reset", "place", "account", "cancel"):
        return paper(a, uuid4().hex)
    if a.action == "reset":
        raise HTTPException(400, "仅支持重置本地模拟")
    with guard:
        return private_action(a)


def private_action(a):
    global credentials, revision
    if a.action in ("save", "clear"):
        keys = tuple(x.strip() for x in a.keys or [])
        if a.action == "save" and (len(keys) != 3 or not all(
                x and x.isascii() and x.isprintable() and len(x) <= 256 for x in keys)):
            raise HTTPException(400, "请完整填写三项密钥")
        credentials = keys if a.action == "save" else ()
        revision = uuid4().hex
        return {"configured": bool(credentials)}
    if a.action == "probe":
        result = {}
        for env in ("live", "demo"):
            try:
                exchange(env, "/api/v5/account/balance")
                result[env] = "余额查询通过"
            except HTTPException as exc:
                result[env] = exc.detail
        return result
    enabled = a.mode == "demo" or a.live_enabled
    kind = "SPOT"
    if a.instrument.count("-") == 2:
        kind = "SWAP" if a.instrument.endswith("-SWAP") else "FUTURES"
    if a.action == "account":
        account = exchange(a.mode, "/api/v5/account/balance")[0]
        orders = exchange(a.mode, "/api/v5/trade/orders-pending?instType=" + kind + "&instId=" + a.instrument)
        positions = []
        position_mode = None
        if kind != "SPOT":
            position_mode = exchange(a.mode, "/api/v5/account/config")[0]["posMode"]
            positions = exchange(a.mode, "/api/v5/account/positions?instId=" + a.instrument)
        return {"enabled": enabled, "revision": revision, "positionMode": position_mode,
                "positions": [{k: row.get(k) for k in ("posSide", "pos", "avgPx", "upl", "lever", "mgnMode")}
                              for row in positions], "equity": account.get("totalEq"),
                "assets": [{k: row.get(k) for k in ("ccy", "availBal", "cashBal")}
                           for row in account.get("details", [])],
                "orders": [{k: row.get(k) for k in ("ordId", "side", "px", "sz", "accFillSz", "posSide", "tdMode")}
                           for row in orders]}
    if a.revision != revision:
        raise HTTPException(409, "密钥已变更，请重新刷新账户")
    if not enabled or (a.mode == "live" and a.confirmation != "实盘确认"):
        raise HTTPException(403, "实盘未开启或未确认")
    if a.action == "cancel":
        if not re.fullmatch("[0-9]{1,32}", a.order_id):
            raise HTTPException(400, "订单号无效")
        result = exchange(a.mode, "/api/v5/trade/cancel-order",
                          {"instId": a.instrument, "ordId": a.order_id})
    else:
        fields = {"tdMode": "cash", "side": a.side}
        if kind != "SPOT":
            config = exchange(a.mode, "/api/v5/account/config")[0]
            fields = contract_fields(a, config.get("posMode"))
        elif a.intent:
            raise HTTPException(400, "现货不支持合约方向")
        opening = a.intent.startswith("open") if a.intent else a.side == "buy"
        if a.mode == "live" and opening:
            if a.instrument.split("-")[1] != "USDT":
                raise HTTPException(400, "实盘开仓限 USDT 计价")
            value = Decimal(a.price) * Decimal(a.size) * Decimal(str(unit(a.instrument)))
            if value > a.max_order:
                raise HTTPException(400, "超出实盘单笔名义金额上限")
            if a.intent:
                rows = exchange("live", "/api/v5/account/leverage-info?instId=" +
                                a.instrument + "&mgnMode=" + a.margin)
                levels = [float(r.get("lever") or 0) for r in rows
                          if r.get("posSide") in ("net", "", fields["posSide"])]
                if not levels or not all(0 < x <= a.max_leverage for x in levels):
                    raise HTTPException(400, "无法确认杠杆或超过上限，请先在 OKX 调低杠杆")
        result = exchange(a.mode, "/api/v5/trade/order",
                          {"instId": a.instrument, **fields, "ordType": "limit",
                           "px": a.price, "sz": a.size, "clOrdId": uuid4().hex})
    return {"id": result[0]["ordId"]}
