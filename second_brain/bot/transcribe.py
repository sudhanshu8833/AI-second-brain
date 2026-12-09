"""Local speech to text for voice notes: ffmpeg decodes, whisper.cpp transcribes, on this machine.

Nothing here touches the network. The handler only needs `Transcriber.transcribe(audio_bytes)`,
so tests swap in a fake and never need audio, ffmpeg or the whisper binary.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import shutil
import tempfile
from pathlib import Path
from typing import Protocol

log = logging.getLogger(__name__)

# whisper.cpp wants 16 kHz mono 16-bit PCM WAV.
SAMPLE_RATE = "16000"
# Decoding and transcribing a note this long takes seconds on a laptop; the limit is a guard
# against a runaway process, not a quality choice.
TIMEOUT_S = 180.0
# What whisper "hears" in silence; as the whole transcript it means nobody said anything.
SILENCE_HALLUCINATIONS = {"you", "thanks for watching"}


class TranscribeError(RuntimeError):
    """The note could not be turned into text. The message is safe to show to the captain."""


class VoiceNotSetUp(TranscribeError):  # noqa: N818 - reads as a state, not an error class
    """No whisper.cpp binary or model is configured (or they are not where the config says)."""


class Transcriber(Protocol):
    async def transcribe(self, audio: bytes) -> str:
        """Telegram voice bytes (OGG/Opus) in, the spoken words out; "" when nothing was said."""
        ...


class WhisperCpp:
    """whisper-cli plus ffmpeg. Built from the two env-configured paths; checked on each use,
    so installing the binary or the model while the bot runs takes effect without a restart."""

    def __init__(self, binary: str, model: str, ffmpeg: str = "ffmpeg") -> None:
        self.binary = binary
        self.model = model
        self.ffmpeg = ffmpeg

    def _resolve(self) -> tuple[str, str, str]:
        binary = shutil.which(self.binary) if self.binary else None
        ffmpeg = shutil.which(self.ffmpeg)
        if not binary or not self.model or not Path(self.model).expanduser().is_file():
            raise VoiceNotSetUp("whisper.cpp binary or model is missing")
        if not ffmpeg:
            raise VoiceNotSetUp("ffmpeg is missing")
        return binary, str(Path(self.model).expanduser()), ffmpeg

    async def transcribe(self, audio: bytes) -> str:
        binary, model, ffmpeg = self._resolve()
        with tempfile.TemporaryDirectory(prefix="sb-voice-") as tmp:
            source, wav = Path(tmp, "voice.ogg"), Path(tmp, "voice.wav")
            source.write_bytes(audio)
            decode = [ffmpeg, "-y", "-loglevel", "error", "-i", str(source)]
            decode += ["-ar", SAMPLE_RATE, "-ac", "1", "-c:a", "pcm_s16le", str(wav)]
            await _run(decode, "ffmpeg")
            # -nt: no timestamps, -np: print only the transcript on stdout.
            out = await _run([binary, "-m", model, "-f", str(wav), "-nt", "-np"], "whisper-cli")
        return clean(out)


async def _run(argv: list[str], name: str) -> str:
    proc = await asyncio.create_subprocess_exec(
        *argv,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(), TIMEOUT_S)
    except TimeoutError as exc:
        with contextlib.suppress(ProcessLookupError):
            proc.kill()
        await proc.wait()
        raise TranscribeError(f"{name} timed out") from exc
    if proc.returncode != 0:
        log.warning("%s failed (%s): %s", name, proc.returncode, stderr.decode(errors="replace"))
        raise TranscribeError(f"{name} failed")
    return stdout.decode(errors="replace")


def clean(raw: str) -> str:
    """Collapse whisper's line-wrapped output to one line and drop its non-speech markers,
    such as "[BLANK_AUDIO]" or "(music)", and its stock phrases for silence."""
    words: list[str] = []
    for line in raw.splitlines():
        stripped = line.strip()
        if not stripped or (stripped[0] in "[(" and stripped[-1] in "])"):
            continue
        words.append(stripped)
    text = " ".join(words)
    return "" if text.lower().strip(" .!,") in SILENCE_HALLUCINATIONS else text
