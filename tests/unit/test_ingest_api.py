from fastapi.testclient import TestClient

from stw_guide.api.deps import get_queue
from stw_guide.api.main import create_app
from stw_guide.config import Settings


def test_submit_ingest_job_with_source_filter(ingest_client, ingest_state):
    second = {
        **ingest_state.manifest[0],
        "url": "https://example.com/other.pdf",
        "sha256": "b" * 64,
        "source": "WHO",
    }
    ingest_state.manifest.append(second)

    response = ingest_client.post(
        "/v1/ingest",
        json={"limit": 10, "source": "ICMR"},
        headers={"X-Admin-Token": "test-admin-token"},
    )

    assert response.status_code == 202
    assert response.json()["queued"] == 1
    assert response.json()["job_id"] == "test-job-123"
    assert len(ingest_state.queue.submitted) == 1
    assert ingest_state.repo.created_records[0]["source"] == "ICMR"


def test_nothing_to_ingest(ingest_client, ingest_state):
    ingest_state.manifest = []

    response = ingest_client.post(
        "/v1/ingest",
        json={},
        headers={"X-Admin-Token": "test-admin-token"},
    )

    assert response.status_code == 200
    assert response.json()["queued"] == 0
    assert response.json()["job_id"] is None


def test_already_known_url_is_not_queued(ingest_client, ingest_state):
    ingest_state.repo.urls.add(ingest_state.manifest[0]["url"])

    response = ingest_client.post(
        "/v1/ingest",
        json={},
        headers={"X-Admin-Token": "test-admin-token"},
    )

    assert response.status_code == 200
    assert response.json()["queued"] == 0
    assert ingest_state.queue.submitted == []


def test_retry_failed_records(ingest_client, ingest_state):
    record = ingest_state.manifest[0]
    ingest_state.repo.failed = [record]
    ingest_state.manifest = []

    response = ingest_client.post(
        "/v1/ingest",
        json={"retry_failed": True},
        headers={"X-Admin-Token": "test-admin-token"},
    )

    assert response.status_code == 202
    assert response.json()["queued"] == 1
    assert ingest_state.repo.created_records == [record]


def test_redis_unavailable_returns_503_and_health_still_works(
    ingest_client,
    ingest_state,
):
    ingest_client.app.state.settings.redis_url = "redis://127.0.0.1:1"
    ingest_client.app.dependency_overrides.pop(get_queue, None)

    response = ingest_client.post(
        "/v1/ingest",
        json={},
        headers={"X-Admin-Token": "test-admin-token"},
    )

    assert response.status_code == 503
    assert "Redis" in response.json()["detail"]

    health = ingest_client.get("/health")
    assert health.status_code == 200


def test_get_ingest_progress(ingest_client):
    response = ingest_client.get("/v1/ingest/test-job-123")

    assert response.status_code == 200
    assert response.json()["job_id"] == "test-job-123"
    assert response.json()["status"] == "running"


def test_unknown_ingest_job_returns_404(ingest_client):
    response = ingest_client.get("/v1/ingest/unknown-job")

    assert response.status_code == 404


def test_get_dead_letter_items_with_limit(ingest_client, ingest_state):
    ingest_state.repo.dead_items = [
        {"item": 1, "error": "Parse failed"},
        {"item": 2, "error": "Download failed"},
    ]

    response = ingest_client.get(
        "/v1/ingest/dead-letter",
        params={"limit": 1},
    )

    assert response.status_code == 200
    assert response.json()["count"] == 1
    assert len(response.json()["items"]) == 1


def test_ingest_requires_admin_token(ingest_client):
    missing = ingest_client.post("/v1/ingest", json={})
    assert missing.status_code == 401

    wrong = ingest_client.post(
        "/v1/ingest",
        json={},
        headers={"X-Admin-Token": "wrong-token"},
    )
    assert wrong.status_code == 401

    invalid_limit = ingest_client.post(
        "/v1/ingest",
        json={"limit": 0},
        headers={"X-Admin-Token": "test-admin-token"},
    )
    assert invalid_limit.status_code == 422


def test_production_without_admin_token_returns_403():
    settings = Settings(
        app_env="production",
        database_url="postgresql://localhost:5432/unused",
        _env_file=None,
    )

    with TestClient(create_app(settings)) as client:
        response = client.post("/v1/ingest", json={})

    assert response.status_code == 403
