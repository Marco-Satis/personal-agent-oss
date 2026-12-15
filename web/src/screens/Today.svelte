<script>
  import { api, ApiError } from '../lib/api.js';
  import { session, signedOut } from '../lib/session.svelte.js';
  import { setOrbState, setPaused, prefersReducedMotion } from '../lib/orb.js';
  import OrbStage from '../layout/OrbStage.svelte';

  // Heute: what /api/today and /api/approvals deliver. Everything that arrives is shown as text, never as markup.
  // A source that does not exist yet says "noch keine Daten" and nothing else.
  let today = $state(null);
  let approvals = $state(null); // null: not allowed to see them
  let approvalsError = $state(false); // the last load failed: do not show a possibly outdated list as if it were current
  let load = $state('loading'); // loading | ready | error
  let live = $state('connecting'); // connecting | on | off
  let paused = $state(false);
  const reduced = prefersReducedMotion();

  const now = new Date();
  const hour = now.getHours();
  const hello = hour >= 4 && hour < 11 ? 'Guten Morgen' : hour >= 11 && hour < 17 ? 'Guten Tag' : 'Guten Abend';
  const name = $derived(session.user ? session.user.charAt(0).toUpperCase() + session.user.slice(1) : '');
  const dateLine = new Intl.DateTimeFormat('de-DE', { weekday: 'long', day: 'numeric', month: 'long' }).format(now);
  const monthName = new Intl.DateTimeFormat('de-DE', { month: 'long' }).format(now);

  const lists = $derived(today?.focus?.lists ?? []);
  const own = $derived(lists.find((l) => l.kind === 'own'));
  const others = $derived(lists.filter((l) => l.kind !== 'own'));
  const doneCount = (l) => l.items.filter((i) => i.done).length;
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

  async function loadToday() {
    try {
      today = await api('/api/today');
      load = 'ready';
    } catch (e) {
      fail(e);
      if (load !== 'ready') load = 'error';
    }
  }

  async function loadApprovals() {
    try {
      approvals = (await api('/api/approvals')).approvals ?? [];
      approvalsError = false;
    } catch (e) {
      fail(e);
      if (e instanceof ApiError && e.status === 403) {
        approvals = null;
        approvalsError = false;
      } else if (!(e instanceof ApiError && e.status === 401)) {
        approvalsError = true;
      }
    }
  }

  const refresh = () => Promise.all([loadToday(), loadApprovals()]);

  $effect(() => {
    refresh();
    const source = new EventSource('/api/events');
    source.onopen = () => { live = 'on'; };
    source.onerror = () => { live = source.readyState === EventSource.CLOSED ? 'off' : 'connecting'; };
    for (const kind of ['approval.new', 'approval.resolved', 'reset']) source.addEventListener(kind, () => { loadToday(); loadApprovals(); });
    const visible = () => { if (!document.hidden) refresh(); };
    document.addEventListener('visibilitychange', visible);
    return () => { source.close(); document.removeEventListener('visibilitychange', visible); };
  });

  $effect(() => { setOrbState(load === 'loading' ? 'think' : 'idle'); });

  function toggleMotion() {
    paused = !paused;
    setPaused(paused);
  }

  const minutes = (s) => Math.max(1, Math.ceil(s / 60));
  const stateText = $derived(load === 'loading' ? 'Lädt' : load === 'error' ? 'Keine Verbindung' : 'Bereit');
  const stateSub = $derived(
    load === 'error' ? 'Die Übersicht lässt sich gerade nicht laden.'
      : live === 'on' ? 'Live verbunden, Änderungen erscheinen sofort.'
        : live === 'off' ? 'Live-Verbindung getrennt. Die Seite lädt beim Zurückkehren neu.' : 'Verbindung wird aufgebaut.',
  );
</script>

<div class="layout enter">
  <div class="main-col">
    <section class="hello">
      <h1>{hello}{name ? `, ${name}` : ''}</h1>
      <p>{dateLine}. {needsLine}</p>
    </section>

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
      <div class="focus" class:single={others.length === 0}>
        <article class="focus-main">
          <div class="sec-head">
            <h2><span class="dot a" aria-hidden="true"></span>Dein Fokus heute</h2>
            {#if own && own.items.length}<span class="count num">{doneCount(own)} von {own.items.length} erledigt</span>{/if}
          </div>
          {#if own && own.items.length}
            <ul>
              {#each own.items as item (item.id)}
                <li class="task" class:done={item.done}>
                  <span class="mark" aria-hidden="true"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="3" stroke-linecap="round" stroke-linejoin="round"><path d="M5 12.5l4.5 4.5L19 7.5"/></svg></span>
                  <span class="t">{#if item.done}<span class="sr">Erledigt: </span>{/if}{item.text}</span>
                </li>
              {/each}
            </ul>
          {:else}
            <p class="empty">Noch nichts im Fokus. Pro Liste zählen höchstens drei Dinge für heute.</p>
          {/if}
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
                      <li class="task" class:done={item.done}>
                        <span class="mark" aria-hidden="true"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="3" stroke-linecap="round" stroke-linejoin="round"><path d="M5 12.5l4.5 4.5L19 7.5"/></svg></span>
                        <span class="t">{#if item.done}<span class="sr">Erledigt: </span>{/if}{item.text}</span>
                      </li>
                    {/each}
                  </ul>
                {:else}
                  <p class="empty">Noch nichts auf der Liste.</p>
                {/if}
              </section>
            {/each}
          </div>
        {/if}
      </div>

      <div class="morning-below">
        <section>
          <div class="sec-head"><h2>Inbox</h2><span class="count num">{inbox.length} {inbox.length === 1 ? 'Gedanke' : 'Gedanken'}</span></div>
          {#if inbox.length}
            <ul class="inbox">
              {#each inbox as item (item.id)}<li>{item.text}</li>{/each}
            </ul>
          {:else}
            <p class="empty">Die Inbox ist leer. Was dir einfällt, sagst du dem Assistenten, er legt es hier ab.</p>
          {/if}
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

    {#if approvals !== null || approvalsError}
      <section class="needs" aria-labelledby="needs-h">
        <div class="sec-head">
          <h2 id="needs-h">Braucht dich</h2>
          <span class="count num" class:attn={!approvalsError && approvals.length > 0}>{approvalsError ? 'Stand unklar' : approvals.length ? `${approvals.length} offen` : 'nichts offen'}</span>
        </div>
        {#if approvalsError}
          <p class="error" role="alert">Die Freigaben konnten nicht geladen werden.</p>
          <button class="linkish" type="button" onclick={loadApprovals}>Noch einmal versuchen</button>
        {:else if approvals.length}
          <ul>
            {#each approvals as entry (entry.id)}
              <li class="need">
                <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true"><circle cx="12" cy="12" r="9"/><path d="M12 7.5v5.5M12 16.5v.5"/></svg>
                <div>
                  <b>{entry.summary.length > 160 ? `${entry.summary.slice(0, 160)}…` : entry.summary}</b>
                  <small class="num">Stufe {entry.level}, läuft in {minutes(entry.expires_in)} min ab</small>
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
