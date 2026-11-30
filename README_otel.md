# Running with OpenTelemetry (Local Collector)

This guide covers running the local OTel collector and the app with tracing enabled. Traces are forwarded to LangSmith via the collector.

## Prerequisites

- macOS ARM64 (the collector download script only supports this platform)
- `tmux` installed
- `LANGSMITH_API_KEY` set in `secrets.env` (or exported in your shell)

## Step 1 — Start the OTel Collector

In a dedicated terminal (keep it running while the app is active):

```bash
./scripts/run_otel_collector.sh
```

On first run, this downloads `otelcol-contrib` v0.149.0 into `third_party/` and starts the collector. It listens for traces on `0.0.0.0:4318` and exports them to LangSmith under project `theseus`.

## Step 2 — Find your machine's IP address

The app runs inside Docker, so it must send traces to your host machine's LAN IP (not `localhost`):

```bash
ipconfig getifaddr en0
```

## Step 3 — Update the OTEL endpoint in `run_app.sh` (if needed)

In `scripts/run_app.sh`, find this line and replace the IP with the one from Step 2 if it differs:

```bash
export OTEL_EXPORTER_OTLP_TRACES_ENDPOINT="http://192.168.0.26:4318"
```

## Step 4 — Run the app with OTel enabled

In a separate terminal:

```bash
./scripts/run_app.sh --enable-otel
```

The `--enable-otel` flag sets the following environment variables before starting the app:

| Variable | Value |
|---|---|
| `OTEL_EXPORTER_OTLP_TRACES_ENDPOINT` | `http://<your-ip>:4318` |
| `OTEL_EXPORTER_OTLP_TRACES_PROTOCOL` | `http/protobuf` |
| `OTEL_SERVICE_NAME` | `openhands` |
| `LANGSMITH_API_KEY` | (from `run_app.sh`) |

## Collector Config

The collector config lives at `third_party/otel_contrib_cfg/otel-collector-config.yaml`. It receives traces via HTTP on port `4318` and exports them to `https://langsmith.stratus.nlr.gov/api/v1/otel` using the `LANGSMITH_API_KEY` env var.


## Step 5 - view the trace in Langsmith

If using the NLR Langsmith endpoint, see them in [https://langsmith.stratus.nlr.gov/](https://langsmith.stratus.nlr.gov/)