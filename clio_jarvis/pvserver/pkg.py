"""ParaView's pvserver as a clio-jarvis service (RL40).

``start`` launches ``supervisor.py``, which runs pvserver bound to 127.0.0.1.
When JARVIS bound a service runtime, the supervisor reports it through
jarvis-cd's ServiceRuntimeReporter (starting, ready once rank 0 accepts
connections, stopping, stopped) with rank 0's node and port as the endpoint.
Like builtin.paraview's service mode, a background start (the default for a
service) holds for the service's lifetime, and ``ready`` reads that record, so
the pipeline starts the next package once pvserver listens. Otherwise
``start`` returns once the port is listening. ``stop`` sends SIGTERM; the
supervisor stops pvserver and writes ``pvserver-stop.json`` in the state
directory. A client reaches the server through an SSH tunnel to that port.

Coupled to a solver, pvserver outlives it: when jarvis-cd stops the service
because the pipeline's steps returned, the server first lingers ``linger``
seconds (default 180) so a following view draws the last steps and a client
can still attach and look at the final output, then stops. The linger ends before the job's wall time does, and at
once on ``jarvis ppl stop``, a cancel or a signal. After a failed step the
server stops at once, so the failure is reported without delay.

pvserver comes from Spack's builtin ``paraview`` recipe through the contract's
install query; ``jarvis ppl install`` reuses the site's MPI and Mesa and builds
the rest, and its ``spack load`` environment puts pvserver on PATH.
"""

from __future__ import annotations

import importlib.util
import json
import os
import posixpath
import re
import secrets
import shlex
import shutil
import signal
import sys
import time
from pathlib import Path
from typing import Any

from jarvis_cd.core.pkg import Service
from jarvis_cd.shell import Exec, LocalExecInfo, MpiExecInfo
from jarvis_cd.util.hostfile import Hostfile

SUPERVISOR = Path(__file__).resolve().parent / "supervisor.py"
READY_FILE = "pvserver-ready.json"
STOP_FILE = "pvserver-stop.json"
PID_FILE = "pvserver-supervisor.pid"
LOG_FILE = "pvserver.log"
LAUNCH_FILE = "pvserver-launch.json"
DESCRIPTOR_FILE = "dataset-descriptor.json"
AUTHORIZATION_FILE = "service-authorization.token"
HOST = "localhost"
# The contract's service.stop.grace_seconds: SIGTERM, then this long, then SIGKILL.
STOP_GRACE_SECONDS = 15


def launch_document(launch: Any) -> dict[str, Any]:
    """``pvserver-launch.json``: jarvis-cd's ``launch_record()`` and the launcher's environment.

    The record (``jarvis.mpi-launch.v1``) is jarvis's own summary of the launch,
    stored as it is so its site-fact ``advisories`` and their ``reason_codes``
    are never rebuilt or lost. The supervisor adds only ``env``, which it needs
    to run the command.
    """
    probe = getattr(launch, "launch_record", None)
    record = probe() if callable(probe) else None
    if not isinstance(record, dict):
        raise RuntimeError(
            "pvserver's MPI launch needs jarvis-cd 2d26101c or newer: its MPI executor has no launch_record()"
        )
    document = dict(record)
    if not document.get("command"):
        document["command"] = launch.get_cmd()
    document["env"] = dict(launch.exec_info.env or {})
    return document


def _supervisor_module():
    """supervisor.py as a module, for the pvserver command line and host order it owns."""
    spec = importlib.util.spec_from_file_location("clio_jarvis_pvserver_supervisor", SUPERVISOR)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)  # type: ignore[union-attr]
    return module


class Pvserver(Service):
    """A ParaView server for remote rendering of clio outputs."""

    clio_program = "pvserver"

    _clio_service_exec: Exec | None = None
    _clio_holding: bool = False

    def _ready(self) -> dict[str, Any]:
        """The config with state_dir filled ({shared_dir}/pvserver when empty)."""
        self.config["state_dir"] = str(self.config.get("state_dir") or Path(str(self.shared_dir)) / "pvserver")
        return self.config

    def ppn(self) -> int | None:
        """ppn, else cores_per_node; None leaves it to JARVIS's MPI launch inside the allocation."""
        for name in ("ppn", "cores_per_node"):
            value = self.config.get(name)
            if value not in (None, ""):
                return int(value)
        return None

    def _configure_menu(self) -> list[dict[str, Any]]:
        return [
            {"name": "install_method", "msg": "Installer for pvserver", "type": str, "default": "spack"},
            {
                "name": "install_query",
                "msg": "Spack spec; Spack's builtin paraview recipe, MPI stays the mpi virtual so the site's MPI and Mesa are reused; 5.13.1 matches the CLIO ParaView MCP client",
                "type": str,
                "default": "paraview@5.13.1 +mpi +adios2 +python ~qt ^[virtuals=gl] osmesa",
            },
            {"name": "install_repos", "msg": "Spack repositories beyond the builtin one, relative to the package directory", "type": list, "default": []},
            {"name": "nprocs", "msg": "pvserver processes", "type": int, "default": 1},
            {
                "name": "ppn",
                "msg": "pvserver processes per node; empty means cores_per_node, else the physical cores of the job's node",
                "type": int,
                "default": None,
                "required": False,
            },
            {
                "name": "cores_per_node",
                "msg": "Physical cores per node of the target partition (relay's describe reports them); fills an empty ppn",
                "type": int,
                "default": None,
                "required": False,
            },
            {
                "name": "dataset",
                "msg": "Absolute path of the dataset clients open through this server (e.g. gray_scott's gs.bp), named in the service runtime; empty means the state directory",
                "type": str,
                "default": "",
            },
            {"name": "port", "msg": "TCP port on 127.0.0.1; 0 picks a free port", "type": int, "default": 0},
            {
                "name": "connect_id",
                "msg": "Connect ID a client must present; 0 means none",
                "type": int,
                "default": 0,
            },
            {
                "name": "persist",
                "msg": "Start a new pvserver on the same port when a client disconnects (pvserver serves one session)",
                "type": bool,
                "default": True,
            },
            {
                "name": "crash_restarts",
                "msg": "Times a crashed pvserver (nonzero exit or signal) starts again on the same port, so a client can rejoin and rebuild its scene; 0 means a crash ends the service",
                "type": int,
                "default": 3,
            },
            {
                "name": "hold",
                "msg": "Keep start running until the server stops, so a hand-run 'jarvis ppl run' serves until it is signalled",
                "type": bool,
                "default": False,
            },
            {
                "name": "max_lifetime",
                "msg": "Seconds before the server stops itself; absent means it runs until stopped",
                "type": int,
                "default": None,
                "required": False,
            },
            {
                "name": "linger",
                "msg": (
                    "Seconds the server stays up after the pipeline's steps (the solver it views) finish, "
                    "so a following view draws the last steps and a client can still attach; never past "
                    "the job's end; a cancel ends it at once; 0 means stop with the steps and lose the tail"
                ),
                "type": int,
                "default": 180,
            },
            {
                "name": "start_timeout",
                "msg": (
                    "Stall window in seconds for the start: it fails only after this long with no output, "
                    "CPU time, I/O or page loading from pvserver, however long a slow start takes"
                ),
                "type": int,
                "default": 120,
            },
            {
                "name": "state_dir",
                "msg": "Directory for the ready and stop records and the log; empty means {shared_dir}/pvserver",
                "type": str,
                "default": "",
            },
            {
                "name": "walltime",
                "msg": (
                    "Wall-time limit in seconds; absent means no limit. The linger runs inside it"
                ),
                "type": int,
                "default": None,
                "required": False,
            },
            {"name": "queue", "msg": "Batch queue; empty means the site default", "type": str, "default": ""},
        ]

    # -- files ---------------------------------------------------------------

    def _clio_hosts(self) -> list[str]:
        """Hosts for the pvserver ranks: the package's hostfile (after host_slice), or none for this node."""
        hostfile = self.hostfile
        if hostfile is None or not len(hostfile) or hostfile.is_local():
            return []
        return list(hostfile.hosts)

    def _state(self, name: str) -> Path:
        return Path(self._ready()["state_dir"]) / name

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

    def _log_tail(self, lines: int = 20) -> str:
        try:
            return "\n".join(self._state(LOG_FILE).read_text(encoding="utf-8").splitlines()[-lines:])
        except OSError:
            return ""

    def _end_failure(self, code: int | None) -> str:
        """Why a supervisor that served ended badly: the stop record's reason, cause and the
        server's own error line first, so a reader that keeps only the start still has them."""
        record = self._read_json(STOP_FILE) or {}
        cause = record.get("cause") or {}
        crashes = record.get("crashes") or []
        head = f"pvserver supervisor exited with status {code}"
        if record.get("reason"):
            head += f": {record['reason']}"
        if cause:
            head += f" ({cause.get('code')}: {cause.get('message')})"
        if crashes:
            head += f"; {len(crashes)} crash(es), last {crashes[-1].get('how')}"
        errors = [line for crash in crashes for line in crash.get("errors") or []] + list(cause.get("errors") or [])
        lines = [head]
        if errors:
            lines.append(f"ParaView said: {errors[0]}")
            if errors[-1] != errors[0]:
                lines.append(f"last error: {errors[-1]}")
        watch = cause.get("start_watch")
        if watch:
            lines.append(
                f"start watch: waited {watch.get('waited_s')}s, idle {watch.get('idle_s')}s "
                f"(window {watch.get('window_s')}s); activity {json.dumps(watch.get('activity'), sort_keys=True)}"
            )
        if record:
            lines.append(f"stop record: {self._state(STOP_FILE)}")
        lines.append(f"log tail:\n{self._log_tail()}")
        return "\n".join(lines)

    # -- lifecycle -------------------------------------------------------------

    def _runtime_path(self) -> str:
        return str(self.mod_env.get("JARVIS_SERVICE_RUNTIME_PATH") or self.env.get("JARVIS_SERVICE_RUNTIME_PATH") or "")

    def _runtime_arguments(self, state_dir: Path) -> list[str]:
        """Supervisor arguments for the service runtime JARVIS bound; none without one."""
        if not (self._runtime_path() and self.mod_env.get("JARVIS_EXECUTION_ID")):
            return []
        from jarvis_cd.service_runtime import (
            DatasetDescriptor,
            DatasetMember,
            ServiceProtocol,
            ServiceRuntimeReporter,
            calculate_dataset_fingerprint,
        )

        if not hasattr(ServiceProtocol, "TCP"):
            raise RuntimeError(
                "pvserver reports its service runtime with protocol tcp, which needs "
                "jarvis-cd 4007fd14 or newer (ServiceProtocol.TCP); update jarvis-cd"
            )

        dataset = str(self.config.get("dataset") or "").strip()
        if dataset and not posixpath.isabs(dataset):
            raise ValueError(f"pvserver dataset must be an absolute path on the site, not {dataset!r}")
        location = posixpath.normpath(dataset or Path(state_dir).resolve().as_posix())
        suffix = posixpath.splitext(location)[1].lower()
        kind = "live-dataset" if dataset else "paraview-server"
        format_name = {".bp5": "adios2-bp5", ".bp": "adios2-bp"}.get(suffix, suffix.lstrip(".") or "paraview-client-server")
        dataset_id = re.sub(r"[^A-Za-z0-9._:-]", "-", f"{self.pkg_id}.dataset").lstrip("._:-")[:256] or "pvserver.dataset"
        members = (DatasetMember(index=0, location=location),)
        descriptor = DatasetDescriptor(
            dataset_id=dataset_id,
            kind=kind,
            format=format_name,
            members=members,
            fingerprint=calculate_dataset_fingerprint(
                dataset_id=dataset_id, kind=kind, format=format_name, members=members
            ),
        )
        descriptor_path = state_dir / DESCRIPTOR_FILE
        descriptor_path.write_text(descriptor.to_json() + "\n", encoding="utf-8")
        token_path = state_dir / AUTHORIZATION_FILE
        token_path.unlink(missing_ok=True)
        handle = os.open(token_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(handle, "w", encoding="ascii") as stream:
            stream.write(secrets.token_hex(32) + "\n")
        return [
            "--descriptor", str(descriptor_path),
            "--service-instance-id", ServiceRuntimeReporter.new_service_instance_id(),
            "--authorization-file", str(token_path),
        ]

    def _mpi_launch_arguments(self, state_dir: Path) -> list[str]:
        """``--launch`` for more than one rank: the MPI launch built by jarvis-cd.

        jarvis-cd's MPI executor builds the command without running it
        (``dry_run``), the path an MPI application's launch takes: the chosen
        MPI's launcher and prefix, the hosts, the resource graph's network for
        the launcher and the ranks, provenance, and its site-fact advisories.
        The supervisor runs it, putting the port it picks in place of the
        placeholder, so it can check the port, report the service runtime,
        restart a persistent server and stop it. Rank 0 is on this node.
        """
        nprocs = int(self.config["nprocs"])
        if nprocs <= 1:
            return []
        supervisor = _supervisor_module()
        hosts = self._clio_hosts()
        ordered = supervisor.ordered_hosts(hosts) if hosts else []
        ppn = self.ppn()
        if ppn is None and ordered:
            ppn = -(-nprocs // len(ordered))
        rank_command = shlex.join(
            supervisor.pvserver_arguments(
                self.clio_program, supervisor.PORT_PLACEHOLDER, int(self.config["connect_id"])
            )
        )
        launch = Exec(
            rank_command,
            MpiExecInfo(
                nprocs=nprocs,
                ppn=ppn,
                hostfile=Hostfile(hosts=ordered, find_ips=False) if ordered else None,
                env=dict(self.mod_env or {}),
                cwd=str(state_dir),
                dry_run=True,
            ),
        ).run()
        path = state_dir / LAUNCH_FILE
        document = launch_document(launch)
        path.write_text(json.dumps(document, indent=2, sort_keys=True, default=str) + "\n", encoding="utf-8")
        network = document.get("network")
        applied = (network or {}).get("applied") or {}
        settings = {**(applied.get("launcher_env") or {}), **(applied.get("rank_env") or {}), **(applied.get("args") or {})}
        hosts = document.get("hosts") or ordered
        print(
            f"pvserver MPI launch built by {document.get('built_by')}: {document.get('nprocs', nprocs)} ranks on "
            f"{','.join(hosts) or 'this node'}; network {json.dumps(settings, sort_keys=True, default=str)}",
            flush=True,
        )
        for advisory in document.get("advisories") or []:
            print(f"pvserver MPI launch advisory: {json.dumps(advisory, sort_keys=True, default=str)}", flush=True)
        if network and network.get("error"):
            print(f"pvserver MPI launch network not applied: {network['error']}", flush=True)
        return ["--launch", str(path)]

    def start(self) -> None:
        config = self._ready()
        state_dir = Path(config["state_dir"])
        state_dir.mkdir(parents=True, exist_ok=True)
        for name in (READY_FILE, STOP_FILE):
            self._state(name).unlink(missing_ok=True)
        argv = [
            sys.executable,
            str(SUPERVISOR),
            "--state-dir", str(state_dir),
            "--executable", self.clio_program,
            "--port", str(int(config["port"])),
            "--nprocs", str(int(config["nprocs"])),
            "--connect-id", str(int(config["connect_id"])),
            "--start-timeout", str(self._supervisor_start_timeout()),
            "--grace", str(self._grace()),
        ]
        argv += self._mpi_launch_arguments(state_dir)
        argv += self._runtime_arguments(state_dir)
        if config.get("max_lifetime") not in (None, ""):
            argv += ["--max-lifetime", str(int(config["max_lifetime"]))]
        argv += self._linger_arguments()
        if config.get("persist"):
            argv.append("--persist")
        crash_restarts = config.get("crash_restarts")
        argv += ["--crash-restarts", str(max(0, int(3 if crash_restarts in (None, "") else crash_restarts)))]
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

    def _supervisor_start_timeout(self) -> int:
        """The supervisor's stall window: shorter than JARVIS's, so its typed failure lands first.

        jarvis-cd watches a background start with ``start_timeout`` as a stall
        window over the start thread and the processes it started (the
        supervisor and pvserver among them). The supervisor uses the same kind
        of window, shorter by the stop grace and a margin, so start() raises
        the typed cause rather than JARVIS's generic stall.
        """
        timeout = int(self.config["start_timeout"])
        return max(min(timeout, 10), timeout - self._grace() - 30)

    def _start_failure(self) -> str:
        """Why the server did not start, from the supervisor's stop record, with the log tail."""
        record = self._read_json(STOP_FILE) or {}
        cause = record.get("cause") or {}
        lines = []
        if cause:
            lines.append(f"pvserver did not start: {cause.get('code')}: {cause.get('message')}")
            if cause.get("errors"):
                lines.append(f"ParaView said: {cause['errors'][0]}")
            hosts = cause.get("hosts") or []
            lines.append(
                f"ranks {cause.get('nprocs')} on {','.join(hosts) or 'this node'}; "
                f"start window {cause.get('start_timeout')}s"
            )
            watch = cause.get("start_watch")
            if watch:
                lines.append(
                    f"start watch: waited {watch.get('waited_s')}s, idle {watch.get('idle_s')}s; "
                    f"activity {json.dumps(watch.get('activity'), sort_keys=True)}"
                )
            if cause.get("seen"):
                lines.append(f"first failure line: {cause['seen'].get('line')}")
            lines.append(f"launch network: {json.dumps(cause.get('launch_network'), sort_keys=True, default=str)}")
            if cause.get("note"):
                lines.append(f"note: {cause['note']}")
            lines.append(f"stop record: {self._state(STOP_FILE)}")
        else:
            lines.append(f"pvserver did not start (supervisor stop reason {record.get('reason')!r})")
        transport = record.get("transport")
        if transport:
            skipped = ", ".join(transport.get("unavailable") or []) or "a device"
            lines.append(
                f"network info, not the cause: {'/'.join(transport.get('libraries') or [])} skipped {skipped} "
                f"and used {transport.get('used')}; leave the site's network settings as they are"
            )
        lines.append(f"log tail:\n{self._log_tail()}")
        return "\n".join(lines)

    def _await_ready(self) -> None:
        """Wait for the ready record while the supervisor lives: it alone decides a start failed.

        The supervisor's start window is a stall window (no output, CPU time,
        I/O or page loading for that long), so a start that is slow but moving
        is not cut short here by a fixed deadline.
        """
        config = self.config
        while True:
            if self._read_json(READY_FILE) is not None:
                self._clio_starting = False
                background = getattr(self, "starts_in_background", None)
                if config.get("hold") or (background is not None and background()):
                    self._clio_holding = True
                    try:
                        self._hold()
                        code = self._finish()
                    finally:
                        self._clio_holding = False
                    if code not in (0, None):
                        raise RuntimeError(self._end_failure(code))
                return
            process = self._clio_service_exec.processes.get(HOST)
            if process is None or process.poll() is not None:
                break
            time.sleep(0.2)
        self._terminate(signal.SIGTERM)
        self._finish()
        raise RuntimeError(self._start_failure())

    def ready(self) -> bool | None:
        """The service runtime's answer when JARVIS bound one, else the state files.

        True once the runtime says ready (or degraded), False once it says
        stopped or failed, None while starting. Without a runtime the stop
        record means False and the ready record True. While start() is still
        running it answers None instead of False, so start() raises the typed
        cause from the stop record rather than JARVIS a generic failure.
        """
        if self._runtime_path():
            state = super().ready()
        elif self._read_json(STOP_FILE) is not None:
            state = False
        elif self._read_json(READY_FILE) is not None:
            state = True
        else:
            state = None
        if state is False and getattr(self, "_clio_starting", False):
            return None
        return state

    def _hold(self) -> None:
        """Serve until the supervisor ends; a signal to this process stops the server.

        A background start (``Pipeline.start`` runs a service's start in a
        thread) holds here like builtin.paraview's service mode, and so does
        ``hold`` for a hand-run ``jarvis ppl run``. In the main thread SIGTERM,
        SIGINT or SIGHUP to JARVIS is passed to the supervisor, which stops
        pvserver and writes the stop record; ``stop`` sends the same SIGTERM
        from another thread and waits for the supervisor to finish.
        """
        service = self._clio_service_exec
        process = service.processes.get(HOST) if service is not None else None
        if process is None:
            return

        def forward(number, _frame):
            self._terminate(signal.SIGTERM)

        previous = {}
        for number in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            try:
                previous[number] = signal.signal(number, forward)
            except ValueError:  # not the main thread: the caller stops the service itself
                break
        try:
            while process.poll() is None:
                time.sleep(0.5)
        finally:
            for number, handler in previous.items():
                signal.signal(number, handler)

    def _grace(self) -> int:
        return STOP_GRACE_SECONDS

    def _terminate(self, number: int) -> None:
        pid = self._supervisor_pid()
        if pid is None:
            return
        try:
            os.kill(pid, number)
        except ProcessLookupError:
            pass

    def _finish(self) -> int | None:
        """Wait for the supervisor this instance started; this finalizes its progress."""
        service = self._clio_service_exec
        if service is None:
            return None
        process = service.processes.get(HOST)
        deadline = time.monotonic() + self._grace() + 10
        while process is not None and process.poll() is None and time.monotonic() < deadline:
            time.sleep(0.2)
        if process is not None and process.poll() is None:
            service.kill(HOST)
        code = service.wait(HOST)
        self._clio_service_exec = None
        return code

    def _linger_seconds(self) -> int:
        value = self.config.get("linger")
        return 0 if value in (None, "") else max(0, int(value))

    def _linger_arguments(self) -> list[str]:
        """``--linger`` and what bounds it: the job's end from the scheduler, else ``walltime``.

        The scheduler's facts come from the batch job's environment (Slurm's
        SLURM_JOB_END_TIME, or SLURM_JOB_ID for squeue's time left); without
        a batch job only ``walltime`` bounds the linger.
        """
        seconds = self._linger_seconds()
        if not seconds:
            return []
        argv = ["--linger", str(seconds)]
        if self.config.get("walltime") not in (None, ""):
            argv += ["--walltime", str(int(self.config["walltime"]))]

        def job_env(name: str) -> str:
            return str(os.environ.get(name) or self.mod_env.get(name) or "").strip()

        end = job_env("SLURM_JOB_END_TIME")
        if end.isdigit() and int(end) > 0:
            argv += ["--job-end", end]
        job = job_env("SLURM_JOB_ID")
        if job.isdigit():
            argv += ["--job-id", job]
        return argv

    def _steps_finished(self) -> bool:
        """True when this pipeline ran a step (an application, not a service) and it returned."""
        from jarvis_cd.core.pkg import Library, Service

        started = getattr(getattr(self, "pipeline", None), "_started_instances", None) or []
        return any(instance is not self and not isinstance(instance, (Service, Library)) for instance in started)

    def _lingers(self) -> bool:
        """Linger only for jarvis-cd's after-steps stop: this instance holds and no failure is being handled.

        jarvis-cd stops a service that served the steps in the same process,
        on the instance whose background start() holds, once every step
        returned OK. Cleanup after a failure runs inside ``except``, and
        ``jarvis ppl stop``, a cancel and the end of the job reach the server
        from another process or as a signal: those stop it at once.
        """
        return bool(
            self._linger_seconds()
            and self._clio_holding
            and sys.exc_info()[0] is None
            and self._steps_finished()
        )

    def _linger(self) -> bool:
        """Ask the supervisor to linger and wait for it to end; False when there is none to ask.

        SIGTERM, SIGINT or SIGHUP to JARVIS meanwhile (in the main thread) is
        passed on as SIGTERM, which ends the linger at once.
        """
        if self._supervisor_pid() is None:
            return False
        seconds = self._linger_seconds()
        self._terminate(signal.SIGUSR1)
        deadline = time.monotonic() + 20
        ready = self._read_json(READY_FILE) or {}
        while not ready.get("lingering") and self._supervisor_pid() is not None and time.monotonic() < deadline:
            time.sleep(0.2)
            ready = self._read_json(READY_FILE) or {}
        if ready.get("lingering"):
            capped = f" (shortened from {seconds} s to end before the job: {ready['linger_capped_by']})" if ready.get("linger_capped_by") else ""
            print(
                f"pvserver: the pipeline's steps finished; it stays up {ready.get('linger_seconds')} s more, "
                f"until {ready.get('linger_until')}, for clients to attach at port {ready.get('port')}{capped}; "
                "jarvis ppl stop or a cancel ends it sooner",
                flush=True,
            )

        def forward(number, _frame):
            self._terminate(signal.SIGTERM)

        previous = {}
        for number in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            try:
                previous[number] = signal.signal(number, forward)
            except ValueError:  # not the main thread
                break
        try:
            deadline = time.monotonic() + seconds + self._grace() + 30
            while self._supervisor_pid() is not None and time.monotonic() < deadline:
                time.sleep(0.5)
        finally:
            for number, handler in previous.items():
                signal.signal(number, handler)
        return self._supervisor_pid() is None

    def stop(self) -> None:
        """SIGTERM the supervisor and wait for it; nothing running is not an error.

        After the pipeline's steps finished, the server first lingers (see
        ``_lingers``) so a client can still attach.
        """
        if self._lingers() and self._linger():
            return
        self._terminate(signal.SIGTERM)
        if self._clio_service_exec is not None and not self._clio_holding:
            code = self._finish()
            if code not in (0, None):
                raise RuntimeError(self._end_failure(code))
            return
        # The holding start (or another process) waits for the supervisor; wait
        # for its stop record, within jarvis-cd's stop timeout.
        deadline = time.monotonic() + self._grace() + 10
        while self._supervisor_pid() is not None and time.monotonic() < deadline:
            time.sleep(0.2)

    def kill(self) -> None:
        self._terminate(signal.SIGKILL)
        ready = self._read_json(READY_FILE) or {}
        if ready.get("server_pid"):
            try:
                os.killpg(int(ready["server_pid"]), signal.SIGKILL)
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
            shutil.rmtree(self.config["state_dir"], ignore_errors=True)
