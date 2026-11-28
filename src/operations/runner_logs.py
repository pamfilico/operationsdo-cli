"""A runner's own log, read on the box: which jobs it took, for which pipeline, and how each ended.

(The operations.do backend carries the same parser: backend/.../runners/services/runner_logs.py.
Keep the two identical — the CLI reads boxes it can SSH to, the backend the machines it manages.)

The GitLab API can be rate limited (429) exactly when you most want to watch a deploy. The
``gitlab-runner`` container logs every job it picks up and finishes, so reading it on the
droplet answers "what is running, where, and is it done?" without asking GitLab at all.

    log_command(since)   the shell command run on the box (colours stripped, only job lines)
    parse(text)          the lines -> one dict per job, newest first

A job's NAME (``build:backend``) and ``failure_reason`` appear on its FINAL line only, so a job that
is still running is known by its id, pipeline and project until it ends.

Example line (after colours are stripped)::

    2026-11-24T16:42:53.81Z Job succeeded   container_name=… duration_s=250.44 job=18329466201
        job-status=success pipeline_id=3109677810 project=83802658
        project_full_path=pamfilico/adsapp-suite/adsapp_monorepo runner_name=cirunner1
"""

from __future__ import annotations

import re
import shlex

#: ``30m``, ``2h``, ``1d``… — what ``docker logs --since`` takes, validated before it reaches a shell.
SINCE = re.compile(r"^\d{1,4}[smhd]$")
DEFAULT_SINCE = "1h"

_ANSI = re.compile(r"\x1b\[[0-9;]*m")
_PAIR = re.compile(r"([A-Za-z_][A-Za-z0-9_-]*)=(\S*)")
#: Never returned, whatever a runner logs.
_SECRET_KEYS = ("token", "runner_token", "password", "secret")


def valid_since(since: str | None) -> str:
    since = (since or DEFAULT_SINCE).strip()
    if not SINCE.match(since):
        raise ValueError("since must look like 30m, 2h or 1d")
    return since


#: Separates the runner log from the job journal in one SSH round trip.
JOURNAL_MARK = "#OPS-JOB-JOURNAL"
#: The journal on the host (runner_host.JOURNAL_DIR): one line per job, written by the job itself.
JOURNAL_PATH = "/var/log/gitlab-jobs/jobs.tsv"


def log_command(since: str, container: str = "gitlab-runner") -> str:
    """Only the lines that name a job; colours stripped on the box so less comes back. Then the
    tail of the job journal, which carries the job NAMES the runner log lacks."""
    # docker takes s/m/h but not d ("1d" fails, and the `|| true` hid it): days become hours
    if since.endswith("d"):
        since = f"{int(since[:-1]) * 24}h"
    return (f"docker logs --timestamps --since {shlex.quote(since)} {shlex.quote(container)} 2>&1"
            r" | sed -E 's/\x1b\[[0-9;]*m//g' | grep -E 'job=[0-9]+' || true;"
            # quoted: a bare `echo #…` is a shell COMMENT, which silently dropped the marker AND the tail
            f" echo {shlex.quote(JOURNAL_MARK)}; tail -n 5000 {JOURNAL_PATH} 2>/dev/null || true")


def parse_journal(text: str) -> dict[int, dict]:
    """job id -> {name, stage, ref, project, pipeline_id} from the journal's tab-separated lines."""
    out: dict[int, dict] = {}
    for line in (text or "").splitlines():
        parts = line.rstrip("\r\n").split("\t")
        if len(parts) < 7 or not parts[1].isdigit():
            continue
        _ts, job_id, pipeline_id, stage, project, ref, name = parts[:7]
        out[int(job_id)] = {"name": name or None, "stage": stage or None, "ref": ref or None,
                            "project": project or None,
                            "pipeline_id": int(pipeline_id) if pipeline_id.isdigit() else None}
    return out


def redact_line(line: str) -> str:
    """A raw log line with colours stripped and any token-like value hidden."""
    line = _ANSI.sub("", line)
    return re.sub(r"\b(" + "|".join(_SECRET_KEYS) + r")=\S+", r"\1=<hidden>", line, flags=re.I)


def _fields(rest: str) -> dict:
    out = {}
    for k, v in _PAIR.findall(rest):
        if k.lower() in _SECRET_KEYS:
            continue
        out[k] = v
    return out


def parse(text: str) -> list[dict]:
    """One dict per job: job_id, pipeline_id, project, runner, status (running / success /
    failed / canceled), started_at (when the runner received it), finished_at, duration_s.
    Newest first."""
    text, _, journal_text = (text or "").partition(JOURNAL_MARK)
    journal = parse_journal(journal_text)
    jobs: dict[str, dict] = {}
    for raw in (text or "").splitlines():
        line = _ANSI.sub("", raw).strip()
        if not line or "job=" not in line:
            continue
        stamp, _, rest = line.partition(" ")
        message = re.split(r"\s{2,}", rest, maxsplit=1)[0].strip()
        f = _fields(rest)
        job_id = f.get("job")
        if not job_id or not job_id.isdigit():
            continue
        job = jobs.setdefault(job_id, {"job_id": int(job_id), "pipeline_id": None, "project": None,
                                       "runner": None, "status": "running", "started_at": None,
                                       "finished_at": None, "duration_s": None,
                                       "name": None, "failure_reason": None})
        if f.get("pipeline_id", "").isdigit():
            job["pipeline_id"] = int(f["pipeline_id"])
        if f.get("project_full_path"):
            job["project"] = f["project_full_path"]
        elif f.get("repo_url") and not job["project"]:
            job["project"] = re.sub(r"^https?://[^/]+/|\.git$", "", f["repo_url"])
        if f.get("runner_name"):
            job["runner"] = f["runner_name"]
        if f.get("job_name"):
            job["name"] = f["job_name"]
        if f.get("failure_reason"):
            job["failure_reason"] = f["failure_reason"]
        if message.startswith("Checking for jobs... received") and not job["started_at"]:
            job["started_at"] = stamp
        # The end: "Job succeeded", "WARNING: Job failed: exit code 1", "…canceled", or the final
        # "Submitting job to coordinator...ok … job-status=failed". Any of them closes the job.
        final = f.get("job-status") if f.get("job-status") in ("success", "failed", "canceled") else None
        if "Job succeeded" in message:
            final = final or "success"
        elif "Job failed" in message:
            final = "canceled" if "cancel" in message.lower() else (final or "failed")
        elif "canceled" in message.lower() and "job" in message.lower():
            final = "canceled"
        if final:
            job["status"] = final
            job["finished_at"] = job["finished_at"] or stamp
            try:
                job["duration_s"] = round(float(f.get("duration_s")), 1)
            except (TypeError, ValueError):
                pass
        if not job["started_at"]:
            job["started_at"] = stamp
    for job in jobs.values():
        # Job name, stage and branch from the journal — present for every job run since the runner
        # was configured with the journal; None for older ones.
        j = journal.get(job["job_id"]) or {}
        # The runner logs job_name on a job's final line; the journal also covers running jobs.
        job["name"] = j.get("name") or job.get("name")
        job["stage"], job["ref"] = j.get("stage"), j.get("ref")
        job["project"] = job["project"] or j.get("project")
        job["pipeline_id"] = job["pipeline_id"] or j.get("pipeline_id")
    return sorted(jobs.values(), key=lambda j: j["started_at"] or "", reverse=True)
