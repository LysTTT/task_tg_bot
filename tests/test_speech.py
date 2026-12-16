import asyncio
from io import BytesIO
import struct
import sys
from time import time

import pytest
from unittest.mock import AsyncMock

from core.services.speech import SpeechRecognizer, SpeechRecognitionError

# A real subprocess with the same framing protocol. Deliberately hangs or exits
# so the tests verify OS process cleanup, rather than merely mocking a timeout.
WORKER = r"""
import json, struct, sys, time
source, target = sys.stdin.buffer, sys.stdout.buffer
while True:
    header = source.read(4)
    if not header:
        break
    size = struct.unpack('!I', header)[0]
    audio = source.read(size)
    if audio == b'hang':
        time.sleep(60)
    if audio == b'crash':
        sys.exit(5)
    if audio == b'flood':
        target.write(struct.pack('!I', 99999999) + b'x' * 500000); target.flush(); time.sleep(60)
    if audio == b'bad-frame':
        target.write(struct.pack('!I', 99999999)); target.flush(); continue
    result = {'event':'error','error_type':'DecodeError'} if audio == b'error' else {'event':'result','text':'' if audio == b'silent' else 'recognized text'}
    body = json.dumps(result).encode()
    target.write(struct.pack('!I', len(body)) + body)
    target.flush()
"""


def recognizer():
    return SpeechRecognizer((sys.executable, "-u", "-c", WORKER))


@pytest.mark.asyncio
async def test_worker_is_lazy_reused_and_restarts_after_timeout():
    service = recognizer()
    assert service._process is None
    try:
        assert await service.transcribe(b"ok", timeout=5) == "recognized text"
        first = service._process
        assert await service.transcribe(b"ok", timeout=5) == "recognized text"
        assert service._process is first
        assert await service.transcribe(b"silent", timeout=5) == ""
        assert service._process is first
        heartbeat = asyncio.Event()
        asyncio.get_running_loop().call_later(0.02, heartbeat.set)
        with pytest.raises(TimeoutError):
            await service.transcribe(b"hang", timeout=0.15)
        assert heartbeat.is_set()
        assert first.returncode is not None and service._process is None
        assert await service.transcribe(b"ok", timeout=5) == "recognized text"
        assert service._process.pid != first.pid
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_cancelled_handler_kills_worker_and_next_voice_succeeds():
    service = recognizer()
    try:
        await service.transcribe(b"ok", timeout=5)
        first = service._process
        task = asyncio.create_task(service.transcribe(b"hang", timeout=5))
        await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert first.returncode is not None and service._process is None
        assert await service.transcribe(b"ok", timeout=5) == "recognized text"
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_waiting_request_timeout_does_not_kill_another_recording():
    service = recognizer()
    task = None
    try:
        await service.transcribe(b"ok", timeout=5)
        first = service._process
        task = asyncio.create_task(service.transcribe(b"hang", timeout=5))
        await asyncio.sleep(0.05)
        with pytest.raises(TimeoutError):
            await service.transcribe(b"ok", timeout=0.05)
        assert service._process is first and first.returncode is None
    finally:
        if task is not None:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        await service.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("audio", [b"crash", b"bad-frame", b"error", b"flood"])
async def test_worker_failure_releases_slot_and_allows_retry(audio):
    service = recognizer()
    try:
        await service.transcribe(b"ok", timeout=5)
        first = service._process
        with pytest.raises((SpeechRecognitionError, asyncio.IncompleteReadError)):
            await service.transcribe(audio, timeout=5)
        assert first.returncode is not None and service._process is None
        assert await service.transcribe(b"ok", timeout=5) == "recognized text"
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_voice_handler_timeout_clears_draft_and_keeps_bot_usable(monkeypatch):
    from aiogram import Bot
    from aiogram.fsm.context import FSMContext
    from aiogram.fsm.storage.base import StorageKey
    from aiogram.fsm.storage.memory import MemoryStorage
    from aiogram.types import CallbackQuery, Message
    from datetime import UTC, datetime
    from bot.handlers import drafts

    state = FSMContext(
        MemoryStorage(), StorageKey(bot_id=123456, chat_id=1001, user_id=1001)
    )
    await state.update_data(
        ai_task={"nonce": "first", "expires": time() + 900, "voice_id": "file"}
    )
    transcribe = AsyncMock(side_effect=TimeoutError())
    prepare = AsyncMock()
    monkeypatch.setattr(drafts, "transcribe_voice", transcribe)
    monkeypatch.setattr(drafts, "prepare_draft", prepare)
    monkeypatch.setattr(
        Bot,
        "download",
        AsyncMock(side_effect=lambda *args, **kwargs: BytesIO(b"voice")),
    )
    transport = AsyncMock()
    async with Bot("123456:test") as bot:
        monkeypatch.setattr(bot.session, "make_request", transport)

        def callback(nonce):
            message = Message(
                message_id=1,
                date=datetime.now(UTC),
                chat={"id": 1001, "type": "private"},
                text="Voice",
            ).as_(bot)
            return CallbackQuery(
                id="test",
                from_user={"id": 1001, "is_bot": False, "first_name": "Test"},
                chat_instance="test",
                message=message,
                data="send_voice_ai:" + nonce,
            ).as_(bot)

        await drafts.draft_voice(callback("first"), bot, None, state, None)
        assert (await state.get_data()).get("ai_task") == {}
        assert await state.get_state() is None
        prepare.assert_not_awaited()
        assert any(
            "2 минуты" in str(getattr(call.args[1], "text", ""))
            for call in transport.await_args_list
        )
        await state.update_data(
            ai_task={"nonce": "second", "expires": time() + 900, "voice_id": "file"}
        )
        transcribe.side_effect = None
        transcribe.return_value = "Купить хлеб"
        await drafts.draft_voice(callback("second"), bot, None, state, None)
        prepare.assert_awaited_once()
        assert prepare.await_args.kwargs["text"] == "Купить хлеб"


def test_model_import_and_construction_only_happen_once_when_audio_arrives(monkeypatch):
    import json
    from types import SimpleNamespace
    from core.services import speech_worker

    speech_worker._model.cache_clear()
    constructed = []

    class Model:
        def __init__(self, *args, **kwargs):
            constructed.append((args, kwargs))

        def transcribe(self, audio, **kwargs):
            return iter([SimpleNamespace(text="Купить хлеб")]), None

    monkeypatch.setitem(
        sys.modules, "faster_whisper", SimpleNamespace(WhisperModel=Model)
    )
    assert not constructed
    source = BytesIO(struct.pack("!I", 3) + b"one" + struct.pack("!I", 3) + b"two")
    output = BytesIO()
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(buffer=source))
    monkeypatch.setattr(sys, "stdout", SimpleNamespace(buffer=output))
    try:
        speech_worker.main()
        assert len(constructed) == 1
        assert constructed[0][0] == ("small",)
        assert constructed[0][1] == {"device": "cpu", "compute_type": "int8"}
        output.seek(0)
        results = []
        while header := output.read(4):
            results.append(json.loads(output.read(struct.unpack("!I", header)[0])))
        assert [item["event"] for item in results] == [
            "model_loading",
            "model_ready",
            "result",
            "result",
        ]
        assert results[-1]["text"] == "Купить хлеб"
    finally:
        speech_worker._model.cache_clear()
