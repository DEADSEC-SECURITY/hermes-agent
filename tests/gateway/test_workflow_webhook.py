"""Only authenticated, previously unseen webhook deliveries start a workflow."""
import asyncio

import pytest
from aiohttp.test_utils import TestClient, TestServer

from hermes_cli.workflows.store import Store
from hermes_constants import get_hermes_home
from tests.gateway.test_webhook_adapter import _create_app, _github_signature, _make_adapter
from tests.hermes_cli.test_workflows import document, edge, step
from tests.waiting import async_wait_until

pytestmark = pytest.mark.usefixtures("authority_cwd_in_tmp")


@pytest.mark.asyncio
async def test_signed_workflow_route_dedupes_before_dispatch():
    home = get_hermes_home()
    store = Store(home)
    store.save(document([], []))
    key = "workflow-test-fixture-key"
    route = {"secret": key, "signature": "github", "workflow": "workflow"}
    adapter = _make_adapter(routes={"workflow": route})
    body = b'{"type":"application"}'
    headers = {"X-Hub-Signature-256": _github_signature(body, key), "X-GitHub-Delivery": "first"}
    async with TestClient(TestServer(_create_app(adapter))) as client:
        denied = await client.post("/webhooks/workflow", data=body)
        assert denied.status == 404
        assert not store.history("workflow")
        response = await client.post("/webhooks/workflow", data=body, headers=headers)
        assert response.status == 202, await response.text()
        admitted = await response.json()
        # A body-only MAC does not authenticate the delivery header. Changing it cannot replay the run.
        replay = await client.post("/webhooks/workflow", data=body, headers={**headers, "X-GitHub-Delivery": "other"})
        assert replay.status == 200
        assert await replay.json() == {"run_id": admitted["run_id"], "status": "duplicate"}
    for _ in range(100):
        run = store.read(admitted["run_id"])
        if run["status"] == "completed":
            break
        await asyncio.sleep(0.05)
    assert run["status"] == "completed"
    assert run["nodes"]["trigger"]["output"] == {"type": "application"}


def test_workflow_route_cannot_be_unsigned_or_combine_dispatch_modes():
    adapter = _make_adapter(host="127.0.0.1")
    with pytest.raises(ValueError, match="requires a pinned signing scheme"):
        adapter._validate_route("workflow", {"workflow": "workflow", "secret": "INSECURE_NO_AUTH",
                                              "signature": "generic"})
    with pytest.raises(ValueError, match="conflicting dispatch mode"):
        adapter._validate_route("workflow", {"workflow": "workflow", "secret": "fixture-key",
                                              "signature": "generic", "cron_job": "named"})



@pytest.mark.asyncio
async def test_signed_route_starts_its_named_workflow_node():
    """A real signed route selects its own branch even when other roots exist."""
    store = Store(get_hermes_home())
    store.save(document([step("jobs_node", "webhook", route="jobs"),
                         step("other_node", "webhook", route="other"),
                         step("join", "approval", message="Review incoming applicant?")],
                        [edge("jobs_node", "join"), edge("other_node", "join")]))
    key = "workflow-branch-test-key"
    route = {"secret": key, "signature": "github", "workflow": "workflow"}
    adapter = _make_adapter(routes={"jobs": route, "mistyped": route})
    body = b'{"type":"application"}'
    headers = {"X-Hub-Signature-256": _github_signature(body, key)}
    async with TestClient(TestServer(_create_app(adapter))) as client:
        response = await client.post("/webhooks/mistyped", data=body, headers=headers)
        assert response.status == 400
        assert not store.history("workflow")
        response = await client.post("/webhooks/jobs", data=body, headers=headers)
        assert response.status == 202, await response.text()
        admitted = await response.json()
    for _ in range(100):
        run = store.read(admitted["run_id"])
        if run["status"] == "waiting":
            break
        await asyncio.sleep(0.05)
    assert run["trigger"] == "jobs_node"
    assert run["nodes"]["jobs_node"]["output"] == {"type": "application"}
    assert run["nodes"]["other_node"]["status"] == "skipped"
    assert run["nodes"]["join"]["parents"] == ["jobs_node"]


@pytest.mark.asyncio
async def test_signed_webhooks_release_one_workflow_run_per_buffer():
    """The cap starts a script with all distinct events and rolls overflow to the next batch."""
    store = Store(get_hermes_home())
    store.save(document([
        step("jobs_node", "webhook", route="jobs", buffer={"window_seconds": 300, "max_events": 2,
                                                         "reset_on_event": False}),
        step("process", "script", language="python", source=(
            "import json, sys\n"
            "print(json.dumps([event['n'] for event in json.load(sys.stdin)['payload']['events']]))\n"
        )),
    ], [edge("jobs_node", "process")]))
    key = "workflow-buffer-test-key"
    adapter = _make_adapter(routes={"jobs": {"secret": key, "signature": "github", "workflow": "workflow"}})

    async with TestClient(TestServer(_create_app(adapter))) as client:
        async def post(value, status):
            body = f'{{"n":{value}}}'.encode()
            headers = {"X-Hub-Signature-256": _github_signature(body, key)}
            response = await client.post("/webhooks/jobs", data=body, headers=headers)
            assert response.status == status, await response.text()
            return await response.json()

        run = (await post(1, 202))["run_id"]
        assert store.read(run)["status"] == "buffering"
        assert (await post(1, 200))["run_id"] == run
        assert (await post(2, 202))["run_id"] == run
        # A retry of even the non-opening delivery stays with the first run.
        assert (await post(2, 200))["run_id"] == run
        following = (await post(3, 202))["run_id"]
        assert following != run
        assert store.read(following)["payload"] == {"events": [{"n": 3}]}

    await async_wait_until(lambda: store.read(run)["status"] == "completed", what="buffered workflow finished")
    assert store.read(run)["nodes"]["process"]["output"] == [1, 2]
