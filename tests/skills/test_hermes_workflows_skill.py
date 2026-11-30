"""Check that the skill saves and queues workflows through the native engine."""

import json
import os
from pathlib import Path
import subprocess
import sys

from hermes_cli.workflows.runner import advance
from hermes_cli.workflows.store import Store


HELPER = (Path(__file__).resolve().parents[2] / "skills/autonomous-ai-agents/hermes-workflows"
          / "scripts/workflows.py")


def command(home, *args, data=None, exit_code=0):
    """Invoke the actual helper as the agent's terminal would."""
    result = subprocess.run(
        [sys.executable, str(HELPER), *args], input=json.dumps(data) if data is not None else None,
        env=dict(os.environ, HERMES_HOME=str(home)), capture_output=True, text=True, timeout=20,
    )
    assert result.returncode == exit_code, result.stderr
    return json.loads(result.stdout) if exit_code == 0 else result.stderr


def graph():
    """Return a manual flow with a deterministic inline step."""
    return {"id": "preview", "name": "Workflow fixture", "scenario": {
        "version": 1,
        "steps": [
            {"id": "entry", "kind": "trigger"},
            {"id": "double", "kind": "script", "config": {"language": "python", "source":
                "import json, sys\nprint(2 * json.load(sys.stdin)['payload']['value'])\n"}},
        ],
        "edges": [{"source": "entry", "sourceHandle": "out", "target": "double"}],
    }}


def test_authoring_uses_the_current_profile_and_native_store(tmp_path):
    first = tmp_path / "operator-a"
    second = tmp_path / "operator-b"
    document = graph()
    assert command(first, "validate", "-", data=document)["valid"]
    saved = command(first, "create", "-", data=document)
    assert saved["id"] != document["id"]
    assert command(first, "list") == [{"id": saved["id"], "name": document["name"]}]
    assert command(second, "list") == []
    assert command(first, "show", saved["id"]) == Store(first).definition(saved["id"])
    updated = saved | {"name": "Revised fixture"}
    command(first, "edit", saved["id"], "-", data=updated)
    assert "ID must match" in command(first, "edit", saved["id"], "-", data=document, exit_code=1)
    assert Store(first).definition(saved["id"]) == updated


def test_pins_and_manual_runs_use_the_same_history_and_runner(tmp_path):
    home = tmp_path / "owner"
    saved = command(home, "create", "-", data=graph())
    test = command(home, "test", saved["id"], "--input", "-", data={
        "payload": {"value": 5}, "through": "double",
        "document": saved | {"name": "Unsaved fixture"},
        "pins": {"double": {"port": "out", "output": 30}},
    })
    manual = command(home, "run", saved["id"], "--input", "-", data={"payload": {"value": 5}})
    for receipt, output in ((test, 30), (manual, 10)):
        assert receipt["status"] == "queued"
        assert advance(home, receipt["id"])
        result = command(home, "run-info", receipt["id"])
        assert result["status"] == "completed"
        assert result["nodes"]["double"]["output"] == output
    assert len(command(home, "runs", saved["id"])) == 2
    assert Store(home).definition(saved["id"]) == saved
