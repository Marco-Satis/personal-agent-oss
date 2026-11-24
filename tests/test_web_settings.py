"""L1-6: settings over the app - fixed list, revisions, fresh factor for marked groups, audit (G2, B9 W3)."""

import pytest

from test_web_approvals import app, unconfirm  # noqa: F401 - fixture
from test_web_auth import call, fast_scrypt  # noqa: F401 - fixture

from personal_agent.audit import read_audit
from personal_agent.settings import EDITABLE, read_settings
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
