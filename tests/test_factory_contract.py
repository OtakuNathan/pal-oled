from pathlib import Path
from types import SimpleNamespace
import importlib

from pal.plugins.contracts import PluginBuildContext


def test_status_projects_device_errors_without_changing_display_fields(monkeypatch):
    import json
    from pal.shared import IntrospectionCall
    plugin_dir = Path(__file__).parents[1] / 'oled_status'
    monkeypatch.syspath_prepend(str(plugin_dir))
    module = importlib.import_module('status_provider')
    report = 'Traceback (most recent call last):\n  File "private.py", line 7\nOSError: display disconnected'
    provider = module.OledStatusProvider(sidecar_manager=SimpleNamespace(endpoint=Path('/unused')))
    monkeypatch.setattr(module, '_send_payload', lambda *a, **k: json.dumps({
        'last_error': report, 'screen': {'error': 'visible user text'}}))
    result = provider.status(IntrospectionCall(name='status'))
    assert 'OSError: display disconnected' in result.llm_text
    assert 'Traceback' not in result.llm_text
    assert 'visible user text' in result.llm_text
    assert result.structured['last_error'] == report
    monkeypatch.setattr(module, '_send_payload', lambda *a, **k: report)
    result = provider.status(IntrospectionCall(name='status'))
    assert 'OSError: display disconnected' in result.llm_text
    assert 'Traceback' not in result.llm_text


def test_oled_factory_accepts_the_host_build_context_without_starting_hardware(monkeypatch, tmp_path):
    plugin_dir = Path(__file__).parents[1] / "oled_status"
    monkeypatch.syspath_prepend(str(plugin_dir))
    module = importlib.import_module("oled_status_runtime")
    bundle = module.build_plugin(PluginBuildContext(runtime_root=tmp_path, plugin_dir=plugin_dir))
    assert bundle.plugin_id == "oled_status"
    assert bundle.version == "0.1.0"
    # Building must not construct the sidecar manager: nothing touches hardware
    # until the host calls start().
    provider_module = importlib.import_module("status_provider")

    def _boom(*args, **kwargs):
        raise AssertionError("sidecar manager constructed during build_plugin")

    monkeypatch.setattr(provider_module, "OledStatusSidecarManager", _boom)
    module.build_plugin(PluginBuildContext(runtime_root=tmp_path, plugin_dir=plugin_dir))
    status = importlib.import_module("status_provider").compose_status(SimpleNamespace(), activity="idle")
    assert status["activity"] == "idle"
    assert all(isinstance(value, str) for value in status.values())


def test_board_shows_only_the_active_endpoints_lifetime_cache_ratio(monkeypatch):
    plugin_dir = Path(__file__).parents[1] / "oled_status"
    monkeypatch.syspath_prepend(str(plugin_dir))
    compose_status = importlib.import_module("status_provider").compose_status
    selected = "a"
    llm = SimpleNamespace(
        thinking_status=lambda: {"endpoint_id": selected},
        active_endpoint=lambda: None,
        usage_snapshot=lambda: {
            # Process-wide figures must never leak into the per-endpoint field.
            "token_cache_ratio": 0.91,
            "cache_hit_rate": 0.91,
            "by_endpoint": [
                # A reported zero over real input is shown as 0%.
                {"endpoint_id": "a", "input_tokens": 1000, "cache_hit_rate": 0.0},
                {"endpoint_id": "b", "input_tokens": 1000, "cache_hit_rate": 0.625},
                # No reported input yet: no ratio, even if a latest figure exists.
                {
                    "endpoint_id": "c",
                    "input_tokens": 0,
                    "cache_hit_rate": 0.0,
                    "latest_token_cache_ratio": 0.95,
                },
            ],
        },
    )
    context = SimpleNamespace(port_registry={"llm:llm": llm})
    cases = (("a", "0%", "0.00%"), ("b", "62%", "62.50%"), ("c", "", ""), ("new", "", ""))
    for selected, expected, precise in cases:
        status = compose_status(context, activity="idle")
        assert status["cache"] == expected
        assert status["cache_precise"] == precise


def test_board_resyncs_usage_and_inflight_native_calls(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).parents[1] / "oled_status"))
    module = importlib.import_module("status_provider")
    sent = []
    monkeypatch.setattr(module, "_send_payload", lambda _ep, p: sent.append(p["status"]) or "ok")
    observer = module.OledTurnSubscriber(object(), SimpleNamespace())
    model = {
        "model_id": "offline", "effort": "high", "context_window": 4096,
        "latest_input_tokens": 100, "latest_output_tokens": 28,
        "latest_usage_reported": True, "latest_provider_response_count": 1,
        "input_tokens": 100, "cache_hit_rate": .75, "successful_request_count": 2,
    }
    observer(module.RUNTIME_SNAPSHOT, {"model": model, "turns": []})
    assert sent[-1]["ctx"] == "128/4.1k 3%"
    assert sent[-1]["cache"] == "75%"
    assert sent[-1]["requests"] == "2"

    observer(module.TURN_START, {"turn_id": "a", "round": 0})
    direct = {"turn_id": "a", "round": 2, "call_id": "1", "tool_name": "read_file"}
    indirect = dict(direct, call_id="2", tool_name="call_tool", component="list_targets")
    observer(module.TURN_TOOL_CALL_BEFORE, direct)
    observer(module.TURN_TOOL_CALL_BEFORE, indirect)
    assert sent[-1]["tool"] == "list_targets"
    observer(module.TURN_TOOL_CALL_AFTER, indirect)
    assert sent[-1]["tool"] == "read_file"
    observer(module.TURN_TOOL_CALL_FAILED, direct)
    assert sent[-1]["tool"] == ""
    assert sent[-1]["activity"] == "WORKING"

    replacement = {"turn_id": "b", "round": 3, "tool": {"call_id": "3", "tool_name": "man_tool"}}
    observer(module.RUNTIME_SNAPSHOT, {"model": model, "turns": [replacement]})
    assert sent[-1]["tool"] == "man_tool"
    assert sent[-1]["rounds"] == "3"
    observer(module.TURN_TOOL_CALL_AFTER, direct)
    observer(module.TURN_END, {"turn_id": "b", "round": 4})
    assert sent[-1]["activity"] == "IDLE"
    assert sent[-1]["last_turn_rounds"] == "4"
    assert sent[-1]["tool"] == sent[-1]["rounds"] == ""
