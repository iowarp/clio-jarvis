"""The 3D Slicer engine of clio-kit's slicer3d MCP server as a clio-jarvis service (RL40).

``start`` launches ``supervisor.py``, which runs the engine bound to 127.0.0.1
on this node with no display. The supervisor makes the engine's bearer token
on the node and reports it only as protected endpoint data: in
``slicer3d-endpoint.json`` (mode 0600, in the state directory) and, when JARVIS
bound a service runtime, as jarvis-cd's owner-private service authority. The
token is never on a command line, in a log or in the ready line. With a
runtime the supervisor reports starting, ready, stopping and stopped through
jarvis-cd's ServiceRuntimeReporter, with this node and the port as the
endpoint.

A background start (jarvis-cd's default for a service) holds for the engine's
life and ``ready`` reads the runtime; a foreground start returns once the
engine is ready. ``stop`` sends the supervisor SIGTERM: the engine saves its
scene, and ``slicer3d-stop.json`` names the file.

The engine's software is the contract's install part: ``jarvis ppl install``
builds a venv with pip and puts it first on the pipeline's ``PATH``
(``VIRTUAL_ENV``); ``start`` runs the engine with that venv's Python. The install
adds no system libraries: a node with no system ``libEGL.so.1`` or
``libOSMesa.so.8`` uses ``renderer_dir`` or an installed Mesa prefix from
JARVIS's site catalog (see the supervisor).
"""

from __future__ import annotations

import json
import os
import shlex
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from jarvis_cd.core.pkg import Service
from jarvis_cd.shell import Exec, LocalExecInfo

SUPERVISOR = Path(__file__).resolve().parent / "supervisor.py"
READY_FILE = "slicer3d-ready.json"
STOP_FILE = "slicer3d-stop.json"
PID_FILE = "slicer3d-supervisor.pid"
LOG_FILE = "slicer3d.log"
HOST = "localhost"
# The contract's service.stop.grace_seconds: SIGTERM, then this long, then SIGKILL.
STOP_GRACE_SECONDS = 15


class Slicer3d(Service):
    """A 3D Slicer segmentation engine that clio-kit's slicer3d MCP server attaches to."""

    _clio_service_exec: Exec | None = None
    _clio_starting: bool = False

    def _configure_menu(self) -> list[dict[str, Any]]:
        return [
            {"name": "install_method", "msg": "Installer for the engine", "type": str, "default": "pip"},
            {
                "name": "install_query",
                "msg": "pip requirements of the engine, pinned to what clio-kit's slicer3d 1.0.0 runs on Python 3.12 (slicer-core has wheels for 3.10 to 3.13)",
                "type": str,
                "default": "trame-slicer[standalone]==2.1.1 slicer-core==5.11.0.6",
            },
            {
                "name": "install_python",
                "msg": "The Python jarvis ppl install makes the venv with, 3.12 where there is one; empty means the Python JARVIS runs on",
                "type": str,
                "default": "",
            },
            {"name": "port", "msg": "TCP port on 127.0.0.1; 0 picks a free port", "type": int, "default": 0},
            {
                "name": "renderer_dir",
                "msg": (
                    "A prefix on the site whose lib/ or lib64/ holds libEGL.so.1 or libOSMesa.so.8, "
                    "for nodes with no system offscreen renderer; empty means the node's own or an "
                    "installed Mesa prefix from JARVIS's site catalog"
                ),
                "type": str,
                "default": "",
            },
            {
                "name": "autosave_seconds",
                "msg": "Seconds after a change before the engine saves the scene",
                "type": int,
                "default": 30,
            },
            {
                "name": "max_lifetime",
                "msg": "Seconds before the engine stops itself, saving its scene; absent means it runs until stopped",
                "type": int,
                "default": None,
                "required": False,
            },
            {
                "name": "state_dir",
                "msg": "Directory for the endpoint, ready and stop records, the log and the default scene; empty means {shared_dir}/slicer3d",
                "type": str,
                "default": "",
            },
            {"name": "ppn", "msg": "Processes per node; the engine is one process", "type": int, "default": 1},
            {
                "name": "cores_per_node",
                "msg": "Physical cores per node of the target partition (relay's describe reports them); the engine is one process whatever they are",
                "type": int,
                "default": None,
                "required": False,
            },
            {
                "name": "walltime",
                "msg": "Wall-time limit in seconds; absent means no limit",
                "type": int,
                "default": None,
                "required": False,
            },
            {"name": "queue", "msg": "Batch queue; empty means the site default", "type": str, "default": ""},
        ]

    # -- files ---------------------------------------------------------------

    def _state(self, name: str = "") -> Path:
        """A file in the state directory ({shared_dir}/slicer3d when the parameter is empty)."""
        self.config["state_dir"] = str(self.config.get("state_dir") or Path(str(self.shared_dir)) / "slicer3d")
        return Path(self.config["state_dir"]) / name

    def _read_json(self, name: str) -> dict[str, Any] | None:
        try:
            return json.loads(self._state(name).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None

    def _supervisor_pid(self) -> int | None:
        try:
            return int(self._state(PID_FILE).read_text(encoding="ascii").strip())
        except (OSError, ValueError):
            return None

    def _failure(self, head: str) -> str:
        """``head`` with the stop record's reason and evidence, or the log's tail without one."""
        record = self._read_json(STOP_FILE) or {}
        lines = [head + (f": {record['reason']}" if record.get("reason") else "")]
        evidence = record.get("evidence") or []
        if not evidence:
            try:
                evidence = self._state(LOG_FILE).read_text(encoding="utf-8").splitlines()[-20:]
            except OSError:
                pass
        if record:
            lines.append(f"stop record: {self._state(STOP_FILE)}")
        return "\n".join([*lines, "last output:", *evidence])

    def _engine_python(self) -> str:
        """The Python of the venv ``jarvis ppl install`` built, checked to hold the engine's software."""
        venv = str(self.mod_env.get("VIRTUAL_ENV") or self.env.get("VIRTUAL_ENV") or "")
        python = Path(venv) / "bin" / "python"
        probe = "import importlib.util, sys; sys.exit(0 if importlib.util.find_spec('trame_slicer') else 1)"
        if not venv or not python.is_file() or subprocess.run([str(python), "-c", probe], check=False).returncode != 0:
            raise RuntimeError(
                f"slicer3d's engine is not installed (pipeline venv: {venv or 'none'}): run 'jarvis ppl install', "
                f"which builds it with pip from {self.config.get('install_query')!r}"
            )
        return str(python)

    # -- lifecycle -------------------------------------------------------------

    def start(self) -> None:
        config = self.config
        state_dir = self._state()
        state_dir.mkdir(parents=True, exist_ok=True)
        for name in (READY_FILE, STOP_FILE):
            self._state(name).unlink(missing_ok=True)
        argv = [
            sys.executable, str(SUPERVISOR),
            "--state-dir", str(state_dir),
            "--python", self._engine_python(),
            "--port", str(int(config["port"])),
            "--autosave-seconds", str(int(config["autosave_seconds"])),
            "--grace", str(STOP_GRACE_SECONDS),
        ]
        if config.get("max_lifetime") not in (None, ""):
            argv += ["--max-lifetime", str(int(config["max_lifetime"]))]
        renderer = str(config.get("renderer_dir") or "").strip()
        if renderer:
            from clio_jarvis.slicer3d.supervisor import renderer_candidates

            if not renderer_candidates(renderer):
                raise RuntimeError(
                    f"slicer3d's renderer_dir {renderer!r} holds no libEGL.so.1 or libOSMesa.so.8 under lib/ or lib64/; "
                    "point it at a Mesa prefix (Spack mesa+osmesa or conda-forge mesalib), or leave it empty to use "
                    "the node's own or JARVIS's site catalog"
                )
            argv += ["--renderer-dir", renderer]
        self._clio_service_exec = Exec(
            shlex.join(argv),
            LocalExecInfo(
                env=self.mod_env,
                cwd=str(state_dir),
                exec_async=True,
                hide_output=False,
                line_callback=self.runtime_line_callback(),
            ),
        )
        self._clio_starting = True
        try:
            self._clio_service_exec.run()
            self._await_ready()
        finally:
            self._clio_starting = False

    def _await_ready(self) -> None:
        """Wait for the ready record while the supervisor lives; a background start then holds.

        There is no deadline here: the supervisor fails the start when the
        engine exits, and jarvis-cd watches a background start for a stall.
        """
        process = self._clio_service_exec.processes.get(HOST)
        while self._read_json(READY_FILE) is None:
            if process is None or process.poll() is not None:
                self._finish()
                raise RuntimeError(self._failure("slicer3d's engine did not start"))
            time.sleep(0.2)
        self._clio_starting = False
        if self.starts_in_background():
            while process.poll() is None:
                time.sleep(0.5)
            code = self._finish()
            if code not in (0, None):
                raise RuntimeError(self._failure(f"slicer3d's supervisor exited with status {code}"))

    def ready(self) -> bool | None:
        """The service runtime's answer when JARVIS bound one, else the state files.

        While start() is still running a False is held back as None, so start()
        raises the cause from the stop record rather than JARVIS a generic failure.
        """
        if self.mod_env.get("JARVIS_SERVICE_RUNTIME_PATH") or self.env.get("JARVIS_SERVICE_RUNTIME_PATH"):
            state = super().ready()
        elif self._read_json(STOP_FILE) is not None:
            state = False
        else:
            state = True if self._read_json(READY_FILE) is not None else None
        return None if state is False and self._clio_starting else state

    def _terminate(self, number: int) -> None:
        pid = self._supervisor_pid()
        if pid is not None:
            try:
                os.kill(pid, number)
            except ProcessLookupError:
                pass

    def _finish(self) -> int | None:
        """Wait for the supervisor this instance started; this finalizes its progress."""
        service, self._clio_service_exec = self._clio_service_exec, None
        if service is None:
            return None
        return service.wait(HOST)

    def stop(self) -> None:
        """SIGTERM the supervisor and wait until it has stopped the engine; nothing running is not an error."""
        self._terminate(signal.SIGTERM)
        # The supervisor removes its pid file last; a start that holds reaps it.
        deadline = time.monotonic() + STOP_GRACE_SECONDS + 10
        while self._supervisor_pid() is not None and time.monotonic() < deadline:
            time.sleep(0.2)
        if not self.starts_in_background():
            self._finish()

    def kill(self) -> None:
        if self._supervisor_pid() is None:
            return
        self._terminate(signal.SIGKILL)
        ready = self._read_json(READY_FILE) or {}
        if ready.get("engine_pid"):
            try:
                os.killpg(int(ready["engine_pid"]), signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
        self._state(PID_FILE).unlink(missing_ok=True)

    def status(self) -> str:
        pid = self._supervisor_pid()
        if pid is None:
            return "stopped"
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return "stopped"
        ready = self._read_json(READY_FILE)
        return f"running on port {ready['port']}" if ready else "starting"

    def clean(self) -> None:
        if self._supervisor_pid() is None:
            shutil.rmtree(self._state(), ignore_errors=True)
