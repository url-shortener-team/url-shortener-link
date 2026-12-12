import argparse
import json
import os
import re
import subprocess
import tomllib
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

TITLE = re.compile(
    r"(?P<type>feat|fix|perf|refactor|chore|docs|test|ci|build|style)"
    r"(?:\([^()\r\n]+\))?(?P<breaking>!)?: [^\s][^\r\n]*"
)
BREAKING = re.compile(r"^BREAKING(?: CHANGE|-CHANGE):[ \t]*\S", re.MULTILINE)
SEMVER = re.compile(r"(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)")


def bump_level(title: str, body: str) -> str:
    match = TITLE.fullmatch(title)
    if match is None:
        raise ValueError("PR title must follow type(scope)!: description")
    if match["breaking"] or BREAKING.search(body):
        return "major"
    if match["type"] == "feat":
        return "minor"
    if match["type"] in {"fix", "perf", "refactor", "chore"}:
        return "patch"
    return "none"


def git(*arguments: str) -> str:
    return subprocess.run(
        ["git", *arguments], check=True, text=True, stdout=subprocess.PIPE
    ).stdout.strip()


def read_versions() -> tuple[str, dict, dict]:
    project = tomllib.loads(Path("pyproject.toml").read_text(encoding="utf-8"))
    lock = tomllib.loads(Path("uv.lock").read_text(encoding="utf-8"))
    name = project["project"]["name"]
    version = project["project"]["version"]
    packages = [package for package in lock["package"] if package["name"] == name]
    if (
        SEMVER.fullmatch(version) is None
        or len(packages) != 1
        or packages[0]["version"] != version
    ):
        raise ValueError(
            "Project and lock versions must contain the same stable SemVer"
        )
    return version, project, lock


def find_merged_pr(repository: str, sha: str, token: str) -> dict | None:
    request = Request(
        f"https://api.github.com/repos/{repository}/commits/{sha}/pulls?per_page=100",
        headers={
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {token}",
            "User-Agent": "link-service-versioning",
            "X-GitHub-Api-Version": "2022-11-28",
        },
    )
    try:
        with urlopen(request, timeout=30) as response:
            pull_requests = json.load(response)
    except HTTPError as error:
        raise RuntimeError(f"GitHub PR lookup failed (HTTP {error.code})") from None
    except URLError:
        raise RuntimeError("GitHub PR lookup failed due to a network error") from None
    matches = [
        pr
        for pr in pull_requests
        if pr.get("merged_at")
        and pr.get("merge_commit_sha") == sha
        and pr["base"]["ref"] == "main"
        and pr["base"]["repo"]["full_name"].lower() == repository.lower()
    ]
    if len(matches) > 1:
        raise ValueError(
            "Multiple merged PRs match this commit; version was not published"
        )
    if not matches:
        return None
    return {**matches[0], "merged": True}


def publish_version(pr: dict, level: str) -> dict[str, str]:
    if not pr["merged"] or pr["base"]["ref"] != "main":
        raise ValueError("Version publication requires a merged PR targeting main")
    if level == "none":
        return {"bumped": "false", "version": "", "tag": "", "sha": ""}
    if git("status", "--porcelain"):
        raise ValueError("Version publication requires a clean working tree")

    git("fetch", "origin", "main", "--tags")
    head = git("rev-parse", "FETCH_HEAD")
    git("checkout", "--detach", head)
    version, project, lock = read_versions()
    marker = f"Version-Bump-PR: #{pr['number']}"
    if (
        head != pr["merge_commit_sha"]
        and git("rev-parse", "HEAD^") == pr["merge_commit_sha"]
        and git("log", "-1", "--format=%B") == f"chore(version): {version}\n\n{marker}"
        and git("rev-parse", f"refs/tags/v{version}") == head
    ):
        return {"bumped": "true", "version": version, "tag": f"v{version}", "sha": head}
    if head != pr["merge_commit_sha"]:
        raise ValueError(
            "main has changed since this PR merged; version was not published"
        )

    subprocess.run(["uv", "version", "--bump", level, "--no-sync"], check=True)
    new_version, new_project, new_lock = read_versions()
    new_project["project"]["version"] = version
    name = project["project"]["name"]
    for package in new_lock["package"]:
        if package["name"] == name:
            package["version"] = version
    if new_project != project or new_lock != lock:
        raise ValueError(
            "Version bump must not change dependencies or other project metadata"
        )

    tag = f"v{new_version}"
    git("add", "--", "pyproject.toml", "uv.lock")
    git("commit", "-m", f"chore(version): {new_version}", "-m", marker)
    sha = git("rev-parse", "HEAD")
    git("tag", tag, sha)
    git("push", "--atomic", "origin", "HEAD:refs/heads/main", f"refs/tags/{tag}")
    return {"bumped": "true", "version": new_version, "tag": tag, "sha": sha}


def check_image_source(version: str, tag: str, sha: str) -> None:
    if (
        SEMVER.fullmatch(version) is None
        or tag != f"v{version}"
        or re.fullmatch(r"[0-9a-f]{40}", sha) is None
    ):
        raise ValueError(
            "Image source requires a stable SemVer, matching tag and full SHA"
        )
    project_version, _, _ = read_versions()
    if (
        project_version != version
        or git("rev-parse", "HEAD") != sha
        or git("rev-parse", f"refs/tags/{tag}^{{commit}}") != sha
    ):
        raise ValueError(
            "Image version, project, lock, tag and checked-out SHA must match"
        )


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=("check-pr", "bump", "check-image"))
    arguments = parser.parse_args()
    if arguments.command == "check-image":
        check_image_source(os.environ["VERSION"], os.environ["TAG"], os.environ["SHA"])
        print("Image source verified")
        return
    if arguments.command == "bump":
        if (
            os.environ["GITHUB_EVENT_NAME"] != "push"
            or os.environ["GITHUB_REF"] != "refs/heads/main"
        ):
            raise ValueError("Version bump requires a push to main")
        pr = find_merged_pr(
            os.environ["GITHUB_REPOSITORY"],
            os.environ["GITHUB_SHA"],
            os.environ["GITHUB_TOKEN"],
        )
    else:
        event = json.loads(
            Path(os.environ["GITHUB_EVENT_PATH"]).read_text(encoding="utf-8")
        )
        pr = event["pull_request"]
    if pr is None:
        level = "none"
        outputs = {"bumped": "false", "version": "", "tag": "", "sha": ""}
    else:
        level = bump_level(pr["title"], pr.get("body") or "")
        outputs = {"bump": level}
        if arguments.command == "bump":
            outputs = publish_version(pr, level)
    with Path(os.environ["GITHUB_OUTPUT"]).open("a") as output:
        for name, value in outputs.items():
            output.write(f"{name}={value}\n")
    print(f"Version bump: {level}")


if __name__ == "__main__":
    main()
