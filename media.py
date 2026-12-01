"""Capture a short RMC audio and video clip entirely in memory."""

from __future__ import annotations

import asyncio
import json
import math
import os
import shutil
import socket
from collections.abc import Callable
from pathlib import Path
from typing import Any

CAPTURE_SECONDS = 5
WIDTH = 640
HEIGHT = 360
AUDIO_RATE = 16000
CLIP_LIMIT = 2_500_000


def check_inputs(camera: Path) -> None:
    """Check camera access and encoder tools without recording."""
    if not camera.is_char_device():
        raise RuntimeError("找不到 RMC 摄像头设备节点")
    if not os.access(camera, os.R_OK | os.W_OK):
        raise RuntimeError("当前用户无法访问摄像头")
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        raise RuntimeError("缺少 FFmpeg 或 FFprobe")


async def select_microphone(rmc_uid: str, microphone: str = "") -> str:
    """Use the selected RMC's input or an explicit PulseAudio source name."""
    output = await _run(["pactl", "list", "short", "sources"], timeout=4)
    names = [
        fields[1] for line in output.decode().splitlines()
        if len(fields := line.split()) >= 2 and fields[1] != "default" and not fields[1].endswith(".monitor")
    ]
    if microphone:
        if microphone not in names:
            raise RuntimeError("音频服务中没有找到 FINNOX_MIC_SOURCE 指定的麦克风输入")
        return microphone
    matching = [name for name in names if rmc_uid.casefold() in name.casefold()]
    if len(matching) != 1:
        problem = "未找到" if not matching else "找到多个"
        raise RuntimeError(f"{problem}这台 RMC 的麦克风输入，请检查连接或设置 FINNOX_MIC_SOURCE")
    return matching[0]


async def _run(
    arguments: list[str], *, source: bytes | None = None, timeout: float = 8,
    preview_socket: socket.socket | None = None,
) -> bytes:
    try:
        process = await asyncio.create_subprocess_exec(
            *arguments, stdin=asyncio.subprocess.PIPE if source is not None else asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            pass_fds=(preview_socket.fileno(),) if preview_socket is not None else (),
        )
    finally:
        if preview_socket is not None:
            preview_socket.close()
    try:
        output, errors = await asyncio.wait_for(process.communicate(source), timeout)
    except BaseException:
        _kill_if_running(process)
        await process.communicate()
        raise
    if process.returncode:
        problem = errors.decode(errors="replace").strip().splitlines()
        message = problem[-1] if problem else "请检查设备是否被占用"
        raise RuntimeError(f"音视频处理失败：{message[:220]}")
    return output


def _kill_if_running(process: asyncio.subprocess.Process) -> None:
    if process.returncode is None:
        try:
            process.kill()
        except ProcessLookupError:
            pass


def _camera_input(camera: Path) -> list[str]:
    return [
        "-thread_queue_size", "32", "-f", "v4l2", "-timestamps", "abs",
        "-framerate", "30", "-input_format", "mjpeg", "-video_size", f"{WIDTH}x{HEIGHT}",
        "-i", str(camera),
    ]


async def _read_preview(reader: asyncio.StreamReader, on_frame: Callable[[bytes], None]) -> None:
    while line := await asyncio.wait_for(reader.readline(), 4):
        if not line.lower().startswith(b"content-length:"):
            continue
        length = int(line.split(b":", 1)[1])
        if not 0 < length <= CLIP_LIMIT:
            raise RuntimeError("摄像头预览帧大小无效")
        await reader.readexactly(2)  # Blank line after the FFmpeg multipart headers.
        on_frame(await asyncio.wait_for(reader.readexactly(length), 4))


async def preview_camera(camera: Path, on_frame: Callable[[bytes], None]) -> None:
    """Open the RMC camera alone and forward its MJPEG frames without re-encoding."""
    process = await asyncio.create_subprocess_exec(
        "ffmpeg", "-v", "error", "-nostdin", *_camera_input(camera),
        "-map", "0:v:0", "-c:v", "copy", "-f", "mpjpeg", "pipe:1",
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
    )
    assert process.stdout is not None
    try:
        await _read_preview(process.stdout, on_frame)
    finally:
        _kill_if_running(process)
        await process.stdout.read()
        await process.wait()


async def _capture_with_preview(
    arguments: list[str], duration: float, on_frame: Callable[[bytes], None],
) -> bytes:
    # The extra output uses the same capture input and keeps MP4 on stdout.
    read_end, write_end = socket.socketpair()
    with read_end, write_end:
        reader, transport = await asyncio.open_connection(sock=read_end)
        frames = asyncio.create_task(_read_preview(reader, on_frame))
        recording = asyncio.create_task(_run([
            *arguments, "-map", "0:v:0", "-c:v", "copy", "-t", str(duration),
            "-f", "mpjpeg", f"pipe:{write_end.fileno()}",
        ], timeout=12, preview_socket=write_end))
        try:
            container, _ = await asyncio.gather(recording, frames)
            return container
        finally:
            transport.close()
            for task in (frames, recording):
                task.cancel()
            await asyncio.gather(frames, recording, return_exceptions=True)
            await transport.wait_closed()


def _stream_span(info: dict[str, Any], kind: str) -> tuple[float, float]:
    indexes = {stream["index"] for stream in info.get("streams", []) if stream["codec_type"] == kind}
    timestamps = []
    for packet in info.get("packets", []):
        if packet["stream_index"] in indexes and "pts_time" in packet:
            timestamp = float(packet["pts_time"])
            if math.isfinite(timestamp):
                timestamps.append(timestamp)
    if len(timestamps) < 2:
        raise RuntimeError(f"录制结果缺少有效的 {kind} 时长")
    return min(timestamps), max(timestamps)


async def validate_clip(container: bytes, duration: float) -> None:
    """Check that both tracks cover the recording before submitting the file."""
    if not container or len(container) >= CLIP_LIMIT:
        raise RuntimeError("音视频为空或超过单轮大小限制")
    info = json.loads(await _run([
        "ffprobe", "-v", "error", "-show_packets", "-show_streams", "-show_entries",
        "stream=index,codec_type:packet=stream_index,pts_time", "-of", "json", "pipe:0",
    ], source=container))
    video_start, video_end = _stream_span(info, "video")
    audio_start, audio_end = _stream_span(info, "audio")
    if min(video_end, audio_end) - max(video_start, audio_start) < duration * 0.7:
        raise RuntimeError("音视频有效重叠不足，请检查摄像头或麦克风")


async def capture_clip(
    camera: Path, microphone: str, fps: int, duration: float = CAPTURE_SECONDS, *,
    on_preview: Callable[[bytes], None] | None = None,
) -> bytes:
    """Record both USB streams into one MP4 in memory."""
    check_inputs(camera)
    if not microphone or microphone == "default" or microphone.endswith(".monitor"):
        raise RuntimeError("请配置明确的 RMC 麦克风输入名称")
    arguments = [
        "ffmpeg", "-v", "error", "-nostdin", "-copyts", "-start_at_zero", *_camera_input(camera),
        "-thread_queue_size", "32", "-f", "pulse", "-wallclock", "1", "-isync", "0",
        "-sample_rate", "48000", "-channels", "2", "-i", microphone,
        "-map", "0:v:0", "-map", "1:a:0", "-t", str(duration),
        "-vf", f"fps={fps}", "-c:v", "libx264", "-threads", "2", "-pix_fmt", "yuv420p",
        "-preset", "ultrafast", "-tune", "zerolatency",
        "-g", str(fps), "-crf", "26", "-maxrate", "1200k", "-bufsize", "1200k",
        "-c:a", "aac", "-b:a", "64k", "-ac", "1", "-ar", str(AUDIO_RATE),
        "-movflags", "+frag_keyframe+empty_moov+default_base_moof",
        "-fs", str(CLIP_LIMIT), "-f", "mp4", "pipe:1",
    ]
    if on_preview is None:
        container = await _run(arguments, timeout=12)
    else:
        container = await _capture_with_preview(arguments, duration, on_preview)
    await validate_clip(container, duration)
    return container
