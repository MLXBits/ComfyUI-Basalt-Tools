# Basalt Tools

Three ComfyUI nodes for controlling [Basalt](https://github.com/jesdga95/basalt) from inside a workflow: **Unload Basalt Models**, **Sleep Basalt Model**, and **Wake Basalt Model** (category `system/VRAM`).

Basalt is an LLM server that shares the GPU with ComfyUI. These nodes let a workflow park the running model in RAM while ComfyUI generates, then reclaim the GPU afterward — instead of evicting the model hard and paying a full SSD reload.

## Nodes

- **Sleep Basalt Model** (`ComfyUI-Basalt-Tools/Sleep`) — POSTs `/sleep`. Frees the model's VRAM for ComfyUI while the process and RAM state (experts, conversations) stay, so waking is a RAM-to-VRAM copy, not an SSD load. Placement alone does not enforce execution order — wire an upstream node's output into Sleep's `any` input and Sleep's `any` output into a generation node's input, so ComfyUI schedules Sleep before generation.
- **Wake Basalt Model** (`ComfyUI-Basalt-Tools/Wake`) — POSTs `/wake`. Reclaims the GPU for Basalt after the workflow generates. Place it after the generation nodes; wire the last generation node's output into its `any` input so it runs inline at the end.
- **Unload Basalt Models** (`ComfyUI-basalt-Unloader`) — GETs `/v1/models`, then POSTs `/v1/unload` for each held model (optionally skipping names listed in `excluded models`). Use it to free the card completely rather than park the model.

All three are output nodes (`is_output_node=True`), so they run on every queue and are never cached — each uses a uuid `fingerprint_inputs` to defeat ComfyUI's output cache. Each reports the API's reply on a `result` string output and in Preview as Text, plus a `success` boolean. If a workflow fails or is interrupted after Sleep succeeded, Basalt stays asleep with the GPU held — queue Wake standalone (its `any` input disconnected) to reclaim it. If the interrupted workflow left ComfyUI's models holding VRAM, free those allocations first (a ComfyUI unload/VRAM-release node) or Basalt refuses to restore; Wake alone is sufficient when VRAM is already free.

## The `any` passthrough

Sleep and Unload carry an optional `any` input and an `any` output that forwards the input value, so they can sit inline anywhere in a flow without breaking the chain. Wake carries the optional `any` input (an ordering hook — wire the last generation node's output into it) but no passthrough output, since it is the terminal node. When the `any` input is left disconnected, the passthrough emits `None`. A `busy` or `no ram` reply from Sleep still returns `success=False` but forwards `any` unchanged, so an inline workflow keeps generating without the VRAM freed — check the `success`/`result` output and retry, or add a failure gate before generation continues. The nodes are stateless and carry no workflow-scoped ownership: if ComfyUI overlaps two queued Sleep, generation and Wake workflows while an async node waits, one workflow's Wake can land after the other's Sleep, so trust the success/result output over assuming Basalt is still parked.

## API URL

All three default to `http://127.0.0.1:8080`, Basalt's own `--port` default. If your Basalt server runs on a different port (e.g. `8090`), set the `api url` widget to match.

## API key

Basalt's API key is off by default. If your server runs with `--api-key` or `--api-key-file`, set `BASALT_API_KEY` in the ComfyUI service environment — e.g. `Environment="BASALT_API_KEY=your-key-here"` in the systemd unit, or an `EnvironmentFile=`. The nodes read it at execute time and send it as an `x-api-key` header, but only to origins you list in `BASALT_TRUSTED_ORIGINS` — a comma-separated set of `scheme://host:port` origins, e.g. `Environment="BASALT_TRUSTED_ORIGINS=http://127.0.0.1:8090,http://quistis.lan:8090"`. A workflow's `api url` is importable and therefore untrusted, so the credential is bound to those operator-configured origins and redirect destinations are validated the same way; an imported workflow pointing at an untrusted server never receives the key. List the exact `host:port` you trust, custom ports included. If `BASALT_API_KEY` is set but `BASALT_TRUSTED_ORIGINS` is not, the key is never sent. There is no key widget: the key is server-wide, not per-workflow, so it never appears in the workflow JSON or `object_info`. A `401` reply while the variable is unset is reported with a hint that `BASALT_API_KEY` is missing from the ComfyUI service environment.

## Install

```bash
cd ~/ComfyUI/custom_nodes
git clone https://github.com/MLXBits/ComfyUI-Basalt-Tools.git
```

Then restart ComfyUI

## Basalt API contract

- `POST /sleep` and `POST /wake` take an empty JSON object body `{}`. Reply `{"status": ...}`: 200 for `asleep`/`awake`, 409 for `busy`, 501 for `unsupported`, 503 for `not loaded` / `no ram`. Both are idempotent.
- `POST /v1/unload` takes `{"model": "<id>"}`. Reply `{"status": "unloaded"}` on 200, 409 when the model is busy.
- While externally asleep, requests to that model get `GpuBusy`.
