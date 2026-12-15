// How the settings the server lists are shown. The server decides WHAT can be changed (GET /api/settings, the fixed
// list of design gate G2); this file only gives a key a German label, a hint and a kind of input. A key the server
// adds later still shows up (with its key as label and a plain text field), so nothing here widens the list.
// Telegram is gone as a channel (Marco 24.11.2026): those keys are not offered, they stay as the server has them.
export const HIDDEN = new Set(['PA_BRIEF_TELEGRAM', 'PA_MAIL_TELEGRAM', 'PA_TELEGRAM_MAX_TURNS_PER_HOUR']);

export const GROUP_TEXT = {
  day: { title: 'Tagesrhythmus', hint: 'Wann der Assistent von sich aus meldet.' },
  alarms: { title: 'Ruhezeit', hint: 'In dieser Zeit rufen Alarme nicht an. Ändern braucht den Sende-Code.' },
  language: { title: 'Sprache', hint: 'In welcher Sprache der Assistent schreibt.' },
  mail: { title: 'Mail', hint: 'Wie weit der Assistent in die Mails zurückschaut.' },
  notices: { title: 'Meldungen', hint: 'Wie ausführlich Meldungen über Aufgaben sind.' },
  voice: { title: 'Sprachnachrichten', hint: '' },
  modules: { title: 'Module', hint: 'Welche Bausteine laufen. Ändern braucht den Sende-Code und gilt nach einem Neustart.' },
  roadmap: { title: 'Roadmap', hint: 'Welche Datei die Roadmap-Seite anzeigt. Leer: die Seite ist nicht eingerichtet. Ändern braucht den Sende-Code.' },
  costs: { title: 'Kosten und Kontingent', hint: 'Grenzen, ab denen der Assistent anhält. Ändern braucht den Sende-Code.' },
};

export const KEY_TEXT = {
  PA_BRIEF_TIME: { label: 'Morgenbrief um', hint: 'Uhrzeit, zum Beispiel 07:30. Leer: kein Morgenbrief.', placeholder: '07:30', mode: 'text' },
  PA_BRIEF_POLISH: { label: 'Brief überarbeiten lassen', hint: 'Das Modell glättet den Brief vor dem Versand.', kind: 'switch' },
  PA_RHYTHM_MIDDAY: { label: 'Mittagsimpuls um', hint: 'Uhrzeit, leer: aus.', placeholder: '12:30', mode: 'text' },
  PA_RHYTHM_EVENING: { label: 'Abendrückblick um', hint: 'Uhrzeit, leer: aus.', placeholder: '18:30', mode: 'text' },
  PA_RHYTHM_WEEKLY: { label: 'Wochenrückblick', hint: 'Wochentag englisch und Uhrzeit, zum Beispiel fri 16:30. Leer: aus.', placeholder: 'fri 16:30', mode: 'text' },
  PA_QUIET_HOURS: { label: 'Ruhezeit von bis (volle Stunden)', hint: 'Zum Beispiel 23-7: von 23 bis 7 Uhr.', placeholder: '23-7', mode: 'text' },
  PA_LANGUAGE: { label: 'Sprache des Assistenten', kind: 'select', options: [['de', 'Deutsch'], ['en', 'Englisch']] },
  PA_MAIL_DAYS: { label: 'Mails der letzten Tage lesen', hint: 'Zahl von 1 bis 60.', mode: 'numeric' },
  PA_NOTIFY_TASK_DETAIL: { label: 'Meldung über Aufgaben', kind: 'select', options: [['counts', 'Nur Zahlen'], ['title', 'Mit Titel']] },
  PA_VOICE_MAX_S: { label: 'Längste Sprachnachricht in Sekunden', hint: 'Zahl von 5 bis 600.', mode: 'numeric' },
  PA_MODULES: { label: 'Aktive Module', hint: 'Namen mit Komma getrennt, zum Beispiel brief,focus,mail.', mode: 'text' },
  PA_SPEND_CAP_DAY_USD: { label: 'Tageslimit in US-Dollar', hint: 'Gilt nur im API-Betrieb.', mode: 'decimal' },
  PA_SPEND_CAP_MONTH_USD: { label: 'Monatslimit in US-Dollar', hint: 'Gilt nur im API-Betrieb.', mode: 'decimal' },
  PA_ROADMAP_FILE: { label: 'Roadmap-Datei', hint: 'Ort einer JSON-Datei auf dem Server. Wird nur gelesen.', mode: 'text' },
  PA_QUOTA_STOP: { label: 'Kontingent-Stopp', hint: 'Anteil von 0 bis 1. Bei 0.9 hält der Assistent ab 90 Prozent Auslastung an.', mode: 'decimal' },
  PA_TASK_QUOTA_STOP: { label: 'Kontingent-Stopp für Hintergrundaufgaben', hint: 'Anteil von 0 bis 1, höchstens der Wert oben.', mode: 'decimal' },
};
