(() => {
  "use strict";

  const TAB_TITLES = {
    overview: "Monitor Desk",
    targets: "Targets & Loupe",
    schedules: "Schedules",
    gallery: "Contact Sheet",
    agent: "Agent Bridge",
    settings: "Settings & Doctor",
  };

  const state = {
    status: null,
    displays: [],
    windows: [],
    schedules: [],
    captures: [],
    capturesTotal: 0,
    previewMeta: null,
    cropRegion: null,
    lightboxCapture: null,
  };

  const $ = (sel) => document.querySelector(sel);
  const $$ = (sel) => Array.from(document.querySelectorAll(sel));

  async function api(path, options = {}) {
    const opts = { ...options };
    if (opts.body && typeof opts.body !== "string") {
      opts.headers = { "Content-Type": "application/json", ...(opts.headers || {}) };
      opts.body = JSON.stringify(opts.body);
    }
    const resp = await fetch(path, opts);
    let data = {};
    try {
      data = await resp.json();
    } catch {
      data = {};
    }
    if (!resp.ok) {
      throw new Error(data.detail || data.error || `Request failed (${resp.status})`);
    }
    return data;
  }

  function toast(message, kind = "ok") {
    const el = document.createElement("div");
    el.className = `toast ${kind}`;
    el.textContent = message;
    $("#toast-container").appendChild(el);
    setTimeout(() => el.remove(), 4200);
  }

  function formatDuration(sec) {
    sec = Math.max(0, Math.floor(sec || 0));
    if (sec < 60) return `${sec}s`;
    const h = Math.floor(sec / 3600);
    const m = Math.floor((sec % 3600) / 60);
    const s = sec % 60;
    if (h > 0) return m > 0 ? `${h}h ${m}m` : `${h}h`;
    return s > 0 ? `${m}m ${s}s` : `${m}m`;
  }

  function formatTime(iso) {
    if (!iso) return "—";
    try {
      return new Date(iso).toLocaleString(undefined, {
        month: "short",
        day: "numeric",
        hour: "2-digit",
        minute: "2-digit",
      });
    } catch {
      return iso;
    }
  }

  function formatRelative(iso) {
    if (!iso) return "";
    const diff = Math.max(0, Math.floor((Date.now() - new Date(iso).getTime()) / 1000));
    if (diff < 60) return `${diff}s ago`;
    if (diff < 3600) return `${Math.floor(diff / 60)}m ago`;
    if (diff < 86400) return `${Math.floor(diff / 3600)}h ago`;
    return `${Math.floor(diff / 86400)}d ago`;
  }

  function escapeHtml(str) {
    return String(str ?? "")
      .replaceAll("&", "&amp;")
      .replaceAll("<", "&lt;")
      .replaceAll(">", "&gt;")
      .replaceAll('"', "&quot;");
  }

  function renderSimpleMarkdown(text) {
    const escaped = escapeHtml(text || "");
    return escaped
      .replace(/```[\w-]*\n([\s\S]*?)```/g, "<pre>$1</pre>")
      .replace(/`([^`\n]+)`/g, "<code>$1</code>")
      .replace(/\*\*([^*\n]+)\*\*/g, "<strong>$1</strong>");
  }

  function formatDeliveryLabel(status) {
    switch (status) {
      case "sent":
        return "Sent";
      case "local_only":
        return "Local";
      case "skipped_unchanged":
        return "Unchanged";
      case "skipped_locked":
        return "Locked";
      case "failed":
        return "Failed";
      default:
        return status || "Unknown";
    }
  }

  // ---------- Sidebar & Navigation ----------

  function closeDrawer() {
    $("#sidebar-rail").classList.remove("open");
    $("#sidebar-backdrop").classList.add("hidden");
  }

  function openDrawer() {
    $("#sidebar-rail").classList.add("open");
    $("#sidebar-backdrop").classList.remove("hidden");
  }

  $("#btn-rail-open").addEventListener("click", openDrawer);
  $("#btn-rail-close").addEventListener("click", closeDrawer);
  $("#sidebar-backdrop").addEventListener("click", closeDrawer);

  function switchTab(name) {
    $$(".nav-item").forEach((t) => t.classList.toggle("active", t.dataset.tab === name));
    $$(".tab-panel").forEach((p) => p.classList.toggle("active", p.id === `tab-${name}`));
    $("#topbar-title").textContent = TAB_TITLES[name] || "ScreenPulse";
    $("#btn-topbar-snap").classList.toggle("hidden", name === "overview");
    closeDrawer();

    if (name === "overview") loadOverviewData();
    if (name === "targets") loadTargets();
    if (name === "schedules") loadSchedules();
    if (name === "gallery") loadCaptures();
    if (name === "agent") loadAgentTab();
    if (name === "settings") {
      loadSettings();
      loadDoctor();
    }
  }

  $$(".nav-item[data-tab]").forEach((btn) => {
    btn.addEventListener("click", () => switchTab(btn.dataset.tab));
  });

  $$("[data-goto]").forEach((btn) => {
    btn.addEventListener("click", () => switchTab(btn.dataset.goto));
  });

  // ---------- Status & Shell Chrome ----------

  async function loadStatus() {
    try {
      const s = await api("/api/status");
      state.status = s;
      state.capturesTotal = s.captures_total || 0;

      $("#brand-host").textContent = window.location.host || "127.0.0.1:7842";

      const pillTg = $("#pill-telegram");
      pillTg.textContent = s.telegram_configured ? "Telegram Ready" : "Setup Needed";
      pillTg.className = `status-pill ${s.telegram_configured ? "ok" : "warn"}`;

      const pillSch = $("#pill-scheduler");
      pillSch.textContent = s.scheduler_paused ? "Schedules Paused" : "Schedules Active";
      pillSch.className = `status-pill ${s.scheduler_paused ? "warn" : "ok"}`;

      $("#btn-pause-toggle").textContent = s.scheduler_paused ? "Resume Schedules" : "Pause Schedules";
      $("#badge-live").textContent = s.scheduler_paused ? "PAUSED" : "LIVE";

      const awakeBtn = $("#btn-awake-toggle");
      if (s.awake && s.awake.active) {
        awakeBtn.textContent = `Awake: ${formatDuration(s.awake.remaining_seconds)}`;
        awakeBtn.classList.add("btn-primary");
        awakeBtn.classList.remove("btn-secondary");
      } else {
        awakeBtn.textContent = "Awake: Off";
        awakeBtn.classList.remove("btn-primary");
        awakeBtn.classList.add("btn-secondary");
      }

      // Rail footer
      const botDot = $("#rail-bot-dot");
      if (s.bot_polling) {
        botDot.className = "status-dot";
        $("#rail-bot-state").textContent = "polling";
      } else if (s.telegram_configured) {
        botDot.className = "status-dot warn";
        $("#rail-bot-state").textContent = "bot off";
      } else {
        botDot.className = "status-dot off";
        $("#rail-bot-state").textContent = "unconfigured";
      }
      $("#rail-uptime-line").textContent = `Uptime ${formatDuration(s.uptime_seconds)} · v${s.version}`;

      $("#badge-schedules").textContent = `${s.schedules_active}`;
      $("#badge-captures").textContent = `${s.captures_total}`;
      if (s.agent) {
        $("#badge-agent").textContent = s.agent.running ? "busy" : s.agent.session?.provider || "claude";
      }
    } catch (err) {
      console.error("loadStatus failed:", err);
    }
  }

  $("#btn-pause-toggle").addEventListener("click", async () => {
    try {
      const paused = state.status?.scheduler_paused;
      await api(paused ? "/api/scheduler/resume" : "/api/scheduler/pause", { method: "POST" });
      toast(paused ? "Schedules resumed" : "Schedules paused");
      await loadStatus();
    } catch (err) {
      toast(err.message, "err");
    }
  });

  $("#btn-awake-toggle").addEventListener("click", async () => {
    try {
      const active = Boolean(state.status?.awake?.active);
      const duration = $("#awake-duration").value;
      await api("/api/awake", {
        method: "POST",
        body: { enabled: !active, duration },
      });
      toast(!active ? `Display kept awake for ${duration}` : "Keep-awake turned off");
      await loadStatus();
    } catch (err) {
      toast(err.message, "err");
    }
  });

  $("#btn-topbar-snap").addEventListener("click", () => {
    $("#quick-snap-form").requestSubmit();
  });

  // ---------- Contact Sheet Proof Card Renderer ----------

  function buildProofCard(cap, frameNum, featured = false) {
    const hasImg = Boolean(cap.file_path);
    const statusCls =
      cap.delivery_status === "sent"
        ? "ok"
        : cap.delivery_status === "failed"
          ? "err"
          : cap.delivery_status.startsWith("skipped")
            ? "warn"
            : "";
    const statusLabel = formatDeliveryLabel(cap.delivery_status);
    const modeTag = cap.hd_mode ? "HD PNG" : cap.target_type === "region" ? "REGION" : "PHOTO";
    const numStr = `#${String(frameNum).padStart(3, "0")}`;
    const targetLabel = cap.caption || `${cap.target_type}:${cap.target_value}`;
    const dimText = cap.width ? `${cap.width}×${cap.height} · ` : "";

    return `
      <article class="proof-card${featured ? " featured" : ""}">
        <div class="proof-frame${hasImg ? "" : " no-image"}" ${hasImg ? `data-open-cap="${escapeHtml(cap.id)}" role="button" tabindex="0" aria-label="Open capture ${numStr}"` : ""}>
          ${
            hasImg
              ? `<img src="/api/captures/${encodeURIComponent(cap.id)}/image" loading="lazy" alt="${escapeHtml(targetLabel)}" />`
              : `<svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="12" cy="12" r="9"/><path d="M9 12h6"/></svg><span class="proof-frame-note">${escapeHtml(statusLabel)} frame</span>`
          }
          <span class="proof-frame-badge">${escapeHtml(modeTag)}</span>
          <span class="proof-frame-num">${numStr}</span>
        </div>
        <div class="proof-caption-bar">
          <div style="min-width:0;flex:1;">
            <div class="proof-title" title="${escapeHtml(targetLabel)}">${escapeHtml(targetLabel)}</div>
            <div class="proof-sub">${escapeHtml(dimText)}${escapeHtml(formatRelative(cap.created_at))} · ${escapeHtml(cap.source)}</div>
          </div>
          <span class="status-pill ${statusCls}">${escapeHtml(statusLabel)}</span>
        </div>
      </article>`;
  }

  function wireProofCardClicks(container, pool) {
    container.querySelectorAll("[data-open-cap]").forEach((el) => {
      const open = () => {
        const cap = pool.find((x) => x.id === el.dataset.openCap);
        if (cap) openLightbox(cap);
      };
      el.addEventListener("click", open);
      el.addEventListener("keydown", (e) => {
        if (e.key === "Enter" || e.key === " ") {
          e.preventDefault();
          open();
        }
      });
    });
  }

  // ---------- Monitor Desk (Overview) ----------

  async function loadOverviewData() {
    try {
      const [capData, schedData, histData] = await Promise.all([
        api("/api/captures?limit=24"),
        api("/api/schedules"),
        api("/api/agent/history?limit=3"),
      ]);
      const allRecent = capData.captures || [];
      const total = capData.total || allRecent.length;
      state.capturesTotal = total;

      // Prefer captures with actual proof images on the Monitor Desk strip
      const withImages = allRecent
        .map((c, idx) => ({ cap: c, num: Math.max(1, total - idx) }))
        .filter((x) => Boolean(x.cap.file_path));
      const skippedCount = allRecent.filter((c) => !c.file_path).length;
      const featuredSet =
        withImages.length > 0
          ? withImages.slice(0, 4)
          : allRecent.slice(0, 4).map((c, idx) => ({ cap: c, num: Math.max(1, total - idx) }));

      const skipSuffix = skippedCount > 0 ? ` · ${skippedCount} unchanged skipped` : "";
      $("#contact-sheet-meta").textContent = `${total} stored capture${total === 1 ? "" : "s"}${skipSuffix}`;
      const strip = $("#recent-proof-strip");
      if (!featuredSet.length) {
        strip.innerHTML = `<div class="empty-inline"><strong>No proofs captured yet.</strong> Click <em>Capture &amp; Send</em> above or send <code>/snap</code> from Telegram to record your first frame.</div>`;
      } else {
        strip.innerHTML = featuredSet
          .map((item, i) => buildProofCard(item.cap, item.num, i === 0))
          .join("");
        wireProofCardClicks(
          strip,
          featuredSet.map((x) => x.cap)
        );
      }

      // Overview schedules table
      const scheds = schedData.schedules || [];
      const schedBox = $("#overview-schedules-box");
      if (!scheds.length) {
        schedBox.innerHTML = `<div class="empty-inline">No schedules configured yet. Add a recurring watch in <strong>Schedules</strong>.</div>`;
      } else {
        schedBox.innerHTML = `
          <div class="data-table-wrap">
            <table class="data-table">
              <thead><tr><th>Job</th><th>Cadence</th><th>Target</th><th>Status</th></tr></thead>
              <tbody>
                ${scheds
                  .slice(0, 5)
                  .map((s) => {
                    const trig =
                      s.trigger_type === "interval"
                        ? `every ${formatDuration(parseInt(s.trigger_value, 10))}`
                        : s.trigger_value;
                    return `
                    <tr>
                      <td><strong>${escapeHtml(s.name)}</strong></td>
                      <td class="mono-meta">${escapeHtml(trig)}</td>
                      <td class="mono-meta">${escapeHtml(s.target_type)}:${escapeHtml(s.target_value)}${s.hd_mode ? " · HD" : ""}</td>
                      <td><span class="status-pill ${s.enabled ? "ok" : "warn"}">${s.enabled ? "Active" : "Paused"}</span></td>
                    </tr>`;
                  })
                  .join("")}
              </tbody>
            </table>
          </div>`;
      }

      // Overview agent preview
      const st = histData.status || {};
      const sess = st.session || {};
      const projName = (sess.cwd || "").split("/").filter(Boolean).pop() || "projects";
      const turnCount = sess.turn_count || 0;
      $("#overview-agent-heading").textContent = `Agent Bridge · ${projName}`;
      $("#overview-agent-meta").textContent = `${sess.provider || "claude"} · ${st.permission_mode || "auto"} · ${turnCount} ${turnCount === 1 ? "turn" : "turns"}`;

      const msgs = (histData.messages || []).slice(-2);
      const agBox = $("#overview-agent-preview");
      if (!msgs.length) {
        agBox.innerHTML = `<div class="empty-inline">Send any plain text to your Telegram bot or open <strong>Agent Bridge</strong> to chat with Claude Code / <code>pi</code>.</div>`;
      } else {
        agBox.innerHTML = msgs
          .map((m) => {
            const snippet = m.reply.length > 280 ? `${m.reply.slice(0, 280)}…` : m.reply;
            return `
            <div class="chat-turn">
              <div class="chat-bubble user">${escapeHtml(m.prompt)}</div>
              <div class="chat-bubble assistant${m.status !== "ok" ? " err" : ""}">${renderSimpleMarkdown(snippet)}</div>
            </div>`;
          })
          .join("");
      }
    } catch (err) {
      console.error("loadOverviewData failed:", err);
    }
  }

  // ---------- Activity Log ----------

  async function loadEvents() {
    try {
      const data = await api("/api/events/log?limit=20");
      const list = $("#event-log-list");
      if (!data.events.length) {
        list.innerHTML = `<li class="empty-inline">No activity logged yet.</li>`;
        return;
      }
      list.innerHTML = data.events
        .map(
          (e) => `
          <li class="event-item">
            <span class="event-lvl ${escapeHtml(e.level)}">${escapeHtml(e.level)}</span>
            <span class="event-time">${new Date(e.created_at).toLocaleTimeString()}</span>
            <span>${escapeHtml(e.message)}</span>
          </li>`
        )
        .join("");
    } catch (err) {
      console.error(err);
    }
  }

  $("#btn-refresh-events").addEventListener("click", loadEvents);

  // ---------- Targets & Quick Snap ----------

  async function loadTargets() {
    try {
      const [dRes, wRes] = await Promise.all([api("/api/displays"), api("/api/windows")]);
      state.displays = dRes.displays || [];
      state.windows = wRes.windows || [];
      $("#badge-displays").textContent = `${state.displays.length}`;
      if (state.displays.length) {
        const d0 = state.displays[0];
        $("#rail-display-summary").textContent = `${state.displays.length} display${state.displays.length > 1 ? "s" : ""} · ${d0.width}×${d0.height}pt`;
      } else {
        $("#rail-display-summary").textContent = "No displays detected";
      }
      syncSnapTargetControl();
      renderTargetLists();
    } catch (err) {
      toast(`Failed to load targets: ${err.message}`, "err");
    }
  }

  function syncSnapTargetControl() {
    const type = $("#snap-target-type").value;
    const sel = $("#snap-target-select");
    const txt = $("#snap-target-text");

    if (type === "display") {
      sel.classList.remove("hidden");
      txt.classList.add("hidden");
      const opts = state.displays.map(
        (d) => `<option value="${d.index}">${escapeHtml(d.name)} (${d.width}×${d.height}pt)</option>`
      );
      opts.push(`<option value="all">All Displays (Stitched)</option>`);
      sel.innerHTML = opts.join("") || `<option value="1">Display 1</option>`;
    } else if (type === "window") {
      sel.classList.remove("hidden");
      txt.classList.add("hidden");
      if (!state.windows.length) {
        sel.innerHTML = `<option value="">No visible windows detected</option>`;
      } else {
        sel.innerHTML = state.windows
          .map(
            (w) =>
              `<option value="${w.window_id}">${escapeHtml(w.label)} (#${w.window_id})</option>`
          )
          .join("");
      }
    } else {
      sel.classList.add("hidden");
      txt.classList.remove("hidden");
    }
  }

  $("#snap-target-type").addEventListener("change", syncSnapTargetControl);
  $("#btn-refresh-targets").addEventListener("click", async () => {
    await loadTargets();
    toast("Refreshed displays and windows");
  });
  $("#btn-reload-windows").addEventListener("click", async () => {
    await loadTargets();
    toast("Refreshed displays and windows");
  });

  $("#quick-snap-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const btn = $("#btn-snap-now");
    const topBtn = $("#btn-topbar-snap");
    btn.disabled = true;
    topBtn.disabled = true;
    btn.textContent = "Capturing…";
    try {
      const targetType = $("#snap-target-type").value;
      const targetValue =
        targetType === "region" ? $("#snap-target-text").value.trim() : $("#snap-target-select").value;
      const caption = $("#snap-caption").value.trim() || null;
      const hdMode = $("#snap-hd").checked;
      const saveOnly = $("#snap-save-only").checked;

      const res = await api("/api/snap", {
        method: "POST",
        body: {
          target_type: targetType,
          target_value: targetValue,
          caption,
          hd_mode: hdMode,
          send_to_telegram: !saveOnly,
        },
      });
      if (res.ok) {
        toast(
          saveOnly
            ? `Saved locally (${res.capture.width}×${res.capture.height})`
            : `Sent to Telegram${hdMode ? " (HD PNG)" : ""}`
        );
      } else {
        toast(res.capture?.error_message || "Capture failed", "err");
      }
      await Promise.all([loadStatus(), loadOverviewData(), loadEvents()]);
    } catch (err) {
      toast(err.message, "err");
    } finally {
      btn.disabled = false;
      topBtn.disabled = false;
      btn.textContent = "Capture & Send";
    }
  });

  $("#notify-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const text = $("#notify-text").value.trim();
    if (!text) return;
    try {
      await api("/api/notify", { method: "POST", body: { text } });
      $("#notify-text").value = "";
      toast("Message sent to Telegram");
      await loadEvents();
    } catch (err) {
      toast(err.message, "err");
    }
  });

  // ---------- Targets & Proofing Loupe ----------

  function renderTargetLists() {
    const dList = $("#displays-list");
    dList.innerHTML = state.displays
      .map(
        (d) => `
        <button class="target-item" type="button" data-preview-type="display" data-preview-val="${d.index}">
          <div style="min-width:0;flex:1;">
            <div class="target-title">${escapeHtml(d.name)}</div>
            <div class="target-sub">${d.width}×${d.height}pt · ${d.pixel_width}×${d.pixel_height}px (${d.scale}x)</div>
          </div>
          <span class="status-pill">Preview</span>
        </button>`
      )
      .join("");

    const wList = $("#windows-list");
    if (!state.windows.length) {
      wList.innerHTML = `<div class="empty-inline">No visible windows detected. Check Screen Recording permission if empty.</div>`;
    } else {
      wList.innerHTML = state.windows
        .map(
          (w) => `
          <button class="target-item" type="button" data-preview-type="window" data-preview-val="${w.window_id}">
            <div style="min-width:0;flex:1;">
              <div class="target-title">${escapeHtml(w.owner_name)}${w.title ? ` — ${escapeHtml(w.title)}` : ""}</div>
              <div class="target-sub">#${w.window_id} · ${w.width}×${w.height} @ ${w.x},${w.y}</div>
            </div>
            <span class="status-pill">Preview</span>
          </button>`
        )
        .join("");
    }

    $$("[data-preview-type]").forEach((btn) => {
      btn.addEventListener("click", () => {
        $$("[data-preview-type]").forEach((b) => b.classList.remove("selected"));
        btn.classList.add("selected");
        capturePreview(btn.dataset.previewType, btn.dataset.previewVal);
      });
    });
  }

  async function capturePreview(targetType, targetValue) {
    $("#preview-placeholder").textContent = "Capturing preview frame…";
    $("#preview-placeholder").classList.remove("hidden");
    $("#crop-container").classList.add("hidden");
    clearCrop();

    try {
      const meta = await api("/api/preview", {
        method: "POST",
        body: { target_type: targetType, target_value: targetValue },
      });
      state.previewMeta = meta;
      const img = $("#preview-image");
      img.onload = () => {
        $("#preview-placeholder").classList.add("hidden");
        $("#crop-container").classList.remove("hidden");
      };
      img.src = meta.preview_url;
    } catch (err) {
      $("#preview-placeholder").textContent = `Preview failed: ${err.message}`;
      toast(err.message, "err");
    }
  }

  let dragging = false;
  let dragStart = { x: 0, y: 0 };
  const cropContainer = $("#crop-container");
  const cropBox = $("#crop-box");
  const previewImg = $("#preview-image");

  function clearCrop() {
    state.cropRegion = null;
    cropBox.classList.add("hidden");
    $("#crop-coords").textContent = "No region selected";
    $("#btn-snap-region").disabled = true;
    $("#btn-schedule-region").disabled = true;
    $("#btn-copy-region-cli").disabled = true;
  }

  function updateCropFromPixels(x1, y1, x2, y2) {
    const rect = previewImg.getBoundingClientRect();
    if (!rect.width || !rect.height) return;

    const left = Math.max(0, Math.min(x1, x2));
    const top = Math.max(0, Math.min(y1, y2));
    const width = Math.min(rect.width - left, Math.abs(x2 - x1));
    const height = Math.min(rect.height - top, Math.abs(y2 - y1));

    cropBox.style.left = `${left}px`;
    cropBox.style.top = `${top}px`;
    cropBox.style.width = `${width}px`;
    cropBox.style.height = `${height}px`;
    cropBox.classList.remove("hidden");

    if (width < 8 || height < 8) return;

    const meta = state.previewMeta;
    let ptOriginX = 0;
    let ptOriginY = 0;
    let ptWidth = meta?.width || previewImg.naturalWidth;
    let ptHeight = meta?.height || previewImg.naturalHeight;

    if (meta?.display) {
      ptOriginX = meta.display.x;
      ptOriginY = meta.display.y;
      ptWidth = meta.display.width;
      ptHeight = meta.display.height;
    } else if (meta?.target_type === "window") {
      const wObj = state.windows.find((w) => String(w.window_id) === String(meta.target_value));
      if (wObj) {
        ptOriginX = wObj.x;
        ptOriginY = wObj.y;
        ptWidth = wObj.width;
        ptHeight = wObj.height;
      }
    }

    const scaleX = ptWidth / rect.width;
    const scaleY = ptHeight / rect.height;

    const rx = Math.round(ptOriginX + left * scaleX);
    const ry = Math.round(ptOriginY + top * scaleY);
    const rw = Math.max(10, Math.round(width * scaleX));
    const rh = Math.max(10, Math.round(height * scaleY));

    state.cropRegion = { x: rx, y: ry, w: rw, h: rh };
    $("#crop-coords").textContent = `${rx},${ry} · ${rw}×${rh}pt`;
    $("#btn-snap-region").disabled = false;
    $("#btn-schedule-region").disabled = false;
    $("#btn-copy-region-cli").disabled = false;
  }

  cropContainer.addEventListener("mousedown", (e) => {
    const rect = previewImg.getBoundingClientRect();
    dragging = true;
    dragStart = { x: e.clientX - rect.left, y: e.clientY - rect.top };
    updateCropFromPixels(dragStart.x, dragStart.y, dragStart.x, dragStart.y);
  });

  window.addEventListener("mousemove", (e) => {
    if (!dragging) return;
    const rect = previewImg.getBoundingClientRect();
    const curX = Math.max(0, Math.min(rect.width, e.clientX - rect.left));
    const curY = Math.max(0, Math.min(rect.height, e.clientY - rect.top));
    updateCropFromPixels(dragStart.x, dragStart.y, curX, curY);
  });

  window.addEventListener("mouseup", () => {
    dragging = false;
  });

  $("#btn-clear-crop").addEventListener("click", clearCrop);

  $("#btn-snap-region").addEventListener("click", async () => {
    if (!state.cropRegion) return;
    const r = state.cropRegion;
    const regionStr = `${r.x},${r.y},${r.w},${r.h}`;
    try {
      const res = await api("/api/snap", {
        method: "POST",
        body: {
          target_type: "region",
          target_value: regionStr,
          hd_mode: true,
          send_to_telegram: true,
        },
      });
      if (res.ok) toast(`Region ${regionStr} sent to Telegram (HD PNG)`);
      else toast(res.capture?.error_message || "Region capture failed", "err");
      await loadStatus();
    } catch (err) {
      toast(err.message, "err");
    }
  });

  $("#btn-schedule-region").addEventListener("click", () => {
    if (!state.cropRegion) return;
    const r = state.cropRegion;
    $("#sched-target-type").value = "region";
    $("#sched-target-value").value = `${r.x},${r.y},${r.w},${r.h}`;
    $("#sched-hd").checked = true;
    switchTab("schedules");
    $("#sched-name").focus();
    toast("Filled region coordinates into schedule form");
  });

  $("#btn-copy-region-cli").addEventListener("click", async () => {
    if (!state.cropRegion) return;
    const r = state.cropRegion;
    const cmd = `screenpulse snap --region "${r.x},${r.y},${r.w},${r.h}" --hd --json`;
    await navigator.clipboard.writeText(cmd);
    toast("Copied CLI command");
  });

  // ---------- Schedules ----------

  $("#sched-trigger-type").addEventListener("change", (e) => {
    const isCron = e.target.value === "cron";
    $("#sched-trigger-label").textContent = isCron
      ? "Cron Expression (e.g. */15 * * * *)"
      : "Interval (e.g. 5m, 15m, 1h)";
    $("#sched-trigger-value").value = isCron ? "*/15 * * * *" : "15m";
  });

  $$(".chip[data-interval]").forEach((chip) => {
    chip.addEventListener("click", () => {
      $("#sched-trigger-type").value = "interval";
      $("#sched-trigger-label").textContent = "Interval (e.g. 5m, 15m, 1h)";
      $("#sched-trigger-value").value = chip.dataset.interval;
    });
  });

  $("#schedule-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const stallRaw = $("#sched-stall").value.trim();
    const body = {
      name: $("#sched-name").value.trim(),
      trigger_type: $("#sched-trigger-type").value,
      trigger_value: $("#sched-trigger-value").value.trim(),
      target_type: $("#sched-target-type").value,
      target_value: $("#sched-target-value").value.trim(),
      caption_template: $("#sched-caption").value.trim() || "[{job_name}] {timestamp} • {target}",
      hd_mode: $("#sched-hd").checked,
      only_if_changed: $("#sched-diff").checked,
      stall_after_ticks: stallRaw ? parseInt(stallRaw, 10) : null,
      until: $("#sched-until").value.trim() || null,
    };
    try {
      await api("/api/schedules", { method: "POST", body });
      $("#sched-name").value = "";
      $("#sched-until").value = "";
      toast(`Created schedule '${body.name}'`);
      await Promise.all([loadSchedules(), loadStatus(), loadOverviewData()]);
    } catch (err) {
      toast(err.message, "err");
    }
  });

  async function loadSchedules() {
    try {
      const data = await api("/api/schedules");
      state.schedules = data.schedules || [];
      renderSchedules();
    } catch (err) {
      toast(`Failed to load schedules: ${err.message}`, "err");
    }
  }

  function renderSchedules() {
    const container = $("#schedules-list");
    if (!state.schedules.length) {
      container.innerHTML = `<div class="empty-inline">No schedules yet. Create one above or via <code>screenpulse schedule add</code>.</div>`;
      return;
    }

    container.innerHTML = state.schedules
      .map((s) => {
        const trig =
          s.trigger_type === "interval"
            ? `every ${formatDuration(parseInt(s.trigger_value, 10))}`
            : `cron ${s.trigger_value}`;
        const badges = [
          `<span class="status-pill ${s.enabled ? "ok" : "warn"}">${s.enabled ? "Active" : "Paused"}</span>`,
          s.hd_mode ? `<span class="status-pill">HD PNG</span>` : "",
          s.only_if_changed ? `<span class="status-pill">Diff</span>` : "",
          s.stall_after_ticks ? `<span class="status-pill">Stall ≥ ${s.stall_after_ticks}</span>` : "",
        ]
          .filter(Boolean)
          .join("");

        return `
        <div class="schedule-row ${s.enabled ? "" : "disabled"}">
          <div class="schedule-main">
            <div class="schedule-title">
              <span>${escapeHtml(s.name)}</span>
              ${badges}
            </div>
            <div class="schedule-meta">
              <span>Cadence: ${escapeHtml(trig)}</span>
              <span>Target: ${escapeHtml(s.target_type)}:${escapeHtml(s.target_value)}</span>
              <span>Next: ${formatTime(s.next_run_at)}</span>
              <span>Last: ${escapeHtml(s.last_status || "never")}</span>
              ${s.expires_at ? `<span>Expires: ${formatTime(s.expires_at)}</span>` : ""}
            </div>
          </div>
          <div class="actions">
            <button class="btn btn-secondary btn-sm" type="button" data-sched-run="${s.id}">Run Now</button>
            <button class="btn btn-ghost btn-sm" type="button" data-sched-toggle="${s.id}" data-enabled="${s.enabled}">
              ${s.enabled ? "Pause" : "Resume"}
            </button>
            <button class="btn btn-danger btn-sm" type="button" data-sched-del="${s.id}">Delete</button>
          </div>
        </div>`;
      })
      .join("");

    $$("[data-sched-run]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        btn.disabled = true;
        try {
          const res = await api(`/api/schedules/${btn.dataset.schedRun}/run`, { method: "POST" });
          toast(`Run result: ${res.capture.delivery_status}`);
          await Promise.all([loadSchedules(), loadStatus(), loadOverviewData()]);
        } catch (err) {
          toast(err.message, "err");
        } finally {
          btn.disabled = false;
        }
      });
    });

    $$("[data-sched-toggle]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const currentlyEnabled = btn.dataset.enabled === "true";
        try {
          await api(`/api/schedules/${btn.dataset.schedToggle}`, {
            method: "PATCH",
            body: { enabled: !currentlyEnabled },
          });
          await Promise.all([loadSchedules(), loadStatus(), loadOverviewData()]);
        } catch (err) {
          toast(err.message, "err");
        }
      });
    });

    $$("[data-sched-del]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        try {
          await api(`/api/schedules/${btn.dataset.schedDel}`, { method: "DELETE" });
          toast("Deleted schedule");
          await Promise.all([loadSchedules(), loadStatus(), loadOverviewData()]);
        } catch (err) {
          toast(err.message, "err");
        }
      });
    });
  }

  $("#btn-reload-schedules").addEventListener("click", loadSchedules);

  // ---------- Contact Sheet Gallery & Lightbox ----------

  async function loadCaptures() {
    try {
      const source = $("#gallery-filter-source").value;
      const qs = source ? `?source=${encodeURIComponent(source)}&limit=60` : "?limit=60";
      const data = await api(`/api/captures${qs}`);
      state.captures = data.captures || [];
      state.capturesTotal = data.total || state.captures.length;
      renderGallery();
    } catch (err) {
      toast(`Failed to load captures: ${err.message}`, "err");
    }
  }

  function renderGallery() {
    const grid = $("#gallery-grid");
    if (!state.captures.length) {
      grid.innerHTML = `<div class="empty-inline">No captures match this filter yet.</div>`;
      return;
    }
    const baseNum = state.capturesTotal || state.captures.length;
    grid.innerHTML = state.captures
      .map((c, idx) => buildProofCard(c, Math.max(1, baseNum - idx), false))
      .join("");
    wireProofCardClicks(grid, state.captures);
  }

  $("#gallery-filter-source").addEventListener("change", loadCaptures);
  $("#btn-reload-gallery").addEventListener("click", loadCaptures);

  function openLightbox(cap) {
    state.lightboxCapture = cap;
    $("#lb-title").textContent = cap.caption || `${cap.target_type}:${cap.target_value}`;
    const diffStr = cap.diff_score != null ? ` · diff ${cap.diff_score.toFixed(4)}` : "";
    $("#lb-meta").textContent = `${cap.source} · ${cap.delivery_status} · ${cap.width}×${cap.height} · ${formatTime(cap.created_at)}${diffStr}`;
    const img = $("#lb-img");
    if (cap.file_path) {
      img.src = `/api/captures/${encodeURIComponent(cap.id)}/image`;
      img.classList.remove("hidden");
    } else {
      img.classList.add("hidden");
    }
    $("#lightbox-modal").classList.remove("hidden");
  }

  function closeLightbox() {
    $("#lightbox-modal").classList.add("hidden");
    state.lightboxCapture = null;
  }

  $("#lb-close").addEventListener("click", closeLightbox);
  $("#lightbox-backdrop").addEventListener("click", closeLightbox);

  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape") {
      closeLightbox();
      closeDrawer();
    }
  });

  $("#lb-resend-photo").addEventListener("click", async () => {
    if (!state.lightboxCapture) return;
    try {
      await api(`/api/captures/${state.lightboxCapture.id}/resend`, {
        method: "POST",
        body: { hd_mode: false },
      });
      toast("Resent photo to Telegram");
    } catch (err) {
      toast(err.message, "err");
    }
  });

  $("#lb-resend-hd").addEventListener("click", async () => {
    if (!state.lightboxCapture) return;
    try {
      await api(`/api/captures/${state.lightboxCapture.id}/resend`, {
        method: "POST",
        body: { hd_mode: true },
      });
      toast("Resent HD PNG to Telegram");
    } catch (err) {
      toast(err.message, "err");
    }
  });

  $("#lb-delete").addEventListener("click", async () => {
    if (!state.lightboxCapture) return;
    try {
      await api(`/api/captures/${state.lightboxCapture.id}`, { method: "DELETE" });
      closeLightbox();
      toast("Capture deleted");
      await Promise.all([loadCaptures(), loadOverviewData(), loadStatus()]);
    } catch (err) {
      toast(err.message, "err");
    }
  });

  // ---------- Agent Bridge ----------

  function renderAgentStatus(st) {
    if (!st) return;
    const pill = $("#agent-run-pill");
    const cancelBtn = $("#btn-agent-cancel");
    const sendBtn = $("#btn-agent-send");
    if (st.running) {
      pill.textContent = `Running (${st.running_elapsed_seconds}s)`;
      pill.className = "status-pill warn";
      cancelBtn.classList.remove("hidden");
      sendBtn.disabled = true;
      sendBtn.textContent = "Working…";
    } else {
      pill.textContent = st.enabled ? "Ready" : "Disabled";
      pill.className = `status-pill ${st.enabled ? "ok" : "warn"}`;
      cancelBtn.classList.add("hidden");
      sendBtn.disabled = false;
      sendBtn.textContent = "Send";
    }

    const sess = st.session || {};
    $("#agent-provider-select").value = sess.provider || "claude";
    $("#agent-perm-select").value = st.permission_mode || "auto";
    const sid = sess.session_id ? `${sess.session_id.slice(0, 12)}…` : "new";
    const modeTxt = st.continue_latest ? "continue latest terminal" : `session ${sid}`;
    $("#agent-session-meta").textContent =
      `CWD ${sess.cwd || ""} · ${modeTxt} · ${sess.turn_count || 0} turns · Plain Telegram texts ${st.plain_text_to_agent ? "ON" : "OFF"}`;
  }

  function renderAgentMessages(messages) {
    const log = $("#agent-chat-log");
    if (!messages || !messages.length) {
      log.innerHTML = `<div class="empty-inline">No agent messages yet. Send a message from Telegram or type a prompt below.</div>`;
      return;
    }
    log.innerHTML = messages
      .map((m) => {
        const secs = ((m.duration_ms || 0) / 1000).toFixed(1);
        const cost = m.cost_usd != null ? ` · $${m.cost_usd.toFixed(4)}` : "";
        const proj = (m.cwd || "").split("/").filter(Boolean).pop() || m.cwd;
        const errCls = m.status !== "ok" ? " err" : "";
        return `
        <div class="chat-turn">
          <div class="chat-bubble user">${escapeHtml(m.prompt)}</div>
          <div class="chat-meta" style="align-self:flex-end;">via ${escapeHtml(m.source)} · ${formatTime(m.created_at)}</div>
          <div class="chat-bubble assistant${errCls}">${renderSimpleMarkdown(m.reply)}</div>
          <div class="chat-meta">${escapeHtml(m.provider)} (${escapeHtml(proj)}) · ${escapeHtml(m.status)} · ${secs}s${cost}</div>
        </div>`;
      })
      .join("");
    log.scrollTop = log.scrollHeight;
  }

  async function loadAgentTab() {
    try {
      const [hist, projData] = await Promise.all([
        api("/api/agent/history?limit=40"),
        api("/api/agent/projects"),
      ]);
      const st = hist.status;
      const sel = $("#agent-project-select");
      const currentCwd = st?.session?.cwd || "";
      const projects = projData.projects || [];
      const opts = [
        `<option value="${escapeHtml(projData.projects_root)}">${escapeHtml(projData.projects_root)} (root)</option>`,
        ...projects.map(
          (p) => `<option value="${escapeHtml(p.path)}">${escapeHtml(p.name)}</option>`
        ),
      ];
      if (currentCwd && !projects.some((p) => p.path === currentCwd) && currentCwd !== st.projects_root) {
        opts.unshift(`<option value="${escapeHtml(currentCwd)}">${escapeHtml(currentCwd)}</option>`);
      }
      sel.innerHTML = opts.join("");
      if (currentCwd) sel.value = currentCwd;

      renderAgentStatus(st);
      renderAgentMessages(hist.messages || []);
    } catch (err) {
      toast(`Failed to load agent bridge: ${err.message}`, "err");
    }
  }

  $("#agent-project-select").addEventListener("change", async (e) => {
    try {
      const res = await api("/api/agent/project", {
        method: "POST",
        body: { target: e.target.value },
      });
      renderAgentStatus(res.status);
      toast(`Switched project to ${res.session.cwd}`);
    } catch (err) {
      toast(err.message, "err");
    }
  });

  $("#agent-provider-select").addEventListener("change", async (e) => {
    try {
      await api("/api/settings", {
        method: "PUT",
        body: { agent_provider: e.target.value },
      });
      await loadAgentTab();
      toast(`Switched agent provider to ${e.target.value}`);
    } catch (err) {
      toast(err.message, "err");
    }
  });

  $("#agent-perm-select").addEventListener("change", async (e) => {
    try {
      await api("/api/settings", {
        method: "PUT",
        body: { agent_permission_mode: e.target.value },
      });
      await loadAgentTab();
      toast(`Permission mode set to ${e.target.value}`);
    } catch (err) {
      toast(err.message, "err");
    }
  });

  $("#btn-agent-new").addEventListener("click", async () => {
    try {
      const res = await api("/api/agent/new", { method: "POST", body: {} });
      renderAgentStatus(res.status);
      toast("Started a fresh agent conversation");
    } catch (err) {
      toast(err.message, "err");
    }
  });

  $("#btn-agent-cancel").addEventListener("click", async () => {
    try {
      await api("/api/agent/cancel", { method: "POST" });
      toast("Cancelled active agent run");
      await loadAgentTab();
    } catch (err) {
      toast(err.message, "err");
    }
  });

  $("#btn-agent-refresh").addEventListener("click", loadAgentTab);

  $("#agent-ask-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const input = $("#agent-prompt-input");
    const prompt = input.value.trim();
    if (!prompt) return;
    input.value = "";
    const sendBtn = $("#btn-agent-send");
    sendBtn.disabled = true;
    sendBtn.textContent = "Working…";
    try {
      const res = await api("/api/agent/ask", {
        method: "POST",
        body: { prompt },
      });
      if (!res.ok) toast(`Agent status: ${res.status}`, "err");
      await Promise.all([loadAgentTab(), loadOverviewData()]);
    } catch (err) {
      toast(err.message, "err");
    } finally {
      sendBtn.disabled = false;
      sendBtn.textContent = "Send";
    }
  });

  // ---------- Settings & Doctor ----------

  async function loadSettings() {
    try {
      const { settings } = await api("/api/settings");
      $("#set-bot-token").value = "";
      $("#set-token-hint").textContent = settings.telegram.has_bot_token
        ? `Saved token: ${settings.telegram.bot_token_masked}`
        : "No bot token configured yet.";
      $("#set-chat-id").value = settings.telegram.chat_id || "";
      $("#set-bot-enabled").checked = Boolean(settings.telegram.bot_enabled);
      $("#set-default-hd").checked = Boolean(settings.telegram.default_hd);
      $("#set-default-target-type").value = settings.capture.default_target_type || "display";
      $("#set-default-target-value").value = settings.capture.default_target_value || "1";
      $("#set-jpeg-quality").value = settings.capture.jpeg_quality ?? 88;
      $("#set-photo-max-width").value = settings.capture.photo_max_width ?? 1920;
      $("#set-skip-locked").checked = Boolean(settings.capture.skip_when_locked);
      $("#set-notify-locked").checked = Boolean(settings.capture.notify_on_lock);
      $("#set-max-captures").value = settings.retention.max_captures ?? 200;
      $("#set-max-days").value = settings.retention.max_days ?? 7;
      if (settings.agent) {
        $("#set-agent-enabled").checked = Boolean(settings.agent.enabled);
        $("#set-agent-plain-text").checked = Boolean(settings.agent.plain_text_to_agent);
        $("#set-agent-continue-latest").checked = settings.agent.continue_latest !== false;
        $("#set-agent-projects-root").value = settings.agent.projects_root || "~/projects";
        $("#set-agent-model").value = settings.agent.model || "";
        $("#set-agent-timeout").value = settings.agent.timeout_seconds ?? 300;
      }
    } catch (err) {
      toast(`Failed to load settings: ${err.message}`, "err");
    }
  }

  $("#settings-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    try {
      const body = {
        telegram_chat_id: $("#set-chat-id").value.trim(),
        telegram_bot_enabled: $("#set-bot-enabled").checked,
        telegram_default_hd: $("#set-default-hd").checked,
        default_target_type: $("#set-default-target-type").value,
        default_target_value: $("#set-default-target-value").value.trim(),
        jpeg_quality: parseInt($("#set-jpeg-quality").value, 10),
        photo_max_width: parseInt($("#set-photo-max-width").value, 10),
        skip_when_locked: $("#set-skip-locked").checked,
        notify_on_lock: $("#set-notify-locked").checked,
        max_captures: parseInt($("#set-max-captures").value, 10),
        max_days: parseInt($("#set-max-days").value, 10),
        agent_enabled: $("#set-agent-enabled").checked,
        agent_plain_text_to_agent: $("#set-agent-plain-text").checked,
        agent_continue_latest: $("#set-agent-continue-latest").checked,
        agent_projects_root: $("#set-agent-projects-root").value.trim(),
        agent_model: $("#set-agent-model").value.trim(),
        agent_timeout_seconds: parseInt($("#set-agent-timeout").value, 10),
      };
      const tok = $("#set-bot-token").value.trim();
      if (tok) body.telegram_bot_token = tok;
      await api("/api/settings", { method: "PUT", body });
      toast("Settings saved");
      await Promise.all([loadSettings(), loadStatus(), loadDoctor()]);
    } catch (err) {
      toast(err.message, "err");
    }
  });

  $("#btn-detect-chat").addEventListener("click", async () => {
    try {
      const token = $("#set-bot-token").value.trim() || null;
      const res = await api("/api/telegram/detect-chat", {
        method: "POST",
        body: { bot_token: token },
      });
      $("#set-chat-id").value = res.chat_id;
      toast(`Detected Chat ID ${res.chat_id} (${res.first_name || res.username || res.chat_type})`);
    } catch (err) {
      toast(err.message, "err");
    }
  });

  $("#btn-test-telegram").addEventListener("click", async () => {
    try {
      const token = $("#set-bot-token").value.trim() || null;
      const chatId = $("#set-chat-id").value.trim() || null;
      const res = await api("/api/telegram/test", {
        method: "POST",
        body: { bot_token: token, chat_id: chatId },
      });
      toast(`Test message delivered via @${res.bot_username}`);
    } catch (err) {
      toast(err.message, "err");
    }
  });

  async function loadDoctor() {
    const out = $("#doctor-output");
    try {
      const d = await api("/api/doctor");
      if (d.telegram_bot_username) {
        $("#rail-bot-label").textContent = `@${d.telegram_bot_username}`;
      }
      const permLabel =
        d.screen_recording_permission === true
          ? `<span class="status-pill ok">Granted</span>`
          : d.screen_recording_permission === false
            ? `<span class="status-pill err">Missing — enable in System Settings</span>`
            : `<span class="status-pill">Unknown</span>`;
      const tgLabel = d.telegram_auth_ok
        ? `<span class="status-pill ok">@${escapeHtml(d.telegram_bot_username)}</span>`
        : `<span class="status-pill err">${escapeHtml(d.telegram_error || "Not configured")}</span>`;
      const bins = d.agent_binaries || {};

      out.innerHTML = `
        <div class="doctor-row"><span>Screen Recording Permission</span>${permLabel}</div>
        <div class="doctor-row"><span>Telegram Bot Auth</span>${tgLabel}</div>
        <div class="doctor-row"><span>Telegram Chat ID</span><span class="status-pill ${d.telegram_chat_id_set ? "ok" : "warn"}">${d.telegram_chat_id_set ? "Configured" : "Missing"}</span></div>
        <div class="doctor-row"><span>Claude Code CLI</span><span class="status-pill ${bins.claude ? "ok" : "warn"}">${bins.claude ? "Detected" : "Not found"}</span></div>
        <div class="doctor-row"><span>Pi CLI</span><span class="status-pill ${bins.pi ? "ok" : "warn"}">${bins.pi ? "Detected" : "Not found"}</span></div>
        <div class="doctor-row"><span>Active Displays</span><span class="coord-badge">${d.displays_count}</span></div>
        <div class="doctor-row"><span>SQLite DB</span><span class="mono-meta">${escapeHtml(d.db_path)}</span></div>
      `;
    } catch (err) {
      out.innerHTML = `<div class="muted">Doctor error: ${escapeHtml(err.message)}</div>`;
    }
  }

  $("#btn-run-doctor").addEventListener("click", loadDoctor);

  $("#btn-copy-agent-cli").addEventListener("click", async () => {
    await navigator.clipboard.writeText($("#agent-cli-snippet").textContent);
    toast("Copied CLI commands");
  });

  // ---------- Live SSE Updates ----------

  function connectSSE() {
    const es = new EventSource("/api/events");
    const refreshAll = () => {
      loadStatus();
      loadEvents();
      if ($("#tab-overview").classList.contains("active")) loadOverviewData();
      if ($("#tab-schedules").classList.contains("active")) loadSchedules();
      if ($("#tab-gallery").classList.contains("active")) loadCaptures();
    };
    es.addEventListener("capture_created", refreshAll);
    es.addEventListener("capture_deleted", refreshAll);
    es.addEventListener("schedules_changed", refreshAll);
    es.addEventListener("awake_changed", () => loadStatus());
    es.addEventListener("notification_sent", () => loadEvents());
    es.addEventListener("agent_status", () => {
      loadStatus();
      if ($("#tab-overview").classList.contains("active")) loadOverviewData();
      if ($("#tab-agent").classList.contains("active")) loadAgentTab();
    });
    es.addEventListener("agent_message", () => {
      loadStatus();
      loadEvents();
      if ($("#tab-overview").classList.contains("active")) loadOverviewData();
      if ($("#tab-agent").classList.contains("active")) loadAgentTab();
    });
    es.onerror = () => {};
  }

  // ---------- Bootstrap ----------

  async function init() {
    await Promise.all([loadStatus(), loadTargets(), loadOverviewData(), loadEvents(), loadDoctor()]);
    connectSSE();
    setInterval(loadStatus, 15000);
  }

  init();
})();
