from collections import Counter as Counts
from time import perf_counter
from uuid import UUID, uuid4

from prometheus_client import CollectorRegistry, Counter, Histogram
from prometheus_client.core import GaugeMetricFamily

from shared import connect

REGISTRY = CollectorRegistry()
REQUESTS = Counter("qbt_http_requests_total", "HTTP responses by method, route and status",
                   ["method", "route", "status"], registry=REGISTRY)
REQUEST_SECONDS = Histogram("qbt_http_request_seconds", "Seconds until HTTP response headers", registry=REGISTRY)
METHODS = frozenset({"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "TRACE", "CONNECT"})
STATES = ("queued", "running", "succeeded", "failed", "cancelled")
FAILURE_CLASSES = frozenset({"build_unavailable", "engine_error", "execution_timeout",
                             "publication", "retry_limit", "worker_io"})


class QueueCollector:
    def collect(self):
        with connect(connect_timeout=3) as db:
            rows = db.execute("""
                SELECT state, CASE WHEN state = 'failed' THEN error_class END AS failure_class, COUNT(*) AS count,
                    EXTRACT(EPOCH FROM (statement_timestamp() - MIN(created_at))) AS oldest_seconds,
                    SUM(EXTRACT(EPOCH FROM (finished_at - first_started_at)))
                        FILTER (WHERE finished_at >= first_started_at) AS duration_seconds,
                    COUNT(*) FILTER (WHERE finished_at >= first_started_at) AS duration_count
                FROM qbt_runs GROUP BY state, CASE WHEN state = 'failed' THEN error_class END
            """).fetchall()

        counts, durations, samples, failures = Counts(), Counts(), Counts(), Counts()
        oldest = 0
        for row in rows:
            state = row["state"]
            if state not in STATES:
                continue
            counts[state] += row["count"]
            if state == "queued":
                oldest = max(oldest, float(row["oldest_seconds"]))
            if state == "failed":
                category = row["failure_class"]
                failures[category if category in FAILURE_CLASSES else "other"] += row["count"]
            if row["duration_count"]:
                durations[state] += float(row["duration_seconds"])
                samples[state] += row["duration_count"]
        runs = GaugeMetricFamily("qbt_runs", "Stored runs by state", labels=["state"])
        duration = GaugeMetricFamily("qbt_run_duration_seconds", "Mean elapsed seconds from first start to finish",
                                     labels=["state"])
        failure = GaugeMetricFamily("qbt_run_failures", "Stored failed runs by error class", labels=["error_class"])
        for state in STATES:
            runs.add_metric([state], counts[state])
            if samples[state]:
                duration.add_metric([state], durations[state] / samples[state])
        for category in sorted(FAILURE_CLASSES | {"other"}):
            failure.add_metric([category], failures[category])
        yield runs
        yield GaugeMetricFamily("qbt_queue_oldest_seconds", "Age in seconds of the oldest queued run", value=oldest)
        yield duration
        yield failure


REGISTRY.register(QueueCollector())


def request_id(request):
    supplied = request.headers.getlist("X-Request-ID")
    if len(supplied) == 1 and 1 <= len(supplied[0]) <= 128 and all("!" <= char <= "~" for char in supplied[0]):
        return supplied[0]
    return uuid4().hex


def route_label(request):
    route = getattr(request.scope.get("route"), "path", None)
    if route is not None:
        return route
    return "/ui" if request.url.path.startswith("/ui/") else "unmatched"


def log_http(logger, request, status, start):
    duration = perf_counter() - start
    route = route_label(request)
    method = request.method if request.method in METHODS else "OTHER"
    REQUESTS.labels(method, route, str(status)).inc()
    REQUEST_SECONDS.observe(duration)
    fields = {"request_id": request.state.request_id, "method": method,
              "route": route, "status": status, "duration_seconds": round(duration, 6)}
    project = getattr(request.state, "project_id", None)
    if project is not None:
        fields["project_id"] = str(project)
        run_id = getattr(request.state, "run_id", None)
        if run_id is None and (raw := request.path_params.get("run_id")) is not None:
            try:
                run_id = UUID(str(raw))
            except ValueError:
                pass
        if run_id is not None:
            fields["run_id"] = str(run_id)
    logger.info("request", extra=fields)
