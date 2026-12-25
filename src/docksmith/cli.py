"""The command line. All the real work happens in pipeline.py, this file only asks and prints."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from typing import Annotated

import psutil
import typer
from rich.console import Console
from rich.markup import escape
from rich.prompt import Prompt
from rich.syntax import Syntax
from rich.table import Table

from . import docker_runner, linter
from .llm import LocalModel, ModelError
from .pipeline import DEFAULT_MODEL, Attempt, Session, run
from .scanner import ProjectFacts, scan

app = typer.Typer(help="Write, test and repair Dockerfiles with a language model on your own computer.",
                  no_args_is_help=True, add_completion=False)
console = Console()

Folder = Annotated[Path, typer.Argument(help="The project folder", exists=True, file_okay=False)]


@app.command()
def generate(
    folder: Folder = Path("."),
    model: Annotated[str, typer.Option("--model", "-m", envvar="DOCKSMITH_MODEL", help="An Ollama model")] = DEFAULT_MODEL,
    yes: Annotated[bool, typer.Option("--yes", "-y", help="Build every version without asking")] = False,
    no_build: Annotated[bool, typer.Option("--no-build", help="Only check the text, never run Docker")] = False,
    repairs: Annotated[int, typer.Option(help="How many times the model may fix its Dockerfile")] = 3,
    overwrite: Annotated[bool, typer.Option("--overwrite", help="Replace an existing Dockerfile")] = False,
    keep_model: Annotated[bool, typer.Option("--keep-model", help="Keep the model in memory while Docker builds. "
                                                                  "Faster, but needs more than 8 GB of RAM")] = False,
) -> None:
    """Write a Dockerfile for a project, test it, and repair it until it works."""
    if not no_build and not docker_runner.docker_ready():
        _stop("Docker is not running. Start Docker Desktop, or add --no-build to only check the text.")
    try:
        session = Session(folder, LocalModel(model), max_repairs=repairs, free_memory=not keep_model)
    except ValueError as err:
        _stop(str(err))
    allowed = {"all": yes}

    def may_build(attempt: Attempt) -> bool:
        if no_build:
            return False
        if allowed["all"]:
            return True
        console.print("\nBuilding runs the RUN lines above inside Docker. They were written by the model.")
        answer = Prompt.ask("Build and test it? [bold]y[/] = yes, [bold]a[/] = yes to all versions, [bold]n[/] = no",
                            choices=["y", "a", "n"], default="y", show_choices=False, console=console)
        allowed["all"] = answer == "a"
        return answer != "n"

    def report(step: str, attempt: Attempt | None) -> None:
        if step == "analyse":
            _print_facts(session.facts)
        elif step == "write":
            console.print(f"\n[bold]Writing[/] with {escape(model)} on this computer. This can take a minute without a GPU.")
        elif step == "checked":
            _print_attempt(attempt)
        elif step == "build":
            console.print("\n[bold]Building and starting[/] the image. The first build downloads the base image.")
        elif step == "tested":
            _print_test(attempt)
        elif step == "repair":
            console.print(f"\n[bold]Repairing[/], try {len(session.attempts)} of {repairs}")

    try:
        final = run(session, may_build, report, on_step=lambda step: console.print(step[:110], style="dim", markup=False,
                                                                                   highlight=False))
    except (ModelError, docker_runner.DockerError) as err:
        _stop(str(err))
    finally:
        if not no_build:
            session.clean_up()

    if final.problem:
        stage, problem = final.problem
        console.print(f"\n[red]No working Dockerfile after {len(session.attempts)} attempts.[/] Nothing was saved. "
                      f"The last version still fails at: {escape(stage)}")
        console.print(problem, markup=False, highlight=False)
        raise typer.Exit(1)
    saved = session.save(overwrite)
    state = "[green]Tested and working.[/]" if final.works else "[yellow]Not tested with Docker yet.[/]"
    console.print(f"\n{state} Saved {', '.join(path.name for path in saved)} in {escape(str(session.facts.root))}")
    if saved[0].name != "Dockerfile":
        console.print("Your own Dockerfile was kept. Use --overwrite to replace it.")


@app.command("scan")
def scan_command(folder: Folder = Path(".")) -> None:
    """Show what DockSmith can read from a project. Uses no AI."""
    try:
        _print_facts(scan(folder))
    except ValueError as err:
        _stop(str(err))


@app.command("check")
def check_command(folder: Folder = Path(".")) -> None:
    """Check the Dockerfile that a project already has. Uses no AI."""
    path = folder / "Dockerfile"
    if not path.exists():
        _stop(f"There is no Dockerfile in {folder.resolve()}")
    issues = linter.check(path.read_text(encoding="utf-8"), scan(folder))
    _print_issues(issues)
    if any(i.fix for i in issues):
        console.print("[dim]Rules can fix some of these for certain. docksmith generate does that by itself.[/]")
    if any(i.level == "error" for i in issues):
        raise typer.Exit(1)


@app.command()
def doctor(model: Annotated[str, typer.Option("--model", "-m", envvar="DOCKSMITH_MODEL")] = DEFAULT_MODEL) -> None:
    """Check that Docker, Ollama and the model are ready on this computer."""
    fine = True

    def line(ok: bool, name: str, text: str) -> None:
        nonlocal fine
        fine = fine and ok
        console.print(f"{'[green]ok[/]     ' if ok else '[red]missing[/]'} [bold]{name}[/]  {escape(text)}")

    memory = psutil.virtual_memory()
    console.print(f"        [bold]Memory[/]  {memory.available / 1e9:.1f} GB free of {memory.total / 1e9:.1f} GB")
    if memory.available < 3.5e9:
        console.print("        [yellow]The default model needs about 3 GB. If it is slow, close some programs or browser tabs.[/]")
    docker = docker_runner.docker_ready()
    line(docker, "Docker", "running" if docker else "Install or start Docker Desktop: https://docs.docker.com/desktop/")
    try:
        installed = LocalModel(model).installed_models()
        line(True, "Ollama", "running")
        have = model in installed or f"{model}:latest" in installed
        line(have, "Model", f"{model} is ready" if have else f"Run: ollama pull {model}")
    except ModelError:
        line(False, "Ollama", "Install or start Ollama: https://ollama.com/download")
    if not fine:
        raise typer.Exit(1)
    console.print("\nEverything is ready. Try: docksmith generate path/to/project")


@app.command()
def web(port: Annotated[int, typer.Option(help="Port for the page")] = 8501) -> None:
    """Open the web page. It only runs on this computer."""
    page = Path(__file__).with_name("web.py")
    options = [f"--server.port={port}", "--server.address=127.0.0.1", "--browser.gatherUsageStats=false",
               "--theme.primaryColor=#0F766E", "--client.toolbarMode=minimal"]
    try:
        subprocess.run([sys.executable, "-m", "streamlit", "run", str(page), *options], check=False)
    except KeyboardInterrupt:
        pass


# --- Printing ---------------------------------------------------------------------------------


def _stop(message: str) -> None:
    console.print(f"[red]{escape(message)}[/]")
    raise typer.Exit(2)


def fact_rows(facts: ProjectFacts) -> list[tuple[str, str, str]]:
    """Name, value and source of every fact. The web page shows the same table."""
    rows = [("Language", f"{facts.stack} {facts.version or ''}".strip(), facts.sources.get("version", ""))]
    for label, name in (("Framework", "framework"), ("Image", "image"), ("Install", "install"), ("Build", "build"),
                        ("Compile", "compile"), ("Start", "start"), ("Port", "port")):
        value = getattr(facts, name)
        if value is not None:
            rows.append((label, str(value), facts.sources.get(name, "dependency list" if name == "framework" else "")))
    return rows


def _print_facts(facts: ProjectFacts) -> None:
    table = Table(title=f"Facts about {facts.root.name}", title_justify="left", box=None, padding=(0, 2, 0, 0))
    table.add_column("What", style="bold")
    table.add_column("Value")
    table.add_column("Found in", style="dim")
    for row in fact_rows(facts):
        table.add_row(*(escape(cell) for cell in row))
    console.print(table)


def _print_attempt(attempt: Attempt) -> None:
    if attempt.number > 1:
        if attempt.cause:
            console.print(f"[bold]Cause:[/] {escape(attempt.cause)}")
        for change in attempt.fix.splitlines():
            console.print(change, style="green" if change.startswith("+") else "red", markup=False, highlight=False)
    else:
        console.print(Syntax(attempt.dockerfile, "docker", theme="ansi_dark", word_wrap=True))
    console.print(f"[dim]Written in {attempt.model_seconds:.0f} seconds, {attempt.tokens_out} tokens[/]")
    for message in attempt.auto_fixed:
        console.print(f"[green]fixed by a rule[/] {escape(message)}")
    _print_issues(attempt.issues)


def _print_issues(issues: list[linter.Issue]) -> None:
    if not issues:
        console.print("[green]All checks passed.[/]")
    for issue in issues:
        color = "red" if issue.level == "error" else "yellow"
        console.print(f"[{color}]{issue.level}[/] {escape(str(issue))} [dim]({issue.rule})[/]")


def _print_test(attempt: Attempt) -> None:
    if not attempt.build.ok:
        console.print(f"[red]The build failed[/] after {attempt.build.seconds:.0f} seconds.")
        console.print(attempt.build.error, markup=False, highlight=False)
        return
    console.print(f"[green]Built[/] in {attempt.build.seconds:.0f} seconds, {attempt.build.size_mb:.0f} MB.")
    color = "green" if attempt.run.ok else "red"
    console.print(f"[{color}]{escape(attempt.run.message)}[/]")
    if not attempt.run.ok and attempt.run.logs:
        console.print(attempt.run.logs, markup=False, highlight=False)


if __name__ == "__main__":
    app()
