"""Put the djnext website on Hugging Face Spaces (run by .github/workflows/deploy-site.yml on every push to main).

Needs HF_TOKEN (a Hugging Face write token). Creates, the first time only:
  <user>/djnext        the Space (Docker, free CPU): the website
  <user>/djnext-data   a private dataset: the website's saved data (likes lists, what each track sounds like)
and gives the Space the two settings it needs to save its data there.
"""
from __future__ import annotations

import os
import shutil
import sys
import tempfile
from pathlib import Path

from huggingface_hub import HfApi

ROOT = Path(__file__).resolve().parents[2]
FILES = ["Dockerfile", "requirements-site.txt", "pyproject.toml", "LICENSE", "src"]


def main() -> int:
    token = os.environ.get("HF_TOKEN")
    if not token:
        print("HF_TOKEN isn't set: nothing to deploy.")
        return 0
    api = HfApi(token=token)
    user = api.whoami()["name"]
    space, data = f"{user}/djnext", f"{user}/djnext-data"
    api.create_repo(space, repo_type="space", space_sdk="docker", private=False, exist_ok=True)
    api.create_repo(data, repo_type="dataset", private=True, exist_ok=True)
    api.add_space_secret(space, "HF_TOKEN", token)
    api.add_space_variable(space, "DJNEXT_DATASET", data)

    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp)
        for name in FILES:
            src = ROOT / name
            if src.is_dir():
                shutil.copytree(src, out / name, ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.egg-info"))
            else:
                shutil.copy2(src, out / name)
        shutil.copy2(ROOT / "packaging" / "hf" / "README.md", out / "README.md")
        api.upload_folder(folder_path=str(out), repo_id=space, repo_type="space",
                          commit_message=os.environ.get("GITHUB_SHA", "update")[:12] or "update",
                          delete_patterns=["src/**"])
    print(f"Uploaded: https://huggingface.co/spaces/{space}  (site: https://{user.lower()}-djnext.hf.space)")
    return wait_for(api, space, token)


def wait_for(api: HfApi, space: str, token: str, timeout_s: int = 40 * 60) -> int:
    """Wait for the Space to build and start; print the end of the log if it fails (so the GitHub run shows it)."""
    import time
    import urllib.request

    start, stage = time.time(), ""
    time.sleep(20)
    while time.time() - start < timeout_s:
        stage = api.get_space_runtime(space).stage
        print(f"  {int(time.time() - start):4d}s  {stage}", flush=True)
        if stage == "RUNNING":
            print("The website is live.")
            return 0
        if stage in ("BUILD_ERROR", "RUNTIME_ERROR", "CONFIG_ERROR", "NO_APP_FILE"):
            kind = "build" if stage == "BUILD_ERROR" else "run"
            req = urllib.request.Request(f"https://huggingface.co/api/spaces/{space}/logs/{kind}",
                                         headers={"Authorization": f"Bearer {token}"})
            lines = []
            try:  # the log is a stream that may stay open: read for at most 20 seconds
                with urllib.request.urlopen(req, timeout=10) as r:
                    t0 = time.time()
                    while time.time() - t0 < 20:
                        line = r.readline()
                        if not line:
                            break
                        lines.append(line.decode("utf-8", "replace").rstrip())
            except Exception as e:
                lines.append(f"(log stream ended: {type(e).__name__})")
            print("\n".join(lines[-100:]))
            return 1
        time.sleep(30)
    print(f"Still {stage} after {timeout_s // 60} minutes.")
    return 1


if __name__ == "__main__":
    sys.exit(main())
