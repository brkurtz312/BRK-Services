#!/usr/bin/env python3
"""
BRK Services GitHub monitors (replaces the Perplexity scheduled tasks).

  python brk_monitor.py actions   # Task 1: failed GitHub Actions runs
  python brk_monitor.py sync      # Task 2: Replit -> GitHub sync health

Standard library only. Configuration via environment variables:
  BRK_GITHUB_PAT   classic PAT with repo + workflow scopes (required)
  SLACK_BOT_TOKEN  Slack bot token with chat:write (required to post)
  POST_TO_SLACK    "true" to post alerts, anything else = dry run (default true)
  FAIL_ON_ALERT    "true" to exit 1 after posting an alert, so GitHub emails you
                   (stands in for the old in-app notification; default true)
  SKIP_TIME_GATE   "true" to run the sync check outside 7 AM CT weekdays
  STATE_DIR        where state JSON lives between runs (default .monitor-state)
"""
import base64
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

# ---------------------------------------------------------------- config ----
OWNER = "brkurtz312"
ALL_REPOS = [
    "call-scheduler",
    "Pregnancy-AI-Assistant",
    "Womens-Surgery-Assistant",
    "BRK-Services",        # slug assumed; handoff didn't give it
    "Surgery-Validation",  # slug assumed; handoff didn't give it
]
# Replit-synced repos. stale_informational: staleness is listed but never
# triggers an alert on its own (Women's Surgery sees infrequent pushes).
SYNC_REPOS = {
    "call-scheduler": {"stale_informational": False},
    "Pregnancy-AI-Assistant": {"stale_informational": False},
    "Womens-Surgery-Assistant": {"stale_informational": True},
}
SYNC_CHANNEL = "C0BDLUWKCSE"     # BRK Services channel
ACTIONS_CHANNEL = "C0BDME2HQHY"  # GitHub activity/failures channel
STALE_HOURS = 72
FIRST_RUN_LOOKBACK_HOURS = 16    # matches the old monitor's window
QUERY_WINDOW_DAYS = 3            # later runs: dedupe by run ID within this window
REMIND_DAYS = 7                  # re-alert on still-open sync issues this often
MAX_FAILURES_LISTED = 15
FAILED_CONCLUSIONS = {"failure", "timed_out", "startup_failure"}
CENTRAL = ZoneInfo("America/Chicago")

FIX_STEPS = (
    "*Fix steps*\n"
    "1. Go to github.com/settings/tokens and verify/regenerate the PAT with `repo` + `workflow` scopes.\n"
    "2. Update `GITHUB_TOKEN` in Replit Secrets for each affected project "
    "(and `BRK_GITHUB_PAT` in the BRK-Services Actions secrets if this monitor shares that PAT).\n"
    "3. Run `bash scripts/sync-to-github.sh` in each Replit Shell to confirm sync works.\n"
    "Missing `--force`: add it to the `git push` line in `scripts/sync-to-github.sh`."
)

TOKEN = os.environ.get("BRK_GITHUB_PAT", "")
SLACK_TOKEN = os.environ.get("SLACK_BOT_TOKEN", "")
POST = os.environ.get("POST_TO_SLACK", "true").lower() == "true"
FAIL_ON_ALERT = os.environ.get("FAIL_ON_ALERT", "true").lower() == "true"
SKIP_TIME_GATE = os.environ.get("SKIP_TIME_GATE", "false").lower() == "true"
STATE_DIR = os.environ.get("STATE_DIR", ".monitor-state")


# --------------------------------------------------------------- helpers ----
def utcnow():
    return datetime.now(timezone.utc)


def iso(dt):
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def gh(path):
    """GET from the GitHub API. Returns (status, headers, body_bytes)."""
    url = path if path.startswith("http") else "https://api.github.com" + path
    req = urllib.request.Request(url, headers={
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "brk-monitor",
    })
    if TOKEN:
        # Unredirected so the PAT isn't forwarded to log-storage redirects.
        req.add_unredirected_header("Authorization", f"Bearer {TOKEN}")
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status, r.headers, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.headers, e.read()
    except urllib.error.URLError as e:
        return 0, None, str(e.reason).encode()


def gh_json(path):
    status, headers, body = gh(path)
    try:
        data = json.loads(body) if body else None
    except ValueError:
        data = None
    return status, headers, data


def describe_http_error(status, headers):
    if status == 0:
        return "network error reaching api.github.com"
    if status == 401:
        return "HTTP 401 — PAT invalid or expired"
    if status == 403:
        if headers is not None and headers.get("X-RateLimit-Remaining") == "0":
            return "HTTP 403 — API rate limit exhausted"
        return "HTTP 403 — PAT lacks access or is blocked"
    if status == 404:
        return "HTTP 404 — not found (or PAT can't see it)"
    return f"HTTP {status}"


def load_state(name):
    try:
        with open(os.path.join(STATE_DIR, f"{name}.json")) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_state(name, state):
    os.makedirs(STATE_DIR, exist_ok=True)
    with open(os.path.join(STATE_DIR, f"{name}.json"), "w") as f:
        json.dump(state, f, indent=2)


def write_summary(lines):
    text = "\n".join(lines)
    print(text)
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a") as f:
            f.write("```\n" + text + "\n```\n")


def slack(channel, text):
    """Post to Slack. Returns True on success (or dry run)."""
    if not POST:
        print(f"\n[dry run — would post to {channel}]\n{text}\n")
        return True
    if not SLACK_TOKEN:
        print("SLACK_BOT_TOKEN not set; cannot post alert.", file=sys.stderr)
        return False
    req = urllib.request.Request(
        "https://slack.com/api/chat.postMessage",
        data=json.dumps({"channel": channel, "text": text,
                         "unfurl_links": False, "mrkdwn": True}).encode(),
        headers={"Content-Type": "application/json; charset=utf-8",
                 "Authorization": f"Bearer {SLACK_TOKEN}"},
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            resp = json.loads(r.read())
    except (urllib.error.URLError, ValueError) as e:
        print(f"Slack post failed: {e}", file=sys.stderr)
        return False
    if not resp.get("ok"):
        print(f"Slack post failed: {resp.get('error')}", file=sys.stderr)
        return False
    return True


# ------------------------------------------------- Task 1: Actions monitor ----
def list_completed_runs(repo, since):
    created = urllib.parse.quote(f">={iso(since)}")
    runs = []
    for page in range(1, 6):
        status, headers, data = gh_json(
            f"/repos/{OWNER}/{repo}/actions/runs"
            f"?status=completed&created={created}&per_page=100&page={page}")
        if status != 200:
            return None, describe_http_error(status, headers)
        batch = (data or {}).get("workflow_runs", [])
        runs.extend(batch)
        if len(batch) < 100:
            break
    return runs, None


def log_snippet(repo, run, max_lines=12):
    """Tail of the first failed job's log, timestamps stripped."""
    status, _, data = gh_json(run["jobs_url"].replace("https://api.github.com", ""))
    if status != 200:
        return ""
    failed = [j for j in (data or {}).get("jobs", [])
              if j.get("conclusion") in FAILED_CONCLUSIONS]
    if not failed:
        return ""
    job = failed[0]
    steps = [s["name"] for s in job.get("steps", [])
             if s.get("conclusion") in FAILED_CONCLUSIONS]
    header = f"job `{job['name']}`" + (f", step `{steps[0]}`" if steps else "")
    status, _, body = gh(f"/repos/{OWNER}/{repo}/actions/jobs/{job['id']}/logs")
    if status != 200 or not body:
        return header
    lines = body.decode("utf-8", "replace").splitlines()
    tail = [ln.split(" ", 1)[1] if ln[:4].isdigit() and " " in ln else ln
            for ln in lines if ln.strip()][-max_lines:]
    snippet = "\n".join(tail)[-1200:].replace("```", "'''")
    return f"{header}\n```{snippet}```"


def run_actions():
    state = load_state("actions")
    now = utcnow()
    first_run = "last_run" not in state
    since = now - (timedelta(hours=FIRST_RUN_LOOKBACK_HOURS) if first_run
                   else timedelta(days=QUERY_WINDOW_DAYS))
    seen = set(state.get("seen_failed_ids", []))
    own_repo = os.environ.get("GITHUB_REPOSITORY", "").lower()
    own_wf = os.environ.get("GITHUB_WORKFLOW", "")

    summary = [f"BRK Actions Monitor — {iso(now)} (runs since {iso(since)})"]
    new_failures, errors = [], []
    for repo in ALL_REPOS:
        runs, err = list_completed_runs(repo, since)
        if err:
            errors.append(f"`{repo}`: {err}")
            summary.append(f"{repo}: ERROR {err}")
            continue
        # Don't report this monitor's own red runs back to itself.
        runs = [r for r in runs if not (f"{OWNER}/{repo}".lower() == own_repo
                                        and r.get("name") == own_wf)]
        failed = [r for r in runs if r.get("conclusion") in FAILED_CONCLUSIONS]
        new = [r for r in failed if r["id"] not in seen]
        summary.append(f"{repo}: {len(runs)} completed runs, "
                       f"{len(failed)} failed, {len(new)} new failures")
        for r in new:
            new_failures.append((repo, r))
            seen.add(r["id"])
    write_summary(summary)

    alerted, post_ok = False, True
    if new_failures:
        parts = [f":x: *BRK GitHub Actions — {len(new_failures)} new failed run(s)*"]
        for repo, r in new_failures[:MAX_FAILURES_LISTED]:
            parts.append(
                f"\n*{repo}* · {r.get('name')} · `{r.get('head_branch')}` · "
                f"{r.get('conclusion')}\n<{r['html_url']}|Run #{r.get('run_number')}>")
            snip = log_snippet(repo, r)
            if snip:
                parts.append(snip)
        if len(new_failures) > MAX_FAILURES_LISTED:
            parts.append(f"\n…and {len(new_failures) - MAX_FAILURES_LISTED} more.")
        post_ok &= slack(ACTIONS_CHANNEL, "\n".join(parts))
        alerted = True

    # Report API errors only when they change, so an outage isn't spammed daily.
    if errors and sorted(errors) != state.get("last_errors"):
        msg = (":warning: *BRK Actions Monitor couldn't check some repos*\n"
               + "\n".join(f"• {e}" for e in errors))
        if any("401" in e or "403" in e or "404" in e for e in errors):
            msg += "\n\n" + FIX_STEPS
        post_ok &= slack(ACTIONS_CHANNEL, msg)
        alerted = True

    state.update({
        "last_run": iso(now),
        "seen_failed_ids": sorted(seen)[-1000:],
        "last_errors": sorted(errors),
    })
    save_state("actions", state)
    return alerted, post_ok


# ---------------------------------------------------- Task 2: Sync monitor ----
def check_token(issues):
    status, headers, data = gh_json("/user")
    if status != 200:
        issues["token:auth"] = {
            "text": f"PAT check failed: {describe_http_error(status, headers)}. "
                    "All repo checks skipped.", "info": False, "always": True}
        return False, "FAILED"
    scopes = headers.get("X-OAuth-Scopes") if headers is not None else None
    login = (data or {}).get("login", "?")
    if scopes is None:
        return True, f"OK as {login} (fine-grained token: scopes not reported)"
    have = {s.strip() for s in scopes.split(",") if s.strip()}
    missing = {"repo", "workflow"} - have
    if missing:
        issues["token:scopes"] = {
            "text": f"PAT is missing scope(s): {', '.join(sorted(missing))}",
            "info": False, "always": True}
    return True, f"OK as {login}, scopes: {scopes or '(none)'}"


def check_repo(repo, cfg, issues, now):
    base = f"/repos/{OWNER}/{repo}"
    lines = []
    status, headers, _ = gh_json(base)
    if status != 200:
        issues[f"{repo}:repo"] = {
            "text": f"`{repo}`: repo not reachable ({describe_http_error(status, headers)})",
            "info": False}
        return [f"{repo}: repo NOT reachable ({status})"]
    lines.append(f"{repo}: repo reachable")

    status, headers, data = gh_json(f"{base}/commits/main")
    if status != 200:
        issues[f"{repo}:main"] = {
            "text": f"`{repo}`: main commits not reachable ({describe_http_error(status, headers)})",
            "info": False}
        lines.append(f"  main: NOT reachable ({status})")
    else:
        when = parse_iso(data["commit"]["committer"]["date"])
        age_h = (now - when).total_seconds() / 3600
        lines.append(f"  main: last commit {iso(when)} ({age_h:.0f}h ago)")
        if age_h > STALE_HOURS:
            issues[f"{repo}:stale"] = {
                "text": f"`{repo}`: main is stale — last commit "
                        f"{when.strftime('%Y-%m-%d %H:%M')} UTC ({age_h / 24:.0f} days)",
                "info": cfg["stale_informational"]}

    status, headers, data = gh_json(f"{base}/contents/scripts/sync-to-github.sh?ref=main")
    if status == 404:
        issues[f"{repo}:sync-missing"] = {
            "text": f"`{repo}`: scripts/sync-to-github.sh is missing", "info": False}
        lines.append("  sync-to-github.sh: MISSING")
    elif status != 200:
        issues[f"{repo}:sync-unreadable"] = {
            "text": f"`{repo}`: couldn't read sync-to-github.sh "
                    f"({describe_http_error(status, headers)})", "info": False}
        lines.append(f"  sync-to-github.sh: unreadable ({status})")
    else:
        content = base64.b64decode(data.get("content", "")).decode("utf-8", "replace")
        has_force = "--force" in content
        lines.append(f"  sync-to-github.sh: present, --force {'yes' if has_force else 'NO'}")
        if not has_force:
            issues[f"{repo}:no-force"] = {
                "text": f"`{repo}`: scripts/sync-to-github.sh is missing the `--force` flag",
                "info": False}

    status, headers, _ = gh_json(f"{base}/contents/scripts/post-merge.sh?ref=main")
    if status != 200:
        issues[f"{repo}:post-merge"] = {
            "text": f"`{repo}`: scripts/post-merge.sh "
                    + ("is missing" if status == 404
                       else f"unreadable ({describe_http_error(status, headers)})"),
            "info": False}
        lines.append(f"  post-merge.sh: {'MISSING' if status == 404 else status}")
    else:
        lines.append("  post-merge.sh: present")
    return lines


def run_sync():
    state = load_state("sync")
    now = utcnow()
    local = now.astimezone(CENTRAL)
    if not SKIP_TIME_GATE:
        # Two UTC crons cover CDT and CST; only the one landing at 7 AM CT runs.
        if local.weekday() >= 5 or local.hour != 7:
            print(f"Not 7 AM CT on a weekday ({local:%a %H:%M %Z}); skipping.")
            return False, True
        if state.get("last_sync_date") == local.date().isoformat():
            print("Sync check already ran today; skipping.")
            return False, True

    issues = {}
    ok, token_line = check_token(issues)
    summary = [f"BRK Sync Monitor — {local:%a %Y-%m-%d %H:%M %Z}", f"Token: {token_line}"]
    if ok:
        for repo, cfg in SYNC_REPOS.items():
            summary += check_repo(repo, cfg, issues, now)
    write_summary(summary)

    # Diff against last run.
    prev = state.get("open_issues", {})
    new_keys = [k for k in issues if k not in prev and not issues[k]["info"]]
    resolved = [k for k in prev if k not in issues and not prev[k].get("info")]
    always = [k for k in issues if issues[k].get("always") and k not in new_keys]
    due = [k for k in issues
           if k in prev and k not in always and not issues[k]["info"]
           and (now - parse_iso(prev[k]["last_alerted"])).days >= REMIND_DAYS]
    info = [k for k in issues if issues[k]["info"]]

    alerted, post_ok = False, True
    if new_keys or always or due:
        parts = [":rotating_light: *BRK GitHub Sync Alert*"]
        if new_keys or always:
            parts.append("*New / blocking*\n" + "\n".join(
                f"• {issues[k]['text']}" for k in new_keys + always))
        if due:
            parts.append(f"*Still open (reminder every {REMIND_DAYS} days)*\n" + "\n".join(
                f"• {issues[k]['text']} — since {prev[k]['first_seen'][:10]}" for k in due))
        if resolved:
            parts.append("*Resolved since last check*\n" + "\n".join(
                f"• {prev[k]['text']}" for k in resolved))
        if info:
            parts.append("*Informational*\n" + "\n".join(
                f"• {issues[k]['text']}" for k in info))
        parts.append(FIX_STEPS)
        post_ok = slack(SYNC_CHANNEL, "\n\n".join(parts))
        alerted = True
    elif resolved:
        post_ok = slack(SYNC_CHANNEL, ":white_check_mark: *BRK GitHub Sync — resolved*\n"
                        + "\n".join(f"• {prev[k]['text']}" for k in resolved))

    alerted_now = set(new_keys + always + due) if alerted else set()
    state["open_issues"] = {
        k: {
            "text": v["text"],
            "info": v["info"],
            "first_seen": prev.get(k, {}).get("first_seen", iso(now)),
            "last_alerted": iso(now) if k in alerted_now
                            else prev.get(k, {}).get("last_alerted", iso(now)),
        }
        for k, v in issues.items()
    }
    state["last_run"] = iso(now)
    if not SKIP_TIME_GATE:
        state["last_sync_date"] = local.date().isoformat()
    save_state("sync", state)
    return alerted, post_ok


# ------------------------------------------------------------------ main ----
def main():
    mode = sys.argv[1] if len(sys.argv) > 1 else ""
    if mode not in ("actions", "sync"):
        sys.exit("usage: brk_monitor.py actions|sync")
    if not TOKEN:
        print("BRK_GITHUB_PAT is not set.", file=sys.stderr)
    alerted, post_ok = run_actions() if mode == "actions" else run_sync()
    if not post_ok:
        sys.exit(2)
    if alerted and FAIL_ON_ALERT and POST:
        sys.exit(1)


if __name__ == "__main__":
    main()
