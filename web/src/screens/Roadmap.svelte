<script>
  import { api, ApiError } from '../lib/api.js';
  import { signedOut } from '../lib/session.svelte.js';

  // Roadmap: read only. GET /api/roadmap delivers a cut-down copy of a file that somebody else maintains. Every text in
  // it is foreign data and is shown as plain text, never as markup; nothing on this page can change anything.
  let view = $state(null); // { configured, available?, reason?, stand, note, deadline_note, projects, open }
  let load = $state('loading'); // loading | ready | error | forbidden
  let stale = $state(false); // a refresh failed after the first load: what is shown may be old
  let heading;

  async function refresh(background = false) {
    try {
      view = await api('/api/roadmap', { background });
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
    const timer = setInterval(() => { if (!document.hidden) refresh(true); }, 300000);
    return () => clearInterval(timer);
  });

  const REASON_TEXT = {
    missing: 'Die Roadmap-Datei gibt es an dem eingestellten Ort nicht.',
    unreadable: 'Die Roadmap-Datei lässt sich nicht lesen.',
    invalid: 'Die Roadmap-Datei hat ein Format, das hier nicht angezeigt werden kann.',
  };
  const projects = $derived(view?.available ? (view.projects ?? []) : []);
  const open = $derived(view?.available ? (view.open ?? []) : []);

  // a deadline reads "spätestens 16.12.2026" (earlier is welcome); text that is no date (a condition such as
  // "nach ...") is shown as it is; without anything the deadline is open
  function frist(text) {
    return text ? (/^\d/.test(text) ? `spätestens ${text}` : text) : 'Frist offen';
  }

  // the same date as the file says, in German; anything else is shown as it is
  function stand(text) {
    const m = /^(\d{4})-(\d{2})-(\d{2})$/.exec(text ?? '');
    return m ? `${m[3]}.${m[2]}.${m[1]}` : (text ?? '');
  }
</script>

<div class="panel enter">
  <h1 bind:this={heading} tabindex="-1">Roadmap</h1>

  {#if load === 'loading'}
    <p class="empty" role="status">Die Roadmap wird geladen.</p>
  {:else if load === 'forbidden'}
    <p class="lead">Dein Konto darf die Roadmap nicht ansehen.</p>
  {:else if load === 'error'}
    <p class="error" role="alert">
      Die Roadmap konnte nicht geladen werden.
      <button class="linkish" type="button" onclick={() => { load = 'loading'; refresh(); }}>Noch einmal versuchen</button>
    </p>
  {:else if !view.configured}
    <p class="lead">Die Roadmap ist bei diesem Assistenten nicht eingerichtet.</p>
    <p class="small rm-quiet">Sie zeigt eine Übersicht über alle Projekte, sobald der Betreiber ihr eine Datei zuweist.</p>
  {:else if !view.available}
    <p class="lead">Die Roadmap ist gerade nicht lesbar.</p>
    <p class="small rm-quiet">{REASON_TEXT[view.reason] ?? REASON_TEXT.unreadable} Der Betreiber kann das beheben.</p>
  {:else}
    <p class="lead">{view.stand ? `Stand ${stand(view.stand)}. ` : ''}Die Seite zeigt nur an und ändert nichts.</p>
    {#if view.note}<p class="small rm-note">{view.note}</p>{/if}
    {#if view.deadline_note}<p class="small rm-note">{view.deadline_note}</p>{/if}
    {#if stale}
      <p class="error" role="alert">Die Anzeige konnte nicht aktualisiert werden und ist vielleicht nicht mehr aktuell.</p>
      <button class="linkish" type="button" onclick={() => refresh()}>Noch einmal laden</button>
    {/if}

    {#if projects.length}
      <div class="rm-list">
        {#each projects as p, i (i)}
          <section class="card rm-lane" aria-labelledby={`rm-p${i}`}>
            <h2 id={`rm-p${i}`}>{p.name}</h2>
            <div class="rm-cols">
              <div class="rm-col" role="group" aria-labelledby={`rm-p${i}-n`}>
                <h3 id={`rm-p${i}-n`}><i class="rm-mark now" aria-hidden="true"></i>Jetzt <span class="num">{p.now.length}</span></h3>
                {#if p.now.length}
                  <ul>{#each p.now as t, k (k)}<li>{t.text}<small class="rm-until">{frist(t.until)}</small></li>{/each}</ul>
                {:else}<p class="rm-none">nichts in Arbeit</p>{/if}
              </div>
              <div class="rm-col" role="group" aria-labelledby={`rm-p${i}-x`}>
                <h3 id={`rm-p${i}-x`}><i class="rm-mark next" aria-hidden="true"></i>Als Nächstes <span class="num">{p.next.length}</span></h3>
                {#if p.next.length}
                  <ul>{#each p.next as t, k (k)}<li>{t.text}<small class="rm-until">{frist(t.until)}</small></li>{/each}</ul>
                {:else}<p class="rm-none">nichts geplant</p>{/if}
              </div>
              <div class="rm-col" role="group" aria-labelledby={`rm-p${i}-l`}>
                <h3 id={`rm-p${i}-l`}><i class="rm-mark later" aria-hidden="true"></i>Später verschoben <span class="num">{p.later.length}</span></h3>
                {#if p.later.length}
                  <ul>
                    {#each p.later as t, k (k)}
                      <li>
                        {t.text}
                        {#if t.reason}<small>Grund: {t.reason}</small>{/if}
                        {#if t.trigger}<small>Auslöser: {t.trigger}</small>{/if}
                        <small class="rm-until">{frist(t.until)}</small>
                      </li>
                    {/each}
                  </ul>
                {:else}<p class="rm-none">nichts verschoben</p>{/if}
              </div>
              <div class="rm-col done" role="group" aria-labelledby={`rm-p${i}-d`}>
                <h3 id={`rm-p${i}-d`}><i class="rm-mark done" aria-hidden="true"></i>Erledigt <span class="num">{p.done.length}</span></h3>
                {#if p.done.length}
                  <ul>{#each p.done as t, k (k)}<li>{t}</li>{/each}</ul>
                {:else}<p class="rm-none">noch nichts</p>{/if}
              </div>
            </div>
          </section>
        {/each}
      </div>
    {:else}
      <p class="empty">In der Roadmap steht noch kein Projekt.</p>
    {/if}

    <section class="card rm-open" aria-labelledby="rm-open-h">
      <h2 id="rm-open-h">Offene Punkte für Marco <span class="num rm-count">{open.length}</span></h2>
      {#if open.length}
        <ul class="rm-mb">
          {#each open as m, k (k)}
            <li>
              <span class="num rm-nr">{m.nr ? `MB${m.nr}` : ''}</span>
              <span class="rm-title">{m.title}<small class="rm-until">{frist(m.until)}</small></span>
              <span class="small rm-meta">{[m.project, m.duration].filter(Boolean).join(' · ')}</span>
            </li>
          {/each}
        </ul>
      {:else}
        <p class="empty">Nichts offen.</p>
      {/if}
    </section>
  {/if}
</div>

<style>
  .rm-quiet { margin-top: 10px; max-width: 62ch; }
  .rm-note { margin-top: 8px; max-width: 80ch; overflow-wrap: anywhere; }
  .rm-list { display: grid; gap: 20px; margin-top: 28px; }
  .rm-lane h2, .rm-open h2 { font-size: 20px; line-height: 1.3; overflow-wrap: anywhere; }
  .rm-cols { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); margin-top: 16px; }
  .rm-col { min-width: 0; padding: 0 20px; border-left: 1px solid var(--border); }
  .rm-col:first-child { padding-left: 0; border-left: 0; }
  .rm-col:last-child { padding-right: 0; }
  .rm-col h3 { display: flex; align-items: center; gap: 8px; font-size: 14px; font-weight: 600; color: var(--text); }
  .rm-col h3 .num { margin-left: auto; font-weight: 400; color: var(--muted); }
  .rm-col ul { margin-top: 10px; display: grid; gap: 0; }
  .rm-col li { padding: 9px 0; border-top: 1px solid var(--border); font-size: 15px; line-height: 1.4; color: var(--text-2); overflow-wrap: anywhere; }
  .rm-col li:first-child { border-top: 0; padding-top: 2px; }
  .rm-col li small { display: block; margin-top: 3px; font-size: 13px; color: var(--muted); }
  .rm-col.done li { color: var(--muted); }
  .rm-none { margin-top: 10px; font-size: 14px; color: var(--muted); }
  /* the shape carries the column, not the colour: circle = now, ring = next, square = later, check-less dash = done */
  .rm-mark { flex: none; width: 10px; height: 10px; box-sizing: border-box; }
  .rm-mark.now { border-radius: 50%; background: var(--accent); }
  .rm-mark.next { border-radius: 50%; border: 2px solid var(--accent); }
  .rm-mark.later { border-radius: 2px; background: var(--signal); }
  .rm-mark.done { height: 2px; background: var(--muted); }
  .rm-open { margin-top: 20px; }
  .rm-count { margin-left: 6px; font-size: 14px; font-weight: 400; color: var(--muted); }
  .rm-mb { margin-top: 8px; }
  .rm-mb li { display: grid; grid-template-columns: 72px minmax(0, 1fr) auto; gap: 4px 16px; align-items: baseline; padding: 12px 0; border-top: 1px solid var(--border); }
  .rm-mb li:first-child { border-top: 0; }
  .rm-nr { color: var(--muted); font-size: 14px; }
  .rm-title { overflow-wrap: anywhere; }
  .rm-mb small.rm-until { display: block; margin-top: 3px; font-size: 13px; color: var(--muted); }
  .rm-meta { text-align: right; overflow-wrap: anywhere; }
  .rm-open .empty { margin-top: 6px; }
  @media (max-width: 1100px) {
    .rm-cols { grid-template-columns: repeat(2, minmax(0, 1fr)); row-gap: 24px; }
    .rm-col:nth-child(3) { padding-left: 0; border-left: 0; }
    .rm-col:nth-child(2) { padding-right: 0; }
  }
  @media (max-width: 640px) {
    .rm-cols { grid-template-columns: minmax(0, 1fr); row-gap: 0; }
    .rm-col, .rm-col:nth-child(n) { padding: 16px 0; border-left: 0; border-top: 1px solid var(--border); }
    .rm-col:first-child { border-top: 0; padding-top: 0; }
    .rm-col:last-child { padding-bottom: 0; }
    .rm-mb li { grid-template-columns: minmax(0, 1fr); }
    .rm-nr { order: -1; }
    .rm-meta { text-align: left; }
  }
</style>
