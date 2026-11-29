# GitHub Autonomous Contribution Agent

A scheduled, safety-first GitHub Actions agent that inspects eligible repositories, proposes a focused engineering improvement, runs tests before and after, pushes a feature branch, and opens a pull request for human review.

It never pushes to a repository's default branch and never merges a pull request.

## Operating model

- Scans repositories owned by the authenticated GitHub account.
- Processes one repository per daily run by default, using deterministic rotation.
- Skips forks, archived repositories, disabled/template repositories, repositories with no default branch, and repositories with an existing open agent PR.
- Excludes private repositories by default.
- Requires an existing supported test command to pass before proposing changes and again after applying them.
- Requires both an implementation change and a regression-test change.
- Pushes a dated `daily-agent/*` feature branch and opens a PR for a human to review.
- Produces no commit or PR when it cannot establish a safe, useful change.

## Privacy and data handling

The agent sends selected source-file excerpts and a short test-output excerpt to the Gemini API for analysis. The free Gemini API tier may use submitted content to improve Google's products. Therefore, private repositories are excluded by default.

Do not set `ALLOW_PRIVATE_REPOS=true` unless you have reviewed the current Gemini API data-use terms and explicitly accept sending private source snippets to that service. Never grant this agent access to employer or third-party repositories without authorization.

## Configure the GitHub Actions secrets

1. Create a Gemini API key in [Google AI Studio](https://aistudio.google.com/app/apikey).
2. Create a [fine-grained GitHub personal access token](https://github.com/settings/personal-access-tokens/new), scoped only to repositories you own and want the agent to maintain.
3. Grant the token:
   - **Metadata:** Read-only
   - **Contents:** Read and write
   - **Pull requests:** Read and write
4. Do not grant Administration, Actions, Workflows, or Secrets permissions.
5. In this repository, open **Settings → Secrets and variables → Actions → Secrets** and add:
   - `GH_TOKEN`: the fine-grained GitHub token
   - `GEMINI_API_KEY`: the Gemini API key
6. Review **Settings → Actions → General → Workflow permissions**. The workflow's built-in token is read-only; cross-repository operations use the separately scoped `GH_TOKEN`.
7. Run **Actions → Daily contribution agent → Run workflow** manually and inspect its logs before relying on the daily schedule.

The workflow is scheduled for 08:15 Asia/Kolkata (02:45 UTC). GitHub Actions schedules are best-effort and can be delayed.

## Configuration variables

Add optional repository Actions variables under **Settings → Secrets and variables → Actions → Variables**.

| Variable | Default | Meaning |
|---|---:|---|
| `GITHUB_OWNER` | Authenticated account | Must match the authenticated GitHub account |
| `ALLOW_PRIVATE_REPOS` | `false` | Include private repositories; only enable after reviewing Gemini data handling |
| `MAX_REPOS_PER_RUN` | `1` | Maximum repositories attempted per run; capped at 5 |
| `GEMINI_MODEL` | `gemini-3.1-flash-lite` | Gemini model identifier; availability and quotas can change |
| `MAX_SOURCE_FILES` | `8` | Maximum source files sent as context |
| `MAX_FILE_BYTES` | `16000` | Maximum characters taken from each source file |
| `AGENT_TIMEZONE` | `Asia/Kolkata` | Time zone used for repository rotation |

## Supported test discovery

This initial version is deliberately conservative:

- Python: runs `python -m pytest -q` if the repository has a `tests/` directory and pytest is installed on the runner.
- Node: runs `npm test -- --runInBand` if `package.json` defines a test script and npm is installed.
- Other projects, or projects without a detected command, are skipped.

**Important limitation:** the agent does not yet install each target repository's own dependencies or interpret arbitrary build/test configuration. Consequently, some otherwise valid repositories will be skipped or fail the baseline test step. Start with repositories whose tests can run in the GitHub-hosted runner without project-specific setup.

## Change restrictions

The agent rejects:
- Default-branch pushes and force pushes.
- New files and edits to untracked files.
- Dependency manifests, lockfiles, workflow files, environment files, and secrets.
- Documentation-only or configuration-only changes.
- Unsupported file types, path traversal, oversized proposals, and broad edits.
- Model-supplied shell commands; test commands are selected by the agent code.
- A proposal without both an implementation edit and a regression-test edit.

Each proposed change is still AI-generated. Passing tests does not prove correctness. Review the complete diff, CI results, and any security-sensitive logic before merging.

## Local development

Python 3.12 is recommended.

```bash
python -m pip install -r requirements.txt
python -m pytest -q
```

## Kill switch

Disable **Actions → Daily contribution agent → Disable workflow**, or remove the `GH_TOKEN` Actions secret. Removing the token prevents the agent from cloning/pushing to target repositories or creating PRs.

## Contribution graph note

A commit on a feature branch does not automatically guarantee a green contribution square. GitHub's contribution graph follows GitHub's contribution eligibility rules; this project does not manufacture activity to influence it.
