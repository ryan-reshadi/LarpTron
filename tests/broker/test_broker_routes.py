"""The broker HTTP surface is read-only and origin guarded."""

from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from ultron.broker import BrokerPolicy, BrokerStore, ServiceBroker, set_broker
from ultron.server.broker_routes import router


@pytest.fixture
def client(tmp_path, integration):
    broker = ServiceBroker(
        policy=BrokerPolicy(services={"demo"}, allow_writes=False),
        store=BrokerStore(tmp_path / "routes.db"),
    )
    broker.register(integration)
    set_broker(broker)
    app = FastAPI()
    app.include_router(router)
    with TestClient(app, base_url="http://127.0.0.1") as test_client:
        yield test_client
    set_broker(None)
    broker.close()


def test_integrations_show_contracts_and_no_secrets(client):
    response = client.get("/v1/ultron/integrations")
    assert response.status_code == 200
    body = response.json()
    assert body["policy"]["enabled_services"] == ["demo"]
    assert body["policy"]["writes_allowed"] is False
    integration = body["integrations"][0]
    assert integration["service"] == "demo"
    operations = {item["operation"] for item in integration["operations"]}
    assert {"lookup", "create"} <= operations
    assert "handler" not in str(body)


def test_health_and_audit(client):
    health = client.get("/v1/ultron/integrations/health")
    assert health.status_code == 200
    assert health.json()["healthy"] == 1
    audit = client.get("/v1/ultron/integrations/audit")
    assert audit.status_code == 200
    assert audit.json()["count"] == 0


def test_foreign_origin_is_refused(client):
    response = client.get(
        "/v1/ultron/integrations",
        headers={"origin": "https://evil.example"},
    )
    assert response.status_code == 403


def test_there_is_no_invoke_route(client):
    response = client.post(
        "/v1/ultron/integrations/invoke", json={"service": "demo"}
    )
    assert response.status_code in {404, 405}
