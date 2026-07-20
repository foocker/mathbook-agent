from __future__ import annotations

import re
from datetime import date
from pathlib import Path


def gate_status(path: Path, expected_fingerprint: str = "") -> str:
    if not path.exists():
        return "missing"
    text = path.read_text(encoding="utf-8")
    match = re.search(r"^Status:\s*([A-Za-z_-]+)", text, flags=re.IGNORECASE | re.MULTILINE)
    status = match.group(1).lower() if match else "filled"
    aliases = {"pass": "approved", "passed": "approved", "revision": "revise"}
    status = aliases.get(status, status)
    if status == "approved" and expected_fingerprint:
        fp = re.search(r"^Artifact-Fingerprint:\s*([0-9a-f]{64})", text, flags=re.IGNORECASE | re.MULTILINE)
        if not fp or fp.group(1).lower() != expected_fingerprint.lower():
            return "stale"
    return status


def write_gate(path: Path, title: str, kind: str, fingerprint: str = "") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fp_line = f"Artifact-Fingerprint: {fingerprint}\n" if fingerprint else ""
    checks = {
        "source": "- Sources accepted:\n- Missing sources:\n- OCR/repair status:\n",
        "outline": "- Main spine:\n- Reader contract:\n- Chapter sequence:\n- Terminology boundaries:\n",
        "chapter": "- Mathematical correctness:\n- Reader path:\n- Claim traceability:\n- Figure quality:\n- Style consistency:\n- Bridge continuity:\n",
        "biography": "- Source coverage:\n- Attribution and dates:\n- Relevance to the chapter route:\n- Unresolved factual claims:\n",
    }[kind]
    path.write_text(
        f"""# Human Gate: {kind.title()}

Book: {title}
Date: {date.today().isoformat()}
Status: pending
{fp_line}
## Checks

{checks}
## Notes

- Approve with `Status: approved`.
- Request another pass with `Status: revise`.
""",
        encoding="utf-8",
    )


def set_gate_status(path: Path, status: str, notes: str = "", expected_fingerprint: str = "") -> None:
    allowed = {"approved", "revise", "rejected", "pending"}
    status = status.lower()
    if status not in allowed:
        raise ValueError(f"Unsupported gate decision: {status}")
    if not path.exists():
        raise FileNotFoundError(path)
    text = path.read_text(encoding="utf-8")
    if status == "approved" and expected_fingerprint:
        current = re.search(r"^Artifact-Fingerprint:\s*([0-9a-f]{64})", text, flags=re.IGNORECASE | re.MULTILINE)
        if not current:
            text = re.sub(r"^(Status:\s*[^\r\n]+\r?\n)", rf"\1Artifact-Fingerprint: {expected_fingerprint}\n", text, count=1, flags=re.MULTILINE)
        elif current.group(1).lower() != expected_fingerprint.lower():
            text = re.sub(
                r"^Artifact-Fingerprint:\s*[0-9a-f]{64}",
                f"Artifact-Fingerprint: {expected_fingerprint}",
                text,
                count=1,
                flags=re.IGNORECASE | re.MULTILINE,
            )
    if re.search(r"^Status:\s*[^\r\n]+", text, flags=re.IGNORECASE | re.MULTILINE):
        text = re.sub(r"^Status:\s*[^\r\n]+", f"Status: {status}", text, count=1, flags=re.IGNORECASE | re.MULTILINE)
    else:
        text = f"Status: {status}\n" + text
    if notes:
        text = text.rstrip() + f"\n\n## Decision Notes\n\n{notes.strip()}\n"
    path.write_text(text, encoding="utf-8")
