"""Step 1 - Scan: read a project folder and collect the facts a Dockerfile needs.

There is no AI in this file. A version or a port that is written in the project is
more reliable than one that a small model remembers from its training data.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

SKIP_DIRS = {
    ".git", ".hg", ".svn", ".idea", ".vscode", ".gradle", ".next", ".nuxt", ".venv", "venv", "env",
    "__pycache__", ".mypy_cache", ".pytest_cache", ".ruff_cache", "node_modules", "site-packages",
    "target", "dist", "build", "coverage",
}
# Never read these, not even into a local model's prompt.
SECRET_FILE = re.compile(r"(^\.env($|\.)|\.pem$|\.key$|^id_(rsa|ed25519)|credentials|secrets?\.)", re.I)
SOURCE_SUFFIXES = {".py", ".js", ".mjs", ".cjs", ".ts", ".go", ".java", ".kt", ".rb", ".php", ".rs", ".ru",
                   ".properties", ".yml", ".yaml"}

# Only used when the project does not say which version it needs.
DEFAULT_VERSION = {"python": "3.12", "node": "24", "go": "1.25", "java": "21", "php": "8.3"}
DEFAULT_PORT = {"flask": 5000, "fastapi": 8000, "django": 8000, "streamlit": 8501, "gradio": 7860,
                "express": 3000, "fastify": 3000, "koa": 3000, "next": 3000, "nestjs": 3000, "nuxt": 3000,
                "spring-boot": 8080}

# Languages with their own function below. For all others the model works out the commands.
WITH_RULES = {"python", "node", "go", "java", "php", "static"}
# The file that gives a language away, and its official image. Small models tend to pick plain Ubuntu here.
OTHER_LANGUAGES = {
    "Gemfile": ("ruby", "ruby:3.4-slim"),
    "Cargo.toml": ("rust", "rust:1-slim"),
    "mix.exs": ("elixir", "elixir:1.18-slim"),
    "pubspec.yaml": ("dart", "dart:stable"),
    "Package.swift": ("swift", "swift:6.0"),
    "cpanfile": ("perl", "perl:5.40-slim"),
    "bun.lock": ("bun", "oven/bun:1-slim"),
}

MARKERS = {"go.mod", "pom.xml", "build.gradle", "build.gradle.kts", "requirements.txt", "pyproject.toml", "Pipfile", "setup.py",
           "manage.py", "package.json", "composer.json", "index.php", "index.html", "deno.json", *OTHER_LANGUAGES}

PORT_PATTERNS = [
    re.compile(r"""ListenAndServe\(\s*["'][\w.]*:(\d{2,5})["']"""),             # Go
    re.compile(r"""\.listen\(\s*(\d{2,5})"""),                                  # Node
    re.compile(r"""\bPORT\b["'\])]*\s*(?:,|\|\||\?\?|\bor\b)\s*["']?(\d{2,5})"""),  # env PORT with a fallback
    re.compile(r"""\bport\b["']?\s*[=:]\s*["']?(\d{2,5})\b""", re.I),           # port = 5000, server.port=8080
    re.compile(r"""["']:(\d{4,5})["']"""),                                      # addr := ":8080"
]
# Databases and mail servers: a project connects to these, it does not listen on them.
SERVICE_PORTS = {22, 25, 443, 465, 587, 1433, 3306, 5432, 5672, 6379, 9092, 9200, 11211, 27017}


@dataclass
class ProjectFacts:
    """What we know about a project, and where each fact came from."""

    root: Path
    files: list[str]
    stack: str = "unknown"
    framework: str | None = None
    version: str | None = None          # the version the Dockerfile should use
    min_version: str | None = None      # the lowest version the project accepts
    image: str | None = None            # only for languages without rules: the model's guess
    package_manager: str | None = None
    manifests: list[str] = field(default_factory=list)  # files that list the dependencies
    dependencies: list[str] = field(default_factory=list)
    setup: list[str] = field(default_factory=list)      # what the official image still needs
    install: str | None = None
    build: str | None = None
    compile: str | None = None          # like build, but in a single stage: a guess for other languages
    output: str | None = None           # what the build step produces
    start: str | None = None
    port: int | None = None
    sources: dict[str, str] = field(default_factory=dict)
    excerpts: dict[str, str] = field(default_factory=dict)

    def learn(self, name: str, value, source: str) -> None:
        """Store a fact with its source. The first answer wins, so ask the best source first."""
        if value is not None and getattr(self, name) is None:
            setattr(self, name, value)
            self.sources[name] = source

    def read(self, name: str, limit: int = 60_000) -> str:
        """Text of a project file, or an empty string if it is missing or may hold secrets."""
        if name not in self.files or SECRET_FILE.search(Path(name).name):
            return ""
        return (self.root / name).read_text(encoding="utf-8", errors="ignore")[:limit]

    @property
    def run_image(self) -> str | None:
        """Image for the final stage. Tags change over time and a model only remembers old ones."""
        if self.is_static_site:
            return "nginx:stable-alpine"
        return {"python": f"python:{self.version}-slim", "php": f"php:{self.version}-cli", "node": f"node:{self.version}-alpine",
                "go": "alpine:3.23", "java": f"eclipse-temurin:{self.version}-jre"}.get(self.stack, self.image)

    @property
    def build_image(self) -> str | None:
        """Image for the first stage, if the project has something to build."""
        if not self.build:
            return None
        return {"node": f"node:{self.version}-alpine", "go": f"golang:{self.version}-alpine",
                "java": f"maven:3.9-eclipse-temurin-{self.version}" if self.package_manager == "maven"
                else f"gradle:8-jdk{self.version}"}.get(self.stack)

    @property
    def user_setup(self) -> tuple[str, ...]:
        """How to stop being root. The command differs between Debian and Alpine images."""
        if self.is_static_site or self.run_image is None:
            return ()
        if self.stack == "node":
            return ("USER node",)  # this image comes with a normal user
        create = "adduser -D app" if "alpine" in self.run_image else "useradd --create-home app"
        return (f"RUN {create}", "USER app")

    @property
    def production_install(self) -> str | None:
        """The install command without development tools, for the final stage of a two-stage build."""
        if self.stack != "node" or not self.install:
            return self.install
        flag = {"npm": "--omit=dev", "yarn": "--production", "pnpm": "--prod"}[self.package_manager or "npm"]
        return f"{self.install} {flag}"

    @property
    def command_line(self) -> str | None:
        """The start command as a CMD line, in the JSON form that Docker recommends."""
        if not self.start:
            return None
        needs_shell = re.search(r"&&|\|\||[;|<>$]", self.start)
        return f"CMD {json.dumps(['sh', '-c', self.start] if needs_shell else shlex.split(self.start))}"

    @property
    def is_static_site(self) -> bool:
        """True if the result is plain HTML, CSS and JavaScript that a web server hands out."""
        return self.stack == "static" or (self.output is not None and self.start is None)


def list_files(root: Path, limit: int = 3000) -> list[str]:
    """Project files as forward-slash paths, without dependency and build folders."""
    found: list[str] = []
    for folder, dirs, names in os.walk(root):
        dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS)  # do not walk into node_modules
        for name in sorted(names):
            found.append((Path(folder) / name).relative_to(root).as_posix())
            if len(found) >= limit:
                return found
    return found


def scan(folder: str | Path) -> ProjectFacts:
    """Collect every fact we can find without using a model."""
    root = Path(folder).expanduser().resolve()
    if not root.is_dir():
        raise NotADirectoryError(f"This folder does not exist: {root}")
    facts = ProjectFacts(root=root, files=list_files(root))
    names = set(facts.files)
    if not names:
        raise ValueError(f"There are no files in {root}")
    if not names & MARKERS and (inside := sorted({n.rsplit("/", 1)[0] for n in names if n.rsplit("/", 1)[-1] in MARKERS})):
        raise ValueError(f"This folder holds several projects. Choose one of them: {', '.join(inside[:6])}")
    other = next((marker for marker in OTHER_LANGUAGES if marker in names), None)
    if "go.mod" in names:
        _scan_go(facts)
    elif names & {"pom.xml", "build.gradle", "build.gradle.kts"}:
        _scan_java(facts)
    elif names & {"requirements.txt", "pyproject.toml", "Pipfile", "setup.py", "manage.py"}:
        _scan_python(facts)
    elif "composer.json" in names or "index.php" in names:
        _scan_php(facts)
    elif other:
        facts.stack, image = OTHER_LANGUAGES[other]
        facts.learn("image", image, other)
        locks = (f"{other}.lock", f"{Path(other).stem}.lock")
        facts.manifests = [n for n in dict.fromkeys((other, *locks)) if n in names]
        _learn_port(facts)
    elif "package.json" in names:
        _scan_node(facts)
    elif "index.html" in names:
        facts.stack = "static"
        facts.learn("port", 80, "the nginx default")
    _collect_excerpts(facts)
    return facts


# --- One function per language ----------------------------------------------------------------


def _scan_python(f: ProjectFacts) -> None:
    f.stack = "python"
    f.manifests = [n for n in ("requirements.txt", "pyproject.toml", "uv.lock", "poetry.lock", "Pipfile",
                               "Pipfile.lock", "setup.py") if n in f.files]
    f.package_manager = ("uv" if "uv.lock" in f.files else "poetry" if "poetry.lock" in f.files
                         else "pipenv" if "Pipfile" in f.files else "pip")
    pyproject = _toml(f.read("pyproject.toml"))
    deps = _python_dependencies(f.read("requirements.txt"), pyproject)
    f.dependencies = sorted(deps)

    spec = pyproject.get("project", {}).get("requires-python", "")
    if ".python-version" in f.files:
        _learn_version(f, f.read(".python-version"), ".python-version", exact=True)
    _learn_version(f, spec, "requires-python in pyproject.toml")
    if "requirements.txt" in f.files:
        f.learn("install", "pip install --no-cache-dir -r requirements.txt", "requirements.txt")

    f.framework = next((n for n in ("django", "fastapi", "streamlit", "gradio", "flask") if n in deps), None)
    _learn_port(f)
    port = f.port or 8000
    module, app = _python_app(f)
    if f.framework == "django":
        package = next((Path(n).parent.as_posix().replace("/", ".") for n in f.files if n.endswith("wsgi.py")), None)
        if package and "gunicorn" in deps:
            f.learn("start", f"gunicorn --bind 0.0.0.0:{port} {package}.wsgi:application", f"{package}/wsgi.py")
        f.learn("start", f"python manage.py runserver 0.0.0.0:{port}", "manage.py")
    elif f.framework == "fastapi" and module:
        f.learn("start", f"uvicorn {module}:{app} --host 0.0.0.0 --port {port}", f"FastAPI app in {module}")
    elif f.framework == "flask" and module:
        if "gunicorn" in deps:
            f.learn("start", f"gunicorn --bind 0.0.0.0:{port} {module}:{app}", f"Flask app in {module}")
        f.learn("start", f"flask --app {module} run --host=0.0.0.0 --port={port}", f"Flask app in {module}")
    elif f.framework == "streamlit":
        page = next((n for n in f.files if n.endswith(".py") and "streamlit" in f.read(n)), None)
        if page:
            f.learn("start", f"streamlit run {page} --server.address=0.0.0.0 --server.port={port}", page)
    script = next((n for n in ("main.py", "app.py", "run.py", "server.py", "bot.py") if n in f.files), None)
    if script:
        f.learn("start", f"python {script}", script)


def _scan_node(f: ProjectFacts) -> None:
    f.stack = "node"
    package = _json(f.read("package.json"))
    scripts = package.get("scripts", {})
    f.dependencies = sorted(package.get("dependencies", {}))
    deps = {**package.get("dependencies", {}), **package.get("devDependencies", {})}
    lock = next((n for n in ("pnpm-lock.yaml", "yarn.lock", "package-lock.json") if n in f.files), None)
    f.manifests = ["package.json"] + ([lock] if lock else [])
    f.package_manager = {"pnpm-lock.yaml": "pnpm", "yarn.lock": "yarn"}.get(lock or "", "npm")
    install = {"pnpm-lock.yaml": "corepack enable && pnpm install --frozen-lockfile",
               "yarn.lock": "yarn install --frozen-lockfile", "package-lock.json": "npm ci"}
    f.learn("install", install.get(lock or "", "npm install"), lock or "no lock file found")

    if ".nvmrc" in f.files:
        _learn_version(f, f.read(".nvmrc"), ".nvmrc", exact=True)
    _learn_version(f, package.get("engines", {}).get("node", ""), "engines in package.json")

    labels = {"next": "next", "nuxt": "nuxt", "@nestjs/core": "nestjs", "@angular/core": "angular",
              "react-scripts": "create-react-app", "vite": "vite", "express": "express", "fastify": "fastify",
              "koa": "koa"}
    f.framework = next((label for name, label in labels.items() if name in deps), None)
    if "build" in scripts:
        f.learn("build", f"{f.package_manager} run build", "scripts in package.json")
    start = scripts.get("start", "")
    if f.framework in {"vite", "create-react-app", "angular"} and not start.startswith("node "):
        # A front end: after the build there is no Node program left to run.
        f.learn("output", "build" if f.framework == "create-react-app" else "dist", f"{f.framework} default")
        f.learn("port", 80, "the nginx default")
        return
    _learn_port(f)
    if f.build:  # a server that has to be compiled first, for example TypeScript
        out_dir = re.search(r'"outDir"\s*:\s*"\.?/?([\w./-]+?)/?"', f.read("tsconfig.json"))
        f.learn("output", out_dir.group(1) if out_dir else ".next" if f.framework == "next" else "dist",
                "tsconfig.json" if out_dir else "the usual build folder")
    if start.startswith("node "):
        f.learn("start", start, "start script in package.json")
    elif start:
        f.learn("start", f"{f.package_manager} start", "start script in package.json")
    elif package.get("main") in f.files:
        f.learn("start", f"node {package['main']}", "main in package.json")


def _scan_go(f: ProjectFacts) -> None:
    f.stack, f.package_manager = "go", "go modules"
    f.manifests = [n for n in ("go.mod", "go.sum") if n in f.files]
    match = re.search(r"^go (\d+\.\d+)", f.read("go.mod"), re.M)
    _learn_version(f, match.group(1) if match else "", "go.mod", exact=True)
    f.learn("install", "go mod download", "go.mod")
    mains = [n for n in f.files if n.endswith(".go") and re.search(r"^package main\b", f.read(n), re.M)]
    folder = Path(mains[0]).parent.as_posix() if mains else "."
    target = "." if folder == "." else f"./{folder}"
    f.learn("build", f"CGO_ENABLED=0 go build -o /app/server {target}", mains[0] if mains else "go.mod")
    f.learn("output", "/app/server", "the build command")
    f.learn("start", "/app/server", "the build command")
    _learn_port(f)


def _scan_java(f: ProjectFacts) -> None:
    f.stack = "java"
    maven = "pom.xml" in f.files
    f.package_manager = "maven" if maven else "gradle"
    f.manifests = [n for n in ("pom.xml", "build.gradle", "build.gradle.kts", "settings.gradle",
                               "settings.gradle.kts") if n in f.files]
    text = "\n".join(f.read(n) for n in f.manifests)
    match = re.search(r"(?:<java\.version>|<maven\.compiler\.release>|<release>|<maven\.compiler\.source>|"
                      r"JavaLanguageVersion\.of\(|sourceCompatibility\s*=\s*['\"]?)(\d+)", text)
    _learn_version(f, match.group(1) if match else "", f.manifests[0], exact=True)
    f.framework = "spring-boot" if "spring-boot" in text else None
    f.learn("build", "mvn -B package -DskipTests" if maven else "gradle build -x test --no-daemon", f.manifests[0])
    f.learn("output", "target/*.jar" if maven else "build/libs/*.jar", f"{f.package_manager} default")
    f.learn("start", "java -jar app.jar", "the jar file from the build")
    _learn_port(f)


def _scan_php(f: ProjectFacts) -> None:
    f.stack, f.package_manager = "php", "composer"
    f.manifests = [n for n in ("composer.json", "composer.lock") if n in f.files]
    spec = _json(f.read("composer.json")).get("require", {}).get("php", "")
    _learn_version(f, spec, "require in composer.json")
    f.learn("version", DEFAULT_VERSION["php"], "default, not set in project")
    if f.manifests:
        f.learn("install", "composer install --no-dev --optimize-autoloader", "composer.json")
        # The official image comes without Composer, and Composer needs unzip.
        f.setup = ["RUN apt-get update && apt-get install -y unzip && rm -rf /var/lib/apt/lists/*",
                   "COPY --from=composer:2 /usr/bin/composer /usr/bin/composer"]
    f.learn("port", 8000, "PHP's built-in web server")
    folder = " -t public" if "public/index.php" in f.files else ""
    f.learn("start", f"php -S 0.0.0.0:{f.port}{folder}", "public/index.php" if folder else "index.php")


# --- Helpers ----------------------------------------------------------------------------------


def _learn_version(f: ProjectFacts, spec: str, source: str, exact: bool = False) -> None:
    """Turn '>=20', '^3.11' or 'v20.1.0' into a version to use and a lowest allowed version."""
    parts = 1 if f.stack in {"node", "java"} else 2   # node:20 and python:3.12 are how the images are tagged
    match = re.search(r"\d+(?:\.\d+)*", spec)
    default = DEFAULT_VERSION[f.stack]
    if match:
        lowest = ".".join(match.group().split(".")[:parts])
        f.learn("min_version", lowest, source)
        open_ended = ">=" in spec and "<" not in spec or (f.stack == "python" and spec.startswith("^"))
        use_default = not exact and open_ended and version_tuple(default) >= version_tuple(lowest)
        f.learn("version", default if use_default else lowest, source)
    elif f.version is None and source.endswith(("package.json", "pyproject.toml", "go.mod", "pom.xml", ".gradle", ".kts")):
        f.learn("version", default, "default, not set in project")


def version_tuple(text: str) -> tuple[int, ...]:
    return tuple(int(n) for n in re.findall(r"\d+", text))


def _learn_port(f: ProjectFacts) -> None:
    """Look for a port in the source code, then fall back to the framework's default."""
    sources = [n for n in f.files if Path(n).suffix in SOURCE_SUFFIXES and "test" not in n.lower()]
    likely = ("app", "main", "server", "index", "application", "settings", "config")
    sources.sort(key=lambda n: (Path(n).stem.lower() not in likely, n.count("/"), n))
    for name in sources[:200]:
        text = f.read(name)
        for pattern in PORT_PATTERNS:
            for match in pattern.finditer(text):
                port = int(match.group(1))
                if port not in SERVICE_PORTS and 80 <= port <= 65535:
                    f.learn("port", port, name)
                    return
    f.learn("port", DEFAULT_PORT.get(f.framework or ""), f"{f.framework} default")


def _python_app(f: ProjectFacts) -> tuple[str | None, str]:
    """Find the line that creates the web app: `app = Flask(__name__)` in app.py gives ('app', 'app')."""
    for name in (n for n in f.files if n.endswith(".py")):
        text = f.read(name)
        module = name.removesuffix(".py").replace("/", ".").removesuffix(".__init__")
        if match := re.search(r"^(\w+)\s*(?::[^=\n]+)?=\s*(?:FastAPI|Flask)\(", text, re.M):
            return module, match.group(1)
        if re.search(r"^def create_app\(\s*\)", text, re.M):
            return module, "create_app()"
    return None, "app"


def _python_dependencies(requirements: str, pyproject: dict) -> set[str]:
    lines = [ln.strip() for ln in requirements.splitlines()]
    lines += pyproject.get("project", {}).get("dependencies", [])
    lines += list(pyproject.get("tool", {}).get("poetry", {}).get("dependencies", {}))
    names = (re.match(r"[A-Za-z0-9._-]+", ln) for ln in lines if ln and not ln.startswith(("#", "-")))
    return {m.group().lower().replace("_", "-") for m in names if m}


def _toml(text: str) -> dict:
    try:
        return tomllib.loads(text)
    except tomllib.TOMLDecodeError:
        return {}


def _json(text: str) -> dict:
    try:
        data = json.loads(text or "{}")
        return data if isinstance(data, dict) else {}
    except json.JSONDecodeError:
        return {}


def _collect_excerpts(f: ProjectFacts, budget: int = 2600) -> None:
    """For a language without rules, choose file contents for the model to read.

    Known languages do not need this: the facts say everything, and extra text only distracts a small model.
    """
    if f.stack in WITH_RULES:
        return
    wanted = [n for n in f.files if "/" not in n and not n.lower().endswith((".md", ".lock"))]
    wanted += [n for n in f.files if "/" in n and Path(n).suffix in SOURCE_SUFFIXES]
    for name in wanted:
        text = f.read(name, 900).strip()
        if text and budget > 0:
            f.excerpts[name] = text[:budget]
            budget -= len(text)


def dockerignore(f: ProjectFacts) -> str:
    """The .dockerignore file. The right answer is always the same, so no model is needed."""
    lines = [".git", ".gitignore", ".env", ".env.*", "Dockerfile*", ".dockerignore", ".vscode", ".idea", "*.log"]
    lines += {
        "python": ["__pycache__", "*.pyc", ".venv", "venv", "env", ".pytest_cache", ".mypy_cache"],
        "node": ["node_modules", "npm-debug.log*", "coverage", "dist", "build", ".next"],
        "java": ["target", "build", ".gradle"],
        "php": ["vendor"],
    }.get(f.stack, ["node_modules", "vendor", "target"] if f.stack not in WITH_RULES else [])
    return "\n".join(lines) + "\n"
