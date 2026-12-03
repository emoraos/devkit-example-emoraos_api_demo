"""Run the local RMC emotion demo and own the per-round state."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import re
import signal
import threading
import time
import webbrowser
from collections import deque
from concurrent.futures import TimeoutError as ThreadTimeout
from dataclasses import dataclass
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, cast

from dotenv import dotenv_values

from emotion_api import DEEPSEEK_URL, FINNOX_API_BASE, analyze, classify
from hardware import BLACK, render_frame, run_led
from media import CAPTURE_SECONDS, capture_clip, check_inputs, preview_camera, select_microphone
from radar import FIRST_RESULT_TIMEOUT, describe_vitals, run_radar, select_rmc

LOG = logging.getLogger("demo")
ROOT = Path(__file__).resolve().parent
UID_PATTERN = re.compile(r"[0-9A-F]{24}")
SAMPLE_AGE = 5
RESULT_HOLD = 5


@dataclass(frozen=True)
class Settings:
    """Local hardware paths and backend-only service settings."""

    operator: Path
    rmc_uid: str
    led_uid: str
    camera: Path | None
    microphone: str
    host_root: Path
    radar_url: str
    finnox_url: str
    finnox_token: str
    deepseek_key: str
    deepseek_url: str
    deepseek_model: str
    fps: int

    operator_explicit: bool = False

    @classmethod
    def from_env(cls, dotenv_path: Path = ROOT / ".env") -> Settings:
        """Read project defaults, with the process environment taking precedence."""
        file_values = dotenv_values(dotenv_path, interpolate=False)
        env = {name: value for name, value in file_values.items() if value is not None}
        env.update(os.environ)
        fps = int(env.get("FINNOX_VIDEO_FPS", "30"))
        if not 1 <= fps <= 30:
            raise ValueError("FINNOX_VIDEO_FPS 必须是 1–30")
        state_dir = Path(env.get("XDG_STATE_HOME") or Path.home() / ".local/state")
        default_operator = state_dir / "finnox-sensor/broker/app-access.json"
        camera = env.get("FINNOX_CAMERA_DEVICE", "").strip()
        return cls(
            operator=Path(env.get("FINNOX_OPERATOR_JSON") or default_operator).expanduser(),
            operator_explicit=bool(env.get("FINNOX_OPERATOR_JSON", "").strip()),
            rmc_uid=env.get("FINNOX_RMC_UID", "").strip().upper(),
            led_uid=env.get("FINNOX_LED_UID", "").strip().upper(),
            camera=Path(camera).expanduser() if camera else None,
            microphone=env.get("FINNOX_MIC_SOURCE", "").strip(),
            host_root=Path(env.get("RMC_HOST_ROOT") or ROOT / "../../radar").expanduser().resolve(),
            radar_url=env.get("FINNOX_RADAR_WS_URL", "").strip(),
            finnox_url=env.get("FINNOX_API_BASE_URL", "").strip() or FINNOX_API_BASE,
            finnox_token=env.get("FINNOX_API_TOKEN", "").strip(),
            deepseek_key=env.get("DEEPSEEK_API_KEY", ""),
            deepseek_url=env.get("DEEPSEEK_API_URL") or DEEPSEEK_URL,
            deepseek_model=env.get("DEEPSEEK_MODEL") or "deepseek-flash",
            fps=fps,
        )


class Demo:
    """Keep browser, radar and lighting on one application state machine."""

    def __init__(self, settings: Settings, *, preview_enabled: bool = False) -> None:
        self.config = settings
        self.led_stop = threading.Event()
        self.frame = BLACK
        self.led_online = False
        self.media_ready = False
        self.media_rmc_uid = ""
        self.camera = settings.camera
        self.microphone = settings.microphone
        self.preview_enabled = preview_enabled
        self.preview_task: asyncio.Task[None] | None = None
        self.preview_frame = b""
        self.preview_error = ""
        self.replay: tuple[int, bytes] | None = None
        self.recording_number = 0
        self.radar_since = time.monotonic()
        self.stream: str | None = None
        self.samples: deque[tuple[float, dict[str, float]]] = deque(maxlen=256)
        self.round_samples: deque[dict[str, float]] = deque(maxlen=self.samples.maxlen)
        self.errors: dict[str, str] = {}
        self.led_task: asyncio.Task[None] | None = None
        self.frame_task: asyncio.Task[None] | None = None
        self.radar_task: asyncio.Task[None] | None = None
        self.radar_retrying = False
        self.round_task: asyncio.Task[None] | None = None
        self.phase = ""
        self.record_until = 0.0
        self.result: dict[str, Any] | None = None
        self.category = ""

    def start(self) -> None:
        """Start RMC setup and LED independently so warmup is visible immediately."""
        self.led_task = asyncio.create_task(self._led())
        self.frame_task = asyncio.create_task(self._refresh_frames())
        self.radar_task = asyncio.create_task(self._radar())

    async def close(self) -> None:
        """Cancel network and capture work, then await the LED lease cleanup."""
        self.led_stop.set()
        self.preview_enabled = False
        pending = [
            task for task in (self.round_task, self.radar_task, self.frame_task, self.preview_task) if task is not None
        ]
        for task in pending:
            task.cancel()
        if self.led_task is not None:
            pending.append(self.led_task)
        await asyncio.gather(*pending, return_exceptions=True)

    def _note_error(self, subsystem: str, error: BaseException) -> None:
        message = str(error) or type(error).__name__
        for secret in (self.config.finnox_token, self.config.deepseek_key):
            if secret:
                message = message.replace(secret, "[已隐藏]")
        self.errors[subsystem] = message[:350]
        LOG.warning("%s：%s", subsystem, self.errors[subsystem])

    async def _check_media(self, board: dict[str, Any]) -> None:
        try:
            camera = self.config.camera
            if camera is None:
                path = (board["links"].get("camera") or {}).get("path")
                if not path:
                    raise RuntimeError("未找到这台 RMC 的摄像头，请检查连接或设置 FINNOX_CAMERA_DEVICE")
                camera = Path(path)
            check_inputs(camera)
            if camera != self.camera:
                await self._stop_preview()
                self.preview_frame = b""
            self.camera = camera
            self._start_preview()
            self.microphone = await select_microphone(board["uuid"], self.config.microphone)
            self.media_rmc_uid = board["uuid"]
            self.media_ready = True
        except Exception as error:
            self._note_error("音视频", error)

    def _show_preview_frame(self, frame: bytes) -> None:
        self.preview_frame = frame
        self.preview_error = ""

    async def _preview(self, camera: Path) -> None:
        while True:
            try:
                await preview_camera(camera, self._show_preview_frame)
            except (OSError, ValueError, RuntimeError, EOFError) as error:
                if not self.preview_error:
                    LOG.info("摄像头预览中断：%s", type(error).__name__)
            self.preview_frame = b""
            self.preview_error = "摄像头预览暂不可用，正在重连"
            await asyncio.sleep(1)

    def _start_preview(self) -> None:
        if (self.preview_enabled and self.camera is not None and self.replay is None
                and self.phase != "recording" and (self.preview_task is None or self.preview_task.done())):
            self.preview_task = asyncio.create_task(self._preview(self.camera))

    async def _stop_preview(self) -> None:
        if self.preview_task is not None:
            self.preview_task.cancel()
            await asyncio.gather(self.preview_task, return_exceptions=True)
            self.preview_task = None

    async def _led(self) -> None:
        loop = asyncio.get_running_loop()

        def connected() -> None:
            self.led_online = True

        def schedule_connected() -> None:
            loop.call_soon_threadsafe(connected)

        try:
            if not self.config.operator.is_file():
                raise RuntimeError(
                    "未找到 Manager 的 operator 连接文件，请先在 Manager 连接 MQTT，或设置 FINNOX_OPERATOR_JSON"
                )
            if self.config.led_uid and not UID_PATTERN.fullmatch(self.config.led_uid):
                raise ValueError("FINNOX_LED_UID 必须是完整的 24 位十六进制 UID")
            await asyncio.to_thread(
                run_led, self.config.operator, self.config.led_uid, self.led_stop,
                lambda: self.frame, schedule_connected,
            )
        except Exception as error:
            self._note_error("LED", error)
        finally:
            self.led_online = False

    async def _radar(self) -> None:
        self.radar_since = time.monotonic()
        self.errors.pop("雷达", None)
        if not self.media_ready:
            self.errors.pop("音视频", None)
        try:
            if self.config.rmc_uid and not UID_PATTERN.fullmatch(self.config.rmc_uid):
                raise ValueError("FINNOX_RMC_UID 必须是完整的 24 位十六进制 UID")
            board = await select_rmc(self.media_rmc_uid or self.config.rmc_uid)
        except Exception as error:
            self._note_error("雷达" if self.media_ready else "音视频", error)
            return
        if not self.media_ready:
            await self._check_media(board)
        if not self.config.radar_url:
            return
        try:
            if not self.config.radar_url.startswith(("ws://", "wss://")):
                raise ValueError("请配置有效的 FINNOX_RADAR_WS_URL")
            if not board["links"].get("radar"):
                raise RuntimeError("未找到这台 RMC 的雷达采集接口")
            await run_radar(self.config.host_root, board, self.config.radar_url,
                            self._sample, self._update_stream)
        except asyncio.TimeoutError:
            self._note_error("雷达", RuntimeError("生理推理握手超时，请检查配置的 WebSocket v3 地址"))
        except Exception as error:
            self._note_error("雷达", error)
        finally:
            self._update_stream(None)

    def _update_stream(self, stream: str | None) -> None:
        if stream != self.stream:
            self.stream = stream
            self.samples.clear()

    def _sample(self, stream: str, sample: dict[str, float]) -> None:
        if stream == self.stream:
            self.samples.append((time.monotonic(), sample))
            if self.phase == "recording":
                self.round_samples.append(sample)

    def _fresh(self) -> bool:
        return bool(self.stream and self.samples and time.monotonic() - self.samples[-1][0] < SAMPLE_AGE)

    def _fresh_heart_rate(self, now: float) -> float | None:
        for arrived, sample in reversed(self.samples):
            if now - arrived >= SAMPLE_AGE:
                break
            rate = sample.get("heart_rate")
            if rate is not None:
                return rate
        return None

    def _ready(self) -> bool:
        return self.media_ready and self.led_online

    def _effect(self) -> str:
        if self.phase == "result":
            return self.category
        if self.phase in ("uploading", "classifying"):
            return "busy"
        if self.phase == "recording":
            return "recording"
        if self.errors.keys() - {"雷达"}:
            return "error"
        return "ready" if self._ready() else "warming"

    async def _refresh_frames(self) -> None:
        previous = time.monotonic()
        beat_phase: float | None = None
        while True:
            now = time.monotonic()
            effect = self._effect()
            rate = self._fresh_heart_rate(now) if effect == "recording" else None
            if rate is None:
                beat_phase = None
            elif beat_phase is None:
                beat_phase = 0.0
            else:
                beat_phase = (beat_phase + (now - previous) * rate / 60.0) % 1.0
            self.frame = render_frame(effect, now, beat_phase=beat_phase)
            previous = now
            await asyncio.sleep(0.04)

    async def snapshot(self) -> dict[str, Any]:
        """Return only browser-safe presentation data."""
        radar_enabled = bool(self.config.radar_url)
        radar_ready = self._fresh()
        stale_since = self.samples[-1][0] + SAMPLE_AGE if self.samples else self.radar_since
        elapsed = max(0, time.monotonic() - stale_since)
        radar_timed_out = radar_enabled and not radar_ready and elapsed >= FIRST_RESULT_TIMEOUT
        errors = dict(self.errors)
        if radar_timed_out and "雷达" not in errors:
            errors["雷达"] = "等待有效读数已超过 120 秒，请确认参与者位置和远程推理服务"
        if not self.config.finnox_token:
            errors["Finnox"] = "请配置 FINNOX_API_TOKEN"
        if not self.config.deepseek_key:
            errors["DeepSeek"] = "请配置 DEEPSEEK_API_KEY 以启用表情归类"
        blocking_errors = self.errors.keys() - {"雷达"}
        phase = self.phase or ("ready" if self._ready() else "error" if blocking_errors else "warming")
        if not self.phase and "本轮分析" in self.errors:
            phase = "error"
        return {
            "phase": phase,
            "replay_id": self.replay[0] if self.replay is not None else None,
            "preview_error": self.preview_error,
            "radar_seconds": round(elapsed),
            "record_seconds": max(0, round(self.record_until - time.monotonic(), 1)),
            "radar_enabled": radar_enabled,
            "radar_ready": radar_ready,
            "media_ready": self.media_ready,
            "led_ready": self.led_online,
            "can_analyze": bool(self._ready() and not self.phase and self.config.finnox_token),
            "can_retry_radar": radar_enabled and not self.phase and not self.radar_retrying and (
                self.radar_task is None or self.radar_task.done() or radar_timed_out
            ),
            "errors": errors,
            "result": self.result,
        }

    async def request_analysis(self) -> bool:
        """Atomically reserve the single analysis slot before returning HTTP 202."""
        if not (await self.snapshot())["can_analyze"]:
            return False
        self.errors.pop("本轮分析", None)
        self.result = None
        self.replay = None
        # A radar reconnect resets live readings but can leave valid data for this clip.
        self.round_samples.extend(sample for _, sample in self.samples)
        self.phase = "recording"
        self.record_until = time.monotonic() + CAPTURE_SECONDS
        self.round_task = asyncio.create_task(self._round())
        return True

    async def retry_radar(self) -> bool:
        """Replace a failed or timed-out radar session."""
        if not (await self.snapshot())["can_retry_radar"]:
            return False
        self.radar_retrying = True
        try:
            if self.radar_task:
                self.radar_task.cancel()
                await asyncio.gather(self.radar_task, return_exceptions=True)
            self.radar_task = asyncio.create_task(self._radar())
            return True
        finally:
            self.radar_retrying = False

    async def _round(self) -> None:
        config = self.config
        try:
            if self.camera is None:
                raise RuntimeError("RMC 摄像头尚未就绪")
            await self._stop_preview()
            started_at = time.time()
            clip = await capture_clip(
                self.camera, self.microphone, config.fps,
                on_preview=self._show_preview_frame if self.preview_enabled else None,
            )
            self.recording_number += 1
            self.replay = (self.recording_number, clip)
            self.preview_frame = b""
            radar_context = describe_vitals(
                self.round_samples, started_at, CAPTURE_SECONDS, reference_age=SAMPLE_AGE,
            )
            self.phase = "uploading"
            result = await analyze(clip, config.finnox_url, config.finnox_token, radar_context=radar_context)
            self.phase = "classifying"
            self.result = {**result, "classification": "归类中", "category": None}
            category = "unknown"
            try:
                if not config.deepseek_key:
                    raise RuntimeError("DeepSeek API Key 未配置")
                category = await asyncio.to_thread(
                    classify, result, config.deepseek_key, config.deepseek_model, api_url=config.deepseek_url,
                )
                classification = "证据不足" if category == "unknown" else "归类完成"
            except RuntimeError as error:
                classification = str(error)
            self.result = {**self.result, "classification": classification, "category": category}
            self.category = category
            self.phase = "result"
            await asyncio.sleep(RESULT_HOLD)
        except Exception as error:
            self._note_error("本轮分析", error)
        finally:
            self.round_samples.clear()
            self.record_until = 0
            self.phase = ""
            self._start_preview()


def make_server(demo: Demo, port: int, stop: asyncio.Event | None = None) -> ThreadingHTTPServer:
    """Serve the single web page and its same-origin loopback endpoints."""
    loop = asyncio.get_running_loop()
    page = (ROOT / "web/index.html").read_bytes()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            return

        def _send(
            self, status: int, body: bytes, mime: str = "application/json", *,
            headers: dict[str, str] | None = None,
        ) -> None:
            self.send_response(status)
            self.send_header("Content-Type", f"{mime}; charset=utf-8" if mime.startswith("text/") else mime)
            if status != HTTPStatus.NO_CONTENT:
                self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Cross-Origin-Resource-Policy", "same-origin")
            for name, value in (headers or {}).items():
                self.send_header(name, value)
            try:
                self.end_headers()
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                return

        def _json(self, status: int, data: dict[str, Any]) -> None:
            self._send(status, json.dumps(data, ensure_ascii=False, allow_nan=False).encode())

        def _host(self) -> str:
            return f"127.0.0.1:{cast(ThreadingHTTPServer, self.server).server_port}"

        def _send_replay(self, clip: bytes) -> None:
            headers = {"Accept-Ranges": "bytes"}
            requested = self.headers.get("Range")
            if requested is None:
                self._send(HTTPStatus.OK, clip, "video/mp4", headers=headers)
                return
            match = re.fullmatch(r"bytes=([0-9]{0,20})-([0-9]{0,20})", requested)
            start, end = len(clip), -1
            if match:
                first, last = match.groups()
                if first:
                    start, end = int(first), min(int(last), len(clip) - 1) if last else len(clip) - 1
                elif last:
                    start, end = max(0, len(clip) - int(last)), len(clip) - 1
            if start > end:
                headers["Content-Range"] = f"bytes */{len(clip)}"
                self._send(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE, b"", "video/mp4", headers=headers)
                return
            headers["Content-Range"] = f"bytes {start}-{end}/{len(clip)}"
            self._send(HTTPStatus.PARTIAL_CONTENT, clip[start:end + 1], "video/mp4", headers=headers)

        def do_GET(self) -> None:
            if self.headers.get("Host") != self._host():
                self._json(HTTPStatus.FORBIDDEN, {"error": "请从本机地址打开"})
            elif self.path in ("/", "/index.html"):
                self._send(HTTPStatus.OK, page, "text/html")
            elif self.path == "/api/preview":
                frame = demo.preview_frame
                self._send(HTTPStatus.OK if frame else HTTPStatus.NO_CONTENT, frame, "image/jpeg")
            elif self.path.startswith("/api/replay/"):
                replay = demo.replay
                if replay is not None and self.path == f"/api/replay/{replay[0]}":
                    self._send_replay(replay[1])
                else:
                    self._json(HTTPStatus.NOT_FOUND, {"error": "本轮回放已结束或尚未录制"})
            elif self.path == "/api/state":
                try:
                    state = asyncio.run_coroutine_threadsafe(demo.snapshot(), loop).result(3)
                    self._json(HTTPStatus.OK, state)
                except ThreadTimeout:
                    self._json(HTTPStatus.SERVICE_UNAVAILABLE, {"error": "Demo 暂未响应"})
            else:
                self._json(HTTPStatus.NOT_FOUND, {"error": "页面不存在"})

        def do_POST(self) -> None:
            if self.headers.get("Host") != self._host() or self.headers.get("Origin") != f"http://{self._host()}":
                self._json(HTTPStatus.FORBIDDEN, {"error": "请从 Demo 页面发起操作"})
                return
            if self.path == "/api/quit" and stop is not None:
                self._json(HTTPStatus.OK, {"exiting": True})
                loop.call_soon_threadsafe(stop.set)
                return
            if "配置" in demo.errors:
                self._json(HTTPStatus.CONFLICT, {"error": demo.errors["配置"]})
                return
            actions = {"/api/analysis": demo.request_analysis, "/api/radar/retry": demo.retry_radar}
            action = actions.get(self.path)
            if action is None:
                self._json(HTTPStatus.NOT_FOUND, {"error": "操作不存在"})
                return
            try:
                accepted = asyncio.run_coroutine_threadsafe(action(), loop).result(5)
                status = HTTPStatus.ACCEPTED if accepted else HTTPStatus.CONFLICT
                self._json(status, {"accepted": accepted})
            except ThreadTimeout:
                self._json(HTTPStatus.SERVICE_UNAVAILABLE, {"error": "Demo 暂未响应"})

    return ThreadingHTTPServer(("127.0.0.1", port), Handler)


async def run(options: argparse.Namespace, *, managed: bool = False) -> int:
    """Run until signalled, or exit after the non-recording hardware check."""
    config_file = Path.home() / ".config/emoraos/emoraos_api_demo/.env" if managed else ROOT / ".env"
    settings = Settings.from_env(config_file)
    demo = Demo(settings, preview_enabled=not options.check)
    if managed and (not settings.operator_explicit or not settings.operator.is_file()):
        demo.errors["配置"] = (
            f"请在 {config_file} 中设置 FINNOX_OPERATOR_JSON 为已授权的连接文件路径，"
            "并配置服务凭据，然后退出并重新打开示例。"
        )
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for name in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(name, stop.set)
    server = None if options.check else make_server(demo, options.port, stop)
    thread = None
    if "配置" not in demo.errors:
        demo.start()
    try:
        if options.check:
            deadline = time.monotonic() + FIRST_RESULT_TIMEOUT
            while time.monotonic() < deadline and not stop.is_set():
                if demo.errors:
                    return 1
                if demo._ready() and (not demo.config.radar_url or demo._fresh()):
                    devices = "音视频输入和 LED 无线控制"
                    if demo.config.radar_url:
                        devices = f"雷达、{devices}"
                    print(f"RMC {devices}已就绪")
                    return 0
                await asyncio.sleep(0.2)
            LOG.warning("硬件预检超时或中止")
            return 1
        assert server is not None
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        url = f"http://127.0.0.1:{server.server_address[1]}/"
        prefix = "Demo:" if managed else "RMC 情绪 Demo"
        print(f"{prefix} {url.rstrip('/') if managed else url}", flush=True)
        if not options.no_browser:
            loop.run_in_executor(None, webbrowser.open, url)
        await stop.wait()
        return 0
    finally:
        if server and thread:
            await asyncio.to_thread(server.shutdown)
            server.server_close()
        await demo.close()
        for name in (signal.SIGINT, signal.SIGTERM):
            loop.remove_signal_handler(name)


def main() -> int:
    """Parse the command line and launch the Demo."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="预检音视频、LED 及已配置的雷达推理，不录制音视频")
    parser.add_argument("--no-browser", action="store_true", help="仅打印本地页面地址")
    parser.add_argument("--port", type=int, default=0, help="本地网页端口，默认自动选择可用端口")
    options = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    try:
        return asyncio.run(run(options))
    except (ValueError, OSError) as error:
        LOG.error("%s", error)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
