import base64
import json
import math
import subprocess
import tempfile
import time
from pathlib import Path

import replicate
import requests
from openai import OpenAI

from pipeline.media import FFMPEG
from pipeline.models import IMAGE_MODEL, IMAGE_QUALITY, MAX_CLIP_SECONDS, SEEDANCE_MODEL, SEEDANCE_RESOLUTION
from pipeline.voiceover.timing import load_voiceovers_for_video

ASPECT_RATIO = "9:16"
MAX_RETRIES = 4
MIN_CLIP_SECONDS = 4
CHUNK_TIMEOUT = 1800  # Replicate's prediction timeout, in seconds
POLL_INTERVAL = 5
TERMINAL_STATUSES = {"succeeded", "failed", "canceled", "aborted"}


def generate_videos(run_dir: Path) -> list[dict]:
    if SEEDANCE_RESOLUTION not in ("720p", "1080p"):
        raise ValueError("SEEDANCE_RESOLUTION must be 720p or 1080p for Seedance 2.6 Flash")

    prompts_path = run_dir / "video_prompts" / "video_prompts.json"
    if not prompts_path.exists():
        raise FileNotFoundError(
            f"video_prompts.json not found at {prompts_path}. Run Stage 3 first."
        )

    audio_path = run_dir / "audio" / "audio.json"
    if not audio_path.exists():
        raise FileNotFoundError(
            f"audio.json not found at {audio_path}. Run Stage 4 first."
        )

    with open(prompts_path) as f:
        video_prompts = json.load(f)

    audio_data = load_voiceovers_for_video(audio_path)

    # Build a lookup from script_type_id → audio duration
    audio_durations = {a["script_type_id"]: a["duration_seconds"] for a in audio_data}

    video_dir = run_dir / "video"
    clips_dir = video_dir / "clips"
    clips_dir.mkdir(parents=True, exist_ok=True)

    results = []

    for i, vp in enumerate(video_prompts):
        slug = vp["script_type_id"]
        name = vp["script_type_name"]
        if slug not in audio_durations:
            raise ValueError(f"Missing voiceover for {slug}. Run Stage 4 first.")
        audio_duration = audio_durations[slug]
        prompts, chunk_durations = _plan_clips(vp["chunks"], audio_duration)

        ref_path = vp.get("reference_image")
        if ref_path and Path(ref_path).exists():
            ref_images = _clean_reference_images([ref_path], run_dir)
        else:
            ref_images = _find_reference_images(run_dir)

        total_video = sum(chunk_durations)
        print(
            f"[video] generating '{name}' ({i + 1}/{len(video_prompts)}) with {SEEDANCE_MODEL} "
            f"at {SEEDANCE_RESOLUTION} — audio {audio_duration:.1f}s -> clips {chunk_durations} = {total_video}s"
        )

        variant_dir = clips_dir / f"video_{i + 1:02d}_{slug}"
        stitched_path = video_dir / f"video_{i + 1:02d}_{slug}.mp4"
        if len(prompts) > 1:
            variant_dir.mkdir(exist_ok=True)

        clip_paths = []
        prev_clip: Path | None = None
        for chunk_num, (prompt, duration) in enumerate(zip(prompts, chunk_durations), start=1):
            print(f"  clip {chunk_num}/{len(prompts)} ({duration}s)...")
            clip_path = stitched_path if len(prompts) == 1 else variant_dir / f"chunk_{chunk_num:02d}.mp4"
            _generate_chunk(prompt, clip_path, duration, ref_images, prev_clip)
            clip_paths.append(clip_path)
            prev_clip = clip_path
            print(f"    saved {clip_path.name}")

        if len(clip_paths) > 1:
            print(f"  stitching {len(clip_paths)} clips...")
            _stitch_clips(clip_paths, stitched_path)
            print(f"  saved {stitched_path.name}")

        result = {
            "script_type_id": slug,
            "script_type_name": name,
            "model": SEEDANCE_MODEL,
            "resolution": SEEDANCE_RESOLUTION,
            "video_path": str(stitched_path),
            "clip_paths": [str(p) for p in clip_paths],
            "chunk_durations": chunk_durations,
            "total_video_seconds": total_video,
            "audio_seconds": audio_duration,
        }
        results.append(result)

    summary_path = video_dir / "video.json"
    with open(summary_path, "w") as f:
        json.dump(results, f, indent=2)

    return results


def _plan_clips(chunks: list[dict], audio_duration: float) -> tuple[list[str], list[int]]:
    """Render the whole storyboard together when it fits Seedance's duration limit."""
    prompts = [chunk["prompt"].strip() for chunk in chunks]
    if not prompts or not all(prompts):
        raise ValueError("Each storyboard section needs a video prompt")
    seconds = math.ceil(audio_duration)
    if seconds <= MAX_CLIP_SECONDS:
        return [" | CUT | ".join(prompts)], [max(MIN_CLIP_SECONDS, seconds)]

    # For longer voiceovers retain the previous clip as a reference between sections.
    if seconds > MAX_CLIP_SECONDS * len(prompts):
        raise ValueError("Voiceover is too long for the available storyboard sections")
    base, extra = divmod(seconds, len(prompts))
    durations = [max(MIN_CLIP_SECONDS, base + (i < extra)) for i in range(len(prompts))]
    return prompts, durations


def _generate_chunk(
    prompt: str,
    output_path: Path,
    duration: int,
    ref_images: list[str],
    ref_video: Path | None = None,
) -> None:
    valid_refs = [Path(p) for p in ref_images if Path(p).is_file()]
    prompt = f"Fit the following shots in order into {duration} seconds. {prompt}"
    inp = {
        "duration": duration,
        "resolution": SEEDANCE_RESOLUTION,
        "aspect_ratio": ASPECT_RATIO,
        "generate_audio": False,
        "output_format": "mp4",
    }
    if valid_refs:
        refs_str = ", ".join(f"[Image{i + 1}]" for i in range(len(valid_refs)))
        prompt += f" Match the product appearance in {refs_str}."
        inp["reference_images"] = valid_refs
    if ref_video and ref_video.is_file():
        prompt += " Use [Video1] as a visual reference for people, setting and camera style."
        inp["reference_videos"] = [ref_video]
    inp["prompt"] = prompt

    for attempt in range(MAX_RETRIES + 1):
        prediction = None
        try:
            prediction = replicate.predictions.create(model=SEEDANCE_MODEL, input=inp)
            print(f"    prediction {prediction.id} submitted, polling...")

            elapsed = 0
            while prediction.status not in TERMINAL_STATUSES:
                if elapsed >= CHUNK_TIMEOUT:
                    raise RuntimeError(f"Chunk timed out after {CHUNK_TIMEOUT}s (prediction {prediction.id})")
                time.sleep(POLL_INTERVAL)
                elapsed += POLL_INTERVAL
                prediction.reload()

            if prediction.status != "succeeded":
                raise RuntimeError(f"Prediction {prediction.id} {prediction.status}: {prediction.error}")

            break

        except Exception as e:
            if prediction and prediction.status not in TERMINAL_STATUSES:
                try:
                    prediction.cancel()
                except Exception:
                    pass
            if attempt < MAX_RETRIES:
                is_pa = "code: PA" in str(e) or "interrupted" in str(e).lower()
                wait = 60 if is_pa else 15 * (attempt + 1)
                print(f"    attempt {attempt + 1} failed ({e}). retrying in {wait}s...")
                time.sleep(wait)
            else:
                raise RuntimeError(
                    f"Chunk generation failed after {MAX_RETRIES + 1} attempts: {e}"
                )

    # A failed download must never resubmit a successful, billable prediction.
    _download(prediction.output, output_path)


def _clean_reference_images(image_paths: list[str], run_dir: Path) -> list[str]:
    cleaned_dir = run_dir / "images_cleaned" / f"{IMAGE_MODEL}-{IMAGE_QUALITY}"
    cleaned_dir.mkdir(parents=True, exist_ok=True)

    client = OpenAI(max_retries=5)
    results = []

    for path_str in image_paths:
        path = Path(path_str)
        cleaned_path = cleaned_dir / f"{path.stem}.png"

        if cleaned_path.exists():
            results.append(str(cleaned_path))
            continue

        try:
            print(f"  [video] cleaning reference image {path.name}...")
            from PIL import Image as PILImage
            import io
            img = PILImage.open(path).convert("RGBA")
            img.thumbnail((1024, 1024), PILImage.LANCZOS)
            buf = io.BytesIO()
            img.save(buf, format="PNG")
            buf.seek(0)
            buf.name = "image.png"
            response = client.images.edit(
                model=IMAGE_MODEL,
                quality=IMAGE_QUALITY,
                output_format="png",
                image=buf,
                prompt=(
                    "Remove all small text, fine print, ingredient lists, directions, and subtext "
                    "from this product label or packaging. Keep the main brand name and large product "
                    "name text intact. Do not alter the product shape, colors, or overall appearance."
                ),
                size="1024x1024",
            )
            img_bytes = base64.b64decode(response.data[0].b64_json)
            cleaned_path.write_bytes(img_bytes)
            results.append(str(cleaned_path))
            print(f"    saved {cleaned_path.name}")
        except Exception as e:
            print(f"  [video] image cleaning failed for {path.name}: {e} — using original")
            results.append(path_str)

    return results


def _find_reference_images(run_dir: Path, n: int = 3) -> list[str]:
    images_dir = run_dir / "images"
    paths = []
    for p in sorted(images_dir.iterdir()):
        if p.suffix.lower() in {".png", ".jpg", ".jpeg", ".webp"}:
            paths.append(str(p))
        if len(paths) == n:
            break
    return paths


def _download(url: str, output_path: Path) -> None:
    for attempt in range(MAX_RETRIES + 1):
        try:
            resp = requests.get(url, timeout=120)
            resp.raise_for_status()
            output_path.write_bytes(resp.content)
            return
        except requests.RequestException:
            if attempt == MAX_RETRIES:
                raise
            time.sleep(POLL_INTERVAL)


def _stitch_clips(clip_paths: list[Path], output_path: Path) -> None:
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", suffix=".txt", delete=False) as f:
        for clip in clip_paths:
            escaped = str(clip.resolve()).replace("'", "'\\''")
            f.write(f"file '{escaped}'\n")
        filelist = Path(f.name)

    try:
        result = subprocess.run(
            [
                FFMPEG, "-y",
                "-f", "concat",
                "-safe", "0",
                "-i", str(filelist),
                "-c", "copy",
                str(output_path),
            ],
            capture_output=True,
            text=True,
        )
        if result.returncode != 0:
            raise RuntimeError(f"FFmpeg stitching failed:\n{result.stderr[-500:]}")
    finally:
        filelist.unlink(missing_ok=True)
