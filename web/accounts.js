/* All account data is selected by the authenticated server session, never a URL id. */
let currentAccount = null;
let loadedAccountRule = null;
let accountSymbolSignature = "";

function showAccountLogin(message = "请登录自己的账号") {
  document.body.classList.remove("auth-pending");
  document.body.classList.add("auth-locked");
  document.getElementById("account-login").hidden = false;
  document.getElementById("account-controls").hidden = true;
  document.getElementById("account-label").textContent = "未登录";
  document.getElementById("account-status").textContent = message;
  currentAccount = null;
}

function renderAccountAuth(auth) {
  if (auth.login_required) { showAccountLogin(); return; }
  currentAccount = auth.account;
  document.body.classList.remove("auth-pending", "auth-locked");
  document.getElementById("account-login").hidden = true;
  document.getElementById("account-controls").hidden = false;
  document.getElementById("account-label").textContent = `${auth.account?.name || "我的账号"} (${auth.account?.id || "owner"})`;
  document.getElementById("account-admin").hidden = auth.account?.role !== "admin";
  document.getElementById("account-status").textContent = auth.multi_account ? "自选股、规则、账本和微信提醒按账号隔离。" : "当前为原账号；首次新增其他账号后启用登录隔离。";
}

async function loginAccount() {
  try {
    await requestJson("/api/auth/login", {method: "POST", body: JSON.stringify({
      account_id: document.getElementById("login-account").value.trim(),
      access_key: document.getElementById("login-key").value.trim(),
    })});
    localStorage.removeItem("kdjWriteToken");
    location.reload(); // Discard all previous-account DOM and cached views.
  } catch (error) { document.getElementById("account-status").textContent = error.message; }
}

async function logoutAccount() {
  try { await requestJson("/api/auth/logout", {method: "POST", body: "{}"}); }
  catch (_) { /* An expired session is already logged out. */ }
  localStorage.removeItem("kdjWriteToken");
  location.reload();
}

async function loadAccountSettings() {
  if (!currentAccount) return;
  try {
    const data = await requestJson("/api/account/settings");
    document.getElementById("account-budget").value = data.observation_capital_limit;
    document.getElementById("account-notes").value = data.strategy_notes || "";
    document.getElementById("account-binding").textContent = data.pushplus_configured ? "已配置本账号微信推送；可发送测试验证。" : "尚未绑定微信，填入本人Pushplus凭据后保存。";
    updateAccountSymbols(data.symbols);
  } catch (error) { document.getElementById("account-status").textContent = error.message; }
}

async function saveAccountSettings() {
  if (!requireWriteAccess(document.getElementById("account-status"))) return;
  const values = {observation_capital_limit: Number(document.getElementById("account-budget").value),
    strategy_notes: document.getElementById("account-notes").value};
  const token = document.getElementById("account-pushplus").value.trim();
  if (token) values.pushplus_token = token;
  try {
    await requestJson("/api/account/settings", {method: "PATCH", body: JSON.stringify(values)});
    document.getElementById("account-pushplus").value = "";
    document.getElementById("account-status").textContent = "已保存，仅对当前账号生效。";
    await loadAccountSettings();
  } catch (error) { document.getElementById("account-status").textContent = error.message; }
}

async function testAccountNotification() {
  try {
    await requestJson("/api/account/notification-test", {method: "POST", body: "{}"});
    document.getElementById("account-status").textContent = "测试消息已提交微信推送服务，请本人确认收到。";
  } catch (error) { document.getElementById("account-status").textContent = error.message; }
}

function updateAccountSymbols(symbols = []) {
  const signature = JSON.stringify(symbols);
  if (signature === accountSymbolSignature) return;
  accountSymbolSignature = signature;
  const select = document.getElementById("rule-symbol");
  const previous = select.value;
  select.replaceChildren();
  for (const symbol of symbols) select.add(new Option(`${symbol.name || symbol.code} (${symbol.code})`, symbol.code));
  if (symbols.some(s => s.code === previous)) select.value = previous;
  loadedAccountRule = null;
  if (select.value) loadAccountRule();
}

async function loadAccountRule() {
  const code = document.getElementById("rule-symbol").value;
  loadedAccountRule = null;
  if (!code) return;
  try {
    const rule = await requestJson(`/api/account/rules/${encodeURIComponent(code)}`);
    if (document.getElementById("rule-symbol").value !== code) return;
    loadedAccountRule = rule;
    document.getElementById("rule-kdj-enabled").checked = rule.kdj_enabled;
    document.getElementById("rule-mode").value = rule.threshold_mode;
    document.getElementById("rule-k-low").value = rule.kdj_lower;
    document.getElementById("rule-k-high").value = rule.kdj_upper;
    document.getElementById("rule-entry").checked = rule.entry_enabled;
    document.getElementById("rule-entry-price").value = rule.entry_price;
    document.getElementById("rule-stop").value = rule.stop_loss;
    document.getElementById("rule-stop").disabled = rule.stop_loss_exempt;
    document.getElementById("rule-target").value = rule.target_sell;
    const t = rule.reverse_t;
    document.getElementById("rule-t-enabled").checked = t.enabled;
    for (const [id, key, scale] of [["spike", "sell_spike_ratio", 100], ["gap", "buyback_gap_ratio", 100],
      ["allocation", "allocation_ratio", 100], ["t-k", "intraday_k_high", 1],
      ["lots", "max_lots_per_trade", 1], ["cycles", "max_daily_cycles", 1]]) {
      document.getElementById(`rule-${id}`).value = Number((t[key] * scale).toFixed(4));
    }
    document.getElementById("rule-status").textContent = `本账号持仓${rule.ledger.total_lots}手，待回补${rule.ledger.pending_core_buyback_lots}手。${rule.stop_loss_exempt ? "本账号该股票已有明确止损豁免。" : "买入信号须有有效止损。"}`;
  } catch (error) { document.getElementById("rule-status").textContent = error.message; }
}

async function saveAccountRule() {
  const status = document.getElementById("rule-status");
  if (!requireWriteAccess(status) || !loadedAccountRule) return;
  const previous = loadedAccountRule;
  const all = {kdj_enabled: document.getElementById("rule-kdj-enabled").checked,
    threshold_mode: document.getElementById("rule-mode").value,
    kdj_lower: Number(document.getElementById("rule-k-low").value),
    kdj_upper: Number(document.getElementById("rule-k-high").value),
    entry_enabled: document.getElementById("rule-entry").checked,
    entry_price: Number(document.getElementById("rule-entry-price").value),
    stop_loss: Number(document.getElementById("rule-stop").value),
    target_sell: Number(document.getElementById("rule-target").value)};
  const patch = Object.fromEntries(Object.entries(all).filter(([key, value]) => value !== previous[key]));
  const t = {enabled: document.getElementById("rule-t-enabled").checked};
  for (const [id, key, scale] of [["spike", "sell_spike_ratio", 100], ["gap", "buyback_gap_ratio", 100],
    ["allocation", "allocation_ratio", 100], ["t-k", "intraday_k_high", 1],
    ["lots", "max_lots_per_trade", 1], ["cycles", "max_daily_cycles", 1]]) {
    t[key] = Number(document.getElementById(`rule-${id}`).value) / scale;
  }
  const changedT = Object.fromEntries(Object.entries(t).filter(([key, value]) => value !== previous.reverse_t[key]));
  if (Object.keys(changedT).length) patch.reverse_t = changedT;
  if (!Object.keys(patch).length) { status.textContent = "规则没有变化，无需保存。"; return; }
  try {
    await requestJson(`/api/account/rules/${previous.code}`, {method: "PATCH", body: JSON.stringify(patch)});
    await loadAccountRule();
    status.textContent += " 已保存，不影响其他账号。";
  } catch (error) { status.textContent = error.message; }
}

async function saveAccountOpening() {
  const code = document.getElementById("rule-symbol").value;
  if (!code || !confirm("确认登记已有持仓？不能与下方实际成交录入重复。")) return;
  const payload = {as_of: document.getElementById("opening-date").value,
    lots: Number(document.getElementById("opening-lots").value),
    cost_per_share: Number(document.getElementById("opening-cost").value), confirm: true};
  const stop = Number(document.getElementById("rule-stop").value);
  if (stop > 0) payload.stop_loss = stop;
  try {
    await requestJson(`/api/account/opening/${code}`, {method: "POST", body: JSON.stringify(payload)});
    await loadAccountRule(); await refresh();
  } catch (error) { document.getElementById("rule-status").textContent = error.message; }
}

async function createMemberAccount() {
  if (!confirm("新账号会从空仓开始；创建后所有人需登录才能查看持仓。继续？")) return;
  try {
    const result = await requestJson("/api/accounts", {method: "POST", body: JSON.stringify({
      account_id: document.getElementById("new-account-id").value.trim(),
      name: document.getElementById("new-account-name").value.trim()})});
    showNewAccountKey(result);
    await initializeWriteAccess();
    await loadMemberAccounts();
  } catch (error) { document.getElementById("account-status").textContent = error.message; }
}

function showNewAccountKey(result) {
  document.getElementById("new-account-key").textContent = `名称：${result.account.name}\n登录账号：${result.account.id}\n登录密钥（仅显示这一次，请私下交给本人）：\n${result.access_key}\n请勿发到公开群或提交到代码仓库。`;
}

async function loadMemberAccounts() {
  try {
    const result = await requestJson("/api/accounts");
    const container = document.getElementById("member-accounts");
    container.replaceChildren();
    for (const account of result.accounts) {
      const row = document.createElement("div"); row.className = "form-row";
      const label = document.createElement("span");
      label.textContent = `${account.name} (${account.id}) · ${account.enabled ? "启用" : "停用"}`;
      row.append(label);
      const rename = document.createElement("button"); rename.className = "secondary"; rename.textContent = "修改名称";
      rename.onclick = async () => {
        const name = prompt("填写微信昵称或容易识别的备注名。只改名称，不改变登录账号、微信绑定或账本。", account.name);
        if (name === null || name.trim() === account.name) return;
        try {
          await requestJson(`/api/accounts/${account.id}`, {method: "PATCH", body: JSON.stringify({name: name.trim()})});
          await loadMemberAccounts();
          if (currentAccount?.id === account.id) await initializeWriteAccess();
        } catch (error) { document.getElementById("account-status").textContent = error.message; }
      };
      row.append(rename);
      if (account.role !== "admin") {
        for (const [text, change] of [[account.enabled ? "停用" : "启用", {enabled: !account.enabled}], ["重置登录密钥", {reset_key: true}]]) {
          const button = document.createElement("button"); button.className = "secondary"; button.textContent = text;
          button.onclick = async () => {
            if (!confirm(`${text}：${account.name}？已有登录将失效，账本会保留。`)) return;
            try {
              const changed = await requestJson(`/api/accounts/${account.id}`, {method: "PATCH", body: JSON.stringify(change)});
              if (changed.access_key) showNewAccountKey(changed);
              await loadMemberAccounts();
            } catch (error) { document.getElementById("account-status").textContent = error.message; }
          };
          row.append(button);
        }
      }
      container.append(row);
    }
  } catch (error) { document.getElementById("account-status").textContent = error.message; }
}
