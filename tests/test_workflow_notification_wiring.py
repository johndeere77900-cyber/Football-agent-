"""The workflows that run the agent must also be able to talk to the owner.

A workflow that runs ``main.py`` without the Telegram secrets silently degrades
every operational notification to ``notification_held``. This test pins that
wiring without needing PyYAML: each step block that invokes ``main.py`` must
carry both secret references, and every operational workflow must report its
own completion through ``--notify-event``.
"""

from pathlib import Path

import pytest

WORKFLOWS = Path(__file__).resolve().parents[1] / ".github" / "workflows"

OPERATIONAL = (
    "autonomous.yml",
    "daily.yml",
    "historical.yml",
    "backtest.yml",
)

TOKEN_REF = "secrets.TELEGRAM_BOT_TOKEN || secrets.TELEGRAM_TOKEN"
CHAT_REF = "secrets.TELEGRAM_CHAT_ID"


def _step_blocks(text: str):
    """Yield ``- name:`` step blocks (six-space indented list items)."""
    current = []
    for line in text.splitlines():
        if line.startswith("      - "):
            if current:
                yield "\n".join(current)
            current = [line]
        elif current:
            current.append(line)
    if current:
        yield "\n".join(current)


@pytest.mark.parametrize("name", OPERATIONAL)
def test_every_step_that_runs_main_py_can_reach_telegram(name):
    text = (WORKFLOWS / name).read_text()
    runs = [block for block in _step_blocks(text) if "main.py" in block]
    assert runs, f"{name} no longer runs main.py; update this wiring test"
    for block in runs:
        assert TOKEN_REF in block, f"{name}: a main.py step has no bot token reference"
        assert CHAT_REF in block, f"{name}: a main.py step has no chat id reference"


@pytest.mark.parametrize("name", OPERATIONAL)
def test_operational_workflow_reports_its_own_outcome(name):
    text = (WORKFLOWS / name).read_text()
    assert "--notify-event" in text
    assert "--notify-correlation" in text
    # A failure before the agent starts must still be reported.
    assert "if: failure()" in text or "if: always()" in text


def test_autonomous_schedules_stay_gated():
    text = (WORKFLOWS / "autonomous.yml").read_text()
    assert "vars.AUTONOMOUS_SCHEDULES_ENABLED == 'true'" in text
