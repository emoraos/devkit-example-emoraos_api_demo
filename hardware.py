"""The shared 8×8 LED palette and the Manager SDK's wireless frame writer."""

from __future__ import annotations

import logging
import math
import time
from collections.abc import Callable
from pathlib import Path
from threading import Event

from emoraos_manager import Client

LOG = logging.getLogger(__name__)
BRIGHTNESS = 48
SIDE = 8
BLACK = bytes(SIDE * SIDE * 3)
LED_LEASE_MS = 30_000
LED_VERIFICATION_WAIT = 20.0
LED_SETTINGS_POLL_INTERVAL = 0.5
PATTERNS = {
    "happy": ((8, 45, 14), (
        "........", "........", "..#..#..", "........", ".#....#.", "..####..", "........", "........",
    )),
    "calm": ((4, 36, 36), (
        "........", "........", "..#..#..", "........", "........", "..####..", "........", "........",
    )),
    "sad": ((8, 16, 48), (
        "........", "........", "..#..#..", ".....#..", "..####..", ".#....#.", "........", "........",
    )),
    "tense": ((40, 12, 42), (
        "........", ".#....#.", "..#..#..", "........", "...##...", "..#..#..", "........", "........",
    )),
    "angry": ((46, 5, 5), (
        "........", ".#....#.", "..#..#..", "...##...", "........", "..####..", ".#....#.", "........",
    )),
    "surprised": ((48, 36, 3), (
        "........", "........", "..#..#..", "........", "...##...", "..#..#..", "...##...", "........",
    )),
    "unknown": ((44, 22, 2), (
        "........", "..###...", ".#...#..", "....#...", "...#....", "........", "...#....", "........",
    )),
}
CATEGORIES = tuple(PATTERNS)


def render_frame(effect: str, now: float, *, beat_phase: float | None = None) -> bytes:
    """Render one RGB frame for the physical LED matrix."""
    if effect in PATTERNS:
        rgb, rows = PATTERNS[effect]
        return b"".join(bytes(rgb) if pixel == "#" else b"\0\0\0" for row in rows for pixel in row)
    if effect == "ready":
        return bytes((BRIGHTNESS,) * 3) * (SIDE * SIDE)
    if effect == "warming":
        level = round(6 + (math.sin(now * 2.4) + 1) * 9)
        return bytes((0, level, level)) * (SIDE * SIDE)
    if effect == "recording":
        border = bytes((3, 14, 32))
        if beat_phase is not None:
            pulse = max(0.0, 1 - beat_phase / 0.32)
            border = bytes((round(2 + 3 * pulse), round(6 + 14 * pulse), round(14 + 34 * pulse)))
        edge = border * SIDE
        middle = border + bytes(3 * (SIDE - 2)) + border
        return edge + middle * (SIDE - 2) + edge
    frame = bytearray(BLACK)
    for y in range(SIDE):
        for x in range(SIDE):
            offset = (SIDE * y + x) * 3
            if effect == "busy" and y == 3 and x == int(now * 8) % SIDE:
                frame[offset:offset + 3] = bytes((32, 32, 32))
            elif effect == "error" and (x == y or x + y == SIDE - 1):
                frame[offset:offset + 3] = bytes((35, 3, 3))
    return bytes(frame)


def select_led(client: Client, uid: str = "") -> str:
    """Use the explicit ID or discover the only online LED in Manager."""
    if uid:
        return uid
    leds = [
        device.uid for device in client.devices()
        if device.enabled and not device.fixture and device.raw.get("status") == "online"
        and "led.control" in device.operations
    ]
    if not leds:
        raise RuntimeError("未发现在线的 LED，请在 Manager 检查配对和连接状态")
    if len(leds) > 1:
        raise RuntimeError("检测到多台在线的 LED，请设置 FINNOX_LED_UID")
    return leds[0]


def run_led(
    access: Path, uid: str, stop: Event, next_frame: Callable[[], bytes], on_connected: Callable[[], None],
) -> None:
    """Stream the shared frame at the Manager's applied wireless rate until stopped."""
    with Client(str(access)) as client:
        if client.connection.scope != "operator":
            raise RuntimeError("LED 需要 Manager 导出的 operator 连接文件")
        led = client.led(select_led(client, uid))
        deadline = time.monotonic() + LED_VERIFICATION_WAIT
        while not stop.is_set():
            timeout = min(4.0, max(0.001, deadline - time.monotonic()))
            settings = led.read_settings(timeout=timeout)
            state = settings.get("state")
            transport = (settings.get("scope") or {}).get("transport")
            fps = (settings.get("effective") or {}).get("fps")
            if state == "active" and fps in (25, 50) and transport == "wireless":
                break
            reason = settings.get("reason") or state or "未应用"
            verifying = reason == "LED_SETTINGS_VERIFICATION_TIMEOUT" or (
                state == "requires_validation" and transport == "wireless"
            )
            remaining = deadline - time.monotonic()
            if not verifying or remaining <= 0:
                raise RuntimeError(f"请在 Manager 确认 LED 在线并应用无线全画面设置（{reason}）")
            # Manager can revalidate a saved wireless configuration in the background.
            stop.wait(min(LED_SETTINGS_POLL_INTERVAL, remaining))
        if stop.is_set():
            return
        with led.control(mode="frame", fps=fps, route="wireless", lease_ms=LED_LEASE_MS) as control:
            failures = 0
            connected = False
            try:
                while not stop.is_set():
                    started = time.monotonic()
                    receipt = control.frame(next_frame())
                    if receipt.queued:
                        failures = 0
                        if not connected:
                            on_connected()
                            connected = True
                    else:
                        failures += 1
                        if failures >= control.fps * 2:
                            raise RuntimeError(f"LED 画面未入队：{receipt.reason}")
                    stop.wait(max(0, 1 / control.fps - (time.monotonic() - started)))
            finally:
                release = control.release()
                if not release or not release.applied or not (release.raw.get("result") or {}).get("output_stopped"):
                    LOG.warning("LED 停止回执未确认，请在 Manager 检查目标 LED")
