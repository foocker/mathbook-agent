from __future__ import annotations

import unittest
import tempfile
import contextlib
import io
from unittest.mock import patch
from pathlib import Path

from mathbook.artwork_search import download_artwork, main, search_artworks


class FakeResponse:
    def __init__(self, payload: dict):
        self.payload = payload

    def raise_for_status(self) -> None:
        return None

    def json(self) -> dict:
        return self.payload


class FakeImageResponse:
    headers = {"Content-Type": "image/jpeg"}

    def __init__(self, chunks: list[bytes]):
        self.chunks = chunks
        self.closed = False

    def raise_for_status(self) -> None:
        return None

    def iter_content(self, chunk_size: int):
        yield from self.chunks

    def close(self) -> None:
        self.closed = True


class ArtworkSearchTests(unittest.TestCase):
    def test_search_returns_provenance_resolution_and_reusable_rights(self) -> None:
        captured: dict = {}

        def fake_get(url, **kwargs):
            captured.update(url=url, **kwargs)
            return FakeResponse({"query": {"pages": [{
                "title": "File:Euclid in the library.jpg",
                "imageinfo": [{
                    "url": "https://upload.wikimedia.org/example.jpg",
                    "descriptionurl": "https://commons.wikimedia.org/wiki/File:Euclid_in_the_library.jpg",
                    "width": 2400,
                    "height": 1800,
                    "extmetadata": {
                        "Artist": {"value": "A. Painter"},
                        "DateTimeOriginal": {"value": "1880"},
                        "Credit": {"value": "City Art Museum"},
                        "LicenseShortName": {"value": "Public domain"},
                        "Attribution": {"value": "A. Painter, City Art Museum"},
                    },
                }],
            }]}})

        result = search_artworks("Euclid classical painting", get=fake_get)
        item = result["results"][0]
        self.assertEqual(captured["params"]["gsrnamespace"], 6)
        self.assertEqual(item["title"], "Euclid in the library.jpg")
        self.assertEqual(item["creator"], "A. Painter")
        self.assertEqual(item["institution_or_credit"], "City Art Museum")
        self.assertEqual(item["rights_status"], "reusable")
        self.assertTrue(item["high_resolution"])

    def test_noncommercial_and_no_derivatives_need_rights_review(self) -> None:
        for license_name in ("CC BY-NC 4.0", "CC BY-ND 4.0", "unknown"):
            with self.subTest(license=license_name):
                result = search_artworks(
                    "portrait",
                    get=lambda *args, **kwargs: FakeResponse({"query": {"pages": [{
                        "imageinfo": [{
                            "url": "https://upload.wikimedia.org/portrait.jpg",
                            "mime": "image/jpeg",
                            "extmetadata": {"LicenseShortName": {"value": license_name}},
                        }],
                    }]}}),
                )
                self.assertEqual(result["results"][0]["rights_status"], "review-required")

    def test_search_excludes_documents_and_unsupported_raster_formats(self) -> None:
        result = search_artworks(
            "geometry",
            get=lambda *args, **kwargs: FakeResponse({"query": {"pages": [
                {"title": "File:book.pdf", "imageinfo": [{"url": "https://upload.wikimedia.org/book.pdf", "mime": "application/pdf"}]},
                {"title": "File:map.svg", "imageinfo": [{"url": "https://upload.wikimedia.org/map.svg", "mime": "image/svg+xml"}]},
                {"title": "File:painting.jpg", "imageinfo": [{"url": "https://upload.wikimedia.org/painting.jpg", "mime": "image/jpeg"}]},
            ]}}),
        )
        self.assertEqual([item["title"] for item in result["results"]], ["painting.jpg"])
        self.assertEqual(result["excluded_non_raster"], 2)

    def test_empty_search_query_is_rejected_without_network_access(self) -> None:
        def no_request(*args, **kwargs):
            raise AssertionError("empty query should not call the search API")

        with self.assertRaisesRegex(ValueError, "must not be empty"):
            search_artworks("  ", get=no_request)

    def test_download_saves_image_and_attribution_sidecar(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            response = FakeImageResponse([b"image", b"-data"])
            destination = Path(directory) / "artwork.jpg"
            record = download_artwork({
                "rights_status": "reusable",
                "high_resolution": True,
                "image_url": "https://upload.wikimedia.org/example.jpg",
                "title": "Example artwork",
                "creator": "Painter",
            }, destination, get=lambda *args, **kwargs: response)
            self.assertEqual(destination.read_bytes(), b"image-data")
            self.assertTrue(response.closed)
            self.assertTrue(Path(str(destination) + ".artwork.json").exists())
            self.assertEqual(record["local_path"], destination.as_posix())

    def test_download_rejects_unclear_rights_or_non_commons_urls(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            destination = Path(directory) / "artwork.jpg"
            with self.assertRaisesRegex(ValueError, "not confirmed"):
                download_artwork({"rights_status": "review-required"}, destination)
            with self.assertRaisesRegex(ValueError, "Wikimedia Commons"):
                download_artwork({
                    "rights_status": "reusable",
                    "high_resolution": True,
                    "image_url": "https://example.com/image.jpg",
                }, destination)

    def test_download_rejects_oversized_files_and_removes_partial_output(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            destination = Path(directory) / "artwork.jpg"
            response = FakeImageResponse([b"1234", b"5678"])
            with self.assertRaisesRegex(ValueError, "download limit"):
                download_artwork({
                    "rights_status": "reusable",
                    "high_resolution": True,
                    "image_url": "https://upload.wikimedia.org/example.jpg",
                }, destination, max_bytes=5, get=lambda *args, **kwargs: response)
            self.assertFalse(destination.exists())
            self.assertFalse(Path(str(destination) + ".part").exists())
            self.assertTrue(response.closed)

    def test_saved_result_set_can_be_selected_without_searching_again(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            search_file = Path(directory) / "search.json"
            results = {
                "collection": "Wikimedia Commons",
                "query": "geometry art",
                "results": [{"title": "Art.jpg", "rights_status": "reusable"}],
            }
            output = io.StringIO()
            with patch("mathbook.artwork_search.search_artworks", return_value=results):
                with contextlib.redirect_stdout(output):
                    self.assertEqual(main([
                        "--query", "geometry art", "--save-results", str(search_file), "--json",
                    ]), 0)
            with patch("mathbook.artwork_search.search_artworks", side_effect=AssertionError("search repeated")), patch(
                "mathbook.artwork_search.download_artwork", return_value={"local_path": "images/artwork/art.jpg"}
            ) as downloader:
                with contextlib.redirect_stdout(io.StringIO()):
                    self.assertEqual(main([
                        "--results-file", str(search_file), "--download-result", "1",
                        "--output", "images/artwork/art.jpg", "--json",
                    ]), 0)
            self.assertEqual(downloader.call_args.args[0]["title"], "Art.jpg")


if __name__ == "__main__":
    unittest.main()
