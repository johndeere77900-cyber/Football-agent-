"""Structure and outcome tests for the autonomous discovery/pre-match workflow."""

import os
import subprocess
from pathlib import Path

import pytest

WORKFLOW = Path(__file__).resolve().parents[1] / ".github" / "workflows" / "autonomous.yml"


def _workflow_text():
    return WORKFLOW.read_text(encoding="utf-8")


def _job_block(text, name):
    lines = text.splitlines()
    start = None
    for index, line in enumerate(lines):
        if line == f"  {name}:":
            start = index
            break
    assert start is not None, f"job {name!r} is missing"
    end = len(lines)
    for index in range(start + 1, len(lines)):
        line = lines[index]
        if (
            line.startswith("  ")
            and not line.startswith("    ")
            and line.strip()
            and not line.strip().startswith("#")
        ):
            end = index
            break
    return "\n".join(lines[start:end])


def _notify_script():
    block = _job_block(_workflow_text(), "notify")
    lines = block.splitlines()
    for index, line in enumerate(lines):
        if line.strip() == "run: |":
            indent = len(line) - len(line.lstrip())
            script_lines = []
            for next_line in lines[index + 1 :]:
                if next_line.strip() and (len(next_line) - len(next_line.lstrip())) <= indent:
                    break
                script_lines.append(next_line[indent + 2 :] if len(next_line) > indent + 2 else "")
            script = "\n".join(script_lines)
            if "--notify-event" in script:
                return script
    raise AssertionError("notify job has no outcome-reporting run block")


def _run_notify(tmp_path, **overrides):
    script = tmp_path / "notify.sh"
    script.write_text(_notify_script(), encoding="utf-8")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    log = tmp_path / "python_args.txt"
    if log.exists():
        log.unlink()
    fake_python = bin_dir / "python3"
    fake_python.write_text(
        "#!/usr/bin/env bash\nprintf '%s\\n' \"$@\" >> \"$PYTHON_ARGS_LOG\"\n",
        encoding="utf-8",
    )
    fake_python.chmod(0o755)
    env = os.environ.copy()
    env.update(
        {
            "PATH": f"{bin_dir}:{env['PATH']}",
            "PYTHON_ARGS_LOG": str(log),
            "GITHUB_EVENT_NAME": "schedule",
            "GITHUB_RUN_ID": "1",
            "GITHUB_RUN_ATTEMPT": "1",
            "SCHEDULE": "*/20 * * * *",
            "STAGE": "",
            "LIVE_RESULT": "skipped",
            "DISCOVER_RESULT": "success",
            "PREMATCH_RESULT": "success",
            "RESULTS_RESULT": "success",
            "LEARNING_RESULT": "skipped",
        }
    )
    env.update(overrides)
    completed = subprocess.run(
        ["bash", str(script)], env=env, capture_output=True, text=True, check=False
    )
    assert completed.returncode == 0, completed.stderr
    args = log.read_text(encoding="utf-8").splitlines() if log.exists() else []
    status = args[args.index("--notify-status") + 1]
    summary = args[args.index("--notify-summary") + 1]
    return status, summary, completed.stdout


def test_discovery_and_prematch_are_separate_jobs_with_own_budgets():
    text = _workflow_text()
    discover = _job_block(text, "discover")
    prematch = _job_block(text, "prematch")

    assert "timeout-minutes: 20" in discover
    assert "timeout-minutes: 15" in prematch
    assert "needs: [discover]" in prematch
    assert "--autonomous discover" in discover
    assert "--autonomous prematch" in prematch
    assert "--autonomous discover" not in prematch
    assert "--autonomous prematch" not in discover
    assert discover.count("main.py") == 1
    assert prematch.count("main.py") == 1


def test_prematch_requires_successful_discovery_or_explicit_prematch_dispatch():
    prematch = _job_block(_workflow_text(), "prematch")
    assert "needs.discover.result == 'success'" in prematch
    assert "inputs.stage == 'prematch'" in prematch
    assert "inputs.stage == 'cycle'" in prematch
    assert "!cancelled()" in prematch


def test_discovery_and_prematch_share_a_non_cancelling_concurrency_group():
    text = _workflow_text()
    for name in ("discover", "prematch"):
        block = _job_block(text, name)
        assert "concurrency:" in block
        assert "group: autonomous-prematch" in block
        assert "cancel-in-progress: false" in block


def test_notify_depends_on_discovery_and_prematch_and_receives_both_results():
    notify = _job_block(_workflow_text(), "notify")
    assert "needs: [live, discover, prematch, results, learning]" in notify
    assert "DISCOVER_RESULT: ${{ needs.discover.result }}" in notify
    assert "PREMATCH_RESULT: ${{ needs.prematch.result }}" in notify
    assert "discover=${DISCOVER_RESULT}" in notify
    assert "discover) requested=\"discover\"" in notify
    assert "*/20 * * * *\") requested=\"discover prematch results\"" in notify


def test_existing_schedule_and_dependencies_are_preserved():
    text = _workflow_text()
    assert 'cron: "*/5 * * * *"' in text
    assert 'cron: "*/20 * * * *"' in text
    assert 'cron: "17 3 * * *"' in text
    assert "needs: [prematch]" in _job_block(text, "results")
    assert "needs: [results]" in _job_block(text, "learning")


def test_schedule_success_reports_success(tmp_path):
    status, summary, _ = _run_notify(tmp_path)
    assert status == "success"
    assert "discover=success" in summary
    assert "prematch=success" in summary


def test_discovery_failure_prevents_successful_prediction_refresh(tmp_path):
    status, summary, _ = _run_notify(
        tmp_path,
        DISCOVER_RESULT="failure",
        PREMATCH_RESULT="skipped",
        RESULTS_RESULT="success",
    )
    assert status == "failed"
    assert "discover=failure" in summary
    assert "prematch=skipped" in summary
    assert "failed: discover" in summary
    assert "skipped: prematch" in summary


def test_prematch_cancellation_is_reported_as_incomplete_not_success(tmp_path):
    status, summary, _ = _run_notify(
        tmp_path,
        DISCOVER_RESULT="success",
        PREMATCH_RESULT="cancelled",
        RESULTS_RESULT="success",
    )
    assert status == "failed"
    assert "prematch=cancelled" in summary
    assert "failed: prematch" in summary


def test_single_stage_dispatch_reports_only_requested_stage(tmp_path):
    status, summary, _ = _run_notify(
        tmp_path,
        GITHUB_EVENT_NAME="workflow_dispatch",
        STAGE="discover",
        SCHEDULE="",
        LIVE_RESULT="skipped",
        DISCOVER_RESULT="success",
        PREMATCH_RESULT="skipped",
        RESULTS_RESULT="skipped",
        LEARNING_RESULT="skipped",
    )
    assert status == "success"
    assert "requested: discover" in summary

    status, summary, _ = _run_notify(
        tmp_path,
        GITHUB_EVENT_NAME="workflow_dispatch",
        STAGE="prematch",
        SCHEDULE="",
        LIVE_RESULT="skipped",
        DISCOVER_RESULT="skipped",
        PREMATCH_RESULT="success",
        RESULTS_RESULT="skipped",
        LEARNING_RESULT="skipped",
    )
    assert status == "success"
    assert "requested: prematch" in summary


def test_cycle_with_failed_discovery_reports_failed(tmp_path):
    status, summary, _ = _run_notify(
        tmp_path,
        GITHUB_EVENT_NAME="workflow_dispatch",
        STAGE="cycle",
        SCHEDULE="",
        LIVE_RESULT="success",
        DISCOVER_RESULT="failure",
        PREMATCH_RESULT="skipped",
        RESULTS_RESULT="success",
        LEARNING_RESULT="success",
    )
    assert status == "failed"
    assert "discover=failure" in summary
    assert "prematch=skipped" in summary
