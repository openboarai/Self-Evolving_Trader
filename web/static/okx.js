(() => {
  const $ = id => document.getElementById(id);
  const root = $("ok"), mode = $("environment"), product = $("product"), pair = $("pair");
  const status = $("okStatus"), form = $("spot"), side = $("direction"), margin = $("marginMode");
  const allow = $("allowLive"), keys = ["okKey","okSecret","okPhrase"].map($);
  $("main").append($("focusLayout").content);
  $("side").prepend($("strategyHead"));
  $("tabs").setAttribute("aria-label", "AI 策略");
  for (const name of ["exchange","settings"]) {
    $("deskTabs").append(document.querySelector(`[data-tab="${name}"]`));
  }
  for (const name of ["paper","trade","exchange","settings"]) {
    $("deskBody").append($("tab-"+name));
  }
  const paperTab = $("deskTabs").querySelector('[data-tab="paper"]');
  $("paperBadge").onclick = () => { paperTab.click(); if (desk === "paper") $("deskBody").scrollTop = 0; };
  const paperOption = new Option("本地模拟", "paper");
  let desk = "";
  const paper = () => mode.value === "paper", live = () => mode.value === "live";
  const contract = () => product.value !== "spot";
  const number = n => Number(n).toLocaleString("en-US",{maximumFractionDigits:10});
  const label = field => field.selectedOptions[0].text;
  let busy = false, enabled = false, pending = null;
  const session = env => sessionStorage.getItem("okxSession."+env) || "";
  const vaultKey = env => "okxVault."+env;
  let storageVersion = 0;
  async function showKeys() {
    const env = mode.value, version = ++storageVersion;
    $("keyTitle").textContent = label(mode)+" · API 连接与权限";
    $("legacyKeys").hidden = true;
    $("demoFollow").hidden = live();
    $("keyState").textContent = "正在检查 NAS 存储…";
    try {
      const state = await send({mode:env,action:"storage",instrument:"BTC-USDT"});
      if (version !== storageVersion || mode.value !== env) return;
      const legacy = localStorage.getItem(vaultKey(env));
      $("keyState").textContent = state.error ? "NAS 密钥存储不可用，请检查主密钥与目录权限" :
        state.saved ? "NAS 已加密保存 · "+(state.authorized ? "当前页面已解锁" : "输入管理口令解锁网页操作") :
        legacy ? "检测到浏览器副本 · 输入旧口令并解锁即可迁移" : "NAS 尚未保存此环境的密钥";
      $("legacyKeys").hidden = state.saved || !localStorage.getItem("okxVault");
      if (!state.authorized && env === "demo") $("autoState").textContent = state.following ?
        "后台跟单已开启 · 解锁查看详情" : "跟单未运行 · 解锁查看详情";
    } catch { $("keyState").textContent = "无法读取 NAS 存储状态"; }
  }
  function report(message) { status.textContent = message; }
  function lock(value) {
    busy = value;
    root.querySelectorAll("button,input,select").forEach(x => x.disabled = value);
    $("submitSpot").disabled = busy || !enabled;
    updateSwitches();
  }
  async function send(body,signal) {
    const res = await fetch("/api/okx", {signal,method:"POST",headers:{"Content-Type":"application/json"},
      body:JSON.stringify({...body,revision:session(body.mode)})});
    const data = await res.json();
    if (res.status === 403 && data.detail?.includes?.("当前标签页"))
      sessionStorage.removeItem("okxSession."+body.mode);
    if (!res.ok) throw Error(typeof data.detail === "string" ? data.detail : "请检查输入的数值和范围");
    return data;
  }
  function dismiss() {
    pending = null;
    $("verify").value = "";
    $("review").hidden = true;
    root.querySelector(".exchange-grid").inert = false;
    $("paperControls").inert = root.querySelector("header").inert = false;
  }
  function review(text, real, execute) {
    pending = execute;
    $("summary").textContent = text;
    $("verify").hidden = !real;
    $("review").hidden = false;
    root.querySelector(".exchange-grid").inert = true;
    $("paperControls").inert = root.querySelector("header").inert = true;
    $("review").scrollIntoView({block:"nearest"});
    $(real ? "verify" : "decline").focus();
  }
  $("decline").onclick = dismiss;
  $("accept").onclick = () => {
    if (!$("verify").hidden && $("verify").value !== "实盘确认") {
      report("请在确认栏输入「实盘确认」"); return;
    }
    const execute = pending;
    dismiss();
    execute?.();
  };
  function estimate() {
    const value = +$("limitPrice").value * +$("quantity").value;
    $("estimate").textContent = contract() ? "数量按张填写，合约面值以 OKX 产品规格为准。" :
      value > 0 ? "预计委托金额 " + number(value) + " " + pair.value.split("-")[1] : "填写价格与数量后显示预计委托金额";
  }
  form.oninput = estimate;
  function reset() {
    dismiss();
    enabled = false;
    form.reset();
    $("marginLabel").hidden = !contract() || paper();
    $("liveSwitch").hidden = desk !== "trade" || !live();
    $("paperSettings").hidden = !paper();
    root.classList.toggle("live", live());
    const options = contract() ? {openLong:"开多",openShort:"开空",closeLong:"平多",closeShort:"平空"} : {buy:"买入",sell:"卖出"};
    side.replaceChildren(...Object.entries(options).map(([v,k]) => new Option(k,v)));
    $("quantity").placeholder = contract() ? "合约张数" : pair.value.split("-")[0];
    $("limitPrice").placeholder = pair.value.split("-")[1] || "报价币种";
    $("ticketSymbol").textContent = $("orderSymbol").textContent = pair.value.toUpperCase();
    $("balances").textContent = "刷新后显示余额与持仓";
    $("openOrders").textContent = "等待查询";
    $("asOf").textContent = "";
    $("submitSpot").disabled = true;
    estimate();
    report("请刷新账户以查询当前产品。");
  }
  product.onchange = () => {
    const base = pair.value.split("-").slice(0,2).join("-") || "BTC-USDT";
    pair.value = product.value === "future" ? "" : base + (contract() ? "-SWAP" : "");
    pair.placeholder = "BTC-USDT-YYMMDD";
    reset();
  };
  mode.onchange = () => {
    keys.forEach(x => x.value = "");
    $("vaultPassword").value = "";
    allow.checked = false; reset(); showKeys();
    if (paper() || session(mode.value)) request("account"); else report("请在交易所页保存或解锁当前环境的密钥。"); };
  pair.oninput = allow.onchange = $("maxOrder").oninput = $("maxLev").oninput = reset;
  function row(id,text) {
    const div = document.createElement("div");
    div.className = "row";
    div.textContent = text;
    $(id).append(div);
    return div;
  }
  function render(data, instrument, background=false) {
    enabled = desk !== "exchange" && data.enabled && (!live() || allow.checked);
    $("asOf").textContent = label(mode) + " · " + new Date().toLocaleTimeString();
    const metrics = document.createElement("div");
    metrics.className = "metrics";
    $("balances").replaceChildren(metrics);
    function metric(title,value) {
      const small = document.createElement("small"), b = document.createElement("b");
      small.textContent = title;
      b.textContent = number(value);
      small.append(b);
      metrics.append(small);
    }
    if (paper()) {
      metric("账户权益 · USDT",data.equity);
      metric("可用 · USDT",data.cash);
      metric("浮动盈亏",data.upl || 0);
      metric("净盈亏",data.equity-data.capital);
      metric("累计手续费",data.fees || 0);
      metric("资金费净收入",data.funding || 0);
      if (!background) {
        $("capital").value = data.capital;
        $("paperLev").value = data.leverage;
      }
      row("balances","本金 "+number(data.capital)+" · 逐仓 "+data.leverage+"× · 强平/减仓 "+(data.liquidations || 0)+" 次");
      for (const [symbol,msg] of Object.entries(data.warnings || {}))
        row("balances",symbol+" · "+msg).style.color="#ffb49d";
      if (!Object.keys(data.positions).length) row("balances","暂无持仓");
      for (const [key,p] of Object.entries(data.positions)) {
        row("balances",key+"　"+number(p.pos)+"　均价 "+number(p.avgPx)+"　浮盈亏 "+number(p.upl || 0));
        if (p.mark) row("balances","标记价 "+number(p.mark)+" · 更新于 "+new Date(p.markTime).toLocaleTimeString());
        if (p.liqPx != null) {
          const risk = row("balances","逐仓保证金 "+number(p.cost)+" · 预估强平价 "+number(p.liqPx)+" · 保证金率 "+(p.marginRatio*100).toFixed(2)+"%");
          if (p.marginRatio < 1.5) risk.style.color="#ffb49d";
        }
        if (p.fundingTime) row("balances","预计资金费率 "+(p.fundingRate*100).toFixed(5)+"% · 下次结算 "+new Date(p.fundingTime).toLocaleString());
      }
      for (const f of data.fills || []) {
        const when = f.ts ? new Date(f.ts).toLocaleTimeString()+" " : "";
        const type = {maker:"挂单成交",taker:"吃单成交",liquidation:"强平减仓"}[f.kind] || "成交";
        const detail = f.kind === "funding" ? "资金费 "+number(f.amount)+" USDT" :
          type+" "+(f.close || f.kind === "liquidation" ? "平" : "开")+number(f.sz)+" @ "+number(f.fill)
          +(f.fee != null ? " · 手续费 "+number(f.fee) : "");
        const line = row("balances",when+f.key+" · "+detail);
        if (f.kind === "liquidation") line.style.color="#ffb49d";
      }
    } else {
      metric("交易账户权益 · USD",data.equity);
      data.assets.forEach(a => row("balances",a.ccy+"　可用 "+a.availBal+"　余额 "+a.cashBal));
      if (contract()) {
        row("balances",data.positionMode === "net_mode" ? "单向持仓 · 反向开仓会先抵消已有仓位" : "双向持仓");
        if (!data.positions.length) row("balances","暂无持仓");
        data.positions.forEach(p => row("balances",[p.mgnMode,p.posSide,p.pos+" 张","均价 "+p.avgPx,"浮盈亏 "+p.upl,p.lever+"×"].join(" · ")));
      }
    }
    $("openOrders").replaceChildren();
    const orders = data.orders.filter(o => !paper() || o.instId === instrument);
    if (!orders.length) row("openOrders","暂无挂单");
    orders.forEach(o => {
      const text = (o.side === "buy" ? "买入 " : "卖出 ") + (o.posSide || "") + " " + o.sz + " @ " + o.px + " · 已成交 " + (o.accFillSz || 0);
      const item = row("openOrders",text);
      if (enabled) {
        const button = document.createElement("button");
        button.textContent = "撤单";
        button.onclick = () => request("cancel",o.ordId,text);
        item.append(button);
      }
    });
  }
  async function configure(action, legacy=false) {
    if (busy) return;
    const env = mode.value;
    const body = {action,mode:env,instrument:"BTC-USDT",persist:env !== "paper"};
    if (action === "save") body.keys = keys.map(x => x.value);
    if (["save","unlock"].includes(action)) body.password = $("vaultPassword").value;
    $("vaultPassword").value = "";
    if (action === "unlock") {
      body.token = localStorage.getItem(legacy ? "okxVault" : vaultKey(env));
      body.token ||= "";
    }
    if (action === "reset") Object.assign(body,{instrument:pair.value.trim().toUpperCase(),capital:+$("capital").value,leverage:+$("paperLev").value});
    keys.forEach(x => x.value = "");
    allow.checked = false;
    reset();
    lock(true);
    report("正在处理…");
    try {
      const result = await send(body);
      if (["save","unlock","clear"].includes(action)) {
        sessionStorage.setItem("okxSession."+env,result.revision);
        if (result.saved) localStorage.removeItem(vaultKey(env));
        if (action === "clear") localStorage.removeItem(vaultKey(env));
        if (legacy && result.saved) localStorage.removeItem("okxVault");
        if (env === "demo") $("autoState").textContent = result.revision ? "正在读取跟单状态…" : "等待连接";
        showKeys();
      }
      if (action === "reset") {
        render(await send({...body,action:"account"}),pair.value);
      }
      report(action === "probe" ? label(mode)+" · "+result.message :
        {save:"已加密保存至 NAS，请检测当前环境",unlock:"NAS 密钥已解锁，请刷新账户",clear:"密钥已清除",reset:"本地模拟已重置"}[action]);
    } catch(e) { report(e.message); } finally { lock(false); }
  }
  $("saveKeys").onclick = () => configure("save");
  $("probeKeys").onclick = () => configure("probe");
  $("unlockKeys").onclick = () => configure("unlock");
  $("demoKeys").onclick = () => { mode.value="demo"; mode.onchange(); };
  $("liveKeys").onclick = () => { mode.value="live"; mode.onchange(); };
  $("legacyKeys").onclick = () => review("确认旧密钥属于"+label(mode)+"？导入会覆盖该环境副本并移除旧版副本。",false,()=>configure("unlock",true));
  $("clearKeys").onclick = () => review("删除 NAS 上"+label(mode)+"的密钥和本浏览器副本？已有委托和仓位仍有效。",false,()=>{
    if (session(mode.value)) configure("clear");
    else report("请先解锁对应环境再清除密钥");
  });
  let checking = false;
  async function follow(action) {
    if (busy || (action === "status" && (checking || !session("demo") || desk !== "exchange" || live()))) return;
    if (action === "status") checking = true;
    else lock(true);
    try {
      const data = await send({action,mode:"demo",instrument:"BTC-USDT-SWAP"});
      $("autoState").textContent = data.status;
    } catch(e) { $("autoState").textContent = e.message; if (action !== "status") report(e.message); }
    finally { if (action === "status") checking = false; else lock(false); }
  }
  $("autoStart").onclick = () => {
    if (mode.value !== "demo" || pair.value !== "BTC-USDT-SWAP" || product.value !== "swap")
      return report("请选择 OKX 官方模拟、永续合约、BTC-USDT-SWAP");
    review("确认开启 BTC 官方模拟市价跟单？若策略已有仓位，等待空仓再跟下一笔。暂停或重启后须自行核对和平仓。",false,()=>follow("start"));
  };
  $("autoStop").onclick = () => follow("stop");
  let paperVersion = 0, paperInfo = null;
  function updateSwitches() {
    const known = !!paperInfo;
    const running = paperInfo?.running, paused = paperInfo?.paused;
    for (const [id, on] of [["paperFollow",running],["paperMatch",!paused]]) {
      const el = $(id);
      el.disabled = busy || !known || (id === "paperFollow" && paused);
      if (known) el.setAttribute("aria-checked",String(on));
      else el.removeAttribute("aria-checked");
      el.textContent = known ? (on ? "已开启" : id === "paperMatch" ? "已暂停" : "已关闭") : "未知";
    }
    $("paperBadge").dataset.state = !known ? "unknown" : running ? "on" : "off";
    $("paperBadge").textContent = "本地跟单 · "+(!known ? "未知" : running ? "已开启" : "已关闭")
      + (known && paused ? " ｜ 撮合暂停" : "");
    $("paperState").textContent = !known ? "状态读取失败，正在重试…" :
      paused ? "撮合已暂停。恢复后需单独开启 AI 跟单。" :
      paperInfo.status === "未开启" ? "仅撮合手动委托，AI 不会在本地账户下单。" : paperInfo.status;
  }
  async function paperControl(action) {
    const reading = action === "status";
    if (!reading && (busy || desk !== "paper")) return;
    if (reading && busy && desk === "paper") return;
    const version = ++paperVersion;
    if (!reading) lock(true);
    try {
      const data = await send({mode:"paper",action,instrument:"BTC-USDT-SWAP"},
        reading ? AbortSignal.timeout(4500) : undefined);
      if (version !== paperVersion) return;
      if (typeof data.running !== "boolean" || typeof data.paused !== "boolean") throw Error("无法确认模拟状态");
      paperInfo = data;
      updateSwitches();
      if (!reading && action === "start") enabled = true;
      if (!reading) report("");
    } catch(e) {
      if (version !== paperVersion) return;
      paperInfo = null; updateSwitches();
      if (!reading) report(e.message);
    } finally { if (!reading) lock(false); }
  }
  $("paperMatch").onclick = () => {
    const action = paperInfo.paused ? "resume" : "pause";
    review(action === "pause" ? "暂停共享账户撮合并停止本地跟单？" : "恢复撮合？已有挂单可能立即成交。",false,()=>paperControl(action));
  };
  $("paperFollow").onclick = () => {
    if (paperInfo.running) return paperControl("stop");
    review("开启本地 BTC 永续模拟跟单？已有策略仓位会等到平仓后再跟下一笔。关闭页面后继续，停止不会平仓。",false,()=>{
      product.value="swap"; pair.value="BTC-USDT-SWAP"; reset(); paperControl("start");
    });
  };
  async function refreshPaper() {
    if (busy || pending || desk !== "paper" || !enabled || document.hidden) return;
    const instrument = pair.value;
    try {
      const data = await send({mode:"paper",action:"account",instrument}, AbortSignal.timeout(4500));
      if (desk === "paper" && enabled && !busy && !pending && pair.value === instrument)
        render(data,instrument,true);
    } catch { if (desk === "paper") $("asOf").textContent = "账户数据未更新"; }
  }
  setInterval(()=>{ follow("status"); paperControl("status"); refreshPaper(); },5000);
  window.addEventListener("focus",()=>paperControl("status"));
  $("resetPaper").onclick = () => review("清空共享本地模拟账户的全部持仓、挂单与成交记录，重置为 "+$("capital").value+" USDT，"+$("paperLev").value+" 倍杠杆？",false,()=>configure("reset"));
  function request(action,order_id="",description="") {
    if (busy) return;
    const instrument = pair.value.trim().toUpperCase();
    const suffix = {spot:"",swap:"-SWAP",future:"-[0-9]{6}"}[product.value];
    if (!new RegExp("^[A-Z0-9]{1,20}-[A-Z0-9]{1,20}" + suffix + "$").test(instrument)) {
      report("请输入对应品种的完整 OKX 产品 ID"); return;
    }
    pair.value = instrument;
    const body = {mode:mode.value,instrument,action,order_id,live_enabled:live() && allow.checked};
    if (live()) Object.assign(body,{max_order:+$("maxOrder").value,max_leverage:+$("maxLev").value});
    if (action === "account") return execute(body);
    if (!enabled) return;
    let summary = "撤销 "+description+" · "+order_id;
    if (action === "place") {
      body.price = $("limitPrice").value.trim();
      body.size = $("quantity").value.trim();
      if (contract()) Object.assign(body,{intent:side.value,margin:margin.value});
      else body.side = side.value;
      summary = (contract() && !paper() ? label(margin) : "") + label(side) + " " + body.size +
        (contract() ? " 张" : " "+instrument.split("-")[0]) + " · 限价 " + body.price;
    }
    review(label(mode)+" · "+instrument+" · "+summary,live(),()=>{
      if (live()) body.confirmation = "实盘确认";
      execute(body);
    });
  }
  async function execute(body) {
    lock(true);
    enabled = false;
    report("正在查询…");
    $("openOrders").replaceChildren();
    let receipt = "";
    try {
      if (body.action !== "account") {
        const result = await send(body);
        receipt = paper() ? "模拟请求已处理。 " : "请求已受理 "+result.id+"，请在 OKX 核对。 ";
        form.reset();
        estimate();
      }
      const data = await send({...body,action:"account"});
      render(data,body.instrument);
      report(receipt+(paper() ? "" : desk === "exchange" ? "账户已刷新 · 只读查询" : enabled ? "账户已刷新，委托前请核对环境和产品。" : "实盘只读，开启交易后请重新刷新。"));
    } catch(e) {
      report(receipt+e.message+(body.action === "account" || paper() ? "" : " 请先核对交易所订单，避免重复操作。"));
    } finally { lock(false); }
  }
  $("refreshOk").onclick = () => request("account");
  form.onsubmit = e => { e.preventDefault(); request("place"); };
  const desks = {
    paper: ["本地模拟", "共享模拟账户 · 使用 OKX 公开行情，无需 API 密钥。"],
    trade: ["手动交易", "仅执行手动委托。请先在交易所页配置密钥，核对环境与产品后刷新账户。"],
    exchange: ["OKX 账户", "管理 API 连接，查询余额与持仓。请前往手动交易页下单或撤单。"]
  };
  // Keep account data and order review together while a request is outstanding.
  $("deskTabs").addEventListener("click", e => {
    const tab = e.target.closest(".tab");
    if (busy && tab && tab.dataset.tab !== desk) {
      e.stopImmediatePropagation();
      report("正在处理账户请求，请稍候再切换。");
    }
  }, true);
  $("deskTabs").addEventListener("click", e => {
    const tab = e.target.closest(".tab");
    if (!tab || tab.dataset.tab === desk) return;
    dismiss();
    keys.forEach(x => x.value = "");
    allow.checked = false;
    desk = tab.dataset.tab;
    $("vaultPassword").value = "";
    if (!desks[desk]) {
      reset();
      return;
    }
    $("tab-" + desk).append(root);
    const local = desk === "paper", account = desk === "exchange";
    paperOption.remove();
    if (local) mode.add(paperOption);
    mode.value = local ? "paper" : "demo";
    mode.hidden = local;
    $("paperControls").hidden = !local;
    $("connection").hidden = !account;
    $("okKeys").open = account;
    if (account) showKeys();
    $("ordersPanel").hidden = $("ticketPanel").hidden = account;
    [$("deskTitle").textContent, $("deskHint").textContent] = desks[desk];
    reset();
    if (local) paperControl("status");
    if (local && pair.value.trim()) request("account");
    else if (!local && !session(mode.value)) report("请在交易所页保存或解锁当前环境的密钥。");
  });
  product.value = "swap";
  pair.value = "BTC-USDT-SWAP";
  paperTab.click();
})();
