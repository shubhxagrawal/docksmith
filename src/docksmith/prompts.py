"""Every word we send to the model, in one place, so prompts are easy to read, change and compare."""

from __future__ import annotations

import json
from typing import Literal

from pydantic import BaseModel, Field, create_model

from .scanner import ProjectFacts

SYSTEM = """You are an expert at writing Dockerfiles. You get facts about one project and write one Dockerfile for it.

Rules:
- Use the images, the install command, the build command and the start command exactly as written in FACTS.
- COPY only files that are listed in FILES. Do not invent files.
- Copy the dependency files and install them first. After that, use COPY . . for all other files, so nothing is missing.
- If FACTS has a build command, use two stages: build in the first stage, then copy only the result into the final stage.
- EXPOSE the port from FACTS. The app must listen on 0.0.0.0.
- Install system packages and dependencies before the USER line, because they need root."""


# Few-shot prompting: a small model copies a good example more reliably than it follows a list of rules.
# The examples use languages that no test project uses, so they cannot give away an answer.
ONE_STAGE = ("""FACTS
Language: perl 5.40
Image: perl:5.40-slim
Dependency files: cpanfile
Install command: cpanm --notest --installdeps .
Port: 3100
Start command: perl app.pl daemon -l http://0.0.0.0:3100
End the Dockerfile with these lines:
RUN useradd --create-home app
USER app
EXPOSE 3100
CMD ["perl", "app.pl", "daemon", "-l", "http://0.0.0.0:3100"]

FILES
app.pl
cpanfile
templates/index.html""", """```dockerfile
FROM perl:5.40-slim
WORKDIR /app
COPY cpanfile ./
RUN cpanm --notest --installdeps .
COPY . .
RUN useradd --create-home app
USER app
EXPOSE 3100
CMD ["perl", "app.pl", "daemon", "-l", "http://0.0.0.0:3100"]
```""")

TWO_STAGES = ("""FACTS
Language: csharp 9.0
First stage: FROM mcr.microsoft.com/dotnet/sdk:9.0 AS build, with WORKDIR /src
Final stage: FROM mcr.microsoft.com/dotnet/aspnet:9.0
Dependency files: Shop.csproj
Install command: dotnet restore
Build command: dotnet publish -c Release -o /out
Build result: /out
Port: 3100
Start command: dotnet Shop.dll
End the Dockerfile with these lines:
COPY --from=build /out ./
USER app
EXPOSE 3100
CMD ["dotnet", "Shop.dll"]

FILES
Program.cs
Shop.csproj""", """```dockerfile
FROM mcr.microsoft.com/dotnet/sdk:9.0 AS build
WORKDIR /src
COPY Shop.csproj ./
RUN dotnet restore
COPY . .
RUN dotnet publish -c Release -o /out

FROM mcr.microsoft.com/dotnet/aspnet:9.0
WORKDIR /app
COPY --from=build /out ./
USER app
EXPOSE 3100
CMD ["dotnet", "Shop.dll"]
```""")

EDIT_EXAMPLES = "\n".join(json.dumps(example) for example in (
    {"cause": "The build needs curl, which is not installed.", "edits": [
        {"target": "RUN make download", "action": "insert_before",
         "text": "RUN apt-get update && apt-get install -y curl && rm -rf /var/lib/apt/lists/*"}]},
    {"cause": "The project has no setup.sh.", "edits": [{"target": "COPY setup.sh .", "action": "delete", "text": ""}]},
))


class Analysis(BaseModel):
    """What we ask the model for when our own rules do not know the language."""

    language: str = Field(description="Programming language, for example haskell")
    base_image: str = Field(description="The official Docker Hub image made for this language, with a version tag, "
                                        "for example haskell:9.10-slim. Never plain ubuntu or debian")
    install_command: str = Field(description="Command that installs the libraries of this project, for example cabal update. "
                                             "Not the language itself. Empty if there are no libraries")
    build_command: str = Field(description="Command that compiles the project, for example cabal build. Empty if the "
                                           "language does not need it")
    start_command: str = Field(description="One command that starts the app. No cd and no &&")
    port: int = Field(description="Port the app listens on, or 0 if it is not a web app")


def repair_schema(dockerfile: str) -> type[BaseModel]:
    """Build the answer format for one repair: a cause, then up to four small edits.

    `target` may only be one of the lines that are really in this Dockerfile. Ollama enforces that
    while the model writes, so an edit can never point at a line that does not exist.

    Two earlier versions failed in tests. Asking for the whole Dockerfile inside JSON made the model turn
    the Dockerfile itself into JSON. Asking for line numbers gave the right fix in the wrong place.
    """
    lines = tuple(dict.fromkeys(ln for ln in dockerfile.splitlines() if ln.strip()))
    edit = create_model(
        "Edit",
        target=(Literal[lines], Field(description="The existing line to change")),
        action=(Literal["replace", "delete", "insert_before", "insert_after"], ...),
        text=(str, Field(max_length=300, description="The new Dockerfile line. Empty for delete")),
    )
    return create_model(
        "Repair",
        cause=(str, Field(max_length=200, description="What went wrong, in one short sentence")),
        edits=(list[edit], Field(min_length=1, max_length=4)),
    )


def describe(facts: ProjectFacts) -> str:
    """The FACTS and FILES part of the prompt."""
    lines = [f"Language: {facts.stack}" + (f" {facts.version}" if facts.version else "")]
    if facts.framework:
        lines.append(f"Framework: {facts.framework}")
    if facts.dependencies:
        lines.append(f"Libraries: {', '.join(facts.dependencies[:25])}")
    if facts.build_image:
        lines.append(f"First stage: FROM {facts.build_image} AS build, with WORKDIR /src")
        lines.append(f"Final stage: FROM {facts.run_image}")
    elif facts.run_image:
        lines.append(f"Image: {facts.run_image}")
    if facts.setup:
        lines.append("Put these lines right after WORKDIR:\n" + "\n".join(facts.setup))
    if facts.manifests:
        lines.append(f"Dependency files: {', '.join(facts.manifests)}")
    if facts.install:
        lines.append(f"Install command: {facts.install}")
    if facts.build:
        lines.append(f"Build command: {facts.build}")
    if facts.compile:
        lines.append(f"Compile command, after COPY . .: {facts.compile}")
    if facts.output:
        where = facts.output if facts.output.startswith("/") else f"/src/{facts.output}"
        lines.append(f"Build result: {where}")
    if facts.stack == "node" and facts.build and facts.start:
        lines.append(f"In the final stage, copy the dependency files again and run: {facts.production_install}")
    if facts.port:
        lines.append(f"Port: {facts.port}")
    if facts.start:
        lines.append(f"Start command: {facts.start}")
    if ending := last_lines(facts):
        lines.append("End the Dockerfile with these lines:\n" + "\n".join(ending))

    shown = facts.files[:40]
    more = f"\n(and {len(facts.files) - len(shown)} more)" if len(facts.files) > len(shown) else ""
    text = "FACTS\n" + "\n".join(lines) + "\n\nFILES\n" + "\n".join(shown) + more
    for name, content in facts.excerpts.items():
        text += f"\n\nCONTENT OF {name}\n{content}"
    return text


def last_lines(facts: ProjectFacts) -> list[str]:
    """The end of the file follows from the facts, so the model does not have to invent it."""
    if facts.is_static_site:
        source = f"--from=build /src/{facts.output}" if facts.output else "."
        return [f"COPY {source} /usr/share/nginx/html", f"EXPOSE {facts.port}"]
    if not facts.start or not facts.run_image:
        return []
    lines = []
    if facts.build_image and facts.output:  # bring the result of the first stage over
        source = facts.output if facts.output.startswith("/") else f"/src/{facts.output}"
        target = {"java": "app.jar", "go": facts.output}.get(facts.stack, f"./{facts.output}")
        lines.append(f"COPY --from=build {source} {target}")
    lines += facts.user_setup
    if facts.port:
        lines.append(f"EXPOSE {facts.port}")
    return [*lines, facts.command_line]


def write_messages(facts: ProjectFacts) -> list[dict]:
    """The rules, one finished example that has the same shape as this project, then the project itself."""
    ask = "\n\nWrite the Dockerfile. Reply with one ```dockerfile block and nothing else."
    question, answer = TWO_STAGES if facts.build_image else ONE_STAGE
    return [{"role": "system", "content": SYSTEM},
            {"role": "user", "content": question + ask},
            {"role": "assistant", "content": answer},
            {"role": "user", "content": describe(facts) + ask}]


def analyse_messages(facts: ProjectFacts) -> list[dict]:
    ask = "Read the project and fill in the JSON. Use only commands that work inside a Linux container."
    return [{"role": "system", "content": "You read a software project and work out how to run it."},
            {"role": "user", "content": f"{describe(facts)}\n\n{ask}"}]


def repair_messages(facts: ProjectFacts, dockerfile: str, stage: str, problem: str, hints: list[str],
                    tried: list[str]) -> list[dict]:
    """Show the model its own Dockerfile, the exact error and any known fix, and ask for edits."""
    text = f"{describe(facts)}\n\nThis Dockerfile does not work yet:\n\n{dockerfile}\n"
    text += f"PROBLEM ({stage})\n{problem}\n"
    for hint in hints:
        text += f"KNOWN FIX: {hint}\n"
    if tried:
        text += "\nALREADY TRIED, did not help:\n" + "\n".join(f"- {t}" for t in tried) + "\n"
    text += "\nAnswer as JSON: the cause in one sentence, then the smallest edits that fix it.\nExamples:\n" + EDIT_EXAMPLES
    return [{"role": "system", "content": SYSTEM}, {"role": "user", "content": text}]


def rewrite_messages(facts: ProjectFacts, dockerfile: str, stage: str, problem: str, hints: list[str]) -> list[dict]:
    """Plan B, if the edits changed nothing: ask for the whole file as plain text."""
    text = f"{describe(facts)}\n\nThis Dockerfile does not work:\n\n{dockerfile}\n\nPROBLEM ({stage})\n{problem}\n"
    text += "".join(f"KNOWN FIX: {hint}\n" for hint in hints)
    text += "\nWrite the corrected Dockerfile. Reply with one ```dockerfile block and nothing else."
    return [{"role": "system", "content": SYSTEM}, {"role": "user", "content": text}]
