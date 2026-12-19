#!/usr/bin/env python3
"""Sync Windows and macOS Codex/ChatGPT Desktop releases from GitHub to GitCode.

Credentials are read strictly from environment variables:
  - GITCODE_TOKEN (required)
  - GITHUB_TOKEN (optional, recommended in CI to avoid rate limits)
"""
from __future__ import annotations

import argparse
import hashlib
import http.client
import json
import os
import re
import ssl
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

GITHUB_API = "https://api.github.com"
GITCODE_API = "https://api.gitcode.com/api/v5"
DEFAULT_SOURCE_REPO = "Wangnov/codex-app-mirror"
DEFAULT_GITCODE_REPO = "icepie/codex-app-mirror"

ASSET_PATTERNS = (
    re.compile(r"^OpenAI\.Codex_[^/]+\.Msix$"),
    re.compile(r"^Codex-darwin-(?:arm64|x64)-[^/]+\.zip$"),
    re.compile(r"^Codex-mac-(?:arm64|x64)\.dmg$"),
    re.compile(r"^ChatGPT[0-9]+-[0-9]+-(?:arm64|x64)\.delta$"),
    re.compile(r"^release-manifest\.json$"),
    re.compile(r"^SHA256SUMS(?:-(?:windows|macos))?\.txt$"),
)


def should_sync_asset(name: str) -> bool:
    return any(p.match(name) for p in ASSET_PATTERNS)


def gitcode_asset_name(name: str) -> str:
    # GitCode attachment filename rules reject "ChatGPT"; map delta prefix to "Codex".
    if name.startswith("ChatGPT"):
        return "Codex" + name[len("ChatGPT"):]
    return name


def asset_priority(asset: dict) -> tuple[int, int, str]:
    """Order core client installers and small files ahead of large legacy deltas."""
    name = asset.get("name", "")
    size = int(asset.get("size") or 0)
    if name.startswith("SHA256SUMS") or name == "release-manifest.json":
        return (0, size, name)
    if name.endswith(".Msix") or name.startswith("Codex-darwin-"):
        return (1, size, name)
    if name.endswith(".delta"):
        return (2, size, name)
    return (3, size, name)


def log(msg: str) -> None:
    print(msg, flush=True)


def http_json(method: str, url: str, headers: dict[str, str], payload: dict | None = None, timeout: int = 45) -> tuple[int, dict | list]:
    body = None
    req_headers = dict(headers)
    if payload is not None:
        body = json.dumps(payload).encode("utf-8")
        req_headers.setdefault("Content-Type", "application/json")
    last_err: Exception | None = None
    for attempt in range(4):
        try:
            req = urllib.request.Request(url, data=body, headers=req_headers, method=method)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8")
                return resp.status, (json.loads(raw) if raw else {})
        except urllib.error.HTTPError as e:
            raw = e.read().decode("utf-8", errors="replace")
            if e.code in (429, 500, 502, 503, 504) and attempt < 3:
                time.sleep(2 * (attempt + 1))
                continue
            raise RuntimeError(f"HTTP {e.code} {method} {url}: {raw[:400]}") from e
        except Exception as e:
            last_err = e
            if attempt < 3:
                time.sleep(2 * (attempt + 1))
                continue
            raise
    assert last_err is not None
    raise last_err


def fetch_github_release(repo: str, tag: str, github_token: str) -> dict:
    headers = {"Accept": "application/vnd.github+json", "User-Agent": "nicecode-sync/1.0"}
    if github_token:
        headers["Authorization"] = f"Bearer {github_token}"
    if tag and tag != "latest":
        url = f"{GITHUB_API}/repos/{repo.strip('/')}/releases/tags/{urllib.parse.quote(tag, safe='')}"
    else:
        url = f"{GITHUB_API}/repos/{repo.strip('/')}/releases/latest"
    _, data = http_json("GET", url, headers)
    if not isinstance(data, dict) or not data.get("tag_name"):
        raise RuntimeError(f"Invalid GitHub release response from {url}")
    return data


def ensure_gitcode_release(repo: str, token: str, tag: str, source_repo: str) -> dict:
    headers = {"PRIVATE-TOKEN": token, "Accept": "application/json"}
    tag_url = f"{GITCODE_API}/repos/{repo.strip('/')}/releases/tags/{urllib.parse.quote(tag, safe='')}"
    try:
        _, existing = http_json("GET", tag_url, headers)
        if isinstance(existing, dict) and existing.get("tag_name"):
            return existing
    except RuntimeError as e:
        if "HTTP 404 " not in str(e):
            raise
    create_url = f"{GITCODE_API}/repos/{repo.strip('/')}/releases"
    _, created = http_json(
        "POST",
        create_url,
        headers,
        payload={
            "tag_name": tag,
            "name": tag,
            "body": f"Mirrored Windows & macOS desktop installers from {source_repo}@{tag}",
            "target_commitish": "main",
        },
    )
    if not isinstance(created, dict):
        raise RuntimeError(f"Unexpected GitCode release response: {created}")
    return created


def download_and_verify(url: str, dest: Path, expected_sha256: str, github_token: str) -> int:
    headers = {"User-Agent": "nicecode-sync/1.0"}
    if github_token and "github.com" in url:
        headers["Authorization"] = f"Bearer {github_token}"
    for attempt in range(4):
        try:
            req = urllib.request.Request(url, headers=headers)
            h = hashlib.sha256()
            size = 0
            with urllib.request.urlopen(req, timeout=300) as resp, dest.open("wb") as f:
                while True:
                    chunk = resp.read(1 << 20)
                    if not chunk:
                        break
                    f.write(chunk)
                    h.update(chunk)
                    size += len(chunk)
            if expected_sha256 and h.hexdigest().lower() != expected_sha256.lower():
                raise RuntimeError(f"SHA-256 mismatch for {dest.name}: got {h.hexdigest()}, want {expected_sha256}")
            return size
        except Exception:
            if attempt == 3:
                raise
            time.sleep(2 * (attempt + 1))
    raise RuntimeError(f"Failed to download {url}")


def stream_put_file(upload_url: str, local_path: Path, headers: dict[str, str], socket_timeout: int = 60) -> int:
    parsed = urllib.parse.urlsplit(upload_url)
    if parsed.scheme != "https":
        raise RuntimeError(f"Unsupported upload URL scheme: {parsed.scheme}")
    size = local_path.stat().st_size
    req_path = parsed.path + (f"?{parsed.query}" if parsed.query else "")
    put_headers = dict(headers)
    put_headers["Content-Length"] = str(size)
    conn = http.client.HTTPSConnection(
        parsed.hostname,
        parsed.port or 443,
        timeout=socket_timeout,
        context=ssl.create_default_context(),
    )
    try:
        conn.putrequest("PUT", req_path)
        for k, v in put_headers.items():
            conn.putheader(k, str(v))
        conn.endheaders()
        with local_path.open("rb") as f:
            while True:
                chunk = f.read(1 << 20)
                if not chunk:
                    break
                conn.send(chunk)
        resp = conn.getresponse()
        body = resp.read(512)
        if resp.status not in (200, 201, 203, 204):
            raise RuntimeError(f"GitCode PUT upload failed: status={resp.status} body={body[:200]!r}")
        return size
    finally:
        conn.close()


def upload_gitcode_asset(repo: str, token: str, tag: str, local_path: Path, file_name: str) -> int:
    headers = {"PRIVATE-TOKEN": token, "Accept": "application/json"}
    q = urllib.parse.urlencode({"file_name": file_name})
    info_url = f"{GITCODE_API}/repos/{repo.strip('/')}/releases/{urllib.parse.quote(tag, safe='')}/upload_url?{q}"
    for attempt in range(4):
        try:
            _, info = http_json("GET", info_url, headers)
            assert isinstance(info, dict)
            upload_url = info["url"]
            put_headers = dict(info.get("headers") or {})
            return stream_put_file(upload_url, local_path, put_headers)
        except Exception as e:
            if attempt == 3:
                raise
            log(f"[retry upload] {file_name} attempt {attempt + 1}/4 failed: {e}")
            time.sleep(2 * (attempt + 1))
    return local_path.stat().st_size


def main() -> None:
    parser = argparse.ArgumentParser(description="Sync Windows/macOS Codex desktop releases to GitCode.")
    parser.add_argument("--source-repo", default=DEFAULT_SOURCE_REPO)
    parser.add_argument("--gitcode-repo", default=DEFAULT_GITCODE_REPO)
    parser.add_argument("--tag", default="latest")
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--workers", type=int, default=3)
    args = parser.parse_args()

    gitcode_token = os.environ.get("GITCODE_TOKEN", "").strip()
    if not gitcode_token:
        raise SystemExit("Missing GITCODE_TOKEN environment variable")
    github_token = os.environ.get("GITHUB_TOKEN", "").strip()

    gh_release = fetch_github_release(args.source_repo, args.tag, github_token)
    tag = gh_release["tag_name"]
    assets = [a for a in (gh_release.get("assets") or []) if should_sync_asset(a.get("name", ""))]
    if not assets:
        raise SystemExit(f"No matching Win/Mac assets found in {args.source_repo}@{tag}")

    gc_release = ensure_gitcode_release(args.gitcode_repo, gitcode_token, tag, args.source_repo)
    existing_names = {a.get("name") for a in (gc_release.get("assets") or []) if a.get("name")}
    pending = sorted(
        (a for a in assets if args.force or gitcode_asset_name(a["name"]) not in existing_names),
        key=asset_priority,
    )

    log(f"[sync] {args.source_repo}@{tag} -> gitcode:{args.gitcode_repo}@{tag} (total={len(assets)}, existing={len(existing_names)}, pending={len(pending)})")
    if not pending:
        log("[sync] Already up to date.")
        return

    def process_asset(asset: dict, workdir: Path) -> tuple[str, int, float]:
        name = asset["name"]
        target_name = gitcode_asset_name(name)
        digest = (asset.get("digest") or "").removeprefix("sha256:")
        dest = workdir / name
        t0 = time.monotonic()
        log(f"[start] {target_name} ({int(asset.get('size') or 0) / (1 << 20):.1f} MiB)")
        try:
            dl_size = download_and_verify(asset["browser_download_url"], dest, digest, github_token)
            t1 = time.monotonic()
            log(f"[downloaded] {target_name} ({dl_size / (1 << 20):.1f} MiB in {t1 - t0:.1f}s)")
            size = upload_gitcode_asset(args.gitcode_repo, gitcode_token, tag, dest, target_name)
            return target_name, size, time.monotonic() - t1
        finally:
            dest.unlink(missing_ok=True)

    with tempfile.TemporaryDirectory(prefix="codex-sync-") as tmp:
        workdir = Path(tmp)
        with ThreadPoolExecutor(max_workers=max(1, args.workers)) as pool:
            futures = {pool.submit(process_asset, a, workdir): a["name"] for a in pending}
            for fut in as_completed(futures):
                name, size, up_s = fut.result()
                mbps = (size / (1 << 20)) / max(up_s, 0.01)
                log(f"[uploaded] {name} ({size / (1 << 20):.1f} MiB in {up_s:.1f}s, {mbps:.1f} MiB/s)")

    log("[sync] Done.")


if __name__ == "__main__":
    main()
