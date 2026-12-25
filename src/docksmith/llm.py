"""Talk to an open-weight model that Ollama runs on this computer. Nothing leaves the machine."""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass

import ollama
from pydantic import BaseModel


class ModelError(RuntimeError):
    """Something the user can fix, with a message that says how."""


@dataclass
class Reply:
    text: str
    seconds: float
    tokens_in: int = 0
    tokens_out: int = 0


class LocalModel:
    """A small wrapper around the Ollama client."""

    def __init__(self, name: str, host: str | None = None, context: int = 4096):
        self.name = name
        self.context = context  # how many tokens the model can see at once; more costs more memory
        self.client = ollama.Client(host=host)

    def ask(self, messages: list[dict], *, schema: type[BaseModel] | None = None, temperature: float = 0.0,
            on_token: Callable[[str], None] | None = None) -> Reply:
        """Send a conversation and return the answer.

        With a schema, Ollama only lets the model pick tokens that keep the answer valid JSON
        for that schema. Without one, the answer is free text.
        """
        options = {
            "temperature": temperature,   # 0 = always take the most likely next token
            "seed": 7,
            "num_ctx": self.context,
            "num_predict": 900,           # a hard limit, in case the model never stops
            "stop": [] if schema else ["\n```\n"],  # end after the code block, skip the essay that follows
        }
        started = time.perf_counter()
        text, last = [], None
        try:
            for part in self.client.chat(
                model=self.name, messages=messages, stream=True, think=False, options=options,
                format=schema.model_json_schema() if schema else None,
            ):
                piece = part.message.content or ""
                text.append(piece)
                if on_token and piece:
                    on_token(piece)
                last = part
        except ollama.ResponseError as err:
            if err.status_code == 404:
                raise ModelError(f"The model {self.name} is not downloaded yet. Run: ollama pull {self.name}") from err
            raise ModelError(f"Ollama could not answer: {err.error}") from err
        except (ConnectionError, OSError) as err:
            raise ModelError("Ollama is not running. Start the Ollama app and try again.") from err
        return Reply("".join(text), time.perf_counter() - started,
                     getattr(last, "prompt_eval_count", 0) or 0, getattr(last, "eval_count", 0) or 0)

    def unload(self) -> None:
        """Take the model out of memory. On an 8 GB computer a Docker build needs that room."""
        try:
            self.client.generate(model=self.name, prompt="", keep_alive=0)
        except Exception:  # noqa: BLE001 - freeing memory is a bonus, never a reason to fail
            pass

    def installed_models(self) -> list[str]:
        try:
            return sorted(m.model for m in self.client.list().models if m.model)
        except (ConnectionError, OSError, ollama.ResponseError) as err:
            raise ModelError("Ollama is not running. Start the Ollama app and try again.") from err
