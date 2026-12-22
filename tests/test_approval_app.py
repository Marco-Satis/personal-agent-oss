"""L1-5: approvals decided in the signed-in app, with roles and the four-eyes rule (M4, MB334)."""

import pytest

from personal_agent.remote import ApprovalInbox

PUBLIC = "https://agent.tailnet.example"
APIN = "731946"


class FakeNotifier:
    def __init__(self):
        self.posts = []

    def post(self, text):
        self.posts.append(text)
        return True


class Clock:
    def __init__(self):
        self.now = 1_795_500_000.0

    def __call__(self):
        return self.now


@pytest.fixture
def inbox():
    return ApprovalInbox(FakeNotifier(), PUBLIC, pin=APIN, clock=Clock())


def entry(inbox, level=2, initiator=None):
    e = inbox.register("Write", level, "file notes/a.md", 300)
    e.initiator = initiator
    return e


def test_pending_lists_open_requests_in_order(inbox):
    a, b = entry(inbox), entry(inbox, 3)
    assert [e.id for e in inbox.pending()] == [a.id, b.id]
    inbox.decide(a.id, "deny", person="marco", role="owner", owners=1)
    assert [e.id for e in inbox.pending()] == [b.id]


def test_level_2_by_any_approver_and_the_decider_is_kept(inbox):
    e = entry(inbox)
    assert inbox.decide(e.id, "allow", person="marco", role="owner", owners=1) == "ok"
    assert e.state == "allowed" and e.decided_by == "marco"
    assert inbox.decide(e.id, "allow", person="marco", role="owner", owners=1) == "invalid"  # once only


def test_employees_approve_level_2_only_for_their_own_requests_and_devices_never(inbox):
    other, own = entry(inbox, initiator="anna"), entry(inbox, initiator="emil")
    assert inbox.decide(other.id, "allow", person="emil", role="employee", owners=2) == "forbidden"
    assert inbox.decide(other.id, "deny", person="emil", role="employee", owners=2) == "forbidden"
    assert inbox.decide(own.id, "allow", person="emil", role="employee", owners=2) == "ok"
    third = entry(inbox)
    assert inbox.decide(third.id, "deny", person="tablet", role="device", owners=2) == "forbidden"
    assert inbox.decide(third.id, "allow", person="x", role="admin", owners=2) == "forbidden"
    assert third.state == "pending"


def test_level_3_needs_an_owner_and_a_fresh_second_factor(inbox):
    e = entry(inbox, 3)
    assert inbox.decide(e.id, "allow", person="lea", role="office", owners=1) == "forbidden"
    assert inbox.decide(e.id, "allow", person="marco", role="owner", owners=1) == "need_confirm"
    assert e.state == "pending"
    assert inbox.decide(e.id, "allow", person="marco", role="owner", owners=1, confirmed=True) == "ok"
    assert e.decided_by == "marco"


def test_a_single_owner_approves_their_own_level_3_request(inbox):
    """MB334 (a): with one owner, that owner approves their own request."""
    e = entry(inbox, 3, initiator="marco")
    assert inbox.decide(e.id, "allow", person="marco", role="owner", owners=1, confirmed=True) == "ok"


def test_with_two_owners_never_the_own_level_3_request(inbox):
    e = entry(inbox, 3, initiator="anna")
    assert inbox.decide(e.id, "allow", person="anna", role="owner", owners=2, confirmed=True) == "four_eyes"
    assert e.state == "pending"
    assert inbox.decide(e.id, "allow", person="ben", role="owner", owners=2, confirmed=True) == "ok"
    assert e.decided_by == "ben"


def test_a_request_the_assistant_started_counts_as_the_persons_own(inbox):
    """MB334 (b): the assistant acting for anna cannot be used to slip past the rule."""
    e = entry(inbox, 3)  # initiator unknown: the assistant started it
    assert inbox.decide(e.id, "allow", person="anna", role="owner", owners=2, confirmed=True,
                        acting_for="anna") == "four_eyes"
    assert inbox.decide(e.id, "allow", person="ben", role="owner", owners=2, confirmed=True,
                        acting_for=None) == "four_eyes"  # unknown with two owners: refused, never guessed
    assert inbox.decide(e.id, "allow", person="ben", role="owner", owners=2, confirmed=True,
                        acting_for="anna") == "ok"


def test_anyone_who_may_approve_can_always_deny_level_3(inbox):
    e = entry(inbox, 3, initiator="anna")
    assert inbox.decide(e.id, "deny", person="anna", role="owner", owners=2) == "ok"
    assert e.state == "denied" and e.decided_by == "anna"


def test_bad_decisions_and_expired_entries(inbox):
    e = entry(inbox)
    assert inbox.decide(e.id, "maybe", person="marco", role="owner", owners=1) == "bad_request"
    assert inbox.decide("nope", "allow", person="marco", role="owner", owners=1) == "invalid"
    inbox.clock.now += 3600
    assert inbox.decide(e.id, "allow", person="marco", role="owner", owners=1) == "invalid"
    assert inbox.pending() == []


def test_level_3_stays_closed_after_the_pin_lockout(inbox):
    e = entry(inbox, 3)
    inbox.lockout.disabled = lambda: True  # level-3 remote approvals switched off after PIN lockouts
    assert inbox.decide(e.id, "allow", person="marco", role="owner", owners=1, confirmed=True) == "pin_disabled"
    assert e.state == "denied"
