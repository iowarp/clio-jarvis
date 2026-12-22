"""Run the 3D Slicer engine bound to 127.0.0.1, with no display, and report it.

The engine is ``engine/main.py`` (vendored from clio-kit's slicer3d MCP
server), run with the Python of the venv ``jarvis ppl install`` built. The
supervisor makes the engine's bearer token here, on the node, and hands it to
the engine as the first line of its stdin. The token is never an argument, a
log line or part of anything printed: it goes only to the 0600 endpoint record
and to jarvis-cd's owner-private service authority. The stdin pipe stays open
for the engine's life, so an engine never outlives its supervisor.

In ``--state-dir`` it writes:

- ``slicer3d-supervisor.pid``: this process, while it runs;
- ``slicer3d.log``: the engine's output and the supervisor's own lines;
- ``slicer3d-endpoint.json`` (mode 0600, removed at stop): ``{"address":
  "127.0.0.1:PORT", "token": ..., "where": <this node>}``, the record
  clio-kit's slicer3d server attaches through. ``address`` is where a client
  reaches the engine: this node's port, or, when clio-relay serves the
  package, the loopback port relay forwards it to on the person's machine
  (relay names it in ``CLIO_RELAY_LOCAL_PORT_ENGINE``), with this node's own
  in ``node_address``. Downloaded to that machine as it is, the record is all
  the server needs;
- ``slicer3d-ready.json`` (``clio.service-ready.v1``): node, port, pids and
  the endpoint record's path, with the token's SHA-256 only;
- ``slicer3d-stop.json`` (``clio.service-stop.v1``): why it stopped and the
  scene file the engine saved.

It prints ``clio-slicer3d ready port=N`` once the engine answers its health
route with the token, and ``clio-slicer3d stopped reason=...`` at the end.
SIGTERM or SIGINT stops it: the engine gets SIGTERM, saves its scene if it
changed, and names the file in its own stop record, which the stop record here
repeats. ``--max-lifetime`` stops it the same way after that many seconds.

When JARVIS bound a service runtime (``JARVIS_SERVICE_RUNTIME_PATH`` and
``JARVIS_EXECUTION_ID`` in the environment), the supervisor also reports the
service through jarvis-cd's ServiceRuntimeReporter: starting, ready, stopping,
and stopped or failed, with this node and the port as the endpoint and the
token as the bearer authority (the record carries its SHA-256; the token stays
in jarvis-cd's owner-private store). Without one, only the standard library is
needed.

The engine draws with no display, through ``libEGL.so.1`` or Mesa's offscreen
``libOSMesa.so.8`` (``VTK_DEFAULT_OPENGL_WINDOW=vtkOSOpenGLRenderWindow``). On a
node whose base image has neither, ``--renderer-dir`` names a prefix whose
``lib/`` or ``lib64/`` holds one, or, when left empty, the supervisor searches
the site's JARVIS ``installed.jsonl`` catalog for an installed ``mesa``,
``libglvnd`` or ``osmesa`` prefix. Mesa's software renderer keeps its buffers
in an anonymous file under ``XDG_RUNTIME_DIR``; where the node gives none that
can be written, the supervisor makes a private one for the engine's life. An
engine Python that cannot initialize either offscreen renderer fails the start
with cause ``no_renderer`` before anything is launched.

The start has no deadline of its own: loading 3D Slicer from a busy shared
filesystem can take minutes, and jarvis-cd watches a background start for a
stall. An engine that exits before it is ready fails the start (reason
``failed-to-start``) with its last output lines in the stop record.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from collections import deque
from datetime import datetime, timezone
from pathlib import Path

ENGINE = Path(__file__).resolve().parent / "engine" / "main.py"
READY_FILE = "slicer3d-ready.json"
STOP_FILE = "slicer3d-stop.json"
ENDPOINT_FILE = "slicer3d-endpoint.json"
PID_FILE = "slicer3d-supervisor.pid"
LOG_FILE = "slicer3d.log"
ENGINE_RECORD = "engine.json"
READY_SCHEMA = "clio.service-ready.v1"
STOP_SCHEMA = "clio.service-stop.v1"
BIND = "127.0.0.1"
HEALTH_PATH = "/clio/health"


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def write_json(path: Path, document: dict, mode: int = 0o644) -> None:
    """Write ``document`` whole; the file never exists with a wider mode than ``mode``."""
    tmp = path.with_name(path.name + ".tmp")
    tmp.unlink(missing_ok=True)
    with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode), "w", encoding="utf-8") as stream:
        stream.write(json.dumps(document, indent=2, sort_keys=True) + "\n")
    os.replace(tmp, path)


def read_json(path: Path) -> dict | None:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind((BIND, 0))
        return sock.getsockname()[1]


def health(port: int, token: str | None, timeout: float = 10) -> int:
    """The HTTP status of the engine's health route; 0 when it does not answer."""
    request = urllib.request.Request(f"http://{BIND}:{port}{HEALTH_PATH}")
    if token:
        request.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status
    except urllib.error.HTTPError as error:
        return error.code
    except OSError:
        return 0


def engine_command(args: argparse.Namespace, port: int) -> list[str]:
    """The engine's command line. The token is not on it: the engine reads it from stdin."""
    state = Path(args.state_dir)
    return [
        args.python, str(ENGINE),
        "--record", str(state / ENGINE_RECORD),
        "--scene-dir", str(state / "scene"),
        "--host", BIND,
        "--port", str(port),
        "--autosave-seconds", str(args.autosave_seconds),
        "--follow-stdin",
    ]


EGL_LIBRARY = "libEGL.so.1"
OSMESA_LIBRARIES = ("libOSMesa.so.8", "libOSMesa.so")
OSMESA_WINDOW = "vtkOSOpenGLRenderWindow"
RENDERER_LIBRARY = EGL_LIBRARY
#: clio-relay's name for the loopback port it forwards the contract's ``engine`` port to.
FORWARDED_PORT_ENV = "CLIO_RELAY_LOCAL_PORT_ENGINE"


def endpoint_record(port: int, token: str, host: str, environ: dict[str, str] | None = None) -> dict:
    """The record a client attaches through: where it reaches the engine, and the token.

    A client on this node reaches the engine's own port. When clio-relay
    serves the package, the client is on the person's machine and reaches the
    loopback port relay forwards there, so that is the address.
    """
    values = os.environ if environ is None else environ
    node = f"{BIND}:{port}"
    record = {"address": node, "token": token, "where": host}
    forwarded = str(values.get(FORWARDED_PORT_ENV) or "").strip()
    if forwarded.isdigit() and 0 < int(forwarded) < 65536:
        record.update(address=f"{BIND}:{int(forwarded)}", node_address=node, forwarded_by="clio-relay")
    return record


def renderer_candidates(renderer_dir: str) -> list[tuple[Path, str, str]]:
    """Return ``(lib_dir, backend, library_name)`` candidates present under ``renderer_dir``."""
    if not renderer_dir:
        return []
    root = Path(renderer_dir)
    found: list[tuple[Path, str, str]] = []
    seen: set[tuple[str, str, str]] = set()
    for lib_dir in (root / "lib", root / "lib64", root):
        if (lib_dir / EGL_LIBRARY).exists():
            key = (str(lib_dir), "egl", EGL_LIBRARY)
            if key not in seen:
                seen.add(key)
                found.append((lib_dir, "egl", EGL_LIBRARY))
        for library in OSMESA_LIBRARIES:
            if (lib_dir / library).exists():
                key = (str(lib_dir), "osmesa", library)
                if key not in seen:
                    seen.add(key)
                    found.append((lib_dir, "osmesa", library))
                break
    return found


def renderer_environment(
    renderer_dir: str,
    *,
    backend: str | None = None,
    lib_dir: Path | None = None,
) -> dict[str, str]:
    """What puts an offscreen renderer in front of the node's own (or selects VTK's OSMesa window)."""
    chosen_backend = backend
    chosen_lib_dir = lib_dir
    if renderer_dir and (chosen_backend is None or chosen_lib_dir is None):
        candidates = renderer_candidates(renderer_dir)
        if candidates:
            cand_lib_dir, cand_backend, _ = candidates[0]
            if chosen_lib_dir is None:
                chosen_lib_dir = cand_lib_dir
            if chosen_backend is None:
                chosen_backend = cand_backend
        elif chosen_lib_dir is None:
            chosen_lib_dir = Path(renderer_dir) / "lib"
    values: dict[str, str] = {}
    if renderer_dir and chosen_lib_dir is not None:
        root = Path(renderer_dir)
        values["LD_LIBRARY_PATH"] = str(chosen_lib_dir)
        if chosen_backend != "osmesa":
            if (root / "share" / "glvnd" / "egl_vendor.d").is_dir():
                values["__EGL_VENDOR_LIBRARY_DIRS"] = str(root / "share" / "glvnd" / "egl_vendor.d")
            if (chosen_lib_dir / "dri").is_dir():
                values["LIBGL_DRIVERS_PATH"] = str(chosen_lib_dir / "dri")
    if chosen_backend == "osmesa":
        values["VTK_DEFAULT_OPENGL_WINDOW"] = OSMESA_WINDOW
    return values


def site_renderer_prefixes(environ: dict[str, str] | None = None) -> list[str]:
    """Installed Mesa / libglvnd / OSMesa prefixes recorded in JARVIS's site ``installed.jsonl``."""
    values = os.environ if environ is None else environ
    catalogs: list[Path] = []
    explicit = str(values.get("JARVIS_SITE_INSTALLED") or "").strip()
    if explicit:
        catalogs.append(Path(explicit))
    seeds = [
        values.get("JARVIS_ROOT") or "",
        values.get("JARVIS_CONFIG") or "",
        sys.executable,
        str(Path.home() / ".clio-relay"),
    ]
    for seed in seeds:
        if not seed:
            continue
        current = Path(seed)
        for ancestor in (current, *current.parents):
            catalogs.append(ancestor / "site" / "installed.jsonl")
            catalogs.append(ancestor / "jarvis-cd" / "site" / "installed.jsonl")
    seen_catalogs: set[Path] = set()
    ranked: list[tuple[int, str, str]] = []
    priority = {"mesa": 0, "libglvnd": 1, "osmesa": 2}
    for catalog in catalogs:
        try:
            resolved = catalog.resolve()
        except OSError:
            continue
        if resolved in seen_catalogs or not resolved.is_file():
            continue
        seen_catalogs.add(resolved)
        try:
            lines = resolved.read_text(encoding="utf-8").splitlines()
        except OSError:
            continue
        for line in lines:
            try:
                entry = json.loads(line)
            except ValueError:
                continue
            if not isinstance(entry, dict):
                continue
            name = str(entry.get("name") or "")
            prefix = str(entry.get("prefix") or "").strip()
            if name not in priority or not prefix or not renderer_candidates(prefix):
                continue
            ranked.append((priority[name], str(entry.get("version") or ""), prefix))
    ranked.sort(key=lambda item: (item[0], item[1]), reverse=False)
    # Within the same package priority, prefer newer version strings first.
    by_priority: list[str] = []
    seen_prefixes: set[str] = set()
    for prio in (0, 1, 2):
        group = sorted((ver, pref) for p, ver, pref in ranked if p == prio)
        for _ver, pref in reversed(group):
            if pref not in seen_prefixes:
                seen_prefixes.add(pref)
                by_priority.append(pref)
    return by_priority


def writable_directory(path: str) -> bool:
    return bool(path) and os.path.isdir(path) and os.access(path, os.W_OK | os.X_OK)


def make_runtime_dir(state_dir: Path, environ: dict[str, str]) -> str | None:
    """A private runtime directory when the environment names none that can be written.

    The node's memory disk first (the software renderer maps its buffers
    there), else the state directory. None when the environment's own works.
    """
    if writable_directory(environ.get("XDG_RUNTIME_DIR", "")):
        return None
    name = f"clio-slicer3d-{os.getuid() if hasattr(os, 'getuid') else 0}-{os.getpid()}"
    for base in (Path("/dev/shm"), state_dir):
        if writable_directory(str(base)):
            path = base / name
            path.mkdir(mode=0o700, exist_ok=True)
            return str(path)
    return None


def engine_environment(
    environ: dict[str, str] | None = None,
    renderer_dir: str = "",
    runtime_dir: str | None = None,
    *,
    backend: str | None = None,
    lib_dir: Path | None = None,
) -> dict[str, str]:
    """The supervisor's environment without a display: the engine renders offscreen.

    With ``renderer_dir`` its libraries come before the node's own, and
    ``runtime_dir`` replaces an ``XDG_RUNTIME_DIR`` that cannot be written.
    """
    values = dict(os.environ if environ is None else environ)
    values.pop("DISPLAY", None)
    if backend != "osmesa":
        values.pop("VTK_DEFAULT_OPENGL_WINDOW", None)
    for name, value in renderer_environment(renderer_dir, backend=backend, lib_dir=lib_dir).items():
        if name == "LD_LIBRARY_PATH" and values.get(name):
            value = value + os.pathsep + values[name]
        values[name] = value
    if runtime_dir:
        values["XDG_RUNTIME_DIR"] = runtime_dir
    return values


_RENDERER_PROBE = """\
import ctypes, importlib.util, sys
ctypes.CDLL(sys.argv[1])
if importlib.util.find_spec("vtkmodules.vtkRenderingCore") is not None:
    from vtkmodules.vtkRenderingCore import vtkRenderWindow
    import vtkmodules.vtkRenderingOpenGL2  # noqa: F401
    rw = vtkRenderWindow()
    rw.SetOffScreenRendering(1)
    rw.SetSize(64, 64)
    rw.Render()
    caps = rw.ReportCapabilities() or ""
    if "OpenGL vendor string:" not in caps:
        raise RuntimeError(caps.strip() or f"{rw.GetClassName()} initialized no OpenGL context")
    rw.Finalize()
"""


def renderer_missing(
    python: str,
    environment: dict[str, str],
    library: str = RENDERER_LIBRARY,
) -> str | None:
    """Why the engine's Python cannot initialize ``library`` offscreen, or None when it can."""
    if not sys.platform.startswith("linux"):
        return None
    try:
        result = subprocess.run(
            [python, "-c", _RENDERER_PROBE, library],
            env=environment,
            capture_output=True,
            text=True,
            timeout=120,
        )
    except (OSError, subprocess.SubprocessError) as error:
        return f"{type(error).__name__}: {error}"
    if result.returncode == 0:
        return None
    lines = (result.stderr or result.stdout).strip().splitlines()
    return lines[-1] if lines else f"exit {result.returncode}"


def resolve_renderer(
    python: str,
    environ: dict[str, str] | None = None,
    renderer_dir: str = "",
    runtime_dir: str | None = None,
) -> tuple[dict[str, str], str | None, str | None, str | None]:
    """Choose a working offscreen renderer (EGL or OSMesa) from ``renderer_dir``, the node, or JARVIS's site catalog."""
    base_values = dict(os.environ if environ is None else environ)
    if not sys.platform.startswith("linux"):
        env = engine_environment(base_values, renderer_dir=renderer_dir, runtime_dir=runtime_dir)
        return env, (renderer_dir or None), None, None

    if renderer_dir:
        candidates = renderer_candidates(renderer_dir) or [
            (Path(renderer_dir) / "lib", "egl", EGL_LIBRARY)
        ]
        errors: list[str] = []
        for lib_dir, backend, library in candidates:
            env = engine_environment(
                base_values,
                renderer_dir=renderer_dir,
                runtime_dir=runtime_dir,
                backend=backend,
                lib_dir=lib_dir,
            )
            missing = renderer_missing(python, env, library)
            if missing is None:
                return env, renderer_dir, backend, None
            errors.append(f"{library}: {missing}")
        fallback_env = engine_environment(base_values, renderer_dir=renderer_dir, runtime_dir=runtime_dir)
        return fallback_env, renderer_dir, None, "; ".join(errors)

    egl_env = engine_environment(base_values, runtime_dir=runtime_dir, backend="egl")
    egl_missing = renderer_missing(python, egl_env, EGL_LIBRARY)
    if egl_missing is None:
        return egl_env, None, "egl", None

    osmesa_errors: list[str] = []
    for library in OSMESA_LIBRARIES:
        osmesa_env = engine_environment(base_values, runtime_dir=runtime_dir, backend="osmesa")
        missing = renderer_missing(python, osmesa_env, library)
        if missing is None:
            return osmesa_env, None, "osmesa", None
        osmesa_errors.append(f"{library}: {missing}")

    site_errors: list[str] = []
    for prefix in site_renderer_prefixes(base_values):
        for lib_dir, backend, library in renderer_candidates(prefix):
            env = engine_environment(
                base_values,
                renderer_dir=prefix,
                runtime_dir=runtime_dir,
                backend=backend,
                lib_dir=lib_dir,
            )
            missing = renderer_missing(python, env, library)
            if missing is None:
                return env, prefix, backend, None
            site_errors.append(f"{prefix} ({library}): {missing}")

    detail = "; ".join([f"{EGL_LIBRARY}: {egl_missing}", *osmesa_errors, *site_errors])
    return egl_env, None, None, detail


class RuntimeReport:
    """The jarvis-cd service runtime of this engine; a no-op when JARVIS bound none."""

    def __init__(self, state_dir: Path, port: int, token: str) -> None:
        self.reporter = None
        self.instance_id: str | None = None
        names = ("JARVIS_EXECUTION_ID", "JARVIS_PACKAGE_NAME", "JARVIS_PACKAGE_ID", "JARVIS_SERVICE_RUNTIME_PATH")
        bound = {name: os.environ.get(name, "") for name in names}
        if not all(bound.values()):
            return
        from jarvis_cd.service_runtime import (
            DatasetDescriptor,
            DatasetMember,
            ServiceProtocol,
            ServiceRuntimeAuthority,
            ServiceRuntimeReporter,
            calculate_dataset_fingerprint,
        )

        # The engine holds the scene clients build; it has no dataset of its own.
        identity = {
            "dataset_id": "slicer3d.scene",
            "kind": "slicer3d-engine",
            "format": "mrb",
            "members": (DatasetMember(index=0, location=(state_dir / "scene").resolve().as_posix()),),
        }
        self.instance_id = ServiceRuntimeReporter.new_service_instance_id()
        self.reporter = ServiceRuntimeReporter(
            execution_id=bound["JARVIS_EXECUTION_ID"],
            package_name=bound["JARVIS_PACKAGE_NAME"],
            package_id=bound["JARVIS_PACKAGE_ID"],
            path=bound["JARVIS_SERVICE_RUNTIME_PATH"],
            service_instance_id=self.instance_id,
            host=socket.gethostname(),
            port=port,
            protocol=ServiceProtocol.HTTP,
            health_path=HEALTH_PATH,
            command_path="/clio/command",
            state_path="/clio/revision",
            dataset_descriptor=DatasetDescriptor(**identity, fingerprint=calculate_dataset_fingerprint(**identity)),
            authority=ServiceRuntimeAuthority(scheme="bearer", token=token),
        )

    def __call__(self, lifecycle: str, message: str) -> None:
        if self.reporter is None:
            return
        from jarvis_cd.service_runtime import ServiceLifecycle

        self.reporter.report(ServiceLifecycle(lifecycle), message=message)


class Supervisor:
    def __init__(self, args: argparse.Namespace) -> None:
        self.args = args
        self.state_dir = Path(args.state_dir)
        self.wake = threading.Event()
        self.stop_reason: str | None = None
        self.stop_signal: str | None = None
        self.recent: deque[str] = deque(maxlen=20)
        self.stdout_open = True
        self.log = None
        self.cause: dict | None = None

    def say(self, text: str) -> None:
        """Print one line for JARVIS and log it; a closed stdout (JARVIS has gone) is not an error."""
        self.note(text)
        if self.stdout_open:
            try:
                print(text, flush=True)
            except (OSError, ValueError):
                self.stdout_open = False

    def note(self, text: str) -> None:
        self.log.write(f"# {now()} {text}\n")
        self.log.flush()

    def stop(self, reason: str, number: int | None = None) -> None:
        if self.stop_reason is None:
            self.stop_reason = reason
            self.stop_signal = signal.Signals(number).name if number else None
        self.wake.set()

    def forward(self, pipe) -> None:
        """Copy the engine's output to the log, keeping the last lines for a failure."""
        for line in pipe:
            self.recent.append(line.rstrip())
            self.log.write(line)
            self.log.flush()

    def run(self) -> int:
        args = self.args
        state = self.state_dir
        state.mkdir(parents=True, exist_ok=True)
        for name in (READY_FILE, STOP_FILE, ENDPOINT_FILE, ENGINE_RECORD, ENGINE_RECORD + ".stop"):
            (state / name).unlink(missing_ok=True)
        for number in (signal.SIGTERM, signal.SIGINT):
            signal.signal(number, lambda received, _frame: self.stop("signal", received))
        for name in ("SIGHUP", "SIGPIPE"):
            if hasattr(signal, name):
                signal.signal(getattr(signal, name), signal.SIG_IGN)
        (state / PID_FILE).write_text(f"{os.getpid()}\n", encoding="ascii")
        self.log = open(state / LOG_FILE, "a", encoding="utf-8")

        started, clock = now(), time.monotonic()
        host = socket.gethostname()
        port = args.port or free_port()
        token = secrets.token_hex(32)
        ready_at = None
        engine = None

        def runtime(_lifecycle: str, _message: str) -> None:
            """Replaced by the bound service runtime below; nothing to report before that."""

        runtime_dir = make_runtime_dir(state, dict(os.environ))
        environment = engine_environment(renderer_dir=args.renderer_dir, runtime_dir=runtime_dir)
        chosen_renderer_dir: str | None = args.renderer_dir or None
        chosen_backend: str | None = None
        try:
            runtime = RuntimeReport(state, port, token)  # first: a binding jarvis-cd refuses starts nothing
            environment, chosen_renderer_dir, chosen_backend, missing = resolve_renderer(
                args.python,
                renderer_dir=args.renderer_dir,
                runtime_dir=runtime_dir,
            )
            if missing is not None:
                self.cause = {
                    "code": "no_renderer",
                    "message": (
                        f"the engine's Python cannot initialize an offscreen renderer ({EGL_LIBRARY} or "
                        f"{OSMESA_LIBRARIES[0]}) when there is no display"
                    ),
                    "detail": missing,
                    "renderer_dir": args.renderer_dir or None,
                    "remedy": (
                        "install Mesa with EGL or OSMesa on the site (Spack: spack install mesa+osmesa, or Debian/Ubuntu: "
                        "libegl1 libgl1-mesa-dri / libosmesa6), or set renderer_dir to a prefix whose lib/ holds "
                        "libEGL.so.1 or libOSMesa.so.8"
                    ),
                }
                raise RuntimeError(f"no_renderer: {self.cause['message']} ({missing}); {self.cause['remedy']}")
            if chosen_renderer_dir:
                self.note(f"renderer {chosen_backend or 'offscreen'} from {chosen_renderer_dir}")
            elif chosen_backend:
                self.note(f"renderer {chosen_backend} from system")
            if runtime_dir:
                self.note(f"runtime directory {runtime_dir} (the environment named none that can be written)")
            engine = subprocess.Popen(
                engine_command(args, port),
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                env=environment, cwd=state, text=True, start_new_session=True,
            )
            threading.Thread(target=self.forward, args=(engine.stdout,), daemon=True).start()
            engine.stdin.write(token + "\n")
            engine.stdin.flush()
            runtime("starting", f"3D Slicer engine launched on {host}; waiting for it to listen on port {port}")
            self.note(f"engine pid {engine.pid} starting on {BIND}:{port}")

            while self.stop_reason is None and engine.poll() is None and not (state / ENGINE_RECORD).is_file():
                self.wake.wait(0.2)
            if self.stop_reason is None and engine.poll() is None and health(port, token) != 200:
                self.recent.append(f"the engine did not answer {HEALTH_PATH} on {BIND}:{port} with its token")
                self.stop("failed-to-start")
            if self.stop_reason is None and engine.poll() is None:
                ready_at = now()
                endpoint = endpoint_record(port, token, host)
                write_json(state / ENDPOINT_FILE, endpoint, 0o600)
                write_json(state / READY_FILE, {
                    "schema": READY_SCHEMA,
                    "host": host,
                    "bind": BIND,
                    "port": port,
                    "url": f"http://{BIND}:{port}",
                    "endpoint_record": str(state / ENDPOINT_FILE),
                    "client_address": endpoint["address"],
                    "token_sha256": hashlib.sha256(token.encode("ascii")).hexdigest(),
                    "supervisor_pid": os.getpid(),
                    "engine_pid": engine.pid,
                    "python": args.python,
                    "renderer_dir": chosen_renderer_dir,
                    "renderer_backend": chosen_backend,
                    "service_instance_id": getattr(runtime, "instance_id", None),
                    "started_at": started,
                    "ready_at": ready_at,
                    "seconds_to_ready": round(time.monotonic() - clock, 1),
                    "max_lifetime": args.max_lifetime,
                })
                runtime("ready", (
                    f"3D Slicer engine answers at http://{host}:{port} (bound to {BIND} on {host}: reach it "
                    f"through a forwarded port); every request needs the bearer token in {state / ENDPOINT_FILE}"
                ))
                self.say(f"clio-slicer3d ready port={port}")
                end = clock + args.max_lifetime if args.max_lifetime is not None else None
                while self.stop_reason is None and engine.poll() is None:
                    if end is not None and time.monotonic() >= end:
                        self.stop("max-lifetime")
                    self.wake.wait(1.0)
            if self.stop_reason is None:
                self.stop("engine-exited" if ready_at else "failed-to-start")
            if self.stop_reason != "engine-exited":
                runtime("stopping", f"stopping the 3D Slicer engine ({self.stop_reason}); it saves its scene first")
        except Exception as error:  # a report that cannot be written, or an engine that cannot be launched
            self.recent.append(f"{type(error).__name__}: {error}")
            self.stop("failed-to-start" if ready_at is None else "report-failed")
        code = self.stop_engine(engine)

        saved = (read_json(state / (ENGINE_RECORD + ".stop")) or {}).get("scene_file")
        failed = self.stop_reason in ("failed-to-start", "engine-exited", "report-failed")
        record = {
            "schema": STOP_SCHEMA,
            "reason": self.stop_reason,
            "signal": self.stop_signal,
            "host": host,
            "port": port,
            "started_at": started,
            "ready_at": ready_at,
            "stopped_at": now(),
            "engine_exit_code": code,
            "scene_file": saved,
            "scene_saved": bool(saved) and Path(saved).is_file(),
            "python": args.python,
            "renderer_dir": chosen_renderer_dir,
            "renderer_backend": chosen_backend,
            "cause": self.cause,
            "evidence": list(self.recent) if failed else [],
            "log": str(state / LOG_FILE),
        }
        (state / ENDPOINT_FILE).unlink(missing_ok=True)  # the token ended with the engine
        if runtime_dir:
            shutil.rmtree(runtime_dir, ignore_errors=True)
        write_json(state / STOP_FILE, record)
        try:
            runtime("failed" if failed else "stopped", (
                f"3D Slicer engine stopped ({self.stop_reason})"
                + (f"; scene saved to {saved}" if record["scene_saved"] else "; no scene to save")
            ))
        except Exception as error:
            self.note(f"service runtime report failed: {error}")
        (state / PID_FILE).unlink(missing_ok=True)
        self.say(f"clio-slicer3d stopped reason={self.stop_reason}" + (f" scene={saved}" if saved else ""))
        self.log.close()
        return 1 if failed else 0

    def stop_engine(self, engine: subprocess.Popen | None) -> int | None:
        """TERM the engine, which saves its scene and exits; KILL its group after the grace."""
        if engine is None:
            return None
        if engine.poll() is None:
            engine.send_signal(signal.SIGTERM)
            try:
                engine.wait(timeout=self.args.grace)
            except subprocess.TimeoutExpired:
                self.note(f"engine still running {self.args.grace} s after SIGTERM; killing it")
                os.killpg(engine.pid, signal.SIGKILL)
                engine.wait()
        try:
            engine.stdin.close()
        except OSError:
            pass
        return engine.returncode


def _positive(text: str) -> float:
    value = float(text)
    if value <= 0:
        raise argparse.ArgumentTypeError("must be positive")
    return value


def parse(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Supervise one 3D Slicer engine bound to 127.0.0.1.")
    parser.add_argument("--state-dir", required=True, help="directory for the records, the log and the default scene")
    parser.add_argument("--python", required=True, help="the engine venv's Python (trame-slicer and slicer-core)")
    parser.add_argument("--port", type=int, default=0, help="TCP port on 127.0.0.1; 0 picks a free one")
    parser.add_argument(
        "--renderer-dir", default="",
        help=(
            f"a prefix whose lib/ or lib64/ holds {EGL_LIBRARY} or {OSMESA_LIBRARIES[0]}, "
            "for a node with no system offscreen renderer"
        ),
    )
    parser.add_argument("--autosave-seconds", type=_positive, default=30.0)
    parser.add_argument("--max-lifetime", type=_positive, default=None, help="seconds before it stops itself")
    parser.add_argument("--grace", type=_positive, default=15.0, help="seconds the engine gets to save and exit")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    return Supervisor(parse(sys.argv[1:] if argv is None else argv)).run()


if __name__ == "__main__":
    sys.exit(main())
