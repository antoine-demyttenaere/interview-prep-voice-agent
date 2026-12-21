"""Live speech-to-text: turns your voice into text while you speak, so the page can show it as you go.

- LiveTranscriber: the interface. transcribe(audio, language, on_text) reads audio pieces as they
  arrive, calls on_text(final, interim) each time the provider hears more, and returns the
  whole answer once the audio ends.
- DeepgramLiveSTT: Deepgram's streaming API. Unlike the pre-recorded API in stt.py (one HTTP
  request with the whole recording), it is a WebSocket: a connection that stays open both ways,
  so the audio goes in a piece at a time (every 250 ms from the browser) and text comes back
  while you are still talking.
- get_live_stt(): the provider chosen by STT_PROVIDER (created once, then reused).

Two kinds of text come back. An "interim" result is Deepgram's current guess for the words just
spoken; it can change as more audio arrives. A "final" result is a stretch of speech Deepgram won't
change any more. The answer is all the finals joined; the page shows the finals plus the latest
interim, in a lighter color.

When the audio ends (you pressed "Stop and send"), we send {"type": "CloseStream"}: Deepgram
then sends its last finals and a Metadata message with the audio's length, and closes. That
length is what it bills, so it is recorded in the usage table (app/costs/usage.py) under the
model "<STT_MODEL>-streaming" (priced in pricing.yaml; streaming costs more per minute than
pre-recorded). Failures raise SpeechError; the page then falls back to sending the recording to
POST /sessions/{id}/turn, which uses the pre-recorded API.

Used by the WebSocket route /sessions/{id}/listen (app/api/sessions.py). Tests replace it with a
fake (tests/test_live_transcription.py); DeepgramLiveSTT's message handling is tested with
sample Deepgram messages (Collector).
"""

import asyncio
import json
from dataclasses import dataclass, field
from functools import lru_cache
from typing import AsyncIterator, Awaitable, Callable, Protocol
from urllib.parse import urlencode

import websockets

from app.config import get_settings
from app.costs import usage
from app.voice import SpeechError

OnText = Callable[[str, str], Awaitable[None]]  # (final text so far, current interim guess)


@dataclass
class LiveResult:
    text: str  # the whole answer: every final result, joined
    seconds: float  # length of the audio heard (what the provider bills)


class LiveTranscriber(Protocol):
    async def transcribe(self, audio: AsyncIterator[bytes], language: str, on_text: OnText) -> LiveResult: ...


@dataclass
class Collector:
    """Keeps the answer together from Deepgram's messages (kept apart from the network code so it
    can be tested with sample messages)."""

    finals: list[str] = field(default_factory=list)
    seconds: float = 0.0

    @property
    def text(self) -> str:
        return " ".join(self.finals).strip()

    def feed(self, data: dict) -> tuple[str, str] | None:
        """One message from Deepgram. Returns (final, interim) when there is new text to show."""
        if data.get("type") == "Metadata":
            self.seconds = max(self.seconds, float(data.get("duration") or 0))
            return None
        if data.get("type") != "Results":
            return None  # SpeechStarted, UtteranceEnd...: nothing to show
        heard = ((data.get("channel") or {}).get("alternatives") or [{}])[0].get("transcript", "").strip()
        self.seconds = max(self.seconds, float(data.get("start") or 0) + float(data.get("duration") or 0))
        if data.get("is_final"):
            if heard:
                self.finals.append(heard)
            return self.text, ""
        return self.text, heard


class DeepgramLiveSTT:
    URL = "wss://api.deepgram.com/v1/listen"

    def __init__(self, api_key: str, model: str):
        if not api_key:
            raise SpeechError("DEEPGRAM_API_KEY is not set in .env")
        self.api_key, self.model = api_key, model

    async def transcribe(self, audio: AsyncIterator[bytes], language: str, on_text: OnText) -> LiveResult:
        params = urlencode({
            "model": self.model, "language": language, "smart_format": "true", "punctuate": "true",
            "interim_results": "true",
        })  # no "encoding": Deepgram reads the browser's WebM / Ogg / MP4 container by itself
        collected = Collector()
        try:
            async with websockets.connect(f"{self.URL}?{params}", open_timeout=10,
                                          additional_headers={"Authorization": f"Token {self.api_key}"}) as dg:

                async def send_audio():
                    async for piece in audio:
                        await dg.send(piece)
                    await dg.send(json.dumps({"type": "CloseStream"}))  # "that's all": flush and close

                sender = asyncio.create_task(send_audio())
                try:
                    async for message in dg:  # ends when Deepgram closes, after CloseStream
                        shown = collected.feed(json.loads(message))
                        if shown:
                            await on_text(*shown)
                finally:
                    if not sender.done():  # Deepgram closed first: stop reading the browser's audio
                        sender.cancel()
                        raise SpeechError("Deepgram closed the stream before the end of the answer")
                await sender  # raises if sending failed
        except (websockets.exceptions.WebSocketException, OSError, TimeoutError) as exc:
            raise SpeechError(f"Deepgram live transcription failed: {exc}") from exc
        finally:
            if collected.seconds:  # billed even when it failed half way
                await asyncio.to_thread(usage.record_units, "deepgram", f"{self.model}-streaming",
                                        "seconds", collected.seconds)
        return LiveResult(text=collected.text, seconds=collected.seconds)


@lru_cache
def get_live_stt() -> LiveTranscriber:
    s = get_settings()
    if s.stt_provider == "deepgram":
        return DeepgramLiveSTT(s.deepgram_api_key, s.stt_model)
    raise SpeechError(f"Unknown STT_PROVIDER '{s.stt_provider}'")
