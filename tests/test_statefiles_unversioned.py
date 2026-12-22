"""statefiles.read_private_json: a state file that is getting its first version number."""

import json

from personal_agent.statefiles import aside_files, read_private_json


def test_none_among_the_versions_accepts_a_file_without_a_version(tmp_path):
    path = tmp_path / "limits.json"
    path.write_text(json.dumps({"calls": [1]}))
    assert read_private_json(tmp_path, "limits.json", 4096, (None, 1), set_aside=True) == {"calls": [1]}
    path.write_text(json.dumps({"version": 1, "calls": []}))
    assert read_private_json(tmp_path, "limits.json", 4096, (None, 1), set_aside=True) == {"version": 1, "calls": []}
    assert aside_files(tmp_path) == []


def test_a_newer_or_broken_file_is_still_set_aside(tmp_path):
    path = tmp_path / "limits.json"
    for text, kind in ((json.dumps({"version": 2}), ".v2-"), ("{broken", ".corrupt-"), (json.dumps({"version": True}), ".corrupt-")):
        path.write_text(text)
        assert read_private_json(tmp_path, "limits.json", 4096, (None, 1), set_aside=True) is None
        assert not path.exists() and any(kind in p.name for _, p in aside_files(tmp_path))


def test_a_reader_of_one_version_still_refuses_a_file_without_one(tmp_path):
    (tmp_path / "limits.json").write_text(json.dumps({"calls": []}))
    assert read_private_json(tmp_path, "limits.json", 4096, 1) is None
    assert (tmp_path / "limits.json").exists()
