"""A fake OpenAI-compatible speech-to-text server, for test stacks (#1086).

Answers ``POST /v1/audio/transcriptions`` as OpenAI's API does, with canned,
deterministic ``verbose_json`` sized to the audio it is sent, so an end-to-end
stack can run the transcription endpoint with no model and no outside network.
Standard library only. Run it on the stack's internal network and point
Settings > Transcription > Transcription endpoint at
``http://<container name>:8000/v1``; docs/DEVELOPMENT.md has the commands.

It never listens to the audio: it reads the WAV's length, answers one canned
sentence for every five seconds of it, and answers nothing for a file of
nothing but zeros, such as the second of silence Test connection sends. The model chooses the answer:

- ``fake-stt``: OpenAI's shape. Segments, and the words in a top-level
  ``words`` list without their punctuation.
- ``fake-stt-segment-words``: a faster-whisper server's shape, with each
  segment's words inside it, spaced and punctuated.
- ``fake-stt-no-words``: segments only, so Nojoin's forced aligner times the
  words. That loads a model, so a CPU-only test stack should not use it.
- ``fake-stt-no-granularities``: refuses ``timestamp_granularities[]`` with a
  400 and then answers as ``fake-stt-no-words`` does.
- ``fake-stt-text``: plain ``{"text": ...}`` with no timestamps at all.
- ``fake-stt-401``, ``fake-stt-429`` (with a ``Retry-After`` of
  ``--retry-after`` seconds), ``fake-stt-500`` and ``fake-stt-slow`` (answers
  after ``--slow-seconds``) fail on purpose.

``--api-key`` makes every request need ``Authorization: Bearer <key>``. An
upload over 25 MB is refused with a 413, as OpenAI refuses one. The log line
for a request names its model, length and answer, never the key, the audio or
the text.

    python scripts/dev/fake_stt_server.py --host 0.0.0.0 --port 8000
"""

from __future__ import annotations

import argparse
import io
import json
import signal
import sys
import time
import wave
from email.parser import BytesParser
from email.policy import HTTP
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

ROUTE_SUFFIX = "/audio/transcriptions"
MAX_UPLOAD_BYTES = 25 * 1024 * 1024
DEFAULT_RETRY_AFTER_SECONDS = 30
DEFAULT_SLOW_SECONDS = 120.0

# One sentence for every SEGMENT_SECONDS of audio, SPEECH_SECONDS long.
SEGMENT_SECONDS = 5.0
SPEECH_SECONDS = 4.0
SPEECH_OFFSET_SECONDS = 0.2

SENTENCES = (
    "This transcript comes from the fake transcription server.",
    "It does not listen to the audio, so every meeting reads the same.",
    "Alice Example asked for the quarterly figures by Friday.",
    "Bob Example agreed to send the draft after lunch, as planned.",
    "Carol Example wants the budget review moved to Tuesday.",
    "Nobody objected, and the meeting moved on to the roadmap.",
)

MODELS = (
    "fake-stt",
    "fake-stt-segment-words",
    "fake-stt-no-words",
    "fake-stt-no-granularities",
    "fake-stt-text",
    "fake-stt-401",
    "fake-stt-429",
    "fake-stt-500",
    "fake-stt-slow",
)


class RequestError(Exception):
    """A refusal, with the status and the OpenAI-shaped error to send."""

    def __init__(
        self,
        status: HTTPStatus,
        message: str,
        headers: dict[str, str] | None = None,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.message = message
        self.headers = headers or {}


def parse_form(content_type: str, body: bytes) -> tuple[dict[str, list[str]], bytes]:
    """The text fields of a multipart form, and the bytes of its ``file``."""
    if not content_type.lower().startswith("multipart/form-data"):
        raise RequestError(
            HTTPStatus.BAD_REQUEST, "the request must be multipart/form-data"
        )
    message = BytesParser(policy=HTTP).parsebytes(
        b"Content-Type: " + content_type.encode("latin-1") + b"\r\n\r\n" + body
    )
    if not message.is_multipart():
        raise RequestError(HTTPStatus.BAD_REQUEST, "the form could not be read")
    fields: dict[str, list[str]] = {}
    audio = b""
    for part in message.iter_parts():
        name = part.get_param("name", header="content-disposition")
        payload = part.get_payload(decode=True) or b""
        if name == "file":
            audio = payload
        elif isinstance(name, str):
            fields.setdefault(name, []).append(payload.decode("utf-8"))
    if not audio:
        raise RequestError(HTTPStatus.BAD_REQUEST, "the form has no file")
    return fields, audio


def read_wav(audio: bytes) -> tuple[float, bool]:
    """The WAV's length in seconds, and whether it holds nothing but zeros."""
    try:
        with wave.open(io.BytesIO(audio), "rb") as wav:
            frames = wav.getnframes()
            rate = wav.getframerate()
            data = wav.readframes(frames)
    except (wave.Error, EOFError) as error:
        raise RequestError(
            HTTPStatus.BAD_REQUEST, "the file is not a WAV this server reads"
        ) from error
    if rate <= 0:
        raise RequestError(HTTPStatus.BAD_REQUEST, "the WAV has no sample rate")
    return frames / rate, not data.strip(b"\x00")


def _bare(word: str) -> str:
    return word.strip(".,;:!?")


def transcription(
    model: str, duration: float, silent: bool, language: str | None
) -> dict[str, Any]:
    """The canned ``verbose_json`` answer for ``duration`` seconds of audio."""
    segments: list[dict[str, Any]] = []
    words: list[dict[str, Any]] = []
    if not silent:
        index = 0
        while True:
            start = index * SEGMENT_SECONDS + SPEECH_OFFSET_SECONDS
            if start >= duration - 0.5:
                break
            end = min(start + SPEECH_SECONDS, duration)
            sentence = SENTENCES[index % len(SENTENCES)]
            tokens = sentence.split(" ")
            step = (end - start) / len(tokens)
            timed = [
                {
                    "word": token,
                    "start": round(start + k * step, 3),
                    "end": round(start + (k + 1) * step - 0.02, 3),
                }
                for k, token in enumerate(tokens)
            ]
            segment: dict[str, Any] = {
                "id": index,
                "start": round(start, 3),
                "end": round(end, 3),
                "text": f" {sentence}",
            }
            if model == "fake-stt-segment-words":
                segment["words"] = [
                    {**word, "word": f" {word['word']}", "probability": 0.9}
                    for word in timed
                ]
            else:
                words.extend({**word, "word": _bare(word["word"])} for word in timed)
            segments.append(segment)
            index += 1
    text = " ".join(segment["text"].strip() for segment in segments)
    if model == "fake-stt-text":
        return {"text": text}
    answer: dict[str, Any] = {
        "task": "transcribe",
        "language": language or "english",
        "duration": round(duration, 3),
        "text": text,
        "segments": segments,
    }
    if model == "fake-stt":
        answer["words"] = words
    return answer


class Handler(BaseHTTPRequestHandler):
    server_version = "FakeSTT/1.0"

    def do_GET(self) -> None:
        if self.path.rstrip("/").endswith("/models"):
            self._send_json(
                HTTPStatus.OK,
                {
                    "object": "list",
                    "data": [{"id": model, "object": "model"} for model in MODELS],
                },
            )
        else:
            self._send_error(HTTPStatus.NOT_FOUND, "not found")

    def do_POST(self) -> None:
        try:
            if not self.path.split("?", 1)[0].endswith(ROUTE_SUFFIX):
                raise RequestError(HTTPStatus.NOT_FOUND, "not found")
            length = int(self.headers.get("Content-Length") or 0)
            # Read before any refusal, so the client is not cut off mid-upload.
            body = self.rfile.read(length)
            if length > MAX_UPLOAD_BYTES:
                raise RequestError(
                    HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                    f"Maximum content size limit ({MAX_UPLOAD_BYTES}) exceeded",
                )
            self._check_key()
            fields, audio = parse_form(self.headers.get("Content-Type", ""), body)
            self._transcribe(fields, audio)
        except RequestError as error:
            self._note(f"{self.path} refused: {error.status.value}")
            self._send_error(error.status, error.message, error.headers)

    def _check_key(self) -> None:
        key = self.server.api_key  # type: ignore[attr-defined]
        if key and self.headers.get("Authorization") != f"Bearer {key}":
            raise RequestError(HTTPStatus.UNAUTHORIZED, "Incorrect API key provided")

    def _transcribe(self, fields: dict[str, list[str]], audio: bytes) -> None:
        model = (fields.get("model") or [""])[0]
        if model not in MODELS:
            raise RequestError(
                HTTPStatus.NOT_FOUND, f"The model {model!r} does not exist"
            )
        granularities = fields.get("timestamp_granularities[]", [])
        if model == "fake-stt-no-granularities" and granularities:
            raise RequestError(
                HTTPStatus.BAD_REQUEST,
                "Unrecognized request argument supplied: timestamp_granularities[]",
            )
        if model == "fake-stt-401":
            raise RequestError(HTTPStatus.UNAUTHORIZED, "Incorrect API key provided")
        if model == "fake-stt-429":
            raise RequestError(
                HTTPStatus.TOO_MANY_REQUESTS,
                "Rate limit reached",
                {"Retry-After": str(self.server.retry_after)},  # type: ignore[attr-defined]
            )
        if model == "fake-stt-500":
            raise RequestError(
                HTTPStatus.INTERNAL_SERVER_ERROR, "The server had an error"
            )
        if model == "fake-stt-slow":
            time.sleep(self.server.slow_seconds)  # type: ignore[attr-defined]
        if (fields.get("response_format") or ["json"])[0] != "verbose_json":
            answer: dict[str, Any] = {"text": ""}
        else:
            duration, silent = read_wav(audio)
            language = (fields.get("language") or [None])[0]
            answer = transcription(model, duration, silent, language)
        self._note(
            f"/audio/transcriptions model={model} bytes={len(audio)} "
            f"granularities={','.join(granularities) or 'none'} "
            f"segments={len(answer.get('segments', []))}"
        )
        self._send_json(HTTPStatus.OK, answer)

    def _send_error(
        self,
        status: HTTPStatus,
        message: str,
        headers: dict[str, str] | None = None,
    ) -> None:
        self._send_json(
            status,
            {"error": {"message": message, "type": "invalid_request_error"}},
            headers,
        )

    def _send_json(
        self,
        status: HTTPStatus,
        payload: dict[str, Any],
        headers: dict[str, str] | None = None,
    ) -> None:
        data = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(data)

    def _note(self, line: str) -> None:
        sys.stderr.write(f"fake-stt {line}\n")

    def log_message(self, format: str, *args: Any) -> None:
        self._note(format % args)


def build_server(
    host: str,
    port: int,
    *,
    api_key: str | None = None,
    retry_after: int = DEFAULT_RETRY_AFTER_SECONDS,
    slow_seconds: float = DEFAULT_SLOW_SECONDS,
) -> ThreadingHTTPServer:
    server = ThreadingHTTPServer((host, port), Handler)
    server.daemon_threads = True
    # Read by the handler.
    server.api_key = api_key  # type: ignore[attr-defined]
    server.retry_after = retry_after  # type: ignore[attr-defined]
    server.slow_seconds = slow_seconds  # type: ignore[attr-defined]
    return server


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument(
        "--api-key",
        default=None,
        help="the Bearer key every request must send; none by default",
    )
    parser.add_argument(
        "--retry-after",
        type=int,
        default=DEFAULT_RETRY_AFTER_SECONDS,
        help="the Retry-After fake-stt-429 sends, in seconds",
    )
    parser.add_argument(
        "--slow-seconds",
        type=float,
        default=DEFAULT_SLOW_SECONDS,
        help="how long fake-stt-slow takes to answer",
    )
    args = parser.parse_args(argv)

    server = build_server(
        args.host,
        args.port,
        api_key=args.api_key,
        retry_after=args.retry_after,
        slow_seconds=args.slow_seconds,
    )
    # As a container's PID 1, Python ignores SIGTERM unless it handles it, and
    # `docker stop` would wait out its timeout.
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    sys.stderr.write(f"fake-stt listening on {args.host}:{server.server_port}\n")
    try:
        server.serve_forever()
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
