"""Dictation for the macOS window. Sound stays in memory. Words come from a local speech program.

The Windows speech worker is not used. If `whisper` or `whisper-cli` is on the PATH, that program
hears the recording. Otherwise the page can still open dictation, and the answer says that no
speech program is installed.
"""

from __future__ import annotations

import secrets
import shutil
import subprocess
import tempfile
import threading
import time
import wave
from pathlib import Path

ROUTE = "/api/dictation"
SOUND = ROUTE + "/sound"
MOST = 512 << 10
RATE = 16000

_lock = threading.Lock()
_talks: dict[str, dict] = {}


def shown() -> dict:
    engine = _engine()
    model = "macos-speech" if engine else ""
    return {
        "model": model,
        "language": "en",
        "every_word": True,
        "models": [{
            "id": "macos-speech",
            "title": "Speech program on this Mac",
            "words": "Uses whisper or whisper-cli when one is installed.",
            "bytes": 0,
            "bytes_left": 0,
            "added": bool(engine),
            "recommended": True,
            "languages": ["en", "de", "fr", "es"],
            "cleans": False,
        }],
        "adding": None,
    }


def answer(path: str, body: dict | None, sound: bytes = b"", query: dict | None = None) -> tuple[int, dict]:
    query = query or {}
    if path == ROUTE:
        return 200, shown()
    act = path.removeprefix(ROUTE).strip("/")
    try:
        if act == "settings":
            return 200, shown()
        if act == "start":
            if not _engine():
                return 409, {"error": "No speech program is installed. Install whisper, then try again.", "reason": "none"}
            talk_id = secrets.token_hex(16)
            with _lock:
                _talks.clear()
                _talks[talk_id] = {"sound": bytearray(), "pieces": 0, "state": "recording", "text": "", "why": ""}
            return 200, {"id": talk_id, "seconds": 600}
        if act == "sound":
            talk = _talk(query.get("id", [""])[0])
            number = int(query.get("n", ["-1"])[0])
            if talk["state"] == "recording" and number == talk["pieces"]:
                talk["sound"].extend(sound)
                talk["pieces"] += 1
            return 200, {"state": talk["state"], "n": talk["pieces"]}
        if act == "text":
            talk = _talk((body or {}).get("id", ""))
            if talk["state"] == "recording":
                talk["state"] = "working"
                talk["text"], talk["why"] = _hear(bytes(talk["sound"]))
                talk["state"] = "done"
                talk["sound"].clear()
            return 200, {"state": talk["state"], "text": talk["text"], "why": talk["why"]}
        if act == "drop":
            with _lock:
                _talks.pop((body or {}).get("id", ""), None)
            return 200, {}
    except KeyError:
        return 409, {"error": "This dictation has ended. Press the microphone to speak again.", "reason": "over"}
    except (TypeError, ValueError):
        return 400, {"error": "That request was not understood."}
    return 404, {"error": "there is nothing here"}


def _talk(talk_id: str) -> dict:
    with _lock:
        talk = _talks.get(talk_id)
    if talk is None:
        raise KeyError(talk_id)
    return talk


def _engine() -> str:
    return shutil.which("whisper-cli") or shutil.which("whisper") or ""


def _hear(sound: bytes) -> tuple[str, str]:
    engine = _engine()
    if not engine or len(sound) < RATE:
        return "", "Nothing was heard."
    with tempfile.TemporaryDirectory() as folder:
        wav = Path(folder) / "said.wav"
        with wave.open(str(wav), "wb") as out:
            out.setnchannels(1)
            out.setsampwidth(2)
            out.setframerate(RATE)
            out.writeframes(sound)
        try:
            done = subprocess.run(
                [engine, str(wav), "--language", "en", "--no-timestamps"],
                capture_output=True, text=True, timeout=120,
            )
        except (OSError, subprocess.SubprocessError):
            return "", "The speech program stopped. Try again."
    text = (done.stdout or "").strip()
    return (text, "") if text else ("", "No words were understood.")
