import base64
import json
import math
import re
import subprocess
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup
from openai import OpenAI
from playwright.sync_api import Error as PlaywrightError

from pipeline.media import FFMPEG
from pipeline.models import generate_text
from pipeline.scraper.reviews import scrape_page_content


@dataclass
class _Product:
    name: str
    price: str
    description: str
    images: list[str]


def _retry_delay(value: str | None) -> int:
    """Retry-After can be a delay in seconds or an HTTP date."""
    if value:
        try:
            value = value.strip()
            if re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", value):
                return max(1, math.ceil(float(value)))
            return max(1, math.ceil(parsedate_to_datetime(value).timestamp() - time.time()))
        except (TypeError, ValueError, OverflowError, OSError):
            pass
    return 10


class _RateLimited(ValueError):
    def __init__(self, source: str, retry_after: str | None):
        super().__init__(source, retry_after)
        self.delay = _retry_delay(retry_after)
        print(f"[scraper] {source} HTTP 429, retry delay {self.delay}s")

    def __str__(self) -> str:
        return (
            "The store is limiting product requests (HTTP 429). "
            f"Please wait at least {self.delay} seconds before trying again."
        )


def _retry_once(fetch, *args):
    """Wait once, without keeping a worker occupied for an unbounded interval."""
    try:
        return fetch(*args)
    except _RateLimited as exc:
        if exc.delay > 60:
            raise
        time.sleep(exc.delay)
    return fetch(*args)


def _get(url: str, source: str, timeout: int = 15) -> requests.Response:
    response = requests.get(url, timeout=timeout, headers={"User-Agent": "Mozilla/5.0"})
    if response.status_code == 429:
        raise _RateLimited(source, response.headers.get("Retry-After"))
    return response


def _read_page(url: str, skip_reviews: bool) -> dict:
    print("[scraper] loading rendered page...")
    try:
        page = scrape_page_content(url, skip_reviews=skip_reviews)
    except PlaywrightError as exc:
        print(f"[scraper] browser unavailable: {exc}")
        page = {}
    if page.get("status") == 429:
        raise _RateLimited("storefront", page.get("retry_after"))
    if not page.get("html") and not page.get("status"):
        return _fetch_static_page(url)
    return page


def _load_product(url: str, product_url: str, skip_reviews: bool) -> tuple[_Product, dict]:
    # The page we already visit for reviews often contains everything we need.
    page = _retry_once(_read_page, url, skip_reviews)
    status = page.get("status")
    if status == 404:
        raise ValueError("The store returned HTTP 404 for this product page. Check the link.")
    product = _product_from_page(page.pop("html", ""), page.get("url", url))
    if product and product.images and (product.description or page.get("description")):
        print("[scraper] using product details from the storefront")
        return product, page

    fallback, failures = _fetch_product_json(product_url)
    if fallback:
        return fallback, page
    if product:
        return product, page
    if status == 200:
        failures.append("no product details on page")
    else:
        failures.append(f"page HTTP {status}" if status else "page unreachable")
    raise ValueError(
        f"We couldn't read the store's product data ({', '.join(failures)}). "
        "Try again later or use another public product page."
    )


def scrape(url: str, output_base: Path, skip_reviews: bool = False) -> dict:
    url, product_url = _parse_url(url)
    run_id = uuid.uuid4().hex[:8]
    run_dir = output_base / "runs" / run_id
    images_dir = run_dir / "images"

    print(f"[scraper] run_id={run_id}")
    product, page = _load_product(url, product_url, skip_reviews)
    name = product.name
    price = product.price
    description_text = page.get("description") or product.description
    reviews = page.get("reviews", [])

    print(f"[scraper] product: {name}")
    print(f"[scraper] downloading {len(product.images)} images...")
    local_images, limited = _download_images(product.images, images_dir)
    images_dir.mkdir(parents=True, exist_ok=True)
    local_video = None if limited else _download_video(page.get("video_url"), run_dir)

    if len(description_text) < 800:
        print(f"[scraper] thin description ({len(description_text)} chars) — extracting features from images...")
        image_features = _extract_image_features(name, description_text, local_images)
        if image_features:
            description_text = description_text + "\n\n" + image_features
            print(f"  [scraper] appended image-extracted features to description")
    else:
        print(f"[scraper] description sufficient ({len(description_text)} chars) — skipping image extraction")

    result = {
        "run_id": run_id,
        "run_dir": str(run_dir),
        "url": url,
        "product_name": name,
        "price": price,
        "description": description_text,
        "reviews": reviews,
        "has_reviews": len(reviews) > 0,
        "review_count": len(reviews),
        "images": local_images,
        "image_count": len(local_images),
        "video": local_video,
        "scraped_at": datetime.now(timezone.utc).isoformat(),
    }

    output_path = run_dir / "product.json"
    with open(output_path, "w") as f:
        json.dump(result, f, indent=2)

    print(f"[scraper] wrote {output_path}")
    return result


def _parse_url(url: str) -> tuple[str, str]:
    # Links copied from Markdown may include an escaped colon or a line break marker.
    url = re.sub(r"^(https?)\\:", r"\1:", url.strip().rstrip("\\"), flags=re.I)
    parsed = urlparse(url)
    prefix, _, handle = parsed.path.rstrip("/").partition("/products/")
    if (
        parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username is not None
        or not handle or "/" in handle or "\\" in handle or handle in (".", "..")
    ):
        raise ValueError("Enter a Shopify product link such as https://store.com/products/product-name.")
    # Shopify's product APIs use the locale prefix, without the collection or variant query.
    root = prefix.split("/collections/")[0]
    product_url = f"{parsed.scheme}://{parsed.netloc}{root}/products/{handle}"
    return url, product_url


def _image_urls(images, url: str) -> list[str]:
    if not isinstance(images, list):
        images = [images]
    urls = []
    for image in images:
        if isinstance(image, dict):
            image = image.get("src") or image.get("url")
        if isinstance(image, str) and image.strip():
            src = urljoin(url, image.strip())
            if urlparse(src).scheme in ("http", "https") and src not in urls:
                urls.append(src)
    return urls


def _fetch_product_json(product_url: str) -> tuple[_Product | None, list[str]]:
    failures = []
    for suffix in (".js", ".json"):
        try:
            response = _retry_once(_get, product_url + suffix, suffix)
            if response.status_code != 200:
                reason = f"HTTP {response.status_code}"
            else:
                product = _parse_product_json(response.json(), product_url, ajax=suffix == ".js")
                if product:
                    return product, failures
                reason = "missing product"
        except requests.Timeout:
            reason = "timeout"
        except requests.exceptions.JSONDecodeError:
            reason = "non-JSON response"
        except requests.RequestException as exc:
            reason = type(exc).__name__
        failures.append(f"{suffix} {reason}")
        print(f"[scraper] {failures[-1]}")
    return None, failures


def _parse_product_json(data, url: str, *, ajax: bool) -> _Product | None:
    if not isinstance(data, dict):
        return None
    product = data if ajax else data.get("product")
    if not isinstance(product, dict):
        return None
    title = product.get("title")
    if not isinstance(title, str) or not title.strip():
        return None
    if ajax and not any(field in product for field in ("variants", "price", "images")):
        return None
    variants = product.get("variants")
    price = product.get("price")
    if isinstance(variants, list) and variants and isinstance(variants[0], dict):
        price = variants[0].get("price", price)
    # Ajax prices are in minor units, while .json and storefront prices are decimal.
    if ajax:
        price = f"{price / 100:.2f}" if isinstance(price, int) else None
    description = product.get("description" if ajax else "body_html")
    return _Product(
        title.strip(),
        f"${price}" if price is not None and price != "" else "",
        _html_to_text(description) if isinstance(description, str) else "",
        _image_urls(product.get("images"), url),
    )


def _fetch_static_page(url: str) -> dict:
    """Shopify also embeds product metadata in the HTML before scripts run."""
    try:
        response = _get(url, "storefront")
    except requests.RequestException as exc:
        print(f"[scraper] storefront unavailable: {type(exc).__name__}")
        return {}
    return {
        "status": response.status_code,
        "url": response.url,
        "html": response.content if response.status_code == 200 else "",
    }


def _product_from_page(html: str | bytes, url: str) -> _Product | None:
    """Read Shopify's Product JSON-LD, ignoring unrelated organization and breadcrumb data."""
    soup = BeautifulSoup(html, "html.parser")
    for script in soup.select('script[type="application/ld+json"]'):
        try:
            data = json.loads(script.get_text())
        except ValueError:
            continue
        if isinstance(data, dict):
            data = data.get("@graph", [data])
        if not isinstance(data, list):
            continue
        for item in data:
            if not isinstance(item, dict) or item.get("@type") != "Product":
                continue
            name = item.get("name")
            if not isinstance(name, str) or not name.strip():
                continue
            offers = item.get("offers")
            if isinstance(offers, list) and offers:
                offers = offers[0]
            price = offers.get("price") if isinstance(offers, dict) else None
            description = item.get("description")
            # Shopify often includes only the first photo in JSON-LD.
            gallery = [img["src"] for img in soup.select(".product__media img[src], [data-media-id] img[src]")]
            images = _image_urls(gallery, url) or _image_urls(item.get("image"), url)
            return _Product(
                name.strip(),
                f"${price}" if price is not None and price != "" else "",
                description if isinstance(description, str) else "",
                images,
            )
    return None


def _html_to_text(html: str) -> str:
    if not html:
        return ""
    soup = BeautifulSoup(html, "html.parser")
    return soup.get_text(separator=" ", strip=True)


def _download_video(video_url: str | None, run_dir: Path, duration: int = 15) -> str | None:
    if not video_url:
        return None
    try:
        print(f"[scraper] downloading product video (first {duration}s)...")
        raw_path = run_dir / "product_video_raw.mp4"
        trimmed_path = run_dir / "product_video.mp4"

        resp = requests.get(video_url, timeout=30, headers={"User-Agent": "Mozilla/5.0"})
        resp.raise_for_status()
        raw_path.write_bytes(resp.content)

        result = subprocess.run(
            [FFMPEG, "-y", "-i", str(raw_path), "-t", str(duration), "-c", "copy", str(trimmed_path)],
            capture_output=True,
        )
        raw_path.unlink(missing_ok=True)

        if result.returncode != 0 or not trimmed_path.exists():
            print(f"  [scraper] video trim failed, skipping")
            return None

        print(f"  [scraper] saved → {trimmed_path.name}")
        return str(trimmed_path)
    except Exception as e:
        print(f"  [scraper] video download failed: {e}")
        return None


def _extract_image_features(product_name: str, description: str, image_paths: list[str]) -> str:
    if not image_paths:
        return ""
    try:
        prompt = (
            f"Product: {product_name}\n\n"
            f"Existing text description: {description[:400]}\n\n"
            "The images below are product photos. Some may be infographics or diagrams with text callouts "
            "explaining features, specs, or how the product works. Extract any useful product information "
            "visible in the images that is NOT already covered in the text description above — things like "
            "how the product is used, key features, materials, capacity, safety info, or physical mechanics. "
            "Return only the extracted information as plain sentences. If nothing new is visible beyond the "
            "text description, return NONE."
        )

        SUPPORTED = {".png", ".jpg", ".jpeg", ".webp", ".gif"}
        MEDIA_TYPES = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp", ".gif": "image/gif"}
        images = []
        for path_str in image_paths[:8]:
            path = Path(path_str)
            ext = path.suffix.lower()
            if ext not in SUPPORTED:
                continue
            try:
                raw = path.read_bytes()
                if raw[:3] == b"\xff\xd8\xff":
                    media_type = "image/jpeg"
                elif raw[:8] == b"\x89PNG\r\n\x1a\n":
                    media_type = "image/png"
                else:
                    media_type = MEDIA_TYPES.get(ext, "image/jpeg")
                data = base64.standard_b64encode(raw).decode("utf-8")
                images.append(f"data:{media_type};base64,{data}")
            except Exception:
                continue

        if not images:
            return ""

        client = OpenAI(max_retries=5)
        result, _ = generate_text(client, prompt, images=images)
        return "" if result == "NONE" else result
    except Exception as e:
        print(f"  [scraper] image feature extraction failed: {e}")
        return ""


def _download_images(image_urls: list[str], images_dir: Path) -> tuple[list[str], bool]:
    """Return saved images and whether the store asked us to stop downloading media."""
    local_paths = []
    for i, url in enumerate(image_urls):
        try:
            clean_url = url.split("?")[0]
            ext = Path(clean_url).suffix or ".jpg"
            filepath = images_dir / f"img_{i:02d}{ext}"
            resp = _retry_once(_get, url, "product image", 20)
            if resp.status_code == 200:
                images_dir.mkdir(parents=True, exist_ok=True)
                filepath.write_bytes(resp.content)
                local_paths.append(str(filepath))
        except _RateLimited:
            if not local_paths:
                raise
            return local_paths, True
        except Exception as e:
            print(f"[scraper] warning: failed to download image {i}: {e}")
    return local_paths, False
