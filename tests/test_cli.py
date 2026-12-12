"""The repo-engineer command line: run, check, replay, mcp-serve, bench and sandbox."""

from __future__ import annotations

import argparse
import json
import shutil
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest

from repo_engineer import cli
from repo_engineer.benchmark.harness import TASK_DIR
from repo_engineer.models import Message, ModelReply, ModelToolCall, Usage
from repo_engineer.schema import ToolSchema

FIX = {
    "path": "shop/cart.py",
    "old_text": "for i in range(len(items) - 1):",
    "new_text": "for i in range(len(items)):",
}


class ScriptedAdapter:
    provider = "scripted"
    model = "scripted-model"

    def __init__(self) -> None:
        self.replies = [
            ModelReply(
                "", (ModelToolCall("c1", "apply_edit", FIX, ""),), "tool_use", Usage(10, 2), "m"
            ),
            ModelReply("", (ModelToolCall("c2", "finish", {}, ""),), "tool_use", Usage(10, 2), "m"),
        ]

    def complete(
        self, system: str, messages: Sequence[Message], tools: Sequence[ToolSchema]
    ) -> ModelReply:
        return self.replies.pop(0)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    target = tmp_path / "cart-repo"
    shutil.copytree(TASK_DIR / "task_01_fix_off_by_one", target)
    (target / "task.json").unlink()
    return target


@pytest.fixture
def scripted(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli, "create_adapter", lambda *args, **kwargs: ScriptedAdapter())


def run_args(repo: Path, out: Path, *extra: str) -> list[str]:
    return [
        "run",
        str(repo),
        "--task",
        "The cart total skips the last item; fix it.",
        "--provider",
        "openai",
        "--model",
        "scripted-model",
        "--sandbox",
        "local",
        "--protect",
        "tests/",
        "--verify-cmd",
        "python -m pytest -q tests/",
        "--out",
        str(out),
        *extra,
    ]


def test_run_writes_a_trace_a_state_and_the_verified_patch(
    repo: Path, tmp_path: Path, scripted: None, capsys: pytest.CaptureFixture[str]
) -> None:
    out = tmp_path / "out"
    assert cli.main(run_args(repo, out)) == 0
    (trace,) = out.glob("*.trace.jsonl")
    kinds = [json.loads(line)["kind"] for line in trace.read_text(encoding="utf-8").splitlines()]
    assert kinds[0] == "run_start" and kinds[-1] == "run_end" and "model_call" in kinds
    (state,) = out.glob("*.state.json")
    assert json.loads(state.read_text(encoding="utf-8"))["verified"] is True
    (patch,) = out.glob("*.patch")
    assert "+    for i in range(len(items)):" in patch.read_text(encoding="utf-8")
    # The original repository is untouched without --apply.
    assert "len(items) - 1" in (repo / "shop" / "cart.py").read_text(encoding="utf-8")
    assert "COMPLETE" in capsys.readouterr().out


def test_run_apply_writes_the_patch_into_the_repository(
    repo: Path, tmp_path: Path, scripted: None
) -> None:
    assert cli.main(run_args(repo, tmp_path / "out", "--apply")) == 0
    assert "range(len(items)):" in (repo / "shop" / "cart.py").read_text(encoding="utf-8")


def test_run_without_credentials_stops_before_doing_anything(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    assert cli.main(run_args(repo, tmp_path / "out")) == 2
    err = capsys.readouterr().err
    assert "OPENAI_API_KEY" in err
    assert not (tmp_path / "out").exists()
    # The way out it names is one the command line offers.
    assert "scripted" not in err.lower()
    assert "--provider local --base-url" in err


def test_the_json_planner_without_credentials_names_a_real_alternative(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    for name in ("REPO_ENGINEER_LLM_PROVIDER", "REPO_ENGINEER_LLM_KEY_ENV", "GEMINI_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    assert cli.main([*run_args(repo, tmp_path / "out"), "--planner", "json"]) == 2
    err = capsys.readouterr().err
    assert "GEMINI_API_KEY" in err and "scripted" not in err.lower()
    assert "--provider local --base-url" in err


def test_replay_reproduces_a_cli_run(
    repo: Path, tmp_path: Path, scripted: None, capsys: pytest.CaptureFixture[str]
) -> None:
    out = tmp_path / "out"
    cli.main(run_args(repo, out))
    (trace,) = out.glob("*.trace.jsonl")
    capsys.readouterr()
    assert cli.main(["replay", str(trace), "--repo", str(repo), "--sandbox", "local"]) == 0
    assert "reproduced" in capsys.readouterr().out


def test_bench_regenerates_the_scripted_results(tmp_path: Path) -> None:
    results = tmp_path / "results"
    assert cli.main(["bench", "--sandbox", "local", "--results", str(results)]) == 0
    data = json.loads((results / "benchmark_results.json").read_text(encoding="utf-8"))
    assert data["summary"]["n_success"] == data["summary"]["n_tasks"]


def test_sandbox_status_names_the_backend(capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["sandbox", "status"]) == 0
    assert "auto selects:" in capsys.readouterr().out


def test_mcp_serve_speaks_mcp_over_stdio(tmp_path: Path) -> None:
    pytest.importorskip("mcp")
    import anyio
    from mcp import Client, StdioServerParameters

    workspace = tmp_path / "ws"
    workspace.mkdir()
    (workspace / "a.py").write_text("x = 1\n", encoding="utf-8")
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "repo_engineer", "mcp-serve", str(workspace), "--sandbox", "local"],
    )

    async def main() -> Any:
        async with Client(params) as client:
            tools = await client.list_tools()
            result = await client.call_tool("read_file", {"path": "a.py"})
            return tools, result

    tools, result = anyio.run(main)
    assert "apply_patch" in {t.name for t in tools.tools}
    assert not result.is_error and "x = 1" in result.content[0].text


def test_a_live_bench_without_credentials_stops_cleanly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    code = cli.main(["bench", "--live", "--model", "m", "--results", str(tmp_path)])
    assert code == 2 and "GEMINI_API_KEY" in capsys.readouterr().err
    assert not (tmp_path / "llm_runs").exists()


def test_a_custom_sandbox_image_reaches_the_docker_sandbox(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from repo_engineer.sandbox import DockerSandbox

    monkeypatch.setattr(DockerSandbox, "available", lambda self: True)
    args = cli.build_parser().parse_args(
        ["replay", "t.jsonl", "--sandbox", "docker", "--sandbox-image", "team/tests:1"]
    )
    sandbox = cli.sandbox_from(args)
    assert isinstance(sandbox, DockerSandbox) and sandbox.image == "team/tests:1"


def test_apply_is_refused_when_a_change_could_not_be_compared(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Found by the Step 2 review: an unreadable file used to become a deletion."""
    big = {"path": "notes.txt", "content": "\u00e9" * 600_000}  # 1.2 MB of UTF-8
    adapter = ScriptedAdapter()
    adapter.replies.insert(
        0,
        ModelReply("", (ModelToolCall("c0", "write_file", big, ""),), "tool_use", Usage(1, 1), "m"),
    )
    monkeypatch.setattr(cli, "create_adapter", lambda *args, **kwargs: adapter)
    before = sorted(p.name for p in repo.rglob("*"))
    assert cli.main(run_args(repo, tmp_path / "out", "--apply")) == 2
    assert "could not be compared" in capsys.readouterr().err
    assert sorted(p.name for p in repo.rglob("*")) == before
    assert "len(items) - 1" in (repo / "shop" / "cart.py").read_text(encoding="utf-8")


def test_apply_honours_protected_paths(repo: Path) -> None:
    patch = (
        "--- a/tests/test_cart.py\n+++ b/tests/test_cart.py\n"
        "@@ -1 +1 @@\n-"
        + (repo / "tests" / "test_cart.py").read_text(encoding="utf-8").splitlines()[0]
        + "\n+import os\n"
    )
    with pytest.raises(ValueError, match="protected"):
        cli._apply(repo, patch, ["tests/"])


# ------------------------------------------------------------- help


def help_text(capsys: pytest.CaptureFixture[str], *argv: str) -> str:
    with pytest.raises(SystemExit) as exited:
        cli.main([*argv, "--help"])
    assert exited.value.code == 0
    return " ".join(capsys.readouterr().out.split())  # argparse wraps to the terminal width


def test_run_help_shows_the_defaults(capsys: pytest.CaptureFixture[str]) -> None:
    text = help_text(capsys, "run")
    for default in (
        "(default: python -m pytest -q)",
        "(default: gemini)",
        "(default: native)",
        "(default: auto)",
        "(default: 40)",
        "(default: 4)",
        "(default: runs)",
        "(default: 100000)",
    ):
        assert default in text


def test_check_and_bench_help_show_the_shared_defaults(
    capsys: pytest.CaptureFixture[str],
) -> None:
    check = help_text(capsys, "check")
    assert "(default: python -m pytest -q)" in check and "(default: auto)" in check
    bench = help_text(capsys, "bench")
    assert "(default: gemini)" in bench and "(default: 3)" in bench


def test_every_option_of_every_command_has_help() -> None:
    parser = cli.build_parser()
    (commands,) = [a for a in parser._actions if isinstance(a, argparse._SubParsersAction)]
    missing = [
        f"{name} {action.dest}"
        for name, sub in commands.choices.items()
        for action in sub._actions
        if not action.help
    ]
    assert missing == []


# ------------------------------------------------------------- check


@pytest.fixture
def no_planner(monkeypatch: pytest.MonkeyPatch) -> None:
    """check must work without a model: building any planner fails the test."""

    def refuse(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("check built a planner")

    monkeypatch.setattr(cli, "_planner", refuse)
    monkeypatch.setattr(cli, "create_adapter", refuse)
    monkeypatch.setattr(cli, "LLMPlanner", refuse)


def make_repo(root: Path, tests: str) -> Path:
    repo = root / "their-repo"
    (repo / "tests").mkdir(parents=True)
    (repo / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    (repo / "tests" / "test_calc.py").write_text(tests, encoding="utf-8")
    return repo


def check(repo: Path) -> int:
    return cli.main(["check", str(repo), "--sandbox", "local"])


def test_check_a_passing_suite_is_ready(
    tmp_path: Path,
    no_planner: None,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo = make_repo(
        tmp_path, "from calc import add\n\ndef test_add():\n    assert add(2, 3) == 5\n"
    )
    before = sorted(p.relative_to(repo).as_posix() for p in repo.rglob("*"))
    monkeypatch.chdir(tmp_path)
    assert check(repo) == 0
    out = capsys.readouterr().out
    assert "sandbox: local" in out and "command: python -m pytest -q" in out
    assert "pytest exit status: 0" in out
    assert "tests: 1 passed, 0 failed, 0 errors, 0 skipped" in out
    assert "hint:" not in out
    # Nothing is written into the repository or a runs/ directory.
    assert sorted(p.relative_to(repo).as_posix() for p in repo.rglob("*")) == before
    assert not (tmp_path / "runs").exists()


def test_check_a_failing_test_still_counts_as_ready(
    tmp_path: Path, no_planner: None, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = make_repo(
        tmp_path,
        "from calc import add\n\n"
        "def test_add():\n    assert add(2, 3) == 5\n\n"
        "def test_add_negative():\n    assert add(-1, -1) == 0\n",
    )
    assert check(repo) == 0
    out = capsys.readouterr().out
    assert "pytest exit status: 1" in out
    assert "tests: 1 passed, 1 failed, 0 errors, 0 skipped" in out
    assert "failing tests are fine" in out


def test_check_an_import_error_is_not_ready_and_points_to_the_recipe(
    tmp_path: Path, no_planner: None, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = make_repo(
        tmp_path,
        "import repo_engineer_absent_dependency\n\ndef test_nothing():\n    assert True\n",
    )
    assert check(repo) == 2
    out = capsys.readouterr().out
    assert "pytest exit status: 2" in out
    assert "ModuleNotFoundError" in out and "repo_engineer_absent_dependency" in out
    assert "not ready:" in out
    assert "hint:" in out and "HOW_TO_USE_ON_YOUR_REPO.md" in out


def test_check_a_repository_without_tests_is_not_ready(
    tmp_path: Path, no_planner: None, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = make_repo(tmp_path, "")
    assert check(repo) == 2
    out = capsys.readouterr().out
    assert "pytest exit status: 5" in out and "collected no tests" in out


def test_check_refuses_a_verify_command_run_would_refuse(
    tmp_path: Path, no_planner: None, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = make_repo(tmp_path, "def test_ok():\n    assert True\n")
    code = cli.main(["check", str(repo), "--sandbox", "local", "--verify-cmd", "make test"])
    assert code == 2 and "not accepted" in capsys.readouterr().err
