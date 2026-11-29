(() => {
  "use strict";

  const TOKEN_KEY = "thinkpad_remote_token";
  const urlParams = new URLSearchParams(window.location.search);
  let token = urlParams.get("token") || localStorage.getItem(TOKEN_KEY) || "";
  if (urlParams.get("token")) {
    localStorage.setItem(TOKEN_KEY, token);
  }

  const $ = (id) => document.getElementById(id);
  const els = {
    connLed: $("conn-led"),
    connLabel: $("conn-label"),
    hostName: $("host-name"),
    pillBat: $("pill-bat"),
    pillTemp: $("pill-temp"),
    mediaPlayer: $("media-player"),
    mediaTitle: $("media-title"),
    mediaArtist: $("media-artist"),
    eqBars: $("eq-bars"),
    iconPlay: $("icon-play"),
    iconPause: $("icon-pause"),
    volValue: $("vol-value"),
    volTrack: $("vol-track"),
    volFill: $("vol-fill"),
    volPillTxt: $("vol-pill-txt"),
    briValue: $("bri-value"),
    briTrack: $("bri-track"),
    briFill: $("bri-fill"),
    briPillTxt: $("bri-pill-txt"),
    btnMute: $("btn-mute"),
    btnMicMute: $("btn-mic-mute"),
    btnDnd: $("btn-dnd"),
    winClass: $("win-class"),
    winTitle: $("win-title"),
    sysClock: $("sys-clock"),
    sysCpu: $("sys-cpu"),
    sysRam: $("sys-ram"),
    sysBat: $("sys-bat"),
    barCpu: $("bar-cpu"),
    barRam: $("bar-ram"),
    barBat: $("bar-bat"),
    sinkList: $("sink-list"),
    scUrl: $("sc-url"),
    clipText: $("clip-text"),
    urlInput: $("url-input"),
    shotBox: $("shot-box"),
    toast: $("toast"),
    authOverlay: $("auth-overlay"),
    authForm: $("auth-form"),
    pinInput: $("pin-input"),
    authError: $("auth-error"),
    confirmOverlay: $("confirm-overlay"),
    confirmText: $("confirm-text"),
    confirmOk: $("confirm-ok"),
    confirmCancel: $("confirm-cancel"),
  };

  let draggingVol = false;
  let draggingBri = false;
  let pendingConfirmAction = null;
  let toastTimer = null;

  function showToast(msg) {
    if (!msg) return;
    els.toast.textContent = msg;
    els.toast.classList.add("show");
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => els.toast.classList.remove("show"), 2000);
  }

  function setOnline(isOnline, text) {
    els.connLed.classList.toggle("online", isOnline);
    els.connLed.classList.toggle("offline", !isOnline);
    els.connLabel.textContent = text;
  }

  function setSliderVisual(fillEl, labelEl, pillTxtEl, trackEl, val, min, max, suffix = "%") {
    const clamped = Math.max(min, Math.min(max, val));
    const pctWidth = ((clamped - min) / (max - min)) * 100;
    fillEl.style.width = `${Math.max(0, Math.min(100, pctWidth))}%`;
    trackEl.setAttribute("aria-valuenow", String(clamped));
    if (labelEl) labelEl.textContent = `${clamped}${suffix}`;
    if (pillTxtEl) pillTxtEl.textContent = `${clamped}%`;
  }

  async function api(path, options = {}) {
    const headers = Object.assign({}, options.headers || {});
    if (token) headers["X-Remote-Token"] = token;
    if (options.body && typeof options.body === "object") {
      headers["Content-Type"] = "application/json";
      options.body = JSON.stringify(options.body);
    }
    const res = await fetch(path, Object.assign({}, options, { headers }));
    if (res.status === 401) {
      els.authOverlay.classList.remove("hidden");
      throw new Error("unauthorized");
    }
    return res;
  }

  async function sendAction(action, payload = {}, silent = false) {
    try {
      const res = await api("/api/action", {
        method: "POST",
        body: { action, payload },
      });
      const data = await res.json();
      if (data.state) renderState(data.state);
      if (!silent || !data.ok) showToast(data.message || (data.ok ? "Готово" : "Ошибка"));
    } catch (err) {
      if (err.message !== "unauthorized") showToast("Нет связи с ПК");
    }
  }

  function renderState(state) {
    if (!state) return;
    setOnline(true, "Онлайн");

    const sys = state.system || {};
    if (sys.hostname) els.hostName.textContent = sys.hostname;
    els.sysClock.textContent = sys.time || "--:--";

    const bat = sys.battery || {};
    const batTxt = bat.percent !== null && bat.percent !== undefined
      ? `${bat.percent}%${bat.charging ? "⚡" : ""}`
      : "AC";
    els.pillBat.textContent = batTxt;
    els.sysBat.textContent = batTxt;
    els.barBat.style.width = `${bat.percent ?? 100}%`;

    const tempTxt = sys.temp_c !== null && sys.temp_c !== undefined ? `${Math.round(sys.temp_c)}°C` : "--°C";
    els.pillTemp.textContent = tempTxt;

    const cpuPct = sys.cpu_percent ?? 0;
    els.sysCpu.textContent = `${cpuPct}% (${sys.load_1m ?? 0})`;
    els.barCpu.style.width = `${cpuPct}%`;

    const mem = sys.memory || {};
    els.sysRam.textContent = `${mem.used_gb ?? 0} / ${mem.total_gb ?? 0} GB`;
    els.barRam.style.width = `${mem.percent ?? 0}%`;

    els.btnDnd.classList.toggle("is-on", Boolean(sys.dnd));

    // Media
    const media = state.media || {};
    if (media.available) {
      els.mediaPlayer.textContent = media.player || "MPRIS";
      els.mediaTitle.textContent = media.title || "Без названия";
      els.mediaArtist.textContent = media.artist || media.status || "";
    } else {
      els.mediaPlayer.textContent = "Ожидание";
      els.mediaTitle.textContent = "Нет активного трека";
      els.mediaArtist.textContent = "Запустите плеер или видео на ПК";
    }
    const isPlaying = media.status === "Playing";
    els.iconPlay.classList.toggle("hidden", isPlaying);
    els.iconPause.classList.toggle("hidden", !isPlaying);
    els.eqBars.classList.toggle("playing", isPlaying);

    // Audio
    const audio = state.audio || {};
    if (!draggingVol) {
      const vol = audio.volume ?? 0;
      const suffix = audio.muted ? "% · Mute" : "%";
      setSliderVisual(els.volFill, els.volValue, els.volPillTxt, els.volTrack, vol, 0, 120, suffix);
    }
    els.btnMute.classList.toggle("is-warn", Boolean(audio.muted));
    els.btnMicMute.classList.toggle("is-warn", Boolean(audio.mic_muted));
    renderSinks(audio.sinks || []);

    // Brightness
    const bri = state.brightness || {};
    if (!draggingBri && bri.available) {
      setSliderVisual(els.briFill, els.briValue, els.briPillTxt, els.briTrack, bri.percent, 1, 100, "%");
    } else if (!bri.available) {
      els.briValue.textContent = "Н/Д";
    }

    // Hyprland
    const hypr = state.hyprland || {};
    const wsMap = new Map((hypr.workspaces || []).map((w) => [String(w.id), w]));
    document.querySelectorAll(".ws-pill[data-ws]").forEach((btn) => {
      const id = btn.dataset.ws;
      const info = wsMap.get(id);
      btn.classList.toggle("active", Boolean(info && info.active));
      btn.classList.toggle("occupied", Boolean(info && info.windows > 0));
    });
    const win = hypr.active_window || {};
    els.winClass.textContent = win.class || "—";
    els.winTitle.textContent = win.title || "Рабочий стол";

    if (state.server && state.server.primary_url) {
      els.scUrl.textContent = `${state.server.primary_url}/api/shortcut`;
    }
  }

  function renderSinks(sinks) {
    els.sinkList.replaceChildren();
    if (!sinks.length) {
      const empty = document.createElement("span");
      empty.className = "muted-note";
      empty.style.padding = "12px 14px";
      empty.textContent = "Аудиовыходы не найдены";
      els.sinkList.appendChild(empty);
      return;
    }
    sinks.forEach((s) => {
      const btn = document.createElement("button");
      btn.className = "sink-row ios-press";
      const label = document.createElement("span");
      label.textContent = s.description;
      const check = document.createElement("span");
      check.className = "sink-check";
      check.textContent = s.active ? "✓" : "";
      btn.append(label, check);
      btn.addEventListener("click", () => sendAction("sink_set", { name: s.name }));
      els.sinkList.appendChild(btn);
    });
  }

  async function refreshState() {
    if (document.visibilityState === "hidden") return;
    try {
      const res = await api("/api/state");
      if (!res.ok) throw new Error("bad_status");
      const data = await res.json();
      renderState(data);
    } catch (err) {
      if (err.message !== "unauthorized") {
        setOnline(false, "Нет связи");
      }
    }
  }

  // Interactive Control Center Pill Slider
  function bindPillSlider({ track, fill, label, pillTxt, min, max, onDragStart, onDragEnd, onSend }) {
    let active = false;
    let debounceTimer = null;
    let lastVal = min;

    function valueFromClientX(clientX) {
      const rect = track.getBoundingClientRect();
      const ratio = Math.max(0, Math.min(1, (clientX - rect.left) / Math.max(1, rect.width)));
      return Math.round(min + ratio * (max - min));
    }

    function updateFromPointer(clientX, immediate = false) {
      const val = valueFromClientX(clientX);
      lastVal = val;
      setSliderVisual(fill, label, pillTxt, track, val, min, max, "%");
      clearTimeout(debounceTimer);
      if (immediate) {
        onSend(val);
      } else {
        debounceTimer = setTimeout(() => onSend(val), 85);
      }
    }

    track.addEventListener("pointerdown", (ev) => {
      active = true;
      onDragStart();
      track.classList.add("dragging");
      track.setPointerCapture(ev.pointerId);
      updateFromPointer(ev.clientX);
    });

    track.addEventListener("pointermove", (ev) => {
      if (!active) return;
      updateFromPointer(ev.clientX);
    });

    function finish(ev) {
      if (!active) return;
      active = false;
      track.classList.remove("dragging");
      onDragEnd();
      updateFromPointer(ev.clientX, true);
    }

    track.addEventListener("pointerup", finish);
    track.addEventListener("pointercancel", () => {
      if (!active) return;
      active = false;
      track.classList.remove("dragging");
      onDragEnd();
      onSend(lastVal);
    });
  }

  bindPillSlider({
    track: els.volTrack,
    fill: els.volFill,
    label: els.volValue,
    pillTxt: els.volPillTxt,
    min: 0,
    max: 120,
    onDragStart: () => { draggingVol = true; },
    onDragEnd: () => { draggingVol = false; },
    onSend: (v) => sendAction("volume_set", { value: v }, true),
  });

  bindPillSlider({
    track: els.briTrack,
    fill: els.briFill,
    label: els.briValue,
    pillTxt: els.briPillTxt,
    min: 1,
    max: 100,
    onDragStart: () => { draggingBri = true; },
    onDragEnd: () => { draggingBri = false; },
    onSend: (v) => sendAction("brightness_set", { value: v }, true),
  });

  // Tab bar navigation
  document.querySelectorAll(".tab-item[data-tab]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const target = btn.dataset.tab;
      document.querySelectorAll(".tab-item").forEach((b) => b.classList.toggle("active", b === btn));
      document.querySelectorAll(".view").forEach((v) => v.classList.toggle("active", v.dataset.view === target));
    });
  });

  // Delegated button actions
  document.addEventListener("click", (ev) => {
    const actionBtn = ev.target.closest("[data-action]");
    if (actionBtn) {
      const action = actionBtn.dataset.action;
      let payload = {};
      if (actionBtn.dataset.payload) {
        try { payload = JSON.parse(actionBtn.dataset.payload); } catch (_) {}
      }
      sendAction(action, payload);
      return;
    }

    const wsBtn = ev.target.closest("[data-ws]");
    if (wsBtn) {
      sendAction("workspace_switch", { id: wsBtn.dataset.ws });
      return;
    }

    const confBtn = ev.target.closest("[data-confirm]");
    if (confBtn) {
      pendingConfirmAction = confBtn.dataset.confirm;
      els.confirmText.textContent = confBtn.dataset.label || "Подтвердить действие?";
      els.confirmOverlay.classList.remove("hidden");
    }
  });

  $("btn-top-lock").addEventListener("click", () => sendAction("power_lock"));

  els.confirmCancel.addEventListener("click", () => {
    pendingConfirmAction = null;
    els.confirmOverlay.classList.add("hidden");
  });
  els.confirmOk.addEventListener("click", () => {
    const act = pendingConfirmAction;
    pendingConfirmAction = null;
    els.confirmOverlay.classList.add("hidden");
    if (act) sendAction(act);
  });

  // Clipboard & URL & Screenshot
  $("btn-clip-pull").addEventListener("click", async () => {
    try {
      const res = await api("/api/clipboard");
      const data = await res.json();
      if (!data.ok) return showToast(data.error || "Буфер пуст");
      els.clipText.value = data.text || "";
      if (navigator.clipboard && data.text) {
        navigator.clipboard.writeText(data.text).catch(() => {});
      }
      showToast("Скопировано с ПК");
    } catch (_) {
      showToast("Ошибка чтения буфера");
    }
  });

  $("btn-clip-push").addEventListener("click", async () => {
    const text = els.clipText.value;
    if (!text) return showToast("Введите текст");
    try {
      const res = await api("/api/clipboard", { method: "POST", body: { text, notify: true } });
      const data = await res.json();
      showToast(data.ok ? "Отправлено на ПК" : (data.error || "Ошибка"));
    } catch (_) {
      showToast("Ошибка отправки");
    }
  });

  $("btn-type-text").addEventListener("click", () => {
    const text = els.clipText.value;
    if (!text) return showToast("Введите текст");
    sendAction("type_text", { text });
  });

  $("btn-open-url").addEventListener("click", () => {
    const url = els.urlInput.value.trim();
    if (!url) return showToast("Введите ссылку");
    sendAction("open_url", { url });
  });

  $("btn-shot").addEventListener("click", async () => {
    showToast("Делаем снимок…");
    try {
      const res = await api(`/api/screenshot?t=${Date.now()}`);
      if (!res.ok) {
        const err = await res.json().catch(() => ({}));
        return showToast(err.error || "Не удалось снять экран");
      }
      const blob = await res.blob();
      const imgUrl = URL.createObjectURL(blob);
      const img = document.createElement("img");
      img.src = imgUrl;
      img.alt = "Скриншот экрана ПК";
      els.shotBox.replaceChildren(img);
      showToast("Скриншот готов");
    } catch (_) {
      showToast("Ошибка скриншота");
    }
  });

  $("btn-copy-sc-url").addEventListener("click", () => {
    const url = els.scUrl.textContent;
    if (navigator.clipboard && url) {
      navigator.clipboard.writeText(url).then(() => showToast("URL скопирован")).catch(() => showToast("Скопируйте вручную"));
    }
  });

  // Auth form
  els.authForm.addEventListener("submit", async (ev) => {
    ev.preventDefault();
    els.authError.classList.add("hidden");
    const pin = els.pinInput.value.trim();
    try {
      const res = await fetch("/api/auth", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ pin }),
      });
      const data = await res.json();
      if (!res.ok || !data.ok) {
        els.authError.textContent = data.error || "Неверный PIN-код";
        els.authError.classList.remove("hidden");
        return;
      }
      token = data.token;
      localStorage.setItem(TOKEN_KEY, token);
      els.authOverlay.classList.add("hidden");
      els.pinInput.value = "";
      refreshState();
    } catch (_) {
      els.authError.textContent = "Сервер недоступен";
      els.authError.classList.remove("hidden");
    }
  });

  async function init() {
    try {
      const healthRes = await api("/api/health").catch(() => null);
      if (healthRes) {
        const health = await healthRes.json();
        if (health.auth_required && !health.authorized) {
          els.authOverlay.classList.remove("hidden");
        } else {
          await refreshState();
        }
      }
    } catch (_) {}
    setInterval(refreshState, 2500);
    document.addEventListener("visibilitychange", () => {
      if (document.visibilityState === "visible") refreshState();
    });
  }

  init();
})();
