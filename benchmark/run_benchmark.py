"""Measure DockSmith instead of guessing.

  python benchmark/run_benchmark.py write  --model qwen3.5:2b          # write Dockerfiles from scratch
  python benchmark/run_benchmark.py naive  --model qwen3.5:2b          # the same model with a plain prompt
  python benchmark/run_benchmark.py repair --model qwen3.5:2b          # fix Dockerfiles that were broken on purpose

A project only counts as working if the image builds, the container starts and the running app returns
the expected text. DockSmith never sees that text.
"""

from __future__ import annotations

import argparse
import json
import platform
import time
from datetime import date
from pathlib import Path

import docksmith.pipeline as pipeline
from docksmith import docker_runner
from docksmith.llm import LocalModel, Reply
from docksmith.pipeline import Attempt, Session, extract_dockerfile

HERE = Path(__file__).parent
NAIVE_FILES = 6000  # characters of project files in the plain prompt


def works(attempt: Attempt, expect: str) -> bool:
    """Stricter than DockSmith's own test: the answer must also contain the expected text."""
    return attempt.works and expect in (attempt.run.body or attempt.run.logs)


def record(session: Session, expect: str, started: float) -> dict:
    return {
        "works": works(session.current, expect),
        "docksmith_says_works": session.current.works,
        "first_attempt_works": works(session.attempts[0], expect),
        "attempts": len(session.attempts),
        "seconds": round(time.time() - started, 1),
        "model_seconds": round(sum(a.model_seconds for a in session.attempts), 1),
        "auto_fixes": sum(len(a.auto_fixed) for a in session.attempts),
        "tokens_out": sum(a.tokens_out for a in session.attempts),
        "advice": [i.rule for i in session.current.advice],
        "image_mb": round(session.current.build.size_mb) if session.current.build else 0,
        "history": [{"written": a.written, "auto_fixed": a.auto_fixed, "dockerfile": a.dockerfile,
                     "problem": a.problem, "cause": a.cause, "fix": a.fix} for a in session.attempts],
    }


def write_case(folder: Path, expect: str, model: LocalModel) -> dict:
    session = Session(folder, model, free_memory=False)
    started = time.time()
    pipeline.run(session, may_build=lambda _: True, report=lambda *_: None)
    session.clean_up()
    return record(session, expect, started)


def naive_case(folder: Path, expect: str, model: LocalModel) -> dict:
    """The baseline: paste the files, ask for a Dockerfile, accept the first answer."""
    session = Session(folder, model, free_memory=False)
    started = time.time()
    text = "\n".join(f"--- {name} ---\n{session.facts.read(name)}" for name in session.facts.files
                     if not name.endswith(("lock.json", "go.sum")))[:NAIVE_FILES]
    prompt = f"Write a Dockerfile for this project. Reply with only the Dockerfile.\n\n{text}"
    reply = model.ask([{"role": "user", "content": prompt}])
    session.attempts.append(Attempt(1, extract_dockerfile(reply.text), model_seconds=reply.seconds,
                                    tokens_out=reply.tokens_out))
    session.test()  # no checks, no fixes and no repair, straight to Docker
    session.clean_up()
    return record(session, expect, started)


def repair_case(folder: Path, dockerfile: str, expect: str, model: LocalModel) -> dict:
    """Start from a broken Dockerfile and see whether the repair loop can save it."""
    session = Session(folder, model, free_memory=False)
    started = time.time()
    session.write = lambda on_token=None: session._add(dockerfile, Reply("", 0))
    pipeline.run(session, may_build=lambda _: True, report=lambda *_: None)
    session.clean_up()
    return record(session, expect, started)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("task", choices=["write", "naive", "repair"])
    parser.add_argument("--model", default=pipeline.DEFAULT_MODEL)
    parser.add_argument("--split", choices=["dev", "test"], default="test")
    parser.add_argument("--only", help="run a single project or fault and update its result")
    args = parser.parse_args()
    if not docker_runner.docker_ready():
        raise SystemExit("Docker is not running.")

    model = LocalModel(args.model)
    projects = json.loads((HERE / "cases.json").read_text(encoding="utf-8"))
    expected = {name: case["expect"] for split in ("dev", "test") for name, case in projects[split].items()}
    if args.task == "repair":
        faults = json.loads((HERE / "faults.json").read_text(encoding="utf-8"))[args.split]
        cases = {f["id"]: f for f in faults}
    else:
        cases = projects[args.split]
    if args.only:
        cases = {args.only: cases[args.only]}

    model.ask([{"role": "user", "content": "hi"}])  # load the model first, so loading time does not count
    results = {}
    for name, case in cases.items():
        if args.task == "repair":
            folder = HERE / "projects" / case["project"]
            result = repair_case(folder, "\n".join(case["dockerfile"]) + "\n", expected[case["project"]], model)
        else:
            run_case = write_case if args.task == "write" else naive_case
            result = run_case(HERE / "projects" / name, expected[name], model)
        results[name] = result
        print(f"{'ok  ' if result['works'] else 'FAIL'} {name:26} attempts={result['attempts']} "
              f"fixed-by-rules={result['auto_fixes']} "
              f"{result['seconds']:6.0f}s  model={result['model_seconds']:.0f}s", flush=True)

    file = HERE / "results" / f"{args.task}-{args.split}-{args.model.replace(':', '-')}.json"
    if args.only and file.exists():  # put a single new result into the existing file
        results = json.loads(file.read_text(encoding="utf-8"))["results"] | results
    passed = sum(r["works"] for r in results.values())
    first = sum(r["first_attempt_works"] for r in results.values())
    print(f"\n{args.task} {args.split} {args.model}: {passed}/{len(results)} work, {first} on the first attempt")
    summary = {"task": args.task, "split": args.split, "model": args.model, "date": date.today().isoformat(),
               "machine": f"{platform.system()}, CPU only", "passed": passed, "first_attempt": first,
               "total": len(results), "results": results}
    file.parent.mkdir(exist_ok=True)
    file.write_text(json.dumps(summary, indent=1, ensure_ascii=False), encoding="utf-8")


if __name__ == "__main__":
    main()
