"""Sandboxed verification engine (Docker isolation with hardened subprocess fallback)."""

import io
import json
import os
import posixpath
import shutil
import subprocess
import sys
import tarfile
import tempfile
import uuid
from typing import Any, Dict, List, Optional

from fastapi import HTTPException

from app.config import (
    MAX_FILES_PER_REQUEST,
    MAX_TOTAL_PAYLOAD_BYTES,
    get_sandbox_image,
    get_verify_mode,
    get_verify_timeout_seconds,
)

# Executed inside the isolated Docker container; extracts tarred workspace from stdin.
_CONTAINER_BOOTSTRAP = r"""
import io, json, os, subprocess, sys, tarfile

cfg = json.loads(sys.argv[1])
tar_bytes = sys.stdin.buffer.read()
os.makedirs("/workspace", exist_ok=True)
with tarfile.open(fileobj=io.BytesIO(tar_bytes), mode="r:*") as tf:
    tf.extractall("/workspace", filter="data")

os.chdir("/workspace")
env = {"PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"), "HOME": "/tmp", "PYTHONDONTWRITEBYTECODE": "1"}

outputs = []
exit_code = 0

if cfg.get("entrypoint"):
    p = subprocess.run([sys.executable, cfg["entrypoint"]], env=env, capture_output=True, text=True)
    outputs.append((p.stdout + p.stderr)[-2048:])
    if p.returncode != 0:
        exit_code = p.returncode

if cfg.get("run_unittest") and exit_code == 0:
    p = subprocess.run([sys.executable, "-m", "unittest", "discover", "-s", "/workspace"], env=env, capture_output=True, text=True)
    outputs.append((p.stdout + p.stderr)[-2048:])
    if p.returncode != 0:
        exit_code = p.returncode

combined = "\n".join(o for o in outputs if o).strip()[-1200:]
if combined:
    sys.stdout.write(combined)
sys.exit(exit_code)
"""


def validate_and_normalize_files(files: Dict[str, str]) -> Dict[str, str]:
    if len(files) > MAX_FILES_PER_REQUEST:
        raise HTTPException(
            status_code=400,
            detail={"error": "too_many_files", "max_files": MAX_FILES_PER_REQUEST},
        )

    total_bytes = 0
    normalized: Dict[str, str] = {}
    for raw_name, content in files.items():
        if not raw_name or "\x00" in raw_name or "\\" in raw_name or raw_name.startswith("/") or ":" in raw_name.split("/")[0]:
            raise HTTPException(status_code=400, detail={"error": "invalid_file_path", "file": raw_name})

        norm = posixpath.normpath(raw_name)
        if norm in ("", ".") or norm.startswith("..") or "/../" in f"/{norm}/":
            raise HTTPException(status_code=400, detail={"error": "invalid_file_path", "file": raw_name})

        total_bytes += len(content.encode("utf-8"))
        if total_bytes > MAX_TOTAL_PAYLOAD_BYTES:
            raise HTTPException(
                status_code=413,
                detail={"error": "payload_too_large", "max_bytes": MAX_TOTAL_PAYLOAD_BYTES},
            )
        normalized[norm] = content
    return normalized


def build_tar_bytes(files: Dict[str, str]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tf:
        for rel_path, content in files.items():
            data = content.encode("utf-8")
            info = tarfile.TarInfo(name=rel_path)
            info.size = len(data)
            info.mode = 0o644
            tf.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def build_docker_command(container_name: str, image: str, cfg: Dict[str, Any]) -> List[str]:
    return [
        "docker",
        "run",
        "-i",
        "--rm",
        "--name",
        container_name,
        "--network",
        "none",
        "--memory",
        "128m",
        "--memory-swap",
        "128m",
        "--cpus",
        "0.5",
        "--pids-limit",
        "64",
        "--ulimit",
        "nofile=64:64",
        "--read-only",
        "--tmpfs",
        "/workspace:rw,nosuid,size=32m",
        "--tmpfs",
        "/tmp:rw,noexec,nosuid,size=16m",
        "--cap-drop",
        "ALL",
        "--security-opt",
        "no-new-privileges",
        "--user",
        "65534:65534",
        "-e",
        "PYTHONDONTWRITEBYTECODE=1",
        "-e",
        "HOME=/tmp",
        image,
        "python3",
        "-c",
        _CONTAINER_BOOTSTRAP,
        json.dumps(cfg),
    ]


def is_docker_available() -> bool:
    if not shutil.which("docker"):
        return False
    try:
        proc = subprocess.run(
            ["docker", "info", "--format", "{{.ServerVersion}}"],
            capture_output=True,
            text=True,
            timeout=3,
        )
        return proc.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def resolve_effective_verify_mode() -> str:
    mode = get_verify_mode()
    if mode == "docker":
        return "docker"
    if mode == "subprocess":
        return "subprocess"
    return "docker" if is_docker_available() else "subprocess"


def _run_in_docker(
    files: Dict[str, str],
    entrypoint: Optional[str],
    run_unittest: bool,
    timeout_seconds: int,
) -> Dict[str, Any]:
    if not shutil.which("docker"):
        raise HTTPException(
            status_code=503,
            detail={"error": "docker_sandbox_unavailable", "message": "Docker CLI is not installed."},
        )

    container_name = f"veristate_verify_{uuid.uuid4().hex[:12]}"
    cmd = build_docker_command(
        container_name=container_name,
        image=get_sandbox_image(),
        cfg={"entrypoint": entrypoint, "run_unittest": run_unittest},
    )
    tar_payload = build_tar_bytes(files)

    try:
        proc = subprocess.run(
            cmd,
            input=tar_payload,
            capture_output=True,
            timeout=timeout_seconds,
        )
    except subprocess.TimeoutExpired:
        subprocess.run(["docker", "rm", "-f", container_name], capture_output=True)
        return {
            "sandbox": "docker",
            "exit_code": 124,
            "timed_out": True,
            "compact_output": f"Execution timed out after {timeout_seconds}s in isolated container.",
        }

    stdout = proc.stdout.decode("utf-8", errors="replace")
    stderr = proc.stderr.decode("utf-8", errors="replace")
    return {
        "sandbox": "docker",
        "exit_code": proc.returncode,
        "timed_out": False,
        "compact_output": (stdout + stderr)[-600:].strip(),
    }


def _run_in_subprocess(
    files: Dict[str, str],
    entrypoint: Optional[str],
    run_unittest: bool,
    timeout_seconds: int,
) -> Dict[str, Any]:
    with tempfile.TemporaryDirectory() as tmpdir:
        real_tmp = os.path.realpath(tmpdir)
        for rel_path, content in files.items():
            full_path = os.path.realpath(os.path.join(real_tmp, *rel_path.split("/")))
            if os.path.commonpath([real_tmp, full_path]) != real_tmp:
                raise HTTPException(status_code=400, detail={"error": "invalid_file_path", "file": rel_path})
            os.makedirs(os.path.dirname(full_path), exist_ok=True)
            with open(full_path, "w", encoding="utf-8") as f:
                f.write(content)

        # Strip host/secret environment variables before executing untrusted code.
        safe_env = {
            "PATH": os.environ.get("PATH", ""),
            "HOME": real_tmp,
            "TMPDIR": real_tmp,
            "TEMP": real_tmp,
            "TMP": real_tmp,
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        if "SYSTEMROOT" in os.environ:
            safe_env["SYSTEMROOT"] = os.environ["SYSTEMROOT"]

        outputs: List[str] = []
        exit_code = 0
        timed_out = False

        try:
            if entrypoint:
                ep_path = os.path.realpath(os.path.join(real_tmp, *entrypoint.split("/")))
                proc = subprocess.run(
                    [sys.executable, ep_path],
                    cwd=real_tmp,
                    env=safe_env,
                    capture_output=True,
                    text=True,
                    timeout=timeout_seconds,
                )
                outputs.append(proc.stdout + proc.stderr)
                exit_code = proc.returncode

            if run_unittest and exit_code == 0:
                proc = subprocess.run(
                    [sys.executable, "-m", "unittest", "discover", "-s", real_tmp],
                    cwd=real_tmp,
                    env=safe_env,
                    capture_output=True,
                    text=True,
                    timeout=timeout_seconds,
                )
                outputs.append(proc.stdout + proc.stderr)
                exit_code = proc.returncode
        except subprocess.TimeoutExpired:
            timed_out = True
            exit_code = 124
            outputs.append(f"Execution timed out after {timeout_seconds}s.")

    return {
        "sandbox": "subprocess",
        "exit_code": exit_code,
        "timed_out": timed_out,
        "compact_output": "\n".join(o for o in outputs if o)[-600:].strip(),
    }


def verify_files(
    language: str,
    files: Dict[str, str],
    entrypoint: Optional[str] = None,
    run_unittest: bool = False,
) -> Dict[str, Any]:
    normalized = validate_and_normalize_files(files)
    errors: List[Dict[str, str]] = []

    if language == "json":
        for fname, content in normalized.items():
            try:
                json.loads(content)
            except json.JSONDecodeError as exc:
                errors.append({"file": fname, "error": f"Line {exc.lineno}: {exc.msg}"})
        return {
            "passed": len(errors) == 0,
            "error_count": len(errors),
            "errors": errors[:10],
            "test_summary": None,
        }

    # Python syntax checking
    for fname, content in normalized.items():
        if fname.endswith(".py") or "." not in posixpath.basename(fname) or fname == entrypoint:
            try:
                compile(content, fname, "exec")
            except SyntaxError as exc:
                errors.append({"file": fname, "error": f"SyntaxError line {exc.lineno}: {exc.msg}"})

    if entrypoint and entrypoint not in normalized:
        errors.append({"file": entrypoint, "error": "Entrypoint file not found in submitted files."})

    test_summary = None
    if (run_unittest or entrypoint) and not errors:
        mode = resolve_effective_verify_mode()
        timeout_seconds = get_verify_timeout_seconds()
        if mode == "docker":
            test_summary = _run_in_docker(normalized, entrypoint, run_unittest, timeout_seconds)
        else:
            test_summary = _run_in_subprocess(normalized, entrypoint, run_unittest, timeout_seconds)

        if test_summary["exit_code"] != 0:
            errors.append({"file": entrypoint or "unittest", "error": test_summary["compact_output"]})

    return {
        "passed": len(errors) == 0,
        "error_count": len(errors),
        "errors": errors[:10],
        "test_summary": test_summary,
    }
