"""Passive status projection from the observer's turn events and snapshots.

The panel needs no resident database or live LLM port. Older hosts that
offer status ports still use them when no native facts have been received.
"""

from __future__ import annotations

from pal.foundation.diagnostics import exception_reason, diagnostic_reason, public_diagnostics

from oled_panel_link import UnixEndpoint, WebSocketEndpoint, load_remote

import asyncio
import json
import os
import signal
import socket
import subprocess
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

from pal.core.module_registry import MODULE_TIER_DETACHABLE, ModuleHandle
from pal.core.core_events import MODEL_CHANGED, RUNTIME_SNAPSHOT, TURN_TOOL_CALL_FAILED
from pal.core.turn_events import (
    TURN_END,
    TURN_START,
    TURN_TOOL_CALL_AFTER,
    TURN_TOOL_CALL_BEFORE,
    TurnEvent,
)
from pal.execution.tool_facade import ToolGuidance
from pal.shared import (
    INTROSPECTION_NAMESPACE,
    IntrospectionCall,
    IntrospectionResult,
    RuntimeStatus,
    capability_action,
    capability_node,
)
from pal.shared.result_rendering import render_titled_structured_for_llm

if TYPE_CHECKING:
    from pal.core.main_context import MainContext

ACTIVITY_WORKING = "WORKING"
ACTIVITY_IDLE = "IDLE"


def _tool_label(event: TurnEvent) -> str:
    """Short label for the tool currently in flight, for the board's top line."""
    name = str(event.get("tool_name") or "").strip()
    component = str(event.get("component") or "").strip()
    # ``call_tool`` wraps every indirect capability, so its ``component`` holds
    # the real name (e.g. ``run_shell``); direct tools report it in ``tool_name``.
    if name == "call_tool" and component:
        return component
    return name or component

# Nathan's timezone. The host runs Europe/London while his day runs on
# Asia/Shanghai -- which is also what every proactive schedule declares.
PAL_TIMEZONE = "Asia/Shanghai"


# --------------------------------------------------------------------------- #
# Status composition (ported from the runtime's own /status inputs)            #
# --------------------------------------------------------------------------- #


def _short_tokens(value: int) -> str:
    if value >= 1_000_000:
        return f"{value / 1_000_000:.0f}M"
    if value >= 1_000:
        return f"{value / 1_000:.1f}k"
    return str(value)


def _format_due(due: Any) -> str:
    text = str(due or "").strip()
    if not text:
        return ""
    try:
        moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return ""
    if moment.tzinfo is not None:
        try:
            moment = moment.astimezone(ZoneInfo(PAL_TIMEZONE))
        except Exception:
            moment = moment.astimezone()
    return moment.strftime("%H:%M")


def _next_due_label(manager: Any) -> str:
    """``HH:MM label`` for the soonest enabled proactive task, or empty."""
    registered = getattr(manager, "registered", None)
    schedule = getattr(manager, "schedule_engine", None)
    if not isinstance(registered, dict) or schedule is None:
        return ""
    candidates: list[tuple[str, str]] = []
    for proactive_id, definition in registered.items():
        if not bool(getattr(definition, "enabled", False)):
            continue
        try:
            due = schedule.next_due_at(str(proactive_id))
        except Exception:
            continue
        stamp = _format_due(due)
        if stamp:
            candidates.append((stamp, str(proactive_id)))
    if not candidates:
        return ""
    stamp, proactive_id = min(candidates)
    return f"{stamp} {proactive_id.split('-')[-1]}"[:16]


def _usage(fields: dict, active_row: dict, context_window: int, requests: int | None):
    latest_input = max(0, int(active_row.get("latest_input_tokens") or 0))
    latest_output = max(0, int(active_row.get("latest_output_tokens") or 0))
    reported = bool(active_row.get("latest_usage_reported"))
    responses = max(
        0, int(active_row.get("latest_provider_response_count") or 0)
    )
    if context_window > 0 and reported and responses == 1:
        used = latest_input + latest_output
        fields["ctx"] = (
            f"{_short_tokens(used)}/{_short_tokens(context_window)} "
            f"{used / context_window:.0%}"
        )
    elif context_window > 0:
        fields["ctx"] = f"-/{_short_tokens(context_window)}"
    # The /status "By endpoint" figure: cache reads over every reported
    # input token on the active endpoint since process start. An endpoint
    # with no reported input yet has no ratio -- not 0%.
    endpoint_input = max(0, int(active_row.get("input_tokens") or 0))
    ratio = active_row.get("cache_hit_rate")
    if (
        ("input_tokens" not in active_row or endpoint_input > 0)
        and isinstance(ratio, (int, float))
        and 0 <= ratio <= 1
    ):
        fields["cache"] = f"{ratio:.0%}"
        fields["cache_precise"] = f"{ratio:.2%}"
    if requests is not None:
        fields["requests"] = str(int(requests))


def compose_status(
    context: Any, *, activity: str, tool: str = "", rounds: str = "", model: dict | None = None
) -> dict[str, str]:
    """Build the board's status fields from the runtime ports.

    Every lookup is optional and guarded: a broken port degrades one field
    instead of taking the panel down.
    """
    ports = getattr(context, "port_registry", None) or {}
    fields: dict[str, str] = {
        "activity": activity,
        "tool": tool,
        "rounds": rounds,
        "model": "",
        "think": "",
        "ctx": "",
        "cache": "",
        "cache_precise": "",
        "requests": "",
        "next": "",
    }

    llm = ports.get("llm:llm")
    if model is not None:
        fields["model"] = str(model.get("model_id") or "")
        fields["think"] = str(model.get("effort") or "")
        _usage(fields, model, int(model.get("context_window") or 0), model.get("successful_request_count"))
    elif llm is not None:
        endpoint_id = ""
        try:
            think_status = llm.thinking_status()
        except Exception:
            think_status = {}
        if isinstance(think_status, dict):
            endpoint_id = str(think_status.get("endpoint_id") or "")
            fields["model"] = str(think_status.get("model_id") or "")
            fields["think"] = str(think_status.get("current") or "")

        context_window = 0
        try:
            endpoint = llm.active_endpoint()
        except Exception:
            endpoint = None
        if endpoint is not None:
            context_window = max(0, int(getattr(endpoint, "context_window", 0) or 0))
            if not fields["model"]:
                fields["model"] = str(getattr(endpoint, "model_id", "") or "")
            if not endpoint_id:
                endpoint_id = str(getattr(endpoint, "endpoint_id", "") or "")

        try:
            usage = llm.usage_snapshot()
        except Exception:
            usage = {}
        if isinstance(usage, dict):
            rows = [
                row for row in (usage.get("by_endpoint") or []) if isinstance(row, dict)
            ]
            active_row = next(
                (row for row in rows if str(row.get("endpoint_id") or "") == endpoint_id),
                {},
            )
            _usage(fields, active_row, context_window, usage.get("successful_request_count"))

    manager = ports.get("proactive:proactive_manager")
    if manager is not None:
        fields["next"] = _next_due_label(manager)

    return fields


# --------------------------------------------------------------------------- #
# Sidecar transport                                                            #
# --------------------------------------------------------------------------- #


def _as_endpoint(target: Any) -> UnixEndpoint | WebSocketEndpoint:
    """Accept either a configured endpoint or a bare socket path."""
    if isinstance(target, (UnixEndpoint, WebSocketEndpoint)):
        return target
    return UnixEndpoint(Path(target))


def _send_payload(
    target: Any, payload: dict[str, Any], *, timeout: float = 2.0
) -> str:
    return _as_endpoint(target).request(payload, timeout=timeout)


def _read_snapshot(target: Any, *, timeout: float = 1.5) -> dict[str, Any]:
    raw = _send_payload(target, {"kind": "snapshot"}, timeout=timeout)
    try:
        payload = json.loads(raw)
    except ValueError:
        return {"error": diagnostic_reason(raw)}
    return payload if isinstance(payload, dict) else {"raw": raw}


def _sidecar_is_alive(target: Any) -> bool:
    return _as_endpoint(target).alive()


@dataclass
class OledStatusSidecarManager:
    plugin_dir: Path
    process: subprocess.Popen | None = None
    state_root: Path | None = None

    @property
    def sidecar_script(self) -> Path:
        return self.plugin_dir / "sidecar.py"

    @property
    def sidecar_dir(self) -> Path:
        return (self.state_root or self.plugin_dir.parent.parent.parent) / "data" / "oled_status"

    @property
    def sidecar_socket(self) -> Path:
        return self.sidecar_dir / "oled.sock"

    @property
    def remote(self) -> WebSocketEndpoint | None:
        """The LAN panel configured in remote.json, if any."""
        return load_remote(self.sidecar_dir)

    @property
    def endpoint(self) -> UnixEndpoint | WebSocketEndpoint:
        return self.remote or UnixEndpoint(self.sidecar_socket)

    def ensure_running(self) -> str:
        remote = self.remote
        if remote is not None:
            # The panel lives on another machine; never spawn a local one.
            if remote.alive():
                return "remote_running"
            return f"ERR: remote sidecar unreachable ({remote.url})"
        if _sidecar_is_alive(self.sidecar_socket):
            return "already_running"
        self._stop_orphaned()
        if not self.sidecar_script.exists():
            return f"ERR: sidecar script not found at {self.sidecar_script}"
        self.sidecar_dir.mkdir(parents=True, exist_ok=True)
        stderr_log = self.sidecar_dir / "sidecar_stderr.log"
        self.process = subprocess.Popen(
            [
                "/usr/bin/python3",
                str(self.sidecar_script),
                "--sidecar-dir",
                str(self.sidecar_dir),
                "--timezone",
                PAL_TIMEZONE,
            ],
            stdout=subprocess.DEVNULL,
            stderr=open(stderr_log, "a"),
        )
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            if _sidecar_is_alive(self.sidecar_socket):
                return "started"
            time.sleep(0.1)
        return "ERR: sidecar did not start within timeout"

    def stop_sync(self) -> None:
        if self.remote is not None:
            # A peer's panel is not ours to stop.
            return
        if _sidecar_is_alive(self.sidecar_socket):
            _send_payload(self.sidecar_socket, {"kind": "quit"}, timeout=1.0)
        process = self.process
        if process is None:
            return
        try:
            process.wait(timeout=3.0)
        except subprocess.TimeoutExpired:
            try:
                process.terminate()
                process.wait(timeout=1.0)
            except Exception:
                try:
                    process.kill()
                except Exception:
                    pass
        finally:
            self.process = None

    async def shutdown_async(self) -> None:
        await asyncio.to_thread(self.stop_sync)

    def _stop_orphaned(self) -> None:
        if self.sidecar_socket.exists() and not _sidecar_is_alive(self.sidecar_socket):
            try:
                self.sidecar_socket.unlink()
            except Exception:
                pass


# --------------------------------------------------------------------------- #
# Turn bridge                                                                  #
# --------------------------------------------------------------------------- #


class OledTurnSubscriber:
    """Forwards a status snapshot whenever Pal's activity changes."""

    def __init__(self, endpoint: Any, context: Any) -> None:
        self._endpoint = endpoint
        self._context = context
        self.activity = ACTIVITY_IDLE
        self.tool = ""
        self.rounds = 0
        self._last_tool = ""
        self._last_turn_rounds: int | None = None
        self._turn_request_baseline: int | None = None
        self._model: dict | None = None
        self._active: dict[str, tuple[int, dict[str, str]]] = {}
        self.last_response = ""
        self.last_push_at = 0.0

    def __call__(self, topic: str, event: TurnEvent) -> None:
        if isinstance(event.get("model"), dict):
            self._model = event["model"]
        if topic == RUNTIME_SNAPSHOT:
            self._active.clear()
            for row in event.get("turns", ()):
                tool = row.get("tool") or {}
                calls = {tool["call_id"]: _tool_label(tool)} if tool.get("call_id") else {}
                self._active[row["turn_id"]] = (row.get("round", 0), calls)
        elif topic == MODEL_CHANGED:
            pass
        elif event.get("turn_id") and type(event.get("round")) is int:
            turn = event["turn_id"]
            if topic == TURN_END:
                self._last_turn_rounds = event["round"]
                self._active.pop(turn, None)
            else:
                current_round, calls = self._active.get(turn, (0, {}))
                if topic == TURN_TOOL_CALL_BEFORE:
                    self._last_tool = calls[event["call_id"]] = _tool_label(event)
                elif topic in (TURN_TOOL_CALL_AFTER, TURN_TOOL_CALL_FAILED):
                    # A terminal receipt cannot revive a turn cleared by a snapshot.
                    if turn not in self._active:
                        return
                    calls.pop(event.get("call_id"), None)
                self._active[turn] = (max(current_round, event["round"]), calls)
        else:
            self._legacy_event(topic, event)
            return
        self.activity = ACTIVITY_WORKING if self._active else ACTIVITY_IDLE
        self.rounds, calls = next(reversed(self._active.values()), (0, {}))
        self.tool = next(reversed(calls.values()), "")
        self.push()

    def _legacy_event(self, topic: str, event: TurnEvent) -> None:
        if topic == TURN_START:
            self.activity = ACTIVITY_WORKING
            self.tool = ""
            # A "round" is one LLM round-trip. Core emits no per-round event, so
            # we baseline the lifetime request counter here and diff it per push.
            self._turn_request_baseline = self._llm_request_count()
        elif topic == TURN_END:
            if self._turn_request_baseline is not None:
                self._last_turn_rounds = self._completed_rounds(self._turn_request_baseline)
            self.activity = ACTIVITY_IDLE
            self.tool = ""
            self._turn_request_baseline = None
        elif topic == TURN_TOOL_CALL_BEFORE:
            # Refines the board from once-per-turn to once-per-tool-call. Core
            # emits this per call, not per round: a pure reasoning round still
            # just shows WORKING.
            self.activity = ACTIVITY_WORKING
            self.tool = _tool_label(event)
            if self.tool:
                self._last_tool = self.tool
        elif topic == TURN_TOOL_CALL_AFTER:
            self.tool = ""
        else:
            return
        self.push()

    def _llm_request_count(self) -> int:
        llm = (getattr(self._context, "port_registry", None) or {}).get("llm:llm")
        if llm is None:
            return 0
        try:
            usage = llm.usage_snapshot()
        except Exception:
            return 0
        return int(usage.get("successful_request_count") or 0) if isinstance(usage, dict) else 0

    def _completed_rounds(self, baseline: int) -> int:
        return max(0, self._llm_request_count() - baseline)

    def push(self) -> str:
        rounds = ""
        if self._active:
            rounds = str(self.rounds)
        elif self._turn_request_baseline is not None:
            self.rounds = self._completed_rounds(self._turn_request_baseline)
            rounds = str(self.rounds)
        else:
            self.rounds = 0
        fields = compose_status(
            self._context, activity=self.activity, tool=self.tool, rounds=rounds, model=self._model
        )
        # Keep the live fields empty on IDLE; the desktop mirror also shows history.
        fields["last_tool"] = self._last_tool
        fields["last_turn_rounds"] = (
            "" if self._last_turn_rounds is None else str(self._last_turn_rounds)
        )
        response = _send_payload(
            self._endpoint, {"kind": "status", "status": fields}
        )
        self.last_response = response
        self.last_push_at = time.time()
        return response


# --------------------------------------------------------------------------- #
# Plugin provider                                                              #
# --------------------------------------------------------------------------- #


@capability_node(
    namespace=INTROSPECTION_NAMESPACE,
    scope="module",
    kind="module",
    source="community:oled_status",
    target_kind="module",
)
@dataclass
class OledStatusProvider:
    module_id: str = "oled_status"
    mounted: bool = True
    degraded: bool = False
    subscriber: OledTurnSubscriber | None = None
    sidecar_manager: OledStatusSidecarManager | None = None
    turn_event_bus: Any | None = None
    main_context: Any | None = None
    turn_events_subscribed: bool = False

    def subscribe_turn_events(self) -> None:
        if self.turn_event_bus is None or self.subscriber is None:
            return
        for topic in (RUNTIME_SNAPSHOT, MODEL_CHANGED, TURN_TOOL_CALL_FAILED):
            self.turn_event_bus.subscribe(topic, self.subscriber)
        self.turn_event_bus.subscribe(TURN_START, self.subscriber)
        self.turn_event_bus.subscribe(TURN_END, self.subscriber)
        self.turn_event_bus.subscribe(TURN_TOOL_CALL_BEFORE, self.subscriber)
        self.turn_event_bus.subscribe(TURN_TOOL_CALL_AFTER, self.subscriber)
        self.turn_events_subscribed = True

    def unsubscribe_turn_events(self) -> None:
        if self.turn_event_bus is None or self.subscriber is None:
            self.turn_events_subscribed = False
            return
        for topic in (RUNTIME_SNAPSHOT, MODEL_CHANGED, TURN_TOOL_CALL_FAILED):
            self.turn_event_bus.unsubscribe(topic, self.subscriber)
        self.turn_event_bus.unsubscribe(TURN_START, self.subscriber)
        self.turn_event_bus.unsubscribe(TURN_END, self.subscriber)
        self.turn_event_bus.unsubscribe(TURN_TOOL_CALL_BEFORE, self.subscriber)
        self.turn_event_bus.unsubscribe(TURN_TOOL_CALL_AFTER, self.subscriber)
        self.turn_events_subscribed = False

    def push_status(self) -> str:
        if self.subscriber is None:
            return "ERR: no subscriber"
        return self.subscriber.push()

    @capability_action(
        namespace=INTROSPECTION_NAMESPACE,
        scope="module",
        action_name="status",
        aliases=("oled_status_status",),
        guidance=ToolGuidance(
            search_domain="display", search_domain_aliases=("oled", "status board"),
            search_domain_description="Passive hardware status boards and their displayed runtime fields.",
            search_terms=("screen", "board", "fields", "health", "status", "clock", "weather", "activity", "diagnose"),
            purpose="Inspect the passive OLED status board's sidecar health, current screen and displayed runtime fields.",
            use_when="live OLED board health, current screen, or displayed fields are needed",
            do_not_use_when="the request is to change what the board shows",
        ),
    )
    def status(self, call: IntrospectionCall) -> IntrospectionResult:
        socket_path = self.sidecar_manager.endpoint if self.sidecar_manager else None
        if socket_path is None:
            return IntrospectionResult(
                status=RuntimeStatus.ERROR,
                text="no sidecar manager",
                llm_text="OLED status sidecar not configured. Inspect the display attachment and its private sidecar stderr log.",
            )
        payload = _read_snapshot(socket_path)
        payload["sidecar_running"] = _sidecar_is_alive(socket_path)
        payload["activity"] = self.subscriber.activity if self.subscriber else ""
        payload["tool"] = self.subscriber.tool if self.subscriber else ""
        payload["rounds"] = self.subscriber.rounds if self.subscriber else ""
        payload["turn_events_subscribed"] = self.turn_events_subscribed
        return IntrospectionResult(
            status=RuntimeStatus.OK,
            text="oled status board",
            structured=payload,
            llm_text=render_titled_structured_for_llm("OLED status board", {
                **payload, **public_diagnostics({key: payload[key] for key in ("last_error", "error") if key in payload})}),
        )


def register_with_core(context: MainContext, *, plugin_dir: Path) -> ModuleHandle:
    sidecar_manager = OledStatusSidecarManager(plugin_dir=plugin_dir, state_root=getattr(context, "runtime_root", None))
    subscriber = OledTurnSubscriber(sidecar_manager.endpoint, context)
    provider = OledStatusProvider(
        subscriber=subscriber,
        sidecar_manager=sidecar_manager,
        turn_event_bus=context.turn_event_bus,
        main_context=context,
    )
    handle = ModuleHandle(
        module_id="oled_status",
        tier=MODULE_TIER_DETACHABLE,
        detachable=True,
        introspection_provider=provider,
        shutdown_sync=sidecar_manager.stop_sync,
        shutdown_async=sidecar_manager.shutdown_async,
    )
    context.register_module(handle)
    return handle
