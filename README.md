# DockSmith

DockSmith writes a Dockerfile for your project with a small open-weight language model that runs on your own computer. Then it builds the image, starts the app, and repairs the Dockerfile if something fails.

No API key, no cloud, and no graphics card needed. It is made for ordinary laptops with 8 GB of RAM.

![DockSmith web page after a repaired build](docs/web-page.png)

## Results

Measured on 10 projects that were kept aside during development, and on 12 Dockerfiles that were broken on purpose. A project only counts if the image builds, the container starts, and the app returns the right text.

<!-- results:start -->
| Model | Plain prompt | DockSmith, first version | DockSmith, after repair | Broken files repaired | Time per project |
|---|---|---|---|---|---|
| `qwen3.5:2b` | 3 of 10 | 7 of 10 | **8 of 10** | 9 of 12 | 23 s |
| `qwen2.5-coder:1.5b` | 2 of 10 | 6 of 10 | **8 of 10** | 4 of 12 | 22 s |
<!-- results:end -->

*Plain prompt* is the same model without DockSmith: paste the files, ask for a Dockerfile, take the first answer. Every project and every fault is listed in [benchmark/README.md](benchmark/README.md).

`qwen3.5:2b` is the default because it is much better at repairs. It needs about 3 GB of memory. `qwen2.5-coder:1.5b` needs less than half of that and wrote just as many working Dockerfiles, so it is a good choice for a slow computer. Both have the Apache 2.0 licence.

## How it works

```mermaid
flowchart LR
    A[Project folder] --> B[Scan<br/>read versions, port,<br/>start command]
    B --> C[Write<br/>local model]
    C --> D[Check<br/>rules compare it<br/>with the project]
    D -- certain fix --> D
    D --> E[Build and run<br/>real Docker test]
    E -- error message --> F[Repair<br/>local model proposes<br/>small edits]
    F --> D
    E --> G[Working Dockerfile]
```

1. **Scan** (`scanner.py`): plain code reads the project and collects facts, each with its source. For languages without rules, the model fills in a small form.
2. **Write** (`prompts.py`, `llm.py`): the model gets the facts and one worked example, and writes the Dockerfile.
3. **Check** (`linter.py`): rules compare the Dockerfile with the real project. They catch files that do not exist, old versions and steps in the wrong order. If a mistake has one certain fix, code applies it immediately.
4. **Build and run** (`docker_runner.py`): Docker builds the image and starts it, and DockSmith waits for the app to answer.
5. **Repair** (`pipeline.py`, `knowledge.py`): the model reads the error and proposes up to four line edits. An edit that does not help is undone.

## Quick start

You need [Python 3.11 or newer](https://www.python.org/downloads/), [Docker Desktop](https://docs.docker.com/desktop/) and [Ollama](https://ollama.com/download).

```bash
git clone https://github.com/shubhxagrawal/docksmith.git
cd docksmith
python -m venv .venv
.venv\Scripts\activate          # Windows
# source .venv/bin/activate     # macOS and Linux
pip install -e ".[web]"

ollama pull qwen3.5:2b
docksmith doctor                # checks that everything is ready
```

Then try it on one of the sample projects:

```bash
docksmith generate benchmark/projects/flask-postgres
```

This one is interesting because its first build fails. You can watch the model read the error and fix it.

## Commands

| Command | What it does |
|---|---|
| `docksmith generate PATH` | Write, test and repair a Dockerfile. Asks before it builds |
| `docksmith web` | The same in a web page, on this computer only |
| `docksmith scan PATH` | Show the facts, without AI |
| `docksmith check PATH` | Check a Dockerfile you already have, without AI |
| `docksmith doctor` | Check that Docker, Ollama and the model are ready |

Useful options for `generate`: `--yes` builds without asking, `--no-build` only checks the text, `--model NAME` uses another model. Models from Hugging Face work too, for example `--model hf.co/Qwen/Qwen2.5-Coder-1.5B-Instruct-GGUF:Q4_K_M`.

## What I learned

**Give the model the right lines of the log.** My first repair loop failed because the real error was in the middle of a 109-line build log, and Docker's own summary left it out. Now DockSmith sends only the lines that name a cause.

**Structured output is good for choices and bad for code.** When the model had to return a whole Dockerfile inside JSON, it turned the Dockerfile itself into JSON. Now it returns small edits, and Ollama only lets it choose lines that really exist in the file.

**Do not use a model where code is certain.** The model often named the right cause and then edited the wrong line. Rules now fix those cases in a second or two, and the model only handles what needs understanding.

**Small models copy examples better than they follow rules.** One worked example did more than a longer list of instructions. It can also mislead: the model once copied a step from the example that broke a different kind of project.

**Keep exam questions separate.** Projects used for tuning are not used for the score. A first test run exposed bugs, so the projects involved moved to the tuning set and new ones replaced them.

## Safety

- Building a Dockerfile runs commands that the model wrote. DockSmith shows the file and asks first, unless you use `--yes`.
- Test containers get no access to your files, have a memory limit, and are only reachable from your own computer.
- Files such as `.env` and private keys are never read into a prompt and never copied into an image.

## Limits

- The sample projects are small. Large projects with several services are not covered.
- The rules know Python, Node.js, Go, Java, PHP and static pages. For other languages the model has to guess more. Both test projects that failed, Ruby and Rust, are such languages.
- If the model guesses a wrong start command for such a language, it tends to keep trusting that guess during repairs. Marking guesses as uncertain in the repair prompt is the next thing to try.
- An app that needs a database to start will fail the run test, because DockSmith starts only the app.
- I wrote both the rules and the test projects, so this is not an independent benchmark.

## Development

```bash
pip install -e ".[dev,web]"
pytest                                    # needs neither Docker nor a model
ruff check .
python benchmark/run_benchmark.py write   # needs both, and some patience
```

## Licence

[MIT](LICENSE)
