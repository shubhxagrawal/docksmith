# Benchmark

`projects/` holds 20 small projects. Ten were used while writing the prompts and rules (`dev`), ten only for the final measurement (`test`). `faults.json` holds Dockerfiles that were broken on purpose, 6 for `dev` and 12 for `test`.

```bash
python benchmark/run_benchmark.py write  --model qwen3.5:2b   # write from scratch, with repairs
python benchmark/run_benchmark.py naive  --model qwen3.5:2b   # plain prompt, first answer
python benchmark/run_benchmark.py repair --model qwen3.5:2b   # repair broken Dockerfiles
python benchmark/summarize.py --write                         # update the tables from the raw results
```

**What counts as working:** the image builds, the container starts, and the app returns the text in `cases.json`. DockSmith never sees that text.

**Conditions:** Linux, 2 CPU cores, 8 GB of RAM, no graphics card, Ollama 0.40. One run per project, with a fixed seed. The model stayed in memory during builds. Times include the Docker build, with base images partly downloaded before, so your first build will take longer.

**About the test set:** a first run on the original test projects exposed bugs. I fixed them, moved the three projects involved to `dev`, and wrote three new test projects before measuring again. The numbers below come from that second run. The code did not change during it. Afterwards I only changed the screens, error messages and the way stuck builds are stopped, not the prompts or rules.

The raw results, including every Dockerfile and every error message, are in `results/`.

<!-- results:start -->
## `qwen3.5:2b`

### Writing from scratch

| Project | Plain prompt | DockSmith | Fixed by rules | Time |
|---|---|---|---|---|
| fastapi-todo | failed | works | 1 | 12 s |
| django-notes | works | works | 4 | 14 s |
| streamlit-dashboard | failed | works | 0 | 17 s |
| typescript-api | failed | works | 2 | 25 s |
| ruby-sinatra | failed | failed | 1 | 108 s |
| python-worker | works | works | 0 | 18 s |
| opencv-api | failed | works, version 2 | 0 | 79 s |
| spring-notes | failed | works | 4 | 55 s |
| react-yarn | works | works | 0 | 22 s |
| rust-server | failed | failed | 2 | 89 s |

### Repairing broken Dockerfiles

| Fault | Result | Repaired by | Time |
|---|---|---|---|
| python-too-old | works | rules | 2 s |
| wrong-module-name | works | rules and model | 55 s |
| django-code-not-copied | works | rules | 2 s |
| wrong-start-command | failed |  | 68 s |
| typescript-not-compiled | works | rules and model | 25 s |
| folder-does-not-exist | works | rules and model | 26 s |
| image-does-not-exist | works | model | 33 s |
| wrong-jar-name | failed |  | 66 s |
| no-compiler-for-gem | failed |  | 117 s |
| missing-graphics-library | works | model | 30 s |
| wrong-file-name | works | rules | 7 s |
| apt-on-alpine | works | model | 10 s |

## `qwen2.5-coder:1.5b`

### Writing from scratch

| Project | Plain prompt | DockSmith | Fixed by rules | Time |
|---|---|---|---|---|
| fastapi-todo | failed | works, version 2 | 0 | 42 s |
| django-notes | failed | works | 0 | 12 s |
| streamlit-dashboard | works | works | 0 | 14 s |
| typescript-api | failed | works | 0 | 18 s |
| ruby-sinatra | failed | failed | 0 | 49 s |
| python-worker | works | works | 0 | 12 s |
| opencv-api | failed | works, version 4 | 1 | 119 s |
| spring-notes | failed | works | 1 | 26 s |
| react-yarn | failed | works | 0 | 10 s |
| rust-server | failed | failed | 2 | 47 s |

### Repairing broken Dockerfiles

| Fault | Result | Repaired by | Time |
|---|---|---|---|
| python-too-old | works | rules | 2 s |
| wrong-module-name | failed |  | 21 s |
| django-code-not-copied | works | rules | 2 s |
| wrong-start-command | failed |  | 38 s |
| typescript-not-compiled | failed |  | 30 s |
| folder-does-not-exist | failed |  | 19 s |
| image-does-not-exist | works | model | 16 s |
| wrong-jar-name | failed |  | 69 s |
| no-compiler-for-gem | failed |  | 43 s |
| missing-graphics-library | failed |  | 35 s |
| wrong-file-name | works | rules | 7 s |
| apt-on-alpine | failed |  | 33 s |

<!-- results:end -->
