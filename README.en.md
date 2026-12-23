# Local AI Monitor for Ollama

[Download ZIP](https://github.com/Ejuarez100/local-ai-monitor-ollama/archive/refs/heads/main.zip) · [Español](README.md) · [MIT license](LICENSE)

A local dashboard with a Spanish interface for tracking Ollama throughput, request history, CPU, RAM and optional NVIDIA GPU metrics on Windows. The dashboard uses no CDN. Its CSV contains model names, times, endpoints, status codes and counts. It does not store prompt or response text.

![Live generation rate, session totals, GPU utilization and memory usage](monitor-generacion.webp)

*Screenshots show v2.1 on an RTX 3060. In v2.2.0 you can configure the LAN address and enter a price in your own currency.*

## Quick start

1. Install [Python 3.10+](https://www.python.org/downloads/) and start [Ollama](https://ollama.com/) with a local model available.
2. [Download the ZIP](https://github.com/Ejuarez100/local-ai-monitor-ollama/archive/refs/heads/main.zip) and extract the entire archive to a writable folder. Run `ollama list` to check available models. For a small test model, run `ollama pull llama3.2:1b`.
3. Double-click **Iniciar_Monitor.cmd**. First run needs internet access to install `requests` and `psutil` inside a project-specific virtual environment.
4. Open [the dashboard](http://127.0.0.1:8502/monitor) and send a message to Ollama. Leave the console open. Press **Ctrl+C** to stop the monitor.

### Manual installation in PowerShell

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe monitor.py --no-browser
```

Use `--help` for port, CSV, upstream and log options. Ollama normally listens at `http://127.0.0.1:11434`. The monitor listens at `http://127.0.0.1:8502`.

## Getting metrics

The monitor reads timing lines from the Ollama desktop server log on Windows. Log format and availability depend on the runner and Ollama version. Entries labeled *Anterior* predate the current session. If direct calls show no output tokens, point your client at the local proxy. Leave your Ollama server on its original port.

```powershell
$model = Read-Host 'Installed model name as shown by ollama list'
$body = @{ model = $model; prompt = 'What is a GPU?'; stream = $false } | ConvertTo-Json
Invoke-RestMethod -Uri 'http://127.0.0.1:8502/api/generate' -Method Post `
    -ContentType 'application/json' -Body $body |
    Select-Object eval_count, eval_duration, done
```

- **Generación** measures generated tokens per second of decoding. **API t/s** includes total observed time. **Entrada** measures prompt processing. Some OpenAI-compatible responses lack native timings.
- Direct and proxied records are matched by model, endpoint, counts and timing. Concurrent requests, delayed events or log rotation can make attribution approximate.
- GPU energy and cost are estimates based on available power samples and the price you enter per kWh. CPU and RAM readings are independent of NVIDIA support.
- Metrics are appended to `datos_monitor/solicitudes.csv`. Review model names before sharing the CSV.

Point native clients at `http://127.0.0.1:8502` for `/api/chat` and `/api/generate`. For OpenAI-compatible clients, use `http://127.0.0.1:8502/v1` for chat completions or completions. Manage models through Ollama directly. To read the dashboard data, request `GET http://127.0.0.1:8502/monitor/api/status`.

## Reading the charts

![System resource usage, power, temperature, loaded models and estimated energy](monitor-recursos.webp)

VRAM can remain allocated after GPU utilization drops because Ollama can keep the model in memory. Power and energy estimates cover the GPUs reporting power only.

![Request history showing output tokens and decoding versus end-to-end throughput](monitor-historial.webp)

The top row shows 1,419 tokens in 56.12 seconds. Decoding ran at 60.83 tokens/s. Including wait time brings end-to-end throughput to 25.29 tokens/s. Use the same input, model settings and warm-up procedure when comparing runs.

## Optional LAN view

Run `.\Iniciar_Monitor.cmd --lan YOUR_PRIVATE_IPV4` with an actual private IPv4 address from `ipconfig`. The console prints a second, **unauthenticated**, read-only URL for devices on that adapter's subnet. They can see current session metrics and model names. Inference and CSV exports stay on the host PC. Use a trusted network only. The program does not configure your firewall.

## Tests

Run `.\.venv\Scripts\python.exe -m unittest discover -v`. The tests use synthetic data and temporary local servers. No model or GPU is required.

[Report issues](https://github.com/Ejuarez100/local-ai-monitor-ollama/issues) with your Windows, Python and Ollama versions, the client name and reproduction steps. Leave out prompts, raw logs, local addresses and credentials.
