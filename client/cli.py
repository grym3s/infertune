"""radeontune-cli: a synchronous argparse CLI over the tunerd JSON-RPC
protocol (docs/PROTOCOL.md), for scripting and terminal use without the
GUI. Talks to the daemon with a plain `AsyncIpcClient` run for the
lifetime of a single command via `asyncio.run()`.

Exit codes:
    0  success
    1  the command ran but the daemon returned an error (or invalid input)
    2  could not connect to tunerd, or invalid command usage
"""

from __future__ import annotations

import argparse
import asyncio
import datetime
import json
import os
import sys
from typing import Any
from urllib.parse import urlsplit

from client.discovery import ListeningEndpoint
from client.campaign import finalise_campaign, load_campaign
from client.optimization import baseline_from_campaign
from client.regression import DEFAULT_DRIFT_THRESHOLD, DriftVerdict, compare, load_baseline, verdict_label
from client.report import _volatility_lines, write_report
from client.volatility import describe, volatile_settings
from client.headroom import assess_from_status
from client.models import ModelServerScanner
from client.workload_identity import WorkloadIdentity, build_workload_identity
from shared.profiles import BUILTIN_PROFILE_NAMES
from shared.protocol import (
    ERROR_UNSUPPORTED,
    ERROR_INCOMPATIBLE_PROTOCOL,
    JsonRpcError,
    METHOD_APPLY_PROFILE,
    METHOD_DAEMON_STATUS,
    METHOD_DELETE_PROFILE,
    METHOD_GET_LIMITS,
    METHOD_GET_STATE,
    METHOD_LIST_GPUS,
    METHOD_LIST_PROFILES,
    METHOD_SAVE_PROFILE,
    METHOD_SET_CLOCK_OFFSET,
    METHOD_SET_FAN_CURVE,
    METHOD_SET_FAN_MODE,
    METHOD_SET_POWER_CAP,
    METHOD_SET_VOLTAGE_OFFSET,
    METHOD_SHUTDOWN,
    METHOD_SUBSCRIBE,
    Profile,
    resolve_endpoint,
)

from .ipc_client import AsyncIpcClient, ConnectionClosed

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_CANNOT_CONNECT = 2
EXIT_USAGE = 2

#: docs/PROTOCOL.md error 1005: a mutation on a runtime-suspended GPU is
#: refused unless the request offers to wake it. The CLI offers that by
#: default (the operator typed the command), and `--no-wake` asks for the
#: refusal instead. The daemon does the resuming itself; this client only
#: asks for it, and reports what happened.
_NO_WAKE_FLAG = "--no-wake"
_NO_WAKE_HELP = (
    "refuse instead of resuming a runtime-suspended GPU: without this flag the "
    "daemon resumes the card itself (power/control=on) to apply the change, then "
    "releases the hold so it can suspend again"
)
_WOKE_NOTE = (
    "{gpu} was runtime-suspended: tunerd resumed it (power/control=on), applied this "
    "change, and released the hold so the card can suspend again"
)


def _launch_hint(socket_path: str, mock: bool) -> str:
    mode = "--mock" if mock else ""
    return (
        f"cannot connect to tunerd at {socket_path!r}. Launch it with:\n"
        f"  .venv/bin/python -m daemon.tunerd {mode}".rstrip()
        + "\nor pass --mock to this command to use the dev mock endpoint."
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="radeontune-cli", description="Command-line client for tunerd.")
    parser.add_argument("--mock", action="store_true", help="connect to the dev/--mock tunerd endpoint")
    parser.add_argument("--socket", default=None, help="IPC endpoint path override")
    parser.add_argument("--gpu", default=None, help="GPU id (defaults to the first GPU tunerd reports)")
    parser.add_argument("--json", action="store_true", help="emit machine-readable JSON instead of human text")

    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("status", help="show daemon status")
    sub.add_parser("gpus", help="list GPUs known to the daemon")

    p_tel = sub.add_parser("telemetry", help="show a telemetry sample (or stream with --follow)")
    p_tel.add_argument("--follow", action="store_true", help="stream telemetry until interrupted")
    p_tel.add_argument("--hz", type=float, default=1.0, help="sample rate in Hz when --follow is set (0.5..2.0)")

    p_set = sub.add_parser("set", help="apply a single tuning parameter")
    set_sub = p_set.add_subparsers(dest="set_target", required=True)
    p_set_power = set_sub.add_parser("power-cap", help="set the power cap in watts")
    p_set_power.add_argument("watts", type=float)
    p_set_volt = set_sub.add_parser("voltage-offset", help="set the voltage offset in mV")
    p_set_volt.add_argument("mv", type=int)
    p_set_clock = set_sub.add_parser("clock-offset", help="set the clock offset in MHz")
    p_set_clock.add_argument("mhz", type=int)
    p_set_fanmode = set_sub.add_parser("fan-mode", help="set the fan mode")
    p_set_fanmode.add_argument("mode", choices=["auto", "manual", "curve"])
    p_set_fanmode.add_argument("--pwm", type=int, default=None, help="manual pwm percent (mode=manual)")
    # Every `set` target mutates hardware, so every one of them carries the
    # wake option (docs/PROTOCOL.md 1005: the client must offer "wake and
    # apply"); the flag goes on the target parser so it can be written after
    # the value, e.g. `set power-cap 230 --no-wake`.
    for _target in (p_set_power, p_set_volt, p_set_clock, p_set_fanmode):
        _target.add_argument(_NO_WAKE_FLAG, dest="no_wake", action="store_true", help=_NO_WAKE_HELP)

    p_fan = sub.add_parser("fan", help="fan curve operations")
    fan_sub = p_fan.add_subparsers(dest="fan_action", required=True)
    p_fan_set = fan_sub.add_parser("curve-set", help="set the fan curve")
    p_fan_set.add_argument(
        "points",
        help="fan curve as temp:pwm pairs, comma-separated, e.g. '30:20,60:40,90:85'",
    )
    p_fan_set.add_argument(_NO_WAKE_FLAG, dest="no_wake", action="store_true", help=_NO_WAKE_HELP)
    fan_sub.add_parser("curve-show", help="show the current fan state")

    p_profile = sub.add_parser("profile", help="profile operations")
    profile_sub = p_profile.add_subparsers(dest="profile_action", required=True)
    profile_sub.add_parser("list", help="list builtin and saved profiles")
    p_profile_apply = profile_sub.add_parser("apply", help="apply a profile by name")
    p_profile_apply.add_argument("name")
    p_profile_apply.add_argument(_NO_WAKE_FLAG, dest="no_wake", action="store_true", help=_NO_WAKE_HELP)
    p_profile_save = profile_sub.add_parser("save", help="save the current GPU state as a named profile")
    p_profile_save.add_argument("name")
    p_profile_save.add_argument("--description", default="")
    p_profile_delete = profile_sub.add_parser("delete", help="delete a saved profile")
    p_profile_delete.add_argument("name")
    p_profile_export = profile_sub.add_parser("export", help="export a profile to a JSON file")
    p_profile_export.add_argument("name")
    p_profile_export.add_argument("path")
    p_profile_import = profile_sub.add_parser("import", help="import a profile from a JSON file")
    p_profile_import.add_argument("path")

    p_daemon = sub.add_parser("daemon", help="daemon lifecycle operations")
    daemon_sub = p_daemon.add_subparsers(dest="daemon_action", required=True)
    daemon_sub.add_parser("status", help="show daemon status (alias of top-level status)")
    daemon_sub.add_parser("shutdown", help="ask the daemon to shut down")

    p_workload = sub.add_parser("workload", help="read-only AI workload evidence")
    workload_sub = p_workload.add_subparsers(dest="workload_action", required=True)
    workload_sub.add_parser("discover", help="discover local model-server workload evidence")
    p_workload_inspect = workload_sub.add_parser("inspect", help="inspect one discovered model-server endpoint")
    p_workload_inspect.add_argument("endpoint", help="model-server endpoint URL")
    p_workload_headroom = workload_sub.add_parser("headroom", help="assess VRAM headroom from daemon evidence")
    p_workload_headroom.add_argument("--gpu", dest="workload_gpu", default=None, help="GPU id to assess")

    p_campaign = sub.add_parser("campaign", help="inspect saved AI campaign evidence")
    campaign_sub = p_campaign.add_subparsers(dest="campaign_action", required=True)
    p_campaign_show = campaign_sub.add_parser("show", help="show a saved campaign without a daemon")
    p_campaign_show.add_argument("path", help="campaign JSON path")
    p_campaign_report = campaign_sub.add_parser("report", help="write Markdown and HTML campaign reports")
    p_campaign_report.add_argument("path", help="campaign JSON path")
    p_campaign_report.add_argument("--out", required=True, help="report output directory")
    p_campaign_regression = campaign_sub.add_parser("regression", help="compare a campaign with an adopted baseline")
    p_campaign_regression.add_argument("path", help="campaign JSON path")
    p_campaign_regression.add_argument("--baseline-dir", default=None, help="baseline directory (default: sibling baselines directory)")

    return parser


def _fmt(obj: Any) -> str:
    return json.dumps(obj, indent=2, sort_keys=True)


async def _connect(args: argparse.Namespace) -> AsyncIpcClient:
    endpoint = args.socket or resolve_endpoint(args.mock)
    client = AsyncIpcClient(endpoint)
    await client.connect(timeout=5.0)
    return client


async def _first_gpu_id(client: AsyncIpcClient) -> str:
    gpus = await client.request(METHOD_LIST_GPUS)
    if not gpus:
        raise JsonRpcError(1001, "the daemon reports no GPUs")
    return gpus[0]["id"]


async def _resolve_gpu(client: AsyncIpcClient, args: argparse.Namespace) -> str:
    return args.gpu or await _first_gpu_id(client)


async def _require_gpu_operation(client: AsyncIpcClient, gpu: str, operation: str) -> None:
    """Honor an operation-specific daemon capability when one is advertised."""
    for item in await client.request(METHOD_LIST_GPUS):
        if item.get("id") != gpu:
            continue
        detail = (item.get("capabilities") or {}).get(operation)
        if isinstance(detail, dict) and detail.get("supported") is False:
            reason = detail.get("reason")
            suffix = f" ({reason})" if reason else ""
            raise JsonRpcError(ERROR_UNSUPPORTED, f"{operation}: unsupported by connected daemon{suffix}")
        return


def _print_state(state: dict, as_json: bool) -> None:
    if as_json:
        print(_fmt(state))
        return
    fan = state["fan"]
    print(f"gpu:              {state['gpu']}")
    print(f"power_cap_w:      {state['power_cap_w']}")
    print(f"voltage_offset_mv:{state['voltage_offset_mv']}")
    print(f"clock_offset_mhz: {state['clock_offset_mhz']}")
    print(f"fan:              mode={fan['mode']} pwm_pct={fan['pwm_pct']} curve={fan['curve']}")
    print(f"profile:          {state['profile']}")
    print(f"runtime_pm:       {state['runtime_pm']['status']}")
    print(f"stock:            {state['stock']}")


async def _was_asleep(client: AsyncIpcClient, gpu: str) -> bool:
    """Whether the daemon reports `gpu` runtime-suspended right now.

    Read-only, and PM-safe on the daemon side (a sleeping card is answered
    from its PM files without touching hwmon), so this cannot wake the card
    itself. It exists so a mutation that had to resume the card can say so on
    the terminal instead of waking the card silently: the daemon's own report
    of the wake is its log line, and this is the client's.
    """
    try:
        state = await client.request(METHOD_GET_STATE, {"gpu": gpu})
    except JsonRpcError:
        return False
    return (state.get("runtime_pm") or {}).get("status") == "suspended"


def _report_wake(gpu: str, was_asleep: bool, as_json: bool) -> None:
    """Print the wake note, only for human output: `--json` must stay parseable."""
    if was_asleep and not as_json:
        print(_WOKE_NOTE.format(gpu=gpu))


async def _cmd_status(client: AsyncIpcClient, args: argparse.Namespace) -> int:
    status = await client.request(METHOD_DAEMON_STATUS)
    if args.json:
        print(_fmt(status))
    else:
        info = client.last_daemon_info
        if info is not None and info.platform == "windows":
            print("platform:    Windows beta")
        print(f"driver:      {status['driver']}")
        print(f"uptime_s:    {status['uptime_s']:.1f}")
        print(f"connections: {status['connections']}")
        print(f"gpus:        {', '.join(status['gpus'])}")
        print(f"watchdog:    armed={status['watchdog']['armed']} last_event={status['watchdog']['last_event']}")
    return EXIT_OK


async def _cmd_gpus(client: AsyncIpcClient, args: argparse.Namespace) -> int:
    gpus = await client.request(METHOD_LIST_GPUS)
    binding = None
    if not gpus:
        status = await client.request(METHOD_DAEMON_STATUS)
        binding = status.get("driver_capability") if isinstance(status, dict) else None
    if args.json:
        print(_fmt(gpus))
    else:
        for gpu in gpus:
            print(f"{gpu['id']}  {gpu['name']}  driver={gpu['driver']} vram_mb={gpu['vram_mb']}")
            for operation, detail in sorted((gpu.get("capabilities") or {}).items()):
                if detail.get("supported") is False:
                    reason = detail.get("reason")
                    suffix = f" ({reason})" if reason else ""
                    print(f"  {operation}: unsupported by connected daemon{suffix}")
    if isinstance(binding, dict) and binding.get("supported") is False:
        reason = binding.get("reason")
        suffix = f" ({reason})" if reason else ""
        print(f"driver: unsupported by connected daemon{suffix}", file=sys.stderr if args.json else sys.stdout)
    return EXIT_OK


async def _cmd_telemetry(client: AsyncIpcClient, args: argparse.Namespace) -> int:
    gpu = await _resolve_gpu(client, args)
    await _require_gpu_operation(client, gpu, "telemetry")

    def _print_sample(sample: dict) -> None:
        if args.json:
            print(_fmt(sample))
            return
        temp = sample["temp_c"]
        clock = sample["clock_mhz"]
        print(
            f"ts={sample['ts']:.1f} awake={sample['awake']} "
            f"junction={temp['junction']} power_w={sample['power_w']} "
            f"fan_rpm={sample['fan_rpm']} gfx_mhz={clock['gfx']} busy_pct={sample['busy_pct']}"
        )

    if not args.follow:
        from shared.protocol import METHOD_GET_TELEMETRY

        sample = await client.request(METHOD_GET_TELEMETRY, {"gpu": gpu})
        _print_sample(sample)
        return EXIT_OK

    samples: list[dict] = []
    original_handler = client.on_notification

    def _on_notification(method: str, params: dict) -> None:
        if method == "telemetry" and params.get("gpu") == gpu:
            samples.append(params)
        if original_handler is not None:
            original_handler(method, params)

    client.on_notification = _on_notification
    await client.request(METHOD_SUBSCRIBE, {"gpu": gpu, "hz": max(0.5, min(2.0, args.hz))})
    try:
        while True:
            while samples:
                _print_sample(samples.pop(0))
            await asyncio.sleep(0.1)
    except (KeyboardInterrupt, asyncio.CancelledError):
        pass
    return EXIT_OK


async def _cmd_set(client: AsyncIpcClient, args: argparse.Namespace) -> int:
    gpu = await _resolve_gpu(client, args)
    operation = {"power-cap": "power", "voltage-offset": "voltage", "clock-offset": "clock", "fan-mode": "fan"}[args.set_target]
    await _require_gpu_operation(client, gpu, operation)
    # docs/PROTOCOL.md 1005: offer the wake the daemon needs, unless the
    # operator asked for the refusal with --no-wake.
    wake = not args.no_wake
    was_asleep = await _was_asleep(client, gpu) if wake else False
    if args.set_target == "power-cap":
        state = await client.request(METHOD_SET_POWER_CAP, {"gpu": gpu, "watts": args.watts, "wake": wake})
    elif args.set_target == "voltage-offset":
        state = await client.request(METHOD_SET_VOLTAGE_OFFSET, {"gpu": gpu, "mv": args.mv, "wake": wake})
    elif args.set_target == "clock-offset":
        state = await client.request(METHOD_SET_CLOCK_OFFSET, {"gpu": gpu, "mhz": args.mhz, "wake": wake})
    elif args.set_target == "fan-mode":
        params: dict[str, Any] = {"gpu": gpu, "mode": args.mode, "wake": wake}
        if args.pwm is not None:
            params["pwm_pct"] = args.pwm
        state = await client.request(METHOD_SET_FAN_MODE, params)
    else:
        raise AssertionError(f"unhandled set target {args.set_target!r}")
    _print_state(state, args.json)
    _report_wake(gpu, was_asleep, args.json)
    return EXIT_OK


def _parse_curve(text: str) -> list[list[float]]:
    points: list[list[float]] = []
    for pair in text.split(","):
        pair = pair.strip()
        if not pair:
            continue
        temp_str, pwm_str = pair.split(":")
        points.append([float(temp_str), float(pwm_str)])
    return points


async def _cmd_fan(client: AsyncIpcClient, args: argparse.Namespace) -> int:
    gpu = await _resolve_gpu(client, args)
    if args.fan_action == "curve-set":
        await _require_gpu_operation(client, gpu, "fan")
        points = _parse_curve(args.points)
        wake = not args.no_wake
        was_asleep = await _was_asleep(client, gpu) if wake else False
        state = await client.request(METHOD_SET_FAN_CURVE, {"gpu": gpu, "points": points, "wake": wake})
        _print_state(state, args.json)
        _report_wake(gpu, was_asleep, args.json)
    elif args.fan_action == "curve-show":
        state = await client.request(METHOD_GET_STATE, {"gpu": gpu})
        if args.json:
            print(_fmt(state["fan"]))
        else:
            fan = state["fan"]
            print(f"mode: {fan['mode']}")
            print(f"pwm_pct: {fan['pwm_pct']}")
            print(f"curve: {fan['curve']}")
    else:
        raise AssertionError(f"unhandled fan action {args.fan_action!r}")
    return EXIT_OK


async def _cmd_profile(client: AsyncIpcClient, args: argparse.Namespace) -> int:
    if args.profile_action == "list":
        profiles = await client.request(METHOD_LIST_PROFILES)
        if args.json:
            print(_fmt(profiles))
        else:
            for p in profiles:
                print(f"{p['name']:<16} source={p['source']:<8} {p['description']}")
        return EXIT_OK

    if args.profile_action == "apply":
        gpu = await _resolve_gpu(client, args)
        profiles = await client.request(METHOD_LIST_PROFILES)
        match = next((p for p in profiles if p["name"] == args.name), None)
        if match is None:
            print(f"no such profile: {args.name!r}", file=sys.stderr)
            return EXIT_ERROR
        wake = not args.no_wake
        was_asleep = await _was_asleep(client, gpu) if wake else False
        state = await client.request(METHOD_APPLY_PROFILE, {"gpu": gpu, "profile": match, "wake": wake})
        _print_state(state, args.json)
        _report_wake(gpu, was_asleep, args.json)
        return EXIT_OK

    if args.profile_action == "save":
        if args.name in BUILTIN_PROFILE_NAMES:
            print(f"cannot save over the builtin profile {args.name!r}", file=sys.stderr)
            return EXIT_ERROR
        gpu = await _resolve_gpu(client, args)
        state = await client.request(METHOD_GET_STATE, {"gpu": gpu})
        import datetime

        profile = Profile(
            name=args.name,
            description=args.description,
            power_cap_w=state["power_cap_w"],
            voltage_offset_mv=state["voltage_offset_mv"],
            clock_offset_mhz=state["clock_offset_mhz"],
            fan=None if state["fan"] is None else _fan_from_dict(state["fan"]),
            created=datetime.datetime.now(datetime.timezone.utc).isoformat(),
            source="user",
        )
        saved = await client.request(METHOD_SAVE_PROFILE, {"profile": profile.to_dict()})
        if args.json:
            print(_fmt(saved))
        else:
            print(f"saved profile {saved['name']!r}")
        return EXIT_OK

    if args.profile_action == "delete":
        if args.name in BUILTIN_PROFILE_NAMES:
            print(f"cannot delete the builtin profile {args.name!r}", file=sys.stderr)
            return EXIT_ERROR
        result = await client.request(METHOD_DELETE_PROFILE, {"name": args.name})
        if args.json:
            print(_fmt(result))
        elif result["deleted"]:
            print(f"deleted profile {args.name!r}")
        else:
            print(f"no such profile: {args.name!r}", file=sys.stderr)
            return EXIT_ERROR
        return EXIT_OK

    if args.profile_action == "export":
        profiles = await client.request(METHOD_LIST_PROFILES)
        match = next((p for p in profiles if p["name"] == args.name), None)
        if match is None:
            print(f"no such profile: {args.name!r}", file=sys.stderr)
            return EXIT_ERROR
        with open(args.path, "w", encoding="utf-8") as f:
            json.dump(match, f, indent=2, sort_keys=True)
        print(f"exported {args.name!r} to {args.path}")
        return EXIT_OK

    if args.profile_action == "import":
        with open(args.path, "r", encoding="utf-8") as f:
            raw = json.load(f)
        if raw.get("name") in BUILTIN_PROFILE_NAMES:
            print(f"cannot import over the builtin profile {raw.get('name')!r}", file=sys.stderr)
            return EXIT_ERROR
        saved = await client.request(METHOD_SAVE_PROFILE, {"profile": raw})
        if args.json:
            print(_fmt(saved))
        else:
            print(f"imported profile {saved['name']!r}")
        return EXIT_OK

    raise AssertionError(f"unhandled profile action {args.profile_action!r}")


def _fan_from_dict(fan: dict) -> Any:
    from shared.protocol import FanState

    return FanState.from_dict(fan)


async def _cmd_daemon(client: AsyncIpcClient, args: argparse.Namespace) -> int:
    if args.daemon_action == "status":
        return await _cmd_status(client, args)
    if args.daemon_action == "shutdown":
        result = await client.request(METHOD_SHUTDOWN)
        if args.json:
            print(_fmt(result))
        else:
            print("shutdown requested")
        return EXIT_OK
    raise AssertionError(f"unhandled daemon action {args.daemon_action!r}")


async def _daemon_status(client: AsyncIpcClient) -> dict:
    """Read daemon evidence once; this command group never mutates hardware."""
    return await client.request(METHOD_DAEMON_STATUS)


def _listener_for_endpoint(endpoint: str) -> ListeningEndpoint:
    """Build the identity builder's endpoint descriptor without guessing an inode."""
    parts = urlsplit(endpoint)
    host = parts.hostname or "127.0.0.1"
    port = parts.port or (443 if parts.scheme == "https" else 80)
    return ListeningEndpoint("tcp6" if ":" in host else "tcp", host, port)


def _workload_identities(status: dict) -> list[WorkloadIdentity]:
    result = ModelServerScanner().scan()
    return [
        build_workload_identity(server, _listener_for_endpoint(server.base_url), daemon_status=status)
        for server in result.model_servers
    ]


def _print_evidence(value: object, *, indent: int = 0) -> None:
    """Render canonical evidence dicts without hiding unavailable facts."""
    prefix = " " * indent
    if isinstance(value, dict):
        for key, item in value.items():
            if isinstance(item, (dict, list)):
                print(f"{prefix}{key}:")
                _print_evidence(item, indent=indent + 2)
            else:
                print(f"{prefix}{key}: {item}")
    elif isinstance(value, list):
        for item in value:
            if isinstance(item, (dict, list)):
                print(f"{prefix}-")
                _print_evidence(item, indent=indent + 2)
            else:
                print(f"{prefix}- {item}")
    else:
        print(f"{prefix}{value}")


def _headroom_for_gpu(status: dict, gpu: str):
    """Use the canonical assessor against exactly one explicit guard entry."""
    guard = status.get("eviction_guard") if isinstance(status, dict) else None
    entries = guard.get("gpus") if isinstance(guard, dict) else None
    selected = entries.get(gpu) if isinstance(entries, dict) else None
    scoped = dict(status) if isinstance(status, dict) else {}
    scoped_guard = dict(guard) if isinstance(guard, dict) else {}
    scoped_guard["gpus"] = {gpu: selected} if isinstance(selected, dict) else {}
    scoped["eviction_guard"] = scoped_guard
    return assess_from_status(scoped)


async def _cmd_workload(client: AsyncIpcClient, args: argparse.Namespace) -> int:
    supports = getattr(client, "supports", None)
    if args.workload_action == "headroom" and callable(supports) and not supports("eviction_guard"):
        print("headroom: unsupported by connected daemon", file=sys.stderr)
        return EXIT_ERROR
    status = await _daemon_status(client)
    if args.workload_action in {"discover", "inspect"}:
        identities = _workload_identities(status)
        if args.workload_action == "inspect":
            endpoint = args.endpoint.rstrip("/")
            identities = [identity for identity in identities if identity.endpoint.rstrip("/") == endpoint]
            if not identities:
                print(f"no discovered workload endpoint matches {args.endpoint!r}", file=sys.stderr)
                return EXIT_ERROR
        payload: object = [identity.to_dict() for identity in identities]
        if args.workload_action == "inspect":
            payload = payload[0]
        if args.json:
            print(_fmt(payload))
        else:
            _print_evidence(payload)
        return EXIT_OK

    if args.workload_action == "headroom":
        guard = status.get("eviction_guard") if isinstance(status, dict) else None
        entries = guard.get("gpus") if isinstance(guard, dict) else None
        gpu_ids = sorted(key for key in entries if isinstance(key, str)) if isinstance(entries, dict) else []
        gpu = args.workload_gpu
        if gpu is None and len(gpu_ids) > 1:
            print("multiple GPUs have headroom evidence; choose --gpu GPU", file=sys.stderr)
            return EXIT_USAGE
        if gpu is None and len(gpu_ids) == 1:
            gpu = gpu_ids[0]
        assessment = _headroom_for_gpu(status, gpu or "unknown")
        if args.json:
            print(_fmt(assessment.to_dict()))
        else:
            _print_evidence({
                "value": assessment.to_dict(),
                "availability": "available" if assessment.known else "unavailable",
                "source": "daemon eviction_guard",
                "observed_at": None,
                "reason": assessment.reason,
            })
        return EXIT_OK

    raise AssertionError(f"unhandled workload action {args.workload_action!r}")


_HANDLERS = {
    "status": _cmd_status,
    "gpus": _cmd_gpus,
    "telemetry": _cmd_telemetry,
    "set": _cmd_set,
    "fan": _cmd_fan,
    "profile": _cmd_profile,
    "daemon": _cmd_daemon,
    "workload": _cmd_workload,
}


def _run_campaign_offline(args: argparse.Namespace) -> int:
    """Read a durable campaign without requiring or waking a GPU daemon."""
    try:
        record = load_campaign(args.path)
    except (OSError, ValueError, TypeError, KeyError, json.JSONDecodeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_ERROR
    if args.campaign_action == "report":
        try:
            markdown_path, html_path = write_report(args.path, args.out)
        except (OSError, ValueError, TypeError, KeyError, json.JSONDecodeError) as exc:
            print(f"error: {exc}", file=sys.stderr)
            return EXIT_ERROR
        if args.json:
            print(_fmt({"markdown": markdown_path, "html": html_path}))
        else:
            print(markdown_path)
            print(html_path)
        return EXIT_OK
    if args.campaign_action == "regression":
        directory = args.baseline_dir or os.path.join(os.path.dirname(os.path.abspath(args.path)), "baselines")
        gpu = record.hardware.get("gpu") or record.hardware.get("id")
        baseline = load_baseline(gpu, directory) if isinstance(gpu, str) else None
        if baseline is None:
            verdict = DriftVerdict(False, None, DEFAULT_DRIFT_THRESHOLD, False, False,
                                   "Not comparable: no adopted baseline exists for this GPU.")
        elif record.outcome != "completed":
            verdict = DriftVerdict(False, None, DEFAULT_DRIFT_THRESHOLD, False, False,
                                   "Not comparable: this campaign did not complete.")
        else:
            current_record = record if record.proposed_profile is not None else finalise_campaign(record)
            try:
                measured_at = datetime.datetime.fromisoformat(
                    (current_record.finished_at or current_record.started_at).replace("Z", "+00:00")
                ).timestamp()
            except ValueError:
                measured_at = None
            current = (
                baseline_from_campaign(current_record, recorded_at=measured_at)
                if measured_at is not None else None
            )
            verdict = (
                compare(baseline, current) if current is not None else
                DriftVerdict(False, None, DEFAULT_DRIFT_THRESHOLD, False, False,
                             "Not comparable: this campaign has no valid measured proposal or timestamp.")
            )
        label = verdict_label(verdict)
        if args.json:
            print(_fmt({"label": label, "verdict": verdict.to_dict()}))
        else:
            print(f"{label}: {verdict.reason}")
        return EXIT_OK
    if args.json:
        print(_fmt(record.to_dict()))
        return EXIT_OK

    models = record.workload.get("model_ids", ())
    model_text = ", ".join(str(model) for model in models) if models else "unavailable"
    print(f"campaign: {record.id}")
    print(f"outcome: {record.outcome}")
    print(f"gpu: {record.hardware.get('gpu') or record.hardware.get('id') or 'unavailable'}")
    print(f"model: {model_text}")
    print(f"analysis: {record.analysis.get('reason') or 'unavailable'}")
    print(f"restore: {'confirmed' if record.restore.confirmed else 'not confirmed'}")
    print(f"proposal: {'available for review' if record.proposed_profile else 'unavailable'}")
    for setting in volatile_settings():
        print(f"volatile table: {setting} {describe(setting).behaviour}")
    for line in _volatility_lines(record.analysis.get("reapply_history")):
        print(f"volatility: {line}")
    return EXIT_OK


async def _run(args: argparse.Namespace) -> int:
    endpoint = args.socket or resolve_endpoint(args.mock)
    try:
        client = await _connect(args)
    except JsonRpcError as exc:
        if exc.code == ERROR_INCOMPATIBLE_PROTOCOL:
            print(f"error: [{exc.name}] {exc.message}", file=sys.stderr)
        else:
            print(_launch_hint(endpoint, args.mock), file=sys.stderr)
        return EXIT_CANNOT_CONNECT
    except (OSError, ConnectionClosed, asyncio.TimeoutError):
        print(_launch_hint(endpoint, args.mock), file=sys.stderr)
        return EXIT_CANNOT_CONNECT

    try:
        handler = _HANDLERS[args.command]
        try:
            return await handler(client, args)
        except JsonRpcError as exc:
            print(f"error: [{exc.name}] {exc.message}", file=sys.stderr)
            return EXIT_ERROR
        except (ValueError, FileNotFoundError, json.JSONDecodeError) as exc:
            print(f"error: {exc}", file=sys.stderr)
            return EXIT_ERROR
        except ConnectionClosed:
            print(_launch_hint(endpoint, args.mock), file=sys.stderr)
            return EXIT_CANNOT_CONNECT
    finally:
        await client.close()


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command == "campaign":
        return _run_campaign_offline(args)
    try:
        return asyncio.run(_run(args))
    except KeyboardInterrupt:
        return EXIT_ERROR


if __name__ == "__main__":
    sys.exit(main())
