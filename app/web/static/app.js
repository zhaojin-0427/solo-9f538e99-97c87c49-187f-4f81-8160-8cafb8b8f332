const $ = (id) => document.getElementById(id);

async function api(path, options = {}) {
  const resp = await fetch(path, {
    headers: { "Content-Type": "application/json" },
    ...options,
  });
  const body = await resp.json();
  if (!resp.ok) throw new Error(body.error || `HTTP ${resp.status}`);
  return body;
}

function toast(msg, ok = false) {
  const el = $("toast");
  el.textContent = msg;
  el.className = ok ? "show ok" : "show err";
  setTimeout(() => (el.className = ""), 3500);
}

function phaseText(phase) {
  return {
    NORMAL: "正常运行（旧库权威，新库停机待命）",
    SWITCHING: "换库中（新库同步，旧库持续确认）",
    SWITCHED: "换库完成（新库权威，旧库已停机）",
  }[phase] || phase;
}

function renderLib(prefix, lib) {
  $(`${prefix}-running`).textContent = lib.running ? "运行中" : "已停止";
  $(`${prefix}-running`).className = lib.running ? "up" : "down";
  $(`${prefix}-checkouts`).textContent =
    lib.checkouts === null ? "—" : `${lib.checkouts} 张`;
  $(`${prefix}-readings`).textContent =
    lib.readings === null ? "—" : `${lib.readings} 条`;
}

async function refreshStatus() {
  try {
    const s = await api("/api/status");
    const badge = $("phase-badge");
    badge.textContent = phaseText(s.phase);
    badge.className = `badge phase-${s.phase.toLowerCase()}`;
    renderLib("old", s.old_library);
    renderLib("new", s.new_library);

    if (s.hold_active) {
      $("hold-state").innerHTML =
        `<span class="down">停收中，剩余 ${s.hold_remaining_ms} ms</span>`;
    } else {
      $("hold-state").textContent = "正常接收";
      $("hold-state").className = "up";
    }

    $("sync-info").textContent =
      `同步任务：第 ${s.drain.runs} 轮` +
      (s.drain.last_at ? `，最近一轮 ${s.drain.last_at.slice(11, 19)}` : "");

    $("events").innerHTML = s.events
      .map(
        (e) =>
          `<li class="lvl-${e.level}"><span class="ts">${e.ts.slice(
            11,
            19
          )}</span>${e.message}</li>`
      )
      .join("");
  } catch (err) {
    toast(err.message);
  }
}

async function refreshInstruments() {
  for (let i = 0; i < 2; i++) {
    try {
      const st = await api(`/api/instruments/${i}/status`);
      $(`inst-${i}`).querySelector(".metrics").textContent =
        `仪器编号  : ${st.instrument_id}\n` +
        `当前领用号: ${st.checkout_no || "（无）"}\n` +
        `夹具      : ${st.fixture_id || "—"}\n` +
        `下一序号  : ${st.next_seq ?? "—"}\n` +
        `已发/已确认: ${st.sent} / ${st.acked}\n` +
        `重复确认  : ${st.duplicate_acks}    被拒: ${st.rejected}\n` +
        `确认超时  : ${st.deadline_misses}\n` +
        `最大/P99确认延迟: ${st.max_ack_latency_ms} / ${st.p99_ack_latency_ms} ms` +
        (st.last_error ? `\n最近异常  : ${st.last_error}` : "");
    } catch (err) {
      $(`inst-${i}`).querySelector(".metrics").textContent = `通信失败：${err.message}`;
    }
  }
}

// ---- operator actions ----
$("btn-start").onclick = async () => {
  try { toast((await api("/api/switch/start", { method: "POST" })).phase, true); }
  catch (e) { toast(e.message); }
};
$("btn-hold").onclick = async () => {
  try { toast("新库停收 3 秒，旧库继续确认", true); await api("/api/switch/hold", { method: "POST" }); }
  catch (e) { toast(e.message); }
};
$("btn-confirm").onclick = async () => {
  try { toast("换库已确认，旧库已停", true); await api("/api/switch/confirm", { method: "POST" }); }
  catch (e) { toast(e.message); }
};
$("btn-abort").onclick = async () => {
  try { toast("已撤销换库", true); await api("/api/switch/abort", { method: "POST" }); }
  catch (e) { toast(e.message); }
};

// ---- instrument proxied actions ----
document.querySelectorAll("button[data-act]").forEach((btn) => {
  btn.onclick = async () => {
    const i = btn.dataset.i;
    const act = btn.dataset.act;
    try {
      if (act === "acquire") {
        const fixture = document
          .querySelector(`select[data-i="${i}"]`)
          .value;
        await api(`/api/instruments/${i}/acquire`, {
          method: "POST",
          body: JSON.stringify({ fixture_id: fixture }),
        });
        toast(`仪器${i === "0" ? "A" : "B"} 已领用夹具 ${fixture}`, true);
      } else if (act === "release") {
        await api(`/api/instruments/${i}/release`, { method: "POST" });
        toast("归还成功，可领用新号", true);
      } else {
        const r = await api(`/api/instruments/${i}/late-report`, { method: "POST" });
        toast(`迟到上报响应 HTTP ${r.http_status}：${r.response.error || "已拒绝"}`);
      }
    } catch (e) {
      toast(e.message);
    }
    refreshInstruments();
  };
});

// ---- checkout query ----
$("btn-query").onclick = async () => {
  const no = $("query-no").value.trim();
  if (!no) return toast("请输入领用号");
  try {
    const r = await api(`/api/checkouts/${encodeURIComponent(no)}`);
    const c = r.checkout;
    $("query-result").innerHTML =
      `<p>领用号 <b>${c.checkout_no}</b>｜夹具 ${c.fixture_id}｜仪器 ${c.instrument_id}｜` +
      `状态 <b>${c.status === "OPEN" ? "领用中" : "已归还"}</b></p>` +
      `<p>已确认读数 <b>${r.summary.count}</b> 条；` +
      `序号无重复：${r.summary.unique_seq ? "是 ✓" : "否 ✗"}；` +
      `序号连续：${r.summary.seq_contiguous ? "是 ✓" : "否 ✗"}</p>` +
      `<table class="rd"><tr><th>seq</th><th>压力(kPa)</th><th>确认时间(UTC)</th></tr>` +
      r.readings
        .map(
          (x) =>
            `<tr><td>${x.seq}</td><td>${x.pressure_kpa}</td><td>${x.received_at.slice(
              11,
              23
            )}</td></tr>`
        )
        .join("") +
      `</table>`;
  } catch (e) {
    $("query-result").textContent = `查询失败：${e.message}`;
  }
};

setInterval(refreshStatus, 500);
setInterval(refreshInstruments, 1000);
refreshStatus();
refreshInstruments();
