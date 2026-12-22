"""L1-2: settings layers - defaults < state_dir/web/settings.json < environment (design gate G2)."""

import json
import logging
import os
import stat
import threading

import pytest

from personal_agent.config import Config, ConfigError
from personal_agent.settings import (
    APPLIES_NOW_KEYS, EDITABLE, LAST_GOOD_FILE, RESTART_KEYS, SETTINGS_FILE, RevisionConflict, SettingsError, load_config,
    merged_environ, operator_keys, read_settings, save_settings, settings_dir,
)
from personal_agent.statefiles import aside_files


@pytest.fixture
def environ(tmp_path):
    return {"HOME": str(tmp_path), "PA_STATE_DIR": str(tmp_path / "state")}


def state(environ):
    from pathlib import Path

    return Path(environ["PA_STATE_DIR"])


def put(environ, values):
    """Saved values as they lie on disk after the environment changed under them."""
    directory = settings_dir(state(environ))
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / SETTINGS_FILE
    path.write_text(json.dumps({"version": 1, "revision": 1, "values": values}))
    os.chmod(path, 0o600)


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
    assert read_settings(state(environ)) == (3, {"PA_LANGUAGE": "de"})  # 2 was the lost file


def test_after_a_damaged_file_no_revision_is_given_out_twice(environ, caplog):
    save_settings(state(environ), {"PA_LANGUAGE": "de"}, 0, environ)
    save_settings(state(environ), {"PA_MAIL_DAYS": "14"}, 1, environ)
    directory = settings_dir(state(environ))
    (directory / SETTINGS_FILE).write_text("{not json")
    with caplog.at_level(logging.WARNING):
        revision, values = read_settings(state(environ))
    assert values == {"PA_LANGUAGE": "de"} and "last good copy" in caplog.text
    with pytest.raises(RevisionConflict):  # a page loaded before the damage
        save_settings(state(environ), {"PA_LANGUAGE": "en"}, 2, environ)
    saved = save_settings(state(environ), {"PA_MAIL_DAYS": "3"}, revision, environ)
    assert saved == 4
    [(_, aside)] = aside_files(directory, SETTINGS_FILE)
    assert aside.read_text() == "{not json"  # kept for a look
    (directory / SETTINGS_FILE).write_text("{again")
    assert read_settings(state(environ))[0] > saved


def test_a_damaged_file_without_a_copy_is_not_a_fresh_install(environ):
    assert read_settings(state(environ)) == (0, {})
    save_settings(state(environ), {"PA_LANGUAGE": "de"}, 0, environ)
    (settings_dir(state(environ)) / SETTINGS_FILE).write_text("{not json")
    assert read_settings(state(environ)) == (2, {})


@pytest.mark.parametrize("content", [
    {"version": 1, "revision": "7", "values": {"PA_LANGUAGE": "de"}},
    {"version": 1, "revision": True, "values": {"PA_LANGUAGE": "de"}},
    {"version": 1, "revision": 7, "values": ["PA_LANGUAGE", "de"]},
    {"version": 1, "values": {"PA_LANGUAGE": "de"}},
])
def test_good_json_with_a_broken_field_is_kept_aside_by_the_next_save(environ, content):
    put(environ, {})
    directory = settings_dir(state(environ))
    (directory / SETTINGS_FILE).write_text(json.dumps(content))
    revision, values = read_settings(state(environ))
    assert (revision, values) == (2, {}) and not aside_files(directory, SETTINGS_FILE)  # reading moves nothing
    assert save_settings(state(environ), {"PA_MAIL_DAYS": "14"}, revision, environ) == 3
    assert read_settings(state(environ)) == (3, {"PA_MAIL_DAYS": "14"})
    [(_, aside)] = aside_files(directory, SETTINGS_FILE)
    assert json.loads(aside.read_text()) == content


@pytest.mark.parametrize("content", ["{not json", '{"version": 9, "revision": 1, "values": {}}',
                                     '{"version": 1, "revision": "1", "values": {}}'])
def test_a_start_names_an_unusable_settings_file(environ, content):
    assert load_config(environ).settings_dropped == ()  # a fresh install
    save_settings(state(environ), {"PA_LANGUAGE": "de"}, 0, environ)
    assert load_config(environ).settings_dropped == ()
    path = settings_dir(state(environ)) / SETTINGS_FILE
    path.write_text(content)
    config = load_config(environ)  # no copy yet: the environment alone
    assert config.settings_dropped == (SETTINGS_FILE,) and config.language == "en"
    save_settings(state(environ), {"PA_LANGUAGE": "de"}, read_settings(state(environ))[0], environ)
    save_settings(state(environ), {"PA_MAIL_DAYS": "14"}, read_settings(state(environ))[0], environ)
    assert load_config(environ).settings_dropped == ()  # the next save mended it
    path.write_text(content)
    config = load_config(environ)  # the last good copy stands in, and the loss is still named
    assert config.settings_dropped == (SETTINGS_FILE,) and (config.language, config.mail_days) == ("de", 7)


def test_an_unusable_file_and_a_copy_that_no_longer_passes_are_both_named(environ):
    put(environ, {"PA_MAIL_DAYS": "999"})
    directory = settings_dir(state(environ))
    os.replace(directory / SETTINGS_FILE, directory / LAST_GOOD_FILE)
    (directory / SETTINGS_FILE).write_text("{not json")
    assert load_config(environ).settings_dropped == (SETTINGS_FILE, "PA_MAIL_DAYS")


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
    assert config.settings_dropped == ("PA_MAIL_DAYS", "PA_LANGUAGE")  # the reason first


def test_ignored_settings_never_put_their_text_into_the_log(environ, caplog):
    put(environ, {"PA_MODULES": "brief,typed-by-hand"})
    with caplog.at_level(logging.WARNING):
        config = load_config(environ)
    assert config.settings_dropped == ("PA_MODULES",)
    assert "PA_MODULES" in caplog.text and "typed-by-hand" not in caplog.text


def test_saved_settings_may_complete_an_environment_that_fails_alone(environ):
    """A day cap above the default month cap is only valid together with the saved month cap."""
    operator = {**environ, "PA_SPEND_CAP_DAY_USD": "50"}
    with pytest.raises(ConfigError):
        load_config(operator)
    put(environ, {"PA_SPEND_CAP_MONTH_USD": "100"})
    config = load_config(operator)
    assert (config.spend_cap_month_usd, config.spend_cap_day_usd, config.settings_dropped) == (100.0, 50.0, ())


def test_a_saved_brief_time_without_a_channel_does_not_keep_serve_from_starting(environ, caplog):
    token = {**environ, "PA_TELEGRAM_TOKEN": "123456789:" + "A" * 35, "PA_APPROVAL_PIN": "123456"}
    save_settings(state(environ), {"PA_BRIEF_TIME": "07:30", "PA_LANGUAGE": "de"}, 0, token)
    assert load_config(token).brief_time == (7, 30) and load_config(token).settings_dropped == ()
    with caplog.at_level(logging.WARNING):
        config = load_config(environ)  # the operator removed the token
    config.validate_for_serve()
    assert config.brief_time is None and config.settings_dropped == ("PA_BRIEF_TIME",)
    assert config.language == "de"  # everything else that was saved still applies
    assert "PA_BRIEF_TIME" in caplog.text


def test_only_an_orphaned_saved_brief_time_is_left_out(environ):
    put(environ, {"PA_BRIEF_TIME": "07:30"})
    for operator in ({"PA_BRIEF_TIME": "08:00"}, {"PA_API_TOKEN": "too-short"}):  # not the saved value's fault alone
        config = load_config({**environ, **operator})
        assert config.settings_dropped == ()
        with pytest.raises(ConfigError):
            config.validate_for_serve()


def test_restart_keys_and_confirm_groups():
    assert RESTART_KEYS == {"PA_MODULES"}
    assert EDITABLE["PA_MODULES"] == ("modules", True) and EDITABLE["PA_SPEND_CAP_DAY_USD"] == ("costs", True)
    assert APPLIES_NOW_KEYS <= set(EDITABLE) and not APPLIES_NOW_KEYS & RESTART_KEYS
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
