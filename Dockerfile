FROM node:22-bookworm-slim AS frontend
WORKDIR /frontend
RUN npm pack --ignore-scripts opensheetmusicdisplay@1.9.7 --silent \
    && tar -xzf opensheetmusicdisplay-1.9.7.tgz package/build/opensheetmusicdisplay.min.js package/LICENSE
COPY package.json package-lock.json tsconfig.json ./
RUN npm ci
COPY frontend ./frontend
RUN npm run build

FROM python:3.12-slim-bookworm AS runtime
COPY --from=ghcr.io/astral-sh/uv:0.13.8 /uv /usr/local/bin/uv
WORKDIR /app
ENV PYTHONUNBUFFERED=1 OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1 \
    PATH="/app/.venv/bin:$PATH" UV_PYTHON_DOWNLOADS=never
RUN apt-get update && apt-get install -y --no-install-recommends \
    build-essential libfluidsynth3 libsndfile1 timgm6mb-soundfont \
    && rm -rf /var/lib/apt/lists/*
COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-cache \
    && ln -sf /usr/share/sounds/sf2/TimGM6mb.sf2 /app/.venv/lib/python3.12/site-packages/partitura/assets/MuseScore_General.sf3
COPY examples/*.xml ./examples/
COPY volti ./volti
COPY static ./static
COPY --from=frontend /frontend/package/build/opensheetmusicdisplay.min.js static/vendor/osmd.js
COPY --from=frontend /frontend/package/LICENSE static/vendor/OSMD-LICENSE
COPY --from=frontend /frontend/static/dist ./static/dist
EXPOSE 3000
CMD ["uvicorn", "volti.app:app", "--host", "0.0.0.0", "--port", "3000", "--ws-max-size", "16384", "--ws-max-queue", "8"]
