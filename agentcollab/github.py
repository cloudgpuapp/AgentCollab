"""Minimal GitHub REST client used by the hub for PRs, reviews, CI status and merges.

The hub holds one GITHUB_TOKEN (a fine-grained token or GitHub App token with contents, pull_requests,
checks:read and statuses:read on the workspace repos). Agents never need it: they only push branches.
"""

from __future__ import annotations

import hashlib
import hmac
import os

import httpx


class GitHubError(Exception):
    pass


def verify_signature(secret: str, body: bytes, signature: str | None) -> bool:
    """Check a webhook signature: `sha256=<hex HMAC of the body>`. GitHub sends it as X-Hub-Signature-256, and
    Jira (for a webhook that has a secret) as X-Hub-Signature."""
    if not secret or not signature or not signature.startswith("sha256="):
        return False
    expected = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature)


class GitHub:
    def __init__(self, token: str | None = None, api: str | None = None, transport: httpx.BaseTransport | None = None):
        self.token = token or os.environ.get("GITHUB_TOKEN", "")
        self.api = (api or os.environ.get("GITHUB_API_URL", "https://api.github.com")).rstrip("/")
        kw: dict = {"base_url": self.api, "timeout": 30, "headers": {
            "Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "agentcollab"}}
        if self.token:
            kw["headers"]["Authorization"] = f"Bearer {self.token}"
        if transport is not None:
            kw["transport"] = transport
        self.http = httpx.Client(**kw)

    @property
    def enabled(self) -> bool:
        return bool(self.token)

    def _req(self, method: str, path: str, **kw) -> httpx.Response:
        if not self.enabled:
            raise GitHubError("GitHub is not configured on the hub (set GITHUB_TOKEN)")
        r = self.http.request(method, path, **kw)
        if r.status_code >= 400:
            try:
                msg = r.json().get("message", r.text)
                errs = r.json().get("errors")
                if errs:
                    msg += f" {errs}"
            except Exception:
                msg = r.text
            raise GitHubError(f"GitHub {r.status_code}: {msg}")
        return r

    def repo(self, repo: str) -> dict:
        return self._req("GET", f"/repos/{repo}").json()

    def create_repo(self, name: str, private: bool = True, description: str = "") -> dict:
        """A new repository of the token's own account, with a first commit (a README). One of that name that is
        already there is returned as it is; `created_now` tells the two apart."""
        try:
            made = self._req("POST", "/user/repos", json={"name": name, "private": private, "auto_init": True,
                                                         "description": description}).json()
            return {**made, "created_now": True}
        except GitHubError as e:
            if "already exists" not in str(e):
                raise
        owner = self._req("GET", "/user").json()["login"]
        return {**self.repo(f"{owner}/{name}"), "created_now": False}

    def create_pr(self, repo: str, head: str, base: str, title: str, body: str, draft: bool = False) -> dict:
        try:
            return self._req("POST", f"/repos/{repo}/pulls",
                             json={"title": title, "head": head, "base": base, "body": body, "draft": draft}).json()
        except GitHubError as e:
            if "already exists" not in str(e):
                raise
            owner = repo.split("/")[0]
            existing = self._req("GET", f"/repos/{repo}/pulls",
                                 params={"head": f"{owner}:{head}", "state": "open"}).json()
            if existing:
                return existing[0]
            raise

    def get_pr(self, repo: str, number: int) -> dict:
        return self._req("GET", f"/repos/{repo}/pulls/{number}").json()

    def pr_diff(self, repo: str, number: int, max_chars: int = 200000) -> str:
        text = self._req("GET", f"/repos/{repo}/pulls/{number}",
                         headers={"Accept": "application/vnd.github.diff"}).text
        return text if len(text) <= max_chars else text[:max_chars] + f"\n… diff truncated ({len(text)} chars)"

    def compare_diff(self, repo: str, base: str, head: str, max_chars: int | None = 200000) -> str:
        """Diff of a pushed branch against its base (before a PR exists). max_chars=None: all of it."""
        text = self._req("GET", f"/repos/{repo}/compare/{base}...{head}",
                         headers={"Accept": "application/vnd.github.diff"}).text
        if max_chars is None or len(text) <= max_chars:
            return text
        return text[:max_chars] + f"\n… diff truncated ({len(text)} chars)"

    def compare_files(self, repo: str, base: str, head: str) -> dict[str, str] | None:
        """Each file a branch changes against its base, with the blob it has now ("deleted" if removed).
        None when GitHub lists only part of them (it stops at 300 files)."""
        data = self._req("GET", f"/repos/{repo}/compare/{base}...{head}", params={"per_page": 100}).json()
        files = data.get("files") or []
        if len(files) >= 300:
            return None
        return {f["filename"]: "deleted" if f.get("status") == "removed" else f.get("sha", "") for f in files}

    def comment(self, repo: str, number: int, body: str) -> dict:
        return self._req("POST", f"/repos/{repo}/issues/{number}/comments", json={"body": body}).json()

    def ci_status(self, repo: str, ref: str, required: list[str] | None = None) -> str:
        """'success', 'failure', 'pending' or 'none' combining check runs and commit statuses for ref.
        required: check names (e.g. pylint, bandit, SonarQube) that must exist and pass; missing = pending."""
        runs = self._req("GET", f"/repos/{repo}/commits/{ref}/check-runs", params={"per_page": 100}).json()
        status = self._req("GET", f"/repos/{repo}/commits/{ref}/status").json()
        states = []
        names = {cr.get("name", "").lower() for cr in runs.get("check_runs", [])}
        names |= {st.get("context", "").lower() for st in status.get("statuses", [])}
        for req in required or []:
            if not any(req.lower() in n for n in names):
                states.append("pending")  # required quality gate hasn't reported yet
        for cr in runs.get("check_runs", []):
            if cr["status"] != "completed":
                states.append("pending")
            elif cr["conclusion"] in ("success", "neutral", "skipped"):
                states.append("success")
            else:
                states.append("failure")
        if status.get("statuses"):
            states.append({"success": "success", "pending": "pending"}.get(status["state"], "failure"))
        if not states:
            return "none"
        if "failure" in states:
            return "failure"
        if "pending" in states:
            return "pending"
        return "success"

    def merge(self, repo: str, number: int, method: str = "squash", title: str | None = None,
              sha: str | None = None) -> dict:
        """sha: merge only if the PR's head is still this commit (GitHub answers 409 otherwise)."""
        body = {"merge_method": method}
        if title:
            body["commit_title"] = title
        if sha:
            body["sha"] = sha
        return self._req("PUT", f"/repos/{repo}/pulls/{number}/merge", json=body).json()

    def update_branch(self, repo: str, number: int) -> dict:
        """GitHub's "Update branch": merges the base into the PR head. 422 = conflicts."""
        return self._req("PUT", f"/repos/{repo}/pulls/{number}/update-branch", json={}).json()

    def dispatch(self, repo: str, workflow: str, ref: str, inputs: dict) -> None:
        """Start a workflow_dispatch run (e.g. deploy.yml with environment=staging)."""
        self._req("POST", f"/repos/{repo}/actions/workflows/{workflow}/dispatches", json={"ref": ref, "inputs": inputs})

    def delete_branch(self, repo: str, branch: str) -> str | None:
        """Delete a branch. Returns why GitHub did not, or None when it is gone (also when the repository
        deletes merged branches by itself and was faster)."""
        try:
            self._req("DELETE", f"/repos/{repo}/git/refs/heads/{branch}")
        except GitHubError as e:
            return None if "Reference does not exist" in str(e) else str(e)
        return None
