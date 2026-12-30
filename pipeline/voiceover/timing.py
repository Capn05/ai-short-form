"""Prepare the audio used by both video planning and captioning."""

import json
import subprocess
from pathlib import Path

from pipeline.media import FFMPEG
from pipeline.models import MAX_CLIP_SECONDS

MAX_SPEED = 1.10
SAMPLE_RATE = 44_100


def _ffmpeg(*args: str) -> bytes:
    result = subprocess.run(
        [FFMPEG, "-nostdin", "-v", "error", "-xerror", *args],
        capture_output=True,
    )
    if result.returncode:
        error = result.stderr.decode(errors="replace").strip()
        raise RuntimeError(f"FFmpeg voiceover processing failed: {error[-500:]}")
    return result.stdout


def _decoded_duration(path: Path) -> float:
    # MP3 frame padding can put an exactly 30s or 33s recording over the cutoff.
    pcm = _ffmpeg("-i", str(path), "-ac", "1", "-ar", str(SAMPLE_RATE), "-f", "s16le", "pipe:1")
    if not pcm:
        raise RuntimeError(f"No audio decoded from {path.name}")
    return round(len(pcm) / (2 * SAMPLE_RATE), 6)


def prepare_voiceover(path: Path) -> dict:
    """Keep the original recording and fit it only when one clip is within reach."""
    duration = _decoded_duration(path)
    audio = {
        "original_audio_path": str(path),
        "original_duration_seconds": duration,
        "audio_path": str(path),
        "duration_seconds": duration,
        "speed_factor": 1.0,
    }
    if not MAX_CLIP_SECONDS < duration <= MAX_CLIP_SECONDS * MAX_SPEED:
        return audio

    speed = duration / MAX_CLIP_SECONDS
    if b" rubberband " in _ffmpeg("-filters"):
        tempo = f"rubberband=tempo={speed:.10f}:pitch=1:transients=smooth"
    else:
        # atempo can overshoot by a few milliseconds. Allow a small margin.
        speed = min(MAX_SPEED, duration / (MAX_CLIP_SECONDS - 0.03))
        tempo = f"atempo={speed:.10f}"

    # Use lossless audio for transcription and mixing. Pad any sub-frame gap.
    fitted = path.with_name(f"{path.stem}_fitted.wav")
    _ffmpeg(
        "-y", "-i", str(path), "-af", f"{tempo},apad", "-t", str(MAX_CLIP_SECONDS),
        "-c:a", "pcm_s16le", str(fitted),
    )
    audio.update(audio_path=str(fitted), duration_seconds=MAX_CLIP_SECONDS, speed_factor=speed)
    print(f"  [voiceover] {duration:.3f}s at {speed:.4f}x -> {MAX_CLIP_SECONDS}s")
    return audio


def load_voiceovers_for_video(manifest: Path) -> list[dict]:
    """Apply the same fitting once to older runs resumed at the video stage."""
    audio = json.loads(manifest.read_text(encoding="utf-8"))
    changed = False
    for entry in audio:
        if "speed_factor" not in entry and entry["duration_seconds"] > MAX_CLIP_SECONDS:
            entry.update(prepare_voiceover(Path(entry["audio_path"])))
            changed = True
    if changed:
        # Composition reads the same manifest for transcription and audio mixing.
        pending = manifest.with_suffix(".json.tmp")
        pending.write_text(json.dumps(audio, indent=2), encoding="utf-8")
        pending.replace(manifest)
    return audio
