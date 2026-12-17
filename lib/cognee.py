"""A small Cognee Cloud client (standard library). Never prints or logs the key.

Key: read from the env var named by key_env (default COGNEE_API_KEY), else from ~/.cognee/.env.
Base URL: COGNEE_BASE_URL (trailing slash handled; URLs keep the slash the API needs).
"""
from __future__ import annotations

import http.client
import json
import os
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path


class CogneeError(RuntimeError):
    pass


def _dotenv() -> dict:
    p = Path(os.path.expanduser("~/.cognee/.env"))
    out = {}
    if p.exists():
        for line in p.read_text().splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                out[k.strip()] = v.strip().strip('"').strip("'")
    return out


class Cognee:
    def __init__(self, key_env: str = "COGNEE_API_KEY", base_url: str | None = None, timeout: int = 120,
                 transport=None):
        env = {**_dotenv(), **os.environ}
        self._key = env.get(key_env) or ""
        self.base = (base_url or env.get("COGNEE_BASE_URL") or "").rstrip("/")
        self.timeout = timeout
        self._transport = transport  # tests inject a fake: fn(method, url, headers, body) -> (status, bytes)
        if not self._transport and (not self._key or not self.base):
            raise CogneeError(f"Cognee key ({key_env}) or COGNEE_BASE_URL is not set")

    def __repr__(self) -> str:  # never show the key
        return f"Cognee(base={self.base!r}, key=<hidden>)"

    # ------------------------------------------------------------ transport ---
    def _send(self, method: str, path: str, body: bytes | None = None, ctype: str | None = None) -> tuple[int, bytes]:
        url = self.base + path
        headers = {"X-Api-Key": self._key, "Accept": "application/json"}
        if ctype:
            headers["Content-Type"] = ctype
        if self._transport:
            return self._transport(method, url, headers, body)
        req = urllib.request.Request(url, data=body, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                return r.status, r.read()
        except urllib.error.HTTPError as e:
            return e.code, e.read()

    def _call(self, method: str, path: str, payload=None, retries: int = 3):
        body = json.dumps(payload).encode() if payload is not None else None
        delay = 2.0
        for attempt in range(retries + 1):
            try:
                status, raw = self._send(method, path, body, "application/json" if body is not None else None)
            except (urllib.error.URLError, TimeoutError, ConnectionError, http.client.IncompleteRead) as e:
                status, raw = 599, str(e).encode()
            if status < 300:
                return json.loads(raw) if raw else None
            if status in (429, 500, 502, 503, 504, 599) and attempt < retries:
                time.sleep(delay)
                delay *= 2
                continue
            raise CogneeError(f"{method} {path} -> HTTP {status}: {raw[:300].decode(errors='replace')}")

    # ------------------------------------------------------------- datasets ---
    def health(self) -> dict:
        return self._call("GET", "/health")

    def datasets(self) -> list[dict]:
        return self._call("GET", "/api/v1/datasets/")

    def create_dataset(self, name: str) -> dict:
        return self._call("POST", "/api/v1/datasets/", {"name": name})

    def data(self, dataset_id: str, page: int = 500) -> list[dict]:
        out, offset = [], 0
        while True:
            batch = self._call("GET", f"/api/v1/datasets/{dataset_id}/data?limit={page}&offset={offset}") or []
            out.extend(batch)
            if len(batch) < page:
                return out
            offset += page

    def raw(self, dataset_id: str, data_id: str) -> str:
        status, raw = self._send("GET", f"/api/v1/datasets/{dataset_id}/data/{data_id}/raw")
        if status >= 300:
            raise CogneeError(f"raw {data_id} -> HTTP {status}")
        return raw.decode("utf-8", errors="replace")

    def status(self, dataset_id: str) -> str:
        res = self._call("GET", f"/api/v1/datasets/status?dataset={dataset_id}") or {}
        return str(res.get(dataset_id, "UNKNOWN"))

    # ---------------------------------------------------------------- write ---
    def add(self, dataset_id: str, files: list[tuple[str, str]], node_set: list[str]) -> dict:
        """files: [(filename, text)]. One multipart request. node_set = tags shared by these files."""
        boundary = "----brainsync" + uuid.uuid4().hex
        parts = []
        for name, text in files:
            parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="data"; filename="{name}"\r\n'
                         f"Content-Type: text/plain\r\n\r\n".encode() + text.encode("utf-8") + b"\r\n")
        parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="datasetId"\r\n\r\n{dataset_id}\r\n'.encode())
        for tag in node_set:
            parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="node_set"\r\n\r\n{tag}\r\n'.encode())
        parts.append(f"--{boundary}--\r\n".encode())
        status, raw = self._send("POST", "/api/v1/add", b"".join(parts), f"multipart/form-data; boundary={boundary}")
        if status >= 300:
            raise CogneeError(f"add -> HTTP {status}: {raw[:300].decode(errors='replace')}")
        return json.loads(raw) if raw else {}

    def cognify(self, dataset_id: str, ontology_key: str | None = None, custom_prompt: str | None = None) -> dict:
        payload = {"datasetIds": [dataset_id], "runInBackground": True}
        if ontology_key:
            payload["ontologyKey"] = ontology_key
        if custom_prompt:
            payload["customPrompt"] = custom_prompt
        return self._call("POST", "/api/v1/cognify", payload)

    def wait(self, dataset_id: str, timeout_s: int = 1800, every_s: int = 10) -> str:
        end = time.time() + timeout_s
        st = "UNKNOWN"
        while time.time() < end:
            st = self.status(dataset_id)
            if st.endswith("COMPLETED"):
                return st
            if "ERROR" in st or "FAILED" in st:
                raise CogneeError(f"cognify failed: {st}")
            time.sleep(every_s)
        raise CogneeError(f"cognify did not finish in {timeout_s}s (last status {st})")

    def forget_item(self, dataset_id: str, data_id: str):
        """Forget ONE item by its exact data_id. There is deliberately no dataset-wide delete in this client."""
        if not data_id or not dataset_id:
            raise CogneeError("forget_item needs both dataset_id and data_id")
        return self._call("POST", "/api/v1/forget", {"dataId": data_id, "datasetId": dataset_id})

    def improve(self, dataset_id: str, review_conflicts: bool = True, build_index: bool = True,
                timeout_s: int = 1800):
        # A big brain (One Local: ~1,400 items) takes many minutes. One long call, no retry:
        # a retry after a timeout would start a second improve run on the server.
        saved, self.timeout = self.timeout, max(self.timeout, timeout_s)
        try:
            return self._call("POST", "/api/v1/improve", {"datasetId": dataset_id, "runInBackground": False,
                                                          "reviewConflicts": review_conflicts,
                                                          "buildGlobalContextIndex": build_index}, retries=0)
        finally:
            self.timeout = saved

    # --------------------------------------------------------------- search ---
    def search(self, query: str, dataset_ids: list[str], search_type: str = "CHUNKS", top_k: int = 5,
               node_name: list[str] | None = None, only_context: bool = True) -> list:
        payload = {"query": query, "datasetIds": dataset_ids, "searchType": search_type, "topK": top_k,
                   "onlyContext": only_context, "includeReferences": True}
        if node_name:
            payload["nodeName"] = node_name
        return self._call("POST", "/api/v1/search", payload) or []
