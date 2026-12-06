/**
 * Tablet UI controller for volti.
 *
 * Manages the MusicXML score library, OpenSheetMusicDisplay rendering,
 * measure marker placement below both staves, and live microphone streaming
 * over WebSocket. User-facing text intentionally stays in German.
 */

interface ScoreSummary {
  id: string;
  title: string;
  composer: string;
  filename: string;
}

interface LiveSession {
  ctx?: AudioContext;
  stream?: MediaStream;
  ws?: WebSocket;
  node?: AudioWorkletNode;
  source?: MediaStreamAudioSourceNode;
}

type LiveMessage =
  | { ready: true; hop: number }
  | { error: string }
  | { measure: number; bpm: number | null };

const MAX_SCORE_BYTES = 8 * 1024 * 1024;
const MIN_ZOOM = 0.5;
const MAX_ZOOM = 1.8;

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
const scoresList = getElement<HTMLUListElement>("scores");
const toolbarEl = getElement<HTMLElement>("toolbar");
const backButton = getElement<HTMLButtonElement>("back");
const titleEl = getElement<HTMLElement>("title");
const smallerButton = getElement<HTMLButtonElement>("smaller");
const largerButton = getElement<HTMLButtonElement>("larger");
const zoomOutput = getElement<HTMLOutputElement>("zoom");
const bpmEl = getElement<HTMLElement>("bpm");
const listenButton = getElement<HTMLButtonElement>("listen");
const statusEl = getElement<HTMLElement>("status");
const paperEl = getElement<HTMLElement>("paper");
const notationEl = getElement<HTMLElement>("notation");
const markerEl = getElement<HTMLElement>("marker");

let scores: ScoreSummary[] = [];
let renderer: OsmdInstance | null = null;
let selected: ScoreSummary | null = null;
let live: LiveSession | null = null;
let current: number | null = null;
let groups = new Map<string, Element[]>();
/** Monotonic token used to discard stale async score loads after navigation. */
let viewGeneration = 0;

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
      const li = document.createElement("li");
      const card = document.createElement("button");
      const name = document.createElement("strong");
      const detail = document.createElement("span");
      name.textContent = score.title;
      detail.textContent = [score.composer, score.filename].filter(Boolean).join(" · ");
      card.className = "card";
      card.append(name, detail);
      card.onclick = () => {
        void openScore(score);
      };
      li.append(card);
      return li;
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

/**
 * Position the green marker bar below the active measure across both staves.
 * Optionally scrolls the viewport when the measure approaches the top or bottom.
 */
function placeMarker(scroll: boolean): void {
  if (!renderer || current === null) {
    markerEl.hidden = true;
    return;
  }
  const measure = renderer.GraphicSheet.MeasureList[current]?.find(
    (entry): entry is OsmdGraphicMeasure => Boolean(entry),
  );
  const nodes = measure ? groups.get(String(measure.MeasureNumber)) : undefined;
  if (!nodes?.length) {
    throw new Error("Der erkannte Takt fehlt in der Notenansicht.");
  }
  const boxes = nodes.map(node => node.getBoundingClientRect());
  const left = Math.min(...boxes.map(box => box.left));
  const right = Math.max(...boxes.map(box => box.right));
  // Measure against the enclosing .staffline so the bar clears slurs, dynamics, and pedal marks.
  const bottom = Math.max(
    ...nodes.map(node => (node.closest(".staffline") ?? node).getBoundingClientRect().bottom),
  );
  const paper = paperEl.getBoundingClientRect();
  Object.assign(markerEl.style, {
    left: `${left - paper.left}px`,
    width: `${right - left}px`,
    top: `${bottom - paper.top + 3}px`,
  });
  markerEl.hidden = false;

  const top = Math.min(...boxes.map(box => box.top));
  const toolbarBottom = toolbarEl.getBoundingClientRect().bottom;
  if (scroll && (top < toolbarBottom || bottom + 15 > innerHeight * 0.88)) {
    window.scrollBy({
      top: top - toolbarBottom - 20,
      behavior: matchMedia("(prefers-reduced-motion: reduce)").matches ? "instant" : "smooth",
    });
  }
}

/** Re-render OSMD at the current zoom level and rebuild the SVG measure index. */
function render(): void {
  if (!renderer) return;
  renderer.Zoom = zoom;
  renderer.render();
  // Group all staff SVG nodes that share the same VexFlow measure ID.
  groups = new Map();
  for (const node of notationEl.querySelectorAll("g.vf-measure")) {
    const existing = groups.get(node.id);
    if (existing) {
      existing.push(node);
    } else {
      groups.set(node.id, [node]);
    }
  }
  zoomOutput.value = `${Math.round(100 * zoom)} %`;
  smallerButton.disabled = zoom <= MIN_ZOOM;
  largerButton.disabled = zoom >= MAX_ZOOM;
  placeMarker(true);
}

for (const [button, delta] of [
  [smallerButton, -0.1],
  [largerButton, 0.1],
] as const) {
  button.onclick = () => {
    zoom = Math.max(MIN_ZOOM, Math.min(MAX_ZOOM, Math.round((zoom + delta) * 10) / 10));
    localStorage.setItem("volti.zoom", String(zoom));
    render();
  };
}

// Re-layout notation after horizontal viewport changes (e.g. tablet rotation).
let viewportWidth = innerWidth;
let resizeTimer: number | undefined;
addEventListener("resize", () => {
  if (viewportWidth === innerWidth) return;
  viewportWidth = innerWidth;
  clearTimeout(resizeTimer);
  resizeTimer = window.setTimeout(render, 150);
});

/** Load a score's MusicXML from the server and render it in the reader view. */
async function openScore(score: ScoreSummary): Promise<void> {
  const generation = ++viewGeneration;
  selected = score;
  libraryView.hidden = true;
  readerView.hidden = false;
  titleEl.textContent = score.title;
  statusEl.textContent = "Noten werden gesetzt …";
  listenButton.disabled = true;
  try {
    const xml = await (await request(`/api/scores/${score.id}`)).text();
    if (generation !== viewGeneration) return;
    const osmd = new opensheetmusicdisplay.OpenSheetMusicDisplay(notationEl, {
      autoResize: false,
      backend: "svg",
      drawTitle: false,
      disableCursor: true,
      renderSingleHorizontalStaffline: false,
    });
    await osmd.load(new DOMParser().parseFromString(xml, "application/xml"));
    if (generation !== viewGeneration) return;
    renderer = osmd;
    render();
    listenButton.disabled = false;
    statusEl.textContent = "Bereit. Zum Mitlesen am Stückanfang beginnen.";
    window.scrollTo(0, 0);
  } catch (err) {
    if (generation === viewGeneration) {
      statusEl.textContent = `Partitur nicht lesbar: ${errorMessage(err)}`;
    }
  }
}

/** Tear down microphone capture and WebSocket streaming, resetting reader state. */
function stop(message = "Angehalten."): void {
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
  ++viewGeneration;
  stop();
  renderer = null;
  selected = null;
  groups.clear();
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

    const url = new URL(`/ws/live/${selected.id}?rate=${session.ctx.sampleRate}`, location.href);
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
          statusEl.textContent = "Mikrofon aktiv · Spiele ab dem ersten Takt.";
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
