"""A tiny GitHub REST client for the runner jobs (audit, decision scan). Standard library only.

- The token is read from an environment variable whose NAME is passed in; it is never printed, logged or put
  in an exception message.
- Pagination follows the `Link: rel="next"` header.
- Retries (with backoff) on 5xx, 429 and the secondary rate limit (403 with Retry-After or that message).
- The HTTP layer is a `transport` callable, so tests pass a fake and never reach GitHub:
      transport(method, url, headers, body_bytes_or_None) -> (status, headers_dict, body_bytes)
"""
from __future__ import annotations

import base64
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request

API = "https://api.github.com"


class GitHubError(RuntimeError):
    def __init__(self, status: int, method: str, path: str, message: str):
        super().__init__(f"GitHub {method} {path}: HTTP {status}: {message[:300]}")
        self.status = status


def urllib_transport(method: str, url: str, headers: dict, body: bytes | None):
    req = urllib.request.Request(url, data=body, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=60) as r:  # noqa: S310 (fixed https API host)
            return r.status, {k.lower(): v for k, v in r.headers.items()}, r.read()
    except urllib.error.HTTPError as e:
        return e.code, {k.lower(): v for k, v in (e.headers or {}).items()}, e.read() or b""


class GitHub:
    def __init__(self, token_env: str = "GITHUB_TOKEN", transport=None, base: str = API, retries: int = 4,
                 sleep=time.sleep, now=time.time, token_required: bool = True):
        self._token = os.environ.get(token_env, "")
        if token_required and not self._token:
            raise SystemExit(f"environment variable {token_env} is empty: the runner must provide it")
        self.token_env = token_env
        self.base = base.rstrip("/")
        self.transport = transport or urllib_transport
        self.retries = retries
        self.sleep = sleep
        self.now = now

    def __repr__(self) -> str:  # never show the token
        return f"GitHub(token_env={self.token_env!r}, base={self.base!r})"

    # ------------------------------------------------------------- core ---
    def _url(self, path: str, params: dict | None = None) -> str:
        url = path if path.startswith("http") else self.base + path
        if params:
            url += ("&" if "?" in url else "?") + urllib.parse.urlencode({k: v for k, v in params.items() if v is not None})
        return url

    def request(self, method: str, path: str, params: dict | None = None, body=None, ok404: bool = False):
        """One call with retries. Returns (parsed_json_or_None, headers)."""
        url = self._url(path, params)
        headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28",
                   "User-Agent": "brain-runner"}
        if self._token:
            headers["Authorization"] = f"Bearer {self._token}"
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        shown = urllib.parse.urlsplit(url).path
        for attempt in range(self.retries + 1):
            status, rh, raw = self.transport(method, url, headers, data)
            text = raw.decode("utf-8", "replace") if raw else ""
            secondary = status in (403, 429) and ("retry-after" in rh or "secondary rate limit" in text.lower()
                                                  or rh.get("x-ratelimit-remaining") == "0")
            if (status >= 500 or secondary) and attempt < self.retries:
                retry_after = float(rh.get("retry-after") or 0)
                if retry_after:
                    wait = retry_after
                elif rh.get("x-ratelimit-remaining") == "0" and rh.get("x-ratelimit-reset"):
                    # primary rate limit, not secondary: GitHub gives no Retry-After for this one, only a
                    # reset epoch, which can be tens of minutes away. The plain exponential backoff below
                    # would retry far too soon, fail the same way every time, and exhaust retries before
                    # the quota actually resets - capped so one repo can't stall the whole run for an hour.
                    wait = min(300.0, max(0.0, float(rh["x-ratelimit-reset"]) - self.now()))
                else:
                    wait = min(60.0, 2.0 ** attempt)
                self.sleep(wait)
                continue
            if status == 404 and ok404:
                return None, rh
            if status >= 400:
                try:
                    msg = json.loads(text).get("message", text)
                except ValueError:
                    msg = text
                raise GitHubError(status, method, shown, msg.replace(self._token, "***") if self._token else msg)
            return (json.loads(text) if text.strip() else None), rh
        raise GitHubError(599, method, shown, "retries exhausted")  # pragma: no cover

    def get(self, path, params=None, ok404=False):
        return self.request("GET", path, params, ok404=ok404)[0]

    def paged(self, path: str, params: dict | None = None, stop=None) -> list:
        """All pages. `stop(item)` returning True ends early (item not included)."""
        out, url, params = [], path, {**(params or {}), "per_page": 100}
        while url:
            data, rh = self.request("GET", url, params)
            items = data.get("items", data) if isinstance(data, dict) else (data or [])
            for it in items:
                if stop and stop(it):
                    return out
                out.append(it)
            m = re.search(r'<([^>]+)>;\s*rel="next"', rh.get("link", ""))
            url, params = (m.group(1), None) if m else (None, None)
        return out

    # ---------------------------------------------------------- commits ---
    def list_commits(self, repo: str, branch: str, since_sha: str | None = None) -> list[dict]:
        """Commits on a branch, newest first, stopping at since_sha (not included)."""
        return self.paged(f"/repos/{repo}/commits", {"sha": branch},
                          stop=(lambda c: c["sha"] == since_sha) if since_sha else None)

    def get_commit(self, repo: str, sha: str) -> dict:
        """author/committer (GitHub logins in .author/.committer), commit.verification, parents, files."""
        return self.get(f"/repos/{repo}/commits/{sha}")

    def commit_pulls(self, repo: str, sha: str) -> list[dict]:
        return self.paged(f"/repos/{repo}/commits/{sha}/pulls")

    def set_status(self, repo: str, sha: str, state: str, context: str, description: str = "") -> dict:
        return self.request("POST", f"/repos/{repo}/statuses/{sha}",
                            body={"state": state, "context": context, "description": description[:140]})[0]

    # -------------------------------------------------------------- PRs ---
    def get_pull(self, repo: str, number: int) -> dict:
        return self.get(f"/repos/{repo}/pulls/{number}")

    def list_pulls(self, repo: str, state: str = "open", head: str | None = None) -> list[dict]:
        return self.paged(f"/repos/{repo}/pulls", {"state": state, "head": head})

    def pr_reviews(self, repo: str, number: int) -> list[dict]:
        return self.paged(f"/repos/{repo}/pulls/{number}/reviews")

    def pr_review_comments(self, repo: str, number: int) -> list[dict]:
        return self.paged(f"/repos/{repo}/pulls/{number}/comments")

    def issue_comments(self, repo: str, number: int) -> list[dict]:
        return self.paged(f"/repos/{repo}/issues/{number}/comments")

    def pr_commits(self, repo: str, number: int) -> list[dict]:
        return self.paged(f"/repos/{repo}/pulls/{number}/commits")

    def create_pull(self, repo: str, head: str, base: str, title: str, body: str) -> dict:
        return self.request("POST", f"/repos/{repo}/pulls",
                            body={"head": head, "base": base, "title": title, "body": body})[0]

    def update_pull(self, repo: str, number: int, **fields) -> dict:
        return self.request("PATCH", f"/repos/{repo}/pulls/{number}", body=fields)[0]

    def request_reviewers(self, repo: str, number: int, logins: list[str]) -> dict:
        return self.request("POST", f"/repos/{repo}/pulls/{number}/requested_reviewers", body={"reviewers": logins})[0]

    def close_pull(self, repo: str, number: int) -> dict:
        return self.update_pull(repo, number, state="closed")

    # ----------------------------------------------------------- issues ---
    def list_issues(self, repo: str, state: str = "open", labels: str | None = None) -> list[dict]:
        return [i for i in self.paged(f"/repos/{repo}/issues", {"state": state, "labels": labels})
                if "pull_request" not in i]

    def create_issue(self, repo: str, title: str, body: str, labels: list[str] | None = None,
                     assignees: list[str] | None = None) -> dict:
        payload = {"title": title, "body": body}
        if labels:
            payload["labels"] = labels
        if assignees:
            payload["assignees"] = assignees
        return self.request("POST", f"/repos/{repo}/issues", body=payload)[0]

    def comment(self, repo: str, number: int, body: str) -> dict:
        return self.request("POST", f"/repos/{repo}/issues/{number}/comments", body={"body": body})[0]

    # ------------------------------------------------- branches and files ---
    def list_branches(self, repo: str) -> list[dict]:
        return self.paged(f"/repos/{repo}/branches")

    def get_ref(self, repo: str, branch: str) -> str | None:
        data = self.get(f"/repos/{repo}/git/ref/heads/{branch}", ok404=True)
        return data["object"]["sha"] if data else None

    def create_ref(self, repo: str, branch: str, sha: str) -> dict:
        return self.request("POST", f"/repos/{repo}/git/refs", body={"ref": f"refs/heads/{branch}", "sha": sha})[0]

    def update_ref(self, repo: str, branch: str, sha: str, force: bool = False) -> dict:
        self._bot_branch(branch)
        return self.request("PATCH", f"/repos/{repo}/git/refs/heads/{branch}", body={"sha": sha, "force": force})[0]

    def list_dir(self, repo: str, path: str, ref: str) -> list[dict]:
        data = self.get(f"/repos/{repo}/contents/{path}", {"ref": ref}, ok404=True)
        return data if isinstance(data, list) else []

    def get_file(self, repo: str, path: str, ref: str) -> str | None:
        data = self.get(f"/repos/{repo}/contents/{path}", {"ref": ref}, ok404=True)
        if not data or isinstance(data, list):
            return None
        return base64.b64decode(data.get("content", "")).decode("utf-8")

    def put_file(self, repo: str, path: str, branch: str, text: str, message: str, sha: str | None = None) -> dict:
        self._bot_branch(branch)
        body = {"message": message, "branch": branch, "content": base64.b64encode(text.encode()).decode()}
        if sha:
            body["sha"] = sha
        return self.request("PUT", f"/repos/{repo}/contents/{path}", body=body)[0]

    def commit_files(self, repo: str, branch: str, files: dict[str, str | None], message: str,
                     base_sha: str | None = None) -> str:
        """One commit on a bot branch with many files (text, or None to delete). Creates the branch from
        base_sha when it does not exist. Returns the new commit sha. Never writes main."""
        self._bot_branch(branch)
        head = self.get_ref(repo, branch)
        parent = head or base_sha
        if not parent:
            raise ValueError(f"{branch} does not exist and no base_sha was given")
        base_tree = self.get(f"/repos/{repo}/git/commits/{parent}")["tree"]["sha"]
        # GitHub answers 422 "Invalid tree info" to an empty list or to deleting a path that is not there
        gone = {p for p, t in files.items() if t is None
                and self.get(f"/repos/{repo}/contents/{p}", {"ref": parent}, ok404=True) is None}
        tree = [{"path": p, "mode": "100644", "type": "blob", **({"content": t} if t is not None else {"sha": None})}
                for p, t in sorted(files.items()) if p not in gone]
        new_tree = (self.request("POST", f"/repos/{repo}/git/trees", body={"base_tree": base_tree, "tree": tree})[0]["sha"]
                    if tree else base_tree)
        commit = self.request("POST", f"/repos/{repo}/git/commits",
                              body={"message": message, "tree": new_tree, "parents": [parent]})[0]["sha"]
        if head:
            self.update_ref(repo, branch, commit)
        else:
            self.create_ref(repo, branch, commit)
        return commit

    @staticmethod
    def _bot_branch(branch: str) -> None:
        if not (branch == "inbox" or branch.startswith("bot/")):
            raise ValueError(f"the bot writes only to inbox and bot/* branches, not {branch}")
