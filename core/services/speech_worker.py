"""Private framed-stdio worker. Imports the model only after receiving audio."""

from contextlib import redirect_stdout
from functools import cache
from io import BytesIO
import json
import struct
import sys

MAX_AUDIO_BYTES = 5_000_000


@cache
def _model():
    from faster_whisper import WhisperModel

    return WhisperModel("small", device="cpu", compute_type="int8")


def _transcribe(model, audio):
    with BytesIO(audio) as stream:
        segments, _ = model.transcribe(stream, language="ru", vad_filter=True)
        return " ".join(segment.text.strip() for segment in segments).strip()[:50000]


def _read(stream, size):
    chunks = bytearray()
    while len(chunks) < size:
        part = stream.read(size - len(chunks))
        if not part:
            raise EOFError
        chunks.extend(part)
    return bytes(chunks)


def _send(stream, event, **values):
    body = json.dumps({"event": event, **values}, ensure_ascii=False).encode("utf-8")
    stream.write(struct.pack("!I", len(body)) + body)
    stream.flush()


def main():
    source, output = sys.stdin.buffer, sys.stdout.buffer
    while True:
        try:
            size = struct.unpack("!I", _read(source, 4))[0]
            if not 0 < size <= MAX_AUDIO_BYTES:
                return
            audio = _read(source, size)
        except EOFError:
            return
        try:
            if not _model.cache_info().currsize:
                _send(output, "model_loading")
                with redirect_stdout(sys.stderr):
                    model = _model()
                _send(output, "model_ready")
            else:
                model = _model()
            with redirect_stdout(sys.stderr):
                text = _transcribe(model, audio)
            _send(output, "result", text=text)
        except Exception as error:
            _send(output, "error", error_type=type(error).__name__)


if __name__ == "__main__":
    main()
