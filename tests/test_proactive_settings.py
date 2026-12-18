"""P1d: the three switches of the proactive agent are editable in the app (fresh factor), checked strictly, off by default."""

from pathlib import Path

import pytest

from personal_agent import proactive, proactive_tick
from personal_agent.settings import EDITABLE, GROUPS, SettingsError, merged_environ, save_settings

KEYS = ("PA_PROACTIVE", "PA_PROACTIVE_DAILY_LIMIT", "PA_PROACTIVE_QUIET")


@pytest.fixture
def environ(tmp_path):
    return {"HOME": str(tmp_path), "PA_STATE_DIR": str(tmp_path / "state")}


def state(environ):
    return Path(environ["PA_STATE_DIR"])


def test_the_switches_are_one_group_that_needs_a_fresh_factor():
    assert {EDITABLE[key] for key in KEYS} == {("proactive", True)}
    assert any(name == "proactive" and keys == KEYS and confirm for name, keys, confirm in GROUPS)


def test_saved_values_reach_the_proactive_loader_and_the_clock(environ):
    assert proactive_tick.active_mode(merged_environ(state(environ), environ)) is None  # nothing saved: idle
    save_settings(state(environ), {"PA_PROACTIVE": "dry", "PA_PROACTIVE_DAILY_LIMIT": "3",
                                   "PA_PROACTIVE_QUIET": "22-6"}, 0, environ)
    config = proactive.load_config(state(environ), environ)
    assert (config.mode, config.daily_limit, config.quiet) == ("dry", 3, (22, 6))
    assert proactive_tick.active_mode(merged_environ(state(environ), environ)) == "dry"


def test_the_operator_value_wins_over_the_saved_one(environ):
    save_settings(state(environ), {"PA_PROACTIVE": "on"}, 0, environ)
    operator = {**environ, "PA_PROACTIVE": "off"}
    assert proactive_tick.active_mode(merged_environ(state(environ), operator)) is None
    with pytest.raises(SettingsError):  # a key the operator set cannot be changed from the app
        save_settings(state(environ), {"PA_PROACTIVE": "dry"}, 1, operator)


@pytest.mark.parametrize("key,value", [
    ("PA_PROACTIVE", "maybe"), ("PA_PROACTIVE", "1"), ("PA_PROACTIVE", "ON please"),
    ("PA_PROACTIVE_DAILY_LIMIT", "51"), ("PA_PROACTIVE_DAILY_LIMIT", "-1"), ("PA_PROACTIVE_DAILY_LIMIT", "3.5"),
    ("PA_PROACTIVE_DAILY_LIMIT", "x"),
    ("PA_PROACTIVE_QUIET", "7-7"), ("PA_PROACTIVE_QUIET", "25-1"), ("PA_PROACTIVE_QUIET", "23"),
    ("PA_PROACTIVE_QUIET", "23 - 7"), ("PA_PROACTIVE_QUIET", "nachts"),
])
def test_a_bad_value_is_refused_instead_of_silently_replaced(environ, key, value):
    with pytest.raises(SettingsError):
        save_settings(state(environ), {key: value}, 0, environ)
    assert proactive.load_config(state(environ), environ).mode == proactive.DEFAULT_MODE  # nothing was saved


@pytest.mark.parametrize("key,value", [
    ("PA_PROACTIVE", "off"), ("PA_PROACTIVE", "DRY"), ("PA_PROACTIVE_DAILY_LIMIT", "0"),
    ("PA_PROACTIVE_DAILY_LIMIT", "50"), ("PA_PROACTIVE_QUIET", "off"), ("PA_PROACTIVE_QUIET", "0-23"),
])
def test_valid_values_are_saved(environ, key, value):
    assert save_settings(state(environ), {key: value}, 0, environ) == 1


def test_removing_a_saved_switch_returns_to_idle(environ):
    save_settings(state(environ), {"PA_PROACTIVE": "on"}, 0, environ)
    save_settings(state(environ), {"PA_PROACTIVE": None}, 1, environ)
    assert proactive_tick.active_mode(merged_environ(state(environ), environ)) is None
