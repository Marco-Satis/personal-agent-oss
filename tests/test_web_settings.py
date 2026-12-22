"""L1-6: settings over the app - fixed list, revisions, fresh factor for marked groups, audit (G2, B9 W3)."""

import time

import pytest

from test_web_approvals import app, unconfirm  # noqa: F401 - fixture
from test_web_auth import call, fast_scrypt  # noqa: F401 - fixture

from personal_agent import watch
from personal_agent.audit import read_audit
from personal_agent.settings import (
    EDITABLE, SETTINGS_FILE, load_config, read_settings, settings_dir,
)
from personal_agent.web import auth


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for key in EDITABLE:
        monkeypatch.delenv(key, raising=False)


def test_read_change_and_audit_a_plain_setting(app):
    server, base, config, _, session = app
    code, _, body = call(base + "/api/settings", headers=session)
    assert code == 200 and body["revision"] == 0
    groups = {g["name"]: g for g in body["groups"]}
    assert groups["alarms"]["confirm"] and not groups["language"]["confirm"]
    code, _, saved = call(base + "/api/settings", "PUT", {"revision": 0, "changes": {"PA_LANGUAGE": "de"}}, session)
    assert code == 200 and saved["revision"] == 1 and saved["applies"] == "after restart"
    assert read_settings(config.state_dir) == (1, {"PA_LANGUAGE": "de"})
    line = [e for e in read_audit(config.state_dir) if e.get("area") == "settings"][0]
    assert line == {**line, "person": "marco", "op": "set", "target": "PA_LANGUAGE"} and "de" not in line.values()
    events = server.RequestHandlerClass.web.events.since(0)
    assert events[-1][1] == "settings.changed" and events[-1][2] == {"revision": 1, "keys": ["PA_LANGUAGE"]}
    value = [k for g in call(base + "/api/settings", headers=session)[2]["groups"] for k in g["keys"]
             if k["key"] == "PA_LANGUAGE"][0]
    assert value == {"key": "PA_LANGUAGE", "value": "de", "locked": False}


def test_the_answer_names_the_keys_that_apply_without_a_restart(app):
    _, base, _, _, session = app
    changes = {"PA_PROACTIVE_DAILY_LIMIT": "3", "PA_FILES_PURGE": "dry", "PA_LANGUAGE": "de", "PA_MODULES": "brief,focus"}
    code, _, saved = call(base + "/api/settings", "PUT", {"revision": 0, "changes": changes}, session)
    assert code == 200 and saved == {"revision": 1, "applies": "after restart", "restart_keys": ["PA_MODULES"],
                                     "applies_now": ["PA_FILES_PURGE", "PA_PROACTIVE_DAILY_LIMIT"]}
    saved = call(base + "/api/settings", "PUT", {"revision": 1, "changes": {"PA_LANGUAGE": "en"}}, session)[2]
    assert saved["applies_now"] == [] and saved["restart_keys"] == []


def test_the_watcher_reports_a_damaged_settings_file(app):
    _, base, config, _, session = app
    assert call(base + "/api/settings", "PUT", {"revision": 0, "changes": {"PA_LANGUAGE": "de"}}, session)[0] == 200
    environ = {"PA_STATE_DIR": str(config.state_dir)}
    assert not watch._settings_findings(load_config(environ), watch.TEXTS["en"])
    (settings_dir(config.state_dir) / SETTINGS_FILE).write_text("{not json")
    [finding] = watch._settings_findings(load_config(environ), watch.TEXTS["en"])
    assert SETTINGS_FILE in repr(finding)
    shown = call(base + "/api/system", headers=session)[2]["health"]["settings"]
    assert shown["state"] == "ok"  # the running service started before the damage and uses its values
    assert watch.status(load_config(environ), now=time.time())["settings"]["state"] == "dropped"


def test_an_old_revision_conflicts(app):
    _, base, _, _, session = app
    call(base + "/api/settings", "PUT", {"revision": 0, "changes": {"PA_LANGUAGE": "de"}}, session)
    code, _, _ = call(base + "/api/settings", "PUT", {"revision": 0, "changes": {"PA_LANGUAGE": "en"}}, session)
    assert code == 409


def test_cost_caps_and_quiet_hours_need_a_fresh_factor(app):
    server, base, _, _, session = app
    change = {"revision": 0, "changes": {"PA_SPEND_CAP_DAY_USD": "2"}}
    assert call(base + "/api/settings", "PUT", change, session)[0] == 200  # right after signing in: confirmed
    unconfirm(server, session)
    code, _, body = call(base + "/api/settings", "PUT", {"revision": 1, "changes": {"PA_QUIET_HOURS": "0-23"}}, session)
    assert code == 403 and body == {"error": "confirm required"}
    assert call(base + "/api/settings", "PUT", {"revision": 1, "changes": {"PA_LANGUAGE": "de"}}, session)[0] == 200


@pytest.mark.parametrize("payload", [
    {"revision": 0, "changes": {"PA_CLAUDE_BIN": "/tmp/x"}},
    {"revision": 0, "changes": {"PA_MAIL_DAYS": "999"}},
    {"revision": "0", "changes": {"PA_LANGUAGE": "de"}},
    {"revision": 0, "changes": {}},
])
def test_bad_changes_are_refused(app, payload):
    _, base, _, _, session = app
    assert call(base + "/api/settings", "PUT", payload, session)[0] == 400


def test_only_owners_see_and_change_settings(app):
    _, base, config, _, session = app
    auth.Accounts(config.state_dir).file.update(lambda data: data["users"]["marco"].update(role="office"))
    assert call(base + "/api/settings", headers=session)[0] == 403
    assert call(base + "/api/settings", "PUT", {"revision": 0, "changes": {"PA_LANGUAGE": "de"}}, session)[0] == 403


def test_saved_values_a_start_would_ignore_are_marked(app, monkeypatch):
    _, base, config, _, session = app
    assert call(base + "/api/settings", headers=session)[2]["ignored"] is False  # nothing saved
    caps = {"PA_SPEND_CAP_DAY_USD": "1", "PA_SPEND_CAP_MONTH_USD": "5"}
    assert call(base + "/api/settings", "PUT", {"revision": 0, "changes": caps}, session)[0] == 200
    assert call(base + "/api/settings", headers=session)[2]["ignored"] is False
    monkeypatch.setenv("PA_SPEND_CAP_MONTH_USD", "0.5")  # the operator's month cap is now below the saved day cap
    start = load_config({"PA_STATE_DIR": str(config.state_dir), "PA_SPEND_CAP_MONTH_USD": "0.5"})
    assert start.spend_cap_day_usd == 0.5  # not the saved 1: a start leaves the saved values out
    assert call(base + "/api/settings", headers=session)[2]["ignored"] is True
