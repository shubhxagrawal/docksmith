"""Turn the raw results into the tables in README.md, so that no number is typed by hand.

  python benchmark/summarize.py          # print the tables
  python benchmark/summarize.py --write  # also update README.md and benchmark/README.md
"""

from __future__ import annotations

import json
import statistics
import sys
from pathlib import Path

HERE = Path(__file__).parent


def load(task: str, model: str) -> dict | None:
    path = HERE / "results" / f"{task}-test-{model.replace(':', '-')}.json"
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else None


def models() -> list[str]:
    found = {json.loads(p.read_text(encoding="utf-8"))["model"] for p in (HERE / "results").glob("write-test-*.json")}
    return sorted(found, key=lambda name: [-(load(task, name) or {"passed": 0})["passed"] for task in ("write", "repair")])


def score(data: dict | None, key: str = "passed") -> str:
    return f"{data[key]} of {data['total']}" if data else "not measured"


def main_table() -> str:
    lines = ["| Model | Plain prompt | DockSmith, first version | DockSmith, after repair | Broken files repaired | "
             "Time per project |", "|---|---|---|---|---|---|"]
    for name in models():
        write = load("write", name)
        seconds = statistics.median(r["seconds"] for r in write["results"].values())
        lines.append(f"| `{name}` | {score(load('naive', name))} | {score(write, 'first_attempt')} | **{score(write)}** | "
                     f"{score(load('repair', name))} | {seconds:.0f} s |")
    return "\n".join(lines)


def mark(result: dict | None) -> str:
    if result is None:
        return ""
    if not result["works"]:
        return "failed"
    return "works" if result["attempts"] == 1 else f"works, version {result['attempts']}"


def detail_tables() -> str:
    parts = []
    for name in models():
        write, naive, repair = (load(task, name) for task in ("write", "naive", "repair"))
        parts.append(f"## `{name}`\n\n### Writing from scratch\n")
        parts.append("| Project | Plain prompt | DockSmith | Fixed by rules | Time |\n|---|---|---|---|---|")
        for project, r in write["results"].items():
            plain = mark(naive["results"].get(project)) if naive else ""
            parts.append(f"| {project} | {plain} | {mark(r)} | {r['auto_fixes']} | {r['seconds']:.0f} s |")
        if repair:
            parts.append("\n### Repairing broken Dockerfiles\n\n| Fault | Result | Repaired by | Time |\n|---|---|---|---|")
            for fault, r in repair["results"].items():
                by = "rules" if r["attempts"] == 1 else "rules and model" if r["auto_fixes"] else "model"
                result = f"works | {by}" if r["works"] else "failed | "
                parts.append(f"| {fault} | {result} | {r['seconds']:.0f} s |")
        parts.append("")
    return "\n".join(parts)


def put(path: Path, text: str) -> None:
    """Replace everything between the two marker comments."""
    start, end = "<!-- results:start -->", "<!-- results:end -->"
    old = path.read_text(encoding="utf-8")
    new = old[:old.index(start) + len(start)] + "\n" + text + "\n" + old[old.index(end):]
    path.write_text(new, encoding="utf-8", newline="\n")


if __name__ == "__main__":
    print(main_table(), "\n")
    print(detail_tables())
    if "--write" in sys.argv:
        put(HERE.parent / "README.md", main_table())
        put(HERE / "README.md", detail_tables())
