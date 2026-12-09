"""Basalt tools (github.com/jesdga95/basalt): unload, sleep, and wake models.

Basalt's API differs from llama-router's: unload is POST /v1/unload (not
/models/unload) and the reply is {"status": "unloaded", ...} (no "success").
Sleep and wake are POST /sleep and POST /wake with an empty JSON object body;
the reply is {"status": ...} with 200 for asleep/awake, 409 for busy, 501 for
unsupported and 503 for not loaded / no ram. All control endpoints need a JSON
Content-Type and no foreign Origin header, which a server-side request
satisfies.
"""
import asyncio
import os
from urllib.parse import urljoin, urlsplit

import requests
from comfy_api.latest import ComfyExtension, io, ui

DEFAULT_BASALT_API = "http://127.0.0.1:8080"   # basalt's own --port default (serve/config.py: --port defaults to 8080)
API_KEY_ENV = "BASALT_API_KEY"  # Basalt's key is server-wide, not per-workflow, so it lives in the ComfyUI
                     # service environment — never in the workflow JSON or object_info.
TRUSTED_ORIGINS_ENV = "BASALT_TRUSTED_ORIGINS"  # Comma-separated scheme://host:port origins the key may be sent to.
                     # A workflow's basalt_api is importable and untrusted, so the credential is
                     # bound to operator-configured origins, never to whatever URL the graph holds.


def _origin(url: str) -> str:
    """Normalize a URL to its origin (lowercased scheme://host:port) for trust comparison.

    An explicit port is kept; a default port (80/443) is made explicit so that
    'http://host' and 'http://host:80' compare equal.
    """
    parts = urlsplit(url)
    scheme = (parts.scheme or "http").lower()
    host = (parts.hostname or "").lower()
    port = parts.port
    if port is None:
        port = 443 if scheme == "https" else 80
    return f"{scheme}://{host}:{port}"


def _trusted(url: str) -> bool:
    """True when url's origin is listed in BASALT_TRUSTED_ORIGINS (comma-separated).

    Origins are compared after normalization, so a trusted entry may omit a default
    port and still match. An unset or empty list trusts nothing, so the credential
    is never sent until the operator configures it. A backslash in the authority is
    rejected outright: urlsplit and requests/urllib3 parse it differently (urllib3
    ends the authority at the backslash), so the key could ride to a host the trust
    check never saw. A backslash in the path is harmless and does not trigger this.
    """
    if chr(92) in urlsplit(url).netloc:
        return False
    raw = os.environ.get(TRUSTED_ORIGINS_ENV, "")
    trusted = {_origin(o.strip()) for o in raw.split(",") if o.strip()}
    return _origin(url) in trusted


def _auth_headers(url: str) -> dict:
    """The x-api-key header for Basalt's _authorized() check, or {} when it must not be sent.

    Basalt accepts x-api-key: *** (exact value) or Authorization: Bearer <key>
    (serve/handler.py _authorized); x-api-key avoids prefix parsing and is already
    in Basalt's CORS allow-list. Read at execute time, so restarting the ComfyUI
    service with a new key takes effect without re-saving workflows. The header is
    sent only when BASALT_API_KEY is set AND url's origin is in BASALT_TRUSTED_ORIGINS,
    so an imported workflow pointing at an untrusted server never receives the key.
    Off by default: when either variable is unset the header is omitted, which is
    correct for a server running without --api-key.
    """
    key = os.environ.get(API_KEY_ENV, "").strip()
    if key and _trusted(url):
        return {"x-api-key": key}
    return {}


def _trusted_request(method: str, url: str, max_hops: int = 5, **kwargs):
    """requests call with every redirect destination validated against the trust list.

    Auto-redirect is off so the credential is never forwarded to an untrusted
    origin: a 3xx is followed only when its Location resolves to a trusted
    origin, up to max_hops. Headers (including x-api-key when set) are
    re-evaluated per hop, so a hop to a trusted origin carries the key and a hop
    to an untrusted one does not.
    """
    hops = 0
    while True:
        r = requests.request(method, url, allow_redirects=False, **kwargs)
        if r.status_code < 300 or r.status_code >= 400:
            return r
        if hops >= max_hops:
            return r
        loc = r.headers.get("Location")
        if not loc:
            return r
        nxt = urljoin(url, loc)
        if not _trusted(nxt):
            return r
        url = nxt
        kwargs["headers"] = _auth_headers(url)
        hops += 1


def _excluded(text: str) -> set[str]:
    return {line.strip().strip(",") for line in text.splitlines() if line.strip().strip(",")}


def _error_text(resp: requests.Response) -> str:
    try:
        body = resp.json()
    except ValueError:
        body = None
    msg = resp.text[:100]
    if isinstance(body, dict):
        error = body.get("error")
        if isinstance(error, dict):
            message = error.get("message")
            if message:
                msg = str(message)[:100]
    if resp.status_code == 401 and not os.environ.get(API_KEY_ENV, "").strip():
        msg += " — BASALT_API_KEY is not set in the ComfyUI service environment"
    return msg


async def _control(api: str, path: str, timeout: float = 120.0):
    """POST an empty JSON object to a Basalt control endpoint (/sleep or /wake).

    Returns (status, code, detail): status is the reply's "status" string, or
    None when the body was not the expected JSON; detail carries the error text
    when the reply could not be read. The engine's own sleep/wake timeout is
    120 s, so the request waits as long. The blocking HTTP request runs in a
    worker thread so a slow server never stalls ComfyUI's execution loop.
    """
    try:
        url = f"{api}{path}"
        r = await asyncio.to_thread(_trusted_request, "POST", url, json={}, timeout=timeout, headers=_auth_headers(url))
    except Exception as e:
        return None, None, f"{path} error: {str(e)[:100]}"
    try:
        body = r.json()
    except ValueError:
        body = None
    status = body.get("status") if isinstance(body, dict) else None
    if not isinstance(status, str):
        return None, r.status_code, f"{path} failed ({r.status_code}): {_error_text(r)}"
    return status, r.status_code, ""


class BasaltUnloader(io.ComfyNode):
    """Unload every loaded Basalt model, except the excluded ones."""

    @classmethod
    def define_schema(cls):
        return io.Schema(
            node_id="ComfyUI-basalt-Unloader",
            display_name="Unload Basalt Models",
            category="system/VRAM",
            inputs=[
                io.String.Input(id="basalt_api", display_name="api url", default=DEFAULT_BASALT_API),
                io.String.Input(id="exclude_models", display_name="excluded models", multiline=True, default=""),
                io.AnyType.Input("any", display_name="any", optional=True,
                                 tooltip="Wire a node's output here to run the Unload after it, placing it inline anywhere in the flow; leave disconnected to run it standalone."),
            ],
            outputs=[
                io.Boolean.Output("success"),
                io.String.Output("result"),
                io.AnyType.Output("any", display_name="any", tooltip="Forwards the value wired into the Any input."),
            ],
            is_output_node=True,
        )

    @classmethod
    def fingerprint_inputs(cls, basalt_api, exclude_models="", any=None):
        """Re-run every time: whether a model is loaded is outside ComfyUI's view."""
        import uuid
        return str(uuid.uuid4())

    @classmethod
    async def execute(cls, basalt_api, exclude_models="", any=None) -> io.NodeOutput:
        api = basalt_api.rstrip("/")
        exclude = _excluded(exclude_models)

        try:
            url = f"{api}/v1/models"
            resp = await asyncio.to_thread(_trusted_request, "GET", url, timeout=5, headers=_auth_headers(url))
            if resp.status_code != 200:
                msg = f"GET /v1/models failed ({resp.status_code}): {_error_text(resp)}"
                return io.NodeOutput(False, msg, any, ui=ui.PreviewText(msg))
            body = resp.json()
            data = body.get("data") if isinstance(body, dict) else None
            if not isinstance(data, list):
                raise ValueError("reply has no data list")
            # "loading" holds (or is taking) VRAM too; unload does not wait, so a
            # model mid-load or mid-request answers 409 and is reported as BUSY.
            held = []
            for m in data:
                status = m.get("status") if isinstance(m, dict) else None
                if not isinstance(status, dict):
                    raise ValueError("model entry or its status is not an object")
                if status.get("value") in ("loaded", "loading"):
                    held.append(m)
        except Exception as e:
            msg = f"GET /v1/models error: {str(e)[:100]}"
            return io.NodeOutput(False, msg, any, ui=ui.PreviewText(msg))

        if not held:
            msg = "No Basalt models loaded"
            return io.NodeOutput(True, msg, any, ui=ui.PreviewText(msg))

        ok, results = True, []
        for model in held:
            model_id = model.get("id", "")
            if model_id in exclude:
                results.append(f"'{model_id}' → SKIPPED")
                continue
            try:
                url = f"{api}/v1/unload"
                r = await asyncio.to_thread(_trusted_request, "POST", url, json={"model": model_id}, timeout=30, headers=_auth_headers(url))
                status = None
                if r.headers.get("Content-Type", "").lower().startswith("application/json"):
                    try:
                        body = r.json()
                        status = body.get("status") if isinstance(body, dict) else None
                    except ValueError:
                        status = None
                if r.status_code == 200 and status == "unloaded":
                    results.append(f"'{model_id}' → OK")
                elif r.status_code == 200 and status == "not loaded":
                    # The idle unloader got there first: the model already holds no
                    # resources, so this is a successful no-op, not a failure.
                    results.append(f"'{model_id}' → already unloaded (no-op)")
                elif r.status_code == 409:              # model_busy: a request is running or queued
                    ok = False
                    results.append(f"'{model_id}' → BUSY (a request is running or queued)")
                else:
                    ok = False
                    results.append(f"'{model_id}' → {r.status_code}: {_error_text(r)}")
            except Exception as e:
                ok = False
                results.append(f"'{model_id}' → Error: {str(e)[:60]}")

        msg = "; ".join(results)
        return io.NodeOutput(ok, msg, any, ui=ui.PreviewText(msg))


class BasaltSleep(io.ComfyNode):
    """Put the running Basalt model to sleep so ComfyUI gets the whole card."""

    @classmethod
    def define_schema(cls):
        return io.Schema(
            node_id="ComfyUI-Basalt-Tools/Sleep",
            display_name="Sleep Basalt Model",
            category="system/VRAM",
            description=(
                "Put the running Basalt model to sleep before this workflow generates: its VRAM is freed for "
                "ComfyUI while the process and RAM state (experts, conversations) stay, so waking is a "
                "RAM-to-VRAM copy, not an SSD load. Place it ahead of the generation nodes in the graph; it "
                "runs on every queue and is never cached. The GPU stays held until the Wake node runs, and "
                "while asleep Basalt requests answer GpuBusy. The API's reply (asleep / busy / no ram / "
                "not loaded) comes back on the result output and in Preview as Text. "
                "Wire a node's output into the Any input to place Sleep inline anywhere in the flow; leave it "
                "disconnected to run as a standalone output node."
            ),
            inputs=[
                io.String.Input(id="basalt_api", display_name="api url", default=DEFAULT_BASALT_API),
                io.AnyType.Input("any", display_name="any", optional=True,
                                 tooltip="Wire a node's output here to run Sleep after it, placing Sleep inline anywhere in the flow; leave disconnected to run Sleep standalone."),
            ],
            outputs=[
                io.Boolean.Output("success"),
                io.String.Output("result"),
                io.AnyType.Output("any", display_name="any", tooltip="Forwards the value wired into the Any input."),
            ],
            is_output_node=True,
        )

    @classmethod
    def fingerprint_inputs(cls, basalt_api, any=None):
        """Re-run every time: the model's sleep state is outside ComfyUI's view, and a cached
        result would skip the sleep."""
        import uuid
        return str(uuid.uuid4())

    @classmethod
    async def execute(cls, basalt_api, any=None) -> io.NodeOutput:
        api = basalt_api.rstrip("/")
        status, code, detail = await _control(api, "/sleep")
        if status == "asleep" and code == 200:
            msg = "asleep — VRAM free, GPU held until Wake"
            return io.NodeOutput(True, msg, any, ui=ui.PreviewText(msg))
        if status == "busy":
            msg = "busy — another model is swapping, unloading or serving a request; retry"
            return io.NodeOutput(False, msg, any, ui=ui.PreviewText(msg))
        if status == "unsupported":
            msg = "unsupported — this engine cannot sleep (the driver cannot suspend a process)"
            return io.NodeOutput(False, msg, any, ui=ui.PreviewText(msg))
        if status == "not loaded":
            msg = "not loaded — no Basalt model loaded; nothing to sleep"
            return io.NodeOutput(True, msg, any, ui=ui.PreviewText(msg))
        if status == "no ram":
            msg = "no ram — the GPU state would not fit in RAM with the 8 GiB margin left"
            return io.NodeOutput(False, msg, any, ui=ui.PreviewText(msg))
        msg = detail or f"/sleep failed ({code}): status {status!r}"
        return io.NodeOutput(False, msg, any, ui=ui.PreviewText(msg))


class BasaltWake(io.ComfyNode):
    """Reclaim the GPU for the asleep Basalt model after the workflow generates."""

    @classmethod
    def define_schema(cls):
        return io.Schema(
            node_id="ComfyUI-Basalt-Tools/Wake",
            display_name="Wake Basalt Model",
            category="system/VRAM",
            description=(
                "Reclaim the GPU for Basalt after this workflow generates: place it after the generation "
                "nodes in the graph; it runs on every queue and is never cached. Waking is a RAM-to-VRAM "
                "copy, seconds not an SSD load. If the model was never slept or is already awake this "
                "reports awake. Wake needs free VRAM: if ComfyUI's models still hold allocations after "
                "generation, Basalt refuses to restore and this reports the failure — free the VRAM with "
                "a ComfyUI unload/VRAM-release node before Wake, or re-queue. The API's reply comes back "
                "on the result output and in Preview as Text. "
                "Wire the last generation node's output into the Any input to place this node inline at "
                "the end of the workflow; leave it disconnected to run as a standalone output node."
            ),
            inputs=[
                io.String.Input(id="basalt_api", display_name="api url", default=DEFAULT_BASALT_API),
                io.AnyType.Input("any", display_name="any", optional=True,
                                 tooltip="Wire the last generation node's output here (SaveImage, VHS Combine, Preview, ...) so this node runs after the workflow finishes."),
            ],
            outputs=[
                io.Boolean.Output("success"),
                io.String.Output("result"),
            ],
            is_output_node=True,
        )

    @classmethod
    def fingerprint_inputs(cls, basalt_api, any=None):
        """Re-run every time: the model's sleep state is outside ComfyUI's view, and a cached
        result would skip the wake."""
        import uuid
        return str(uuid.uuid4())

    @classmethod
    async def execute(cls, basalt_api, any=None) -> io.NodeOutput:
        api = basalt_api.rstrip("/")
        status, code, detail = await _control(api, "/wake")
        if status == "awake" and code == 200:
            msg = "awake — GPU reclaimed"
            return io.NodeOutput(True, msg, ui=ui.PreviewText(msg))
        if status == "busy":
            msg = "busy — another model is swapping, unloading or serving a request; retry"
            return io.NodeOutput(False, msg, ui=ui.PreviewText(msg))
        if status == "unsupported":
            msg = "unsupported — this engine cannot be woken (the driver cannot suspend a process)"
            return io.NodeOutput(False, msg, ui=ui.PreviewText(msg))
        if status == "not loaded":
            msg = "not loaded — no Basalt model loaded; nothing to wake"
            return io.NodeOutput(True, msg, ui=ui.PreviewText(msg))
        msg = detail or f"/wake failed ({code}): status {status!r}"
        return io.NodeOutput(False, msg, ui=ui.PreviewText(msg))


class BasaltToolsExtension(ComfyExtension):
    async def get_node_list(self) -> list[type[io.ComfyNode]]:
        return [BasaltUnloader, BasaltSleep, BasaltWake]