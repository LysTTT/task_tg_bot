import asyncio
import json
import logging
from pathlib import Path
import struct
import subprocess
import sys

logger = logging.getLogger(__name__)
VOICE_TIMEOUT = 120
MAX_AUDIO_BYTES = 5_000_000
MAX_RESULT_BYTES = 262_144


class SpeechRecognitionError(RuntimeError):
    pass


class SpeechRecognizer:
    """A lazy, reusable worker that can be killed without blocking the bot."""

    def __init__(self, command=None):
        self._command = command or (
            sys.executable,
            "-u",
            "-m",
            "core.services.speech_worker",
        )
        self._lock = asyncio.Lock()
        self._process = None

    async def _start(self):
        if self._process is not None and self._process.returncode is None:
            return
        await self._stop()
        options = (
            {"creationflags": subprocess.CREATE_NO_WINDOW}
            if sys.platform == "win32"
            else {}
        )
        self._process = await asyncio.create_subprocess_exec(
            *self._command,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            cwd=Path(__file__).resolve().parents[2],
            **options,
        )
        logger.info("Процесс распознавания запущен: PID %s", self._process.pid)

    async def _stop(self):
        process, self._process = self._process, None
        if process is None:
            return
        if process.stdin is not None:
            process.stdin.close()
        if process.returncode is None:
            try:
                process.kill()
            except ProcessLookupError:
                pass
        # communicate drains stdout while waiting, so a full pipe cannot hold up
        # timeout cleanup (including on Windows).
        await process.communicate()
        if process.stdin is not None:
            try:
                await process.stdin.wait_closed()
            except (BrokenPipeError, ConnectionResetError):
                pass
        logger.info("Процесс распознавания остановлен: PID %s", process.pid)

    async def close(self):
        async with self._lock:
            await self._stop()

    async def transcribe(self, audio: bytes, *, timeout: float = VOICE_TIMEOUT) -> str:
        if not 0 < len(audio) <= MAX_AUDIO_BYTES:
            raise ValueError("Голосовое должно быть непустым и не больше 5 МБ.")
        # The deadline also includes waiting for another recording and model loading.
        async with asyncio.timeout(timeout):
            async with self._lock:
                try:
                    await self._start()
                    process = self._process
                    process.stdin.write(struct.pack("!I", len(audio)) + audio)
                    await process.stdin.drain()
                    while True:
                        size = struct.unpack("!I", await process.stdout.readexactly(4))[
                            0
                        ]
                        if not 0 < size <= MAX_RESULT_BYTES:
                            raise SpeechRecognitionError("InvalidWorkerFrame")
                        result = json.loads(await process.stdout.readexactly(size))
                        event = result.get("event")
                        if event == "model_loading":
                            logger.info(
                                "Загружаем faster-whisper small на CPU при первом распознавании"
                            )
                        elif event == "model_ready":
                            logger.info(
                                "Модель faster-whisper small загружена и готова к распознаванию"
                            )
                        elif event == "result" and isinstance(result.get("text"), str):
                            text = result["text"].strip()
                            logger.info(
                                "Голосовое распознано"
                                if text
                                else "В голосовом не найдена речь"
                            )
                            return text
                        elif event == "error":
                            raise SpeechRecognitionError(
                                str(result.get("error_type", "WorkerError"))[:100]
                            )
                        else:
                            raise SpeechRecognitionError("InvalidWorkerResponse")
                except BaseException:
                    # This includes timeout and handler cancellation. No native thread
                    # is left running after the lock has been released.
                    await self._stop()
                    raise


_recognizer = SpeechRecognizer()


async def transcribe_voice(audio: bytes) -> str:
    return await _recognizer.transcribe(audio)


async def close_speech() -> None:
    await _recognizer.close()
