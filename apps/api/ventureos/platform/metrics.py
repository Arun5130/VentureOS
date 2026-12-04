"""Prometheus instruments owned by each running API or worker process."""
from prometheus_client import CollectorRegistry, Counter, Gauge, Histogram

_DURATION_BUCKETS = (0.005, 0.01, 0.025, 0.05, 0.1, 0.2, 0.3, 0.5, 0.6, 1, 2, 5, 10, 15, 30)
BACKLOG_STATES = ("undispatched", "pending", "running", "dead")


class ApiMetrics:
    def __init__(self) -> None:
        self.registry = CollectorRegistry()
        self.requests = Counter(
            "ventureos_http_requests_total", "Completed HTTP requests.",
            ("method", "route", "status"), registry=self.registry,
        )
        self.duration = Histogram(
            "ventureos_http_request_duration_seconds", "HTTP request duration in seconds.",
            ("method", "route"), buckets=_DURATION_BUCKETS, registry=self.registry,
        )

    def observe(self, method: str, route: str, status: int, elapsed: float) -> None:
        self.requests.labels(method, route, str(status)).inc()
        self.duration.labels(method, route).observe(elapsed)


class WorkerMetrics:
    def __init__(self) -> None:
        self.registry = CollectorRegistry()
        self.dispatched = Counter(
            "ventureos_outbox_dispatched_events_total", "Events dispatched to consumer jobs.", registry=self.registry,
        )
        self.jobs = Counter(
            "ventureos_outbox_job_outcomes_total", "Worker job outcomes by consumer.",
            ("consumer", "outcome"), registry=self.registry,
        )
        self.duration = Histogram(
            "ventureos_outbox_job_duration_seconds", "Consumer preparation and finalization time in seconds.",
            ("consumer",), buckets=_DURATION_BUCKETS, registry=self.registry,
        )
        self.backlog = Gauge(
            "ventureos_outbox_backlog", "Shared database queue depth by state.",
            ("state",), registry=self.registry,
        )
        self.snapshot_timestamp = Gauge(
            "ventureos_outbox_snapshot_timestamp_seconds", "Unix time of the last successful backlog sample.",
            registry=self.registry,
        )

    def publish_backlog(self, counts: dict[str, int], observed_at: float) -> None:
        for state in BACKLOG_STATES:
            self.backlog.labels(state).set(counts.get(state, 0))
        self.snapshot_timestamp.set(observed_at)
