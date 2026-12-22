<script>
  import { api, ApiError, explain } from '../lib/api.js';
  import { signedOut } from '../lib/session.svelte.js';
  import { problem } from '../lib/files.js';

  // Pick a target folder (move, copy, restore). Only folders are listed; folder names are file-system text and are
  // shown as text only. `exclude` are ids that must not be chosen (the folders being moved).
  let { title, confirmText = 'Hierher', rootLabel = 'Dateien', exclude = [], hint = '', onpick, oncancel } = $props();

  let dialog;
  let heading;
  let trail = $state([]); // [{ id, name }] from the root down to the folder shown
  let folders = $state([]);
  let load = $state('loading'); // loading | ready | error
  let note = $state('');

  const here = $derived(trail.length ? trail[trail.length - 1].id : '');
  const label = $derived(trail.length ? trail[trail.length - 1].name : rootLabel);

  // The texts of the file view promise a reload of that view; here the person goes on in the dialog.
  function reason(e) {
    if (e instanceof ApiError && e.status === 404) return 'Diesen Ordner gibt es nicht mehr. Geh eine Ebene höher und wähle einen anderen.';
    if (e instanceof ApiError && e.status === 409 && e.body.error !== 'the file root is not available') return 'Der Ordner hat sich gerade geändert. Versuche es noch einmal.';
    return problem(e);
  }

  let seq = 0; // of the last request: a late answer must not list another folder than the target shown
  async function open(next) {
    const own = ++seq;
    load = 'loading';
    note = '';
    try {
      const data = await api(`/api/files?parent=${encodeURIComponent(next)}&limit=200`);
      if (own !== seq) return;
      folders = (data.entries || []).filter((e) => e.kind === 'dir' && !exclude.includes(e.id));
      load = 'ready';
    } catch (e) {
      if (e instanceof ApiError && e.status === 401) { signedOut(); return; }
      if (own !== seq) return;
      load = 'error';
      note = reason(e);
    }
  }

  $effect(() => {
    dialog.showModal();
    heading.focus({ preventScroll: true });
    open('');
  });

  function enter(folder) {
    trail = [...trail, { id: folder.id, name: folder.name }];
    open(folder.id);
  }
  function up() {
    trail = trail.slice(0, -1);
    open(trail.length ? trail[trail.length - 1].id : '');
  }
</script>

<dialog bind:this={dialog} class="picker" aria-labelledby="fp-title" onclose={oncancel}>
  <h2 id="fp-title" bind:this={heading} tabindex="-1">{title}</h2>
  {#if hint}<p class="small hint">{hint}</p>{/if}
  <p class="where">
    <span class="muted">Ziel:</span> <b>{label}</b>
  </p>
  {#if trail.length}
    <button type="button" class="btn sm" onclick={up}>← Eine Ebene höher</button>
  {/if}
  <div role="status" class="state-line">
    {#if load === 'loading'}Die Ordner werden geladen.{/if}
  </div>
  {#if load === 'error'}
    <p class="error" role="alert">{note || explain(null)}</p>
    <button type="button" class="btn sm" onclick={() => { heading.focus({ preventScroll: true }); open(here); }}>Noch einmal versuchen</button>
  {:else if load === 'ready'}
    {#if folders.length}
      <ul class="folders" aria-label="Ordner in diesem Ordner">
        {#each folders as f (f.id)}
          <li>
            <button type="button" class="folder" onclick={() => enter(f)}>
              <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linejoin="round" aria-hidden="true"><path d="M3.5 6.5a1.5 1.5 0 0 1 1.5-1.5h4l2 2.2h8a1.5 1.5 0 0 1 1.5 1.5v8.3a1.5 1.5 0 0 1-1.5 1.5H5a1.5 1.5 0 0 1-1.5-1.5z"/></svg>
              <span>{f.name}</span>
            </button>
          </li>
        {/each}
      </ul>
    {:else}
      <p class="empty">Hier gibt es keine weiteren Ordner.</p>
    {/if}
  {/if}
  <div class="row">
    <button type="button" class="btn" onclick={() => dialog.close()}>Abbrechen</button>
    <button type="button" class="btn primary" disabled={load !== 'ready'} onclick={() => onpick(here)}>{confirmText}</button>
  </div>
</dialog>

<style>
  .picker { width: min(480px, calc(100vw - 32px)); max-height: calc(100dvh - 32px); display: flex; flex-direction: column; overflow: hidden; }
  .picker[open] { display: flex; }
  .picker h2:focus { outline: none; }
  .hint { margin-bottom: 8px; }
  .where { margin: 4px 0 12px; overflow-wrap: anywhere; }
  .state-line { min-height: 22px; font-size: 14px; color: var(--muted); }
  .folders { overflow: auto; border: 1px solid var(--border); border-radius: var(--r-control); margin: 8px 0 0; min-height: 0; }
  .folders li + li { border-top: 1px solid var(--border); }
  .folder { width: 100%; min-height: 48px; display: flex; align-items: center; gap: 12px; padding: 6px 12px; background: none; border: 0; text-align: left; }
  .folder:hover { background: var(--raised); }
  .folder svg { flex: none; width: 22px; height: 22px; color: var(--text-2); }
  .folder span { overflow-wrap: anywhere; }
  .empty { margin-top: 8px; }
</style>
