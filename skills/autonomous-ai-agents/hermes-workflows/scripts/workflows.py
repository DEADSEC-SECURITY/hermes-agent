"""Work with the active profile's native Hermes workflow store."""

import argparse
import json
from pathlib import Path
import sys
import uuid

from hermes_cli.workflows.graph import MAX_PAYLOAD_BYTES, parse
from hermes_cli.workflows.store import Store
from hermes_constants import get_hermes_home


def read_json(path):
    """Read bounded JSON from a UTF-8 file or stdin."""
    if path == "-":
        data = sys.stdin.buffer.read(MAX_PAYLOAD_BYTES + 1)
    else:
        with Path(path).open("rb") as stream:
            data = stream.read(MAX_PAYLOAD_BYTES + 1)
    if len(data) > MAX_PAYLOAD_BYTES:
        raise ValueError("Workflow input exceeds the size limit")
    return json.loads(data)


def list_workflows(store, _args):
    """List saved workflow IDs and names without copying their prompts or source."""
    return [{"id": document["id"], "name": document["name"]} for document in store.definitions()]


def show_workflow(store, args):
    """Read the saved graph before editing its nodes or connections."""
    return store.definition(args.id)


def validate_workflow(_store, args):
    """Check the graph using the same validator as the Dashboard."""
    graph = parse(read_json(args.file))
    return {"id": graph.document["id"], "valid": True, "steps": len(graph.steps)}


def create_workflow(store, args):
    """Save a new graph under its own generated ID."""
    document = read_json(args.file)
    if not isinstance(document, dict):
        raise ValueError("Expected a workflow document")
    return store.save({**document, "id": f"workflow-{uuid.uuid4().hex}"})


def update_workflow(store, args):
    """Save edits to an existing graph after checking its identity."""
    document = read_json(args.file)
    if not isinstance(document, dict) or document.get("id") != args.id:
        raise ValueError("The document ID must match the workflow being updated")
    store.definition(args.id)
    return store.save(document)


def run_input(path, allowed):
    """Read the execution parameters without accepting unknown fields."""
    values = {} if path is None else read_json(path)
    if not isinstance(values, dict) or values.keys() - allowed:
        raise ValueError(f"Run input must be an object with fields from: {', '.join(sorted(allowed))}")
    return values


def run_receipt(state):
    """Report the durable run ID without copying its payload into the tool output."""
    return {key: state[key] for key in ("id", "workflow", "status", "trigger")}


def queue_run(store, args):
    """Queue a saved workflow for the owning gateway to execute."""
    values = run_input(args.input, {"payload", "trigger"})
    state, _ = store.admit(args.id, values.get("payload"), "manual", trigger=values.get("trigger"))
    return run_receipt(state)


def queue_test(store, args):
    """Queue a fixture, optionally using a draft, pinned outputs and an end step."""
    values = run_input(args.input, {"payload", "trigger", "through", "document", "pins"})
    pins = values.get("pins", {})
    if not isinstance(pins, dict) or any(
        not isinstance(pin, dict) or set(pin) != {"port", "output"} or not isinstance(pin["port"], str)
        for pin in pins.values()
    ):
        raise ValueError("Each pin must have a port and output")
    document = values.get("document")
    if document is not None and not isinstance(document, dict):
        raise ValueError("A draft must be a workflow document")
    state = store.admit_test(args.id, document, values.get("payload"), values.get("through"), pins,
                             trigger=values.get("trigger"))
    return run_receipt(state)


def list_runs(store, args):
    """List recent runs from the native run history."""
    return store.history(args.id)


def show_run(store, args):
    """Read step results, session references and loop iterations for one run."""
    state = store.read(args.id)
    return {key: state[key] for key in (
        "id", "workflow", "status", "source", "trigger", "wake", "error", "nodes", "loops",
    ) if key in state}


def build_parser():
    """Describe the skill's supported operations and their arguments."""
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(required=True)
    for name, run, flags in (
        ("list", list_workflows, ""),
        ("show", show_workflow, "id"),
        ("validate", validate_workflow, "file"),
        ("create", create_workflow, "file"),
        ("edit", update_workflow, "id file"),
        ("test", queue_test, "id"),
        ("run", queue_run, "id"),
        ("runs", list_runs, "id"),
        ("run-info", show_run, "id"),
    ):
        command = commands.add_parser(name, help=run.__doc__)
        for flag in flags.split():
            command.add_argument(flag)
        if name in ("test", "run"):
            command.add_argument("--input", metavar="FILE", help="Read run settings from JSON; use - for stdin")
        command.set_defaults(run=run)
    return parser


def main(argv=None):
    """Run one command and put only the JSON result on stdout."""
    args = build_parser().parse_args(argv)
    try:
        result = args.run(Store(get_hermes_home()), args)
    except KeyError as exc:
        print(f"Workflow, run or step not found: {exc}", file=sys.stderr)
        return 1
    except (ValueError, TypeError, OSError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
