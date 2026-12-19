"""`clio_jarvis new`: a repository made around one script is a package relay can check."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from clio_jarvis.__main__ import main
from clio_jarvis._contract.spec import ContractError, load_contract
from clio_jarvis.scaffold import Parameter, Request, ScaffoldError, new_repository, parse_parameter

SCRIPT = """\
import argparse, pathlib
parser = argparse.ArgumentParser()
parser.add_argument("--scan")
parser.add_argument("--sigma", type=float)
parser.add_argument("--min_voxels", type=int)
parser.add_argument("--out")
args = parser.parse_args()
pathlib.Path(args.out, "sweep.json").write_text("{}")
"""


def _request(tmp_path: Path, **changes) -> Request:
    script = tmp_path / "analysis.py"
    script.write_text(SCRIPT, encoding="utf-8")
    values = {
        "repo": "porosity_tools",
        "package": "pore_sweep",
        "script": script,
        "dest": tmp_path / "out",
        "parameters": (Parameter("scan", "/data/scan"), Parameter("sigma", 1.5), Parameter("min_voxels", 8)),
        "outputs": ("sweep.json", "overlays/*.png"),
        "needs": ("numpy", "scipy"),
    }
    values.update(changes)
    (tmp_path / "out").mkdir(exist_ok=True)
    return Request(**values)


def test_the_repository_passes_the_same_check_relay_runs(tmp_path):
    root = new_repository(_request(tmp_path))

    package_dir = root / "porosity_tools" / "pore_sweep"
    contract = load_contract(package_dir)
    assert contract.pkg_type == "porosity_tools.pore_sweep"
    assert {path.name for path in package_dir.iterdir()} == {
        "analysis.py",
        "artifacts.py",
        "contract.yaml",
        "pkg.py",
        "progress.py",
    }
    assert (root / "schemas" / "package-contract.v1.json").is_file()
    assert (root / "pyproject.toml").is_file()


def test_nothing_in_the_new_repository_imports_this_one(tmp_path):
    root = new_repository(_request(tmp_path))
    for path in (root / "porosity_tools").rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        assert "import clio_jarvis" not in text and "from clio_jarvis" not in text, path


def test_its_own_validate_command_accepts_it(tmp_path):
    root = new_repository(_request(tmp_path))
    done = subprocess.run(
        [sys.executable, "-m", "porosity_tools", "validate"], cwd=root, capture_output=True, text=True, check=False
    )
    assert done.returncode == 0, done.stdout + done.stderr
    assert done.stdout.startswith("ok porosity_tools.pore_sweep 0.1.0")


def test_parameters_outputs_and_requirements_reach_the_package(tmp_path):
    root = new_repository(_request(tmp_path))
    package_dir = root / "porosity_tools" / "pore_sweep"
    contract = yaml.safe_load((package_dir / "contract.yaml").read_text(encoding="utf-8"))

    assert contract["parameters"]["required"] == ["scan", "sigma", "min_voxels"]
    assert contract["selftest"]["params"]["sigma"] == 1.5
    outputs = {entry["name"]: entry for entry in contract["outputs"]}
    assert outputs["sweep-json"]["path"] == "{run_dir}/sweep.json" and outputs["sweep-json"]["path_kind"] == "file"
    assert outputs["png"]["path"] == "{run_dir}/overlays/*.png" and outputs["png"]["path_kind"] == "glob"
    assert {"run-result", "log"} <= set(outputs)

    pkg = (package_dir / "pkg.py").read_text(encoding="utf-8")
    compile(pkg, "pkg.py", "exec")
    assert '"default": "numpy scipy"' in pkg
    assert '"name": "sigma", "msg": "Passed to the script as --sigma", "type": float, "default": 1.5' in pkg
    assert 'PARAMETERS = ["scan", "sigma", "min_voxels"]' in pkg
    assert "class PoreSweep(Application)" in pkg


def test_a_parameters_default_sets_its_type():
    assert parse_parameter("steps=20") == Parameter("steps", 20)
    assert parse_parameter("sigma=1.5") == Parameter("sigma", 1.5)
    assert parse_parameter("scan=/data/a b") == Parameter("scan", "/data/a b")
    assert parse_parameter("label=") == Parameter("label", "")


@pytest.mark.parametrize(
    ("text", "reason"),
    [("sigma", "name=default"), ("Sigma=1", "lower_snake_case"), ("walltime=60", "already has")],
)
def test_a_malformed_parameter_is_refused_with_the_reason(text, reason):
    with pytest.raises(ScaffoldError, match=reason):
        parse_parameter(text)


@pytest.mark.parametrize(
    ("changes", "reason"),
    [
        ({"repo": "Porosity"}, "repository name"),
        ({"package": "pore-sweep"}, "package name"),
        ({"repo": "clio_jarvis"}, "repository's own"),
        ({"outputs": ("/abs/out.json",)}, "relative to the run directory"),
        ({"outputs": ("../up.json",)}, "relative to the run directory"),
        ({"parameters": (Parameter("a", 1), Parameter("a", 2))}, "given twice"),
    ],
)
def test_a_request_that_cannot_be_a_package_writes_nothing(tmp_path, changes, reason):
    request = _request(tmp_path, **changes)
    with pytest.raises(ScaffoldError, match=reason):
        new_repository(request)
    assert list((tmp_path / "out").iterdir()) == []


def test_a_missing_script_and_a_taken_package_name_are_refused(tmp_path):
    with pytest.raises(ScaffoldError, match="is not a file"):
        new_repository(_request(tmp_path, script=tmp_path / "absent.py"))
    new_repository(_request(tmp_path))
    with pytest.raises(ScaffoldError, match="already has a package pore_sweep"):
        new_repository(_request(tmp_path))


def test_a_repository_made_here_takes_another_package(tmp_path):
    root = new_repository(_request(tmp_path))
    digest = load_contract(root / "porosity_tools" / "pore_sweep").sha256
    again = new_repository(_request(tmp_path, package="slice_view", parameters=(), outputs=("views/*.png",)))

    assert again == root
    assert load_contract(root / "porosity_tools" / "slice_view").pkg_type == "porosity_tools.slice_view"
    assert load_contract(root / "porosity_tools" / "pore_sweep").pkg_type == "porosity_tools.pore_sweep"
    assert digest  # the first package is still a package relay can check


def test_a_folder_this_command_did_not_make_is_never_written_into(tmp_path):
    request = _request(tmp_path)
    foreign = request.dest / request.repo
    foreign.mkdir(parents=True)
    (foreign / "notes.txt").write_text("mine", encoding="utf-8")
    with pytest.raises(ScaffoldError, match="not a repository made here"):
        new_repository(request)
    assert [path.name for path in foreign.iterdir()] == ["notes.txt"]


def test_a_second_package_that_fails_its_check_leaves_the_first_alone(tmp_path, monkeypatch):
    root = new_repository(_request(tmp_path))
    from clio_jarvis import scaffold

    def refuse(_path):
        raise ContractError("slice_view", "outputs", "is malformed")

    monkeypatch.setattr(scaffold, "load_contract", refuse)
    with pytest.raises(ContractError):
        new_repository(_request(tmp_path, package="slice_view"))
    assert (root / "porosity_tools" / "pore_sweep" / "pkg.py").is_file()
    assert not (root / "porosity_tools" / "slice_view").exists()


def test_the_command_reports_the_repository_or_the_refusal(tmp_path, capsys):
    script = tmp_path / "analysis.py"
    script.write_text(SCRIPT, encoding="utf-8")
    arguments = ["new", "porosity_tools", "pore_sweep", "--script", str(script), "--dest", str(tmp_path)]

    assert main([*arguments, "--param", "sigma=1.5", "--output", "sweep.json"]) == 0
    assert '"package": "porosity_tools.pore_sweep"' in capsys.readouterr().out

    assert '"default": "pyyaml>=6"' in (tmp_path / "porosity_tools/porosity_tools/pore_sweep/pkg.py").read_text(
        encoding="utf-8"
    )  # a script with no requirements still states an install

    assert main([*arguments, "--param", "sigma=1.5"]) == 1
    assert capsys.readouterr().out.startswith("REFUSED: ")  # the package name is taken
