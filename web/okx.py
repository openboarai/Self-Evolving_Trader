"""Local-only OKX V5 spot and derivatives console. No strategy execution."""
import base64
import hashlib
import hmac
import json
import threading
import socket
import ssl
from ipaddress import ip_address
from decimal import Decimal
from web.paper import paper, unit
import re
from datetime import datetime, timezone
from typing import Literal
from uuid import uuid4

import httpx
from web.okx_network import okx_options
from web import okx_auto, okx_store
from web.okx_vault import vault
from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, Field

router = APIRouter(prefix="/api/okx")


guard = threading.Lock()
sessions = {}
stored = {}
store_errors = set()


def restore_service(engine):
    with guard:
        try:
            okx_store.verify_storage()
        except Exception:
            store_errors.update(("live", "demo"))
            return
        for mode in ("live", "demo"):
            try:
                record = okx_store.load(mode)
                if record:
                    stored[mode] = record.get("token", "")
                    sessions[mode] = (tuple(record["keys"]), uuid4().hex)
            except Exception:
                store_errors.add(mode)
        okx_auto.restore(engine, exchange, guard, "demo" in stored)


class Action(BaseModel):
    mode: Literal["demo", "live", "paper"]
    action: Literal["account", "place", "cancel", "reset", "save", "clear", "probe",
                    "unlock", "start", "stop", "status", "pause", "resume", "storage"]
    persist: bool = False
    password: str = Field(default="", max_length=256)
    token: str = Field(default="", max_length=4096)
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
    credentials, _ = sessions.get(mode, ((), ""))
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
    return request_rows(method, path, body, headers)


@router.get("/connectivity")
def connectivity(response: Response):
    response.headers["Cache-Control"] = "no-store"
    rows = request_rows("GET", "/api/v5/public/time", "", {})
    return {"serverTime": rows[0].get("ts")}


def request_rows(method, path, body, headers):
    label = path.split("?")[0].rsplit("/", 1)[-1]
    warning = "，请核对交易所订单记录后再操作" if method == "POST" else ""
    res = None
    try:
        res = httpx.request(method, "https://www.okx.com" + path, content=body,
                            headers=headers, timeout=10, follow_redirects=False, **okx_options())
        data = res.json()
        if not isinstance(data, dict) or not data.get("code"):
            raise ValueError()
        rows = data.get("data") or []
        if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
            raise ValueError()
        first = rows[0] if rows else {}
        if not res.is_success or data.get("code") != "0" or first.get("sCode", "0") != "0":
            code = first.get("sCode") or data.get("code")
            if str(code) == "50101":
                raise HTTPException(502, "OKX 50101 · 密钥与当前环境不匹配，请分别配置实盘和官方模拟密钥")
            raise HTTPException(502, f"OKX {code} {first.get('sMsg') or data.get('msg', '')}")
        if not rows and "orders-pending" not in path and "/account/positions?" not in path:
            raise ValueError()
        return rows
    except httpx.TimeoutException as exc:
        reason = "连接超时" if isinstance(exc, httpx.ConnectTimeout) else "请求超时"
    except httpx.HTTPError as exc:
        reason = f"网络请求失败 ({type(exc).__name__})"
        cause = exc
        while cause:
            if isinstance(cause, socket.gaierror):
                reason = "DNS 解析失败"
                break
            if isinstance(cause, ssl.SSLError):
                reason = "TLS 握手或证书验证失败"
                break
            cause = cause.__cause__ or cause.__context__
    except (ValueError, AttributeError, TypeError, KeyError):
        reason = "响应格式异常或缺少数据"
        if res is not None:
            reason += f" (HTTP {res.status_code})"
    raise HTTPException(502, f"OKX {label} {reason}{warning}") from None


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
    if host != "localhost:8777":
        try:
            address = ip_address(host.split(":")[0])
        except ValueError:
            raise HTTPException(403, "请使用 NAS 内网 IP 地址") from None
        if not address.is_private or not host.endswith(":8777"):
            raise HTTPException(403, "仅支持内网访问")
    response.headers["Cache-Control"] = "no-store"
    if a.action == "place":
        if not all(re.fullmatch(r"[0-9]{1,16}(?:\.[0-9]{1,18})?", x) and Decimal(x) > 0
                   for x in (a.price, a.size)):
            raise HTTPException(400, "价格和数量须为正数")
        if bool(a.intent) != (a.instrument.count("-") == 2):
            raise HTTPException(400, "合约方向与产品不匹配")
    if a.mode == "paper":
        if a.action not in ("reset", "place", "account", "cancel", "start", "stop", "status", "pause", "resume"):
            raise HTTPException(400, "本地模拟不使用密钥")
        return paper(a, uuid4().hex, getattr(request.app.state, "okx_engine", None))
    if a.action in ("reset", "pause", "resume"):
        raise HTTPException(400, "仅用于本地模拟")
    with guard:
        return private_action(a, getattr(request.app.state, "okx_engine", None))


def private_action(a, engine=None):
    if a.mode not in ("live", "demo"):
        raise HTTPException(400, "本地模拟不使用 OKX 密钥")
    credentials, revision = sessions.get(a.mode, ((), ""))
    if a.action == "storage":
        return {"saved": a.mode in stored, "error": a.mode in store_errors,
                "authorized": bool(credentials and revision == a.revision),
                "following": a.mode == "demo" and bool(okx_auto.binding)}
    if a.mode in store_errors:
        raise HTTPException(503, "NAS 密钥文件无法解密，请检查主密钥与权限，未覆盖原文件")
    if a.mode == "live" and a.action in ("start", "stop", "status"):
        raise HTTPException(403, "实盘不支持自动跟单")
    if a.action not in ("save", "unlock") and (not credentials or not hmac.compare_digest(
            a.revision.encode(), revision.encode())):
        raise HTTPException(403, "请在当前标签页配置 API，或重新应用密钥")
    if a.action in ("save", "clear", "unlock"):
        keys = tuple(x.strip() for x in a.keys or [])
        if a.mode in stored and a.action == "save" and revision != a.revision:
            raise HTTPException(403, "请先用原有三项 OKX 凭据连接账户，再更换")
        if a.action == "unlock" and a.mode in stored and keys:
            if not credentials or not hmac.compare_digest(json.dumps(keys), json.dumps(credentials)):
                raise HTTPException(403, "三项凭据与该环境保存的账户不匹配")
            return {"configured": True, "revision": revision, "token": "", "saved": True}
        if a.action == "unlock":
            token = stored.get(a.mode, a.token)
            if not token:
                raise HTTPException(400, "当前环境没有加密副本")
            keys = vault(a.password, token=token)
            if len(keys) == 4:
                env, *items = keys
                if env != a.mode:
                    raise HTTPException(400, "加密副本属于另一环境")
                keys = tuple(items)
        if a.mode == "demo" and (okx_auto.binding or okx_auto.journal is not None) and (keys != credentials or a.action == "clear"):
            raise HTTPException(409, "请先停止官方模拟跟单再更换密钥")
        if a.action != "clear" and (len(keys) != 3 or not all(
                x and x.isascii() and x.isprintable() and len(x) <= 256 for x in keys)):
            raise HTTPException(400, "请完整填写三项密钥")
        persist = a.persist or a.mode in stored
        token = vault(a.password, keys=(a.mode, *keys)) if a.action != "clear" and a.password else ""
        if persist:
            try:
                if a.action == "clear":
                    okx_store.remove(a.mode)
                    stored.pop(a.mode, None)
                elif a.action == "save" or a.mode not in stored:
                    okx_store.write(a.mode, {"keys": keys, **({"token": token} if token else {})})
                    stored[a.mode] = token
            except Exception:
                raise HTTPException(503, "NAS 加密存储失败，请检查目录权限或主密钥") from None
        if a.mode == "demo" and not okx_auto.binding and okx_auto.journal is None:
            okx_auto.stop("未开启")
        credentials = keys if a.action != "clear" else ()
        revision = uuid4().hex
        sessions[a.mode] = credentials, revision
        return {"configured": bool(credentials), "revision": revision if credentials else "",
                "token": "" if persist else token, "saved": a.mode in stored}

    if a.action in ("start", "stop", "status"):
        if a.action == "start":
            if a.mode not in stored:
                raise HTTPException(409, "请先将官方模拟密钥加密保存到 NAS")
            if a.mode != "demo" or a.instrument != okx_auto.instrument or engine is None:
                raise HTTPException(409, "仅支持单市场 BTC-USDT-SWAP 官方模拟")
            okx_auto.start(engine, exchange, guard, durable=True)
        elif a.action == "stop":
            okx_auto.stop()
        return {"status": okx_auto.status, "running": bool(okx_auto.binding)}
    if (okx_auto.binding or okx_auto.journal is not None) and a.mode == "demo" and a.action in ("place", "cancel"):
        raise HTTPException(409, "请先停止模拟跟单")

    if a.action == "probe":
        exchange(a.mode, "/api/v5/account/balance")
        return {"message": "余额查询通过"}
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
