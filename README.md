# volti

A digital music stand for acoustic piano. Open a MusicXML score on your tablet and play: pymatchmaker follows the microphone audio on your own server, and the score scrolls with you. The library stores scores, **not microphone recordings**. There is no MIDI input.

The name **volti** comes from *volti subito* (“turn the page quickly”), an Italian instruction often printed as *V.S.* at the bottom of a page of sheet music.

## Run with Docker Compose

```sh
docker compose up --build -d
```

Open [localhost:3000](http://localhost:3000) on the Docker host. If port 3000 is already in use, start with `VOLTI_PORT=3001 docker compose up --build -d` and point nginx at port 3001 instead. The first build downloads CPU-only PyTorch, the notation renderer and the soundfont. Once built, the app needs no external services.

Existing installations keep the `scrolly` Compose service and `library` volume. `SCROLLY_PORT` still works if `VOLTI_PORT` is unset. When running the server outside Compose, use `VOLTI_DATA` to set the library directory (formerly `SCROLLY_DATA`, still supported; default `/data`).

**On a tablet**, open the app over trusted HTTPS so the browser can access the microphone. Add the following to the existing nginx HTTPS `server` on the Docker host. Keep `/ws/` intact when forwarding the WebSocket upgrade:

```nginx
client_max_body_size 8m;
location / {
    proxy_pass http://127.0.0.1:3000;
    proxy_set_header Host $host;
}
location /ws/ {
    proxy_pass http://127.0.0.1:3000;
    proxy_http_version 1.1;
    proxy_set_header Upgrade $http_upgrade;
    proxy_set_header Connection "upgrade";
    proxy_read_timeout 300s;
}
```

The library is shared and has no login. Use it on a trusted network or behind an access-controlled proxy. Compose binds the host port to loopback only.

## Play a score

1. In **Meine Partituren**, select Bach's **Praeludium in C-Dur, BWV 846**. It is already in the library; no upload is needed. To add your own scores, use **MusicXML hochladen** (uncompressed `.musicxml` or `.xml`, `score-partwise`, up to 8 MiB). The main menu lists composer and title in a table with a first-measure preview. The server engraves previews and full score pages on upload and stores them in SQLite, so opening a score does not require browser-side engraving. Search by title, composer or filename. Remove an uploaded score with **Löschen** and confirm the prompt; the built-in Bach score cannot be deleted. Scores persist in the `library` Compose volume.
2. Open a score and use **− / +** to resize the notation. MusicXML `<harmony>` chord symbols are ignored when rendering. The app enters fullscreen when a score is opened and leaves it when returning to the library. Your zoom level is remembered.
3. Optionally tap **Takt wählen** and click any measure to place the green marker bar there before or during live tracking.
4. Tap **Mithören** (listen), allow microphone access and wait for **Mikrofon aktiv**. Play from the beginning or from the selected measure. A green bar below the staves marks the current measure without covering the notes. Tap **Stopp** to stop streaming.
5. The BPM display estimates **quarter notes per minute** from changes in score position and elapsed audio sample time, not the tempo printed in the score. A dash (`—`) means there is no estimate yet, or the input has gone quiet.

The [built-in Bach score](examples/JohannSebastianBach_PraeludiumInCDur_BWV846_1.xml) is based on Breitkopf & Härtel's 1866 edition (Plate B.W. XIV) and comes from [OpenSheetMusicDisplay's test data](https://github.com/opensheetmusicdisplay/opensheetmusicdisplay/blob/develop/test/data/JohannSebastianBach_PraeludiumInCDur_BWV846_1.xml).

Pedaling, background noise or skipped measures can affect tracking. Repeats follow the playback order inferred from the score.

## Development and tests

### Python backend

Use [uv](https://docs.astral.sh/uv/) to manage Python 3.12 and the project environment:

```sh
uv sync --locked
```

Use `uv add` or `uv remove` to change dependencies and commit both [pyproject.toml](pyproject.toml) and [uv.lock](uv.lock). The Linux build uses the CPU-only PyTorch index; no GPU or host audio device is required.

The simplest way to run the pytest suite is in the app image, which includes FluidSynth, libsndfile and the soundfont:

```sh
docker compose build
docker compose run --rm --no-deps -v "$PWD/tests:/app/tests:ro" scrolly uv run --locked pytest
```

After upgrading an existing installation, back up `library.sqlite`, then rebuild cached previews and score pages in its SQLite library with:

```sh
docker compose run --rm --no-deps scrolly python -m volti.backfill_renders
```

To regenerate assets after changing the engraving output, add `--force` to that command.

On a machine with the same native dependencies and a working Partitura soundfont, run `uv run --locked pytest` instead. The tests cover library persistence, repeated measures, and measure and tempo detection using synthesized two-handed piano audio.

### TypeScript frontend

The tablet UI and microphone AudioWorklet live in `frontend/` and compile into `static/dist/` during the Docker build or locally via npm:

```sh
npm ci
npm run build
npm run typecheck
```
