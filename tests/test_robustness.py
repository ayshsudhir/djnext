"""Closing, crashing and reopening djnext must never leave it erroring on the next start."""
from djnext.storage import read_json, write_json


def test_damaged_file_is_set_aside_not_fatal(tmp_path):
    p = tmp_path / "settings.json"
    p.write_text('{"skill": "beginn')  # half-written: the app was closed mid-save
    assert read_json(p, {}) == {}
    assert not p.exists() and list(tmp_path.glob("settings.json.damaged-*"))  # kept for inspection
    write_json(p, {"skill": "advanced"})
    assert read_json(p) == {"skill": "advanced"} and not list(tmp_path.glob(".settings.json.*.tmp"))
