"""Chequeos estáticos de .github/ (supply chain, permisos, secretos, inyección)."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = sorted((ROOT / ".github" / "workflows").glob("*.yml"))
SHA_USES = re.compile(r"^\s*(?:-\s+)?uses:\s+[\w.-]+/[\w./-]+@[0-9a-f]{40} # v\d+(?:\.\d+)*\s*$")


def _load(path: Path) -> dict[str, Any]:
    data: dict[Any, Any] = yaml.safe_load(path.read_text(encoding="utf-8"))
    if True in data:  # PyYAML lee la clave `on:` como el booleano True
        data["on"] = data.pop(True)
    return data


def _steps(wf: dict[str, Any]) -> list[dict[str, Any]]:
    return [s for job in wf["jobs"].values() for s in job.get("steps", [])]


def test_workflows_exist() -> None:
    assert {p.name for p in WORKFLOWS} == {"ci.yml", "tick.yml"}


@pytest.mark.parametrize("path", WORKFLOWS, ids=lambda p: p.name)
def test_every_action_pinned_by_sha(path: Path) -> None:
    lines = [ln for ln in path.read_text(encoding="utf-8").splitlines() if "uses:" in ln]
    assert lines
    for ln in lines:
        assert SHA_USES.match(ln), f"acción sin fijar por SHA (con # vX.Y.Z): {ln.strip()}"


@pytest.mark.parametrize("path", WORKFLOWS, ids=lambda p: p.name)
def test_no_expression_injection_in_scripts(path: Path) -> None:
    """Inputs y datos del evento entran por env, nunca interpolados dentro de `run:`."""
    for step in _steps(_load(path)):
        run = step.get("run", "")
        assert "${{" not in run, f"expresión dentro de run: {step.get('name')}"


@pytest.mark.parametrize("path", WORKFLOWS, ids=lambda p: p.name)
def test_default_permissions_read_only(path: Path) -> None:
    assert _load(path)["permissions"] == {"contents": "read"}


def test_tick_workflow() -> None:
    wf = _load(ROOT / ".github/workflows/tick.yml")
    assert wf["concurrency"] == {"group": "pipeline", "cancel-in-progress": False}
    assert set(wf["on"]) == {"schedule", "workflow_dispatch"}
    (job,) = wf["jobs"].values()
    assert job["permissions"] == {"contents": "write", "issues": "write"}
    assert "vars.RD_CRON_ENABLED == 'true'" in job["if"]
    assert "--where cloud" in str(job["steps"])
    retention = {
        s["with"]["name"].split("-")[0]: s["with"]["retention-days"]
        for s in job["steps"]
        if "upload-artifact" in s.get("uses", "")
    }
    assert retention == {"raw": 7, "debug": 30}
    # los secretos solo entran como env de los pasos que los usan
    text = (ROOT / ".github/workflows/tick.yml").read_text(encoding="utf-8")
    assert set(re.findall(r"secrets\.(\w+)", text)) == {
        "SUPABASE_DB_URL",
        "TELEGRAM_BOT_TOKEN",
        "TELEGRAM_CHAT_ID",
        "GITHUB_TOKEN",  # issues: write (estado, alertas, revisar)
        "HEALTHCHECKS_PING_URL",
    }
    assert "postgresql://" not in text


def test_ci_has_no_secrets_and_tests_postgres() -> None:
    text = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
    assert "secrets." not in text
    wf = _load(ROOT / ".github/workflows/ci.yml")
    (job,) = wf["jobs"].values()
    assert job["services"]["postgres"]["image"].startswith("postgres:")
    assert "@localhost:" in job["env"]["RD_TEST_PG_URL"]
    assert job["steps"][0]["with"]["persist-credentials"] is False


def test_dependabot_watches_actions_weekly() -> None:
    cfg = yaml.safe_load((ROOT / ".github/dependabot.yml").read_text(encoding="utf-8"))
    (upd,) = cfg["updates"]
    assert upd["package-ecosystem"] == "github-actions"
    assert upd["schedule"]["interval"] == "weekly"
