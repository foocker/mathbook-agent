# PaddleOCR-VL structured PDF -> Markdown + images ingestion tool.
#
# Turns a PDF (local path or URL) into ONE merged Markdown file plus an images/
# directory, matching the layout used under domains/<domain>/resources/<source>/:
#
#   <out>/<doc-name>/
#     <doc-name>.md      all pages merged in order (page separators as comments)
#     images/            structured figures extracted from the document
#
# This is a GENERIC ingestion capability (stage-0 front-end). It does not assume
# any domain: output defaults to a neutral ./output/ and you move the result into
# a domain's resources/ yourself. Note: .tex is a separate, user-provided input —
# this tool only produces md + images.
#
# Setup:
#   pip install requests
#   export PADDLEOCR_TOKEN=<your token>        # never hard-code the token
#
# Usage:
#   python ppocrvl1.6_api.py <file.pdf | http-url> [--out DIR] [--name NAME] [--debug-images]

import argparse
import json
import os
import sys
import time

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

JOB_URL = "https://paddleocr.aistudio-app.com/api/v2/ocr/jobs"
MODEL = "PaddleOCR-VL-1.6"


def build_session():
    retry = Retry(
        total=5,
        connect=5,
        read=5,
        status=5,
        backoff_factor=1,
        status_forcelist=(429, 500, 502, 503, 504),
        allowed_methods=frozenset({"GET"}),
    )
    session = requests.Session()
    adapter = HTTPAdapter(max_retries=retry)
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    return session


SESSION = build_session()


def parse_args():
    p = argparse.ArgumentParser(description="PaddleOCR-VL PDF -> merged Markdown + images")
    p.add_argument("file", help="Local PDF path or http(s) URL to process")
    p.add_argument("--out", default="output", help="Output root directory (default: ./output)")
    p.add_argument("--name", default=None,
                   help="Document folder + md name (default: input file stem)")
    p.add_argument("--debug-images", action="store_true",
                   help="Also save layout-detection overlay images (outputImages). Off by default.")
    p.add_argument("--token", default=os.environ.get("PADDLEOCR_TOKEN"),
                   help="API token. Prefer the PADDLEOCR_TOKEN env var over passing it here.")
    return p.parse_args()


def submit_job(file_path, token):
    headers = {"Authorization": f"bearer {token}"}
    optional_payload = {
        "useDocOrientationClassify": False,
        "useDocUnwarping": False,
        "useChartRecognition": False,
    }

    if file_path.startswith("http"):
        headers["Content-Type"] = "application/json"
        payload = {"fileUrl": file_path, "model": MODEL, "optionalPayload": optional_payload}
        resp = SESSION.post(JOB_URL, json=payload, headers=headers, timeout=(30, 300))
    else:
        if not os.path.exists(file_path):
            sys.exit(f"Error: File not found at {file_path}")
        data = {"model": MODEL, "optionalPayload": json.dumps(optional_payload)}
        with open(file_path, "rb") as f:
            resp = SESSION.post(JOB_URL, headers=headers, data=data, files={"file": f}, timeout=(30, 900))

    print(f"Response status: {resp.status_code}")
    if resp.status_code != 200:
        sys.exit(f"Submit failed: {resp.text}")
    job_id = resp.json()["data"]["jobId"]
    print(f"Job submitted. job id: {job_id}")
    return job_id, headers


def poll_until_done(job_id, headers):
    print("Polling for results...")
    while True:
        resp = SESSION.get(f"{JOB_URL}/{job_id}", headers=headers, timeout=(30, 120))
        resp.raise_for_status()
        data = resp.json()["data"]
        state = data["state"]
        if state == "pending":
            print("  job pending")
        elif state == "running":
            prog = data.get("extractProgress", {})
            total = prog.get("totalPages", "?")
            done = prog.get("extractedPages", "?")
            print(f"  running: {done}/{total} pages")
        elif state == "done":
            prog = data["extractProgress"]
            print(f"  done: {prog['extractedPages']} pages "
                  f"({prog.get('startTime')} -> {prog.get('endTime')})")
            return data["resultUrl"]["jsonUrl"]
        elif state == "failed":
            sys.exit(f"Job failed: {data.get('errorMsg')}")
        time.sleep(5)


def download_image(url, dest):
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    try:
        resp = SESSION.get(url, timeout=(30, 180))
    except requests.RequestException as exc:
        print(f"  WARN: image download failed after retries: {exc}")
        return False
    if resp.status_code != 200:
        print(f"  WARN: image download failed ({resp.status_code}): {url}")
        return False
    with open(dest, "wb") as f:
        f.write(resp.content)
    return True


def main():
    args = parse_args()
    if not args.token:
        sys.exit("Error: no API token. Set PADDLEOCR_TOKEN env var or pass --token.")

    file_path = args.file
    doc_name = args.name or os.path.splitext(os.path.basename(file_path))[0]
    doc_dir = os.path.join(args.out, doc_name)
    os.makedirs(doc_dir, exist_ok=True)

    print(f"Processing: {file_path}")
    job_id, headers = submit_job(file_path, args.token)
    jsonl_url = poll_until_done(job_id, headers)

    try:
        jsonl_resp = SESSION.get(jsonl_url, timeout=(30, 900))
    except requests.RequestException as exc:
        sys.exit(
            "Result download failed after retries. Check direct HTTPS access "
            f"to the PaddleOCR storage host or disable the conflicting proxy: {exc}"
        )
    jsonl_resp.raise_for_status()
    lines = [ln for ln in jsonl_resp.text.strip().split("\n") if ln.strip()]

    # Merge all pages, in jsonl order (= page order), into one Markdown file.
    merged_parts = []
    page_num = 0
    img_count = 0
    for line in lines:
        result = json.loads(line)["result"]
        for res in result["layoutParsingResults"]:
            md_text = res["markdown"]["text"]
            merged_parts.append(f"<!-- page {page_num + 1} -->\n\n{md_text}")

            # Structured figures: keep the API's native relative paths (images/...)
            # so the merged md's image references resolve inside doc_dir.
            for img_rel_path, img_url in res["markdown"]["images"].items():
                if download_image(img_url, os.path.join(doc_dir, img_rel_path)):
                    img_count += 1

            # Layout-detection overlays: debugging only, off by default.
            if args.debug_images:
                debug_dir = os.path.join(doc_dir, "_debug")
                for img_name, img_url in res.get("outputImages", {}).items():
                    download_image(img_url, os.path.join(debug_dir, f"{img_name}_{page_num}.jpg"))

            page_num += 1

    md_path = os.path.join(doc_dir, f"{doc_name}.md")
    with open(md_path, "w", encoding="utf-8") as f:
        f.write("\n\n".join(merged_parts) + "\n")

    print(f"\nDone. {page_num} pages merged, {img_count} figures saved.")
    print(f"  Markdown: {md_path}")
    print(f"  Images:   {os.path.join(doc_dir, 'images')}/")
    print(f"\nNext: review, then move {doc_dir}/ into a domain's resources/.")


if __name__ == "__main__":
    main()
