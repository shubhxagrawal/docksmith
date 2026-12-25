"""The web page. Start it with `docksmith web`. It uses the same Session class as the command line."""

from __future__ import annotations

import html

import streamlit as st

from docksmith import docker_runner
from docksmith.cli import fact_rows
from docksmith.llm import LocalModel, ModelError
from docksmith.pipeline import DEFAULT_MODEL, Attempt, Session

STEPS = ["Scan", "Write", "Check", "Build", "Run"]
STYLE = """
<style>
.block-container {max-width: 1080px; padding-top: 2.5rem;}
.steps {display: flex; gap: .5rem; margin: .25rem 0 1.25rem;}
.steps div {flex: 1; padding: .55rem .8rem; border-radius: .5rem; border: 1px solid rgba(128,128,128,.35); font-weight: 600;}
.steps small {display: block; font-weight: 400; opacity: .75;}
.steps .ok {border-color: #0F766E; background: rgba(15,118,110,.12);}
.steps .bad {border-color: #B91C1C; background: rgba(185,28,28,.10);}
.steps .now {border-color: #B45309; background: rgba(180,83,9,.12);}
</style>
"""


def main() -> None:
    st.set_page_config(page_title="DockSmith", page_icon="🐳", layout="wide")
    st.markdown(STYLE, unsafe_allow_html=True)
    st.title("DockSmith")
    st.write("Writes a Dockerfile for your project with a language model on this computer, then tests and repairs it.")
    model_name, repairs, keep_model = sidebar()
    folder = st.text_input("Project folder", placeholder=r"C:\Users\you\PycharmProjects\my-app",
                           help="Copy the path from File Explorer's address bar.").strip().strip('"')
    if st.button("Write Dockerfile", type="primary", disabled=not (folder and model_name)):
        start(folder, model_name, repairs, keep_model)
    session: Session | None = st.session_state.get("session")
    if session and session.attempts:
        show(session)


def sidebar() -> tuple[str | None, int, bool]:
    """Settings, plus a clear message if something is not running."""
    with st.sidebar:
        st.subheader("Settings")
        try:
            models = LocalModel(DEFAULT_MODEL).installed_models()
        except ModelError as err:
            st.error(str(err))
            models = []
        if models:
            first = models.index(DEFAULT_MODEL) if DEFAULT_MODEL in models else 0
            model = st.selectbox("Model", models, index=first)
        else:
            model = None
            st.info(f"No model found. In a terminal, run:\n\n`ollama pull {DEFAULT_MODEL}`")
        repairs = st.slider("Repair attempts", 0, 5, 3)
        keep = st.toggle("Keep the model in memory", value=False,
                         help="Faster repairs, but leaves less memory for Docker. Leave this off with 8 GB of RAM.")
        if not docker_runner.docker_ready():
            st.warning("Docker is not running. You can still write and check a Dockerfile, but not test it.")
    return model, repairs, keep


def start(folder: str, model: str, repairs: int, keep_model: bool) -> None:
    """Scan the project and write the first version."""
    if old := st.session_state.pop("session", None):
        old.clean_up()
    st.session_state.pop("saved", None)
    try:
        session = Session(folder, LocalModel(model), max_repairs=repairs, free_memory=not keep_model)
    except (NotADirectoryError, ValueError) as err:
        st.error(str(err))
        return
    with st.status("Writing the first version. Without a graphics card this can take a minute.", expanded=True) as status:
        try:
            session.analyse()
            session.write(on_token=live_text(st.empty()))
        except ModelError as err:
            status.update(label=str(err), state="error")
            return
        status.update(label=f"First version written in {session.current.model_seconds:.0f} seconds",
                      state="complete", expanded=False)
    st.session_state.session = session


def live_text(box):
    """Show the answer while the model is still writing it."""
    pieces: list[str] = []

    def add(piece: str) -> None:
        pieces.append(piece)
        if len(pieces) % 4 == 0:  # updating the page for every token would slow it down
            box.code("".join(pieces), language="docker")

    return add


def show(session: Session) -> None:
    attempt = session.current
    show_steps(session)
    left, right = st.columns([2, 3], gap="large")
    with left:
        st.subheader("What it knows")
        st.table([{"Fact": name, "Value": value, "Found in": source} for name, value, source in fact_rows(session.facts)])
    with right:
        st.subheader("Dockerfile" + (f", version {attempt.number}" if attempt.number > 1 else ""))
        st.code(attempt.dockerfile, language="docker", line_numbers=True, wrap_lines=True)
        for message in attempt.auto_fixed:
            st.caption(f"✓ Fixed by a rule: {message}")
        for issue in attempt.issues:
            (st.error if issue.level == "error" else st.info)(str(issue))
        show_actions(session)
    if len(session.attempts) > 1 or attempt.build:
        show_history(session)


def show_steps(session: Session) -> None:
    """The five steps with their state, always for the latest version."""
    a = session.current
    states = [("ok", "facts found"), ("ok", f"{a.model_seconds:.0f} seconds"),
              ("bad", f"{len(a.errors)} to fix") if a.errors else ("ok", "all rules passed")]
    if a.build:
        states.append(("ok", f"{a.build.size_mb:.0f} MB") if a.build.ok else ("bad", "failed"))
    else:
        states.append(("now", "waiting for you") if not a.errors else ("", "not yet"))
    states.append((("ok", "app answered") if a.run.ok else ("bad", "failed")) if a.run else ("", "not yet"))
    cells = "".join(f'<div class="{css}">{name}<small>{html.escape(note)}</small></div>'
                    for name, (css, note) in zip(STEPS, states, strict=True))
    st.markdown(f'<div class="steps">{cells}</div>', unsafe_allow_html=True)


def show_actions(session: Session) -> None:
    attempt = session.current
    if attempt.works:
        st.success(attempt.run.message)
        overwrite = st.checkbox("Replace the Dockerfile that is already there") if (
            session.facts.root / "Dockerfile").exists() else False
        save, download = st.columns(2)
        if save.button("Save to project", type="primary", width="stretch"):
            st.session_state.saved = [str(p) for p in session.save(overwrite)]
        download.download_button("Download", attempt.dockerfile, file_name="Dockerfile", width="stretch")
        for path in st.session_state.get("saved", []):
            st.caption(f"Saved {path}")
        return
    if attempt.problem and not session.can_repair:
        st.error("No repair attempts left. The last error is shown below.")
        return
    if not docker_runner.docker_ready():
        st.warning("Start Docker to test this version.")
        return
    st.caption("Testing runs the RUN lines above inside Docker. They were written by the model, so read them first.")
    every = st.checkbox("Also test repaired versions without asking me again")
    label = "Repair" if attempt.problem else "Build and test"
    if st.button(label, type="primary"):
        work(session, every)
        st.rerun()


def work(session: Session, every: bool) -> None:
    """Test and repair. Stops before each new build unless the user allowed all of them."""
    allowed = session.current.problem is None  # the button press is the yes for the version on the screen
    with st.status("Working", expanded=True) as status:
        try:
            while True:
                attempt = session.current
                if attempt.problem is None:
                    if not allowed and not every:
                        return
                    allowed = False
                    status.update(label="Building and starting the image. The first build takes the longest.")
                    session.test(on_step=lambda step: status.update(label=f"Docker: {step[:90]}"))
                if attempt.works or not session.can_repair:
                    return
                st.write(f"**Version {attempt.number} failed.** The model is reading the error.")
                status.update(label=f"Repairing, try {len(session.attempts)} of {session.max_repairs}")
                fixed: Attempt = session.repair()
                st.write(f"Cause: {fixed.cause}")
                st.code(fixed.fix, language="diff", wrap_lines=True)
        except (ModelError, docker_runner.DockerError) as err:
            status.update(label=str(err), state="error")


def show_history(session: Session) -> None:
    st.subheader("What happened")
    for a in session.attempts:
        works = "works" if a.works else "failed" if a.problem else "not tested yet"
        with st.expander(f"Version {a.number}: {works}", expanded=a is session.current and not a.works):
            if a.cause:
                st.write(f"**Cause found by the model:** {a.cause}")
                st.code(a.fix, language="diff", wrap_lines=True)
            if a.problem:
                stage, text = a.problem
                st.write(f"**Problem found by {stage}:**")
                st.code(text, language="text", wrap_lines=True)
            if a.build:
                st.caption(f"Build took {a.build.seconds:.0f} seconds. The model needed {a.model_seconds:.0f} seconds.")
                with st.popover("Full build log"):
                    st.code(a.build.log[-20_000:], language="text")


main()
