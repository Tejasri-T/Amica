#!/usr/bin/env python3
"""Minimal zero-dependency GitHub PR helper using GitHub REST API v3.

Used as a fallback when neither GitHub MCP tools nor `gh` CLI are available.
Reads authentication from GITHUB_TOKEN, GH_TOKEN, or `git credential fill`.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any


def run_git(args: list[str], *, stdin_text: str | None = None) -> str:
    """Run a git command and return stripped stdout, raising RuntimeError on failure."""
    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"
    proc = subprocess.run(
        ["git", *args],
        input=stdin_text,
        text=True,
        capture_output=True,
        env=env,
        timeout=15,
    )
    if proc.returncode != 0:
        err = proc.stderr.strip() or proc.stdout.strip() or f"exit code {proc.returncode}"
        raise RuntimeError(f"git {' '.join(args)} failed: {err}")
    return proc.stdout.strip()


def parse_github_remote(remote_name: str = "origin") -> tuple[str, str]:
    """Extract (owner, repo) from the configured git remote URL."""
    url = run_git(["remote", "get-url", remote_name])
    patterns = [
        r"^https?://(?:[^@]+@)?github\.com/([^/]+)/([^/]+?)(?:\.git)?/?$",
        r"^git@github\.com:([^/]+)/([^/]+?)(?:\.git)?$",
        r"^ssh://git@github\.com/([^/]+)/([^/]+?)(?:\.git)?/?$",
    ]
    for pattern in patterns:
        match = re.match(pattern, url)
        if match:
            return match.group(1), match.group(2)
    raise RuntimeError(f"Remote '{remote_name}' is not a recognized GitHub URL: {url}")


def resolve_token() -> str:
    """Resolve a GitHub token from env vars or git credential manager without printing it."""
    for var in ("GITHUB_TOKEN", "GH_TOKEN"):
        value = os.environ.get(var, "").strip()
        if value:
            return value

    try:
        cred_out = run_git(
            ["credential", "fill"],
            stdin_text="protocol=https\nhost=github.com\n\n",
        )
        for line in cred_out.splitlines():
            if line.startswith("password="):
                token = line.split("=", 1)[1].strip()
                if token:
                    return token
    except RuntimeError:
        pass

    raise RuntimeError(
        "No GitHub token found. Set GITHUB_TOKEN / GH_TOKEN or authenticate "
        "via Git Credential Manager (`git credential-manager`) or `gh auth login`."
    )


def github_request(
    method: str,
    path: str,
    token: str,
    payload: dict[str, Any] | None = None,
) -> tuple[int, Any]:
    """Send an authenticated GitHub REST API request and return (status_code, parsed_json)."""
    url = f"https://api.github.com{path}"
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {
        "Accept": "application/vnd.github+json",
        "Authorization": f"Bearer {token}",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "amica-github-pr-workflow",
    }
    if data is not None:
        headers["Content-Type"] = "application/json"

    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, json.loads(raw) if raw else {}
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            body = json.loads(raw) if raw else {}
        except json.JSONDecodeError:
            body = {"message": raw}
        return exc.code, body


def fail_on_http_error(status: int, body: Any, action: str) -> None:
    """Exit with a clear, secret-free error message when GitHub returns >= 400."""
    if status < 400:
        return
    msg = body.get("message", str(body)) if isinstance(body, dict) else str(body)
    errors = body.get("errors") if isinstance(body, dict) else None
    detail = f" ({errors})" if errors else ""
    print(json.dumps({"error": f"{action} failed with HTTP {status}: {msg}{detail}"}), file=sys.stderr)
    sys.exit(1)


def cmd_create_pr(args: argparse.Namespace, owner: str, repo: str, token: str) -> None:
    body_text = args.body or ""
    if args.body_file:
        with open(args.body_file, "r", encoding="utf-8") as f:
            body_text = f.read()

    status, data = github_request(
        "POST",
        f"/repos/{owner}/{repo}/pulls",
        token,
        {
            "title": args.title,
            "head": args.head,
            "base": args.base,
            "body": body_text,
        },
    )
    fail_on_http_error(status, data, "create-pr")
    print(
        json.dumps(
            {
                "number": data["number"],
                "html_url": data["html_url"],
                "state": data["state"],
                "head": data["head"]["ref"],
                "base": data["base"]["ref"],
            },
            indent=2,
        )
    )


def cmd_status(args: argparse.Namespace, owner: str, repo: str, token: str) -> None:
    pr_data: dict[str, Any] = {}
    for attempt in range(4):
        status, data = github_request("GET", f"/repos/{owner}/{repo}/pulls/{args.pr}", token)
        fail_on_http_error(status, data, "status")
        pr_data = data
        if pr_data.get("mergeable") is not None or pr_data.get("merged"):
            break
        if attempt < 3:
            time.sleep(1.5)

    head_sha = pr_data.get("head", {}).get("sha")
    checks_summary: list[dict[str, Any]] = []
    if head_sha:
        c_status, c_data = github_request(
            "GET",
            f"/repos/{owner}/{repo}/commits/{head_sha}/check-runs",
            token,
        )
        if c_status < 400 and isinstance(c_data, dict):
            for run in c_data.get("check_runs", []):
                checks_summary.append(
                    {
                        "name": run.get("name"),
                        "status": run.get("status"),
                        "conclusion": run.get("conclusion"),
                    }
                )

    print(
        json.dumps(
            {
                "number": pr_data["number"],
                "html_url": pr_data["html_url"],
                "state": pr_data["state"],
                "merged": pr_data.get("merged", False),
                "mergeable": pr_data.get("mergeable"),
                "mergeable_state": pr_data.get("mergeable_state"),
                "head": pr_data.get("head", {}).get("ref"),
                "base": pr_data.get("base", {}).get("ref"),
                "checks": checks_summary,
            },
            indent=2,
        )
    )


def delete_remote_branch(owner: str, repo: str, branch: str, token: str) -> bool:
    encoded = urllib.parse.quote(branch, safe="")
    status, data = github_request(
        "DELETE",
        f"/repos/{owner}/{repo}/git/refs/heads/{encoded}",
        token,
    )
    if status in (200, 204):
        return True
    if status in (404, 422):
        # Already deleted or missing
        return False
    fail_on_http_error(status, data, "delete-branch")
    return False


def cmd_merge_pr(args: argparse.Namespace, owner: str, repo: str, token: str) -> None:
    p_status, pr_data = github_request("GET", f"/repos/{owner}/{repo}/pulls/{args.pr}", token)
    fail_on_http_error(p_status, pr_data, "get-pr")

    payload: dict[str, Any] = {"merge_method": args.method}
    if args.commit_title:
        payload["commit_title"] = args.commit_title

    status, data = github_request(
        "PUT",
        f"/repos/{owner}/{repo}/pulls/{args.pr}/merge",
        token,
        payload,
    )
    fail_on_http_error(status, data, "merge-pr")

    branch_deleted = False
    head_ref = pr_data.get("head", {}).get("ref")
    head_repo = pr_data.get("head", {}).get("repo") or {}
    same_repo = head_repo.get("full_name", "").lower() == f"{owner}/{repo}".lower()
    if args.delete_branch and head_ref and same_repo:
        branch_deleted = delete_remote_branch(owner, repo, head_ref, token)

    print(
        json.dumps(
            {
                "merged": data.get("merged", False),
                "sha": data.get("sha"),
                "message": data.get("message"),
                "head_branch": head_ref,
                "branch_deleted": branch_deleted,
            },
            indent=2,
        )
    )


def cmd_delete_branch(args: argparse.Namespace, owner: str, repo: str, token: str) -> None:
    deleted = delete_remote_branch(owner, repo, args.branch, token)
    print(json.dumps({"branch": args.branch, "deleted": deleted}, indent=2))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="GitHub PR workflow REST helper")
    parser.add_argument("--remote", default="origin", help="Git remote name (default: origin)")
    sub = parser.add_subparsers(dest="command", required=True)

    p_create = sub.add_parser("create-pr", help="Create a pull request")
    p_create.add_argument("--head", required=True, help="Source branch name")
    p_create.add_argument("--base", default="main", help="Target branch name (default: main)")
    p_create.add_argument("--title", required=True, help="PR title")
    p_create.add_argument("--body", default="", help="PR description")
    p_create.add_argument("--body-file", help="Path to a file containing the PR description")

    p_status = sub.add_parser("status", help="Inspect PR mergeability and check runs")
    p_status.add_argument("--pr", type=int, required=True, help="Pull request number")

    p_merge = sub.add_parser("merge-pr", help="Merge a pull request")
    p_merge.add_argument("--pr", type=int, required=True, help="Pull request number")
    p_merge.add_argument(
        "--method",
        choices=("merge", "squash", "rebase"),
        default="merge",
        help="Merge strategy (default: merge)",
    )
    p_merge.add_argument("--commit-title", help="Optional custom merge commit title")
    p_merge.add_argument(
        "--delete-branch",
        action="store_true",
        help="Delete the head branch on GitHub after merging",
    )

    p_del = sub.add_parser("delete-branch", help="Delete a remote branch via GitHub API")
    p_del.add_argument("--branch", required=True, help="Branch name to delete")

    return parser


def main() -> None:
    parser = build_parser()
    args = parser.parse_args()

    try:
        owner, repo = parse_github_remote(args.remote)
        token = resolve_token()
    except RuntimeError as exc:
        print(json.dumps({"error": str(exc)}), file=sys.stderr)
        sys.exit(1)

    if args.command == "create-pr":
        cmd_create_pr(args, owner, repo, token)
    elif args.command == "status":
        cmd_status(args, owner, repo, token)
    elif args.command == "merge-pr":
        cmd_merge_pr(args, owner, repo, token)
    elif args.command == "delete-branch":
        cmd_delete_branch(args, owner, repo, token)


if __name__ == "__main__":
    main()
