"""
voice.py - Spoken Voice Emulation & Track Cue Synthesizer
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
Architectural Intent:
    Provides an isolated, zero-dependency speech synthesis layer that generates
    human-audible track introductions and countdowns ("...three, two, one")
    prior to AFSK data bursts on physical cassette tapes.

    Why this exists:
    When listening to a data cassette on a physical deck, human operators need
    an audible cue to know which file is coming up, how large it is, and
    exactly when the high-pitched modem carrier tone will begin.

    Design & Fallback Strategy:
    1. Primary TTS Engine: CMU `flite` (using the natural 'slt' voice).
    2. Secondary TTS Engine: `espeak-ng` or `espeak`.
    3. Graceful Fallback: If no TTS binary is installed in the environment,
       synthesizes 0.5 seconds of digital silence so encoding never fails.
    4. Resampling & Caching Pipeline: Uses `ffmpeg` stdout piping (`s16le`) to
       normalize synthesized speech to 16-bit mono PCM at the modem's exact
       sample rate (default 48,000 Hz) with an in-memory bounded cache.
"""

import os
import sys
sys.dont_write_bytecode = True

import array
import shutil
import subprocess
import tempfile
import wave
from typing import Dict, List, Sequence, Tuple

_VOICE_CACHE: Dict[Tuple[str, int], array.array] = {}
_MAX_CACHE_ENTRIES = 16


def generate_voice_cue(text: str, target_sample_rate: int = 48000) -> Sequence[int]:
    """
    Synthesizes spoken text into 16-bit mono PCM audio samples at `target_sample_rate`.

    Args:
        text: The English announcement string to speak before the data track.
        target_sample_rate: Target PCM sample rate in Hz (default 48000).

    Returns:
        Sequence of 16-bit signed integer PCM samples (`array.array('h')`),
        followed by a 0.5-second guard pause before the modem pilot carrier begins.
    """
    cache_key = (text, target_sample_rate)
    if cache_key in _VOICE_CACHE:
        return array.array("h", _VOICE_CACHE[cache_key])

    fd_raw, tmp_voice = tempfile.mkstemp(prefix="cassette_cue_raw_", suffix=".wav")
    os.close(fd_raw)

    pcm_arr = array.array("h")
    try:
        flite = shutil.which("flite")
        espeak = shutil.which("espeak-ng") or shutil.which("espeak")
        generated = False

        if flite:
            cmd = [flite, "-voice", "slt", "-t", text, "-o", tmp_voice]
            res = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15)
            if res.returncode == 0 and os.path.isfile(tmp_voice) and os.path.getsize(tmp_voice) > 44:
                generated = True

        if not generated and espeak:
            cmd = [espeak, "-w", tmp_voice, text]
            res = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15)
            if res.returncode == 0 and os.path.isfile(tmp_voice) and os.path.getsize(tmp_voice) > 44:
                generated = True

        if not generated:
            return array.array("h", [0]) * int(target_sample_rate * 0.5)

        # Normalize sample rate and channel count using ffmpeg piped directly to memory
        ffmpeg = shutil.which("ffmpeg")
        loaded = False
        if ffmpeg:
            cmd = [
                ffmpeg, "-v", "error", "-y", "-i", tmp_voice,
                "-ar", str(target_sample_rate), "-ac", "1", "-f", "s16le", "-"
            ]
            res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=15)
            if res.returncode == 0 and len(res.stdout) >= 2:
                usable = len(res.stdout) - (len(res.stdout) % 2)
                pcm_arr.frombytes(res.stdout[:usable])
                if sys.byteorder != "little":
                    pcm_arr.byteswap()
                loaded = True

        if not loaded and os.path.isfile(tmp_voice):
            try:
                with wave.open(tmp_voice, "rb") as wf:
                    raw = wf.readframes(wf.getnframes())
                usable = len(raw) - (len(raw) % 2)
                pcm_arr.frombytes(raw[:usable])
                if sys.byteorder != "little":
                    pcm_arr.byteswap()
            except Exception:
                pcm_arr = array.array("h")
    except Exception:
        pcm_arr = array.array("h")
    finally:
        if os.path.exists(tmp_voice):
            try:
                os.remove(tmp_voice)
            except OSError:
                pass

    # Append a 0.5-second silence cushion after the voice cue before carrier tone starts
    pcm_arr.extend(array.array("h", [0]) * int(target_sample_rate * 0.5))

    if len(_VOICE_CACHE) >= _MAX_CACHE_ENTRIES:
        _VOICE_CACHE.pop(next(iter(_VOICE_CACHE)))
    _VOICE_CACHE[cache_key] = array.array("h", pcm_arr)

    return pcm_arr


def build_announcement(filenames: List[str], total_bytes: int) -> str:
    """
    Constructs a concise spoken introduction summarizing the file name(s),
    total payload size in kilobytes, and a 3-2-1 countdown.

    Args:
        filenames: List of base filenames packed in the track.
        total_bytes: Total uncompressed size in bytes.

    Returns:
        Formatted announcement string suitable for TTS synthesis.
    """
    names = ", ".join(filenames[:3])
    if len(filenames) > 3:
        names += f" and {len(filenames) - 3} other files"
    size_kb = max(1, round(total_bytes / 1024))
    return (
        f"Track recording. File: {names}. Size: {size_kb} kilobytes. "
        "Data transmission beginning in three, two, one."
    )
