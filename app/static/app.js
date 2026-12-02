(() => {
  "use strict";

  const $ = (sel) => document.querySelector(sel);
  const rid = () => "web-" + Date.now().toString(36) + "-" +
    Math.random().toString(36).slice(2, 8);

  function show(el, value, kind) {
    el.textContent = typeof value === "string" ? value : JSON.stringify(value, null, 2);
    el.className = "out" + (kind ? " " + kind : "");
  }

  async function api(method, url, body, headers) {
    const init = { method, headers: Object.assign({}, headers || {}) };
    if (body !== undefined) {
      init.headers["Content-Type"] = "application/json";
      init.body = JSON.stringify(body);
    }
    const res = await fetch(url, init);
    let data;
    try { data = await res.json(); } catch (e) { data = { error: "non-JSON response" }; }
    if (!res.ok) {
      const err = new Error((data && data.error) || ("HTTP " + res.status));
      err.status = res.status;
      err.data = data;
      throw err;
    }
    return data;
  }

  function setConn(ok) {
    const el = $("#conn");
    el.textContent = ok ? "已连接" : "离线";
    el.className = "pill " + (ok ? "ok" : "bad");
  }

  function colorFor(client) {
    const palette = ["#38bdf8", "#34d399", "#fbbf24", "#f472b6", "#a78bfa", "#fb923c"];
    let h = 0;
    for (const ch of String(client)) h = (h * 31 + ch.charCodeAt(0)) >>> 0;
    return palette[h % palette.length];
  }

  function renderBar(leases, diskBytes) {
    const bar = $("#lease-bar");
    bar.innerHTML = "";
    const active = leases.filter((l) => l.status === "active");
    for (const l of active) {
      const seg = document.createElement("div");
      seg.className = "seg";
      seg.style.left = (100 * l.lo / diskBytes) + "%";
      seg.style.width = (100 * (l.hi - l.lo) / diskBytes) + "%";
      seg.style.background = colorFor(l.client_id);
      seg.title = `${l.client_id} · 锁 ${l.lease_id} · [${l.lo}, ${l.hi})`;
      seg.textContent = `${l.client_id}#${l.lease_id}`;
      bar.appendChild(seg);
    }
    for (const h of leases) {
      if (h.status !== "active" || h.lo === h.base_lo) continue;
      const tick = document.createElement("div");
      tick.className = "tick";
      tick.style.left = (100 * h.lo / diskBytes) + "%";
      bar.appendChild(tick);
    }
  }

  function renderLeases(data) {
    const tbody = $("#lease-table tbody");
    tbody.innerHTML = "";
    const active = data.leases.filter((l) => l.status === "active");
    for (const l of [...data.leases].reverse().slice(0, 30)) {
      const tr = document.createElement("tr");
      if (l.status !== "active") tr.className = "dim";
      tr.innerHTML = `<td class="mono">${l.lease_id}</td>
        <td>${l.client_id}</td>
        <td class="mono">[${l.lo}, ${l.hi})</td>
        <td class="mono">[${l.base_lo}, ${l.base_hi})</td>
        <td>${l.status}${l.status === "active" && (l.lo !== l.base_lo || l.hi !== l.base_hi) ? " · 已切" : ""}</td>`;
      tbody.appendChild(tr);
    }
    renderBar(data.leases, data.disk_bytes);
    const tail = data.tail && data.tail.range
      ? `尾段 [${data.tail.range[0]}, ${data.tail.range[1]}) : ${data.tail.ascii}`
      : "尾段：无";
    $("#tail-box").textContent = tail;
  }

  function renderHolds(data) {
    const tbody = $("#hold-table tbody");
    tbody.innerHTML = "";
    if (!data.held.length) {
      const tr = document.createElement("tr");
      tr.innerHTML = `<td colspan="4" class="dim">没有暂停中的写入</td>`;
      tbody.appendChild(tr);
      return;
    }
    for (const h of data.held) {
      const tr = document.createElement("tr");
      tr.innerHTML = `<td>${h.request_id}</td><td class="mono">${h.lease_id}</td>
        <td class="mono">[${h.range[0]}, ${h.range[1]})</td><td></td>`;
      const btn = document.createElement("button");
      btn.textContent = "继续";
      btn.className = "ghost";
      btn.addEventListener("click", async () => {
        try {
          const out = await api("POST", `/api/holds/${encodeURIComponent(h.request_id)}/continue`);
          show($("#write-out"), out, out.status === "written" ? "ok" : "warn");
        } catch (e) { show($("#write-out"), e.data || e.message, "bad"); }
        refresh();
      });
      tr.lastElementChild.appendChild(btn);
      tbody.appendChild(tr);
    }
  }

  function renderHandoffLog(data) {
    const log = $("#handoff-log");
    log.innerHTML = "";
    if (!data.handoffs.length) {
      log.innerHTML = `<div class="row"><span>—</span><span>尚无移交</span></div>`;
      return;
    }
    for (const h of [...data.handoffs].reverse()) {
      const row = document.createElement("div");
      row.className = "row";
      row.innerHTML = `<span>#${h.seq}</span><span>${h.donor_client} 锁 ${h.donor_lease} → ${h.to_client} 新锁 ${h.new_lease}，切点 ${h.split}，区间 [${h.range[0]}, ${h.range[1]})，请求 ${h.request_id}</span>`;
      log.appendChild(row);
    }
  }

  function renderHistory(hist) {
    const log = $("#history-log");
    log.innerHTML = "";
    if (!hist.leases.length) {
      log.innerHTML = `<div class="row"><span>—</span><span>尚无锁</span></div>`;
      return;
    }
    const groups = {};
    for (const l of hist.leases) {
      (groups[l.client_id] = groups[l.client_id] || []).push(l);
    }
    for (const [client, leases] of Object.entries(groups)) {
      const row = document.createElement("div");
      row.className = "row";
      row.innerHTML = `<span>${client}</span><span>` +
        leases.map((l) => `锁 ${l.lease_id} [${l.lo}, ${l.hi}) ${l.status}`).join("；") +
        `</span>`;
      log.appendChild(row);
    }
  }

  async function refresh() {
    try {
      const [status, holds, hist] = await Promise.all([
        api("GET", "/api/status"),
        api("GET", "/api/holds"),
        api("GET", "/api/history"),
      ]);
      setConn(true);
      renderLeases(status);
      renderHolds(holds);
      renderHandoffLog(status);
      renderHistory(hist);
    } catch (e) {
      setConn(false);
    }
  }

  $("#refresh").addEventListener("click", refresh);

  $("#acquire-form").addEventListener("submit", async (ev) => {
    ev.preventDefault();
    const f = ev.target;
    const payload = {
      client_id: f.client_id.value.trim(),
      lo: Number(f.lo.value),
      hi: Number(f.hi.value),
      request_id: f.request_id.value.trim() || rid(),
    };
    try {
      const out = await api("POST", "/api/leases", payload,
        { "X-Client-Id": payload.client_id, "X-Request-Id": payload.request_id });
      show($("#acquire-out"), out, "ok");
    } catch (e) { show($("#acquire-out"), e.data || e.message, "bad"); }
    refresh();
  });

  $("#write-form").addEventListener("submit", async (ev) => {
    ev.preventDefault();
    const f = ev.target;
    const hold = f.hold.checked;
    const payload = {
      lease_id: Number(f.lease_id.value),
      lo: Number(f.lo.value),
      hi: Number(f.hi.value),
      request_id: f.request_id.value.trim() || rid(),
    };
    if (f.text.value.trim()) {
      payload.text = f.text.value;
      payload.pad_byte = Number(f.pad_byte.value);
    } else {
      payload.data_hex = "00".repeat(payload.hi - payload.lo);
    }
    try {
      const out = await api("POST", hold ? "/api/holds" : "/api/writes", payload,
        { "X-Lease-Id": String(payload.lease_id), "X-Request-Id": payload.request_id });
      show($("#write-out"), out,
        out.status === "written" ? "ok" : out.status === "held" ? "warn" : "bad");
    } catch (e) { show($("#write-out"), e.data || e.message, "bad"); }
    refresh();
  });

  $("#handoff-form").addEventListener("submit", async (ev) => {
    ev.preventDefault();
    const f = ev.target;
    const lid = Number(f.lease_id.value);
    const payload = {
      to_client: f.to_client.value.trim(),
      split: Number(f.split.value),
      request_id: f.request_id.value.trim() || rid(),
    };
    try {
      const out = await api("POST", `/api/leases/${lid}/handoff`, payload,
        { "X-Request-Id": payload.request_id });
      show($("#handoff-out"), out, "ok");
    } catch (e) { show($("#handoff-out"), e.data || e.message, "bad"); }
    refresh();
  });

  $("#read-form").addEventListener("submit", async (ev) => {
    ev.preventDefault();
    const f = ev.target;
    try {
      const out = await api("GET",
        `/api/leases/${f.lease_id.value}/read?lo=${f.lo.value}&hi=${f.hi.value}`);
      show($("#read-out"), out, "ok");
    } catch (e) { show($("#read-out"), e.data || e.message, "bad"); }
  });

  $("#history-form").addEventListener("submit", async (ev) => {
    ev.preventDefault();
    const seq = ev.target.seq.value.trim();
    try {
      const out = await api("GET", "/api/history" + (seq ? `?seq=${seq}` : ""));
      show($("#history-out"), out, "ok");
    } catch (e) { show($("#history-out"), e.data || e.message, "bad"); }
  });

  $("#history-now").addEventListener("click", async () => {
    try {
      show($("#history-out"), await api("GET", "/api/history"), "ok");
    } catch (e) { show($("#history-out"), e.data || e.message, "bad"); }
  });

  // ------------------------------------------------------- byte forensics
  function el(tag, cls, text) {
    const node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text !== undefined && text !== null) node.textContent = text;
    return node;
  }

  function renderHexdump(rep, segAt) {
    const box = $("#forensics-hexdump");
    box.innerHTML = "";
    const hex = rep.hex;
    const ascii = rep.ascii || "";
    for (let line = 0; line < rep.length; line += 16) {
      const row = el("div", "hx-line");
      row.appendChild(el("span", "hx-off",
        String(rep.lo + line).padStart(8, "0")));
      const bytes = el("span", "hx-bytes");
      for (let k = 0; k < 16 && line + k < rep.length; k++) {
        const i = line + k;
        const seg = segAt[i];
        const state = seg ? seg.state : "unknown";
        const byte = el("span", "hb hb-" + state,
          hex.substr(i * 2, 2).toUpperCase());
        if (state === "source") {
          byte.style.color = colorFor(seg.source.client_id);
          byte.title = `offset ${rep.lo + i}: ${hex.substr(i * 2, 2)} ← ` +
            `${seg.source.client_id} ${seg.source.request_id} ` +
            `${seg.source.method}（账本 #${seg.source.seq}）`;
        } else if (state === "verify") {
          byte.title = `offset ${rep.lo + i}: ${hex.substr(i * 2, 2)} ` +
            `待核对（最近确认 ${seg.last_source.client_id} ` +
            `${seg.last_source.request_id}）`;
        } else {
          byte.title = `offset ${rep.lo + i}: ${hex.substr(i * 2, 2)} 未知`;
        }
        bytes.appendChild(byte);
      }
      row.appendChild(bytes);
      row.appendChild(el("span", "hx-ascii", ascii.substr(line, 16)));
      box.appendChild(row);
    }
  }

  function renderForensics(rep) {
    const meta = $("#forensics-meta");
    const v = rep.summary.verify_bytes;
    meta.className = "pill " + (v ? "bad" : "ok");
    meta.textContent =
      `取证时刻 账本序号 #${rep.snapshot.ledger_seq} · [${rep.lo}, ${rep.hi}) ` +
      `${rep.length}B · ${rep.summary.segments} 段：已溯源 ${rep.summary.source_bytes}B / ` +
      `未知 ${rep.summary.unknown_bytes}B / 待核对 ${v}B`;

    const segAt = new Array(rep.length);
    for (const seg of rep.segments) {
      for (let i = seg.lo - rep.lo; i < seg.hi - rep.lo; i++) segAt[i] = seg;
    }

    const track = $("#forensics-track");
    track.innerHTML = "";
    for (const seg of rep.segments) {
      const box = el("div", "fseg fseg-" + seg.state);
      box.style.left = (100 * (seg.lo - rep.lo) / rep.length) + "%";
      box.style.width = (100 * seg.length / rep.length) + "%";
      let label = "未知";
      if (seg.state === "source") {
        const src = seg.source;
        box.style.background = colorFor(src.client_id);
        label = `${src.client_id}·${src.request_id}`;
        box.title = `[${seg.lo}, ${seg.hi}) ${seg.length}B · ${src.client_id} · ` +
          `${src.request_id} · ${src.method}（确认序号 #${src.seq}）`;
      } else if (seg.state === "verify") {
        label = "待核对";
        box.title = `[${seg.lo}, ${seg.hi}) ${seg.length}B 待核对；最近确认写入 ` +
          `${seg.last_source.client_id} ${seg.last_source.request_id} ` +
          `${seg.last_source.method}（#${seg.last_source.seq}）`;
      } else {
        box.title = `[${seg.lo}, ${seg.hi}) ${seg.length}B · 未知：无已确认写入记录`;
      }
      if (seg.state === "verify" || seg.length / rep.length > 0.12) {
        box.textContent = label;
      }
      track.appendChild(box);
    }

    renderHexdump(rep, segAt);

    const tbody = $("#forensics-table tbody");
    tbody.innerHTML = "";
    for (const seg of rep.segments) {
      const tr = document.createElement("tr");
      if (seg.state === "verify") tr.className = "row-verify";
      if (seg.state === "unknown") tr.className = "row-unknown";

      tr.appendChild(el("td", "mono", `[${seg.lo}, ${seg.hi})`));
      tr.appendChild(el("td", "mono", String(seg.length)));

      const badgeTd = el("td");
      const badgeText = seg.state === "source" ? "已溯源"
        : seg.state === "verify" ? "待核对" : "未知";
      badgeTd.appendChild(el("span", "badge badge-" + seg.state, badgeText));
      tr.appendChild(badgeTd);

      const ref = seg.state === "source" ? seg.source
        : seg.state === "verify" ? seg.last_source : null;

      const clientTd = el("td");
      if (ref) {
        const dot = el("span", "cdot");
        dot.style.background = colorFor(ref.client_id);
        clientTd.appendChild(dot);
        clientTd.appendChild(document.createTextNode(ref.client_id));
      } else {
        clientTd.textContent = "—";
      }
      tr.appendChild(clientTd);

      tr.appendChild(el("td", "mono", ref ? ref.request_id : "—"));
      tr.appendChild(el("td", "", ref ? ref.method : "—"));

      const note = el("td", "fnote");
      if (seg.state === "source") {
        note.textContent = `按确认成功先后取最新写入（账本 #${ref.seq}）；新旧字节相同也以此为准`;
      } else if (seg.state === "unknown") {
        note.textContent = "没有任何已确认写入覆盖该区间";
      } else {
        note.textContent = `盘上字节与最近确认写入 #${ref.seq} 的值不同，` +
          `${seg.mismatch_count} 字节标为待核对，其余字节照常溯源`;
        if (seg.mismatches && seg.mismatches.length) {
          note.appendChild(el("div", "msamp",
            seg.mismatches.map((m) =>
              `@${m.offset} 实际${m.actual} / 期望${m.expected}`).join("　")));
        }
      }
      tr.appendChild(note);
      tbody.appendChild(tr);
    }

    show($("#forensics-out"), rep, v ? "warn" : "ok");
  }

  let forensicsRun = 0;
  async function runForensics() {
    const f = $("#forensics-form");
    const meta = $("#forensics-meta");
    const my = ++forensicsRun;
    try {
      const lo = Number(f.elements.lo.value);
      const hi = Number(f.elements.hi.value);
      meta.className = "pill";
      meta.textContent = "查询中…";
      const rep = await api("GET",
        `/api/forensics?lo=${encodeURIComponent(lo)}&hi=${encodeURIComponent(hi)}`);
      if (my !== forensicsRun) return;
      renderForensics(rep);
    } catch (e) {
      if (my !== forensicsRun) return;
      meta.className = "pill bad";
      meta.textContent = "查询失败";
      show($("#forensics-out"), e.data || e.message, "bad");
    }
  }

  $("#forensics-form").addEventListener("submit", (ev) => {
    ev.preventDefault();
    runForensics();
  });
  $("#forensics-seg-demo").addEventListener("click", () => {
    const f = $("#forensics-form");
    f.elements.lo.value = 0;
    f.elements.hi.value = 256;
    runForensics();
  });
  $("#forensics-full").addEventListener("click", () => {
    const f = $("#forensics-form");
    f.elements.lo.value = 0;
    f.elements.hi.value = document.body.dataset.diskBytes || "8192";
    runForensics();
  });

  refresh();
  runForensics();
  setInterval(refresh, 4000);
})();
