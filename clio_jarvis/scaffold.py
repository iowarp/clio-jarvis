"""Make a package repository around one script, so a script of your own runs as a package.

    python -m clio_jarvis new REPO PACKAGE --script analysis.py --dest DIR \\
        [--param name=default ...] [--output PATTERN ...] [--needs REQUIREMENT ...] \\
        [--summary TEXT]

A JARVIS package is what a site keeps of a run: its parameters, what it wrote, how long it
took, and a name the next run or another person can call. Writing one by hand means a
repository, a copy of the shared helpers and five files, which is a lot for a script that
converts, segments or measures something once. This writes all of it from the script.

The result is an ordinary repository that ``python -m REPO validate`` accepts and that
``jarvis repo add`` takes: ``pkg.py`` runs the script on one node with every parameter as
``--name value`` and ``--out RUN_DIR``, keeps its output in ``run.log`` and records the run
in ``clio-run-result.json``. Edit ``pkg.py`` and ``contract.yaml`` afterwards for anything
the script needs beyond that (MPI, a view of its output, a tighter parameter range).
"""

from __future__ import annotations

import json
import re
import shutil
from dataclasses import dataclass, field
from pathlib import Path

from ._contract.spec import REPO_PACKAGES_DIR, REPO_ROOT, load_contract

#: This repository's import name, replaced by the new repository's in every copied file.
SOURCE_NAME = REPO_PACKAGES_DIR.name
NAME_PATTERN = re.compile(r"^[a-z][a-z0-9_]{0,62}$")
RESERVED = {"run_dir", "walltime", "queue", "threads", "ppn", "cores_per_node", "out"}
#: A package states what it installs; a script that imports nothing extra names the one
#: requirement the repository itself already has, so the install step is a no-op.
NO_REQUIREMENTS = "pyyaml>=6"
COPIED_SUFFIXES = {".py", ".json", ".yaml", ".toml", ".md", ".txt"}


class ScaffoldError(ValueError):
    """The request cannot become a package; the message says which part and why."""


@dataclass(frozen=True)
class Parameter:
    """One value the script takes as ``--name value``."""

    name: str
    default: str | int | float

    @property
    def type_name(self) -> str:
        return type(self.default).__name__


@dataclass(frozen=True)
class Request:
    """What the caller asked for."""

    repo: str
    package: str
    script: Path
    dest: Path
    parameters: tuple[Parameter, ...] = ()
    outputs: tuple[str, ...] = ()
    needs: tuple[str, ...] = ()
    summary: str = ""
    written: list[str] = field(default_factory=list, compare=False)


def parse_parameter(text: str) -> Parameter:
    """``name=default``: the default's form (integer, number, text) is the parameter's type."""

    name, mark, raw = text.partition("=")
    name = name.strip()
    if not mark or not NAME_PATTERN.match(name):
        raise ScaffoldError(f"parameter {text!r}: write it as name=default, name in lower_snake_case")
    if name in RESERVED:
        raise ScaffoldError(f"parameter {name!r} is one every package already has; choose another name")
    raw = raw.strip()
    for cast in (int, float):
        try:
            return Parameter(name, cast(raw))
        except ValueError:
            continue
    return Parameter(name, raw)


def _check(request: Request) -> None:
    for label, value in (("repository", request.repo), ("package", request.package)):
        if not NAME_PATTERN.match(value):
            raise ScaffoldError(f"{label} name {value!r}: lower_snake_case, starting with a letter")
    if request.repo == SOURCE_NAME:
        raise ScaffoldError(f"repository name {request.repo!r} is this repository's own; choose another")
    if not request.script.is_file():
        raise ScaffoldError(f"script {request.script} is not a file")
    root = request.dest / request.repo
    if root.exists():
        if not (root / request.repo / "_contract").is_dir():
            raise ScaffoldError(f"{root} exists and is not a repository made here; choose another name")
        if (root / request.repo / request.package).exists():
            raise ScaffoldError(f"{root} already has a package {request.package}; remove it or choose another name")
    seen: set[str] = set()
    for parameter in request.parameters:
        if parameter.name in seen:
            raise ScaffoldError(f"parameter {parameter.name!r} is given twice")
        seen.add(parameter.name)
    for pattern in request.outputs:
        if pattern.startswith(("/", "\\")) or ".." in Path(pattern).parts:
            raise ScaffoldError(f"output {pattern!r}: give it relative to the run directory")


def _class_name(package: str) -> str:
    return "".join(part.capitalize() for part in package.split("_"))


def _output_name(pattern: str, taken: set[str]) -> str:
    stem = re.sub(r"[^a-z0-9]+", "-", Path(pattern).name.lower()).strip("-") or "output"
    name, count = stem[:60], 2
    while name in taken:
        name, count = f"{stem[:56]}-{count}", count + 1
    taken.add(name)
    return name


def _copy_shared(request: Request, root: Path) -> None:
    """The helpers every package imports, under the new repository's name."""

    shutil.copytree(REPO_ROOT / "schemas", root / "schemas")
    package_root = root / request.repo
    shutil.copytree(REPO_PACKAGES_DIR / "_contract", package_root / "_contract")
    for name in ("__init__.py", "__main__.py"):
        shutil.copyfile(REPO_PACKAGES_DIR / name, package_root / name)
    for path in package_root.rglob("*"):
        if path.is_dir() and path.name == "__pycache__":
            shutil.rmtree(path)
    display = request.repo.replace("_", "-")
    for path in sorted(package_root.rglob("*")):
        if not path.is_file() or path.suffix not in COPIED_SUFFIXES:
            continue
        text = path.read_text(encoding="utf-8")
        renamed = text.replace(SOURCE_NAME, request.repo).replace(SOURCE_NAME.replace("_", "-"), display)
        if renamed != text:
            path.write_text(renamed, encoding="utf-8", newline="\n")
    requirements = ["jarvis-cd>=1.8.1", "pyyaml>=6", "jsonschema>=4.18", "psutil>=5.9"]
    (root / "pyproject.toml").write_text(
        "\n".join(
            [
                "[build-system]",
                'requires = ["setuptools>=68"]',
                'build-backend = "setuptools.build_meta"',
                "",
                "[project]",
                f'name = "{display}"',
                'version = "0.1.0"',
                f'description = "JARVIS package {request.package}, made from {request.script.name}"',
                'requires-python = ">=3.10"',
                f"dependencies = {json.dumps(requirements)}",
                "",
                "[tool.setuptools.packages.find]",
                'where = ["."]',
                f'include = ["{request.repo}*"]',
                "",
                "[tool.setuptools.package-data]",
                '"*" = ["*.yaml"]',
                "",
            ]
        ),
        encoding="utf-8",
        newline="\n",
    )


def _pkg_py(request: Request) -> str:
    install_line = (
        '            {"name": "install_method", "msg": "Installer for what the script imports", '
        '"type": str, "default": "pip"},'
    )
    query_line = (
        '            {"name": "install_query", "msg": "pip requirements of the script", "type": str, '
        f'"default": {json.dumps(" ".join(request.needs) or NO_REQUIREMENTS)}}},'
    )
    menu = [install_line, query_line]
    for parameter in request.parameters:
        menu.append(
            f'            {{"name": {json.dumps(parameter.name)}, "msg": "Passed to the script as '
            f'--{parameter.name}", "type": {parameter.type_name}, "default": {parameter.default!r}}},'
        )
    names = json.dumps([parameter.name for parameter in request.parameters])
    return f'''"""{request.script.name} as a JARVIS package (made by `clio_jarvis new`).

The script runs on one node as ``python {request.script.name} --name value ... --out RUN_DIR``
with the package's parameters. Its output goes to ``run.log`` and to the job's progress; the
run is recorded in ``clio-run-result.json`` (parameters, exit code, wall seconds).
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from jarvis_cd.core.pkg import Application

from {request.repo}._contract.publisher import PollingPublisher

SCRIPT = Path(__file__).resolve().parent / {json.dumps(request.script.name)}
PARAMETERS = {names}
RESULT_NAME = "clio-run-result.json"
LOG_NAME = "run.log"


class {_class_name(request.package)}(Application):
    """One run of {request.script.name}."""

    def _configure_menu(self) -> list[dict[str, Any]]:
        return [
{chr(10).join(menu)}
            {{"name": "threads", "msg": "Cores the script may use (OMP_NUM_THREADS)", "type": int, "default": 1}},
            {{"name": "ppn", "msg": "Processes per node; always 1", "type": int, "default": None, "required": False}},
            {{"name": "cores_per_node", "msg": "Physical cores per node of the target partition", "type": int, "default": None, "required": False}},
            {{"name": "run_dir", "msg": "Run directory; empty means {{shared_dir}}/run", "type": str, "default": ""}},
            {{"name": "walltime", "msg": "Wall-time limit in seconds", "type": int, "default": None, "required": False}},
            {{"name": "queue", "msg": "Batch queue; empty means the site default", "type": str, "default": ""}},
        ]

    def run_dir(self) -> Path:
        return Path(self.config.get("run_dir") or Path(str(self.shared_dir)) / "run")

    def start(self) -> None:
        config = self.config
        run_dir = self.run_dir()
        config["run_dir"] = str(run_dir)
        run_dir.mkdir(parents=True, exist_ok=True)
        (run_dir / RESULT_NAME).unlink(missing_ok=True)
        venv = str((self.mod_env or {{}}).get("VIRTUAL_ENV") or (self.env or {{}}).get("VIRTUAL_ENV") or "")
        # JARVIS installs the pip requirements into an environment of the pipeline's own
        # and names it in VIRTUAL_ENV; the script runs under that environment's Python.
        python = Path(venv) / "bin" / "python" if venv else None
        command = [str(python) if python and python.exists() else sys.executable, str(SCRIPT)]
        for name in PARAMETERS:
            command += [f"--{{name}}", str(config[name])]
        command += ["--out", str(run_dir)]
        env = dict(os.environ, **{{k: str(v) for k, v in (self.mod_env or {{}}).items()}})
        env.update(OMP_NUM_THREADS=str(int(config.get("threads") or 1)), PYTHONUNBUFFERED="1")
        record: dict[str, Any] = {{
            "schema": "clio.script-run.v1",
            "script": SCRIPT.name,
            "command": command,
            "parameters": {{name: config[name] for name in PARAMETERS}},
        }}
        publisher = PollingPublisher(self.runtime_line_callback())
        publisher.start()
        began = time.monotonic()
        code = -1
        try:
            with open(run_dir / LOG_NAME, "w", encoding="utf-8") as log:
                process = subprocess.Popen(
                    command, cwd=str(run_dir), env=env, text=True, bufsize=1,
                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                )
                assert process.stdout is not None
                for line in process.stdout:
                    log.write(line)
                    log.flush()
                    publisher("stdout", line)
                code = process.wait()
        finally:
            publisher.finish()
            publisher.release()
            record.update(exit_code=code, status="ok" if code == 0 else "failed",
                          wall_seconds=round(time.monotonic() - began, 1))
            (run_dir / RESULT_NAME).write_text(json.dumps(record, indent=2) + "\\n", encoding="utf-8")
        if code != 0:
            raise RuntimeError(f"{request.package} failed: {{SCRIPT.name}} exited {{code}}; see {{LOG_NAME}}")
        print("clio-step 1 of 1", flush=True)
        print("clio-run finished", flush=True)

    def stop(self) -> None:
        """The run ends by itself."""

    def clean(self) -> None:
        (self.run_dir() / RESULT_NAME).unlink(missing_ok=True)
'''


def _contract_yaml(request: Request) -> str:
    summary = request.summary.strip() or (
        f"Runs {request.script.name} on one node with the parameters below; the script's output "
        "is in run.log and the run's record in clio-run-result.json."
    )
    properties = ["    threads: {minimum: 1, maximum: 1024}", "    ppn: {minimum: 1, maximum: 1}",
                  "    cores_per_node: {minimum: 1, maximum: 1024}", "    walltime: {minimum: 1}"]
    review = [parameter.name for parameter in request.parameters] + ["threads", "walltime", "queue"]
    taken = {"run-result", "log"}
    outputs: list[str] = []
    for pattern in request.outputs:
        kind = "glob" if any(mark in pattern for mark in "*?[") else "file"
        suffix = Path(pattern).suffix.lstrip(".").lower() or "data"
        outputs += [
            f"  - name: {_output_name(pattern, taken)}",
            "    role: result",
            f"    description: {json.dumps(pattern + ', written by ' + request.script.name)}",
            f"    path: {json.dumps('{run_dir}/' + pattern)}",
            f"    path_kind: {kind}",
            f"    format: {suffix}",
        ]
    selftest = {parameter.name: parameter.default for parameter in request.parameters}
    selftest.update(threads=1, walltime=600)
    lines = [
        "schema: clio.package-contract.v1",
        f"package: {request.package}",
        f"title: {json.dumps(request.package.replace('_', ' ').capitalize())}",
        "version: 0.1.0",
        "kind: application",
        f"summary: {json.dumps(summary)}",
        "",
        "parameters:",
        f"  required: {json.dumps([parameter.name for parameter in request.parameters])}",
        "  properties:",
        *properties,
        f"  review: {json.dumps(review)}",
        "  fill:",
        '    run_dir: "{shared_dir}/run"',
        "",
        "resources:",
        "  process_count: 1",
        "  cpu_cores_per_process: {param: threads}",
        "  duration: {param: walltime}",
        "  queue_name: {param: queue}",
        "",
        "sizing:",
        "  mesh: One process of the script; what it loads decides the memory it needs.",
        "  decomposition: none",
        "  ranks: One process. threads sets OMP_NUM_THREADS for libraries that use it.",
        "  processes_per_node: {param: ppn, default: physical_cores, cores: cores_per_node}",
        "  nodes: 1",
        "  cost: Not measured yet; clio-run-result.json reports wall_seconds of each run.",
        "",
        "outputs:",
        *outputs,
        "  - name: run-result",
        "    role: result",
        "    description: The run's record - parameters, command, exit code, status, wall seconds.",
        '    path: "{run_dir}/clio-run-result.json"',
        "    path_kind: file",
        "    format: json",
        "  - name: log",
        "    role: statistics",
        "    description: Everything the script printed.",
        '    path: "{run_dir}/run.log"',
        "    path_kind: file",
        "    format: text",
        "",
        "progress:",
        "  unit: stage",
        "  step_pattern: '^clio-step (?P<step>\\d+) of \\d+'",
        "  total: 1",
        "  done_pattern: '^clio-run finished'",
        "",
        "provenance:",
        "  inputs: []",
        "",
        "selftest:",
        f"  params: {json.dumps(selftest)}",
        "  max_seconds: 600",
        "",
    ]
    return "\n".join(lines)


def _write_package(request: Request, root: Path) -> Path:
    package_dir = root / request.repo / request.package
    package_dir.mkdir()
    shutil.copyfile(request.script, package_dir / request.script.name)
    (package_dir / "pkg.py").write_text(_pkg_py(request), encoding="utf-8", newline="\n")
    (package_dir / "contract.yaml").write_text(_contract_yaml(request), encoding="utf-8", newline="\n")
    for name in ("progress.py", "artifacts.py"):
        text = (REPO_PACKAGES_DIR / "gray_scott" / name).read_text(encoding="utf-8")
        (package_dir / name).write_text(text.replace(SOURCE_NAME, request.repo), encoding="utf-8", newline="\n")
    return package_dir


def new_repository(request: Request) -> Path:
    """Write the package, in a new repository or in one made here before, and check it.

    A repository of that name that this command made takes the package beside its others,
    so several scripts of one piece of work share a repository. The result is checked with
    the same loader relay uses. Returns the repository's root. Raises
    :class:`ScaffoldError` for a request that cannot become a package, before anything is
    written; a package that fails its own check is removed (with the repository, when this
    call made it) and the check's reason raised.
    """

    _check(request)
    root = request.dest / request.repo
    made_here = not root.exists()
    if made_here:
        root.mkdir(parents=True)
    package_dir = root / request.repo / request.package
    try:
        if made_here:
            _copy_shared(request, root)
        package_dir = _write_package(request, root)
        load_contract(package_dir)
    except Exception:
        shutil.rmtree(root if made_here else package_dir, ignore_errors=True)
        raise
    return root
