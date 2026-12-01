"""Start the bundled RMC capture worker and feed the existing v3 client."""

from __future__ import annotations

import asyncio
import base64
import importlib
import json
import math
import sys
import time
from collections.abc import AsyncGenerator, Awaitable, Callable, Iterable
from pathlib import Path
from typing import Any

MANAGER_ROOT = Path("/usr/lib/EmoraOS Dev Kit Manager")
WORKER = MANAGER_ROOT / "runtime/python/rmc_worker.py"
BRIDGE = MANAGER_ROOT / "runtime/bridge"
STAMP_FIELDS = ("key", "bus", "address", "vid", "pid", "serial")
IQ_AXES = ("rx", "chirp", "sample", "iq")
FIRST_RESULT_TIMEOUT = 120
MAX_PROMPT_READINGS = 8


class CaptureWorker:
    """Own the UID-checked worker and its negotiated serial capture."""

    def __init__(self, uid: str, stamp: list[Any], frame_type: type[Any]) -> None:
        self.uid = uid
        self.stamp = stamp
        self.frame_type = frame_type
        self.process: asyncio.subprocess.Process | None = None
        self.active: dict[str, Any] = {}

    async def __aenter__(self) -> CaptureWorker:
        self.process = await asyncio.create_subprocess_exec(
            sys.executable, str(WORKER), "--source", str(BRIDGE), "--capture",
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            await self._command({"uid": self.uid, "stamp": self.stamp, "negotiate_configuration": True},
                                "opened")
        except BaseException:
            await self.close()
            raise
        return self

    async def __aexit__(self, *_exc: object) -> None:
        await self.close()

    async def close(self) -> None:
        """Let the worker close its port, then force termination if it hangs."""
        process, self.process = self.process, None
        if process is None or process.returncode is not None:
            return
        if process.stdin is not None:
            process.stdin.close()
        try:
            await asyncio.wait_for(process.wait(), 2)
        except asyncio.TimeoutError:
            if process.returncode is None:
                process.kill()
            await process.wait()

    async def _read(self) -> dict[str, Any]:
        assert self.process is not None and self.process.stdout is not None
        line = await self.process.stdout.readline()
        if not line:
            raise RuntimeError("RMC 采集进程已退出")
        message = json.loads(line)
        if message.get("event") == "error":
            raise RuntimeError(f"RMC 采集失败：{message.get('message', '未知错误')}")
        return message

    async def _command(self, command: dict[str, Any], expected: str) -> dict[str, Any]:
        assert self.process is not None and self.process.stdin is not None
        self.process.stdin.write(json.dumps(command).encode() + b"\n")
        await self.process.stdin.drain()
        message = await asyncio.wait_for(self._read(), 12)
        if message.get("event") != expected:
            raise RuntimeError(f"RMC 采集进程未确认 {expected}")
        return message

    async def apply_configuration_ram(self, config: dict[str, Any]) -> None:
        """Apply the negotiated settings in RAM and keep verified ACTIVE readback."""
        message = await self._command({"action": "configure", "content": config}, "configured")
        self.active = message["data"]["content"]

    async def read_active_configuration(self) -> dict[str, Any]:
        """Return the readback from this same device connection."""
        return self.active

    async def prepare_stream(self) -> None:
        """Start the worker capture after the inference service confirms settings."""
        await self._command({"action": "start"}, "started")

    async def frames(self) -> AsyncGenerator[Any, None]:
        """Convert parsed worker frames to the RMC Host client's frame format."""
        while True:
            message = await self._read()
            if message.get("event") != "frame":
                raise RuntimeError("RMC 采集进程返回了意外事件")
            frame = message["frame"]
            yield self.frame_type(
                packet_index=frame["packet_index"],
                capture_timestamp_ns=int(frame["timestamp_us"]) * 1000,
                host_observed_monotonic_ns=int(frame["observed_ns"]),
                adc_bytes=base64.b64decode(frame["adc_b64"], validate=True),
                shape=(frame["rx_mask"].bit_count(), frame["chirps"], frame["points"], 2),
                axes=IQ_AXES,
                wire_version=frame["wire_version"],
            )


async def scan_boards() -> list[dict[str, Any]]:
    """Read the bundled worker's topology and full device identifiers."""
    process = await asyncio.create_subprocess_exec(
        sys.executable, str(WORKER), "--source", str(BRIDGE),
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        output, _ = await asyncio.wait_for(process.communicate(b'{"action":"scan"}\n'), 10)
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()
    message = json.loads(output or b"{}")
    if process.returncode or message.get("event") != "result":
        raise RuntimeError(f"RMC 设备扫描失败：{message.get('message', '请检查 Manager 安装和设备权限')}")
    return message["data"]


async def select_rmc(uid: str = "") -> dict[str, Any]:
    """Select the only attached RMC in application mode, or match an explicit UID."""
    boards = [
        board for board in await scan_boards()
        if board.get("uuid") and (not uid or board["uuid"] == uid)
        and board.get("mode") == "APP" and not board.get("conflict")
        and (board["links"].get("camera") or board["links"].get("radar"))
    ]
    if not boards:
        raise RuntimeError("未找到可用的 RMC，请检查设备连接和 Manager 中的工作模式")
    if len(boards) > 1:
        raise RuntimeError("检测到多台可用的 RMC，请设置 FINNOX_RMC_UID")
    return boards[0]


def vital_payload(result: dict[str, Any]) -> dict[str, float] | None:
    """Return fresh physiological values from a valid v3 result."""
    payload = result.get("payload") or {}
    estimates = result.get("processed_estimates", result.get("raw_estimates")) or {}
    if result.get("test_fixture") is True or result.get("validity") in {"invalid", "stale"}:
        return None
    if (estimates.get("algorithm_valid") is False
            or any(payload.get(key) is False for key in ("available", "stable", "presence", "algorithm_valid"))):
        return None
    if result.get("validity") != "valid" and payload.get("stable") is not True:
        return None

    values: dict[str, float] = {}
    for target, key in (("heart_rate", "hr_est"), ("breath_rate", "rr_est")):
        value = payload.get(target) if target in payload else estimates.get(key)
        if isinstance(value, (float, int)) and not isinstance(value, bool) and math.isfinite(value) and value > 0:
            values[target] = float(value)
    if not values:
        return None
    for target, key in (("breath_amp", "breath_amplitude"), ("conf", "conf")):
        value = estimates.get(key)
        if isinstance(value, (float, int)) and not isinstance(value, bool) and math.isfinite(value) and value >= 0:
            values[target] = float(value)
    timing = result.get("client_timing") or {}
    values["timestamp"] = time.time() - float(timing.get("capture_to_result_ms", 0)) / 1000
    return values


def describe_vitals(
    samples: Iterable[dict[str, float]], started_at: float, duration: float, *, reference_age: float,
) -> str:
    """Describe valid heart and breathing rates relative to one recording."""
    ordered = sorted(samples, key=lambda sample: sample["timestamp"])
    context = []
    for key, label in (("heart_rate", "心率"), ("breath_rate", "呼吸率")):
        per_second: dict[int, str] = {}
        reference = ""
        for sample in ordered:
            if key not in sample:
                continue
            offset = sample["timestamp"] - started_at
            reading = f"{offset:+.1f} 秒 {sample[key]:.4g}"
            if 0 <= offset < duration:
                per_second[int(offset)] = reading
            elif -reference_age <= offset < 0:
                reference = reading
        if per_second:
            readings = "、".join(list(per_second.values())[-MAX_PROMPT_READINGS:])
            context.append(f"同期{label}：{readings}")
        elif reference:
            context.append(f"录制前{label}参考值：{reference}")
    if not context:
        return ""
    return "毫米波雷达估计（时间相对录制起点，单位次/分）：" + "；".join(context) + "。"


async def run_radar(
    host_root: Path, board: dict[str, Any], url: str, on_sample: Callable[[str, dict[str, float]], None],
    on_stream: Callable[[str | None], None],
) -> None:
    """Start automatic live capture and publish only accepted results to the Demo."""
    client_root = host_root / "client"
    if not (client_root / "rmc_client/ws_client.py").is_file():
        raise RuntimeError("RMC_HOST_ROOT 未指向含 client/rmc_client 的 RMC Host 集成包")
    if str(client_root) not in sys.path:
        sys.path.insert(0, str(client_root))
    radar_client = importlib.import_module("rmc_client.ws_client").RadarClient
    frame_type = importlib.import_module("rmc_client.frame").CapturedFrame
    stamp = [board["node"][key] for key in STAMP_FIELDS]
    client = radar_client(url, result_timeout=FIRST_RESULT_TIMEOUT)

    async def status(message: dict[str, Any]) -> None:
        on_stream(message.get("stream_id"))

    async def received(message: dict[str, Any]) -> None:
        sample = vital_payload(message)
        if sample is not None:
            on_sample(message["stream_id"], sample)

    # A probe supplies the settings needed for the worker's initial ACTIVE readback.
    requirements = await client.probe()
    async with CaptureWorker(board["uuid"], stamp, frame_type) as worker:
        await worker.apply_configuration_ram(requirements["configuration"]["content"])
        run: Awaitable[None] = client.run(worker, received, on_status=status)
        await run
