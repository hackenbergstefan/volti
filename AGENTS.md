# Working on volti

- Write documentation, code comments and docstrings in English. Keep user-facing messages in German; quote the actual German control labels when documenting the UI.
- Use `uv` for Python versions, environments, dependencies and commands. Run `uv sync --locked` after checkout. Use `uv add` or `uv remove` when changing dependencies; commit `pyproject.toml` and the generated `uv.lock` together. Keep CPU-only PyTorch in the Linux image.
- `volti/` contains the FastAPI service, SQLite score library and pymatchmaker tracker. `frontend/` contains the TypeScript tablet UI and microphone worklet (compiled into `static/dist/`), alongside HTML/CSS in `static/`. Keep audio on the live WebSocket path: do not save recordings or add MIDI input.
- The tempo display measures quarter notes per minute using audio sample time, not packet arrival time or the score's tempo marking. The only position indicator is the bar **below** the current measure on both staves; keep it aligned after zoom and resize.
- Preserve the `scrolly` Compose service, `SCROLLY_PORT` setting and `library` volume when changing deployment. They are existing installation identifiers, not the display name.
- Run the relevant `pytest` cases after backend changes (`uv run --locked pytest`) and `npm run typecheck` after frontend changes. For tracking or packaging changes, run the [container test command](README.md#python-backend) so the real audio libraries and soundfont are exercised.
