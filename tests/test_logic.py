"""Exercise the wire contract, hardware feedback and one browser-facing round."""

from __future__ import annotations

import asyncio
import base64
import io
import json
import shutil
import ssl
import unittest
from dataclasses import replace
from email import policy
from email.parser import BytesParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Thread
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock, patch
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
from uuid import UUID

from demo import Demo, Settings, make_server
from emotion_api import FINNOX_API_BASE, OPEN_EMOTION_TASK, analyze, classify, emotion_result
from hardware import BLACK, BRIGHTNESS, CATEGORIES, render_frame, run_led, select_led
from media import CAPTURE_SECONDS, _capture_with_preview, _run, select_microphone, validate_clip
from radar import CaptureWorker, describe_vitals, select_rmc, vital_payload

SAMPLE = {"heart_rate": 72.0, "breath_rate": 14.0, "timestamp": 1001.0}
OPEN_RESULT = {
    "summary": "参与者显得欣慰。",
    "segments": [{
        "start_seconds": 0,
        "end_seconds": 5,
        "primary_tag": "欣慰",
        "confidence": 0.86,
        "explanation": "音频：语气轻松。\n文本：测试原话。",
    }],
}


class LogicTests(unittest.TestCase):
    """Verify formatting and validation at the individual boundaries."""

    def test_dotenv_defaults_should_preserve_literal_values_and_allow_overrides(self) -> None:
        with TemporaryDirectory() as temp_dir:
            config = Path(temp_dir) / ".env"
            config.write_text(
                'FINNOX_API_TOKEN="fixture-${KEEP}"\nFINNOX_VIDEO_FPS=25\nFINNOX_API_BASE_URL=https://file.example.test\n'
                'DEEPSEEK_API_URL=https://example.test/v1/chat/completions\n',
                encoding="utf-8",
            )
            with patch.dict("os.environ", {"FINNOX_API_BASE_URL": "https://process.example.test", "XDG_STATE_HOME": temp_dir},
                            clear=True):
                settings = Settings.from_env(config)
        self.assertEqual(settings.operator, Path(temp_dir) / "finnox-sensor/broker/app-access.json")
        self.assertIsNone(settings.camera)
        self.assertEqual(settings.finnox_token, "fixture-${KEEP}")
        self.assertEqual(settings.finnox_url, "https://process.example.test")
        self.assertEqual(settings.fps, 25)
        self.assertEqual(settings.deepseek_url, "https://example.test/v1/chat/completions")

    def test_auto_led_should_skip_other_devices_and_require_a_unique_online_match(self) -> None:
        online = SimpleNamespace(uid="led-a", enabled=True, fixture=False, raw={"status": "online"},
                                 operations=("led.control",))
        offline = SimpleNamespace(**{**vars(online), "uid": "led-b", "raw": {"status": "offline"}})
        receiver = SimpleNamespace(**{**vars(online), "uid": "receiver", "operations": ("network.status.get",)})
        client = Mock()
        client.devices.return_value = [online, offline, receiver]
        self.assertEqual(select_led(client), "led-a")
        client.devices.return_value.append(SimpleNamespace(**{**vars(online), "uid": "led-c"}))
        with self.assertRaisesRegex(RuntimeError, "FINNOX_LED_UID"):
            select_led(client)
        self.assertEqual(select_led(client, "led-c"), "led-c")

    def test_finnox_url_should_default_to_the_cloud_address(self) -> None:
        with TemporaryDirectory() as temp_dir, patch.dict(
            "os.environ", {"FINNOX_API_BASE_URL": ""}, clear=True,
        ):
            self.assertEqual(Settings.from_env(Path(temp_dir) / ".env").finnox_url, FINNOX_API_BASE)

    def test_ready_should_illuminate_all_white_pixels(self) -> None:
        self.assertEqual(render_frame("ready", 0), bytes([BRIGHTNESS] * 192))
        for effect in (*CATEGORIES, "warming", "recording", "busy", "error"):
            frame = render_frame(effect, 0.25)
            self.assertEqual(len(frame), 192)
            self.assertLessEqual(max(frame), BRIGHTNESS)
        pixels = list(zip(*[iter(render_frame("happy", 0))] * 3))
        colored = [(r, g, b) for r, g, b in pixels if r or g or b]
        self.assertTrue(0 < len(colored) < 64)
        self.assertTrue(all(g > max(r, b) for r, g, b in colored))

    def test_recording_heartbeat_should_brighten_only_the_blue_border(self) -> None:
        bright = render_frame("recording", 0, beat_phase=0.0)
        dim = render_frame("recording", 0, beat_phase=0.5)
        self.assertEqual(bright[2], BRIGHTNESS)
        self.assertLess(dim[2], bright[2])
        self.assertGreater(dim[2], 0)
        self.assertEqual(bright[27:30], b"\0\0\0")
        self.assertEqual(sum(any(bright[i:i + 3]) for i in range(0, len(bright), 3)), 28)

    def test_led_start_should_wait_for_wireless_verification_before_acquiring_control(self) -> None:
        stop = Mock(spec=Event, wraps=Event())
        stop.wait.return_value = False
        client = Mock()
        client.connection.scope = "operator"
        led = client.led.return_value
        led.read_settings.side_effect = [
            {"state": "requires_validation", "reason": None, "scope": {"transport": "wireless"}},
            {"state": "requires_validation", "reason": "LED_SETTINGS_VERIFICATION_TIMEOUT"},
            {"state": "active", "scope": {"transport": "wireless"}, "effective": {"fps": 25}},
        ]
        session = MagicMock()
        led.control.return_value = session
        control = session.__enter__.return_value
        control.fps = 25
        control.frame.return_value.queued = True
        control.release.return_value = SimpleNamespace(applied=True, raw={"result": {"output_stopped": True}})

        with patch("hardware.Client") as sdk:
            sdk.return_value.__enter__.return_value = client
            run_led(Path("operator.json"), "led-a", stop, lambda: BLACK, stop.set)

        self.assertEqual(led.read_settings.call_count, 3)
        led.control.assert_called_once_with(mode="frame", fps=25, route="wireless", lease_ms=30_000)
        control.frame.assert_called_once_with(BLACK)
        control.release.assert_called_once_with()

    def test_radars_should_ignore_warmup_and_use_valid_fields(self) -> None:
        estimates = {"hr_est": 72.0, "rr_est": 14.0, "algorithm_valid": True, "conf": 0.9}
        message = {"processed_estimates": estimates}
        self.assertIsNone(vital_payload(message))
        self.assertIsNone(vital_payload({**message, "validity": "valid", "payload": {"stable": False}}))
        accepted = vital_payload({**message, "validity": "valid", "payload": {"stable": True}})
        assert accepted is not None
        self.assertEqual((accepted["heart_rate"], accepted["breath_rate"]), (72.0, 14.0))

    def test_radar_prompt_should_keep_valid_rates_for_each_metric_in_the_recording_window(self) -> None:
        samples = [
            {"timestamp": 998.0, "heart_rate": 60.0, "breath_rate": 12.0},
            {"timestamp": 1000.2, "heart_rate": 70.0},
            {"timestamp": 1000.4, "breath_rate": 15.0},
            {"timestamp": 1000.8, "heart_rate": 72.0},
            {"timestamp": 1002.3, "heart_rate": 73.0, "breath_rate": 16.0},
            {"timestamp": 1005.0, "heart_rate": 99.0, "breath_rate": 27.0},
        ]
        self.assertEqual(
            describe_vitals(reversed(samples), 1000.0, 5.0, reference_age=5.0),
            "毫米波雷达估计（时间相对录制起点，单位次/分）："
            "同期心率：+0.8 秒 72、+2.3 秒 73；同期呼吸率：+0.4 秒 15、+2.3 秒 16。",
        )
        self.assertEqual(
            describe_vitals(samples[:2], 1000.0, 5.0, reference_age=5.0),
            "毫米波雷达估计（时间相对录制起点，单位次/分）："
            "同期心率：+0.2 秒 70；录制前呼吸率参考值：-2.0 秒 12。",
        )
        self.assertEqual(describe_vitals(samples[:1], 1010.0, 5.0, reference_age=5.0), "")

    def test_emotion_should_preserve_open_label_and_details_from_segments(self) -> None:
        result = emotion_result(OPEN_RESULT)
        self.assertEqual(result["label"], "欣慰")
        self.assertEqual(result["analysis"], "音频：语气轻松。\n文本：测试原话。")
        self.assertEqual(result["confidence"], 0.86)
        self.assertIs(result["raw"], OPEN_RESULT)
        with self.assertRaisesRegex(RuntimeError, "缺少情绪分段"):
            emotion_result({"segments": []})

    def test_deepseek_should_reject_empty_and_unlisted_categories(self) -> None:
        result = emotion_result(OPEN_RESULT)
        for content, expected in [('{"category":"happy"}', "happy"), ('{"category":"white"}', None), (" ", None)]:
            body = json.dumps({"choices": [{"message": {"content": content}}]}).encode()
            with patch("emotion_api.urlopen", return_value=io.BytesIO(body)) as request:
                if expected:
                    self.assertEqual(classify(result, "placeholder", "test-model"), expected)
                else:
                    with self.assertRaisesRegex(RuntimeError, "归类不可用"):
                        classify(result, "placeholder", "test-model")
                sent = json.loads(request.call_args.args[0].data)
                self.assertEqual(request.call_args.args[0].full_url, "https://api.deepseek.com/chat/completions")
                self.assertEqual(sent["response_format"]["type"], "json_object")
                self.assertEqual(json.loads(sent["messages"][1]["content"]), {
                    "label": "欣慰", "summary": "参与者显得欣慰。",
                })

    def test_deepseek_should_send_classification_to_configured_url(self) -> None:
        body = {"choices": [{"message": {"content": '{"category":"happy"}'}}]}
        url = "https://example.test/v1/chat/completions"
        with patch("emotion_api.urlopen", return_value=io.BytesIO(json.dumps(body).encode())) as request:
            self.assertEqual(classify(emotion_result(OPEN_RESULT), "placeholder", "test-model", api_url=url), "happy")
            self.assertEqual(request.call_args.args[0].full_url, url)


class AsyncTests(unittest.IsolatedAsyncioTestCase):
    """Verify local HTTP file jobs, media capture format and session coordination."""

    async def test_recording_heartbeat_should_follow_fresh_heart_rate(self) -> None:
        demo = Demo(Settings.from_env())
        demo.phase = "recording"
        for rate, expected in [(60.0, [48, 14, 48, 32]), (120.0, [48, 48, 48, 32])]:
            with self.subTest(rate=rate):
                demo.samples.clear()
                demo.samples.extend([(100.0, {"heart_rate": rate}), (100.1, {"breath_rate": 14.0})])
                clock = SimpleNamespace(monotonic=Mock(side_effect=[100.0, 100.1, 100.6, 101.1, 105.0]))
                blue_levels = []

                async def sample_frame(_delay: float) -> None:
                    blue_levels.append(demo.frame[2])
                    if len(blue_levels) == len(expected):
                        raise asyncio.CancelledError

                with patch("demo.time", clock), patch("demo.asyncio.sleep", side_effect=sample_frame):
                    with self.assertRaises(asyncio.CancelledError):
                        await demo._refresh_frames()
                self.assertEqual(blue_levels, expected)

    async def test_auto_rmc_should_skip_unusable_boards_and_require_a_unique_match(self) -> None:
        board = {"uuid": "RMC-A", "mode": "APP", "links": {"radar": {"path": "/dev/ttyACM0"}}}
        recovery = {**board, "uuid": "RMC-B", "mode": "DFU"}
        second = {**board, "uuid": "RMC-C"}
        with patch("radar.scan_boards", new=AsyncMock(return_value=[board, recovery])) as scan:
            self.assertIs(await select_rmc(), board)
            scan.return_value.append(second)
            with self.assertRaisesRegex(RuntimeError, "FINNOX_RMC_UID"):
                await select_rmc()
            self.assertIs(await select_rmc("RMC-C"), second)

    async def test_auto_mic_should_match_the_selected_rmc_and_skip_monitors(self) -> None:
        sources = b"1\talsa_input.internal\tPipeWire\n2\talsa_input.usb-rmc-a\tPipeWire\n3\trmc-a.monitor\tPipeWire\n"
        with patch("media._run", new=AsyncMock(return_value=sources)):
            self.assertEqual(await select_microphone("RMC-A"), "alsa_input.usb-rmc-a")
            self.assertEqual(await select_microphone("RMC-B", "alsa_input.internal"), "alsa_input.internal")
            with self.assertRaisesRegex(RuntimeError, "FINNOX_MIC_SOURCE"):
                await select_microphone("RMC-B")

    async def test_worker_should_describe_full_radar_frame_layout(self) -> None:
        worker = CaptureWorker("uid", [], dict)
        record = {"event": "frame", "frame": {
            "packet_index": 31, "timestamp_us": "15", "observed_ns": "27", "wire_version": 3,
            "adc_b64": base64.b64encode(bytes(4096)).decode(),
            "rx_mask": 3, "chirps": 2, "points": 256,
        }}
        with patch.object(worker, "_read", new=AsyncMock(return_value=record)):
            frames = worker.frames()
            frame = await anext(frames)
            await frames.aclose()
        self.assertEqual(frame["shape"], (2, 2, 256, 2))
        self.assertEqual(frame["axes"], ("rx", "chirp", "sample", "iq"))
        self.assertEqual(frame["capture_timestamp_ns"], 15000)

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "requires FFmpeg")
    async def test_finnox_should_upload_mp4_and_poll_until_result_is_published(self) -> None:
        clip = await _run([
            "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=30",
            "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000", "-t", str(CAPTURE_SECONDS),
            "-c:v", "libx264", "-threads", "2", "-preset", "ultrafast", "-tune", "zerolatency", "-g", "30",
            "-pix_fmt", "yuv420p", "-c:a", "aac", "-ac", "1", "-ar", "16000",
            "-movflags", "+frag_keyframe+empty_moov+default_base_moof", "-f", "mp4", "pipe:1",
        ])
        await validate_clip(clip, CAPTURE_SECONDS)
        await _run(["ffmpeg", "-v", "error", "-i", "pipe:0", "-map", "0:v", "-map", "0:a", "-f", "null", "-"],
                   source=clip)
        seen: list[tuple[str, str, str | None, str | None]] = []
        fields: dict[str, tuple[str, bytes]] = {}
        request_id = "analysis-from-server"

        class FileJobs(BaseHTTPRequestHandler):
            def log_message(self, *_args: object) -> None:
                pass

            def _reply(self, status: int, payload: dict, retry_after: str = "") -> None:
                seen.append((self.command, self.path, self.headers.get("Authorization"),
                             self.headers.get("Idempotency-Key")))
                data = json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                if retry_after:
                    self.send_header("Retry-After", retry_after)
                self.end_headers()
                self.wfile.write(data)

            def do_POST(self) -> None:
                body = self.rfile.read(int(self.headers["Content-Length"]))
                header = f'Content-Type: {self.headers["Content-Type"]}\r\n\r\n'.encode()
                message = BytesParser(policy=policy.default).parsebytes(header + body)
                for part in message.iter_parts():
                    name = part.get_param("name", header="content-disposition")
                    data = part.get_payload(decode=True)
                    if isinstance(name, str) and isinstance(data, bytes):
                        fields[name] = (part.get_content_type(), data)
                self._reply(202, {"request_id": request_id})

            def do_GET(self) -> None:
                if len(seen) == 1:
                    self._reply(429, {"detail": {"code": "RATE_LIMITED", "message": "请稍后查询"}}, retry_after="7")
                elif len(seen) == 2:
                    self._reply(200, {"request_id": request_id, "status": "queued"})
                elif len(seen) == 3:
                    self._reply(200, {"request_id": request_id, "status": "processing"})
                else:
                    self._reply(200, {"request_id": request_id, "status": "completed", "result": OPEN_RESULT})

        with ThreadingHTTPServer(("127.0.0.1", 0), FileJobs) as server:
            thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
            thread.start()
            try:
                with patch("emotion_api.asyncio.sleep", new_callable=AsyncMock) as wait:
                    result = await analyze(
                        clip, f"http://127.0.0.1:{server.server_port}/base/", "test-token",
                        radar_context=describe_vitals([SAMPLE], 1000.0, CAPTURE_SECONDS, reference_age=5.0),
                    )
                    self.assertEqual([call.args[0] for call in wait.await_args_list], [7, 5, 5])
            finally:
                await asyncio.to_thread(server.shutdown)
                thread.join()

        self.assertEqual(result["label"], "欣慰")
        self.assertEqual(result["raw"], OPEN_RESULT)
        self.assertEqual(set(fields), {"file", "prompt", "scene", "segment_step_seconds"})
        self.assertEqual(fields["file"], ("video/mp4", clip))
        self.assertEqual(fields["segment_step_seconds"][1], b"5")
        submitted_prompt = fields["prompt"][1].decode()
        self.assertIn("同期心率：+1.0 秒 72；同期呼吸率：+1.0 秒 14", submitted_prompt)
        self.assertIn("生理读数仅作辅助背景", submitted_prompt)
        self.assertLessEqual(len(submitted_prompt), 1000)
        self.assertNotIn("\n", submitted_prompt)
        status_url = f"/base/v1/analyses/{request_id}"
        self.assertEqual([(method, path) for method, path, _, _ in seen],
                         [("POST", "/base/v1/analyses")] + [("GET", status_url)] * 4)
        self.assertTrue(all(auth == "Bearer test-token" for _, _, auth, _ in seen))
        self.assertEqual(UUID(seen[0][3] or "").version, 4)
        self.assertTrue(all(key is None for _, _, _, key in seen[1:]))

    async def test_finnox_should_stop_on_terminal_failure_and_report_the_cloud_error(self) -> None:
        for status, code in [("failed", "ALGORITHM_FAILED"), ("not_executed", "QUEUE_EXPIRED")]:
            replies = [
                {"request_id": "analysis-from-server"},
                {"request_id": "analysis-from-server", "status": status,
                 "error": {"code": code, "message": "模拟任务失败"}},
            ]
            with self.subTest(status=status), patch("emotion_api._http_json", side_effect=replies) as request:
                with self.assertRaisesRegex(RuntimeError, f"{code} / 模拟任务失败"):
                    await analyze(b"mp4", "http://127.0.0.1", "test-token")
                self.assertEqual(request.call_count, 2)

    async def test_finnox_should_surface_the_tls_cause_of_a_failed_upload(self) -> None:
        error = URLError(ssl.SSLEOFError(8, "fixture connection closed"))
        with patch("emotion_api.urlopen", side_effect=error) as request:
            with self.assertRaisesRegex(RuntimeError, "Finnox提交任务连接失败（TLS SSLEOFError）"):
                await analyze(b"mp4", "http://127.0.0.1", "test-token")
            request.assert_called_once()

    async def test_round_should_analyze_without_radar_and_send_the_base_prompt(self) -> None:
        board = {"uuid": "RMC-A", "mode": "APP", "links": {"camera": {"path": "/dev/video0"}}}
        clip = b"fixture-mp4"
        for radar_url in ("", "ws://127.0.0.1:18765/emoraos/v3/radar"):
            with self.subTest(radar_url=radar_url):
                settings = replace(Settings.from_env(), camera=None, rmc_uid="", radar_url=radar_url,
                                   finnox_url="https://finnox.example.test", finnox_token="test-token",
                                   deepseek_key="test-key")
                demo = Demo(settings)
                replies = [
                    {"request_id": "fixture"},
                    {"request_id": "fixture", "status": "completed", "result": OPEN_RESULT},
                ]
                with (
                    patch("radar.scan_boards", new=AsyncMock(return_value=[board])),
                    patch("demo.check_inputs"),
                    patch("demo.select_microphone", return_value="alsa_input.usb-rmc-a"),
                    patch("demo.run_radar") as run_radar,
                    patch("demo.LOG.warning"),
                    patch("demo.capture_clip", new=AsyncMock(return_value=clip)),
                    patch("emotion_api._http_json", side_effect=replies) as request,
                    patch("demo.classify", return_value="happy"),
                    patch("demo.RESULT_HOLD", 0),
                    patch("demo.time.time", return_value=1000.0),
                ):
                    demo.led_online = True
                    await demo._radar()
                    run_radar.assert_not_awaited()
                    state = await demo.snapshot()
                    self.assertEqual(state["radar_enabled"], bool(radar_url))
                    self.assertEqual(state["can_retry_radar"], bool(radar_url))
                    self.assertFalse(state["radar_ready"])
                    self.assertEqual(state["phase"], "ready")
                    self.assertEqual(demo._effect(), "ready")
                    if radar_url:
                        # A fresh arrival can still refer to a capture outside this clip's window.
                        demo._update_stream("stream1")
                        demo._sample("stream1", {**SAMPLE, "timestamp": 990.0})
                    self.assertTrue(await demo.request_analysis())
                    assert demo.round_task is not None
                    await demo.round_task

                self.assertEqual(request.call_count, 2)
                upload = request.call_args_list[0].args[0]
                header = f'Content-Type: {upload.get_header("Content-type")}\r\n\r\n'.encode()
                message = BytesParser(policy=policy.default).parsebytes(header + upload.data)
                fields = {part.get_param("name", header="content-disposition"): part.get_payload(decode=True)
                          for part in message.iter_parts()}
                self.assertEqual(fields["file"], clip)
                self.assertEqual(fields["prompt"], OPEN_EMOTION_TASK.encode())
                self.assertEqual(demo.result["category"] if demo.result else None, "happy")

    async def test_round_should_keep_valid_radar_readings_after_a_disconnect_during_recording(self) -> None:
        with patch.dict("os.environ", {
            "FINNOX_API_BASE_URL": "https://finnox.example.test",
            "FINNOX_API_TOKEN": "test-finnox", "DEEPSEEK_API_KEY": "test-key",
        }):
            settings = Settings.from_env()
        demo = Demo(settings)
        selected_camera = settings.camera or Path("/dev/video0")
        selected_mic = "alsa_input.usb-rmc-a"
        board = {"uuid": "RMC-A", "links": {"camera": {"path": "/dev/video0"}}}
        with patch("demo.check_inputs") as check, patch("demo.select_microphone", return_value=selected_mic):
            await demo._check_media(board)
            check.assert_called_once_with(selected_camera)
        demo.led_online = True
        self.assertEqual((await demo.snapshot())["phase"], "ready")
        clip = b"fixture-mp4"

        async def capture_with_radar(*_args: object, **_kwargs: object) -> bytes:
            demo._update_stream("stream1")
            demo._sample("stream1", {"heart_rate": 74.0, "breath_rate": 16.0, "timestamp": 1000.2})
            demo._update_stream(None)
            return clip

        with (
            patch("demo.capture_clip", side_effect=capture_with_radar) as capture,
            patch("demo.analyze", new=AsyncMock(return_value=emotion_result(OPEN_RESULT))) as analyze_file,
            patch("demo.classify", return_value="happy"),
            patch("demo.RESULT_HOLD", 0.12),
            patch("demo.time.time", return_value=1000.0),
        ):
            self.assertTrue(await demo.request_analysis())
            self.assertFalse(await demo.request_analysis())
            self.assertEqual((await demo.snapshot())["phase"], "recording")
            for _ in range(40):
                if (await demo.snapshot())["phase"] == "result":
                    break
                await asyncio.sleep(0.002)
            self.assertEqual((await demo.snapshot())["phase"], "result")
            self.assertEqual(demo._effect(), "happy")
            self.assertEqual((await demo.snapshot())["replay_id"], 1)
            self.assertEqual(demo.replay, (1, clip))
            assert demo.round_task is not None
            await demo.round_task
            capture.assert_awaited_once_with(selected_camera, selected_mic, settings.fps, on_preview=None)
            analyze_file.assert_awaited_once_with(
                clip, settings.finnox_url, settings.finnox_token,
                radar_context="毫米波雷达估计（时间相对录制起点，单位次/分）：同期心率：+0.2 秒 74；同期呼吸率：+0.2 秒 16。",
            )
        self.assertEqual((await demo.snapshot())["phase"], "ready")
        self.assertFalse((await demo.snapshot())["radar_ready"])
        self.assertFalse(demo.round_samples)
        self.assertEqual(demo.result["label"] if demo.result else None, "欣慰")

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "requires FFmpeg")
    async def test_recording_should_emit_preview_frames_and_a_playable_mp4_from_one_input(self) -> None:
        preview_frames: list[bytes] = []
        with TemporaryDirectory() as temp_dir:
            source = Path(temp_dir) / "test.mjpeg"
            source.write_bytes(await _run([
                "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=160x90:r=15",
                "-t", "2", "-c:v", "mjpeg", "-threads", "1", "-f", "mjpeg", "pipe:1",
            ]))
            clip = await _capture_with_preview([
                "ffmpeg", "-v", "error", "-f", "mjpeg", "-framerate", "15", "-i", str(source),
                "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000", "-t", "2",
                "-map", "0:v", "-map", "1:a", "-c:v", "libx264", "-threads", "2", "-tune", "zerolatency",
                "-pix_fmt", "yuv420p", "-c:a", "aac", "-ar", "16000",
                "-movflags", "+frag_keyframe+empty_moov+default_base_moof", "-f", "mp4", "pipe:1",
            ], 2, preview_frames.append)
        await validate_clip(clip, 2)
        self.assertEqual(len(preview_frames), 30)
        self.assertTrue(all(frame.startswith(bytes.fromhex("ffd8")) for frame in preview_frames))

    async def test_media_endpoints_should_serve_only_current_clip_and_support_seek_ranges(self) -> None:
        demo = Demo(Settings.from_env())
        demo.preview_frame = b"test-jpeg"
        demo.replay = (2, b"0123456789")
        with make_server(demo, 0) as server:
            base = f"http://127.0.0.1:{server.server_port}"
            thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
            thread.start()

            def read(path: str, byte_range: str = "") -> tuple[int, str | None, str, bytes]:
                request = Request(base + path, headers={"Range": byte_range} if byte_range else {})
                try:
                    with urlopen(request, timeout=2) as response:
                        return (response.status, response.headers.get("Content-Range"),
                                response.headers.get("Cross-Origin-Resource-Policy") or "", response.read())
                except HTTPError as error:
                    with error:
                        return error.code, error.headers.get("Content-Range"), "", b""

            try:
                self.assertEqual(await asyncio.to_thread(read, "/api/preview"), (200, None, "same-origin", b"test-jpeg"))
                self.assertEqual(await asyncio.to_thread(read, "/api/replay/1"), (404, None, "", b""))
                self.assertEqual(await asyncio.to_thread(read, "/api/replay/2", "bytes=2-5"),
                                 (206, "bytes 2-5/10", "same-origin", b"2345"))
                self.assertEqual(await asyncio.to_thread(read, "/api/replay/2", "bytes=20-"),
                                 (416, "bytes */10", "", b""))
            finally:
                await asyncio.to_thread(server.shutdown)
                thread.join()
