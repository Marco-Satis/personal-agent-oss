"""PA_MAIL_PUSH=full: urgency from fixed rules, a masked excerpt, and mail text only on your own ntfy topic."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date

import pytest

from personal_agent.mailparse import strip_css
from personal_agent.mailpoll import EXCERPT_CHARS, MailPoller, excerpt, sender_text
from personal_agent.mailtriage import mask_ibans_in, urgency
from personal_agent.notify import mail_notice

TODAY = date(2026, 12, 9)


@pytest.mark.parametrize("subject,text,category,signals,level,reason", [
    ("Rechnung 12", "Bitte zahlen Sie bis zum 11.12.2026.", "payment", [], "now", "11.12."),
    ("Rechnung 12", "Fällig am 18.12.", "payment", [], "soon", "18.12."),
    ("Rechnung 12", "Bitte bis 30.03.2027 zahlen.", "payment", [], "soon", "payment"),
    ("Mahnung", "Bitte reagieren Sie umgehend.", "deadline", [], "now", "umgehend"),
    ("Konto", "Sofort handeln!", "confidential", ["name_domain"], "check", "suspicious"),
    ("Angebot", "Wann passt es Ihnen?", "request", [], "wait", "request"),
    ("Rückruf", "Bitte melden.", "call", [], "soon", "call"),
    ("Jahreswechsel", "bis 05.01.", "other", [], "wait", "other"),
])
def test_urgency_rules(subject, text, category, signals, level, reason):
    assert urgency(subject, text, category, signals, TODAY) == (level, reason)


def test_excerpt_drops_quotes_and_signature_and_masks():
    text = "Hallo Marco,\n> altes Zitat\nIhr Code ist 482913.\nIBAN DE89 3704 0044 0532 0130 00 bitte nutzen.\n--\nSignatur"
    out = excerpt(text, "Ihr Code")
    assert "Zitat" not in out and "Signatur" not in out and "482913" not in out
    assert "DE89 **** 3000" in out and "0532" not in out
    assert excerpt("(could not read this mail)", "x") == ""
    assert len(excerpt("wort " * 500, "x")) <= EXCERPT_CHARS + 2


def test_mask_ibans_leaves_other_text_alone():
    assert mask_ibans_in("Bestellung AB12345678901234567 ist da") == "Bestellung AB12345678901234567 ist da"


class Target:
    def __init__(self, name):
        self.name = name


def test_only_ntfy_gets_the_text():
    build = mail_notice("Neue wichtige Mail", ["– kurz"], ["▸ JETZT", "ganzer Text"])
    assert "ganzer Text" in build(Target("ntfy"))
    assert "ganzer Text" not in build(Target("discord")) and "kurz" in build(Target("discord"))


@dataclass(frozen=True)
class Meta:
    account: str = "work"
    folder: str = "INBOX"
    uidvalidity: int = 1
    uid: int = 1
    subject: str = "Rechnung"
    from_addr: str = "a@example.org"
    from_name: str = "Alice"
    is_list: bool = False
    is_auto: bool = False

    @property
    def key(self):
        return (self.account, self.folder, self.uidvalidity, self.uid)


class Service:
    def __init__(self, items):
        self.items = items

    def previews(self, metas, chars=1500):
        return self.items


class Config:
    language = "de"
    mail_push = "full"
    mail_summary_model = None


def rich(items, *metas):
    poller = MailPoller(Config(), Service(items), None, clock=lambda: 1_796_850_000.0)
    return poller._rich_lines([("work", list(metas))])


def test_rich_lines_put_urgent_mail_first_and_show_the_text():
    later = Meta(uid=1, subject="Angebot Fenster")
    urgent = Meta(uid=2, subject="Mahnung")
    items = {later.key: {"text": "Wann passt es?", "signals": []},
             urgent.key: {"text": "Bitte umgehend zahlen.", "signals": []}}
    lines = rich(items, later, urgent)
    assert lines[1] == "JETZT, umgehend: Alice (example\u2024org) (an work)"
    assert lines[2] == "Mahnung" and "Bitte umgehend zahlen." in lines[3]
    assert any(line.startswith("KANN WARTEN: Alice") for line in lines[4:])
    assert not any(odd in " ".join(lines) for odd in ("▸", "[.]", "<", "[link"))


def test_rich_lines_without_text_still_name_the_mail():
    lines = rich({}, Meta())
    assert len(lines) == 3 and lines[1].startswith("BALD: Alice") and lines[2] == "Rechnung"


@pytest.mark.parametrize("subject,text", [
    ("Ihr Passwort wurde geändert", "Neues Kennzeichen: geheim"),
    ("Willkommen", "Ihr Passwort lautet Xy7!abcd, bitte ändern."),
])
def test_rich_lines_hide_the_text_of_login_mail(subject, text):
    meta = Meta(subject=subject)
    lines = rich({meta.key: {"text": text, "signals": []}}, meta)
    assert lines[3].startswith("(Text hier nicht angezeigt")
    assert "geheim" not in " ".join(lines) and "Xy7" not in " ".join(lines)


NEWSLETTER = """Kim hat dir eine Nachricht geschickt
96
Shop * { mso-line-height-rule: exactly !important; }
td, p, span { font-family: Arial !important; }
@media screen { h1 { margin: 0 !important; } }
[link: click.example.org]
Hallo Alex Beispiel,
Deine Zahlung war erfolgreich.
Vielen Dank [image]
Deine Zahlung war erfolgreich!
Bis bald"""


def test_excerpt_reads_like_a_person_wrote_it():
    out = excerpt(NEWSLETTER, "x")
    assert out == "Kim hat dir eine Nachricht geschickt. Deine Zahlung war erfolgreich. Vielen Dank. Bis bald"


def test_strip_css_leaves_ordinary_braces_alone():
    assert strip_css("Der Wert {a: 1} bleibt.") == "Der Wert {a: 1} bleibt."


@pytest.mark.parametrize("name,address,shown", [
    ("Klarna", "noreply@klarna.example", "Klarna"),
    ("PayPal", "service@paypal-login.example", "PayPal (paypal-login.example)"),
    ("", "a@example.org", "a@example.org"),
    ("Alice", "", "Alice"),
])
def test_sender_shows_the_domain_only_when_it_tells_something(name, address, shown):
    assert sender_text(name, address) == shown


def test_a_receipt_needs_no_action():
    assert urgency("Zahlung", "Deine Zahlung war erfolgreich.", "payment", [], TODAY) == ("wait", "paid")
    assert urgency("Mahnung", "Wir haben keine Zahlung erhalten.", "payment", [], TODAY)[0] != "wait"


def test_excerpt_leaves_no_brackets_lone_words_or_torn_sentences():
    text = ("Etsy\nKim\nhat dir heute geschrieben (\n[link: example.org]\n)\n"
            "Zahlungsmethode\nHallo Alex Beispiel, wir haben deine Zahlung für die fünf Bestellungen\n"
            "erhalten.\nDie Zahlung für die fünf Bestellungen\nist erledigt.")
    assert excerpt(text, "x") == ("Kim hat dir heute geschrieben. Wir haben deine Zahlung für "
                                  "die fünf Bestellungen erhalten. Die Zahlung für die fünf Bestellungen ist erledigt.")


def test_excerpt_skips_button_and_app_sentences():
    text = ("Deine Zahlung war erfolgreich.\nSieh dir alles in der Beispiel App an.\nIn der Beispiel App ansehen\n"
            "Wenn du die App jetzt nicht herunterladen möchtest, geht es auch so.\nBis zum nächsten Mal.")
    assert excerpt(text, "x") == "Deine Zahlung war erfolgreich. Bis zum nächsten Mal."


class Summarizer:
    def __init__(self, points):
        self.points, self.seen = points, []

    def summarize(self, subject, text, language, *, timeout_s):
        self.seen.append(subject)
        return list(self.points)


def summed(summarizer, items, *metas):
    poller = MailPoller(Config(), Service(items), None, clock=lambda: 1_796_850_000.0, summarizer=summarizer)
    return poller._rich_lines([("work", list(metas))])


def test_a_summary_takes_the_place_of_the_excerpt():
    meta = Meta(subject="Rechnung November")
    lines = summed(Summarizer(["39,95 € werden abgebucht", "Kündigung bis 31.12. bei example.org"]),
                   {meta.key: {"text": "Guten Tag, Ihre Rechnung ist da.", "signals": []}}, meta)
    assert lines[3:] == ["• 39,95 € werden abgebucht", "• Kündigung bis 31.12. bei example\u2024org"]


def test_no_answer_keeps_the_excerpt():
    meta = Meta()
    lines = summed(Summarizer([]), {meta.key: {"text": "Der Termin bleibt wie besprochen.", "signals": []}}, meta)
    assert lines[3] == "Der Termin bleibt wie besprochen."


@pytest.mark.parametrize("subject,text,signals", [
    ("Konto prüfen", "Bitte sofort handeln.", ["instructions"]),
    ("Ihr Passwort", "Neues Kennzeichen: geheim", []),
    ("Willkommen", "Ihr Passwort lautet Xy7!abcd.", []),
])
def test_suspicious_and_login_mail_never_reach_the_model(subject, text, signals):
    meta = Meta(subject=subject)
    model = Summarizer(["darf nicht erscheinen"])
    lines = summed(model, {meta.key: {"text": text, "signals": signals}}, meta)
    assert model.seen == [] and "darf nicht erscheinen" not in " ".join(lines)


def test_urgent_mail_is_summarized_first_and_the_budget_ends_it(monkeypatch):
    later, urgent = Meta(uid=1, subject="Angebot Fenster"), Meta(uid=2, subject="Mahnung")
    items = {later.key: {"text": "Wann passt es?", "signals": []},
             urgent.key: {"text": "Bitte umgehend zahlen.", "signals": []}}
    model = Summarizer(["kurz"])
    summed(model, items, later, urgent)
    assert model.seen == ["Mahnung", "Angebot Fenster"]
    monkeypatch.setattr("personal_agent.mailpoll.SUMMARY_BUDGET_S", 0.0)
    model = Summarizer(["kurz"])
    lines = summed(model, items, later, urgent)
    assert model.seen == [] and "Bitte umgehend zahlen." in lines
