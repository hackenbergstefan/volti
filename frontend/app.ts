/**
 * Tablet UI controller for volti.
 *
 * Manages the MusicXML score library, cached score rendering,
 * measure marker placement below both staves, and live microphone streaming
 * over WebSocket. User-facing text intentionally stays in German.
 */

interface ScoreSummary {
  id: string;
  title: string;
  composer: string;
  filename: string;
  has_preview: boolean;
  has_rendering: boolean;
}

interface RenderedScore {
  pages: string[];
  measure_labels: string[];
}

interface LiveSession {
  ctx?: AudioContext;
  stream?: MediaStream;
  ws?: WebSocket;
  node?: AudioWorkletNode;
  source?: MediaStreamAudioSourceNode;
}

type LiveMessage =
  | { ready: true; hop: number; measure?: number }
  | { error: string }
  | { measure: number; bpm: number | null };

interface FullscreenElement extends HTMLElement {
  webkitRequestFullscreen?: () => Promise<void> | void;
}

interface FullscreenDocument extends Document {
  webkitFullscreenElement?: Element | null;
  webkitExitFullscreen?: () => Promise<void> | void;
}

const MAX_SCORE_BYTES = 8 * 1024 * 1024;
const MIN_ZOOM = 0.5;
const MAX_ZOOM = 1.8;
const SCROLL_MIN_DURATION_MS = 600;
const SCROLL_MAX_DURATION_MS = 1800;
const SCROLL_MS_PER_PIXEL = 5;

/** Look up a required DOM element by ID so downstream code stays non-null. */
function getElement<T extends HTMLElement>(id: string): T {
  const element = document.getElementById(id);
  if (!element) {
    throw new Error(`Missing required DOM element: #${id}`);
  }
  return element as T;
}

function errorMessage(err: unknown): string {
  return err instanceof Error ? err.message : String(err);
}

const libraryView = getElement<HTMLElement>("library");
const readerView = getElement<HTMLElement>("reader");
const searchInput = getElement<HTMLInputElement>("search");
const uploadButton = getElement<HTMLButtonElement>("upload");
const fileInput = getElement<HTMLInputElement>("file");
const libraryStatus = getElement<HTMLElement>("library-status");
const scoresList = getElement<HTMLTableSectionElement>("score-rows");
const toolbarEl = getElement<HTMLElement>("toolbar");
const backButton = getElement<HTMLButtonElement>("back");
const titleEl = getElement<HTMLElement>("title");
const smallerButton = getElement<HTMLButtonElement>("smaller");
const largerButton = getElement<HTMLButtonElement>("larger");
const zoomOutput = getElement<HTMLOutputElement>("zoom");
const bpmEl = getElement<HTMLElement>("bpm");
const pickMeasureButton = getElement<HTMLButtonElement>("pick-measure");
const listenButton = getElement<HTMLButtonElement>("listen");
const statusEl = getElement<HTMLElement>("status");
const paperEl = getElement<HTMLElement>("paper");
const notationEl = getElement<HTMLElement>("notation");
const markerEl = getElement<HTMLElement>("marker");

let scores: ScoreSummary[] = [];
let renderedPages: HTMLDivElement[] = [];
let measureLabels: string[] = [];
let selected: ScoreSummary | null = null;
let live: LiveSession | null = null;
let current: number | null = null;
let groups = new Map<number, SVGGraphicsElement[]>();
let pickingMeasure = false;
let statusBeforePicking = "";
/** Monotonic token used to discard stale async score loads after navigation. */
let viewGeneration = 0;
let renderGeneration = 0;
let scrollAnimationId: number | null = null;
let scrollTargetY: number | null = null;
let detectedSampleRate: number | null = null;

// Migrate persisted zoom from the legacy "scrolly.zoom" key when present.
const storedZoom = localStorage.getItem("volti.zoom") ?? localStorage.getItem("scrolly.zoom");
let zoom = Math.max(MIN_ZOOM, Math.min(MAX_ZOOM, Number(storedZoom) || 1));

/** Perform a fetch request and surface FastAPI JSON error details if it fails. */
async function request(url: string, options?: RequestInit): Promise<Response> {
  const res = options ? await fetch(url, options) : await fetch(url);
  if (!res.ok) {
    let message = res.statusText;
    if (res.headers.get("content-type")?.includes("application/json")) {
      const body = (await res.json()) as { detail?: string };
      if (body.detail) message = body.detail;
    }
    throw new Error(message || `HTTP ${res.status}`);
  }
  return res;
}

/** Filter and render the library list against the current search query. */
function filter(): void {
  const query = searchInput.value.toLocaleLowerCase().trim();
  const matches = scores.filter(score =>
    [score.title, score.composer, score.filename].some(field =>
      field.toLocaleLowerCase().includes(query),
    ),
  );
  scoresList.replaceChildren(
    ...matches.map(score => {
      const row = document.createElement("tr");
      const previewCell = document.createElement("td");
      const composerCell = document.createElement("td");
      const titleCell = document.createElement("td");
      const actionsCell = document.createElement("td");
      if (score.has_preview) {
        const preview = document.createElement("img");
        preview.className = "score-preview";
        preview.src = `/api/scores/${encodeURIComponent(score.id)}/preview`;
        preview.alt = `Erster Takt: ${score.title}`;
        previewCell.append(preview);
      } else {
        previewCell.textContent = "Vorschau fehlt";
        previewCell.className = "preview-pending";
      }
      composerCell.textContent = score.composer || "Unbekannt";
      const title = document.createElement("button");
      title.className = "score-title";
      title.textContent = score.title;
      title.disabled = !score.has_rendering;
      title.title = score.has_rendering ? "" : "Das Notenbild ist noch nicht verfügbar.";
      title.onclick = () => {
        void openScore(score);
      };
      titleCell.append(title);
      if (score.id !== "bach-bwv846") {
        const deleteButton = document.createElement("button");
        deleteButton.className = "delete-score";
        deleteButton.textContent = "Löschen";
        deleteButton.setAttribute("aria-label", `Partitur löschen: ${score.title}`);
        deleteButton.onclick = async () => {
          if (!window.confirm(`Möchtest du „${score.title}“ wirklich löschen?`)) return;
          deleteButton.disabled = true;
          try {
            await request(`/api/scores/${score.id}`, { method: "DELETE" });
            await loadLibrary();
          } catch (err) {
            libraryStatus.textContent = `Partitur konnte nicht gelöscht werden: ${errorMessage(err)}`;
            deleteButton.disabled = false;
          }
        };
        actionsCell.append(deleteButton);
      }
      row.append(previewCell, composerCell, titleCell, actionsCell);
      return row;
    }),
  );
  libraryStatus.textContent =
    scores.length === 0
      ? "Noch keine Partituren. Lade dein erstes Stück hoch."
      : matches.length === 0
        ? "Keine passenden Partituren."
        : `${matches.length} von ${scores.length} Partituren`;
}

/** Fetch all persisted scores from the backend and refresh the list. */
async function loadLibrary(): Promise<void> {
  scores = (await (await request("/api/scores")).json()) as ScoreSummary[];
  filter();
}

searchInput.oninput = filter;
uploadButton.onclick = () => fileInput.click();
fileInput.onchange = async () => {
  const file = fileInput.files?.[0];
  if (!file) return;
  uploadButton.disabled = true;
  try {
    if (file.size > MAX_SCORE_BYTES) {
      throw new Error("Maximale Dateigröße: 8 MiB.");
    }
    libraryStatus.textContent = "Partitur wird auf dem Server gerendert …";
    await request(`/api/scores?filename=${encodeURIComponent(file.name)}`, {
      method: "POST",
      body: file,
    });
    searchInput.value = "";
    await loadLibrary();
  } catch (err) {
    libraryStatus.textContent = errorMessage(err);
  } finally {
    fileInput.value = "";
    uploadButton.disabled = false;
  }
};

/** Cancel any active automatic scroll glide. */
function cancelScroll(): void {
  if (scrollAnimationId !== null) {
    cancelAnimationFrame(scrollAnimationId);
    scrollAnimationId = null;
  }
  scrollTargetY = null;
}

/**
 * Glide the page smoothly to ``targetY`` over a calm, distance-scaled duration.
 * Uses cubic ease-in-out and respects ``prefers-reduced-motion``.
 */
function scrollToSlowly(targetY: number, immediate = false): void {
  const maxScrollY = Math.max(0, document.documentElement.scrollHeight - innerHeight);
  const clampedTarget = Math.max(0, Math.min(maxScrollY, targetY));
  const startY = window.scrollY;
  const distance = clampedTarget - startY;

  if (Math.abs(distance) < 4) return;
  if (immediate || matchMedia("(prefers-reduced-motion: reduce)").matches) {
    cancelScroll();
    window.scrollTo(0, clampedTarget);
    return;
  }
  // Keep an ongoing glide uninterrupted when subsequent measures resolve to the same system.
  if (
    scrollAnimationId !== null &&
    scrollTargetY !== null &&
    Math.abs(clampedTarget - scrollTargetY) < 8
  ) {
    return;
  }

  cancelScroll();
  scrollTargetY = clampedTarget;
  const duration = Math.min(
    SCROLL_MAX_DURATION_MS,
    Math.max(SCROLL_MIN_DURATION_MS, Math.abs(distance) * SCROLL_MS_PER_PIXEL),
  );
  const startTime = performance.now();

  const step = (now: number): void => {
    const progress = Math.min(1, (now - startTime) / duration);
    const eased =
      progress < 0.5
        ? 4 * progress * progress * progress
        : 1 - Math.pow(-2 * progress + 2, 3) / 2;
    window.scrollTo(0, startY + distance * eased);
    if (progress < 1) {
      scrollAnimationId = requestAnimationFrame(step);
    } else {
      scrollAnimationId = null;
      scrollTargetY = null;
    }
  };
  scrollAnimationId = requestAnimationFrame(step);
}

// Stop automatic scrolling immediately if the pianist scrolls manually.
addEventListener("wheel", cancelScroll, { passive: true });
addEventListener("touchstart", cancelScroll, { passive: true });

/** Request fullscreen mode when the browser supports it. */
function enterFullscreen(): Promise<boolean> {
  const doc = document as FullscreenDocument;
  if (doc.fullscreenElement || doc.webkitFullscreenElement) {
    return Promise.resolve(true);
  }
  const root = document.documentElement as FullscreenElement;
  const requestFs = root.requestFullscreen ?? root.webkitRequestFullscreen;
  if (!requestFs) {
    return Promise.resolve(false);
  }
  try {
    const result = requestFs.call(root);
    if (result && typeof result.then === "function") {
      return result.then(
        () => true,
        () => false,
      );
    }
    return Promise.resolve(Boolean(doc.fullscreenElement || doc.webkitFullscreenElement));
  } catch {
    return Promise.resolve(false);
  }
}

function leaveFullscreen(): void {
  const doc = document as FullscreenDocument;
  if (!doc.fullscreenElement && !doc.webkitFullscreenElement) return;
  const exitFs = doc.exitFullscreen ?? doc.webkitExitFullscreen;
  if (!exitFs) return;
  try {
    const result = exitFs.call(doc);
    if (result && typeof result.then === "function") result.catch(() => {});
  } catch {
    // Fullscreen may no longer be available if the browser or user exited it.
  }
}

/** Return the printed measure label for a 0-based measure index. */
function measureLabel(index: number): string {
  return measureLabels[index] ?? String(index + 1);
}

/** Toggle interactive measure selection mode ("Takt wählen"). */
function setPickingMeasure(active: boolean, restoreStatus = false): void {
  if (pickingMeasure === active) return;
  pickingMeasure = active;
  pickMeasureButton.setAttribute("aria-pressed", String(active));
  paperEl.classList.toggle("picking", active);
  if (active) {
    statusBeforePicking = statusEl.textContent ?? "";
    statusEl.textContent = "Tippe auf einen beliebigen Takt, um den Cursor dorthin zu setzen.";
  } else if (restoreStatus && statusBeforePicking) {
    statusEl.textContent = statusBeforePicking;
  }
}

/**
 * Resolve a click/tap coordinate inside the rendered score to a 0-based measure
 * index, covering both direct SVG hits and whitespace between grand staves.
 */
function findMeasureAtPoint(
  target: EventTarget | null,
  clientX: number,
  clientY: number,
): number | null {
  if (groups.size === 0) return null;
  if (target instanceof Element) {
    const direct = target.closest("[data-measure-index]");
    if (direct) {
      const index = Number(direct.getAttribute("data-measure-index"));
      if (groups.has(index)) return index;
    }
  }

  let bestIndex: number | null = null;
  let bestDistance = Infinity;
  for (const [index, nodes] of groups) {
    const boxes = nodes.map(node => node.getBoundingClientRect());
    const left = Math.min(...boxes.map(box => box.left));
    const right = Math.max(...boxes.map(box => box.right));
    const top = Math.min(...boxes.map(box => box.top));
    const bottom = Math.max(...boxes.map(box => box.bottom));

    if (clientX >= left && clientX <= right && clientY >= top - 12 && clientY <= bottom + 12) {
      return index;
    }
    // Fall back to the closest measure on the same vertical system within a small tap margin.
    if (clientY >= top - 24 && clientY <= bottom + 24) {
      const dx = clientX < left ? left - clientX : clientX > right ? clientX - right : 0;
      if (dx < bestDistance) {
        bestDistance = dx;
        bestIndex = index;
      }
    }
  }
  return bestDistance <= 40 ? bestIndex : null;
}

/** Place the cursor on ``index`` and synchronize an active live tracking session. */
function selectMeasure(index: number): void {
  setPickingMeasure(false);
  cancelScroll();
  current = index;
  placeMarker(false);
  const label = measureLabel(index);
  if (live?.ws && live.ws.readyState === WebSocket.OPEN) {
    bpmEl.textContent = "—";
    live.ws.send(JSON.stringify({ seek: index }));
    statusEl.textContent = `Mikrofon aktiv · Ab Takt ${label} mitlesen.`;
  } else {
    statusEl.textContent = `Cursor auf Takt ${label} gesetzt. Zum Mitlesen auf „Mithören“ tippen.`;
  }
}

/**
 * Position the green marker bar below the active measure across both staves.
 * Optionally glides the active staff line to the vertical center of the display.
 */
function placeMarker(scroll: boolean, immediateScroll = false): void {
  if (current === null) {
    markerEl.hidden = true;
    return;
  }
  const nodes = groups.get(current);
  if (!nodes?.length) {
    throw new Error("Der erkannte Takt fehlt in der Notenansicht.");
  }
  const boxes = nodes.map(node => node.getBoundingClientRect());
  const left = Math.min(...boxes.map(box => box.left));
  const right = Math.max(...boxes.map(box => box.right));
  const systemTop = Math.min(...boxes.map(box => box.top));
  const bottom = Math.max(...boxes.map(box => box.bottom));
  const paper = paperEl.getBoundingClientRect();
  Object.assign(markerEl.style, {
    left: `${left - paper.left}px`,
    width: `${right - left}px`,
    top: `${bottom - paper.top + 3}px`,
  });
  markerEl.hidden = false;

  if (scroll) {
    const toolbarBottom = toolbarEl.getBoundingClientRect().bottom;
    const viewportCenter = toolbarBottom + Math.max(1, innerHeight - toolbarBottom) / 2;
    const docSystemCenter = window.scrollY + (systemTop + bottom) / 2;
    scrollToSlowly(docSystemCenter - viewportCenter, immediateScroll);
  }
}

/** Load the cached or newly reflowed SVG pages at the current zoom level. */
async function render(): Promise<boolean> {
  if (!selected) return false;
  const generation = ++renderGeneration;
  const score = selected;
  const requestedZoom = Math.round(zoom * 100);
  const previousStatus = statusEl.textContent ?? "";
  const loadingStatus = `Noten werden bei ${requestedZoom} % neu umbrochen …`;
  statusEl.textContent = loadingStatus;
  zoomOutput.value = `${Math.round(100 * zoom)} %`;
  smallerButton.disabled = zoom <= MIN_ZOOM;
  largerButton.disabled = zoom >= MAX_ZOOM;
  try {
    const rendered = (await (
      await request(
        `/api/scores/${encodeURIComponent(score.id)}/rendered?zoom=${requestedZoom}`,
      )
    ).json()) as RenderedScore;
    if (generation !== renderGeneration || selected !== score) return false;
    displayRenderedScore(rendered);
    placeMarker(true, true);
    if (statusEl.textContent === loadingStatus) statusEl.textContent = previousStatus;
    return true;
  } catch (err) {
    if (generation === renderGeneration) {
      statusEl.textContent = `Noten konnten nicht neu umbrochen werden: ${errorMessage(err)}`;
    }
    return false;
  }
}

pickMeasureButton.onclick = () => {
  if (groups.size === 0) return;
  setPickingMeasure(!pickingMeasure, true);
};

paperEl.addEventListener("click", event => {
  if (!pickingMeasure) return;
  const index = findMeasureAtPoint(event.target, event.clientX, event.clientY);
  if (index !== null) {
    selectMeasure(index);
  }
});

addEventListener("keydown", event => {
  if (event.key === "Escape" && pickingMeasure) {
    setPickingMeasure(false, true);
  }
});

for (const eventName of ["fullscreenchange", "webkitfullscreenchange"] as const) {
  document.addEventListener(eventName, () => {
    if (renderedPages.length > 0 && current !== null) placeMarker(false);
  });
}

for (const [button, delta] of [
  [smallerButton, -0.1],
  [largerButton, 0.1],
] as const) {
  button.onclick = () => {
    zoom = Math.max(MIN_ZOOM, Math.min(MAX_ZOOM, Math.round((zoom + delta) * 10) / 10));
    localStorage.setItem("volti.zoom", String(zoom));
    void render();
  };
}

// Reposition the measure marker after viewport changes (e.g. tablet rotation).
let viewportWidth = innerWidth;
let resizeTimer: number | undefined;
addEventListener("resize", () => {
  if (viewportWidth === innerWidth) return;
  viewportWidth = innerWidth;
  clearTimeout(resizeTimer);
  resizeTimer = window.setTimeout(() => {
    if (renderedPages.length > 0 && current !== null) placeMarker(false);
  }, 150);
});

/** Detect the browser's default AudioContext sample rate once for background score warmup. */
function detectSampleRate(): number | null {
  if (detectedSampleRate !== null) return detectedSampleRate;
  if (typeof AudioContext === "undefined") return null;
  try {
    const ctx = new AudioContext();
    detectedSampleRate = ctx.sampleRate;
    ctx.close().catch(() => {});
    return detectedSampleRate;
  } catch {
    return null;
  }
}

/** Ask the server to precompute and cache tracking features while the user views the score. */
function prewarmScore(scoreId: string): void {
  const rate = detectSampleRate();
  if (rate === null) return;
  fetch(`/api/scores/${scoreId}/prepare?rate=${rate}`, { method: "POST" }).catch(() => {});
}

function displayRenderedScore(rendered: RenderedScore): void {
  if (rendered.pages.length === 0 || rendered.measure_labels.length === 0) {
    throw new Error("Das gespeicherte Notenbild ist unvollständig.");
  }
  const pages: HTMLDivElement[] = [];
  const measures = new Map<number, SVGGraphicsElement[]>();
  for (const [pageIndex, pageMarkup] of rendered.pages.entries()) {
    const pageDocument = new DOMParser().parseFromString(pageMarkup, "image/svg+xml");
    const pageSvg = pageDocument.documentElement;
    if (
      pageDocument.querySelector("parsererror") ||
      pageSvg.localName !== "svg" ||
      pageSvg.namespaceURI !== "http://www.w3.org/2000/svg"
    ) {
      throw new Error("Eine gerenderte Notenseite ist ungültig.");
    }
    const wrapper = document.createElement("div");
    wrapper.className = "score-page";
    const svg = document.importNode(pageSvg, true);
    if (!(svg instanceof SVGSVGElement)) {
      throw new Error("Eine gerenderte Notenseite ist ungültig.");
    }
    svg.setAttribute("role", "img");
    svg.setAttribute("aria-label", `Notenseite ${pageIndex + 1}`);
    for (const measure of svg.querySelectorAll<SVGGraphicsElement>("[data-measure-index]")) {
      const index = Number(measure.getAttribute("data-measure-index"));
      if (!Number.isInteger(index) || index < 0 || index >= rendered.measure_labels.length) {
        throw new Error("Das gespeicherte Notenbild enthält eine ungültige Taktposition.");
      }
      const nodes = measures.get(index) ?? [];
      nodes.push(measure);
      measures.set(index, nodes);
    }
    wrapper.append(svg);
    pages.push(wrapper);
  }
  if (
    measures.size !== rendered.measure_labels.length ||
    rendered.measure_labels.some((_, index) => !measures.has(index))
  ) {
    throw new Error("Das gespeicherte Notenbild enthält nicht alle Takte.");
  }
  notationEl.replaceChildren(...pages);
  renderedPages = pages;
  measureLabels = rendered.measure_labels;
  groups = measures;
}

/** Load a server-rendered score in the reader view. */
async function openScore(score: ScoreSummary): Promise<void> {
  void enterFullscreen();
  const generation = ++viewGeneration;
  setPickingMeasure(false);
  selected = score;
  libraryView.hidden = true;
  readerView.hidden = false;
  titleEl.textContent = score.title;
  statusEl.textContent = "Notenbild wird geladen …";
  pickMeasureButton.disabled = true;
  listenButton.disabled = true;
  prewarmScore(score.id);
  try {
    if (!(await render())) return;
    if (generation !== viewGeneration) return;
    pickMeasureButton.disabled = false;
    listenButton.disabled = false;
    statusEl.textContent = "Bereit. Zum Mitlesen am Stückanfang beginnen oder einen Takt wählen.";
    cancelScroll();
    window.scrollTo(0, 0);
  } catch (err) {
    if (generation === viewGeneration) {
      statusEl.textContent = `Partitur nicht lesbar: ${errorMessage(err)}`;
    }
  }
}

/** Tear down microphone capture and WebSocket streaming, resetting reader state. */
function stop(message = "Angehalten."): void {
  cancelScroll();
  setPickingMeasure(false);
  const session = live;
  live = null;
  if (session) {
    session.node?.port.close();
    session.stream?.getTracks().forEach(track => track.stop());
    session.ws?.close();
    if (session.ctx && session.ctx.state !== "closed") {
      session.ctx.close().catch(console.error);
    }
  }
  current = null;
  markerEl.hidden = true;
  bpmEl.textContent = "—";
  listenButton.textContent = "Mithören";
  statusEl.textContent = message;
}

backButton.onclick = () => {
  leaveFullscreen();
  ++viewGeneration;
  ++renderGeneration;
  stop();
  renderedPages = [];
  measureLabels = [];
  selected = null;
  groups.clear();
  pickMeasureButton.disabled = true;
  notationEl.replaceChildren();
  readerView.hidden = true;
  libraryView.hidden = false;
};

addEventListener("pagehide", () => stop());

listenButton.onclick = async () => {
  if (live) {
    stop();
    return;
  }
  if (!selected) return;

  const session: LiveSession = {};
  live = session;
  listenButton.textContent = "Stopp";
  try {
    if (!navigator.mediaDevices?.getUserMedia) {
      throw new Error("Mikrofonzugriff benötigt HTTPS oder localhost.");
    }
    statusEl.textContent = "Mikrofon bitte freigeben …";
    session.ctx = new AudioContext();
    await session.ctx.resume();
    if (live !== session) return;

    // Disable browser voice processing so acoustic piano overtones stay intact.
    const stream = await navigator.mediaDevices.getUserMedia({
      audio: {
        channelCount: 1,
        echoCancellation: false,
        noiseSuppression: false,
        autoGainControl: false,
      },
    });
    if (live !== session) {
      stream.getTracks().forEach(track => track.stop());
      return;
    }
    session.stream = stream;
    const audioTrack = stream.getAudioTracks()[0];
    if (audioTrack) {
      audioTrack.onended = () => {
        if (live === session) stop("Mikrofon getrennt.");
      };
    }

    await session.ctx.audioWorklet.addModule("/dist/microphone.js");
    if (live !== session) return;

    const startMeasure = current ?? 0;
    const url = new URL(
      `/ws/live/${selected.id}?rate=${session.ctx.sampleRate}&start=${startMeasure}`,
      location.href,
    );
    url.protocol = location.protocol === "https:" ? "wss:" : "ws:";
    const ws = new WebSocket(url);
    session.ws = ws;
    statusEl.textContent = "Partitur wird für das Tracking vorbereitet …";

    ws.onerror = () => {
      if (live === session) {
        stop("Live-Verbindung fehlgeschlagen. WebSocket-Weiterleitung (/ws/) prüfen.");
      }
    };
    ws.onclose = () => {
      if (live === session) stop("Live-Verbindung unterbrochen.");
    };
    ws.onmessage = ({ data }: MessageEvent<string>) => {
      if (live !== session || !session.ctx) return;
      try {
        const msg = JSON.parse(data) as LiveMessage;
        if ("error" in msg) {
          throw new Error(msg.error);
        }
        if ("ready" in msg) {
          const ctx = session.ctx;
          const node = new AudioWorkletNode(ctx, "piano-frames", {
            processorOptions: { hop: msg.hop },
          });
          session.node = node;
          node.port.onmessage = ({ data: frame }: MessageEvent<ArrayBuffer>) => {
            if (live !== session || ws.readyState !== WebSocket.OPEN) return;
            // Abort rather than letting delayed audio frames pile up in the socket buffer.
            if (ws.bufferedAmount > ctx.sampleRate * 4) {
              stop("Die Verbindung ist für Live-Audio zu langsam.");
              return;
            }
            ws.send(frame);
          };
          const source = ctx.createMediaStreamSource(stream);
          session.source = source;
          source.connect(node);
          // Connecting to destination keeps the worklet active; PianoFrames outputs silence.
          node.connect(ctx.destination);
          if (msg.measure !== undefined) {
            current = msg.measure;
            placeMarker(true);
          }
          const activeMeasure = current ?? startMeasure;
          statusEl.textContent =
            activeMeasure > 0
              ? `Mikrofon aktiv · Spiele ab Takt ${measureLabel(activeMeasure)}.`
              : "Mikrofon aktiv · Spiele ab dem ersten Takt.";
        } else {
          bpmEl.textContent = msg.bpm === null ? "—" : String(msg.bpm);
          if (current !== msg.measure) {
            current = msg.measure;
            placeMarker(true);
          }
        }
      } catch (err) {
        stop(errorMessage(err));
      }
    };
  } catch (err) {
    if (live === session) {
      stop(`Mikrofon: ${errorMessage(err)}`);
    }
  }
};

loadLibrary().catch(err => {
  libraryStatus.textContent = `Bibliothek nicht erreichbar: ${errorMessage(err)}`;
});
