<script>
  import { api, ApiError } from '../lib/api.js';
  import { signedOut } from '../lib/session.svelte.js';
  import { when } from '../lib/format.js';
  import BrowserNotices from '../components/BrowserNotices.svelte';

  // System: shows what GET /api/system delivers as states with words and a shape, never by colour alone. No key,
  // token or address is ever listed. The one switch (Hinweise im Browser) changes only this device.
  let sys = $state(null);
  let load = $state('loading'); // loading | ready | error
  let stale = $state(false); // a refresh failed after the first load: what is shown may be old
  let heading;

  async function refresh(background = false) {
    try {
      sys = await api('/api/system', { background });
      load = 'ready';
      stale = false;
    } catch (e) {
      if (e instanceof ApiError && e.status === 401) signedOut();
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

  // ok = a circle, warn = a square, off = a triangle (see .state in app.css)
  const row = (name, tone, text) => ({ name, tone, text });
  const health = $derived(sys?.health ?? null);

  const services = $derived.by(() => {
    if (!sys) return [];
    const agent = health?.agent;
    return [
      row('Web-App', 'ok', 'läuft'),
      health
        ? row('Assistent', agent.state === 'ok' ? 'ok' : 'warn',
          agent.state === 'ok' ? `Lebenszeichen ${when(agent.time)}`
            : agent.state === 'stale' ? `kein Lebenszeichen seit ${when(agent.time)}` : 'noch kein Lebenszeichen')
        : null,
      health?.settings?.state === 'dropped'
        ? row('Gespeicherte Einstellungen', 'warn', `gelten teilweise nicht: ${(health.settings.dropped ?? []).join(', ')}`)
        : null,
      row('Freigaben', sys.approvals ? 'ok' : 'off', sys.approvals ? 'bereit' : 'ausgeschaltet'),
      row('Anruf bei Eskalation', sys.phone_escalation ? 'ok' : 'off', sys.phone_escalation ? 'eingeschaltet' : 'ausgeschaltet'),
    ].filter(Boolean);
  });

  const backup = $derived.by(() => {
    const b = health?.backup;
    if (!b) return null;
    return b.state === 'ok' ? row('Zuletzt gesichert', 'ok', when(b.time))
      : b.state === 'old' ? row('Zuletzt gesichert', 'warn', `${when(b.time)}, das ist zu lange her`)
        : b.state === 'bad' ? row('Zuletzt gesichert', 'warn', 'die letzte Sicherung fehlt, ist beschädigt oder ungeprüft')
          : row('Zuletzt gesichert', 'off', 'noch keine Sicherung');
  });
  const probe = $derived.by(() => {
    const p = health?.probe;
    if (!p) return null;
    return p.state === 'ok' ? row('Wiederherstellungsprobe', 'ok', `${when(p.time)}, bestanden`)
      : p.state === 'old' ? row('Wiederherstellungsprobe', 'warn', `${when(p.time)}, die wöchentliche Probe fehlt`)
        : p.state === 'failed' ? row('Wiederherstellungsprobe', 'warn', `${when(p.time)}, fehlgeschlagen`)
          : row('Wiederherstellungsprobe', 'off', 'noch keine Probe');
  });

  const MAIL_STATE = {
    ok: { tone: 'ok', text: 'verbunden' },
    refused: { tone: 'warn', text: 'Anmeldung abgelehnt' },
    error: { tone: 'warn', text: 'Abruf gescheitert' },
    never: { tone: 'off', text: 'noch nie abgerufen' },
  };
  const MODULE_NAMES = { brief: 'Morgenbrief', tasks: 'Aufgaben', domains: 'Bereiche', telegram: 'Telegram', voice: 'Sprache', focus: 'Fokus', mail: 'Mail' };
  const brief = $derived(Array.isArray(sys?.brief_time) ? sys.brief_time.map((n) => String(n).padStart(2, '0')).join(':') : null);
  const access = $derived(sys?.access_mode === 'api' ? 'API-Schlüssel mit Kostenwächter' : sys?.access_mode === 'subscription' ? 'Abo der Person' : String(sys?.access_mode ?? ''));
</script>

<div class="panel enter">
  <h1 bind:this={heading} tabindex="-1">System</h1>

  {#if load === 'loading'}
    <p class="empty" role="status">Der Zustand wird geladen.</p>
  {:else if load === 'error'}
    <p class="error" role="alert">
      Der Zustand konnte nicht geladen werden.
      <button class="linkish" type="button" onclick={() => { load = 'loading'; refresh(); }}>Noch einmal versuchen</button>
    </p>
  {:else}
    <p class="lead">Hier siehst du, ob alles läuft. Die Seite zeigt nur an. Nur der Schalter bei den Hinweisen betrifft dieses Gerät.</p>
    {#if stale}
      <p class="error" role="alert">Der Zustand konnte nicht aktualisiert werden. Die Anzeige unten ist vielleicht nicht mehr aktuell.</p>
      <button class="linkish" type="button" onclick={() => refresh()}>Noch einmal laden</button>
    {/if}
    <div class="set-grid">
      <section class="card set-card" aria-labelledby="sv-h">
        <h2 id="sv-h">Dienste</h2>
        <ul class="svc">
          {#each services as s (s.name)}
            <li><span class="nm">{s.name}</span><span class="state" class:warn={s.tone === 'warn'} class:off={s.tone === 'off'}><i aria-hidden="true"></i>{s.text}</span></li>
          {/each}
        </ul>
      </section>

      <section class="card set-card" aria-labelledby="sb-h">
        <h2 id="sb-h">Sicherung</h2>
        <p class="small set-hint">Täglich wird gesichert, einmal pro Woche wird eine Wiederherstellung geprobt.</p>
        {#if backup}
          <ul class="svc">
            {#each [backup, probe] as s (s.name)}
              <li><span class="nm">{s.name}</span><span class="state" class:warn={s.tone === 'warn'} class:off={s.tone === 'off'}><i aria-hidden="true"></i>{s.text}</span></li>
            {/each}
          </ul>
        {:else}
          <p class="empty">Noch keine Daten.</p>
          <small class="muted">Der Server liefert den Zustand der Sicherung nicht mit.</small>
        {/if}
      </section>

      <section class="card set-card" aria-labelledby="sm-h">
        <h2 id="sm-h">Module</h2>
        <p class="small set-hint">Diese Bausteine sind eingeschaltet.</p>
        {#if sys.modules?.length}
          <ul class="chips">
            {#each sys.modules as m (m)}<li>{MODULE_NAMES[m] ?? m}</li>{/each}
          </ul>
        {:else}
          <p class="empty">Kein Modul eingeschaltet.</p>
        {/if}
        <dl class="meta tight">
          <div><dt>Zugang zum Modell</dt><dd>{access}</dd></div>
          <div><dt>Sprache</dt><dd>{sys.language === 'de' ? 'Deutsch' : sys.language === 'en' ? 'Englisch' : sys.language}</dd></div>
          <div><dt>Morgenbrief</dt><dd class="num">{brief ? `um ${brief} Uhr` : 'aus'}</dd></div>
        </dl>
      </section>

      <section class="card set-card" aria-labelledby="mp-h">
        <h2 id="mp-h">Postfächer</h2>
        {#if !sys.mail}
          <p class="empty">Noch keine Daten.</p>
          <small class="muted">Der Server liefert den Zustand der Postfächer nicht mit.</small>
        {:else if !sys.mail.configured || !sys.mail.accounts.length}
          <p class="empty">Noch kein Postfach verbunden.</p>
        {:else}
          <ul class="svc">
            {#each sys.mail.accounts as a (a.name)}
              {@const m = MAIL_STATE[a.state] ?? MAIL_STATE.never}
              <li><span class="nm">{a.name}</span><span class="state" class:warn={m.tone === 'warn'} class:off={m.tone === 'off'}><i aria-hidden="true"></i>{m.text}</span></li>
            {/each}
          </ul>
        {/if}
        <small class="muted">Adressen und Passwörter zeigt diese Seite nie. <a href="#/verbindungen">Mehr unter Verbindungen</a>.</small>
      </section>

      <BrowserNotices pushKey={sys.push_key ?? ''} />
    </div>
  {/if}
</div>
