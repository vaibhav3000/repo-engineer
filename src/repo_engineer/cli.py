"""The repo-engineer command line.

    repo-engineer run <repo> --task "..." [--provider P --model M]
    repo-engineer check <repo> [--verify-cmd CMD] [--sandbox MODE] [--sandbox-image IMAGE]
    repo-engineer replay <trace.jsonl> [--repo <repo>]
    repo-engineer mcp-serve <workspace>
    repo-engineer bench [--live --provider P --model M --attempts 3]
    repo-engineer sandbox status|build

`run` never touches the repository it is given: the agent works in a copy,
and the verified change is written next to the audit trace as a patch. With
--apply that patch is applied to the repository, after a dry run, and only
when verification passed. Exit status: 0 verified, 1 not verified, 2 a
configuration error (nothing ran).

`check` is the zero-cost readiness test: it copies the repository the same
way, runs the verify command once in the chosen sandbox and reports what
pytest found, without building a planner or calling a model. Exit status: 0
the suite ran (failing tests included), 2 it could not run.
"""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from . import __version__
from .agent import AgentRuntime, prepare_workspace
from .jail import JailViolation
from .models import PROVIDERS, ConfigurationError, create_adapter
from .planner import ConfigurationError as PlannerConfigurationError
from .planner import LLMPlanner, Planner
from .sandbox import (
    SANDBOX_MODES,
    DockerSandbox,
    LocalSandbox,
    Sandbox,
    SandboxError,
    SandboxRun,
    select_sandbox,
)
from .state import ToolCall
from .tools import Permission, Policy, ToolRegistry
from .trace import PriceTable, TraceWriter

DEFAULT_VERIFY_CMD = "python -m pytest -q"
DESCRIPTION = "A verified tool-using coding agent with a sandboxed runtime."
PERMISSION_NAMES = {
    "read": Permission.READ_ONLY,
    "mutate": Permission.MUTATING,
    "execute": Permission.EXECUTION,
}
DEPENDENCY_RECIPE = "docs/HOW_TO_USE_ON_YOUR_REPO.md (section: Test dependencies)"
# Output that means pytest could not import or collect the tests.
COLLECTION_MARKERS = ("ModuleNotFoundError", "ImportError", "error during collection")
# pytest exit statuses when the suite did not run to the end.
PYTEST_DID_NOT_RUN = {
    2: "pytest was interrupted (usually errors while collecting the tests)",
    3: "pytest hit an internal error",
    4: "pytest could not start (a usage error, or a conftest.py that fails to import)",
    5: "pytest collected no tests",
}
CHECK_OUTPUT_LINES = 30


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.handler(args))
    except (ConfigurationError, PlannerConfigurationError, SandboxError, ValueError) as exc:
        print(f"repo-engineer: {exc}", file=sys.stderr)
        return 2


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="repo-engineer", description=DESCRIPTION)
    parser.add_argument("--version", action="version", version=f"repo-engineer {__version__}")
    commands = parser.add_subparsers(dest="command", required=True)

    run = commands.add_parser("run", help="run the agent on a copy of a repository")
    run.add_argument("repo", type=Path, help="the repository; the agent works on a copy")
    run.add_argument("--task", required=True, help="what to change, in plain words")
    _verify_option(run)
    run.add_argument(
        "--protect",
        nargs="*",
        default=[],
        metavar="PATH",
        help="paths the agent may not modify, such as tests/ (default: none)",
    )
    _model_options(run)
    _sandbox_option(run)
    run.add_argument(
        "--max-steps",
        type=int,
        default=40,
        help="most planner steps before the run stops unverified (default: %(default)s)",
    )
    run.add_argument(
        "--max-replans",
        type=int,
        default=4,
        help="most returns to planning after a failed verification (default: %(default)s)",
    )
    run.add_argument(
        "--out",
        type=Path,
        default=Path("runs"),
        help="directory for the workspace copy, trace, state and patch (default: %(default)s)",
    )
    run.add_argument(
        "--prices", type=Path, help="JSON price table for cost accounting (default: no costs)"
    )
    run.add_argument(
        "--mcp-config", type=Path, help="JSON list of external MCP servers (default: none)"
    )
    run.add_argument(
        "--apply",
        action="store_true",
        help="apply the verified patch to the repository, after a dry run",
    )
    run.set_defaults(handler=cmd_run)

    check = commands.add_parser(
        "check",
        help="check that a repository's tests run, without calling a model",
        description="Copy a repository the way run does and run its verify command once in "
        "the chosen sandbox. No planner is built and no model is called. Exit status: 0 "
        "the suite ran (failing tests are fine), 2 it could not run.",
    )
    check.add_argument("repo", type=Path, help="the repository; it is copied, never changed")
    _verify_option(check)
    _sandbox_option(check)
    check.set_defaults(handler=cmd_check)

    replay = commands.add_parser("replay", help="re-execute a recorded run offline")
    replay.add_argument("trace", type=Path, help="a <run>.trace.jsonl file")
    replay.add_argument(
        "--repo",
        type=Path,
        help="starting repository (default: found for benchmark tasks)",
    )
    _sandbox_option(replay)
    replay.set_defaults(handler=cmd_replay)

    serve = commands.add_parser("mcp-serve", help="serve a workspace's tools over MCP (stdio)")
    serve.add_argument("workspace", type=Path, help="the directory whose tools are served")
    serve.add_argument(
        "--protect",
        nargs="*",
        default=[],
        metavar="PATH",
        help="paths no client may modify (default: none)",
    )
    serve.add_argument(
        "--deny",
        nargs="*",
        default=[],
        choices=sorted(PERMISSION_NAMES),
        help="permission classes to refuse (default: none)",
    )
    _sandbox_option(serve)
    serve.set_defaults(handler=cmd_mcp_serve)

    bench = commands.add_parser("bench", help="run the benchmark")
    bench.add_argument(
        "--results",
        type=Path,
        default=Path("results"),
        help="directory for the result files (default: %(default)s)",
    )
    bench.add_argument("--live", action="store_true", help="use a model instead of the recipes")
    bench.add_argument(
        "--attempts",
        type=int,
        default=3,
        help="attempts per task with --live, for pass@k (default: %(default)s)",
    )
    bench.add_argument("--tasks", nargs="*", help="task ids (default: all)")
    _model_options(bench)
    _sandbox_option(bench)
    bench.set_defaults(handler=cmd_bench)

    sandbox = commands.add_parser("sandbox", help="inspect or build the Docker sandbox")
    sandbox.add_argument(
        "action",
        choices=("status", "build"),
        help="status: which backend auto picks; build: build the pinned image",
    )
    sandbox.set_defaults(handler=cmd_sandbox)
    return parser


def _verify_option(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--verify-cmd",
        default=DEFAULT_VERIFY_CMD,
        help="the pytest command that decides verification; only python -m pytest with "
        "allowlisted flags and test paths may run (default: %(default)s)",
    )


def _model_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--planner",
        choices=("native", "json"),
        default="native",
        help="native: the model calls tools directly; json: the older JSON planner, "
        "configured through REPO_ENGINEER_LLM_* variables (default: %(default)s)",
    )
    parser.add_argument(
        "--provider",
        choices=PROVIDERS,
        default="gemini",
        help="model provider for the native planner; local is any OpenAI-compatible "
        "server at --base-url (default: %(default)s)",
    )
    parser.add_argument("--model", default=None, help="model id (required for the native planner)")
    parser.add_argument(
        "--base-url",
        default=None,
        help="endpoint for --provider local, for example http://localhost:11434/v1",
    )
    parser.add_argument(
        "--api-key-env",
        default=None,
        metavar="VAR",
        help="environment variable holding the API key (default: the provider's own, "
        "for example GEMINI_API_KEY; none for local)",
    )
    parser.add_argument(
        "--context-budget",
        type=int,
        default=100_000,
        help="estimated tokens of conversation kept before old tool results are "
        "replaced by stubs (default: %(default)s)",
    )


def _sandbox_option(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--sandbox",
        choices=SANDBOX_MODES,
        default="auto",
        help="where tests run: docker (isolated container), local (this Python environment) "
        "or auto (docker when a Linux daemon answers) (default: %(default)s)",
    )
    parser.add_argument(
        "--sandbox-image",
        default=None,
        metavar="IMAGE",
        help="Docker image for test runs, for repositories whose tests need more than "
        "pytest (default: the pinned sandbox image)",
    )


def sandbox_from(args: argparse.Namespace) -> Sandbox:
    """The sandbox the command-line options ask for."""
    return select_sandbox(args.sandbox, image=args.sandbox_image)


# ------------------------------------------------------------- run


def cmd_run(args: argparse.Namespace) -> int:
    repo: Path = args.repo.resolve()
    if not repo.is_dir():
        raise ValueError(f"{repo} is not a directory")
    planner = _planner(args)  # fails on missing credentials before anything is copied
    prices = PriceTable.load(args.prices) if args.prices else PriceTable.empty()
    if hasattr(planner, "prices"):
        planner.prices = prices  # type: ignore[attr-defined]
    servers = _mcp_servers(args.mcp_config) if args.mcp_config else []
    sandbox = sandbox_from(args)
    out: Path = args.out.resolve()
    workspace = prepare_workspace(repo, out, _name(repo.name))
    run_id = workspace.name
    task = {
        "task_id": run_id,
        "description": args.task,
        "verify_cmd": args.verify_cmd,
        "protected_paths": list(args.protect),
    }
    registry = ToolRegistry(workspace, sandbox=sandbox)
    trace_path = out / f"{run_id}.trace.jsonl"
    with TraceWriter(trace_path) as writer:
        runtime = AgentRuntime(
            registry, planner, max_steps=args.max_steps, max_replans=args.max_replans, events=writer
        )
        if servers:
            from .mcp_tools import ExternalTools

            with ExternalTools(registry, servers):
                state = runtime.run_task(task)
        else:
            state = runtime.run_task(task)
    (out / f"{run_id}.state.json").write_text(
        json.dumps(state.to_dict(), indent=2), encoding="utf-8"
    )
    patch, not_compared = registry.snapshot.diff_report()
    patch_path = out / f"{run_id}.patch"
    patch_path.write_text(
        "" if patch == "(no changes)" else patch + "\n", encoding="utf-8", newline="\n"
    )
    print(
        f"{state.state.value}: verified={state.verified} steps={state.steps_used} sandbox={sandbox.name}"
    )
    print(f"trace: {trace_path}\npatch: {patch_path}")
    if not_compared:
        print("not compared (too large or over the size budget): " + ", ".join(not_compared))
    if not state.verified:
        return 1
    if args.apply and not_compared:
        raise ValueError(
            "refusing --apply: some changed files could not be compared, so the patch is "
            "incomplete: " + ", ".join(not_compared)
        )
    if args.apply and patch != "(no changes)":
        _apply(repo, patch, args.protect)
    return 0


def _planner(args: argparse.Namespace) -> Planner:
    if args.planner == "json":
        return LLMPlanner()
    if not args.model:
        raise ValueError("--model is required for a model-backed run")
    from .native_planner import NativeToolPlanner

    adapter = create_adapter(
        args.provider, args.model, base_url=args.base_url, api_key_env=args.api_key_env
    )
    return NativeToolPlanner(adapter, context_budget_tokens=args.context_budget)


def _apply(repo: Path, patch: str, protect: Sequence[str] = ()) -> None:
    """Apply the verified patch to the original repository, dry run first.

    The task's protected paths are protected here too, so the patch can only
    change what the agent was allowed to change.
    """
    registry = ToolRegistry(repo)
    registry.protect(protect)
    for dry_run in (True, False):
        observation = registry.execute(
            ToolCall("apply_patch", {"patch": patch, "dry_run": dry_run})
        )
        if not observation.ok:
            raise ValueError(f"the verified patch does not apply to {repo}: {observation.error}")
    print(f"applied the verified patch to {repo}")


def _mcp_servers(path: Path) -> list[Any]:
    from .mcp_tools import ExternalServer

    servers = []
    for entry in json.loads(path.read_text(encoding="utf-8")):
        servers.append(
            ExternalServer(
                name=entry["name"],
                command=tuple(entry["command"]),
                permission=Permission(entry.get("permission", "EXECUTION")),
                path_args={k: tuple(v) for k, v in entry.get("path_args", {}).items()},
                timeout_s=float(entry.get("timeout_s", 60.0)),
            )
        )
    return servers


def _name(raw: str) -> str:
    return "".join(c if c.isalnum() or c in "-_" else "_" for c in raw) or "repo"


# ------------------------------------------------------------- check


def cmd_check(args: argparse.Namespace) -> int:
    """Run the verify command once on a copy of the repository; never call a model."""
    repo: Path = args.repo.resolve()
    if not repo.is_dir():
        raise ValueError(f"{repo} is not a directory")
    sandbox = sandbox_from(args)
    print(f"sandbox: {_describe(sandbox)}")
    print(f"command: {args.verify_cmd}")
    with tempfile.TemporaryDirectory(
        prefix="repo_engineer_check_", ignore_cleanup_errors=True
    ) as scratch:
        workspace = prepare_workspace(repo, Path(scratch), _name(repo.name))
        registry = ToolRegistry(workspace, sandbox=sandbox)
        try:
            pytest_args = registry.parse_test_command(args.verify_cmd)
        except JailViolation as exc:
            raise ValueError(f"the verify command is not accepted: {exc}") from exc
        invocation = registry.pytest_invocation(pytest_args, junit=True)
        result = sandbox.run_pytest(workspace, invocation, registry.exec_timeout_s)
        output = registry.redact(result.output)
        timeout_s = registry.exec_timeout_s
    return _report_check(result, output, timeout_s)


def _describe(sandbox: Sandbox) -> str:
    if isinstance(sandbox, DockerSandbox):
        return f"docker (image {sandbox.image})"
    if isinstance(sandbox, LocalSandbox):
        return f"local (python {sys.executable})"
    return sandbox.name


def _report_check(result: SandboxRun, output: str, timeout_s: float) -> int:
    """Print what the baseline run found; 0 when the suite ran, 2 when it could not."""
    if result.timed_out or result.exit_code is None:
        print(f"pytest exit status: none (stopped after {timeout_s:.0f}s)")
        problem: str | None = "the suite did not finish within the time limit"
    else:
        print(f"pytest exit status: {result.exit_code}")
        problem = PYTEST_DID_NOT_RUN.get(result.exit_code)
        if problem is None and result.exit_code not in (0, 1):
            problem = f"pytest exited with status {result.exit_code}"
    report = result.report
    if report is None:
        print("tests: no JUnit report")
        if problem is None:
            problem = "pytest wrote no JUnit report, so the results cannot be counted"
    else:
        print(
            f"tests: {report.passed} passed, {report.failures} failed, "
            f"{report.errors} errors, {report.skipped} skipped"
        )
    if problem is None:
        if report is not None and (report.failures or report.errors):
            print("ready: the suite runs; failing tests are fine, fixing them can be the task")
        else:
            print("ready: the suite runs")
        return 0
    lines = output.rstrip("\n").splitlines()[-CHECK_OUTPUT_LINES:]
    if lines:
        print("pytest output (last lines):")
        print("\n".join(f"  {line}" for line in lines))
    print(f"not ready: {problem}")
    if result.exit_code in (2, 4) or any(marker in output for marker in COLLECTION_MARKERS):
        print(
            "hint: the tests could not be imported or collected. If a package is missing, "
            "install the repository's test dependencies where the tests run; see "
            + DEPENDENCY_RECIPE
        )
    return 2


# ------------------------------------------------------------- other commands


def cmd_replay(args: argparse.Namespace) -> int:
    from .replay import replay

    report = replay(args.trace, repo=args.repo, sandbox=sandbox_from(args))
    if report.reproduced:
        print(f"reproduced: {report.compared} events match; final state {report.final_state}")
        return 0
    print(f"not reproduced: {report.first_difference}")
    return 1


def cmd_mcp_serve(args: argparse.Namespace) -> int:
    from .mcp_server import serve_stdio

    policy = {PERMISSION_NAMES[name]: Policy.DENY for name in args.deny}
    registry = ToolRegistry(args.workspace, policy=policy, sandbox=sandbox_from(args))
    registry.protect(args.protect)
    serve_stdio(registry)
    return 0


def cmd_bench(args: argparse.Namespace) -> int:
    sandbox = sandbox_from(args)
    if not args.live:
        from .benchmark.harness import main as scripted

        return scripted(args.results, sandbox=sandbox)
    from .benchmark.harness import load_tasks
    from .benchmark.live import run_live_benchmark

    if not args.model:
        raise ValueError("--model is required for a live benchmark")
    _planner(args)  # fail fast on missing credentials
    task_ids = args.tasks or [t["task_id"] for t in load_tasks()]
    path = run_live_benchmark(
        task_ids, args.attempts, args.results / "llm_runs", lambda: _planner(args), sandbox=sandbox
    )
    summary = json.loads(path.read_text(encoding="utf-8"))["summary"]
    print(json.dumps(summary, indent=2))
    print(f"wrote {path}")
    return 0


def cmd_sandbox(args: argparse.Namespace) -> int:
    docker = DockerSandbox()
    if args.action == "build":
        docker.require_available()
        docker.build_image()
        print(f"built {docker.image}")
        return 0
    available = docker.available()
    print(f"docker command: {' '.join(docker.docker_cmd)}")
    print(f"docker available: {available}")
    print(f"sandbox image: {docker.image}")
    print(f"auto selects: {'docker' if available else 'local'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
