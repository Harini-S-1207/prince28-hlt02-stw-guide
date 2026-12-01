from types import SimpleNamespace

import pytest
from redis.exceptions import RedisError

from stw_guide.api.deps import get_ingest_repo, get_manifest, get_queue


class FakeIngestRepo:
    """Fake ingestion repository for API tests."""

    def __init__(self):
        self.ids = set()
        self.urls = set()
        self.failed = []
        self.created_records = []
        self.job_id = "test-job-123"
        self.progress_result = {
            "id": self.job_id,
            "status": "running",
            "requested": 1,
            "counts": {"queued": 1, "running": 0, "done": 0},
            "pages": 0,
            "seconds": 2,
            "dead_letter": [],
        }
        self.dead_items = []

    async def known_ids(self):
        return self.ids

    async def known_urls(self):
        return self.urls

    async def create(self, records):
        self.created_records = records
        return self.job_id, list(range(101, 101 + len(records)))

    async def failed_records(self):
        return self.failed

    async def progress(self, job_id):
        if job_id != self.job_id:
            return None
        return self.progress_result

    async def dead_letter(self, limit=50):
        return self.dead_items[:limit]


class FakeQueue:
    """Fake Redis queue for API tests."""

    def __init__(self):
        self.submitted = []
        self.fail = False

    async def put(self, item_ids):
        if self.fail:
            raise RedisError("Simulated Redis failure")
        self.submitted.extend(item_ids)
        return len(item_ids)

    async def close(self):
        pass


@pytest.fixture
def ingest_state():
    record = {
        "url": "https://example.com/guide.pdf",
        "sha256": "a" * 64,
        "status": "downloaded",
        "source": "ICMR",
        "path": "data/guide.pdf",
        "title": "Example guideline",
    }

    return SimpleNamespace(
        repo=FakeIngestRepo(),
        queue=FakeQueue(),
        manifest=[record],
    )


@pytest.fixture
def ingest_client(client, ingest_state):
    client.app.dependency_overrides[get_ingest_repo] = lambda: ingest_state.repo
    client.app.dependency_overrides[get_queue] = lambda: ingest_state.queue
    client.app.dependency_overrides[get_manifest] = lambda: ingest_state.manifest

    yield client

    client.app.dependency_overrides.pop(get_ingest_repo, None)
    client.app.dependency_overrides.pop(get_queue, None)
    client.app.dependency_overrides.pop(get_manifest, None)
