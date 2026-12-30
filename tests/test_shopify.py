"""Exercise product lookup without any network calls, browser, or paid generation."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import requests

from pipeline.scraper import shopify


URL = "https://store.example/products/cleaner-tablets"
STOREFRONT = """
<script type="application/ld+json">{"@type":"Organization","name":"Store"}</script>
<script type="application/ld+json">invalid JSON</script>
<script type="application/ld+json">
  {"@type":"Product","name":"Cleaner tablets","description":"Fresh water",
   "image":"https://store.example/hero.jpg","offers":{"price":"19.99"}}
</script>
<div class="product__media" data-media-id="12"><img src="//store.example/first.jpg?v=1"></div>
<div class="product__media"><img src="/second.jpg"></div>
"""


def response(status, body=""):
    result = requests.Response()
    result.status_code = status
    result.url = URL
    result._content = (body if isinstance(body, str) else json.dumps(body)).encode()
    return result


class ShopifyTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.output = Path(tmp.name)
        self.get = self.enter_patch("requests.get")
        self.page = self.enter_patch("scrape_page_content", return_value={"status": 200, "reviews": []})
        self.sleep = self.enter_patch("time.sleep")
        self.photos = self.enter_patch("_download_images", side_effect=lambda urls, _: (urls, False))
        self.enter_patch("_extract_image_features", return_value="")

    def enter_patch(self, name, **kwargs):
        mock = patch(f"pipeline.scraper.shopify.{name}", **kwargs)
        self.addCleanup(mock.stop)
        return mock.start()

    def test_json_fallback_uses_first_variant_and_rendered_description(self):
        self.get.side_effect = [response(404), response(200, {"product": {
            "title": "Tablets", "variants": [{"price": "19.99"}],
            "images": [{"src": "https://cdn.shopify.com/a.jpg"}], "body_html": "<p>Short</p>",
        }})]
        self.page.return_value = {"status": 200, "description": "Full description", "reviews": [{"text": "Nice!"}]}
        page = r"https\://store.example/en/collections/bath/products/cleaner-tablets?variant=1"
        result = shopify.scrape(page, self.output)
        self.assertEqual(self.get.call_count, 2)
        self.assertEqual(self.get.call_args.args[0], URL.replace("/products", "/en/products") + ".json")
        self.assertEqual(result["url"], page.replace("\\", ""))
        self.assertEqual(result["price"], "$19.99")
        self.assertEqual(result["description"], "Full description")
        self.assertEqual(result["image_count"], 1)
        self.assertEqual(result["review_count"], 1)

    def test_missing_storefront_product_uses_ajax_prices_and_photos(self):
        ajax = {
            "title": "Cleaner tablets", "description": "<p>Fresh water</p>", "price": 1999,
            "images": [f"//cdn.shopify.com/{n}.jpg?v=1" for n in range(5)],
        }
        self.get.return_value = response(200, ajax)
        result = shopify.scrape(URL, self.output)
        self.get.assert_called_once()
        self.assertEqual(self.get.call_args.args[0], URL + ".js")
        self.assertEqual(result["price"], "$19.99")
        self.assertEqual(result["description"], "Fresh water")
        self.assertEqual(result["images"], ["https:" + img for img in ajax["images"]])

    def test_storefront_reuses_browser_without_extra_requests_and_preserves_gallery(self):
        self.page.return_value = {"status": 200, "html": STOREFRONT, "url": URL}
        result = shopify.scrape(URL, self.output)
        self.page.assert_called_once_with(URL, skip_reviews=False)
        self.get.assert_not_called()
        self.assertEqual(result["product_name"], "Cleaner tablets")
        self.assertEqual(result["price"], "$19.99")
        self.assertEqual(result["images"], ["https://store.example/first.jpg?v=1", "https://store.example/second.jpg"])
        saved = Path(result["run_dir"]) / "product.json"
        self.assertEqual(json.loads(saved.read_text()), result)

    def test_browser_unavailable_can_use_static_product_metadata(self):
        self.page.side_effect = shopify.PlaywrightError("Browser unavailable")
        self.get.return_value = response(200, STOREFRONT)
        result = shopify.scrape(URL, self.output)
        self.assertEqual(self.get.call_args.args[0], URL)
        self.assertEqual(result["description"], "Fresh water")
        self.assertEqual(result["price"], "$19.99")

    def test_browser_failure_does_not_discard_the_api_product(self):
        self.page.side_effect = shopify.PlaywrightError("Browser unavailable")
        self.get.side_effect = [requests.Timeout(), response(200, {"title": "Access denied"}),
                                response(200, {"product": {"title": "Tablets", "body_html": "<p>Fresh</p>"}})]
        result = shopify.scrape(URL, self.output)
        self.assertEqual([c.args[0] for c in self.get.call_args_list], [URL, URL + ".js", URL + ".json"])
        self.assertEqual(result["description"], "Fresh")
        self.assertEqual(result["reviews"], [])

    def test_missing_page_and_non_product_html_do_not_start_generation(self):
        for page, reason in [
            ({"status": 404}, "HTTP 404"),
            ({"status": 200, "html": "<title>Access denied</title>"}, "no product details"),
        ]:
            with self.subTest(page=page):
                self.get.side_effect = [response(404), response(404)]
                self.page.return_value = page
                with self.assertRaisesRegex(ValueError, reason):
                    shopify.scrape(URL, self.output)
                self.photos.assert_not_called()

    def test_failed_requests_explain_store_response_without_creating_a_run(self):
        self.get.side_effect = [response(403), requests.Timeout()]
        self.page.return_value = {"status": 503}
        with self.assertRaisesRegex(ValueError, r"\.js HTTP 403, \.json timeout, page HTTP 503"):
            shopify.scrape(URL, self.output)
        self.photos.assert_not_called()
        self.assertFalse((self.output / "runs").exists())

    def test_storefront_rate_limit_waits_before_one_retry(self):
        self.page.side_effect = [
            {"status": 429, "retry_after": "60"},
            {"status": 200, "html": STOREFRONT},
        ]
        result = shopify.scrape(URL, self.output)
        self.sleep.assert_called_once_with(60)
        self.assertEqual(self.page.call_count, 2)
        self.get.assert_not_called()
        self.assertEqual(result["product_name"], "Cleaner tablets")

    def test_persistent_storefront_limit_stops_before_any_fallback(self):
        self.page.return_value = {"status": 429}
        with self.assertRaisesRegex(ValueError, "limiting product requests .*429"):
            shopify.scrape(URL, self.output)
        self.sleep.assert_called_once_with(10)
        self.assertEqual(self.page.call_count, 2)
        self.get.assert_not_called()
        self.photos.assert_not_called()

    def test_json_rate_limit_retries_same_url_once_then_stops(self):
        self.get.side_effect = [response(200, "<html>Busy</html>"), response(429), response(429)]
        with self.assertRaisesRegex(ValueError, "HTTP 429"):
            shopify.scrape(URL, self.output)
        self.sleep.assert_called_once_with(10)
        self.assertEqual([c.args[0] for c in self.get.call_args_list], [URL + ".js", URL + ".json", URL + ".json"])
        self.assertFalse((self.output / "runs").exists())

    def test_long_rate_limit_stops_without_retrying_early(self):
        limited = response(429)
        limited.headers["Retry-After"] = "300"
        self.get.return_value = limited
        with self.assertRaisesRegex(ValueError, "300 seconds"):
            shopify.scrape(URL, self.output)
        self.sleep.assert_not_called()
        self.get.assert_called_once()

    def test_retry_after_supports_http_dates_and_invalid_headers(self):
        with patch.object(shopify.time, "time", return_value=0.5):
            self.assertEqual(shopify._retry_delay("Thu, 01 Jan 1970 00:00:19 GMT"), 19)
        self.assertEqual(shopify._retry_delay("bad date"), 10)

    def test_non_product_url_fails_before_network_access(self):
        with self.assertRaisesRegex(ValueError, "Shopify product link"):
            shopify.scrape("https://store.example/collections/all", self.output)
        self.get.assert_not_called()
        self.page.assert_not_called()


class ProductPhotoTests(unittest.TestCase):
    def test_rate_limited_photos_stop_further_requests(self):
        with tempfile.TemporaryDirectory() as tmp, \
             patch.object(shopify, "scrape_page_content") as page, \
             patch.object(shopify, "_extract_image_features", return_value=""), \
             patch.object(shopify, "_download_video") as video, \
             patch.object(shopify.time, "sleep"), \
             patch.object(shopify.requests, "get") as get:
            page.side_effect = lambda *a, **kw: {"status": 200, "html": STOREFRONT, "video_url": URL + ".mp4"}
            get.side_effect = [response(429), response(429)]
            with self.assertRaisesRegex(ValueError, "HTTP 429"):
                shopify.scrape(URL, Path(tmp))
            self.assertFalse((Path(tmp) / "runs").exists())

            get.side_effect = [response(200, "photo"), response(429), response(429)]
            result = shopify.scrape(URL, Path(tmp))
            self.assertEqual(result["image_count"], 1)
            video.assert_not_called()
