"""Offline model integration tests. No API keys, paid renders, or FFmpeg required."""

import base64
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import httpx2
import requests
from openai import OpenAI
from PIL import Image

from pipeline import models
from pipeline.composition import generator as composition
from pipeline.scraper import shopify
from pipeline.scripts import generator as scripts
from pipeline.video import generator as video
from pipeline.video_prompt import generator as storyboard


class ModelTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.run_dir = Path(temp.name)
        self.photo = self.run_dir / "product.jpg"
        Image.new("RGB", (64, 64), "red").save(self.photo)

    def test_text_and_vision_stages_use_responses(self):
        requests_sent = []
        plan = {
            "voiceover_notes": "warm", "total_duration_seconds": 28,
            "chunks": [{"chunk_number": i, "prompt": f"Scene {i}"} for i in range(1, 4)],
        }
        answers = iter(["A red lid.", "[warm]Try it.", '{"index":1}', "Twist the lid.", json.dumps(plan), "1"])

        def respond(request):
            self.assertEqual(request.url.path, "/v1/responses")
            requests_sent.append(json.loads(request.read()))
            return httpx2.Response(200, json={
                "status": "completed",
                "output": [{"type": "message", "content": [{"type": "output_text", "text": next(answers)}]}],
                "usage": {
                    "input_tokens": 75, "output_tokens": 25,
                    "input_tokens_details": {"cached_tokens": 20, "cache_write_tokens": 10},
                },
            })

        client = OpenAI(api_key="test", max_retries=0, http_client=httpx2.Client(transport=httpx2.MockTransport(respond)))
        self.addCleanup(client.close)
        other = self.run_dir / "other.png"
        Image.new("RGB", (64, 64), "green").save(other)
        photos = [str(self.run_dir / "missing.jpg"), str(other), str(self.photo)]
        product = {"product_name": "Jar", "price": "$7", "images": photos}
        with patch.object(shopify, "OpenAI", return_value=client):
            self.assertEqual(shopify._extract_image_features("Jar", "", photos), "A red lid.")
        with patch.object(scripts, "OpenAI", return_value=client):
            script = scripts.generate_scripts(product, self.run_dir, n=1)[0]
        self.assertEqual(script["usage"], {
            "input_tokens": 75, "output_tokens": 25,
            "cache_read_input_tokens": 20, "cache_creation_input_tokens": 10,
        })
        frame = "data:image/jpeg;base64," + base64.b64encode(self.photo.read_bytes()).decode()
        with patch.object(storyboard, "OpenAI", return_value=client), \
             patch.object(storyboard, "_load_product_video", return_value=[frame]):
            result = storyboard.generate_video_prompts(product, self.run_dir)[0]
        self.assertEqual(result["reference_image"], str(self.photo))
        self.assertEqual(result["product_mechanics"], "Twist the lid.")
        self.assertEqual(result["chunks"], plan["chunks"])
        words = [{"word": "Try"}, {"word": "it"}]
        composition._mark_pop_words(client, words)
        self.assertTrue(words[1]["pop"])
        self.assertEqual(len(requests_sent), 6)
        for body in requests_sent:
            self.assertEqual(body["model"], "gpt-6.3-astra")
            self.assertFalse(body["store"])
            self.assertEqual(body["input"][0]["content"][0]["type"], "input_text")
        for index in (0, 2, 3, 4):
            image = requests_sent[index]["input"][0]["content"][1]
            self.assertEqual(image["type"], "input_image")
            self.assertTrue(image["image_url"].startswith("data:image/"))
        for index in (2, 4):
            self.assertEqual(requests_sent[index]["text"]["format"]["type"], "json_object")

    def test_incomplete_response_is_never_used_as_a_script(self):
        client = Mock()
        client.responses.create.return_value = SimpleNamespace(
            status="incomplete", incomplete_details=SimpleNamespace(reason="max_output_tokens"), output_text="Partial"
        )
        with self.assertRaisesRegex(RuntimeError, "max_output_tokens"):
            models.generate_text(client, "write a script")

    def test_sunburst_uses_max_quality_and_ignores_old_image_cache(self):
        old = self.run_dir / "images_cleaned"
        old.mkdir()
        (old / self.photo.name).write_bytes(b"old edit")
        client = Mock()
        client.images.edit.return_value.data = [SimpleNamespace(b64_json=base64.b64encode(b"new edit"))]
        with patch.object(video, "OpenAI", return_value=client):
            paths = video._clean_reference_images([str(self.photo)], self.run_dir)
            self.assertEqual(video._clean_reference_images([str(self.photo)], self.run_dir), paths)
        client.images.edit.assert_called_once()
        kwargs = client.images.edit.call_args.kwargs
        self.assertEqual(kwargs["model"], "gpt-image-2.6-sunburst")
        self.assertEqual(kwargs["quality"], "max")
        self.assertEqual(Path(paths[0]).suffix, ".png")
        self.assertEqual(Path(paths[0]).read_bytes(), b"new edit")

    def test_clip_planning(self):
        sections = [{"prompt": p} for p in ("Open", "Use", "Close")]
        for length, expected in ((2, [4]), (26.3, [27]), (30, [30]), (33.1, [12, 11, 11]), (90, [30]*3)):
            with self.subTest(length=length):
                prompts, durations = video._plan_clips(sections, length)
                self.assertEqual(durations, expected)
                self.assertEqual(len(prompts), len(expected))
                self.assertEqual(" | CUT | ".join(prompts), "Open | CUT | Use | CUT | Close")
        with self.assertRaises(ValueError):
            video._plan_clips(sections, 90.1)

    def test_seedance_retries_download_without_another_prediction(self):
        previous = self.run_dir / "previous.mp4"
        previous.write_bytes(b"clip")
        output = self.run_dir / "output.mp4"
        prediction = SimpleNamespace(status="succeeded", id="test", output="https://example.org/clip.mp4")
        with patch.object(video.replicate.predictions, "create", return_value=prediction) as create, \
             patch.object(video.requests, "get", side_effect=[requests.Timeout(), Mock(content=b"video")]), \
             patch.object(video.time, "sleep"), patch.object(video, "SEEDANCE_RESOLUTION", "720p"):
            video._generate_chunk("Open the lid.", output, 11, [str(self.photo)], previous)
        create.assert_called_once()
        self.assertEqual(create.call_args.kwargs["model"], "bytedance/seedance-2.6-flash")
        params = create.call_args.kwargs["input"]
        self.assertEqual(params["resolution"], "720p")
        self.assertFalse(params["generate_audio"])
        self.assertEqual(params["aspect_ratio"], "9:16")
        self.assertEqual(params["reference_images"], [self.photo])
        self.assertEqual(params["reference_videos"], [previous])
        self.assertIn("[Image1]", params["prompt"])
        self.assertIn("[Video1]", params["prompt"])
        self.assertEqual(output.read_bytes(), b"video")
