"""L1-2: settings layers - defaults < state_dir/web/settings.json < environment (design gate G2)."""

import json
import logging
import os
import stat
import threading

import pytest

from personal_agent.config import Config, ConfigError
from personal_agent.settings import (
    EDITABLE, LAST_GOOD_FILE, SETTINGS_FILE, ConfigHolder, RevisionConflict, SettingsError, load_config,
    merged_environ, needs_restart, operator_keys, read_settings, save_settings, settings_dir,
)


@pytest.fixture
def environ(tmp_path):
    return {"HOME": str(tmp_path), "PA_STATE_DIR": str(tmp_path / "state")}


def state(environ):
    from pathlib import Path

    return Path(environ["PA_STATE_DIR"])


def test_from_env_reads_the_given_source_and_restores_os_environ(environ, monkeypatch):
    monkeypatch.setenv("PA_LANGUAGE", "de")
    assert Config.from_env({**environ, "PA_LANGUAGE": "en"}).language == "en"
    assert Config.from_env().language == "de"  # the next plain call reads os.environ again
    with pytest.raises(ConfigError):
        Config.from_env({**environ, "PA_MAIL_DAYS": "999"})
    assert Config.from_env().language == "de"  # also after a failed call


def test_environment_wins_over_saved_settings_over_defaults(environ):
    save_settings(state(environ), {"PA_LANGUAGE": "de", "PA_MAIL_DAYS": "14"}, 0, environ)
    assert load_config(environ).language == "de" and load_config(environ).mail_days == 14
    operator = {**environ, "PA_MAIL_DAYS": "3"}
    config = load_config(operator)
    assert config.mail_days == 3 and config.language == "de"
    assert operator_keys(operator) == {"PA_MAIL_DAYS"}
    assert merged_environ(state(environ), operator)["PA_MAIL_DAYS"] == "3"
    assert load_config(environ).brief_time is None  # untouched keys keep their defaults


def test_an_empty_variable_neither_locks_nor_hides_a_saved_setting(environ):
    """Tiefen-Audit T-21: PA_MAIL_DAYS= (set, empty) used to win over the saved 14 and its check."""
    empty = {**environ, "PA_MAIL_DAYS": ""}
    assert operator_keys(empty) == frozenset()
    save_settings(state(environ), {"PA_MAIL_DAYS": "14"}, 0, empty)
    assert load_config(empty).mail_days == 14 and merged_environ(state(environ), empty)["PA_MAIL_DAYS"] == "14"
    with pytest.raises(SettingsError):
        save_settings(state(environ), {"PA_MAIL_DAYS": "999"}, 1, empty)  # the input is checked, not the empty value


def test_revisions_detect_a_save_in_between(environ):
    first = save_settings(state(environ), {"PA_LANGUAGE": "de"}, 0, environ)
    assert first == 1
    with pytest.raises(RevisionConflict):
        save_settings(state(environ), {"PA_LANGUAGE": "en"}, 0, environ)
    assert save_settings(state(environ), {"PA_LANGUAGE": "en"}, first, environ) == 2
    assert read_settings(state(environ)) == (2, {"PA_LANGUAGE": "en"})


def test_a_state_that_does_not_pass_is_never_written(environ):
    save_settings(state(environ), {"PA_MAIL_DAYS": "14"}, 0, environ)
    with pytest.raises(SettingsError, match="PA_MAIL_DAYS"):
        save_settings(state(environ), {"PA_MAIL_DAYS": "999"}, 1, environ)
    # passes from_env, but serve would refuse to start: a brief needs a channel
    with pytest.raises(SettingsError, match="PA_BRIEF_TIME"):
        save_settings(state(environ), {"PA_BRIEF_TIME": "07:30"}, 1, environ)
    assert read_settings(state(environ)) == (1, {"PA_MAIL_DAYS": "14"})


@pytest.mark.parametrize("changes,message", [
    ({"PA_CLAUDE_BIN": "/tmp/evil"}, "cannot be changed"),
    ({"PA_STATE_DIR": "/tmp"}, "cannot be changed"),
    ({"PA_LANGUAGE": "de\nPA_CLAUDE_BIN=x"}, "invalid value"),
    ({"PA_LANGUAGE": "x" * 201}, "invalid value"),
    ({"PA_LANGUAGE": 3}, "invalid value"),
])
def test_only_the_fixed_list_and_clean_values(environ, changes, message):
    with pytest.raises(SettingsError, match=message):
        save_settings(state(environ), changes, 0, environ)
    assert not (settings_dir(state(environ)) / SETTINGS_FILE).exists()


def test_a_key_the_operator_set_is_locked(environ):
    with pytest.raises(SettingsError, match="set by the operator"):
        save_settings(state(environ), {"PA_LANGUAGE": "de"}, 0, {**environ, "PA_LANGUAGE": "en"})


def test_none_removes_a_key(environ):
    save_settings(state(environ), {"PA_LANGUAGE": "de", "PA_MAIL_DAYS": "14"}, 0, environ)
    save_settings(state(environ), {"PA_LANGUAGE": None}, 1, environ)
    assert read_settings(state(environ)) == (2, {"PA_MAIL_DAYS": "14"})


def test_files_are_private_and_a_damaged_file_falls_back_to_the_last_good_one(environ):
    save_settings(state(environ), {"PA_LANGUAGE": "de"}, 0, environ)
    save_settings(state(environ), {"PA_LANGUAGE": "en"}, 1, environ)
    directory = settings_dir(state(environ))
    assert stat.S_IMODE(os.stat(directory).st_mode) == 0o700
    for name in (SETTINGS_FILE, LAST_GOOD_FILE):
        assert stat.S_IMODE(os.stat(directory / name).st_mode) == 0o600
    (directory / SETTINGS_FILE).write_text("{not json")
    assert read_settings(state(environ)) == (1, {"PA_LANGUAGE": "de"})


def test_the_file_cannot_widen_the_fixed_list(environ):
    directory = settings_dir(state(environ))
    directory.mkdir(parents=True)
    path = directory / SETTINGS_FILE
    path.write_text(json.dumps({"version": 1, "revision": 4, "values": {
        "PA_CLAUDE_BIN": "/tmp/evil", "PA_LANGUAGE": "de", "PA_MAIL_DAYS": "1\n2"}}))
    os.chmod(path, 0o600)
    assert read_settings(state(environ)) == (4, {"PA_LANGUAGE": "de"})
    assert load_config(environ).claude_bin == "claude"


def test_saved_settings_that_no_longer_pass_are_ignored_at_start(environ, caplog):
    directory = settings_dir(state(environ))
    directory.mkdir(parents=True)
    path = directory / SETTINGS_FILE
    path.write_text(json.dumps({"version": 1, "revision": 1, "values": {"PA_MAIL_DAYS": "999", "PA_LANGUAGE": "de"}}))
    os.chmod(path, 0o600)
    with caplog.at_level(logging.WARNING):
        config = load_config(environ)
    assert config.mail_days == 7 and config.language == "en"  # the agent still starts, on the environment alone
    assert "saved settings ignored" in caplog.text and "999" not in caplog.text


def test_config_holder_follows_a_saved_change_and_keeps_a_good_state(environ):
    holder = ConfigHolder(load_config(environ), environ)
    save_settings(state(environ), {"PA_LANGUAGE": "de"}, 0, environ)
    assert holder.get().language == "en" and holder.reload() and holder.get().language == "de"
    path = settings_dir(state(environ)) / SETTINGS_FILE
    path.write_text(json.dumps({"version": 1, "revision": 2, "values": {"PA_MAIL_DAYS": "999"}}))
    os.chmod(path, 0o600)
    assert not holder.reload() and holder.get().language == "de"


def test_restart_keys_and_confirm_groups():
    assert needs_restart({"PA_MODULES"}) and not needs_restart({"PA_LANGUAGE", "PA_BRIEF_TIME"})
    assert EDITABLE["PA_MODULES"] == ("modules", True) and EDITABLE["PA_SPEND_CAP_DAY_USD"] == ("costs", True)
    assert EDITABLE["PA_LANGUAGE"] == ("language", False)
    assert EDITABLE["PA_QUIET_HOURS"] == ("alarms", True)  # silences calls: needs a fresh factor (review N8)
    assert not {"PA_CLAUDE_BIN", "PA_STATE_DIR", "PA_ACCESS_MODE", "PA_TELEGRAM_TOKEN", "PA_WEB_ORIGIN"} & set(EDITABLE)


def test_two_saves_on_the_same_revision_cannot_both_win(environ):
    results = []
    barrier = threading.Barrier(2)

    def save(value):
        barrier.wait()
        try:
            results.append(save_settings(state(environ), {"PA_LANGUAGE": value}, 0, environ))
        except RevisionConflict:
            results.append("conflict")

    threads = [threading.Thread(target=save, args=(v,)) for v in ("de", "en")]
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)
    assert sorted(map(str, results)) == ["1", "conflict"]


def test_errors_name_the_key_but_never_echo_the_value(environ):
    with pytest.raises(SettingsError) as err:
        save_settings(state(environ), {"PA_MODULES": "mail,evil-module-xyz"}, 0, environ)
    assert "PA_MODULES" in str(err.value) and "evil-module-xyz" not in str(err.value)
