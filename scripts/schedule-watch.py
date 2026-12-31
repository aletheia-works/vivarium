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


def report(repo, title, lines, run_url, call=gh):
    def issue(verb, *args):
        return call("issue", verb, *args, "--repo", repo)

    fields = "number,title,author"
    listed = json.loads(issue("list", "--state=open", f"--label={LABELS[-1]}", f"--json={fields}"))
    numbers = sorted(
        i["number"] for i in listed if i["title"] == title and i["author"]["login"] == BOT
    )
    if not lines:
        for number in numbers:
            issue(
                "close",
                str(number),
                "--reason=completed",
                f"--comment=Ran cleanly again: {run_url}",
            )
        return
    if not numbers:
        labels = [f"--label={label}" for label in LABELS]
        body = f"Found by {run_url}:\n\n" + "\n".join(lines) + "\n"
        issue("create", f"--title={title}", f"--body={body}", *labels)
        return
    for number in numbers:
        view = json.loads(issue("view", str(number), "--json=body,comments"))
        seen = {
            line
            for text in [view["body"], *(c["body"] for c in view["comments"])]
            for line in text.splitlines()
        }
        new = [line for line in lines if line not in seen]
        if new:
            body = f"Found by {run_url}:\n\n" + "\n".join(new) + "\n"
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


def release_reports(jobs, run_url):
    grouped = {}
    for job in jobs:
        conclusion = job["conclusion"]
        if conclusion == "skipped":
            continue
        name = job["name"]
        operation = RELEASE_OPERATIONS.get(name.split(" / ", 1)[0])
        if operation is None:
            # Unexpected new job names must not silently lose failure reports.
            operation = "Release (unmapped job)"
        if (
            conclusion == "success"
            and operation == "Dependabot auto-merge"
            and not any(
                step["name"] == "Enable squash auto-merge" and step["conclusion"] == "success"
                for step in job.get("steps", [])
            )
        ):
            # An unrelated or stale signal did not attempt auto-merge.
            continue
        failures = grouped.setdefault(operation, [])
        if conclusion != "success":
            failures.append(f"- `{name}` {conclusion}: {job.get('html_url') or run_url}")
    return grouped


def report_run(repo, path, conclusion, run_id, attempt, run_url, call=gh):
    if path == ".github/workflows/release.yml":
        pages = json.loads(
            call(
                "api",
                "--paginate",
                "--slurp",
                f"repos/{repo}/actions/runs/{run_id}/attempts/{attempt}/jobs?per_page=100",
            )
        )
        jobs = [job for page in pages for job in page["jobs"]]
        for operation, failures in release_reports(jobs, run_url).items():
            report(repo, f"{operation} failed on schedule", failures, run_url, call)
        if not jobs and conclusion in {"failure", "timed_out"}:
            report(
                repo, "Release failed on schedule", [f"- {conclusion}: {run_url}"], run_url, call
            )
        # Skipped signals must not close unrelated operation failures.
        return
    # API name can contain run-name rather than the stable workflow name.
    name = Path(path).stem
    if conclusion not in {"success", "failure", "timed_out"}:
        return
    lines = [] if conclusion == "success" else [f"- `{name}` {conclusion}: {run_url}"]
    report(repo, f"{name} failed on schedule", lines, run_url, call)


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
        release_problems("api", [cron_a, cron_b], active, t, release_history([ran_a, ran_b])) == []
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

    jobs = [
        {"name": "retire-merged / list tracked pull requests", "conclusion": "success"},
        {"name": "retire-merged / retire jj", "conclusion": "failure", "html_url": "job"},
        {"name": "formicarium-bump / bump the formicarium pin", "conclusion": "success"},
        {"name": "Enable Dependabot auto-merge", "conclusion": "cancelled"},
        {"name": "Accept fixed guest release", "conclusion": "skipped"},
    ]
    assert release_reports(jobs, "run") == {
        "retire-merged": ["- `retire-merged / retire jj` failure: job"],
        "formicarium-bump": [],
        "Dependabot auto-merge": ["- `Enable Dependabot auto-merge` cancelled: run"],
    }
    assert release_reports(
        [{"name": "Accept fixed guest release", "conclusion": "success"}], "run"
    ) == {"fixed-guest-accept": []}
    assert (
        release_reports([{"name": "Enable Dependabot auto-merge", "conclusion": "skipped"}], "run")
        == {}
    )
    assert release_reports(
        [{"name": "upstream-bump / bump tool baseline", "conclusion": "success"}], "run"
    ) == {"upstream-bump": []}
    assert release_reports(
        [{"name": "Accept fixed guest release", "conclusion": "failure"}], "run"
    ) == {"fixed-guest-accept": ["- `Accept fixed guest release` failure: run"]}

    assert (
        release_reports(
            [
                {
                    "name": "Enable Dependabot auto-merge",
                    "conclusion": "success",
                    "steps": [{"name": "Enable squash auto-merge", "conclusion": "skipped"}],
                }
            ],
            "run",
        )
        == {}
    )
    assert release_reports(
        [
            {
                "name": "Enable Dependabot auto-merge",
                "conclusion": "success",
                "steps": [{"name": "Enable squash auto-merge", "conclusion": "success"}],
            }
        ],
        "run",
    ) == {"Dependabot auto-merge": []}

    class RunGh(FakeGh):
        def __call__(self, *args):
            if args[0] == "api":
                assert args[-1] == "repos/o/r/actions/runs/12/attempts/2/jobs?per_page=100"
                return json.dumps([{"jobs": jobs[:3]}, {"jobs": jobs[3:]}])
            return super().__call__(*args)

    fake = RunGh(
        [
            {
                "number": 17,
                "title": "formicarium-bump failed on schedule",
                "author": {"login": BOT},
            },
            {
                "number": 18,
                "title": "fixed-guest-accept failed on schedule",
                "author": {"login": BOT},
            },
        ]
    )
    report_run("o/r", ".github/workflows/release.yml", "failure", 12, 2, "run", fake)
    assert fake.verbs() == ["create", "close", "create"], fake.calls
    assert any(c[1:3] == ("close", "17") for c in fake.calls)
    assert not any(c[1:3] == ("close", "18") for c in fake.calls)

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
        report_run(args.repo, args.path, args.conclusion, args.run_id, args.attempt, args.run_url)
    elif args.command == "report":
        lines = [line for line in sys.stdin.read().splitlines() if line.strip()]
        report(args.repo, args.title, lines, args.run_url)
    else:
        parser.error("choose --self-test, check or report")


if __name__ == "__main__":
    main()
