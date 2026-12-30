"""Resolve FFmpeg for the worker and for direct virtualenv Python invocations."""

import shutil
import sys
from pathlib import Path

FFMPEG = shutil.which("ffmpeg") or shutil.which("ffmpeg", path=str(Path(sys.executable).parent)) or "ffmpeg"
