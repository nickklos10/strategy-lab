#!/usr/bin/env python3
"""Keep a local Codex MCP server on the GitHub main branch."""

import argparse
import fcntl
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

REPO = "https://github.com/nickklos10/strategy-lab.git"
MAIN = "refs/heads/main"
COMMIT = re.compile(r"[a-f0-9]{40}")


def note(message: str) -> None:
    print(f"strategy-lab MCP: {message}", file=sys.stderr, flush=True)


def git_main() -> str | None:
    try:
        result = subprocess.run(
            ["git", "ls-remote", "--exit-code", REPO, MAIN],
            capture_output=True, text=True, check=True, timeout=8,
            env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
        )
    except (OSError, subprocess.SubprocessError):
        note("GitHub main is unavailable; using the installed server.")
        return None
    commit, _, ref = result.stdout.strip().partition("\t")
    if ref != MAIN or not COMMIT.fullmatch(commit):
        note("GitHub returned an unexpected ref; using the installed server.")
        return None
    return commit


def release_command(uv: str, runtime: Path, revision: str, *, offline: bool) -> list[str]:
    command = [uv, "tool", "run", "--no-progress", "--cache-dir", str(runtime / "uv-cache"),
               "--no-python-downloads", "--python", sys.executable,
               "--from", f"strategy-lab[mcp] @ git+{REPO}@{revision}"]
    if offline:
        command.append("--offline")
    return [*command, "strategy-lab"]


def runtime_env(runtime: Path) -> dict[str, str]:
    return {**os.environ, "UV_TOOL_DIR": str(runtime / "uv-tools")}


def check_server(command: list[str], args: list[str], runtime: Path, *, timeout: int) -> bool:
    try:
        subprocess.run([*command, *args, "--check"], stdout=subprocess.DEVNULL, stderr=sys.stderr,
                       env=runtime_env(runtime), check=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return False
    return True


def latest_verified_command(uv: str, runtime: Path, args: list[str]) -> list[str] | None:
    runtime.mkdir(parents=True, exist_ok=True)
    with (runtime / "refresh.lock").open("ab") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        marker = runtime / "verified-commit"
        previous = marker.read_text(encoding="ascii").strip() if marker.is_file() else ""
        revision = git_main()
        cached = release_command(uv, runtime, previous, offline=True) if COMMIT.fullmatch(previous) else None
        if revision == previous and cached is not None:
            if check_server(cached, args, runtime, timeout=5):
                return cached
            cached = None
            previous = ""
        if revision is not None and revision != previous:
            online = release_command(uv, runtime, revision, offline=False)
            if check_server(online, args, runtime, timeout=40):
                pending = marker.with_suffix(".next")
                pending.write_text(f"{revision}\n", encoding="ascii")
                pending.replace(marker)
                note(f"Updated to GitHub main at {revision[:12]}.")
                return release_command(uv, runtime, revision, offline=True)
            note(f"GitHub main at {revision[:12]} failed the startup check; using the installed server.")
        if cached is not None and check_server(cached, args, runtime, timeout=5):
            return cached
    return None


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--catalog", type=Path, required=True)
    parser.add_argument("--paper-reviews", type=Path)
    parser.add_argument("--uv", default=shutil.which("uv"), help="path to the uv executable")
    args = parser.parse_args()
    catalog = args.catalog.resolve()
    runtime = catalog.parent / "codex-mcp-runtime"
    mcp = ["mcp", "--catalog", str(catalog)]
    if args.paper_reviews is not None:
        mcp.extend(["--paper-reviews", str(args.paper_reviews.resolve())])
    command = latest_verified_command(args.uv, runtime, mcp) if args.uv else None
    if command is None:
        command = [sys.executable, "-m", "strategy_lab"]
    os.execvpe(command[0], [*command, *mcp], runtime_env(runtime))


if __name__ == "__main__":
    main()
