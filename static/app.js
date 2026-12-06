const $ = id => document.getElementById(id);
let scores = [], renderer = null, selected = null, live = null, current = null;
let groups = new Map(), viewGeneration = 0;
let zoom = Number(localStorage.getItem("volti.zoom") ?? localStorage.getItem("scrolly.zoom")) || 1;
zoom = Math.max(0.5, Math.min(1.8, zoom));

async function request(url, options) {
  const res = await fetch(url, options);
  if (!res.ok) {
    const message = res.headers.get("content-type")?.includes("application/json")
      ? (await res.json()).detail : res.statusText;
    throw new Error(message || `HTTP ${res.status}`);
  }
  return res;
}

function filter() {
  const query = $("search").value.toLocaleLowerCase().trim();
  const matches = scores.filter(s => [s.title, s.composer, s.filename].some(
    field => field.toLocaleLowerCase().includes(query)));
  $("scores").replaceChildren(...matches.map(score => {
    const li = document.createElement("li"), card = document.createElement("button");
    const name = document.createElement("strong"), detail = document.createElement("span");
    name.textContent = score.title;
    detail.textContent = [score.composer, score.filename].filter(Boolean).join(" · ");
    card.className = "card";
    card.append(name, detail);
    card.onclick = () => openScore(score);
    li.append(card);
    return li;
  }));
  $("library-status").textContent = scores.length === 0 ? "Noch keine Partituren. Lade dein erstes Stück hoch."
    : matches.length === 0 ? "Keine passenden Partituren." : `${matches.length} von ${scores.length} Partituren`;
}

async function loadLibrary() {
  scores = await (await request("/api/scores")).json();
  filter();
}
$("search").oninput = filter;
$("upload").onclick = () => $("file").click();
$("file").onchange = async () => {
  const file = $("file").files[0];
  if (!file) return;
  $("upload").disabled = true;
  try {
    if (file.size > 8 * 1024 * 1024) throw new Error("Maximale Dateigröße: 8 MiB.");
    await request(`/api/scores?filename=${encodeURIComponent(file.name)}`, { method: "POST", body: file });
    $("search").value = "";
    await loadLibrary();
  } catch (err) { $("library-status").textContent = err.message; }
  finally { $("file").value = ""; $("upload").disabled = false; }
};

function placeMarker(scroll) {
  const marker = $("marker");
  if (!renderer || current === null) { marker.hidden = true; return; }
  const measure = renderer.GraphicSheet.MeasureList[current]?.find(Boolean);
  const nodes = measure && groups.get(String(measure.MeasureNumber));
  if (!nodes?.length) throw new Error("Der erkannte Takt fehlt in der Notenansicht.");
  const boxes = nodes.map(node => node.getBoundingClientRect());
  const left = Math.min(...boxes.map(b => b.left)), right = Math.max(...boxes.map(b => b.right));
  // Include decorations outside the measure groups (slurs, dynamics, pedal).
  const bottom = Math.max(...nodes.map(node => node.closest(".staffline").getBoundingClientRect().bottom));
  const paper = $("paper").getBoundingClientRect();
  Object.assign(marker.style, { left: `${left - paper.left}px`, width: `${right - left}px`, top: `${bottom - paper.top + 3}px` });
  marker.hidden = false;
  const top = Math.min(...boxes.map(b => b.top)), toolbar = $("toolbar").getBoundingClientRect().bottom;
  if (scroll && (top < toolbar || bottom + 15 > innerHeight * 0.88)) {
    window.scrollBy({ top: top - toolbar - 20, behavior: matchMedia("(prefers-reduced-motion: reduce)").matches ? "instant" : "smooth" });
  }
}

function render() {
  if (!renderer) return;
  renderer.Zoom = zoom;
  renderer.render();
  groups = new Map();
  for (const node of $("notation").querySelectorAll("g.vf-measure")) {
    if (!groups.has(node.id)) groups.set(node.id, []);
    groups.get(node.id).push(node);
  }
  $("zoom").value = `${Math.round(100 * zoom)} %`;
  $("smaller").disabled = zoom <= 0.5;
  $("larger").disabled = zoom >= 1.8;
  placeMarker(true);
}
for (const [id, delta] of [["smaller", -0.1], ["larger", 0.1]]) {
  $(id).onclick = () => {
    zoom = Math.max(0.5, Math.min(1.8, Math.round((zoom + delta) * 10) / 10));
    localStorage.setItem("volti.zoom", zoom);
    render();
  };
}
let width = innerWidth, resizeTimer;
addEventListener("resize", () => {
  if (width === innerWidth) return;
  width = innerWidth;
  clearTimeout(resizeTimer);
  resizeTimer = setTimeout(render, 150);
});

async function openScore(score) {
  const generation = ++viewGeneration;
  selected = score;
  $("library").hidden = true;
  $("reader").hidden = false;
  $("title").textContent = score.title;
  $("status").textContent = "Noten werden gesetzt …";
  $("listen").disabled = true;
  try {
    const xml = await (await request(`/api/scores/${score.id}`)).text();
    if (generation !== viewGeneration) return;
    const osmd = new opensheetmusicdisplay.OpenSheetMusicDisplay($("notation"), {
      autoResize: false, backend: "svg", drawTitle: false, disableCursor: true,
      renderSingleHorizontalStaffline: false,
    });
    await osmd.load(new DOMParser().parseFromString(xml, "application/xml"));
    if (generation !== viewGeneration) return;
    renderer = osmd;
    render();
    $("listen").disabled = false;
    $("status").textContent = "Bereit. Zum Mitlesen am Stückanfang beginnen.";
    window.scrollTo(0, 0);
  } catch (err) { if (generation === viewGeneration) $("status").textContent = `Partitur nicht lesbar: ${err.message}`; }
}

function stop(message = "Angehalten.") {
  const s = live;
  live = null;
  if (s) {
    s.node?.port.close();
    s.stream?.getTracks().forEach(track => track.stop());
    s.ws?.close();
    if (s.ctx && s.ctx.state !== "closed") s.ctx.close().catch(console.error);
  }
  current = null;
  $("marker").hidden = true;
  $("bpm").textContent = "—";
  $("listen").textContent = "Mithören";
  $("status").textContent = message;
}
$("back").onclick = () => {
  ++viewGeneration;
  stop();
  renderer = null;
  selected = null;
  groups.clear();
  $("notation").replaceChildren();
  $("reader").hidden = true;
  $("library").hidden = false;
};
addEventListener("pagehide", () => stop());

$("listen").onclick = async () => {
  if (live) { stop(); return; }
  const s = {};
  live = s;
  $("listen").textContent = "Stopp";
  try {
    if (!navigator.mediaDevices?.getUserMedia) throw new Error("Mikrofonzugriff benötigt HTTPS oder localhost.");
    $("status").textContent = "Mikrofon bitte freigeben …";
    s.ctx = new AudioContext();
    await s.ctx.resume();
    if (live !== s) return;
    const stream = await navigator.mediaDevices.getUserMedia({ audio: {
      channelCount: 1, echoCancellation: false, noiseSuppression: false, autoGainControl: false,
    } });
    if (live !== s) { stream.getTracks().forEach(track => track.stop()); return; }
    s.stream = stream;
    stream.getAudioTracks()[0].onended = () => { if (live === s) stop("Mikrofon getrennt."); };
    await s.ctx.audioWorklet.addModule("/microphone.js");
    if (live !== s) return;
    const url = new URL(`/ws/live/${selected.id}?rate=${s.ctx.sampleRate}`, location.href);
    url.protocol = location.protocol === "https:" ? "wss:" : "ws:";
    const ws = s.ws = new WebSocket(url);
    $("status").textContent = "Partitur wird für das Tracking vorbereitet …";
    ws.onerror = () => { if (live === s) stop("Live-Verbindung fehlgeschlagen. WebSocket-Weiterleitung (/ws/) prüfen."); };
    ws.onclose = () => { if (live === s) stop("Live-Verbindung unterbrochen."); };
    ws.onmessage = ({ data }) => {
      if (live !== s) return;
      try {
        const msg = JSON.parse(data);
        if (msg.error) throw new Error(msg.error);
        if (msg.ready) {
          s.node = new AudioWorkletNode(s.ctx, "piano-frames", { processorOptions: { hop: msg.hop } });
          s.node.port.onmessage = ({ data }) => {
            if (live !== s || ws.readyState !== WebSocket.OPEN) return;
            if (ws.bufferedAmount > s.ctx.sampleRate * 4) { stop("Die Verbindung ist für Live-Audio zu langsam."); return; }
            ws.send(data);
          };
          s.source = s.ctx.createMediaStreamSource(stream);
          s.source.connect(s.node);
          s.node.connect(s.ctx.destination); // The worklet emits silence, never microphone playback.
          $("status").textContent = "Mikrofon aktiv · Spiele ab dem ersten Takt.";
        } else {
          $("bpm").textContent = msg.bpm ?? "—";
          if (current !== msg.measure) { current = msg.measure; placeMarker(true); }
        }
      } catch (err) { stop(err.message); }
    };
  } catch (err) { if (live === s) stop(`Mikrofon: ${err.message}`); }
};

loadLibrary().catch(err => { $("library-status").textContent = `Bibliothek nicht erreichbar: ${err.message}`; });
