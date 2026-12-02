#!/usr/bin/env python3
"""
jira_prs.py - Step 1: list the pull requests linked to a Jira ticket.

For a Jira ticket it prints a table of the linked Stash/Bitbucket PRs:
which repo, from which branch, merged into which branch, and the status.
By default only PRs that are MERGED into develop or release/rc106 are shown.

Only the Python standard library is used (3.8+).

Configuration (every value can be set by env var; CLI flags override env)
-------------------------------------------------------------------------
Credentials (env only, so they never land in shell history):
  JIRA_TOKEN       Personal access token (Bearer)        -- preferred
  JIRA_USER / JIRA_PASSWORD   Basic auth, used if no token
  JIRA_CONFIG_FILE | --config         | ./config.json if present
                   config.json {"saltKey": "<base64 of user:password>"}, used only when
                   JIRA_TOKEN is not set (same convention as the existing Jira scripts).

Settings (env var  |  CLI flag            | default):
  JIRA_BASE_URL    | --base-url           | (required)  e.g. https://jira.company.com
  JIRA_APP_TYPES   | --app-types          | stash       dev-status application type(s), comma separated
  PR_STATUS        | --status             | MERGED      MERGED, OPEN, DECLINED, or ALL (comma separated ok)
  PR_BRANCHES      | --branches           | develop,release/rc106
                                                         destination branches; globs ok (release/*); '*' = any
  JIRA_CA_BUNDLE   | --ca-bundle          | certifi/system CA bundle
  JIRA_INSECURE    | --insecure           | false       skip TLS verification (last resort)
  JIRA_TIMEOUT     | --timeout            | 90          seconds per request
  JIRA_RETRIES     | --retries            | 3           retries on 429/502/503/504 and network errors
  OUTPUT_FORMAT    | --format             | table       table | json | csv
                   | --no-urls            |             hide the PR URL column (shown by default)
                   | --debug              |             print requests (never credentials) to stderr

Exit codes: 0 = PRs found, 1 = error, 2 = no PRs matched the filters.

Examples:
  export JIRA_BASE_URL=https://jira.company.com JIRA_TOKEN=xxxx
  ./jira_prs.py PROJ-123
  ./jira_prs.py PROJ-123 --branches 'develop,release/*' --status ALL
  ./jira_prs.py PROJ-123 --format json
"""

import argparse
import base64
import csv
import fnmatch
import json
import os
import re
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from dataclasses import asdict, dataclass

try:  # certifi is optional; fall back to the system CA store
    import certifi
except ImportError:  # pragma: no cover
    certifi = None

RETRY_STATUS = (429, 502, 503, 504)
TICKET_RE = re.compile(r"^[A-Z][A-Z0-9_]+-\d+$")
# https://stash/projects/PROJ/repos/my-repo/pull-requests/42  (also /users/<u>/repos/...)
PR_URL_RE = re.compile(r"/(?:projects|users)/([^/]+)/repos/([^/]+)/pull-requests/(\d+)")


class JiraError(Exception):
    pass


# --------------------------------------------------------------------------- #
# HTTP client
# --------------------------------------------------------------------------- #
class Jira:
    """Minimal Jira Server/DC client: Bearer PAT or Basic auth, retries, TLS options."""

    def __init__(self, base, token=None, user=None, password=None,
                 insecure=False, ca_bundle=None, timeout=90, retries=3, debug=False):
        self.base = base.rstrip("/")
        self.timeout = timeout
        self.retries = retries
        self.debug = debug
        self.headers = {"Accept": "application/json"}
        if token:
            self.headers["Authorization"] = "Bearer " + token
        elif user and password:
            raw = f"{user}:{password}".encode()
            self.headers["Authorization"] = "Basic " + base64.b64encode(raw).decode()
        else:
            raise JiraError("No credentials: set JIRA_TOKEN, or JIRA_USER+JIRA_PASSWORD, or provide config.json (--config).")

        if insecure:
            self.ctx = ssl._create_unverified_context()
        elif ca_bundle:
            self.ctx = ssl.create_default_context(cafile=ca_bundle)
        elif certifi:
            self.ctx = ssl.create_default_context(cafile=certifi.where())
        else:
            self.ctx = ssl.create_default_context()

    def get(self, path, params=None):
        """GET <base><path>?params and return parsed JSON. `path` includes the /rest/... prefix."""
        url = f"{self.base}{path}"
        if params:
            url += "?" + urllib.parse.urlencode(params)
        if self.debug:
            print("GET", url, file=sys.stderr)

        for attempt in range(self.retries + 1):
            last = attempt >= self.retries
            req = urllib.request.Request(url, headers=self.headers)
            try:
                with urllib.request.urlopen(req, timeout=self.timeout, context=self.ctx) as r:
                    return json.loads(r.read().decode("utf-8"))
            except urllib.error.HTTPError as e:
                body = e.read().decode("utf-8", "replace")[:400]
                if e.code in RETRY_STATUS and not last:
                    time.sleep(2 * (attempt + 1))
                    continue
                if e.code in (401, 403):
                    raise JiraError(f"Jira rejected the credentials or permissions "
                                    f"(HTTP {e.code}) for {path}. {body}")
                if e.code == 404:
                    raise JiraError(f"Not found (HTTP 404): {path}. {body}")
                raise JiraError(f"HTTP {e.code} for {path}: {body}")
            except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
                if not last:
                    time.sleep(2 * (attempt + 1))
                    continue
                raise JiraError(f"Cannot reach {self.base}: {e}")
            except json.JSONDecodeError:
                raise JiraError(f"Non-JSON response from {path} (wrong URL or SSO login page?)")
        raise JiraError("unreachable")  # pragma: no cover

    # -- API calls ---------------------------------------------------------- #
    def issue(self, key):
        return self.get(f"/rest/api/2/issue/{urllib.parse.quote(key)}",
                        {"fields": "summary,status"})

    def dev_status_prs(self, issue_id, app_type):
        data = self.get("/rest/dev-status/latest/issue/detail",
                        {"issueId": issue_id, "applicationType": app_type,
                         "dataType": "pullrequest"})
        prs = []
        for detail in data.get("detail", []) or []:
            prs.extend(detail.get("pullRequests", []) or [])
        return prs


def load_config_credentials(path):
    """Fallback: config.json {"saltKey": base64("user:password")}. Returns (None, None) if absent."""
    cfg = Path(path) if path else Path("config.json")
    if not cfg.is_file():
        return None, None
    try:
        salt = json.loads(cfg.read_text(encoding="utf-8"))["saltKey"]
        user, password = base64.b64decode(salt).decode().split(":", 1)
    except (KeyError, ValueError, json.JSONDecodeError) as e:
        raise JiraError(f"Cannot read credentials from {cfg}: expected {{\"saltKey\": base64(user:password)}} ({e})")
    return user, password


# --------------------------------------------------------------------------- #
# Model + filtering
# --------------------------------------------------------------------------- #
@dataclass
class PullRequest:
    ticket: str
    pr_id: str
    title: str
    status: str
    project: str       # Stash project key (parsed from PR URL)
    repo: str          # repo slug / name
    source_branch: str
    dest_branch: str
    author: str
    updated: str
    url: str


def clean_branch(name):
    name = name or ""
    return name[len("refs/heads/"):] if name.startswith("refs/heads/") else name


def to_pr(ticket, raw):
    url = raw.get("url", "") or ""
    m = PR_URL_RE.search(url)
    project, slug, num = (m.group(1), m.group(2), m.group(3)) if m else ("", "", "")
    pr_id = num or str(raw.get("id", "")).lstrip("#")
    return PullRequest(
        ticket=ticket,
        pr_id=pr_id,
        title=raw.get("name", "") or "",
        status=(raw.get("status") or "").upper(),
        project=project,
        repo=slug or raw.get("repositoryName", "") or "",
        source_branch=clean_branch((raw.get("source") or {}).get("branch")),
        dest_branch=clean_branch((raw.get("destination") or {}).get("branch")),
        author=((raw.get("author") or {}).get("name", "")) or "",
        updated=(raw.get("lastUpdate") or "")[:10],
        url=url,
    )


def csv_list(value):
    return [p.strip() for p in (value or "").split(",") if p.strip()]


def branch_matches(branch, patterns):
    return any(fnmatch.fnmatchcase(branch, p) for p in patterns)


def apply_filters(prs, statuses, branch_patterns):
    out = []
    for pr in prs:
        if "ALL" not in statuses and pr.status not in statuses:
            continue
        if branch_patterns and not branch_matches(pr.dest_branch, branch_patterns):
            continue
        out.append(pr)
    # de-duplicate (same PR can be returned by several app types), stable order
    seen, uniq = set(), []
    for pr in out:
        k = (pr.project, pr.repo, pr.pr_id)
        if k not in seen:
            seen.add(k)
            uniq.append(pr)
    return sorted(uniq, key=lambda p: (p.repo, p.dest_branch, int(p.pr_id) if p.pr_id.isdigit() else 0))


# --------------------------------------------------------------------------- #
# Output
# --------------------------------------------------------------------------- #
def render_table(prs, show_urls):
    cols = [("PR", "pr_id"), ("PROJECT", "project"), ("REPO", "repo"),
            ("FROM", "source_branch"), ("MERGED/TARGET", "dest_branch"),
            ("STATUS", "status"), ("AUTHOR", "author"), ("UPDATED", "updated")]
    if show_urls:
        cols.append(("URL", "url"))
    rows = [[getattr(p, attr) or "-" for _, attr in cols] for p in prs]
    widths = [max(len(h), *(len(r[i]) for r in rows)) for i, (h, _) in enumerate(cols)]
    line = "  ".join("-" * w for w in widths)
    fmt = lambda cells: "  ".join(c.ljust(w) for c, w in zip(cells, widths)).rstrip()
    return "\n".join([fmt([h for h, _ in cols]), line] + [fmt(r) for r in rows])


def render_csv(prs):
    w = csv.DictWriter(sys.stdout, fieldnames=list(PullRequest.__dataclass_fields__))
    w.writeheader()
    for p in prs:
        w.writerow(asdict(p))


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def env_bool(name):
    return os.environ.get(name, "").strip().lower() in ("1", "true", "yes", "on")


def parse_args(argv):
    e = os.environ.get
    p = argparse.ArgumentParser(
        description="List Stash PRs linked to a Jira ticket (repo, branches, status).",
        epilog="Credentials come from env: JIRA_TOKEN or JIRA_USER+JIRA_PASSWORD.")
    p.add_argument("ticket", help="Jira ticket key, e.g. PROJ-123")
    p.add_argument("--base-url", default=e("JIRA_BASE_URL"), help="Jira base URL [JIRA_BASE_URL]")
    p.add_argument("--app-types", default=e("JIRA_APP_TYPES", "stash"),
                   help="dev-status application types, comma separated [JIRA_APP_TYPES] (default: stash)")
    p.add_argument("--status", default=e("PR_STATUS", "MERGED"),
                   help="MERGED, OPEN, DECLINED or ALL; comma separated [PR_STATUS] (default: MERGED)")
    p.add_argument("--branches", default=e("PR_BRANCHES", "develop,release/rc106"),
                   help="destination branches, globs ok, '*' for any [PR_BRANCHES] "
                        "(default: develop,release/rc106)")
    p.add_argument("--format", choices=("table", "json", "csv"),
                   default=e("OUTPUT_FORMAT", "table"), help="output format [OUTPUT_FORMAT]")
    p.add_argument("--no-urls", action="store_true", help="hide the PR URL column in the table")
    p.add_argument("--ca-bundle", default=e("JIRA_CA_BUNDLE"), help="CA bundle file [JIRA_CA_BUNDLE]")
    p.add_argument("--insecure", action="store_true", default=env_bool("JIRA_INSECURE"),
                   help="skip TLS verification [JIRA_INSECURE]")
    p.add_argument("--timeout", type=int, default=int(e("JIRA_TIMEOUT", "90")),
                   help="request timeout seconds [JIRA_TIMEOUT]")
    p.add_argument("--retries", type=int, default=int(e("JIRA_RETRIES", "3")),
                   help="retries on transient errors [JIRA_RETRIES]")
    p.add_argument("--config", default=e("JIRA_CONFIG_FILE"),
                   help="config.json with a base64 \"saltKey\" (user:password), used when JIRA_TOKEN is "
                        "not set [JIRA_CONFIG_FILE]")
    p.add_argument("--debug", action="store_true", help="log requests to stderr")
    return p.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)
    ticket = args.ticket.strip().upper()
    if not TICKET_RE.match(ticket):
        sys.exit(f"error: '{args.ticket}' does not look like a Jira key (e.g. PROJ-123)")
    if not args.base_url:
        sys.exit("error: set JIRA_BASE_URL or pass --base-url")

    statuses = {s.upper() for s in csv_list(args.status)} or {"MERGED"}
    patterns = [] if args.branches.strip() in ("*", "") else csv_list(args.branches)

    try:
        token = os.environ.get("JIRA_TOKEN")
        user, password = os.environ.get("JIRA_USER"), os.environ.get("JIRA_PASSWORD")
        if not token and not (user and password):
            user, password = load_config_credentials(args.config)
        jira = Jira(args.base_url,
                    token=token, user=user, password=password,
                    insecure=args.insecure, ca_bundle=args.ca_bundle,
                    timeout=args.timeout, retries=args.retries, debug=args.debug)
        issue = jira.issue(ticket)
        fields = issue.get("fields", {})
        print(f"{ticket}: {fields.get('summary', '')}  "
              f"[{(fields.get('status') or {}).get('name', '?')}]", file=sys.stderr)

        raw_prs = []
        for app in csv_list(args.app_types):
            raw_prs.extend(jira.dev_status_prs(issue["id"], app))
    except JiraError as e:
        sys.exit(f"error: {e}")

    all_prs = [to_pr(ticket, r) for r in raw_prs]
    prs = apply_filters(all_prs, statuses, patterns)
    print(f"{len(all_prs)} PR(s) linked, {len(prs)} match "
          f"(status={','.join(sorted(statuses))}, branches={','.join(patterns) or '*'})",
          file=sys.stderr)

    if not prs:
        if not all_prs:
            print("hint: no PRs linked. Check the Jira<->Stash application link, "
                  "--app-types (stash/bitbucket), and that PR titles/branches contain the key.",
                  file=sys.stderr)
        return 2

    if args.format == "json":
        print(json.dumps([asdict(p) for p in prs], indent=2))
    elif args.format == "csv":
        render_csv(prs)
    else:
        print(render_table(prs, not args.no_urls))
    return 0


if __name__ == "__main__":
    sys.exit(main())
