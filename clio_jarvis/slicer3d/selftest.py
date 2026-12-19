"""slicer3d self-test: the engine answers only with its token, segments a volume, and saves its scene on stop.

The generic runner already checked the ready event and the stop record of the
JARVIS run. This check starts the same supervisor again with the venv that run
used, and uses the engine over HTTP the way clio-kit's slicer3d server does:
health with and without the token, a volume it writes itself, a threshold
script whose voxel count is known, then SIGTERM. It also checks that the token
is nowhere but the 0600 endpoint record, and that the engine has no display.

By hand: ``python selftest.py --python <the engine venv's python> [--work DIR]``.
"""

from __future__ import annotations

import argparse
import json
import os
import signal
import stat
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
SIZE, VOID, THRESHOLD = 32, 5, 24000

# The script clio-kit's skill runs for a threshold segmentation; result is the segment's voxel count.
SCRIPT = f"""
from trame_slicer.segmentation import SegmentationEffectThreshold
segment = editor.add_empty_segment(segment_name="void")
effect = editor.set_active_effect_type(SegmentationEffectThreshold)
effect.set_threshold_min_max_values((0, {THRESHOLD}))
effect.apply()
editor.deactivate_effect()
result = int(np.count_nonzero(editor.get_segment_labelmap(segment, as_numpy_array=True)))
"""


def write_volume(path: Path) -> int:
    """A SIZE^3 uint16 NRRD of bright material with one dark VOID^3 block; returns the dark voxel count."""
    header = (
        f"NRRD0005\ntype: uint16\ndimension: 3\nspace dimension: 3\nsizes: {SIZE} {SIZE} {SIZE}\n"
        "space directions: (0.02,0,0) (0,0.02,0) (0,0,0.02)\nendian: little\nencoding: raw\n"
        "space origin: (0,0,0)\n\n"
    )
    dark = range(8, 8 + VOID)
    voxels = bytearray()
    for z in range(SIZE):
        for y in range(SIZE):
            for x in range(SIZE):
                voxels += (1000 if x in dark and y in dark and z in dark else 30000).to_bytes(2, "little")
    path.write_bytes(header.encode("ascii") + bytes(voxels))
    return VOID**3


def call(address: str, path: str, token: str | None, body: dict | None = None) -> tuple[int, dict]:
    request = urllib.request.Request(
        f"http://{address}{path}",
        data=json.dumps(body).encode("utf-8") if body is not None else None,
        headers={"Content-Type": "application/json"},
    )
    if token:
        request.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(request, timeout=120) as response:
            return response.status, json.loads(response.read())
    except urllib.error.HTTPError as error:
        return error.code, {}


def _proc(pid: int, name: str) -> str | None:
    try:
        return Path(f"/proc/{pid}/{name}").read_bytes().replace(b"\0", b"\n").decode(errors="replace")
    except OSError:
        return None


def run(python: str, work: Path, check) -> None:
    state = work / "state"
    work.mkdir(parents=True, exist_ok=True)
    volume = work / "block.nrrd"
    expected = write_volume(volume)
    out_path = work / "supervisor.out"
    with open(out_path, "w", encoding="utf-8") as out:
        supervisor = subprocess.Popen(
            [sys.executable, str(HERE / "supervisor.py"), "--state-dir", str(state), "--python", python],
            stdout=out, stderr=subprocess.STDOUT, env={**os.environ, "DISPLAY": ":77"},
        )
    try:
        deadline = time.monotonic() + 300
        ready_path = state / "slicer3d-ready.json"
        while time.monotonic() < deadline and supervisor.poll() is None and not ready_path.is_file():
            time.sleep(0.2)
        if not check("engine ready", ready_path.is_file(), None if ready_path.is_file() else out_path.read_text(encoding="utf-8")[-800:]):
            return
        ready = json.loads(ready_path.read_text(encoding="utf-8"))
        port = ready["port"]
        check("ready line names the port", f"clio-slicer3d ready port={port}\n" in out_path.read_text(encoding="utf-8"), port)
        record_path = Path(ready["endpoint_record"])
        endpoint = json.loads(record_path.read_text(encoding="utf-8"))
        token, address = endpoint["token"], endpoint["address"]
        check(
            "endpoint record is 0600 and names loopback and this node",
            stat.S_IMODE(record_path.stat().st_mode) == 0o600 and address == f"127.0.0.1:{port}" and endpoint["where"] == ready["host"],
            f"{oct(stat.S_IMODE(record_path.stat().st_mode))} {address} on {endpoint['where']}",
        )
        environ, command = _proc(ready["engine_pid"], "environ"), _proc(ready["engine_pid"], "cmdline")
        if environ is not None and command is not None:
            check("engine has no DISPLAY", "\nDISPLAY=" not in "\n" + environ, None)
            check("token on no command line", token not in command and token not in (_proc(supervisor.pid, "cmdline") or ""), None)

        check("health with the token is 200", call(address, "/clio/health", token)[0] == 200, None)
        refused = [call(address, "/clio/health", None)[0], call(address, "/clio/health", "0" * 64)[0]]
        check("health without the token is 401", refused == [401, 401], refused)
        code, opened = call(address, "/clio/command", token, {"op": "open", "path": str(volume)})
        check("engine opens the volume", code == 200 and opened.get("ok") is True, opened.get("error") or opened.get("dimensions"))
        code, done = call(address, "/clio/command", token, {"op": "script", "code": SCRIPT})
        check(
            f"threshold script counts {expected} voxels", code == 200 and done.get("result") == expected,
            done.get("error") or done.get("result"),
        )

        began = time.monotonic()
        supervisor.send_signal(signal.SIGTERM)
        code = supervisor.wait(timeout=60)
        stop = json.loads((state / "slicer3d-stop.json").read_text(encoding="utf-8"))
        check(
            "SIGTERM stops it with exit 0", code == 0 and stop.get("reason") == "signal" and stop.get("signal") == "SIGTERM",
            f"rc {code} in {round(time.monotonic() - began, 1)} s, reason {stop.get('reason')}",
        )
        scene = stop.get("scene_file")
        check("stop record names the saved scene", bool(scene) and Path(scene).is_file() and stop.get("scene_saved") is True, scene)
        check("endpoint record removed at stop", not record_path.exists(), None)
        leaked = [
            path.name for path in [out_path, *state.glob("slicer3d*"), *state.glob("engine.json*")]
            if path.is_file() and token in path.read_text(encoding="utf-8", errors="replace")
        ]
        check("token in no output, log or record", not leaked, leaked or None)
    finally:
        if supervisor.poll() is None:
            supervisor.kill()
            supervisor.wait()


def check(context: dict) -> None:
    """Called by the generic runner after its JARVIS run, whose stop record names the venv's Python."""
    python = (context["facts"].get("stop_record") or {}).get("python")
    if not context["check"]("engine Python known from the JARVIS run's stop record", bool(python), python):
        return
    run(python, Path(context["work"]) / "engine-check", context["check"])


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--python", required=True, help="the engine venv's Python")
    parser.add_argument("--work", default=None, help="work directory (default: a new temporary one)")
    args = parser.parse_args()
    failed = []

    def report(name: str, ok: bool, detail=None) -> bool:
        print(f"{'ok  ' if ok else 'FAIL'} {name}" + (f": {detail}" if detail not in (None, "") else ""), flush=True)
        if not ok:
            failed.append(name)
        return bool(ok)

    run(args.python, Path(args.work or tempfile.mkdtemp(prefix="slicer3d-selftest-")), report)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
