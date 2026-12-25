import json

import pytest

from docksmith import pipeline, prompts
from docksmith.docker_runner import BuildResult, DockerError, RunResult, _stop_if_docker_is_down, explain_failure
from docksmith.knowledge import look_up
from docksmith.pipeline import Session, apply_edits, extract_dockerfile, run

GOOD = """FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .
RUN useradd --create-home app
USER app
EXPOSE 5000
CMD ["gunicorn", "--bind", "0.0.0.0:5000", "app:app"]
"""
PIP_LOG = """#7 [4/5] RUN pip install -r requirements.txt
#7 1.5 Collecting psycopg2
#7 3.4   error: subprocess-exited-with-error
#7 3.4   Error: pg_config executable not found.
#7 3.4   pg_config is required to build psycopg2 from source.
#7 3.7 [notice] A new release of pip is available
#7 3.7 error: subprocess-exited-with-error
#7 ERROR: process "/bin/sh -c pip install -r requirements.txt" did not complete successfully: exit code: 1
------
 > [4/5] RUN pip install -r requirements.txt:
------
ERROR: failed to solve: process "/bin/sh -c pip install -r requirements.txt" did not complete successfully: exit code: 1"""


@pytest.fixture
def folder(project):
    return project({"requirements.txt": "flask\ngunicorn\n", "app.py": "app = Flask(__name__)\n"})


@pytest.fixture
def docker(monkeypatch):
    """Replace Docker. Each test decides which builds succeed."""
    builds: list[BuildResult] = []
    seen: list[str] = []

    def fake_build(folder, dockerfile, ignore, tag, on_step=None):
        seen.append(dockerfile)
        return builds.pop(0)

    monkeypatch.setattr(pipeline.docker_runner, "build", fake_build)
    monkeypatch.setattr(pipeline.docker_runner, "try_run", lambda tag, port: RunResult(True, "answered"))
    return builds, seen


def edit(target, action, text=""):
    return json.dumps({"cause": "because", "edits": [{"target": target, "action": action, "text": text}]})


def silent(*_):
    return None


def test_works_on_the_first_try(folder, fake_model, docker):
    docker[0].append(BuildResult(True, 1.0))
    model = fake_model(f"```dockerfile\n{GOOD}```")
    final = run(Session(folder, model), lambda _: True, silent)
    assert final.works
    assert final.dockerfile == GOOD
    assert model.unloaded == 1  # memory is freed before the build


def test_build_error_is_sent_back_and_repaired(folder, fake_model, docker):
    docker[0].extend([BuildResult(False, 1.0, "Error: pg_config executable not found."), BuildResult(True, 1.0)])
    line = "RUN apt-get update && apt-get install -y libpq-dev"
    model = fake_model(GOOD, edit("RUN pip install --no-cache-dir -r requirements.txt", "insert_before", line))
    final = run(Session(folder, model), lambda _: True, silent)
    assert final.works and final.number == 2
    assert final.fix == f"+ {line}"
    question = model.questions[1][-1]["content"]
    assert "pg_config executable not found" in question
    assert "KNOWN FIX" in question and "libpq-dev" in question


def test_certain_mistakes_never_reach_docker_or_the_model(folder, fake_model, docker):
    docker[0].append(BuildResult(True, 1.0))
    model = fake_model(GOOD.replace("0.0.0.0", "127.0.0.1"))
    final = run(Session(folder, model), lambda _: True, silent)
    assert final.works and final.number == 1
    assert len(final.auto_fixed) == 1 and "127.0.0.1" in final.written
    assert docker[1] == [GOOD]
    assert len(model.questions) == 1


def test_nothing_is_built_without_permission(folder, fake_model, docker):
    final = run(Session(folder, fake_model(GOOD)), lambda _: False, silent)
    assert docker[1] == []
    assert not final.works and final.problem is None


def test_gives_up_after_the_last_repair(folder, fake_model, docker):
    docker[0].extend([BuildResult(False, 1.0, "boom")] * 3)
    answers = [GOOD, edit("WORKDIR /app", "replace", "WORKDIR /one"), edit("WORKDIR /app", "replace", "WORKDIR /two")]
    session = Session(folder, fake_model(*answers), max_repairs=2)
    final = run(session, lambda _: True, silent)
    assert final.problem == ("docker build", "boom")
    assert len(session.attempts) == 3


def test_an_edit_that_does_not_help_is_undone(folder, fake_model, docker):
    docker[0].extend([BuildResult(False, 1.0, "same")] * 2 + [BuildResult(True, 1.0)])
    model = fake_model(GOOD, edit("WORKDIR /app", "replace", "WORKDIR /one"),
                       edit("WORKDIR /app", "insert_after", "RUN fix"))
    final = run(Session(folder, model), lambda _: True, silent)
    assert final.works
    assert "WORKDIR /one" not in final.dockerfile
    assert "ALREADY TRIED" in model.questions[2][-1]["content"]


def test_unusable_edits_fall_back_to_a_full_rewrite(folder, fake_model, docker):
    docker[0].extend([BuildResult(False, 1.0, "boom"), BuildResult(True, 1.0)])
    better = GOOD.replace("/app\n", "/srv\n")
    final = run(Session(folder, fake_model(GOOD, "not json", f"```\n{better}```")), lambda _: True, silent)
    assert final.works
    assert final.dockerfile == better


def test_model_is_asked_for_facts_only_when_rules_do_not_know(project, fake_model):
    guess = {"language": "Lua", "base_image": "nickblah/lua:5.4", "install_command": "", "build_command": "",
             "start_command": "lua main.lua", "port": 0}
    session = Session(project({"main.lua": "print(1)"}), fake_model(json.dumps(guess)))
    assert session.analyse()
    assert (session.facts.start, session.facts.sources["start"]) == ("lua main.lua", "guess by the model")


def test_save_keeps_an_existing_dockerfile(folder, fake_model, docker):
    (folder / "Dockerfile").write_text("mine")
    session = Session(folder, fake_model(GOOD))
    session.write()
    assert [p.name for p in session.save()] == ["Dockerfile.docksmith", ".dockerignore"]
    assert (folder / "Dockerfile").read_text() == "mine"
    assert session.save(overwrite=True)[0].name == "Dockerfile"
    assert (folder / "Dockerfile").read_text() == GOOD


def edits(dockerfile, *changes):
    schema = prompts.repair_schema(dockerfile)
    raw = {"cause": "x", "edits": [{"target": t, "action": a, "text": n} for t, a, n in changes]}
    return apply_edits(dockerfile, schema.model_validate(raw).edits)


def test_edits_can_only_point_at_real_lines():
    with pytest.raises(ValueError):
        edits("FROM a\nRUN b\n", ("RUN invented", "delete", ""))


def test_edits_never_break_the_first_line():
    assert edits("FROM a\nRUN b\n", ("FROM a", "insert_before", "RUN first")) == "FROM a\nRUN first\nRUN b\n"
    assert edits("FROM a\nRUN b\n", ("FROM a", "delete", "")) == "FROM a\nRUN b\n"


def test_edits_that_are_not_instructions_are_ignored():
    assert edits("FROM a\nRUN b\n", ("RUN b", "replace", "Install the package")) == "FROM a\nRUN b\n"


@pytest.mark.parametrize("answer", [
    "FROM a\nCMD b",
    "```dockerfile\nFROM a\nCMD b\n```",
    "Sure! Here it is:\n```\nFROM a\nCMD b\n```\nHope this helps.",
    "```Dockerfile\nFROM a\n\nCMD b",  # cut off before the closing fence
])
def test_extract_dockerfile_from_a_talkative_answer(answer):
    assert extract_dockerfile(answer) == "FROM a\nCMD b\n"


def test_the_real_cause_is_found_in_a_long_log():
    text = explain_failure(PIP_LOG)
    assert "pg_config executable not found" in text
    assert "notice" not in text and "subprocess-exited" not in text
    assert look_up(text)[0].endswith("build-essential libpq-dev && rm -rf /var/lib/apt/lists/*")


def test_missing_image_is_explained():
    log = "#2 [internal] load metadata\n#2 ERROR: x\nERROR: failed to solve: docker.io/library/openjdk:99: not found"
    assert "openjdk:99: not found" in explain_failure(log)


def test_a_static_page_needs_no_model(project, fake_model):
    session = Session(project({"index.html": "<h1>hi</h1>"}), fake_model())
    session.analyse()
    assert session.write().dockerfile == "FROM nginx:stable-alpine\nCOPY . /usr/share/nginx/html\nEXPOSE 80\n"
    assert session.current.errors == []


def test_a_docker_problem_is_never_blamed_on_the_dockerfile():
    with pytest.raises(DockerError, match="Docker Desktop is running"):
        _stop_if_docker_is_down("ERROR: failed to connect to the docker API at npipe:////./pipe/docker_engine")
    with pytest.raises(DockerError, match="full"):
        _stop_if_docker_is_down("write /var/lib/docker/x: no space left on device")
    _stop_if_docker_is_down("ERROR: process did not complete successfully: exit code: 1")
