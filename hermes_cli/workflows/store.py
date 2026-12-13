"""Profile-local definitions and atomic run checkpoints."""

from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import time
import uuid

from . import blocks
from .graph import MAX_PAYLOAD_BYTES, TRIGGERS, Graph, WebhookBuffer, identifier, json_text, parse

_TERMINAL = frozenset({"completed", "failed", "cancelled", "interrupted"})
_CHECKPOINT_BYTES = 100 * 1024 * 1024
_SCHEMA = """
CREATE TABLE IF NOT EXISTS definitions (id TEXT PRIMARY KEY, document TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS runs (
    id TEXT PRIMARY KEY, workflow TEXT NOT NULL, status TEXT NOT NULL,
    wake REAL, created REAL NOT NULL, state TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS runs_history ON runs (workflow, created DESC);
CREATE INDEX IF NOT EXISTS runs_pending ON runs (status, wake);
CREATE TABLE IF NOT EXISTS webhook_buffers (
    workflow TEXT NOT NULL, source TEXT NOT NULL, run_id TEXT NOT NULL,
    PRIMARY KEY (workflow, source)
);
CREATE TABLE IF NOT EXISTS webhook_receipts (id TEXT PRIMARY KEY, run_id TEXT NOT NULL);
"""


class Conflict(ValueError):
    """The requested transition no longer applies."""


class Store:
    """Keep workflow definitions and run checkpoints in one owner's profile.

    Each run has a JSON snapshot and indexed status fields. Writes update them
    together so the history and recovery queries see the same transition.
    """
    def __init__(self, home: Path):
        """Resolve storage paths from the caller's already selected profile home."""
        self.root = home / "workflows"
        self.path = self.root / "workflows.sqlite3"

    @contextmanager
    def _db(self, write=False):
        """Open a short-lived connection and serialize write transactions before reading state.

        BEGIN IMMEDIATE prevents a worker and a control request from updating the
        same run based on stale copies of its checkpoint.
        """
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(self.path, os.O_CREAT | os.O_WRONLY, 0o600)
        os.close(fd)
        conn = sqlite3.connect(self.path)
        try:
            conn.executescript(_SCHEMA)
            if write:
                conn.execute("BEGIN IMMEDIATE")
            with conn:
                yield conn
        finally:
            conn.close()

    def definitions(self) -> list:
        """List saved definitions in stable ID order without creating an empty store."""
        if not self.path.exists():
            return []
        with self._db() as conn:
            return [json.loads(row[0]) for row in conn.execute("SELECT document FROM definitions ORDER BY id")]

    def definition(self, workflow: str) -> dict:
        """Read one saved definition or raise KeyError if it no longer exists."""
        identifier(workflow)
        if self.path.exists():
            with self._db() as conn:
                found = conn.execute("SELECT document FROM definitions WHERE id=?", (workflow,)).fetchone()
                if found is not None:
                    return json.loads(found[0])
        raise KeyError(workflow)

    def save(self, doc: dict) -> dict:
        """Validate and save a definition for future runs."""
        parse(doc)
        with self._db(write=True) as conn:
            conn.execute("INSERT OR REPLACE INTO definitions VALUES (?, ?)", (doc["id"], json_text(doc)))
        return doc

    def delete(self, workflow: str) -> None:
        """Remove the definition used for future admissions. Existing runs keep their snapshots."""
        identifier(workflow)
        with self._db(write=True) as conn:
            if not conn.execute("DELETE FROM definitions WHERE id=?", (workflow,)).rowcount:
                raise KeyError(workflow)
            conn.execute("DELETE FROM webhook_buffers WHERE workflow=?", (workflow,))

    def admit(self, workflow: str, payload, source: str, delivery: str | None = None,
              *, trigger: str | None = None) -> tuple[dict, bool]:
        """Snapshot the definition and persist a queued run in one transaction.

        When delivery is provided, use its source and delivery key as the run
        identity within this profile. A buffered webhook joins an open run. The
        returned boolean says whether the input is new, even if it joined a run.
        """
        identifier(workflow)
        json_text(payload)
        run_id = (hashlib.sha256(json_text([source, delivery]).encode()).hexdigest() if delivery
                  else uuid.uuid4().hex)
        with self._db(write=True) as conn:
            found = conn.execute("SELECT state FROM runs WHERE id=COALESCE("
                                 "(SELECT run_id FROM webhook_receipts WHERE id=?), ?)", (run_id, run_id)).fetchone()
            if found is not None:
                return json.loads(found[0]), False
            found = conn.execute("SELECT document FROM definitions WHERE id=?", (workflow,)).fetchone()
            if found is None:
                raise KeyError(workflow)
            graph = parse(json.loads(found[0]))
            selected, nodes = self._entry(graph, source, trigger)
            buffer = graph.steps[selected].get("config", {}).get("buffer")
            if delivery and source.startswith("webhook:") and buffer is not None:
                return self._buffer_webhook(conn, run_id, graph.document, source, payload,
                                            WebhookBuffer.parse(buffer), selected, nodes), True
            return self._insert(conn, run_id, graph.document, payload, source,
                                trigger=selected, nodes=nodes), True

    def _buffer_webhook(self, conn, run_id, document, source, event, settings, trigger, nodes):
        """Record a delivery and its batch in the admission transaction.

        A saved graph change starts a fresh window. Older buffers retain their
        snapshots and are released by the same recovery loop as any due run.
        """
        payload = {"events": [event]}
        json_text(payload)
        now = time.time()
        existing = conn.execute(
            "SELECT state FROM webhook_buffers JOIN runs ON runs.id=webhook_buffers.run_id "
            "WHERE webhook_buffers.workflow=? AND source=? AND runs.status='buffering' AND wake>?",
            (document["id"], source, now),
        ).fetchone()
        if existing is not None:
            current = json.loads(existing[0])
            same_snapshot = json_text(current["definition"]) == json_text(document)
            if same_snapshot and self._append_webhook(conn, current, event, settings, now):
                conn.execute("INSERT INTO webhook_receipts VALUES (?, ?)", (run_id, current["id"]))
                return current
        status = "queued" if settings.max_events == 1 else "buffering"
        wake = settings.deadline(now, now) if status == "buffering" else None
        run = self._insert(conn, run_id, document, payload, source, created=now, updated=now,
                           trigger=trigger, nodes=nodes, status=status, wake=wake)
        conn.execute("INSERT OR REPLACE INTO webhook_buffers VALUES (?, ?, ?)", (document["id"], source, run_id))
        return run

    def _append_webhook(self, conn, run, event, settings, now) -> bool:
        """Append to an open batch or release it when the next event would exceed the payload limit."""
        events = run["payload"]["events"]
        events.append(event)
        fits = len(json_text(run["payload"], 2 * MAX_PAYLOAD_BYTES)) <= MAX_PAYLOAD_BYTES
        if not fits:
            events.pop()
        if not fits or len(events) >= settings.max_events:
            run.update(status="queued", wake=None)
        else:
            run["wake"] = settings.deadline(run["created"], now)
        self._write_run(conn, run, now)
        return fits

    def admit_test(self, workflow: str, document: dict | None, payload, through: str | None, pins: dict,
                   *, trigger: str | None = None) -> dict:
        """Queue a saved graph or editor draft with fixtures without publishing anything."""
        identifier(workflow)
        json_text(payload)
        json_text(pins)
        if document is not None and document.get("id") != workflow:
            raise ValueError("The draft ID must match the route")
        with self._db(write=True) as conn:
            if document is None:
                found = conn.execute("SELECT document FROM definitions WHERE id=?", (workflow,)).fetchone()
                if found is None:
                    raise KeyError(workflow)
                document = json.loads(found[0])
            graph = parse(document)
            for key, pin in pins.items():
                if (key not in graph.steps or graph.steps[key]["kind"] in TRIGGERS | {"loop"}
                        or pin["port"] not in graph.ports[key]):
                    raise ValueError(f"Invalid pinned output for step {key}")
            selected, nodes = self._entry(graph, "test", trigger, through)
            return self._insert(conn, uuid.uuid4().hex, document, payload, "test",
                                trigger=selected, nodes=nodes, test={"through": through, "pins": pins})

    def _entry(self, graph: Graph, source: str, trigger: str | None, through: str | None = None) -> tuple[str, dict]:
        """Checkpoint inactive trigger roots and steps outside an editor's partial test."""
        selected = graph.trigger(source, trigger, through)
        included = graph.upstream(through) if through is not None else graph.steps
        blocks.validate(self.root.parent, graph, included)
        nodes = {key: {"status": "skipped"} for key, step in graph.steps.items()
                 if key != selected and step["kind"] in TRIGGERS}
        nodes.update({key: {"status": "excluded"} for key in graph.steps if key not in included})
        return selected, nodes

    @staticmethod
    def _insert(conn, run_id, document, payload, source, **fields):
        """Create a run in the caller's transaction using the same checkpoint schema."""
        now = time.time()
        state = {"id": run_id, "workflow": document["id"], "definition": document,
                 "status": "queued", "source": source, "payload": payload, "nodes": {},
                 "created": now, "updated": now, "wake": None, "control": None, **fields}
        conn.execute("INSERT INTO runs VALUES (?, ?, ?, ?, ?, ?)",
                     (run_id, state["workflow"], state["status"], state["wake"], state["created"],
                      json_text(state, _CHECKPOINT_BYTES)))
        return state

    def read(self, run_id: str) -> dict:
        """Return the latest persisted checkpoint or raise KeyError for an unknown run."""
        identifier(run_id)
        with self._db() as conn:
            return self._read(conn, run_id)

    @staticmethod
    def _read(conn, run_id: str) -> dict:
        """Read within the caller's connection so a write can use the same transaction."""
        found = conn.execute("SELECT state FROM runs WHERE id=?", (run_id,)).fetchone()
        if found is None:
            raise KeyError(run_id)
        return json.loads(found[0])

    def change(self, run_id: str, update) -> dict:
        """Apply a checkpoint mutation to the latest state and return the committed snapshot.

        The update callback mutates the state in place. An exception rolls back
        the transaction.
        """
        identifier(run_id)
        with self._db(write=True) as conn:
            state = self._read(conn, run_id)
            update(state)
            self._write_run(conn, state, time.time())
            return state

    @staticmethod
    def _write_run(conn, state, now):
        """Update the checkpoint and its indexed fields in the same transaction."""
        state["updated"] = now
        conn.execute("UPDATE runs SET status=?, wake=?, state=? WHERE id=?",
                     (state["status"], state["wake"], json_text(state, _CHECKPOINT_BYTES), state["id"]))

    def history(self, workflow: str) -> list:
        """Return the 50 newest run summaries for a workflow, including deleted definitions."""
        identifier(workflow)
        if not self.path.exists():
            return []
        with self._db() as conn:
            return [{"id": run_id, "status": status, "created": created}
                    for run_id, status, created in conn.execute(
                        "SELECT id,status,created FROM runs WHERE workflow=? ORDER BY created DESC LIMIT 50",
                        (workflow,))]

    def pending(self, *, recover_running=True) -> list[str]:
        """List up to 100 queued runs, due waits or buffers, and optionally runs to reconcile.

        Recovery includes running rows so it can detect lost workers after taking
        the per-run lock. A worker draining the queue can skip those rows.
        """
        if not self.path.exists():
            return []
        with self._db() as conn:
            return [row[0] for row in conn.execute(
                "SELECT id FROM runs WHERE status='queued' OR (status='running' AND ?) "
                "OR (status IN ('waiting','buffering') AND wake<=?) ORDER BY created, id LIMIT 100",
                (recover_running, time.time()))]

    def has_pending_work(self) -> bool:
        """Check whether a gateway should stay awake for queued, running or timed work.

        Runs parked solely for approval can wait for the next operator request.
        """
        if not self.path.exists():
            return False
        with self._db() as conn:
            return conn.execute(
                "SELECT 1 FROM runs WHERE status IN ('queued','running','buffering') "
                "OR (status='waiting' AND wake IS NOT NULL) LIMIT 1"
            ).fetchone() is not None

    def request(self, run_id: str, action: str, step: str | None = None, *,
                iteration: int | None = None, iteration_path: list[int] | None = None) -> dict:
        """Apply a control request or raise Conflict if the run has moved on.

        Approval decisions select a node output. Pause and cancel on an active
        run leave a durable request for its worker to observe.
        """
        def change(state):
            """Validate the transition against the current run inside the write transaction."""
            if state["status"] in _TERMINAL:
                raise Conflict("This run has ended")
            if action in ("approve", "reject"):
                row = state["nodes"].get(step)
                if (not row or row["status"] != "approval"
                        or (row.get("iteration"), row.get("iteration_path")) != (iteration, iteration_path)):
                    raise Conflict("This step is no longer awaiting a decision")
                decision = "approved" if action == "approve" else "rejected"
                row.update(status="done", port=decision, output={"decision": decision}, finished=time.time())
                if state["status"] == "waiting":
                    state.update(status="queued", wake=None)
            elif action == "resume" and state["status"] == "paused":
                state.update(status="queued", wake=None, control=None)
            elif action == "pause" and state["status"] in ("queued", "waiting", "running"):
                if state["status"] == "running":
                    state["control"] = "pause"
                else:
                    state.update(status="paused", wake=None)
            elif action == "cancel":
                if state["status"] == "running":
                    state["control"] = "cancel"
                else:
                    state.update(status="cancelled", wake=None, control=None)
            else:
                raise Conflict("This action is unavailable for the current run state")
        return self.change(run_id, change)
