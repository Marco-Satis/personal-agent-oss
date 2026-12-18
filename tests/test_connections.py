"""Registry of connection kinds (M1/B1): naming rules, permission gate, a broken view never breaks the page."""

import logging
from types import SimpleNamespace

import pytest

from personal_agent import connections
from personal_agent.connections import Connection


@pytest.fixture
def registry(monkeypatch):
    """An empty registry for the test: the real one (mail) is untouched and comes back afterwards."""
    fresh: dict = {}
    monkeypatch.setattr(connections, "_REGISTRY", fresh)
    return fresh


def allow(*permissions):
    return lambda permission: permission in permissions


def block(kind="calendar", permission="calendar.read", result=None):
    return Connection(kind, permission, lambda config, web: result if result is not None else {"configured": True})


# --- registering ---------------------------------------------------------------------------


def test_the_real_registry_holds_mail_behind_the_mail_read_permission():
    assert "mail" in connections.kinds()
    assert connections._REGISTRY["mail"].permission == "mail.read"


def test_register_adds_a_kind_and_returns_it(registry):
    conn = block()
    assert connections.register(conn) is conn
    assert connections.kinds() == ("calendar",)


@pytest.mark.parametrize("kind", ["a", "mail2", "own_kind", "a" * 24, "x0_9"])
def test_register_accepts_valid_names(registry, kind):
    connections.register(Connection(kind, "p", lambda config, web: {}))
    assert kind in connections.kinds()


@pytest.mark.parametrize("kind", ["", "Mail", "1mail", "_mail", "a" * 25, "has-dash", "has space", "ä", "a/b", "a.b",
                                  "mail\n"])
def test_register_rejects_bad_names(registry, kind):
    with pytest.raises(ValueError):
        connections.register(Connection(kind, "p", lambda config, web: {}))
    assert connections.kinds() == ()


def test_register_rejects_a_second_entry_for_the_same_kind_and_keeps_the_first(registry):
    first = block(result={"configured": True, "which": "first"})
    connections.register(first)
    with pytest.raises(ValueError):
        connections.register(block(result={"configured": True, "which": "second"}))
    assert connections.view("calendar", None, None, allow("calendar.read")) == {"configured": True, "which": "first"}


def test_kinds_keep_the_order_of_registration(registry):
    for kind in ("zeta", "alpha", "mid"):
        connections.register(Connection(kind, "p", lambda config, web: {}))
    assert connections.kinds() == ("zeta", "alpha", "mid")


# --- view ----------------------------------------------------------------------------------


def test_view_of_an_unknown_kind_is_none_and_asks_nobody(registry):
    asked = []
    assert connections.view("nope", None, None, lambda p: asked.append(p) or True) is None
    assert asked == []


def test_view_needs_the_permission_of_the_kind(registry):
    called = []
    connections.register(Connection("calendar", "calendar.read", lambda config, web: called.append(1) or {"x": 1}))
    assert connections.view("calendar", None, None, allow("mail.read")) is None
    assert called == []  # a role that may not see it never runs the view
    assert connections.view("calendar", None, None, allow("calendar.read")) == {"x": 1}
    assert called == [1]


def test_view_hands_config_and_web_of_the_instance_to_the_function(registry):
    seen = []
    connections.register(Connection("calendar", "p", lambda config, web: seen.append((config, web)) or {}))
    config, web = object(), object()
    connections.view("calendar", config, web, allow("p"))
    assert seen == [(config, web)]


def test_a_view_that_raises_gives_the_not_available_block_and_logs_only_the_type(registry, caplog):
    def broken(config, web):
        raise RuntimeError("password=hunter2 at /etc/secret/mail.json")

    connections.register(Connection("calendar", "p", broken))
    with caplog.at_level(logging.WARNING, logger=connections.log.name):
        block_ = connections.view("calendar", None, None, allow("p"))
    assert block_ == {"configured": True, "available": False}
    assert "RuntimeError" in caplog.text
    assert "hunter2" not in caplog.text and "/etc/secret" not in caplog.text


# --- collect -------------------------------------------------------------------------------


def test_collect_returns_only_the_blocks_the_role_may_see(registry):
    connections.register(Connection("mail", "mail.read", lambda config, web: {"kind": "m"}))
    connections.register(Connection("calendar", "calendar.read", lambda config, web: {"kind": "c"}))
    assert connections.collect(None, None, allow("mail.read")) == {"mail": {"kind": "m"}}
    assert connections.collect(None, None, allow("mail.read", "calendar.read")) == {
        "mail": {"kind": "m"}, "calendar": {"kind": "c"}}
    assert connections.collect(None, None, allow()) == {}


def test_collect_on_an_empty_registry_is_empty(registry):
    assert connections.collect(None, None, allow("anything")) == {}


def test_one_broken_kind_does_not_hide_the_others(registry):
    def broken(config, web):
        raise ValueError("boom")

    connections.register(Connection("bad", "p", broken))
    connections.register(Connection("good", "p", lambda config, web: {"configured": True, "available": True}))
    assert connections.collect(None, None, allow("p")) == {
        "bad": {"configured": True, "available": False}, "good": {"configured": True, "available": True}}


# --- the mail kind -------------------------------------------------------------------------


class FakeWeb:
    def __init__(self, service):
        self.service = service
        self.asked = []

    def mail_service(self, config):
        self.asked.append(config)
        return self.service


def test_mail_view_without_the_mail_module_does_not_even_ask_for_the_service():
    web = FakeWeb(service=SimpleNamespace(connection_view=lambda: {"configured": True}))
    config = SimpleNamespace(modules={"focus"})
    assert connections._mail_view(config, web) == {"configured": False, "available": False, "poll": False,
                                                   "accounts": []}
    assert web.asked == []


def test_mail_view_without_a_service_says_not_configured():
    config = SimpleNamespace(modules={"mail"})
    web = FakeWeb(service=None)
    assert connections._mail_view(config, web) == {"configured": False, "available": False, "poll": False,
                                                   "accounts": []}
    assert web.asked == [config]


def test_mail_view_returns_what_the_service_reports():
    state = {"configured": True, "available": True, "poll": True, "accounts": [{"name": "work"}]}
    config = SimpleNamespace(modules={"mail"})
    assert connections._mail_view(config, FakeWeb(SimpleNamespace(connection_view=lambda: state))) is state


def test_mail_view_survives_a_service_that_raises_and_names_no_detail(caplog):
    def boom():
        raise OSError("/var/lib/mail/secret.json unreadable")

    config = SimpleNamespace(modules={"mail"})
    with caplog.at_level(logging.WARNING, logger=connections.log.name):
        block_ = connections._mail_view(config, FakeWeb(SimpleNamespace(connection_view=boom)))
    assert block_ == {"configured": True, "available": False, "poll": False, "accounts": []}
    assert "OSError" in caplog.text and "secret.json" not in caplog.text
