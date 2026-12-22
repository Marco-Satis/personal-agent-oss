<script>
  import { untrack } from 'svelte';
  import { api, ApiError, explain } from '../lib/api.js';
  import { session, signedOut } from '../lib/session.svelte.js';
  import { listen } from '../lib/live.js';
  import { setOrbState, setPaused, isPaused, prefersReducedMotion } from '../lib/orb.js';
  import { EXPIRY_TICK_MS, expiryText, secondsLeft } from '../lib/format.js';
  import OrbStage from '../layout/OrbStage.svelte';
  import OpenPoints from '../components/OpenPoints.svelte';
  import AddForm from '../components/AddForm.svelte';
  import ConfirmDialog from '../components/ConfirmDialog.svelte';

  // Heute: what /api/today and /api/approvals deliver. Everything that arrives is shown as text, never as markup.
  // A source that does not exist yet says "noch keine Daten" and nothing else.
  let today = $state(null);
  let approvals = $state(null); // null: not allowed to see them
  let approvalsError = $state(false); // the last load failed: do not show a possibly outdated list as if it were current
  let load = $state('loading'); // loading | ready | error
  let stale = $state(false); // a refresh failed after the first load: what is shown may be out of date
  let live = $state('connecting'); // connecting | on | off
  let paused = $state(isPaused());
  const reduced = prefersReducedMotion();

  let now = $state(new Date()); // set again on every load: the page may stay open over night
  const hour = $derived(now.getHours());
  const hello = $derived(hour >= 4 && hour < 11 ? 'Guten Morgen' : hour >= 11 && hour < 17 ? 'Guten Tag' : 'Guten Abend');
  const name = $derived(session.user ? session.user.charAt(0).toUpperCase() + session.user.slice(1) : '');
  const dateLine = $derived(new Intl.DateTimeFormat('de-DE', { weekday: 'long', day: 'numeric', month: 'long' }).format(now));
  const monthName = $derived(new Intl.DateTimeFormat('de-DE', { month: 'long' }).format(now));

  const lists = $derived(today?.focus?.lists ?? []);
  const own = $derived(lists.find((l) => l.kind === 'own'));
  const others = $derived(lists.filter((l) => l.kind !== 'own'));
  const doneCount = (l) => l.items.filter((i) => i.done).length;
  // "2026-12-20" -> "20.12." (with the year when it is not this year)
  function dateText(iso) {
    const m = /^(\d{4})-(\d{2})-(\d{2})$/.exec(iso || '');
    if (!m) return iso || '';
    return `${m[3]}.${m[2]}.` + (Number(m[1]) === new Date().getFullYear() ? '' : m[1]);
  }
  const inbox = $derived(today?.focus?.inbox ?? []);
  const joy = $derived(today?.focus?.joy ?? []);
  const pending = $derived(approvals && !approvalsError ? approvals.length : (today?.approvals_pending ?? 0));

  const needsLine = $derived(
    pending === 0 ? 'Gerade wartet nichts auf dein Okay.'
      : pending === 1 ? 'Eine Freigabe wartet auf dein Okay.' : `${pending} Freigaben warten auf dein Okay.`,
  );

  function fail(e) {
    if (e instanceof ApiError && e.status === 401) signedOut();
  }

  // Numbers of the last requests: an answer that comes late never replaces a newer one.
  let todaySeq = 0;
  let todaySettled = 0;
  let approvalsSeq = 0;
  let approvalsAt = 0; // the server names the time left at this moment
  let clock = $state(0);
  const left = (entry) => secondsLeft(entry.expires_in, approvalsAt, clock);

  // `background`: nobody asked for it, a live event or an expired approval did (see lib/api.js).
  async function loadToday(background = false) {
    const own = ++todaySeq;
    now = new Date();
    try {
      const next = await api('/api/today', { background });
      if (own !== todaySeq) return;
      todaySettled = own;
      today = next;
      load = 'ready';
      stale = false;
    } catch (e) {
      fail(e);
      if (own !== todaySeq) return;
      todaySettled = own;
      if (load === 'ready') stale = true;
      else load = 'error';
    }
  }

  async function loadApprovals(background = false) {
    const own = ++approvalsSeq;
    try {
      const next = (await api('/api/approvals', { background })).approvals ?? [];
      if (own !== approvalsSeq) return;
      approvalsAt = Date.now();
      clock = approvalsAt;
      approvals = next;
      approvalsError = false;
    } catch (e) {
      fail(e);
      if (own !== approvalsSeq) return;
      if (e instanceof ApiError && e.status === 403) {
        approvals = null;
        approvalsError = false;
      } else if (!(e instanceof ApiError && e.status === 401)) {
        approvalsError = true;
      }
    }
  }

  const refresh = () => Promise.all([loadToday(), loadApprovals()]);

  // Writing to the lists (stage B2). Every change goes to the server, which decides (rights, limits, second factor)
  // and answers with the new view of the lists. Its own texts are never shown: only the fixed codes below.
  let notice = $state({ kind: '', text: '' }); // kind: ok | error
  let ticking = $state([]); // ids with a request under way
  let targets = $state({}); // inbox id -> chosen list
  let dropping = $state(0); // inbox id waiting for the second "yes, drop it" click
  let asking = $state(0); // inbox id waiting for the send code
  let inboxHeading = $state();
  const TARGETS = { focus: 'Fokus', later: 'Später', shopping: 'Einkaufsliste', joy: 'Freudeinsel' };

  function problemText(e) {
    const code = e instanceof ApiError ? e.body.error : '';
    if (e instanceof ApiError) {
      if (e.status === 400) return 'Der Text ist leer oder länger als 300 Zeichen.';
      if (e.status === 403) return 'Das darfst du in dieser Liste nicht ändern.';
      if (e.status === 404) return code === 'module off' ? 'Das Modul „Fokus“ ist ausgeschaltet.' : 'Diesen Eintrag gibt es nicht mehr. Die Liste wird neu geladen.';
      if (e.status === 409 && code === 'full') return 'Der Fokus ist voll: höchstens drei offene Dinge. Erledige oder verschiebe zuerst eins.';
      if (e.status === 409) return 'Dieser Eintrag ist schon abgeschlossen. Die Liste wird neu geladen.';
      if (e.status === 503 && code === 'unavailable') return 'Die Fokus-Listen lassen sich gerade nicht ändern. Das Problem steht im Protokoll des Servers.';
    }
    return explain(e);
  }

  function failed(e) {
    if (e instanceof ApiError && e.status === 401) { signedOut(); return; }
    notice = { kind: 'error', text: problemText(e) };
    if (e instanceof ApiError && (e.status === 404 || e.status === 409)) loadToday();
  }

  async function send(path, body) {
    const res = await api(path, { method: 'POST', body });
    if (res?.focus && !res.focus.unavailable) {
      today.focus = res.focus;
      if (todaySettled !== todaySeq) loadToday(); // a load from before this change is under way: its lists are older
    } else loadToday();
    return res;
  }

  async function tick(item) {
    if (ticking.includes(item.id)) return;
    ticking = [...ticking, item.id];
    notice = { kind: '', text: '' };
    item.done = true; // shown at once, taken back below if the server says no
    try {
      await send(`/api/focus/${item.id}/done`, {});
      notice = { kind: 'ok', text: 'Erledigt.' };
    } catch (e) {
      item.done = false;
      failed(e);
    } finally {
      ticking = ticking.filter((id) => id !== item.id);
    }
  }

  async function add(list, text, shared = false) {
    notice = { kind: '', text: '' };
    try {
      const res = await send('/api/focus', shared ? { list, text, shared: true } : { list, text });
      notice = { kind: 'ok', text: res.landed !== list ? 'Hinzugefügt. Der Fokus ist voll, der Eintrag liegt in „Später“.' : 'Hinzugefügt.' };
      return true;
    } catch (e) {
      failed(e);
      return false;
    }
  }

  async function assign(item) {
    const list = targets[item.id];
    if (!list || ticking.includes(item.id)) return;
    ticking = [...ticking, item.id];
    notice = { kind: '', text: '' };
    try {
      await send(`/api/focus/${item.id}/move`, { list });
      const hidden = list === 'later' || list === 'shopping' ? ' Diese Liste zeigt die App noch nicht.' : '';
      notice = { kind: 'ok', text: `Zugeordnet: ${TARGETS[list]}.${hidden}` };
      inboxHeading?.focus({ preventScroll: true });
    } catch (e) {
      failed(e);
    } finally {
      ticking = ticking.filter((id) => id !== item.id);
    }
  }

  async function drop(id) {
    if (ticking.includes(id)) return; // a second click while the first request is under way would only produce a 409
    ticking = [...ticking, id];
    notice = { kind: '', text: '' };
    try {
      await send(`/api/focus/${id}/drop`, {});
      dropping = 0;
      notice = { kind: 'ok', text: 'Verworfen.' };
      inboxHeading?.focus({ preventScroll: true });
    } catch (e) {
      if (e instanceof ApiError && e.status === 403 && e.body?.error === 'confirm required') { asking = id; return; }
      dropping = 0;
      failed(e);
    } finally {
      ticking = ticking.filter((x) => x !== id);
    }
  }

  function confirmed() {
    const id = asking;
    asking = 0;
    drop(id);
  }
  function cancelled() {
    asking = 0;
    dropping = 0;
    notice = { kind: 'error', text: 'Nicht bestätigt, der Eintrag bleibt in der Inbox.' };
  }

  $effect(() => {
    untrack(() => refresh());
    const stop = listen(['approval.new', 'approval.resolved', 'reset'], () => { loadToday(true); loadApprovals(true); }, (s) => { live = s; });
    const visible = () => { if (!document.hidden) refresh(); };
    document.addEventListener('visibilitychange', visible);
    const ticker = setInterval(() => {
      clock = Date.now();
      if (!document.hidden && approvals?.some((a) => left(a) === 0)) loadApprovals(true);
    }, EXPIRY_TICK_MS);
    return () => { clearInterval(ticker); stop(); document.removeEventListener('visibilitychange', visible); };
  });

  $effect(() => {
    setOrbState(load === 'loading' ? 'think' : 'idle');
    return () => setOrbState('idle'); // the sphere in the header stays when this screen goes
  });

  function toggleMotion() {
    paused = !paused;
    setPaused(paused);
  }

  const stateText = $derived(load === 'loading' ? 'Lädt' : load === 'error' ? 'Keine Verbindung' : stale ? 'Nicht aktuell' : 'Bereit');
  const stateSub = $derived(
    load === 'error' ? 'Die Übersicht lässt sich gerade nicht laden.'
      : stale ? 'Die Übersicht ließ sich zuletzt nicht aktualisieren.'
      : live === 'on' ? 'Live verbunden, Änderungen erscheinen sofort.'
        : live === 'off' ? 'Live-Verbindung getrennt, sie wird neu aufgebaut. Die Seite lädt dann selbst neu.' : 'Verbindung wird aufgebaut.',
  );
</script>

<div class="layout enter">
  <div class="main-col">
    <section class="hello">
      <h1>{hello}{name ? `, ${name}` : ''}</h1>
      <p>{dateLine}. {needsLine}</p>
    </section>

    {#if stale}
      <p class="error" role="alert">
        Die Übersicht konnte nicht aktualisiert werden. Du siehst den letzten geladenen Stand.
        <button class="linkish" type="button" onclick={refresh}>Noch einmal laden</button>
      </p>
    {/if}
    {#if load === 'error'}
      <p class="error" role="alert">
        Die Übersicht konnte nicht geladen werden.
        <button class="linkish" type="button" onclick={() => { load = 'loading'; refresh(); }}>Noch einmal versuchen</button>
      </p>
    {:else if load === 'loading'}
      <p class="empty" role="status">Die Übersicht wird geladen.</p>
    {:else if today.focus === null}
      <p class="empty">Das Modul „Fokus“ ist auf diesem Server ausgeschaltet. Mit ihm erscheinen hier deine drei wichtigsten Dinge, die Inbox und die Freudeinsel.</p>
    {:else if today.focus.unavailable}
      <p class="error" role="alert">Die Fokus-Listen lassen sich gerade nicht lesen. Das Problem steht im Protokoll des Servers.</p>
    {:else}
      <div class="notice-bar">
        <div role="status">
          {#if notice.kind === 'ok'}<p class="status-line"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M5 12.5l4.5 4.5L19 7.5"/></svg><span>{notice.text}</span></p>{/if}
        </div>
        {#if notice.kind === 'error'}<p class="error" role="alert">{notice.text}</p>{/if}
      </div>
      <div class="focus" class:single={others.length === 0}>
        <article class="focus-main">
          <div class="sec-head">
            <h2><span class="dot a" aria-hidden="true"></span>Dein Fokus heute</h2>
            {#if own && own.items.length}<span class="count num">{doneCount(own)} von {own.items.length} erledigt</span>{/if}
          </div>
          {#if own && own.items.length}
            <ul>
              {#each own.items as item (item.id)}
                {@render taskRow(item, true)}
              {/each}
            </ul>
          {:else}
            <p class="empty">Noch nichts im Fokus. Pro Liste zählen höchstens drei Dinge für heute.</p>
          {/if}
          <AddForm id="add-own" label="Neu im Fokus" onadd={(text) => add('focus', text)} />
        </article>
        {#if others.length}
          <div class="focus-side">
            {#each others as list (list.kind + list.name)}
              <section>
                <div class="sec-head">
                  <h3><span class="dot" class:b={list.kind === 'other'} class:both={list.kind === 'shared'} aria-hidden="true"></span>{list.kind === 'shared' ? 'Gemeinsam' : list.name}</h3>
                  {#if list.items.length}<span class="count num">{doneCount(list)} von {list.items.length}</span>{/if}
                </div>
                {#if list.items.length}
                  <ul>
                    {#each list.items as item (item.id)}
                      {@render taskRow(item, list.kind === 'shared')}
                    {/each}
                  </ul>
                {:else}
                  <p class="empty">Noch nichts auf der Liste.</p>
                {/if}
                {#if list.kind === 'shared'}
                  <AddForm id="add-shared" label="Neu bei Gemeinsam" onadd={(text) => add('focus', text, true)} />
                {/if}
              </section>
            {/each}
          </div>
        {/if}
      </div>

      <div class="morning-below">
        <section>
          <div class="sec-head"><h2 bind:this={inboxHeading} tabindex="-1">Inbox</h2><span class="count num">{inbox.length} {inbox.length === 1 ? 'Gedanke' : 'Gedanken'}</span></div>
          {#if inbox.length}
            <ul class="inbox">
              {#each inbox as item (item.id)}
                <li class="in-row">
                  <p class="in-text">{item.text}</p>
                  {#if item.mine === false}
                    <p class="small">Diesen Gedanken hat ein anderes Konto eingetragen. Nur dort lässt er sich zuordnen oder verwerfen.</p>
                  {:else if dropping === item.id}
                    <div class="in-actions" role="group" aria-label={`Verwerfen bestätigen: ${item.text}`}>
                      <span class="small in-ask">Diesen Gedanken verwerfen?</span>
                      <button type="button" class="btn sm" onclick={() => { dropping = 0; }}>Abbrechen</button>
                      <button type="button" class="btn sm primary" disabled={ticking.includes(item.id)} onclick={() => drop(item.id)}>Ja, verwerfen</button>
                    </div>
                  {:else}
                    <div class="in-actions">
                      <label class="sr" for={`to-${item.id}`}>Liste für diesen Gedanken: {item.text}</label>
                      <select id={`to-${item.id}`} class="field in-select" bind:value={targets[item.id]}>
                        <option value="">Liste wählen</option>
                        {#each Object.entries(TARGETS) as [key, name] (key)}<option value={key}>{name}</option>{/each}
                      </select>
                      <button type="button" class="btn sm" disabled={!targets[item.id] || ticking.includes(item.id)} onclick={() => assign(item)} aria-label={`Zuordnen: ${item.text}`}>Zuordnen</button>
                      <button type="button" class="btn sm" disabled={ticking.includes(item.id)} onclick={() => { dropping = item.id; }} aria-label={`Verwerfen: ${item.text}`}>Verwerfen</button>
                    </div>
                  {/if}
                </li>
              {/each}
            </ul>
          {:else}
            <p class="empty">Die Inbox ist leer. Was dir einfällt, sagst du dem Assistenten, er legt es hier ab.</p>
          {/if}
          <AddForm id="add-inbox" label="Neuer Gedanke" onadd={(text) => add('inbox', text)} />
        </section>
        <aside>
          <div class="aside-block joy">
            <h3><span class="dot" aria-hidden="true"></span>Freudeinsel</h3>
            {#if joy.length}
              <p>{joy[0].text}</p>
              <small class="num">{joy.length === 1 ? 'Die einzige Idee auf der Liste.' : `${joy.length} Ideen auf der Liste.`}</small>
            {:else}
              <p class="empty">Noch keine Idee auf der Liste.</p>
            {/if}
            <AddForm id="add-joy" label="Neue Idee" onadd={(text) => add('joy', text)} />
          </div>
          <div class="aside-block goal">
            <h3>Umsatzziel {monthName}</h3>
            {#if today.goal}
              <p class="empty">Das Ziel liegt vor, die Anzeige kommt mit der nächsten Stufe.</p>
            {:else}
              <p class="empty">Noch keine Daten.</p>
              <small>Das Ziel erscheint, sobald eine Umsatzquelle angebunden ist.</small>
            {/if}
          </div>
        </aside>
      </div>
    {/if}
  </div>

  <div class="side">
    <section class="assist" aria-label="Assistent">
      <div class="assist-head">
        <div class="orb"><OrbStage /></div>
        <div class="orb-state" role="status">
          <b>{stateText}</b>
          <span>{stateSub}</span>
        </div>
      </div>
      {#if !reduced}
        <button class="linkish" type="button" aria-pressed={paused} onclick={toggleMotion}>{paused ? 'Animation fortsetzen' : 'Animation anhalten'}</button>
      {/if}
    </section>

    {#if load === 'ready' && today?.focus && !today.focus.unavailable}
      <OpenPoints points={today.focus.points ?? []} />
    {/if}

    {#if approvals !== null || approvalsError}
      <section class="needs" aria-labelledby="needs-h">
        <div class="sec-head">
          <h2 id="needs-h">Braucht dich</h2>
          <span class="count num" class:attn={!approvalsError && approvals.length > 0}>{approvalsError ? 'Stand unklar' : approvals.length ? `${approvals.length} offen` : 'nichts offen'}</span>
        </div>
        {#if approvalsError}
          <p class="error" role="alert">Die Freigaben konnten nicht geladen werden.</p>
          <button class="linkish" type="button" onclick={() => loadApprovals()}>Noch einmal versuchen</button>
        {:else if approvals.length}
          <ul>
            {#each approvals as entry (entry.id)}
              <li class="need">
                <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true"><circle cx="12" cy="12" r="9"/><path d="M12 7.5v5.5M12 16.5v.5"/></svg>
                <div>
                  <b>{entry.summary.length > 160 ? `${entry.summary.slice(0, 160)}…` : entry.summary}</b>
                  <small class="num">Stufe {entry.level}, {expiryText(left(entry))}</small>
                </div>
              </li>
            {/each}
          </ul>
          <p class="note"><a href="#/freigaben">Alle Freigaben ansehen und entscheiden</a></p>
        {:else}
          <p class="empty">Gerade wartet nichts auf dich.</p>
        {/if}
      </section>
    {/if}
  </div>
</div>

{#snippet taskRow(item, writable)}
  <li class="task" class:done={item.done}>
    {#if writable && !item.done}
      <button type="button" class="tick" aria-label={`Als erledigt abhaken: ${item.text}`} disabled={ticking.includes(item.id)} onclick={() => tick(item)}>
        <span class="mark" aria-hidden="true"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="3" stroke-linecap="round" stroke-linejoin="round"><path d="M5 12.5l4.5 4.5L19 7.5"/></svg></span>
      </button>
    {:else}
      <span class="mark" aria-hidden="true"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="3" stroke-linecap="round" stroke-linejoin="round"><path d="M5 12.5l4.5 4.5L19 7.5"/></svg></span>
    {/if}
    <span class="tbox">
      <span class="t">{#if item.done}<span class="sr">Erledigt: </span>{/if}{item.text}</span>
      {#if item.waiting && !item.done}
        <span class="wait" class:late={item.waiting.overdue}>
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/></svg>
          <span>Wartet auf {item.waiting.for}{#if item.waiting.until}{' '}<span class="nw">· bis {dateText(item.waiting.until)}</span>{/if}{#if item.waiting.overdue}{' '}<span class="nw">· <strong>überfällig</strong></span>{/if}</span>
        </span>
      {/if}
    </span>
  </li>
{/snippet}

{#if asking}
  <ConfirmDialog onconfirmed={confirmed} oncancel={cancelled} reason="Verwerfen löscht den Eintrag und braucht eine frische Bestätigung." />
{/if}
