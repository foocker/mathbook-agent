from __future__ import annotations

import json
import hashlib
import os
import re
import signal
import subprocess
import threading
import sys
import time
from datetime import datetime
from pathlib import Path

from .models import ProjectConfig


NO_GIT_RULE = (
    "- This is a generated private book workspace, intentionally not a Git repository. "
    "Do not run Git commands and do not create, modify, or depend on `.git`; validate work "
    "with direct file reads and the MathBook checks instead."
)
DEFAULT_HEARTBEAT_SECONDS = 30.0


def ensure_generated_workspace_contract(root: Path) -> None:
    """Upgrade generated workspaces without introducing repository metadata."""
    git_dir = root / ".git"
    if git_dir.is_dir() and not any(git_dir.iterdir()):
        git_dir.rmdir()
    agents = root / "AGENTS.md"
    if agents.exists():
        text = agents.read_text(encoding="utf-8")
        if NO_GIT_RULE not in text:
            agents.write_text(text.rstrip() + "\n" + NO_GIT_RULE + "\n", encoding="utf-8")


def recover_stale_runs(root: Path, max_age_seconds: int = 3600) -> int:
    """Mark abandoned agent runs so interrupted terminals do not look active forever."""
    run_root = root / ".mathbook" / "runs"
    if not run_root.exists():
        return 0
    now = time.time()
    recovered = 0
    for status_path in run_root.glob("*/status.json"):
        try:
            payload = json.loads(status_path.read_text(encoding="utf-8"))
            if payload.get("status") != "running":
                continue
            started = datetime.fromisoformat(str(payload.get("started_at", ""))).timestamp()
        except (OSError, ValueError, TypeError, json.JSONDecodeError):
            continue
        if now - started < max_age_seconds:
            continue
        payload.update({
            "status": "abandoned",
            "finished_at": datetime.now().isoformat(),
            "recovery": "stale running record exceeded the configured agent window",
        })
        status_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        recovered += 1
    return recovered


def resolve_agent_command(config: ProjectConfig, override: str = "") -> str:
    command = (override or config.agent.command).strip()
    if command == "codex exec -":
        command = "codex exec --sandbox workspace-write -"
    if re.search(r"\bcodex(?:\.cmd)?\s+exec\b", command) and "--skip-git-repo-check" not in command:
        command = re.sub(
            r"(\bcodex(?:\.cmd)?\s+exec\b)",
            r"\1 --skip-git-repo-check",
            command,
            count=1,
        )
    return command


def _is_bulk_asset_line(line: str) -> bool:
    value = line.strip().lower().replace("/", "\\")
    return (
        ("\\sources\\repaired\\" in value or "\\.mathbook\\ocr-staging\\" in value)
        and value.endswith((".jpg", ".jpeg", ".png", ".webp", ".bmp", ".tif", ".tiff"))
    )


def _pump(stream, destination: Path, label: str) -> None:
    suppressed = 0
    repeated_diff_lines = 0
    seen_diff_lines: set[str] = set()
    with destination.open("w", encoding="utf-8", newline="") as handle:
        for line in iter(stream.readline, ""):
            handle.write(line)
            handle.flush()
            if _is_bulk_asset_line(line):
                suppressed += 1
                continue
            stripped = line.rstrip("\r\n")
            diff_line = label == "agent-log" and (
                stripped.startswith(("diff --git ", "index ", "--- ", "+++ ", "@@ ", "+", "-"))
            )
            if diff_line:
                if stripped in seen_diff_lines:
                    repeated_diff_lines += 1
                    continue
                seen_diff_lines.add(stripped)
            if suppressed:
                print(f"[{label}] ... suppressed {suppressed} bulk OCR image path(s); full list is in {destination}", flush=True)
                suppressed = 0
            print(f"[{label}] {line}", end="", file=sys.stdout, flush=True)
        if suppressed:
            print(f"[{label}] ... suppressed {suppressed} bulk OCR image path(s); full list is in {destination}", flush=True)
        if repeated_diff_lines:
            print(
                f"[{label}] ... suppressed {repeated_diff_lines} repeated streamed diff line(s); full output is in {destination}",
                flush=True,
            )


def _terminate_process(process: subprocess.Popen) -> None:
    if process.poll() is not None:
        return
    if os.name == "nt":
        subprocess.run(
            ["taskkill", "/PID", str(process.pid), "/T", "/F"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
    else:
        process.kill()


def _source_integrity_snapshot(config: ProjectConfig) -> dict[str, object]:
    from .kb import canonical_sources

    marker_count = 0
    files: dict[str, str] = {}
    for path, _, _, _ in canonical_sources(config):
        if path.suffix.lower() not in {".md", ".markdown", ".tex"} or not path.exists():
            continue
        try:
            data = path.read_bytes()
            text = data.decode("utf-8")
        except (OSError, UnicodeError):
            continue
        marker_count += sum(max(1, len(value) // 2) for value in re.findall(r"\?{2,}", text))
        marker_count += text.count("\ufffd")
        marker_count += len(re.findall(r"FIXME-OCR", text, flags=re.IGNORECASE))
        try:
            relative = path.resolve().relative_to(config.root.resolve()).as_posix()
        except ValueError:
            relative = path.resolve().as_posix()
        files[relative] = hashlib.sha256(data).hexdigest()
    return {"markers": marker_count, "files": files}


def _changed_snapshot_files(before: dict[str, object], after: dict[str, object]) -> list[str]:
    before_files = before.get("files", {})
    after_files = after.get("files", {})
    if not isinstance(before_files, dict) or not isinstance(after_files, dict):
        return []
    return sorted(path for path in set(before_files) | set(after_files) if before_files.get(path) != after_files.get(path))


def _heartbeat_seconds() -> float:
    try:
        return max(0.1, float(os.environ.get("MATHBOOK_HEARTBEAT_SECONDS", DEFAULT_HEARTBEAT_SECONDS)))
    except ValueError:
        return DEFAULT_HEARTBEAT_SECONDS


def _wait_with_heartbeat(
    process: subprocess.Popen,
    *,
    stage: str,
    config: ProjectConfig,
    status_path: Path,
    started: float,
    initial_source_snapshot: dict[str, object] | None,
) -> int:
    timeout = config.agent.timeout_seconds
    deadline = started + timeout if timeout > 0 else None
    next_heartbeat = started + _heartbeat_seconds()
    while True:
        now = time.monotonic()
        remaining = deadline - now if deadline is not None else None
        if remaining is not None and remaining <= 0:
            raise subprocess.TimeoutExpired(process.args, timeout)
        until_heartbeat = max(0.01, next_heartbeat - now)
        wait_seconds = min(1.0, until_heartbeat, remaining) if remaining is not None else min(1.0, until_heartbeat)
        try:
            return process.wait(timeout=wait_seconds)
        except subprocess.TimeoutExpired:
            now = time.monotonic()
            if now < next_heartbeat:
                continue
            elapsed = now - started
            payload = json.loads(status_path.read_text(encoding="utf-8"))
            payload.update({"elapsed_seconds": round(elapsed, 1), "heartbeat_at": datetime.now().isoformat()})
            message = f"[mathbook] still running: {stage}, elapsed={elapsed:.0f}s"
            if initial_source_snapshot is not None:
                current = _source_integrity_snapshot(config)
                initial_markers = int(initial_source_snapshot.get("markers", 0))
                current_markers = int(current.get("markers", 0))
                changed = _changed_snapshot_files(initial_source_snapshot, current)
                payload.update({
                    "source_markers_initial": initial_markers,
                    "source_markers_current": current_markers,
                    "source_files_changed": changed,
                })
                message += f", unresolved-markers={initial_markers}->{current_markers}, changed-files={len(changed)}"
            status_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            print(message, flush=True)
            next_heartbeat = now + _heartbeat_seconds()


def run_agent(
    config: ProjectConfig,
    prompt: str,
    stage: str,
    command_override: str = "",
    *,
    workdir: Path | None = None,
) -> Path:
    """Run an agent while keeping run metadata in the real project.

    ``workdir`` is used by workflows that deliberately expose a reduced view
    of a generated book (for example the afterword writer).  The project root
    remains the log/output owner, while Codex sees only the scoped workspace.
    """
    ensure_generated_workspace_contract(config.root)
    command = resolve_agent_command(config, command_override)
    if not command:
        raise ValueError("No agent command configured. Set [agent].command in book.toml or pass --agent-command.")
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    run_dir = config.root / ".mathbook" / "runs" / f"{stamp}-{stage}"
    run_dir.mkdir(parents=True, exist_ok=False)
    prompt_path = run_dir / "prompt.md"
    stdout_path = run_dir / "stdout.md"
    stderr_path = run_dir / "stderr.md"
    status_path = run_dir / "status.json"
    runtime_contract = (
        "# Generated Workspace Runtime Contract\n\n"
        f"{NO_GIT_RULE}\n"
        "- The only maintained Git repository is the MathBook agent codebase outside this workspace.\n\n"
    )
    prompt = runtime_contract + prompt
    prompt_path.write_text(prompt, encoding="utf-8")
    env = os.environ.copy()
    execution_root = Path(workdir) if workdir is not None else config.root
    exposed_prompt = prompt_path
    exposed_run_dir = run_dir
    if workdir is not None:
        exposed_prompt = execution_root / ".mathbook-prompt.md"
        exposed_prompt.write_text(prompt, encoding="utf-8")
        exposed_run_dir = execution_root
    env.update({
        "MATHBOOK_REPO": str(execution_root),
        "MATHBOOK_RUN_DIR": str(exposed_run_dir),
        "MATHBOOK_PROMPT": str(exposed_prompt),
        "MATHBOOK_STAGE": stage,
        "MATHBOOK_PYTHON": sys.executable,
    })
    status_path.write_text(json.dumps({
        "status": "starting", "command": command, "stage": stage,
        "started_at": datetime.now().isoformat(),
    }, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    started = time.monotonic()
    initial_source_snapshot = _source_integrity_snapshot(config) if stage == "source_integrity" else None
    print(f"[mathbook] run {run_dir.name} started: {stage}", flush=True)
    print("[mathbook] press Ctrl+C (or Ctrl+Break on Windows) to cancel this agent run.", flush=True)
    creationflags = subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0
    try:
        process = subprocess.Popen(
            command,
            cwd=execution_root,
            shell=True,
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            creationflags=creationflags,
        )
    except KeyboardInterrupt:
        status_path.write_text(json.dumps({
            "status": "cancelled", "command": command, "stage": stage,
            "finished_at": datetime.now().isoformat(),
        }, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        raise
    except Exception as exc:
        status_path.write_text(json.dumps({
            "status": "failed", "command": command, "stage": stage,
            "error": str(exc), "finished_at": datetime.now().isoformat(),
        }, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        raise
    running_payload = json.loads(status_path.read_text(encoding="utf-8"))
    running_payload.update({"status": "running", "pid": process.pid})
    status_path.write_text(json.dumps(running_payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    assert process.stdin and process.stdout and process.stderr
    stdout_thread = threading.Thread(target=_pump, args=(process.stdout, stdout_path, "agent"), daemon=True)
    # Codex writes normal progress, tool calls, and diagnostics to stderr.
    # Treat the stream as agent activity; the return code below determines
    # whether the run actually failed.
    stderr_thread = threading.Thread(target=_pump, args=(process.stderr, stderr_path, "agent-log"), daemon=True)
    stdout_thread.start()
    stderr_thread.start()
    final_status = "completed"
    run_error: Exception | None = None
    previous_sigbreak = None
    if os.name == "nt" and hasattr(signal, "SIGBREAK"):
        previous_sigbreak = signal.getsignal(signal.SIGBREAK)

        def _raise_keyboard_interrupt(_signum, _frame) -> None:
            raise KeyboardInterrupt

        signal.signal(signal.SIGBREAK, _raise_keyboard_interrupt)
    try:
        process.stdin.write(prompt)
        process.stdin.close()
        returncode = _wait_with_heartbeat(
            process,
            stage=stage,
            config=config,
            status_path=status_path,
            started=started,
            initial_source_snapshot=initial_source_snapshot,
        )
    except subprocess.TimeoutExpired:
        _terminate_process(process)
        returncode = -1
        final_status = "timeout"
    except KeyboardInterrupt:
        _terminate_process(process)
        returncode = -2
        final_status = "cancelled"
    except Exception as exc:
        run_error = exc
        _terminate_process(process)
        returncode = process.wait()
        final_status = "failed"
    finally:
        if previous_sigbreak is not None:
            signal.signal(signal.SIGBREAK, previous_sigbreak)
        try:
            process.stdin.close()
        except OSError:
            pass
        stdout_thread.join(timeout=3)
        stderr_thread.join(timeout=3)
        process.stdout.close()
        process.stderr.close()
    final_payload = {
        "status": final_status if returncode == 0 else "failed" if final_status == "completed" else final_status,
        "command": command,
        "stage": stage,
        "returncode": returncode,
        "finished_at": datetime.now().isoformat(),
    }
    if run_error is not None:
        final_payload["error"] = str(run_error)
    final_source_snapshot = _source_integrity_snapshot(config) if initial_source_snapshot is not None else None
    if initial_source_snapshot is not None and final_source_snapshot is not None:
        final_payload.update({
            "source_markers_initial": int(initial_source_snapshot.get("markers", 0)),
            "source_markers_current": int(final_source_snapshot.get("markers", 0)),
            "source_files_changed": _changed_snapshot_files(initial_source_snapshot, final_source_snapshot),
        })
    status_path.write_text(json.dumps(final_payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    elapsed = time.monotonic() - started
    print(f"[mathbook] run {run_dir.name} finished: {final_status}, elapsed={elapsed:.1f}s", flush=True)
    if initial_source_snapshot is not None and final_source_snapshot is not None:
        initial_markers = int(initial_source_snapshot.get("markers", 0))
        current_markers = int(final_source_snapshot.get("markers", 0))
        changed = _changed_snapshot_files(initial_source_snapshot, final_source_snapshot)
        print(
            f"[mathbook] source repair progress: unresolved-markers={initial_markers}->{current_markers}; "
            f"changed-files={', '.join(changed) if changed else 'none'}; partial work is preserved.",
            flush=True,
        )
    if final_status == "timeout":
        raise TimeoutError(f"Agent timed out after {config.agent.timeout_seconds}s: {command}")
    if final_status == "cancelled":
        print("[mathbook] agent cancelled; returning control to the terminal.", flush=True)
        raise KeyboardInterrupt
    if run_error is not None:
        print(f"[agent-error] {run_error}; details: {stderr_path}", flush=True)
        raise run_error
    if returncode != 0:
        print(f"[agent-error] command exited with status {returncode}; details: {stderr_path}", flush=True)
        raise subprocess.CalledProcessError(returncode, command)
    return run_dir
