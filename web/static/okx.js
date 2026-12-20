(() => {
  const el = id => document.getElementById(id);
  el("nasAccess").hidden = ["localhost", "127.0.0.1"].includes(location.hostname);
  const remote = document.documentElement.classList.contains("remote");
  el("remoteToggle").textContent = remote ? "远程模式 · 开" : "远程模式 · 关";
  el("remoteToggle").onclick = () => {
    localStorage.setItem("remoteDisplay", remote ? "off" : "on");
    location.reload();
  };
  const dialog = el("ok"), mode = el("environment"), pair = el("pair");
  const status = el("okStatus"), panel = el("balances"), form = el("spot");
  const product = el("product"), margin = el("marginMode"), side = el("direction");
  const derivative = () => product.value !== "spot";
  product.onchange = () => {
    const symbol = pair.value.toUpperCase().split("-").slice(0,2).join("-") || "BTC-USDT";
    pair.value = product.value === "future" ? "" : symbol + (derivative() ? "-SWAP" : "");
    pair.placeholder = "BTC-USDT-YYMMDD";
    reset();
  };
    async function send(payload) {
      const response = await fetch("/api/okx", {method:"POST", headers:{"Content-Type":"application/json","X-Trader-Access":el("accessCode").value.trim()}, body:JSON.stringify(payload)});
      const data = await response.json();
      if (!response.ok) throw Error(typeof data.detail === "string" ? data.detail : "请检查输入参数");
      return data;
    }

  const allow = el("allowLive"), keyInputs = ["okKey","okSecret","okPhrase"].map(el);
  let revision = "";
  function wipe() { keyInputs.forEach(input => input.value = ""); }
  async function configure(action) {
    if (busy) return;
    if (action === "reset" && !confirm("清空本地模拟持仓、挂单和成交并重置本金？")) return;
    allow.checked = false;
    reset();
    busy = true;
    const body = {action,mode:"paper",instrument:"BTC-USDT"};
    if (action === "save") body.keys = keyInputs.map(x => x.value);
    if (action === "reset") Object.assign(body,{capital:+el("capital").value,leverage:+el("paperLev").value});
    wipe();
    status.textContent = "正在处理…";
    dialog.querySelectorAll("button,input,select").forEach(x => x.disabled = true);
    try {
      const result = await send(body);
      status.textContent = action === "probe" ? "实盘：" + result.live + " ｜ 官方模拟：" + result.demo
        : {save:"已应用，点击只读检测确认可用环境",clear:"密钥已清除",reset:"本地模拟已重置"}[action];
      el("okKeys").open = false;
    } catch (e) { status.textContent = e.message; }
    finally {
      busy = false;
      dialog.querySelectorAll("button,input,select").forEach(x => x.disabled = false);
      el("submitSpot").disabled = true;
    }
  }
  for (const action of ["save","clear","probe"]) el(action+"Keys").onclick = () => configure(action);
  el("resetPaper").onclick = () => configure("reset");
  dialog.onclose = wipe;
  let busy = false, enabled = false;
  function reset() {
    enabled = false;
    form.reset();
    margin.hidden = margin.previousElementSibling.hidden = !derivative() || mode.value === "paper";
    el("liveSwitch").hidden = mode.value !== "live";
    el("paperSettings").hidden = mode.value !== "paper";
    const choices = derivative() ? {openLong:"开多",openShort:"开空",closeLong:"平多",closeShort:"平空"} : {buy:"买入",sell:"卖出"};
    side.replaceChildren(...Object.entries(choices).map(([value,label]) => new Option(label,value)));
    el("quantity").placeholder = derivative() ? "合约张数" : "币数";
    el("limitPrice").placeholder = "";
    dialog.classList.toggle("live", mode.value === "live");
    panel.textContent = "请刷新交易账户。品种独立于主图，合约数量按张，交易所合约沿用 OKX 杠杆。";
    status.textContent = "";
    el("submitSpot").disabled = true;
  }
  mode.onchange = () => { allow.checked = false; reset(); };
  pair.oninput = allow.onchange = el("maxOrder").oninput = el("maxLev").oninput = reset;
  el("openOk").onclick = () => {
    mode.value = "paper";
    allow.checked = false;
    reset();
    dialog.showModal();
  };
  el("closeOk").onclick = () => dialog.close();
  dialog.oncancel = e => { if (busy) e.preventDefault(); };
  function line(text) {
    const row = document.createElement("div");
    row.textContent = text;
    panel.append(row);
    return row;
  }
  const direction = side => side === "buy" ? "买入" : "卖出";
  async function request(action, order_id = "") {
    if (busy) return;
    const instrument = pair.value.trim().toUpperCase();
    const suffix = {spot:"",swap:"-SWAP",future:"-[0-9]{6}"}[product.value];
    if (!new RegExp("^[A-Z0-9]{1,20}-[A-Z0-9]{1,20}" + suffix + "$").test(instrument)) {
      status.textContent = "请输入对应品种的完整 OKX 产品 ID";
      return;
    }
    pair.value = instrument;
    const [base, quote] = instrument.split("-");
    const body = {mode: mode.value, instrument, action, order_id};
    const live = body.mode === "live";
    const paper = body.mode === "paper";
    body.revision = revision;
    body.live_enabled = live && allow.checked;
    if (live) Object.assign(body,{max_order:+el("maxOrder").value,max_leverage:+el("maxLev").value});
    let receipt = "";
    if (action !== "account") {
      if (!enabled) return;
      let summary = instrument + " 撤销订单 " + order_id;
      if (action === "place") {
        const price = el("limitPrice").value.trim(), size = el("quantity").value.trim();
        Object.assign(body, {price, size});
        if (derivative()) Object.assign(body, {intent:side.value, margin:margin.value});
        else body.side = side.value;
        summary = instrument + " " + (derivative() && !paper ? margin.selectedOptions[0].text : "")
          + side.selectedOptions[0].text + " " + size + (derivative() ? " 张" : " " + base) + "，限价 " + price + " " + quote;
      }
      if (live) {
        body.confirmation = prompt("实盘 · " + summary + "\n输入「实盘确认」继续");
        if (body.confirmation !== "实盘确认") return;
      } else if (!confirm(mode.selectedOptions[0].text + " · " + summary)) return;
    }
    busy = true;
    enabled = false;
    dialog.querySelectorAll("button,input,select").forEach(x => x.disabled = true);
    panel.replaceChildren();
    status.textContent = "正在连接 OKX…";
    try {
      if (action !== "account") {
        const result = await send(body);
        receipt = paper ? "模拟请求已处理。" : (order_id ? "撤单" : "下单") + "请求已受理 " + result.id + "，最终状态请在 OKX 核对。";
        form.reset();
      }
      const data = await send({mode:body.mode, instrument, action:"account",live_enabled:body.live_enabled});
      revision = data.revision || "";
      enabled = data.enabled;
      if (paper) {
        line("本金 " + data.capital + " · 合约 " + data.leverage + "× · 可用 " + data.cash.toFixed(2) + " USDT");
        line("已实现盈亏 " + (data.equity-data.capital).toFixed(2) + " USDT（未计浮盈亏）");
        for (const [key,p] of Object.entries(data.positions)) line(key+" · "+p.pos+" @ "+p.avgPx);
        data.fills.forEach(o => line("成交 "+o.key+(o.close?" 平 ":" 开 ")+o.sz+" @ "+o.fill));
        data.orders = data.orders.filter(o => o.instId === instrument);
      } else {
      line("交易账户权益 ≈ " + data.equity + " USD");
      data.assets.forEach(a => line(a.ccy + "　可用 " + a.availBal + "　余额 " + a.cashBal));
      if (derivative()) {
        line(data.positionMode === "net_mode" ? "单向持仓 · 反向开仓会先抵消已有仓位" : "双向持仓");
        if (!data.positions.length) line("暂无持仓");
        data.positions.forEach(p => line([p.mgnMode,p.posSide,p.pos+" 张","均价 "+p.avgPx,"浮盈亏 "+p.upl,p.lever+"×"].join(" · ")));
      }
      }
      line(instrument + " · 当前挂单（最多 100 笔）");
      if (!data.orders.length) line("暂无挂单");
      data.orders.forEach(o => {
        const row = line(direction(o.side) + " " + (o.posSide || "") + " " + o.sz + " @ " + o.px + " · 已成交 " + (o.accFillSz || 0) + " ");
        if (enabled) {
          const cancel = document.createElement("button");
          cancel.textContent = "撤单";
          cancel.onclick = () => request("cancel", o.ordId);
          row.append(cancel);
        }
      });
      el("limitPrice").placeholder = quote;
      el("quantity").placeholder = derivative() ? "合约张数" : base;
      status.textContent = receipt + (enabled ? "余额与挂单已刷新" : "实盘只读，勾选允许交易后重新刷新");
    } catch (err) {
      status.textContent = receipt + err.message + (action === "account" || paper ? "" : " 请先在 OKX 核对订单，避免重复操作。");
    } finally {
      busy = false;
      dialog.querySelectorAll("button,input,select").forEach(x => x.disabled = false);
      el("submitSpot").disabled = !enabled;
    }
  }
  el("refreshOk").onclick = () => request("account");
  form.onsubmit = e => { e.preventDefault(); request("place"); };
})();
