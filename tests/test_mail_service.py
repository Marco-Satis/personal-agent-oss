"""M1: MailService with a stub worker: overview, categories, health, show, payment check, draft, trust."""

import json
import os
import time
from pathlib import Path

import pytest

from personal_agent.config import Config, ConfigError
from personal_agent.mail import MailCache, MailService, WorkerError, parse_mail_command
from personal_agent.mailtriage import (PayeeStore, category_counts, classify, find_ibans, health_notes, mask_iban,
                                       payee_lines)

NOW = time.mktime((2026, 10, 28, 9, 0, 0, 0, 0, -1))  # a Wednesday
IBAN_A = "DE89370400440532013000"  # textbook example IBAN, valid check digits
IBAN_B = "DE02120300000000202051"  # pragma: allowlist secret


class StubWorker:
    def __init__(self, scan=None, body=None, draft=None):
        self.scan, self.body, self.draft_result = scan, body, draft
        self.calls = []

    def call(self, command, payload, timeout_s=None):
        self.calls.append((command, payload))
        if command == "scan":
            return self.scan
        if command == "bodies":
            item = payload["items"][0]
            return {"ok": True, "items": [{"ref_key": [item["account"], item["folder"], item["uidvalidity"],
                                                       item["uid"]], **self.body}]}
        if command == "draft":
            if isinstance(self.draft_result, Exception):
                raise self.draft_result
            return self.draft_result
        if command == "describe":
            return {"accounts": [{"name": "work"}]}  # no address configured: the account keeps its name
        raise AssertionError(command)


def record(uid, subject, sender="alice@example.org", name="Alice", seen=False, lst=False, date=NOW - 3600):
    return {"uid": uid, "date": date, "flags": {"seen": seen, "answered": False}, "size": 100,
            "from_name": name, "from_addr": sender, "subject": subject, "list": lst, "auto": False}


def scan_response(records, error=None):
    folder = {"uidvalidity": 7, "uidnext": 99, "messages": len(records), "unseen": len(records), "records": records}
    return {"ok": True, "errors": [], "accounts": [{"name": "work", "error": error, "folders": {"INBOX": folder}}]}


@pytest.fixture
def config(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("PA_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("PA_VAULT_DIR", str(tmp_path / "vault"))
    conn = tmp_path / "secret" / "mail.json"
    conn.parent.mkdir()
    conn.write_text("{}")
    os.chmod(conn, 0o600)
    monkeypatch.setenv("PA_MAIL_CONFIG", str(conn))
    monkeypatch.setenv("PA_MAIL_TELEGRAM", "full")
    for name in ("PA_LANGUAGE", "PA_MODULES"):
        monkeypatch.delenv(name, raising=False)
    (tmp_path / "state").mkdir()
    (tmp_path / "vault").mkdir()
    return Config.from_env()


def service(config, worker, clock=lambda: NOW):
    return MailService(config, worker, MailCache(config.state_dir, clock=clock), clock=clock,
                       since=lambda: NOW - 7200)


def first_ref(svc):
    return svc.cache.load().messages()[0].ref


# --- pure triage -----------------------------------------------------------------------------


@pytest.mark.parametrize("subject,flags,expected", [
    ("Mahnung zur Rechnung 4711", {}, "deadline"),
    ("Ihre Rechnung Oktober", {}, "payment"),
    ("Reklamation: Bremse defekt", {}, "complaint"),
    ("Anfrage Kostenvoranschlag E-Bike", {}, "request"),
    ("Ihr Sicherheitscode", {}, "confidential"),
    ("Unser Angebot der Woche", {"is_list": True}, "automated"),
    ("Hallo zusammen", {}, "other"),
    ("Kurz Bescheid wegen morgen", {}, "other"),
    ("Invoice #12 overdue", {}, "deadline"),
    ("Neue Sprachnachricht auf Ihrem Anrufbeantworter", {"is_auto": True}, "call"),
    ("Anrufzusammenfassung: Rückrufbitte Herr Muster", {}, "call"),
    # automatic acknowledgements of receipt are information, not a request
    ("Ihre Anfrage ist eingegangen", {}, "receipt"),
    ("Ihre Anfrage ist bei uns eingegangen", {}, "receipt"),
    ("Eingangsbestätigung Ihrer Anfrage", {}, "receipt"),
    ("Empfangsbestätigung", {}, "receipt"),
    ("Eingangsbestaetigung: Ihre Beschwerde", {}, "receipt"),
    ("Wir haben Ihre Anfrage erhalten (Ticket 48213)", {}, "receipt"),
    ("Ihre Anfrage – Ticket #48213", {}, "receipt"),
    ("Your request has been received", {}, "receipt"),
    ("We have received your inquiry", {}, "receipt"),
    # a real answer, a notice to the owner and everything with a deadline or money stays important
    ("Re: Ihre Anfrage – Ticket #48213", {}, "request"),
    ("Neue Anfrage über das Kontaktformular eingegangen", {}, "request"),
    ("Ihre Anfrage wurde bearbeitet", {}, "request"),
    ("Ihre Anfrage wurde abgelehnt", {}, "request"),
    ("Ihre Anfrage: Rückfrage zu Ihrem Auskunftsersuchen", {}, "request"),
    ("Eingangsbestätigung – Frist beachten", {}, "deadline"),
    ("Eingangsbestätigung Ihrer Rechnung", {}, "payment"),
    ("Mahnung: Ihre Zahlung ist nicht eingegangen", {}, "deadline"),
    ("Ihr Sicherheitscode wurde erhalten", {}, "confidential"),
    ("Ihre Anfrage ist eingegangen", {"is_auto": True}, "automated"),
])
def test_classify(subject, flags, expected):
    assert classify(subject, **flags) == expected


def test_an_acknowledgement_is_neither_important_nor_flagged_nor_moved():
    from personal_agent.mailtriage import IMPORTANT, label, sort_action

    assert "receipt" not in IMPORTANT
    assert sort_action("receipt", "support@shop.example") == "keep"
    assert label("receipt", "de") == "Empfangsbestätigung" and label("receipt", "en") == "acknowledgement"
    counts = category_counts([("Ihre Anfrage ist eingegangen", False, False), ("Eingangsbestätigung", False, False),
                              ("Rechnung 1", False, False)])
    assert counts == [("payment", 1), ("receipt", 2)]


def test_category_counts_keep_order_and_drop_zeros():
    counts = category_counts([("Rechnung 1", False, False), ("Frist läuft", False, False), ("Rechnung 2", False, False)])
    assert counts == [("deadline", 1), ("payment", 2)]


def test_ibans_are_found_validated_and_masked():
    text = f"Bitte auf DE89 3704 0044 0532 0130 00 überweisen. Falsch: DE89370400440532013001. {IBAN_B}"
    assert find_ibans(text) == [IBAN_A, IBAN_B]
    assert mask_iban(IBAN_A) == "DE89 **** 3000"


def test_payee_store_new_known_changed_and_trust(tmp_path):
    store = PayeeStore(tmp_path)
    assert [c.status for c in store.check("bill@shop.example", [IBAN_A])] == ["new"]
    assert [c.status for c in store.check("bill@shop.example", [IBAN_A])] == ["new"]  # still unconfirmed (T-10)
    assert [c.status for c in store.check("bill@shop.example", [IBAN_B])] == ["changed"]
    assert [c.status for c in store.check("bill@shop.example", [IBAN_B])] == ["changed"]  # every time
    assert store.trust("bill@shop.example", [IBAN_B]) == 1
    assert [c.status for c in store.check("bill@shop.example", [IBAN_B])] == ["known"]
    assert [c.status for c in store.check("bill@shop.example", [IBAN_A])] == ["changed"]  # the noted first one is gone
    raw = (tmp_path / "payees.json").read_text()
    assert IBAN_A not in raw and "shop.example" not in raw  # only salted hashes
    assert oct(os.stat(tmp_path / "payees.json").st_mode)[-3:] == "600"


def test_the_first_iban_of_a_new_sender_stays_unconfirmed_until_trust(tmp_path):
    """T-10 / M-H1: opening a mail again, or from another process, never turns the first IBAN into a known one."""
    sender = "bill@shop.example"
    for _ in range(3):
        assert [c.status for c in PayeeStore(tmp_path).check(sender, [IBAN_A])] == ["new"]
    assert [c.status for c in PayeeStore(tmp_path).check(sender, [IBAN_A, IBAN_B])] == ["new", "changed"]
    assert [c.status for c in PayeeStore(tmp_path).check("other@shop.example", [IBAN_A])] == ["new"]  # per sender
    assert PayeeStore(tmp_path).trust(sender, [IBAN_A]) == 1
    assert [c.status for c in PayeeStore(tmp_path).check(sender, [IBAN_A, IBAN_B])] == ["known", "changed"]
    assert PayeeStore(tmp_path).trust(sender, [IBAN_A]) == 0  # confirming twice adds nothing


def test_payee_lines_language():
    from personal_agent.mailtriage import PayeeCheck
    [line] = payee_lines([PayeeCheck("DE89 **** 3000", "changed")], "de")
    assert line.startswith("IBAN DE89 **** 3000: GEÄNDERT")


# --- health -------------------------------------------------------------------------------


def test_health_flags_a_failed_login_and_a_stale_check(config):
    svc = service(config, StubWorker(scan=scan_response([], error="auth")))
    view, _ = svc.refresh(True, "console")
    assert any("app password" in n for n in health_notes(view, NOW))
    later = view.accounts[0].checked_at + 7 * 3600
    os.utime(config.mail_config, ns=(1, 1))  # a refused login is retried only after the file was renewed
    svc2 = service(config, StubWorker(scan=scan_response([record(1, "x")])), clock=lambda: NOW + 120)
    view2, _ = svc2.refresh(True, "console")
    assert health_notes(view2, NOW + 120) == []
    assert any("not checked" in n for n in health_notes(view2, later))


def test_health_flags_a_quiet_mailbox(config):
    old = NOW - 6 * 86400
    svc = service(config, StubWorker(scan=scan_response([record(1, "x", date=old)])))
    view, _ = svc.refresh(True, "console")
    assert any("working days" in n for n in health_notes(view, NOW))


def test_a_mailbox_stays_noted_as_quiet_after_its_last_mail_left_the_window(config):
    clock = [NOW]
    worker = StubWorker(scan=scan_response([record(1, "x", date=NOW - 3600),
                                            record(2, "tomorrow", date=NOW + 30 * 86400)]))
    svc = service(config, worker, clock=lambda: clock[0])
    view, _ = svc.refresh(True, "console")
    assert view.accounts[0].last_mail == NOW - 3600  # a date in the future is the sender's claim
    assert health_notes(view, NOW) == []
    worker.scan = scan_response([])
    clock[0] += 12 * 86400
    view, _ = svc.refresh(True, "console")
    assert view.accounts[0].folders[0].window == ()
    assert any("working days" in n for n in health_notes(view, clock[0]))


def test_a_cache_without_the_last_arrival_takes_it_from_its_old_window(config):
    clock = [NOW]
    worker = StubWorker(scan=scan_response([record(1, "x", date=NOW - 3600)]))
    svc = service(config, worker, clock=lambda: clock[0])
    svc.refresh(True, "console")
    path = config.state_dir / "mail-cache.json"
    data = json.loads(path.read_text())
    del data["accounts"]["work"]["last_mail"]  # as an earlier version wrote it
    path.write_text(json.dumps(data))
    worker.scan = scan_response([])
    clock[0] += 9 * 86400
    view, _ = svc.refresh(True, "console")
    assert view.accounts[0].last_mail == NOW - 3600


def test_an_unreadable_cache_is_kept_aside_before_it_is_rewritten(config):
    path = config.state_dir / "mail-cache.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{broken")
    os.chmod(path, 0o600)
    service(config, StubWorker(scan=scan_response([record(1, "Hallo")]))).refresh(True, "console")
    [kept] = config.state_dir.glob("mail-cache.json.corrupt-*")
    assert kept.read_text() == "{broken"
    assert json.loads(path.read_text())["accounts"]["work"]


# --- a cache that cannot be saved: no login may go uncounted ---------------------------------------


def test_no_login_when_the_cache_cannot_be_saved(config, monkeypatch):
    worker = StubWorker(scan=scan_response([], error="auth"))
    svc = service(config, worker)
    monkeypatch.setattr(MailCache, "_save", lambda self, data: False)
    for _ in range(3):
        _, note = svc.refresh(True, "poll")
        assert "cache OSError" in note
    assert not any(command == "scan" for command, _ in worker.calls)


def test_a_pause_that_cannot_be_saved_is_logged(config, monkeypatch, caplog):
    cache = MailCache(config.state_dir, clock=lambda: NOW)
    monkeypatch.setattr(MailCache, "_save", lambda self, data: False)
    refused = {"name": "work", "error": "auth"}
    cache.record_logins({"accounts": [refused]}, "stamp")
    cache.record_refusals([refused], "stamp")
    assert caplog.text.count("the pause after a refused login could not be saved") == 2


# --- overview ------------------------------------------------------------------------------


def test_overview_names_what_the_check_did_not_see(config):
    answer = scan_response([record(1, "Hallo"), record(2, "Termin")])
    svc = service(config, StubWorker(scan=answer))
    text, _ = svc.command(parse_mail_command("mail refresh"))
    assert "could not be read" not in text and "PA_MAIL_MAX_PER_FOLDER" not in text
    answer["accounts"][0]["folders"]["INBOX"]["skipped"] = 3
    text, _ = service(config, StubWorker(scan=answer), clock=lambda: NOW + 120).command(
        parse_mail_command("mail refresh"))
    assert "3 could not be read" in text and "PA_MAIL_MAX_PER_FOLDER" not in text


def test_overview_says_when_the_check_reached_its_limit(config, monkeypatch):
    monkeypatch.setenv("PA_MAIL_MAX_PER_FOLDER", "10")
    answer = scan_response([record(i, "Hallo") for i in range(1, 10)])
    answer["accounts"][0]["folders"]["INBOX"]["skipped"] = 1  # nine read and one not: ten were asked for
    svc = service(Config.from_env(), StubWorker(scan=answer))
    text, _ = svc.command(parse_mail_command("mail refresh"))
    assert "older mail not looked at (limit PA_MAIL_MAX_PER_FOLDER)" in text
    view = svc.cache.load()
    assert view.accounts[0].folders[0].cut is True and view.accounts[0].folders[0].skipped == 1


def test_overview_shows_categories_and_labels(config):
    records = [record(1, "Mahnung Rechnung 12"), record(2, "Anfrage Termin"), record(3, "Newsletter", lst=True)]
    svc = service(config, StubWorker(scan=scan_response(records)))
    text, error = svc.command(parse_mail_command("mail refresh"))
    assert not error
    assert "deadline/legal 1" in text and "request 1" in text and "newsletter/automatic 1" in text
    assert "deadline/legal · unread" in text


# --- show + payment check -------------------------------------------------------------------------


def body(text, sender="bill@shop.example"):
    return {"from_name": "Shop", "from_addr": sender, "subject": "Rechnung", "text": text, "signals": []}


def test_show_flags_a_changed_bank_account(config):
    worker = StubWorker(scan=scan_response([record(1, "Rechnung", sender="bill@shop.example")]),
                        body=body(f"IBAN: {IBAN_A}"))
    svc = service(config, worker)
    svc.refresh(True, "console")
    ref = first_ref(svc)
    first, _ = svc.command(parse_mail_command(f"mail show {ref}"))
    assert "Payment check: IBAN DE89 **** 3000: NEW" in first and IBAN_A not in first.split("---")[0]
    again, _ = svc.command(parse_mail_command(f"mail show {ref}"))  # opened a second time: still unconfirmed (T-10)
    assert "Payment check: IBAN DE89 **** 3000: NEW" in again and "known for this sender" not in again
    worker.body = body(f"Neue Bankverbindung: {IBAN_B}")
    second, _ = svc.command(parse_mail_command(f"mail show {ref}"))
    assert "CHANGED" in second


def test_first_iban_becomes_known_only_after_mail_trust(config):
    worker = StubWorker(scan=scan_response([record(1, "Rechnung", sender="bill@shop.example")]),
                        body=body(f"IBAN: {IBAN_A}"))
    svc = service(config, worker)
    svc.refresh(True, "console")
    ref = first_ref(svc)
    for _ in range(2):
        shown, _ = svc.command(parse_mail_command(f"mail show {ref}"))
        assert "NEW" in shown and "known for this sender" not in shown
    text, error = svc.command(parse_mail_command(f"mail trust {ref}"))
    assert not error and "1 bank account" in text
    shown, _ = svc.command(parse_mail_command(f"mail show {ref}"))
    assert "known for this sender" in shown and "NEW" not in shown.split("---")[0]


def test_trust_confirms_the_bank_account(config):
    worker = StubWorker(scan=scan_response([record(1, "Rechnung", sender="bill@shop.example")]),
                        body=body(f"IBAN {IBAN_B}"))
    svc = service(config, worker)
    svc.refresh(True, "console")
    PayeeStore(config.state_dir).check("bill@shop.example", [IBAN_A])
    ref = first_ref(svc)
    text, error = svc.command(parse_mail_command(f"mail trust {ref}"))
    assert not error and "1 bank account" in text
    shown, _ = svc.command(parse_mail_command(f"mail show {ref}"))
    assert "known for this sender" in shown


# --- drafts ---------------------------------------------------------------------------------------


def write_draft(config, ref, text="Hallo Alice,\ndanke für die Anfrage.\n"):
    folder = Path(config.vault_path) / "outputs" / "drafts"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{ref}.md").write_text(text)


def test_draft_sends_the_vault_file_to_the_worker(config):
    worker = StubWorker(scan=scan_response([record(1, "Anfrage Termin")]),
                        draft={"ok": True, "errors": [], "account": "work", "folder": "Drafts"})
    svc = service(config, worker)
    svc.refresh(True, "console")
    ref = first_ref(svc)
    text, error = svc.command(parse_mail_command(f"mail draft {ref}"))
    assert error and "no draft yet" in text and not any(c == "draft" for c, _ in worker.calls)
    write_draft(config, ref)
    text, error = svc.command(parse_mail_command(f"mail draft {ref}"))
    assert not error and "Nothing was sent" in text and "work/Drafts" in text
    [(command, payload)] = [c for c in worker.calls if c[0] == "draft"]
    assert command == "draft" and payload["to"] == "alice@example.org"
    assert payload["subject"] == "Re: Anfrage Termin" and "danke" in payload["body"]


def test_draft_threads_on_the_original_message_id(config):
    rec = record(1, "Anfrage Termin")
    rec["message_id"] = "<orig-1@example.org>"
    worker = StubWorker(scan=scan_response([rec]), draft={"ok": True, "errors": [], "account": "work", "folder": "Drafts"})
    svc = service(config, worker)
    svc.refresh(True, "console")
    ref = first_ref(svc)
    write_draft(config, ref)
    text, error = svc.command(parse_mail_command(f"mail draft {ref}"))
    assert not error
    [(_, payload)] = [c for c in worker.calls if c[0] == "draft"]
    assert payload["in_reply_to"] == "<orig-1@example.org>"


@pytest.mark.parametrize("message_id", [None, "no-brackets@example.org", "<a@x> <b@y>", "<bad id@x>",
                                        "<" + "a" * 300 + "@x>", 42])
def test_draft_without_a_usable_message_id_sends_no_in_reply_to(config, message_id):
    # An old worker delivers no id, a hostile one could deliver anything: the cache must not pass it on.
    rec = record(1, "Anfrage Termin")
    rec["message_id"] = message_id
    worker = StubWorker(scan=scan_response([rec]), draft={"ok": True, "errors": [], "account": "work", "folder": "Drafts"})
    svc = service(config, worker)
    svc.refresh(True, "console")
    ref = first_ref(svc)
    write_draft(config, ref)
    text, error = svc.command(parse_mail_command(f"mail draft {ref}"))
    assert not error
    [(_, payload)] = [c for c in worker.calls if c[0] == "draft"]
    assert "in_reply_to" not in payload


def test_draft_refuses_a_symlink_out_of_the_vault(config, tmp_path):
    worker = StubWorker(scan=scan_response([record(1, "Anfrage")]), draft={"ok": True})
    svc = service(config, worker)
    svc.refresh(True, "console")
    ref = first_ref(svc)
    outside = tmp_path / "outside.md"
    outside.write_text("secret")
    folder = Path(config.vault_path) / "outputs" / "drafts"
    folder.mkdir(parents=True)
    (folder / f"{ref}.md").symlink_to(outside)
    text, error = svc.command(parse_mail_command(f"mail draft {ref}"))
    assert error and "regular file" in text
    assert not any(c == "draft" for c, _ in worker.calls)


def test_draft_reports_worker_refusals(config):
    worker = StubWorker(scan=scan_response([record(1, "Anfrage")]),
                        draft={"ok": False, "errors": [{"code": "append_disabled"}]})
    svc = service(config, worker)
    svc.refresh(True, "console")
    ref = first_ref(svc)
    write_draft(config, ref)
    text, error = svc.command(parse_mail_command(f"mail draft {ref}"))
    assert error and "allow_draft_append" in text
    worker.draft_result = WorkerError("timeout")
    text, error = svc.command(parse_mail_command(f"mail draft {ref}"))
    assert error and "timeout" in text


def test_draft_needs_full_mode_on_telegram(config, monkeypatch):
    monkeypatch.setenv("PA_MAIL_TELEGRAM", "subjects")
    svc = service(Config.from_env(), StubWorker(scan=scan_response([record(1, "x")])))
    text, error = svc.command(parse_mail_command("mail draft abcdef"), "telegram")
    assert "PA_MAIL_TELEGRAM=full" in text


@pytest.mark.parametrize("mode", ["subjects", "full"])
def test_trust_never_runs_over_telegram(config, monkeypatch, mode):
    """Review C2-05: confirming a bank account is a payment decision. Even with PA_MAIL_TELEGRAM=full a Telegram
    message must not confirm it, and nothing may be written to the payee store."""
    monkeypatch.setenv("PA_MAIL_TELEGRAM", mode)
    cfg = Config.from_env()
    worker = StubWorker(scan=scan_response([record(1, "Rechnung", sender="bill@shop.example")]),
                        body=body(f"IBAN {IBAN_A}"))
    svc = service(cfg, worker)
    svc.refresh(True, "console")
    ref = first_ref(svc)
    text, error = svc.command(parse_mail_command(f"mail trust {ref}"), "telegram")
    assert "terminal or the app only" in text and "1 bank account" not in text
    assert [c.status for c in PayeeStore(cfg.state_dir).check("bill@shop.example", [IBAN_A])] == ["new"]
    shown, _ = svc.command(parse_mail_command(f"mail show {ref}"))
    assert "known for this sender" not in shown
    text, error = svc.command(parse_mail_command(f"mail trust {ref}"))
    assert not error and "1 bank account" in text


def test_telegram_usage_line_does_not_offer_trust(config, monkeypatch):
    monkeypatch.setenv("PA_MAIL_TELEGRAM", "full")
    svc = service(Config.from_env(), StubWorker(scan=scan_response([record(1, "x")])))
    usage, _ = svc.command(parse_mail_command("mail draft nothex"), "telegram")
    assert "mail draft <id>" in usage and "trust" not in usage
    usage, _ = svc.command(parse_mail_command("mail draft nothex"), "console")
    assert "mail trust <id>" in usage


@pytest.mark.parametrize("text,kind", [
    ("mail draft a1b2c3", "mail_draft"), ("mail entwurf a1b2c3", "mail_draft"), ("mail trust a1b2c3", "mail_trust"),
    ("mail draft nothex", "mail_usage"), ("!mail draft a1b2c3", None),
])
def test_parse_new_commands(text, kind):
    command = parse_mail_command(text)
    assert (command.kind if command else None) == kind


# --- brief -----------------------------------------------------------------------------------------


def test_brief_mail_summary_from_the_cache_only(config):
    from personal_agent.brief import mail_summary

    assert mail_summary(config, NOW) == ""  # nothing cached yet
    svc = service(config, StubWorker(scan=scan_response([record(1, "Mahnung"), record(2, "Rechnung 3"),
                                                         record(3, "gelesen", seen=True)])))
    svc.refresh(True, "console")
    line = mail_summary(config, NOW)
    assert line.startswith("deadline/legal 1, invoice/payment 1 unread (as of 09:00)")  # cache age (T-16)
    assert "(as of 28.10. 09:00)" in mail_summary(config, NOW + 86400)  # another day: with the date


def test_brief_mail_summary_names_a_dead_login(config):
    from personal_agent.brief import mail_summary

    service(config, StubWorker(scan=scan_response([], error="auth"))).refresh(True, "console")
    assert "login failed" in mail_summary(config, NOW)


# --- search (Mail-Hub 04.12.2026: read path for other sessions until the MCP server exists) ---------------


def multi_scan(records_by_account):
    accounts = []
    for name, records in records_by_account.items():
        folder = {"uidvalidity": 7, "uidnext": 99, "messages": len(records), "unseen": 0, "records": records}
        accounts.append({"name": name, "error": None, "folders": {"INBOX": folder}})
    return {"ok": True, "errors": [], "accounts": accounts}


@pytest.mark.parametrize("text,kind,arg", [
    ("mail search TF Bank", "mail_search", "TF Bank"), ("mail suche  tf   bank ", "mail_search", "tf bank"),
    ("mail search x", "mail_usage", ""), ("mail search", "mail_usage", ""),
    ("mail search " + "a" * 65, "mail_usage", ""), ("!mail search tf", None, None),
])
def test_parse_search(text, kind, arg):
    command = parse_mail_command(text)
    assert (command.kind if command else None) == kind
    if command and arg is not None and kind == "mail_search":
        assert command.arg == arg


def test_search_finds_sender_name_address_and_subject_in_every_account(config):
    scan = multi_scan({
        "webde1": [record(1, "Ihre Kreditkartenabrechnung", sender="service@tfbank.de", name="TF Bank",
                          date=NOW - 7200),
                   record(2, "Hallo", sender="bob@example.org", name="Bob")],
        "webde2": [record(3, "Frage zu TF BANK Karte", sender="carol@example.org", name="Carol", date=NOW - 60),
                   record(4, "Rechnung", sender="noreply@tfbank.de", name="", date=NOW - 3600)],
    })
    svc = service(config, StubWorker(scan=scan))
    svc.refresh(True, "console")
    text, error = svc.command(parse_mail_command("mail search tf bank"))
    assert not error
    assert '"tf bank"' in text and "2 found" in text  # name and subject, case-insensitive
    lines = [line for line in text.splitlines() if line.startswith("  ")]
    assert "webde2" in lines[0] and "Carol" in lines[0]  # newest first
    assert "webde1" in lines[1] and "TF Bank" in lines[1]
    text, _ = svc.command(parse_mail_command("mail search tfbank.de"))
    assert "2 found" in text  # the address counts too
    assert "Bob" not in text and "mail show <id>" in text


def test_search_without_hits_names_the_window(config):
    svc = service(config, StubWorker(scan=scan_response([record(1, "Hallo")])))
    svc.refresh(True, "console")
    text, error = svc.command(parse_mail_command("mail search tf bank"))
    assert not error and "0 found" in text and "PA_MAIL_DAYS" in text


def test_search_cleans_third_party_text(config):
    svc = service(config, StubWorker(scan=scan_response([record(1, "TF Bank\x1b[31m rot\nzweite Zeile")])))
    svc.refresh(True, "console")
    text, _ = svc.command(parse_mail_command("mail search tf bank"))
    assert "\x1b" not in text and "zweite Zeile" in text.splitlines()[1]


def test_search_over_telegram_needs_full_mode_and_masks_codes(config, monkeypatch):
    monkeypatch.setenv("PA_MAIL_TELEGRAM", "subjects")
    svc = service(Config.from_env(), StubWorker(scan=scan_response([record(1, "TF Bank Code 482913")])))
    svc.refresh(True, "console")
    text, _ = svc.command(parse_mail_command("mail search tf bank"), "telegram")
    assert "PA_MAIL_TELEGRAM=full" in text
    monkeypatch.setenv("PA_MAIL_TELEGRAM", "full")
    svc = service(Config.from_env(), StubWorker(scan=scan_response([record(1, "TF Bank Code 482913")])))
    svc.refresh(True, "console")
    text, _ = svc.command(parse_mail_command("mail search tf bank"), "telegram")
    assert "1 found" in text and "482913" not in text


def test_cli_mail_list_search_show_read_the_cache(config, capsys):
    from personal_agent.cli import main

    now = time.time()
    svc = service(config, StubWorker(scan=scan_response([record(1, "Kreditkarte TF Bank", date=now - 60)])),
                  clock=time.time)
    svc.refresh(True, "console")
    ref = first_ref(svc)
    assert main(["mail", "search", "tf", "bank"]) == 0
    out = capsys.readouterr().out
    assert "1 found" in out and ref in out
    assert main(["mail", "list"]) == 0
    assert ref in capsys.readouterr().out
    assert main(["mail", "search", "x"]) == 2
    assert main(["mail", "show", "nothex"]) == 2
    assert "six hex" in capsys.readouterr().out


# --- a refused login is not retried until the connector file changes (Marco 04.12.2026 10:57) -------------


class SequenceWorker(StubWorker):
    def __init__(self, scans):
        super().__init__()
        self.scans = list(scans)

    def call(self, command, payload, timeout_s=None):
        if command == "describe":  # names the accounts in notes (no login)
            return {"accounts": [{"name": "webde1", "address": "first@mail.example"}, {"name": "webde2"}]}
        self.calls.append((command, payload))
        assert command == "scan"
        return self.scans.pop(0)


def test_refused_login_pauses_the_account_until_the_config_file_changes(config):
    clock = [NOW]
    good = multi_scan({"webde1": [record(1, "x")], "webde2": [record(2, "y")]})
    refused = multi_scan({"webde1": [], "webde2": [record(2, "y")]})
    refused["accounts"][0]["error"] = "auth"
    only_two = multi_scan({"webde2": [record(2, "y")]})
    both_again = multi_scan({"webde1": [record(1, "x")], "webde2": [record(2, "y")]})
    worker = SequenceWorker([good, refused, only_two, both_again])
    svc = service(config, worker, clock=lambda: clock[0])
    svc.refresh(True, "console")
    clock[0] += 120
    _, note = svc.refresh(True, "console")
    assert "login refused for first@mail.example" in note and "renewed" in note  # by address (bb64)
    clock[0] += 120
    _, note = svc.refresh(True, "console")
    assert worker.calls[-1][1]["accounts"] == ["webde2"]  # webde1 is not tried again
    assert "paused until the mail config file is renewed" in note
    os.utime(config.mail_config, ns=(1, 1))  # the person renews the file
    clock[0] += 120
    _, note = svc.refresh(True, "console")
    assert "accounts" not in worker.calls[-1][1] and note == ""
    assert svc.cache.paused(__import__("personal_agent.mail", fromlist=["x"]).config_stamp(config.mail_config)) == []


def test_all_accounts_paused_means_no_worker_start(config):
    clock = [NOW]
    refused = multi_scan({"webde1": []})
    refused["accounts"][0]["error"] = "auth"
    worker = SequenceWorker([multi_scan({"webde1": [record(1, "x")]}), refused])
    svc = service(config, worker, clock=lambda: clock[0])
    svc.refresh(True, "console")
    clock[0] += 120
    svc.refresh(True, "console")
    clock[0] += 120
    view, note = svc.refresh(True, "console")
    assert len(worker.calls) == 2 and "paused" in note
    assert view.accounts[0].name == "webde1"


def test_pause_survives_a_corrupt_stamp_in_the_cache(config):
    from personal_agent.mail import validate_cache
    data = {"version": 1, "accounts": {}, "limits": {"paused": {"webde1": "1:2:3:4", "bad name": "1:2:3:4",
                                                               "webde2": "../x", "webde3": 5}}}
    assert validate_cache(data)["limits"]["paused"] == {"webde1": "1:2:3:4"}


def test_a_pause_holds_even_when_the_cache_does_not_know_the_account(config):
    from personal_agent.mail import config_stamp

    stamp = config_stamp(config.mail_config)

    class DescribeWorker(SequenceWorker):
        def call(self, command, payload, timeout_s=None):
            if command == "describe":
                self.calls.append((command, payload))
                return {"ok": True, "errors": [], "accounts": [{"name": n} for n in ("webde1", "webde3")]}
            return super().call(command, payload, timeout_s)

    worker = DescribeWorker([multi_scan({"webde1": [record(1, "x")]})])
    svc = service(config, worker)
    svc.cache.record_logins({"accounts": [{"name": "webde3", "error": "auth"}]}, stamp)  # seen by another check
    view, note = svc.refresh(True, "console")
    assert [c[0] for c in worker.calls] == ["describe", "scan"]
    assert worker.calls[1][1]["accounts"] == ["webde1"] and "webde3" in note


# --- sort dry run (Mail-Hub stage 2: Marco checks the rules before anything moves in web.de) ----------------


@pytest.mark.parametrize("category,address,keep,expected", [
    ("payment", "noreply@bank.example", (), "flag"), ("deadline", None, (), "flag"),
    ("request", "bob@example.org", (), "flag"), ("call", "x@y.example", ("@y.example",), "flag"),
    ("automated", "news@shop.example", (), "later"),
    ("automated", "Me@Own.Example", ("me@own.example",), "keep"),
    ("automated", "alerts@own.example", ("@own.example",), "keep"),
    ("automated", "alerts@sub.own.example", ("@own.example",), "later"),  # a subdomain is not the domain
    ("automated", None, ("@own.example",), "later"), ("other", "bob@example.org", (), "keep"),
])
def test_sort_action(category, address, keep, expected):
    from personal_agent.mailtriage import sort_action
    assert sort_action(category, address, keep) == expected


def test_keep_senders_from_env(config, monkeypatch):
    from personal_agent.config import ConfigError
    monkeypatch.setenv("PA_MAIL_KEEP_SENDERS", " Me@Own.Example, @Family.Example ,me@own.example,")
    assert Config.from_env().mail_keep_senders == ("me@own.example", "@family.example")
    for bad in ("own.example", "a@b", "@", "x@y.example,../z", ",".join(f"u{i}@x.example" for i in range(51))):
        monkeypatch.setenv("PA_MAIL_KEEP_SENDERS", bad)
        with pytest.raises(ConfigError):
            Config.from_env()


def test_keep_subjects_from_env_and_rule(config, monkeypatch):
    from personal_agent.config import ConfigError
    from personal_agent.mailtriage import sort_action
    monkeypatch.setenv("PA_MAIL_KEEP_SUBJECTS", " [Server Alert] , [server alert],[Backup] ")
    assert Config.from_env().mail_keep_subjects == ("[server alert]", "[backup]")
    for bad in ("ab", "x" * 61, "a\x07bc", ",".join(f"mark{i}" for i in range(21))):
        monkeypatch.setenv("PA_MAIL_KEEP_SUBJECTS", bad)
        with pytest.raises(ConfigError):
            Config.from_env()
    marks = ("[server alert]",)
    assert sort_action("automated", "bot@host.example", (), "[SERVER ALERT] disk full", marks) == "keep"
    assert sort_action("automated", "bot@host.example", (), "Weekly digest", marks) == "later"
    assert sort_action("payment", "bot@host.example", (), "[Server Alert] invoice", marks) == "flag"


def test_sort_plan_keeps_marked_subjects_in_the_inbox(config, monkeypatch):
    before = service(Config.from_env(), StubWorker(scan=sort_scan())).sort_preview(force=True)[0]
    assert "webde1: flag 2 · later 3 · keep 0" in before
    monkeypatch.setenv("PA_MAIL_KEEP_SUBJECTS", "neue angebote")
    text = service(Config.from_env(), StubWorker(scan=sort_scan())).sort_preview(force=True)[0]
    assert "webde1: flag 2 · later 2 · keep 1" in text  # "Neue Angebote" stays, the other newsletter goes


def sort_scan():
    scan = multi_scan({
        "webde1": [record(1, "Newsletter Dezember", sender="news@shop.example", name="Shop", lst=True),
                   record(2, "Neue Angebote", sender="news@shop.example", name="Shop", lst=True),
                   record(3, "Systemmeldung", sender="me@own.example", name="Ich", lst=True),
                   record(4, "Mahnung zur Rechnung 4711", sender="bill@shop.example", name="Shop Billing",
                          date=NOW - 60),
                   record(7, "Ihr Verification Code ist 303047", sender="noreply@host.example", name="Host")],
        "webde2": [record(5, "Hallo", sender="bob@example.org", name="Bob")],
    })
    scan["accounts"][1]["folders"]["Spam"] = {"uidvalidity": 3, "uidnext": 9, "messages": 1, "unseen": 1,
                                              "records": [record(6, "Gewinn!", sender="spam@x.example", lst=True)]}
    return scan


def test_sort_preview_counts_names_senders_and_changes_nothing(config, monkeypatch):
    monkeypatch.setenv("PA_MAIL_KEEP_SENDERS", "me@own.example")
    worker = StubWorker(scan=sort_scan())
    svc = service(Config.from_env(), worker)
    text = svc.sort_preview(force=True)[0]
    assert "nothing was changed" in text.splitlines()[0]
    assert "webde1: flag 2 · later 2 · keep 1" in text
    assert "303047" not in text  # the list gets passed on, so codes are masked on the console too
    assert "webde2: flag 0 · later 0 · keep 1" in text
    assert "    2  news@shop.example" in text  # sender totals point at a wrong rule
    assert "me@own.example" not in text and "spam@x.example" not in text  # kept sender, Spam folder left alone
    flagged = text.split("Would be flagged to look at (a flag is no sign of trust):")[1]
    assert "Shop Billing" in flagged and "Bob" not in flagged
    assert [command for command, _ in worker.calls if command != "describe"] == ["scan"]  # read only, no login


class AddressWorker(StubWorker):
    def call(self, command, payload, timeout_s=None):
        if command == "describe":
            self.calls.append((command, payload))
            return {"accounts": [{"name": "webde1", "address": "first@mail.example"}, {"name": "webde2"}]}
        return super().call(command, payload, timeout_s)


def test_accounts_are_named_by_their_address_on_the_console(config):
    worker = AddressWorker(scan=sort_scan())
    svc = service(config, worker)
    preview = svc.sort_preview(force=True)[0]
    assert "first@mail.example: flag 2" in preview and "webde1" not in preview
    assert "webde2: flag 0" in preview  # no address configured: the name stays
    overview, _ = svc.command(parse_mail_command("mail"))
    assert "first@mail.example · INBOX" in overview
    assert sum(1 for command, _ in worker.calls if command == "describe") == 1  # once per config state


def test_cli_mail_sort_is_off_until_switched_on(config, capsys):
    from personal_agent.cli import main

    svc = service(config, StubWorker(scan=sort_scan()), clock=time.time)
    svc.refresh(True, "console")
    assert main(["mail", "sort"]) == 1
    assert "PA_MAIL_SORT=on" in capsys.readouterr().out
    assert main(["mail", "sort", "--dry-run"]) == 0
    assert "nothing was changed" in capsys.readouterr().out
    log = config.state_dir / "mail-sort-log.json"
    log.write_text("{broken")
    os.chmod(log, 0o600)
    assert main(["mail", "sort", "--dry-run"]) == 1  # the real run would refuse as well
    log.unlink()
    assert main(["mail", "undo"]) == 1
    assert "nothing to undo" in capsys.readouterr().out
    assert main(["mail", "undo", "xyz"]) == 1
    assert "six hex" in capsys.readouterr().out


class SortWorker(StubWorker):
    """Answers scan from sort_scan() and sort/unsort from scripted answers (default: all done)."""

    def __init__(self, sort_answers=None, unsort_answers=None, sortable=("webde1", "webde2")):
        super().__init__(scan=sort_scan())
        self.sort_answers = list(sort_answers or [])
        self.unsort_answers = list(unsort_answers or [])
        self.sortable = sortable

    def call(self, command, payload, timeout_s=None):
        if command == "describe":
            self.calls.append((command, payload))
            return {"accounts": [{"name": n, "allow_sort": n in self.sortable} for n in ("webde1", "webde2")]}
        if command == "sort":
            self.calls.append((command, payload))
            if self.sort_answers:
                return self.sort_answers.pop(0)
            moved = [[u, 100 + u] for u in payload["later"]]
            return {"ok": True, "errors": [], "account": payload["account"], "folder": "Später",
                    "flagged": payload["flag"], "moved": moved, "later_uidvalidity": 555, "skipped": 0}
        if command == "unsort":
            self.calls.append((command, payload))
            if self.unsort_answers:
                return self.unsort_answers.pop(0)
            return {"ok": True, "errors": [], "returned": [[u, 200 + u] for u in payload.get("back", [])],
                    "unflagged": payload.get("unflag", []), "skipped": 0}
        return super().call(command, payload, timeout_s)


def sort_service(config, monkeypatch, worker):
    monkeypatch.setenv("PA_MAIL_SORT", "on")
    monkeypatch.setenv("PA_MAIL_KEEP_SENDERS", "me@own.example")
    return service(Config.from_env(), worker)


def test_sort_apply_sends_the_plan_logs_every_change_and_undo_reverses_it(config, monkeypatch):
    worker = SortWorker()
    svc = sort_service(config, monkeypatch, worker)
    text, error = svc.sort_apply(force=True)
    assert not error
    sorts = [payload for command, payload in worker.calls if command == "sort"]
    assert [p["account"] for p in sorts] == ["webde1"]  # webde2 has nothing to sort
    assert sorts[0]["flag"] == [4, 7] and sorts[0]["later"] == [1, 2]  # the kept sender (3) is not sent
    assert sorts[0]["uidvalidity"] == 7
    run = text.splitlines()[0].split()[2]
    assert "webde1: flagged 2 · moved 2 to Später · skipped 0" in text and f"mail undo {run}" in text
    log = svc._load_sort_state()[0]
    assert len(log) == 1 and log[0]["moved"] == [[1, 101], [2, 102]] and log[0]["later_uidvalidity"] == 555
    assert oct(os.stat(config.state_dir / "mail-sort-log.json").st_mode & 0o777) == "0o600"

    text, error = svc.sort_undo()
    assert not error and "back in INBOX 2 · flag removed 2" in text
    unsort = [payload for command, payload in worker.calls if command == "unsort"][0]
    assert unsort["back"] == [101, 102] and unsort["later_uidvalidity"] == 555 and unsort["folder"] == "Später"
    assert unsort["unflag"] == [4, 7] and unsort["uidvalidity"] == 7
    assert svc._load_sort_state()[0][0]["undone"] is True
    text, error = svc.sort_undo()
    assert error and "nothing to undo" in text


def test_sort_keeps_partial_results(config, monkeypatch):
    partial = {"ok": False, "errors": [{"account": "webde1", "code": "protocol"}], "account": "webde1",
               "folder": "Später", "flagged": [4], "moved": [[1, None]], "later_uidvalidity": None, "skipped": 0,
               "code": "protocol"}
    worker = SortWorker(sort_answers=[partial])
    svc = sort_service(config, monkeypatch, worker)
    text, error = svc.sort_apply(force=True)
    assert error and "flagged 1 · moved 1" in text and "stopped: protocol" in text
    assert "without a new UID" in text
    entry = svc._load_sort_state()[0][0]
    assert entry["flagged"] == [4] and entry["moved"] == [[1, None]]
    text, error = svc.sort_undo()
    unsort = [payload for command, payload in worker.calls if command == "unsort"][0]
    assert "back" not in unsort and unsort["unflag"] == [4]  # a move without a new UID cannot be undone
    assert "by hand" in text


def test_undo_that_stops_halfway_can_run_again(config, monkeypatch):
    half = {"ok": False, "errors": [{"account": "webde1", "code": "timeout"}], "returned": [[101, 201]],
            "unflagged": [], "skipped": 0, "code": "timeout", "back_code": "timeout", "unflag_code": "timeout"}
    worker = SortWorker(unsort_answers=[half])
    svc = sort_service(config, monkeypatch, worker)
    svc.sort_apply(force=True)
    text, error = svc.sort_undo()
    assert error and "back in INBOX 1" in text and "again" in text
    entry = svc._load_sort_state()[0][0]
    assert entry["undone"] is False and entry["moved"] == [[2, 102]] and entry["flagged"] == [4, 7]
    text, error = svc.sort_undo()
    assert not error and svc._load_sort_state()[0][0]["undone"] is True
    second = [payload for command, payload in worker.calls if command == "unsort"][1]
    assert second["back"] == [102]


def test_undo_is_done_when_only_mails_changed_since_are_left(config, monkeypatch):
    """Moved on or unflagged by the person: the worker went through, and the run must not come up again."""
    passed = {"ok": True, "errors": [], "returned": [[101, 201]], "unflagged": [4], "skipped": 2, "code": None,
              "back_code": "ok", "unflag_code": "ok"}
    worker = SortWorker(unsort_answers=[passed])
    svc = sort_service(config, monkeypatch, worker)
    svc.sort_apply(force=True)
    text, error = svc.sort_undo()
    assert not error and "back in INBOX 1 · flag removed 1" in text
    assert "2 changed since then and left as they are" in text
    entry = svc._load_sort_state()[0][0]
    assert entry["undone"] is True and entry["moved"] == [] and entry["flagged"] == []
    text, error = svc.sort_undo()
    assert error and "nothing to undo" in text


def test_a_side_the_worker_did_not_finish_stays_open_next_to_a_finished_one(config, monkeypatch):
    half = {"ok": False, "errors": [{"account": "webde1", "code": "timeout"}], "returned": [], "unflagged": [4],
            "skipped": 1, "code": "timeout", "back_code": "timeout", "unflag_code": "ok"}
    svc = sort_service(config, monkeypatch, SortWorker(unsort_answers=[half]))
    svc.sort_apply(force=True)
    _, error = svc.sort_undo()
    entry = svc._load_sort_state()[0][0]
    assert error and entry["undone"] is False and entry["moved"] == [[1, 101], [2, 102]] and entry["flagged"] == []


def test_nothing_is_sorted_when_the_undo_log_cannot_be_saved(config, monkeypatch):
    worker = SortWorker()
    svc = sort_service(config, monkeypatch, worker)
    monkeypatch.setattr(svc, "_save_sort_state", lambda entries, handled: False)
    text, error = svc.sort_apply(force=True)
    assert error and "webde1: not sorted (the undo log cannot be saved)" in text and "Undo:" not in text
    assert not any(command == "sort" for command, _ in worker.calls)


def test_undo_says_when_its_result_could_not_be_saved(config, monkeypatch):
    svc = sort_service(config, monkeypatch, SortWorker())
    svc.sort_apply(force=True)
    monkeypatch.setattr(svc, "_save_sort_state", lambda entries, handled: False)
    text, error = svc.sort_undo()
    assert error and "back in INBOX 2" in text and "WARNING: the undo log could not be saved" in text


def test_sort_log_drops_damaged_entries(config, monkeypatch):
    from personal_agent.statefiles import write_private_json
    good = {"id": "a1b2c3", "at": NOW, "account": "webde1", "folder": "Später", "uidvalidity": 7,
            "later_uidvalidity": 5, "flagged": [1], "moved": [[2, 3]], "undone": False}
    bad = [dict(good, id="../x"), dict(good, account="Bad Name"), dict(good, moved=[[2, "3"]]),
           dict(good, flagged=[0]), dict(good, uidvalidity=True), "text"]
    write_private_json(config.state_dir, "mail-sort-log.json", {"version": 1, "runs": bad + [good]})
    svc = sort_service(config, monkeypatch, SortWorker())
    assert [e["id"] for e in svc._load_sort_state()[0]] == ["a1b2c3"]


def test_sort_apply_is_off_without_the_switch(config):
    worker = SortWorker()
    text, error = service(config, worker).sort_apply(force=True)
    assert error and "PA_MAIL_SORT=on" in text and worker.calls == []


def test_sort_never_logs_in_to_a_paused_account(config, monkeypatch):
    from personal_agent.mail import config_stamp

    worker = SortWorker()
    svc = sort_service(config, monkeypatch, worker)
    svc.refresh(True, "console")
    svc.cache.record_logins({"accounts": [{"name": "webde1", "error": "auth"}]}, config_stamp(config.mail_config))
    text, error = svc.sort_apply()
    assert "webde1: paused" in text and "Nothing to sort" in text
    assert not any(command == "sort" for command, _ in worker.calls)



# --- after the independent review (04.12.): pause, pending entries, decided mails, damaged log -------------


def test_a_second_run_leaves_decided_and_undone_mails_alone(config, monkeypatch):
    worker = SortWorker()
    svc = sort_service(config, monkeypatch, worker)
    svc.sort_apply(force=True)
    svc.sort_undo()
    text, error = svc.sort_apply()  # same cache: the mails 1, 2, 4, 7 were decided once
    assert not error and "Nothing to sort" in text
    assert sum(1 for command, _ in worker.calls if command == "sort") == 1
    handled = svc._load_sort_state()[1]["webde1"]
    assert handled["uidvalidity"] == 7 and set(handled["uids"]) >= {1, 2, 4, 7, 301, 302}  # 301/302: back in INBOX
    assert "nothing was changed" in svc.sort_preview()[0] and "Would be flagged" not in svc.sort_preview()[0]


@pytest.mark.parametrize("code", ["timeout", "no_answer"])
def test_no_answer_from_the_worker_leaves_a_pending_entry_for_a_hand_check(config, monkeypatch, code):
    class DeadWorker(SortWorker):
        def call(self, command, payload, timeout_s=None):
            if command == "sort":
                raise WorkerError(code)
            return super().call(command, payload, timeout_s)

    svc = sort_service(config, monkeypatch, DeadWorker())
    text, error = svc.sort_apply(force=True)
    assert error and "check the flags in INBOX and the sort folder by hand" in text
    assert svc._load_sort_state()[0][0]["pending"] is True
    text, error = svc.sort_undo()
    assert error and "by hand" in text and svc._load_sort_state()[0][0]["undone"] is True


def test_a_damaged_undo_log_stops_sorting_and_is_never_overwritten(config, monkeypatch):
    path = config.state_dir / "mail-sort-log.json"
    path.write_text("{not json")
    os.chmod(path, 0o600)
    worker = SortWorker()
    svc = sort_service(config, monkeypatch, worker)
    text, error = svc.sort_apply(force=True)
    assert error and "cannot be read" in text and path.read_text() == "{not json"
    assert not any(command == "sort" for command, _ in worker.calls)
    text, error = svc.sort_undo()
    assert error and "cannot be read" in text


def test_undo_show_and_draft_never_log_in_to_a_paused_account(config, monkeypatch):
    from personal_agent.mail import config_stamp

    worker = SortWorker()
    svc = sort_service(config, monkeypatch, worker)
    svc.sort_apply(force=True)
    ref = svc.cache.load().messages()[0].ref
    svc.cache.record_logins({"accounts": [{"name": "webde1", "error": "auth"}]}, config_stamp(config.mail_config))
    text, error = svc.sort_undo()
    assert error and "paused" in text
    text, error = svc.command(parse_mail_command(f"mail show {ref}"))
    assert error and "paused" in text
    write_draft(config, ref)
    text, error = svc.command(parse_mail_command(f"mail draft {ref}"))
    assert error and "paused" in text
    assert not any(command in ("unsort", "bodies", "draft") for command, _ in worker.calls)


def test_a_refused_login_while_reading_a_mail_pauses_the_account(config):
    worker = StubWorker(scan=scan_response([record(1, "Hallo")]), body={"error": "auth"})
    svc = service(config, worker)
    svc.refresh(True, "console")
    ref = first_ref(svc)
    text, error = svc.command(parse_mail_command(f"mail show {ref}"))
    assert error and "paused" in text
    from personal_agent.mail import config_stamp
    assert svc.cache.paused(config_stamp(config.mail_config)) == ["work"]


def test_flags_take_at_most_half_the_places_of_a_run(config, monkeypatch):
    import personal_agent.mail as mail_module

    monkeypatch.setattr(mail_module, "SORT_MAX", 6)
    monkeypatch.setattr(mail_module, "SORT_FLAG_MAX", 3)
    worker = SortWorker()
    worker.scan = multi_scan({"webde1": [record(i, f"Rechnung {i}") for i in range(1, 9)]
                              + [record(i, "Newsletter", lst=True) for i in range(9, 17)]})
    svc = sort_service(config, monkeypatch, worker)
    text, _ = svc.sort_apply(force=True)
    sent = [payload for command, payload in worker.calls if command == "sort"][0]
    assert len(sent["flag"]) == 3 and len(sent["later"]) == 3 and "10 wait for the next run" in text


def test_undo_closes_a_side_that_cannot_come_back_and_says_so(config, monkeypatch):
    stale = {"ok": False, "errors": [{"account": "webde1", "code": "stale"}], "returned": [], "unflagged": [4, 7],
             "skipped": 0, "code": "stale", "back_code": "stale", "unflag_code": "ok"}
    svc = sort_service(config, monkeypatch, SortWorker(unsort_answers=[stale]))
    svc.sort_apply(force=True)
    text, error = svc.sort_undo()
    assert error and "flag removed 2" in text and "2 cannot come back automatically" in text and "by hand" in text
    assert svc._load_sort_state()[0][0]["undone"] is True  # not offered again and again


def test_unknown_origins_in_the_cache_still_count():
    from personal_agent.mail import validate_cache

    data = validate_cache({"version": 1, "limits": {"spawns": [[NOW, "future"], [NOW, "mcp"], [NOW, 5]]}})
    assert data["limits"]["spawns"] == [[NOW, "console"], [NOW, "mcp"]]  # review M1: never dropped


# --- MB474 (04.12.): only accounts with allow_sort, only the last PA_MAIL_SORT_DAYS days, own share ---------


def test_sort_never_logs_in_to_an_account_without_allow_sort(config, monkeypatch):
    worker = SortWorker(sortable=("webde2",))
    svc = sort_service(config, monkeypatch, worker)
    text, error = svc.sort_apply(force=True, origin="sort")
    assert not error and "Nothing to sort" in text
    assert not any(command == "sort" for command, _ in worker.calls)
    spawns = json.loads((config.state_dir / "mail-cache.json").read_text())["limits"]["spawns"]
    assert [origin for _, origin in spawns] == ["sort"]  # the refresh counted in the sort share
    preview = svc.sort_preview()[0]
    assert "webde1: flag 2 · later 2 · keep 1 · only shown (no allow_sort)" in preview
    assert "webde2: flag 0 · later 0 · keep 1\n" in preview


def test_sort_without_account_settings_changes_nothing(config, monkeypatch):
    class NoDescribe(SortWorker):
        def call(self, command, payload, timeout_s=None):
            if command == "describe":
                raise WorkerError("timeout")
            return super().call(command, payload, timeout_s)

    worker = NoDescribe()
    text, error = sort_service(config, monkeypatch, worker).sort_apply(force=True)
    assert error and "account settings could not be read" in text
    assert not any(command == "sort" for command, _ in worker.calls)


def test_sort_leaves_older_mail_and_mail_without_date_alone(config, monkeypatch):
    worker = SortWorker()
    worker.scan = multi_scan({"webde1": [
        record(1, "Newsletter alt", sender="news@shop.example", lst=True, date=NOW - 8 * 86400),
        record(2, "Mahnung ohne Datum", sender="bill@shop.example", date=None),
        record(3, "Newsletter neu", sender="news@shop.example", lst=True, date=NOW - 6 * 86400)]})
    svc = sort_service(config, monkeypatch, worker)
    assert "last 7 days" in svc.sort_preview(force=True)[0].splitlines()[0]
    svc.sort_apply(force=True)
    sent = [payload for command, payload in worker.calls if command == "sort"]
    assert len(sent) == 1 and sent[0]["later"] == [3] and sent[0]["flag"] == []
    for bad in ("0", "61", "x"):
        monkeypatch.setenv("PA_MAIL_SORT_DAYS", bad)
        with pytest.raises(ConfigError):
            Config.from_env()
    monkeypatch.setenv("PA_MAIL_SORT_DAYS", "30")
    assert Config.from_env().mail_sort_days == 30


class BacklogWorker(SortWorker):
    """SortWorker plus a backlog answer for webde1 that follows the worker's protocol."""

    def __init__(self, records, uidvalidity=7, uidnext=50, skip=(), **kw):
        super().__init__(**kw)
        self.records, self.validity, self.uidnext, self.skip = records, uidvalidity, uidnext, set(skip)

    def call(self, command, payload, timeout_s=None):
        if command == "backlog":
            self.calls.append((command, payload))
            uids = sorted(r["uid"] for r in self.records)
            below, above, ceiling = payload.get("below"), payload.get("above"), payload.get("ceiling")
            up = [u for u in uids if above is not None and above < u < ceiling]
            down = [u for u in uids if (below is None or u < below) and (above is None or u <= above)]
            up_asked = up[:payload["limit"]]
            room = payload["limit"] - len(up_asked)
            down_asked = down[-room:] if room else []
            asked = set(up_asked + down_asked)
            return {"ok": True, "errors": [], "account": payload["account"], "code": "ok",
                    "uidvalidity": self.validity, "uidnext": self.uidnext, "older": len(uids),
                    "newest": uids[-1] if uids else 0, "remaining": len(up) + len(down),
                    "asked_up": up_asked[-1] if up_asked else None,
                    "asked_down": down_asked[0] if down_asked else None,
                    "records": [r for r in self.records if r["uid"] in asked and r["uid"] not in self.skip],
                    "skipped": len(asked & self.skip)}
        return super().call(command, payload, timeout_s)


def old_records():
    return [record(10, "Newsletter alt", sender="news@shop.example", lst=True, date=NOW - 40 * 86400),
            record(11, "Mahnung alt", sender="bill@shop.example", date=NOW - 30 * 86400),
            record(12, "Hallo alt", sender="bob@example.org", date=NOW - 20 * 86400),
            record(13, "Rechnung gelesen", sender="bill@shop.example", seen=True, date=NOW - 20 * 86400)]


def backlog_marks(config):
    return json.loads((config.state_dir / "mail-backlog.json").read_text())["accounts"]


def test_backlog_only_touches_sort_accounts_and_stops_when_the_folder_ids_change(config, monkeypatch):
    worker = BacklogWorker(old_records(), sortable=("webde1",))
    svc = sort_service(config, monkeypatch, worker)
    text, error = svc.sort_backlog(dry_run=True)
    assert not error and "webde1: 4 old mails in INBOX, 4 not yet looked at" in text
    assert "flag 1 · later 1 · keep 2" in text and "webde2" not in text  # a read invoice is not flagged again
    assert [p["account"] for c, p in worker.calls if c == "backlog"] == ["webde1"]
    assert all(p["days"] == 7 and p["limit"] == 500 and "below" not in p for c, p in worker.calls if c == "backlog")
    assert not (config.state_dir / "mail-backlog.json").exists()  # the dry run notes nothing
    text, error = svc.sort_backlog(dry_run=False)
    assert not error and "flagged 1 · moved 1" in text and "last batch" in text
    assert backlog_marks(config)["webde1"] == {"uidvalidity": 7, "below": 10, "top": 13, "ceiling": 50}
    assert svc._load_sort_state()[1].get("webde1", {"uids": []})["uids"] == []  # old mail leaves the list (B1)
    spawns = json.loads((config.state_dir / "mail-cache.json").read_text())["limits"]["spawns"]
    assert {origin for _, origin in spawns} == {"backlog"}  # its own share, never the check's (B6)
    worker.validity = 8  # the server renumbered INBOX: the marks mean nothing now
    text, error = svc.sort_backlog(dry_run=False)
    assert error and "ids changed" in text and "--restart" in text
    text, error = svc.sort_backlog(dry_run=False, restart=True)
    assert not error and "Started over" in text and backlog_marks(config)["webde1"]["uidvalidity"] == 8
    sorts = [p for c, p in worker.calls if c == "sort"]
    assert sorts[0]["flag"] == [11] and sorts[0]["later"] == [10]


def test_backlog_takes_mail_that_became_old_later_and_passes_unreadable_mail(config, monkeypatch):
    monkeypatch.setattr("personal_agent.mail.BACKLOG_BATCH", 2)
    monkeypatch.setitem(__import__("personal_agent.mail", fromlist=["SUB_LIMITS"]).SUB_LIMITS, "backlog", 12)  # two runs of small batches; the hourly share is not the point
    worker = BacklogWorker(old_records()[:2], skip=(10,))
    svc = sort_service(config, monkeypatch, worker)
    text, error = svc.sort_backlog(dry_run=False)
    assert not error and "1 could not be read" in text and "last batch" in text
    assert backlog_marks(config)["webde1"]["below"] == 10  # past the unreadable one, never stuck (B3/B4)
    worker.records = old_records()[:2] + [record(30, "Newsletter jetzt alt", sender="news@shop.example", lst=True,
                                                 date=NOW - 9 * 86400)]
    text, error = svc.sort_backlog(dry_run=False)
    assert not error and "moved 1" in text  # uid 30 arrived after the start and is old now (B2)
    assert [p["later"] for c, p in worker.calls if c == "sort"][-1] == [30]
    assert backlog_marks(config)["webde1"]["top"] == 30
    text, error = svc.sort_backlog(dry_run=False)
    assert not error and "nothing left" in text


def test_backlog_keeps_its_mark_when_a_batch_stops(config, monkeypatch):
    stopped = {"ok": False, "errors": [{"account": "webde1", "code": "protocol"}], "account": "webde1",
               "folder": "Später", "flagged": [11], "moved": [], "later_uidvalidity": None, "skipped": 0,
               "code": "protocol"}
    worker = BacklogWorker(old_records(), sort_answers=[stopped], sortable=("webde1",))
    svc = sort_service(config, monkeypatch, worker)
    text, error = svc.sort_backlog(dry_run=False)
    assert error and "stopped" in text and backlog_marks(config) == {}  # the mark did not move
    text, error = svc.sort_backlog(dry_run=False)
    assert not error and [p for c, p in worker.calls if c == "sort"][-1]["flag"] == []  # 11 was decided


def test_backlog_skips_paused_accounts_and_needs_the_switch_for_real(config, monkeypatch):
    from personal_agent.mail import config_stamp

    worker = BacklogWorker(old_records())
    text, error = service(config, worker).sort_backlog(dry_run=False)
    assert error and "PA_MAIL_SORT=on" in text and worker.calls == []
    svc = sort_service(config, monkeypatch, worker)
    svc.cache.record_logins({"accounts": [{"name": "webde1", "error": "auth"}]}, config_stamp(config.mail_config))
    text, error = svc.sort_backlog(dry_run=False)
    assert "webde1: paused" in text and not any(c in ("backlog", "sort") and p.get("account") == "webde1"
                                                for c, p in worker.calls)


def test_a_damaged_backlog_mark_stops_until_restart(config, monkeypatch):
    (config.state_dir / "mail-backlog.json").write_text('{"version": 1, "accounts": {"webde1": {"below": "x"}}}')
    os.chmod(config.state_dir / "mail-backlog.json", 0o600)
    worker = BacklogWorker(old_records())
    svc = sort_service(config, monkeypatch, worker)
    for dry in (True, False):
        text, error = svc.sort_backlog(dry_run=dry)
        assert error and "cannot be read" in text
    assert not any(c == "backlog" for c, _ in worker.calls)
    text, error = svc.sort_backlog(dry_run=False, restart=True)
    assert not error and "Started over" in text
