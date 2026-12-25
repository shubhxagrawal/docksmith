"""A small knowledge base: error text -> what usually fixes it.

A small model is good at reading an error but knows little about system packages. So we look up the
error here and add the answer to the prompt. Looking things up before asking the model is the idea
behind retrieval-augmented generation (RAG). Here a few patterns are enough, no vector database needed.
"""

from __future__ import annotations

import re

APT = "RUN apt-get update && apt-get install -y {} && rm -rf /var/lib/apt/lists/*"
C_COMPILER = (r"(gcc|cc1|g\+\+|\bcc|make)['\"]?:? .{0,30}(not found|no such file)|unable to execute '?\w*gcc"
              r"|no acceptable C compiler|you have to install development tools|command '\w*(gcc|cc)' failed"
              r"|std(lib|io|int)\.h|limits\.h")

FIXES: list[tuple[str, str]] = [
    (r"pg_config|libpq-fe\.h", "Before pip install, add: " + APT.format("build-essential libpq-dev")),
    (r"mysql_config|mysqlclient",
     "Before pip install, add: " + APT.format("build-essential pkg-config default-libmysqlclient-dev")),
    (r"libGL\.so|libgthread|libglib-2\.0|libxcb", "Add: " + APT.format("libgl1 libglib2.0-0")),
    (r"ffi\.h|Python\.h", "Before pip install, add: " + APT.format("build-essential python3-dev libffi-dev")),
    (r"libxml/|xslt-config|xml2-config",
     "Before pip install, add: " + APT.format("build-essential libxml2-dev libxslt1-dev")),
    (r"gyp ERR|node-gyp", "Before npm, add: RUN apk add --no-cache python3 make g++"),
    (C_COMPILER, "A C compiler is missing. Debian images: " + APT.format("build-essential")
     + "  Alpine images: RUN apk add --no-cache build-base"),
    (r"composer: (command )?not found", "Before it, add: COPY --from=composer:2 /usr/bin/composer /usr/bin/composer"),
    (r"zip extension|unzip.{0,40}(missing|not found)", "Before it, add: " + APT.format("unzip git")),
    (r"\bgit\b.{0,40}(not found|no such file)|cannot find command 'git'", "Install the package git first."),
    (r"(docker\.io|registry).*(not found|denied)|manifest unknown|pull access denied",
     "This image or tag does not exist. Use the images from FACTS."),
    (r"asks a question", "After FROM, add: ENV DEBIAN_FRONTEND=noninteractive"),
    (r"EACCES|permission denied|are you root", "This step needs root. It must come before the USER line."),
    (r"cannot find (module|package) ['\"][^/.'\"]",
     "A library is missing in the final stage. Copy the dependency files there and run the install command."),
    (r"No module named|ModuleNotFoundError|could not import module|cannot find module",
     "Copy the whole project with COPY . . so every file keeps its folder. If FACTS has a build command, run it. "
     "The start command must be the one from FACTS."),
    (r"ENOENT|could not resolve entry|no such file or directory|could not open",
     "A file is missing at this step. Use COPY . . before it, so all project files are there."),
    (r"\\r|\^M|bad interpreter", "A script has Windows line endings. Add: RUN sed -i 's/\\r$//' <script>"),
]


def look_up(problem: str, limit: int = 2) -> list[str]:
    """Known fixes for an error, most specific first."""
    return [fix for pattern, fix in FIXES if re.search(pattern, problem, re.IGNORECASE)][:limit]
