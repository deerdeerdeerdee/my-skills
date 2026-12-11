# Local Custom OpenAI-Compatible ASR Sidecar (`sherpa-onnx`)

Use this pattern when replacing a paid cloud ASR backend with a high-accuracy local model (`Qwen3-ASR-0.6B-int8`) while keeping `video2agent`'s native `sensevoice` fallback and built-in `RapidOCR` untouched.

## Architecture & Runtime Reuse

- **Reuse the existing tool runtime**: `video2agent[fast-asr]` already ships `sherpa-onnx >= 2.0.3` (with `OfflineRecognizer.from_qwen3_asr`), `silero_vad.onnx` (under `~/.video2agent/models/asr/`), and `numpy`. Pair Python stdlib `http.server.ThreadingHTTPServer` with the tool env's `pythonw.exe` (`<v2a-tool-scripts>/pythonw.exe`) so zero extra Python venvs, PyTorch wheels, or GPU VRAM are required.
- **Keep native fallback intact**: Keep `sensevoice` selected (`video2agent models select --model sensevoice --json`) so any outage or busy error on the local HTTP server automatically falls back to native CPU transcription. Wait until `uninstall` sweeps are done before removing `silero_vad.onnx` consumers; keep `sensevoice` installed so `silero_vad.onnx` remains managed.
- **Idle unload & memory ceiling**:
  - Lazy-import `sherpa_onnx` inside VAD/model loaders so cold-boot idle commit stays small (`~15–35 MB` working set).
  - Use `num_threads=4`, `max_speech_duration=15.0`, `max_total_len=512`, `max_new_tokens=256`, `provider="cpu"`, and an idle watchdog (`300s`) calling `del recognizer; gc.collect()`. Measured Windows peak pagefile commit stays `< 2.5 GB` (~`2.44 GiB`) at ~`2.7x` realtime vs. `4.5–6.4 GB` under PyTorch/CUDA.

## Critical `video2agent.cloud` Integration Contracts

Inspect installed `<v2a-site-packages>/video2agent/cloud.py` before writing automation scripts:

1. **HTTP allowed only on loopback**: `_validate_base_url()` accepts `http://127.0.0.1`, `http://localhost`, or `http://[::1]` (e.g., `http://127.0.0.1:18765/v1`). Remote endpoints require `https://`.
2. **Endpoint change wipes the saved API key**: `cloud.set_config()` calls `clear_key(cfg)` whenever `provider` or `base_url` changes, while `cloud.transcribe()` requires a non-empty key (`>= 8` chars, no whitespace). Always call `cloud.save_key(cfg, "<non-empty-local-token>")` **after** `cloud.set_config()` (and backup `~/.video2agent/cloud.json` beforehand).
3. **`qwen/` model prefix chunking (`120s`)**: In `cloud.transcribe()`, `asr_model` starting with `"qwen/"` (e.g. `Qwen/Qwen3-ASR-0.6B`) sets `qwen_like=True`, splitting long videos into `120s` chunks (preventing `timeout=300` read timeouts on long YouTube audio) and requesting `response_format="json"`. If the local server still returns `segments` alongside `text`/`language`, `cloud.py` parses `segments` and adds `+ offset` to preserve sentence-level timestamps!
4. **Language heuristic when ONNX `result.lang` is empty**: `OfflineRecognizer.from_qwen3_asr` may leave `stream.result.lang` blank; fall back to requested language or CJK-vs-ASCII ratio (`"zh"` vs `"en"`).

## Windows Background Persistence & Scheduled Switchover

- **Do not rely on bare `Start-Process` from ephemeral shells** (Windows Job Objects kill child processes when the parent shell exits). Register two current-user Scheduled Tasks pointing directly to `<v2a-tool-scripts>/pythonw.exe`:
  1. Logon server task (`-AtLogOn`, `-ExecutionTimeLimit ([TimeSpan]::Zero)`, `-RestartCount 3`, `-MultipleInstances IgnoreNew`).
  2. One-shot config switchover task (with `-StartWhenAvailable` so wake/boot catches up automatically if the machine was asleep at cutover time).
- Expose a tiny control script (`manage.ps1`) supporting `status | start | stop | unload | switch-now` where `start` delegates to `Start-ScheduledTask` when the task exists.
- **Safe `video2agent` upgrades on Windows**: Because the running sidecar locks `<v2a-tool-scripts>/pythonw.exe` and bundled DLLs, always run `manage.ps1 stop` -> `uv tool upgrade video2agent` -> `manage.ps1 start` -> `manage.ps1 status` + `video2agent doctor --json` (and verify `sherpa_onnx.OfflineRecognizer.from_qwen3_asr` + `av<17` remain intact).
