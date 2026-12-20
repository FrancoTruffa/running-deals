"""LaunchAgent de Nike: plist válido y wrapper que corre desde el clon de producción.

El wrapper se prueba de verdad con bash, sobre repos git locales (sin red) y `gh`/`uv` falsos.
"""

from __future__ import annotations

import os
import plistlib
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
TEMPLATE = ROOT / "ops/launchd/com.running-deals.nike.plist.template"
RUNNER = ROOT / "ops/launchd/run-nike.sh.template"


def test_template_renders_valid_plist() -> None:
    text = (
        TEMPLATE.read_text()
        .replace("__RUNNER__", "/Users/x/.running-deals/bin/run-nike.sh")
        .replace("__PROD__", "/Users/x/.running-deals/prod")
        .replace("__LOGDIR__", "/Users/x/Library/Logs/running-deals")
    )
    assert "__" not in text.split("-->", 1)[1]
    plist = plistlib.loads(text.encode())
    assert plist["Label"] == "com.running-deals.nike"
    assert plist["ProgramArguments"] == ["/bin/bash", "/Users/x/.running-deals/bin/run-nike.sh"]
    assert plist["StartInterval"] == 1800 and plist["RunAtLoad"] is True
    assert plist["LimitLoadToSessionType"] == "Aqua"
    # nunca el checkout de trabajo
    assert plist["WorkingDirectory"] == "/Users/x/.running-deals/prod"


def _git(cwd: Path, *args: str) -> str:
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@example.invalid",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@example.invalid",
    }
    out = subprocess.run(["git", *args], cwd=cwd, env=env, check=True, capture_output=True)
    return out.stdout.decode().strip()


def _exe(path: Path, body: str) -> Path:
    path.write_text("#!/bin/bash\n" + body)
    path.chmod(0o755)
    return path


@pytest.fixture
def rig(tmp_path: Path) -> dict[str, Path]:
    if shutil.which("git") is None:
        pytest.skip("sin git")
    origin = tmp_path / "origin.git"
    work = tmp_path / "work"
    _git(tmp_path, "init", "-q", "--bare", "-b", "main", str(origin))
    _git(tmp_path, "clone", "-q", str(origin), str(work))
    (work / "a.txt").write_text("v1\n")
    _git(work, "add", ".")
    _git(work, "commit", "-q", "-m", "v1")
    _git(work, "push", "-q", "origin", "main")
    home = tmp_path / "rd"
    home.mkdir()
    _git(tmp_path, "clone", "-q", str(origin), str(home / "prod"))
    calls = tmp_path / "calls.log"
    status = tmp_path / "ci_status"
    gh = _exe(
        tmp_path / "gh",
        f'echo "gh $*" >> {calls}\ncat {status}\n',
    )
    power = tmp_path / "power"
    power.write_text("ac\n")
    pmset = _exe(
        tmp_path / "pmset",
        f"""mode=$(cat {power})
if [ "$2" = batt ]; then
  [ "$mode" = ac ] && echo "Now drawing from 'AC Power'" || echo "Now drawing from 'Battery Power'"
else
  [ "$mode" = battery-active ] && echo "   UserIsActive                   1" \
    || echo "   UserIsActive                   0"
fi
""",
    )
    uv = _exe(tmp_path / "uv", f'echo "uv $* RD_ENV_FILE=$RD_ENV_FILE PWD=$PWD" >> {calls}\n')
    runner = tmp_path / "run-nike.sh"
    runner.write_text(
        RUNNER.read_text()
        .replace("__RD_HOME__", str(home))
        .replace("__SLUG__", "owner/running-deals")
        .replace("__GH__", str(gh))
        .replace("__UV__", str(uv))
    )
    return {
        "work": work,
        "home": home,
        "prod": home / "prod",
        "calls": calls,
        "status": status,
        "runner": runner,
        "power": power,
        "pmset": pmset,
    }


def _run(rig: dict[str, Path], ci: str) -> subprocess.CompletedProcess[str]:
    rig["status"].write_text(ci)
    rig["calls"].write_text("")
    return subprocess.run(
        ["/bin/bash", str(rig["runner"])],
        capture_output=True,
        text=True,
        check=False,
        env={**os.environ, "RD_PMSET": str(rig["pmset"])},
    )


def test_runner_resets_prod_to_origin_main_and_runs_when_ci_green(rig: dict[str, Path]) -> None:
    (rig["work"] / "a.txt").write_text("v2\n")
    _git(rig["work"], "commit", "-qam", "v2")
    _git(rig["work"], "push", "-q", "origin", "main")
    (rig["prod"] / "a.txt").write_text("cambio local a medio hacer\n")  # se pisa
    res = _run(rig, "completed success")
    assert res.returncode == 0, res.stderr
    assert (rig["prod"] / "a.txt").read_text() == "v2\n"
    sha = _git(rig["prod"], "rev-parse", "HEAD")
    calls = rig["calls"].read_text()
    assert f"--workflow ci.yml --branch main --commit {sha}" in calls
    assert "uv sync --quiet --frozen --no-dev" in calls
    assert (
        "uv run --no-sync --no-dev running-deals --log-level INFO run-once --store nike "
        f"--where local RD_ENV_FILE={rig['home']}/.env PWD={rig['prod']}"
    ) in calls


@pytest.mark.parametrize("ci", ["completed failure", "in_progress ", "null null", ""])
def test_runner_skips_unless_ci_green(rig: dict[str, Path], ci: str) -> None:
    res = _run(rig, ci)
    assert res.returncode == 0, res.stderr
    assert "no corre: CI de" in res.stdout
    assert "uv " not in rig["calls"].read_text()


def test_runner_keeps_mac_awake_while_running() -> None:
    """18–20/12: la Mac se dormía en el medio de la corrida (DarkWake) y quedaba sin terminar."""
    text = (ROOT / "ops/launchd/run-nike.sh.template").read_text(encoding="utf-8")
    assert "/usr/bin/caffeinate -i -s -w $$ &" in text
    assert text.index("caffeinate") < text.index('exec "__UV__"')


@pytest.mark.parametrize(
    ("power", "runs"),
    [("ac", True), ("battery-active", True), ("battery-idle", False)],
)
def test_runner_only_on_ac_or_in_use(rig: dict[str, Path], power: str, runs: bool) -> None:
    rig["power"].write_text(power + "\n")
    res = _run(rig, "completed success")
    assert res.returncode == 0, res.stderr
    calls = rig["calls"].read_text()
    if runs:
        assert "run-once --store nike" in calls
    else:
        assert "saltado: en batería" in res.stdout
        assert calls == ""  # ni gh ni uv (tampoco git fetch: sale antes)
