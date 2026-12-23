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

const serverStatusEl = document.getElementById("server-status");
const refreshBtn = document.getElementById("refresh-btn");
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

let cameras = [];
let activeCamera = null;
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
  return name
    .replace(/[-_]+/g, " ")
    .replace(/\b\w/g, (ch) => ch.toUpperCase());
}

function setServerStatus(kind, text) {
  serverStatusEl.className = `status-pill ${kind}`;
  serverStatusEl.textContent = text;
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
  if (gridView.classList.contains("hidden")) return;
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

async function fetchCameras() {
  try {
    const resp = await fetch("/api/cameras", { cache: "no-store" });
    if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
    const data = await resp.json();

    cameras = data.cameras || [];
    const liveCount = cameras.filter((c) => c.ready).length;
    setServerStatus("status-live", `${liveCount} online`);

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
  } catch {
    setServerStatus("status-error", "Server offline");
  }
}

function schedulePolling() {
  if (pollTimer) clearInterval(pollTimer);
  const intervalMs = activeCamera ? 10000 : 3000;
  pollTimer = setInterval(fetchCameras, intervalMs);
}

function openPlayer(camera) {
  activeCamera = camera;
  gridView.classList.add("hidden");
  playerView.classList.remove("hidden");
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
  playerView.classList.add("hidden");
  gridView.classList.remove("hidden");
  renderGrid();
  fetchCameras();
  schedulePolling();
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

backBtn.addEventListener("click", closePlayer);
refreshBtn.addEventListener("click", () => {
  fetchCameras();
  refreshCardThumbnails();
});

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

window.addEventListener("pagehide", () => {
  player.stop();
});

// Boot
fetchCameras();
schedulePolling();
setInterval(refreshCardThumbnails, 4000);
