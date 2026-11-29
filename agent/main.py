from __future__ import annotations

import base64
import datetime as dt
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import requests

GITHUB_API = "https://api.github.com"
GEMINI_API = "https://generativelanguage.googleapis.com/v1beta/models"
MAX_PATCH_FILES = 5
MAX_TOTAL_EDIT_BYTES = 60_000
BLOCKED_PARTS = {
    ".git", ".github", ".env", "node_modules", "vendor", "dist", "build",
    "__pycache__", ".venv", "venv", "coverage", "secrets",
}
BLOCKED_NAMES = {
    "package-lock.json", "pnpm-lock.yaml", "yarn.lock", "poetry.lock",
    "uv.lock", "Pipfile.lock", "Cargo.lock", "composer.lock",
    ".env", ".env.local", ".env.production",
}
ALLOWED_SUFFIXES = {
    ".py", ".js", ".jsx", ".ts", ".tsx", ".go", ".rs", ".java", ".cs",
    ".php", ".rb", ".sql", ".md", ".toml", ".yaml", ".yml",
}
session = requests.Session()


class AgentError(RuntimeError):
    pass


def env_bool(name: str, default: bool = False) -> bool:
    value = os.getenv(name)
    return default if value is None or value == "" else value.lower() in {"1", "true", "yes"}


def github_headers() -> dict[str, str]:
    token = os.getenv("GH_TOKEN")
    if not token:
        raise AgentError("GH_TOKEN secret is missing.")
    return {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }


def gh(method: str, path: str, **kwargs: Any) -> Any:
    response = session.request(
        method, f"{GITHUB_API}{path}", headers=github_headers(), timeout=30, **kwargs
    )
    if response.status_code >= 400:
        raise AgentError(f"GitHub API {method} {path} failed: {response.status_code} {response.text[:500]}")
    if response.status_code == 204:
        return None
    return response.json()


def authenticated_user() -> dict[str, Any]:
    return gh("GET", "/user")


def list_owned_repositories(owner: str) -> list[dict[str, Any]]:
    repos: list[dict[str, Any]] = []
    page = 1
    while page <= 10:
        batch = gh(
            "GET", "/user/repos",
            params={"affiliation": "owner", "per_page": 100, "page": page, "sort": "updated"},
        )
        if not batch:
            break
        repos.extend(r for r in batch if r.get("owner", {}).get("login", "").lower() == owner.lower())
        if len(batch) < 100:
            break
        page += 1
    return repos


def eligible_repositories(repos: list[dict[str, Any]]) -> list[dict[str, Any]]:
    allow_private = env_bool("ALLOW_PRIVATE_REPOS", False)
    eligible = []
    for repo in repos:
        if repo.get("archived") or repo.get("fork") or repo.get("disabled"):
            continue
        if repo.get("is_template"):
            continue
        if repo.get("private") and not allow_private:
            continue
        if not repo.get("default_branch"):
            continue
        eligible.append(repo)
    return sorted(eligible, key=lambda x: x["full_name"].lower())


def has_open_agent_pr(repo: str) -> bool:
    prs = gh("GET", f"/repos/{repo}/pulls", params={"state": "open", "per_page": 100})
    return any("daily-agent/" in (p.get("head", {}).get("ref") or "") for p in prs)


def git_run(args: list[str], cwd: Path, token: str, timeout: int = 120) -> subprocess.CompletedProcess[str]:
    basic = base64.b64encode(f"x-access-token:{token}".encode()).decode()
    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GIT_CONFIG_COUNT"] = "1"
    env["GIT_CONFIG_KEY_0"] = "http.https://github.com/.extraheader"
    env["GIT_CONFIG_VALUE_0"] = f"AUTHORIZATION: basic {basic}"
    return subprocess.run(
        ["git", *args], cwd=cwd, env=env, text=True,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout, check=False,
    )


def clone_repository(repo: str, default_branch: str, target: Path, token: str) -> None:
    result = git_run(
        ["clone", "--depth", "1", "--branch", default_branch,
         f"https://github.com/{repo}.git", str(target)],
        target.parent, token, timeout=180,
    )
    if result.returncode:
        raise AgentError(f"Clone failed for {repo}: {result.stderr[-700:]}")


def tracked_files(repo_dir: Path) -> list[Path]:
    result = subprocess.run(
        ["git", "ls-files"], cwd=repo_dir, text=True,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True,
    )
    paths = []
    for raw in result.stdout.splitlines():
        p = Path(raw)
        if p.name in BLOCKED_NAMES or any(part in BLOCKED_PARTS for part in p.parts):
            continue
        if p.suffix.lower() not in ALLOWED_SUFFIXES:
            continue
        full = repo_dir / p
        if full.is_file() and full.stat().st_size <= 40_000:
            paths.append(p)
    return paths


def detect_test_command(repo_dir: Path) -> list[str] | None:
    if (repo_dir / "tests").is_dir() and shutil.which("pytest"):
        return [sys.executable, "-m", "pytest", "-q"]
    package = repo_dir / "package.json"
    if package.exists():
        try:
            data = json.loads(package.read_text(encoding="utf-8"))
            if data.get("scripts", {}).get("test"):
                if shutil.which("npm"):
                    return ["npm", "test", "--", "--runInBand"]
        except (OSError, json.JSONDecodeError):
            return None
    return None


def run_tests(repo_dir: Path, command: list[str]) -> tuple[bool, str]:
    # Never expose cross-repository write tokens or model keys to repository code.
    safe_env = os.environ.copy()
    for secret_name in ("GH_TOKEN", "GEMINI_API_KEY", "GITHUB_TOKEN"):
        safe_env.pop(secret_name, None)
    try:
        result = subprocess.run(
            command, cwd=repo_dir, env=safe_env, text=True,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            timeout=300, check=False,
        )
    except subprocess.TimeoutExpired:
        return False, "Test command timed out after 300 seconds."
    return result.returncode == 0, result.stdout[-5000:]


def source_context(repo_dir: Path, paths: list[Path]) -> str:
    limit = int(os.getenv("MAX_SOURCE_FILES", "8"))
    per_file = int(os.getenv("MAX_FILE_BYTES", "16000"))
    selected = []
    priority = ["README.md", "pyproject.toml", "package.json"]
    paths = sorted(paths, key=lambda p: (0 if p.as_posix() in priority else 1, len(p.parts), p.as_posix()))
    for path in paths:
        if len(selected) >= limit:
            break
        try:
            text = (repo_dir / path).read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue
        selected.append(f"\n--- FILE: {path.as_posix()} ---\n{text[:per_file]}")
    return "\n".join(selected)


def ask_gemini(repo_name: str, default_branch: str, context: str, test_output: str) -> dict[str, Any] | None:
    key = os.getenv("GEMINI_API_KEY")
    if not key:
        raise AgentError("GEMINI_API_KEY secret is missing.")
    model = os.getenv("GEMINI_MODEL", "gemini-3.1-flash-lite")
    url = f"{GEMINI_API}/{model}:generateContent"
    prompt = f"""
You are a conservative senior software engineer maintaining {repo_name}.
Default branch: {default_branch}.

Identify exactly ONE small, demonstrably useful engineering improvement from the
provided repository files. Prefer a real defect or missing regression test supported
by the code. Do not invent requirements. If evidence is insufficient, return
{{"skip": true, "reason": "..."}}.

If you propose work:
- Return a JSON object only, with keys: skip, summary, rationale, edits.
- edits is an array of objects with path and content (complete replacement file content).
- Edit no more than 3 files; include a regression test when feasible.
- Do not edit manifests, lockfiles, workflows, secrets, environment files, generated
  files, or files not shown in the context.
- Do not add dependencies.
- Do not change public APIs unless the existing code clearly contains a defect.
- Do not produce formatting-only or documentation-only changes.
- Do not write placeholder/TODO code.
- Preserve existing conventions and compatibility.
- Every changed file must be a meaningful source or test file.
- Never include commands to execute. The runner decides tests independently.
- If you cannot make a change with high confidence, skip.

The existing test command passed before edits. Output excerpt:
{test_output[-1800:]}

Repository context:
{context}
"""
    payload = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {"temperature": 0.1, "responseMimeType": "application/json"},
    }
    response = session.post(url, params={"key": key}, json=payload, timeout=90)
    if response.status_code >= 400:
        raise AgentError(f"Gemini request failed: {response.status_code} {response.text[:500]}")
    data = response.json()
    try:
        raw = data["candidates"][0]["content"]["parts"][0]["text"]
        return json.loads(raw)
    except (KeyError, IndexError, TypeError, json.JSONDecodeError):
        raise AgentError("Gemini returned an invalid JSON response.")


def validate_edits(proposal: dict[str, Any], repo_dir: Path, known_paths: set[str]) -> list[tuple[Path, str]]:
    if proposal.get("skip") is True:
        return []
    edits = proposal.get("edits")
    if not isinstance(edits, list) or not 1 <= len(edits) <= MAX_PATCH_FILES:
        raise AgentError("Proposal must contain between 1 and 5 edits.")
    total = 0
    validated: list[tuple[Path, str]] = []
    for item in edits:
        if not isinstance(item, dict) or not isinstance(item.get("path"), str) or not isinstance(item.get("content"), str):
            raise AgentError("Malformed edit entry.")
        raw_path = item["path"]
        path = Path(raw_path)
        if path.is_absolute() or ".." in path.parts or raw_path not in known_paths:
            raise AgentError(f"Edit path is not an existing tracked file: {raw_path}")
        if path.name in BLOCKED_NAMES or any(part in BLOCKED_PARTS for part in path.parts):
            raise AgentError(f"Blocked path: {raw_path}")
        if path.suffix.lower() not in ALLOWED_SUFFIXES:
            raise AgentError(f"Unsupported file type: {raw_path}")
        if path.suffix.lower() in {".md", ".toml", ".yaml", ".yml"}:
            raise AgentError("Documentation/config-only changes are not accepted.")
        content = item["content"]
        total += len(content.encode("utf-8"))
        if total > MAX_TOTAL_EDIT_BYTES:
            raise AgentError("Proposal exceeds 60 KB.")
        validated.append((path, content))
    return validated


def open_pull_request(repo: str, branch: str, base: str, title: str, body: str) -> str:
    result = gh(
        "POST", f"/repos/{repo}/pulls",
        json={"title": title[:120], "head": branch, "base": base, "body": body, "draft": False},
    )
    return result["html_url"]


def process_repository(repo: dict[str, Any], token: str, actor: dict[str, Any]) -> bool:
    full_name = repo["full_name"]
    base = repo["default_branch"]
    if has_open_agent_pr(full_name):
        print(f"SKIP {full_name}: an agent PR is already open.")
        return False

    with tempfile.TemporaryDirectory(prefix="daily-agent-") as temp:
        repo_dir = Path(temp) / "repo"
        clone_repository(full_name, base, repo_dir, token)

        command = detect_test_command(repo_dir)
        if not command:
            print(f"SKIP {full_name}: no supported test command detected.")
            return False

        baseline_ok, baseline_output = run_tests(repo_dir, command)
        if not baseline_ok:
            print(f"SKIP {full_name}: baseline tests already fail; refusing to modify.")
            print(baseline_output[-1200:])
            return False

        paths = tracked_files(repo_dir)
        if not paths:
            print(f"SKIP {full_name}: no eligible source files.")
            return False

        context = source_context(repo_dir, paths)
        proposal = ask_gemini(full_name, base, context, baseline_output)
        if proposal.get("skip") is True:
            print(f"NO CHANGE {full_name}: {proposal.get('reason', 'No safe task found')}")
            return False

        known = {p.as_posix() for p in paths}
        edits = validate_edits(proposal, repo_dir, known)
        if not edits:
            print(f"NO CHANGE {full_name}: empty proposal.")
            return False

        for path, content in edits:
            target = repo_dir / path
            target.write_text(content, encoding="utf-8", newline="")

        # Require an implementation change and a test change.
        has_test_change = any(
            part in {"tests", "test"} or name.startswith("test_") or ".test." in name or ".spec." in name
            for p, _ in edits for part, name in [(p.parent.name, p.name)]
        )
        has_non_test_change = any(
            not (p.parent.name in {"tests", "test"} or p.name.startswith("test_") or ".test." in p.name or ".spec." in p.name)
            for p, _ in edits
        )
        if not (has_test_change and has_non_test_change):
            print(f"REJECT {full_name}: require both implementation and regression-test edits.")
            return False

        after_ok, after_output = run_tests(repo_dir, command)
        if not after_ok:
            print(f"REJECT {full_name}: tests failed after edits; no push.")
            print(after_output[-2500:])
            return False

        diff_check = subprocess.run(
            ["git", "diff", "--check"], cwd=repo_dir,
            text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        )
        if diff_check.returncode:
            print(f"REJECT {full_name}: git diff --check failed.")
            return False

        diff = subprocess.run(
            ["git", "diff", "--stat"], cwd=repo_dir, text=True,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, check=True,
        ).stdout.strip()
        if not diff:
            print(f"NO CHANGE {full_name}: empty diff.")
            return False

        branch = f"daily-agent/{dt.datetime.now(dt.timezone.utc).strftime('%Y%m%d')}-{re.sub('[^a-z0-9]+', '-', full_name.lower())[-35:]}"
        commands = [
            ["checkout", "-b", branch],
            ["config", "user.name", actor["login"]],
            ["config", "user.email", f"{actor['id']}+{actor['login']}@users.noreply.github.com"],
            ["add", "--", *[p.as_posix() for p, _ in edits]],
            ["commit", "-m", f"feat: {str(proposal.get('summary', 'engineering improvement'))[:65]}"],
            ["push", "origin", branch],
        ]
        for cmd in commands:
            result = git_run(cmd, repo_dir, token, timeout=180)
            if result.returncode:
                raise AgentError(f"Git {' '.join(cmd[:2])} failed: {result.stderr[-700:]}")

        summary = str(proposal.get("summary", "Engineering improvement"))
        rationale = str(proposal.get("rationale", "See diff and regression test."))
        pr_body = f"""## Summary
{summary}

## Engineering rationale
{rationale}

## Validation
- Baseline test command: `{ ' '.join(command) }` — passed before changes
- Same test command — passed after changes
- `git diff --check` — passed

## Safety
- Published to `{branch}`; default branch was not modified.
- This PR was generated automatically and requires human review.
- Please inspect every changed line before merging.

## Diff summary
```text
{diff}
```
"""
        pr_url = open_pull_request(full_name, branch, base, f"Agent: {summary}", pr_body)
        print(f"SUCCESS {full_name}: {pr_url}")
        return True


def main() -> int:
    try:
        token = os.getenv("GH_TOKEN", "")
        if not token or not os.getenv("GEMINI_API_KEY"):
            raise AgentError("Set GH_TOKEN and GEMINI_API_KEY as Actions secrets.")
        actor = authenticated_user()
        owner = os.getenv("GITHUB_OWNER") or actor["login"]
        if owner.lower() != actor["login"].lower():
            raise AgentError("GITHUB_OWNER must match the authenticated GitHub account.")
        repos = eligible_repositories(list_owned_repositories(owner))
        if not repos:
            print("No eligible repositories. No commits were created.")
            return 0

        # Deterministic daily rotation: one repository per day by default.
        tz = ZoneInfo(os.getenv("AGENT_TIMEZONE", "Asia/Kolkata"))
        today = dt.datetime.now(tz).date()
        start = (today.toordinal() - 1) % len(repos)
        rotated = repos[start:] + repos[:start]
        limit = max(1, min(int(os.getenv("MAX_REPOS_PER_RUN", "1")), 5))
        successes = 0
        attempted = 0
        for repo in rotated:
            if attempted >= limit:
                break
            attempted += 1
            print(f"Inspecting {repo['full_name']} (private={repo.get('private', False)})")
            try:
                if process_repository(repo, token, actor):
                    successes += 1
            except AgentError as exc:
                print(f"ERROR {repo['full_name']}: {exc}")
            except Exception as exc:  # one repository failure must not block the rest
                print(f"UNEXPECTED ERROR {repo['full_name']}: {type(exc).__name__}: {exc}")
        print(f"Finished: {successes} PR(s) created from {attempted} attempt(s).")
        return 0
    except AgentError as exc:
        print(f"FATAL: {exc}")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
