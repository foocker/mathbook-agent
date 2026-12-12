from __future__ import annotations

import argparse
import html
import json
import os
import re
from datetime import date
from pathlib import Path
from typing import Callable
from urllib.parse import urlparse

import requests


COMMONS_API = "https://commons.wikimedia.org/w/api.php"
USER_AGENT = "MathBookAgent/0.2 (editorial artwork search)"
REUSABLE_LICENSE_MARKERS = (
    "public domain",
    "cc0",
    "cc by",
    "cc-by",
)
RESTRICTED_LICENSE_MARKERS = (
    "noncommercial",
    "non-commercial",
    "non commercial",
    "by-nc",
    "cc-by-nc",
    "no derivatives",
    "by-nd",
    "cc-by-nd",
    "nd 1",
    "-nd-",
)


def _metadata_value(metadata: dict, key: str) -> str:
    value = metadata.get(key, {})
    if isinstance(value, dict):
        value = value.get("value", "")
    text = html.unescape(re.sub(r"<[^>]*>", "", str(value)))
    return " ".join(text.split())


def _rights_status(license_name: str) -> str:
    normalized = license_name.lower().replace("_", " ")
    if any(marker in normalized for marker in RESTRICTED_LICENSE_MARKERS):
        return "review-required"
    if any(marker in normalized for marker in REUSABLE_LICENSE_MARKERS):
        return "reusable"
    return "review-required"


def search_artworks(
    query: str,
    *,
    limit: int = 12,
    min_width: int = 1400,
    timeout_seconds: float = 20,
    get: Callable = requests.get,
) -> dict:
    """Search Wikimedia Commons and return image quality and rights metadata."""
    query = query.strip()
    if not query:
        raise ValueError("search query must not be empty")
    if limit < 1 or limit > 50:
        raise ValueError("limit must be between 1 and 50")
    if min_width < 1:
        raise ValueError("min_width must be positive")

    response = get(
        COMMONS_API,
        params={
            "action": "query",
            "format": "json",
            "formatversion": 2,
            "generator": "search",
            "gsrsearch": query,
            "gsrnamespace": 6,
            "gsrlimit": limit,
            "prop": "imageinfo",
            "iiprop": "url|size|extmetadata",
            "iiurlwidth": max(1600, min_width),
        },
        headers={"User-Agent": USER_AGENT},
        timeout=timeout_seconds,
    )
    response.raise_for_status()
    payload = response.json()
    pages = payload.get("query", {}).get("pages", [])
    results = []
    excluded_non_raster = 0
    for page in pages:
        image_info = (page.get("imageinfo") or [{}])[0]
        image_url = str(image_info.get("url", ""))
        suffix = Path(urlparse(image_url).path).suffix.lower()
        mime = str(image_info.get("mime", "")).lower()
        supported_images = {
            "image/jpeg": {".jpg", ".jpeg"},
            "image/png": {".png"},
            "image/webp": {".webp"},
            "image/tiff": {".tif", ".tiff"},
        }
        allowed_suffixes = supported_images.get(mime, set()) if mime else {
            ".jpg", ".jpeg", ".png", ".webp", ".tif", ".tiff"
        }
        if suffix not in allowed_suffixes or (mime and mime not in supported_images):
            excluded_non_raster += 1
            continue
        metadata = image_info.get("extmetadata") or {}
        license_name = _metadata_value(metadata, "LicenseShortName") or _metadata_value(metadata, "UsageTerms")
        width = int(image_info.get("width", 0) or 0)
        height = int(image_info.get("height", 0) or 0)
        results.append({
            "title": str(page.get("title", "")).removeprefix("File:"),
            "creator": _metadata_value(metadata, "Artist"),
            "date": _metadata_value(metadata, "DateTimeOriginal") or _metadata_value(metadata, "DateCreated"),
            "institution_or_credit": _metadata_value(metadata, "Credit"),
            "description": _metadata_value(metadata, "ImageDescription"),
            "source_page": str(image_info.get("descriptionurl", "")),
            "image_url": image_url,
            "thumbnail_url": str(image_info.get("thumburl", "")),
            "mime": mime,
            "format": suffix,
            "license": license_name,
            "rights_status": _rights_status(license_name),
            "attribution": _metadata_value(metadata, "Attribution"),
            "width": width,
            "height": height,
            "high_resolution": max(width, height) >= min_width and min(width, height) >= min_width * 0.45,
        })
    return {
        "query": query,
        "collection": "Wikimedia Commons",
        "searched_on": date.today().isoformat(),
        "minimum_width": min_width,
        "excluded_non_raster": excluded_non_raster,
        "results": results,
    }


def download_artwork(
    artwork: dict,
    destination: Path,
    *,
    max_bytes: int = 40 * 1024 * 1024,
    get: Callable = requests.get,
) -> dict:
    """Download one high-resolution Commons result with reusable rights metadata."""
    if artwork.get("rights_status") != "reusable":
        raise ValueError("image license is not confirmed as reusable")
    if not artwork.get("high_resolution"):
        raise ValueError("image does not meet the requested resolution threshold")
    parsed = urlparse(str(artwork.get("image_url", "")))
    if parsed.scheme != "https" or parsed.hostname != "upload.wikimedia.org":
        raise ValueError("image URL must be an HTTPS Wikimedia Commons upload")
    suffix = Path(parsed.path).suffix.lower()
    destination = Path(destination)
    if destination.suffix.lower() not in {".jpg", ".jpeg", ".png", ".webp", ".tif", ".tiff"}:
        raise ValueError("destination must use a supported image extension")
    if destination.suffix.lower() != suffix:
        raise ValueError("destination extension must match the source image format")
    if destination.exists():
        raise FileExistsError(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_name(destination.name + ".part")
    response = None
    try:
        response = get(
            str(artwork["image_url"]),
            headers={"User-Agent": USER_AGENT},
            timeout=30,
            stream=True,
        )
        response.raise_for_status()
        content_type = str(getattr(response, "headers", {}).get("Content-Type", "image/unknown"))
        if not content_type.lower().startswith("image/"):
            raise ValueError(f"unexpected image content type: {content_type}")
        content_mime = content_type.split(";", 1)[0].strip().lower()
        expected_mimes = {
            ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png",
            ".webp": "image/webp", ".tif": "image/tiff", ".tiff": "image/tiff",
        }
        if content_mime != expected_mimes[destination.suffix.lower()]:
            raise ValueError("downloaded image content type does not match the destination extension")
        total = 0
        with temporary.open("wb") as handle:
            for chunk in response.iter_content(chunk_size=64 * 1024):
                if not chunk:
                    continue
                total += len(chunk)
                if total > max_bytes:
                    raise ValueError(f"image exceeds the {max_bytes}-byte download limit")
                handle.write(chunk)
        if total == 0:
            raise ValueError("downloaded image is empty")
        os.replace(temporary, destination)
    except Exception:
        temporary.unlink(missing_ok=True)
        raise
    finally:
        if response is not None and hasattr(response, "close"):
            response.close()
    record = dict(artwork)
    record["local_path"] = destination.as_posix()
    record["downloaded_bytes"] = total
    sidecar = destination.with_suffix(destination.suffix + ".artwork.json")
    sidecar.write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return record


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Search Wikimedia Commons for attributed, reusable artwork.")
    search_input = parser.add_mutually_exclusive_group()
    search_input.add_argument("--query", help="artwork, subject, creator, or collection search terms")
    search_input.add_argument("--results-file", type=Path, help="select or download using a previously saved search result set")
    parser.add_argument("--limit", type=int, default=12)
    parser.add_argument("--min-width", type=int, default=1400)
    parser.add_argument("--save-results", type=Path, default=None, help="persist the search result set for stable later selection")
    parser.add_argument("--download-result", type=int, default=0, help="download a selected one-based result index")
    parser.add_argument("--output", type=Path, default=None, help="destination path for the selected image")
    parser.add_argument("--json", action="store_true", help="write structured search results")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not args.query and not args.results_file:
        parser.error("one of --query or --results-file is required")
    try:
        if args.results_file:
            result = json.loads(args.results_file.read_text(encoding="utf-8"))
            if not isinstance(result, dict) or result.get("collection") != "Wikimedia Commons" or not isinstance(result.get("results"), list):
                raise ValueError("results file is not a MathBook Wikimedia Commons search result")
        else:
            result = search_artworks(args.query, limit=args.limit, min_width=args.min_width)
        if args.save_results:
            args.save_results.parent.mkdir(parents=True, exist_ok=True)
            args.save_results.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        if args.download_result:
            if args.output is None:
                raise ValueError("--output is required with --download-result")
            index = args.download_result - 1
            if index < 0 or index >= len(result["results"]):
                raise ValueError("--download-result is outside the returned result range")
            result["downloaded"] = download_artwork(result["results"][index], args.output)
    except (OSError, ValueError, json.JSONDecodeError, requests.RequestException) as exc:
        parser.exit(2, f"artwork search failed: {exc}\n")
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        for item in result["results"]:
            print(f"{item['title']} | {item['creator']} | {item['license']} | {item['width']}x{item['height']}")
            print(f"  {item['source_page']}\n  {item['image_url']}\n  rights={item['rights_status']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
