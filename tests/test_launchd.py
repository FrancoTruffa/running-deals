"""LaunchAgent de Nike: la plantilla rinde un plist válido con el comando correcto."""

from __future__ import annotations

import plistlib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TEMPLATE = ROOT / "ops/launchd/com.running-deals.nike.plist.template"


def test_template_renders_valid_plist() -> None:
    text = (
        TEMPLATE.read_text(encoding="utf-8")
        .replace("__UV__", "/opt/homebrew/bin/uv")
        .replace("__REPO__", "/Users/x/running-deals")
        .replace("__LOGDIR__", "/Users/x/Library/Logs/running-deals")
    )
    assert "__" not in text.split("-->", 1)[1]  # no quedan placeholders fuera del comentario
    plist = plistlib.loads(text.encode())
    assert plist["Label"] == "com.running-deals.nike"
    args = plist["ProgramArguments"]
    assert args[0] == "/opt/homebrew/bin/uv"
    assert args[-5:] == ["run-once", "--store", "nike", "--where", "local"]
    assert "--force" not in args  # respeta min_interval_hours
    assert plist["StartInterval"] == 1800 and plist["RunAtLoad"] is True
    assert plist["LimitLoadToSessionType"] == "Aqua"
    assert plist["WorkingDirectory"] == "/Users/x/running-deals"
