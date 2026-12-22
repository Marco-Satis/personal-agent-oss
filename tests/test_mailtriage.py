"""Mail triage without a model: categories, sorting actions, IBANs, urgency, the payee memory and health notes.

The behaviour is also exercised through the mail service (test_mail_service); these tests pin the pure
functions and the edge cases on their own, so a change in a rule shows up here first."""

import json
import os
import time
from datetime import date
from types import SimpleNamespace

import pytest

from personal_agent import mailtriage
from personal_agent.mailtriage import (CATEGORIES, IMPORTANT, LABELS, PAYEE_TEXTS, PayeeCheck, PayeeStore,
                                       category_counts, classify, due_date, find_ibans, health_notes, label,
                                       mask_iban, mask_ibans_in, payee_lines, sender_kept, sort_action,
                                       subject_kept, urgency)

IBAN_A = "DE89370400440532013000"  # textbook example IBAN, valid check digits
IBAN_B = "DE02120300000000202051"  # pragma: allowlist secret
TODAY = date(2026, 12, 18)
NOW = time.mktime((2026, 10, 28, 9, 0, 0, 0, 0, -1))


def make_iban(n: int) -> str:
    """A valid German IBAN for the number n (check digits computed, ISO 13616)."""
    bban = f"37040044{n:010d}"
    check = 98 - int(bban + "131400") % 97
    return f"DE{check:02d}{bban}"


# --- classify ------------------------------------------------------------------------------


@pytest.mark.parametrize("subject,expected", [
    ("Anrufzusammenfassung: Frist läuft ab", "call"),  # a call summary stays a call even with a deadline word
    ("Voicemail zur Rechnung 4711", "call"),
    ("RECHNUNG 4711", "payment"),  # case does not matter
    ("rechnung 4711", "payment"),
    ("Abrechnung Oktober", "other"),  # a word start, not any substring
    ("Wegen der Mahnung", "deadline"),
    ("Re: Reklamation Bremse", "complaint"),
    ("", "other"),
    ("   ", "other"),
])
def test_classify_rule_order_and_word_start(subject, expected):
    assert classify(subject) == expected


def test_classify_survives_a_missing_subject():
    assert classify(None) == "other"
    assert classify(None, is_list=True) == "automated"


@pytest.mark.parametrize("subject,category", [
    ("Rechnung 4711", "payment"),
    ("Mahnung", "deadline"),
    ("Reklamation Bremse", "complaint"),
    ("Ihr Sicherheitscode", "confidential"),
    ("Voicemail", "call"),
])
@pytest.mark.parametrize("flags", [{"is_list": True}, {"is_auto": True}, {"is_list": True, "is_auto": True}])
def test_an_important_subject_keeps_its_category_even_from_a_list_or_an_automatic_sender(subject, category, flags):
    assert classify(subject, **flags) == category


@pytest.mark.parametrize("flags", [{"is_list": True}, {"is_auto": True}, {"is_list": True, "is_auto": True}])
def test_newsletter_offers_are_automated_not_requests(flags):
    assert classify("Unser Angebot der Woche", **flags) == "automated"
    assert classify("Neuigkeiten im Dezember", **flags) == "automated"
    assert classify("Unser Angebot der Woche") == "request"  # the same words from a person stay a request


@pytest.mark.parametrize("subject", ["Leckere Gerichte für den Herbst", "Gerichten auf der Spur", "Courtesy reminder",
                                     "Belegte Brötchen", "Unsere Belegschaft", "Garantiert günstig", "Ibanez Gitarren"])
def test_advertising_words_that_only_begin_like_a_legal_or_payment_word(subject):
    assert classify(subject) == "other"
    assert sort_action(classify(subject, is_list=True), "news@shop.example", subject=subject) == "later"


@pytest.mark.parametrize("subject,expected", [
    ("Gerichtstermin am Montag", "deadline"),
    ("Das Gericht hat entschieden", "deadline"),
    ("Court order", "deadline"),
    ("Belegnummer 4711", "payment"),
    ("Belege Oktober", "payment"),
    ("IBAN-Änderung", "payment"),
    ("New IBAN", "payment"),
    ("Garantiefall Bremse", "complaint"),
])
def test_the_words_themselves_still_count(subject, expected):
    assert classify(subject, is_auto=True) == expected


def test_each_category_has_a_label_in_both_languages():
    assert set(LABELS["en"]) == set(CATEGORIES) == set(LABELS["de"])
    assert label("receipt", "fr") == label("receipt", "en")  # an unknown language falls back to English
    assert label("not-a-category", "de") == "not-a-category"


def test_category_counts_follow_the_flags():
    items = [("Neuigkeiten", True, False), ("Neuigkeiten", False, True), ("Hallo", False, False),
             ("Rechnung", True, True)]
    assert category_counts(items) == [("payment", 1), ("automated", 2), ("other", 1)]
    assert category_counts([]) == []


# --- sorting actions -----------------------------------------------------------------------


@pytest.mark.parametrize("category", IMPORTANT)
def test_every_important_category_is_flagged_never_moved(category):
    assert sort_action(category, "x@shop.example") == "flag"
    assert sort_action(category, None) == "flag"
    assert sort_action(category, "x@shop.example", keep=("@shop.example",), subject="[alert]",
                       keep_subjects=("[alert]",)) == "flag"


@pytest.mark.parametrize("category", ["other", "receipt"])
def test_other_and_receipt_stay_where_they_are(category):
    assert sort_action(category, "x@shop.example") == "keep"


def test_automated_goes_to_later_unless_the_owner_keeps_the_sender_or_the_subject():
    assert sort_action("automated", "news@shop.example") == "later"
    assert sort_action("automated", None) == "later"
    assert sort_action("automated", "no-at-sign") == "later"
    assert sort_action("automated", "news@shop.example", keep=("news@shop.example",)) == "keep"
    assert sort_action("automated", "News@Shop.Example", keep=("news@shop.example",)) == "keep"
    assert sort_action("automated", "news@shop.example", keep=("@shop.example",)) == "keep"
    assert sort_action("automated", "news@other.example", keep=("@shop.example",)) == "later"
    assert sort_action("automated", "news@shop.example", subject="[Server Alert] disk",
                       keep_subjects=("[server alert]",)) == "keep"
    assert sort_action("automated", "news@shop.example", subject="Newsletter", keep_subjects=("[server alert]",)) == "later"


def test_a_mail_from_a_list_or_robot_is_moved_on_either_flag_but_never_when_important():
    """C2-07: list-only and auto-only each count as automated. Requiring both would leave most newsletters in
    INBOX (measured on the real cache: 87 of 90 would stay). The protection is the important-subject rule above."""
    for flags in ({"is_list": True}, {"is_auto": True}, {"is_list": True, "is_auto": True}):
        assert sort_action(classify("Neuigkeiten im Dezember", **flags), "news@shop.example") == "later"
        assert sort_action(classify("Rechnung Dezember", **flags), "news@shop.example") == "flag"
    assert sort_action(classify("Neuigkeiten im Dezember"), "friend@example.org") == "keep"


@pytest.mark.parametrize("subject", ["Ihre Telefonrechnung", "Stromrechnungen 2026", "Vertragskündigung", "Nachmahnung"])
def test_an_automatic_mail_with_an_invoice_or_notice_compound_stays_in_the_inbox(subject):
    category = classify(subject, is_auto=True)
    assert category == "automated"  # no category of its own, so no flag and no push
    assert sort_action(category, "bot@shop.example", subject=subject) == "keep"
    assert sort_action(category, "bot@shop.example", subject="Neuigkeiten") == "later"


@pytest.mark.parametrize("address,keep,expected", [
    (None, ("a@b.example",), False),
    ("", ("a@b.example",), False),
    ("no-at-sign", ("no-at-sign",), False),
    ("a@b.example", (), False),
    ("a@b.example", ("a@b.example",), True),
    ("A@B.Example", ("a@b.example",), True),
    ("a@b.example", ("@b.example",), True),
    ("a@sub.b.example", ("@b.example",), False),  # a domain entry means exactly this domain
    ("a@c.example", ("@b.example", "x@y.example"), False),
])
def test_sender_kept(address, keep, expected):
    assert sender_kept(address, keep) is expected


def test_subject_kept_casefolds_and_needs_a_marker():
    assert subject_kept("[SERVER ALERT] disk full", ("[server alert]",)) is True
    assert subject_kept("Straße gesperrt", ("strasse",)) is True  # casefold folds the sharp s to "ss"
    assert subject_kept("Hallo", ()) is False


# --- IBANs ---------------------------------------------------------------------------------


def test_find_ibans_accepts_separators_and_lowercase_and_cuts_the_next_word():
    assert find_ibans("iban de89 3704 0044 0532 0130 00 danke") == [IBAN_A]
    assert find_ibans("DE89\u00a03704\u00a00044\u00a00532\u00a00130\u00a000") == [IBAN_A]
    assert find_ibans("DE89-3704-0044-0532-0130-00") == [IBAN_A]
    assert find_ibans("DE89370400440532013000DANKE") == [IBAN_A]


def test_find_ibans_ignores_invalid_and_repeats_and_empty_text():
    assert find_ibans("") == [] and find_ibans(None) == []
    assert find_ibans("DE89370400440532013001") == []  # wrong check digits  # pragma: allowlist secret
    assert find_ibans("DE8937040044053201300") == []  # one digit short  # pragma: allowlist secret
    assert find_ibans(f"{IBAN_A} und nochmal {IBAN_A} sowie {IBAN_B}") == [IBAN_A, IBAN_B]


def test_find_ibans_stops_at_ten():
    ibans = [make_iban(n) for n in range(1, 13)]
    assert len(set(ibans)) == 12
    assert find_ibans(" ".join(ibans)) == ibans[:10]


def test_mask_iban_and_mask_ibans_in_running_text():
    assert mask_iban(IBAN_A) == "DE89 **** 3000"
    assert mask_ibans_in("Konto DE89 3704 0044 0532 0130 00 bitte") == "Konto DE89 **** 3000 bitte"
    assert mask_ibans_in(f"A: {IBAN_A}, B: {IBAN_B}.") == "A: DE89 **** 3000, B: DE02 **** 2051."
    assert mask_ibans_in("Kein Konto hier: DE89370400440532013001") == "Kein Konto hier: DE89370400440532013001"
    assert IBAN_A not in mask_ibans_in(f"Bitte auf {IBAN_A} überweisen")


@pytest.mark.parametrize("before", ["RG24 ", "AT12 ", "USt-IdNr. DE123456789 ", f"{IBAN_B} ", "DE89 "])
def test_an_iban_right_after_a_reference_a_vat_id_or_another_iban_is_found(before):
    assert find_ibans(f"{before}{IBAN_A} danke")[-1] == IBAN_A
    masked = mask_ibans_in(f"{before}{IBAN_A} danke")
    assert masked.endswith("DE89 **** 3000 danke") and IBAN_B not in masked


def test_a_known_account_does_not_hide_a_second_one_next_to_it(tmp_path):
    store = PayeeStore(tmp_path)
    store.trust("bill@shop.example", [IBAN_A])
    both = "DE89 3704 0044 0532 0130 00 DE02 1203 0000 0000 2020 51"  # pragma: allowlist secret
    assert statuses(store, "bill@shop.example", find_ibans(both)) == ["known", "changed"]
    assert mask_ibans_in(both) == "DE89 **** 3000 DE02 **** 2051"


@pytest.mark.parametrize("sep", ["\n", "\r\n", "  ", "\u202f", "\u2009", "\t", ".", "\u2013", "\u2011", " - "])
def test_an_iban_is_found_across_the_usual_separators(sep):
    text = sep.join(("DE89", "3704", "0044", "0532", "0130", "00"))
    assert find_ibans(f"Konto: {text} bei der Bank") == [IBAN_A]
    assert mask_ibans_in(f"Konto: {text} bei der Bank") == "Konto: DE89 **** 3000 bei der Bank"


def test_an_iban_of_a_country_outside_the_common_list_is_found():
    assert find_ibans("IBAN TR33 0006 1005 1978 6457 8413 26") == ["TR330006100519786457841326"]  # pragma: allowlist secret


@pytest.mark.parametrize("iban", [
    "BI4210000100010000332045181", "DJ2100010000000154000100186", "FK88SC123456789012",  # pragma: allowlist secret
    "HN88CABF00000000000250005469", "MN121234123456789123", "NI45BAPR00000013000003558124",  # pragma: allowlist secret
    "OM810180000001299123456", "RU0304452522540817810538091310419", "SD8811123456789012",  # pragma: allowlist secret
    "SO211000001001000100141", "YE15CBYE0001018861234567891234",  # pragma: allowlist secret
])
def test_the_rest_of_the_registry_is_found_and_masked(iban):  # published example accounts
    assert find_ibans(f"Konto {iban} danke") == [iban]
    assert mask_ibans_in(f"Konto {iban} danke") == f"Konto {mask_iban(iban)} danke"


@pytest.mark.parametrize("text", [
    "Bestellung AB82 4280387012 wurde verschickt danke",  # a valid check sum by chance, but no such country
    "Bestellung KD94 5319487809 wurde verschickt danke",
    "Bestellung DE89 3704 ist unterwegs und kommt morgen an",
    "Auftrag AB12345678901234567 liegt bei",
])
def test_masking_leaves_order_and_invoice_numbers_alone(text):
    assert mask_ibans_in(text) == text


# --- due date and urgency ------------------------------------------------------------------


@pytest.mark.parametrize("text,expected", [
    ("Zahlung bis 31.12.", date(2026, 12, 31)),
    ("fällig am 05.01.", date(2027, 1, 5)),  # written in December: next year
    ("due by 20.12.2026", date(2026, 12, 20)),
    ("Bitte bis 31.01.27 zahlen", date(2027, 1, 31)),  # two-digit year
    ("bis 16.12.2026", date(2026, 12, 16)),  # two days ago: still tracked
    ("bis 15.12.2026", date(2026, 12, 15)),  # three days ago: the edge of the window
    ("bis 14.12.2026", None),  # long past
    ("bis 31.12.2028", None),  # too far away to be a deadline
    ("bis 31.02.", None),  # not a date
    ("bis 99.99. oder bis 05.01.", date(2027, 1, 5)),  # an impossible date is skipped, the next one counts
    ("keine Frist genannt", None),
    ("", None),
])
def test_due_date(text, expected):
    assert due_date("Info", text, (), TODAY) == expected


def test_due_date_reads_the_subject_too_and_ignores_harmless_signals():
    assert due_date("Rechnung fällig bis 28.12.", "", ("list",), TODAY) == date(2026, 12, 28)


@pytest.mark.parametrize("signal", ["name_domain", "mixed_script", "idn", "instructions", "hidden_text"])
def test_a_suspicious_mail_names_no_deadline(signal):
    assert due_date("Rechnung", "bis 31.12.", (signal,), TODAY) is None
    assert urgency("Rechnung", "bis 31.12. sofort", "payment", (signal,), TODAY) == ("check", "suspicious")


@pytest.mark.parametrize("text,expected", [
    ("Leistungszeitraum 01.12. bis 31.12.", None),  # a period, not a deadline
    ("Leistungszeitraum 01.12.2026 bis 31.12.2026", None),
    ("Leistungszeitraum 01.12. bis 31.12.\nZahlbar bis 15.01.", date(2027, 1, 15)),
    ("Unser Büro ist vom 24.12. bis 06.01. geschlossen", None),
    ("Unser Büro ist vom 24. bis 31.12. geschlossen", None),
    ("Angebot gültig bis 24.12. Bitte zahlen Sie bis 30.12.", date(2026, 12, 30)),  # the payment date wins
    ("Aktion bis 24.12., fällig am 30.12.", date(2026, 12, 30)),
    ("Rechnung vom 01.12.2026. Bis 31.12. überweisen", date(2026, 12, 31)),  # a new sentence after a date
    ("Rechnung vom 01.12.2026, bis 31.12. zu begleichen", date(2026, 12, 31)),  # an invoice date, no period
    ("Rechnung vom 01.12.2026 bis 31.12.2026 auf unser Konto überweisen", date(2026, 12, 31)),
    ("Rechnungsdatum: 01.12.2026\n\nbis zum 31.12.2026 bitte antworten", date(2026, 12, 31)),
    ("Leistungszeitraum 01.12.2026\nbis 31.12.2026", None),  # the same period, wrapped
    ("Leistungszeitraum 01.12. bis 31.12. Bitte zahlen Sie bald", None),
])
def test_the_end_of_a_period_is_no_deadline_and_a_payment_date_wins(text, expected):
    assert due_date("Info", text, (), TODAY) == expected


def test_a_far_payment_date_does_not_hide_a_near_plain_deadline_from_the_urgency():
    text = "Bitte bis 20.12. antworten. Fällig am 01.06.2027"
    assert urgency("Info", text, "other", (), TODAY) == ("now", "20.12.")
    assert due_date("Info", text, (), TODAY) == date(2027, 6, 1)


def test_a_date_without_a_year_means_the_nearer_one():
    january = date(2027, 1, 5)
    assert due_date("Info", "fällig am 20.12.", (), january) is None  # sixteen days ago, not in eleven months
    assert urgency("Info", "fällig am 04.01.", "other", (), january) == ("now", "04.01.")
    assert due_date("Info", "fällig am 20.01.", (), january) == date(2027, 1, 20)
    assert due_date("Info", "fällig am 30.06.", (), january) == date(2027, 6, 30)


@pytest.mark.parametrize("text,category,expected", [
    ("bis 20.12.", "other", ("now", "20.12.")),  # in two days
    ("bis 18.12.", "other", ("now", "18.12.")),  # today
    ("bis 15.12.", "other", ("now", "15.12.")),  # three days late is still urgent
    ("bis 14.12.", "other", ("wait", "other")),  # four days late is out of the window
    ("bis 21.12.", "other", ("soon", "21.12.")),
    ("bis 28.12.", "other", ("soon", "28.12.")),  # ten days
    ("bis 29.12.", "other", ("wait", "other")),  # eleven days: only the category counts
    ("Bitte sofort melden", "other", ("now", "sofort")),
    ("Final notice", "other", ("now", "final notice")),
    ("Mehr dazu", "deadline", ("soon", "deadline")),
    ("Mehr dazu", "payment", ("soon", "payment")),
    ("Mehr dazu", "request", ("wait", "request")),
    ("Die Zahlung war erfolgreich", "payment", ("wait", "paid")),
    ("Die Zahlung war erfolgreich, aber die Mahnung bleibt", "payment", ("soon", "payment")),
])
def test_urgency(text, category, expected):
    assert urgency("Info", text, category, (), TODAY) == expected


# --- payee memory --------------------------------------------------------------------------


def statuses(store, sender, ibans):
    return [c.status for c in store.check(sender, ibans)]


def test_no_sender_or_no_iban_notes_nothing(tmp_path):
    store = PayeeStore(tmp_path)
    assert store.check("bill@shop.example", []) == []
    assert statuses(store, None, [IBAN_A]) == ["no_sender"]
    assert statuses(store, "", [IBAN_A, IBAN_B]) == ["no_sender", "no_sender"]
    assert store.trust("", [IBAN_A]) == 0 and store.trust("bill@shop.example", []) == 0
    assert not (tmp_path / PayeeStore.FILE).exists()
    assert store.check(None, [IBAN_A])[0].iban == "DE89 **** 3000"  # masked, never the full number


def test_the_sender_address_is_not_case_sensitive(tmp_path):
    store = PayeeStore(tmp_path)
    assert statuses(store, "Bill@Shop.Example", [IBAN_A]) == ["new"]
    assert store.trust("bill@shop.example", [IBAN_A]) == 1
    assert statuses(store, "BILL@SHOP.EXAMPLE", [IBAN_A]) == ["known"]


def test_trust_counts_new_ibans_only_and_keeps_the_last_ten(tmp_path):
    store = PayeeStore(tmp_path)
    ibans = [make_iban(n) for n in range(1, 13)]
    assert store.trust("bill@shop.example", ibans[:2]) == 2
    assert store.trust("bill@shop.example", ibans[:2]) == 0
    assert store.trust("bill@shop.example", ibans[2:]) == 10
    result = statuses(store, "bill@shop.example", ibans)
    assert result[:2] == ["changed", "changed"]  # the two oldest were pushed out of the ten
    assert result[2:] == ["known"] * 10


def test_a_second_sender_does_not_inherit_a_confirmed_account(tmp_path):
    store = PayeeStore(tmp_path)
    store.trust("bill@shop.example", [IBAN_A])
    assert statuses(store, "other@shop.example", [IBAN_A]) == ["new"]


def test_the_file_holds_only_salted_hashes_and_is_private(tmp_path):
    store = PayeeStore(tmp_path)
    store.trust("bill@shop.example", [IBAN_A])
    store.check("bill@shop.example", [IBAN_B])
    raw = (tmp_path / PayeeStore.FILE).read_text()
    for secret in (IBAN_A, IBAN_B, "bill", "shop.example", "37040044", "0532013000"):
        assert secret not in raw
    assert oct(os.stat(tmp_path / PayeeStore.FILE).st_mode)[-3:] == "600"
    data = json.loads(raw)
    assert data["version"] == PayeeStore.VERSION and len(data["salt"]) == 32 and len(data["senders"]) == 1


def test_parallel_writers_lose_no_sender_or_confirmation(tmp_path, monkeypatch):
    """Review C2-11 (17.12.2026): serve and the chat process share payees.json. Loading, changing and saving
    ran without a lock, so the later save dropped the other one's sender or confirmation."""
    import threading

    real_save = PayeeStore._save

    def slow_save(self, data):
        time.sleep(0.02)  # widens the gap between load and save, so an unlocked store loses updates
        real_save(self, data)

    monkeypatch.setattr(PayeeStore, "_save", slow_save)
    senders = [f"s{n}@shop.example" for n in range(8)]
    errors: list[BaseException] = []

    def work(sender: str) -> None:
        try:
            store = PayeeStore(tmp_path)
            store.check(sender, [IBAN_A])
            store.trust(sender, [IBAN_B])
        except BaseException as exc:  # pragma: no cover - reported below
            errors.append(exc)

    threads = [threading.Thread(target=work, args=(s,)) for s in senders]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors
    data = json.loads((tmp_path / PayeeStore.FILE).read_text())
    assert len(data["senders"]) == len(senders)  # no sender was dropped by a later save
    store = PayeeStore(tmp_path)
    assert all(statuses(store, s, [IBAN_B]) == ["known"] for s in senders)  # no confirmation was lost


def test_two_state_dirs_use_different_salts(tmp_path):
    one, two = tmp_path / "one", tmp_path / "two"
    PayeeStore(one).trust("bill@shop.example", [IBAN_A])
    PayeeStore(two).trust("bill@shop.example", [IBAN_A])
    first = json.loads((one / PayeeStore.FILE).read_text())
    second = json.loads((two / PayeeStore.FILE).read_text())
    assert first["salt"] != second["salt"]
    assert set(first["senders"]) != set(second["senders"])


def test_the_oldest_senders_are_forgotten_beyond_the_cap(tmp_path, monkeypatch):
    monkeypatch.setattr(PayeeStore, "MAX_SENDERS", 3)
    ticks = iter(range(1, 100))
    store = PayeeStore(tmp_path, clock=lambda: float(next(ticks)))
    store.trust("s1@shop.example", [IBAN_A])
    for n in (2, 3, 4):
        store.check(f"s{n}@shop.example", [IBAN_A])
    assert len(json.loads((tmp_path / PayeeStore.FILE).read_text())["senders"]) == 3
    assert statuses(store, "s1@shop.example", [IBAN_A]) == ["new"]  # forgotten: not "known" any more


def test_a_corrupt_file_starts_fresh_instead_of_crashing(tmp_path):
    path = tmp_path / PayeeStore.FILE
    path.write_text("this is not json")
    os.chmod(path, 0o600)
    store = PayeeStore(tmp_path)
    assert statuses(store, "bill@shop.example", [IBAN_A]) == ["new"]
    assert json.loads(path.read_text())["version"] == PayeeStore.VERSION
    [kept] = [p for p in tmp_path.iterdir() if p.name.startswith(PayeeStore.FILE + ".") and p.name != PayeeStore.FILE
              and p.read_text() == "this is not json"]  # the confirmations in it can still be recovered


@pytest.mark.parametrize("content", [
    {"version": 1, "salt": "ab" * 16, "senders": ["not", "a", "mapping"]},
    {"version": 1, "senders": {"abc": {"ibans": ["def"], "seen": 1.0}}},
])
def test_a_file_with_the_wrong_structure_is_kept_aside_too(tmp_path, content):
    path = tmp_path / PayeeStore.FILE
    path.write_text(json.dumps(content))
    os.chmod(path, 0o600)
    assert statuses(PayeeStore(tmp_path), "bill@shop.example", [IBAN_A]) == ["new"]
    [kept] = tmp_path.glob(PayeeStore.FILE + ".corrupt-*")
    assert json.loads(kept.read_text()) == content
    assert statuses(PayeeStore(tmp_path), "bill@shop.example", [IBAN_A, IBAN_B]) == ["new", "changed"]  # saved again


def test_payee_lines_in_both_languages_and_for_every_status():
    assert set(PAYEE_TEXTS["en"]) == set(PAYEE_TEXTS["de"]) == {"known", "new", "changed", "no_sender"}
    checks = [PayeeCheck("DE89 **** 3000", status) for status in ("known", "new", "changed", "no_sender")]
    de = payee_lines(checks, "de")
    prefix = "IBAN DE89 **** 3000: "
    assert all(line.startswith(prefix) for line in de)
    assert [line[len(prefix):].split()[0] for line in de] == ["bekannt", "NEU:", "GEÄNDERT:", "Absenderadresse"]
    assert [line[len(prefix):].split()[0] for line in payee_lines(checks, "en")] == ["known", "NEW:", "CHANGED:", "sender"]
    assert "mail trust" in de[1]  # the way out of "new" is named
    assert payee_lines(checks, "fr") == payee_lines(checks, "en")
    assert payee_lines([], "de") == []


# --- health notes --------------------------------------------------------------------------


def account(name="work", error=None, checked_at=NOW - 60, dates=(NOW - 3600,)):
    window = [SimpleNamespace(date=d) for d in dates]
    return SimpleNamespace(name=name, error=error, checked_at=checked_at, folders=[SimpleNamespace(window=window)])


def test_health_of_a_fresh_account_is_quiet():
    assert health_notes(SimpleNamespace(accounts=[account()]), NOW) == []
    assert health_notes(SimpleNamespace(accounts=[]), NOW) == []
    assert health_notes(SimpleNamespace(), NOW) == []  # a view without accounts


def test_health_names_the_failed_login_and_other_errors():
    view = SimpleNamespace(accounts=[account("a", error="auth"), account("b", error="timeout")])
    assert health_notes(view, NOW, "en") == ["a: login failed (was the password or app password changed?)",
                                             "b: unavailable (timeout)"]
    assert health_notes(view, NOW, "de")[0].startswith("a: Anmeldung fehlgeschlagen")
    assert health_notes(view, NOW, "xx") == health_notes(view, NOW, "en")


def test_health_flags_a_stale_check_and_a_check_that_never_happened():
    boundary = account("edge", checked_at=NOW - mailtriage.STALE_AFTER_S)  # exactly six hours: still fine
    stale = account("stale", checked_at=NOW - 7 * 3600 - 5)
    never = account("never", checked_at=None)
    notes = health_notes(SimpleNamespace(accounts=[boundary, stale, never]), NOW, "en")
    assert notes == ["stale: not checked for 7 h", "never: not checked for ? h"]


def test_a_login_error_wins_over_a_stale_check():
    view = SimpleNamespace(accounts=[account(error="auth", checked_at=None)])
    assert len(health_notes(view, NOW)) == 1 and "login failed" in health_notes(view, NOW)[0]


def test_health_flags_a_mailbox_that_went_quiet_for_working_days():
    quiet = account(dates=(NOW - 10 * 86400, NOW - 12 * 86400))
    [note] = health_notes(SimpleNamespace(accounts=[quiet]), NOW, "de")
    assert note.startswith("work: seit ") and "Werktagen keine neue Mail" in note
    no_dates = account(dates=(None, None))
    assert health_notes(SimpleNamespace(accounts=[no_dates]), NOW) == []  # nothing to measure, no false alarm


def test_health_uses_the_last_arrival_when_the_window_is_empty():
    quiet = account(dates=())
    quiet.last_mail = NOW - 14 * 86400
    [note] = health_notes(SimpleNamespace(accounts=[quiet]), NOW, "en")
    assert note == "work: no new mail for 10 working days"
    quiet.last_mail = NOW - 3600
    assert health_notes(SimpleNamespace(accounts=[quiet]), NOW) == []
