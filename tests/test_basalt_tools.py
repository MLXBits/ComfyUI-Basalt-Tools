"""Contract tests for the Basalt Tools node pack.

Mocks the HTTP boundary (no live Basalt server) and exercises the pack's
user-visible contract: origin normalization, trust-list/auth binding, redirect
validation, control-reply handling, per-node return values and `any`
passthrough, schema declarations, and the uuid no-caching fingerprint.

Runs against the real comfy_api.latest (the fork venv), so schema assertions
read ComfyUI's actual Schema/Input/Output/NodeOutput objects.
"""
import asyncio
import importlib.util
import sys
from pathlib import Path
from unittest import mock

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
COMFYUI_ROOT = Path(__file__).resolve().parents[3]
NODES_PY = REPO_ROOT / "nodes.py"
BS = chr(92)  # backslash, built by codepoint to stay transit-safe
JSON_HDRS = {"Content-Type": "application/json"}

# Ensure the ComfyUI fork root is importable so `from comfy_api.latest import ...`
# inside nodes.py resolves regardless of pytest's cwd/rootdir.
if str(COMFYUI_ROOT) not in sys.path:
    sys.path.insert(0, str(COMFYUI_ROOT))


def _load_nodes():
    spec = importlib.util.spec_from_file_location("bt_nodes_under_test", NODES_PY)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def nodes():
    return _load_nodes()


class FakeResponse:
    """Stand-in for requests.Response at the HTTP boundary."""

    def __init__(self, status_code=200, json_body=None, text="", headers=None, raise_json=False):
        self.status_code = status_code
        self._json_body = json_body
        self.text = text
        self.headers = headers if headers is not None else {}
        self._raise_json = raise_json

    def json(self):
        if self._raise_json:
            raise ValueError("no json body")
        return self._json_body


# --- _origin ---------------------------------------------------------------

def test_origin_lowercases_and_defaults_port(nodes):
    assert nodes._origin("http://Example.COM:8080/path") == "http://example.com:8080"
    assert nodes._origin("http://host") == "http://host:80"
    assert nodes._origin("https://host") == "https://host:443"
    assert nodes._origin("http://host:80/x") == "http://host:80"


# --- _trusted --------------------------------------------------------------

def test_trusted_membership_and_normalization(nodes, monkeypatch):
    monkeypatch.setenv(nodes.TRUSTED_ORIGINS_ENV, "http://127.0.0.1:8090, http://quistis.lan")
    assert nodes._trusted("http://127.0.0.1:8090/sleep") is True
    assert nodes._trusted("http://quistis.lan:80/wake") is True   # default port normalized
    assert nodes._trusted("http://evil.example:8090/") is False


def test_trusted_empty_trusts_nothing(nodes, monkeypatch):
    monkeypatch.delenv(nodes.TRUSTED_ORIGINS_ENV, raising=False)
    assert nodes._trusted("http://127.0.0.1:8090") is False


def test_trusted_rejects_authority_backslash(nodes, monkeypatch):
    monkeypatch.setenv(nodes.TRUSTED_ORIGINS_ENV, "http://127.0.0.1:8090")
    # backslash in the authority: urlsplit keeps it in netloc, urllib3 ends authority there
    assert nodes._trusted("http://attacker.example" + BS + "@127.0.0.1:8090") is False
    # backslash in the path is harmless and does not trigger the guard
    assert nodes._trusted("http://127.0.0.1:8090/a" + BS + "b") is True


# --- _auth_headers ----------------------------------------------------------

def test_auth_headers_only_when_key_and_trusted(nodes, monkeypatch):
    monkeypatch.setenv(nodes.API_KEY_ENV, "  abc123  ")
    monkeypatch.setenv(nodes.TRUSTED_ORIGINS_ENV, "http://127.0.0.1:8090")
    expected = "".join(chr(c) for c in (97, 98, 99, 49, 50, 51))  # abc123
    assert nodes._auth_headers("http://127.0.0.1:8090/sleep") == {"x-api-key": expected}
    assert nodes._auth_headers("http://evil.example:8090/") == {}


def test_auth_headers_omitted_without_key(nodes, monkeypatch):
    monkeypatch.delenv(nodes.API_KEY_ENV, raising=False)
    monkeypatch.setenv(nodes.TRUSTED_ORIGINS_ENV, "http://127.0.0.1:8090")
    assert nodes._auth_headers("http://127.0.0.1:8090") == {}


def test_auth_headers_omitted_when_untrusted(nodes, monkeypatch):
    monkeypatch.setenv(nodes.API_KEY_ENV, "k")
    monkeypatch.delenv(nodes.TRUSTED_ORIGINS_ENV, raising=False)
    assert nodes._auth_headers("http://127.0.0.1:8090") == {}


# --- _trusted_request -------------------------------------------------------

def test_trusted_request_follows_trusted_redirect(nodes, monkeypatch):
    monkeypatch.setenv(nodes.TRUSTED_ORIGINS_ENV, "http://127.0.0.1:8090")
    monkeypatch.setenv(nodes.API_KEY_ENV, "k")
    seen = []

    def fake_request(method, url, **kw):
        seen.append(url)
        if url == "http://127.0.0.1:8090/first":
            return FakeResponse(302, headers={"Location": "/second"}, text="")
        return FakeResponse(200, json_body={"ok": True}, text="")

    with mock.patch.object(nodes.requests, "request", side_effect=fake_request):
        r = nodes._trusted_request("GET", "http://127.0.0.1:8090/first")
    assert r.status_code == 200
    assert seen == ["http://127.0.0.1:8090/first", "http://127.0.0.1:8090/second"]


def test_trusted_request_stops_at_untrusted_redirect(nodes, monkeypatch):
    monkeypatch.setenv(nodes.TRUSTED_ORIGINS_ENV, "http://127.0.0.1:8090")

    def fake_request(method, url, **kw):
        return FakeResponse(302, headers={"Location": "http://evil.example:8090/x"}, text="")

    with mock.patch.object(nodes.requests, "request", side_effect=fake_request):
        r = nodes._trusted_request("GET", "http://127.0.0.1:8090/first")
    assert r.status_code == 302  # not followed


def test_trusted_request_respects_max_hops(nodes, monkeypatch):
    monkeypatch.setenv(nodes.TRUSTED_ORIGINS_ENV, "http://127.0.0.1:8090")
    count = []

    def fake_request(method, url, **kw):
        count.append(url)
        return FakeResponse(302, headers={"Location": "/hop"}, text="")

    with mock.patch.object(nodes.requests, "request", side_effect=fake_request):
        r = nodes._trusted_request("GET", "http://127.0.0.1:8090/start", max_hops=2)
    assert len(count) == 3  # start + 2 hops, then stops
    assert r.status_code == 302


# --- _error_text ------------------------------------------------------------

def test_error_text_extracts_api_message(nodes):
    r = FakeResponse(400, json_body={"error": {"message": "bad model"}}, text="raw")
    assert nodes._error_text(r) == "bad model"


def test_error_text_falls_back_to_body_text(nodes):
    r = FakeResponse(500, text="server exploded", raise_json=True)
    assert nodes._error_text(r) == "server exploded"


def test_error_text_401_hint_when_key_unset(nodes, monkeypatch):
    monkeypatch.delenv(nodes.API_KEY_ENV, raising=False)
    r = FakeResponse(401, text="unauthorized", raise_json=True)
    assert "BASALT_API_KEY is not set" in nodes._error_text(r)


# --- _control ---------------------------------------------------------------

def test_control_returns_status(nodes):
    with mock.patch.object(nodes, "_trusted_request",
                           return_value=FakeResponse(200, json_body={"status": "asleep"}, text="")):
        status, code, detail = asyncio.run(nodes._control("http://127.0.0.1:8090", "/sleep"))
    assert (status, code, detail) == ("asleep", 200, "")


def test_control_malformed_body_is_none_status(nodes):
    with mock.patch.object(nodes, "_trusted_request",
                           return_value=FakeResponse(200, json_body={"nope": 1}, text="")):
        status, code, detail = asyncio.run(nodes._control("http://127.0.0.1:8090", "/sleep"))
    assert status is None
    assert code == 200


def test_control_swallows_exception(nodes):
    with mock.patch.object(nodes, "_trusted_request", side_effect=RuntimeError("boom")):
        status, code, detail = asyncio.run(nodes._control("http://127.0.0.1:8090", "/wake"))
    assert status is None and code is None
    assert "boom" in detail


# --- Sleep.execute ----------------------------------------------------------

@pytest.mark.parametrize("reply,success,fragment", [
    ({"status": "asleep"}, True, "asleep"),
    ({"status": "busy"}, False, "busy"),
    ({"status": "unsupported"}, False, "unsupported"),
    ({"status": "not loaded"}, True, "not loaded"),
    ({"status": "no ram"}, False, "no ram"),
])
def test_sleep_execute_branches(nodes, reply, success, fragment):
    with mock.patch.object(nodes, "_trusted_request",
                           return_value=FakeResponse(200, json_body=reply, text="")):
        out = asyncio.run(nodes.BasaltSleep.execute("http://127.0.0.1:8090", "passthru"))
    assert out.args[0] is success
    assert fragment in out.args[1]
    assert out.args[2] == "passthru"          # any forwarded unchanged
    assert out.ui.value == out.args[1]        # Preview as Text mirrors result


def test_sleep_execute_fallback_on_unknown_status(nodes):
    with mock.patch.object(nodes, "_trusted_request",
                           return_value=FakeResponse(500, json_body={"status": "weird"}, text="")):
        out = asyncio.run(nodes.BasaltSleep.execute("http://127.0.0.1:8090", None))
    assert out.args[0] is False
    assert "weird" in out.args[1]


# --- Wake.execute ------------------------------------------------------------

@pytest.mark.parametrize("reply,success,fragment", [
    ({"status": "awake"}, True, "awake"),
    ({"status": "busy"}, False, "busy"),
    ({"status": "unsupported"}, False, "unsupported"),
    ({"status": "not loaded"}, True, "not loaded"),
])
def test_wake_execute_branches(nodes, reply, success, fragment):
    with mock.patch.object(nodes, "_trusted_request",
                           return_value=FakeResponse(200, json_body=reply, text="")):
        out = asyncio.run(nodes.BasaltWake.execute("http://127.0.0.1:8090", "ignored"))
    assert out.args[0] is success
    assert fragment in out.args[1]
    assert len(out.args) == 2                 # Wake is terminal: no any passthrough
    assert out.ui.value == out.args[1]


# --- Unloader.execute --------------------------------------------------------

def _models_reply(*ids_and_status):
    return {"data": [{"id": i, "status": {"value": s}} for i, s in ids_and_status]}


def test_unloader_unloads_held_models(nodes):
    replies = [
        FakeResponse(200, json_body=_models_reply(("m1", "loaded"), ("m2", "loaded")), text=""),
        FakeResponse(200, json_body={"status": "unloaded"}, text="", headers=JSON_HDRS),
        FakeResponse(200, json_body={"status": "unloaded"}, text="", headers=JSON_HDRS),
    ]
    with mock.patch.object(nodes, "_trusted_request", side_effect=replies):
        out = asyncio.run(nodes.BasaltUnloader.execute("http://127.0.0.1:8090", "", "pt"))
    assert out.args[0] is True
    assert "'m1' → OK" in out.args[1]
    assert "'m2' → OK" in out.args[1]
    assert out.args[2] == "pt"


def test_unloader_skips_excluded(nodes):
    replies = [
        FakeResponse(200, json_body=_models_reply(("keep", "loaded"), ("drop", "loaded")), text=""),
        FakeResponse(200, json_body={"status": "unloaded"}, text="", headers=JSON_HDRS),
    ]
    with mock.patch.object(nodes, "_trusted_request", side_effect=replies):
        out = asyncio.run(nodes.BasaltUnloader.execute("http://127.0.0.1:8090", "drop\n", "pt"))
    assert "'drop' → SKIPPED" in out.args[1]
    assert "'keep' → OK" in out.args[1]


def test_unloader_no_models_loaded(nodes):
    with mock.patch.object(nodes, "_trusted_request",
                           return_value=FakeResponse(200, json_body=_models_reply(), text="")):
        out = asyncio.run(nodes.BasaltUnloader.execute("http://127.0.0.1:8090", "", "pt"))
    assert out.args[0] is True
    assert "No Basalt models loaded" in out.args[1]


def test_unloader_not_loaded_is_noop(nodes):
    replies = [
        FakeResponse(200, json_body=_models_reply(("m1", "loaded")), text=""),
        FakeResponse(200, json_body={"status": "not loaded"}, text="", headers=JSON_HDRS),
    ]
    with mock.patch.object(nodes, "_trusted_request", side_effect=replies):
        out = asyncio.run(nodes.BasaltUnloader.execute("http://127.0.0.1:8090", "", "pt"))
    assert out.args[0] is True
    assert "already unloaded (no-op)" in out.args[1]


def test_unloader_busy_is_failure(nodes):
    replies = [
        FakeResponse(200, json_body=_models_reply(("m1", "loaded")), text=""),
        FakeResponse(409, json_body={"error": {"message": "model_busy"}}, text=""),
    ]
    with mock.patch.object(nodes, "_trusted_request", side_effect=replies):
        out = asyncio.run(nodes.BasaltUnloader.execute("http://127.0.0.1:8090", "", "pt"))
    assert out.args[0] is False
    assert "BUSY" in out.args[1]


def test_unloader_malformed_data_raises_to_error(nodes):
    with mock.patch.object(nodes, "_trusted_request",
                           return_value=FakeResponse(200, json_body={"nope": 1}, text="")):
        out = asyncio.run(nodes.BasaltUnloader.execute("http://127.0.0.1:8090", "", "pt"))
    assert out.args[0] is False
    assert "error" in out.args[1].lower()


# --- schema declarations -----------------------------------------------------

def test_schema_node_ids_and_output_order(nodes):
    u = nodes.BasaltUnloader.define_schema()
    s = nodes.BasaltSleep.define_schema()
    w = nodes.BasaltWake.define_schema()
    assert u.node_id == "ComfyUI-basalt-Unloader"      # preserved for saved workflows
    assert s.node_id == "ComfyUI-Basalt-Tools/Sleep"
    assert w.node_id == "ComfyUI-Basalt-Tools/Wake"
    assert [o.id for o in u.outputs] == ["success", "result", "any"]
    assert [o.id for o in s.outputs] == ["success", "result", "any"]
    assert [o.id for o in w.outputs] == ["success", "result"]   # Wake terminal, no any
    assert all(x.is_output_node for x in (u, s, w))
    assert all(x.category == "system/VRAM" for x in (u, s, w))


def test_schema_any_input_optional(nodes):
    for cls in (nodes.BasaltUnloader, nodes.BasaltSleep, nodes.BasaltWake):
        s = cls.define_schema()
        any_in = [i for i in s.inputs if i.id == "any"]
        assert len(any_in) == 1
        assert any_in[0].optional is True


# --- no-caching fingerprint --------------------------------------------------

def test_fingerprint_inputs_never_repeats(nodes):
    assert nodes.BasaltUnloader.fingerprint_inputs("http://x", "", None) != \
           nodes.BasaltUnloader.fingerprint_inputs("http://x", "", None)
    assert nodes.BasaltSleep.fingerprint_inputs("http://x", None) != \
           nodes.BasaltSleep.fingerprint_inputs("http://x", None)
    assert nodes.BasaltWake.fingerprint_inputs("http://x", None) != \
           nodes.BasaltWake.fingerprint_inputs("http://x", None)


# --- extension registration -------------------------------------------------

def test_extension_lists_three_nodes(nodes):
    ext = nodes.BasaltToolsExtension()
    listed = asyncio.run(ext.get_node_list())
    assert listed == [nodes.BasaltUnloader, nodes.BasaltSleep, nodes.BasaltWake]