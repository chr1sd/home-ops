"""Did an app get worse after its update? Wakes Hermes only if so.

Hermes runs this every 10 minutes, before any model. It remembers each app's images and
chart version. Once a new version has been running for 15 minutes, it compares the last 10
minutes with the hour before the update: error lines, restarts, Flux and pod readiness.
Restarts during the rollout itself don't count. The first run only records. A last line of
{"wakeAgent": false} ends the run silently.

Left to the alerts: updates that Flux rolls back or that never finish rolling out
(FluxResourceNotReady, KubePodNotReady), and any app an alert has named since its update.

Only names, versions and counts are printed, never log text. Every "@" is replaced because
Hermes expands @url:/@file: references before the model runs.

The schedule lives on Hermes' volume, not in git. To recreate the job, use these settings:
  name after-merge, schedule "every 10m", script after-merge.py, skill after-merge,
  model qwen3.8-27b, enabled_toolsets ["triage"] (read-only), deliver to the Discord home
  channel, prompt "Check the apps in the script output."
`hermes cron create` cannot set enabled_toolsets; the dashboard can.
"""

import copy
import datetime
import json
import os
import pathlib
import sys
import time
import urllib.parse
import urllib.request

PROMETHEUS = os.environ.get(
    "PROMETHEUS_URL", "http://kube-prometheus-stack-prometheus.observability.svc.cluster.local:9090")
VICTORIA_LOGS = os.environ.get(
    "VICTORIA_LOGS_URL", "http://victoria-logs-server.observability.svc.cluster.local:9428")
STATE = pathlib.Path("/opt/data/after-merge/state.json")
JOBS = pathlib.Path("/opt/data/cron/jobs.json")
MARKER = pathlib.Path("/tmp/after-merge-cannot-save")

MINUTE = 60
DAY = 24 * 60 * MINUTE
SETTLE = 15 * MINUTE  # a new version runs this long before it is judged
GIVE_UP = 30 * MINUTE  # an app that is not ready gets until here
BEFORE = 60 * MINUTE
AFTER = 10 * MINUTE
# Replayed over 189 updates (2026-12-13 to 12-27). At 20 lines, two Grafana restarts were
# reported: it logs "exited without error" 11 times per shutdown.
MIN_ERROR_LINES = 30
ERROR_RATIO = 3
MIN_RESTARTS = 2
MAX_APPS = 10
MAX_REPEATS = 3  # of a report that never reached Discord
FAILURES_BEFORE_NOTICE = 6

# Long-running apps only. Backup, runner and upgrade pods come and go all day.
OWNER = ('namespace_workload_pod:kube_pod_owner:relabel'
         '{workload_type=~"deployment|statefulset|daemonset|staticpod|Cluster|CephCluster"}')
WORKLOAD = f"* on (namespace, pod) group_left (workload) max by (namespace, pod, workload) ({OWNER})"
LIVE = 'and on (namespace, pod) (kube_pod_status_phase{phase=~"Running|Pending"} == 1)'

IMAGES = f"count by (namespace, workload, container, image_spec) (kube_pod_container_info {WORKLOAD} {LIVE})"
CHARTS = 'flux_resource_info{kind="HelmRelease"}'
READY = f'min by (namespace, workload) (kube_pod_status_ready{{condition="true"}} {WORKLOAD} {LIVE})'
# Every logging pod gets a row, so no rows means the log store is broken, not that all is well.
ERRORS = (r'| stats by (kubernetes.pod_namespace, kubernetes.pod_name)'
          r' count() if (~"(?i)\\b(error|fatal|panic)\\b" or level:~"(?i)^(err|error|fatal|panic|critical)$") n')


def restarts_query(seconds):
    # The inner max drops the copies seen while two kube-state-metrics pods overlap.
    per_pod = "sum by (namespace, pod) (max by (namespace, pod, container) (kube_pod_container_status_restarts_total{}))"
    total = per_pod.format("")
    earlier = f"({per_pod.format(f' offset {seconds}s')} or {total} * 0)"
    return f"max by (namespace, workload) (({total} - {earlier}) {WORKLOAD})"


def fetch(service, url, params):
    try:
        with urllib.request.urlopen(f"{url}?{urllib.parse.urlencode(params)}", timeout=15) as reply:
            return reply.read().decode()
    except OSError as error:
        raise RuntimeError(f"{service} did not answer ({type(error).__name__} {getattr(error, 'code', '')})") from error


def query_prometheus(query, at):
    result = json.loads(fetch("Prometheus", f"{PROMETHEUS}/api/v1/query", {"query": query, "time": at}))
    return [(row["metric"], float(row["value"][1])) for row in result["data"]["result"]]


def query_logs(start, end):
    """Error lines per (namespace, pod) between two times."""
    stamp = lambda t: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))
    body = fetch("VictoriaLogs", f"{VICTORIA_LOGS}/select/logsql/query",
                 {"query": f"_time:[{stamp(start)}, {stamp(end)}) {ERRORS}"})
    rows = [json.loads(line) for line in body.splitlines()]
    return {(r["kubernetes.pod_namespace"], r["kubernetes.pod_name"]): int(r["n"]) for r in rows}


def by_app(rows):
    return {f"{labels['namespace']}/{labels['workload']}": value for labels, value in rows}


def current_versions(prom, at):
    images = prom(IMAGES, at)
    charts = {f"{r['exported_namespace']}/{r['name']}": r.get("revision", "") for r, _ in prom(CHARTS, at)}
    if not images or not charts:
        raise RuntimeError("Prometheus has no app or HelmRelease metrics")
    versions = {}
    for labels, _ in images:
        app = f"{labels['namespace']}/{labels['workload']}"
        versions.setdefault(app, set()).add(f"{labels['container']}={labels['image_spec']}")
    for app in versions.keys() & charts.keys():
        versions[app].add(f"chart:{charts[app]}")
    return {app: sorted(found) for app, found in versions.items()}


def rolling_out(versions):
    containers = [v.split("=")[0] for v in versions if not v.startswith("chart:")]
    return len(containers) != len(set(containers))


def plan(state, versions, now):
    """New state, and the apps whose update is ready to be judged."""
    apps = copy.deepcopy(state.get("apps", {}))
    due = []
    for key, found in versions.items():
        app = apps.setdefault(key, {"versions": found, "seen": now})
        if found != app["versions"]:
            pending = app.setdefault("pending", {"old": app["versions"], "old_seen": app["seen"]})
            pending["since"] = now
            app["versions"] = found
            if found == pending["old"]:
                del app["pending"]
        app["seen"] = now
        if "pending" in app and not rolling_out(found) and now - app["pending"]["since"] >= SETTLE:
            due.append(key)
    # An app that stops before it starts again is missing for a while, so keep it for a day.
    apps = {key: app for key, app in apps.items() if now - app["seen"] < DAY}
    return {**state, "apps": apps}, due


class Cluster:
    """State of every app at a point in time. Each window is fetched once and shared."""

    def __init__(self, prom, logs):
        self.prom, self.logs, self.cache = prom, logs, {}

    def cached(self, *key, load):
        if key not in self.cache:
            self.cache[key] = load()
        return self.cache[key]

    def errors(self, end, window):
        """Error lines per app, or None if there are no logs at all for that time."""
        def load():
            lines = self.logs(end - window, end)
            if not lines:
                return None
            totals = {}
            for pod, app in self.owners(end, window).items():
                totals[app] = totals.get(app, 0) + lines.get(pod, 0)
            return totals
        return self.cached("errors", end, window, load=load)

    def owners(self, end, window):
        """App of every (namespace, pod) that existed in the window."""
        return self.cached("owners", end, window, load=lambda: {
            (r["namespace"], r["pod"]): f"{r['namespace']}/{r['workload']}"
            for r, _ in self.prom(f"last_over_time({OWNER}[{int(window)}s])", end)})

    def flux_ready(self, query, end):
        ready = {}
        for labels, _ in self.prom(query, end):
            app = f"{labels['exported_namespace']}/{labels['name']}"
            ready[app] = ready.get(app, False) or labels.get("ready") == "True"
        return ready

    def measure(self, app, end, window, restarts_since, history=False):
        """With history, ready means ready at some point in the window, not at its last second."""
        ready_query = f"max_over_time(({READY})[{int(window)}s:5m])" if history else READY
        flux_query = f"last_over_time({CHARTS}[{int(window)}s])" if history else CHARTS
        errors = self.errors(end, window)
        seconds = max(int(end - restarts_since), MINUTE)
        restarts = self.cached("restarts", end, seconds, load=lambda: by_app(self.prom(restarts_query(seconds), end)))
        ready = self.cached("ready", end, history, load=lambda: by_app(self.prom(ready_query, end)))
        flux = self.cached("flux", end, history, load=lambda: self.flux_ready(flux_query, end))
        return {
            "errors_per_min": None if errors is None else errors.get(app, 0) / (window / MINUTE),
            "restarts": round(restarts.get(app, 0)),
            "flux_ready": flux.get(app, True),
            "pods_ready": ready.get(app, 1) == 1,
        }

    def new_alerts(self, now, since):
        """Alerts that weren't firing in the hour before the update. Those that were, often
        silenced ones, say nothing about it, even if a restart made them fire again."""
        def load():
            firing = 'ALERTS{alertstate="firing", severity=~"warning|critical"}'
            # these change when the exporter moves, not when the alert does
            ignore = {"__name__", "instance", "uid", "container_id"}
            same = lambda labels: frozenset((k, v) for k, v in labels.items() if k not in ignore)
            old = {same(labels) for labels, _ in self.prom(f"last_over_time({firing}[{BEFORE}s])", since)}
            recent = self.prom(f"last_over_time({firing}[{int(now - since)}s])", now)
            return [labels for labels, _ in recent if same(labels) not in old]
        return self.cached("alerts", now, since, load=load)

    def has_alert(self, app, now, since):
        """A new alert that names the app: triage already has it."""
        namespace, workload = app.split("/")
        owners = self.owners(now, now - since)
        exporter = {"namespace", "pod", "container", "job", "service", "instance"}
        return any(
            labels.get("namespace") == namespace
            and (owners.get((namespace, labels.get("pod"))) == app
                 or workload in [v for k, v in labels.items() if k not in exporter])
            for labels in self.new_alerts(now, since))


def verdict(before, after):
    """Reasons the app got worse. Empty when it is fine."""
    reasons = []
    old, new = before["errors_per_min"], after["errors_per_min"]
    if None not in (old, new) and new * AFTER / MINUTE >= MIN_ERROR_LINES and new >= old * ERROR_RATIO:
        reasons.append(f"error lines per minute went from {old:.1f} to {new:.1f}")
    if after["restarts"] >= MIN_RESTARTS and after["restarts"] > before["restarts"]:
        reasons.append(f"a pod restarted {after['restarts']} times after the update settled")
    if before["flux_ready"] and not after["flux_ready"]:
        reasons.append("Flux says its HelmRelease is not ready")
    if before["pods_ready"] and not after["pods_ready"]:
        reasons.append("a pod is not ready")
    return reasons


def check(state, prom, logs, now):
    state, due = plan(state, current_versions(prom, now), now)
    cluster, findings = Cluster(prom, logs), []
    for key in due:
        app = state["apps"][key]
        pending = app["pending"]
        seen = pending["old_seen"]
        before = cluster.measure(key, seen, BEFORE, seen - BEFORE, history=True)
        after = cluster.measure(key, now, AFTER, pending["since"])
        if after["errors_per_min"] is None:
            raise RuntimeError("VictoriaLogs has no recent logs")
        waiting = not (after["flux_ready"] and after["pods_ready"])
        if waiting and now - pending["since"] < GIVE_UP:
            continue
        del app["pending"]
        reasons = verdict(before, after)
        if reasons and not cluster.has_alert(key, now, seen):
            findings.append({"app": key, "old": pending["old"], "new": app["versions"], "seen": seen, "reasons": reasons})
    return state, findings


def render(findings):
    def short(versions):
        # name and tag, plus enough of the digest to tell two apart
        parts = [v.partition("@sha256:") for v in versions]
        return ", ".join(name + (f" ({digest[:8]})" if digest else "") for name, _, digest in parts) or "none"

    lines = [f"Apps that got worse after an update: {len(findings)}"]
    for f in findings[:MAX_APPS]:
        old, new = set(f["old"]), set(f["new"])
        lines += [
            f"- {f['app']}",
            f"  old version: {short(sorted(old - new))}",
            f"  new version: {short(sorted(new - old))}",
            f"  old version last seen: {time.strftime('%Y-%m-%d %H:%M UTC', time.gmtime(f['seen']))}",
            f"  worse: {'; '.join(f['reasons'])}",
        ]
    if len(findings) > MAX_APPS:
        lines.append(f"and {len(findings) - MAX_APPS} more")
    return "\n".join(lines).replace("@", "(at)")


def load_state(path):
    try:
        state = json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
    return state if isinstance(state, dict) and isinstance(state.get("apps"), dict) else {}


def save_state(path, state):
    path.parent.mkdir(parents=True, exist_ok=True)
    draft = path.with_suffix(".tmp")
    draft.write_text(json.dumps(state))
    draft.replace(path)


def delivered(jobs, printed):
    """Did the run that printed the last report finish and reach Discord? Hermes keeps score."""
    try:
        job = next(j for j in json.loads(jobs.read_text())["jobs"]
                   if str(j.get("script")).endswith("after-merge.py"))
        finished = datetime.datetime.fromisoformat(job["last_run_at"]).timestamp() if job["last_run_at"] else 0
        return job["last_status"] == "ok" and finished >= printed
    except (OSError, ValueError, KeyError, TypeError, StopIteration):
        return True  # cannot tell, so don't risk repeating it


def new_notice(marker, now):
    """True once a day. Kept outside the volume, which is what failed."""
    try:
        if now - float(marker.read_text()) < DAY:
            return False
    except (OSError, ValueError):
        pass
    try:
        marker.write_text(str(now))
    except OSError:
        return False
    return True


def main(prom=query_prometheus, logs=query_logs, now=None, path=STATE, jobs=JOBS, marker=MARKER):
    now = time.time() if now is None else now
    state = load_state(path)
    findings, notice = [], None
    report = state.get("report")
    if report and not report.get("lost"):
        if delivered(jobs, report["printed"]):
            del state["report"]
        else:
            report["lost"] = True
    try:
        state, findings = check(state, prom, logs, now)
        state["failures"] = 0
        report, repeats = state.pop("report", None), 0
        if report and report["repeats"] < MAX_REPEATS:
            repeats = report["repeats"] + 1
            findings = report["findings"] + findings
        if findings:
            state["report"] = {"printed": now, "repeats": repeats, "findings": findings}
    except Exception as error:
        # A short outage is not news. After an hour, say so once a day.
        state = {"apps": {}, **state, "failures": state.get("failures", 0) + 1}
        if state["failures"] >= FAILURES_BEFORE_NOTICE and now - state.get("notified", 0) >= DAY:
            state["notified"] = now
            notice = f"The after-merge check has failed {state['failures']} times in a row: {error if isinstance(error, RuntimeError) else type(error).__name__}"
    try:
        save_state(path, state)
    except OSError as error:
        # Unsaved findings would be posted again on every run.
        findings, notice = [], None
        if new_notice(marker, now):
            notice = f"The after-merge check cannot save its state file, so it checks nothing: {type(error).__name__}"
    if notice:
        print(notice, file=sys.stderr)
        return 1
    print(render(findings) if findings else json.dumps({"wakeAgent": False}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
