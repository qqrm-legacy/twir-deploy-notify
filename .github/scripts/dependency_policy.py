"""Read-only Dependabot provenance check; successful CI decides update eligibility."""

import json
import os
import subprocess
from pathlib import Path


def allowed_commit(commit):
    if commit.get("commit", {}).get("verification", {}).get("verified") is not True:
        return False
    if (commit.get("author") or {}).get("login") == "dependabot[bot]":
        return True
    # A GitHub-signed merge commit (for example "Update branch") keeps the batch
    # eligible; any human commits such a merge pulls in fail this same check.
    return len(commit.get("parents", [])) == 2 and (
        commit.get("committer") or {}
    ).get("login") == "web-flow"


def verified_bot_commits(commits, head):
    return bool(commits) and commits[-1].get("sha") == head and all(
        allowed_commit(commit) for commit in commits
    )


def main():
    event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text())
    pr = event["pull_request"]
    repo = event["repository"]["full_name"]
    endpoint = f"repos/{repo}/pulls/{pr['number']}/commits?per_page=100"
    pages = json.loads(subprocess.check_output(
        ["gh", "api", endpoint, "--paginate", "--slurp"], text=True
    ))
    commits = [commit for page in pages for commit in page]
    if not verified_bot_commits(commits, pr["head"]["sha"]):
        raise SystemExit("The checked batch must contain only verified Dependabot "
                         "commits or GitHub-signed base merges and still match "
                         "the event's head commit.")
    print("Dependabot provenance verified. All update types use the required CI gates.")


if __name__ == "__main__":
    main()
