---
name: github-pr-workflow
description: End-to-end GitHub branch, commit, pull request, auto-merge, and local cleanup workflow. Use this skill whenever the user wants to push local changes to GitHub through a feature branch and PR, create and merge a PR automatically, ship changes to a separate branch and sync back to main, or asks to "push changes to github", "create a branch and PR", "merge my PR and pull", or "commit, push, PR, merge, and clean up". Do NOT use for local-only commits where the user explicitly asks not to push, or for read-only git status/log inspection.
---

# GitHub PR Workflow

Automate shipping local changes to GitHub safely on a separate branch: sync `main`, branch cleanly, review and commit changes, push, create a pull request, merge it with a merge commit, delete the branch, and pull the updated `main`.

## Why This Exact Order Matters

- **Sync `main` before branching**: Branching off an outdated `main` causes avoidable merge conflicts later.
- **Skip self-approval**: GitHub forbids PR authors from approving their own PRs. Proceed directly from PR creation (and any status checks) to merging unless branch protection requires another reviewer.
- **Checkout `main` and pull *before* deleting the local branch**: Git cannot delete the branch you are currently on, and `git branch -d` verifies that `main` already contains the PR's commits—which fails if you haven't pulled the merged PR yet.

## Tooling Priority for GitHub PR Operations

Prefer **non-interactive** tools so the workflow completes end-to-end without pausing on manual UI confirmation forms:
1. **`gh` CLI** (when `gh` is installed and `gh auth status` succeeds).
2. **Bundled helper script** at `.agents/skills/github-pr-workflow/scripts/github_pr.py` (uses Python stdlib + `GITHUB_TOKEN`/`GH_TOKEN` or Git Credential Manager—no `gh` CLI required).
3. **GitHub MCP tools** (e.g., `pull_request_read` for inspection, or write tools only if non-interactive; if an MCP write tool returns an interactive confirmation form instead of executing directly, immediately fall back to `gh` or `github_pr.py` rather than stopping to ask the user to submit).

Never print, echo, or commit tokens or credentials at any step.

---

## Step-by-Step Workflow

### 1. Inspect State and Sync Base Branch

Run `git status -sb` and `git branch --show-current`, then fetch updates:

```powershell
git status -sb
git fetch origin --prune
```

Determine the base branch (usually `main`; verify with `git symbolic-ref refs/remotes/origin/HEAD` if unsure).

- **If there are no uncommitted changes and no unpushed commits ahead of `origin/main`**: Stop and inform the user there is nothing to commit or ship.
- **If currently on `main`**:
  Check divergence with `git rev-list --left-right --count main...origin/main`.
  - If behind `origin/main` (`0\tN` where `N > 0`) and working tree is dirty:
    ```powershell
    git stash push -u -m "pre-branch-sync"
    git pull --ff-only origin main
    git checkout -b <type>/<short-slug>
    git stash pop
    ```
  - If up-to-date (or clean and pulled):
    ```powershell
    git checkout -b <type>/<short-slug>
    ```
    Git carries uncommitted local changes cleanly onto the new branch.
- **If already on a feature branch (not `main`)**:
  Reuse the current branch unless the user asked for a new one. If `origin/main` has new commits, merge or rebase `origin/main` only if needed and conflict-free.

**Branch naming**: Use `<type>/<short-kebab-summary>` matching Conventional Commit types (`feat/`, `fix/`, `chore/`, `docs/`, `refactor/`, `test/`), e.g., `feat/pr-workflow-skill` or `fix/memory-race`.

### 2. Review, Verify, and Commit Changes

Inspect what changed before staging:

```powershell
git status
git diff --stat
```

- **Secret and artifact guard**: Never stage `.env*`, credential/token files, `*secret*`, `__pycache__/`, `*.pyc`, or temporary scratch files. If suspicious untracked files exist, exclude them and mention them to the user rather than running `git add -A` blindly.
- **Quick verification**: If code or tests changed and fast project checks exist (e.g., `pytest` on affected tests or a linter), run them before committing so broken changes aren't auto-merged into `main`. If tests aren't run or none apply, note that in the PR description.
- **Stage and commit**: Stage intended paths explicitly (or `git add -u` plus explicit untracked paths) and write a concise Conventional Commit message matching the repo (`feat:`, `fix:`, `chore:`, `docs:`, `refactor:`):

```powershell
git add <intended-files>
git commit -m "<type>: <concise summary>"
```

### 3. Push the Branch

Push with upstream tracking set:

```powershell
git push -u origin <branch>
```

### 4. Create the Pull Request

Target `main` with a clear title and concise summary (what changed + verification performed).

- **Via `gh` CLI** (if installed and authenticated):
  ```powershell
  gh pr create --base main --head <branch> --title "<title>" --body "<body>"
  ```
- **Via bundled script** (default non-interactive fallback when `gh` is unavailable):
  Write the body to a temp file or pass `--body` inline:
  ```powershell
  python .agents/skills/github-pr-workflow/scripts/github_pr.py create-pr --head <branch> --base main --title "<title>" --body "<body>"
  ```
- **Via GitHub MCP** (only if non-interactive; fall back immediately to `github_pr.py` if an interactive form is returned): Call `create_pull_request` with `head: <branch>`, `base: "main"`, `title`, `body`.

Record the PR number and URL from the output.

### 5. Check Mergeability and Auto-Merge (`merge` commit)

Check PR status before merging so you catch blockers cleanly:

- **Via `gh` CLI**: `gh pr view <number> --json mergeable,mergeStateStatus,statusCheckRollup`
- **Via bundled script**: `python .agents/skills/github-pr-workflow/scripts/github_pr.py status --pr <number>`

**Stop and report to the user (with the PR URL) if any blocker applies**:
- Merge conflicts (`mergeable` is false / `DIRTY`)
- Failing required CI checks
- Branch protection requires an external reviewer's approval (`REVIEW_REQUIRED`)

If checks are pending, wait briefly and re-check once or twice; if still pending or blocked, report the PR URL and let the user decide.

**When ready to merge**, merge immediately using a **merge commit** (the repository default) and delete the remote branch:

- **Via `gh` CLI**:
  ```powershell
  gh pr merge <number> --merge --delete-branch
  ```
- **Via bundled script**:
  ```powershell
  python .agents/skills/github-pr-workflow/scripts/github_pr.py merge-pr --pr <number> --method merge --delete-branch
  ```
- **Via GitHub MCP** (only if non-interactive): Call `merge_pull_request` with `merge_method: "merge"` (and delete remote branch in step 6).

### 6. Switch to `main`, Pull Latest, and Delete Local Branch

Execute in this exact order:

```powershell
git checkout main
git pull --ff-only origin main
git fetch origin --prune
```

Ensure the remote branch is deleted (if the merge step didn't already delete it):
```powershell
git push origin --delete <branch>
```
*(If already deleted on merge, `origin/<branch>` won't exist—skip or ignore "remote ref does not exist".)*

Now safely delete the local branch:
```powershell
git branch -d <branch>
```
*(Only fall back to `git branch -D <branch>` if the PR was squash- or rebase-merged AND you verified on GitHub that the PR state is `merged`.)*

### 7. Final Verification and Summary

Confirm the final repository state:

```powershell
git status -sb
git log -n 3 --oneline
git branch -a
```

Report concisely to the user:
- Branch created and deleted: `<branch>`
- Commit SHA and message
- PR number and URL
- Merge commit SHA on `main`
- Any untracked/excluded files that were intentionally left uncommitted
