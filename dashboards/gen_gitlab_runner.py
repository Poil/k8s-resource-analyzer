#!/usr/bin/env python3
"""Generate gitlab-runner-pipeline-dashboard.json: GitLab Runner (Kubernetes executor) capacity, waits and cost.

Standard library only. Run it again after changing the defaults:

    python3 dashboards/gen_gitlab_runner.py --cluster my-cluster --nodepool ci --disk-mibps 250 --disk-iops 3000

Every panel reads the `$datasource`, `$cluster`, `$nodepool`, `$runner` and `$project` variables; the options only
set their default values, the namespace of the job pods and the disk lines.
"""
import argparse
import json
import os

ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
ap.add_argument("--cluster", default="", help="default value of the cluster variable")
ap.add_argument("--nodepool", default="", help="default Karpenter NodePool of the CI job pods")
ap.add_argument("--namespace", default="gitlab-runner", help="namespace of the CI job pods")
ap.add_argument("--disk-device", default="nvme[0-9]+n1",
                help="node-exporter device regex of the nodes' data disk (EC2 Nitro NVMe by default)")
ap.add_argument("--disk-mibps", type=float, default=0, help="disk throughput limit drawn on the I/O panel, MiB/s")
ap.add_argument("--disk-iops", type=float, default=0, help="disk IOPS limit drawn on the I/O panel")
ap.add_argument("--uid", default="k8sra-gitlab-runner-pipeline", help="dashboard uid")
ap.add_argument("-o", "--output", default=os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                                          "gitlab-runner-pipeline-dashboard.json"))
args = ap.parse_args()

DS = {"type": "prometheus", "uid": "${datasource}"}

C = 'cluster="$cluster"'
# Job pods only (runner-<token>-project-<id>-concurrent-<n>-<suffix>), not the runner managers themselves.
# Keep job="kube-state-metrics" and max by (): another exporter re-exporting kube_* (OpenCost does) never counts
# a pod twice.
NS = f'{C}, job="kube-state-metrics", namespace="{args.namespace}", pod=~"runner-.*"'
# Total CPU request of a job pod (build + helper + services), one series per pod.
REQ = f'sum by (pod) (max by (pod, container) (kube_pod_container_resource_requests{{{NS}, resource="cpu"}}))'
PEND = f'(max by (pod) (kube_pod_status_phase{{{NS}, phase="Pending"}}) == 1)'

# Per-minute series recorded by rules/gitlab-runner-rules.yaml, per project
# (label_gitlab_project = runner pod label gitlab/project) and job name. One sample a minute, so
# sum_over_time(count{phase="Pending"}[R]) is minutes Pending and sum_over_time(cpu{phase="Running"}[R]) / 60
# is CPU-hours: the range panels read a few series instead of joining every pod of the range.
SEL = f'{C}, label_gitlab_project=~"$project"'
PODS = "gitlab_runner_job_pod:count"
CPU = "gitlab_runner_job_pod:cpu_requests:sum"
CPU_MAX = "gitlab_runner_job_pod:cpu_requests:max"
# Pods Pending 14 min or more: the runner fails them at 15 (poll_timeout = 900).
TIMEOUT = "gitlab_runner_job_pod:pending_over_poll_timeout"
# One sample per job pod, in the minute after it got scheduled: seconds it waited for a node. Gives the job
# count, count(count_over_time(...)), and jobs by wait, count(max_over_time(...) > 300).
WAIT = "gitlab_runner_job_pod:schedule_wait_seconds"
PJ = "label_gitlab_project, label_gitlab_job_name"


# Karpenter NodePool the job pods land on.
POOL = f'max by (node) (kube_node_labels{{{C}, label_karpenter_sh_nodepool="$nodepool"}})'
ALLOC = f'(max by (node) (kube_node_status_allocatable{{{C}, resource="cpu"}}) * on (node) {POOL})'
# Allocatable minus every request on the node (DaemonSets included): the biggest pod that still fits there.
FREE = (f'({ALLOC} - on (node) sum by (node) '
        f'(max by (node, pod, container) (kube_pod_container_resource_requests{{{C}, resource="cpu"}})))')
USAGE = f'max(karpenter_nodepools_usage{{{C}, nodepool="$nodepool", resource_type="cpu"}})'
LIMIT = f'max(karpenter_nodepools_limit{{{C}, nodepool="$nodepool", resource_type="cpu"}})'
# Runner managers, by their scrape job.
RUNNER = f'{C}, job=~"$runner"'
# OpenCost price of each node of the pool, in $ per hour (spot price for spot nodes).
COST = (f"sum(max by (node) (node_total_hourly_cost{{{C}}}) * on (node) {POOL})")

panels = []
_id = [0]


def nid():
    _id[0] += 1
    return _id[0]


def target(expr, legend="", ref="A", instant=False, fmt="time_series"):
    return {"datasource": DS, "expr": expr, "legendFormat": legend, "refId": ref,
            "range": not instant, "instant": instant, "format": fmt,
            # increase(x[$__interval]) needs 2+ samples per window; runners are scraped every 30s.
            **({"interval": "2m"} if "[$__interval]" in expr else {})}


def add(panel, x, y, w, h):
    panel.update({"id": nid(), "datasource": DS, "gridPos": {"h": h, "w": w, "x": x, "y": y}})
    panels.append(panel)


def row(title, y):
    panels.append({"type": "row", "title": title, "id": nid(), "collapsed": False,
                   "gridPos": {"h": 1, "w": 24, "x": 0, "y": y}, "panels": []})


def stat(title, expr, description, steps=None, unit="none", decimals=0):
    return {"type": "stat", "title": title, "description": description,
            "targets": [target(expr, instant=True)],
            "fieldConfig": {"defaults": {"thresholds": {"mode": "absolute",
                                                        "steps": steps or [{"color": "green", "value": None}]},
                                         "color": {"mode": "thresholds"}, "unit": unit, "decimals": decimals},
                            "overrides": []},
            "options": {"reduceOptions": {"calcs": ["lastNotNull"], "fields": "", "values": False},
                        "colorMode": "background", "graphMode": "area", "textMode": "value",
                        "justifyMode": "center", "orientation": "auto"}}


def timeseries(title, description, targets, stack=False, bars=False, unit="none", decimals=None, overrides=None,
               legend_calcs=("max",)):
    custom = {"drawStyle": "bars" if bars else "line", "fillOpacity": 70 if bars else (40 if stack else 10),
              "lineWidth": 1 if stack or bars else 2, "showPoints": "never",
              "stacking": {"mode": "normal" if stack else "none"}}
    defaults = {"custom": custom, "color": {"mode": "palette-classic"}, "min": 0, "unit": unit}
    if decimals is not None:
        defaults["decimals"] = decimals
    return {"type": "timeseries", "title": title, "description": description, "targets": targets,
            "fieldConfig": {"defaults": defaults, "overrides": overrides or []},
            "options": {"legend": {"displayMode": "table", "placement": "right", "calcs": list(legend_calcs),
                                   "sortBy": legend_calcs[0].capitalize() if legend_calcs else None,
                                   "sortDesc": True},
                        "tooltip": {"mode": "multi", "sort": "desc"}}}


def fixed(name, color, dashed=False):
    props = [{"id": "color", "value": {"mode": "fixed", "fixedColor": color}}]
    if dashed:
        props += [{"id": "custom.lineStyle", "value": {"fill": "dash", "dash": [10, 6]}},
                  {"id": "custom.fillOpacity", "value": 0}]
    return {"matcher": {"id": "byName", "options": name}, "properties": props}


def cells(name, steps, decimals=0):
    return {"matcher": {"id": "byName", "options": name},
            "properties": [{"id": "custom.cellOptions", "value": {"type": "color-background"}},
                           {"id": "thresholds", "value": {"mode": "absolute", "steps": steps}},
                           {"id": "decimals", "value": decimals}]}


RED_FROM_1 = [{"color": "transparent", "value": None}, {"color": "red", "value": 1}]
BIG_CPU = [{"color": "transparent", "value": None}, {"color": "orange", "value": 2}]


def table(title, description, by, queries, names, sort, overrides):
    """One instant query per column over $__range, merged on the `by` labels."""
    refs = [chr(ord("A") + i) for i in range(len(queries))]
    rename = {f"Value #{r}": n for r, n in zip(refs, names)}
    rename.update({"label_gitlab_project": "Project", "label_gitlab_job_name": "Job"})
    return {"type": "table", "title": title, "description": description,
            "targets": [target(q, ref=r, instant=True, fmt="table") for q, r in zip(queries, refs)],
            "transformations": [
                {"id": "merge", "options": {}},
                {"id": "organize", "options": {
                    "excludeByName": {"Time": True},
                    "indexByName": {**{b: i for i, b in enumerate(by)},
                                    **{f"Value #{r}": len(by) + i for i, r in enumerate(refs)}},
                    "renameByName": rename}},
                {"id": "sortBy", "options": {"sort": [{"field": sort, "desc": True}]}}],
            "fieldConfig": {"defaults": {"custom": {"filterable": True}, "decimals": 0},
                            "overrides": overrides},
            "options": {"showHeader": True, "cellHeight": "sm"}}


# ---------------------------------------------------------------- capacity now
row("Capacity now ($nodepool)", 0)
add(stat("Pool CPU used", f"100 * {USAGE} / {LIMIT}",
         "vCPU Karpenter counts in the NodePool (whole instances, DaemonSets included) against its limit. At the "
         "limit, Karpenter launches nothing more and new job pods stay Pending until a node has room.",
         [{"color": "green", "value": None}, {"color": "orange", "value": 90}, {"color": "red", "value": 98}],
         unit="percent"), 0, 1, 4, 4)
add(stat("Job pods pending", f"count({PEND}) or vector(0)",
         "Job pods waiting for a node (includes the normal ~1 min of node boot and image pull).",
         [{"color": "green", "value": None}, {"color": "orange", "value": 5}, {"color": "red", "value": 15}]),
    4, 1, 5, 4)
add(stat("CPU wanted by pending jobs", f"sum({REQ} * on (pod) {PEND}) or vector(0)",
         "Sum of the CPU requests of the Pending job pods.", decimals=1), 9, 1, 5, 4)
add(stat("Largest free slot", f"max({FREE})",
         "The biggest CPU request that still fits on an existing node of the pool (DaemonSets counted). A job "
         "asking more waits for a new node, which the NodePool limit can forbid.",
         [{"color": "red", "value": None}, {"color": "orange", "value": 2}, {"color": "green", "value": 4.6}],
         decimals=1), 14, 1, 5, 4)
add(stat("Nodes", f"count({ALLOC})", "Nodes in the pool."), 19, 1, 5, 4)

# ---------------------------------------------------------------- capacity over time
row("Capacity over time", 5)
add(timeseries(
    "Pool usage vs limit, and CPU wanted by pending jobs",
    "When the blue line sits on the limit and orange shows up, jobs wait for capacity, not for the runner.",
    [target(USAGE, "Pool usage (vCPU)", "A"), target(LIMIT, "Limit", "B"),
     target(f"sum({REQ} * on (pod) {PEND}) or vector(0)", "CPU wanted by pending jobs", "C")],
    unit="none", decimals=1,
    overrides=[fixed("Pool usage (vCPU)", "blue"), fixed("Limit", "text", dashed=True),
               fixed("CPU wanted by pending jobs", "orange")]), 0, 6, 24, 9)
add(timeseries(
    "Free CPU in the pool",
    "Total CPU left on the nodes vs the largest block on one node. A big total with a small largest slot means "
    "the free CPU is scattered over many small nodes (fragmentation).",
    [target(f"sum({FREE})", "Free CPU, all nodes", "A"), target(f"max({FREE})", "Largest free slot", "B")],
    decimals=1, overrides=[fixed("Free CPU, all nodes", "green"), fixed("Largest free slot", "purple")]),
    0, 15, 12, 8)
add(timeseries(
    "Nodes by size",
    "Nodes in the pool by allocatable CPU. Many 2 vCPU nodes = small free slots and more DaemonSet overhead.",
    [target(f"count({ALLOC} <= 2.5) or vector(0)", "2 vCPU", "A"),
     target(f"count({ALLOC} > 2.5 <= 4.5) or vector(0)", "4 vCPU", "B"),
     target(f"count({ALLOC} > 4.5 <= 8.5) or vector(0)", "8 vCPU", "C"),
     target(f"count({ALLOC} > 8.5) or vector(0)", "16+ vCPU", "D")],
    stack=True, decimals=0, legend_calcs=("mean", "max")), 12, 15, 12, 8)

# ---------------------------------------------------------------- waits and failures
row("Waits and failures", 23)
add(timeseries(
    "Pending job pods by CPU request",
    "Small jobs barely wait; jobs asking 2 CPU or more wait for a node big enough.",
    [target(f"count(({REQ} * on (pod) {PEND}) <= 0.5) or vector(0)", "≤ 0.5 CPU", "A"),
     target(f"count(({REQ} * on (pod) {PEND}) > 0.5 <= 1) or vector(0)", "0.5–1 CPU", "B"),
     target(f"count(({REQ} * on (pod) {PEND}) > 1 < 2) or vector(0)", "1–2 CPU", "C"),
     target(f"count(({REQ} * on (pod) {PEND}) >= 2) or vector(0)", "≥ 2 CPU", "D")],
    stack=True, decimals=0, legend_calcs=("max", "mean"),
    overrides=[fixed("≥ 2 CPU", "red")]), 0, 24, 12, 8)
add(timeseries(
    "Failed jobs by reason",
    "gitlab_runner_failed_jobs_total. A job pod that never starts within poll_timeout is a runner_system_failure; "
    "script_failure and job_canceled are the jobs themselves.",
    [target(f"sum by (failure_reason) (increase(gitlab_runner_failed_jobs_total{{{RUNNER}}}[$__interval])) > 0",
            "{{failure_reason}}")],
    stack=True, bars=True, decimals=0, legend_calcs=("sum",),
    overrides=[fixed("runner_system_failure", "red")]), 12, 24, 12, 8)
add({"type": "bargauge", "title": "Jobs by wait for a node",
     "description": "Job pods over the selected range, by the time they waited for a node (scheduled - created, image "
                    "pull excluded). Timeouts never got one: the runner failed them at 15 min.",
     "targets": [target(f"count(max_over_time({WAIT}{{{SEL}}}[$__range]) <= 60) or vector(0)", "< 1 min", "A", True),
                 target(f"count(max_over_time({WAIT}{{{SEL}}}[$__range]) > 60 <= 300) or vector(0)", "1–5 min", "B",
                        True),
                 target(f"count(max_over_time({WAIT}{{{SEL}}}[$__range]) > 300) or vector(0)", "5–14 min", "C", True),
                 target(f"count(max_over_time({TIMEOUT}{{{SEL}}}[$__range])) or vector(0)", "Timeout (15 min)", "D",
                        True)],
     "fieldConfig": {"defaults": {"decimals": 0, "min": 0, "color": {"mode": "fixed", "fixedColor": "blue"}},
                     "overrides": [fixed("5–14 min", "orange"), fixed("Timeout (15 min)", "red")]},
     "options": {"orientation": "horizontal", "displayMode": "basic", "showUnfilled": True, "valueMode": "text",
                 "reduceOptions": {"calcs": ["lastNotNull"], "fields": "", "values": False}}}, 0, 32, 6, 10)

BIG = f"(max by ({PJ}) (max_over_time({CPU_MAX}{{{SEL}}}[$__range])) >= 2)"
add(table(
    "Jobs asking 2 CPU or more",
    "Over the selected range, per project and job name. Wait = minutes Pending, summed over runs. Timeouts = pods "
    "Pending 14 min or more, which the runner fails at 15 (poll_timeout = 900). With the DaemonSets added, a 4 CPU "
    "request does not fit a 4 vCPU node: 3.5 often does.",
    ["label_gitlab_project", "label_gitlab_job_name"],
    [f"count by ({PJ}) (count_over_time({WAIT}{{{SEL}}}[$__range])) and on ({PJ}) {BIG}",
     BIG,
     f'sum by ({PJ}) (sum_over_time({PODS}{{{SEL}, phase="Pending"}}[$__range])) and on ({PJ}) {BIG}',
     f'sum by ({PJ}) (sum_over_time({CPU}{{{SEL}, phase="Running"}}[$__range])) / 60 and on ({PJ}) {BIG}',
     f"count by ({PJ}) (max_over_time({TIMEOUT}{{{SEL}}}[$__range]))"],
    ["Runs", "CPU request", "Wait (min)", "CPU-h", "Timeouts"], "Wait (min)",
    [cells("Timeouts", RED_FROM_1),
     {"matcher": {"id": "byName", "options": "CPU request"}, "properties": [{"id": "decimals", "value": 1}]},
     {"matcher": {"id": "byName", "options": "CPU-h"}, "properties": [{"id": "decimals", "value": 1}]}]),
    6, 32, 18, 10)

# ---------------------------------------------------------------- who reserves the CPU
row("Who reserves the CPU", 42)
add(timeseries(
    "CPU requested by running jobs, per project",
    "What the scheduler reserves for running job pods (requests, not real usage), per GitLab project.",
    [target(f'sum by (label_gitlab_project) ({CPU}{{{SEL}, phase="Running"}})', "{{label_gitlab_project}}")],
    stack=True, decimals=1, legend_calcs=("max", "mean")), 0, 43, 12, 10)
add(timeseries(
    "CPU wanted by pending jobs, per project",
    "CPU requests of the job pods still Pending: who is waiting for capacity.",
    [target(f'sum by (label_gitlab_project) ({CPU}{{{SEL}, phase="Pending"}})', "{{label_gitlab_project}}")],
    stack=True, bars=True, decimals=1, legend_calcs=("max", "mean")), 12, 43, 12, 10)
add(table(
    "Projects over the range",
    "CPU-h = CPU request × minutes Running / 60 (what the project reserves, not real usage). Largest request = "
    "the biggest job pod request of the project.",
    ["label_gitlab_project"],
    [f"count by (label_gitlab_project) (count_over_time({WAIT}{{{SEL}}}[$__range]))",
     f'sum by (label_gitlab_project) (sum_over_time({CPU}{{{SEL}, phase="Running"}}[$__range])) / 60',
     f"max by (label_gitlab_project) (max_over_time({CPU_MAX}{{{SEL}}}[$__range]))",
     f'sum by (label_gitlab_project) (sum_over_time({PODS}{{{SEL}, phase="Pending"}}[$__range]))',
     f"count by (label_gitlab_project) (max_over_time({WAIT}{{{SEL}}}[$__range]) > 300)",
     f"count by (label_gitlab_project) (max_over_time({TIMEOUT}{{{SEL}}}[$__range]))"],
    ["Jobs", "CPU-h", "Largest request", "Wait (min)", "Waited > 5 min", "Timeouts"], "CPU-h",
    [cells("Timeouts", RED_FROM_1), cells("Largest request", BIG_CPU, decimals=1),
     cells("Waited > 5 min", [{"color": "transparent", "value": None}, {"color": "orange", "value": 1}]),
     {"matcher": {"id": "byName", "options": "CPU-h"},
      "properties": [{"id": "decimals", "value": 1},
                     {"id": "custom.cellOptions", "value": {"type": "gauge", "mode": "basic"}}]}]), 0, 53, 24, 12)

# ---------------------------------------------------------------- runner process
row("Runner managers", 65)
add(timeseries(
    "Running jobs by stage",
    "gitlab_runner_jobs: jobs this runner handles now, by executor stage (prepare = waiting for the pod to start).",
    [target(f'sum by (job, executor_stage) (gitlab_runner_jobs{{{RUNNER}, state="running"}})',
            "{{job}} {{executor_stage}}"),
     target(f"max by (job) (gitlab_runner_concurrent{{{RUNNER}}})", "{{job}} concurrent limit", "B")],
    stack=False, decimals=0, legend_calcs=("max", "mean")), 0, 66, 12, 8)
add(timeseries(
    "Jobs started",
    "Jobs started per interval, per runner.",
    [target(f"sum by (job) (increase(gitlab_runner_jobs_total{{{RUNNER}}}[$__interval]))", "{{job}}")],
    bars=True, stack=True, decimals=0, legend_calcs=("sum",)), 12, 66, 12, 8)
add(timeseries(
    "Time in the GitLab queue before pickup",
    "Average time a job waited in GitLab before this runner took it. High here (not in Pending) means the runner "
    "itself is short of concurrent slots or request concurrency.",
    [target(f"sum by (job) (rate(gitlab_runner_job_queue_duration_seconds_sum{{{RUNNER}}}[$__rate_interval])) / "
            f"sum by (job) (rate(gitlab_runner_job_queue_duration_seconds_count{{{RUNNER}}}[$__rate_interval]))",
            "{{job}}")],
    unit="s", legend_calcs=("mean", "max")), 0, 74, 12, 8)
add(timeseries(
    "Average job duration",
    "Average duration of the jobs that finished in each interval.",
    [target(f"sum by (job) (rate(gitlab_runner_job_duration_seconds_sum{{{RUNNER}}}[$__rate_interval])) / "
            f"sum by (job) (rate(gitlab_runner_job_duration_seconds_count{{{RUNNER}}}[$__rate_interval]))",
            "{{job}}")],
    unit="s", legend_calcs=("mean", "max")), 12, 74, 12, 8)
add(timeseries(
    "Runner errors",
    "Errors logged by the runner managers, by level.",
    [target(f"sum by (job, level) (increase(gitlab_runner_errors_total{{{RUNNER}}}[$__interval])) > 0",
            "{{job}} {{level}}")],
    bars=True, stack=True, decimals=0, legend_calcs=("sum",)), 0, 82, 12, 8)
add(timeseries(
    "GitLab API requests by status",
    "Calls from the runner managers to the GitLab API. A rise of non-200 statuses points at GitLab, not the cluster.",
    [target(f"sum by (endpoint, status) (increase(gitlab_runner_api_request_statuses_total{{{RUNNER}}}[$__interval]))",
            "{{endpoint}} {{status}}")],
    bars=True, stack=True, decimals=0, legend_calcs=("sum",)), 12, 82, 12, 8)

# ---------------------------------------------------------------- disk
# node-exporter disk series carry the node in `nodename` of node_uname_info, kube_node_labels in `node`.
NODE_OF = (f'label_replace(max by (instance, nodename) (node_uname_info{{{C}}}), "node", "$1", "nodename", "(.*)")')
# Busiest data disk of each pool node, per second.
DISK = f'device=~"{args.disk_device}"'
# Build container of the job pods, with its project from the runner pod label.
BUILD = f'{C}, namespace="{args.namespace}", container="build"'


def limit_line(value, name):
    return [target(f"vector({value:g})", name, ref="B")] if value else []


def limit_override(value, name):
    return [fixed(name, "red", dashed=True)] if value else []


PROJ = (f'max by (pod, label_gitlab_project) (kube_pod_labels{{{NS}, label_gitlab_project=~"$project"}})')

row("Disk and I/O ($nodepool)", 90)
add(timeseries(
    "Data disk throughput by node",
    "Read + write of the busiest disk of each node of the pool, in MiB/s. A node flat at the volume's throughput "
    "limit (red line, when set) is disk-bound and its jobs wait on I/O.",
    [target(f"max by (node) (((rate(node_disk_read_bytes_total{{{C}, {DISK}}}[$__rate_interval]) "
            f"+ rate(node_disk_written_bytes_total{{{C}, {DISK}}}[$__rate_interval])) / 1048576) "
            f"* on (instance) group_left(node) {NODE_OF}) * on (node) {POOL}", "{{node}}"),
     *limit_line(args.disk_mibps, "Disk throughput limit")],
    unit="MiBs", decimals=0, overrides=limit_override(args.disk_mibps, "Disk throughput limit")), 0, 91, 12, 8)
add(timeseries(
    "Data disk IOPS by node",
    "Read + write operations per second of the busiest disk of each node of the pool, against the volume's IOPS "
    "limit (red line, when set).",
    [target(f"max by (node) ((rate(node_disk_reads_completed_total{{{C}, {DISK}}}[$__rate_interval]) "
            f"+ rate(node_disk_writes_completed_total{{{C}, {DISK}}}[$__rate_interval])) "
            f"* on (instance) group_left(node) {NODE_OF}) * on (node) {POOL}", "{{node}}"),
     *limit_line(args.disk_iops, "Disk IOPS limit")],
    unit="iops", decimals=0, overrides=limit_override(args.disk_iops, "Disk IOPS limit")), 12, 91, 12, 8)
add(timeseries(
    "Jobs waiting on I/O, by project",
    "Pressure stall of the job build containers on I/O (PSI some): 1 = one job stalled on the disk the whole time. "
    "Compare with the CPU panel on the right: a job slower than usual with I/O far above CPU needs a faster disk "
    "or fewer neighbours, not more CPU.",
    [target(f"sum by (label_gitlab_project) (rate(container_pressure_io_waiting_seconds_total{{{BUILD}}}"
            f"[$__rate_interval]) * on (pod) group_left(label_gitlab_project) {PROJ})",
            "{{label_gitlab_project}}")],
    stack=True, decimals=1, legend_calcs=("mean", "max")), 0, 99, 12, 8)
add(timeseries(
    "Jobs waiting for CPU, by project",
    "Pressure stall of the job build containers on CPU (PSI some, throttling by the CPU limit included): 1 = one "
    "job waiting for CPU the whole time. High here means a CPU limit too low for the job.",
    [target(f"sum by (label_gitlab_project) (rate(container_pressure_cpu_waiting_seconds_total{{{BUILD}}}"
            f"[$__rate_interval]) * on (pod) group_left(label_gitlab_project) {PROJ})",
            "{{label_gitlab_project}}")],
    stack=True, decimals=1, legend_calcs=("mean", "max")), 12, 99, 12, 8)

# ---------------------------------------------------------------- cost
row("Cost ($nodepool)", 107)
add(stat("Cost over the range", f"sum_over_time(({COST})[$__range:5m]) / 12",
         "OpenCost price of the pool's nodes over the selected range, in $.",
         unit="currencyUSD"), 0, 108, 6, 8)
add(timeseries(
    "Cost per day",
    "OpenCost price of the pool's nodes per day (UTC), in $.",
    [{**target(f"sum_over_time(({COST})[1d:5m]) / 12", "Cost per day"), "interval": "1d"}],
    bars=True, unit="currencyUSD", decimals=0, legend_calcs=("mean", "sum")), 6, 108, 12, 8)
add(stat("Cost per vCPU-hour", f"(sum_over_time(({COST})[$__range:5m]) / 12) / "
         f"(sum_over_time({USAGE}[$__range:5m]) / 12)",
         "$ per vCPU counted by Karpenter per hour, over the range: a rise means pricier instances (sizes, on-demand "
         "instead of spot), not more capacity.", unit="currencyUSD", decimals=4), 18, 108, 6, 8)

row("Notes", 116)
add({"type": "text", "title": "About this dashboard",
     "options": {"mode": "markdown", "content": (
         "- Job pods: namespace `gitlab-runner`, pods `runner-*`, from kube-state-metrics; the project and job name "
         "come from the runner's pod labels `gitlab/project` and `gitlab/job-name`.\n"
         "- Pool: the Karpenter NodePool the job pods land on. Its CPU limit counts whole instances, so many "
         "small nodes use the budget without leaving room for a big job.\n"
         "- Timeouts assume the runner's `poll_timeout = 900` (15 min), which fails a pod that never starts.\n"
         "- Per-project panels and tables read the `gitlab_runner_job_pod:*` series recorded every minute by "
         "`rules/gitlab-runner-rules.yaml`; they start empty and fill from the day the rules were deployed.\n"
         "- Capacity rows need Karpenter metrics, the Cost row OpenCost, the Disk row node-exporter and cAdvisor "
         "PSI metrics.\n"
         "- Generated by `dashboards/gen_gitlab_runner.py` "
         "([k8s-resource-analyzer](https://github.com/Poil/k8s-resource-analyzer)).")}}, 0, 117, 24, 6)


def var(name, label, query, multi=False, include_all=False, current=None):
    """Query variable; `current` is only a default, Grafana keeps the last value picked."""
    v = {"type": "query", "name": name, "label": label, "datasource": DS,
         "definition": query, "query": {"qryType": 1, "query": query,
                                        "refId": "PrometheusVariableQueryEditor-VariableQuery"},
         "refresh": 2, "includeAll": include_all, "multi": multi, "sort": 1}
    if include_all:
        v["allValue"] = ".*"
        v["current"] = {"text": "All", "value": "$__all"}
    elif current:  # empty: Grafana picks the first value
        v["current"] = {"text": current, "value": current}
    return v


dashboard = {
    "uid": args.uid,
    "title": "GitLab Runner Pipelines",
    "tags": ["gitlab-runner", "ci", "karpenter", "k8soptimizer"],
    "timezone": "browser",
    "editable": True,
    "graphTooltip": 1,
    "schemaVersion": 42,
    "refresh": "5m",
    "time": {"from": "now-2d", "to": "now"},
    "templating": {"list": [
        {"type": "datasource", "name": "datasource", "label": "Datasource", "query": "prometheus",
         "refresh": 1, "includeAll": False, "current": {}, "options": []},
        var("cluster", "Cluster", "label_values(gitlab_runner_concurrent, cluster)", current=args.cluster),
        var("nodepool", "NodePool", 'label_values(karpenter_nodepools_limit{cluster="$cluster"}, nodepool)',
            current=args.nodepool),
        var("runner", "Runner", 'label_values(gitlab_runner_concurrent{cluster="$cluster"}, job)',
            multi=True, include_all=True),
        var("project", "Project",
            'label_values(gitlab_runner_job_pod:cpu_requests:max{cluster="$cluster"}, label_gitlab_project)',
            multi=True, include_all=True),
    ]},
    "annotations": {"list": []},
    "links": [],
    "panels": panels,
}

out = args.output
with open(out, "w") as f:
    json.dump(dashboard, f, indent=2)
    f.write("\n")
print(out)
