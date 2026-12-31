#!/usr/bin/env python3
import argparse
import json
import re
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from itertools import pairwise
from pathlib import Path

WORKFLOWS = Path(".github/workflows")
SELF = "schedule-watch.yml"
LABELS = ("type: bug", "scope: ci", "status: schedule-failure")
BOT = "app/github-actions"
BOT_COMMENTS = {BOT, "github-actions", "github-actions[bot]"}
# GitHub starts scheduled runs late under load; vivarium has seen 5.5 hours.
GRACE = timedelta(hours=12)
LOOKBACK = timedelta(days=32)
CRON = re.compile(r"""^\s*-\s*cron:\s*['"]([^'"]+)['"]""", re.MULTILINE)
FIELDS = ((0, 59), (0, 23), (1, 31), (1, 12), (0, 7))


def field_values(field, low, high):
    values = set()
    for part in field.split(","):
        spec, _, step = part.partition("/")
        if spec == "*":
            start, end = low, high
        elif "-" in spec:
            start, end = map(int, spec.split("-"))
        else:
            start = int(spec)
            end = high if step else start
        values.update(range(start, end + 1, int(step or 1)))
    return values


def cron_matches(cron, t):
    fields = cron.split()
    minute, hour, dom, month, dow = (
        field_values(f, low, high) for f, (low, high) in zip(fields, FIELDS, strict=True)
    )
    if 7 in dow:
        dow.add(0)
    if t.minute not in minute or t.hour not in hour or t.month not in month:
        return False
    day = t.day in dom
    weekday = (t.isoweekday() % 7) in dow
    if fields[2] != "*" and fields[4] != "*":
        return day or weekday
    return day and weekday


def last_fire(crons, before):
    t = before.replace(second=0, microsecond=0)
    while before - t <= LOOKBACK:
        if any(cron_matches(c, t) for c in crons):
            return t
        t -= timedelta(minutes=1)
    return None


def scheduled_workflows(root=WORKFLOWS):
    found = {}
    for path in sorted(root.glob("*.yml")):
        crons = CRON.findall(path.read_text(encoding="utf-8"))
        if crons and path.name != SELF:
            found[path.name] = crons
    return found


def parse_time(text):
    return datetime.fromisoformat(text).astimezone(UTC)


def problem(file, crons, workflow, run, now):
    if workflow["state"] != "active":
        return f"- `{file}` is {workflow['state']}."
    due = last_fire(crons, now - GRACE)
    if run is None:
        if due is not None and parse_time(workflow["created_at"]) < due:
            return f"- `{file}` has never run on schedule."
        return None
    if run.get("conclusion") == "startup_failure":
        return f"- `{file}` failed to start: {run['html_url']}"
    if due is not None and parse_time(run["created_at"]) < due:
        return f"- `{file}` has not run on schedule since {run['created_at']}: {run['html_url']}"
    return None


def gh(*args):
    return subprocess.run(["gh", *args], check=True, capture_output=True, text=True).stdout


def release_runs(call, api, event, start):
    # A busy shared entrypoint can have more than 100 runs in the lookback.
    pages = json.loads(
        call(
            "api",
            "--method",
            "GET",
            "--paginate",
            "--slurp",
            f"{api}/runs",
            "-f",
            f"event={event}",
            "-f",
            f"created=>={start.replace(microsecond=0).isoformat()}",
            "-F",
            "per_page=100",
        )
    )
    return [run for page in pages for run in page["workflow_runs"]]


def release_problems(api, crons, workflow, now, call):
    if workflow["state"] != "active":
        return [f"- `release.yml` is {workflow['state']}."]
    runs = release_runs(call, api, "schedule", now - LOOKBACK)
    # A changed workflow must not reset its grace on every subsequent edit.
    # On the original migration only, the existing push history gives the
    # first run of the new format, bounded by a preceding old-format run.
    migration = None
    if any(
        not any(run.get("display_title") == f"Release schedule {cron}" for run in runs)
        for cron in crons
    ):
        pushes = sorted(
            release_runs(call, api, "push", now - LOOKBACK), key=lambda run: run["created_at"]
        )
        for old, new in pairwise(pushes):
            if (
                old.get("display_title") != "Release on main"
                and new.get("display_title") == "Release on main"
            ):
                migration = parse_time(new["created_at"])
                break
    lines = []
    for cron in crons:
        matches = [run for run in runs if run.get("display_title") == f"Release schedule {cron}"]
        latest = max(matches, key=lambda run: run["created_at"], default=None)
        due = last_fire([cron], now - GRACE)
        if latest is None and migration is not None and due is not None and due < migration:
            continue
        line = problem(f"release.yml ({cron})", [cron], workflow, latest, now)
        if line:
            lines.append(line)
    # If startup failed before the run name was evaluated, do not let an
    # unrelated cron's later success mask the failure. A rerun updates this
    # same run's conclusion. Keep the evidence for the longest interval.
    for run in runs:
        if (
            run.get("conclusion") == "startup_failure"
            and parse_time(run["created_at"]) >= now - timedelta(days=8)
            and not any(run.get("display_title") == f"Release schedule {cron}" for cron in crons)
        ):
            lines.append(f"- `release.yml` failed to start: {run['html_url']}")
    return lines


def check(repo, now, call=gh):
    lines = []
    for file, crons in scheduled_workflows().items():
        api = f"repos/{repo}/actions/workflows/{file}"
        workflow = json.loads(call("api", api))
        if file == "release.yml":
            lines.extend(release_problems(api, crons, workflow, now, call))
            continue
        runs = json.loads(call("api", f"{api}/runs?event=schedule&per_page=1"))["workflow_runs"]
        line = problem(file, crons, workflow, runs[0] if runs else None, now)
        if line:
            lines.append(line)
    return lines


def report(
    repo,
    title,
    lines,
    run_url,
    call=gh,
    *,
    observed=None,
    recovery="Ran cleanly again",
    recovered=None,
):
    def issue(verb, *args):
        return call("issue", verb, *args, "--repo", repo)

    fields = "number,title,author" + (",createdAt" if observed else "")
    listed = json.loads(
        issue("list", "--state=open", "--limit=1000", f"--label={LABELS[-1]}", f"--json={fields}")
    )
    matches = sorted(
        (i for i in listed if i["title"] == title and i["author"]["login"] == BOT),
        key=lambda i: i["number"],
    )
    marker = f"<!-- schedule-watch-observed: {observed.isoformat()} -->\n" if observed else ""
    if lines and not matches:
        if recovered is not None and recovered():
            print(f"Already recovered: {title}")
            return
        labels = [f"--label={label}" for label in LABELS]
        body = f"Found by {run_url}:\n\n" + "\n".join(lines) + "\n" + marker
        issue("create", f"--title={title}", f"--body={body}", *labels)
        return
    for item in matches:
        number = item["number"]
        if not lines and observed is None:
            issue("close", str(number), "--reason=completed", f"--comment={recovery}: {run_url}")
            continue
        view = json.loads(issue("view", str(number), "--json=body,comments"))
        texts = [view["body"], *(c["body"] for c in view["comments"])]
        if observed is not None:
            # Compare when the affected work actually ran, not when its
            # parent finished or this reporter happened to be scheduled.
            times = [
                parse_time(value)
                for text in [
                    view["body"],
                    *(
                        c["body"]
                        for c in view["comments"]
                        if c.get("author", {}).get("login") in BOT_COMMENTS
                    ),
                ]
                for value in re.findall(r"<!-- schedule-watch-observed: ([0-9T:+.Z-]+) -->", text)
            ]
            last = max(times, default=parse_time(item["createdAt"]))
            if not lines and observed <= last:
                continue
        if not lines:
            issue("close", str(number), "--reason=completed", f"--comment={recovery}: {run_url}")
            continue
        seen = {line for text in texts for line in text.splitlines()}
        new = [line for line in lines if line not in seen]
        if new or (marker and marker.strip() not in seen):
            body = f"Found by {run_url}:\n\n" + "\n".join(new or lines) + "\n" + marker
            issue("comment", str(number), f"--body={body}")


# Stable operation identity, independent of the triggering cron or run title.
# Keep the old workflow names for migrated operations so their Issues recover.
RELEASE_OPERATIONS = {
    "Update release PR or create release": "Release",
    "Enable release PR auto-merge": "Merge release PR",
    "bump Layer 1 runtimes": "runtime-bump",
    "upstream-bump": "upstream-bump",
    "retire-merged": "retire-merged",
    "formicarium-bump": "formicarium-bump",
    "fixed-guest-bump": "fixed-guest-bump",
    "Accept fixed guest release": "fixed-guest-accept",
    "Enable Dependabot auto-merge": "Dependabot auto-merge",
    "Apply polyglot lint autofix": "lint-autofix",
}


# PR-specific actions and acceptance must only recover when that exact run
# is retried, not when an unrelated PR/build succeeds or is a no-op.
RUN_SCOPED = {"Dependabot auto-merge", "lint-autofix", "fixed-guest-accept"}


def operation_title(name, title, run_id):
    if name in RUN_SCOPED:
        return f"{name} (run {run_id})"
    if name == "fixed-guest-bump":
        match = re.fullmatch(
            r"Release manual fixed-guest-bump (baseline|fix) in (src/layer1_wasm/[A-Za-z0-9_./-]+/recipe[.]json)",
            title,
        )
        if match and ".." not in match[2]:
            return f"bump {match[1]} in {match[2]}"
        return f"fixed-guest-bump invalid input (run {run_id})"
    if name == "Release (unmapped job)":
        return f"{name} (run {run_id})"
    return name


def executed(job):
    return job["conclusion"] == "success" or (
        job["conclusion"] != "skipped"
        and any(
            step.get("started_at") and step.get("conclusion") != "skipped"
            for step in job.get("steps", [])
        )
    )


def release_reports(jobs, run_url, title, run_id, conclusion, started, finished=None):
    grouped = {}
    incomplete = set()
    rejected_input = {}
    for job in jobs:
        result = job["conclusion"]
        if result == "skipped":
            continue
        name = job["name"]
        if name == "Validate fixed guest bump":
            if result == "success":
                continue
            key = operation_title("fixed-guest-bump", title, run_id)
            # A valid target with any validation failure is an operational
            # failure. Only an invalid target rejected by the actual input
            # check is an operator error rather than a bug.
            if key.startswith("fixed-guest-bump invalid input") and any(
                step.get("name") == "Refuse invalid input before the bump queue"
                and step.get("conclusion") == "failure"
                for step in job.get("steps", [])
            ):
                rejected_input[key] = ([], parse_time(job.get("started_at") or started))
                continue
        else:
            operation = RELEASE_OPERATIONS.get(name.split(" / ", 1)[0], "Release (unmapped job)")
            key = operation_title(operation, title, run_id)
        if result == "cancelled" and conclusion != "timed_out" and not executed(job):
            # A pending job superseded by a new run never executed. If a
            # matrix was only partly run, its successful jobs prove nothing.
            incomplete.add(key)
            continue
        grouped.setdefault(key, []).append(job)
    reports = dict(rejected_input)
    for key, active in grouped.items():
        failed = [job for job in active if job["conclusion"] != "success"]
        if not failed and key in incomplete:
            continue
        lines = [
            f"- `{job['name']}` {job['conclusion']}: {job.get('html_url') or run_url}"
            for job in failed
        ]
        # A delayed parent completion cannot close a newer failure. Use
        # the failed jobs' completion time, or the successful jobs' start.
        stamp = (
            max(parse_time(job.get("completed_at") or finished or started) for job in failed)
            if failed
            else min(parse_time(job.get("started_at") or started) for job in active)
        )
        reports[key] = (lines, stamp)
    return reports


def attempt_jobs(repo, run_id, attempt, call):
    pages = json.loads(
        call(
            "api",
            "--paginate",
            "--slurp",
            f"repos/{repo}/actions/runs/{run_id}/attempts/{attempt}/jobs?per_page=100",
        )
    )
    return [job for page in pages for job in page["jobs"]]


def relevant_release_title(operation, title):
    if operation == "Release":
        return title in {"Release on main", "Release manual release"} or title.startswith(
            "Release after .github/workflows/terraform-apply.yml"
        )
    if operation == "Merge release PR":
        return title in {"Release schedule 23 0 * * 1", "Release manual merge-release"}
    if operation == "runtime-bump":
        return title in {
            "Release schedule 0 0 * * 1",
            "Release manual runtime-bump",
        } or title.startswith("Release after .github/workflows/repro-regression.yml")
    if operation == "upstream-bump":
        return title in {"Release schedule 0 1 * * *", "Release manual upstream-bump"}
    if operation in {"retire-merged", "formicarium-bump"}:
        return title in {"Release schedule 30 1 * * *", f"Release manual {operation}"}
    if operation.startswith("bump "):
        return title == "Release manual fixed-guest-bump " + operation.removeprefix("bump ")
    return False


def recovered_after(repo, path, operation, observed, run_id, call):
    # Newer successful work can have been reported before an older parent
    # run ends. Inspect actual jobs, not the parent conclusion. Bound
    # history to the normal maximum queue+run window; on missing evidence
    # retain the failure, rather than suppress it speculatively.
    try:
        if operation.endswith(f"(run {run_id})"):
            run = json.loads(call("api", f"repos/{repo}/actions/runs/{run_id}"))
            candidates = [run] if run["status"] == "completed" else []
        else:
            start = (observed - timedelta(days=1)).replace(microsecond=0)
            pages = json.loads(
                call(
                    "api",
                    "--method",
                    "GET",
                    "--paginate",
                    "--slurp",
                    f"repos/{repo}/actions/workflows/{Path(path).name}/runs",
                    "-f",
                    "branch=main",
                    "-f",
                    "status=completed",
                    "-f",
                    f"created=>={start.isoformat()}",
                    "-F",
                    "per_page=100",
                )
            )
            candidates = [run for page in pages for run in page["workflow_runs"]]
        for run in candidates:
            if (
                run.get("head_branch") != "main"
                or (run.get("head_repository") or {}).get("full_name") != repo
            ):
                continue
            if parse_time(run["updated_at"]) <= observed:
                continue
            started = run["run_started_at"]
            title = run["display_title"]
            if path == ".github/workflows/release.yml":
                if not (run["id"] == run_id or relevant_release_title(operation, title)):
                    continue
                jobs = attempt_jobs(repo, run["id"], run["run_attempt"], call)
                if (
                    operation == f"Release startup (run {run_id})"
                    and any(executed(job) for job in jobs)
                    and parse_time(started) > observed
                ):
                    return True
                result = release_reports(
                    jobs,
                    run["html_url"],
                    title,
                    run["id"],
                    run["conclusion"],
                    started,
                    run["updated_at"],
                ).get(operation)
                if result is not None and not result[0] and result[1] > observed:
                    return True
            elif (
                run.get("event") in {"schedule", "workflow_dispatch"}
                and run["conclusion"] == "success"
                and parse_time(started) > observed
            ):
                name = Path(path).stem
                if name in {"fixed-guest-build", "fixed-guest-release", "fixed-guest-bump"}:
                    name = title or f"{name} (run {run['id']})"
                if name == operation:
                    return True
    except (subprocess.CalledProcessError, ValueError, KeyError, TypeError) as exc:
        print(
            f"Recovery history unavailable for {operation}: {type(exc).__name__}", file=sys.stderr
        )
    return False


def report_run(
    repo, path, conclusion, run_id, attempt, run_url, title, started, call=gh, *, finished=None
):
    if path == ".github/workflows/release.yml":
        jobs = attempt_jobs(repo, run_id, attempt, call)
        reports = release_reports(jobs, run_url, title, run_id, conclusion, started, finished)
        if not jobs and conclusion in {"failure", "timed_out"}:
            reports[f"Release startup (run {run_id})"] = (
                [f"- {conclusion}: {run_url}"],
                parse_time(finished or started),
            )
        elif attempt > 1 and any(executed(job) for job in jobs):
            # A rerun which reached the jobs has recovered the startup
            # condition even if a subsequent operation fails separately.
            reports[f"Release startup (run {run_id})"] = ([], parse_time(started))
        errors = []
        for operation, (failures, stamp) in reports.items():
            try:
                recovery = (
                    "Retry completed (the original request may no longer apply)"
                    if operation.endswith(f"(run {run_id})")
                    else "Ran cleanly again"
                )
                report(
                    repo,
                    f"{operation} failed on schedule",
                    failures,
                    run_url,
                    call,
                    observed=stamp,
                    recovery=recovery,
                    recovered=lambda operation=operation, stamp=stamp: recovered_after(
                        repo, path, operation, stamp, run_id, call
                    ),
                )
            except (subprocess.CalledProcessError, ValueError, KeyError) as exc:
                errors.append(operation)
                print(f"Could not report {operation}: {type(exc).__name__}", file=sys.stderr)
        if errors:
            raise RuntimeError("Failed to report: " + ", ".join(errors))
        return
    name = Path(path).stem
    if conclusion not in {"success", "failure", "timed_out"}:
        return
    # Preserve the previous target-specific run names for manual builds.
    if name in {"fixed-guest-build", "fixed-guest-release", "fixed-guest-bump"}:
        name = title or f"{name} (run {run_id})"
    lines = [] if conclusion == "success" else [f"- `{name}` {conclusion}: {run_url}"]
    observed = parse_time((finished or started) if lines else started)
    report(
        repo,
        f"{name} failed on schedule",
        lines,
        run_url,
        call,
        observed=observed,
        recovered=lambda: recovered_after(repo, path, name, observed, run_id, call),
    )


class FakeGh:
    def __init__(self, issues=(), views=None):
        self.issues = list(issues)
        self.views = views or {}
        self.calls = []

    def __call__(self, *args):
        self.calls.append(args)
        if args[:2] == ("issue", "list"):
            return json.dumps(self.issues)
        if args[:2] == ("issue", "view"):
            return json.dumps(self.views[int(args[2])])
        return ""

    def verbs(self):
        return [c[1] for c in self.calls if c[0] == "issue" and c[1] != "list"]


def self_test():
    t = datetime(2026, 10, 26, 18, 17, tzinfo=UTC)
    assert t.isoweekday() == 1
    assert last_fire(["30 1 * * *"], t) == datetime(2026, 10, 26, 1, 30, tzinfo=UTC)
    assert last_fire(["0 3 * * 1"], t) == datetime(2026, 10, 26, 3, 0, tzinfo=UTC)
    assert last_fire(["0 3 * * 1"], t - timedelta(hours=16)) == datetime(
        2026, 10, 19, 3, 0, tzinfo=UTC
    )
    assert last_fire(["0 3 * * 7"], t) == datetime(2026, 10, 25, 3, 0, tzinfo=UTC)
    assert last_fire(["*/20 9-17 * * 1-5"], t) == datetime(2026, 10, 26, 17, 40, tzinfo=UTC)
    assert last_fire(["0 0 1 * 0"], t) == datetime(2026, 10, 25, 0, 0, tzinfo=UTC)
    assert last_fire(["0 0 1 * *", "0 6 * * 0"], t) == datetime(2026, 10, 25, 6, 0, tzinfo=UTC)
    assert last_fire(["0 0 30 2 *"], t) is None

    daily = ["30 1 * * *"]
    active = {"state": "active", "created_at": "2026-01-01T00:00:00.000+09:00"}
    run = {"created_at": "2026-10-26T01:41:12Z", "conclusion": "success", "html_url": "u"}
    assert problem("a.yml", daily, active, run, t) is None
    late = dict(run, created_at="2026-10-25T01:31:00Z")
    assert problem("a.yml", daily, active, late, t).startswith("- `a.yml` has not run")
    assert problem("a.yml", daily, active, late, t - timedelta(hours=17)) is None
    running = dict(run, conclusion=None)
    assert problem("a.yml", daily, active, running, t) is None
    failed = dict(run, conclusion="failure")
    assert problem("a.yml", daily, active, failed, t) is None
    started = dict(run, conclusion="startup_failure")
    assert problem("a.yml", daily, active, started, t) == "- `a.yml` failed to start: u"
    disabled = dict(active, state="disabled_inactivity")
    assert problem("a.yml", daily, disabled, run, t) == "- `a.yml` is disabled_inactivity."
    assert problem("a.yml", daily, active, None, t) == "- `a.yml` has never run on schedule."
    new = dict(active, created_at="2026-10-26T02:00:00Z")
    assert problem("a.yml", daily, new, None, t) is None

    found = scheduled_workflows()
    assert SELF not in found and "release.yml" in found and "upstream-bump.yml" not in found, found
    for crons in found.values():
        assert last_fire(crons, t) is not None, crons

    # The recent run of a daily cron cannot conceal a missing weekly cron.
    cron_a, cron_b = "30 1 * * *", "23 0 * * 1"
    ran_a = dict(run, display_title=f"Release schedule {cron_a}")
    ran_b = dict(run, display_title=f"Release schedule {cron_b}")

    def release_history(scheduled, pushes=()):
        def call(*args):
            assert "--paginate" in args and "--slurp" in args
            assert all(
                "." not in arg.split(">=", 1)[1]
                for arg in args
                if arg.startswith("created>=") or arg.startswith("created=>=")
            )
            rows = scheduled if "event=schedule" in args else pushes
            return json.dumps([{"workflow_runs": rows[:1]}, {"workflow_runs": rows[1:]}])

        return call

    assert (
        release_problems(
            "api",
            [cron_a, cron_b],
            active,
            t.replace(microsecond=1),
            release_history([ran_a, ran_b]),
        )
        == []
    )
    missing = release_problems("api", [cron_a, cron_b], active, t, release_history([ran_a]))
    assert len(missing) == 1 and cron_b in missing[0], missing
    unknown_start = dict(started, display_title="Release", html_url="bad")
    problems = release_problems(
        "api", [cron_a, cron_b], active, t, release_history([ran_a, ran_b, unknown_start])
    )
    assert problems == ["- `release.yml` failed to start: bad"], problems
    migrated = dict(run, created_at="2026-10-26T08:00:00Z", display_title="Release on main")
    prior = dict(run, created_at="2026-10-25T08:00:00Z", display_title="ci: old release")
    assert (
        release_problems("api", [cron_a], active, t, release_history([], [prior, migrated])) == []
    )
    # The grace expires based on the original migration, not a later push.
    later = dict(migrated, created_at="2026-10-27T15:00:00Z")
    assert release_problems(
        "api",
        [cron_a],
        active,
        t + timedelta(days=1),
        release_history([], [prior, migrated, later]),
    )

    stamp = t.isoformat()
    earlier = (t - timedelta(hours=1)).isoformat()
    jobs = [
        {"name": "retire-merged / list tracked pull requests", "conclusion": "success"},
        {"name": "retire-merged / retire jj", "conclusion": "failure", "html_url": "job"},
        {
            "name": "formicarium-bump / bump the formicarium pin",
            "conclusion": "success",
            "started_at": earlier,
        },
        {
            "name": "Enable Dependabot auto-merge",
            "conclusion": "cancelled",
            "steps": [{"started_at": earlier, "conclusion": "cancelled"}],
        },
        {"name": "Accept fixed guest release", "conclusion": "skipped"},
        {"name": "Update release PR or create release", "conclusion": "cancelled", "steps": []},
    ]

    def reports(rows, run_id=12, title="Release schedule 30 1 * * *", conclusion="failure"):
        return release_reports(rows, "run", title, run_id, conclusion, stamp)

    assert reports(jobs) == {
        "retire-merged": (["- `retire-merged / retire jj` failure: job"], t),
        "formicarium-bump": ([], parse_time(earlier)),
        "Dependabot auto-merge (run 12)": (["- `Enable Dependabot auto-merge` cancelled: run"], t),
    }
    for name, operation in [
        ("Accept fixed guest release", "fixed-guest-accept"),
        ("Enable Dependabot auto-merge", "Dependabot auto-merge"),
        ("Apply polyglot lint autofix", "lint-autofix"),
    ]:
        failed = reports([{"name": name, "conclusion": "failure"}])
        other = reports([{"name": name, "conclusion": "success"}], run_id=13)
        assert set(failed).isdisjoint(other)
        assert reports([{"name": name, "conclusion": "success"}]) == {
            f"{operation} (run 12)": ([], t)
        }
    bump = [{"name": "fixed-guest-bump / bump baseline", "conclusion": "success"}]
    assert set(
        reports(
            bump, title="Release manual fixed-guest-bump baseline in src/layer1_wasm/jj/recipe.json"
        )
    ) == {"bump baseline in src/layer1_wasm/jj/recipe.json"}
    assert set(
        reports(
            bump, title="Release manual fixed-guest-bump baseline in src/layer1_wasm/rg/recipe.json"
        )
    ) == {"bump baseline in src/layer1_wasm/rg/recipe.json"}
    assert (
        reports(
            [
                {
                    "name": "Update release PR or create release",
                    "conclusion": "cancelled",
                    "steps": [],
                }
            ]
        )
        == {}
    )
    assert reports(
        [{"name": "Update release PR or create release", "conclusion": "cancelled", "steps": []}],
        conclusion="timed_out",
    )

    assert (
        reports(
            [
                {"name": "retire-merged / list tracked pull requests", "conclusion": "success"},
                {"name": "retire-merged / retire jj", "conclusion": "cancelled", "steps": []},
            ],
            conclusion="cancelled",
        )
        == {}
    )
    validation = {
        "name": "Validate fixed guest bump",
        "conclusion": "failure",
        "steps": [
            {
                "name": "Refuse invalid input before the bump queue",
                "conclusion": "failure",
                "started_at": stamp,
            }
        ],
    }
    assert reports([validation], title="Release manual fixed-guest-bump select-role in ") == {
        "fixed-guest-bump invalid input (run 12)": ([], t)
    }
    valid_title = "Release manual fixed-guest-bump baseline in src/layer1_wasm/jj/recipe.json"
    assert reports([dict(validation, steps=[])], title=valid_title) == {
        "bump baseline in src/layer1_wasm/jj/recipe.json": (
            ["- `Validate fixed guest bump` failure: run"],
            t,
        )
    }
    assert not executed({"conclusion": "cancelled", "steps": []})
    assert not executed({"conclusion": "skipped", "steps": []})
    assert executed({"conclusion": "success", "steps": []})

    class RunGh(FakeGh):
        def __call__(self, *args):
            if args[0] == "api":
                if args[-1] == "repos/o/r/actions/runs/12/attempts/2/jobs?per_page=100":
                    return json.dumps([{"jobs": jobs[:3]}, {"jobs": jobs[3:]}])
                if args[-1] == "repos/o/r/actions/runs/12":
                    return json.dumps({"status": "in_progress"})
                if "repos/o/r/actions/workflows/release.yml/runs" in args:
                    return json.dumps([{"workflow_runs": []}])
                raise AssertionError(args)
            return super().__call__(*args)

    old = {
        "number": 17,
        "title": "formicarium-bump failed on schedule",
        "author": {"login": BOT},
        "createdAt": earlier,
    }
    other = {
        "number": 18,
        "title": "fixed-guest-accept (run 13) failed on schedule",
        "author": {"login": BOT},
        "createdAt": earlier,
    }
    # A newer failure was reported before the older formicarium job's parent completed.
    view = {17: {"body": f"<!-- schedule-watch-observed: {stamp} -->", "comments": []}}
    fake = RunGh([old, other], view)
    report_run(
        "o/r", ".github/workflows/release.yml", "failure", 12, 2, "run", "title", stamp, fake
    )
    assert fake.verbs() == ["create", "view", "create"], fake.calls
    assert not any(c[1] == "close" for c in fake.calls)

    # Bot comments are returned without the app/ prefix by gh issue view.
    fake = RunGh(
        [old],
        {
            17: {
                "body": f"<!-- schedule-watch-observed: {earlier} -->",
                "comments": [
                    {
                        "author": {"login": "github-actions"},
                        "body": f"<!-- schedule-watch-observed: {stamp} -->",
                    }
                ],
            }
        },
    )
    report(
        "o/r", old["title"], [], "run", fake, observed=parse_time(earlier) + timedelta(minutes=1)
    )
    assert fake.verbs() == ["view"], fake.calls
    report(
        "o/r", old["title"], ["- older failure link"], "older", fake, observed=parse_time(earlier)
    )
    assert fake.verbs() == ["view", "view", "comment"], fake.calls

    class RecoveredGh(RunGh):
        def __call__(self, *args):
            if args[0] == "api" and "repos/o/r/actions/workflows/release.yml/runs" in args:
                return json.dumps(
                    [
                        {
                            "workflow_runs": [
                                {
                                    "id": 13,
                                    "run_attempt": 1,
                                    "head_branch": "main",
                                    "head_repository": {"full_name": "o/r"},
                                    "updated_at": (t + timedelta(hours=2)).isoformat(),
                                    "run_started_at": (t + timedelta(hours=1)).isoformat(),
                                    "display_title": "Release manual retire-merged",
                                    "html_url": "newer",
                                    "conclusion": "success",
                                }
                            ]
                        }
                    ]
                )
            if (
                args[0] == "api"
                and args[-1] == "repos/o/r/actions/runs/13/attempts/1/jobs?per_page=100"
            ):
                return json.dumps(
                    [
                        {
                            "jobs": [
                                {
                                    "name": "retire-merged / list tracked pull requests",
                                    "conclusion": "success",
                                    "started_at": (t + timedelta(hours=1)).isoformat(),
                                }
                            ]
                        }
                    ]
                )
            return super().__call__(*args)

    fake = RecoveredGh()
    report(
        "o/r",
        "retire-merged failed on schedule",
        ["- late"],
        "old",
        fake,
        observed=t,
        recovered=lambda: recovered_after(
            "o/r", ".github/workflows/release.yml", "retire-merged", t, 12, fake
        ),
    )
    assert fake.verbs() == [], fake.calls

    fake = RunGh([old, other], {17: {"body": "", "comments": []}})
    newer = (t + timedelta(hours=1)).isoformat()
    report("o/r", old["title"], [], "run", fake, observed=parse_time(newer))
    assert fake.verbs() == ["view", "close"], fake.calls

    startup = {
        "number": 19,
        "title": "Release startup (run 12) failed on schedule",
        "author": {"login": BOT},
        "createdAt": earlier,
    }
    fake = RunGh(
        [startup], {19: {"body": f"<!-- schedule-watch-observed: {earlier} -->", "comments": []}}
    )
    report_run(
        "o/r", ".github/workflows/release.yml", "failure", 12, 2, "run", "title", stamp, fake
    )
    assert any(c[1:3] == ("close", "19") for c in fake.calls), fake.calls

    class DirectGh(FakeGh):
        def __init__(self, event, success_start):
            super().__init__()
            self.event, self.success_start = event, success_start

        def __call__(self, *args):
            if args[0] == "api":
                return json.dumps(
                    [
                        {
                            "workflow_runs": [
                                {
                                    "id": 23,
                                    "head_branch": "main",
                                    "head_repository": {"full_name": "o/r"},
                                    "updated_at": (t + timedelta(hours=2)).isoformat(),
                                    "run_started_at": self.success_start,
                                    "display_title": "repro-regression",
                                    "event": self.event,
                                    "conclusion": "success",
                                }
                            ]
                        }
                    ]
                )
            return super().__call__(*args)

    # Push runs omit the scheduled drift step, and success during an
    # eventually failing run must not count as later recovery either.
    for event, success_start in [("push", newer), ("workflow_dispatch", earlier)]:
        fake = DirectGh(event, success_start)
        report_run(
            "o/r",
            ".github/workflows/repro-regression.yml",
            "failure",
            12,
            1,
            "run",
            "repro-regression",
            (t - timedelta(hours=2)).isoformat(),
            fake,
            finished=stamp,
        )
        assert fake.verbs() == ["create"], fake.calls
    fake = DirectGh("workflow_dispatch", newer)
    report_run(
        "o/r",
        ".github/workflows/repro-regression.yml",
        "failure",
        12,
        1,
        "run",
        "repro-regression",
        earlier,
        fake,
        finished=stamp,
    )
    assert fake.verbs() == [], fake.calls

    class PendingGh(RunGh):
        def __call__(self, *args):
            if (
                args[0] == "api"
                and args[-1] == "repos/o/r/actions/runs/12/attempts/2/jobs?per_page=100"
            ):
                return json.dumps(
                    [
                        {
                            "jobs": [
                                {
                                    "name": "Update release PR or create release",
                                    "conclusion": "cancelled",
                                    "steps": [],
                                }
                            ]
                        }
                    ]
                )
            return super().__call__(*args)

    fake = PendingGh(
        [startup], {19: {"body": f"<!-- schedule-watch-observed: {earlier} -->", "comments": []}}
    )
    report_run(
        "o/r", ".github/workflows/release.yml", "cancelled", 12, 2, "run", "title", stamp, fake
    )
    assert fake.verbs() == [], fake.calls

    class FailingGh(RunGh):
        def __call__(self, *args):
            if args[:2] == ("issue", "create") and any(
                "retire-merged failed" in arg for arg in args
            ):
                raise subprocess.CalledProcessError(1, args)
            return super().__call__(*args)

    fake = FailingGh()
    try:
        report_run(
            "o/r", ".github/workflows/release.yml", "failure", 12, 2, "run", "title", stamp, fake
        )
    except RuntimeError as exc:
        assert "retire-merged" in str(exc)
    else:
        raise AssertionError("Reporter failure must fail the job")
    assert any("Dependabot auto-merge (run 12) failed" in arg for c in fake.calls for arg in c)

    title = "Scheduled workflows did not run"
    mine = {"number": 7, "title": title, "author": {"login": BOT}}
    other = {"number": 8, "title": title, "author": {"login": "someone"}}
    fake = FakeGh([other])
    report("o/r", title, ["- x"], "run", fake)
    assert fake.verbs() == ["create"], fake.calls
    assert "--label=status: schedule-failure" in fake.calls[-1]
    fake = FakeGh([mine], {7: {"body": "Found by r:\n\n- x\n", "comments": [{"body": "- y"}]}})
    report("o/r", title, ["- x", "- y"], "run", fake)
    assert fake.verbs() == ["view"], fake.calls
    report("o/r", title, ["- x", "- z"], "run", fake)
    assert fake.verbs() == ["view", "view", "comment"], fake.calls
    assert "--body=Found by run:\n\n- z\n" in fake.calls[-1]
    fake = FakeGh([mine, other])
    report("o/r", title, [], "run", fake)
    assert fake.verbs() == ["close"] and fake.calls[-1][2] == "7", fake.calls
    print(f"schedule-watch ready: {len(found)} scheduled workflows found")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--self-test", action="store_true")
    sub = parser.add_subparsers(dest="command")
    watch = sub.add_parser("check", help="print one line per scheduled workflow that did not run")
    watch.add_argument("--repo", required=True)
    issue = sub.add_parser("report", help="open, comment on or close the Issue for stdin's lines")
    issue.add_argument("--repo", required=True)
    issue.add_argument("--title", required=True)
    issue.add_argument("--run-url", required=True)
    run = sub.add_parser("report-run", help="report each completed operation")
    run.add_argument("--repo", required=True)
    run.add_argument("--path", required=True)
    run.add_argument("--conclusion", required=True)
    run.add_argument("--title", required=True)
    run.add_argument("--started", required=True)
    run.add_argument("--finished", required=True)
    run.add_argument("--run-id", type=int, required=True)
    run.add_argument("--attempt", type=int, required=True)
    run.add_argument("--run-url", required=True)
    args = parser.parse_args()
    if args.self_test:
        self_test()
    elif args.command == "check":
        for line in check(args.repo, datetime.now(UTC)):
            print(line)
    elif args.command == "report-run":
        report_run(
            args.repo,
            args.path,
            args.conclusion,
            args.run_id,
            args.attempt,
            args.run_url,
            args.title,
            args.started,
            finished=args.finished,
        )
    elif args.command == "report":
        lines = [line for line in sys.stdin.read().splitlines() if line.strip()]
        report(args.repo, args.title, lines, args.run_url)
    else:
        parser.error("choose --self-test, check or report")


if __name__ == "__main__":
    main()
