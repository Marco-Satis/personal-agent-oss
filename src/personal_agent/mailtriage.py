"""Sorting mail without a model: categories, the payment guard and mailbox health.

Everything here is plain code over data the mail worker already cleaned. Nothing calls a
model, nothing touches the network, and nothing a sender writes can trigger an action:
a category only changes how a mail is listed, a payment warning only adds a line.

Categories come from the subject and the list/auto flags (the body is never fetched
for an overview). The order matters: a "Mahnung" is a deadline before it is a payment.

The payment guard looks at a mail body that the person opened (`mail show`). It finds
IBANs (ISO 13616 check digits), shows them masked, and compares them with the IBANs
seen before from the same sender address, stored only as salted hashes in
state_dir/payees.json. The first IBAN of a sender is only noted and flagged as new, every time
it shows up, until the person confirms it with `mail trust <id>` (`mail trust <id> <last 4>`
when a mail has several): opening a mail once does not make a bank account known (audit
T-10). Once an account is confirmed, any other IBAN from that sender is flagged as changed,
every time, until it is confirmed too. A changed bank account is the classic invoice fraud.
"""

from __future__ import annotations

import hashlib
import hmac
import os
import re
import secrets
import time
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Iterable, Iterator

from .mailparse import IBAN_LENGTHS, iban_ok  # defined there: the installed mail worker has no mailtriage
from .statefiles import _set_aside, file_lock, persist_or_warn, read_private_json

CATEGORIES = ("call", "deadline", "payment", "complaint", "request", "confidential", "receipt", "automated",
              "other")
LABELS = {
    "en": {"call": "call back", "deadline": "deadline/legal", "payment": "invoice/payment", "complaint": "complaint",
           "request": "request", "confidential": "confidential", "receipt": "acknowledgement",
           "automated": "newsletter/automatic", "other": "other"},
    "de": {"call": "Rückruf", "deadline": "Frist/Recht", "payment": "Rechnung/Zahlung", "complaint": "Reklamation",
           "request": "Anfrage", "confidential": "Vertraulich", "receipt": "Empfangsbestätigung",
           "automated": "Newsletter/automatisch", "other": "Sonstiges"},
}

# Word stems (German and English) as regex pieces, matched at a word start, case-insensitive. A look-ahead
# leaves out advertising words with the same beginning: "Leckere Gerichte", "Courtesy", "belegte Brötchen",
# "garantiert", "Ibanez".
_RULES: tuple[tuple[str, tuple[str, ...]], ...] = (
    # Call summaries and voicemail transcripts from a phone service: someone wants a call back.
    ("call", ("anrufbeantworter", "sprachnachricht", "voicemail", "mailbox-nachricht", "verpasster anruf",
              "anruf von", "rückrufbitte", "rueckrufbitte", "rückruf", "missed call", "call summary",
              "gesprächszusammenfassung", "anrufzusammenfassung")),
    ("deadline", ("frist", "mahnung", "mahnbescheid", "kündigung", "kuendigung", "widerspruch", "steuerbescheid",
                  r"gericht(?!en?\b)", "anwalt", "rechtsanwalt", "abmahnung", "vollstreckung", "inkasso",
                  "letzte erinnerung", "zahlungserinnerung", "deadline", "final notice", "overdue", "legal notice", r"courts?\b")),
    ("payment", ("rechnung", "zahlung", "überweisung", "ueberweisung", "lastschrift", "gutschrift", "beleg(?!t|ung|schaft)",
                 "quittung", "invoice", "payment", "receipt", "bankverbindung", r"ibans?\b")),
    ("complaint", ("reklamation", "beschwerde", "mangel", "mängel", "defekt", "kaputt", "unzufrieden",
                   "rückgabe", "rueckgabe", "garantie(?!r)", "gewährleistung", "complaint", "refund", "broken",
                   "not working", "storno")),
    ("confidential", ("passwort", "password", "kennwort", "zugangsdaten", "sicherheitscode", "verifizierung",
                      "verification code", "2fa", "einmalcode", "vertraulich", "confidential")),
    ("request", ("anfrage", "angebot", "kostenvoranschlag", "termin", "frage", "preis", "auftrag",
                 "bestellung", "reservierung", "request", "quote", "inquiry", "appointment", "booking", "order")),
)
_PATTERNS = tuple((cat, re.compile(r"(?<![\w])(?:" + "|".join(words) + r")", re.IGNORECASE))
                  for cat, words in _RULES)


# An automatic acknowledgement ("Ihre Anfrage ist eingegangen", "Eingangsbestätigung", "we have received
# your request"): the sender only says the mail arrived, nobody has to act. It is addressed to the reader
# ("Ihre", "your", "wir haben ... erhalten"), so a notice to the owner ("Neue Anfrage eingegangen" from a
# contact form) never matches. A reply keeps its category: "Re:" and words such as "bearbeitet" or
# "beantwortet" are not in the list.
_RECEIPT = re.compile(
    r"(?:eingangs|empfangs)best(?:ä|ae)tigung"
    r"|best(?:ä|ae)tigung (?:des |über den )?(?:eingangs?|empfangs?)\b"
    r"|\bihr(?:e|en|er|es)?\b[^:\n]{0,40}?\b(?:ist|sind|wurde|wurden)\b[^:\n]{0,25}?"
    r"\b(?:eingegangen|empfangen|erhalten|entgegengenommen|registriert|erfasst|angekommen|übermittelt)\b"
    r"|\bwir haben ihr(?:e|en|er|es)?\b[^:\n]{0,40}?\berhalten\b"
    r"|\b(?:vielen )?dank für ihre kontaktaufnahme"
    r"|\bwe(?:'ve| have) (?:successfully )?(?:received|got) your\b"
    r"|\byour\b[^:\n]{0,40}?\b(?:has|have|was|is) been (?:successfully )?"
    r"(?:received|submitted|registered|logged|created)\b"
    r"|\bconfirmation of receipt\b|\breceipt confirmation\b|\bthank you for (?:contacting|reaching out)\b",
    re.IGNORECASE)
# A support ticket number next to "your request" and no reply prefix: the opening acknowledgement of a help desk.
_TICKET = re.compile(r"\b(?:ihre?|your)\b[^:\n]{0,20}?\b(?:anfrage|nachricht|request|inquiry|message)\b"
                     r"[^:\n]{0,30}?\b(?:ticket|vorgang|case)\b[^:\n\d]{0,12}\d{3,}", re.IGNORECASE)
_REPLY_PREFIX = re.compile(r"\s*(?:re|aw|antw|fw|fwd|wg)\s*:", re.IGNORECASE)


def is_receipt(subject: str) -> bool:
    """True for the subject of an automatic acknowledgement of receipt (see _RECEIPT)."""
    text = subject or ""
    if _RECEIPT.search(text):
        return True
    return not _REPLY_PREFIX.match(text) and bool(_TICKET.search(text))


# Only these two give way to an acknowledgement: a deadline, a payment, a call back or a security code
# stays what it is even when the subject also says "eingegangen".
_RECEIPT_YIELDS = ("request", "complaint")


def classify(subject: str, *, is_list: bool = False, is_auto: bool = False) -> str:
    """One category for a mail from its subject and flags."""
    text = subject or ""
    for category, pattern in _PATTERNS:
        if pattern.search(text):
            if category == "call":
                return category  # phone services send these automatically; they still need a person
            # Newsletters say "Angebot" all the time: a list mail is never a request.
            if category == "request" and (is_list or is_auto):
                return "automated"
            if category in _RECEIPT_YIELDS and is_receipt(text):
                return "receipt"
            return category
    if is_list or is_auto:
        return "automated"
    return "receipt" if is_receipt(text) else "other"


IMPORTANT = ("call", "deadline", "payment", "complaint", "confidential", "request")
SORT_ACTIONS = ("flag", "later", "keep")  # flag: mark as important · later: move to the later folder · keep


def sender_kept(address: str | None, keep: tuple[str, ...]) -> bool:
    """True for an address listed in PA_MAIL_KEEP_SENDERS, as itself or by its @domain."""
    if not address or "@" not in address:
        return False
    address = address.lower()
    return address in keep or address[address.rindex("@"):] in keep


def subject_kept(subject: str, markers: tuple[str, ...]) -> bool:
    """True when the subject holds one of the owner's markers (already case-folded), e.g. "[server alert]"."""
    folded = subject.casefold()
    return any(marker in folded for marker in markers)


# "Stromrechnung", "Vertragskündigung": not a word start, so no category of its own, but nothing to move away unseen.
_COMPOUND = re.compile(r"\w(?:rechnung|kündigung|kuendigung|mahnung)(?:en)?\b", re.IGNORECASE)


def sort_action(category: str, address: str | None, keep: tuple[str, ...] = (), subject: str = "",
                keep_subjects: tuple[str, ...] = ()) -> str:
    """What sorting does with one inbox mail: fixed rules only, a mail cannot argue its way out.
    Kept senders (e.g. the owner's own addresses) are never moved, only flagged when important.
    A subject with one of the owner's markers is never moved either: the worst a sender gains by
    copying a marker is a mail that stays in INBOX, never a flag. An automatic mail whose subject has a
    compound such as "Stromrechnung" stays as well."""
    if category in IMPORTANT:
        return "flag"
    if category == "automated" and not sender_kept(address, keep) and not subject_kept(subject, keep_subjects) \
            and not _COMPOUND.search(subject):
        return "later"
    return "keep"


def label(category: str, language: str = "en") -> str:
    return LABELS.get(language, LABELS["en"]).get(category, category)


def category_counts(items: Iterable[tuple[str, bool, bool]]) -> list[tuple[str, int]]:
    """(category, count) in CATEGORIES order for (subject, is_list, is_auto) triples; zeros left out."""
    counts = dict.fromkeys(CATEGORIES, 0)
    for subject, is_list, is_auto in items:
        counts[classify(subject, is_list=is_list, is_auto=is_auto)] += 1
    return [(c, n) for c, n in counts.items() if n]


# --- IBANs ---------------------------------------------------------------------------------

# Countries of the IBAN registry that mailparse.IBAN_LENGTHS leaves out: an account there is a payee change too.
_MORE_LENGTHS = {"AD": 24, "AE": 23, "AL": 28, "AZ": 28, "BA": 20, "BH": 22, "BI": 27, "BR": 29, "BY": 28,
                 "CR": 22, "DJ": 27, "DO": 28, "EG": 29, "FK": 18, "FO": 18, "GE": 22, "GI": 23, "GL": 18,
                 "GT": 28, "HN": 28, "IL": 23, "IQ": 23, "JO": 30, "KW": 30, "KZ": 20, "LB": 28, "LC": 32,
                 "LY": 25, "MC": 27, "MD": 24, "ME": 22, "MK": 19, "MN": 20, "MR": 27, "MU": 30, "NI": 28,
                 "OM": 23, "PK": 24, "PS": 29, "QA": 29, "RS": 22, "RU": 33, "SA": 24, "SC": 31, "SD": 18,
                 "SM": 27, "SO": 23, "ST": 25, "SV": 28, "TL": 23, "TN": 24, "TR": 26, "UA": 29, "VA": 22,
                 "VG": 24, "XK": 20, "YE": 30}
_IBAN_START = re.compile(r"(?<![A-Za-z0-9])([A-Za-z]{2})(?=[0-9]{2})")
# Between two characters: white space (also narrow, non-breaking or a line break), a dot or any dash, three at most.
_IBAN_RUNS = {country: re.compile(r"[A-Za-z]{2}[0-9]{2}(?:[\s.\u2010-\u2015\u2212-]{0,3}[A-Za-z0-9]){%d}" % (length - 4))
              for country, length in {**_MORE_LENGTHS, **IBAN_LENGTHS}.items()}


def _iban_spans(text: str) -> Iterator[tuple[int, int, str]]:
    """(start, end, normalized IBAN) for every valid IBAN. Each possible start counts on its own, with the length
    of its country: a reference, a VAT ID or another IBAN right before it hides nothing."""
    for head in _IBAN_START.finditer(text):
        shape = _IBAN_RUNS.get(head.group(1).upper())
        run = shape.match(text, head.start()) if shape else None
        if run is None:
            continue
        iban = re.sub(r"[^A-Za-z0-9]", "", run.group()).upper()
        if iban_ok(iban):
            yield run.start(), run.end(), iban


def find_ibans(text: str) -> list[str]:
    """Valid IBANs in text (normalized, no spaces), at most 10, in order of appearance."""
    found: list[str] = []
    for _, _, iban in _iban_spans(text or ""):
        if iban not in found:
            found.append(iban)
        if len(found) >= 10:
            break
    return found


# --- how urgent, from fixed rules (PA_MAIL_PUSH=full) ------------------------------------------

_NOW_WORDS = re.compile(r"(?<!\w)(heute noch|noch heute|bis heute|bis morgen|sofort|umgehend|dringend|unverzüglich|"
                        r"innerhalb von 24 stunden|letzte mahnung|letzte erinnerung|sperrung|inkasso|vollstreckung|"
                        r"urgent|immediately|within 24 hours|final notice)", re.IGNORECASE)
_DUE_DATE = re.compile(r"(?:bis(?: zum)?|fällig(?: am| bis)?|frist[^.\d]{0,20}?|due(?: on| by)?)\s*:?\s*"
                       r"(\d{1,2})\.(\d{1,2})\.(\d{4}|\d{2})?", re.IGNORECASE)
_SUSPICIOUS = ("name_domain", "mixed_script", "idn", "instructions", "hidden_text")
_SOON = ("call", "deadline", "payment", "complaint")


# The deadline words that speak of paying before a plain "bis": this date is the one to keep.
_PAY_HEAD = re.compile(r"\b(?:zahlbar|(?:be)?zahlen|überweisen|begleichen)\b(?:[^\n.!?]|(?<=\d)\.){0,50}$", re.IGNORECASE)
# The same words after the date ("Rechnung vom 01.12. bis 31.12. zu zahlen"); a capital starts a new sentence.
_PAY_TAIL = re.compile(r"\s*(?:[a-zäöü][^\n.!?]{0,40}?\s)?(?:(?:be)?zahlen|überweisen|begleichen)\b")
# A date (or "vom 24.") right before "bis": a period such as "01.11. bis 30.11." or closing days, no deadline.
# A comma or an empty line between them ends the first date, so the second one stands on its own.
_RANGE_HEAD = re.compile(r"(?:(?<!\d)\d{1,2}\.\s?(?:\d{1,2}\.(?:\d{4}|\d{2})?"
                         r"|(?:jan|feb|mär|mrz|apr|mai|jun|jul|aug|sep|okt|nov|dez)[a-zä]{0,6}\.?(?:\s\d{4})?)"
                         r"|\bvo[nm]\s\d{1,2}\.)[^\S\n]*\n?[^\S\n]*\Z", re.IGNORECASE)


def _due_on(match: "re.Match[str]", today: date) -> date | None:
    day, month, year = int(match.group(1)), int(match.group(2)), match.group(3)
    # Without a year: the first one that is not long past. "05.01." written in December means next year,
    # "20.12." read in January the December that just ended.
    years = (int(year) + (2000 if len(year) == 2 else 0),) if year else (today.year - 1, today.year, today.year + 1)
    for candidate in years:
        try:
            due = date(candidate, month, day)
        except ValueError:
            continue
        if year or (due - today).days >= -60:
            return due
    return None


DUE_WINDOW = (-3, 366)  # days from today: a date further away or long past is not a deadline to track


def _deadlines(text: str, today: date) -> list[date]:
    """The dates inside DUE_WINDOW that text names as deadlines. Dates next to a word for paying or a deadline
    ("zahlbar bis", "fällig am", "Frist", "due") come before those after a plain "bis"; the end of a period
    never counts."""
    named: list[date] = []
    plain: list[date] = []
    for match in _DUE_DATE.finditer(text):
        until = match.group().lower().startswith("bis")
        head = text[max(0, match.start() - 60):match.start()]
        strong = not until or _PAY_HEAD.search(head) is not None or _PAY_TAIL.match(text, match.end()) is not None
        if not strong and match.group()[0] == "b" and _RANGE_HEAD.search(head):
            continue  # a capital "Bis" starts a new sentence after a date
        due = _due_on(match, today)
        if due is not None and DUE_WINDOW[0] <= (due - today).days <= DUE_WINDOW[1]:
            (named if strong else plain).append(due)
    return named + plain


def due_date(subject: str, text: str, signals: Iterable[str], today: date) -> date | None:
    """The first date a mail names as its deadline ("bis 31.12.", "fällig am …", "due by …"), or None. A suspicious
    mail names none: its dates are the sender's to steer. The date only; nothing else of the mail is taken over."""
    if any(s in _SUSPICIOUS for s in signals):
        return None
    return next(iter(_deadlines(f"{subject}\n{text}", today)), None)


_PAID = re.compile(r"war erfolgreich|erfolgreich (?:bezahlt|eingegangen)|zahlung(?:en)? (?:erhalten|eingegangen)|"
                   r"vielen dank für (?:deine|ihre|die) zahlung|payment received", re.IGNORECASE)
_NOT_PAID = re.compile(r"keine zahlung|nicht (?:erhalten|eingegangen|bezahlt|erfolgreich)|mahnung|überfällig|"
                       r"fehlgeschlagen|rücklastschrift", re.IGNORECASE)


def urgency(subject: str, text: str, category: str, signals: Iterable[str], today: date) -> tuple[str, str]:
    """(level, reason) with level "check", "now", "soon" or "wait". Fixed rules: a sender can make a mail look
    urgent, but a suspicious one is "check", never "now". The reason is a date, a matched word or the category."""
    if any(s in _SUSPICIOUS for s in signals):
        return "check", "suspicious"
    both = f"{subject}\n{text}"
    for due in _deadlines(both, today):
        days = (due - today).days
        if -3 <= days <= 10:
            return ("now" if days <= 2 else "soon"), f"{due:%d.%m.}"
    word = _NOW_WORDS.search(both)
    if word:
        return "now", word.group(1).lower()
    if category == "payment" and _PAID.search(both) and not _NOT_PAID.search(both):
        return "wait", "paid"
    return ("soon" if category in _SOON else "wait"), category


def mask_ibans_in(text: str) -> str:
    """Every valid IBAN in running text shortened to country, check digits and the last four."""
    out: list[str] = []
    at = 0
    for start, end, iban in _iban_spans(text):
        out += [text[at:start], mask_iban(iban)]
        at = max(at, end)
    return "".join(out) + text[at:]


def mask_iban(iban: str) -> str:
    """Country, check digits and the last four characters: DE89 **** 3000."""
    return f"{iban[:4]} **** {iban[-4:]}"


@dataclass(frozen=True)
class PayeeCheck:
    iban: str          # masked
    # "known" (confirmed by the person), "new" (first IBAN seen from this sender, still unconfirmed),
    # "changed" (another IBAN than the confirmed one, or than the first one seen), "no_sender"
    status: str


class PayeeStore:
    """Salted hashes of the IBANs seen per sender address (state_dir/payees.json, 0600)."""

    FILE = "payees.json"
    VERSION = 1
    CAP = 512 * 1024
    MAX_SENDERS = 2000

    def __init__(self, state_dir: Path, clock=time.time) -> None:
        self.state_dir = Path(state_dir)
        self.clock = clock

    @contextmanager
    def _locked(self):
        """Load, change and save happen under one lock: serve and the chat process both call `check`
        and `trust`, and without it the later save would drop the other one's new sender or IBAN
        (review C2-11, 17.12.2026)."""
        self.state_dir.mkdir(parents=True, exist_ok=True)
        with file_lock(self.state_dir / self.FILE):
            yield

    def _load(self) -> dict:
        data = read_private_json(self.state_dir, self.FILE, self.CAP, self.VERSION, set_aside=True)
        if data is not None:
            if isinstance(data.get("salt"), str) and isinstance(data.get("senders"), dict):
                return data
            path = self.state_dir / self.FILE  # JSON of our version, but built wrong: keep it like a broken file
            _set_aside(path, os.lstat(path), "corrupt")
        return {"version": self.VERSION, "salt": secrets.token_hex(16), "senders": {}}

    def _save(self, data: dict) -> None:
        senders = data["senders"]
        if len(senders) > self.MAX_SENDERS:  # forget the oldest senders
            for key in sorted(senders, key=lambda k: senders[k].get("seen", 0))[:len(senders) - self.MAX_SENDERS]:
                del senders[key]
        self.state_dir.mkdir(parents=True, exist_ok=True)
        persist_or_warn(self.state_dir, self.FILE, data,
                        what="payee memory is lost on restart; a known IBAN counts as new again")

    @staticmethod
    def _digest(salt: str, value: str) -> str:
        return hmac.new(bytes.fromhex(salt), value.encode(), hashlib.sha256).hexdigest()[:32]

    def check(self, sender: str | None, ibans: list[str]) -> list[PayeeCheck]:
        """Classify each IBAN for this sender. Only `trust` makes an IBAN known: the first IBAN of a
        new sender is noted (entry["first"]) and stays "new" until confirmed; a different one is "changed"."""
        if not ibans:
            return []
        if not sender:
            return [PayeeCheck(mask_iban(i), "no_sender") for i in ibans]
        with self._locked():
            data = self._load()
            key = self._digest(data["salt"], sender.lower())
            entry = data["senders"].setdefault(key, {"ibans": [], "seen": self.clock()})
            trusted = set(entry.get("ibans", []))  # confirmed with `mail trust` (entries of older versions too)
            first = entry.get("first") if isinstance(entry.get("first"), str) else None
            out: list[PayeeCheck] = []
            for iban in ibans:
                digest = self._digest(data["salt"], iban)
                if digest in trusted:
                    status = "known"
                elif trusted:  # an account was confirmed and this is another one
                    status = "changed"
                elif first is None or first == digest:  # nothing confirmed yet: the first one seen stays new
                    first, status = digest, "new"
                else:
                    status = "changed"
                out.append(PayeeCheck(mask_iban(iban), status))
            if first and not trusted:
                entry["first"] = first
            entry["seen"] = self.clock()
            self._save(data)
            return out

    def trust(self, sender: str, ibans: list[str]) -> int:
        """The person confirmed these IBANs for this sender (after checking by phone)."""
        if not sender or not ibans:
            return 0
        with self._locked():
            data = self._load()
            key = self._digest(data["salt"], sender.lower())
            entry = data["senders"].setdefault(key, {"ibans": [], "seen": self.clock()})
            added = 0
            for iban in ibans:
                digest = self._digest(data["salt"], iban)
                if digest not in entry["ibans"]:
                    entry["ibans"].append(digest)
                    added += 1
            entry["ibans"] = entry["ibans"][-10:]
            entry.pop("first", None)  # a confirmed account replaces the noted first one: it is "changed" from now on
            entry["seen"] = self.clock()
            self._save(data)
            return added


PAYEE_TEXTS = {
    "en": {"known": "known for this sender",
           "new": "NEW: first bank account from this sender, not confirmed yet; check before paying, then mail trust",
           "changed": "CHANGED: this sender used a different bank account before; call them before paying",
           "no_sender": "sender address unknown; check before paying"},
    "de": {"known": "bekannt für diesen Absender",
           "new": "NEU: erste Bankverbindung dieses Absenders, noch nicht bestätigt; vor Zahlung prüfen, dann mail trust",
           "changed": "GEÄNDERT: dieser Absender hatte bisher eine andere Bankverbindung; vor Zahlung anrufen",
           "no_sender": "Absenderadresse unbekannt; vor Zahlung prüfen"},
}


def payee_lines(checks: list[PayeeCheck], language: str = "en") -> list[str]:
    texts = PAYEE_TEXTS.get(language, PAYEE_TEXTS["en"])
    return [f"IBAN {c.iban}: {texts[c.status]}" for c in checks]


# --- mailbox health ------------------------------------------------------------------------

HEALTH_TEXTS = {
    "en": {"auth": "login failed (was the password or app password changed?)",
           "stale": "not checked for {hours} h", "quiet": "no new mail for {days} working days",
           "error": "unavailable ({code})"},
    "de": {"auth": "Anmeldung fehlgeschlagen (Passwort oder App-Passwort geändert?)",
           "stale": "seit {hours} h nicht geprüft", "quiet": "seit {days} Werktagen keine neue Mail",
           "error": "nicht erreichbar ({code})"},
}
STALE_AFTER_S = 6 * 3600
QUIET_WORKDAYS = 3


def _workdays_between(start: float, end: float) -> int:
    days = 0
    t = start
    while t < end and days < 30:
        t += 86400
        if time.localtime(t).tm_wday < 5 and t <= end:
            days += 1
    return days


def health_notes(view: "object", now: float, language: str = "en") -> list[str]:
    """Problems a person should know about, one line per account. Empty when all is well.

    A dead login looks like a quiet mailbox; these notes keep the brief from looking calm
    when it is really blind.
    """
    texts = HEALTH_TEXTS.get(language, HEALTH_TEXTS["en"])
    notes: list[str] = []
    for account in getattr(view, "accounts", ()):
        name = account.name
        if account.error == "auth":
            notes.append(f"{name}: {texts['auth']}")
            continue
        if account.error:
            notes.append(f"{name}: {texts['error'].format(code=account.error)}")
            continue
        checked = account.checked_at
        if checked is None or now - checked > STALE_AFTER_S:
            hours = int((now - checked) // 3600) if checked is not None else "?"
            notes.append(f"{name}: {texts['stale'].format(hours=hours)}")
            continue
        dates = [m.date for f in account.folders for m in f.window if m.date is not None]
        if getattr(account, "last_mail", None) is not None:  # the newest arrival outlives the fetch window
            dates.append(account.last_mail)
        newest = max(dates) if dates else None
        if newest is not None and _workdays_between(newest, now) >= QUIET_WORKDAYS:
            notes.append(f"{name}: {texts['quiet'].format(days=_workdays_between(newest, now))}")
    return notes


__all__ = [
    "CATEGORIES", "PayeeCheck", "PayeeStore", "category_counts", "classify", "find_ibans", "health_notes",
    "label", "mask_iban", "payee_lines",
]
