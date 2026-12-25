import json

import pytest

from docksmith.scanner import dockerignore, scan

FLASK = {
    "requirements.txt": "Flask==3.1.0\ngunicorn\n# a comment\n-r other.txt\n",
    "app.py": 'import os\nfrom flask import Flask\napp = Flask(__name__)\nport = int(os.environ.get("PORT", 5050))\n',
}


def test_flask_project(project):
    facts = scan(project(FLASK))
    assert (facts.stack, facts.framework, facts.port) == ("python", "flask", 5050)
    assert facts.start == "gunicorn --bind 0.0.0.0:5050 app:app"
    assert facts.dependencies == ["flask", "gunicorn"]
    assert facts.sources["port"] == "app.py"


def test_fastapi_app_inside_a_package(project):
    facts = scan(project({"requirements.txt": "fastapi\nuvicorn\n", "shop/api.py": "server = FastAPI()\n"}))
    assert facts.start == "uvicorn shop.api:server --host 0.0.0.0 --port 8000"


@pytest.mark.parametrize(("spec", "version"), [
    (">=3.9", "3.12"),       # any newer version is fine, so use the default
    (">=3.13", "3.13"),      # newer than the default
    (">=3.9,<3.11", "3.9"),  # the default would be too new
    ("==3.10.*", "3.10"),
])
def test_python_version_rules(project, spec, version):
    facts = scan(project({"pyproject.toml": f'[project]\nname = "x"\nrequires-python = "{spec}"\n', "main.py": ""}))
    assert facts.version == version


def test_node_server_and_lock_file(project):
    package = {"scripts": {"start": "node server.js"}, "engines": {"node": ">=20"}, "dependencies": {"express": "4"}}
    facts = scan(project({"package.json": json.dumps(package), "package-lock.json": "{}",
                          "server.js": "app.listen(process.env.PORT || 4100)"}))
    assert (facts.install, facts.start, facts.port) == ("npm ci", "node server.js", 4100)
    assert facts.min_version == "20"


def test_node_without_lock_file_uses_npm_install(project):
    assert scan(project({"package.json": "{}"})).install == "npm install"


def test_front_end_is_served_by_nginx(project):
    package = {"scripts": {"build": "vite build"}, "devDependencies": {"vite": "6"}}
    facts = scan(project({"package.json": json.dumps(package), "index.html": ""}))
    assert facts.is_static_site
    assert (facts.output, facts.port, facts.run_image) == ("dist", 80, "nginx:stable-alpine")


def test_go_and_java_versions(project, tmp_path):
    go = scan(project({"go.mod": "module x\n\ngo 1.22\n", "cmd/api/main.go": "package main\n"}))
    assert (go.version, go.build_image) == ("1.22", "golang:1.22-alpine")
    assert go.build.endswith("./cmd/api")
    other = tmp_path / "java"
    other.mkdir()
    (other / "pom.xml").write_text("<java.version>17</java.version> spring-boot")
    assert scan(other).run_image == "eclipse-temurin:17-jre"


def test_database_port_is_not_the_app_port(project):
    facts = scan(project({"requirements.txt": "flask", "app.py": "app = Flask(__name__)\nconnect(port=5432)\n"}))
    assert facts.port == 5000


def test_unknown_language_gives_the_model_file_contents(project):
    facts = scan(project({"game.lua": "print(1)", "README.md": "hello"}))
    assert facts.stack == "unknown"
    assert list(facts.excerpts) == ["game.lua"]


def test_php_project(project):
    facts = scan(project({"composer.json": '{"require": {"php": ">=8.2"}}', "public/index.php": "<?php"}))
    assert (facts.run_image, facts.start) == ("php:8.3-cli", "php -S 0.0.0.0:8000 -t public")
    assert any("composer:2" in line for line in facts.setup)


def test_other_languages_get_their_official_image(project):
    facts = scan(project({"Gemfile": "gem 'x'", "Gemfile.lock": "", "app.rb": "set :port, 4567"}))
    assert (facts.stack, facts.image, facts.manifests) == ("ruby", "ruby:3.4-slim", ["Gemfile", "Gemfile.lock"])
    assert "app.rb" in facts.excerpts


def test_start_command_with_shell_syntax(project):
    facts = scan(project({"main.py": ""}))
    facts.start = "migrate && serve"
    assert facts.command_line == 'CMD ["sh", "-c", "migrate && serve"]'


def test_secrets_never_reach_the_prompt(project):
    facts = scan(project({"main.lua": "print(1)", ".env": "PASSWORD=hunter2", "server.key": "PRIVATE"}))
    assert set(facts.excerpts) == {"main.lua"}
    assert facts.read(".env") == ""
    assert ".env" in dockerignore(facts).splitlines()


def test_dependency_folders_are_skipped(project):
    facts = scan(project({"package.json": "{}", "node_modules/x/index.js": "", ".git/config": ""}))
    assert facts.files == ["package.json"]


def test_missing_folder_gives_a_clear_error(tmp_path):
    with pytest.raises(NotADirectoryError):
        scan(tmp_path / "nope")


def test_folder_with_several_projects_names_them(project):
    folder = project({"backend/requirements.txt": "flask", "frontend/package.json": "{}", "README.md": ""})
    with pytest.raises(ValueError, match="backend, frontend"):
        scan(folder)


def test_empty_folder(tmp_path):
    with pytest.raises(ValueError, match="no files"):
        scan(tmp_path)
