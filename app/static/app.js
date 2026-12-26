(() => {
  const UI_PREFS_STORAGE_KEY = "stereoscapes.uiPrefs.v1";
  // Samsung Galaxy S24 5G 6.2" screen: 2340px @ 416 PPI -> ~142.9 mm active landscape width
  const S24_LANDSCAPE_WIDTH_MM = 142.9;

  const BASE_PATH = (
    typeof window.__STEREOSCAPES_BASE__ === "string"
      ? window.__STEREOSCAPES_BASE__
      : (window.location.pathname || "/").replace(/\/[^/]*$/, "")
  ).replace(/\/+$/, "");

  function withBase(path) {
    if (!path) return path;
    if (/^(?:https?:|data:|blob:)/i.test(path)) return path;
    if (BASE_PATH && (path === BASE_PATH || path.startsWith(`${BASE_PATH}/`))) {
      return path;
    }
    const normalized = path.startsWith("/") ? path : `/${path}`;
    return `${BASE_PATH}${normalized}`;
  }

  const state = {
    scenes: [],
    viewingMode: "parallel",
    hasLocalViewingMode: false,
    referenceWidthPx: 1000,
    pairGap: 8,
    vrCenterDistMm: 60,
    masterZoom: 100,
    exifSortDirection: "asc",
    overlays: {
      eye: true,
      filename: true,
      exif: true,
    },
    showGuides: false,
    animationsEnabled: true,
    bulkFiles: [],
    unpairedItems: [],
    unpairedSelectedIds: [],
    seqLeftFile: null,
    seqRightFile: null,
    seqLeftPreviewUrl: null,
    seqRightPreviewUrl: null,
    fsSceneId: null,
    fsWasNativeFullscreen: false,
    vrSliderMode: "view", // "view" (Zoom | Gap), "align" (H | V), "rot" (Rot | Gap)
    vrToastTimer: null,
    dragSceneId: null,
    settingsFeedbackTimer: null,
    saveTimers: new Map(),
    resizeObserver: null,
  };

  // ---------- Helpers ----------
  function $(id) {
    return document.getElementById(id);
  }

  function isPhoneLandscape() {
    return window.matchMedia(
      "(orientation: landscape) and (max-height: 540px) and (pointer: coarse), (orientation: landscape) and (max-height: 500px) and (max-width: 960px)"
    ).matches;
  }

  function escapeHtml(str) {
    return String(str ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function formatSignedPx(val) {
    const n = Number(val) || 0;
    return `${n > 0 ? "+" : ""}${n} px`;
  }

  function formatSignedDeg(val) {
    const n = Number(val) || 0;
    const fixed = Math.abs(n) < 0.05 ? 0 : n;
    return `${fixed > 0 ? "+" : ""}${fixed.toFixed(1)}°`;
  }

  function formatMm(val) {
    const n = Number(val) || 60;
    return Number.isInteger(n) ? `${n}mm` : `${n.toFixed(1)}mm`;
  }

  function formatExifTime(isoStr) {
    if (!isoStr) return "";
    return String(isoStr).replace("T", " ").slice(0, 19);
  }

  function applyOverlayVisibility() {
    document.body.classList.toggle("hide-eye-badge", !state.overlays.eye);
    document.body.classList.toggle("hide-filename", !state.overlays.filename);
    document.body.classList.toggle("hide-exif-time", !state.overlays.exif);
    document.querySelectorAll(".meta-toggle-btn").forEach((btn) => {
      const key = btn.dataset.metaToggle;
      if (key in state.overlays) {
        btn.classList.toggle("active", Boolean(state.overlays[key]));
      }
    });
  }

  function saveUiPrefs() {
    try {
      const prefs = {
        viewingMode: state.viewingMode,
        masterZoom: state.masterZoom,
        pairGap: state.pairGap,
        vrCenterDistMm: state.vrCenterDistMm,
        showGuides: state.showGuides,
        overlays: {
          eye: Boolean(state.overlays.eye),
          filename: Boolean(state.overlays.filename),
          exif: Boolean(state.overlays.exif),
        },
      };
      localStorage.setItem(UI_PREFS_STORAGE_KEY, JSON.stringify(prefs));
    } catch (_) {
      // Ignore storage errors (e.g. private mode / quota)
    }
  }

  function loadUiPrefs() {
    try {
      const raw = localStorage.getItem(UI_PREFS_STORAGE_KEY);
      if (!raw) return;
      const parsed = JSON.parse(raw);
      if (!parsed || typeof parsed !== "object") return;
      if (parsed.viewingMode === "parallel" || parsed.viewingMode === "cross") {
        state.viewingMode = parsed.viewingMode;
        state.hasLocalViewingMode = true;
      }
      if (Number.isFinite(Number(parsed.masterZoom))) {
        state.masterZoom = Math.max(25, Math.min(100, Number(parsed.masterZoom)));
      }
      if (Number.isFinite(Number(parsed.pairGap))) {
        state.pairGap = Math.max(0, Math.min(48, Number(parsed.pairGap)));
      }
      if (Number.isFinite(Number(parsed.vrCenterDistMm))) {
        const clampedMm = Math.max(40, Math.min(75, Number(parsed.vrCenterDistMm)));
        state.vrCenterDistMm = Math.round(clampedMm * 2) / 2;
      }
      if (typeof parsed.showGuides === "boolean") {
        state.showGuides = parsed.showGuides;
      }
      if (parsed.overlays && typeof parsed.overlays === "object") {
        ["eye", "filename", "exif"].forEach((key) => {
          if (typeof parsed.overlays[key] === "boolean") {
            state.overlays[key] = parsed.overlays[key];
          }
        });
      }
    } catch (_) {
      // Ignore malformed stored preferences
    }
  }

  function toggleOverlay(key) {
    if (!(key in state.overlays)) return;
    state.overlays[key] = !state.overlays[key];
    applyOverlayVisibility();
    saveUiPrefs();
  }

  function setMasterZoom(val, persist = true) {
    const clamped = Math.max(25, Math.min(100, Number(val) || 100));
    state.masterZoom = clamped;
    document.documentElement.style.setProperty("--pair-zoom", String(clamped));
    $("masterZoomSlider").value = String(clamped);
    $("masterZoomVal").textContent = `${clamped}%`;
    if ($("fsZoomSlider")) $("fsZoomSlider").value = String(clamped);
    if ($("fsZoomVal")) $("fsZoomVal").textContent = `${clamped}%`;
    syncMobileRailControls();
    if (persist) saveUiPrefs();
    if (state.fsSceneId !== null) {
      const fsScene = state.scenes.find((s) => s.id === state.fsSceneId);
      if (fsScene) layoutFullscreenSlots(fsScene);
    }
    refreshAllAlignments();
    requestAnimationFrame(() => {
      if (state.fsSceneId !== null) {
        const fsScene = state.scenes.find((s) => s.id === state.fsSceneId);
        if (fsScene) layoutFullscreenSlots(fsScene);
      }
      refreshAllAlignments();
    });
  }

  function setPairGap(val, persist = true) {
    const num = Number(val);
    const clamped = Math.max(0, Math.min(48, Number.isFinite(num) ? num : 8));
    state.pairGap = clamped;
    $("pairGapSlider").value = String(clamped);
    $("pairGapVal").textContent = String(clamped);
    $("fsGapSlider").value = String(clamped);
    $("fsGapVal").textContent = String(clamped);
    document.documentElement.style.setProperty("--pair-gap", `${clamped}px`);
    if (persist) saveUiPrefs();
    if (state.fsSceneId !== null) {
      const fsScene = state.scenes.find((s) => s.id === state.fsSceneId);
      if (fsScene) layoutFullscreenSlots(fsScene);
      refreshAllAlignments();
    }
  }

  function setVrCenterDistMm(val, persist = true) {
    const num = Number(val);
    const clamped = Math.max(40, Math.min(75, Number.isFinite(num) ? num : 60));
    const rounded = Math.round(clamped * 2) / 2;
    state.vrCenterDistMm = rounded;
    syncMobileRailControls();
    if (persist) saveUiPrefs();
    if (state.fsSceneId !== null) {
      const fsScene = state.scenes.find((s) => s.id === state.fsSceneId);
      if (fsScene) layoutFullscreenSlots(fsScene);
      refreshAllAlignments();
    }
  }

  function positionVrToasts() {
    const toastL = $("fsVrToastLeft");
    const toastR = $("fsVrToastRight");
    const slotL = $("fsSlotLeft");
    const slotR = $("fsSlotRight");
    if (!toastL || !toastR || !slotL || !slotR || state.fsSceneId === null || !isPhoneLandscape()) {
      return;
    }
    const rectL = slotL.getBoundingClientRect();
    const rectR = slotR.getBoundingClientRect();
    if (rectL.width <= 0 || rectR.width <= 0) return;

    toastL.style.left = `${(rectL.left + rectL.width / 2).toFixed(1)}px`;
    toastL.style.top = `${(rectL.top + rectL.height / 2).toFixed(1)}px`;
    toastR.style.left = `${(rectR.left + rectR.width / 2).toFixed(1)}px`;
    toastR.style.top = `${(rectR.top + rectR.height / 2).toFixed(1)}px`;
  }

  function hideVrToasts() {
    if (state.vrToastTimer) {
      clearTimeout(state.vrToastTimer);
      state.vrToastTimer = null;
    }
    if ($("fsVrToastLeft")) $("fsVrToastLeft").classList.remove("is-visible");
    if ($("fsVrToastRight")) $("fsVrToastRight").classList.remove("is-visible");
  }

  function showVrToast(message, durationMs = 1800) {
    if (state.fsSceneId === null || !isPhoneLandscape()) return;
    const toastL = $("fsVrToastLeft");
    const toastR = $("fsVrToastRight");
    if (!toastL || !toastR) return;
    if (state.vrToastTimer) {
      clearTimeout(state.vrToastTimer);
      state.vrToastTimer = null;
    }
    toastL.textContent = message;
    toastR.textContent = message;
    positionVrToasts();
    toastL.classList.add("is-visible");
    toastR.classList.add("is-visible");
    state.vrToastTimer = setTimeout(() => {
      hideVrToasts();
    }, durationMs);
  }

  function syncMobileRailControls(sceneOverride = null) {
    const leftSlider = $("fsMobileZoomSlider");
    const rightSlider = $("fsMobileGapSlider");
    const leftLabel = $("fsMobileLeftLabel");
    const rightLabel = $("fsMobileRightLabel");
    const leftVal = $("fsMobileZoomVal");
    const rightVal = $("fsMobileGapVal");
    if (!leftSlider || !rightSlider) return;

    const scene =
      sceneOverride ||
      (state.fsSceneId !== null ? state.scenes.find((s) => s.id === state.fsSceneId) : null);
    const ox = scene ? Number(scene.offset_x) || 0 : 0;
    const oy = scene ? Number(scene.offset_y) || 0 : 0;
    const rot = scene ? Number(scene.rotation_deg) || 0 : 0;

    if (state.vrSliderMode === "align") {
      if (leftLabel) leftLabel.textContent = "H (X)";
      leftSlider.min = "-200";
      leftSlider.max = "200";
      leftSlider.step = "1";
      leftSlider.value = String(ox);
      leftSlider.setAttribute("aria-label", "Horizontal alignment X");
      if (leftVal) leftVal.textContent = formatSignedPx(ox);

      if (rightLabel) rightLabel.textContent = "V (Y)";
      rightSlider.min = "-200";
      rightSlider.max = "200";
      rightSlider.step = "1";
      rightSlider.value = String(oy);
      rightSlider.setAttribute("aria-label", "Vertical alignment Y");
      if (rightVal) rightVal.textContent = formatSignedPx(oy);
    } else if (state.vrSliderMode === "rot") {
      if (leftLabel) leftLabel.textContent = "Rot";
      leftSlider.min = "-5";
      leftSlider.max = "5";
      leftSlider.step = "0.1";
      leftSlider.value = String(rot);
      leftSlider.setAttribute("aria-label", "Roll rotation in degrees");
      if (leftVal) leftVal.textContent = formatSignedDeg(rot);

      if (rightLabel) rightLabel.textContent = "Gap";
      rightSlider.min = "40";
      rightSlider.max = "75";
      rightSlider.step = "0.5";
      rightSlider.value = String(state.vrCenterDistMm);
      rightSlider.setAttribute("aria-label", "Center to center distance in millimeters");
      if (rightVal) rightVal.textContent = formatMm(state.vrCenterDistMm);
    } else {
      if (leftLabel) leftLabel.textContent = "Zoom";
      leftSlider.min = "25";
      leftSlider.max = "100";
      leftSlider.step = "1";
      leftSlider.value = String(state.masterZoom);
      leftSlider.setAttribute("aria-label", "Zoom");
      if (leftVal) leftVal.textContent = `${state.masterZoom}%`;

      if (rightLabel) rightLabel.textContent = "Gap";
      rightSlider.min = "40";
      rightSlider.max = "75";
      rightSlider.step = "0.5";
      rightSlider.value = String(state.vrCenterDistMm);
      rightSlider.setAttribute("aria-label", "Center to center distance in millimeters");
      if (rightVal) rightVal.textContent = formatMm(state.vrCenterDistMm);
    }
  }

  function syncTopbarHeight() {
    const topbar = document.querySelector(".topbar");
    if (topbar) {
      document.documentElement.style.setProperty("--topbar-height", `${topbar.offsetHeight + 8}px`);
    }
  }

  function toggleGuides() {
    state.showGuides = !state.showGuides;
    syncGuidesUI();
    saveUiPrefs();
  }

  function applyAnimationsSetting() {
    document.body.classList.toggle("no-animations", !state.animationsEnabled);
  }

  function triggerSwapFlash(root = document) {
    if (!state.animationsEnabled) return;
    root.querySelectorAll(".stereo-slot").forEach((slot) => {
      slot.classList.remove("swap-flash");
      void slot.offsetWidth;
      slot.classList.add("swap-flash");
      setTimeout(() => slot.classList.remove("swap-flash"), 210);
    });
  }

  function showSettingsFeedback(text, isError = false) {
    const el = $("settingsSaveMsg");
    if (!el) return;
    if (state.settingsFeedbackTimer) {
      clearTimeout(state.settingsFeedbackTimer);
      state.settingsFeedbackTimer = null;
    }
    el.textContent = text;
    el.classList.toggle("is-error", isError);
    el.classList.remove("hidden");
    state.settingsFeedbackTimer = setTimeout(() => {
      el.classList.add("hidden");
    }, 3500);
  }

  function syncGuidesUI() {
    document.body.classList.toggle("show-guides", state.showGuides);
    $("guidesToggleBtn").textContent = state.showGuides ? "Guides: On" : "Guides";
    $("guidesToggleBtn").classList.toggle("btn-toggle-active", state.showGuides);
    $("fsGuidesBtn").textContent = state.showGuides ? "Guides: On" : "Guides";
    $("fsGuidesBtn").classList.toggle("btn-toggle-active", state.showGuides);
  }

  async function apiFetch(url, options = {}) {
    const resp = await fetch(withBase(url), options);
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) {
      throw new Error(data.detail || `Request failed (${resp.status})`);
    }
    return data;
  }

  // ---------- Navigation Tabs ----------
  function setActiveTab(tabName, { reload = true } = {}) {
    document.querySelectorAll(".tab-btn").forEach((btn) => {
      const active = btn.dataset.tab === tabName;
      btn.classList.toggle("active", active);
      btn.setAttribute("aria-selected", String(active));
    });
    document.querySelectorAll(".tab-panel").forEach((panel) => {
      panel.classList.toggle("active", panel.id === `tab-${tabName}`);
    });
    syncTopbarHeight();
    if (reload) {
      if (tabName === "gallery") {
        loadScenes();
      } else if (tabName === "logs") {
        loadSettingsForm();
        loadLogsTable();
      }
    }
  }

  function switchTab(tabName) {
    setActiveTab(tabName, { reload: true });
  }

  // ---------- Viewing Mode (Parallel vs Cross-Eye) ----------
  function updateViewingModeUI() {
    const isCross = state.viewingMode === "cross";
    const globalBtn = $("globalViewingModeBtn");
    const galleryBtn = $("galleryModeToggleBtn");
    const fsBtn = $("fsModeBtn");

    globalBtn.classList.toggle("is-cross", isCross);
    globalBtn.innerHTML = isCross
      ? `<span class="mode-pill">Cross-Eye (R | L)</span>`
      : `<span class="mode-pill">Parallel (L | R)</span>`;

    galleryBtn.textContent = isCross ? "Cross (R | L)" : "Parallel (L | R)";
    galleryBtn.classList.toggle("is-cross", isCross);
    fsBtn.textContent = isCross ? "Cross (R | L)" : "Parallel (L | R)";
    fsBtn.classList.toggle("is-cross", isCross);
  }

  function toggleGlobalViewingMode() {
    state.viewingMode = state.viewingMode === "parallel" ? "cross" : "parallel";
    state.hasLocalViewingMode = true;
    saveUiPrefs();
    updateViewingModeUI();
    if ($("cfgViewingMode")) $("cfgViewingMode").value = state.viewingMode;
    renderGallery();
    triggerSwapFlash();
    if (state.fsSceneId !== null) {
      renderFullscreenScene();
    }
  }

  // ---------- Slot Mapping & Resolution-Independent Alignment ----------
  function getSlotAssignment(scene) {
    // In parallel mode: physical left = L, physical right = R.
    // In cross mode: physical left = R, physical right = L.
    if (state.viewingMode === "cross") {
      return {
        leftSlot: {
          eye: "R",
          url: withBase(scene.right_url),
          name: scene.right_original_name,
          takenAt: scene.right_taken_at,
          isRightEye: true,
        },
        rightSlot: {
          eye: "L",
          url: withBase(scene.left_url),
          name: scene.left_original_name,
          takenAt: scene.left_taken_at,
          isRightEye: false,
        },
      };
    }
    return {
      leftSlot: {
        eye: "L",
        url: withBase(scene.left_url),
        name: scene.left_original_name,
        takenAt: scene.left_taken_at,
        isRightEye: false,
      },
      rightSlot: {
        eye: "R",
        url: withBase(scene.right_url),
        name: scene.right_original_name,
        takenAt: scene.right_taken_at,
        isRightEye: true,
      },
    };
  }

  function applyAlignmentToPair(leftSlotEl, rightSlotEl, scene) {
    const assign = getSlotAssignment(scene);
    const leftImg = leftSlotEl.querySelector("img");
    const rightImg = rightSlotEl.querySelector("img");

    const refW = Math.max(200, state.referenceWidthPx || 1000);
    const slotW = leftSlotEl.clientWidth || refW;
    const slotH = leftSlotEl.clientHeight || slotW;
    const scale = slotW / refW;

    const tx = (Number(scene.offset_x) || 0) * scale;
    const ty = (Number(scene.offset_y) || 0) * scale;
    const rotDeg = Number(scene.rotation_deg) || 0;
    const halfRotDeg = rotDeg / 2;
    const halfRad = (Math.abs(halfRotDeg) * Math.PI) / 180;

    // Split shift and half-rotation symmetrically (- on L, + on R) and scale slightly so
    // neither frame exposes a black edge or corner and the visual pair gap stays exact.
    const rx = Math.min(0.45, Math.abs(tx) / Math.max(1, slotW));
    const ry = Math.min(0.45, Math.abs(ty) / Math.max(1, slotH));
    const aspect = Math.max(0.2, slotW / Math.max(1, slotH));
    const cosA = Math.cos(halfRad);
    const sinA = Math.sin(halfRad);
    const rotScaleW = (cosA + sinA / aspect) / Math.max(0.1, 1 - rx);
    const rotScaleH = (cosA + sinA * aspect) / Math.max(0.1, 1 - ry);
    const cropScale = Math.max(1, rotScaleW, rotScaleH);

    const leftEyeTransform = `translate(${(-tx / 2).toFixed(2)}px, ${(-ty / 2).toFixed(2)}px) rotate(${(-halfRotDeg).toFixed(2)}deg) scale(${cropScale.toFixed(4)})`;
    const rightEyeTransform = `translate(${(tx / 2).toFixed(2)}px, ${(ty / 2).toFixed(2)}px) rotate(${halfRotDeg.toFixed(2)}deg) scale(${cropScale.toFixed(4)})`;

    leftImg.style.transform = assign.leftSlot.isRightEye ? rightEyeTransform : leftEyeTransform;
    rightImg.style.transform = assign.rightSlot.isRightEye ? rightEyeTransform : leftEyeTransform;
  }

  function layoutFullscreenSlots(scene) {
    const vp = $("fsViewport");
    const slotL = $("fsSlotLeft");
    const slotR = $("fsSlotRight");
    if (!vp || !slotL || !slotR || !scene) return;

    const vpStyle = getComputedStyle(vp);
    const padX = (parseFloat(vpStyle.paddingLeft) || 0) + (parseFloat(vpStyle.paddingRight) || 0);
    const padY = (parseFloat(vpStyle.paddingTop) || 0) + (parseFloat(vpStyle.paddingBottom) || 0);
    const rawW = Math.max(0, vp.clientWidth - padX);
    const rawH = Math.max(0, vp.clientHeight - padY);
    if (rawW <= 0 || rawH <= 0) return;

    const zoomFrac = Math.max(0.25, Math.min(1.0, (state.masterZoom || 100) / 100));
    const aspect = scene.width > 0 && scene.height > 0 ? scene.width / scene.height : 4 / 3;
    let slotW;
    let slotH;

    if (isPhoneLandscape()) {
      const screenLongCssPx = Math.max(window.screen.width || 0, window.screen.height || 0, vp.clientWidth);
      const pxPerMm = screenLongCssPx / S24_LANDSCAPE_WIDTH_MM;
      const targetCenterDistPx = Math.max(40, (Number(state.vrCenterDistMm) || 60) * pxPerMm);
      const centerDistPx = Math.min(targetCenterDistPx, Math.max(40, rawW - 40));
      const maxSlotW = Math.max(40, Math.min(centerDistPx, rawW - centerDistPx));
      const availW = maxSlotW * zoomFrac;
      const availH = rawH * zoomFrac;

      slotW = availW;
      slotH = slotW / aspect;
      if (slotH > availH) {
        slotH = availH;
        slotW = slotH * aspect;
      }
      const edgeGap = Math.max(0, centerDistPx - slotW);
      vp.style.gap = `${edgeGap.toFixed(1)}px`;
    } else {
      vp.style.gap = "";
      const availW = rawW * zoomFrac;
      const availH = rawH * zoomFrac;
      const gap = Math.max(0, Number(state.pairGap) || 0);

      const maxSlotW = Math.max(40, (availW - gap) / 2);
      slotW = maxSlotW;
      slotH = slotW / aspect;
      if (slotH > availH) {
        slotH = availH;
        slotW = slotH * aspect;
      }
    }

    const wPx = `${slotW.toFixed(1)}px`;
    const hPx = `${slotH.toFixed(1)}px`;
    slotL.style.width = wPx;
    slotL.style.height = hPx;
    slotR.style.width = wPx;
    slotR.style.height = hPx;
    positionVrToasts();
  }

  function refreshAllAlignments() {
    document.querySelectorAll(".scene-card").forEach((card) => {
      const id = Number(card.dataset.sceneId);
      const scene = state.scenes.find((s) => s.id === id);
      if (!scene) return;
      const slots = card.querySelectorAll(".stereo-slot");
      if (slots.length === 2) {
        applyAlignmentToPair(slots[0], slots[1], scene);
      }
    });
    if (state.fsSceneId !== null) {
      const scene = state.scenes.find((s) => s.id === state.fsSceneId);
      if (scene) {
        layoutFullscreenSlots(scene);
        applyAlignmentToPair($("fsSlotLeft"), $("fsSlotRight"), scene);
      }
    }
  }

  // ---------- Upload Tab Logic ----------
  function renderUploadTrace(data) {
    const traceBox = $("uploadTraceLogs");
    const summaryBox = $("uploadResultSummary");
    const goBtn = $("goToGalleryBtn");

    const logs = data.logs || [];
    if (!logs.length) {
      traceBox.innerHTML = `<div class="muted">No logs returned for this run.</div>`;
    } else {
      traceBox.innerHTML = logs
        .map(
          (entry) =>
            `<div class="trace-line"><span class="stage-tag">[${escapeHtml(entry.stage)}]</span> ${escapeHtml(entry.message)}</div>`
        )
        .join("");
      traceBox.scrollTop = traceBox.scrollHeight;
    }

    if (Array.isArray(data.created_scenes)) {
      const names = data.created_scenes.map((s) => escapeHtml(s.label)).join(", ");
      const unpairedCount = Array.isArray(data.unpaired_items)
        ? data.unpaired_items.length
        : Array.isArray(data.unpaired)
        ? data.unpaired.length
        : 0;
      const unpairedMsg = unpairedCount ? ` | Unpaired queued: ${unpairedCount}` : "";
      const dupCount = Array.isArray(data.skipped_duplicates) ? data.skipped_duplicates.length : 0;
      const dupMsg = dupCount ? ` | Skipped duplicate(s): ${dupCount}` : "";
      summaryBox.innerHTML = `<strong>Run ${escapeHtml(data.run_id)}:</strong> Created ${data.created_scenes.length} stereo scene(s)${names ? ` (${names})` : ""}${unpairedMsg}${dupMsg}.`;
      summaryBox.classList.remove("hidden");
      goBtn.classList.toggle("hidden", data.created_scenes.length === 0);
    } else if (data.scene) {
      summaryBox.innerHTML = `<strong>Run ${escapeHtml(data.run_id)}:</strong> Saved sequential scene <strong>${escapeHtml(data.scene.label)}</strong>.`;
      summaryBox.classList.remove("hidden");
      goBtn.classList.remove("hidden");
    }
  }

  function setBulkFiles(fileList) {
    state.bulkFiles = Array.from(fileList || []);
    const wrap = $("bulkQueueWrap");
    const list = $("bulkQueueList");
    const countEl = $("bulkQueueCount");
    const btn = $("runBulkUploadBtn");

    if (!state.bulkFiles.length) {
      wrap.classList.add("hidden");
      list.innerHTML = "";
      btn.disabled = true;
      return;
    }

    wrap.classList.remove("hidden");
    countEl.textContent = `${state.bulkFiles.length} file(s) queued`;
    list.innerHTML = state.bulkFiles
      .map((f) => `<li class="file-chip">${escapeHtml(f.name)}</li>`)
      .join("");
    btn.disabled = false;
  }

  async function submitBulkUpload() {
    if (!state.bulkFiles.length) return;
    const btn = $("runBulkUploadBtn");
    const status = $("uploadStatusMsg");
    btn.disabled = true;
    status.textContent = "Uploading & running stereo CV pipeline...";

    try {
      const form = new FormData();
      state.bulkFiles.forEach((f) => form.append("files", f));
      const data = await apiFetch("/api/upload/bulk", { method: "POST", body: form });
      renderUploadTrace(data);
      setBulkFiles([]);
      $("bulkFileInput").value = "";
      const dupCount = Array.isArray(data.skipped_duplicates) ? data.skipped_duplicates.length : 0;
      status.textContent = `Done (${data.created_scenes.length} scene(s) added${dupCount ? `, ${dupCount} duplicate(s) skipped` : ""})`;
      await Promise.all([loadScenes(), refreshUnpaired()]);
    } catch (err) {
      status.textContent = `Error: ${err.message}`;
    } finally {
      btn.disabled = state.bulkFiles.length === 0;
    }
  }

  function setSequentialFile(side, file) {
    if (!file) return;
    const objectUrl = URL.createObjectURL(file);
    if (side === "left") {
      if (state.seqLeftPreviewUrl) {
        URL.revokeObjectURL(state.seqLeftPreviewUrl);
      }
      state.seqLeftPreviewUrl = objectUrl;
      state.seqLeftFile = file;
      $("seqLeftName").textContent = file.name;
      $("seqLeftPreviewBox").innerHTML = `<img src="${objectUrl}" alt="Left preview" />`;
    } else {
      if (state.seqRightPreviewUrl) {
        URL.revokeObjectURL(state.seqRightPreviewUrl);
      }
      state.seqRightPreviewUrl = objectUrl;
      state.seqRightFile = file;
      $("seqRightName").textContent = file.name;
      $("seqRightPreviewBox").innerHTML = `<img src="${objectUrl}" alt="Right preview" />`;
    }
    $("runSeqUploadBtn").disabled = !(state.seqLeftFile && state.seqRightFile);
  }

  async function submitSequentialUpload() {
    if (!(state.seqLeftFile && state.seqRightFile)) return;
    const btn = $("runSeqUploadBtn");
    const status = $("uploadStatusMsg");
    btn.disabled = true;
    status.textContent = "Saving sequential stereo scene...";

    try {
      const form = new FormData();
      form.append("left_file", state.seqLeftFile);
      form.append("right_file", state.seqRightFile);
      form.append("label", $("seqLabelInput").value);
      form.append("caption", $("seqCaptionInput").value);
      const data = await apiFetch("/api/upload/sequential", { method: "POST", body: form });
      renderUploadTrace(data);
      status.textContent = `Saved '${data.scene.label}'`;

      // Reset sequential form & release preview object URLs
      if (state.seqLeftPreviewUrl) {
        URL.revokeObjectURL(state.seqLeftPreviewUrl);
        state.seqLeftPreviewUrl = null;
      }
      if (state.seqRightPreviewUrl) {
        URL.revokeObjectURL(state.seqRightPreviewUrl);
        state.seqRightPreviewUrl = null;
      }
      state.seqLeftFile = null;
      state.seqRightFile = null;
      $("seqLeftInput").value = "";
      $("seqRightInput").value = "";
      $("seqLeftName").textContent = "No file selected";
      $("seqRightName").textContent = "No file selected";
      $("seqLeftPreviewBox").innerHTML = "<span>Click or drop Left image</span>";
      $("seqRightPreviewBox").innerHTML = "<span>Click or drop Right image</span>";
      $("seqLabelInput").value = "";
      $("seqCaptionInput").value = "";
      await loadScenes();
    } catch (err) {
      status.textContent = `Error: ${err.message}`;
    } finally {
      btn.disabled = !(state.seqLeftFile && state.seqRightFile);
    }
  }

  function updateUnpairedActionButtons() {
    $("pairSelectedBtn").disabled = state.unpairedSelectedIds.length !== 2;
    $("reprocessUnpairedBtn").disabled = state.unpairedItems.length < 2;
  }

  function renderUnpairedQueue() {
    const listEl = $("unpairedList");
    const badgeEl = $("unpairedCountBadge");
    badgeEl.textContent = String(state.unpairedItems.length);
    updateUnpairedActionButtons();

    if (!state.unpairedItems.length) {
      listEl.innerHTML = `<li class="muted">No unpaired images waiting in queue.</li>`;
      return;
    }

    listEl.innerHTML = "";
    state.unpairedItems.forEach((item) => {
      const selIdx = state.unpairedSelectedIds.indexOf(item.id);
      const li = document.createElement("li");
      li.className = "unpaired-item";
      if (selIdx === 0) li.classList.add("is-selected-left");
      else if (selIdx === 1) li.classList.add("is-selected-right");

      const takenLabel = item.taken_at ? formatExifTime(item.taken_at) : "no EXIF time";
      const dimLabel = item.width && item.height ? `${item.width}×${item.height}` : "";
      const badgeText = selIdx === 0 ? "L" : selIdx === 1 ? "R" : "";

      li.innerHTML = `
        <img class="unpaired-thumb" src="${escapeHtml(withBase(item.url))}" alt="${escapeHtml(item.original_name)}" loading="lazy" decoding="async" />
        <div class="unpaired-meta">
          <strong>${escapeHtml(item.original_name)}</strong>
          <span>${escapeHtml([dimLabel, takenLabel].filter(Boolean).join(" · "))}</span>
        </div>
        ${badgeText ? `<span class="unpaired-sel-badge ${selIdx === 0 ? "is-left" : "is-right"}">${badgeText}</span>` : ""}
        <button type="button" class="unpaired-del-btn" title="Remove unpaired image" aria-label="Delete ${escapeHtml(item.original_name)}">×</button>
      `;

      li.addEventListener("click", (e) => {
        if (e.target.closest(".unpaired-del-btn")) return;
        const idx = state.unpairedSelectedIds.indexOf(item.id);
        if (idx !== -1) {
          state.unpairedSelectedIds.splice(idx, 1);
        } else {
          if (state.unpairedSelectedIds.length >= 2) {
            state.unpairedSelectedIds.shift();
          }
          state.unpairedSelectedIds.push(item.id);
        }
        renderUnpairedQueue();
      });

      li.querySelector(".unpaired-del-btn").addEventListener("click", async (e) => {
        e.stopPropagation();
        await deleteUnpairedItem(item.id);
      });

      listEl.appendChild(li);
    });
  }

  async function refreshUnpaired() {
    const listEl = $("unpairedList");
    try {
      const data = await apiFetch("/api/unpaired");
      state.unpairedItems = data.items || [];
      const validIds = new Set(state.unpairedItems.map((it) => it.id));
      state.unpairedSelectedIds = state.unpairedSelectedIds.filter((id) => validIds.has(id));
      renderUnpairedQueue();
    } catch (err) {
      listEl.innerHTML = `<li class="muted">Error reading queue: ${escapeHtml(err.message)}</li>`;
    }
  }

  async function pairSelectedUnpaired() {
    if (state.unpairedSelectedIds.length !== 2) return;
    const [leftId, rightId] = state.unpairedSelectedIds;
    const btn = $("pairSelectedBtn");
    const status = $("uploadStatusMsg");
    btn.disabled = true;
    status.textContent = "Pairing selected Left + Right images...";
    try {
      const data = await apiFetch("/api/unpaired/pair", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ left_id: leftId, right_id: rightId }),
      });
      state.unpairedSelectedIds = [];
      renderUploadTrace(data);
      status.textContent = `Paired into '${data.scene.label}'`;
      await Promise.all([loadScenes(), refreshUnpaired()]);
    } catch (err) {
      status.textContent = `Error: ${err.message}`;
    } finally {
      updateUnpairedActionButtons();
    }
  }

  async function reprocessUnpaired() {
    if (state.unpairedItems.length < 2) return;
    const btn = $("reprocessUnpairedBtn");
    const status = $("uploadStatusMsg");
    btn.disabled = true;
    status.textContent = "Re-running auto-match on unpaired queue...";
    try {
      const data = await apiFetch("/api/unpaired/reprocess", { method: "POST" });
      state.unpairedSelectedIds = [];
      renderUploadTrace(data);
      status.textContent = `Auto-match created ${data.created_scenes.length} scene(s)`;
      await Promise.all([loadScenes(), refreshUnpaired()]);
    } catch (err) {
      status.textContent = `Error: ${err.message}`;
    } finally {
      updateUnpairedActionButtons();
    }
  }

  async function deleteUnpairedItem(itemId) {
    try {
      await apiFetch(`/api/unpaired/${itemId}`, { method: "DELETE" });
      state.unpairedSelectedIds = state.unpairedSelectedIds.filter((id) => id !== itemId);
      await refreshUnpaired();
    } catch (err) {
      $("uploadStatusMsg").textContent = `Error: ${err.message}`;
    }
  }

  // ---------- Gallery Tab Logic ----------
  async function loadScenes() {
    const data = await apiFetch("/api/scenes");
    state.scenes = data.scenes || [];
    if (!state.hasLocalViewingMode) {
      state.viewingMode = data.viewing_mode || "parallel";
    }
    state.referenceWidthPx = data.reference_width_px || 1000;
    $("galleryCountBadge").textContent = String(state.scenes.length);
    $("galleryFullscreenBtn").disabled = state.scenes.length === 0;
    updateViewingModeUI();
    renderGallery();
  }

  function scheduleScenePatch(sceneId, payload, badgeEl) {
    const key = `${sceneId}:${Object.keys(payload).sort().join(",")}`;
    if (state.saveTimers.has(key)) {
      clearTimeout(state.saveTimers.get(key));
    }
    if (badgeEl) badgeEl.textContent = "Saving...";
    const timer = setTimeout(async () => {
      try {
        const res = await apiFetch(`/api/scenes/${sceneId}`, {
          method: "PATCH",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(payload),
        });
        const idx = state.scenes.findIndex((s) => s.id === sceneId);
        if (idx !== -1) Object.assign(state.scenes[idx], res.scene);
        if (badgeEl) badgeEl.textContent = "Saved";
      } catch (err) {
        if (badgeEl) badgeEl.textContent = `Save error: ${err.message}`;
      }
    }, 180);
    state.saveTimers.set(key, timer);
  }

  function updateSceneCardInPlace(scene, statusText = null) {
    const card = document.querySelector(`.scene-card[data-scene-id="${scene.id}"]`);
    if (!card) return false;

    const assign = getSlotAssignment(scene);
    const isPortrait = scene.height > scene.width;
    const slotAspect = scene.width > 0 && scene.height > 0 ? `${scene.width} / ${scene.height}` : "";
    const slots = card.querySelectorAll(".stereo-slot");
    if (slots.length === 2) {
      [assign.leftSlot, assign.rightSlot].forEach((slotData, i) => {
        const slotEl = slots[i];
        slotEl.classList.toggle("is-portrait", isPortrait);
        if (slotAspect) slotEl.style.aspectRatio = slotAspect;
        const badgeEl = slotEl.querySelector(".eye-badge");
        const imgEl = slotEl.querySelector("img");
        const fileEl = slotEl.querySelector(".slot-filename");
        const exifEl = slotEl.querySelector(".slot-exif-time");

        badgeEl.textContent = slotData.eye;
        badgeEl.className = `eye-badge ${slotData.eye === "L" ? "eye-left" : "eye-right"}`;
        if (imgEl.getAttribute("src") !== slotData.url) {
          imgEl.setAttribute("src", slotData.url);
        }
        imgEl.setAttribute("alt", `${scene.label} (${slotData.eye})`);
        if (fileEl) fileEl.textContent = slotData.name || "";
        if (exifEl) exifEl.textContent = formatExifTime(slotData.takenAt);
      });
      applyAlignmentToPair(slots[0], slots[1], scene);
    }

    const ox = Number(scene.offset_x) || 0;
    const oy = Number(scene.offset_y) || 0;
    const rot = Number(scene.rotation_deg) || 0;
    const sliderX = card.querySelector('input[data-axis="x"]');
    const sliderY = card.querySelector('input[data-axis="y"]');
    const sliderRot = card.querySelector('input[data-axis="rot"]');
    const readoutX = card.querySelector('[data-readout="x"]');
    const readoutY = card.querySelector('[data-readout="y"]');
    const readoutRot = card.querySelector('[data-readout="rot"]');
    if (sliderX) sliderX.value = String(ox);
    if (sliderY) sliderY.value = String(oy);
    if (sliderRot) sliderRot.value = String(rot);
    if (readoutX) readoutX.textContent = formatSignedPx(ox);
    if (readoutY) readoutY.textContent = formatSignedPx(oy);
    if (readoutRot) readoutRot.textContent = formatSignedDeg(rot);

    const saveBadge = card.querySelector('[data-role="save-badge"]');
    if (saveBadge && statusText !== null) {
      saveBadge.textContent = statusText;
    }
    return true;
  }

  function clearDragClasses() {
    document.querySelectorAll(".scene-card").forEach((el) => {
      el.classList.remove("is-dragging", "drop-above", "drop-below");
    });
  }

  async function persistSceneOrderFromArray() {
    try {
      const res = await apiFetch("/api/scenes/reorder", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ scene_ids: state.scenes.map((s) => s.id) }),
      });
      state.scenes = res.scenes || state.scenes;
    } catch (err) {
      alert(`Failed to save scene order: ${err.message}`);
    }
  }

  function buildMetaTooltips(scene) {
    const simTooltip =
      scene.similarity_score !== null && scene.similarity_score !== undefined
        ? `Combined pair match score (${Number(scene.similarity_score).toFixed(2)}): blends pixel/SIFT visual similarity with capture-time closeness.`
        : "Uploaded sequentially by hand (L then R); automatic similarity grouping was skipped.";

    const dtTooltip =
      scene.time_diff_seconds !== null && scene.time_diff_seconds !== undefined
        ? `Elapsed capture time between Left and Right photos: ${scene.time_diff_seconds} second(s).`
        : "No filename or EXIF timestamps were available to compute capture time difference.";

    const confPct =
      scene.lr_confidence !== null && scene.lr_confidence !== undefined
        ? ` (${Math.round(Number(scene.lr_confidence) * 100)}% confidence)`
        : "";
    const methodDescriptions = {
      essential_matrix: `Essential Matrix 3D pose recovery${confPct}: inferred camera baseline direction from matched keypoints.`,
      filename_hint: `Filename L/R hint${confPct}: assigned Left/Right from filename markers.`,
      parallax_y_corr: `Vertical parallax gradient${confPct}: inferred Left/Right from foreground-to-background horizontal shift.`,
      chronological_fallback: `Chronological fallback${confPct}: assigned earlier capture as Left and later as Right.`,
      order_fallback: `Upload order fallback${confPct}: geometric pose was ambiguous, kept input order.`,
      manual_sequential: "Manual sequential upload: Left and Right slots were explicitly chosen by the user.",
    };
    const lrTooltip =
      methodDescriptions[scene.lr_method] ||
      `Left/Right eye assignment method: ${scene.lr_method || "unknown"}${confPct}.`;

    return { simTooltip, dtTooltip, lrTooltip };
  }

  function getFilteredScenes() {
    const inputEl = $("gallerySearchInput");
    const query = (inputEl ? inputEl.value : "").trim().toLowerCase();
    if (!query) return state.scenes;
    return state.scenes.filter((s) => {
      return (
        (s.label || "").toLowerCase().includes(query) ||
        (s.caption || "").toLowerCase().includes(query) ||
        (s.left_original_name || "").toLowerCase().includes(query) ||
        (s.right_original_name || "").toLowerCase().includes(query)
      );
    });
  }

  function renderGallery() {
    const scrollX = window.scrollX;
    const scrollY = window.scrollY;
    const listEl = $("galleryList");
    const emptyEl = $("galleryEmptyState");
    const query = ($("gallerySearchInput").value || "").trim().toLowerCase();
    const filtered = getFilteredScenes();

    if (state.scenes.length === 0) {
      emptyEl.classList.remove("hidden");
      listEl.innerHTML = "";
      return;
    }
    emptyEl.classList.add("hidden");

    if (!filtered.length) {
      listEl.innerHTML = `<div class="panel muted">No scenes match "${escapeHtml(query)}".</div>`;
      return;
    }

    const prevHeight = listEl.offsetHeight;
    if (prevHeight > 0) {
      listEl.style.minHeight = `${prevHeight}px`;
    }
    listEl.innerHTML = "";
    filtered.forEach((scene) => {
      const assign = getSlotAssignment(scene);
      const isPortrait = scene.height > scene.width;
      const card = document.createElement("article");
      card.className = "scene-card";
      card.dataset.sceneId = String(scene.id);
      card.draggable = false;

      const simText =
        scene.similarity_score !== null && scene.similarity_score !== undefined
          ? `sim ${Number(scene.similarity_score).toFixed(2)}`
          : "manual";
      const dtText =
        scene.time_diff_seconds !== null && scene.time_diff_seconds !== undefined
          ? `Δt ${scene.time_diff_seconds}s`
          : "Δt n/a";
      const lrText = scene.lr_method ? `${scene.lr_method}` : "L/R";
      const { simTooltip, dtTooltip, lrTooltip } = buildMetaTooltips(scene);
      const slotAspectStyle =
        scene.width > 0 && scene.height > 0 ? `aspect-ratio: ${scene.width} / ${scene.height};` : "";

      card.innerHTML = `
        <div class="scene-header">
          <div class="scene-inputs">
            <input type="text" class="scene-label-input" value="${escapeHtml(scene.label)}" aria-label="Scene label" />
            <input type="text" class="scene-caption-input" value="${escapeHtml(scene.caption)}" placeholder="Add caption..." aria-label="Scene caption" />
          </div>
          <div class="scene-meta-pills">
            <span class="meta-pill pill-tip" tabindex="0" data-tooltip="${escapeHtml(simTooltip)}" title="${escapeHtml(simTooltip)}">${escapeHtml(simText)}</span>
            <span class="meta-pill pill-tip" tabindex="0" data-tooltip="${escapeHtml(dtTooltip)}" title="${escapeHtml(dtTooltip)}">${escapeHtml(dtText)}</span>
            <span class="meta-pill pill-tip" tabindex="0" data-tooltip="${escapeHtml(lrTooltip)}" title="${escapeHtml(lrTooltip)}">${escapeHtml(lrText)}</span>
            <button type="button" class="scene-drag-handle" title="Drag up or down to reorder scene" aria-label="Drag to reorder scene">⋮⋮</button>
            <span class="save-badge" data-role="save-badge"></span>
          </div>
        </div>

        <div class="stereo-viewport">
          <div class="stereo-slot ${isPortrait ? "is-portrait" : ""}" style="${slotAspectStyle}">
            <span class="eye-badge ${assign.leftSlot.eye === "L" ? "eye-left" : "eye-right"}">${assign.leftSlot.eye}</span>
            <img src="${escapeHtml(assign.leftSlot.url)}" alt="${escapeHtml(scene.label)} (${assign.leftSlot.eye})" draggable="false" loading="lazy" decoding="async" />
            <span class="slot-filename">${escapeHtml(assign.leftSlot.name)}</span>
            <span class="slot-exif-time">${escapeHtml(formatExifTime(assign.leftSlot.takenAt))}</span>
            <div class="align-guide-line"></div>
          </div>
          <div class="stereo-slot ${isPortrait ? "is-portrait" : ""}" style="${slotAspectStyle}">
            <span class="eye-badge ${assign.rightSlot.eye === "L" ? "eye-left" : "eye-right"}">${assign.rightSlot.eye}</span>
            <img src="${escapeHtml(assign.rightSlot.url)}" alt="${escapeHtml(scene.label)} (${assign.rightSlot.eye})" draggable="false" loading="lazy" decoding="async" />
            <span class="slot-filename">${escapeHtml(assign.rightSlot.name)}</span>
            <span class="slot-exif-time">${escapeHtml(formatExifTime(assign.rightSlot.takenAt))}</span>
            <div class="align-guide-line"></div>
          </div>
        </div>

        <div class="scene-controls">
          <div class="scene-btn-group">
            <button type="button" class="btn btn-secondary btn-sm" data-action="toggle-lr">Toggle L-R</button>
            <button type="button" class="btn btn-primary btn-sm" data-action="fullscreen">Fullscreen</button>
            <button type="button" class="btn btn-ghost btn-sm" data-action="auto-align">Auto-Align</button>
            <button type="button" class="btn btn-ghost btn-sm" data-action="rotate-90" title="Rotate 90° clockwise">↻ 90°</button>
            <button type="button" class="btn btn-secondary btn-sm" data-action="auto-rotate-sky" title="Auto-rotate so sky side is up">Sky Up</button>
            <button type="button" class="btn btn-ghost btn-sm" data-action="reset-align">Reset (0,0)</button>
            <button type="button" class="btn btn-danger btn-sm" data-action="delete">Delete</button>
          </div>

          <div class="scene-sliders">
            <div class="slider-group">
              <span>H (X):</span>
              <button type="button" class="btn btn-ghost btn-xs" data-nudge="x:-1">−</button>
              <input type="range" min="-200" max="200" value="${Number(scene.offset_x) || 0}" data-axis="x" />
              <button type="button" class="btn btn-ghost btn-xs" data-nudge="x:1">+</button>
              <strong class="offset-readout" data-readout="x">${formatSignedPx(scene.offset_x)}</strong>
            </div>

            <div class="slider-group">
              <span>V (Y):</span>
              <button type="button" class="btn btn-ghost btn-xs" data-nudge="y:-1">−</button>
              <input type="range" min="-200" max="200" value="${Number(scene.offset_y) || 0}" data-axis="y" />
              <button type="button" class="btn btn-ghost btn-xs" data-nudge="y:1">+</button>
              <strong class="offset-readout" data-readout="y">${formatSignedPx(scene.offset_y)}</strong>
            </div>

            <div class="slider-group">
              <span>Rot (°):</span>
              <button type="button" class="btn btn-ghost btn-xs" data-nudge="rot:-0.1">−</button>
              <input type="range" min="-5" max="5" step="0.1" value="${Number(scene.rotation_deg) || 0}" data-axis="rot" />
              <button type="button" class="btn btn-ghost btn-xs" data-nudge="rot:0.1">+</button>
              <strong class="offset-readout" data-readout="rot">${formatSignedDeg(scene.rotation_deg)}</strong>
            </div>
          </div>
        </div>
      `;

      const dragHandle = card.querySelector(".scene-drag-handle");
      dragHandle.addEventListener("pointerdown", () => {
        card.draggable = true;
      });
      dragHandle.addEventListener("pointerup", () => {
        card.draggable = false;
      });
      card.addEventListener("dragstart", (e) => {
        state.dragSceneId = scene.id;
        card.classList.add("is-dragging");
        if (e.dataTransfer) {
          e.dataTransfer.effectAllowed = "move";
          e.dataTransfer.setData("text/plain", String(scene.id));
        }
      });
      card.addEventListener("dragend", () => {
        state.dragSceneId = null;
        card.draggable = false;
        clearDragClasses();
      });
      card.addEventListener("dragover", (e) => {
        if (state.dragSceneId === null || state.dragSceneId === scene.id) return;
        e.preventDefault();
        const rect = card.getBoundingClientRect();
        const isAbove = e.clientY < rect.top + rect.height / 2;
        card.classList.toggle("drop-above", isAbove);
        card.classList.toggle("drop-below", !isAbove);
      });
      card.addEventListener("dragleave", () => {
        card.classList.remove("drop-above", "drop-below");
      });
      card.addEventListener("drop", async (e) => {
        e.preventDefault();
        const draggedId = state.dragSceneId;
        clearDragClasses();
        if (draggedId === null || draggedId === scene.id) return;

        const rect = card.getBoundingClientRect();
        const insertBeforeTarget = e.clientY < rect.top + rect.height / 2;

        const fromIdx = state.scenes.findIndex((s) => s.id === draggedId);
        if (fromIdx === -1) return;
        const [movedScene] = state.scenes.splice(fromIdx, 1);
        let toIdx = state.scenes.findIndex((s) => s.id === scene.id);
        if (!insertBeforeTarget) toIdx += 1;
        state.scenes.splice(toIdx, 0, movedScene);

        const draggedEl = listEl.querySelector(`.scene-card[data-scene-id="${draggedId}"]`);
        if (draggedEl) {
          if (insertBeforeTarget) {
            listEl.insertBefore(draggedEl, card);
          } else {
            listEl.insertBefore(draggedEl, card.nextSibling);
          }
        }
        await persistSceneOrderFromArray();
      });

      const saveBadge = card.querySelector('[data-role="save-badge"]');
      const labelInput = card.querySelector(".scene-label-input");
      const captionInput = card.querySelector(".scene-caption-input");
      const slots = card.querySelectorAll(".stereo-slot");
      const sliderX = card.querySelector('input[data-axis="x"]');
      const sliderY = card.querySelector('input[data-axis="y"]');
      const sliderRot = card.querySelector('input[data-axis="rot"]');
      const readoutX = card.querySelector('[data-readout="x"]');
      const readoutY = card.querySelector('[data-readout="y"]');
      const readoutRot = card.querySelector('[data-readout="rot"]');

      labelInput.addEventListener("change", () => {
        const val = labelInput.value.trim();
        if (!val) {
          labelInput.value = scene.label;
          return;
        }
        scene.label = val;
        scheduleScenePatch(scene.id, { label: val }, saveBadge);
      });

      captionInput.addEventListener("change", () => {
        scene.caption = captionInput.value;
        scheduleScenePatch(scene.id, { caption: scene.caption }, saveBadge);
      });

      function updateAxis(axis, nextVal) {
        if (axis === "rot") {
          const rounded = Math.round(Math.max(-5, Math.min(5, Number(nextVal) || 0)) * 10) / 10;
          scene.rotation_deg = rounded;
          sliderRot.value = String(rounded);
          readoutRot.textContent = formatSignedDeg(rounded);
          scheduleScenePatch(scene.id, { rotation_deg: rounded }, saveBadge);
          applyAlignmentToPair(slots[0], slots[1], scene);
          return;
        }
        const clamped = Math.max(-200, Math.min(200, Number(nextVal) || 0));
        if (axis === "x") {
          scene.offset_x = clamped;
          sliderX.value = String(clamped);
          readoutX.textContent = formatSignedPx(clamped);
          scheduleScenePatch(scene.id, { offset_x: clamped }, saveBadge);
        } else {
          scene.offset_y = clamped;
          sliderY.value = String(clamped);
          readoutY.textContent = formatSignedPx(clamped);
          scheduleScenePatch(scene.id, { offset_y: clamped }, saveBadge);
        }
        applyAlignmentToPair(slots[0], slots[1], scene);
      }

      sliderX.addEventListener("input", () => updateAxis("x", sliderX.value));
      sliderY.addEventListener("input", () => updateAxis("y", sliderY.value));
      sliderRot.addEventListener("input", () => updateAxis("rot", sliderRot.value));

      card.querySelectorAll("[data-nudge]").forEach((btn) => {
        btn.addEventListener("click", () => {
          const [axis, delta] = btn.dataset.nudge.split(":");
          const current =
            axis === "x"
              ? Number(scene.offset_x) || 0
              : axis === "y"
              ? Number(scene.offset_y) || 0
              : Number(scene.rotation_deg) || 0;
          updateAxis(axis, current + Number(delta));
        });
      });

      card.querySelector('[data-action="toggle-lr"]').addEventListener("click", () => {
        toggleSceneLR(scene.id);
      });

      card.querySelector('[data-action="fullscreen"]').addEventListener("click", () => {
        openFullscreen(scene.id);
      });

      card.querySelector('[data-action="auto-align"]').addEventListener("click", async () => {
        saveBadge.textContent = "Aligning...";
        try {
          const res = await apiFetch(`/api/scenes/${scene.id}/auto-align`, { method: "POST" });
          const idx = state.scenes.findIndex((s) => s.id === scene.id);
          if (idx !== -1) Object.assign(state.scenes[idx], res.scene);
          if (!updateSceneCardInPlace(res.scene, "Auto-aligned")) {
            renderGallery();
          }
        } catch (err) {
          saveBadge.textContent = `Error: ${err.message}`;
        }
      });

      card.querySelector('[data-action="rotate-90"]').addEventListener("click", () => {
        rotateScene(scene.id, 90, saveBadge);
      });

      card.querySelector('[data-action="auto-rotate-sky"]').addEventListener("click", () => {
        autoRotateSceneSky(scene.id, saveBadge);
      });

      card.querySelector('[data-action="reset-align"]').addEventListener("click", () => {
        scene.offset_x = 0;
        scene.offset_y = 0;
        scene.rotation_deg = 0;
        sliderX.value = "0";
        sliderY.value = "0";
        sliderRot.value = "0";
        readoutX.textContent = formatSignedPx(0);
        readoutY.textContent = formatSignedPx(0);
        readoutRot.textContent = formatSignedDeg(0);
        applyAlignmentToPair(slots[0], slots[1], scene);
        scheduleScenePatch(scene.id, { offset_x: 0, offset_y: 0, rotation_deg: 0 }, saveBadge);
      });

      card.querySelector('[data-action="delete"]').addEventListener("click", async () => {
        if (!confirm(`Delete scene "${scene.label}"?`)) return;
        try {
          await apiFetch(`/api/scenes/${scene.id}`, { method: "DELETE" });
          state.scenes = state.scenes.filter((s) => s.id !== scene.id);
          $("galleryCountBadge").textContent = String(state.scenes.length);
          $("galleryFullscreenBtn").disabled = state.scenes.length === 0;
          renderGallery();
        } catch (err) {
          alert(`Failed to delete scene: ${err.message}`);
        }
      });

      listEl.appendChild(card);
      if (state.resizeObserver) {
        state.resizeObserver.observe(slots[0]);
      }
      applyAlignmentToPair(slots[0], slots[1], scene);
    });

    listEl.style.minHeight = "";
    if (scrollY > 0 || scrollX > 0) {
      window.scrollTo(scrollX, scrollY);
    }
  }

  async function rotateScene(sceneId, degrees = 90, badgeEl = null) {
    if (badgeEl) badgeEl.textContent = "Rotating...";
    try {
      const res = await apiFetch(`/api/scenes/${sceneId}/rotate`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ degrees }),
      });
      const idx = state.scenes.findIndex((s) => s.id === sceneId);
      const updatedScene = idx !== -1 ? Object.assign(state.scenes[idx], res.scene) : res.scene;
      if (!updateSceneCardInPlace(updatedScene, `Rotated ${res.rotated_cw}°`)) {
        renderGallery();
      }
      if (state.fsSceneId === sceneId) {
        renderFullscreenScene();
      }
    } catch (err) {
      if (badgeEl) badgeEl.textContent = `Error: ${err.message}`;
      else alert(`Failed to rotate scene: ${err.message}`);
    }
  }

  async function autoRotateSceneSky(sceneId, badgeEl = null) {
    if (badgeEl) badgeEl.textContent = "Checking sky...";
    try {
      const res = await apiFetch(`/api/scenes/${sceneId}/auto-rotate-sky`, { method: "POST" });
      const idx = state.scenes.findIndex((s) => s.id === sceneId);
      const updatedScene = idx !== -1 ? Object.assign(state.scenes[idx], res.scene) : res.scene;
      const statusText =
        res.rotated_cw > 0
          ? `Sky up (${res.rotated_cw}°${res.swapped_lr ? ", L/R" : ""})`
          : "Sky already up";
      if (!updateSceneCardInPlace(updatedScene, statusText)) {
        renderGallery();
      }
      if (state.fsSceneId === sceneId) {
        renderFullscreenScene();
      }
    } catch (err) {
      if (badgeEl) badgeEl.textContent = `Error: ${err.message}`;
      else alert(`Sky auto-rotate failed: ${err.message}`);
    }
  }

  async function toggleSceneLR(sceneId) {
    try {
      const res = await apiFetch(`/api/scenes/${sceneId}/toggle-lr`, { method: "POST" });
      const idx = state.scenes.findIndex((s) => s.id === sceneId);
      const updatedScene = idx !== -1 ? Object.assign(state.scenes[idx], res.scene) : res.scene;
      if (!updateSceneCardInPlace(updatedScene, "L/R swapped")) {
        renderGallery();
      }
      const card = document.querySelector(`.scene-card[data-scene-id="${sceneId}"]`);
      if (card) triggerSwapFlash(card);
      if (state.fsSceneId === sceneId) {
        renderFullscreenScene();
        triggerSwapFlash($("fsViewport"));
      }
    } catch (err) {
      alert(`Failed to swap L/R: ${err.message}`);
    }
  }

  // ---------- Fullscreen Modal ----------
  function openFullscreen(sceneId) {
    state.fsSceneId = sceneId;
    state.fsWasNativeFullscreen = false;
    const modal = $("fullscreenModal");
    modal.classList.remove("hidden");
    renderFullscreenScene();
    if (modal.requestFullscreen) {
      modal.requestFullscreen().catch(() => {});
    }
  }

  function closeFullscreen() {
    state.fsSceneId = null;
    state.fsWasNativeFullscreen = false;
    hideVrToasts();
    $("fullscreenModal").classList.add("hidden");
    if (document.fullscreenElement) {
      document.exitFullscreen().catch(() => {});
    }
  }

  function renderFullscreenScene() {
    const scene = state.scenes.find((s) => s.id === state.fsSceneId);
    if (!scene) {
      closeFullscreen();
      return;
    }
    const assign = getSlotAssignment(scene);
    $("fsSceneTitle").textContent = scene.label;
    const badgeL = $("fsBadgeLeft");
    const badgeR = $("fsBadgeRight");
    badgeL.textContent = assign.leftSlot.eye;
    badgeL.className = `eye-badge ${assign.leftSlot.eye === "L" ? "eye-left" : "eye-right"}`;
    badgeR.textContent = assign.rightSlot.eye;
    badgeR.className = `eye-badge ${assign.rightSlot.eye === "L" ? "eye-left" : "eye-right"}`;

    $("fsImgLeft").src = assign.leftSlot.url;
    $("fsImgRight").src = assign.rightSlot.url;
    $("fsFilenameLeft").textContent = assign.leftSlot.name || "";
    $("fsFilenameRight").textContent = assign.rightSlot.name || "";
    $("fsExifLeft").textContent = formatExifTime(assign.leftSlot.takenAt);
    $("fsExifRight").textContent = formatExifTime(assign.rightSlot.takenAt);

    $("fsZoomSlider").value = String(state.masterZoom);
    $("fsZoomVal").textContent = `${state.masterZoom}%`;
    $("fsGapSlider").value = String(state.pairGap);
    $("fsGapVal").textContent = String(state.pairGap);
    syncMobileRailControls(scene);
    syncGuidesUI();

    const ox = Number(scene.offset_x) || 0;
    const oy = Number(scene.offset_y) || 0;
    const rot = Number(scene.rotation_deg) || 0;
    $("fsSliderX").value = String(ox);
    $("fsSliderY").value = String(oy);
    $("fsSliderRot").value = String(rot);
    $("fsOffsetXVal").textContent = formatSignedPx(ox);
    $("fsOffsetYVal").textContent = formatSignedPx(oy);
    $("fsRotVal").textContent = formatSignedDeg(rot);

    layoutFullscreenSlots(scene);
    requestAnimationFrame(() => {
      layoutFullscreenSlots(scene);
      applyAlignmentToPair($("fsSlotLeft"), $("fsSlotRight"), scene);
    });
  }

  function updateFullscreenAxis(axis, val) {
    const scene = state.scenes.find((s) => s.id === state.fsSceneId);
    if (!scene) return;
    if (axis === "rot") {
      const rounded = Math.round(Math.max(-5, Math.min(5, Number(val) || 0)) * 10) / 10;
      scene.rotation_deg = rounded;
      $("fsSliderRot").value = String(rounded);
      $("fsRotVal").textContent = formatSignedDeg(rounded);
      scheduleScenePatch(scene.id, { rotation_deg: rounded }, null);
    } else {
      const clamped = Math.max(-200, Math.min(200, Number(val) || 0));
      if (axis === "x") {
        scene.offset_x = clamped;
        $("fsSliderX").value = String(clamped);
        $("fsOffsetXVal").textContent = formatSignedPx(clamped);
        scheduleScenePatch(scene.id, { offset_x: clamped }, null);
      } else {
        scene.offset_y = clamped;
        $("fsSliderY").value = String(clamped);
        $("fsOffsetYVal").textContent = formatSignedPx(clamped);
        scheduleScenePatch(scene.id, { offset_y: clamped }, null);
      }
    }
    applyAlignmentToPair($("fsSlotLeft"), $("fsSlotRight"), scene);
    syncMobileRailControls(scene);
    if (!updateSceneCardInPlace(scene)) {
      renderGallery();
    }
  }

  function stepFullscreenScene(delta) {
    const filtered = getFilteredScenes();
    const pool = filtered.length ? filtered : state.scenes;
    if (!pool.length || state.fsSceneId === null) return;
    const idx = pool.findIndex((s) => s.id === state.fsSceneId);
    const baseIdx = idx === -1 ? 0 : idx;
    const nextIdx = (baseIdx + delta + pool.length) % pool.length;
    state.fsSceneId = pool[nextIdx].id;
    renderFullscreenScene();
    if (isPhoneLandscape()) {
      showVrToast(`${nextIdx + 1}/${pool.length} · ${pool[nextIdx].label}`);
    }
  }

  async function handleVrCornerDoubleTap(corner) {
    if (state.fsSceneId === null) return;
    if (corner === "top-left") {
      const order = ["view", "align", "rot"];
      const next = order[(order.indexOf(state.vrSliderMode) + 1) % order.length];
      state.vrSliderMode = next;
      syncMobileRailControls();
      const labels = {
        view: "Sliders: Zoom | Gap",
        align: "Sliders: H (X) | V (Y)",
        rot: "Sliders: Rot (°) | Gap",
      };
      showVrToast(labels[next]);
    } else if (corner === "top-right") {
      showVrToast("Auto-Aligning...", 3000);
      try {
        const res = await apiFetch(`/api/scenes/${state.fsSceneId}/auto-align`, { method: "POST" });
        const idx = state.scenes.findIndex((s) => s.id === state.fsSceneId);
        const updatedScene = idx !== -1 ? Object.assign(state.scenes[idx], res.scene) : res.scene;
        renderFullscreenScene();
        if (!updateSceneCardInPlace(updatedScene, "Auto-aligned")) {
          renderGallery();
        }
        showVrToast(
          `Aligned: X ${formatSignedPx(updatedScene.offset_x)}, Y ${formatSignedPx(updatedScene.offset_y)}, ${formatSignedDeg(updatedScene.rotation_deg)}`
        );
      } catch (_) {
        showVrToast("Auto-Align failed");
      }
    } else if (corner === "bottom-left") {
      stepFullscreenScene(-1);
    } else if (corner === "bottom-right") {
      stepFullscreenScene(1);
    }
  }

  // ---------- Logs & Config Tab ----------
  function applySettingsToStateAndForm(s, { forceViewingMode = false } = {}) {
    if (forceViewingMode || !state.hasLocalViewingMode) {
      state.viewingMode = s.viewing_mode || "parallel";
    }
    if (forceViewingMode) {
      state.hasLocalViewingMode = true;
      saveUiPrefs();
    }
    state.referenceWidthPx = s.reference_width_px || 1000;
    state.animationsEnabled = s.animations_enabled !== false;
    $("cfgViewingMode").value = state.viewingMode;
    $("cfgTimeWeight").value = s.time_priority_weight;
    $("cfgMaxTimeWindow").value = s.max_time_window_sec;
    $("cfgPairSearchWindow").value = s.pair_search_window_sec || 3600;
    $("cfgMinVisual").value = s.min_visual_similarity;
    $("cfgRefWidth").value = s.reference_width_px;
    $("cfgAnimationsEnabled").checked = state.animationsEnabled;
    if ($("cfgAutoRotateSkyUp")) {
      $("cfgAutoRotateSkyUp").checked = Boolean(s.auto_rotate_sky_up);
    }
    applyAnimationsSetting();
    updateViewingModeUI();
  }

  async function loadSettingsForm() {
    try {
      const data = await apiFetch("/api/settings");
      applySettingsToStateAndForm(data.settings);
    } catch (err) {
      showSettingsFeedback(`Load error: ${err.message}`, true);
    }
  }

  async function saveSettingsForm(event) {
    event.preventDefault();
    try {
      const payload = {
        viewing_mode: $("cfgViewingMode").value,
        time_priority_weight: Number($("cfgTimeWeight").value),
        max_time_window_sec: Number($("cfgMaxTimeWindow").value),
        pair_search_window_sec: Number($("cfgPairSearchWindow").value),
        min_visual_similarity: Number($("cfgMinVisual").value),
        reference_width_px: Number($("cfgRefWidth").value),
        animations_enabled: Boolean($("cfgAnimationsEnabled").checked),
        auto_rotate_sky_up: $("cfgAutoRotateSkyUp")
          ? Boolean($("cfgAutoRotateSkyUp").checked)
          : false,
      };
      const data = await apiFetch("/api/settings", {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      applySettingsToStateAndForm(data.settings, { forceViewingMode: true });
      renderGallery();
      showSettingsFeedback("Settings saved");
      loadLogsTable();
    } catch (err) {
      showSettingsFeedback(`Error: ${err.message}`, true);
    }
  }

  async function loadLogsTable() {
    const stage = $("logStageFilter").value;
    const params = new URLSearchParams({ limit: "250" });
    if (stage) params.set("stage", stage);
    const body = $("logsTableBody");

    try {
      const data = await apiFetch(`/api/logs?${params.toString()}`);
      const logs = data.logs || [];
      if (!logs.length) {
        body.innerHTML = `<tr><td colspan="4" class="muted">No logs recorded yet.</td></tr>`;
        return;
      }
      body.innerHTML = logs
        .map((entry) => {
          const ts = entry.timestamp ? entry.timestamp.replace("T", " ").slice(0, 19) : "";
          const detailsHtml = entry.details
            ? `<pre class="log-details-pre">${escapeHtml(JSON.stringify(entry.details))}</pre>`
            : "";
          return `
            <tr>
              <td>${escapeHtml(ts)}</td>
              <td><code>${escapeHtml(entry.stage)}</code></td>
              <td>${escapeHtml(entry.run_id || "-")}</td>
              <td>${escapeHtml(entry.message)}${detailsHtml}</td>
            </tr>
          `;
        })
        .join("");
    } catch (err) {
      body.innerHTML = `<tr><td colspan="4" class="muted">Error loading logs: ${escapeHtml(err.message)}</td></tr>`;
    }
  }

  // ---------- Event Wiring ----------
  function bindEvents() {
    document.querySelectorAll(".tab-btn").forEach((btn) => {
      btn.addEventListener("click", () => switchTab(btn.dataset.tab));
    });

    $("globalViewingModeBtn").addEventListener("click", toggleGlobalViewingMode);
    $("galleryModeToggleBtn").addEventListener("click", toggleGlobalViewingMode);
    $("fsModeBtn").addEventListener("click", toggleGlobalViewingMode);

    $("modeBulkBtn").addEventListener("click", () => {
      $("modeBulkBtn").classList.add("active");
      $("modeSeqBtn").classList.remove("active");
      $("bulkUploadPane").classList.remove("hidden");
      $("seqUploadPane").classList.add("hidden");
    });

    $("modeSeqBtn").addEventListener("click", () => {
      $("modeSeqBtn").classList.add("active");
      $("modeBulkBtn").classList.remove("active");
      $("seqUploadPane").classList.remove("hidden");
      $("bulkUploadPane").classList.add("hidden");
    });

    // Bulk dropzone
    const bulkZone = $("bulkDropZone");
    const bulkInput = $("bulkFileInput");
    bulkZone.addEventListener("click", () => bulkInput.click());
    bulkZone.addEventListener("keydown", (e) => {
      if (e.key === "Enter" || e.key === " ") {
        e.preventDefault();
        bulkInput.click();
      }
    });
    bulkZone.addEventListener("dragover", (e) => {
      e.preventDefault();
      bulkZone.classList.add("dragover");
    });
    bulkZone.addEventListener("dragleave", () => bulkZone.classList.remove("dragover"));
    bulkZone.addEventListener("drop", (e) => {
      e.preventDefault();
      bulkZone.classList.remove("dragover");
      setBulkFiles(e.dataTransfer.files);
    });
    bulkInput.addEventListener("change", () => setBulkFiles(bulkInput.files));
    $("clearBulkQueueBtn").addEventListener("click", () => {
      setBulkFiles([]);
      bulkInput.value = "";
    });
    $("runBulkUploadBtn").addEventListener("click", submitBulkUpload);

    // Sequential slots
    function wireSeqSlot(slotId, inputId, side) {
      const slot = $(slotId);
      const input = $(inputId);
      slot.addEventListener("click", () => input.click());
      slot.addEventListener("dragover", (e) => {
        e.preventDefault();
        slot.classList.add("dragover");
      });
      slot.addEventListener("dragleave", () => slot.classList.remove("dragover"));
      slot.addEventListener("drop", (e) => {
        e.preventDefault();
        slot.classList.remove("dragover");
        if (e.dataTransfer.files && e.dataTransfer.files[0]) {
          setSequentialFile(side, e.dataTransfer.files[0]);
        }
      });
      input.addEventListener("change", () => {
        if (input.files && input.files[0]) {
          setSequentialFile(side, input.files[0]);
        }
      });
    }
    wireSeqSlot("seqLeftSlot", "seqLeftInput", "left");
    wireSeqSlot("seqRightSlot", "seqRightInput", "right");
    $("runSeqUploadBtn").addEventListener("click", submitSequentialUpload);

    $("refreshUnpairedBtn").addEventListener("click", refreshUnpaired);
    $("pairSelectedBtn").addEventListener("click", pairSelectedUnpaired);
    $("reprocessUnpairedBtn").addEventListener("click", reprocessUnpaired);
    $("goToGalleryBtn").addEventListener("click", () => switchTab("gallery"));
    $("emptyGoUploadBtn").addEventListener("click", () => switchTab("upload"));

    // Gallery toolbar
    $("gallerySearchInput").addEventListener("input", renderGallery);
    $("guidesToggleBtn").addEventListener("click", toggleGuides);
    $("fsGuidesBtn").addEventListener("click", toggleGuides);
    document.querySelectorAll(".meta-toggle-btn").forEach((btn) => {
      btn.addEventListener("click", () => toggleOverlay(btn.dataset.metaToggle));
    });
    $("masterZoomSlider").addEventListener("input", (e) => setMasterZoom(e.target.value));
    $("fsZoomSlider").addEventListener("input", (e) => setMasterZoom(e.target.value));
    if ($("fsMobileZoomSlider")) {
      $("fsMobileZoomSlider").addEventListener("input", (e) => {
        const val = e.target.value;
        if (state.vrSliderMode === "align") {
          updateFullscreenAxis("x", val);
          showVrToast(`H (X): ${formatSignedPx(val)}`);
        } else if (state.vrSliderMode === "rot") {
          updateFullscreenAxis("rot", val);
          showVrToast(`Rot: ${formatSignedDeg(val)}`);
        } else {
          setMasterZoom(val);
          showVrToast(`Zoom: ${state.masterZoom}%`);
        }
      });
    }
    $("pairGapSlider").addEventListener("input", (e) => setPairGap(e.target.value));
    $("fsGapSlider").addEventListener("input", (e) => setPairGap(e.target.value));
    if ($("fsMobileGapSlider")) {
      $("fsMobileGapSlider").addEventListener("input", (e) => {
        const val = e.target.value;
        if (state.vrSliderMode === "align") {
          updateFullscreenAxis("y", val);
          showVrToast(`V (Y): ${formatSignedPx(val)}`);
        } else {
          setVrCenterDistMm(val);
          showVrToast(`Gap: ${formatMm(state.vrCenterDistMm)}`);
        }
      });
    }
    $("galleryFullscreenBtn").addEventListener("click", () => {
      const filtered = getFilteredScenes();
      const pool = filtered.length ? filtered : state.scenes;
      if (!pool.length) return;
      const cards = Array.from(document.querySelectorAll(".scene-card"));
      let targetId = pool[0].id;
      if (cards.length) {
        const midY = window.innerHeight / 2;
        let bestDist = Infinity;
        cards.forEach((card) => {
          const rect = card.getBoundingClientRect();
          const cardMid = (rect.top + rect.bottom) / 2;
          const dist = Math.abs(cardMid - midY);
          if (dist < bestDist) {
            bestDist = dist;
            targetId = Number(card.dataset.sceneId);
          }
        });
      }
      openFullscreen(targetId);
    });
    $("sortExifBtn").addEventListener("click", async () => {
      if (!state.scenes.length) return;
      const dir = state.exifSortDirection;
      try {
        const res = await apiFetch("/api/scenes/sort-by-exif", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ direction: dir }),
        });
        state.scenes = res.scenes || [];
        state.exifSortDirection = dir === "asc" ? "desc" : "asc";
        $("sortExifBtn").textContent =
          state.exifSortDirection === "asc" ? "L EXIF ↑" : "L EXIF ↓";
        renderGallery();
      } catch (err) {
        alert(`Failed to sort scenes: ${err.message}`);
      }
    });
    $("autoAlignAllBtn").addEventListener("click", async () => {
      if (!state.scenes.length) return;
      if (!confirm(`Auto-align all ${state.scenes.length} scene(s) in the gallery?`)) return;
      const btn = $("autoAlignAllBtn");
      const prevText = btn.textContent;
      btn.disabled = true;
      btn.textContent = "Aligning...";
      try {
        const res = await apiFetch("/api/scenes/auto-align-all", { method: "POST" });
        state.scenes = res.scenes || [];
        renderGallery();
      } catch (err) {
        alert(`Auto-Align All failed: ${err.message}`);
      } finally {
        btn.disabled = false;
        btn.textContent = prevText;
      }
    });
    $("autoRotateSkyAllBtn").addEventListener("click", async () => {
      if (!state.scenes.length) return;
      if (!confirm(`Auto-rotate all ${state.scenes.length} scene(s) so the sky side is up?`)) {
        return;
      }
      const btn = $("autoRotateSkyAllBtn");
      const prevText = btn.textContent;
      btn.disabled = true;
      btn.textContent = "Rotating...";
      try {
        const res = await apiFetch("/api/scenes/auto-rotate-sky-all", { method: "POST" });
        state.scenes = res.scenes || [];
        renderGallery();
        alert(
          res.rotated_count > 0
            ? `Rotated ${res.rotated_count} scene(s) to orient the sky upward.`
            : "All scenes appear upright already (no rotation applied)."
        );
      } catch (err) {
        alert(`Sky Up All failed: ${err.message}`);
      } finally {
        btn.disabled = false;
        btn.textContent = prevText;
      }
    });
    $("resetAllBtn").addEventListener("click", async () => {
      if (!state.scenes.length) return;
      if (
        !confirm(
          `Reset H (X) and V (Y) alignment offsets to (0, 0) for all ${state.scenes.length} scene(s)?`
        )
      ) {
        return;
      }
      const btn = $("resetAllBtn");
      btn.disabled = true;
      try {
        const res = await apiFetch("/api/scenes/reset-all", { method: "POST" });
        state.scenes = res.scenes || [];
        renderGallery();
      } catch (err) {
        alert(`Reset All failed: ${err.message}`);
      } finally {
        btn.disabled = false;
      }
    });

    // Fullscreen modal controls
    $("fsCloseBtn").addEventListener("click", closeFullscreen);
    $("fsPrevBtn").addEventListener("click", () => stepFullscreenScene(-1));
    $("fsNextBtn").addEventListener("click", () => stepFullscreenScene(1));
    if ($("fsVoiceLeftBtn")) {
      $("fsVoiceLeftBtn").addEventListener("click", () => stepFullscreenScene(-1));
    }
    if ($("fsVoiceRightBtn")) {
      $("fsVoiceRightBtn").addEventListener("click", () => stepFullscreenScene(1));
    }

    // Touch swipe & 4-corner double-tap navigation in fullscreen
    const fsViewport = $("fsViewport");
    let swipeStart = null;
    let lastCornerTap = null;
    fsViewport.addEventListener(
      "touchstart",
      (e) => {
        if (state.fsSceneId === null || e.touches.length !== 1) {
          swipeStart = null;
          return;
        }
        if (e.target.closest(".fs-side-rail, input, button")) {
          swipeStart = null;
          return;
        }
        const t = e.touches[0];
        swipeStart = { x: t.clientX, y: t.clientY, time: Date.now() };
      },
      { passive: true }
    );
    fsViewport.addEventListener("touchcancel", () => {
      swipeStart = null;
    });
    fsViewport.addEventListener("touchend", (e) => {
      if (!swipeStart || state.fsSceneId === null || e.changedTouches.length !== 1) {
        swipeStart = null;
        return;
      }
      const t = e.changedTouches[0];
      const dx = t.clientX - swipeStart.x;
      const dy = t.clientY - swipeStart.y;
      const now = Date.now();
      const dt = now - swipeStart.time;
      swipeStart = null;
      if (dt < 800 && Math.abs(dx) >= 48 && Math.abs(dx) > Math.abs(dy) * 1.4) {
        lastCornerTap = null;
        stepFullscreenScene(dx < 0 ? 1 : -1);
        return;
      }
      if (isPhoneLandscape() && dt < 300 && Math.hypot(dx, dy) < 24) {
        const w = window.innerWidth || fsViewport.clientWidth || 1;
        const h = window.innerHeight || fsViewport.clientHeight || 1;
        const nx = t.clientX / w;
        const ny = t.clientY / h;
        let corner = null;
        if ((nx <= 0.25 || nx >= 0.75) && (ny <= 0.3 || ny >= 0.7)) {
          corner = `${ny <= 0.3 ? "top" : "bottom"}-${nx <= 0.25 ? "left" : "right"}`;
        }
        if (corner && lastCornerTap && lastCornerTap.corner === corner && now - lastCornerTap.time <= 360) {
          lastCornerTap = null;
          handleVrCornerDoubleTap(corner);
        } else {
          lastCornerTap = corner ? { corner, time: now } : null;
        }
      }
    });
    $("fsToggleLrBtn").addEventListener("click", () => {
      if (state.fsSceneId !== null) toggleSceneLR(state.fsSceneId);
    });
    $("fsAutoAlignBtn").addEventListener("click", async () => {
      if (state.fsSceneId === null) return;
      const res = await apiFetch(`/api/scenes/${state.fsSceneId}/auto-align`, { method: "POST" });
      const idx = state.scenes.findIndex((s) => s.id === state.fsSceneId);
      const updatedScene = idx !== -1 ? Object.assign(state.scenes[idx], res.scene) : res.scene;
      renderFullscreenScene();
      if (!updateSceneCardInPlace(updatedScene, "Auto-aligned")) {
        renderGallery();
      }
    });
    if ($("fsRotate90Btn")) {
      $("fsRotate90Btn").addEventListener("click", () => {
        if (state.fsSceneId !== null) rotateScene(state.fsSceneId, 90);
      });
    }
    if ($("fsAutoRotateSkyBtn")) {
      $("fsAutoRotateSkyBtn").addEventListener("click", () => {
        if (state.fsSceneId !== null) autoRotateSceneSky(state.fsSceneId);
      });
    }
    $("fsSliderX").addEventListener("input", (e) => updateFullscreenAxis("x", e.target.value));
    $("fsSliderY").addEventListener("input", (e) => updateFullscreenAxis("y", e.target.value));
    $("fsSliderRot").addEventListener("input", (e) => updateFullscreenAxis("rot", e.target.value));
    $("fsDecXBtn").addEventListener("click", () =>
      updateFullscreenAxis("x", Number($("fsSliderX").value) - 1)
    );
    $("fsIncXBtn").addEventListener("click", () =>
      updateFullscreenAxis("x", Number($("fsSliderX").value) + 1)
    );
    $("fsDecYBtn").addEventListener("click", () =>
      updateFullscreenAxis("y", Number($("fsSliderY").value) - 1)
    );
    $("fsIncYBtn").addEventListener("click", () =>
      updateFullscreenAxis("y", Number($("fsSliderY").value) + 1)
    );
    $("fsDecRotBtn").addEventListener("click", () =>
      updateFullscreenAxis("rot", Number($("fsSliderRot").value) - 0.1)
    );
    $("fsIncRotBtn").addEventListener("click", () =>
      updateFullscreenAxis("rot", Number($("fsSliderRot").value) + 0.1)
    );
    $("fsResetAlignBtn").addEventListener("click", () => {
      const scene = state.scenes.find((s) => s.id === state.fsSceneId);
      if (!scene) return;
      scene.offset_x = 0;
      scene.offset_y = 0;
      scene.rotation_deg = 0;
      scheduleScenePatch(scene.id, { offset_x: 0, offset_y: 0, rotation_deg: 0 }, null);
      renderFullscreenScene();
      if (!updateSceneCardInPlace(scene, "Reset")) {
        renderGallery();
      }
    });

    document.addEventListener("keydown", (e) => {
      if (state.fsSceneId === null) return;
      if (e.key === "Escape") closeFullscreen();
      else if (e.key === "ArrowLeft") stepFullscreenScene(-1);
      else if (e.key === "ArrowRight") stepFullscreenScene(1);
      else if (e.key.toLowerCase() === "s") toggleSceneLR(state.fsSceneId);
      else if (e.key.toLowerCase() === "c") toggleGlobalViewingMode();
      else if (e.key.toLowerCase() === "g") toggleGuides();
    });

    document.addEventListener("fullscreenchange", () => {
      if (document.fullscreenElement) {
        state.fsWasNativeFullscreen = true;
        refreshAllAlignments();
      } else if (state.fsSceneId !== null) {
        if (state.fsWasNativeFullscreen && isPhoneLandscape()) {
          closeFullscreen();
        } else {
          state.fsWasNativeFullscreen = false;
          refreshAllAlignments();
        }
      }
    });

    // Logs & Config
    $("settingsForm").addEventListener("submit", saveSettingsForm);
    $("resetSettingsBtn").addEventListener("click", async () => {
      if (!confirm("Reset all gallery and matching settings to their best default values?")) return;
      try {
        const data = await apiFetch("/api/settings/reset", { method: "POST" });
        applySettingsToStateAndForm(data.settings, { forceViewingMode: true });
        renderGallery();
        showSettingsFeedback("Settings reset to best defaults");
        loadLogsTable();
      } catch (err) {
        showSettingsFeedback(`Error: ${err.message}`, true);
      }
    });
    $("logStageFilter").addEventListener("change", loadLogsTable);
    $("refreshLogsBtn").addEventListener("click", loadLogsTable);
    $("clearLogsBtn").addEventListener("click", async () => {
      if (!confirm("Clear all persisted logs?")) return;
      await apiFetch("/api/logs", { method: "DELETE" });
      loadLogsTable();
    });

    if (typeof ResizeObserver !== "undefined") {
      state.resizeObserver = new ResizeObserver(() => refreshAllAlignments());
      state.resizeObserver.observe($("fsViewport"));
    }
    window.addEventListener("resize", () => {
      syncTopbarHeight();
      refreshAllAlignments();
    });
    window.addEventListener("orientationchange", () => {
      requestAnimationFrame(() => refreshAllAlignments());
    });
  }

  // ---------- Init ----------
  async function init() {
    bindEvents();
    syncTopbarHeight();
    loadUiPrefs();
    updateViewingModeUI();
    setMasterZoom(state.masterZoom, false);
    setPairGap(state.pairGap, false);
    setVrCenterDistMm(state.vrCenterDistMm, false);
    applyOverlayVisibility();
    applyAnimationsSetting();
    syncGuidesUI();
    refreshUnpaired();
    loadSettingsForm();
    await loadScenes();
    setActiveTab(state.scenes.length > 0 ? "gallery" : "upload", { reload: false });
  }

  init();
})();
