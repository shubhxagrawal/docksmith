import json

import pytest

from docksmith.linter import auto_fix, check, parse
from docksmith.scanner import scan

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


@pytest.fixture
def flask(project):
    return scan(project({"requirements.txt": "flask\ngunicorn\n", "app.py": "app = Flask(__name__)\n",
                         ".python-version": "3.11"}))


@pytest.fixture
def node(project):
    package = {"scripts": {"start": "node server.js"}, "engines": {"node": ">=20"}}
    return scan(project({"package.json": json.dumps(package), "server.js": ""}))


def rules(text, facts, level="error"):
    return [i.rule for i in check(text, facts) if i.level == level]


def test_a_good_dockerfile_passes_every_rule(flask):
    assert check(GOOD, flask) == []


@pytest.mark.parametrize(("old", "new", "rule"), [
    ("FROM python:3.12-slim\n", "", "starts-with-from"),
    ("python:3.12-slim", "python:3.8-slim", "version-too-old"),
    ("COPY requirements.txt .", "COPY poetry.lock .", "file-exists"),
    ("COPY requirements.txt .", "COPY ../secret .", "inside-project"),
    ("COPY requirements.txt .", "COPY requirements.txt . || true", "copy-is-not-shell"),
    ("COPY . .\n", "", "code-copied"),
    ("RUN useradd --create-home app\n", "", "user-exists"),
    ("EXPOSE 5000", "EXPOSE 8080", "right-port"),
    ("0.0.0.0:5000", "127.0.0.1:5000", "reachable"),
    ("WORKDIR /app", "Here is your file:", "valid-instruction"),
    ("WORKDIR /app", "RUN apt-get install -y curl", "apt-update"),
    ("WORKDIR /app", "RUN apk add curl", "right-tool"),
    ("WORKDIR /app", "COPY .env .", "no-secrets"),
])
def test_each_mistake_is_found(flask, old, new, rule):
    broken = GOOD.replace(old, new)
    assert broken != GOOD
    assert rule in rules(broken, flask)


def test_root_steps_must_come_before_user(flask):
    text = GOOD.replace("EXPOSE", "RUN apt-get update && apt-get install -y curl\nEXPOSE")
    assert rules(text, flask) == ["needs-root"]


def test_advice_does_not_block(flask):
    text = GOOD.replace("RUN useradd --create-home app\nUSER app\n", "")
    assert rules(text, flask) == []
    assert rules(text, flask, "advice") == ["non-root"]


def test_old_node_image(node):
    text = 'FROM node:14\nCOPY . .\nRUN npm install\nUSER node\nCMD ["node", "server.js"]\n'
    assert rules(text, node) == ["version-too-old"]


def test_npm_ci_needs_a_lock_file(node):
    text = 'FROM node:24-alpine\nCOPY . .\nRUN npm ci\nUSER node\nCMD ["node", "server.js"]\n'
    assert rules(text, node) == ["lock-file"]


def test_build_needs_development_packages(node):
    text = ('FROM node:24-alpine AS build\nCOPY . .\nRUN npm install --omit=dev\nRUN npm run build\n'
            'FROM nginx:stable-alpine\nCOPY --from=build /dist /usr/share/nginx/html\n')
    assert rules(text, node) == ["dev-dependencies"]


def test_copy_from_a_stage_that_does_not_exist(node):
    text = 'FROM node:24-alpine\nCOPY --from=builder /x /x\nUSER node\nCMD ["node", "server.js"]\n'
    assert rules(text, node) == ["stage-exists"]


def test_parser_joins_lines_and_skips_comments():
    steps = parse("# note\nFROM a\nRUN one && \\\n  # why\n  two\nCOPY <<EOF /x\nhello\nEOF\nCMD x\n")
    assert [(s.op, s.args) for s in steps] == [
        ("FROM", "a"), ("RUN", "one && two"), ("COPY", "<<EOF /x"), ("CMD", "x")]


@pytest.mark.parametrize(("old", "new"), [
    ("python:3.12-slim", "python:3.8-slim"),
    ("COPY requirements.txt .\n", ""),
    ("COPY . .\n", ""),
    ("COPY . .\n", "COPY . .\nCOPY nginx.conf /etc/\n"),
    ("COPY . .\n", "COPY . .\nCOPY .env ./\n"),
    ("RUN useradd --create-home app\n", ""),
    ("RUN useradd --create-home app\n", "RUN adduser -D app\n"),
    ("EXPOSE 5000", "EXPOSE 8080"),
    ("0.0.0.0:5000", "127.0.0.1:5000"),
    ('CMD ["gunicorn", "--bind", "0.0.0.0:5000", "app:app"]\n', ""),
    ('"app:app"', '"wrong.py"'),
])
def test_certain_mistakes_are_fixed_without_the_model(flask, old, new):
    broken = GOOD.replace(old, new)
    fixed, done = auto_fix(broken, flask)
    assert done
    assert rules(fixed, flask) == []


def test_auto_fix_leaves_a_good_file_alone(flask):
    assert auto_fix(GOOD, flask) == (GOOD, [])


def test_order_in_a_two_stage_build(project):
    package = {"scripts": {"build": "vite build"}, "devDependencies": {"vite": "6"}}
    facts = scan(project({"package.json": json.dumps(package), "package-lock.json": "{}", "index.html": "",
                          "src/a.js": ""}))
    text = ("FROM node:24-alpine AS build\nWORKDIR /src\nCOPY package.json ./\nRUN npm ci --only=production\n"
            "COPY src ./src\nRUN npm run build\nFROM nginx:stable-alpine\nCOPY --from=build /src/dist /usr/share/nginx/html\n")
    fixed, done = auto_fix(text, facts)
    assert len(done) == 3
    lines = fixed.splitlines()
    order = ["COPY package.json package-lock.json ./", "RUN npm ci", "COPY . .", "RUN npm run build"]
    assert [ln for ln in lines if ln in order] == order


def test_user_moves_behind_the_steps_that_need_root(flask):
    early = "RUN useradd app\nUSER app\nRUN apt-get update && apt-get install -y curl"
    text = GOOD.replace("USER app\n", "").replace("WORKDIR /app", early)
    fixed, _ = auto_fix(text, flask)
    assert fixed.splitlines()[-2:] == ["USER app", 'CMD ["gunicorn", "--bind", "0.0.0.0:5000", "app:app"]']


def test_compiled_node_server_keeps_its_libraries(project):
    package = {"scripts": {"build": "tsc", "start": "node dist/a.js"}, "dependencies": {"koa": "2"}}
    facts = scan(project({"package.json": json.dumps(package), "package-lock.json": "{}", "src/a.ts": ""}))
    text = ("FROM node:24-alpine AS build\nWORKDIR /src\nCOPY . .\nRUN npm ci\nRUN npm run build\n"
            "FROM node:24-alpine\nWORKDIR /app\nCOPY --from=build /src/dist ./dist\nUSER node\nCMD [\"node\", \"dist/a.js\"]\n")
    assert rules(text, facts) == ["libraries-in-final-stage"]
    fixed, _ = auto_fix(text, facts)
    assert "RUN npm ci --omit=dev\nUSER node" in fixed
    assert rules(text.replace("/src/dist ./dist", "/src ./"), facts) == []


def test_nginx_must_start_as_root(node):
    text = "FROM nginx:stable-alpine\nCOPY . /usr/share/nginx/html\nRUN adduser -D app\nUSER app\n"
    assert rules(text, node) == ["nginx-needs-root"]
    assert "USER" not in auto_fix(text, node)[0]


def test_plain_ubuntu_must_not_ask_questions(flask):
    text = "FROM ubuntu:24.04\nRUN apt-get update && apt-get install -y python3\nCOPY . .\nCMD [\"python3\", \"app.py\"]\n"
    assert rules(text, flask) == ["asks-questions"]
    assert auto_fix(text, flask)[0].splitlines()[1] == "ENV DEBIAN_FRONTEND=noninteractive"


def test_an_ending_that_was_written_twice(flask):
    start, end = GOOD.split("RUN useradd")[0], "RUN useradd" + GOOD.split("RUN useradd")[1]
    text = start + end.replace("RUN useradd --create-home app\n", "") + end
    assert "repeated-line" in rules(text, flask)
    assert auto_fix(text, flask)[0] == GOOD


def test_single_files_must_keep_their_folder(project):
    facts = scan(project({"pom.xml": "<java.version>21</java.version>", "src/main/java/A.java": "", "src/main/B.java": ""}))
    text = ("FROM maven:3.9-eclipse-temurin-21 AS build\nWORKDIR /src\nCOPY pom.xml ./\nCOPY src/main/java/A.java ./\n"
            "COPY src/main/B.java ./\nRUN mvn -B package\nFROM eclipse-temurin:21-jre\n"
            "COPY --from=build /src/target/*.jar app.jar\nRUN useradd app\nUSER app\nCMD [\"java\", \"-jar\", \"app.jar\"]\n")
    fixed, _ = auto_fix(text, facts)
    assert fixed.count("COPY . .") == 1
    assert "A.java" not in fixed and rules(fixed, facts) == []


def test_java_package_called_example_is_not_skipped(project):
    facts = scan(project({"pom.xml": "<java.version>21</java.version>", "src/main/java/com/example/A.java": ""}))
    text = ("FROM maven:3.9-eclipse-temurin-21 AS build\nCOPY pom.xml ./\nRUN mvn -B package\nFROM eclipse-temurin:21-jre\n"
            "COPY --from=build /target/*.jar app.jar\nRUN useradd app\nUSER app\nCMD [\"java\", \"-jar\", \"app.jar\"]\n")
    assert rules(text, facts) == ["copy-before-build"]


def test_user_is_created_after_the_switch(flask):
    text = GOOD.replace("RUN useradd --create-home app\nUSER app\n", "USER app\nRUN useradd --create-home app\n")
    assert auto_fix(text, flask)[0].count("useradd") == 1
    assert rules(auto_fix(text, flask)[0], flask) == []


def test_jar_file_gets_the_name_that_cmd_uses(project):
    facts = scan(project({"pom.xml": "<java.version>21</java.version>", "src/main/java/A.java": ""}))
    text = ("FROM maven:3.9-eclipse-temurin-21 AS build\nCOPY . .\nRUN mvn -B package\nFROM eclipse-temurin:21-jre\n"
            "COPY --from=build /target/*.jar ./\nRUN useradd app\nUSER app\nCMD [\"java\", \"-jar\", \"app.jar\"]\n")
    assert rules(text, facts) == ["jar-name"]
    assert "COPY --from=build /target/*.jar app.jar" in auto_fix(text, facts)[0]
