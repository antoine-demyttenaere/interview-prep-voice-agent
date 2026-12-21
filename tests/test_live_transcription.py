"""Tests of live transcription: the /listen WebSocket, text turns, and the Deepgram streaming client.

- test_listen_*: through the app, with FakeLive in place of Deepgram (each audio piece "says" its
  bytes as a word): the words come back while "speaking", then the whole answer; /turn with that
  `transcript` skips the pre-recorded speech-to-text. Refusals (not waiting for an answer,
  another website, not logged in) close the socket with code 1008; a provider failure is an
  "error" message, after which the page sends the recording instead.
- test_collector_*: DeepgramLiveSTT's handling of sample Deepgram messages.
- test_deepgram_client_*: the real DeepgramLiveSTT against a small fake Deepgram server on
  localhost (the websockets library): the key is sent, the audio relayed, CloseStream ends it,
  and the streaming seconds are recorded in the usage table.

    docker compose exec api pytest -q tests/test_live_transcription.py
"""

import asyncio
import json

import pytest
import websockets
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session as DB
from starlette.websockets import WebSocketDisconnect

from app.api import sessions
from app.db.models import Usage
from app.db.session import get_engine
from app.main import app
from app.voice import SpeechError
from app.voice.stt_live import Collector, DeepgramLiveSTT, LiveResult
from test_voice_turn import _session_waiting_for_answer, speech  # noqa: F401  (fixture)


class FakeLive:
    """Each audio piece is a word: an interim result, then a final one."""

    def __init__(self):
        self.fail = False
        self.languages: list[str] = []

    async def transcribe(self, audio, language, on_text):
        self.languages.append(language)
        if self.fail:
            raise SpeechError("Deepgram live transcription failed: 401")
        finals = []
        async for piece in audio:
            word = piece.decode()
            await on_text(" ".join(finals), word)
            finals.append(word)
            await on_text(" ".join(finals), "")
        return LiveResult(text=" ".join(finals), seconds=1.0)


@pytest.fixture
def live(monkeypatch):
    f = FakeLive()
    monkeypatch.setattr(sessions, "get_live_stt", lambda: f)
    return f


@pytest.fixture
def client():
    with TestClient(app) as c:
        yield c


def _speak(ws, *words) -> list[dict]:
    """Send the words as audio pieces, then "stop"; return every message up to "done" / "error"."""
    for w in words:
        ws.send_bytes(w.encode())
    ws.send_text(json.dumps({"type": "stop"}))
    messages = []
    while not messages or messages[-1]["type"] not in ("done", "error"):
        messages.append(ws.receive_json())
    return messages


def test_listen_shows_words_then_the_answer(fake, speech, live, client):  # noqa: F811
    stt, _ = speech
    sid = _session_waiting_for_answer(client, language="fr")
    with client.websocket_connect(f"/sessions/{sid}/listen") as ws:
        messages = _speak(ws, "I", "led", "it")
    assert {"type": "text", "final": "I", "interim": "led"} in messages
    assert messages[-1] == {"type": "done", "text": "I led it"}
    assert live.languages == ["fr"]

    reply = client.post(f"/sessions/{sid}/turn", data={"transcript": "I led it"})
    assert reply.status_code == 200, reply.text
    body = reply.json()
    assert body["you_said"] == "I led it" and body["pending"]["q_index"] == 1
    assert stt.languages == []  # no second transcription


def test_listen_error_tells_the_page(fake, speech, live, client):  # noqa: F811
    live.fail = True
    sid = _session_waiting_for_answer(client)
    with client.websocket_connect(f"/sessions/{sid}/listen") as ws:
        message = ws.receive_json()
    assert message["type"] == "error" and "401" in message["detail"]


def test_listen_refused_when_not_waiting_for_an_answer(fake, live, client):
    iv = client.post("/interviews", json={"company": "Acme", "role": "Eng"}).json()
    client.post("/documents", json={"interview_id": iv["id"], "doc_type": "job_post", "text": "Python"})
    sid = client.post(f"/interviews/{iv['id']}/sessions", json={"num_questions": 2}).json()["session_id"]
    with pytest.raises(WebSocketDisconnect) as refused:  # still at the brief review
        with client.websocket_connect(f"/sessions/{sid}/listen") as ws:
            ws.receive_json()
    assert refused.value.code == 1008


def test_listen_refused_from_another_website(fake, speech, live, client):  # noqa: F811
    sid = _session_waiting_for_answer(client)
    with pytest.raises(WebSocketDisconnect) as refused:
        with client.websocket_connect(f"/sessions/{sid}/listen", headers={"origin": "http://evil.example"}) as ws:
            ws.receive_json()
    assert refused.value.code == 1008


def test_listen_needs_a_login(fake, speech, live, client, real_auth):  # noqa: F811
    with pytest.raises(WebSocketDisconnect):
        with client.websocket_connect("/sessions/00000000-0000-0000-0000-000000000000/listen") as ws:
            ws.receive_json()


def test_turn_needs_audio_or_a_transcript(fake, speech, client):  # noqa: F811
    sid = _session_waiting_for_answer(client)
    assert client.post(f"/sessions/{sid}/turn", data={"transcript": "  "}).status_code == 422


# ---------- Deepgram's messages ----------

def _result(text, final, start=0.0, duration=1.0):
    return {"type": "Results", "is_final": final, "start": start, "duration": duration,
            "channel": {"alternatives": [{"transcript": text}]}}


def test_collector_joins_finals_and_shows_the_interim():
    c = Collector()
    assert c.feed(_result("I led", False)) == ("", "I led")
    assert c.feed(_result("I led the team", True, 0, 1.5)) == ("I led the team", "")
    assert c.feed(_result("to", False, 1.5, 0.3)) == ("I led the team", "to")
    assert c.feed({"type": "SpeechStarted"}) is None
    assert c.feed(_result("", True, 1.5, 0.5)) == ("I led the team", "")  # silence: nothing added
    assert c.feed({"type": "Metadata", "duration": 4.2}) is None
    assert c.text == "I led the team" and c.seconds == 4.2


# ---------- the real client, against a fake Deepgram ----------

def test_deepgram_client_streams_and_records_the_seconds():
    seen = {}

    async def fake_deepgram(ws):
        seen["auth"] = ws.request.headers["Authorization"]
        seen["query"] = ws.request.path
        async for message in ws:
            if isinstance(message, str):
                seen["closed_with"] = json.loads(message)["type"]
                break
            word = message.decode()
            await ws.send(json.dumps(_result(word, False)))
            await ws.send(json.dumps(_result(word, True)))
        await ws.send(json.dumps({"type": "Metadata", "duration": 2.5}))
        await ws.close()

    async def run():
        async with websockets.serve(fake_deepgram, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            client = DeepgramLiveSTT("test-key", "nova-3")
            client.URL = f"ws://127.0.0.1:{port}/v1/listen"
            shown = []

            async def audio():
                for w in ("Hello", "there"):
                    yield w.encode()

            async def on_text(final, interim):
                shown.append((final, interim))

            return await client.transcribe(audio(), "es", on_text), shown

    result, shown = asyncio.run(run())
    assert result.text == "Hello there" and result.seconds == 2.5
    assert ("Hello", "there") in shown
    assert seen["auth"] == "Token test-key" and seen["closed_with"] == "CloseStream"
    assert "language=es" in seen["query"] and "interim_results=true" in seen["query"]
    with DB(get_engine()) as db:
        row = db.scalars(select(Usage).where(Usage.model == "nova-3-streaming")).one()
        assert row.quantity == 2.5 and float(row.cost_usd) > 0


def test_deepgram_client_unreachable_is_a_speech_error():
    client = DeepgramLiveSTT("test-key", "nova-3")
    client.URL = "ws://127.0.0.1:9/v1/listen"  # nothing listens there

    async def audio():
        yield b"x"

    async def on_text(final, interim):
        pass

    with pytest.raises(SpeechError):
        asyncio.run(client.transcribe(audio(), "en", on_text))
