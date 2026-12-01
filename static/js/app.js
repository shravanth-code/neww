(() => {
  "use strict";

  const THEME_KEY = "ytgrab_theme";
  const STAGE_ORDER = ["fetching", "downloading", "merging", "ready"];

  const QUALITY_LABELS = {
    best: "Best Available",
    2160: "4K (2160p)",
    1440: "2K (1440p)",
    1080: "1080p HD",
    720: "720p HD",
    480: "480p",
  };

  const state = {
    pinRequired: false,
    authenticated: false,
    currentUrl: "",
    info: null,
    mode: "mp4",
    quality: "best",
    busyDownload: false,
    activeEventSource: null,
    debounceTimer: null,
  };

  const els = {
    html: document.documentElement,
    metaTheme: document.getElementById("meta-theme-color"),
    themeToggle: document.getElementById("theme-toggle"),
    iconSun: document.getElementById("icon-sun"),
    iconMoon: document.getElementById("icon-moon"),
    lockBtn: document.getElementById("lock-btn"),

    bootView: document.getElementById("boot-view"),
    lockView: document.getElementById("lock-view"),
    mainView: document.getElementById("main-view"),

    pinForm: document.getElementById("pin-form"),
    pinInput: document.getElementById("pin-input"),
    pinVisibilityBtn: document.getElementById("pin-visibility-btn"),
    pinError: document.getElementById("pin-error"),
    pinSubmitBtn: document.getElementById("pin-submit-btn"),

    urlInput: document.getElementById("url-input"),
    clearBtn: document.getElementById("clear-btn"),
    pasteBtn: document.getElementById("paste-btn"),
    fetchBtn: document.getElementById("fetch-btn"),
    clipboardHint: document.getElementById("clipboard-hint"),

    errorBanner: document.getElementById("error-banner"),
    errorText: document.getElementById("error-text"),
    errorDismissBtn: document.getElementById("error-dismiss-btn"),

    skeletonCard: document.getElementById("skeleton-card"),
    previewCard: document.getElementById("preview-card"),
    previewThumb: document.getElementById("preview-thumb"),
    previewDuration: document.getElementById("preview-duration"),
    previewTitle: document.getElementById("preview-title"),
    previewChannel: document.getElementById("preview-channel"),
    previewBadges: document.getElementById("preview-badges"),

    modeTablist: document.getElementById("mode-tablist"),
    modeTabs: Array.from(document.querySelectorAll(".mode-tab")),
    mp4QualityPanel: document.getElementById("mp4-quality-panel"),
    qualityChips: document.getElementById("quality-chips"),
    mp3SpecPanel: document.getElementById("mp3-spec-panel"),
    jpgSpecPanel: document.getElementById("jpg-spec-panel"),

    downloadBtn: document.getElementById("download-btn"),
    downloadBtnLabel: document.getElementById("download-btn-label"),

    progressCard: document.getElementById("progress-card"),
    stagePills: Array.from(document.querySelectorAll(".stage-pill")),
    progressMessage: document.getElementById("progress-message"),
    progressPercent: document.getElementById("progress-percent"),
    progressBarFill: document.getElementById("progress-bar-fill"),
    progressSpeed: document.getElementById("progress-speed"),
    progressEta: document.getElementById("progress-eta"),
    anotherBtn: document.getElementById("another-btn"),
  };

  function show(el) {
    el.classList.remove("hidden");
  }

  function hide(el) {
    el.classList.add("hidden");
  }

  function applyTheme(theme) {
    const isDark = theme !== "light";
    els.html.classList.toggle("dark", isDark);
    if (isDark) {
      show(els.iconSun);
      hide(els.iconMoon);
      els.metaTheme.setAttribute("content", "#07090F");
    } else {
      hide(els.iconSun);
      show(els.iconMoon);
      els.metaTheme.setAttribute("content", "#F5F7FB");
    }
    try {
      localStorage.setItem(THEME_KEY, isDark ? "dark" : "light");
    } catch {
      // Storage may be restricted in private browsing
    }
  }

  function initTheme() {
    let saved = "dark";
    try {
      const stored = localStorage.getItem(THEME_KEY);
      if (stored === "light" || stored === "dark") {
        saved = stored;
      }
    } catch {
      saved = "dark";
    }
    applyTheme(saved);
  }

  function looksLikeYouTubeUrl(value) {
    const trimmed = value.trim();
    if (!trimmed) return false;
    try {
      const u = new URL(trimmed);
      const host = u.hostname.toLowerCase().replace(/\.$/, "");
      return ["youtube.com", "www.youtube.com", "m.youtube.com", "youtu.be"].includes(host);
    } catch {
      return false;
    }
  }

  function showError(message) {
    els.errorText.textContent = message;
    els.errorBanner.classList.remove("hidden");
    els.errorBanner.classList.add("flex");
  }

  function clearError() {
    els.errorText.textContent = "";
    els.errorBanner.classList.add("hidden");
    els.errorBanner.classList.remove("flex");
  }

  function showClipboardHint(message) {
    els.clipboardHint.textContent = message;
    show(els.clipboardHint);
  }

  function clearClipboardHint() {
    els.clipboardHint.textContent = "";
    hide(els.clipboardHint);
  }

  function updateClearBtn() {
    if (els.urlInput.value.trim().length > 0) {
      els.clearBtn.classList.remove("hidden");
      els.clearBtn.classList.add("flex");
    } else {
      els.clearBtn.classList.add("hidden");
      els.clearBtn.classList.remove("flex");
    }
  }

  function closeEventSource() {
    if (state.activeEventSource) {
      state.activeEventSource.close();
      state.activeEventSource = null;
    }
  }

  function formatSpeed(bps) {
    if (!bps || bps <= 0) return "Speed: --";
    const mbps = bps / (1024 * 1024);
    if (mbps >= 1) return `Speed: ${mbps.toFixed(1)} MB/s`;
    const kbps = bps / 1024;
    return `Speed: ${Math.round(kbps)} KB/s`;
  }

  function formatEta(seconds) {
    if (seconds === null || seconds === undefined || seconds < 0) return "ETA: --";
    if (seconds < 60) return `ETA: ${seconds}s`;
    const mins = Math.floor(seconds / 60);
    const secs = seconds % 60;
    return `ETA: ${mins}m ${secs}s`;
  }

  function setActiveMode(mode) {
    state.mode = mode;
    const idx = mode === "mp4" ? 0 : mode === "mp3" ? 1 : 2;
    els.modeTablist.setAttribute("data-active-index", String(idx));

    els.modeTabs.forEach((tab) => {
      const selected = tab.dataset.mode === mode;
      tab.setAttribute("aria-selected", selected ? "true" : "false");
      tab.classList.toggle("text-white", selected);
      tab.classList.toggle("text-slate-600", !selected);
      tab.classList.toggle("dark:text-slate-300", !selected);
    });

    if (mode === "mp4") {
      show(els.mp4QualityPanel);
      hide(els.mp3SpecPanel);
      hide(els.jpgSpecPanel);
      els.downloadBtnLabel.textContent = "Download Video MP4";
    } else if (mode === "mp3") {
      hide(els.mp4QualityPanel);
      show(els.mp3SpecPanel);
      hide(els.jpgSpecPanel);
      els.downloadBtnLabel.textContent = "Extract Audio MP3";
    } else {
      hide(els.mp4QualityPanel);
      hide(els.mp3SpecPanel);
      show(els.jpgSpecPanel);
      els.downloadBtnLabel.textContent = "Save Thumbnail JPG";
    }
  }

  function renderQualityChips(qualities) {
    els.qualityChips.textContent = "";
    const options = ["best", ...qualities.map((q) => String(q))];
    if (!options.includes(state.quality)) {
      state.quality = "best";
    }

    options.forEach((qKey) => {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.dataset.quality = qKey;
      btn.textContent = QUALITY_LABELS[qKey] || `${qKey}p`;
      const isSelected = state.quality === qKey;
      btn.className = isSelected
        ? "min-h-[44px] rounded-xl cta-gradient px-3.5 text-xs font-semibold text-white shadow-sm transition"
        : "min-h-[44px] rounded-xl elevated-surface px-3.5 text-xs font-semibold text-slate-700 transition hover:border-rose-500/40 dark:text-slate-200";
      btn.addEventListener("click", () => {
        if (state.busyDownload) return;
        state.quality = qKey;
        renderQualityChips(qualities);
      });
      els.qualityChips.appendChild(btn);
    });
  }

  function renderPreview(info) {
    state.info = info;
    state.currentUrl = info.canonical_url;
    state.quality = "best";

    els.previewThumb.src = info.thumbnail_url;
    els.previewThumb.alt = info.title;
    els.previewDuration.textContent = info.duration_text;
    els.previewTitle.textContent = info.title;
    els.previewChannel.textContent = info.channel;

    els.previewBadges.textContent = "";
    if (info.is_vertical) {
      const shortBadge = document.createElement("span");
      shortBadge.className =
        "rounded-lg border border-rose-500/30 bg-rose-500/10 px-2 py-0.5 text-[11px] font-semibold text-rose-500 dark:text-rose-300";
      shortBadge.textContent = "Vertical / Short";
      els.previewBadges.appendChild(shortBadge);
    }
    info.available_qualities.forEach((q) => {
      const badge = document.createElement("span");
      badge.className =
        "rounded-lg elevated-surface px-2 py-0.5 font-mono text-[11px] font-medium text-slate-500 dark:text-slate-300";
      badge.textContent = q === 2160 ? "4K" : q === 1440 ? "2K" : `${q}p`;
      els.previewBadges.appendChild(badge);
    });

    renderQualityChips(info.available_qualities || []);
    setActiveMode(state.mode);
    hide(els.skeletonCard);
    show(els.previewCard);
  }

  async function fetchPreview(url) {
    const trimmed = url.trim();
    if (!trimmed) {
      showError("Please paste a YouTube video link first.");
      return;
    }

    clearError();
    clearClipboardHint();
    closeEventSource();
    hide(els.progressCard);
    hide(els.previewCard);
    show(els.skeletonCard);

    try {
      const resp = await fetch("/api/info", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ url: trimmed }),
      });

      if (resp.status === 401) {
        hide(els.skeletonCard);
        await refreshAuthState();
        return;
      }

      const data = await resp.json();
      if (!resp.ok) {
        hide(els.skeletonCard);
        showError(data.detail || "Unable to inspect that link.");
        return;
      }

      renderPreview(data);
    } catch {
      hide(els.skeletonCard);
      showError("Network error while fetching video details. Please check your connection.");
    }
  }

  function updateStageRail(currentStage) {
    const currentIdx = STAGE_ORDER.indexOf(currentStage);
    els.stagePills.forEach((pill) => {
      const step = pill.dataset.stageStep || "";
      const stepIdx = STAGE_ORDER.indexOf(step);
      pill.classList.remove(
        "cta-gradient",
        "text-white",
        "border-emerald-500/40",
        "bg-emerald-500/15",
        "text-emerald-400"
      );
      if (currentStage === "ready") {
        pill.classList.add("border-emerald-500/40", "bg-emerald-500/15", "text-emerald-400");
      } else if (stepIdx === currentIdx) {
        pill.classList.add("cta-gradient", "text-white");
      } else if (stepIdx >= 0 && stepIdx < currentIdx) {
        pill.classList.add("border-emerald-500/40", "bg-emerald-500/15", "text-emerald-400");
      }
    });
  }

  function triggerBrowserDownload(jobId, token, filename) {
    const link = document.createElement("a");
    link.href = `/api/file/${encodeURIComponent(jobId)}?token=${encodeURIComponent(token)}`;
    link.download = filename || "download";
    link.rel = "noopener";
    document.body.appendChild(link);
    link.click();
    link.remove();
  }

  function resetProgressUI() {
    els.progressBarFill.style.width = "0%";
    els.progressPercent.textContent = "0%";
    els.progressSpeed.textContent = "Speed: --";
    els.progressEta.textContent = "ETA: --";
    els.progressMessage.textContent = "Starting download...";
    hide(els.anotherBtn);
    updateStageRail("fetching");
  }

  async function startDownload() {
    if (state.busyDownload) return;
    const url = (state.info && state.info.canonical_url) || els.urlInput.value.trim();
    if (!url) {
      showError("Please enter a valid YouTube link first.");
      return;
    }

    clearError();
    closeEventSource();
    state.busyDownload = true;
    els.downloadBtn.disabled = true;
    resetProgressUI();
    show(els.progressCard);

    try {
      const resp = await fetch("/api/download", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          url,
          mode: state.mode,
          quality: state.mode === "mp4" ? state.quality : "best",
        }),
      });

      if (resp.status === 401) {
        state.busyDownload = false;
        els.downloadBtn.disabled = false;
        hide(els.progressCard);
        await refreshAuthState();
        return;
      }

      const data = await resp.json();
      if (!resp.ok) {
        state.busyDownload = false;
        els.downloadBtn.disabled = false;
        hide(els.progressCard);
        showError(data.detail || "Could not start download.");
        return;
      }

      const { job_id: jobId, token } = data;
      const streamUrl = `/api/progress/${encodeURIComponent(jobId)}?token=${encodeURIComponent(token)}`;
      const evtSource = new EventSource(streamUrl);
      state.activeEventSource = evtSource;

      evtSource.onmessage = (event) => {
        let payload;
        try {
          payload = JSON.parse(event.data);
        } catch {
          return;
        }

        const pct = Math.max(0, Math.min(100, Number(payload.percent || 0)));
        els.progressBarFill.style.width = `${pct}%`;
        els.progressPercent.textContent = `${Math.round(pct)}%`;
        els.progressMessage.textContent = payload.message || "Processing...";
        els.progressSpeed.textContent = formatSpeed(payload.speed_bps);
        els.progressEta.textContent = formatEta(payload.eta_seconds);

        if (STAGE_ORDER.includes(payload.stage)) {
          updateStageRail(payload.stage);
        }

        if (payload.stage === "ready") {
          closeEventSource();
          state.busyDownload = false;
          els.downloadBtn.disabled = false;
          els.progressMessage.textContent = "Saved! Cleaning up temporary server files...";
          show(els.anotherBtn);
          triggerBrowserDownload(jobId, token, payload.filename);
        } else if (payload.stage === "error") {
          closeEventSource();
          state.busyDownload = false;
          els.downloadBtn.disabled = false;
          hide(els.progressCard);
          showError(payload.error || payload.message || "Download failed.");
        }
      };

      evtSource.onerror = () => {
        closeEventSource();
        if (state.busyDownload) {
          state.busyDownload = false;
          els.downloadBtn.disabled = false;
          showError("Lost progress connection. Please try downloading again.");
        }
      };
    } catch {
      state.busyDownload = false;
      els.downloadBtn.disabled = false;
      hide(els.progressCard);
      showError("Network error starting download.");
    }
  }

  async function refreshAuthState() {
    try {
      const resp = await fetch("/api/auth/status", { cache: "no-store" });
      const data = await resp.json();
      state.pinRequired = Boolean(data.pin_required);
      state.authenticated = Boolean(data.authenticated);
    } catch {
      state.pinRequired = false;
      state.authenticated = true;
    }

    hide(els.bootView);
    if (state.pinRequired && !state.authenticated) {
      hide(els.mainView);
      hide(els.lockBtn);
      show(els.lockView);
      els.pinInput.focus();
    } else {
      hide(els.lockView);
      show(els.mainView);
      if (state.pinRequired) {
        els.lockBtn.classList.remove("hidden");
        els.lockBtn.classList.add("flex");
      } else {
        els.lockBtn.classList.add("hidden");
        els.lockBtn.classList.remove("flex");
      }
    }
  }

  function registerServiceWorker() {
    if ("serviceWorker" in navigator) {
      navigator.serviceWorker.register("/sw.js").catch(() => {
        // Non-fatal in unsupported/private contexts
      });
    }
  }

  function bindEvents() {
    els.themeToggle.addEventListener("click", () => {
      const isDark = els.html.classList.contains("dark");
      applyTheme(isDark ? "light" : "dark");
    });

    els.pinVisibilityBtn.addEventListener("click", () => {
      const isPassword = els.pinInput.type === "password";
      els.pinInput.type = isPassword ? "text" : "password";
    });

    els.pinForm.addEventListener("submit", async (e) => {
      e.preventDefault();
      hide(els.pinError);
      const pin = els.pinInput.value;
      if (!pin) return;

      els.pinSubmitBtn.disabled = true;
      try {
        const resp = await fetch("/api/auth/login", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ pin }),
        });
        const data = await resp.json();
        if (!resp.ok) {
          els.pinError.textContent = data.detail || "Incorrect PIN.";
          show(els.pinError);
          return;
        }
        els.pinInput.value = "";
        await refreshAuthState();
      } catch {
        els.pinError.textContent = "Could not verify PIN right now.";
        show(els.pinError);
      } finally {
        els.pinSubmitBtn.disabled = false;
      }
    });

    els.lockBtn.addEventListener("click", async () => {
      await fetch("/api/auth/logout", { method: "POST" });
      closeEventSource();
      hide(els.previewCard);
      hide(els.progressCard);
      await refreshAuthState();
    });

    els.urlInput.addEventListener("input", () => {
      updateClearBtn();
      clearError();
      clearClipboardHint();
      if (state.debounceTimer) {
        clearTimeout(state.debounceTimer);
      }
      const val = els.urlInput.value.trim();
      if (looksLikeYouTubeUrl(val) && val !== state.currentUrl) {
        state.debounceTimer = setTimeout(() => {
          fetchPreview(val);
        }, 420);
      }
    });

    els.urlInput.addEventListener("keydown", (e) => {
      if (e.key === "Enter") {
        e.preventDefault();
        if (state.debounceTimer) clearTimeout(state.debounceTimer);
        fetchPreview(els.urlInput.value);
      }
    });

    els.clearBtn.addEventListener("click", () => {
      closeEventSource();
      state.busyDownload = false;
      els.downloadBtn.disabled = false;
      els.urlInput.value = "";
      state.currentUrl = "";
      state.info = null;
      updateClearBtn();
      clearError();
      clearClipboardHint();
      hide(els.skeletonCard);
      hide(els.previewCard);
      hide(els.progressCard);
      els.urlInput.focus();
    });

    els.pasteBtn.addEventListener("click", async () => {
      clearClipboardHint();
      if (!navigator.clipboard || typeof navigator.clipboard.readText !== "function") {
        els.urlInput.focus();
        showClipboardHint("Clipboard access unavailable — tap inside the box and paste manually.");
        return;
      }
      try {
        const text = await navigator.clipboard.readText();
        const trimmed = (text || "").trim();
        if (!trimmed) {
          els.urlInput.focus();
          showClipboardHint("Clipboard is empty — copy a YouTube link first.");
          return;
        }
        els.urlInput.value = trimmed;
        updateClearBtn();
        fetchPreview(trimmed);
      } catch {
        els.urlInput.focus();
        showClipboardHint("Browser blocked auto-paste — tap and hold inside the box to paste.");
      }
    });

    els.fetchBtn.addEventListener("click", () => {
      if (state.debounceTimer) clearTimeout(state.debounceTimer);
      fetchPreview(els.urlInput.value);
    });

    els.errorDismissBtn.addEventListener("click", clearError);

    els.modeTabs.forEach((tab) => {
      tab.addEventListener("click", () => {
        if (state.busyDownload) return;
        const mode = tab.dataset.mode;
        if (mode === "mp4" || mode === "mp3" || mode === "jpg") {
          setActiveMode(mode);
        }
      });
    });

    els.downloadBtn.addEventListener("click", startDownload);

    els.anotherBtn.addEventListener("click", () => {
      hide(els.progressCard);
      els.urlInput.focus();
    });
  }

  initTheme();
  bindEvents();
  registerServiceWorker();
  refreshAuthState();
})();
