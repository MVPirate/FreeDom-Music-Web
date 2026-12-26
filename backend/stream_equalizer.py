import asyncio
import hashlib
import re
import subprocess
import tempfile
import threading
import time
from pathlib import Path

from fastapi import HTTPException


FREQUENCIES = (60, 170, 310, 600, 1000, 3000, 6000, 12000, 14000, 16000)
CACHE = Path(tempfile.gettempdir()) / "freedom-stream-eq-v1"
RENDER_SLOT = threading.BoundedSemaphore(1)
IN_FLIGHT: dict[tuple[Path, tuple[int, ...]], asyncio.Task[Path]] = {}


def render(source: Path, gains: tuple[int, ...]) -> Path:
    stat = source.stat()
    if stat.st_size > 32 * 1024 * 1024:
        raise HTTPException(422, "Аудиофайл слишком большой для обработки.")
    key = hashlib.sha256(repr((source.resolve(), stat.st_size, stat.st_mtime_ns, gains)).encode()).hexdigest()
    destination = CACHE / f"{key}.mp3"
    if destination.is_file():
        return destination
    if not RENDER_SLOT.acquire(blocking=False):
        raise HTTPException(503, "Эквалайзер занят.")
    try:
        if destination.is_file():
            return destination
        CACHE.mkdir(mode=0o700, parents=True, exist_ok=True)
        for cached in CACHE.glob("*.mp3"):
            if cached.stat().st_mtime < time.time() - 3600:
                cached.unlink(missing_ok=True)
        if len(list(CACHE.glob("*.mp3"))) >= 128:
            raise HTTPException(503, "Кеш эквалайзера заполнен.")
        level, *bands = gains
        filters = [f"volume={level - max(0, max(bands) - 4)}dB"]
        filters.extend(f"equalizer=f={hz}:t=q:w=1.4:g={gain}"
                       for hz, gain in zip(FREQUENCIES, bands) if gain)
        filters.append("alimiter=limit=0.891:attack=3:release=120:level=false:latency=true")
        with tempfile.TemporaryDirectory(dir=CACHE) as directory:
            output = Path(directory) / "render.mp3"
            subprocess.run(
                ["ffmpeg", "-nostdin", "-loglevel", "error", "-i", str(source.resolve()),
                 "-map", "0:a:0", "-vn", "-af", ",".join(filters), "-t", "601",
                 "-c:a", "libmp3lame", "-q:a", "2", str(output)],
                check=True, timeout=30, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            probe = subprocess.run(
                ["ffprobe", "-v", "error", "-show_entries", "format=duration",
                 "-of", "default=noprint_wrappers=1:nokey=1", str(output)],
                check=True, timeout=5, capture_output=True, text=True,
            )
            if float(probe.stdout) > 600.1:
                raise HTTPException(422, "Трек слишком длинный для обработки.")
            output.replace(destination)
        return destination
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        raise HTTPException(503, "Не удалось подготовить звук с эквалайзером.") from error
    finally:
        RENDER_SLOT.release()


async def stream_file(source: Path, settings: str | None) -> Path:
    if settings is None:
        return source
    if not re.fullmatch(r"-?\d{1,2}(?:,-?\d{1,2}){10}", settings, re.ASCII):
        raise HTTPException(422, "Некорректные настройки эквалайзера.")
    gains = tuple(map(int, settings.split(",")))
    if any(abs(gain) > 12 for gain in gains):
        raise HTTPException(422, "Некорректные настройки эквалайзера.")
    if not any(gains):
        return source
    key = (source, gains)
    if key not in IN_FLIGHT:
        task = asyncio.create_task(asyncio.to_thread(render, source, gains))
        IN_FLIGHT[key] = task

        def finish(completed: asyncio.Task[Path]) -> None:
            IN_FLIGHT.pop(key, None)
            if not completed.cancelled():
                completed.exception()

        task.add_done_callback(finish)
    return await asyncio.shield(IN_FLIGHT[key])
