"""list_since() must only return jobs/audit entries at or after the cutoff, filtered by Firestore
(or, in tests, the in-memory store) instead of pulling the whole collection first."""
from datetime import datetime, timedelta, timezone

from app.models.database import ProvisioningJobDocument
from app.models.reseller_models import AuditLogDocument
from app.repositories.audit_repository import AuditRepository
from app.repositories.firestore_client import InMemoryStore
from app.repositories.job_repository import JobRepository


def _job(job_id: str, created_at: datetime) -> ProvisioningJobDocument:
    return ProvisioningJobDocument(
        job_id=job_id, reseller_id="RSL-TEST", company_name="Acme", primary_domain=f"{job_id.lower()}.com",
        plan="FLEXIBLE", status="COMPLETED", created_at=created_at, updated_at=created_at,
    )


class TestJobListSince:
    def test_excludes_jobs_before_cutoff(self):
        store = InMemoryStore()
        repo = JobRepository(store)
        now = datetime.now(timezone.utc)
        repo.create_job(_job("JOB-OLD", now - timedelta(days=10)))
        repo.create_job(_job("JOB-NEW", now - timedelta(days=1)))

        result = repo.list_since(now - timedelta(days=5))

        assert {j.job_id for j in result} == {"JOB-NEW"}

    def test_cutoff_exactly_on_a_job_includes_it(self):
        store = InMemoryStore()
        repo = JobRepository(store)
        moment = datetime.now(timezone.utc) - timedelta(days=3)
        repo.create_job(_job("JOB-EXACT", moment))

        result = repo.list_since(moment)

        assert {j.job_id for j in result} == {"JOB-EXACT"}


class TestAuditListSince:
    def test_excludes_entries_before_cutoff(self):
        store = InMemoryStore()
        repo = AuditRepository(store)
        now = datetime.now(timezone.utc)
        repo.create(AuditLogDocument(log_id="LOG-OLD", reseller_id="RSL-TEST", action="AUTH_LOGIN",
                                     timestamp=now - timedelta(days=10)))
        repo.create(AuditLogDocument(log_id="LOG-NEW", reseller_id="RSL-TEST", action="AUTH_LOGIN",
                                     timestamp=now - timedelta(days=1)))

        result = repo.list_since(now - timedelta(days=5))

        assert {e.log_id for e in result} == {"LOG-NEW"}
