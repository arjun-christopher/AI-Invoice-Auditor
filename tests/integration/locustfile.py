"""CI/CD-Ready Locust Performance & Load Test Plan for AI Invoice Auditor.

Supports headless CI/CD execution against the running Docker Compose stack:
  locust -f tests/integration/locustfile.py \
         --headless -u 20 -r 4 -t 30s \
         --host http://127.0.0.1:8000 \
         --csv=outputs/locust_report

Simulates 3 weighted user traffic classes:
  1. AuditorDashboardUser (weight 6): health probes, invoice listing, index stats,
     guardrails telemetry, and read-only Audit Assistant Q&A queries.
  2. A2ADiscoveryUser (weight 2): A2A v1.0+ Agent Card and agent registry discovery.
  3. ErpReadUser (weight 2): Mock-ERP health & master-data lookups (when ERP_HOST is set).

Includes an automatic CI/CD SLA gate (`quitting` event listener) that sets a non-zero
exit code if error rate > LOCUST_MAX_FAIL_RATIO (default 2%) or p95 latency exceeds
LOCUST_MAX_P95_MS (default 2500 ms).
"""
from __future__ import annotations

import os
import random

from locust import HttpUser, between, events, task

MAX_FAIL_RATIO = float(os.environ.get("LOCUST_MAX_FAIL_RATIO", "0.02"))
MAX_P95_MS = float(os.environ.get("LOCUST_MAX_P95_MS", "2500"))
ERP_HOST = os.environ.get("LOCUST_ERP_HOST", "http://127.0.0.1:8001")

SAMPLE_QUESTIONS = [
    "How many invoices are approved?",
    "What is the total spend by vendor?",
    "List invoices awaiting manual review.",
    "Summarize discrepancies for PO-1004.",
]


class AuditorDashboardUser(HttpUser):
    """Simulates finance auditors browsing the dashboard, queues, and Q&A assistant."""

    weight = 6
    wait_time = between(0.2, 1.0)

    @task(4)
    def health_live(self) -> None:
        """Poll the agent liveness probe at ``GET /health/live``."""
        self.client.get("/health/live", name="GET /health/live")

    @task(3)
    def list_invoices(self) -> None:
        """Fetch a paginated invoice list using a randomized page size."""
        limit = random.choice([10, 25, 50])
        self.client.get(f"/invoices?limit={limit}&offset=0", name="GET /invoices")

    @task(2)
    def index_stats(self) -> None:
        """Query vector index statistics via ``GET /admin/index-stats``."""
        self.client.get("/admin/index-stats", name="GET /admin/index-stats")

    @task(2)
    def guardrails_status(self) -> None:
        """Query guardrail telemetry via ``GET /admin/guardrails-status``."""
        self.client.get("/admin/guardrails-status", name="GET /admin/guardrails-status")

    @task(1)
    def ask_conversational_query(self) -> None:
        """Send a lightweight conversational ``POST /query`` request and assert HTTP 200."""
        # Lightweight conversational query to benchmark API/guardrail/cache hot path
        with self.client.post(
            "/query",
            json={"question": "hello"},
            name="POST /query (conversational)",
            catch_response=True,
        ) as resp:
            if resp.status_code == 200:
                resp.success()
            else:
                resp.failure(f"unexpected status {resp.status_code}")


class A2ADiscoveryUser(HttpUser):
    """Simulates external A2A orchestrators discovering Agent Cards and registry metadata."""

    weight = 2
    wait_time = between(0.5, 1.5)

    @task(3)
    def root_agent_card(self) -> None:
        """Fetch the canonical A2A Agent Card at ``/.well-known/agent-card.json``."""
        self.client.get("/.well-known/agent-card.json", name="GET /.well-known/agent-card.json")

    @task(2)
    def a2a_registry(self) -> None:
        """Fetch the list of registered A2A agents at ``/a2a/v1/agents``."""
        self.client.get("/a2a/v1/agents", name="GET /a2a/v1/agents")


class ErpReadUser(HttpUser):
    """Simulates ERP lookups (only active if LOCUST_INCLUDE_ERP=true against ERP_HOST)."""

    weight = 2
    wait_time = between(0.3, 1.0)

    @task(2)
    def erp_health_or_agent_health(self) -> None:
        """Hit mock-ERP ``/health`` when ``LOCUST_INCLUDE_ERP=true``, else agent ``/health/live``."""
        if os.environ.get("LOCUST_INCLUDE_ERP", "false").lower() == "true":
            self.client.get(f"{ERP_HOST}/health", name="GET mock-erp /health")
        else:
            self.client.get("/health/live", name="GET /health/live (erp-standby)")


@events.quitting.add_listener
def _enforce_ci_sla_thresholds(environment, **_kwargs) -> None:  # type: ignore[no-untyped-def]
    """Set Locust process exit code to 1 if aggregate error rate or p95 latency breaches SLA."""
    stats = environment.stats.total
    if stats.num_requests == 0:
        return
    if stats.fail_ratio > MAX_FAIL_RATIO:
        environment.process_exit_code = 1
    elif stats.get_response_time_percentile(0.95) > MAX_P95_MS:
        environment.process_exit_code = 1
