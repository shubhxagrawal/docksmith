"""Helpers for the tests. No test needs Ollama or Docker, so they run in seconds on any computer."""

import pytest

from docksmith.llm import Reply


@pytest.fixture
def project(tmp_path):
    """Create a small project: project({"app.py": "...", "requirements.txt": "..."})."""

    def make(files: dict[str, str]):
        for name, text in files.items():
            path = tmp_path / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
        return tmp_path

    return make


class FakeModel:
    """Stands in for the language model and gives prepared answers, one after the other."""

    def __init__(self, *answers: str):
        self.answers = list(answers)
        self.questions: list[list[dict]] = []
        self.unloaded = 0

    def ask(self, messages, *, schema=None, temperature=0.0, on_token=None):
        self.questions.append(messages)
        return Reply(self.answers.pop(0), seconds=1.0, tokens_in=10, tokens_out=5)

    def unload(self):
        self.unloaded += 1


@pytest.fixture
def fake_model():
    return FakeModel
