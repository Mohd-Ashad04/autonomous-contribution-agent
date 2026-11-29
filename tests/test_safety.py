from pathlib import Path
import pytest

from agent.main import eligible_repositories, validate_edits, AgentError


def test_private_repositories_are_excluded_by_default(monkeypatch):
    monkeypatch.delenv("ALLOW_PRIVATE_REPOS", raising=False)
    repos = [
        {"full_name": "owner/public", "private": False, "archived": False, "fork": False, "default_branch": "main"},
        {"full_name": "owner/private", "private": True, "archived": False, "fork": False, "default_branch": "main"},
    ]
    assert [r["full_name"] for r in eligible_repositories(repos)] == ["owner/public"]


def test_archived_and_fork_repositories_are_excluded(monkeypatch):
    monkeypatch.delenv("ALLOW_PRIVATE_REPOS", raising=False)
    repos = [
        {"full_name": "owner/archived", "private": False, "archived": True, "fork": False, "default_branch": "main"},
        {"full_name": "owner/fork", "private": False, "archived": False, "fork": True, "default_branch": "main"},
    ]
    assert eligible_repositories(repos) == []


def test_edit_must_target_existing_tracked_source_file(tmp_path):
    source = tmp_path / "src.py"
    source.write_text("print('old')", encoding="utf-8")
    proposal = {"edits": [{"path": "src.py", "content": "print('new')"}]}
    result = validate_edits(proposal, tmp_path, {"src.py"})
    assert result == [(Path("src.py"), "print('new')")]


@pytest.mark.parametrize("bad_path", ["../secret.py", ".env", "missing.py", "package-lock.json"])
def test_rejects_unsafe_or_unknown_paths(tmp_path, bad_path):
    proposal = {"edits": [{"path": bad_path, "content": "bad"}]}
    with pytest.raises(AgentError):
        validate_edits(proposal, tmp_path, {"src.py", ".env", "package-lock.json"})


def test_skip_proposal_has_no_edits():
    assert validate_edits({"skip": True}, Path("."), set()) == []
