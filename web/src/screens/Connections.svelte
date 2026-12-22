<script>
  import { api, ApiError } from '../lib/api.js';
  import { signedOut } from '../lib/session.svelte.js';
  import { when } from '../lib/format.js';

  // Verbindungen: read only. GET /api/mail/accounts delivers a name, a state word and a time per mailbox, nothing
  // else. There is no field for a password on this page and no call that could carry one: a password goes to the
  // mail worker through the operator, never through the web app. Names and codes from the server are data and are
  // shown as plain text.
  let view = $state(null); // { configured, available, poll, accounts: [{ name, state, checked_at, code? }] }
  let load = $state('loading'); // loading | ready | error | forbidden
  let stale = $state(false); // a refresh failed after the first load: what is shown may be old
  let heading;

  async function refresh(background = false) {
    try {
      view = await api('/api/mail/accounts', { background });
      load = 'ready';
      stale = false;
    } catch (e) {
      if (e instanceof ApiError && e.status === 401) signedOut();
      else if (e instanceof ApiError && e.status === 403) load = 'forbidden';
      else if (load !== 'ready') load = 'error';
      else stale = true;
    }
  }

  $effect(() => {
    refresh();
    heading?.focus({ preventScroll: true });
    const timer = setInterval(() => { if (!document.hidden) refresh(true); }, 60000);
    return () => clearInterval(timer);
  });

  // ok = a circle, warn = a square, off = a triangle (see .state in app.css); the words carry the meaning
  const CODE_TEXT = {
    timeout: 'Das Postfach hat nicht rechtzeitig geantwortet.',
    connect: 'Das Postfach ist nicht erreichbar.',
    tls: 'Die sichere Verbindung zum Postfach ist fehlgeschlagen.',
    folder_missing: 'Einen eingestellten Ordner gibt es im Postfach nicht.',
    protocol: 'Das Postfach hat unerwartet geantwortet.',
  };
  function describe(a) {
    switch (a.state) {
      case 'ok': return { tone: 'ok', head: 'verbunden', detail: `zuletzt abgerufen ${when(a.checked_at)}` };
      case 'refused': return { tone: 'warn', head: 'Anmeldung abgelehnt', detail: 'Der Abruf ist pausiert, bis die Zugangsdaten erneuert sind.' };
      case 'error': return { tone: 'warn', head: 'Abruf gescheitert', detail: CODE_TEXT[a.code] ?? 'Der Abruf ist gescheitert.' };
      default: return { tone: 'off', head: 'noch nie abgerufen', detail: 'Es gibt noch keinen Abruf.' };
    }
  }
  const accounts = $derived((view?.accounts ?? []).map((a) => ({ ...a, ...describe(a) })));
</script>

<div class="panel enter">
  <h1 bind:this={heading} tabindex="-1">Verbindungen</h1>

  {#if load === 'loading'}
    <p class="empty" role="status">Die Verbindungen werden geladen.</p>
  {:else if load === 'forbidden'}
    <p class="lead">Dein Konto darf die Verbindungen nicht ansehen.</p>
  {:else if load === 'error'}
    <p class="error" role="alert">
      Die Verbindungen konnten nicht geladen werden.
      <button class="linkish" type="button" onclick={() => { load = 'loading'; refresh(); }}>Noch einmal versuchen</button>
    </p>
  {:else}
    <p class="lead">Hier siehst du, womit der Assistent verbunden ist und ob es klappt. Die Seite zeigt nur an. Passwörter gibst du hier nie ein.</p>
    {#if stale}
      <p class="error" role="alert">Die Anzeige konnte nicht aktualisiert werden und ist vielleicht nicht mehr aktuell.</p>
      <button class="linkish" type="button" onclick={() => refresh()}>Noch einmal laden</button>
    {/if}
    <div class="set-grid">
      <section class="card set-card" aria-labelledby="cm-h">
        <h2 id="cm-h">Postfächer</h2>
        {#if !view.configured}
          <p class="empty">Noch kein Postfach verbunden.</p>
          <small class="muted">Mail ist beim Assistenten nicht eingeschaltet.</small>
        {:else}
          {#if !view.available}
            <p class="state warn"><i aria-hidden="true"></i>Der Mail-Dienst ist gerade nicht erreichbar. Die Angaben unten stammen aus dem letzten Abruf.</p>
          {/if}
          {#if accounts.length}
            <ul class="svc">
              {#each accounts as a (a.name)}
                <li>
                  <span class="nm">{a.name}</span>
                  <span class="state" class:warn={a.tone === 'warn'} class:off={a.tone === 'off'}><i aria-hidden="true"></i>{a.head}</span>
                  <span class="small cm-detail">{a.detail}</span>
                </li>
              {/each}
            </ul>
            <small class="muted">{view.poll ? 'Neue Mails holt der Assistent regelmäßig von selbst.' : 'Der Assistent holt Mails nur, wenn du danach fragst.'}</small>
          {:else}
            <p class="empty">Noch kein Postfach verbunden.</p>
          {/if}
        {/if}
      </section>

      <section class="card set-card" aria-labelledby="ck-h">
        <h2 id="ck-h">Kalender</h2>
        <p class="state off"><i aria-hidden="true"></i>noch nicht verfügbar</p>
        <small class="muted">Kalender kannst du hier anbinden, sobald diese Funktion fertig ist.</small>
      </section>

      <section class="card set-card cm-guide" aria-labelledby="cg-h">
        <h2 id="cg-h">So verbindest du ein Postfach</h2>
        <p class="small set-hint">Drei Schritte. Dein normales Passwort brauchst du dafür nie.</p>
        <ol class="steps">
          <li>
            <strong>App-Passwort anlegen.</strong>
            Das ist ein eigenes Passwort nur für den Assistenten. Du findest es in den Sicherheits-Einstellungen deines Mail-Anbieters, meist unter „App-Passwörter“ oder „Passwörter für Apps“. Bei manchen Anbietern musst du dort zuerst den Zugriff über IMAP oder die „Bestätigung in zwei Schritten“ einschalten. Das Passwort wird nur einmal angezeigt: Schreib es kurz auf oder lass das Fenster offen.
          </li>
          <li>
            <strong>Zugangsdaten sicher übergeben.</strong>
            Das App-Passwort tippst du nicht in diese Seite. Es kommt in die geschützte Mail-Konfiguration auf dem Server, die nur der Mail-Dienst lesen kann. Gib die Daten dafür an die Person, die den Assistenten betreibt: Anbieter, Mail-Adresse und das App-Passwort.
          </li>
          <li>
            <strong>Zustand hier prüfen.</strong>
            Danach erscheint das Postfach oben. „Verbunden“ heißt, der erste Abruf hat geklappt. Steht dort „Anmeldung abgelehnt“, stimmt das App-Passwort nicht oder wurde widerrufen. Dann legst du ein neues an und gibst es wieder weiter.
          </li>
        </ol>
        <p class="small">Ein Postfach entfernen lässt du genauso vom Betreiber machen. Danach verschwindet es hier.</p>
      </section>
    </div>
  {/if}
</div>

<style>
  .cm-detail { flex-basis: 100%; }
  .steps { margin: 14px 0 0; padding: 0; list-style: none; counter-reset: step; display: grid; gap: 16px; }
  .steps li { counter-increment: step; position: relative; padding-left: 36px; font-size: 15px; color: var(--text-2); max-width: 62ch; }
  .steps li::before {
    content: counter(step);
    position: absolute; left: 0; top: 0; width: 24px; height: 24px; border-radius: 50%;
    border: 1px solid var(--border-strong); display: grid; place-items: center; font-size: 13px; font-weight: 600; color: var(--text);
  }
  .steps strong { display: block; color: var(--text); font-weight: 600; margin-bottom: 2px; }
  .cm-guide { grid-column: 1 / -1; }
  .set-card > .state { margin: 8px 0 4px; }
  .set-card > small { display: block; margin-top: 10px; }
  @media (min-width: 900px) { .steps { grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 28px; } }
  .cm-guide > p.small:last-child { margin-top: 22px; }
</style>
