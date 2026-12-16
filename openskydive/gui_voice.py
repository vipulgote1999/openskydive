"""Voice input for the GUI control window.

Ctrl+Space (the same global watcher used by the CLI) flips the
session's persistent listening state; a background listener thread
captures 16 kHz mono s16le PCM from the microphone in fixed segments
(``segment_s``, default 3 s), transcribes each segment locally and
hands the transcript to the GUI as a normal instruction. The default
``auto`` backend prefers the local Hex CLI (Parakeet Unified English,
``hex transcribe``, via ``openskydive.hex_stt``) when installed and
falls back to in-process faster-whisper (cached small.en model, CPU
int8). Select with ``OPENSKYDIVE_GUI_STT=hex|whisper|auto``. Unknown
values log a warning and use ``auto``. Audio is written to a temp WAV
only for the Hex call, deleted on completion/failure/timeout, and chunks
are analysed in memory only — audio is never retained (F12).
"""
from __future__ import annotations

import os
import shlex
import shutil
import threading
import time

_RECORD_RATE = 16000
_BYTES_PER_SAMPLE = 2
_GUI_HEX_TIMEOUT = 15.0


class VoiceTranscriber:
    """Local speech-to-text over raw s16le 16 kHz mono PCM.

    In ``auto`` mode (default) uses the local Hex CLI when available
    and falls back to in-process faster-whisper. Faster-whisper model
    loading is lazy and cached; the encoder/decoder runs on CPU (int8)
    using the local Hugging Face cache only, so it works offline. Any
    failure degrades to an empty transcript (the listener simply keeps
    listening)."""

    def __init__(self, model: str = "small.en", model_factory=None,
                 log=None, backend: str | None = None):
        self.model_name = model
        self._model_factory = model_factory
        self._model = None
        self._backend = backend
        self._lock = threading.Lock()
        self._log = log or (lambda _m: None)
        self.last_audio_path: str | None = None

    def _set_last_audio_path(self, path: str) -> None:
        self.last_audio_path = path

    def _resolve_backend(self) -> tuple[str, bool]:
        """Return (backend, allow_whisper_fallback)."""
        raw = self._backend
        if raw is None:
            raw = os.environ.get("OPENSKYDIVE_GUI_STT", "auto")
        raw_display = raw
        choice = (raw or "auto").strip().lower()
        if choice not in ("auto", "hex", "whisper"):
            self._log(
                f"unknown OPENSKYDIVE_GUI_STT={raw_display!r}; using auto")
            choice = "auto"
        if choice == "whisper":
            return "whisper", False
        if choice == "hex":
            return "hex", False
        from . import hex_stt
        return ("hex" if hex_stt.is_available() else "whisper"), True

    def _get_model(self):
        with self._lock:
            if self._model is None:
                if self._model_factory is not None:
                    self._model = self._model_factory()
                else:
                    from faster_whisper import WhisperModel
                    self._model = WhisperModel(
                        self.model_name, device="cpu",
                        compute_type="int8", local_files_only=True)
            return self._model

    def _decode(self, pcm: bytes):
        """s16le mono PCM -> float32 numpy samples (faster-whisper)
        or a plain float list when numpy is unavailable (test hosts)."""
        n = len(pcm) // _BYTES_PER_SAMPLE
        if n <= 0:
            return []
        try:
            import numpy as np
            return (np.frombuffer(pcm[:n * _BYTES_PER_SAMPLE],
                                  dtype="<i2").astype("float32") / 32768.0)
        except Exception:
            import array
            a = array.array("h")
            a.frombytes(pcm[:n * _BYTES_PER_SAMPLE])
            if os.sys.byteorder != "little":
                a.byteswap()
            return [x / 32768.0 for x in a]

    def transcribe(self, pcm: bytes) -> str:
        if not pcm:
            return ""
        try:
            samples = self._decode(pcm)
            if len(samples) == 0:
                return ""
            # Silence gate: skip the model on near-silent chunks.
            try:
                import numpy as np
                rms = float((samples * samples).mean()) ** 0.5
            except Exception:
                rms = (sum(float(x) * float(x) for x in samples)
                       / len(samples)) ** 0.5
            if rms < 1e-4:
                return ""
            backend, fallback = self._resolve_backend()
            if backend == "hex":
                from . import hex_stt
                try:
                    timeout = hex_stt.resolve_timeout(
                        default=_GUI_HEX_TIMEOUT)
                    return hex_stt.transcribe_pcm(
                        pcm, timeout=timeout,
                        on_temp_path=self._set_last_audio_path).strip()
                except Exception as exc:
                    self._log(f"hex stt error: {exc}")
                    if not fallback:
                        return ""
            segments, _info = self._get_model().transcribe(
                samples, language="en")
            return " ".join(s.text.strip() for s in segments).strip()
        except Exception as exc:
            self._log(f"stt error: {exc}")
            return ""


class GuiVoiceListener(threading.Thread):
    """Background capture thread: while ``session.listening_active`` is
    true, record mic PCM in fixed segments, transcribe each segment,
    and call ``on_transcript(text)`` for non-empty speech. Pauses
    while ``busy()`` is true (an instruction is executing)."""

    def __init__(self, session, on_transcript, stt=None,
                 segment_s: float = 3.0, source_factory=None,
                 busy=None, poll_s: float = 0.1, log=None):
        super().__init__(daemon=True, name="openskydive-gui-voice")
        self._session = session
        self._on_transcript = on_transcript
        self._stt = stt or VoiceTranscriber(log=log)
        self._segment_s = max(0.05, float(segment_s))
        self._source_factory = source_factory
        self._busy = busy or (lambda: False)
        self._poll_s = float(poll_s)
        self._stop_event = threading.Event()
        self._source = None
        self._log = log or (lambda _m: None)

    # -- lifecycle -------------------------------------------------------
    def stop(self) -> None:
        self._stop_event.set()
        src = self._source
        if src is not None:
            try:
                src.close()
            except Exception:
                pass
        if self.is_alive() and threading.current_thread() is not self:
            self.join(timeout=2.0)

    # -- source ----------------------------------------------------------
    def _make_source(self):
        if self._source_factory is not None:
            return self._source_factory()
        from .voice import StreamingAudioChunkSource
        cmd = (os.environ.get("OPENSKYDIVE_RECORD_STREAM_CMD", "") or "").strip()
        if cmd:
            try:
                argv = shlex.split(cmd)
            except ValueError:
                argv = []
            if argv:
                return StreamingAudioChunkSource(argv)
        if not shutil.which("arecord"):
            return None
        return StreamingAudioChunkSource([
            "arecord", "-f", "S16_LE", "-r", "16000", "-c", "1",
            "-t", "raw", "-q", "-"])

    def _set_level(self, level: float) -> None:
        try:
            if not getattr(self._session, "listening_active", False):
                return
            setter = getattr(self._session, "_set_listening", None)
            if setter is not None:
                setter(level)
            else:
                self._session.listening_level = level
        except Exception:
            pass

    # -- thread body -----------------------------------------------------
    def run(self) -> None:
        seg_bytes = max(2, int(_RECORD_RATE * _BYTES_PER_SAMPLE * self._segment_s))
        while not self._stop_event.is_set():
            if not getattr(self._session, "listening_active", False):
                time.sleep(self._poll_s)
                continue
            emitted = self._capture(seg_bytes)
            if emitted:
                self._wait_instruction()

    def _capture(self, seg_bytes: int) -> bool:
        """Capture until one non-empty transcript is emitted (returns
        True), or listening stops/toggles off/EOF (returns False)."""
        from .voice import chunk_level
        source = self._make_source()
        if source is None:
            self._log("no microphone recorder available (arecord)")
            time.sleep(0.5)
            return False
        if not source.start():
            self._log(f"recorder failed: {getattr(source, 'error', '?')}")
            time.sleep(0.5)
            return False
        self._source = source
        buf = bytearray()
        try:
            for chunk in source.chunks():
                if self._stop_event.is_set() or not getattr(
                        self._session, "listening_active", False):
                    return False
                self._set_level(chunk_level(chunk))
                buf += bytes(chunk)
                while len(buf) >= seg_bytes:
                    seg = bytes(buf[:seg_bytes])
                    del buf[:seg_bytes]
                    text = self._stt.transcribe(seg)
                    if text:
                        if self._stop_event.is_set() or not getattr(
                                self._session, "listening_active", False):
                            return False
                        try:
                            self._on_transcript(text)
                        except Exception:
                            pass
                        return True
        except Exception as exc:
            self._log(f"capture error: {exc}")
        finally:
            buf.clear()
            self._source = None
            try:
                source.close()
            except Exception:
                pass
        return False

    def _wait_instruction(self) -> None:
        # on_transcript marshals to the Tk thread; wait for the run to
        # start (up to 1.5 s) then finish, unless listening is toggled
        # off while it runs.
        deadline = time.monotonic() + 1.5
        while (not self._stop_event.is_set()
               and getattr(self._session, "listening_active", False)
               and not self._busy() and time.monotonic() < deadline):
            time.sleep(0.02)
        while (not self._stop_event.is_set()
               and getattr(self._session, "listening_active", False)
               and self._busy()):
            time.sleep(0.05)
