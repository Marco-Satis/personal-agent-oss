<script>
  import { api, ApiError, explain } from '../lib/api.js';
  import { signedOut } from '../lib/session.svelte.js';
  import { router } from '../lib/router.svelte.js';
  import { listen } from '../lib/live.js';
  import { EXPIRY_TICK_MS, expiryText, secondsLeft } from '../lib/format.js';
  import ConfirmDialog from '../components/ConfirmDialog.svelte';

  // Freigaben: what /api/approvals lists, decided with POST /api/approvals/<id>. Everything in an entry (summary,
  // tool, origin) is model or tool text: it is shown as text only, never as markup. A level 3 "allow" asks the
  // server first; only if it answers "confirm required" does the send-code dialog open (the server decides).
  let approvals = $state(null); // null until the first answer
  let load = $state('loading'); // loading | ready | error | forbidden
  let stale = $state(false); // a refresh failed after the list had loaded: the list may no longer be current
  let live = $state('connecting');
  let busy = $state('');
  let notice = $state({ kind: '', text: '' }); // kind: ok | error
  let asking = $state(null); // { entry, decision } waiting for the send code
  let decided = $state([]); // this visit only: { id, level, summary, outcome }
  let heading;
  let seq = 0; // of the last list request: an older answer never replaces a newer one
  let loadedAt = 0; // the server names the time left at this moment
  let clock = $state(0);

  const open = $derived(approvals ?? []);
  const selected = $derived(router.param ? open.find((a) => a.id === router.param) : null);

  const originText = (origin) => {
    const o = String(origin || '');
    if (o === 'chat') return 'Chat';
    if (o === 'telegram') return 'Telegram';
    if (o === 'mail') return 'Mail-Arbeiter';
    return o.startsWith('task') ? `Hintergrundaufgabe (${o.replace(/^task\s*/, '')})` : o || 'unbekannt';
  };
  const left = (entry) => secondsLeft(entry.expires_in, loadedAt, clock);
  const short = (text, n = 140) => (text.length > n ? `${text.slice(0, n)}…` : text);

  async function refresh(background = false) {
    const own = ++seq;
    try {
      const next = (await api('/api/approvals', { background })).approvals ?? [];
      if (own !== seq) return;
      loadedAt = Date.now();
      clock = loadedAt;
      approvals = next;
      load = 'ready';
      stale = false;
    } catch (e) {
      if (e instanceof ApiError && e.status === 401) { signedOut(); return; }
      if (own !== seq) return;
      if (e instanceof ApiError && e.status === 403) load = 'forbidden';
      else if (load !== 'ready') load = 'error';
      else stale = true;
    }
  }

  $effect(() => {
    refresh();
    const stop = listen(['approval.new', 'approval.resolved', 'reset'], () => refresh(true), (s) => { live = s; });
    const visible = () => { if (!document.hidden) refresh(); };
    document.addEventListener('visibilitychange', visible);
    // The time left runs down on the screen as well; when one is over, the server has the list without it.
    const ticker = setInterval(() => {
      clock = Date.now();
      if (!document.hidden && approvals?.some((a) => left(a) === 0)) refresh(true);
    }, EXPIRY_TICK_MS);
    return () => { clearInterval(ticker); stop(); document.removeEventListener('visibilitychange', visible); };
  });

  // Move focus to the heading when the view changes (list <-> detail), so a screen reader starts at the top.
  $effect(() => {
    // A message belongs to the approval that was just decided: it must not stand above the next one.
    if (router.param) notice = { kind: '', text: '' };
    heading?.focus({ preventScroll: true });
  });

  // Too many wrong entries lock level 3 for a while. The server denies the request with it, so the list has changed.
  const levelLocked = (e) => e.status === 403 && e.body.error === 'level-3 approvals are locked';

  function problemText(e, entry, decision) {
    if (e instanceof ApiError) {
      if (levelLocked(e)) {
        return 'Freigaben der Stufe 3 sind nach zu vielen falschen Eingaben bis zu 24 Stunden gesperrt. Diese Anfrage wurde abgelehnt.';
      }
      if (e.status === 403 && /another owner/.test(String(e.body.error))) {
        return 'Das muss eine andere Inhaberin oder ein anderer Inhaber freigeben (Vier-Augen-Regel). Ablehnen kannst du trotzdem.';
      }
      if (e.status === 403) return 'Diese Entscheidung ist für deine Rolle nicht vorgesehen.';
      if (e.status === 404) return 'Diese Freigabe ist schon entschieden oder abgelaufen.';
      if (e.status === 400 && decision === 'allow' && entry.link_only) {
        return 'Diese Freigabe läuft nur über den Link in der Benachrichtigung, weil der Sende-Code dort geprüft wird. Hier kannst du sie ablehnen.';
      }
    }
    return explain(e);
  }

  async function send(entry, decision) {
    busy = entry.id;
    notice = { kind: '', text: '' };
    try {
      await api(`/api/approvals/${encodeURIComponent(entry.id)}`, { method: 'POST', body: { decision } });
      decided = [{ id: entry.id, level: entry.level, summary: entry.summary, outcome: decision }, ...decided].slice(0, 20);
      // The person may have opened the next approval meanwhile: then stay there and name the one that is done.
      if (router.param && router.param !== entry.id) {
        notice = { kind: 'ok', text: `Freigabe Nr. ${entry.number} ist ${decision === 'allow' ? 'freigegeben' : 'abgelehnt'}.` };
      } else {
        notice = { kind: 'ok', text: decision === 'allow' ? 'Freigegeben.' : 'Abgelehnt.' };
        if (router.param) location.hash = '#/freigaben';
      }
      await refresh();
    } catch (e) {
      if (e instanceof ApiError && e.status === 401) { signedOut(); return; }
      if (e instanceof ApiError && e.status === 403 && e.body.error === 'confirm required') {
        if (router.param === entry.id) asking = { entry, decision };
        else notice = { kind: 'error', text: `Freigabe Nr. ${entry.number} braucht noch den Sende-Code. Öffne sie und entscheide dort noch einmal.` };
        return;
      }
      const which = router.param === entry.id ? '' : `Freigabe Nr. ${entry.number}: `;
      notice = { kind: 'error', text: which + problemText(e, entry, decision) };
      if (e instanceof ApiError && (e.status === 404 || levelLocked(e))) await refresh();
    } finally {
      busy = '';
    }
  }

  function confirmed() {
    const { entry, decision } = asking;
    asking = null;
    send(entry, decision);
  }
  function cancelled() {
    asking = null;
    notice = { kind: 'error', text: 'Nicht bestätigt, die Freigabe wartet weiter.' };
  }
</script>

<div class="panel enter">
  <h1 bind:this={heading} tabindex="-1">{selected ? `Freigabe Nr. ${selected.number}` : 'Freigaben'}</h1>

  {#if load === 'loading'}
    <p class="empty" role="status">Die Freigaben werden geladen.</p>
  {:else if load === 'forbidden'}
    <p class="lead">Dein Konto entscheidet keine Freigaben.</p>
  {:else if load === 'error'}
    <p class="error" role="alert">
      Die Freigaben konnten nicht geladen werden.
      <button class="linkish" type="button" onclick={() => { load = 'loading'; refresh(); }}>Noch einmal versuchen</button>
    </p>
  {:else}
    {#if stale}
      <p class="error" role="alert">Die Liste konnte nicht aktualisiert werden und ist vielleicht nicht mehr aktuell.</p>
      <button class="linkish" type="button" onclick={() => refresh()}>Noch einmal laden</button>
    {/if}
    <div role="status">
      {#if notice.kind === 'ok'}<p class="status-line"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M5 12.5l4.5 4.5L19 7.5"/></svg><span>{notice.text}</span></p>{/if}
    </div>
    {#if notice.kind === 'error'}<p class="error" role="alert">{notice.text}</p>{/if}

    {#if router.param && selected}
      <p class="back"><a href="#/freigaben">← Alle Freigaben</a></p>
      <article class="card detail">
        <div class="detail-head">
          <span class="lvl" class:l3={selected.level >= 3}>Stufe {selected.level}</span>
          <span class="muted num">{expiryText(left(selected))}</span>
        </div>
        <h2 class="what">Was der Assistent tun will</h2>
        <p class="summary">{selected.summary}</p>
        <dl class="meta">
          <div><dt>Werkzeug</dt><dd>{selected.tool}</dd></div>
          <div><dt>Ausgelöst durch</dt><dd>{originText(selected.origin)}</dd></div>
        </dl>
        {#if selected.context}
          <p class="status-line warn"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true"><path d="M12 4l9 16H3z"/><path d="M12 10v4M12 17v.5"/></svg><span>Der Auftrag kann aus Notiztext oder einer Erweiterung stammen. Lies ihn genau, bevor du freigibst.</span></p>
        {/if}
        {#if selected.link_only}
          <p class="small hint">Freigeben geht nur über den Link in der Benachrichtigung, weil dort der Sende-Code geprüft wird. Ablehnen geht hier.</p>
        {:else if selected.level >= 3}
          <p class="small hint">Stufe 3 betrifft Senden, Löschen oder Bezahlen. Ist deine letzte Bestätigung älter als fünf Minuten, fragt die Seite nach dem aktuellen Sende-Code aus der Authenticator-App.</p>
        {/if}
        <div class="row actions">
          {#if !selected.link_only}
            <button type="button" class="btn primary" disabled={busy === selected.id || left(selected) === 0} onclick={() => send(selected, 'allow')}>Freigeben</button>
          {/if}
          <button type="button" class="btn" disabled={busy === selected.id || left(selected) === 0} onclick={() => send(selected, 'deny')}>Ablehnen</button>
        </div>
      </article>
    {:else}
      {#if router.param && notice.kind !== 'error'}
        <p class="status-line warn" role="status"><span>Diese Freigabe gibt es nicht mehr. Sie ist entschieden oder abgelaufen.</span></p>
      {/if}
      <p class="lead">Der Assistent bereitet vor, du entscheidest. Schreiben braucht ein Okay (Stufe&nbsp;2), Senden, Löschen oder Bezahlen zusätzlich den Sende-Code (Stufe&nbsp;3).</p>
      <section class="card list-card" aria-labelledby="open-h">
        <div class="sec-head">
          <h2 id="open-h">Wartet auf dich</h2>
          <span class="count num" class:attn={open.length > 0}>{open.length ? `${open.length} offen` : 'nichts offen'}</span>
        </div>
        {#if open.length}
          <ul>
            {#each open as entry (entry.id)}
              <li class="need-row">
                <div class="need-body">
                  <b><span class="lvl" class:l3={entry.level >= 3}>Stufe {entry.level}</span>{short(entry.summary)}</b>
                  <small class="num">Nr. {entry.number}, {originText(entry.origin)}, {expiryText(left(entry))}</small>
                </div>
                <a class="btn sm" href={`#/freigaben/${encodeURIComponent(entry.id)}`} aria-label={`Prüfen: ${short(entry.summary, 60)}`}>Prüfen</a>
              </li>
            {/each}
          </ul>
        {:else}
          <p class="empty">Gerade wartet nichts auf dich.</p>
        {/if}
      </section>

      {#if decided.length}
        <section class="decided" aria-labelledby="dec-h">
          <h2 id="dec-h">Entschieden in dieser Sitzung</h2>
          <ul>
            {#each decided as d (d.id)}
              <li><span class="state" class:off={d.outcome === 'deny'}><i></i>{d.outcome === 'allow' ? 'Freigegeben' : 'Abgelehnt'}</span><span class="d-text">{short(d.summary, 100)}</span></li>
            {/each}
          </ul>
        </section>
      {/if}
      <p class="small live-note">{live === 'on' ? 'Live verbunden, neue Freigaben erscheinen sofort.' : live === 'off' ? 'Live-Verbindung getrennt, sie wird neu aufgebaut. Die Liste lädt dann selbst neu.' : 'Verbindung wird aufgebaut.'}</p>
    {/if}
  {/if}
</div>

{#if asking}
  <ConfirmDialog onconfirmed={confirmed} oncancel={cancelled} reason="Stufe 3 braucht eine frische Bestätigung." />
{/if}
