"""Local timing checks with synthetic speech substitutes and no provider calls."""

import array
import json
import shutil
import tempfile
import unittest
import wave
from pathlib import Path
from unittest.mock import patch

import httpx

from pipeline.composition import generator as composition
from pipeline.media import FFMPEG
from pipeline.video import generator as video
from pipeline.voiceover import generator as voiceover
from pipeline.voiceover import timing


class VoiceoverTimingTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.run_dir = Path(temp.name)
        self.source = self.run_dir / "original.mp3"

    def test_v4_preserves_script_pacing_and_configured_voice(self):
        scripts = ["[amused]Wait… really? [short pause]Yeah.", "Take your time."]
        prompts = self.run_dir / "video_prompts"
        prompts.mkdir()
        (prompts / "video_prompts.json").write_text(json.dumps([
            {"script_type_id": str(i), "script_type_name": "Demo", "script": text,
             "voiceover_notes": "Delivery notes for review only."}
            for i, text in enumerate(scripts)
        ]))
        sent = []

        def respond(request):
            self.assertEqual(request.url.path, "/v1/text-to-speech/test-voice")
            self.assertEqual(request.url.params["output_format"], "mp3_44100_128")
            sent.append(json.loads(request.read()))
            return httpx.Response(200, content=b"mock audio", headers={"Content-Type": "audio/mpeg"})

        with httpx.Client(transport=httpx.MockTransport(respond)) as http:
            client = voiceover.ElevenLabs(api_key="test", httpx_client=http)
            with patch.object(voiceover, "VOICE_ID", "test-voice"), \
                 patch.object(voiceover, "ElevenLabs", return_value=client), \
                 patch.object(timing, "_decoded_duration", return_value=4.0):
                voiceover.generate_voiceovers(self.run_dir)

        manifest = json.loads((self.run_dir / "audio" / "audio.json").read_text())
        self.assertEqual([body["text"] for body in sent], scripts)
        self.assertEqual(len(manifest), len(scripts))
        for body, entry in zip(sent, manifest):
            self.assertEqual(body["model_id"], "eleven_v4")
            self.assertEqual(body["voice_settings"], {"stability": 0.5, "similarity_boost": 0.75})
            self.assertEqual(entry["model_id"], body["model_id"])
            self.assertEqual(entry["voice_id"], "test-voice")

    def test_only_voiceovers_within_ten_percent_are_sped_up(self):
        for seconds in (29.99, 30, 30.01, 31.1, 33, 33.01, 40):
            with self.subTest(seconds=seconds), \
                 patch.object(timing, "_decoded_duration", return_value=seconds), \
                 patch.object(timing, "_ffmpeg", return_value=b" rubberband ") as ffmpeg:
                info = timing.prepare_voiceover(self.source)
                self.assertEqual(info["original_duration_seconds"], seconds)
                if 30 < seconds <= 33:
                    self.assertEqual(info["duration_seconds"], 30)
                    self.assertAlmostEqual(info["speed_factor"], seconds / 30)
                    self.assertLessEqual(info["speed_factor"], 1.1)
                else:
                    ffmpeg.assert_not_called()
                    self.assertEqual(info["speed_factor"], 1)
                    self.assertEqual(info["duration_seconds"], seconds)
                    self.assertEqual(info["audio_path"], str(self.source))

    def test_resuming_an_old_run_fits_the_recording_once(self):
        manifest = self.run_dir / "audio.json"
        manifest.write_text(json.dumps([{
            "audio_path": str(self.source), "duration_seconds": 31, "script_type_id": "demo"
        }]))
        with patch.object(timing, "_decoded_duration", return_value=31) as decode, \
             patch.object(timing, "_ffmpeg", return_value=b""):
            first = timing.load_voiceovers_for_video(manifest)
            second = timing.load_voiceovers_for_video(manifest)
        decode.assert_called_once_with(self.source)
        self.assertEqual(first, second)
        self.assertEqual(second[0]["duration_seconds"], 30)
        self.assertEqual(second[0]["original_audio_path"], str(self.source))

    @unittest.skipUnless(shutil.which(FFMPEG), "FFmpeg required for the audio integration test")
    def test_padded_mp3_gets_one_render_and_matching_caption_audio(self):
        timing._ffmpeg(
            "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=44100:duration=33",
            "-b:a", "128k", str(self.source),
        )
        source_bytes = self.source.read_bytes()
        prompts = self.run_dir / "video_prompts"
        prompts.mkdir()
        (self.run_dir / "images").mkdir()
        (prompts / "video_prompts.json").write_text(json.dumps([{
            "script_type_id": "demo", "script_type_name": "Demo", "script": "Try it",
            "total_duration_seconds": 28,
            "chunks": [{"prompt": shot} for shot in ("Open", "Use", "Close")],
        }]))
        with patch.object(voiceover, "VOICE_ID", "test"), patch.object(voiceover, "ElevenLabs"), \
             patch.object(voiceover, "_call_elevenlabs", return_value=source_bytes):
            audio = voiceover.generate_voiceovers(self.run_dir)[0]
        fitted = Path(audio["audio_path"])
        self.assertEqual(Path(audio["original_audio_path"]).read_bytes(), source_bytes)
        self.assertEqual(audio["speed_factor"], 1.1)
        with wave.open(str(fitted)) as wav:
            self.assertEqual(wav.getnframes(), 30 * wav.getframerate())
            wav.setpos(wav.getframerate())
            samples = array.array("h", wav.readframes(wav.getframerate()))
            if samples.itemsize != wav.getsampwidth():
                self.fail("Expected 16-bit PCM")
            cycles = sum(a < 0 <= b for a, b in zip(samples, samples[1:]))
            self.assertAlmostEqual(cycles, 440, delta=1)

        with patch.object(video, "_generate_chunk") as generate:
            result = video.generate_videos(self.run_dir)[0]
        generate.assert_called_once()
        self.assertEqual(result["chunk_durations"], [30])
        self.assertIsNone(generate.call_args.args[-1])

        with patch.object(composition, "OpenAI"), \
             patch.object(composition, "_transcribe", return_value=[]) as transcribe, \
             patch.object(composition, "_ffmpeg_compose") as mix:
            final = composition.compose(self.run_dir)[0]
        self.assertEqual(transcribe.call_args.args[1], fitted)
        self.assertEqual(mix.call_args.args[1], fitted)
        self.assertEqual(final["duration_seconds"], 30)
