(() => {
  "use strict";
  const $ = (id) => document.getElementById(id);
  const esc = (v) => (typeof escapeHtml === "function" ? escapeHtml(v) : String(v ?? "").replace(/[&<>"']/g, (c) => `&#${c.charCodeAt(0)};`));
  const CONF = { high: ["高", "up-conf-high"], mid: ["中", "up-conf-mid"], low: ["低", "up-conf-low"] };
  const state = { chain: "", address: "", poll: 0, scanId: 0, data: null, busy: false };

  async function api(path, body) {
    const res = await fetch(`/api/upstream/${path}`, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body || {}) });
    const json = await res.json().catch(() => ({ ok: false, error: `服务器回 ${res.status}` }));
    if (!res.ok || json.ok === false) throw new Error(json.error || `服务器回 ${res.status}`);
    return json;
  }

  const localTime = (ts) => (ts ? new Date(ts * 1000).toLocaleString("zh-CN", { hour12: false, year: "numeric", month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit" }) : "—");
  function dur(sec) {
    if (sec == null) return "—";
    sec = Math.max(0, Math.round(sec));
    if (sec < 60) return `${sec} 秒`;
    if (sec < 3600) return `${Math.floor(sec / 60)} 分${sec % 60 ? ` ${sec % 60} 秒` : ""}`;
    if (sec < 86400) return `${Math.floor(sec / 3600)} 小时${Math.floor((sec % 3600) / 60) ? ` ${Math.floor((sec % 3600) / 60)} 分` : ""}`;
    return `${Math.floor(sec / 86400)} 天`;
  }
  const usd = (v) => (typeof formatUsd === "function" ? formatUsd(v) : `$${Math.round(Number(v) || 0).toLocaleString("en-US")}`);
  const signedUsd = (v) => (Number(v) > 0 ? "+" : "") + usd(v);
  const wallet = (a, chain) => (typeof walletCell === "function" ? walletCell(a, chain) : `<code class="full-address">${esc(a)}</code>`);

  function panel() { return $("upstream-panel"); }

  function shell(inner) {
    const p = panel();
    if (!p) return;
    p.hidden = false;
    p.innerHTML = `<header class="up-head">
        <div class="up-title"><h2>找上游</h2><p>他赚钱的币，谁总是比他早 10 秒～30 分钟买</p></div>
        <div class="up-actions" id="up-actions"></div>
      </header>
      <div id="up-main">${inner}</div>`;
  }

  function setActions(html) { const el = $("up-actions"); if (el) el.innerHTML = html; }

  function stopPoll() { if (state.poll) clearTimeout(state.poll); state.poll = 0; }

  async function open(chain, address) {
    stopPoll();
    state.chain = chain;
    state.address = address;
    state.data = null;
    shell('<p class="up-note">读取上次的结果…</p>');
    panel().scrollIntoView({ behavior: "smooth", block: "start" });
    try {
      const st = await api("status");
      if (st.job?.running) {
        if (st.job.address === address) return progress(st.job);
        return busyOther(st.job);
      }
      const r = await api("result", { chain, address });
      if (r.found) return render(r);
      return start();
    } catch (err) {
      shell(`<p class="up-error">${esc(err.message)}</p>`);
      setActions('<button type="button" class="btn btn-sm" data-up-close>收起</button>');
    }
  }

  async function start() {
    if (state.busy) return;
    state.busy = true;
    try {
      const r = await api("start", { chain: state.chain, address: state.address });
      state.scanId = r.id;
      progress(r.job);
    } catch (err) {
      shell(`<p class="up-error">${esc(err.message)}</p>`);
      setActions('<button type="button" class="btn btn-sm" data-up-close>收起</button>');
    } finally {
      state.busy = false;
    }
  }

  function busyOther(job) {
    shell(`<p class="up-note">另一个钱包正在找上游：<code class="full-address">${esc(job.address)}</code>（${esc(job.chain)}）。同一时间只跑一个，等它跑完再按一次，或先停掉它。</p>`);
    setActions('<button type="button" class="btn btn-sm btn-danger" data-up-stop>停掉那一个</button><button type="button" class="btn btn-sm btn-ghost" data-up-close>收起</button>');
  }

  function progress(job) {
    stopPoll();
    const total = job.tokensTotal || 0;
    const done = job.tokensDone || 0;
    const pct = total ? Math.round((done / total) * 100) : 4;
    const solNote = job.chain === "Solana" ? "Solana 公开节点读交易很慢，一颗币约 1 分钟；" : "";
    const phase = job.phase === "holdings" ? "拿他的持仓" : job.phase === "sum" ? "统计中" : job.phase === "scan" ? `扫第 ${Math.min(done + 1, total)}／${total} 颗：${esc(job.current || "")}` : "准备中";
    const html = `<div class="up-progress" role="status">
        <div class="up-bar"><span></span></div>
        <p><strong>${phase}</strong>${total ? `（赚钱的币 ${job.wins || 0} 颗、亏钱的币 ${job.losses || 0} 颗当对照）` : ""}</p>
        <p class="up-note">已读 ${(job.txsParsed || 0).toLocaleString("en-US")} 笔交易，跑了 ${dur((Date.now() / 1000) - (job.startedAt || Date.now() / 1000))}。${solNote}可以先去看别的，回来再按一次「找上游」。${job.note ? `<br>${esc(job.note)}` : ""}</p>
      </div>`;
    if (!$("up-main") || panel().hidden) shell(html);
    else $("up-main").innerHTML = html;
    const bar = panel().querySelector(".up-bar > span");
    if (bar) bar.style.width = `${pct}%`;
    setActions('<button type="button" class="btn btn-sm btn-danger" data-up-stop>停止</button>');
    state.poll = setTimeout(tick, 2000);
  }

  async function tick() {
    state.poll = 0;
    if (!panel() || panel().hidden) return;
    try {
      const st = await api("status");
      const job = st.job || {};
      if (job.address !== state.address) return busyOther(job);
      if (job.running) return progress(job);
      if (job.error) {
        $("up-main").innerHTML = `<p class="up-error">没跑完：${esc(job.error)}</p>`;
        setActions('<button type="button" class="btn btn-sm" data-up-start>重新找</button><button type="button" class="btn btn-sm btn-ghost" data-up-close>收起</button>');
        return;
      }
      render(await api("result", { id: job.id }));
    } catch (err) {
      $("up-main").innerHTML = `<p class="up-error">${esc(err.message)}</p>`;
      state.poll = setTimeout(tick, 5000);
    }
  }

  function tokenRow(t, chain) {
    const kind = t.kind === "win" ? '<span class="up-kind up-kind-win">赚</span>' : '<span class="up-kind up-kind-loss">亏</span>';
    const top = t.topChecked ? `<small>另看 GMGN 这颗币赚最多的前 ${t.topChecked} 名，多找到 ${t.topAdded || 0} 个</small>` : t.topError ? `<small class="up-skip">${esc(t.topError)}</small>` : "";
    const seen = !t.scanned ? "—" : t.noHistory ? `链上看不到（${esc(t.noHistory)}）${top}` : t.truncated ? `链上只看到前 ${dur(t.coverage)}${top}` : "30 分钟全看";
    const status = t.skip ? `<span class="up-skip">${esc(t.skip)}</span>` : t.scanned ? `${(t.buyersBefore ?? 0).toLocaleString("en-US")} 个` : '<span class="muted">没扫到（停止了）</span>';
    return `<tr>
      <td>${kind} <strong>${esc(t.symbol)}</strong><small><code class="full-address">${esc(t.ca)}</code></small></td>
      <td class="num">${signedUsd(t.realized)}<small>成本 ${usd(t.cost)}</small></td>
      <td class="num">${localTime(t.buyTs)}<small>${t.elapsed != null ? `开盘后 ${dur(t.elapsed)}` : ""}${t.buySource ? `${t.elapsed != null ? "，" : ""}买进纪录来自 ${esc(t.buySource)}` : ""}</small></td>
      <td>${seen}<small>${t.txs != null && !t.noHistory ? `链上读了 ${Number(t.txs).toLocaleString("en-US")} 笔交易` : ""}</small></td>
      <td>${status}</td>
    </tr>`;
  }

  function candRow(c, chain, res) {
    const conf = CONF[c.confidence] || CONF.low;
    const notes = [];
    if (c.related) notes.push('<span class="tag ally" title="跟他有资金往来（只代表相关，不代表同一个主人）">跟他相关</span>');
    if (c.avoid) notes.push('<span class="tag danger">要避开</span>');
    if (c.tracked) notes.push('<span class="tag watch">聪明钱追踪中</span>');
    const labels = (c.labels || []).length && typeof libraryLabelTags === "function" ? libraryLabelTags(c.labels) : "";
    const chance = c.chance < 0.001 ? "<0.1%" : `${(c.chance * 100).toFixed(c.chance < 0.1 ? 1 : 0)}%`;
    return `<tr>
      <td class="up-check"><input type="checkbox" data-up-pick="${esc(c.address)}" ${c.linked ? 'disabled aria-label="已从这次结果加进钱包库" title="已从这次结果加进钱包库"' : 'aria-label="勾选这个地址"'}></td>
      <td>${wallet(c.address, chain)}${c.name ? `<small>${esc(c.name)}</small>` : ""}<div class="up-tags">${notes.join(" ")} ${labels}</div></td>
      <td class="num"><strong>${c.wins}</strong>／${res.scannedWins}<small>${esc((c.winTokens || []).join("、"))}</small></td>
      <td class="num">${c.losses}／${res.scannedLosses}<small>${esc((c.lossTokens || []).join("、"))}</small></td>
      <td class="num">${dur(c.leadMedian)}<small>${dur(c.leadMin)}～${dur(c.leadMax)}</small></td>
      <td><span class="up-conf ${conf[1]}">${conf[0]}</span></td>
      <td class="num">${chance}</td>
    </tr>`;
  }

  function render(r) {
    stopPoll();
    state.data = r;
    state.scanId = r.id;
    if (Array.isArray(r.labelRules) && typeof libraryUseRules === "function") libraryUseRules(r.labelRules);
    const res = r.result || {};
    const chain = res.chain || state.chain;
    const tokens = res.tokens || [];
    const cands = res.candidates || [];
    const scanned = tokens.filter((t) => t.scanned);
    const statusNote = r.status === "stopped" ? "（中途停止，只算扫到的币）" : r.status === "error" ? "（出错没跑完）" : "";
    const summary = res.error
      ? `<p class="up-error">没跑完：${esc(res.error)}</p>`
      : `<p class="up-summary">扫了赚钱的币 <strong>${res.scannedWins ?? 0}</strong> 颗、亏钱的币 <strong>${res.scannedLosses ?? 0}</strong> 颗（对照）${statusNote}；
          他买之前出现过的买家 ${(res.distinctBuyers ?? 0).toLocaleString("en-US")} 个，其中 <strong>${res.totalCandidates ?? cands.length}</strong> 个在 ≥2 颗赚钱的币都比他早买${(res.totalCandidates || 0) > cands.length ? `（只列前 ${cands.length} 个）` : ""}。
          <span class="muted">时间 ${localTime(r.finishedAt || res.finishedAt)} 跑完。</span></p>`;
    const table = cands.length
      ? `<div class="compact-table up-table"><table>
          <thead><tr><th class="up-check"><input type="checkbox" data-up-all aria-label="全选"></th><th>地址</th><th>赚钱的币先买</th><th>亏钱的币先买</th><th>比他早（中位数）</th><th>可信度</th><th title="假设他先买哪几颗是随机的，刚好这么多颗都落在赚钱的币的概率；越小越不像巧合">巧合概率</th></tr></thead>
          <tbody>${cands.map((c) => candRow(c, chain, res)).join("")}</tbody></table></div>
        <div class="up-add"><button type="button" class="btn btn-sm btn-primary" data-up-add disabled>加进钱包库（标「上游」）</button><span class="up-note" id="up-add-note">勾选要留的地址；标「要避开」的多半是开盘狙击、开发者、机器人，不建议加。</span></div>`
      : `<div class="empty-state">${esc(res.message || "没有找到在好几颗赚钱的币都比他早买的地址")}</div>`;
    const tokenTable = tokens.length
      ? `<details class="up-more" ${cands.length ? "" : "open"}><summary>每颗币扫了什么（${scanned.length}／${tokens.length} 颗有扫到）</summary>
          <div class="compact-table"><table><thead><tr><th>币</th><th>他已实现</th><th>他第一次买</th><th>看到他买之前多早</th><th>比他早买的人</th></tr></thead>
          <tbody>${tokens.map((t) => tokenRow(t, chain)).join("")}</tbody></table></div></details>`
      : "";
    const rule = `<details class="up-more"><summary>怎么算的、要注意什么</summary>
        <p>${esc(res.rule || "")}</p>
        <p>巧合概率：假设这个地址先买哪几颗是随机的，碰巧有这么多颗落在赚钱的币的概率；越小越不像巧合。扫的币少时参考就好。</p>
        <p>交易太多的币链上只读得到他买之前一小段（表上「看到他买之前多早」）；这种币再用 GMGN 这颗币赚最多的前 100 名补，所以更早买、又没赚多少的人可能漏掉。Solana 公开节点读交易很慢，每颗只读离他最近的 40 笔。</p>
        <p>找到的只是「买的时间在他前面」：可能是他在看的地址、跟他看同一个信号的人、也可能是他自己的小号。跟他有资金往来的只代表相关，不代表同一个主人。加进钱包库之后，之后还会不会先买要再观察。</p>
      </details>`;
    shell(summary + table + tokenTable + rule);
    setActions('<button type="button" class="btn btn-sm" data-up-start>重新找</button><button type="button" class="btn btn-sm btn-ghost" data-up-close>收起</button>');
  }

  function syncAdd() {
    const picked = [...document.querySelectorAll("#upstream-panel [data-up-pick]:checked")];
    const btn = document.querySelector("#upstream-panel [data-up-add]");
    if (btn) {
      btn.disabled = !picked.length || state.busy;
      btn.textContent = picked.length ? `加进钱包库（标「上游」）${picked.length} 个` : "加进钱包库（标「上游」）";
    }
  }

  async function addPicked() {
    const addresses = [...document.querySelectorAll("#upstream-panel [data-up-pick]:checked")].map((el) => el.dataset.upPick);
    if (!addresses.length || state.busy) return;
    state.busy = true;
    syncAdd();
    const note = $("up-add-note");
    try {
      const r = await api("add", { id: state.scanId, addresses });
      const fresh = await api("result", { id: state.scanId });
      render(fresh);
      const n = $("up-add-note");
      if (n) n.textContent = `已加进钱包库 ${r.added} 个（其中新建 ${r.created} 个），都标上「上游」，清理不会删。`;
    } catch (err) {
      if (note) note.textContent = `没加成功：${err.message}`;
    } finally {
      state.busy = false;
      syncAdd();
    }
  }

  function reset() {
    stopPoll();
    const p = panel();
    if (p) { p.hidden = true; p.innerHTML = ""; }
    state.data = null;
  }

  document.addEventListener("click", (event) => {
    const t = event.target.closest("[data-upstream],[data-up-start],[data-up-stop],[data-up-close],[data-up-add]");
    if (!t) return;
    if (t.matches("[data-upstream]")) { event.preventDefault(); open(t.dataset.chain, t.dataset.upstream); return; }
    if (t.matches("[data-up-start]")) { start(); return; }
    if (t.matches("[data-up-add]")) { addPicked(); return; }
    if (t.matches("[data-up-close]")) { reset(); return; }
    if (t.matches("[data-up-stop]")) {
      t.disabled = true;
      t.textContent = "停止中…";
      api("stop").then(() => { stopPoll(); state.poll = setTimeout(tick, 1500); }).catch((err) => { t.textContent = err.message; });
    }
  });
  document.addEventListener("change", (event) => {
    const t = event.target;
    if (!t.closest || !t.closest("#upstream-panel")) return;
    if (t.matches("[data-up-all]")) {
      document.querySelectorAll("#upstream-panel [data-up-pick]:not(:disabled)").forEach((el) => { el.checked = t.checked; });
    }
    syncAdd();
  });

  window.Upstream = { open, reset };
})();
