"""Keep the website's data folder in a Hugging Face dataset, so a restart (the free plan wipes the disk) loses
nothing. Only the JSON files in data/site: public likes lists and what each track sounds like. Never audio.

Switched on by two settings of the Space: HF_TOKEN (a write token, kept secret) and DJNEXT_DATASET
(e.g. "your-name/djnext-data", a private dataset).
"""
from __future__ import annotations

import logging
import os
import threading
import time

from .store import DATA

log = logging.getLogger("djnext.site")
EVERY_S = 600  # at most one upload per 10 minutes
_last = {"t": 0.0}
_lock = threading.Lock()


def enabled() -> bool:
    return bool(os.environ.get("HF_TOKEN") and os.environ.get("DJNEXT_DATASET"))


def pull() -> bool:
    """At start-up: fetch the saved data (if any) into data/site."""
    if not enabled():
        return False
    from huggingface_hub import snapshot_download

    try:
        snapshot_download(repo_id=os.environ["DJNEXT_DATASET"], repo_type="dataset", local_dir=str(DATA),
                          allow_patterns=["*.json"], token=os.environ["HF_TOKEN"])
        return True
    except Exception as e:  # first run: the dataset is still empty
        log.warning("couldn't fetch saved data: %r", e)
        return False


def push(force: bool = False) -> bool:
    if not enabled():
        return False
    with _lock:
        if not force and time.time() - _last["t"] < EVERY_S:
            return False
        _last["t"] = time.time()
    from huggingface_hub import HfApi

    try:
        HfApi(token=os.environ["HF_TOKEN"]).upload_folder(
            folder_path=str(DATA), repo_id=os.environ["DJNEXT_DATASET"], repo_type="dataset",
            allow_patterns=["*.json"], commit_message="djnext data")
        return True
    except Exception as e:
        log.warning("couldn't save data: %r", e)
        return False
