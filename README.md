# GitHub Autonomous Contribution Agent

A scheduled, safety-first GitHub Actions agent that selects one eligible repository, proposes one substantive engineering improvement, runs the repository's existing tests, pushes a feature branch, and opens a pull request for human review.

It does **not** merge pull requests, push to default branches, manufacture commits, or create activity when it cannot identify a defensible improvement.

## Setup status

This repository is the agent's control plane. The workflow is not ready to run until you configure the `GH_TOKEN` and `GEMINI_API_KEY` Actions secrets. Private repositories are excluded by default.

See the project documentation and safety configuration below. Review the code and every generated PR before merging.
