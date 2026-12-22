"""Mail check on a timer in `serve` (Mail-Hub stage 3), off unless PA_MAIL_POLL_MIN is set.

Every PA_MAIL_POLL_MIN minutes (5-60) the poller refreshes the mail cache through the worker, the same
way `mail refresh` does: within the worker start limit, never logging in to a paused account. That keeps
the cache fresh for the morning brief, which only reads the cache.

After each check it sends at most two kinds of push (notice kind "mail", ntfy by default):

- new important mail: unread mail in INBOX that arrived since the poller last looked and whose subject
  falls into an important category (call back, deadline, payment, complaint, request, confidential).
  PA_MAIL_PUSH=count says how many per account and their categories; detail adds sender and subject
  (one-time codes masked, made inert per channel); full adds an urgency from fixed rules and the start of
  the text, on ntfy only, or with PA_MAIL_SUMMARY_MODEL a short summary by a model on this machine
  (mailsum.py); off sends none. The first check of an account only
  notes where INBOX stands, so switching the poller on never floods the phone with old mail.
- a paused account: once per pause, "mail access expired, renew the mail config file". The pause ends
  when the file changes (renewed password), so a new pause pushes again.

Accounts are named by their address from the mail config (the worker's `describe`, no login), else by
their name. What was pushed is kept in `mail-poll.json` (0600) in the state folder; a push that reached
no channel is tried again after the next check. Nothing here changes the mailbox.
"""

from __future__ import annotations

import logging
import re
import threading
import time
from datetime import date
from typing import TYPE_CHECKING, Callable

from .focus import OWNER_ID, FocusStore, Person
from .mail import CacheView, MailService, MessageMeta, config_stamp
from .mailconfig import NAME_RE
from .mailparse import clean_line, mask_codes, strip_css
from .mailsum import INPUT_CHARS, PLACEHOLDER, SECRET_WORDS, LocalSummarizer
from .mailtriage import IMPORTANT, classify, due_date, label, mask_ibans_in, urgency
from .notify import defang_domains, mail_notice, soft_defang
from .statefiles import read_private_json, write_private_json

if TYPE_CHECKING:
    from .config import Config
    from .notify import Notifier

log = logging.getLogger(__name__)

POLL_STATE = "mail-poll.json"
POLL_STATE_CAP = 64 * 1024
POLL_STATE_VERSION = 1
DETAIL_PER_ACCOUNT = 5  # PA_MAIL_PUSH=detail: senders and subjects listed per account and push
FIRST_DELAY_S = 30.0  # serve starts first, then the first check
RICH_MAILS = 6          # PA_MAIL_PUSH=full: mails with text per push
EXCERPT_CHARS = 300
SUMMARY_BUDGET_S = 240.0  # all summaries of one push; what does not fit shows the start of the text
SUMMARY_MIN_S = 15.0      # not worth starting a request with less left
UNREAD_TEXT = "(could not read this mail)"
# a push shows on a locked screen: no text of mail about logins or marked confidential (category, subject,
# or SECRET_WORDS in the excerpt); the category alone is not enough, "invoice (confidential)" counts as payment
_PRIVATE_SUBJECT = re.compile(r"vertraulich|confidential", re.IGNORECASE)
URGENCY = {
    "en": {"check": "CHECK FIRST", "now": "NOW", "soon": "SOON", "wait": "CAN WAIT", "due": "due {reason}",
           "odd": "looks odd", "to": "to {account}", "hidden": "(text not shown here: logins or confidential)"},
    "de": {"check": "ERST PRÜFEN", "now": "JETZT", "soon": "BALD", "wait": "KANN WARTEN", "due": "Frist {reason}",
           "odd": "auffällig", "to": "an {account}",
           "hidden": "(Text hier nicht angezeigt: Zugangsdaten oder vertraulich)"},
}
# what a mail's text carries that nobody wants to read on a phone
_GREETING = re.compile(r"(?:hallo|hi|hey|guten (?:tag|morgen|abend)|sehr geehrte[rs]?|liebe[rs]?|dear)\b"
                       r"[^,!.]{0,60}(?:[,!]|$)", re.IGNORECASE)
_EMPTY_BRACKETS = re.compile(r"\(\s*\)|\[\s*\]|<\s*>|^\s*[)\]>|]+|[(\[<|]+\s*$")
# sentences that only point at a button, an app or the mailing list
_BOILERPLATE = re.compile(r"\bApp\b.{0,40}\b(?:ansehen|herunterladen|öffnen)\b|\bApp an[.!]|"
                          r"^(?:nachricht|bestellung|details|rechnung) (?:anzeigen|ansehen)\b|\bfindest du .{0,40}\bApp\b|"
                          r"im browser (?:ansehen|anzeigen|öffnen)|abbestellen|unsubscribe|view (?:it |this email )?in "
                          r"(?:your )?browser", re.IGNORECASE)
_SUBJECT_LABEL = re.compile(r"^\s*(?:betreff|subject)\s*:\s*", re.IGNORECASE)
URGENCY_ORDER = ("now", "check", "soon", "wait")
# PA_MAIL_TO_POINTS: a deadline or payment date in new mail becomes a parked proposal of the steward. The text is
# fixed, built from the sender's domain and the date only; nothing the mail says goes into it.
POINT_CATEGORIES = ("deadline", "payment")
POINTS_PER_TICK = 5
POINTS_PARKED_MAX = 5  # at most this many mail proposals wait at once; more only after the person dealt with them
_DOMAIN = re.compile(r"[a-z0-9](?:[a-z0-9.-]{0,58}[a-z0-9])?")
POINT_TEXTS = {
    "en": {"deadline": "Mail from {domain}: deadline {date} (sender not confirmed)",
           "payment": "Mail from {domain}: payment due {date} (sender not confirmed)", "unknown": "unknown sender"},
    "de": {"deadline": "Mail von {domain}: Frist {date} (Absender nicht bestätigt)",
           "payment": "Mail von {domain}: Zahlung fällig {date} (Absender nicht bestätigt)",
           "unknown": "unbekanntem Absender"},
}

TEXTS = {
    "en": {"new": "New important mail", "more": "… and {n} more", "in": "{n} in {account}",
           "paused": "Mail access expired",
           "paused_line": "{account}: login refused, the account is paused. Renew the password in the mail "
                          "config file (pa_mail.json); nothing is retried until then."},
    "de": {"new": "Neue wichtige Mail", "more": "… und {n} weitere", "in": "{n} in {account}",
           "paused": "Mail-Zugang abgelaufen",
           "paused_line": "{account}: Anmeldung abgelehnt, das Konto ist pausiert. Passwort in der "
                          "Mail-Konfiguration (pa_mail.json) erneuern; bis dahin wird nichts wiederholt."},
}


def _texts(language: str) -> dict:
    return TEXTS["de" if language == "de" else "en"]


def _int(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and 0 < value < 2 ** 32 else None


def _clean_state(raw: object) -> dict:
    """The poller state, with anything unexpected dropped (a broken file only costs one silent check)."""
    state: dict = {"inbox": {}, "paused": {}}
    if not isinstance(raw, dict):
        return state
    inbox = raw.get("inbox")
    for name, item in (inbox.items() if isinstance(inbox, dict) else ()):
        if isinstance(name, str) and NAME_RE.fullmatch(name) and isinstance(item, dict):
            validity, nxt = _int(item.get("uidvalidity")), _int(item.get("uidnext"))
            if validity and nxt:
                state["inbox"][name] = {"uidvalidity": validity, "uidnext": nxt}
    paused = raw.get("paused")
    for name, stamp in (paused.items() if isinstance(paused, dict) else ()):
        if isinstance(name, str) and NAME_RE.fullmatch(name) and isinstance(stamp, str) and len(stamp) <= 100:
            state["paused"][name] = stamp
    return state


def _same(text: str) -> str:
    return " ".join(re.sub(r"\W+", " ", text.lower()).split())


def excerpt(text: str, subject: str) -> str:
    """The start of a mail's own text for a push: what a person would read, without quotes, signature, style
    rules, link placeholders, greetings or repeated lines; codes masked, IBANs shortened."""
    if text == UNREAD_TEXT:
        return ""
    lines: list[str] = []
    seen: set[str] = set()
    for line in strip_css(text).splitlines():
        stripped = line.strip()
        if stripped == "--":
            break
        if stripped.startswith(">"):
            continue
        stripped = " ".join(_EMPTY_BRACKETS.sub(" ", PLACEHOLDER.sub(" ", stripped)).split())
        greeting = _GREETING.match(stripped)
        if greeting:
            stripped = stripped[greeting.end():].strip()
            stripped = stripped[:1].upper() + stripped[1:]
        if not re.search(r"[^\W\d_]{2}|[€$]|\d{5}", stripped):  # "96", "|", rows of dashes
            continue
        same = _same(stripped)
        if len(same) >= 12 and same in seen:
            continue
        seen.add(same)
        lines.append(stripped)
    parts: list[str] = []
    for index, line in enumerate(lines):
        following = lines[index + 1] if index + 1 < len(lines) else ""
        # a lone word before a new sentence is logo text, a table head or a button; before a small letter
        # it belongs to that sentence (a name on its own line)
        if re.fullmatch(r"[\w&'-]{1,20}", line) and (not following or following[:1].isupper()):
            continue
        # a short line before a capital is a headline: end it, or it runs into the next sentence
        if len(line) < 45 and following[:1].isupper() and line[-1] not in ".,:;!?-":
            line += "."
        parts.append(line)
    sentences: list[str] = []
    known: set[str] = set()
    for sentence in re.split(r"(?<=[.!?…]) ", " ".join(parts)):
        same = _same(sentence)
        if _BOILERPLATE.search(sentence) or (len(same) >= 12 and same in known):
            continue
        known.add(same)
        sentences.append(sentence)
    flat = mask_ibans_in(mask_codes(" ".join(sentences), subject)).replace("[code]", "…")
    if len(flat) <= EXCERPT_CHARS:
        return flat
    return flat[:EXCERPT_CHARS].rsplit(" ", 1)[0] + " …"


def sender_text(name: str, address: str) -> str:
    """The sender's name; the domain follows only when the name does not already say it (that is when it
    tells something, e.g. 'PayPal' writing from another domain)."""
    if not address:
        return name or "?"
    if not name:
        return address
    domain = address.rsplit("@", 1)[-1].lower()
    labels = domain.split(".")
    main = labels[-2] if len(labels) > 1 else domain
    words = [w for w in re.split(r"\W+", name.lower()) if w]
    if main in words or "".join(words) == main.replace("-", ""):
        return name
    return f"{name} ({domain})"


def important(message: MessageMeta) -> bool:
    return classify(message.subject, is_list=message.is_list, is_auto=message.is_auto) in IMPORTANT


class MailPoller:
    """One check: refresh the cache, then push new important mail and new pauses."""

    def __init__(self, config: "Config", service: MailService, notifier: "Notifier", *,
                 clock: Callable[[], float] = time.time, summarizer: LocalSummarizer | None = None) -> None:
        self.config = config
        if summarizer is None and config.mail_push == "full" and config.mail_summary_model:
            summarizer = LocalSummarizer(config.ollama_url, config.mail_summary_model)
        self.summarizer = summarizer
        self.service = service
        self.notifier = notifier
        self.clock = clock
        self._labels: dict[str, str] = {}
        self._last_note = ""
        self._unsaved: dict | None = None  # the last state while the file cannot be written

    def __repr__(self) -> str:
        return "MailPoller()"

    # --- state ---

    def _load(self) -> dict:
        # missing or unreadable: one check only notes where INBOX stands (no push), then it goes on;
        # an unusable file is set aside, because the next save would overwrite it.
        # A state that could not be saved goes first: read from the file, the same mail would be pushed again
        # at every check
        if self._unsaved is not None:
            return _clean_state(self._unsaved)
        return _clean_state(read_private_json(self.config.state_dir, POLL_STATE, POLL_STATE_CAP, POLL_STATE_VERSION,
                                              set_aside=True))

    def _save(self, state: dict) -> None:
        saved = write_private_json(self.config.state_dir, POLL_STATE, {"version": POLL_STATE_VERSION, **state},
                                   prefix=".mail-poll-")
        if not saved:
            log.warning("mail poll: state not saved; kept in memory and tried again at the next check")
        self._unsaved = None if saved else state

    # --- account names ---

    def account_label(self, name: str) -> str:
        return self._labels.get(name, name)

    # --- one check ---

    def tick(self) -> None:
        stamp = config_stamp(self.config.mail_config)
        self._labels = self.service.account_addresses()  # describe only when the mail config changed
        view, note = self.service.refresh(True, "poll")
        note = note.strip("()")[:200]
        if note and note != self._last_note:  # a lasting pause is logged once, not every 5 minutes
            log.info("mail poll: %s", note)
        self._last_note = note
        state = self._load()
        new_changed, new_pushed = self._push_new(view, state)
        paused_changed, paused_pushed = self._push_paused(stamp, state)
        if new_changed or paused_changed or self._unsaved is not None:
            self._save(state)
        if new_pushed or paused_pushed:
            from . import proactive  # P0b: one journal line when the check pushed something; never raises

            proactive.observe_run(self.config.state_dir, "existing.mailpoll", now=self.clock())
        if self.config.mail_sort:
            self._sort()

    def _sort(self) -> None:
        """Sort after the check (PA_MAIL_SORT=on): only accounts with allow_sort, from the fresh
        cache; a quiet run is not logged."""
        try:
            text, failed = self.service.sort_apply(False, "sort")
        except Exception as exc:  # noqa: BLE001 - the next check must still run
            log.warning("mail poll: sorting failed: %s", type(exc).__name__)
            return
        if failed or not text.rstrip().endswith("Nothing to sort in the checked window."):
            for line in text.splitlines()[:20]:
                (log.warning if failed else log.info)("mail sort: %s", clean_line(line, 300))

    def _push_new(self, view: CacheView, state: dict) -> tuple[bool, bool]:
        """Push new important INBOX mail per account; advance the mark only once the push went out.
        (state changed, something was pushed)"""
        changed = pushed = False
        found: list[tuple[str, list[MessageMeta]]] = []
        marks: dict[str, dict] = {}
        for account in view.accounts:
            if account.error:
                continue
            inbox = next((f for f in account.folders if f.name.upper() == "INBOX"), None)
            if inbox is None or inbox.error or not inbox.uidvalidity or not inbox.uidnext:
                continue
            mark = state["inbox"].get(account.name)
            # a mail that arrived between the folder status and the search is in the window already, although
            # its UID is not below UIDNEXT: without the maximum it would be reported again at the next check
            uidnext = max([inbox.uidnext, *(m.uid + 1 for m in inbox.window)])
            current = {"uidvalidity": inbox.uidvalidity, "uidnext": uidnext}
            if mark is None or mark["uidvalidity"] != inbox.uidvalidity:
                state["inbox"][account.name] = current  # first look (or folder ids changed): no push
                changed = True
                continue
            if inbox.uidnext <= mark["uidnext"]:
                continue
            new = sorted((m for m in inbox.window if m.uid >= mark["uidnext"] and not m.seen and important(m)),
                         key=lambda m: m.uid)
            marks[account.name] = current
            if new:
                found.append((account.name, new))
        if not marks:
            return changed, False
        if found and self.config.mail_push != "off":
            # one channel that took the push is enough: a second one that is down must not repeat it
            # on the first every 5 minutes (review N2)
            rich = self._rich_lines(found) if self.config.mail_push == "full" else None
            if not self.notifier.send_now("mail", mail_notice(_texts(self.config.language)["new"],
                                                              self._new_lines(found), rich),
                                         need_all=False, strict=True):
                log.warning("mail poll: push about new mail not delivered; tried again after the next check")
                return changed, False
            pushed = True
        if self.config.mail_to_points and found:
            self._mail_points(found)
        state["inbox"].update(marks)
        return True, pushed

    def _mail_points(self, found: list[tuple[str, list[MessageMeta]]]) -> None:
        """PA_MAIL_TO_POINTS: park a proposal for the date a new deadline or payment mail names. Never raises:
        the check must go on whatever the steward's file does."""
        try:
            self._park_points(found)
        except Exception as exc:  # noqa: BLE001 - a broken steward file must not stop the mail check
            log.warning("mail poll: proposals not saved: %s", type(exc).__name__)

    def _park_points(self, found: list[tuple[str, list[MessageMeta]]]) -> None:
        candidates = [m for _, messages in found for m in messages
                      if classify(m.subject, is_list=m.is_list, is_auto=m.is_auto) in POINT_CATEGORIES]
        if not candidates:
            return
        store = FocusStore(self.config.state_dir, clock=self.clock)
        person = Person(OWNER_ID)
        known = {p.text for status in ("parked", "open") for p in store.points(person, status=status, limit=1000)}
        waiting = sum(1 for p in store.points(person, status="parked", limit=1000) if p.source == "mail")
        room = min(POINTS_PER_TICK, POINTS_PARKED_MAX - waiting)
        if room <= 0:
            return
        shown = candidates[-POINTS_PER_TICK:]
        bodies = self.service.previews(shown)  # one worker start for all of them; {} when paused or over the limit
        today = date.fromtimestamp(self.clock())
        language = "de" if self.config.language == "de" else "en"
        texts = POINT_TEXTS[language]
        for m in shown:
            if room <= 0:
                break
            item = bodies.get(tuple(m.key)) or {}
            text = item.get("text") if isinstance(item.get("text"), str) and item.get("text") != UNREAD_TEXT else ""
            signals = [s for s in item.get("signals") or [] if isinstance(s, str)]
            due = due_date(m.subject, text, signals, today)
            if due is None:
                continue
            category = classify(m.subject, is_list=m.is_list, is_auto=m.is_auto)
            domain = (m.from_addr or "").rsplit("@", 1)[-1].lower() if "@" in (m.from_addr or "") else ""
            domain = defang_domains(domain) if _DOMAIN.fullmatch(domain) else texts["unknown"]
            shown_date = due.strftime("%d.%m.%Y") if language == "de" else due.isoformat()
            line = texts[category].format(domain=domain, date=shown_date)
            if line in known:
                continue
            store.add_point(person, line, due=due.isoformat(), source="mail", private=True)
            known.add(line)
            room -= 1

    def _new_lines(self, found: list[tuple[str, list[MessageMeta]]]) -> list[str]:
        t = _texts(self.config.language)
        lines: list[str] = []
        for name, messages in found:
            counts: dict[str, int] = {}
            for m in messages:
                category = classify(m.subject, is_list=m.is_list, is_auto=m.is_auto)
                counts[category] = counts.get(category, 0) + 1
            kinds = ", ".join(f"{label(c, self.config.language)} {n}" for c, n in sorted(counts.items()))
            lines.append(f"{t['in'].format(n=len(messages), account=self.account_label(name))} ({kinds})")
            if self.config.mail_push in ("detail", "full"):
                for m in messages[-DETAIL_PER_ACCOUNT:]:
                    sender = m.from_addr or clean_line(mask_codes(m.from_name or ""), 40) or "?"
                    # sender and subject are written by others: no codes, no tappable domains (review N3)
                    lines.append(defang_domains(f"– {sender}: {mask_codes(m.subject)}"))
                if len(messages) > DETAIL_PER_ACCOUNT:
                    lines.append(t["more"].format(n=len(messages) - DETAIL_PER_ACCOUNT))
        return lines

    def _short_account(self, name: str) -> str:
        """The part before the @ of the account address, when it names one account only."""
        full = self.account_label(name)
        short = full.split("@", 1)[0]
        others = [v.split("@", 1)[0] for k, v in self._labels.items() if k != name]
        return full if short in others else short

    def _rich_lines(self, found: list[tuple[str, list[MessageMeta]]]) -> list[str]:
        """Per mail: how urgent (fixed rules), who, what, and a summary or the start of the text; the urgent
        ones first."""
        language = "de" if self.config.language == "de" else "en"
        words = URGENCY[language]
        newest = [m for _, messages in found for m in messages[-DETAIL_PER_ACCOUNT:]]
        total = sum(len(messages) for _, messages in found)
        shown = newest[-RICH_MAILS:]
        # a summary reads further into the mail than the three lines of an excerpt
        bodies = self.service.previews(shown, chars=INPUT_CHARS) if self.summarizer else self.service.previews(shown)
        today = date.fromtimestamp(self.clock())
        entries = []
        for m in shown:
            item = bodies.get(tuple(m.key)) or {}
            text = item.get("text") if isinstance(item.get("text"), str) else ""
            signals = [s for s in item.get("signals") or [] if isinstance(s, str)]
            category = classify(m.subject, is_list=m.is_list, is_auto=m.is_auto)
            level, reason = urgency(m.subject, "" if text == UNREAD_TEXT else text, category, signals, today)
            head = words[level]
            if level == "check":
                head += f", {words['odd']}"
            elif reason[:1].isdigit():
                head += f", {words['due'].format(reason=reason)}"
            elif level == "now":
                head += f", {reason}"
            name = clean_line(mask_codes(m.from_name or ""), 40)
            # a suspicious mail shows the whole address: that is what to check
            sender = (f"{name} <{m.from_addr}>" if level == "check" and name and m.from_addr
                      else sender_text(name, m.from_addr or ""))
            subject = _SUBJECT_LABEL.sub("", mask_codes(m.subject)).replace("[code]", "…")
            start = excerpt(text, m.subject)
            readable = bool(start)
            if start and (category == "confidential" or _PRIVATE_SUBJECT.search(m.subject)
                          or SECRET_WORDS.search(f"{m.subject}\n{start}")):
                start, readable = words["hidden"], False
            account = words["to"].format(account=self._short_account(m.account))
            lines = ["", soft_defang(f"{head}: {sender} ({account})"), soft_defang(subject)]
            # no model for a suspicious mail: it could be written to steer the summary
            entries.append((URGENCY_ORDER.index(level), lines, [start] if start else [],
                            (m.subject, text) if readable and level != "check" else None))
        entries.sort(key=lambda e: e[0])  # the urgent ones first, also for the time budget
        deadline = time.monotonic() + SUMMARY_BUDGET_S
        out = []
        for _, lines, body, source in entries:
            left = deadline - time.monotonic()
            if self.summarizer and source and left >= SUMMARY_MIN_S:
                try:
                    points = self.summarizer.summarize(*source, language, timeout_s=left)
                except Exception as exc:  # noqa: BLE001 - the push goes out with the excerpt
                    log.warning("mail summary failed: %s", type(exc).__name__)
                    points = []
                body = [f"• {point}" for point in points] or body
            out += lines + [soft_defang(line) for line in body]
        if total > len(shown):
            out += ["", _texts(self.config.language)["more"].format(n=total - len(shown))]
        return out

    def _push_paused(self, stamp: str | None, state: dict) -> tuple[bool, bool]:
        """Once per pause: tell the owner which account needs a renewed password.
        (state changed, something was pushed)"""
        try:
            paused = self.service.cache.paused(stamp)
        except (OSError, TimeoutError) as exc:
            log.warning("mail poll: pause state unreadable (%s)", type(exc).__name__)
            return False, False
        changed = False
        for name in [n for n in state["paused"] if n not in paused]:
            del state["paused"][name]  # renewed: a later pause pushes again
            changed = True
        fresh = [n for n in paused if state["paused"].get(n) != stamp]
        if not fresh or stamp is None:
            return changed, False
        t = _texts(self.config.language)
        lines = [t["paused_line"].format(account=self.account_label(n)) for n in fresh]
        if self.config.mail_push != "off" and not self.notifier.send_now("mail", mail_notice(t["paused"], lines),
                                                                         need_all=False, strict=True):
            log.warning("mail poll: push about a paused account not delivered; tried again after the next check")
            return changed, False
        for name in fresh:
            state["paused"][name] = stamp
        return True, self.config.mail_push != "off"


def _poll_loop(poller: MailPoller, stop: threading.Event, interval_s: float,
               first_delay_s: float = FIRST_DELAY_S, name: str | None = None) -> None:
    """Check the mail until stop is set. A failed check never ends the loop.

    With a name, every round is marked for the sign of life (watch.tick_mark, O-01); the first mark comes before
    the start delay, so a freshly started thread is never reported as silent.
    """
    from .watch import tick_mark

    if name:
        tick_mark(name, interval_s)
    if stop.wait(first_delay_s):
        return
    while True:
        try:
            poller.tick()
        except Exception as exc:  # noqa: BLE001 - log the type only, keep polling
            log.error("mail poll failed: %s", type(exc).__name__)
        if name:
            tick_mark(name, interval_s)
        if stop.wait(interval_s):
            return


def start_mail_poll_thread(config: "Config", stop: threading.Event,
                           notifier: "Notifier") -> threading.Thread | None:
    """The mail check every PA_MAIL_POLL_MIN minutes, or None when it is off or mail is not configured."""
    if not config.mail_poll_min:
        return None
    service = MailService.from_config(config)
    if service is None:
        log.info("PA_MAIL_POLL_MIN is set but mail is not configured (PA_MAIL_CONFIG): no mail check")
        return None
    poller = MailPoller(config, service, notifier)
    thread = threading.Thread(target=_poll_loop, args=(poller, stop, config.mail_poll_min * 60.0),
                              kwargs={"name": "mail-poll"}, daemon=True, name="mail-poll")
    thread.start()
    log.info("mail check every %d min (push: %s, sort: %s)", config.mail_poll_min, config.mail_push,
             "on" if config.mail_sort else "off")
    return thread
