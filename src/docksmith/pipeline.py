"""The heart of DockSmith: write, check, repair, and repeat until it works or we run out of attempts."""

from __future__ import annotations

import difflib
import re
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from pydantic import ValidationError

from . import docker_runner, prompts
from .docker_runner import BuildResult, RunResult
from .knowledge import look_up
from .linter import KNOWN, Issue, auto_fix, check
from .llm import LocalModel, Reply
from .scanner import ProjectFacts, dockerignore, scan

DEFAULT_MODEL = "qwen3.5:2b"


@dataclass
class Attempt:
    """One Dockerfile and everything we found out about it."""

    number: int
    dockerfile: str             # after the certain fixes
    written: str = ""           # exactly what the model wrote
    auto_fixed: list[str] = field(default_factory=list)  # mistakes that our rules corrected
    issues: list[Issue] = field(default_factory=list)
    build: BuildResult | None = None
    run: RunResult | None = None
    cause: str = ""     # the model's own words, only for repairs
    fix: str = ""
    model_seconds: float = 0
    tokens_out: int = 0

    @property
    def errors(self) -> list[Issue]:
        return [i for i in self.issues if i.level == "error"]

    @property
    def advice(self) -> list[Issue]:
        return [i for i in self.issues if i.level == "advice"]

    @property
    def works(self) -> bool:
        return bool(self.build and self.build.ok and self.run and self.run.ok)

    @property
    def progress(self) -> int:
        """How far this version came: 0 failed the checks, 1 failed to build, 2 failed to run, 3 works."""
        if self.errors:
            return 0
        if self.build and not self.build.ok:
            return 1
        return 2 if self.run and not self.run.ok else 3

    @property
    def problem(self) -> tuple[str, str] | None:
        """Which step failed and why, in the words we send back to the model."""
        if self.errors:
            return "check", "\n".join(str(i) for i in self.errors)
        if self.build and not self.build.ok:
            return "docker build", self.build.error
        if self.run and not self.run.ok:
            return "docker run", f"{self.run.message}\n{self.run.logs}".strip()
        return None


class Session:
    """The work on one project. The command line, the web page and the benchmark all use this class."""

    def __init__(self, folder: str | Path, model: LocalModel, max_repairs: int = 3, free_memory: bool = True):
        self.facts: ProjectFacts = scan(folder)
        self.model = model
        self.max_repairs = max_repairs
        self.free_memory = free_memory
        self.attempts: list[Attempt] = []
        self.ignore_file = dockerignore(self.facts)
        self.tag = f"docksmith-test:{uuid.uuid4().hex[:8]}"

    @property
    def current(self) -> Attempt:
        return self.attempts[-1]

    @property
    def best(self) -> Attempt:
        """The version to repair next. An edit that made things worse or changed nothing is undone."""
        best = self.attempts[0]
        for attempt in self.attempts[1:]:
            if attempt.progress > best.progress or (
                    attempt.progress == best.progress and attempt.problem != best.problem):
                best = attempt
        return best

    @property
    def can_repair(self) -> bool:
        return self.current.problem is not None and len(self.attempts) <= self.max_repairs

    def analyse(self) -> bool:
        """Ask the model for facts only if our own rules found no way to start the project."""
        facts = self.facts
        if facts.start or facts.is_static_site:
            return False
        reply = self.model.ask(prompts.analyse_messages(facts), schema=prompts.Analysis)
        try:
            guess = prompts.Analysis.model_validate_json(reply.text)
        except ValidationError:
            return False
        source = "guess by the model"
        if facts.stack == "unknown":
            facts.stack = guess.language.lower()
        for name, value in (("image", guess.base_image), ("install", guess.install_command), ("start", guess.start_command),
                            ("port", guess.port)):
            if isinstance(value, str):
                value = value.replace("sudo ", "").strip()
            facts.learn(name, value or None, source)
        if guess.build_command and guess.build_command != facts.install:
            facts.compile = guess.build_command.strip()
        return True

    def write(self, on_token: Callable[[str], None] | None = None) -> Attempt:
        """First attempt. A plain static page has only one right answer, so that one needs no model."""
        if self.facts.stack == "static":
            return self._add("\n".join([f"FROM {self.facts.run_image}", *prompts.last_lines(self.facts)]) + "\n")
        reply = self.model.ask(prompts.write_messages(self.facts), on_token=on_token)
        return self._add(extract_dockerfile(reply.text), reply)

    def repair(self, on_token: Callable[[str], None] | None = None) -> Attempt:
        """Next attempt: the model names the cause and proposes line edits, and we apply them."""
        best = self.best
        assert best.problem, "nothing to repair"
        old = best.dockerfile
        stage, problem = best.problem
        hints = look_up(problem)
        tried = [a.fix for a in self.attempts[best.number:] if a.fix]  # edits that did not help
        # A little more randomness each time, so the model does not repeat an answer that failed.
        temperature = 0.2 * len(self.attempts)
        messages = prompts.repair_messages(self.facts, old, stage, problem, hints, tried)
        schema = prompts.repair_schema(old)
        reply = self.model.ask(messages, schema=schema, temperature=temperature, on_token=on_token)
        try:
            answer = schema.model_validate_json(reply.text)
            new, cause = apply_edits(old, answer.edits), answer.cause
        except ValidationError:
            new, cause = old, ""
        if new != old:
            attempt = self._add(new, reply)
        else:  # plan B: the edits were unusable, so ask for the whole file
            messages = prompts.rewrite_messages(self.facts, old, stage, problem, hints)
            second = self.model.ask(messages, temperature=temperature, on_token=on_token)
            attempt = self._add(extract_dockerfile(second.text), reply, second)
        attempt.cause, attempt.fix = cause, describe_change(old, attempt.dockerfile)
        return attempt

    def test(self, on_step: Callable[[str], None] | None = None) -> Attempt:
        """Build the current Dockerfile and start it. This runs commands the model wrote."""
        attempt = self.current
        if self.free_memory:
            self.model.unload()
        attempt.build = docker_runner.build(self.facts.root, attempt.dockerfile, self.ignore_file, self.tag, on_step=on_step)
        if attempt.build.ok:
            attempt.run = docker_runner.try_run(self.tag, self.facts.port)
        return attempt

    def save(self, overwrite: bool = False) -> list[Path]:
        """Write the files into the project. An existing Dockerfile is kept unless overwrite is set."""
        target = self.facts.root / "Dockerfile"
        if target.exists() and not overwrite:
            target = self.facts.root / "Dockerfile.docksmith"
        target.write_text(self.current.dockerfile, encoding="utf-8", newline="\n")
        written = [target]
        ignore = self.facts.root / ".dockerignore"
        if not ignore.exists():
            ignore.write_text(self.ignore_file, encoding="utf-8", newline="\n")
            written.append(ignore)
        return written

    def clean_up(self) -> None:
        docker_runner.remove_image(self.tag)

    def _add(self, dockerfile: str, *replies: Reply) -> Attempt:
        fixed, done = auto_fix(dockerfile, self.facts)
        attempt = Attempt(len(self.attempts) + 1, fixed, written=dockerfile, auto_fixed=done,
                          model_seconds=sum(r.seconds for r in replies), tokens_out=sum(r.tokens_out for r in replies))
        attempt.issues = check(fixed, self.facts)
        self.attempts.append(attempt)
        return attempt


def apply_edits(dockerfile: str, edits: list) -> str:
    """Apply the model's edits to the Dockerfile."""
    lines = dockerfile.splitlines()
    for edit in edits:
        if edit.target not in lines:
            continue  # an earlier edit already changed this line
        index = lines.index(edit.target)
        new = [ln.strip() for ln in edit.text.strip("` \n").splitlines() if ln.strip()]
        if any(ln.split()[0].upper() not in KNOWN for ln in new[:1]):
            continue  # not a Dockerfile instruction
        is_from = edit.target.upper().startswith("FROM")
        if is_from and edit.action in {"delete", "replace"} and not (new and new[0].upper().startswith("FROM")):
            continue  # a stage without FROM can never work
        if edit.action == "delete":
            del lines[index]
        elif new and edit.action == "replace":
            lines[index:index + 1] = new
        elif new:
            # Nothing may stand before the first FROM, so "before FROM" can only mean "right after it".
            after = edit.action == "insert_after" or is_from
            lines[index + after:index + after] = new
    return "\n".join(lines).strip() + "\n"


def describe_change(old: str, new: str) -> str:
    """The changed lines, in the short form that people know from git."""
    changes = [ln for ln in difflib.ndiff(old.splitlines(), new.splitlines()) if ln[:2] in {"- ", "+ "} and ln[2:].strip()]
    return "\n".join(changes)


def extract_dockerfile(text: str) -> str:
    """Models like to talk. Keep only the Dockerfile."""
    blocks = re.findall(r"```[\w-]*\n(.*?)(?:```|\Z)", text, re.S)
    text = next((b for b in blocks if re.search(r"^\s*FROM\s", b, re.M | re.I)), text)
    lines = text.replace("\r\n", "\n").strip().splitlines()
    start = next((i for i, ln in enumerate(lines) if re.match(r"\s*(FROM\b|ARG\b|#)", ln, re.I)), 0)
    return "\n".join(ln.rstrip() for ln in lines[start:] if ln.strip()).strip() + "\n"


def run(session: Session, may_build: Callable[[Attempt], bool], report: Callable[[str, Attempt | None], None],
        on_token: Callable[[str], None] | None = None, on_step: Callable[[str], None] | None = None) -> Attempt:
    """The whole loop. `may_build` is asked before any AI-written command runs."""
    report("analyse", None)
    session.analyse()
    report("write", None)
    session.write(on_token)
    while True:
        attempt = session.current
        report("checked", attempt)
        if not attempt.errors:
            if not may_build(attempt):
                return attempt
            report("build", attempt)
            session.test(on_step)
            report("tested", attempt)
        if attempt.works or not session.can_repair:
            return attempt
        report("repair", attempt)
        session.repair(on_token)
