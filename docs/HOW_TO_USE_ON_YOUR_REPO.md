# Using repo-engineer on your repository

repo-engineer copies your repository, lets a model change the copy through
checked tool calls, and calls the change verified only when your own test
suite passes on it in a sandbox. Your repository is not touched unless you
pass `--apply`. This page goes from install to a reviewed patch.

## What your repository needs

- Python code with a pytest suite that runs as `python -m pytest -q` from
  the repository root. The suite may fail (that can be the task); it must
  import and collect.
- The tests' third-party dependencies where the tests run: see
  [Test dependencies](#test-dependencies). Out of the box there is only
  Python and pytest.
- With a `src/` layout, `pythonpath = ["src"]` in your pytest config
  (`[tool.pytest.ini_options]` in `pyproject.toml`, or `pytest.ini`), so the
  tests import the copy the agent edits (see the notes under option b).

The verify command is always `python -m pytest`, followed only by test paths
or node ids inside the repository and these flags: `-q`, `-qq`, `--quiet`,
`-v`, `-vv`, `--verbose`, `-x`, `--exitfirst`, `-s`, `-l`, `--showlocals`,
`--no-header`, `-r<chars>`, `--tb=<style>`, `--maxfail=<n>`,
`--capture=<method>`, `-k <expr>` and `-m <markers>`.

## Install

Into a virtual environment, from a checkout of repo-engineer. The provider
SDKs are optional extras: `[openai]` (which also serves `--provider local`),
`[gemini]` or `[all]`.

```bash
pip install "path/to/repo-engineer[openai]"
```

## 1. Check that the suite runs: no model, no cost

```bash
repo-engineer check path/to/your-repo
repo-engineer check path/to/your-repo --verify-cmd "python -m pytest -q tests/unit"
```

`check` copies the repository the way `run` does, runs the verify command
once in the selected sandbox, and prints the sandbox (with the image or the
Python it used), the command, pytest's exit status and the JUnit counts. It
never builds a planner or calls a model.

- Exit 0: the suite ran. Failing tests are fine; fixing them can be the task.
- Exit 2: it could not run. Import or collection errors (with a hint that
  points to this page), no tests collected, a timeout, a verify command that
  is not accepted, or a sandbox that is not available.

Fix every exit 2 before a run, or the run spends model calls on a suite that
cannot pass.

## 2. Choose a model

Hosted providers read their key from an environment variable, for example
`GEMINI_API_KEY` for the default provider or `OPENAI_API_KEY`.
`repo-engineer run --help` lists every provider and default; `--api-key-env
VAR` names another variable. Keys are withheld from test processes and
redacted from traces.

A local OpenAI-compatible server (Ollama, vLLM) needs no key:

```bash
repo-engineer run path/to/your-repo --task "..." \
    --provider local --base-url http://localhost:11434/v1 --model <model id>
```

## 3. Dry run

```bash
repo-engineer run path/to/your-repo --task "fix the rounding in invoice totals" \
    --provider gemini --model <model id> --protect tests/ --out ../re-runs
```

The agent works in `<out>/<repo>_<n>/` (default `--out runs`, relative to the
current directory). Keep `--out` outside your repository: a copy into a
directory inside the repository copies itself until it fails with a
RecursionError, and leaves that partial copy inside your repository. The
last lines name the final state, whether verification passed, the steps
used and the sandbox, then the trace and patch paths. Exit status: 0
verified, 1 not verified, 2 a configuration error (nothing ran).

## 4. Read the outputs

Three files sit next to the workspace copy:

- `<run>.patch`: the unified diff from your repository to the verified
  workspace (empty when nothing changed). Review it like a pull request.
- `<run>.state.json`: the final state: `state`, `verified`, `steps_used`,
  `replans`, `files_changed`, `test_results`, `errors`, and `llm_usage`
  (model, calls, tokens, and `cost_usd` when `--prices` knows the model).
- `<run>.trace.jsonl`: one JSON event per line: state changes, planner
  decisions, model calls with latency, tokens and cost, tool calls with their
  observations, context compaction and verification.
  `repo-engineer replay <run>.trace.jsonl --repo path/to/your-repo`
  re-executes it without a model and reports the first event that differs.

## Options worth knowing

- `--protect tests/` (any paths): the agent may not modify them, and they are
  restored before verification, so a run cannot pass by editing your tests.
  Use it whenever the tests are the specification. `--apply` honours it too.
- `--verify-cmd "python -m pytest -q tests/unit"`: verify against a subset (a
  path, `-k <expr>` or `-m <markers>`) when the full suite is slow or needs
  services. Run `check` with the same command first.
- `--apply`: after a verified run, dry-run the patch against your repository,
  then apply it. Refused when the run was not verified or a changed file could
  not be compared. It writes files only: no commit, no push.
- `--prices prices.json`: USD per million tokens by model id, so traces and
  `llm_usage` carry costs (without it there is no cost). Optional keys:
  `cache_read_per_mtok`, `cache_write_per_mtok`. Use your provider's prices;
  the numbers below are placeholders.

  ```json
  {"<model id>": {"input_per_mtok": 1.25, "output_per_mtok": 10.0}}
  ```

- `--max-steps` and `--max-replans` bound a run; `--help` shows the defaults.

## Test dependencies

A test that imports a package the sandbox does not have fails with
`ModuleNotFoundError`, and `check` exits 2. There are two ways to provide
the package.

### a. Docker: an image with your test dependencies

Use this for code you do not fully trust. Each test run gets a fresh
container with no network, a read-only root and workspace, and a small
`/tmp` as the only writable place.

Save as `Dockerfile.repo-engineer` next to your `requirements-test.txt`:

```dockerfile
# The repo-engineer sandbox image plus this repository's test dependencies.
# BASE is the image `repo-engineer sandbox status` prints; build it first
# with `repo-engineer sandbox build`.
ARG BASE
FROM ${BASE}
COPY requirements-test.txt /tmp/requirements-test.txt
RUN pip install --no-cache-dir --disable-pip-version-check --root-user-action=ignore \
      -r /tmp/requirements-test.txt \
 && rm /tmp/requirements-test.txt
```

Build it from your repository root, then name it in `check` and `run`:

```bash
repo-engineer sandbox build    # the pinned base image, once per repo-engineer version
repo-engineer sandbox status   # prints "sandbox image: repo-engineer-sandbox:<tag>"
docker build -f Dockerfile.repo-engineer \
    --build-arg BASE=repo-engineer-sandbox:<tag> -t your-repo-tests .
repo-engineer check path/to/your-repo --sandbox docker --sandbox-image your-repo-tests
repo-engineer run path/to/your-repo --task "..." --sandbox docker --sandbox-image your-repo-tests ...
```

What the sandbox expects from the image:

- `python` on the `PATH` with pytest importable. The base image has both;
  leave pytest as it installs it.
- Packages installed system-wide, as root, at build time (the template does
  this). Tests run as an unprivileged user (uid 65534, or your own uid
  when repo-engineer runs on Linux or macOS as a non-root user) with
  `HOME=/tmp` and no network, so `pip install --user`, a
  virtual environment under `/root`, or a download at test time would fail.
- Your repository is mounted read-only at `/work` and put on the import path
  by the sandbox. Install only its dependencies, not the package itself.
- No `ENTRYPOINT`, `USER` or `WORKDIR`: the sandbox passes the command, user
  and working directory, and an entrypoint would break the command.
- An image named with `--sandbox-image` is never built for you. Rebuild it
  when a new repo-engineer version prints a new tag in `sandbox status`.

If Docker runs inside WSL2, set `REPO_ENGINEER_DOCKER_CMD="wsl -d Ubuntu -e
docker"` and build with that same command.

### b. Local: the Python that runs repo-engineer

With `--sandbox local` (or `auto` when no Docker daemon answers), pytest runs
as `<python> -P -m pytest`, where `<python>` is the interpreter running
repo-engineer; `check` prints its path. It is started without `-I` or `-S`,
so that interpreter's site-packages are on the path. One environment must
hold both repo-engineer and your test dependencies. The checked way is to
install your test dependencies into repo-engineer's environment:

```bash
path/to/repo-engineer-venv/bin/python -m pip install -r requirements-test.txt
# Windows: path\to\repo-engineer-venv\Scripts\python.exe -m pip install -r requirements-test.txt
```

Installing repo-engineer into your project's own environment gives the same
setup, but it needs Python 3.11 or newer and brings `pytest>=9.2`, which
conflicts with a project that pins an older pytest or plugins tied to one.

What works, checked with `repo-engineer check`:

- A package installed in that environment is imported (Windows, and Linux in
  a virtual environment as a non-root user). On POSIX the limits launcher runs
  with `-I -S` itself, then starts pytest as above.
- `PYTHONPATH` is ignored: test runs get an allowlisted environment and it is
  not on the list.
- Your own package, installed in editable mode: with a flat layout the tests
  still import the workspace copy. With a `src/` layout they import your
  original checkout instead, so the agent's edits are never tested, unless
  `pythonpath = ["src"]` is in your pytest config. With that setting the
  workspace copy is imported, installed or not.

The local sandbox limits time, memory and processes, but test code runs as
you, with your files and network. Use Docker for code you do not trust.

## What it will not do

- Run anything but `python -m pytest` with the flags above: no tox, nox,
  make or non-Python test runners.
- Change your repository without `--apply`, or commit, push or open a pull
  request.
- Install packages or reach the network during a Docker test run.
- Copy links: symbolic links and junctions in your repository are skipped
  when it is copied.
- Isolate test code in the local sandbox.
- Make a passing suite mean a correct change: verification shows that your
  tests pass on the patched copy, nothing more. Protect the tests and review
  the patch.
- Index anything but Python: the repo map and symbol tools read `.py` files
  only.
