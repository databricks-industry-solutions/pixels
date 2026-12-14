"""
Watch a Pixels install-job run and summarize per-task results.

Prints one line per task state change while waiting. When the run finishes
(or right away with --once), it prints a JSON summary. For failed tasks the
summary includes the notebook error and the tail of the trace, ready for
triage.

Usage:
    python scripts/validate/watch_install.py --profile MY_FEVM [--run-id 123] [--once] [--poll 60]

Without --run-id the script uses the latest run of the job whose name ends in
"Pixels Install". Exit codes: 0 = SUCCESS, 1 = failed or other terminal state,
2 = still running (only with --once).
"""

import argparse
import json
import sys
import time

from databricks.sdk import WorkspaceClient
from databricks.sdk.errors.base import DatabricksError

INSTALL_JOB_SUFFIX = "Pixels Install"
TERMINAL = {"TERMINATED", "SKIPPED", "INTERNAL_ERROR"}


def latest_run_id(ws: WorkspaceClient) -> int:
    jobs = [
        j
        for j in ws.jobs.list()
        if j.settings and (j.settings.name or "").endswith(INSTALL_JOB_SUFFIX)
    ]
    if not jobs:
        raise SystemExit(f"no job ending in '{INSTALL_JOB_SUFFIX}'")
    runs = list(ws.jobs.list_runs(job_id=jobs[0].job_id, limit=1))
    if not runs:
        raise SystemExit(f"job {jobs[0].job_id} has no runs")
    return runs[0].run_id


def _state(obj) -> tuple:
    s = obj.state
    life = s.life_cycle_state.value if s and s.life_cycle_state else "UNKNOWN"
    res = s.result_state.value if s and s.result_state else ""
    return life, res


def summarize(ws: WorkspaceClient, run) -> dict:
    tasks = []
    for t in run.tasks or []:
        life, res = _state(t)
        entry = {
            "task": t.task_key,
            "state": res or life,
            "attempt": t.attempt_number,
            "minutes": round((t.execution_duration or 0) / 60000, 1),
            "run_page_url": t.run_page_url,
        }
        if res in ("FAILED", "TIMEDOUT", "CANCELED") or life == "INTERNAL_ERROR":
            try:
                out = ws.jobs.get_run_output(t.run_id)
                entry["error"] = (out.error or "")[:1000]
                entry["error_trace_tail"] = (out.error_trace or "")[-3000:]
            except DatabricksError as e:
                entry["error"] = f"could not fetch output: {str(e)[:200]}"
            entry["state_message"] = t.state.state_message if t.state else ""
        tasks.append(entry)
    life, res = _state(run)
    return {
        "run_id": run.run_id,
        "run_page_url": run.run_page_url,
        "life_cycle_state": life,
        "result_state": res,
        "tasks": tasks,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Watch the Pixels install job run")
    parser.add_argument("--profile", required=True)
    parser.add_argument("--run-id", type=int)
    parser.add_argument("--once", action="store_true", help="Print current status and exit")
    parser.add_argument("--poll", type=int, default=60, help="Seconds between polls")
    args = parser.parse_args()

    ws = WorkspaceClient(profile=args.profile)
    run_id = args.run_id or latest_run_id(ws)
    seen: dict = {}

    while True:
        run = ws.jobs.get_run(run_id)
        for t in run.tasks or []:
            life, res = _state(t)
            state = res or life
            if seen.get(t.task_key) != state:
                seen[t.task_key] = state
                print(f"{time.strftime('%H:%M:%S')} {t.task_key:<22} {state}", flush=True)
        life, _ = _state(run)
        if life in TERMINAL or args.once:
            break
        time.sleep(args.poll)

    summary = summarize(ws, run)
    print(json.dumps(summary, indent=2))
    if summary["life_cycle_state"] not in TERMINAL:
        return 2
    return 0 if summary["result_state"] == "SUCCESS" else 1


if __name__ == "__main__":
    sys.exit(main())
