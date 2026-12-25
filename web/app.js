/**
 * Minimal HLS player helper using hls.js with native fallback for iOS Safari.
 */
class HlsPlayer {
  constructor(videoEl, onStatus) {
    this.video = videoEl;
    this.onStatus = onStatus || (() => {});
    this._hls = null;
    this._generation = 0;
  }

  stop() {
    this._generation += 1;
    if (this._hls) {
      try {
        this._hls.destroy();
      } catch {
        // ignore destroy errors
      }
      this._hls = null;
    }
    this.video.removeAttribute("src");
    this.video.load();
  }

  start(camera) {
    this.stop();
    const gen = this._generation;

    if (!camera || !camera.ready) {
      this.onStatus("error", "Camera is currently offline.");
      return;
    }

    this.onStatus("connecting", "Connecting to live stream…");

    const hlsSupported = Boolean(window.Hls && window.Hls.isSupported());
    const nativeHls = Boolean(this.video.canPlayType("application/vnd.apple.mpegurl"));

    if (hlsSupported) {
      const hls = new window.Hls({
        lowLatencyMode: false,
        liveSyncDurationCount: 2,
        liveMaxLatencyDurationCount: 5,
        backBufferLength: 10,
      });
      this._hls = hls;

      hls.on(window.Hls.Events.MANIFEST_PARSED, () => {
        if (gen !== this._generation) return;
        this.video.play().catch(() => {});
        this.onStatus("live", "Live");
      });

      hls.on(window.Hls.Events.ERROR, (_event, data) => {
        if (gen !== this._generation || !data.fatal) return;
        if (data.type === window.Hls.ErrorTypes.NETWORK_ERROR) {
          this.onStatus("connecting", "Reconnecting…");
          hls.startLoad();
        } else if (data.type === window.Hls.ErrorTypes.MEDIA_ERROR) {
          hls.recoverMediaError();
        } else {
          this.onStatus("error", "Playback failed. Tap Reconnect to retry.");
        }
      });

      hls.loadSource(camera.hls_url);
      hls.attachMedia(this.video);
      return;
    }

    if (nativeHls) {
      this.video.src = camera.hls_url;
      this.video.addEventListener(
        "loadedmetadata",
        () => {
          if (gen !== this._generation) return;
          this.video.play().catch(() => {});
          this.onStatus("live", "Live");
        },
        { once: true }
      );
      this.video.addEventListener(
        "error",
        () => {
          if (gen !== this._generation) return;
          this.onStatus("error", "Playback failed. Tap Reconnect to retry.");
        },
        { once: true }
      );
      return;
    }

    this.onStatus("error", "This browser does not support HLS playback.");
  }
}

// Header elements
const tabLive = document.getElementById("tab-live");
const tabEvents = document.getElementById("tab-events");
const tabSettings = document.getElementById("tab-settings");
const armBtn = document.getElementById("arm-btn");
const serverStatusEl = document.getElementById("server-status");
const refreshBtn = document.getElementById("refresh-btn");

// Live views
const gridView = document.getElementById("grid-view");
const cameraGrid = document.getElementById("camera-grid");
const emptyState = document.getElementById("empty-state");

const playerView = document.getElementById("player-view");
const backBtn = document.getElementById("back-btn");
const playerTitle = document.getElementById("player-title");
const streamBadge = document.getElementById("stream-badge");
const liveVideo = document.getElementById("live-video");
const playerOverlay = document.getElementById("player-overlay");
const overlayText = document.getElementById("overlay-text");
const muteBtn = document.getElementById("mute-btn");
const snapshotBtn = document.getElementById("snapshot-btn");
const reconnectBtn = document.getElementById("reconnect-btn");
const fullscreenBtn = document.getElementById("fullscreen-btn");
const playerNote = document.getElementById("player-note");

// Events views
const eventsView = document.getElementById("events-view");
const storageSummary = document.getElementById("storage-summary");
const selectedCountEl = document.getElementById("selected-count");
const deleteSelectedBtn = document.getElementById("delete-selected-btn");
const deleteAllBtn = document.getElementById("delete-all-btn");
const eventCameraFilter = document.getElementById("event-camera-filter");
const testAlertBtn = document.getElementById("test-alert-btn");
const eventsNote = document.getElementById("events-note");
const detectorBanner = document.getElementById("detector-banner");
const eventsGrid = document.getElementById("events-grid");
const eventsEmpty = document.getElementById("events-empty");

const eventDetailView = document.getElementById("event-detail-view");
const eventBackBtn = document.getElementById("event-back-btn");
const eventTitle = document.getElementById("event-title");
const eventStatusBadge = document.getElementById("event-status-badge");
const eventDownloadLink = document.getElementById("event-download-link");
const eventDeleteBtn = document.getElementById("event-delete-btn");
const eventMetaGrid = document.getElementById("event-meta-grid");
const eventVideoStage = document.getElementById("event-video-stage");
const eventVideo = document.getElementById("event-video");
const eventSnapshots = document.getElementById("event-snapshots");

// Settings view elements
const settingsView = document.getElementById("settings-view");
const settingsForm = document.getElementById("settings-form");
const settingsSaveBtn = document.getElementById("settings-save-btn");
const settingsTestBtn = document.getElementById("settings-test-btn");
const settingsNote = document.getElementById("settings-note");

const cfgNtfyEnabled = document.getElementById("cfg-ntfy-enabled");
const cfgNtfyTopic = document.getElementById("cfg-ntfy-topic");
const cfgNtfyToken = document.getElementById("cfg-ntfy-token");
const clearNtfyTokenBtn = document.getElementById("clear-ntfy-token");
const ntfyTokenHint = document.getElementById("ntfy-token-hint");

const cfgEmailEnabled = document.getElementById("cfg-email-enabled");
const cfgEmailHost = document.getElementById("cfg-email-host");
const cfgEmailPort = document.getElementById("cfg-email-port");
const cfgEmailUsername = document.getElementById("cfg-email-username");
const cfgEmailPassword = document.getElementById("cfg-email-password");
const clearEmailPasswordBtn = document.getElementById("clear-email-password");
const emailPasswordHint = document.getElementById("email-password-hint");
const cfgEmailFrom = document.getElementById("cfg-email-from");
const cfgEmailTo = document.getElementById("cfg-email-to");
const cfgEmailMaxAttachments = document.getElementById("cfg-email-max-attachments");

const cfgRetentionMode = document.getElementById("cfg-retention-mode");
const cfgMaxStorageGb = document.getElementById("cfg-max-storage-gb");
const cfgMaxAgeDays = document.getElementById("cfg-max-age-days");
const cfgEventsDir = document.getElementById("cfg-events-dir");

const cfgDetEnabled = document.getElementById("cfg-det-enabled");
const cfgDetArmedStart = document.getElementById("cfg-det-armed-start");
const cfgPublicUrl = document.getElementById("cfg-public-url");
const cfgDetConfidence = document.getElementById("cfg-det-confidence");
const cfgDetConfirm = document.getElementById("cfg-det-confirm");
const cfgDetAbsence = document.getElementById("cfg-det-absence");
const cfgDetPreroll = document.getElementById("cfg-det-preroll");
const cfgDetMaxRec = document.getElementById("cfg-det-max-rec");
const cfgDetPeriodic = document.getElementById("cfg-det-periodic");
const cfgDetBackend = document.getElementById("cfg-det-backend");
const cfgDetModelPath = document.getElementById("cfg-det-model-path");
const cfgDetModelUrl = document.getElementById("cfg-det-model-url");

let clearNtfyToken = false;
let clearEmailPassword = false;

let cameras = [];
let events = [];
let selectedEventIds = new Set();
let activeTab = "live"; // "live" | "events" | "settings"
let activeCamera = null;
let activeEvent = null;
let detectionEnabled = true;
let isArmed = true;
let pollTimer = null;

const player = new HlsPlayer(liveVideo, (state, detail) => {
  streamBadge.className = "status-pill";
  if (state === "live") {
    streamBadge.classList.add("status-live");
    streamBadge.textContent = "Live";
    playerOverlay.classList.add("hidden");
    playerNote.textContent = "";
  } else if (state === "error") {
    streamBadge.classList.add("status-error");
    streamBadge.textContent = "Offline";
    overlayText.textContent = detail || "Unable to connect to stream.";
    playerOverlay.classList.remove("hidden");
    playerNote.textContent = detail;
  } else {
    streamBadge.classList.add("status-connecting");
    streamBadge.textContent = "Connecting…";
    overlayText.textContent = detail || "Connecting to live stream…";
    playerOverlay.classList.remove("hidden");
    playerNote.textContent = "";
  }
});

function formatCameraLabel(name) {
  return String(name || "")
    .replace(/[-_]+/g, " ")
    .replace(/\b\w/g, (ch) => ch.toUpperCase());
}

function formatDateTime(iso) {
  if (!iso) return "—";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return String(iso);
  return d.toLocaleString(undefined, {
    month: "short",
    day: "numeric",
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
  });
}

function formatDuration(seconds) {
  const total = Math.max(0, Math.round(Number(seconds) || 0));
  if (total < 60) return `${total}s`;
  const mins = Math.floor(total / 60);
  const secs = total % 60;
  if (mins < 60) return `${mins}m ${String(secs).padStart(2, "0")}s`;
  const hours = Math.floor(mins / 60);
  const remMins = mins % 60;
  return `${hours}h ${String(remMins).padStart(2, "0")}m ${String(secs).padStart(2, "0")}s`;
}

function formatBytes(bytes) {
  const b = Number(bytes) || 0;
  if (b < 1024) return `${b} B`;
  if (b < 1024 * 1024) return `${(b / 1024).toFixed(1)} KB`;
  if (b < 1024 * 1024 * 1024) return `${(b / (1024 * 1024)).toFixed(1)} MB`;
  return `${(b / (1024 * 1024 * 1024)).toFixed(2)} GB`;
}

function setServerStatus(kind, text) {
  serverStatusEl.className = `status-pill ${kind}`;
  serverStatusEl.textContent = text;
}

function updateArmButton() {
  if (!detectionEnabled) {
    armBtn.disabled = true;
    armBtn.className = "btn btn-arm disarmed";
    armBtn.textContent = "Detection Off";
    return;
  }
  armBtn.disabled = false;
  if (isArmed) {
    armBtn.className = "btn btn-arm";
    armBtn.textContent = "Armed";
  } else {
    armBtn.className = "btn btn-arm disarmed";
    armBtn.textContent = "Disarmed";
  }
}

function showOnly(viewEl) {
  for (const el of [gridView, playerView, eventsView, eventDetailView, settingsView]) {
    el.classList.toggle("hidden", el !== viewEl);
  }
}

function switchTab(tab, updateHash = true) {
  activeTab = tab;
  tabLive.classList.toggle("active", tab === "live");
  tabEvents.classList.toggle("active", tab === "events");
  tabSettings.classList.toggle("active", tab === "settings");

  if (tab === "live") {
    eventVideo.pause();
    eventVideo.removeAttribute("src");
    eventVideo.load();
    activeEvent = null;
    if (updateHash) history.replaceState(null, "", "#live");
    showOnly(activeCamera ? playerView : gridView);
    if (!activeCamera) renderGrid();
  } else if (tab === "events") {
    player.stop();
    activeCamera = null;
    if (updateHash) history.replaceState(null, "", "#events");
    showOnly(activeEvent ? eventDetailView : eventsView);
    fetchEvents();
    fetchStatus();
  } else {
    player.stop();
    activeCamera = null;
    eventVideo.pause();
    eventVideo.removeAttribute("src");
    eventVideo.load();
    activeEvent = null;
    if (updateHash) history.replaceState(null, "", "#settings");
    showOnly(settingsView);
    fetchConfig();
  }
  schedulePolling();
}

function updateMuteButton() {
  if (!activeCamera || !activeCamera.has_audio) {
    muteBtn.disabled = true;
    muteBtn.className = "btn btn-secondary";
    muteBtn.textContent = "Video only";
    return;
  }
  muteBtn.disabled = false;
  if (liveVideo.muted) {
    muteBtn.className = "btn btn-primary";
    muteBtn.textContent = "Tap for Audio";
  } else {
    muteBtn.className = "btn btn-secondary";
    muteBtn.textContent = "Mute Audio";
  }
}

function refreshCardThumbnails() {
  if (activeTab !== "live" || activeCamera) return;
  const ts = Date.now();
  const imgs = cameraGrid.querySelectorAll("img[data-snapshot-url]");
  for (const img of imgs) {
    const baseUrl = img.dataset.snapshotUrl;
    const next = new Image();
    next.onload = () => {
      img.src = next.src;
      img.classList.remove("hidden");
      const placeholder = img.parentElement.querySelector(".card-thumb-placeholder");
      if (placeholder) placeholder.classList.add("hidden");
    };
    next.src = `${baseUrl}?t=${ts}`;
  }
}

function renderGrid() {
  if (cameras.length === 0) {
    cameraGrid.innerHTML = "";
    emptyState.classList.remove("hidden");
    return;
  }

  emptyState.classList.add("hidden");
  cameraGrid.innerHTML = "";

  for (const cam of cameras) {
    const card = document.createElement("button");
    card.type = "button";
    card.className = "camera-card";
    card.addEventListener("click", () => openPlayer(cam));

    const thumbWrap = document.createElement("div");
    thumbWrap.className = "card-thumb-wrap";

    const placeholder = document.createElement("div");
    placeholder.className = "card-thumb-placeholder";
    placeholder.textContent = cam.ready ? "Loading preview…" : "Offline";
    thumbWrap.appendChild(placeholder);

    if (cam.ready) {
      const img = document.createElement("img");
      img.className = "card-thumb hidden";
      img.alt = `${formatCameraLabel(cam.name)} preview`;
      img.dataset.snapshotUrl = cam.snapshot_url;
      thumbWrap.appendChild(img);
    }

    const badge = document.createElement("span");
    badge.className = `status-pill card-badge-overlay ${cam.ready ? "status-live" : "status-error"}`;
    badge.textContent = cam.ready ? "LIVE" : "OFFLINE";
    thumbWrap.appendChild(badge);

    const body = document.createElement("div");
    body.className = "card-body";

    const title = document.createElement("h2");
    title.className = "card-title";
    title.textContent = formatCameraLabel(cam.name);

    const meta = document.createElement("div");
    meta.className = "card-meta";

    const audioChip = document.createElement("span");
    audioChip.className = "meta-chip";
    audioChip.textContent = cam.has_audio ? "Audio" : "Video only";
    meta.appendChild(audioChip);

    if (cam.quality) {
      const qualityChip = document.createElement("span");
      qualityChip.className = "meta-chip";
      qualityChip.textContent = cam.quality;
      meta.appendChild(qualityChip);
    }

    body.appendChild(title);
    body.appendChild(meta);
    card.appendChild(thumbWrap);
    card.appendChild(body);
    cameraGrid.appendChild(card);
  }

  refreshCardThumbnails();
}

function renderStorageSummary(storage) {
  if (!storage) return;
  let rule = "";
  if (storage.retention_mode === "size") {
    rule = `limit ${storage.max_storage_gb} GB`;
  } else if (storage.retention_mode === "age") {
    rule = `keep ${storage.max_age_days} days`;
  } else if (storage.retention_mode === "both") {
    rule = `keep ${storage.max_age_days} days / ${storage.max_storage_gb} GB`;
  } else {
    rule = "no auto-delete";
  }
  const count = storage.event_count || 0;
  const label = count === 1 ? "1 event" : `${count} events`;
  storageSummary.textContent = `${label} · ${formatBytes(storage.total_bytes)} (${rule})`;
}

function updateCameraFilterOptions(allEvents) {
  const prev = eventCameraFilter.value;
  const names = new Set();
  for (const cam of cameras) names.add(cam.name);
  for (const ev of allEvents) if (ev.camera) names.add(ev.camera);
  const sorted = Array.from(names).sort();
  eventCameraFilter.innerHTML = "";

  const allOpt = document.createElement("option");
  allOpt.value = "";
  allOpt.textContent = "All cameras";
  eventCameraFilter.appendChild(allOpt);

  for (const name of sorted) {
    const opt = document.createElement("option");
    opt.value = name;
    opt.textContent = formatCameraLabel(name);
    eventCameraFilter.appendChild(opt);
  }
  if (prev && sorted.includes(prev)) {
    eventCameraFilter.value = prev;
  }
}

function isEventActive(ev) {
  return ev.status === "recording" || ev.status === "monitoring";
}

function updateEventSelectionControls() {
  const count = selectedEventIds.size;
  if (count > 0) {
    selectedCountEl.textContent = `${count} selected`;
    selectedCountEl.classList.remove("hidden");
    deleteSelectedBtn.classList.remove("hidden");
  } else {
    selectedCountEl.textContent = "";
    selectedCountEl.classList.add("hidden");
    deleteSelectedBtn.classList.add("hidden");
  }
  const deletableCount = events.filter((e) => !isEventActive(e)).length;
  deleteAllBtn.disabled = deletableCount === 0;
}

function renderEvents() {
  const filterCam = eventCameraFilter.value;
  const visible = filterCam ? events.filter((e) => e.camera === filterCam) : events;

  updateEventSelectionControls();

  if (visible.length === 0) {
    eventsGrid.innerHTML = "";
    eventsEmpty.classList.remove("hidden");
    return;
  }

  eventsEmpty.classList.add("hidden");
  eventsGrid.innerHTML = "";

  for (const ev of visible) {
    const isActive = isEventActive(ev);
    const isSelected = selectedEventIds.has(ev.id);

    const card = document.createElement("div");
    card.className = isSelected ? "camera-card event-card selected" : "camera-card event-card";
    card.setAttribute("role", "button");
    card.tabIndex = 0;
    card.addEventListener("click", () => openEventDetail(ev));
    card.addEventListener("keydown", (e) => {
      if (e.key === "Enter" || e.key === " ") {
        e.preventDefault();
        openEventDetail(ev);
      }
    });

    const thumbWrap = document.createElement("div");
    thumbWrap.className = "card-thumb-wrap";

    if (ev.thumbnail_url) {
      const img = document.createElement("img");
      img.className = "card-thumb";
      img.src = ev.thumbnail_url;
      img.alt = `${formatCameraLabel(ev.camera)} event snapshot`;
      img.loading = "lazy";
      thumbWrap.appendChild(img);
    } else {
      const placeholder = document.createElement("div");
      placeholder.className = "card-thumb-placeholder";
      placeholder.textContent = "No preview";
      thumbWrap.appendChild(placeholder);
    }

    const selectWrap = document.createElement("label");
    selectWrap.className = "event-select-wrap";
    selectWrap.title = isActive ? "Cannot select an active event" : "Select event";
    selectWrap.addEventListener("click", (e) => e.stopPropagation());

    const checkbox = document.createElement("input");
    checkbox.type = "checkbox";
    checkbox.className = "event-select-cb";
    checkbox.checked = isSelected;
    checkbox.disabled = isActive;
    checkbox.setAttribute("aria-label", `Select event from ${formatCameraLabel(ev.camera)}`);
    checkbox.addEventListener("click", (e) => e.stopPropagation());
    checkbox.addEventListener("change", () => {
      if (checkbox.checked) {
        selectedEventIds.add(ev.id);
        card.classList.add("selected");
      } else {
        selectedEventIds.delete(ev.id);
        card.classList.remove("selected");
      }
      updateEventSelectionControls();
    });
    selectWrap.appendChild(checkbox);
    thumbWrap.appendChild(selectWrap);

    const badge = document.createElement("span");
    badge.className = `status-pill card-badge-overlay ${isActive ? "status-connecting" : "status-live"}`;
    badge.textContent = ev.status === "recording" ? "RECORDING" : ev.status === "monitoring" ? "MONITORING" : formatDuration(ev.duration_seconds);
    thumbWrap.appendChild(badge);

    const body = document.createElement("div");
    body.className = "card-body";

    const titleGroup = document.createElement("div");
    titleGroup.className = "card-title-group";
    const title = document.createElement("h2");
    title.className = "card-title";
    title.textContent = formatCameraLabel(ev.camera);
    const subtitle = document.createElement("p");
    subtitle.className = "card-subtitle";
    subtitle.textContent = formatDateTime(ev.start_time);
    titleGroup.appendChild(title);
    titleGroup.appendChild(subtitle);

    const meta = document.createElement("div");
    meta.className = "card-meta";
    if (ev.has_recording) {
      const recChip = document.createElement("span");
      recChip.className = "meta-chip";
      recChip.textContent = `Video ${formatDuration(ev.recording_duration_seconds)}`;
      meta.appendChild(recChip);
    }
    const snapCount = (ev.snapshots || []).length;
    const snapChip = document.createElement("span");
    snapChip.className = "meta-chip";
    snapChip.textContent = snapCount === 1 ? "1 photo" : `${snapCount} photos`;
    meta.appendChild(snapChip);

    body.appendChild(titleGroup);
    body.appendChild(meta);
    card.appendChild(thumbWrap);
    card.appendChild(body);
    eventsGrid.appendChild(card);
  }
}

function addMetaCard(label, value) {
  const card = document.createElement("div");
  card.className = "meta-card";
  const lbl = document.createElement("div");
  lbl.className = "meta-label";
  lbl.textContent = label;
  const val = document.createElement("div");
  val.className = "meta-value";
  val.textContent = value;
  card.appendChild(lbl);
  card.appendChild(val);
  eventMetaGrid.appendChild(card);
}

function openEventDetail(ev) {
  activeEvent = ev;
  showOnly(eventDetailView);
  eventTitle.textContent = formatCameraLabel(ev.camera);

  const isActive = ev.status === "recording" || ev.status === "monitoring";
  eventStatusBadge.className = `status-pill ${isActive ? "status-connecting" : "status-live"}`;
  eventStatusBadge.textContent = isActive ? ev.status : "Completed";

  eventDeleteBtn.disabled = isActive;

  eventMetaGrid.innerHTML = "";
  addMetaCard("First seen", formatDateTime(ev.start_time));
  addMetaCard("Last seen", formatDateTime(ev.end_time));
  addMetaCard("Total duration", formatDuration(ev.duration_seconds));
  addMetaCard("Saved video", ev.has_recording ? formatDuration(ev.recording_duration_seconds) : "Processing…");
  addMetaCard("Confidence", `${Math.round((Number(ev.max_confidence) || 0) * 100)}%`);

  if (ev.has_recording && ev.recording_url) {
    eventVideoStage.classList.remove("hidden");
    eventVideo.src = ev.recording_url;
    eventDownloadLink.classList.remove("hidden");
    eventDownloadLink.href = ev.recording_url;
    eventDownloadLink.download = `${ev.id}.mp4`;
  } else {
    eventVideoStage.classList.add("hidden");
    eventVideo.removeAttribute("src");
    eventVideo.load();
    eventDownloadLink.classList.add("hidden");
  }

  eventSnapshots.innerHTML = "";
  const snaps = ev.snapshots || [];
  if (snaps.length === 0) {
    const empty = document.createElement("p");
    empty.className = "player-note";
    empty.textContent = "No snapshots captured.";
    eventSnapshots.appendChild(empty);
  } else {
    for (const snap of snaps) {
      const link = document.createElement("a");
      link.className = "snapshot-card";
      link.href = snap.url;
      link.target = "_blank";
      link.rel = "noopener";

      const img = document.createElement("img");
      img.src = snap.url;
      img.alt = `${snap.kind} snapshot`;
      img.loading = "lazy";

      const cap = document.createElement("div");
      cap.className = "snapshot-caption";
      const kindLabel = snap.kind === "initial" ? "Initial" : "Periodic";
      cap.textContent = `${kindLabel} · ${formatDateTime(snap.timestamp)}`;

      link.appendChild(img);
      link.appendChild(cap);
      eventSnapshots.appendChild(link);
    }
  }
}

function closeEventDetail() {
  eventVideo.pause();
  eventVideo.removeAttribute("src");
  eventVideo.load();
  activeEvent = null;
  showOnly(eventsView);
  fetchEvents();
}

async function fetchStatus() {
  try {
    const resp = await fetch("/api/status", { cache: "no-store" });
    if (!resp.ok) return;
    const data = await resp.json();
    const det = data.detection || {};
    detectionEnabled = Boolean(det.enabled);
    isArmed = Boolean(det.armed);
    updateArmButton();

    if (det.detector_error) {
      detectorBanner.textContent = `Person detector error: ${det.detector_error}`;
      detectorBanner.classList.remove("hidden");
    } else if (detectionEnabled && !det.detector_name) {
      detectorBanner.textContent = "Loading person detection model (first run downloads ~11 MB)…";
      detectorBanner.classList.remove("hidden");
    } else {
      detectorBanner.classList.add("hidden");
    }

    renderStorageSummary(data.storage);
  } catch {
    // ignore status polling failures
  }
}

async function fetchCameras() {
  try {
    const resp = await fetch("/api/cameras", { cache: "no-store" });
    if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
    const data = await resp.json();

    cameras = data.cameras || [];
    const liveCount = cameras.filter((c) => c.ready).length;
    setServerStatus("status-live", `${liveCount} online`);

    if (activeTab === "live") {
      if (activeCamera) {
        const updated = cameras.find((c) => c.name === activeCamera.name);
        if (updated) {
          activeCamera = updated;
          updateMuteButton();
        } else {
          streamBadge.className = "status-pill status-error";
          streamBadge.textContent = "Offline";
          overlayText.textContent = "Camera stopped streaming.";
          playerOverlay.classList.remove("hidden");
        }
      } else {
        renderGrid();
      }
    }
  } catch {
    setServerStatus("status-error", "Server offline");
  }
}

async function fetchEvents() {
  try {
    const resp = await fetch("/api/events", { cache: "no-store" });
    if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
    const data = await resp.json();
    events = data.events || [];
    const deletableIds = new Set(events.filter((e) => !isEventActive(e)).map((e) => e.id));
    for (const id of Array.from(selectedEventIds)) {
      if (!deletableIds.has(id)) selectedEventIds.delete(id);
    }
    renderStorageSummary(data.storage);
    updateCameraFilterOptions(events);
    updateEventSelectionControls();

    if (activeEvent) {
      const updated = events.find((e) => e.id === activeEvent.id);
      if (updated && updated.status !== activeEvent.status) {
        openEventDetail(updated);
      }
    } else if (activeTab === "events") {
      renderEvents();
    }
  } catch {
    storageSummary.textContent = "Could not load events.";
  }
}

function setSettingsNote(text, kind = "") {
  settingsNote.className = kind ? `settings-note ${kind}` : "settings-note";
  settingsNote.textContent = text;
}

function populateConfigForm(cfg) {
  if (!cfg) return;
  const ntfy = (cfg.notifications && cfg.notifications.ntfy) || {};
  const email = (cfg.notifications && cfg.notifications.email) || {};
  const stor = cfg.storage || {};
  const det = cfg.detection || {};

  cfgNtfyEnabled.checked = Boolean(ntfy.enabled);
  cfgNtfyTopic.value = ntfy.topic_url || "";
  cfgNtfyToken.value = "";
  clearNtfyToken = false;
  if (ntfy.token_set) {
    cfgNtfyToken.placeholder = "Saved (leave blank to keep)";
    ntfyTokenHint.textContent = "A token is currently saved locally.";
    clearNtfyTokenBtn.classList.remove("hidden");
  } else {
    cfgNtfyToken.placeholder = "Optional Bearer token";
    ntfyTokenHint.textContent = "";
    clearNtfyTokenBtn.classList.add("hidden");
  }

  cfgEmailEnabled.checked = Boolean(email.enabled);
  cfgEmailHost.value = email.smtp_host || "smtp.gmail.com";
  cfgEmailPort.value = email.smtp_port ?? 587;
  cfgEmailUsername.value = email.username || "";
  cfgEmailPassword.value = "";
  clearEmailPassword = false;
  if (email.password_set) {
    cfgEmailPassword.placeholder = "Saved (leave blank to keep)";
    emailPasswordHint.textContent = "A password is currently saved locally.";
    clearEmailPasswordBtn.classList.remove("hidden");
  } else {
    cfgEmailPassword.placeholder = "Enter app password";
    emailPasswordHint.textContent = "";
    clearEmailPasswordBtn.classList.add("hidden");
  }
  cfgEmailFrom.value = email.from_addr || "";
  cfgEmailTo.value = email.to_addr || "";
  cfgEmailMaxAttachments.value = email.max_attachments ?? 10;

  cfgRetentionMode.value = stor.retention_mode || "size";
  cfgMaxStorageGb.value = stor.max_storage_gb ?? 5.0;
  cfgMaxAgeDays.value = stor.max_age_days ?? 7.0;
  cfgEventsDir.value = stor.events_dir || "events";

  cfgDetEnabled.checked = det.enabled !== false;
  cfgDetArmedStart.checked = det.armed_on_start !== false;
  cfgPublicUrl.value = cfg.public_url || "";
  cfgDetConfidence.value = det.confidence ?? 0.45;
  cfgDetConfirm.value = det.confirm_frames ?? 2;
  cfgDetAbsence.value = det.absence_timeout_seconds ?? 8;
  cfgDetPreroll.value = det.preroll_seconds ?? 2;
  cfgDetMaxRec.value = det.max_recording_seconds ?? 120;
  cfgDetPeriodic.value = det.periodic_snapshot_interval_seconds ?? 15;
  cfgDetBackend.value = det.backend || "onnx";
  cfgDetModelPath.value = det.model_path || "models/yolov8n.onnx";
  cfgDetModelUrl.value = det.model_url || "";
}

async function fetchConfig() {
  try {
    const resp = await fetch("/api/config", { cache: "no-store" });
    if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
    const data = await resp.json();
    populateConfigForm(data.config);
  } catch {
    setSettingsNote("Could not load settings from server.", "error");
  }
}

async function saveSettings(event) {
  event.preventDefault();
  settingsSaveBtn.disabled = true;
  setSettingsNote("Saving…");

  const payload = {
    public_url: cfgPublicUrl.value.trim(),
    detection: {
      enabled: cfgDetEnabled.checked,
      armed_on_start: cfgDetArmedStart.checked,
      backend: cfgDetBackend.value,
      model_path: cfgDetModelPath.value.trim(),
      model_url: cfgDetModelUrl.value.trim(),
      confidence: Number(cfgDetConfidence.value),
      confirm_frames: Number(cfgDetConfirm.value),
      absence_timeout_seconds: Number(cfgDetAbsence.value),
      preroll_seconds: Number(cfgDetPreroll.value),
      max_recording_seconds: Number(cfgDetMaxRec.value),
      periodic_snapshot_interval_seconds: Number(cfgDetPeriodic.value),
    },
    storage: {
      events_dir: cfgEventsDir.value.trim(),
      retention_mode: cfgRetentionMode.value,
      max_storage_gb: Number(cfgMaxStorageGb.value),
      max_age_days: Number(cfgMaxAgeDays.value),
    },
    notifications: {
      ntfy: {
        enabled: cfgNtfyEnabled.checked,
        topic_url: cfgNtfyTopic.value.trim(),
        token: cfgNtfyToken.value.trim(),
        clear_token: clearNtfyToken,
      },
      email: {
        enabled: cfgEmailEnabled.checked,
        smtp_host: cfgEmailHost.value.trim(),
        smtp_port: Number(cfgEmailPort.value),
        username: cfgEmailUsername.value.trim(),
        password: cfgEmailPassword.value.trim(),
        clear_password: clearEmailPassword,
        from_addr: cfgEmailFrom.value.trim(),
        to_addr: cfgEmailTo.value.trim(),
        max_attachments: Number(cfgEmailMaxAttachments.value),
      },
    },
  };

  try {
    const resp = await fetch("/api/config", {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    const data = await resp.json();
    if (!resp.ok) throw new Error(data.error || `HTTP ${resp.status}`);
    populateConfigForm(data.config);
    await fetchStatus();
    setSettingsNote(`Saved to ${data.config_path || "config.json"} and applied.`, "ok");
  } catch (err) {
    setSettingsNote(`Save failed: ${err.message}`, "error");
  } finally {
    settingsSaveBtn.disabled = false;
  }
}

async function sendTestAlertFromSettings() {
  settingsTestBtn.disabled = true;
  setSettingsNote("Sending test alert…");
  try {
    const resp = await fetch("/api/notifications/test", { method: "POST" });
    if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
    const data = await resp.json();
    const res = data.results || {};
    const hasErr = Object.values(res).some((v) => String(v).startsWith("error:"));
    setSettingsNote(
      `Test results — ntfy: ${res.ntfy || "n/a"}, email: ${res.email || "n/a"}`,
      hasErr ? "error" : "ok"
    );
  } catch {
    setSettingsNote("Failed to send test alert.", "error");
  } finally {
    settingsTestBtn.disabled = false;
  }
}

function schedulePolling() {
  if (pollTimer) clearInterval(pollTimer);
  const intervalMs = activeTab === "live" ? (activeCamera ? 10000 : 3000) : activeTab === "events" ? 5000 : 15000;
  pollTimer = setInterval(() => {
    fetchCameras();
    fetchStatus();
    if (activeTab === "events") {
      fetchEvents();
    }
  }, intervalMs);
}

function openPlayer(camera) {
  activeCamera = camera;
  showOnly(playerView);
  playerTitle.textContent = formatCameraLabel(camera.name);

  // Start muted so autoplay works reliably on iPhone Safari and Android Chrome.
  liveVideo.muted = true;
  updateMuteButton();
  player.start(camera);
  schedulePolling();
}

function closePlayer() {
  player.stop();
  activeCamera = null;
  showOnly(gridView);
  renderGrid();
  fetchCameras();
  schedulePolling();
}

async function toggleArmed() {
  if (!detectionEnabled) return;
  armBtn.disabled = true;
  try {
    const resp = await fetch("/api/armed", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ armed: !isArmed }),
    });
    if (resp.ok) {
      const data = await resp.json();
      isArmed = Boolean(data.armed);
      updateArmButton();
    }
  } finally {
    updateArmButton();
  }
}

async function sendTestAlert() {
  testAlertBtn.disabled = true;
  eventsNote.textContent = "Sending test alert…";
  try {
    const resp = await fetch("/api/notifications/test", { method: "POST" });
    if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
    const data = await resp.json();
    const res = data.results || {};
    eventsNote.textContent = `Test results — ntfy: ${res.ntfy || "n/a"}, email: ${res.email || "n/a"}`;
  } catch {
    eventsNote.textContent = "Failed to send test alert.";
  } finally {
    testAlertBtn.disabled = false;
  }
}

async function deleteActiveEvent() {
  if (!activeEvent) return;
  if (!window.confirm("Delete this event and its recording?")) return;
  eventDeleteBtn.disabled = true;
  try {
    const resp = await fetch(`/api/events/${encodeURIComponent(activeEvent.id)}`, {
      method: "DELETE",
    });
    if (resp.status === 204) {
      selectedEventIds.delete(activeEvent.id);
      closeEventDetail();
    } else {
      eventDeleteBtn.disabled = false;
    }
  } catch {
    eventDeleteBtn.disabled = false;
  }
}

async function deleteEventsIndividually(ids) {
  let deleted = 0;
  let skipped_active = 0;
  for (const id of ids) {
    const resp = await fetch(`/api/events/${encodeURIComponent(id)}`, { method: "DELETE" });
    if (resp.status === 204) {
      deleted += 1;
    } else if (resp.status === 409) {
      skipped_active += 1;
    } else if (resp.status !== 404) {
      throw new Error(`HTTP ${resp.status}`);
    }
  }
  return { deleted, skipped_active };
}

async function deleteSelectedEvents() {
  const ids = Array.from(selectedEventIds);
  if (ids.length === 0) return;
  const label = ids.length === 1 ? "1 selected event" : `${ids.length} selected events`;
  if (!window.confirm(`Are you sure you want to delete ${label} and their recordings?`)) return;

  deleteSelectedBtn.disabled = true;
  try {
    const resp = await fetch("/api/events/delete", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ event_ids: ids }),
    });
    let res;
    if (resp.status === 404) {
      res = await deleteEventsIndividually(ids);
    } else if (!resp.ok) {
      throw new Error(`HTTP ${resp.status}`);
    } else {
      res = await resp.json();
    }
    selectedEventIds.clear();
    const skippedMsg = res.skipped_active ? ` (${res.skipped_active} active skipped)` : "";
    eventsNote.textContent = `Deleted ${res.deleted || 0} event(s)${skippedMsg}.`;
    await fetchEvents();
  } catch (err) {
    eventsNote.textContent = `Failed to delete selected events (${err.message}).`;
  } finally {
    deleteSelectedBtn.disabled = false;
  }
}

async function deleteAllEvents() {
  const deletableIds = events.filter((e) => !isEventActive(e)).map((e) => e.id);
  const deletableCount = deletableIds.length;
  if (deletableCount === 0) return;
  const label = deletableCount === 1 ? "1 event" : `ALL ${deletableCount} events`;
  if (!window.confirm(`Are you sure you want to delete ${label} and their recordings? This cannot be undone.`)) {
    return;
  }

  deleteAllBtn.disabled = true;
  try {
    const resp = await fetch("/api/events", { method: "DELETE" });
    let res;
    if (resp.status === 404) {
      res = await deleteEventsIndividually(deletableIds);
    } else if (!resp.ok) {
      throw new Error(`HTTP ${resp.status}`);
    } else {
      res = await resp.json();
    }
    selectedEventIds.clear();
    const skippedMsg = res.skipped_active ? ` (${res.skipped_active} active skipped)` : "";
    eventsNote.textContent = `Deleted ${res.deleted || 0} event(s)${skippedMsg}.`;
    await fetchEvents();
  } catch (err) {
    eventsNote.textContent = `Failed to delete all events (${err.message}).`;
  } finally {
    updateEventSelectionControls();
  }
}

async function takeSnapshot() {
  if (!activeCamera) return;
  snapshotBtn.disabled = true;
  try {
    const resp = await fetch(`${activeCamera.snapshot_url}?t=${Date.now()}`, {
      cache: "no-store",
    });
    if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
    const blob = await resp.blob();
    const url = URL.createObjectURL(blob);
    const link = document.createElement("a");
    link.href = url;
    const stamp = new Date().toISOString().replace(/[:.]/g, "-");
    link.download = `${activeCamera.name}-${stamp}.jpg`;
    document.body.appendChild(link);
    link.click();
    link.remove();
    URL.revokeObjectURL(url);
    playerNote.textContent = "Snapshot saved.";
  } catch {
    playerNote.textContent = "Could not capture snapshot right now.";
  } finally {
    snapshotBtn.disabled = false;
  }
}

function toggleFullscreen() {
  if (document.fullscreenElement) {
    document.exitFullscreen().catch(() => {});
  } else if (liveVideo.requestFullscreen) {
    liveVideo.requestFullscreen().catch(() => {});
  } else if (liveVideo.webkitEnterFullscreen) {
    // iPhone Safari fullscreen fallback
    liveVideo.webkitEnterFullscreen();
  }
}

// Listeners
tabLive.addEventListener("click", () => switchTab("live"));
tabEvents.addEventListener("click", () => switchTab("events"));
tabSettings.addEventListener("click", () => switchTab("settings"));
armBtn.addEventListener("click", toggleArmed);
refreshBtn.addEventListener("click", () => {
  fetchCameras();
  fetchStatus();
  if (activeTab === "events") {
    fetchEvents();
  } else if (activeTab === "settings") {
    fetchConfig();
  } else {
    refreshCardThumbnails();
  }
});

settingsForm.addEventListener("submit", saveSettings);
settingsTestBtn.addEventListener("click", sendTestAlertFromSettings);
clearNtfyTokenBtn.addEventListener("click", () => {
  clearNtfyToken = true;
  cfgNtfyToken.value = "";
  cfgNtfyToken.placeholder = "Will be cleared on Save";
  ntfyTokenHint.textContent = "Click Save Settings to remove the saved token.";
});
clearEmailPasswordBtn.addEventListener("click", () => {
  clearEmailPassword = true;
  cfgEmailPassword.value = "";
  cfgEmailPassword.placeholder = "Will be cleared on Save";
  emailPasswordHint.textContent = "Click Save Settings to remove the saved password.";
});

backBtn.addEventListener("click", closePlayer);
muteBtn.addEventListener("click", () => {
  liveVideo.muted = !liveVideo.muted;
  if (!liveVideo.muted) {
    liveVideo.play().catch(() => {});
  }
  updateMuteButton();
});
reconnectBtn.addEventListener("click", () => {
  if (activeCamera) {
    player.start(activeCamera);
  }
});
snapshotBtn.addEventListener("click", takeSnapshot);
fullscreenBtn.addEventListener("click", toggleFullscreen);

eventCameraFilter.addEventListener("change", renderEvents);
deleteSelectedBtn.addEventListener("click", deleteSelectedEvents);
deleteAllBtn.addEventListener("click", deleteAllEvents);
testAlertBtn.addEventListener("click", sendTestAlert);
eventBackBtn.addEventListener("click", closeEventDetail);
eventDeleteBtn.addEventListener("click", deleteActiveEvent);

window.addEventListener("pagehide", () => {
  player.stop();
});

// Boot
fetchStatus();
fetchCameras();
if (window.location.hash === "#events") {
  switchTab("events", false);
} else if (window.location.hash === "#settings") {
  switchTab("settings", false);
} else {
  switchTab("live", false);
}
setInterval(refreshCardThumbnails, 4000);
