#!/usr/bin/env python3
"""Run one pvserver for clio-jarvis and report its life in the state directory.

The supervisor picks the port (0 asks for a free one) and binds it on
127.0.0.1 itself, as the front clients reach; pvserver listens on a private
port behind it. It waits until pvserver is listening, then prints
``clio-pvserver ready port=N`` and writes ``pvserver-ready.json`` (``port`` is
the front's, ``server_port`` pvserver's). It never connects to check the port,
because pvserver serves the first client that connects.

pvserver serves one client session and exits when that client disconnects
(this package does not use ``--multi-clients``). With ``--persist`` the
supervisor then starts a new pvserver on the same port and prints
``clio-pvserver restarted port=N``, so the service outlives its clients.

The front splices one client at a time to pvserver. However the client's leg
ends (an orderly close or a reset), pvserver's own connection ends with an
orderly close, so it ends its session normally. With ``--persist`` a client
that connects while a session is held replaces it at once, with no idle
grace: the held leg can be dead without either end knowing (a dropped
forward, a sleeping laptop), and the only client is one that rebuilds its
scene on rejoin. The supervisor closes the old leg, restarts pvserver
(stopping it if it has not ended REPLACE_WAIT_SECONDS later), splices the new
client, and writes "a new client replaced the held session" in its log, its
output (``clio-pvserver replaced port=N``) and the service runtime. The ready
and stop records count ``replacements``. Without ``--persist`` a second client
is closed: the service ends with its one session.

With ``--crash-restarts N`` a pvserver that crashes (a nonzero exit or a
signal, such as a segfault in a filter) is started again on the same port up
to N times: the supervisor kills what is left of its process group, waits for
the port to close, prints ``clio-pvserver crashed signal_SIGSEGV restarting
crashes=K``, reports degraded and then ready again, and counts the crash in
the ready record (``crashes``, ``last_crash`` with its last output lines). A
client that saved its scene can join again and rebuild it. A crash past the
budget ends the service as before; the stop record lists every crash.

On SIGTERM or SIGINT, at the lifetime limit, or when pvserver exits without
being restarted, it stops the server and writes ``pvserver-stop.json``
(clio.service-stop.v1).

SIGUSR1 asks it to linger: the package sends it once the pipeline's steps (the
solver pvserver views) have finished, so a client still has ``--linger``
seconds to attach and look at the final output. The server keeps serving, and
with ``--persist`` keeps restarting after each client session, until the
linger ends (stop reason ``linger-ended``). The linger never runs past the
job: it ends the stop grace and LINGER_MARGIN_SECONDS before the job's end,
read from the scheduler (``--job-end``, or ``squeue`` for ``--job-id``) or
else from ``--walltime`` counted from the supervisor's start. SIGTERM or
SIGINT during the linger stops the server at once. The ready record says
``lingering`` with ``linger_until``, and the stop record's ``linger`` block
says how long it lasted and how it ended.

A server that never listens fails typed: the stop record's ``cause`` names why
(start_stalled, exited_before_ready, stopped_before_ready, or a known launcher
failure such as mpi_wireup_failed) with the last output lines, the server's
own error lines (``errors``), the hosts and the launch's network selection,
and the service runtime says failed. ``--start-timeout`` is a stall window,
as JARVIS's own start watch uses: a start goes on while pvserver's process
tree shows output, CPU time, I/O or page faults (libraries mapped in from a
busy shared filesystem), with a "still starting" line every
PROGRESS_SECONDS, and fails only after that many seconds with none of them.
The tree is read the same way on Linux, macOS and Windows, through psutil,
with ``/proc`` as Linux's fallback; only where neither is there does output
alone count (cause start_timeout). A known launcher
failure stops the server FAIL_FAST_SECONDS after it shows rather than at the
start window, so a hung launch does not hold the allocation.

A restart that does not come up is tried again, RESTART_ATTEMPTS starts in
all with a short wait between them, each failed one reported as degraded with
its cause; only then does the service end (failed-to-restart). The server's
error lines (ParaView's ``ERR|`` and ``ERROR`` lines, a reader library's
exception) are kept apart from the output tail, so a backtrace after them
cannot push them out: a crash record and the degraded and failed runtime
messages carry the first of them as "ParaView said: ...".

When JARVIS bound a service runtime (``--descriptor`` is given), it also
reports the service through jarvis-cd's ServiceRuntimeReporter: starting once
pvserver is launched, ready once rank 0 listens, degraded and ready again
around a persist restart, stopping before it stops the server, and stopped or
failed at the end. The reported endpoint is this node (rank 0's) and the port.
jarvis-cd's ``Pkg.ready`` reads that record, and the next package in the
pipeline starts only once it says ready.

With more than one rank it runs the MPI launch JARVIS built (``--launch``): the
package asks jarvis-cd's MPI executor for the command, the same path an MPI
application launches through, so the launcher, hosts, network selection and
rank environment are JARVIS's. The supervisor only puts the chosen port in
place of PORT_PLACEHOLDER and runs it. The package orders the hosts with this
node first, so rank 0 listens where the supervisor checks.

Without a service runtime only the standard library is needed (psutil, where
it is installed, reads the process tree), so any Python 3.9+ can run it; with
one, jarvis_cd is imported (the supervisor runs under JARVIS's Python).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import signal
import socket
import subprocess
import sys
import threading
import time
from collections import deque
from datetime import datetime, timezone
from pathlib import Path

try:
    import psutil
except ImportError:  # JARVIS's Python has it; a bare Python falls back to /proc
    psutil = None

READY_FILE = "pvserver-ready.json"
STOP_FILE = "pvserver-stop.json"
PID_FILE = "pvserver-supervisor.pid"
LOG_FILE = "pvserver.log"
READY_SCHEMA = "clio.service-ready.v1"
STOP_SCHEMA = "clio.service-stop.v1"
BIND = "127.0.0.1"


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def write_json(path: Path, document: dict) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(document, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind((BIND, 0))
        return sock.getsockname()[1]


def listening(port: int) -> bool | None:
    """True when a socket listens on ``port``. None when /proc/net/tcp is not there."""
    seen_table = False
    for table in ("/proc/net/tcp", "/proc/net/tcp6"):
        try:
            with open(table, encoding="ascii") as handle:
                lines = handle.read().splitlines()[1:]
        except OSError:
            continue
        seen_table = True
        for line in lines:
            parts = line.split()
            if len(parts) > 3 and parts[3] == "0A" and int(parts[1].rsplit(":", 1)[1], 16) == port:
                return True
    return False if seen_table else None


#: Seconds between "still starting" lines while a start is watched.
PROGRESS_SECONDS = 60
#: Seconds between process-tree samples of a starting server.
SAMPLE_SECONDS = 2.0
#: CPU time is counted in ticks of 1/TICKS_PER_SECOND s, /proc's usual USER_HZ.
TICKS_PER_SECOND = 100
#: Counters of a server's process tree, any change of which is progress.
ACTIVITY_KEYS = ("cpu_ticks", "io_bytes", "page_faults")
#: Starts a restart gets before the service gives up, and the waits between them.
RESTART_ATTEMPTS = 3
RESTART_BACKOFF_SECONDS = (5, 15)


def process_tree(root_pid: int) -> list[int]:
    """``root_pid`` and its live descendants (psutil on any OS, else ``/proc``)."""
    if psutil is not None:
        try:
            return [root_pid] + [child.pid for child in psutil.Process(root_pid).children(recursive=True)]
        except psutil.Error:
            return [root_pid]
    children: dict[int, list[int]] = {}
    try:
        entries = os.listdir("/proc")
    except OSError:
        return [root_pid]
    for entry in entries:
        if not entry.isdigit():
            continue
        try:
            with open(f"/proc/{entry}/stat", "rb") as stream:
                fields = stream.read().rsplit(b")", 1)[1].split()
        except (OSError, IndexError):
            continue
        children.setdefault(int(fields[1]), []).append(int(entry))
    tree, pending = [], [root_pid]
    while pending:
        pid = pending.pop()
        tree.append(pid)
        pending.extend(children.get(pid, ()))
    return tree


def _proc_activity(pid: int) -> tuple[int, int, int]:
    """CPU ticks, I/O bytes and major faults of one process, from ``/proc``."""
    cpu = io_bytes = faults = 0
    try:
        with open(f"/proc/{pid}/stat", "rb") as stream:
            fields = stream.read().rsplit(b")", 1)[1].split()
        faults += int(fields[9]) + int(fields[10])
        cpu += int(fields[11]) + int(fields[12]) + int(fields[13]) + int(fields[14])
    except (OSError, IndexError, ValueError):
        pass
    try:
        with open(f"/proc/{pid}/io", "rb") as stream:
            for line in stream:
                if line.startswith((b"rchar:", b"wchar:")):
                    io_bytes += int(line.split()[1])
    except (OSError, IndexError, ValueError):
        pass
    return cpu, io_bytes, faults


def _psutil_activity(pid: int) -> tuple[int, int, int]:
    """CPU ticks, I/O bytes and page faults of one process, through psutil."""
    if psutil is None:
        return _proc_activity(pid)
    cpu = io_bytes = faults = 0
    try:
        process = psutil.Process(pid)
        with process.oneshot():
            times = process.cpu_times()
            seconds = times.user + times.system + getattr(times, "children_user", 0.0) + getattr(times, "children_system", 0.0)
            cpu = round(seconds * TICKS_PER_SECOND)
            reader = getattr(process, "io_counters", None)  # not on macOS
            try:
                counters = reader() if reader is not None else None
            except (psutil.Error, OSError, NotImplementedError):
                counters = None
            if counters is not None and hasattr(counters, "read_chars"):  # Linux: rchar/wchar
                io_bytes = counters.read_chars + counters.write_chars
            elif counters is not None:
                io_bytes = counters.read_bytes + counters.write_bytes + getattr(counters, "other_bytes", 0)
            memory = process.memory_info()
            # Windows counts every page fault, macOS its pfaults; Linux keeps faults in /proc
            faults = int(getattr(memory, "num_page_faults", 0) or getattr(memory, "pfaults", 0))
    except psutil.Error:
        pass
    if not faults and os.path.isdir(f"/proc/{pid}"):
        faults = _proc_activity(pid)[2]
    return cpu, io_bytes, faults


def activity_source() -> str | None:
    """How process activity is read: "psutil" (any OS), "proc" (Linux without psutil), or None."""
    if psutil is not None:
        return "psutil"
    return "proc" if os.path.isdir("/proc/self") else None


def tree_activity(root_pid: int) -> dict | None:
    """CPU ticks, I/O bytes and page faults of a process tree; None when none can be read.

    Page faults count the pages a process maps in, so a server loading its
    libraries from a slow shared filesystem shows progress even when it
    reads little through ``read()``. Linux counts major faults, Windows and
    macOS all faults; macOS has no I/O counters.
    """
    source = activity_source()
    if source is None:
        return None
    read = _psutil_activity if source == "psutil" else _proc_activity
    cpu = io_bytes = faults = 0
    pids = process_tree(root_pid)
    for pid in pids:
        pid_cpu, pid_io, pid_faults = read(pid)
        cpu += pid_cpu
        io_bytes += pid_io
        faults += pid_faults
    return {"cpu_ticks": cpu, "io_bytes": io_bytes, "page_faults": faults, "processes": len(pids), "source": source}


class StartWatch:
    """Whether a starting server still makes progress, as JARVIS judges a start.

    Progress is an output line, or CPU time, I/O or a page fault anywhere
    in the server's process tree, read the same way on Linux, macOS and
    Windows (:func:`tree_activity`). ``start_timeout`` is the stall window:
    a start fails only after that long with none of them, however long the
    start itself takes (libraries loading over a busy shared filesystem take
    minutes). Only where no activity can be read (no psutil and no
    ``/proc``) does output alone count, so the window runs from the last
    output line.
    """

    def __init__(self, pid: int, window: float) -> None:
        self.pid = pid
        self.window = window
        self.started = self.last_progress = self.sampled = time.monotonic()
        self.activity = tree_activity(pid)
        self.watched = self.activity is not None

    def idle(self, output_at: float | None) -> float:
        """Seconds since the last progress."""
        now = time.monotonic()
        if output_at is not None and output_at > self.last_progress:
            self.last_progress = output_at
        if self.watched and now - self.sampled >= SAMPLE_SECONDS:
            self.sampled = now
            current = tree_activity(self.pid)
            if current is not None:
                if self.activity is None or any(current[key] != self.activity[key] for key in ACTIVITY_KEYS):
                    self.last_progress = now
                self.activity = current
        return now - self.last_progress

    def describe(self) -> str:
        now = time.monotonic()
        text = f"waited {int(now - self.started)}s, last progress {int(now - self.last_progress)}s ago"
        if self.activity is not None:
            text += (
                f"; {self.activity['processes']} process(es), cpu {self.activity['cpu_ticks']} ticks, "
                f"io {self.activity['io_bytes']} bytes, {self.activity['page_faults']} page faults"
            )
        return text

    def record(self) -> dict:
        now = time.monotonic()
        return {
            "waited_s": int(now - self.started),
            "idle_s": int(now - self.last_progress),
            "window_s": self.window,
            "watched": self.watched,
            "activity": self.activity,
        }


#: Output that is the server's own error, kept apart from the tail so a
#: backtrace after it cannot push it out of a crash record. Matched case-sensitively.
ERROR_PATTERN = re.compile(r"( ERR\| |\bERROR\b|\bEXCEPTION\b|\bError:|\berror:)")


def error_line(line: str) -> bool:
    """True for a line in which the server (ParaView, VTK, a reader library) names an error."""
    return bool(ERROR_PATTERN.search(line))


#: Seconds a linger keeps clear of the job's end, beyond the stop grace.
LINGER_MARGIN_SECONDS = 60


def parse_scheduler_duration(text: str) -> int | None:
    """Seconds in a Slurm duration ([days-]hours:minutes:seconds, minutes:seconds or minutes).

    None for anything else, such as UNLIMITED, NOT_SET or INVALID.
    """
    text = text.strip()
    days = 0
    if "-" in text:
        head, text = text.split("-", 1)
        if not head.isdigit():
            return None
        days = int(head)
    parts = text.split(":")
    if not text or len(parts) > 3 or not all(part.isdigit() for part in parts):
        return None
    numbers = [int(part) for part in parts]
    if days:
        numbers += [0] * (3 - len(numbers))  # days-hours[:minutes[:seconds]]
    elif len(numbers) == 1:
        numbers = [0, numbers[0], 0]  # minutes
    elif len(numbers) == 2:
        numbers = [0, *numbers]  # minutes:seconds
    hours, minutes, seconds = numbers
    return days * 86400 + hours * 3600 + minutes * 60 + seconds


def job_time_left(args: argparse.Namespace, elapsed: float) -> tuple[int | None, str | None]:
    """Seconds left in the job and where that came from; (None, None) when nothing bounds it.

    The scheduler's own answer comes first: an end time it exported
    (``--job-end``, e.g. Slurm's SLURM_JOB_END_TIME), then ``squeue`` for the
    job's time left. Without either, ``--walltime`` counts from this
    supervisor's start, a little after the job's.
    """
    if args.job_end:
        return int(args.job_end - time.time()), "scheduler end time"
    if args.job_id:
        try:
            result = subprocess.run(
                ["squeue", "--noheader", "--jobs", str(args.job_id), "--format=%L"],
                capture_output=True, text=True, timeout=15,
            )
        except (OSError, subprocess.SubprocessError):
            result = None
        if result is not None and result.returncode == 0:
            for line in result.stdout.splitlines():
                left = parse_scheduler_duration(line)
                if left is not None:
                    return left, "squeue time left"
    if args.walltime is not None:
        return int(args.walltime - elapsed), "walltime"
    return None, None


#: Stands for the port in a launch built before the supervisor picks it.
PORT_PLACEHOLDER = "@CLIO_PVSERVER_PORT@"

#: Launcher output that means the ranks cannot start, by cause. Matched case-insensitively.
START_FAILURES = (
    ("mpi_wireup_failed", "cannot find a corresponding process entry"),
    ("mpi_wireup_failed", "unable to reliably start one or more daemons"),
    ("mpi_wireup_failed", "has lost communication with"),
    ("mpi_wireup_failed", "pmix_init failed"),
    ("mpi_wireup_failed", "received unexpected process identifier"),
    ("mpi_network_unreachable", "no route to host"),
    ("mpi_network_unreachable", "connection refused"),
    ("mpi_init_failed", "mpi_init has failed"),
    ("mpi_init_failed", "mpi_init_thread has failed"),
    ("mpi_init_failed", "it looks like mpi_init failed"),
    ("library_missing", "error while loading shared libraries"),
    ("pvserver_failed", "failed to bind"),
)

#: Seconds rank 0 still gets to listen after a start failure shows in the output.
FAIL_FAST_SECONDS = 60

#: What a stop record says each cause means.
CAUSE_MESSAGES = {
    "start_timeout": "rank 0 did not listen within the start timeout",
    "start_stalled": (
        "rank 0 did not listen, and the server showed no output, CPU time, I/O or page loading "
        "for the whole start window"
    ),
    "exited_before_ready": "pvserver exited before rank 0 listened",
    "stopped_before_ready": "the server was stopped before rank 0 listened",
    "mpi_wireup_failed": "the MPI ranks could not connect to each other",
    "mpi_network_unreachable": "a node could not reach another over the network MPI used",
    "mpi_init_failed": "MPI initialisation failed",
    "library_missing": "a shared library was not found on a node",
    "pvserver_failed": "pvserver could not bind its port",
    "port_unavailable": "the supervisor could not bind the client port",
    "report_failed": "the service runtime record could not be written",
}


def start_failure(line: str) -> str | None:
    """The cause a launcher or pvserver line names, if it is a known start failure."""
    lowered = line.lower()
    for cause, pattern in START_FAILURES:
        if pattern in lowered:
            return cause
    return None


# -- network fallback warnings ------------------------------------------------------------
# A copy of clio_jarvis/_contract/transport.py, since this script runs with only the
# standard library; tests/test_contract.py checks the two stay the same.
# UCX and libfabric warn when they skip a device they cannot use (say mlx5_0:1) and go on
# over another transport. Those lines stay out of the failure evidence and the stop record
# reports them under "transport" as information, never as the cause.

UCX_WARN = re.compile(r"\bUCX\s+WARN\b")
LIBFABRIC_WARN = re.compile(r"\blibfabric:[^\s]*<warn>")
OPENFABRICS_SKIP = re.compile(
    r"(no OpenFabrics connection schemes reported|openib BTL \(OpenFabrics support\) will be disabled|"
    r"OpenFabrics device found, but there are no active ports)",
    re.IGNORECASE,
)
UNAVAILABLE = re.compile(r"(?:device|transport|interface)\s+'([^']+)'\s+(?:is\s+)?not available", re.IGNORECASE)
BARE_UNAVAILABLE = re.compile(r"\b([A-Za-z][\w.-]*:\d+)\s+(?:is\s+)?not available", re.IGNORECASE)
OFFERED = re.compile(r"'([^']+)'\(([^)]+)\)")
TRANSPORT_SETTINGS = (
    "UCX_TLS",
    "UCX_NET_DEVICES",
    "FI_PROVIDER",
    "OMPI_MCA_pml",
    "OMPI_MCA_btl",
    "OMPI_MCA_mtl",
    "I_MPI_FABRICS",
    "I_MPI_OFI_PROVIDER",
    "MPICH_OFI_PROVIDER",
)
TRANSPORT_NOTE = (
    "Informational: the network library could not use a device it probed and fell back to "
    "another transport, and the ranks went on communicating. These lines are not the cause "
    "of the run's result and do not call for a change to the site's network settings."
)
TRANSPORT_NOTE_EARLY = (
    "Informational: the network library could not use a device it probed and offered another "
    "transport. A warning like this is printed by runs that succeed too, so it does not explain "
    "why this launch stopped; the failure is in the other lines. Do not change the site's "
    "network settings on the strength of these lines alone."
)


def transport_library(line: str) -> str | None:
    """``ucx``, ``libfabric`` or ``openfabrics`` when ``line`` is a transport fallback warning."""
    if UCX_WARN.search(line):
        return "ucx"
    if LIBFABRIC_WARN.search(line):
        return "libfabric"
    if OPENFABRICS_SKIP.search(line):
        return "openfabrics"
    return None


class TransportNotes:
    """Collects fallback warnings from the launch's output; thread safe."""

    def __init__(self, keep: int = 5) -> None:
        self.keep = keep
        self.lock = threading.Lock()
        self.libraries: list[str] = []
        self.unavailable: list[str] = []
        self.offered: dict[str, list[str]] = {}
        self.lines: list[str] = []
        self.count = 0

    def observe(self, line: str) -> bool:
        """Record ``line`` when it is a fallback warning; True if it was one."""
        which = transport_library(line)
        if which is None:
            return False
        with self.lock:
            self.count += 1
            if which not in self.libraries:
                self.libraries.append(which)
            for pattern in (UNAVAILABLE, BARE_UNAVAILABLE):
                for name in pattern.findall(line):
                    if name not in self.unavailable:
                        self.unavailable.append(name)
            if "use one or more of" in line:
                for device, kind in OFFERED.findall(line.split("use one or more of", 1)[1]):
                    devices = self.offered.setdefault(kind, [])
                    if device not in devices and len(devices) < self.keep:
                        devices.append(device)
            if len(self.lines) < self.keep and line not in self.lines:
                self.lines.append(line)
        return True

    def report(self, env=None, *, progressed: bool = True) -> dict | None:
        """The stop record's ``transport`` block, or None when no fallback was seen."""
        with self.lock:
            if not self.count:
                return None
            kinds = list(self.offered)
            if len(kinds) == 1:
                used = f"{kinds[0]} (the only transport the library offered instead)"
            elif kinds:
                used = f"one of {', '.join(kinds)} (the library offered these instead)"
            else:
                used = "a transport other than the ones named unavailable; the library does not say which at its default log level"
            settings = {name: str(env[name]) for name in TRANSPORT_SETTINGS if env and env.get(name) not in (None, "")}
            return {
                "fallback": True,
                "libraries": list(self.libraries),
                "unavailable": list(self.unavailable),
                "offered": {kind: list(devices) for kind, devices in self.offered.items()},
                "used": used,
                "launch_settings": settings,
                "warning_lines": self.count,
                "examples": list(self.lines),
                "note": TRANSPORT_NOTE if progressed else TRANSPORT_NOTE_EARLY,
            }


def transport_summary(transport: dict) -> str:
    """One line for a network fallback, worded as information."""
    skipped = ", ".join(transport.get("unavailable") or []) or "a device"
    libraries = "/".join(transport.get("libraries") or [])
    return f"info, not the cause: {libraries} skipped {skipped} and used {transport['used']}"


def pvserver_arguments(executable: str, port: int | str, connect_id: int = 0) -> list[str]:
    """One pvserver rank's command line."""
    command = [
        executable,
        "--force-offscreen-rendering",
        f"--bind-address={BIND}",
        f"--server-port={port}",
    ]
    if connect_id:
        command.append(f"--connect-id={connect_id}")
    return command


def ordered_hosts(hosts: list[str]) -> list[str]:
    """``hosts`` with this node first, so rank 0 listens where the supervisor checks."""
    names = {socket.gethostname(), socket.gethostname().split(".")[0], socket.getfqdn(), "localhost"}
    for index, host in enumerate(hosts):
        if host in names or host.split(".")[0] in names:
            return [host] + hosts[:index] + hosts[index + 1:]
    raise ValueError(f"this node ({socket.gethostname()}) is not among the hosts {hosts}")


def load_launch(path: str) -> dict:
    """The MPI launch JARVIS built: a shell command holding PORT_PLACEHOLDER and the launcher's environment."""
    launch = json.loads(Path(path).read_text(encoding="utf-8"))
    if PORT_PLACEHOLDER not in str(launch.get("command", "")):
        raise ValueError(f"the launch in {path} has no {PORT_PLACEHOLDER} for the port")
    return launch


def server_command(args: argparse.Namespace, port: int) -> tuple[list[str] | str, dict[str, str] | None]:
    """The command to start (a shell line for an MPI launch) and its environment, None meaning ours."""
    if args.launch_spec is None:
        return pvserver_arguments(args.executable, port, args.connect_id), None
    command = str(args.launch_spec["command"]).replace(PORT_PLACEHOLDER, str(port))
    environment = dict(os.environ)
    environment.update({key: str(value) for key, value in (args.launch_spec.get("env") or {}).items()})
    return command, environment


class RuntimeReport:
    """The jarvis-cd service runtime of this server; a no-op without ``--descriptor``.

    The endpoint host is this node, which runs rank 0, and the port is the one
    rank 0 listens on. The protocol is tcp (jarvis-cd 4007fd14 or newer), so
    the record's base_url is tcp://host:port and clients open cs://host:port;
    its endpoint path fields are jarvis-cd's defaults and name no route.
    """

    def __init__(self, args: argparse.Namespace, port: int, log) -> None:
        self.reporter = None
        self.lifecycle: str | None = None
        self.log = log
        if not args.descriptor:
            return
        from jarvis_cd.service_runtime import (
            DatasetDescriptor,
            ServiceProtocol,
            ServiceRuntimeAuthority,
            ServiceRuntimeReporter,
        )

        descriptor = DatasetDescriptor.from_json(Path(args.descriptor).read_text(encoding="utf-8"))
        token = Path(args.authorization_file).read_text(encoding="ascii").strip()
        self.reporter = ServiceRuntimeReporter.from_environment(
            service_instance_id=args.service_instance_id,
            host=socket.gethostname(),
            port=port,
            dataset_descriptor=descriptor,
            authority=ServiceRuntimeAuthority(scheme="bearer", token=token),
            protocol=ServiceProtocol.TCP,
        )

    def __call__(self, lifecycle: str, message: str) -> bool:
        """Append ``lifecycle``; False when the record could not be written."""
        if self.reporter is None or self.lifecycle in ("stopped", "failed"):
            return True
        from jarvis_cd.service_runtime import ServiceLifecycle

        try:
            self.reporter.report(ServiceLifecycle(lifecycle), message=message)
        except Exception as error:  # the server is still stopped and the stop record written
            self.log.write(f"# {now()} service runtime report {lifecycle} failed: {error}\n")
            self.log.flush()
            return False
        self.lifecycle = lifecycle
        return True


#: Bytes a splice moves per read.
SPLICE_CHUNK = 1 << 18

#: Seconds a replaced session's pvserver gets to end on the closed leg before it is stopped.
REPLACE_WAIT_SECONDS = 5

#: Why a held session ends when a new client arrives; the log and the runtime say it.
REPLACED = "a new client replaced the held session"


def signal_group(server: subprocess.Popen, hard: bool) -> None:
    """TERM (KILL when ``hard``) the server's process group; the process alone where
    the OS has no process groups (Windows)."""
    try:
        if hasattr(os, "killpg"):
            os.killpg(server.pid, signal.SIGKILL if hard else signal.SIGTERM)
        elif hard:
            server.kill()
        else:
            server.terminate()
    except (ProcessLookupError, PermissionError, OSError):
        pass


class Front:
    """The port clients reach. pvserver listens on a private port behind it.

    A client is spliced to pvserver byte for byte, one session per pvserver. A
    client that arrives while a session is held replaces it at once (with
    ``replace``, the supervisor's --persist): the old client's leg is closed,
    pvserver gets an orderly end of stream and is restarted, and the new client
    is spliced to the new pvserver. A dead leg (a dropped forward, a sleeping
    laptop, a reset) therefore never keeps the service from its next client,
    and pvserver never sees a reset: whatever the client's leg does, its own
    connection ends with an orderly close. A client that arrives while pvserver
    restarts waits, accepted, until it listens; the newest waiting client wins.
    """

    def __init__(self, port: int, wake: threading.Event, replace: bool) -> None:
        self.listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        if os.name == "nt":
            self.listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        else:
            self.listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            self.listener.bind((BIND, port))
        except OSError:
            self.listener.close()
            raise
        self.port: int = self.listener.getsockname()[1]
        self.wake = wake
        self.replace = replace
        self.lock = threading.Lock()
        self.backend: int | None = None
        self.pending: socket.socket | None = None
        self.legs: tuple[socket.socket, socket.socket] | None = None
        # The held client's leg is open: a client arriving now replaces a session.
        # Once it has ended (a disconnect, a port probe) pvserver is only ending its session.
        self.held = False
        self.replaced = False
        self.replaced_at: float | None = None
        self.closed = False

    def open(self) -> None:
        self.listener.listen(8)
        threading.Thread(target=self._accept, daemon=True).start()

    def serving(self, port: int) -> None:
        """pvserver listens on ``port`` and can take one session."""
        with self.lock:
            self.backend = port
            self._dispatch()

    def down(self) -> None:
        """pvserver is gone or going: hold new clients until it listens again."""
        with self.lock:
            self.backend = None

    def take_replaced(self) -> bool | None:
        """Once after a new client arrived while pvserver still had a session:
        True when it replaced a held session, False when that session's client
        had already gone; None when no client arrived."""
        with self.lock:
            arrived = self.replaced_at is not None
            replaced, self.replaced, self.replaced_at = self.replaced, False, None
            return replaced if arrived else None

    def close(self) -> None:
        with self.lock:
            if self.closed:
                return
            self.closed = True
            legs, pending, self.legs, self.pending, self.held = self.legs, self.pending, None, None, False
        for sock in [self.listener, pending, *(legs or ())]:
            if sock is not None:
                _shut(sock)
                sock.close()

    def _accept(self) -> None:
        while True:
            try:
                client, _address = self.listener.accept()
            except OSError:
                return
            client.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            with self.lock:
                if self.closed:
                    client.close()
                    return
                if self.legs is not None and not self.replace:
                    # pvserver serves one session and the service ends with it.
                    client.close()
                    continue
                if self.pending is not None:
                    self.pending.close()
                self.pending = client
                if self.legs is not None:
                    # pvserver's end of stream is sent here too: a read blocked on
                    # the old leg need not wake on every OS.
                    old_client, old_server = self.legs
                    _shut(old_client)
                    try:
                        old_server.shutdown(socket.SHUT_WR)
                    except OSError:
                        pass
                    self.replaced = self.replaced or self.held
                    self.legs, self.held = None, False
                    self.replaced_at = time.monotonic()
                    self.wake.set()
                self._dispatch()

    def _dispatch(self) -> None:
        """Splice the waiting client to pvserver when it can take a session (lock held)."""
        if self.closed or self.pending is None or self.backend is None or self.legs is not None:
            return
        try:
            server = socket.create_connection((BIND, self.backend), timeout=5)
        except OSError:
            self.backend = None  # it went away; the supervisor restarts it and calls serving()
            return
        server.settimeout(None)
        server.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        client, self.pending, self.backend = self.pending, None, None
        legs = (client, server)
        self.legs, self.held = legs, True
        threading.Thread(target=self._client_to_server, args=legs, daemon=True).start()
        threading.Thread(target=self._server_to_client, args=legs, daemon=True).start()

    def _client_to_server(self, client: socket.socket, server: socket.socket) -> None:
        """Pass the client's bytes on; when its leg ends however it ends (FIN,
        reset, replaced), pvserver gets an orderly end of stream."""
        buffer = bytearray(SPLICE_CHUNK)
        view = memoryview(buffer)
        try:
            while True:
                count = client.recv_into(buffer)
                if not count:
                    break
                server.sendall(view[:count])
        except OSError:
            _shut(client)
        with self.lock:
            if self.legs is not None and self.legs[0] is client:
                self.held = False
        try:
            server.shutdown(socket.SHUT_WR)
        except OSError:
            pass

    def _server_to_client(self, client: socket.socket, server: socket.socket) -> None:
        """Pass pvserver's bytes on until it closes, reading on after the client
        is gone so pvserver's own close stays orderly."""
        buffer = bytearray(SPLICE_CHUNK)
        view = memoryview(buffer)
        sending = True
        try:
            while True:
                count = server.recv_into(buffer)
                if not count:
                    break
                if sending:
                    try:
                        client.sendall(view[:count])
                    except OSError:
                        sending = False
                        _shut(client)
        except OSError:
            pass
        # Shut before closing, so the other splice thread wakes from its read.
        _shut(client)
        _shut(server)
        server.close()
        client.close()
        with self.lock:
            if self.legs is not None and self.legs[1] is server:
                self.legs, self.held = None, False


def _shut(sock: socket.socket) -> None:
    try:
        sock.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass


class Supervisor:
    def __init__(self, args: argparse.Namespace) -> None:
        self.args = args
        self.state_dir = Path(args.state_dir)
        self.stop_reason: str | None = None
        self.stop_signal: str | None = None
        self.stdout_open = True
        self.accepting = threading.Event()
        self.client_seen = threading.Event()
        self.wake = threading.Event()
        self.recent: deque[str] = deque(maxlen=40)
        self.errors: deque[str] = deque(maxlen=20)
        self.log = None
        self.output_at: float | None = None
        self.start_watch: StartWatch | None = None
        self.failure: tuple[str, str, float] | None = None
        self.cause: dict | None = None
        self.transport = TransportNotes()
        self.launch_env: dict | None = None
        self.linger_requested = False
        self.linger: dict | None = None
        self.front: Front | None = None
        self.replacements = 0

    def say(self, text: str) -> None:
        if not self.stdout_open:
            return
        try:
            sys.stdout.write(text + "\n")
            sys.stdout.flush()
        except (BrokenPipeError, OSError):
            # The launcher went away; keep serving and keep logging to the file.
            self.stdout_open = False

    def on_signal(self, number: int, _frame) -> None:
        if self.stop_reason is None:
            self.stop_reason = "signal"
            self.stop_signal = signal.Signals(number).name
        self.wake.set()

    def on_linger(self, _number: int, _frame) -> None:
        self.linger_requested = True
        self.wake.set()

    def begin_linger(self, elapsed: float) -> float:
        """Start the linger the package asked for; returns its end on the monotonic clock."""
        requested = int(self.args.linger)
        left, source = job_time_left(self.args, elapsed)
        seconds, capped_by = requested, None
        if left is not None:
            room = max(0, left - self.args.grace - LINGER_MARGIN_SECONDS)
            if room < seconds:
                seconds, capped_by = room, source
        until = datetime.now(timezone.utc).timestamp() + seconds
        self.linger = {
            "reason": "steps_finished",
            "requested_seconds": requested,
            "seconds": seconds,
            "started_at": now(),
            "until": datetime.fromtimestamp(until, timezone.utc).isoformat(timespec="seconds"),
            "capped_by": capped_by,
            "job_seconds_left": left,
            "job_time_source": source,
            "ended": None,
            "ended_at": None,
        }
        return time.monotonic() + seconds

    def end_linger(self, how: str) -> None:
        if self.linger is not None and self.linger["ended"] is None:
            self.linger.update(ended=how, ended_at=now())

    def forward(self, pipe, log) -> None:
        for line in iter(pipe.readline, ""):
            log.write(line)
            log.flush()
            text = line.rstrip("\n")
            if self.transport.observe(text.strip()):
                # A fallback the library recovered from: logged and shown, never failure evidence.
                self.say(text)
                continue
            if text.strip():
                self.recent.append(text)
                self.output_at = time.monotonic()
                if error_line(text):
                    self.errors.append(text.strip())
            if "Accepting connection" in line:
                self.accepting.set()
            if "Client connected" in line:
                self.client_seen.set()
            if self.failure is None and not self.accepting.is_set():
                cause = start_failure(text)
                if cause is not None:
                    self.failure = (cause, text.strip(), time.monotonic())
                    self.wake.set()
            self.say(text)
        pipe.close()

    def launch(self, port: int, log) -> tuple[subprocess.Popen, threading.Thread]:
        command, environment = server_command(self.args, port)
        self.launch_env = environment
        log.write(f"# {now()} {command if isinstance(command, str) else ' '.join(command)}\n")
        log.flush()
        self.accepting.clear()
        self.client_seen.clear()
        self.errors.clear()
        self.output_at = None
        server = subprocess.Popen(
            command,
            shell=isinstance(command, str),
            env=environment,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            text=True,
            bufsize=1,
            start_new_session=True,
        )
        reader = threading.Thread(target=self.forward, args=(server.stdout, log), daemon=True)
        reader.start()
        return server, reader

    def wait_listening(self, server: subprocess.Popen, port: int, report=None) -> str | None:
        """None once rank 0 listens, else why it did not: a signal, an exit, a known failure or a stall.

        ``start_timeout`` is a stall window (:class:`StartWatch`), not a limit
        on the start: a server still loading keeps its start, with a "still
        starting" line every PROGRESS_SECONDS in the log, the output and
        ``report`` (the service runtime's starting message).
        """
        watch = self.start_watch = StartWatch(server.pid, self.args.start_timeout)
        last_said = watch.started
        while True:
            state = listening(port)
            if state or (state is None and self.accepting.is_set()):
                return None
            if self.stop_reason is not None:
                return "stopped_before_ready"
            if server.poll() is not None:
                return self.failure[0] if self.failure else "exited_before_ready"
            if self.failure is not None and time.monotonic() > self.failure[2] + FAIL_FAST_SECONDS:
                return self.failure[0]
            if watch.idle(self.output_at) >= self.args.start_timeout:
                return "start_stalled" if watch.watched else "start_timeout"
            if time.monotonic() - last_said >= PROGRESS_SECONDS:
                last_said = time.monotonic()
                note = f"pvserver still starting: {watch.describe()}"
                if self.log is not None:
                    self.log.write(f"# {now()} {note}\n")
                    self.log.flush()
                self.say(f"clio-pvserver starting {note}")
                if report is not None:
                    report("starting", note)
            self.wake.wait(0.2)
            self.wake.clear()

    def diagnosis(self, cause: str) -> dict:
        """The typed start failure for the stop record and the service runtime."""
        launch = self.args.launch_spec or {}
        network = launch.get("network")
        applied = (network or {}).get("applied") if isinstance(network, dict) else None
        record = {
            "code": cause,
            "message": CAUSE_MESSAGES.get(cause, cause),
            "start_timeout": self.args.start_timeout,
            "nprocs": self.args.nprocs,
            "hosts": launch.get("hosts") or [socket.gethostname()],
            "launch_network": applied or None,
            "evidence": list(self.recent)[-12:],
        }
        if self.errors:
            record["errors"] = list(self.errors)[-8:]
        if self.start_watch is not None and cause in ("start_stalled", "start_timeout"):
            record["start_watch"] = self.start_watch.record()
        advisories = launch.get("advisories") or []
        if advisories:
            record["advisories"] = advisories
            record["reason_codes"] = sorted(
                {code for item in advisories if isinstance(item, dict) for code in item.get("reason_codes") or []}
            )
        if self.failure is not None:
            record["seen"] = {"cause": self.failure[0], "line": self.failure[1]}
        transport = self.transport.report(self.launch_env if self.launch_env is not None else os.environ, progressed=False)
        if transport:
            record["transport"] = transport
        if self.args.nprocs > 1 and not isinstance(network, dict):
            record["note"] = (
                "the multi-node launch had no network facts for the site; collect them before a multi-node launch"
            )
        elif isinstance(network, dict) and network.get("error"):
            record["note"] = f"the launch's network selection was not applied: {network['error']}"
        return record

    def run(self) -> int:
        args = self.args
        self.state_dir.mkdir(parents=True, exist_ok=True)
        for name in (READY_FILE, STOP_FILE):
            (self.state_dir / name).unlink(missing_ok=True)
        # Handlers first: the package signals the pid in the pid file, and
        # SIGUSR1's default action would end this process.
        for number in (signal.SIGTERM, signal.SIGINT):
            signal.signal(number, self.on_signal)
        # Windows has no SIGUSR1, SIGHUP or SIGPIPE; there the package cannot ask
        # for a linger and the rest serves the same.
        if hasattr(signal, "SIGUSR1"):
            signal.signal(signal.SIGUSR1, self.on_linger)
        for name in ("SIGHUP", "SIGPIPE"):
            if hasattr(signal, name):
                signal.signal(getattr(signal, name), signal.SIG_IGN)
        (self.state_dir / PID_FILE).write_text(f"{os.getpid()}\n", encoding="ascii")

        started = now()
        clock = time.monotonic()
        log = open(self.state_dir / LOG_FILE, "a", encoding="utf-8")
        self.log = log
        host = socket.gethostname()
        try:
            front = self.front = Front(args.port, self.wake, replace=bool(args.persist))
        except OSError as error:
            log.write(f"# {now()} could not bind the client port {args.port}: {error}\n")
            self.recent.append(f"bind {BIND}:{args.port}: {error}")
            self.stop_reason = "failed-to-start"
            self.cause = self.diagnosis("port_unavailable")
            self.say(f"clio-pvserver failed to start cause=port_unavailable: {self.cause['message']}")
            return self.finish(log, args.port, started, None, 0, None)
        # Clients reach the front's port; pvserver listens on a private one behind it.
        port = front.port
        server_port = free_port()
        try:
            runtime = RuntimeReport(args, port, log)
        except Exception as error:
            log.write(f"# {now()} service runtime unavailable: {error}\n")
            self.say(f"clio-pvserver service runtime unavailable: {error}")
            self.stop_reason = "report-failed"
            return self.finish(log, port, started, None, 0, None)
        server, reader = self.launch(server_port, log)
        if not runtime("starting", f"pvserver launched on {host}; waiting for rank 0 to listen on port {port}"):
            self.stop_reason = "report-failed"

        ready_at = None
        restarts = 0
        crashes: list[dict] = []
        if self.stop_reason is None:
            why = self.wait_listening(server, server_port, runtime)
            if why is None:
                ready_at = now()
                front.open()
                front.serving(server_port)
            elif why == "stopped_before_ready":
                self.cause = self.diagnosis(why)
            else:
                self.stop_reason = "failed-to-start"
                self.cause = self.diagnosis(why)
                self.say(f"clio-pvserver failed to start cause={why}: {self.cause['message']}")

        endpoint = f"cs://{host}:{port}"
        if ready_at is not None:
            ready = {
                "schema": READY_SCHEMA,
                "host": host,
                "bind": BIND,
                "port": port,
                "server_port": server_port,
                "url": f"cs://{BIND}:{port}",
                "connect_id": args.connect_id or None,
                "persist": bool(args.persist),
                "nprocs": args.nprocs,
                "supervisor_pid": os.getpid(),
                "server_pid": server.pid,
                "service_instance_id": args.service_instance_id or None,
                "started_at": started,
                "ready_at": ready_at,
                "max_lifetime": args.max_lifetime,
                "linger": args.linger,
                "lingering": False,
                "restarts": 0,
                "replacements": 0,
                "crashes": 0,
                "crash_restarts": args.crash_restarts,
            }
            write_json(self.state_dir / READY_FILE, ready)
            served = (
                f"pvserver rank 0 accepts connections at {endpoint} (ParaView client-server protocol, "
                f"bound to {BIND} on {host}: reach it through an SSH tunnel to {host})"
            )
            listens = served
            if args.linger:
                listens += f"; it stays up {args.linger} s after the pipeline's steps finish"
            if not runtime("ready", listens):
                self.stop_reason = "report-failed"
            self.say(f"clio-pvserver ready port={port} url=cs://{BIND}:{port}")
            end = time.monotonic() + args.max_lifetime if args.max_lifetime is not None else None
            linger_end = None
            while self.stop_reason is None:
                if self.linger_requested and linger_end is None:
                    self.wake.clear()
                    linger_end = self.begin_linger(time.monotonic() - clock)
                    linger = self.linger
                    ready.update(
                        lingering=True,
                        linger_seconds=linger["seconds"],
                        linger_started_at=linger["started_at"],
                        linger_until=linger["until"],
                        linger_capped_by=linger["capped_by"],
                    )
                    write_json(self.state_dir / READY_FILE, ready)
                    capped = f", shortened to end before the job does ({linger['capped_by']})" if linger["capped_by"] else ""
                    listens = (
                        f"{served}; the pipeline's steps finished and it stays up "
                        f"{linger['seconds']} s more, until {linger['until']}{capped}"
                    )
                    runtime("ready", listens)
                    self.say(
                        f"clio-pvserver lingering seconds={linger['seconds']} until={linger['until']} "
                        f"requested={linger['requested_seconds']}"
                        + (f" capped_by={linger['capped_by'].replace(' ', '_')}" if linger["capped_by"] else "")
                    )
                if linger_end is not None and time.monotonic() >= linger_end:
                    self.stop_reason = "linger-ended"
                    break
                if end is not None and time.monotonic() > end:
                    self.stop_reason = "max-lifetime"
                    break
                code = server.poll()
                replaced_at = front.replaced_at
                if code is None and replaced_at is not None and time.monotonic() - replaced_at >= REPLACE_WAIT_SECONDS:
                    # The closed leg did not end it (a render in progress, a wedge): stop it.
                    code = self.stop_server(server)
                if code is None:
                    if self.wake.wait(0.5):
                        self.wake.clear()
                    continue
                front.down()
                reader.join(timeout=5)
                # A job-wide TERM reaches pvserver and this process together:
                # give the signal a moment to land before calling it an exit.
                self.wake.wait(1.0)
                if self.stop_reason is not None:
                    break
                # A new client replacing the held session restarts pvserver
                # whatever its exit; a clean exit after a client session is
                # pvserver's normal end of session; a crash (a nonzero exit or a
                # signal) restarts within the crash budget; anything else ends the
                # service.
                arrived = front.take_replaced() if args.persist else None
                replaced = arrived is True
                # A client that came after the held one had gone: pvserver was ending
                # that session (or was stopped for it) and this is its normal end.
                session_ended = args.persist and (arrived is not None or (code == 0 and self.client_seen.is_set()))
                if replaced:
                    restarts += 1
                    self.replacements += 1
                    log.write(f"# {now()} {REPLACED}; restarting pvserver (exit {code}) behind port {port}\n")
                    log.flush()
                    runtime("degraded", f"{REPLACED}; restarting pvserver on port {port} (restart {restarts})")
                    self.say(f"clio-pvserver replaced port={port}: {REPLACED}")
                elif session_ended:
                    restarts += 1
                    runtime("degraded", f"pvserver client session ended; restarting on port {port} (restart {restarts})")
                elif code != 0 and len(crashes) < args.crash_restarts:
                    crash = self.crash_note(code)
                    crashes.append(crash)
                    self.reap(server, server_port)
                    said = f"; ParaView said: {crash['errors'][0]}" if crash.get("errors") else ""
                    runtime(
                        "degraded",
                        f"pvserver crashed ({crash['how']}){said}; restarting on port {port} "
                        f"(crash restart {len(crashes)} of {args.crash_restarts})",
                    )
                    self.say(f"clio-pvserver crashed {crash['how'].replace(' ', '_')} restarting crashes={len(crashes)}")
                else:
                    if code != 0 and args.crash_restarts:
                        crashes.append(self.crash_note(code))
                    self.stop_reason = "server-exited"
                    break
                server, reader, why = self.restart(server_port, port, log, runtime)
                if why is not None:
                    if why != "stopped_before_ready":
                        self.stop_reason = self.stop_reason or "failed-to-restart"
                        self.cause = self.diagnosis(why)
                    break
                front.serving(server_port)
                ready.update(
                    server_pid=server.pid,
                    restarts=restarts,
                    replacements=self.replacements,
                    restarted_at=now(),
                    crashes=len(crashes),
                    crash_restarts=args.crash_restarts,
                    last_crash=crashes[-1] if crashes else None,
                )
                write_json(self.state_dir / READY_FILE, ready)
                note = f"; restart {restarts}" if session_ended else f"; back after crash {len(crashes)}"
                if not runtime("ready", f"{listens}{note}"):
                    self.stop_reason = "report-failed"
                    break
                self.say(f"clio-pvserver restarted port={port} restarts={restarts} crashes={len(crashes)}")

        if self.stop_reason in ("signal", "max-lifetime", "linger-ended") and ready_at is not None:
            runtime("stopping", f"stopping pvserver at {endpoint} ({self.stop_reason})")
        server_code = self.stop_server(server)
        reader.join(timeout=5)
        code = self.exit_code(server_code)
        if ready_at is None:
            cause = self.cause or self.diagnosis(
                "report_failed" if self.stop_reason == "report-failed" else "stopped_before_ready"
            )
            self.cause = cause
            runtime("failed", f"pvserver at {endpoint} never served: {cause['code']}: {cause['message']}")
        elif self.cause is not None:
            runtime("failed", self.ended_text(endpoint, ready_at, crashes))
        elif code == 0:
            lingered = (
                f" after lingering {self.linger['seconds']} s past the pipeline's steps"
                if self.stop_reason == "linger-ended" and self.linger
                else ""
            )
            runtime("stopped", f"pvserver at {endpoint} stopped ({self.stop_reason}){lingered}")
        else:
            runtime("failed", self.ended_text(endpoint, ready_at, crashes, server_code))
        return self.finish(log, port, started, ready_at, restarts, server_code, crashes)

    def restart(self, server_port: int, port: int, log, runtime) -> tuple[subprocess.Popen, threading.Thread, str | None]:
        """Start pvserver again behind the front, up to RESTART_ATTEMPTS times.

        A restart that does not come up (a stall, an exit) is not the end of a
        service the person asked to keep: the supervisor clears what is left
        of it, says so as degraded with the cause, waits a little and starts
        it again. Only a start that fails on every attempt ends the service.
        """
        attempt = 1
        while True:
            server, reader = self.launch(server_port, log)
            why = self.wait_listening(server, server_port, lambda _state, text: runtime("degraded", text))
            if why is None or why == "stopped_before_ready" or attempt >= RESTART_ATTEMPTS:
                return server, reader, why
            failed = self.diagnosis(why)
            self.reap(server, server_port)
            server.wait()
            reader.join(timeout=5)
            delay = RESTART_BACKOFF_SECONDS[min(attempt, len(RESTART_BACKOFF_SECONDS)) - 1]
            said = f"; ParaView said: {failed['errors'][0]}" if failed.get("errors") else ""
            note = (
                f"pvserver did not come back on port {port}: {why}: {failed['message']}{said}; "
                f"starting it again in {delay}s (attempt {attempt + 1} of {RESTART_ATTEMPTS})"
            )
            log.write(f"# {now()} {note}\n")
            log.flush()
            runtime("degraded", note)
            self.say(f"clio-pvserver restart-failed cause={why} attempt={attempt} retry_in={delay}")
            self.wake.wait(delay)
            self.wake.clear()
            if self.stop_reason is not None:
                return server, reader, "stopped_before_ready"
            attempt += 1

    def ended_text(self, endpoint: str, ready_at: str, crashes: list[dict], server_code: int | None = None) -> str:
        """Why a service that served ended, in the words the person and the agent read first."""
        text = f"pvserver at {endpoint} served from {ready_at}, then ended: {self.stop_reason}"
        if self.cause is not None:
            text += f" ({self.cause['code']}: {self.cause['message']})"
        elif server_code is not None:
            text += f", server exit code {server_code}"
        said = next((crash["errors"][0] for crash in reversed(crashes) if crash.get("errors")), None)
        if said is None and self.cause is not None and self.cause.get("errors"):
            said = self.cause["errors"][0]
        if crashes:
            text += f"; {len(crashes)} crash(es), last {crashes[-1]['how']}"
        if said:
            text += f"; ParaView said: {said}"
        return text

    def crash_note(self, code: int) -> dict:
        """What a crashed pvserver left: its exit, when, and its last output lines."""
        how = f"exit code {code}"
        name = None
        number = -code if code < 0 else code - 128 if code > 128 else None
        if number:
            try:
                name = signal.Signals(number).name
                how = f"signal {name}"
            except ValueError:
                pass
        note = {"code": code, "signal": name, "how": how, "at": now(), "evidence": list(self.recent)[-12:]}
        if self.errors:
            note["errors"] = list(self.errors)[-8:]
        return note

    def reap(self, server: subprocess.Popen, port: int) -> None:
        """Kill what is left of a crashed server's process group (ranks on this
        node, a wedged mpiexec) and wait for its port to close, so the restart
        is not taken as ready on the old socket."""
        signal_group(server, hard=True)
        deadline = time.monotonic() + self.args.grace
        while listening(port) and time.monotonic() < deadline:
            time.sleep(0.2)
        self.recent.clear()
        self.failure = None

    def exit_code(self, server_code: int | None) -> int:
        if self.stop_reason in ("signal", "max-lifetime", "linger-ended"):
            return 0
        if self.stop_reason == "server-exited":
            return server_code if server_code else 0
        return 1

    def finish(
        self,
        log,
        port: int,
        started: str,
        ready_at: str | None,
        restarts: int,
        server_code: int | None,
        crashes: list[dict] | None = None,
    ) -> int:
        if self.front is not None:
            self.front.close()
        stopped = now()
        self.end_linger("elapsed" if self.stop_reason == "linger-ended" else str(self.stop_reason))
        record = {
            "schema": STOP_SCHEMA,
            "reason": self.stop_reason,
            "signal": self.stop_signal,
            "host": socket.gethostname(),
            "port": port,
            "started_at": started,
            "ready_at": ready_at,
            "stopped_at": stopped,
            "restarts": restarts,
            "replacements": self.replacements,
            "crashes": crashes or [],
            "crash_restarts": self.args.crash_restarts,
            "server_exit_code": server_code,
            "cause": self.cause,
            "linger": self.linger,
            "transport": self.transport.report(
                self.launch_env if self.launch_env is not None else os.environ, progressed=ready_at is not None
            ),
            "log": str(self.state_dir / LOG_FILE),
        }
        write_json(self.state_dir / STOP_FILE, record)
        if record["transport"]:
            self.say(f"clio-pvserver network {transport_summary(record['transport'])}")
        log.write(f"# {stopped} stopped: {self.stop_reason}\n")
        log.close()
        (self.state_dir / PID_FILE).unlink(missing_ok=True)
        cause = f" cause={self.cause['code']}" if self.cause else ""
        lingered = (
            f" lingered={self.linger['seconds']} linger_ended={self.linger['ended']}" if self.linger else ""
        )
        self.say(f"clio-pvserver stopped reason={self.stop_reason}{cause}{lingered}")
        return self.exit_code(server_code)

    def stop_server(self, server: subprocess.Popen) -> int | None:
        """TERM pvserver's process group, then KILL it after the grace.

        The server runs in its own session, so the group holds mpiexec and every
        rank on this node; mpiexec passes TERM on to the ranks it started on
        other nodes (through ssh or srun) and exits once they have.
        """
        if server.poll() is None:
            signal_group(server, hard=False)
            try:
                server.wait(timeout=self.args.grace)
            except subprocess.TimeoutExpired:
                signal_group(server, hard=True)
                server.wait()
        return server.returncode


def _positive_int(text: str) -> int:
    value = int(text)
    if value <= 0:
        raise argparse.ArgumentTypeError(f"must be a positive number of seconds, not {value}")
    return value


def _nonnegative_int(text: str) -> int:
    value = int(text)
    if value < 0:
        raise argparse.ArgumentTypeError(f"must be zero or more seconds, not {value}")
    return value


def parse(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--state-dir", required=True)
    parser.add_argument("--executable", default="pvserver")
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--nprocs", type=int, default=1)
    parser.add_argument(
        "--launch",
        default="",
        help=f"JSON file with the MPI launch JARVIS built (command with {PORT_PLACEHOLDER}, env); needed above one rank",
    )
    parser.add_argument("--connect-id", type=int, default=0)
    parser.add_argument("--persist", action="store_true", help="start a new pvserver on the same port after each client session")
    parser.add_argument(
        "--crash-restarts",
        type=_nonnegative_int,
        default=0,
        help="times a crashed pvserver (nonzero exit or signal) is started again on the same port; 0 means a crash ends the service",
    )
    parser.add_argument(
        "--max-lifetime",
        type=_positive_int,
        default=None,
        help="seconds before the server stops itself; omitted means it runs until stopped",
    )
    parser.add_argument("--start-timeout", type=int, default=120)
    parser.add_argument("--grace", type=int, default=15)
    parser.add_argument(
        "--linger",
        type=_nonnegative_int,
        default=0,
        help="seconds to keep serving after SIGUSR1 (the pipeline's steps finished); 0 means stop then",
    )
    parser.add_argument(
        "--walltime",
        type=_positive_int,
        default=None,
        help="the job's wall time in seconds, counted from this start; bounds the linger without a scheduler answer",
    )
    parser.add_argument("--job-id", default="", help="the batch job's ID; squeue gives its time left for the linger")
    parser.add_argument("--job-end", type=float, default=None, help="the job's end as Unix seconds, from the scheduler")
    parser.add_argument("--descriptor", default="", help="dataset descriptor JSON; given when JARVIS bound a service runtime")
    parser.add_argument("--service-instance-id", default="")
    parser.add_argument("--authorization-file", default="", help="file holding the service's bearer token")
    args = parser.parse_args(argv)
    if args.descriptor and not (args.service_instance_id and args.authorization_file):
        parser.error("--descriptor needs --service-instance-id and --authorization-file")
    if args.nprocs > 1 and not args.launch:
        parser.error("more than one rank needs --launch, the MPI launch JARVIS built")
    args.launch_spec = None
    if args.launch:
        try:
            args.launch_spec = load_launch(args.launch)
        except (OSError, ValueError) as error:
            parser.error(str(error))
    return args


if __name__ == "__main__":
    sys.exit(Supervisor(parse(sys.argv[1:])).run())
