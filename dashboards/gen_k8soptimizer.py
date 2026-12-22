#!/usr/bin/env python3
"""Generate the two k8soptimizer rightsizing dashboards from rules/k8soptimizer-rules.yaml.

- k8soptimizer-dashboard.json: workloads (kube_workload_container_*), by namespace / workload / container;
- k8soptimizer-gitlab-runner-dashboard.json: CI jobs (gitlab_job_container_*), by namespace / project / job name.

Standard library only:

    python3 dashboards/gen_k8soptimizer.py [--uid-workload bdgfnps] [--uid-gitlab bdgfnps-gitlab] [--tag TAG] [-o DIR]

Panels query the `$datasource` variable through the string "${datasource}": the only "${" of the output, so the
JSON can also be fed to a Terraform templatefile() that pins `datasource` to a datasource uid. Every other Grafana
variable is written $name, never ${name}.
"""
import argparse
import json
import os

ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
ap.add_argument("--uid-workload", default="bdgfnps", help="uid of the workload dashboard")
ap.add_argument("--uid-gitlab", default="bdgfnps-gitlab", help="uid of the GitLab job dashboard")
ap.add_argument("--tag", action="append", default=[], help="extra dashboard tag (repeatable)")
ap.add_argument("-o", "--output-dir", default=os.path.dirname(os.path.abspath(__file__)))
args = ap.parse_args()

DS = {"type": "prometheus", "uid": "${datasource}"}

KINDS = {
    "workload": {
        "file": "k8soptimizer-dashboard.json",
        "uid": args.uid_workload,
        "title": "k8soptimizer Resource Dashboard",
        "tags": ["k8soptimizer"],
        "table_title": "Historical CPU & Memory Baseline ($long_period)",
        "sort": "CPU Waste (Cores)",
        "prefix": "kube_workload_container",
        "var_metric": "kube_workload_container_resource_usage_cpu_cores_sum",
        # (label, variable, column)
        "keys": [("workload", "workload", "Workload")],
        # Saved defaults of the filter variables (others: no filter).
        "defaults": {},
    },
    "gitlab": {
        "file": "k8soptimizer-gitlab-runner-dashboard.json",
        "uid": args.uid_gitlab,
        "title": "k8soptimizer GitLab Runner Dashboard",
        "tags": ["gitlab-runner", "k8soptimizer"],
        "table_title": "Historical CPU & Memory Baseline ($long_period) - GitLab Runners",
        "sort": "CPU Waste (Cores)",
        "prefix": "gitlab_job_container",
        "var_metric": "gitlab_job_container_resource_usage_cpu_cores_max",
        "keys": [("label_gitlab_project", "project", "GitLab Project"),
                 ("label_gitlab_job_name", "job_name", "Job Name")],
        # The runner's helper container is in every job, without requests: nothing to size.
        "exclude_container": "helper",
        # Always the runner's namespace.
        "hide": ["namespace"],
        "defaults": {"min_memory_investigation_bytes": "4294967296", "min_mem_req_max_ratio": "1",
                     "max_mem_req_max_ratio": "2"},
    },
}

# Table height (grid units, ~38 px each): fits in a screen, so the rows scroll inside the panel under a fixed header.
TABLE_HEIGHT = 18

# Table columns: (refId, column name), in display order after the label columns.
COLUMNS = [("WASTE_MEM", "Memory Waste"), ("WASTE_CPU", "CPU Waste (Cores)"),
           ("A", "CPU Avg (Cores)"), ("B", "CPU Max (Cores)"), ("REQ_CPU", "CPU Request"),
           ("SUG_CPU", "CPU Suggested"), ("E", "CPU Limit (Cores)"),
           ("C", "Memory Avg"), ("D", "Memory Max"), ("REQ_MEM", "Memory Request"), ("SUG_MEM", "Memory Suggested"),
           ("F", "Memory Limit"), ("G", "CPU Req/Max Ratio"),
           ("I", "CPU Req/Avg Ratio"), ("H", "Mem Req/Max Ratio"), ("OOM", "OOM Kills")]

# Suggested requests: CPU = p95 of the per-minute max usage + 15 %, rounded up to 10m; memory = max usage + 20 %,
# rounded up to 64 MiB.
CPU_P95_MARGIN = 1.15
MEMORY_MARGIN = 1.2

# Rows dropped from the table (match any): (filter, variable, column).
FILTERS = [("lower", "min_cpu_requests", "CPU Request"),
           ("lower", "min_memory_investigation_bytes", "Memory Request"),
           ("lower", "min_cpu_req_max_ratio", "CPU Req/Max Ratio"),
           ("greater", "max_cpu_req_max_ratio", "CPU Req/Max Ratio"),
           ("lower", "min_cpu_req_avg_ratio", "CPU Req/Avg Ratio"),
           ("greater", "max_cpu_req_avg_ratio", "CPU Req/Avg Ratio"),
           ("lower", "min_mem_req_max_ratio", "Mem Req/Max Ratio"),
           ("greater", "max_mem_req_max_ratio", "Mem Req/Max Ratio")]


def selector(k):
    """Label matchers of the dashboard variables."""
    return ", ".join(['cluster=~"$cluster"', 'namespace=~"$namespace"',
                      *[f'{lbl}=~"${var}"' for lbl, var, _ in k["keys"]], 'container=~"$container"',
                      *([f'container!="{k["exclude_container"]}"'] if "exclude_container" in k else [])])


def queries(k):
    """refId -> expression of the baseline table."""
    p = k["prefix"]
    keys = ", ".join(lbl for lbl, _, _ in k["keys"])
    by = f"namespace, {keys}, container"
    sel = selector(k)

    def usage(agg, metric):
        fn = "avg_over_time" if agg == "avg" else "max_over_time"
        return (f"{agg}({fn}({p}_resource_usage_{metric}{{{sel}, container!=\"\", $Filters}}[$long_period])) "
                f"by ({by})")

    if k is KINDS["workload"]:
        def spec(kind, resource):
            return f'max by ({by}) (\n  {p}_resource_{kind}{{resource="{resource}", {sel}, $Filters}}\n)'

        # Requests of the pods now running, mapped to their workload by pod name.
        def live_req(resource):
            return (f'max by ({by}) (\n'
                    f'    kube_pod_container_resource_requests{{resource="{resource}", cluster=~".*$cluster.*", '
                    f'namespace=~"$namespace", container=~"$container", $Filters}} \n'
                    f'    * on(cluster, namespace, pod) group_left(workload) \n'
                    f'    label_replace(\n'
                    f'      max by (cluster, namespace, pod) (kube_pod_info{{cluster=~".*$cluster.*", '
                    f'namespace=~"$namespace"}}), \n'
                    f'      "workload", "$1", "pod", "^(.*?)(?:-[0-9a-f]{{7,10}}-[0-9a-z]{{5}}|-[0-9a-z]{{5}}|-[0-9]+)?$"\n'
                    f'    )\n'
                    f'  )')

        def ratio(resource, agg, metric):
            return f"(\n  {live_req(resource)}\n  / ignoring(cluster)\n  ({usage(agg, metric)} > 0)\n)"
    else:
        def spec(kind, resource):
            return (f'max by ({by}) (\n'
                    f'  last_over_time({p}_resource_{kind}{{resource="{resource}", {sel}, $Filters}}[$long_period])\n)')

        def ratio(resource, agg, metric):
            req = (f'max by ({by}) (\n'
                   f'    last_over_time({p}_resource_requests{{resource="{resource}", {sel}, $Filters}}'
                   f'[$long_period])\n  )')
            return f"(\n  {req}\n  /\n  ({usage(agg, metric)} > 0)\n)"

    # p95 of the per-minute max usage over the period.
    cpu_p95 = (f"max(quantile_over_time(0.95, {p}_resource_usage_cpu_cores_max{{{sel}, container!=\"\", $Filters}}"
               f"[$long_period])) by ({by})")
    req_cpu, req_mem = spec("requests", "cpu"), spec("requests", "memory")
    return {
        "SUG_CPU": f"ceil(\n  {cpu_p95}\n  * {CPU_P95_MARGIN} * 100\n) / 100",
        "WASTE_CPU": f"clamp_min(\n  {req_cpu}\n  - on({by})\n  {usage('max', 'cpu_cores_max')},\n  0\n)",
        "SUG_MEM": f"ceil(\n  {usage('max', 'memory_bytes_max')}\n  * {MEMORY_MARGIN} / 67108864\n) * 67108864",
        "WASTE_MEM": f"clamp_min(\n  {req_mem}\n  - on({by})\n  {usage('max', 'memory_bytes_max')},\n  0\n)",
        # Max over the period of the OOM-killed containers seen at once: > 0 means at least one OOM kill.
        "OOM": f"max(max_over_time({p}_resource_usage_memory_oom_killed{{{sel}, $Filters}}[$long_period])) by ({by})",
        "A": usage("avg", "cpu_cores_avg"),
        "B": usage("max", "cpu_cores_max"),
        "REQ_CPU": req_cpu,
        "E": spec("limits", "cpu"),
        "C": usage("avg", "memory_bytes_avg"),
        "D": usage("max", "memory_bytes_max"),
        "REQ_MEM": req_mem,
        "F": spec("limits", "memory"),
        "G": ratio("cpu", "max", "cpu_cores_max"),
        "I": ratio("cpu", "avg", "cpu_cores_avg"),
        "H": ratio("memory", "max", "memory_bytes_max"),
    }


def color(mode, fixed=None):
    return {"id": "color", "value": {"mode": mode, **({"fixedColor": fixed} if fixed else {})}}


def by_name(name, *props):
    return {"matcher": {"id": "byName", "options": name}, "properties": list(props)}


def table(k):
    q = queries(k)
    labels = [("namespace", "Namespace"), *[(lbl, col) for lbl, _, col in k["keys"]], ("container", "Container")]
    cpu = {"id": "decimals", "value": 3}
    mem = {"id": "unit", "value": "bytes"}
    overrides = []
    for unit, prefix in ((cpu, "CPU"), (mem, "Memory")):
        suffix = " (Cores)" if prefix == "CPU" else ""
        overrides += [by_name(f"{prefix} Avg{suffix}", unit, color("palette-classic")),
                      by_name(f"{prefix} Max{suffix}", unit, color("palette-classic")),
                      by_name(f"{prefix} Request", unit, color("fixed", "super-light-yellow")),
                      by_name(f"{prefix} Suggested", unit, color("fixed", "green")),
                      by_name(f"{prefix} Limit{suffix}", unit, color("fixed", "dark-purple"))]
    overrides.append({"matcher": {"id": "byRegexp", "options": "/.*Ratio/"}, "properties": [
        {"id": "unit", "value": "percentunit"}, {"id": "decimals", "value": 0},
        {"id": "custom.cellOptions", "value": {"mode": "gradient", "type": "color-background"}},
        {"id": "thresholds", "value": {"mode": "absolute", "steps": [
            {"color": "super-light-blue", "value": None}, {"color": "#6ED0E0", "value": 1},
            {"color": "#EAB839", "value": 1.2}, {"color": "orange", "value": 1.5}, {"color": "red", "value": 2}]}}]})
    # Memory requested under the max usage: the container can be OOM-killed when its node runs short.
    overrides.append(by_name("Mem Req/Max Ratio", {"id": "thresholds", "value": {"mode": "absolute", "steps": [
        {"color": "red", "value": None}, {"color": "#6ED0E0", "value": 1}, {"color": "#EAB839", "value": 1.2},
        {"color": "orange", "value": 1.5}, {"color": "red", "value": 2}]}}))

    def waste(name, unit, orange, red):
        return by_name(name, unit, {"id": "custom.cellOptions", "value": {"type": "color-background"}},
                       {"id": "thresholds", "value": {"mode": "absolute", "steps": [
                           {"color": "transparent", "value": None}, {"color": "orange", "value": orange},
                           {"color": "red", "value": red}]}})
    overrides += [waste("CPU Waste (Cores)", {"id": "decimals", "value": 2}, 0.5, 1),
                  waste("Memory Waste", mem, 2 ** 30, 4 * 2 ** 30),
                  waste("OOM Kills", {"id": "decimals", "value": 0}, 1, 1)]
    names = labels + [(f"Value #{ref}", col) for ref, col in COLUMNS]
    return {
        "type": "table", "title": k["table_title"], "datasource": DS,
        "description": "Requests and limits against the usage recorded over $long_period, sorted by the CPU "
                       "reserved above the max usage, per replica (Waste). Suggested: CPU = p95 of the per-minute max usage "
                       f"+ {round((CPU_P95_MARGIN - 1) * 100)} %, memory = max usage "
                       f"+ {round((MEMORY_MARGIN - 1) * 100)} %. Ratio = request / usage: blue under 100 %, then "
                       "yellow, orange from 150 % and red from 200 % (over-provisioned); memory under 100 % is red "
                       "(OOM risk). OOM Kills > 0: the container was OOM-killed in the period.",
        "targets": [{"datasource": DS, "editorMode": "code", "expr": q[ref], "format": "table", "instant": True,
                     "range": False, "refId": ref} for ref, _ in COLUMNS],
        "transformations": [
            {"id": "merge", "options": {}},
            {"id": "organize", "options": {
                "excludeByName": {"Time": True, **{lbl: True for lbl in k.get("hide", [])}},
                "indexByName": {field: i for i, (field, _) in enumerate(names)},
                "renameByName": dict(names)}},
            {"id": "filterByValue", "options": {
                "filters": [{"config": {"id": op, "options": {"value": f"${var}"}}, "fieldName": col}
                            for op, var, col in FILTERS],
                "match": "any", "type": "exclude"}}],
        "fieldConfig": {"defaults": {
            "custom": {"align": "auto", "cellOptions": {"mode": "gradient", "type": "color-background"},
                       "inspect": False, "filterable": True},
            "thresholds": {"mode": "absolute", "steps": [{"color": "green", "value": None}]}},
            "overrides": overrides},
        "options": {"cellHeight": "sm", "enablePagination": False, "showHeader": True,
                    "sortBy": [{"desc": True, "displayName": k["sort"]}]},
    }


def timeseries(title, targets, unit="none", fill=10, overrides=None):
    return {
        "type": "timeseries", "title": title, "datasource": DS, "targets": targets,
        "fieldConfig": {"defaults": {
            "color": {"mode": "palette-classic"}, "unit": unit,
            "custom": {"drawStyle": "line", "fillOpacity": fill, "lineWidth": 2, "lineInterpolation": "smooth",
                       "showPoints": "auto", "spanNulls": False, "stacking": {"group": "A", "mode": "none"}}},
            "overrides": overrides or []},
        "options": {"legend": {"calcs": [], "displayMode": "table", "placement": "right", "showLegend": True,
                               "width": 300},
                    "tooltip": {"mode": "single", "sort": "none"}},
    }


def graphs(k):
    p = k["prefix"]
    keys = ", ".join(lbl for lbl, _, _ in k["keys"])
    by = f"cluster, namespace, {keys}, container"
    sel = selector(k)

    def target(expr, legend, ref, hide=False):
        return {"datasource": DS, "editorMode": "code", "expr": expr, "legendFormat": legend, "range": True,
                "refId": ref, **({"hide": True} if hide else {})}

    def usage(metric):
        # Min / Avg / Max are there to toggle on; Sum (all replicas) is shown by default.
        return [target(f"{agg} by ({by}) ({p}_resource_usage_{metric}_{agg}{{{sel}}})",
                       f"{agg.capitalize()} - {{{{container}}}}", ref, hide=agg != "sum")
                for agg, ref in (("min", "A"), ("avg", "B"), ("max", "C"), ("sum", "D"))]

    baseline = "7-day average"
    panels = [
        (timeseries("CPU Cores Usage", usage("cpu_cores")), 11),
        (timeseries("Memory Bytes Usage", usage("memory_bytes"), unit="bytes"), 10),
    ]
    if k is KINDS["workload"]:
        # The 7-day average is recorded once an hour: last_over_time keeps it drawn between two evaluations.
        panels.append((timeseries("CPU: actual vs 7-day average", [
            target(f"max by (cluster, namespace, container) ({p}_resource_usage_cpu_cores_sum{{{sel}}})",
                   "Actual CPU Sum - {{container}}", "A"),
            target(f"max by (cluster, namespace, container) "
                   f"(last_over_time({p}_resource_usage_cpu_cores_sum:avg_over_time_1w{{{sel}}}[1h]))",
                   baseline + " - {{container}}", "B")], fill=0,
            overrides=[{"matcher": {"id": "byRegexp", "options": f"/{baseline}.*/"}, "properties": [
                {"id": "custom.lineStyle", "value": {"fill": "dash", "dash": [10, 10]}},
                color("fixed", "yellow")]}]), 10))
    oom = timeseries("OOM Kills", [target(f"max by ({by}) ({p}_resource_usage_memory_oom_killed{{{sel}}})",
                                          "{{container}}", "A")], fill=80)
    oom["description"] = "Containers OOM-killed, when it happened."
    oom["fieldConfig"]["defaults"].update({"decimals": 0, "min": 0})
    oom["fieldConfig"]["defaults"]["custom"].update({"drawStyle": "bars", "lineWidth": 1})
    panels.append((oom, 9))
    return panels


def custom(name, label, options, current):
    """Custom variable from (text, value) pairs."""
    query = ", ".join(text if text == value else f"{text} : {value}" for text, value in options)
    text = next(t for t, v in options if v == current)
    return {"type": "custom", "name": name, "label": label, "query": query,
            "current": {"text": text, "value": current},
            "options": [{"text": t, "value": v, "selected": v == current} for t, v in options]}


RATIO_MIN = [("0 (All)", "0"), ("50%", "0.5"), ("100%", "1"), ("150%", "1.5"), ("200%", "2")]
RATIO_MAX = [("50%", "0.5"), ("100%", "1"), ("150%", "1.5"), ("200%", "2"), ("500%", "5"), ("Max (All)", "999999")]
MEMORY = [("0 (All)", "0"), ("256MiB", "268435456"), ("512MiB", "536870912"), ("1GiB", "1073741824"),
          ("2GiB", "2147483648"), ("4GiB", "4294967296"), ("8GiB", "8589934592"), ("12GiB", "12884901888"), ("16GiB", "17179869184")]
CPU = [("0 (All)", "0"), ("0.01", "0.01"), ("0.05", "0.05"), ("0.1", "0.1"), ("0.25", "0.25"), ("0.5", "0.5"),
       ("1", "1")]


def variables(k):
    m = k["var_metric"]
    chain = [("namespace", "namespace", None)] + [(lbl, var, None) for lbl, var, _ in k["keys"]] + \
            [("container", "container", None)]
    out = [{"type": "datasource", "name": "datasource", "label": "Datasource", "query": "prometheus",
            "refresh": 1, "includeAll": False, "current": {}, "options": []},
           custom("long_period", "Period", [(p, p) for p in ("1d", "3d", "7d", "14d", "30d")], "7d")]
    sel = ['cluster=~"$cluster"']
    if "exclude_container" in k:
        sel.append(f'container!="{k["exclude_container"]}"')
    query_vars = [("cluster", "cluster")] + [(lbl, var) for lbl, var, _ in chain]
    for i, (lbl, var) in enumerate(query_vars):
        q = f"label_values({m}{{{', '.join(sel)}}}, {lbl})" if i else f"label_values({m}, {lbl})"
        out.append({"type": "query", "name": var, "datasource": DS, "definition": q,
                    "query": {"qryType": 1, "query": q, "refId": "PrometheusVariableQueryEditor-VariableQuery"},
                    "refresh": 1, "sort": 1, "includeAll": True, "multi": True, "allValue": ".*",
                    "current": {"text": "All", "value": "$__all"}})
        if i:
            sel.append(f'{lbl}=~"${var}"')
    d = k["defaults"]
    out += [custom(name, label, opts, d.get(name, opts[0][1] if opts[0][1] == "0" else opts[-1][1]))
            for name, label, opts in (
                ("min_cpu_req_max_ratio", "Min CPU Req/Max Ratio %", RATIO_MIN),
                ("max_cpu_req_max_ratio", "Max CPU Req/Max Ratio %", RATIO_MAX),
                ("min_cpu_req_avg_ratio", "Min CPU Req/Avg Ratio %", RATIO_MIN),
                ("max_cpu_req_avg_ratio", "Max CPU Req/Avg Ratio %", RATIO_MAX),
                ("min_mem_req_max_ratio", "Min Mem Req/Max Ratio %", RATIO_MIN),
                ("max_mem_req_max_ratio", "Max Mem Req/Max Ratio %", RATIO_MAX),
                ("min_memory_investigation_bytes", "Minimum Memory requests", MEMORY),
                ("min_cpu_requests", "Minimum CPU requests", CPU))]
    out += [
        {"type": "adhoc", "name": "Filters", "datasource": DS, "baseFilters": [], "filters": []},
    ]
    return out


def dashboard(k):
    ids = iter(range(1, 100))
    tbl = table(k)
    tbl.update({"id": next(ids), "gridPos": {"h": TABLE_HEIGHT, "w": 24, "x": 0, "y": 1}})
    y = 1 + TABLE_HEIGHT
    nested, gy = [], y + 1
    for panel, h in graphs(k):
        panel.update({"id": next(ids), "gridPos": {"h": h, "w": 24, "x": 0, "y": gy}})
        nested.append(panel)
        gy += h
    panels = [
        {"type": "row", "title": "$cluster", "id": next(ids), "collapsed": False, "repeat": "cluster",
         "gridPos": {"h": 1, "w": 24, "x": 0, "y": 0}, "panels": []},
        tbl,
        {"type": "row", "title": "Usage Graphs for $cluster", "id": next(ids), "collapsed": True,
         "repeat": "cluster", "gridPos": {"h": 1, "w": 24, "x": 0, "y": y}, "panels": nested},
    ]
    return {
        "uid": k["uid"], "title": k["title"], "tags": k["tags"] + args.tag,
        "editable": True, "graphTooltip": 0, "schemaVersion": 42, "timezone": "browser",
        "refresh": "1m", "time": {"from": "now-6h", "to": "now"},
        "annotations": {"list": [{"builtIn": 1, "datasource": {"type": "grafana", "uid": "-- Grafana --"},
                                  "enable": True, "hide": True, "iconColor": "rgba(0, 211, 255, 1)",
                                  "name": "Annotations & Alerts", "type": "dashboard"}]},
        "templating": {"list": variables(k)},
        "links": [], "panels": panels,
    }


for k in KINDS.values():
    text = json.dumps(dashboard(k), indent=2, ensure_ascii=False) + "\n"
    # Terraform templatefile() reads "${" and "%{" as its own: only ${datasource} may be there.
    assert "%{" not in text and text.count("${") == text.count("${datasource}"), k["file"]
    out = os.path.join(args.output_dir, k["file"])
    with open(out, "w") as f:
        f.write(text)
    print(out)
