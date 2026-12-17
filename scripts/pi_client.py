#!/usr/bin/env python3
"""Raspberry Pi voice client for Luna. Stdlib only; sounddevice + numpy are optional extras.

Wiring
------
  Pi (any model with a USB mic and a speaker/3.5 mm jack)
    --LAN, HTTP-->  laptop: python -m luna.tools.voice   (LUNA_VOICE=1 under start_all, port 8107)

  The Pi holds no keys and no service addresses except LUNA_VOICE_URL (blueprint §9: the voice
  unit can "STT, send text to Luna over LAN, TTS" and nothing else). STT and TTS actually run on
  the laptop side (luna/tools/voice.py) so the Pi stays a dumb microphone; if you install
  faster-whisper on the Pi later, transcribe locally and POST {"text": ...} instead.

Usage
-----
  python scripts/pi_client.py                 # press Enter to talk (push-to-talk), records SECONDS
  python scripts/pi_client.py --vad           # energy-based trigger: starts on sound, stops on silence
  python scripts/pi_client.py --text "brief"  # skip the mic; send text (also the no-audio fallback)
  python scripts/pi_client.py --server http://laptop:8107 --text "status"   # override LUNA_VOICE_URL

  env  LUNA_VOICE_URL   default http://192.168.1.10:8107  (set to the laptop's LAN address; --server overrides)
       LUNA_VOICE_SECS  default 5   seconds to record per push-to-talk turn
       LUNA_VOICE_RMS   default 500 int16 RMS threshold for --vad

Install on the Pi (optional, for the mic):  sudo apt install libportaudio2 && pip install sounddevice numpy
Without sounddevice the script falls back to `arecord` / `aplay` (alsa-utils) via subprocess.

Wake word
----------------
  Built in: `--wake hey_jarvis` (or $LUNA_WAKE_WORD) uses openwakeword, then records with VAD. For a
  custom "luna" model, train with openwakeword's notebook and pass the .onnx path. Original sketch:
      from openwakeword.model import Model
      oww = Model(wakeword_models=["hey_jarvis"])          # or a custom "luna" model
      for frame in mic_frames(1280):                        # 80 ms int16 frames at 16 kHz
          if oww.predict(frame)["hey_jarvis"] > 0.5: break
  Keep the gate in luna/tools/voice.py as the authority on what may run by voice; the wake word
  only decides when to listen.
"""
from __future__ import annotations

import argparse
import base64
import io
import json
import os
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
import uuid
import wave

DEFAULT_URL = os.environ.get("LUNA_VOICE_URL", "http://192.168.1.10:8107")
SECS = float(os.environ.get("LUNA_VOICE_SECS", "5"))
RMS_THRESHOLD = float(os.environ.get("LUNA_VOICE_RMS", "500"))
RATE = 16000


# ---- audio in -------------------------------------------------------------------

def _have_sd() -> bool:
    try:
        import numpy  # noqa: F401
        import sounddevice  # noqa: F401
        return True
    except ImportError:
        return False


def record(seconds: float) -> bytes:
    """Mono 16 kHz int16 WAV bytes. sounddevice if present, else arecord."""
    if _have_sd():
        import numpy as np
        import sounddevice as sd
        frames = sd.rec(int(seconds * RATE), samplerate=RATE, channels=1, dtype="int16")
        sd.wait()
        return _wav_bytes(np.asarray(frames).tobytes())
    with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as f:
        path = f.name
    subprocess.run(["arecord", "-q", "-f", "S16_LE", "-r", str(RATE), "-c", "1", "-d", str(int(seconds)), path], check=True)
    data = open(path, "rb").read()
    os.unlink(path)
    return data


def record_vad(max_seconds: float = 15.0, silence_seconds: float = 1.2) -> bytes:
    """Energy-based voice activity: wait for a loud frame, keep recording until `silence_seconds`
    of quiet or `max_seconds`. Needs sounddevice + numpy; otherwise falls back to a fixed window."""
    if not _have_sd():
        print("(no sounddevice: --vad falls back to a fixed window)")
        return record(SECS)
    import numpy as np
    import sounddevice as sd
    frame = int(0.1 * RATE)
    chunks, started, quiet = [], False, 0.0
    total = 0.0
    with sd.InputStream(samplerate=RATE, channels=1, dtype="int16", blocksize=frame) as stream:
        while total < max_seconds:
            buf, _ = stream.read(frame)
            a = np.frombuffer(bytes(buf), dtype=np.int16)
            rms = float(np.sqrt(np.mean(a.astype(np.float64) ** 2))) if len(a) else 0.0
            if not started:
                if rms >= RMS_THRESHOLD:
                    started = True
                    chunks.append(a.tobytes())
                continue
            chunks.append(a.tobytes())
            total += 0.1
            quiet = quiet + 0.1 if rms < RMS_THRESHOLD else 0.0
            if quiet >= silence_seconds:
                break
    return _wav_bytes(b"".join(chunks))


def _wav_bytes(pcm: bytes) -> bytes:
    bio = io.BytesIO()
    with wave.open(bio, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(RATE)
        w.writeframes(pcm)
    return bio.getvalue()


def wait_for_wake(model_name: str, threshold: float = 0.5) -> None:
    """Block until the wake word is heard. openwakeword runs ~16 kHz frames through a small model on the
    Pi's CPU; a built-in name ("hey_jarvis", "alexa") or a path to a custom .onnx/.tflite trained for
    "luna" both work. Imported lazily so the push-to-talk path needs nothing installed."""
    try:
        import numpy as np
        import sounddevice as sd
        from openwakeword.model import Model
    except ImportError as e:
        raise SystemExit(f"wake word needs: pip install openwakeword sounddevice numpy ({e})") from e
    oww = Model(wakeword_models=[model_name], inference_framework="onnx" if model_name.endswith(".onnx") else "tflite")
    key = next(iter(oww.models))
    print(f"waiting for wake word ({key})...")
    with sd.InputStream(samplerate=RATE, channels=1, dtype="int16", blocksize=1280) as stream:
        while True:
            frame, _ = stream.read(1280)
            score = oww.predict(np.frombuffer(frame, dtype=np.int16))[key]
            if score >= threshold:
                oww.reset()
                return


def wait_for_trigger(vad: bool, wake: str = "") -> bytes:
    """Wake word (then VAD), VAD alone, or push-to-talk (Enter)."""
    if wake:
        wait_for_wake(wake)
        print("yes?")
        return record_vad()
    if vad:
        print("listening (speak to start)...")
        return record_vad()
    input("press Enter and speak... ")
    print(f"recording {SECS:.0f}s")
    return record(SECS)


# ---- HTTP -----------------------------------------------------------------------

def post_text(text: str, url: str = DEFAULT_URL) -> dict:
    req = urllib.request.Request(f"{url.rstrip('/')}/voice/ask", data=json.dumps({"text": text}).encode(),
                                 headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=180) as r:
        return json.loads(r.read())


def post_audio(wav: bytes, text_fallback: str = "", url: str = DEFAULT_URL) -> dict:
    """Multipart by hand so the Pi needs no extra packages."""
    boundary = uuid.uuid4().hex
    parts = [f"--{boundary}\r\nContent-Disposition: form-data; name=\"audio\"; filename=\"turn.wav\"\r\n"
             f"Content-Type: audio/wav\r\n\r\n".encode(), wav, b"\r\n"]
    if text_fallback:
        parts.append(f"--{boundary}\r\nContent-Disposition: form-data; name=\"text\"\r\n\r\n{text_fallback}\r\n".encode())
    parts.append(f"--{boundary}--\r\n".encode())
    req = urllib.request.Request(f"{url.rstrip('/')}/voice/ask", data=b"".join(parts),
                                 headers={"Content-Type": f"multipart/form-data; boundary={boundary}"}, method="POST")
    with urllib.request.urlopen(req, timeout=180) as r:
        return json.loads(r.read())


# ---- audio out ------------------------------------------------------------------

def play(wav: bytes) -> None:
    if _have_sd():
        import numpy as np
        import sounddevice as sd
        with wave.open(io.BytesIO(wav), "rb") as w:
            rate, pcm = w.getframerate(), w.readframes(w.getnframes())
        sd.play(np.frombuffer(pcm, dtype=np.int16), samplerate=rate)
        sd.wait()
        return
    with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as f:
        f.write(wav)
        path = f.name
    try:
        subprocess.run(["aplay", "-q", path], check=False)
    finally:
        os.unlink(path)


def handle(resp: dict) -> None:
    print(f"you>  {resp.get('transcript', '')}")
    print(f"luna> {resp.get('reply', '')}")
    if resp.get("tier_note"):
        print(f"      [{resp['tier_note']}]")
    if resp.get("audio_b64"):
        play(base64.b64decode(resp["audio_b64"]))


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--server", default=DEFAULT_URL, help="Luna voice URL (default: $LUNA_VOICE_URL or %(default)s)")
    ap.add_argument("--vad", action="store_true", help="energy-based trigger instead of push-to-talk")
    ap.add_argument("--wake", default=os.environ.get("LUNA_WAKE_WORD", ""),
                    help="openwakeword model name or path (e.g. hey_jarvis, or luna.onnx); implies --vad after the wake")
    ap.add_argument("--text", default="", help="send this text instead of recording (no microphone needed)")
    ap.add_argument("--once", action="store_true", help="one turn, then exit")
    a = ap.parse_args(argv)
    url = a.server.rstrip("/")
    try:
        if a.text:
            handle(post_text(a.text, url))
            return 0
        while True:
            wav = wait_for_trigger(a.vad, a.wake)
            handle(post_audio(wav, url=url))
            if a.once:
                return 0
    except urllib.error.HTTPError as e:
        print(f"Luna's voice endpoint at {url} answered {e.code}: {e.reason}", file=sys.stderr)
        return 1
    except (urllib.error.URLError, OSError) as e:   # refused, DNS, timeout: the laptop or the service is down
        reason = getattr(e, "reason", e)
        print(f"Luna's voice endpoint is not reachable at {url} ({reason}). Is `python -m luna.tools.voice` running on the laptop?",
              file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print()
        return 0


if __name__ == "__main__":
    sys.exit(main())
