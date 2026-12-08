"""A task's optional ``exec_prefix`` goes in front of every agent argv Loom
runs in that task's pane - fresh start, resume and restart alike - and a task
without one runs and stores exactly what it did before the field existed."""

from __future__ import annotations

import json
import shlex
import subprocess
import threading
import urllib.error
import urllib.parse
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

import loom.web as web
from loom import rud_task
from loom.openclaw import OpenClawClient
from loom.rud_task import (
    build_agent_command,
    create_task,
    read_meta,
    task_root,
    update_meta,
    validate_exec_prefix,
)
from loom.web_projects import WebProjectRegistry

PREFIX = ["docker", "exec", "-it", "-w", "/work dir", "box"]


# --- argv -------------------------------------------------------------------


@pytest.mark.parametrize("agent", ["cursor", "claude", "codex"])
def test_prefix_goes_in_front_of_every_agent_argv(agent: str) -> None:
    for kwargs in ({}, {"model": "m1"}, {"resume_session_id": "abc-123"}):
        plain = build_agent_command(agent, **kwargs)
        assert build_agent_command(agent, exec_prefix=PREFIX, **kwargs) == [*PREFIX, *plain]
        assert build_agent_command(agent, exec_prefix=[], **kwargs) == plain
        assert build_agent_command(agent, exec_prefix=None, **kwargs) == plain


# --- validation -------------------------------------------------------------


def test_validate_accepts_a_list_of_strings_and_treats_empty_as_unset() -> None:
    assert validate_exec_prefix(PREFIX) == PREFIX
    assert validate_exec_prefix(None) == []
    assert validate_exec_prefix([]) == []
    # the wrapper is a bare command name (looked up on PATH) or an absolute path
    assert validate_exec_prefix(["/usr/bin/docker", "exec", "./x"]) == ["/usr/bin/docker", "exec", "./x"]
    assert validate_exec_prefix(["docker", "x" * 4096]) == ["docker", "x" * 4096]


@pytest.mark.parametrize(
    "raw",
    [
        "docker exec box",  # a string, not a list
        {"0": "docker"},
        ["docker", 3],
        ["docker", None],
        ["docker", ""],
        ["docker", "a\0b"],
        ["docker", "a\nb"],
        ["docker", "a\rb"],
        ["docker", "\ud800"],  # cannot be encoded for exec
        ["x"] * 65,  # bounded
        ["docker", "x" * 4097],  # bounded per entry
        ["./wrap", "exec"],  # relative: resolved by the server, run from the pane's cwd
        ["bin/docker", "exec"],
    ],
)
def test_validate_rejects_anything_else(raw: Any) -> None:
    with pytest.raises(ValueError):
        validate_exec_prefix(raw)


# --- storage ----------------------------------------------------------------


def _task_json(root: Path, slug: str) -> dict[str, Any]:
    return json.loads((task_root(root, slug) / "task.json").read_text(encoding="utf-8"))


def test_task_without_prefix_stores_no_key(tmp_path: Path) -> None:
    meta = create_task(tmp_path, "plain", "g", auto_worktree=False)
    assert meta.exec_prefix == []
    assert "exec_prefix" not in _task_json(tmp_path, meta.slug)
    assert "exec_prefix" not in meta.to_dict()


def test_prefix_is_stored_and_survives_later_meta_writes(tmp_path: Path) -> None:
    meta = create_task(tmp_path, "boxed", "g", auto_worktree=False, exec_prefix=PREFIX)
    assert _task_json(tmp_path, meta.slug)["exec_prefix"] == PREFIX
    update_meta(tmp_path, meta.slug, tmux_interview_target="s:0.0", agent="claude")
    rud_task.add_claude_session(tmp_path, meta.slug, "abc-123")
    rud_task.rename_task_meta(tmp_path, meta.slug, title="renamed")
    again = read_meta(tmp_path, meta.slug)
    assert again is not None and again.exec_prefix == PREFIX
    assert _task_json(tmp_path, meta.slug)["exec_prefix"] == PREFIX


def test_create_task_refuses_an_invalid_prefix(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        create_task(tmp_path, "bad", "g", auto_worktree=False, exec_prefix=["docker", ""])
    assert not (tmp_path / ".RUD" / "bad").exists()


# --- every pane launch path -------------------------------------------------


class Panes:
    """Fake tmux state for ClaudeRegistry.start: records what it launches."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.sessions: set[str] = set()
        self.launched: list[list[str]] = []
        reg = web.ClaudeRegistry
        monkeypatch.setattr(reg, "_tmux_session_exists", lambda _s, name: name in self.sessions)
        # Real tmux reports the pane's shell while the launched command runs.
        monkeypatch.setattr(reg, "_pane_current_command", lambda _s, _t: "bash")
        monkeypatch.setattr(reg, "_pane_is_dead", lambda _s, _t: False)
        monkeypatch.setattr(reg, "_watch_for_session_id", lambda *a, **k: None)
        monkeypatch.setattr(reg, "_wait_for_claude_ready", lambda *a, **k: None)
        monkeypatch.setattr(reg, "_kill_tmux_session", self._kill)
        monkeypatch.setattr(reg, "_launch_agent_in_pane", staticmethod(self._launch))
        real_run = subprocess.run

        def run(cmd, *args, **kwargs):
            if cmd[:2] == ["tmux", "new-session"]:
                self.sessions.add(cmd[cmd.index("-s") + 1])
                return subprocess.CompletedProcess(cmd, 0, "", "")
            return real_run(cmd, *args, **kwargs)

        monkeypatch.setattr(web.subprocess, "run", run)

    def _kill(self, name: str) -> tuple[bool, str]:
        self.sessions.discard(name)
        return True, ""

    def _launch(self, target: str, cwd: Path, argv: list[str]) -> tuple[bool, str]:
        self.launched.append(list(argv))
        return True, ""


@pytest.mark.parametrize("prefix", [PREFIX, None])
def test_every_launch_path_uses_the_tasks_prefix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, prefix: list[str] | None
) -> None:
    monkeypatch.setattr(rud_task.Path, "home", classmethod(lambda cls: tmp_path / "home"))
    panes = Panes(monkeypatch)
    meta = create_task(tmp_path, "t", "g", agent="cursor", auto_worktree=False, exec_prefix=prefix)
    model = read_meta(tmp_path, meta.slug).interview_model
    head = list(prefix or [])
    fresh = [*head, *build_agent_command("cursor", model=model)]
    resumed = [*head, *build_agent_command("cursor", model=model, resume_session_id="abc-123")]
    registry = web.ClaudeRegistry()

    # 1. no tmux session yet: fresh start creates one
    assert registry.start(tmp_path, "p", meta.slug)["ok"]
    # 2. session alive, pane back at a shell: fresh start reuses it
    assert registry.start(tmp_path, "p", meta.slug)["reused_tmux"]
    # 3. session alive, pane back at a shell: resume reuses it
    assert registry.start(tmp_path, "p", meta.slug, resume_session_id="abc-123")["reused_tmux"]
    # 4. session gone: resume creates a new one
    registry.stop(tmp_path, "p", meta.slug)
    assert registry.start(tmp_path, "p", meta.slug, resume_session_id="abc-123")["ok"]
    # 5. rotate (context-budget handoff / automated rounds): stop + fresh start
    assert registry.rotate(tmp_path, "p", meta.slug)["rotated"]

    assert panes.launched == [fresh, fresh, resumed, resumed, fresh]


@pytest.mark.parametrize("stored", ["docker exec box", "", {}, False, 0, ["docker", ""]])
def test_a_corrupt_stored_prefix_refuses_to_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stored: Any
) -> None:
    """Fail closed: never fall back to running the agent unprefixed - not
    even after a later metadata write has rewritten task.json."""
    panes = Panes(monkeypatch)
    meta = create_task(tmp_path, "t", "g", auto_worktree=False)
    path = task_root(tmp_path, meta.slug) / "task.json"
    raw = json.loads(path.read_text(encoding="utf-8"))
    raw["exec_prefix"] = stored
    path.write_text(json.dumps(raw), encoding="utf-8")

    assert read_meta(tmp_path, meta.slug) is not None  # still listed
    rud_task.rename_task_meta(tmp_path, meta.slug, title="renamed")
    assert _task_json(tmp_path, meta.slug)["exec_prefix"] == stored
    result = web.ClaudeRegistry().start(tmp_path, "p", meta.slug)
    assert result["ok"] is False and "exec_prefix" in result["error"]
    assert panes.launched == []


def test_an_unreadable_studio_spawns_no_papers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without the studio's task.json Loom cannot know its prefix, so it
    must not spawn papers that would run unwrapped."""
    from loom import web_jobs
    from loom import ar_task as ar

    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    studio = create_task(
        tmp_path, "boxed studio", "g", kind=ar.KIND_AR, auto_worktree=False, exec_prefix=PREFIX
    )
    path = task_root(tmp_path, studio.slug) / "task.json"
    path.write_text(path.read_text(encoding="utf-8")[:-2], encoding="utf-8")
    assert read_meta(tmp_path, studio.slug) is None

    state = {"venue": "iclr", "ideas": [{"id": "i1", "title": "Idea One"}]}
    spawned, errors = web_jobs._ar_spawn_children(tmp_path, studio.slug, state, ["i1"])
    assert spawned == []
    assert len(errors) == 1 and studio.slug in errors[0] and "task.json" in errors[0]
    assert sorted(p.name for p in (tmp_path / ".RUD").iterdir() if p.is_dir()) == [studio.slug]
    assert "child_slug" not in state["ideas"][0]


def test_paper_tasks_inherit_their_studios_prefix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The AR loop drives paper tasks spawned by a studio; a boxed studio
    must not spawn papers whose agents run unwrapped."""
    from loom import web_jobs
    from loom import ar_task as ar

    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    for prefix in (PREFIX, None):
        title = "boxed studio" if prefix else "plain studio"
        studio = create_task(
            tmp_path, title, "g", kind=ar.KIND_AR, auto_worktree=False, exec_prefix=prefix
        )
        state = {"venue": "iclr", "ideas": [{"id": "i1", "title": "Idea One"}]}
        _spawned, errors = web_jobs._ar_spawn_children(tmp_path, studio.slug, state, ["i1"])
        assert errors == []
        child_slug = state["ideas"][0]["child_slug"]
        child = read_meta(tmp_path, child_slug)
        assert child is not None and child.slug != studio.slug
        assert child.exec_prefix == list(prefix or [])
        assert ("exec_prefix" in _task_json(tmp_path, child.slug)) is bool(prefix)


def test_pane_command_quotes_the_prefix(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[list[str]] = []

    def run(cmd, *args, **kwargs):
        calls.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(web.subprocess, "run", run)
    monkeypatch.setattr(web.shutil, "which", lambda name, path=None: f"/usr/bin/{name}")
    argv = [*PREFIX, "agent", "-f"]
    ok, err = web.ClaudeRegistry._launch_agent_in_pane("s:0.0", Path("/tmp"), argv)
    assert ok, err
    pane_command = calls[-1][-1]
    expected = shlex.join(["/usr/bin/docker", *argv[1:]])
    assert pane_command.startswith(expected + "; ")
    assert "'/work dir'" in pane_command


# --- HTTP API ---------------------------------------------------------------


@pytest.fixture()
def api(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    launch = tmp_path / "launch"
    (launch / "proj").mkdir(parents=True)
    registry = WebProjectRegistry(tmp_path / "web-projects.json")
    pid, err = registry.add_by_path(str(launch / "proj"))
    assert pid, err
    handler = web.make_handler(
        registry,
        launch,
        tmp_path / "no-skills.md",
        web.ClaudeRegistry(),
        OpenClawClient(),
        activity_watcher=web.AgentActivityWatcher(registry),
    )
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
    base = f"http://127.0.0.1:{httpd.server_address[1]}"

    def call(
        method: str, path: str, body: dict[str, Any] | None
    ) -> tuple[int, dict[str, Any]]:
        url = base + path + "?" + urllib.parse.urlencode({"project": pid})
        req = urllib.request.Request(
            url, data=None if body is None else json.dumps(body).encode(), method=method,
            headers={"Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return resp.status, json.loads(resp.read())
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read())

    yield call, launch / "proj"
    httpd.shutdown()
    httpd.server_close()


def test_api_creates_tasks_with_and_without_prefix(api) -> None:
    call, root = api
    status, created = call("POST", "/api/tasks", {"title": "Plain", "general_goal": "g"})
    assert status == 201, created
    assert "exec_prefix" not in created["meta"]
    assert "exec_prefix" not in _task_json(root, "plain")

    status, created = call(
        "POST", "/api/tasks", {"title": "Boxed", "general_goal": "g", "exec_prefix": PREFIX}
    )
    assert status == 201, created
    assert created["meta"]["exec_prefix"] == PREFIX
    assert _task_json(root, "boxed")["exec_prefix"] == PREFIX


@pytest.mark.parametrize(
    "bad", ["docker exec box", ["docker", ""], ["docker", 1], ["a\nb"], ["a\0b"]]
)
def test_api_rejects_a_bad_prefix_before_creating_anything(api, bad: Any) -> None:
    call, root = api
    status, err = call(
        "POST", "/api/tasks", {"title": "Bad", "general_goal": "g", "exec_prefix": bad}
    )
    assert status == 400 and "exec_prefix" in err["error"]
    assert not (root / ".RUD" / "bad").exists()


def test_api_prefix_is_creation_only(api) -> None:
    """PUT refuses any change to the prefix; echoing the current value back
    (null for a task without one) is accepted and changes nothing."""
    call, root = api
    call("POST", "/api/tasks", {"title": "Boxed", "general_goal": "g", "exec_prefix": PREFIX})
    call("POST", "/api/tasks", {"title": "Plain", "general_goal": "g"})
    for slug, value in (("boxed", ["other"]), ("boxed", None), ("boxed", []), ("plain", ["docker"])):
        status, err = call("PUT", f"/api/tasks/{slug}/meta", {"exec_prefix": value, "title": "x"})
        assert status == 400 and "exec_prefix" in err["error"], (slug, value)
    assert _task_json(root, "boxed")["exec_prefix"] == PREFIX
    assert _task_json(root, "boxed")["title"] == "Boxed"
    assert "exec_prefix" not in _task_json(root, "plain")

    status, ok = call("PUT", "/api/tasks/boxed/meta", {"title": "Renamed"})
    assert status == 200 and ok["meta"]["exec_prefix"] == PREFIX
    status, ok = call("PUT", "/api/tasks/boxed/meta", {"title": "Again", "exec_prefix": PREFIX})
    assert status == 200 and ok["meta"]["exec_prefix"] == PREFIX
    for value in (None, []):
        status, ok = call("PUT", "/api/tasks/plain/meta", {"title": "P", "exec_prefix": value})
        assert status == 200 and "exec_prefix" not in ok["meta"], value
    assert "exec_prefix" not in _task_json(root, "plain")


# --- is the agent running? ----------------------------------------------------

needs_proc = pytest.mark.skipif(
    not Path("/proc/self/cmdline").exists(), reason="reads the process tree from /proc"
)


@pytest.fixture()
def pane_process(monkeypatch: pytest.MonkeyPatch):
    """A real process standing in for a pane's process, and a fake tmux that
    reports it as the pane's pid with the pane's shell in the foreground."""
    import sys

    procs: list[subprocess.Popen] = []

    def spawn(*argv: str) -> None:
        proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)", *argv])
        procs.append(proc)
        real_run = subprocess.run

        def run(cmd, *args, **kwargs):
            if cmd[:2] == ["tmux", "has-session"]:
                return subprocess.CompletedProcess(cmd, 0, "", "")
            if cmd[:2] == ["tmux", "display-message"]:
                out = {"#{pane_pid}": str(proc.pid), "#{pane_current_command}": "bash",
                       "#{pane_dead}": "0"}[cmd[-1]]
                return subprocess.CompletedProcess(cmd, 0, out + "\n", "")
            return real_run(cmd, *args, **kwargs)

        monkeypatch.setattr(web.subprocess, "run", run)

    yield spawn
    for proc in procs:
        proc.kill()
        proc.wait()


@needs_proc
def test_a_wrapped_agent_counts_as_running_when_the_wrapper_names_it(pane_process) -> None:
    """A container exec client is the pane's process; the agent itself runs
    elsewhere (in the container), so only the client's argv names it."""
    pane_process("exec", "-it", "box", "agent", "-f")
    registry = web.ClaudeRegistry()
    assert registry.session_status("p", "t", "cursor", exec_prefix=PREFIX)["agent_running"]
    # Without a prefix nothing changes: only an agent executable counts.
    assert not registry.session_status("p", "t", "cursor")["agent_running"]
    assert not registry.session_status("p", "t", "cursor", exec_prefix=[])["agent_running"]


@needs_proc
def test_a_wrapper_without_the_agent_does_not_count(pane_process) -> None:
    pane_process("exec", "-it", "box", "bash")
    status = web.ClaudeRegistry().session_status("p", "t", "cursor", exec_prefix=PREFIX)
    assert not status["agent_running"]


def test_api_status_and_send_pass_the_tasks_prefix(api, monkeypatch: pytest.MonkeyPatch) -> None:
    """The routes that ask whether the agent runs hand the task's prefix on."""
    call, root = api
    seen: list[Any] = []

    def status(self, project_id, slug, agent="cursor", meta_target="", *, exec_prefix=None):
        seen.append(exec_prefix)
        return {"session": "s", "target": "s:0.0", "tmux_alive": False, "pane_command": "",
                "pane_dead": False, "agent_running": False, "agent": agent}

    monkeypatch.setattr(web.ClaudeRegistry, "session_status", status)
    call("POST", "/api/tasks", {"title": "Boxed", "general_goal": "g", "exec_prefix": PREFIX})
    call("POST", "/api/tasks", {"title": "Plain", "general_goal": "g"})
    for slug in ("boxed", "plain"):
        status_code, _ = call("GET", f"/api/tasks/{slug}/claude-sessions", None)
        assert status_code == 200
    rud_task.update_meta(root, "boxed", tmux_interview_target="s:0.0")
    status_code, err = call("POST", "/api/tasks/boxed/claude/force-send", {"text": "hi"})
    assert status_code == 409, err  # the fake status says no agent runs
    assert seen == [PREFIX, [], PREFIX]
