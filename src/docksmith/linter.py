"""Step 3a - Check the text: compare a Dockerfile with the real project, without running anything.

A general linter only sees the Dockerfile. These rules also see the project, so they catch what language
models get wrong most often: files that do not exist, old versions, and steps in the wrong order.

Some mistakes have one certain fix. Those rules carry the fix with them and `auto_fix` applies it, which
takes no time. The model is only asked about problems that need understanding.
"""

from __future__ import annotations

import json
import re
import shlex
from dataclasses import dataclass
from fnmatch import fnmatch
from pathlib import Path

from .scanner import ProjectFacts, version_tuple

KNOWN = {"FROM", "RUN", "CMD", "LABEL", "MAINTAINER", "EXPOSE", "ENV", "ADD", "COPY", "ENTRYPOINT", "VOLUME",
         "USER", "WORKDIR", "ARG", "ONBUILD", "STOPSIGNAL", "HEALTHCHECK", "SHELL"}
SELF_STARTING = ("nginx", "httpd", "caddy", "php", "tomcat")  # images that already know what to start
RUNTIME_IMAGES = {"python": "python", "node": "node", "go": "golang"}
BUILT_IN_USERS = {"root", "nobody", "daemon", "www-data"}

INSTALLS = re.compile(r"\b(npm (ci|install|i)|yarn install|pnpm install|go mod download|bundle install|composer install)\b"
                      r"|pip install .*-r")
BUILDS = re.compile(r"\b((npm|yarn|pnpm) (run )?build|go build|mvn\b.* package|gradle\b.* build)\b")
ONLY_PRODUCTION = re.compile(r"\s*(--only=prod(uction)?|--omit[= ]dev|--production(=true)?)")
CREATES_USER = re.compile(r"\b(useradd|adduser)\b")
CODE = {".py", ".js", ".mjs", ".cjs", ".ts", ".jsx", ".tsx", ".vue", ".svelte", ".html", ".css", ".go", ".java", ".kt"}
# Only folders at the top: com/example is a common Java package.
NOT_NEEDED = re.compile(r"^(src/test|tests?|e2e|docs?|scripts?|examples?|tools)/|(^|/)\.|\.(test|spec)\.|_test\.go$", re.I)


@dataclass(frozen=True)
class Change:
    """Replace the lines from `start` to `end` with `new`. With end = start - 1 it inserts."""

    start: int
    end: int
    new: tuple[str, ...] = ()


@dataclass
class Issue:
    rule: str
    level: str      # "error" stops the build, "advice" is only shown
    message: str
    line: int = 0
    fix: tuple[Change, ...] = ()

    def __str__(self) -> str:
        return f"Line {self.line}: {self.message}" if self.line else self.message


@dataclass
class Instruction:
    line: int       # first line in the file
    end: int        # last line, if it continues with backslashes
    op: str
    args: str


def parse(text: str) -> list[Instruction]:
    """Split a Dockerfile into instructions, joining lines that end with a backslash."""
    result: list[Instruction] = []
    lines = text.splitlines()
    i = 0
    while i < len(lines):
        start, line = i + 1, lines[i].strip()
        i += 1
        if not line or line.startswith("#"):
            continue
        while line.endswith("\\") and i < len(lines):
            following = lines[i].strip()
            i += 1
            if not following.startswith("#"):
                line = line[:-1].rstrip() + " " + following
        op, _, args = line.partition(" ")
        if marker := re.search(r"<<-?[\"']?(\w+)", args if op.upper() in {"RUN", "COPY"} else ""):
            while i < len(lines) and lines[i].strip() != marker.group(1):  # skip the heredoc body
                i += 1
            i += 1
        result.append(Instruction(start, min(i, len(lines)), op.upper(), args.strip()))
    return result


def check(text: str, facts: ProjectFacts) -> list[Issue]:
    """Run every rule. Errors come first."""
    return sorted(_Checker(text, facts).run(), key=lambda issue: issue.level != "error")


def auto_fix(text: str, facts: ProjectFacts) -> tuple[str, list[str]]:
    """Apply every certain fix, one at a time, and return the new text and what was wrong."""
    done: list[str] = []
    for _ in range(15):
        issue = next((i for i in check(text, facts) if i.level == "error" and i.fix), None)
        if issue is None:
            break
        lines = text.splitlines()
        for change in sorted(issue.fix, key=lambda c: c.start, reverse=True):
            lines[change.start - 1:change.end] = change.new
        text = "\n".join(lines) + "\n"
        done.append(issue.message)
    return text, done


class _Checker:
    """One pass over one Dockerfile. Each method is one group of rules."""

    def __init__(self, text: str, facts: ProjectFacts):
        self.facts = facts
        self.steps = parse(text)
        self.issues: list[Issue] = []
        self.stages: list[list[Instruction]] = []
        for step in self.steps:
            if step.op == "FROM":
                self.stages.append([step])
            elif self.stages:
                self.stages[-1].append(step)
        self.names = {m.group(1): stage for stage in self.stages
                      if (m := re.search(r"\bas\s+(\S+)", stage[0].args, re.I))}

    def run(self) -> list[Issue]:
        for step in [s for s in self.steps if s.op not in KNOWN][:3]:
            self.error("valid-instruction", f"'{step.op[:40]}' is not a Dockerfile instruction.", step)
        first = next((s for s in self.steps if s.op != "ARG"), None)
        if first is None or first.op != "FROM":
            self.error("starts-with-from", "The first instruction must be FROM.", first)
            return self.issues
        self.repeated_lines()
        self.images()
        self.copies()
        self.file_order()
        self.libraries()
        self.users()
        self.tools()
        self.start_command()
        self.port()
        self.good_habits()
        return self.issues

    def error(self, rule: str, message: str, step: Instruction | None = None, *fix: Change) -> None:
        self.issues.append(Issue(rule, "error", message, step.line if step else 0, fix))

    def advice(self, rule: str, message: str, step: Instruction | None = None) -> None:
        self.issues.append(Issue(rule, "advice", message, step.line if step else 0))

    # --- Rules --------------------------------------------------------------------------------

    def repeated_lines(self) -> None:
        """Small models sometimes write the end of the file twice. The last copy counts, but a user is created first."""
        for stage in self.stages:
            creates = [s for s in stage if s.op == "RUN" and re.match(CREATES_USER, s.args)]
            switches = [s for s in reversed(stage) if s.op in {"USER", "EXPOSE", "CMD", "ENTRYPOINT"}]
            for group in (creates, switches):
                seen: set[tuple[str, str]] = set()
                for step in group:
                    key = (step.op, "" if step.op in {"CMD", "ENTRYPOINT"} else step.args)
                    if key in seen:
                        self.error("repeated-line", f"This {step.op} line is in the file twice.", step, _delete(step))
                    seen.add(key)

    def images(self) -> None:
        for stage in self.stages:
            name, tag = _image(stage[0].args)
            if name in self.names or name == "scratch" or "$" in stage[0].args:
                continue
            if tag in {"", "latest"}:
                self.advice("pin-version", f"{name} has no fixed version, so the build can change by itself one day.", stage[0])
            used, wanted = self.runtime_version(name, tag), self.facts.min_version
            if used and wanted and version_tuple(used) < version_tuple(wanted)[:len(version_tuple(used))]:
                better = next((i for i in (self.facts.build_image, self.facts.run_image)
                               if i and i.startswith(f"{name}:")), None)
                fix = (_replace(stage[0], "FROM " + stage[0].args.replace(f"{name}:{tag}", better, 1)),) if better else ()
                self.error("version-too-old", f"{name}:{tag} is too old. The project needs {self.facts.stack} {wanted} or "
                           f"newer ({self.facts.sources.get('min_version')}). Use {better or self.facts.version}.",
                           stage[0], *fix)

    def runtime_version(self, name: str, tag: str) -> str | None:
        """The language version inside an image tag, or None if the tag does not say."""
        short = name.split("/")[-1]
        if self.facts.stack == "java":
            found = re.search(r"(?:temurin|jdk|corretto|zulu)-?(\d+)", tag)
            if not found and short not in {"maven", "gradle"}:
                found = re.match(r"(\d+)", tag)
        else:
            found = re.match(r"(\d+(?:\.\d+)?)", tag) if short == RUNTIME_IMAGES.get(self.facts.stack) else None
        return found.group(1) if found else None

    def copies(self) -> None:
        stages = set(self.names) | {str(n) for n in range(len(self.stages))}
        for step in (s for s in self.steps if s.op in {"COPY", "ADD"}):
            if shell := re.search(r"\s*(\|\||&&|2>).*$", step.args):
                self.error("copy-is-not-shell", f"{step.op} is not a shell command, so '{shell.group(1)}' does not work here.",
                           step, _replace(step, f"{step.op} {step.args[:shell.start()]}"))
                continue
            if origin := re.search(r"--from=(\S+)", step.args):
                name = origin.group(1)
                if name not in stages and not re.search(r"[:/]", name) and name not in SELF_STARTING:
                    only = next(iter(self.names)) if len(self.names) == 1 else "0" if not self.names else None
                    fix = (_replace(step, f"{step.op} {step.args.replace(name, only, 1)}"),) if only else ()
                    self.error("stage-exists", f"--from={name} points to a stage that does not exist.", step, *fix)
                continue
            sources = _copy_sources(step)
            if "<<" in step.args or not sources:
                continue
            if any(src.startswith("..") for src in sources):
                self.error("inside-project", "COPY cannot reach files outside the project folder.", step)
                continue
            target = _words(step.args)[-1]
            lost = next((src for src in sources if "/" in src and src in self.facts.files
                         and re.fullmatch(r"\.?/?|/?(app|src)/?", target)), None)
            if lost:
                stage = next(st for st in self.stages if step in st)
                again = any(s.op == "COPY" and "--from" not in s.args and _copy_sources(s) == ["."] for s in stage)
                self.error("keeps-folders", f"This puts {lost} directly into {target}, without its folder, so the project "
                           "cannot find it there. COPY . . keeps every file in its place.", step,
                           _delete(step) if again else _replace(step, "COPY . ."))
                continue
            for src in sources:
                secret = re.match(r"^\.env($|\.)", src)
                if src.startswith(("http:", "https:")) or (not secret and _exists(src, self.facts.files)):
                    continue
                if re.search(r"[*?\[]", src) and len(sources) > 1:
                    continue  # Docker accepts a pattern without a match if another file matches
                if secret:
                    self.error("no-secrets", f"{src} holds secrets and must not go into an image. Pass it when you run "
                               "the container.", step, _without_source(step, src))
                else:
                    self.error("file-exists", f"{step.op} uses '{src}', but the project has no such file.", step,
                               _without_source(step, src))
                break

    def file_order(self) -> None:
        """Walk through each stage and track which project files exist at every step.

        Models often install before copying the lock file, or build before copying the code. Docker would
        find this too, but only after minutes, and with a message that hides the real reason.
        """
        code = [n for n in self.facts.files if Path(n).suffix in CODE and not NOT_NEEDED.search(n)]
        for stage in self.stages:
            if _image(stage[0].args)[0] in self.names:
                continue  # this stage starts with files from another stage
            present: set[str] = set()
            installed = False
            for step in stage:
                if step.op in {"COPY", "ADD"} and "--from" not in step.args:
                    present |= {n for src in _copy_sources(step) for n in self.facts.files if _exists(src, [n])}
                if step.op != "RUN":
                    continue
                if INSTALLS.search(step.args):
                    installed = True
                    listed = re.search(r"-r\s+(\S+)", step.args)
                    needed = [listed.group(1)] if listed else self.facts.manifests
                    needed = [n for n in needed if n in self.facts.files]
                    if missing := [n for n in needed if n not in present]:
                        line = f"COPY {' '.join(needed)} ./"
                        self.error("copy-before-install", f"The install step runs before {missing[0]} is in the image. "
                                   f"It needs this line first: {line}", step, _insert(step, line))
                        return
                if BUILDS.search(step.args):
                    if self.facts.stack == "node" and not installed and self.facts.install:
                        line = f"RUN {self.facts.install}"
                        self.error("install-before-build", "The build runs before the libraries are installed. "
                                   f"It needs this line first: {line}", step, _insert(step, line))
                        return
                    if missing := [n for n in code if n not in present]:
                        self.error("copy-before-build", f"The build runs before {missing[0]} is in the image. "
                                   "It needs this line first: COPY . .", step, _insert(step, "COPY . ."))
                        return

    def libraries(self) -> None:
        """A Node server that is compiled in one stage still needs its libraries in the final stage."""
        facts, final = self.facts, self.stages[-1]
        if not (facts.stack == "node" and facts.build and facts.start and facts.dependencies and len(self.stages) > 1):
            return
        everything = r"--from=\S+\s+(/src|/app|\.)/?\s"  # the whole build folder, libraries included
        if _image(final[0].args)[0] in self.names or any(
                (s.op == "RUN" and INSTALLS.search(s.args))
                or (s.op == "COPY" and re.search(rf"node_modules|standalone|{everything}", s.args)) for s in final):
            return
        before = next((s for s in final if s.op in {"USER", "EXPOSE", "CMD", "ENTRYPOINT"}
                       or (s.op == "RUN" and CREATES_USER.search(s.args))), None)
        lines = (f"COPY {' '.join(facts.manifests)} ./", f"RUN {facts.production_install}")
        fix = (Change(before.line, before.line - 1, lines),) if before else ()
        self.error("libraries-in-final-stage", "The final stage has the compiled code, but not the libraries it uses. It "
                   f"needs these lines: {' / '.join(lines)}", final[0], *fix)

    def users(self) -> None:
        """USER does not create a user, it only switches to one. After it, system packages cannot be installed."""
        for stage in self.stages:
            if self.base(stage) == "nginx":
                if wrong := next((s for s in stage if s.op == "USER" and s.args not in {"root", "0"}), None):
                    self.error("nginx-needs-root", "nginx starts as root and then switches to its own user by itself. With "
                               f"USER {wrong.args} it cannot start.", wrong, _delete(wrong))
                continue
            alpine = self.is_alpine(stage)
            for step in (s for s in stage if s.op == "USER"):
                user = step.args.split(":")[0].strip()
                created = " ".join(s.args for s in stage if s.op == "RUN" and s.line < step.line and CREATES_USER.search(s.args))
                known = user in BUILT_IN_USERS or user.isdigit() or "$" in user or user in self.base(stage)
                if not known and not re.search(rf"\b{re.escape(user)}\b", created):
                    line = f"RUN {'adduser -D' if alpine else 'useradd --create-home'} {user}"
                    self.error("user-exists", f"USER {user}: no line before it creates this user. It needs this line first: {line}",
                               step, _insert(step, line))
            switch = next((s for s in stage if s.op == "USER" and s.args.split(":")[0] not in {"root", "0"}), None)
            blocked = switch and next((s for s in stage if s.op == "RUN" and s.line > switch.line and re.search(
                r"\b(apt-get|apk|useradd|adduser)\b", s.args)), None)
            command = next((s for s in stage if s.op in {"CMD", "ENTRYPOINT"}), None)
            if blocked and command and command.line > blocked.line:
                self.error("needs-root", f"This line needs root, but USER {switch.args} comes before it. USER belongs "
                           "just before CMD.", blocked, _delete(switch), _insert(command, f"USER {switch.args}"))

    def tools(self) -> None:
        """Alpine and Debian images have different commands, and models like to mix them up."""
        for stage in self.stages:
            if self.base(stage) in {"ubuntu", "debian"} and any("apt-get install" in s.args for s in stage) and not any(
                    "DEBIAN_FRONTEND" in s.args for s in stage):
                line = "ENV DEBIAN_FRONTEND=noninteractive"
                self.error("asks-questions", "Some packages ask questions while they install, and nobody can answer them "
                           f"during a build. It needs this line: {line}", stage[0], Change(stage[0].end + 1, stage[0].end, (line,)))
            alpine = self.is_alpine(stage)
            for step in (s for s in stage if s.op == "RUN"):
                lone_user = re.fullmatch(r"(?:useradd|adduser)\b.*?\s([a-z][\w-]*)", step.args)
                if alpine and re.search(r"\b(apt-get|apt|dnf|yum)\s", step.args):
                    self.error("right-tool", "This image is Alpine, which has no apt-get. Use apk add --no-cache.", step)
                elif alpine and re.search(r"\b(useradd|groupadd)\b", step.args) and "shadow" not in step.args:
                    fix = (_replace(step, f"RUN adduser -D {lone_user.group(1)}"),) if lone_user else ()
                    self.error("right-tool", "This image is Alpine, which has no useradd. Use adduser -D.", step, *fix)
                elif not alpine and "$" not in stage[0].args and re.search(r"\bapk\s+(--no-cache\s+)?add\b", step.args):
                    self.error("right-tool", "apk only exists on Alpine images. Use apt-get update && apt-get install -y.", step)
                elif not alpine and re.search(r"\badduser\b.* -D\b", step.args) and "$" not in stage[0].args:
                    fix = (_replace(step, f"RUN useradd --create-home {lone_user.group(1)}"),) if lone_user else ()
                    self.error("right-tool", "adduser -D only works on Alpine. Use useradd --create-home.", step, *fix)
                elif re.search(r"\bapt(-get)? install", step.args) and "update" not in step.args:
                    fixed = re.sub(r"\bapt(-get)? install", "apt-get update && apt-get install", step.args, count=1)
                    self.error("apt-update", "apt-get install needs apt-get update in the same RUN line.", step,
                               _replace(step, f"RUN {fixed}"))
                elif "npm ci" in step.args and self.facts.stack == "node" and not (
                        {"package-lock.json", "npm-shrinkwrap.json"} & set(self.facts.files)):
                    self.error("lock-file", "npm ci needs package-lock.json, which this project does not have. Use npm install.",
                               step, _replace(step, f"RUN {step.args.replace('npm ci', 'npm install')}"))
            partial = next((s for s in stage if s.op == "RUN" and ONLY_PRODUCTION.search(s.args)), None)
            if partial and any(s.op == "RUN" and re.search(r"\b(npm|yarn|pnpm) (run )?build\b", s.args) for s in stage):
                self.error("dev-dependencies", "The build command needs the development libraries, but this line leaves "
                           "them out.", partial, _replace(partial, f"RUN {ONLY_PRODUCTION.sub('', partial.args)}"))

    def start_command(self) -> None:
        final, own = self.stages[-1], self.facts.command_line
        commands = [s for s in final if s.op in {"CMD", "ENTRYPOINT"}]
        if not commands and not self.base(final).startswith(SELF_STARTING):
            fix = (Change(final[-1].end + 1, final[-1].end, (own,)),) if own else ()
            self.error("has-start-command", "The last stage has no CMD, so the container would not start the app.", None, *fix)
        for step in commands:
            text = " ".join(_words(step.args))
            use_own = (_replace(step, own),) if own and step.op == "CMD" and len(commands) == 1 else ()
            if not step.args.startswith("["):
                self.advice("json-command", f"Write {step.op} as a JSON array, so the app receives stop signals directly.", step)
            for script in re.findall(r"(?<![\w/.-])([\w./-]+\.(?:py|rb|php))\b", text):
                if Path(script).name not in {Path(n).name for n in self.facts.files}:
                    self.error("start-file-exists", f"{step.op} runs '{script}', but the project has no such file.", step, *use_own)
            if re.search(r"127\.0\.0\.1|localhost", text):
                self.error("reachable", "Inside a container the app must listen on 0.0.0.0. With 127.0.0.1 nobody outside "
                           "the container can reach it.", step,
                           _replace(step, f"{step.op} {re.sub(r'127[.]0[.]0[.]1|localhost', '0.0.0.0', step.args)}"))
            elif re.search(r"\b(uvicorn|flask\b.*\brun|streamlit run)\b", text) and "0.0.0.0" not in text:
                self.error("reachable", "This program listens on 127.0.0.1 unless you tell it otherwise, so nobody outside "
                           "the container can reach it. Tell it to use 0.0.0.0.", step, *use_own)
            if re.search(r"runserver|npm run dev|flask\b.*\brun|nodemon|--reload", text):
                self.advice("no-dev-server", "This starts a development server. Use a production server if the project "
                            "has one.", step)
            self.code_is_copied(step, final, text)
            jar = re.search(r"-jar\s+([\w.-]+\.jar)", text)
            copy = next((s for s in final if s.op == "COPY" and re.search(r"\*\.jar\s+(\./?|/app/?)$", s.args)), None)
            if jar and copy:
                self.error("jar-name", f"{step.op} starts {jar.group(1)}, but the COPY line keeps the old name of the file.",
                           copy, _replace(copy, re.sub(r"\s+\S+$", f" {jar.group(1)}", f"COPY {copy.args}")))

    def code_is_copied(self, command: Instruction, stage: list[Instruction], text: str) -> None:
        """The start command names a project file, so some COPY has to bring that file into the image."""
        copies = [s for s in stage if s.op in {"COPY", "ADD"}]
        if any("--from" in s.args for s in copies) or _image(stage[0].args)[0] in self.names:
            return  # the file may come from another stage
        wanted = re.findall(r"(?<![\w/.-])([\w./-]+\.(?:py|js|mjs|cjs|rb|php))\b", text)
        wanted += [m.replace(".", "/") + ".py" for m in re.findall(r"(?<![\w/.-])([A-Za-z_][\w.]*):\w+", text)]
        sources = [src for s in copies for src in _copy_sources(s)]
        for name in (n.removeprefix("./") for n in wanted):
            if name in self.facts.files and not any(_exists(src, [name]) for src in sources):
                before = next(s for s in stage if s.op in {"USER", "EXPOSE", "CMD", "ENTRYPOINT"}
                              or (s.op == "RUN" and CREATES_USER.search(s.args)))
                self.error("code-copied", f"{command.op} runs {name}, but no COPY line brings it into the image. "
                           "It needs this line: COPY . .", command, _insert(before, "COPY . ."))
                return

    def port(self) -> None:
        exposes = [s for s in self.stages[-1] if s.op == "EXPOSE"]
        ports = {int(n) for s in exposes for n in re.findall(r"\b(\d{2,5})\b", s.args)}
        if self.facts.port and ports and self.facts.port not in ports and not self.facts.is_static_site:
            self.error("right-port", f"EXPOSE says {min(ports)}, but the app listens on port {self.facts.port}.",
                       exposes[0], _replace(exposes[0], f"EXPOSE {self.facts.port}"))

    def good_habits(self) -> None:
        final = self.stages[-1]
        users = [s.args.split(":")[0].strip() for s in final if s.op == "USER"]
        if (not users or users[-1] in {"root", "0"}) and not self.base(final).startswith(SELF_STARTING):
            self.advice("non-root", "The app runs as root. Add a normal user and switch to it with USER.")
        for step in (s for s in self.steps if s.op in {"ENV", "ARG"}):
            if re.search(r"(password|secret|api_?key|token)\w*[ =]+[\"']?[^\s\"'$]{4,}", step.args, re.I):
                self.advice("no-secrets", "This looks like a secret. Anyone with the image can read it.", step)
        copied_all = None
        for step in self.steps:
            if step.op == "FROM":
                copied_all = None
            elif step.op == "COPY" and "--from" not in step.args and _copy_sources(step) == ["."]:
                copied_all = step
            elif step.op == "RUN" and copied_all and INSTALLS.search(step.args):
                self.advice("cache-order", "All code is copied before the libraries are installed, so every code change "
                            "reinstalls everything.", copied_all)
                break

    # --- Looking through stages -----------------------------------------------------------------

    def base(self, stage: list[Instruction]) -> str:
        """The real image name, following `FROM build` back to the stage called build."""
        name, _ = _image(stage[0].args)
        other = self.names.get(name)
        return self.base(other) if other and other is not stage else name.split("/")[-1]

    def is_alpine(self, stage: list[Instruction]) -> bool:
        name, tag = _image(stage[0].args)
        other = self.names.get(name)
        return self.is_alpine(other) if other and other is not stage else "alpine" in name + tag


# --- Helpers ----------------------------------------------------------------------------------


def _insert(before: Instruction, line: str) -> Change:
    return Change(before.line, before.line - 1, (line,))


def _replace(step: Instruction, line: str) -> Change:
    return Change(step.line, step.end, (line,))


def _delete(step: Instruction) -> Change:
    return Change(step.line, step.end)


def _without_source(step: Instruction, source: str) -> Change:
    """Drop one file from a COPY line, or the whole line if it was the only file."""
    flags = re.findall(r"--\w+=\S+", step.args)
    paths = _words(re.sub(r"--\w+(=\S+)?\s*", "", step.args))
    kept = [p for p in paths[:-1] if (p.removeprefix("./").strip("/") or ".") != source]
    return _replace(step, " ".join([step.op, *flags, *kept, paths[-1]])) if kept else _delete(step)


def _image(args: str) -> tuple[str, str]:
    """'--platform=x node:20-alpine AS build' gives ('node', '20-alpine')."""
    image = re.sub(r"--platform=\S+\s*", "", args).split()[0] if args.split() else ""
    name, _, tag = image.partition(":")
    return name, tag.split("@")[0]


def _words(args: str) -> list[str]:
    """Read both forms: `a b` and `["a", "b"]`."""
    if args.startswith("["):
        try:
            return [str(item) for item in json.loads(args)]
        except json.JSONDecodeError:
            pass
    try:
        return shlex.split(args)
    except ValueError:
        return args.split()


def _copy_sources(step: Instruction) -> list[str]:
    """The source paths of a COPY: everything except the flags and the last path."""
    paths = _words(re.sub(r"--\w+(=\S+)?\s*", "", step.args))
    return [p.removeprefix("./").strip("/") or "." for p in paths[:-1]]


def _exists(source: str, files: list[str]) -> bool:
    """Does a COPY source match a file or folder? Docker's * does not cross a slash."""
    if source in {".", "*"}:
        return bool(files)
    wanted = source.split("/")
    for name in files:
        parts = name.split("/")
        if len(parts) >= len(wanted) and all(fnmatch(p, w) for p, w in zip(parts, wanted, strict=False)):
            return True
    return False
