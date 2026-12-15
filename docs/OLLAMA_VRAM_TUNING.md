# Ollama VRAM Co-Residency & Tuning Guide (16 GB VRAM)

Project Libra (`core/model_manager.py`) keeps `fast_chat` (`qwen3:8b`) and `vision` (`qwen2.5vl:7b`) **co-resident** in GPU VRAM so autonomous desktop steps do not evict and reload models on every step. Eviction (`keep_alive: 0`) is reserved for switching into `heavy_research` (`qwen3:14b`) or `game_mode` (`qwen3:1.7b` CPU-only), and `VRAMAutoGovernor` continues to flush all GPU VRAM whenever a competitive game starts.

## 1. Recommended Ollama Environment Variables

Set these environment variables on the host running Ollama so multiple models stay 100% in GPU VRAM without silent CPU splitting or eviction thrashing:

| Variable | Recommended Value | Purpose |
| :--- | :--- | :--- |
| `OLLAMA_MAX_LOADED_MODELS` | `3` | Allows `qwen3:8b`, `qwen2.5vl:7b`, and `nomic-embed-text` to stay loaded concurrently instead of evicting each other. |
| `OLLAMA_FLASH_ATTENTION` | `1` | Enables Flash Attention to reduce KV-cache memory overhead and speed up long-context/vision steps. |
| `OLLAMA_KV_CACHE_TYPE` | `q8_0` | Quantizes KV cache to 8-bit (~50% KV VRAM savings) so both 8B and 7B-VL models fit cleanly at `num_ctx=8192` in 16 GB VRAM. |

### Windows (PowerShell / User Environment)

```powershell
[Environment]::SetEnvironmentVariable("OLLAMA_MAX_LOADED_MODELS", "3", "User")
[Environment]::SetEnvironmentVariable("OLLAMA_FLASH_ATTENTION", "1", "User")
[Environment]::SetEnvironmentVariable("OLLAMA_KV_CACHE_TYPE", "q8_0", "User")
```

After setting these variables, completely quit Ollama from the system tray (`ollama.exe`) and relaunch it so the server picks them up.

### Linux (`systemd`)

```bash
sudo systemctl edit ollama
```

Add under `[Service]`:

```ini
[Service]
Environment="OLLAMA_MAX_LOADED_MODELS=3"
Environment="OLLAMA_FLASH_ATTENTION=1"
Environment="OLLAMA_KV_CACHE_TYPE=q8_0"
```

Then reload and restart:

```bash
sudo systemctl daemon-reload
sudo systemctl restart ollama
```

## 2. Consistent `num_ctx` Policy

Ollama treats a change in `num_ctx` between requests as a configuration mismatch and reloads the model. `ModelManager.get_model_num_ctx()` enforces fixed context sizes across `acquire_model`, `analyze_screen`, `locate_ui_mark`, `plan_ubuntu_vision_step`, and `LocalLLM`:

- `qwen3:8b`: `8192`
- `qwen3:14b`: `8192`
- `qwen2.5vl:7b`: `8192`
- `qwen3:1.7b` (Gaming Mode CPU fallback): `2048`

## 3. Verifying 100% GPU Residency (`ollama ps`)

Run `ollama ps` (or query `GET http://localhost:11434/api/ps`) while Libra is running an Ubuntu vision task:

```powershell
ollama ps
```

Check the **`PROCESSOR`** column:
- `100% GPU`: Optimal — entire model and KV cache are in VRAM (`size_vram == size`).
- `< 100% GPU` (for example `82%/18% GPU/CPU`): Partial CPU offload is occurring, which sharply degrades step latency. `ModelManager.check_gpu_residency()` automatically logs a warning when `/api/ps` reports `size_vram < size` and reminds you to apply the three environment variables above.
