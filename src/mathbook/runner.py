from __future__ import annotations

import json
import os
import re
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
    with destination.open("w", encoding="utf-8", newline="") as handle:
        for line in iter(stream.readline, ""):
            handle.write(line)
            handle.flush()
            if _is_bulk_asset_line(line):
                suppressed += 1
                continue
            if suppressed:
                print(f"[{label}] ... suppressed {suppressed} bulk OCR image path(s); full list is in {destination}", flush=True)
                suppressed = 0
            print(f"[{label}] {line}", end="", file=sys.stdout, flush=True)
        if suppressed:
            print(f"[{label}] ... suppressed {suppressed} bulk OCR image path(s); full list is in {destination}", flush=True)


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
    })
    status_path.write_text(json.dumps({
        "status": "running", "command": command, "stage": stage,
        "started_at": datetime.now().isoformat(),
    }, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    started = time.monotonic()
    print(f"[mathbook] run {run_dir.name} started: {stage}", flush=True)
    print("[mathbook] press Ctrl+C to cancel this agent run.", flush=True)
    creationflags = subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0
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
    running_payload = json.loads(status_path.read_text(encoding="utf-8"))
    running_payload["pid"] = process.pid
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
    try:
        process.stdin.write(prompt)
        process.stdin.close()
        returncode = process.wait(timeout=config.agent.timeout_seconds if config.agent.timeout_seconds > 0 else None)
    except subprocess.TimeoutExpired:
        _terminate_process(process)
        returncode = -1
        final_status = "timeout"
    except KeyboardInterrupt:
        _terminate_process(process)
        returncode = -2
        final_status = "cancelled"
    finally:
        stdout_thread.join(timeout=3)
        stderr_thread.join(timeout=3)
        process.stdout.close()
        process.stderr.close()
    status_path.write_text(json.dumps({
        "status": final_status if returncode == 0 else "failed" if final_status == "completed" else final_status,
        "command": command,
        "stage": stage,
        "returncode": returncode,
        "finished_at": datetime.now().isoformat(),
    }, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    elapsed = time.monotonic() - started
    print(f"[mathbook] run {run_dir.name} finished: {final_status}, elapsed={elapsed:.1f}s", flush=True)
    if final_status == "timeout":
        raise TimeoutError(f"Agent timed out after {config.agent.timeout_seconds}s: {command}")
    if final_status == "cancelled":
        print("[mathbook] agent cancelled; returning control to the terminal.", flush=True)
        raise KeyboardInterrupt
    if returncode != 0:
        print(f"[agent-error] command exited with status {returncode}; details: {stderr_path}", flush=True)
        raise subprocess.CalledProcessError(returncode, command)
    return run_dir
