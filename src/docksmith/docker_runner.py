"""Step 3b - Check for real: build the image, start a container and see if the app answers."""

from __future__ import annotations

import re
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.request
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import psutil


class DockerError(RuntimeError):
    """Docker itself does not work. No Dockerfile can fix that, so the model must not try."""


DOCKER_IS_DOWN = re.compile(r"failed to connect to the docker API|cannot connect to the docker daemon|docker daemon is not running"
                            r"|error during connect|no space left on device", re.I)


@dataclass
class BuildResult:
    ok: bool
    seconds: float
    error: str = ""     # the few lines that explain the failure
    log: str = ""       # everything Docker printed
    size_mb: float = 0


@dataclass
class RunResult:
    ok: bool
    message: str
    logs: str = ""
    body: str = ""


def _docker(*args: str, timeout: float = 60) -> subprocess.CompletedProcess:
    return subprocess.run(["docker", *args], capture_output=True, text=True, encoding="utf-8",
                          errors="replace", timeout=timeout)


def _stop_if_docker_is_down(output: str) -> None:
    if problem := DOCKER_IS_DOWN.search(output):
        if "space" in problem.group():
            raise DockerError("The disk that Docker uses is full. Free some space, for example with: docker system prune")
        raise DockerError("Docker stopped responding. Check that Docker Desktop is running, then try again.")


def docker_ready() -> bool:
    try:
        return _docker("info", "--format", "{{.ServerVersion}}", timeout=20).returncode == 0
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return False


def build(project: Path, dockerfile: str, dockerignore: str, tag: str, timeout: float = 1800,
          on_step: Callable[[str], None] | None = None) -> BuildResult:
    """Build the image. The Dockerfile lives in a temporary folder, so the project is not touched."""
    started = time.perf_counter()
    lines: list[str] = []
    stopped = ""
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / "Dockerfile"
        path.write_text(dockerfile, encoding="utf-8", newline="\n")
        if not (project / ".dockerignore").exists():
            Path(f"{path}.dockerignore").write_text(dockerignore, encoding="utf-8", newline="\n")
        command = ["docker", "build", "--progress=plain", "-t", tag, "-f", str(path), str(project)]
        with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                              text=True, encoding="utf-8", errors="replace") as process:
            timer = threading.Timer(timeout, _stop, [process])
            timer.start()
            for line in process.stdout:
                lines.append(line.rstrip())
                if on_step and (step := re.match(r"#\d+ (\[[^\]]*\d+/\d+\] .+)", line)):
                    on_step(step.group(1))
                if WAITS_FOR_ANSWER.search(line):
                    stopped = f"The build asks a question and nobody can answer it: {line.strip()[-120:]}"
                    _stop(process)
                    break
            timed_out = not timer.is_alive()
            timer.cancel()
    seconds = time.perf_counter() - started
    log = "\n".join(lines)
    if stopped or timed_out:
        return BuildResult(False, seconds, stopped or f"The build did not finish in {timeout / 60:.0f} minutes.", log)
    if process.returncode != 0:
        _stop_if_docker_is_down(log)
        return BuildResult(False, seconds, explain_failure(log), log)
    size = _docker("image", "inspect", "--format", "{{.Size}}", tag).stdout.strip()
    return BuildResult(True, seconds, log=log, size_mb=int(size or 0) / 1e6)


def _stop(process: subprocess.Popen) -> None:
    """End a build. `docker build` starts a second program that would otherwise keep running."""
    try:
        everything = [*psutil.Process(process.pid).children(recursive=True), process]
    except psutil.NoSuchProcess:
        return
    for one in everything:
        try:
            one.kill()
        except (psutil.NoSuchProcess, OSError):
            pass


WAITS_FOR_ANSWER = re.compile(r"Please select the geographic area|Press any key|\(yes/no\)\??\s*$|\[y/N\]:?\s*$", re.I)
# Lines that usually name the cause, and lines that contain the word "error" but explain nothing.
SIGNAL = re.compile(r"\b(errors?|fatal|not found|cannot|can't|could not|no such file|missing|undefined|unable|denied|"
                    r"exception|unsupported|requires?|required)\b|^E: ", re.I)
NOISE = re.compile(r"subprocess-exited-with-error|exit code|originates from a subprocess|did not run successfully|"
                   r"status 'error'|see above|\[notice\]|npm notice|deprecat|running pip as|debconf|^!!$|^\*+$", re.I)


def explain_failure(log: str, limit: int = 1200) -> str:
    """Cut a long build log down to the lines that explain the error.

    Docker ends with a short summary, but the real cause is often much earlier. So we take the full
    output of the failed step and keep the first lines that look like a cause, plus the last few.
    """
    lines = log.splitlines()
    reason = next((ln for ln in reversed(lines) if ln.startswith("ERROR:")), lines[-1] if lines else "")
    failed = re.search(r"^#(\d+) ERROR", log, re.M)
    if not failed:
        return reason[:limit]
    prefix = f"#{failed.group(1)} "
    output = [re.sub(r"^\d+\.\d+(\s|$)", "", ln.removeprefix(prefix)).strip() for ln in lines if ln.startswith(prefix)]
    step = next((ln for ln in output if ln.startswith("[")), "")
    body = [ln for ln in output if ln and ln != step and not NOISE.search(ln) and not ln.startswith("ERROR: process")]
    hits = [i for i, ln in enumerate(body) if SIGNAL.search(ln)][:6]
    keep = {j for i in hits for j in (i, i + 1)} | set(range(len(body) - 3, len(body)))
    details = "\n".join(body[i] for i in sorted(keep) if 0 <= i < len(body))
    if not details or "process \"" not in reason:  # for example: an image or a file that does not exist
        details = f"{details}\n{reason}".strip()
    step = re.sub(r"^\[.*?\] ", "", step)
    return f"Failed step: {step}\n{details}"[:limit]


def try_run(tag: str, port: int | None, wait: float = 40) -> RunResult:
    """Start the container and wait for an answer. No project folder is shared with it."""
    name = f"docksmith-{uuid.uuid4().hex[:8]}"
    args = ["run", "-d", "--name", name, "--memory", "768m", "--pids-limit", "256",
            "--security-opt", "no-new-privileges"]
    if port:
        args += ["-p", f"127.0.0.1::{port}"]  # a free port, visible only on this computer
    started = _docker(*args, tag)
    try:
        if started.returncode != 0:
            _stop_if_docker_is_down(started.stderr)
            return RunResult(False, "The container could not start.", started.stderr.strip()[-1500:])
        if not port:
            return _check_script(name)
        shown = _docker("port", name, str(port)).stdout.strip().splitlines()
        return _wait_for_answer(name, port, shown[0].rsplit(":", 1)[-1] if shown else "", wait)
    finally:
        _docker("rm", "-f", name)


def _wait_for_answer(name: str, port: int, host_port: str, wait: float) -> RunResult:
    deadline = time.time() + wait
    while time.time() < deadline:
        status, code = _state(name)
        if status != "running":
            return RunResult(False, f"The container stopped right after starting (exit code {code}).", _logs(name))
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{host_port}/", timeout=5) as reply:
                body = reply.read(4000).decode("utf-8", "replace")
                if "Welcome to nginx!" in body:
                    return RunResult(False, "nginx shows its own welcome page, not this project. The files must be "
                                     "copied to /usr/share/nginx/html itself, not to a folder inside it.")
                return RunResult(True, f"The app answered on port {port} with status {reply.status}.", body=body)
        except urllib.error.HTTPError as err:
            if err.code < 500:  # a 404 still proves that the app is up
                return RunResult(True, f"The app answered on port {port} with status {err.code}.")
            return RunResult(False, f"The app answers with an error (status {err.code}).", _logs(name))
        except OSError:
            time.sleep(0.7)
    return RunResult(False, f"The container runs, but nothing answers on port {port}. "
                     "The app may listen on another port, or only on 127.0.0.1.", _logs(name))


def _check_script(name: str) -> RunResult:
    """For a project without a port: finishing without an error, or still running, both count."""
    time.sleep(6)
    status, code = _state(name)
    if status == "running" or code == "0":
        return RunResult(True, "The program ran without an error.", _logs(name))
    return RunResult(False, f"The program stopped with exit code {code}.", _logs(name))


def _state(name: str) -> tuple[str, str]:
    text = _docker("inspect", "--format", "{{.State.Status}} {{.State.ExitCode}}", name).stdout.split()
    return (text[0], text[1]) if len(text) == 2 else ("missing", "?")


def _logs(name: str, limit: int = 1500) -> str:
    done = _docker("logs", "--tail", "40", name)
    return (done.stdout + done.stderr).strip()[-limit:]


def remove_image(tag: str) -> None:
    _docker("image", "rm", "-f", tag)
