import importlib.util
import json
import os
import subprocess
import sys
import tomllib
from contextlib import nullcontext
from io import StringIO
from pathlib import Path
from urllib.error import HTTPError, URLError

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / ".github/scripts/versioning.py"
spec = importlib.util.spec_from_file_location("versioning", SCRIPT)
assert spec and spec.loader
versioning = importlib.util.module_from_spec(spec)
spec.loader.exec_module(versioning)


@pytest.mark.parametrize(
    ("title", "body", "expected"),
    [
        ("feat: add link", "", "minor"),
        ("feat(link): add link", "", "minor"),
        *[
            (f"{kind}: change", "", "patch")
            for kind in ("fix", "perf", "refactor", "chore")
        ],
        *[
            (f"{kind}: change", "", "none")
            for kind in ("docs", "test", "ci", "build", "style")
        ],
        ("feat!: change", "", "major"),
        ("chore(deps)!: change", "", "major"),
        ("docs: change", "Details\n\nBREAKING CHANGE: new contract", "major"),
        ("fix: change", "BREAKING-CHANGE: new contract", "major"),
        ("docs: change", "Mention `BREAKING CHANGE` only when needed", "none"),
        ("docs: change", "BREAKING CHANGE:\n\nOther text", "none"),
        ("fix: $(echo untrusted)", "", "patch"),
    ],
)
def test_bump_mapping(title: str, body: str, expected: str) -> None:
    assert versioning.bump_level(title, body) == expected


@pytest.mark.parametrize(
    "title",
    [
        "Add login",
        "Feat: login",
        "feat: ",
        "feat:login",
        "other: change",
        "fix(): x",
        "fix: x\ny",
    ],
)
def test_reject_invalid_title(title: str) -> None:
    with pytest.raises(ValueError, match="PR title must follow"):
        versioning.bump_level(title, "")


@pytest.fixture
def release_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict:
    remote = tmp_path / "remote.git"
    work = tmp_path / "work"
    subprocess.run(
        ["git", "init", "--bare", str(remote)], check=True, capture_output=True
    )
    work.mkdir()
    monkeypatch.chdir(work)
    versioning.git("init", "-b", "main")
    versioning.git("config", "user.name", "Version test")
    versioning.git("config", "user.email", "version-test@example.invalid")
    versioning.git("config", "core.hooksPath", "/dev/null")
    (work / "pyproject.toml").write_text(
        '[project]\nname = "version-fixture"\nversion = "0.1.0"\n'
        'requires-python = ">=3.14"\ndependencies = ["fixture-dependency"]\n'
        "[tool.uv]\npackage = false\n"
        '[tool.uv.sources]\nfixture-dependency = { path = "dependency" }\n'
    )
    dependency = work / "dependency"
    dependency.mkdir()
    (dependency / "pyproject.toml").write_text(
        '[project]\nname = "fixture-dependency"\nversion = "1.2.3"\n'
        "[tool.uv]\npackage = false\n"
    )
    monkeypatch.setenv("UV_OFFLINE", "true")
    monkeypatch.delenv("VIRTUAL_ENV", raising=False)
    subprocess.run(["uv", "lock"], check=True, capture_output=True)
    versioning.git("add", ".")
    versioning.git("commit", "-m", "chore: initialize fixture")
    (work / "merged-change.txt").write_text("Merged change\n")
    versioning.git("add", ".")
    versioning.git("commit", "-m", "fix: merged change")
    versioning.git("remote", "add", "origin", str(remote))
    versioning.git("push", "origin", "main")
    return {
        "number": 42,
        "merged": True,
        "base": {"ref": "main"},
        "merge_commit_sha": versioning.git("rev-parse", "HEAD"),
        "title": "fix: merged change",
        "body": None,
    }


@pytest.mark.parametrize("level", ["major", "minor", "patch"])
def test_publish_version_atomically_and_retry(release_repo: dict, level: str) -> None:
    old_version, old_project, old_lock = versioning.read_versions()
    major, minor, patch = map(int, old_version.split("."))
    expected = {
        "major": f"{major + 1}.0.0",
        "minor": f"{major}.{minor + 1}.0",
        "patch": f"{major}.{minor}.{patch + 1}",
    }[level]

    result = versioning.publish_version(release_repo, level)

    assert result["bumped"] == "true"
    assert result["version"] == expected
    assert result["tag"] == f"v{expected}"
    assert versioning.git("rev-parse", f"refs/tags/v{expected}") == result["sha"]
    assert versioning.git("rev-parse", "origin/main") == result["sha"]
    assert versioning.git("diff", "--name-only", "HEAD^", "HEAD").splitlines() == [
        "pyproject.toml",
        "uv.lock",
    ]
    new_version, new_project, new_lock = versioning.read_versions()
    assert new_version == expected
    new_project["project"]["version"] = old_version
    for package in new_lock["package"]:
        if package["name"] == old_project["project"]["name"]:
            package["version"] = old_version
    assert new_project == old_project
    assert new_lock == old_lock
    assert versioning.publish_version(release_repo, level) == result
    assert versioning.git("rev-list", "--count", "HEAD") == "3"


def test_no_bump_does_not_create_commit_or_tag(release_repo: dict) -> None:
    assert versioning.publish_version(release_repo, "none")["bumped"] == "false"
    assert versioning.git("rev-parse", "HEAD") == release_repo["merge_commit_sha"]
    assert versioning.git("tag", "--list") == ""


def test_newer_main_is_not_overwritten(release_repo: dict) -> None:
    versioning.git("commit", "--allow-empty", "-m", "docs: newer change")
    versioning.git("push", "origin", "HEAD:main")
    head = versioning.git("rev-parse", "HEAD")
    with pytest.raises(ValueError, match="main has changed"):
        versioning.publish_version(release_repo, "patch")
    assert versioning.git("rev-parse", "origin/main") == head
    assert versioning.git("tag", "--list") == ""


def test_existing_tag_is_not_moved(release_repo: dict) -> None:
    current, _, _ = versioning.read_versions()
    major, minor, patch = map(int, current.split("."))
    tag = f"v{major}.{minor}.{patch + 1}"
    versioning.git("tag", tag)
    versioning.git("push", "origin", f"refs/tags/{tag}")
    head = release_repo["merge_commit_sha"]
    with pytest.raises(subprocess.CalledProcessError):
        versioning.publish_version(release_repo, "patch")
    assert versioning.git("rev-parse", "origin/main") == head
    assert versioning.git("rev-parse", tag) == head


def test_rejected_tag_push_does_not_publish_version_commit(release_repo: dict) -> None:
    remote = Path(versioning.git("remote", "get-url", "origin"))
    hook = remote / "hooks" / "update"
    hook.write_text(
        '#!/bin/sh\ncase "$1" in refs/tags/*) exit 1;; esac\n', newline="\n"
    )
    hook.chmod(0o700)
    with pytest.raises(subprocess.CalledProcessError):
        versioning.publish_version(release_repo, "patch")
    assert (
        versioning.git("ls-remote", "origin", "refs/heads/main").split()[0]
        == release_repo["merge_commit_sha"]
    )
    assert versioning.git("ls-remote", "--tags", "origin") == ""


def test_cli_reads_event_as_data(tmp_path: Path) -> None:
    event = tmp_path / "event.json"
    output = tmp_path / "output"
    event.write_text(
        json.dumps({"pull_request": {"title": "chore: $(exit 1)", "body": None}})
    )
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "check-pr"],
        env={
            **os.environ,
            "GITHUB_EVENT_PATH": str(event),
            "GITHUB_OUTPUT": str(output),
        },
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    assert output.read_text() == "bump=patch\n"


def test_mismatched_lock_version_is_rejected(release_repo: dict) -> None:
    path = Path("pyproject.toml")
    current = tomllib.loads(path.read_text())["project"]["version"]
    path.write_text(
        path.read_text().replace(f'version = "{current}"', 'version = "9.0.0"', 1)
    )
    with pytest.raises(ValueError, match="same stable SemVer"):
        versioning.read_versions()


def test_image_source_uses_exact_tagged_commit(release_repo: dict) -> None:
    result = versioning.publish_version(release_repo, "patch")
    versioning.check_image_source(result["version"], result["tag"], result["sha"])
    versioning.git("checkout", "-b", "next-main")
    versioning.git("commit", "--allow-empty", "-m", "docs: newer main")
    versioning.git("push", "origin", "HEAD:main")
    versioning.git("checkout", "--detach", result["sha"])
    versioning.check_image_source(result["version"], result["tag"], result["sha"])


@pytest.mark.parametrize(
    ("version", "tag", "sha"),
    [
        ("0.1.0", "v0.2.0", "a" * 40),
        ("0.1.0", "v0.1.0", "abc1234"),
        ("0.1.0", "v0.1.0", "--help"),
        ("latest", "vlatest", "a" * 40),
    ],
)
def test_image_source_rejects_invalid_outputs(version: str, tag: str, sha: str) -> None:
    with pytest.raises(ValueError, match="Image source requires"):
        versioning.check_image_source(version, tag, sha)


@pytest.mark.parametrize("mismatch", ["version", "checkout", "tag", "lock"])
def test_image_source_rejects_mismatches(release_repo: dict, mismatch: str) -> None:
    result = versioning.publish_version(release_repo, "patch")
    if mismatch == "version":
        result["version"] = "9.0.0"
        result["tag"] = "v9.0.0"
    elif mismatch == "checkout":
        versioning.git("commit", "--allow-empty", "-m", "docs: another commit")
    elif mismatch == "tag":
        versioning.git("tag", "--force", result["tag"], "HEAD^")
    else:
        path = Path("uv.lock")
        path.write_text(
            path.read_text().replace('version = "0.1.1"', 'version = "0.1.0"')
        )
    with pytest.raises(ValueError, match="must match|same stable SemVer"):
        versioning.check_image_source(result["version"], result["tag"], result["sha"])


def test_check_image_cli_does_not_require_pr_event(release_repo: dict) -> None:
    result = versioning.publish_version(release_repo, "patch")
    completed = subprocess.run(
        [sys.executable, str(SCRIPT), "check-image"],
        env={
            **os.environ,
            "VERSION": result["version"],
            "TAG": result["tag"],
            "SHA": result["sha"],
        },
        capture_output=True,
        text=True,
    )
    assert completed.returncode == 0, completed.stderr
    assert completed.stdout.strip() == "Image source verified"


def mock_pr(sha: str, **changes: object) -> dict:
    return {
        "number": 13,
        "title": "feat: merged change",
        "body": None,
        "merged_at": "2026-12-07T10:00:00Z",
        "merge_commit_sha": sha,
        "base": {"ref": "main", "repo": {"full_name": "team/link"}},
        **changes,
    }


def test_lookup_selects_exact_merged_pr(monkeypatch: pytest.MonkeyPatch) -> None:
    sha = "a" * 40
    payload = [
        mock_pr("b" * 40),
        mock_pr(sha, merged_at=None),
        mock_pr(sha, base={"ref": "develop", "repo": {"full_name": "team/link"}}),
        mock_pr(sha, base={"ref": "main", "repo": {"full_name": "other/link"}}),
        mock_pr(sha),
    ]

    def open_response(request: object, timeout: int) -> nullcontext:
        assert (
            request.full_url
            == f"https://api.github.com/repos/team/link/commits/{sha}/pulls?per_page=100"
        )
        assert request.get_header("Authorization") == "Bearer test-credential"
        assert timeout == 30
        return nullcontext(StringIO(json.dumps(payload)))

    monkeypatch.setattr(versioning, "urlopen", open_response)
    result = versioning.find_merged_pr("team/link", sha, "test-credential")
    assert result["number"] == 13
    assert result["merged"] is True


def test_lookup_skips_direct_push(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        versioning, "urlopen", lambda *_a, **_k: nullcontext(StringIO("[]"))
    )
    assert versioning.find_merged_pr("team/link", "a" * 40, "test-credential") is None


def test_lookup_rejects_ambiguous_prs(monkeypatch: pytest.MonkeyPatch) -> None:
    sha = "a" * 40
    payload = [mock_pr(sha), mock_pr(sha, number=14)]
    monkeypatch.setattr(
        versioning,
        "urlopen",
        lambda *_a, **_k: nullcontext(StringIO(json.dumps(payload))),
    )
    with pytest.raises(ValueError, match="Multiple merged PRs"):
        versioning.find_merged_pr("team/link", sha, "test-credential")


@pytest.mark.parametrize(
    "error",
    [
        HTTPError("https://api.github.com", 403, "test-credential", None, None),
        URLError("test-credential"),
    ],
)
def test_lookup_failure_is_not_a_no_bump(
    monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    def fail(*_args: object, **_kwargs: object) -> None:
        raise error

    monkeypatch.setattr(versioning, "urlopen", fail)
    with pytest.raises(RuntimeError, match="GitHub PR lookup failed") as caught:
        versioning.find_merged_pr("team/link", "a" * 40, "test-credential")
    assert "test-credential" not in str(caught.value)


@pytest.mark.parametrize("merged", [True, False])
def test_push_bump_cli(
    release_repo: dict, monkeypatch: pytest.MonkeyPatch, merged: bool
) -> None:
    output = Path(".git/action-output")
    sha = release_repo["merge_commit_sha"]
    payload = [mock_pr(sha)] if merged else []
    monkeypatch.setattr(
        versioning,
        "urlopen",
        lambda *_a, **_k: nullcontext(StringIO(json.dumps(payload))),
    )
    monkeypatch.setattr("sys.argv", [str(SCRIPT), "bump"])
    for name, value in {
        "GITHUB_EVENT_NAME": "push",
        "GITHUB_REF": "refs/heads/main",
        "GITHUB_REPOSITORY": "team/link",
        "GITHUB_SHA": sha,
        "GITHUB_TOKEN": "test-credential",
        "GITHUB_OUTPUT": str(output),
    }.items():
        monkeypatch.setenv(name, value)
    versioning.main()
    if merged:
        assert "bumped=true\nversion=0.2.0\ntag=v0.2.0\nsha=" in output.read_text()
        assert versioning.git("rev-parse", "v0.2.0") != sha
    else:
        assert output.read_text() == "bumped=false\nversion=\ntag=\nsha=\n"
        assert versioning.git("rev-parse", "HEAD") == sha


@pytest.mark.parametrize(
    ("event", "ref"),
    [
        ("pull_request", "refs/heads/main"),
        ("workflow_dispatch", "refs/heads/main"),
        ("push", "refs/heads/develop"),
    ],
)
def test_bump_cli_rejects_other_events(
    monkeypatch: pytest.MonkeyPatch, event: str, ref: str
) -> None:
    monkeypatch.setattr("sys.argv", [str(SCRIPT), "bump"])
    monkeypatch.setenv("GITHUB_EVENT_NAME", event)
    monkeypatch.setenv("GITHUB_REF", ref)
    with pytest.raises(ValueError, match="push to main"):
        versioning.main()
