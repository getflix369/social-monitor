"""Push updated archive JSON & custom targets from GitHub Actions to an isolated `data-sync` branch
by MERGING with existing remote records so neither GitHub Actions nor Streamlit Cloud overwrites the other.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile

FILES_TO_SYNC = [
    "articles_archive.json",
    "youtube_daily_log.json",
    "custom_targets.json",
]
SYNC_BRANCH = "data-sync"


def _run(cmd: list[str], cwd: str, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, cwd=cwd, check=check, text=True, capture_output=True)


def _merge_json_lists_by_url(local_path: str, remote_path: str, max_items: int = 2500) -> None:
    """Merge two JSON lists of dicts keyed by `url`, preserving all unique records."""
    merged: dict[str, dict] = {}
    for p in (remote_path, local_path):
        if os.path.exists(p):
            try:
                with open(p, "r", encoding="utf-8") as f:
                    data = json.load(f)
                if isinstance(data, list):
                    for item in data:
                        if isinstance(item, dict) and str(item.get("url") or "").strip():
                            merged[str(item["url"]).strip()] = item
            except Exception:
                pass
    if not merged:
        return
    items = list(merged.values())
    if any("pub_timestamp" in x for x in items):
        items.sort(key=lambda x: float(x.get("pub_timestamp", 0)), reverse=True)
    with open(remote_path, "w", encoding="utf-8") as f:
        json.dump(items[:max_items], f, ensure_ascii=False, indent=2)


def _resolve_authenticated_remote(repo_root: str) -> tuple[str, str]:
    """Return (remote_url, extra_header) carrying GitHub Actions credentials into temp workdir."""
    remote_url = _run(["git", "remote", "get-url", "origin"], cwd=repo_root, check=False).stdout.strip()
    extra_hdr = _run(
        ["git", "config", "--get", "http.https://github.com/.extraheader"],
        cwd=repo_root,
        check=False,
    ).stdout.strip()

    gh_token = os.environ.get("GITHUB_TOKEN", "").strip()
    gh_repo = os.environ.get("GITHUB_REPOSITORY", "").strip()
    if gh_token and gh_repo:
        return f"https://x-access-token:{gh_token}@github.com/{gh_repo}.git", ""
    return remote_url, extra_hdr


def main() -> int:
    repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    existing_files = [f for f in FILES_TO_SYNC if os.path.exists(os.path.join(repo_root, f))]
    if not existing_files:
        print("[DataSync] No archive files present yet; skipping push.")
        return 0

    remote_url, extra_hdr = _resolve_authenticated_remote(repo_root)
    if not remote_url:
        print("[DataSync] No git remote configured; skipping.")
        return 0

    auth_args = ["-c", f"http.https://github.com/.extraheader={extra_hdr}"] if extra_hdr else []

    with tempfile.TemporaryDirectory() as workdir:
        clone_res = _run(
            ["git", *auth_args, "clone", "--depth", "1", "--branch", SYNC_BRANCH, remote_url, workdir],
            cwd=repo_root,
            check=False,
        )
        if clone_res.returncode != 0:
            _run(["git", "init"], cwd=workdir)
            _run(["git", "remote", "add", "origin", remote_url], cwd=workdir)
            _run(["git", "checkout", "--orphan", SYNC_BRANCH], cwd=workdir)

        _run(["git", "config", "user.name", "Al-Marsad Sync Bot"], cwd=workdir)
        _run(["git", "config", "user.email", "actions@users.noreply.github.com"], cwd=workdir)

        for fname in existing_files:
            src_f = os.path.join(repo_root, fname)
            dst_f = os.path.join(workdir, fname)
            if fname in ("articles_archive.json", "custom_targets.json"):
                _merge_json_lists_by_url(src_f, dst_f)
            else:
                shutil.copyfile(src_f, dst_f)

        _run(["git", "add"] + existing_files, cwd=workdir)
        diff_res = _run(["git", "diff", "--cached", "--quiet"], cwd=workdir, check=False)
        if diff_res.returncode == 0:
            print("[DataSync] Archive unchanged; no push needed.")
            return 0

        _run(["git", "commit", "-m", "chore(sync): merge archive & custom targets"], cwd=workdir)
        push_res = _run(
            ["git", *auth_args, "push", "origin", f"HEAD:{SYNC_BRANCH}"],
            cwd=workdir,
            check=False,
        )
        if push_res.returncode != 0:
            print(f"[DataSync] Push error: {push_res.stderr.strip()}")
            return 0
        print(f"[DataSync] Successfully merged & synced {', '.join(existing_files)} to branch '{SYNC_BRANCH}'.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
