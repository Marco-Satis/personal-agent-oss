<script>
  import { tick } from 'svelte';
  import { isImage, isText, sizeText, dateText, textPreview, problem, MAX_TEXT_BYTES } from '../lib/files.js';
  import UndoNotice from './UndoNotice.svelte';

  // Details of one entry: metadata, rename, labels and the actions. A side panel on wide screens, a bottom sheet on
  // phones. Every text from the file system (name, labels, text preview) is shown as text only. The parent does the
  // changes; `onrename` and `onlabels` answer with a problem text ('' when it worked).
  let {
    entry,
    knownLabels = [],
    notice = null,
    noticeBusy = false,
    onundo,
    ondismiss,
    onclose,
    onrename,
    onlabels,
    onenter,
    onview,
    onmove,
    oncopy,
    ontrash,
  } = $props();

  let dialog;
  let heading;
  let renaming = $state(false);
  let draft = $state('');
  let renameProblem = $state('');
  let labelDraft = $state('');
  let labelProblem = $state('');
  let busy = $state(false);
  let preview = $state({ state: 'none', text: '', cut: false }); // none | loading | ready | error
  let renameInput = $state();
  let labelInput = $state();

  const isDir = $derived(entry.kind === 'dir');
  const image = $derived(!isDir && isImage(entry.name));
  const textable = $derived(!isDir && isText(entry.name) && entry.size <= MAX_TEXT_BYTES);
  const labels = $derived(entry.labels || []);
  const suggestions = $derived(knownLabels.filter((l) => !labels.includes(l)));

  $effect(() => {
    dialog.showModal();
    heading.focus({ preventScroll: true });
  });

  // The text preview loads once per entry and version (every read counts against the rate limit). A new version of the
  // same file keeps the old text until the new one is there.
  let shownFor = '';
  let shownId = '';
  $effect(() => {
    const id = entry.id;
    const version = `${id}:${entry.etag}:${entry.mtime}:${entry.size}`;
    if (!textable || shownFor === version) return;
    shownFor = version;
    if (shownId !== id) preview = { state: 'loading', text: '', cut: false };
    shownId = id;
    textPreview(id).then(
      (r) => { if (shownFor === version) preview = { state: 'ready', text: r.text, cut: r.cut }; },
      () => { if (shownFor === version) preview = { state: 'error', text: '', cut: false }; },
    );
  });

  function startRename() {
    draft = entry.name;
    renameProblem = '';
    renaming = true;
    queueMicrotask(() => { renameInput?.focus(); renameInput?.select(); });
  }
  async function saveRename(event) {
    event.preventDefault();
    const name = draft.trim();
    if (!name) { renameProblem = 'Der Name darf nicht leer sein.'; renameInput?.focus(); return; }
    if (name === entry.name) { renaming = false; heading.focus(); return; }
    busy = true;
    renameProblem = await onrename(name);
    busy = false;
    if (!renameProblem) renaming = false;
    await tick(); // the field is still disabled until the page is updated, and a disabled field takes no focus
    if (renameProblem) renameInput?.focus();
    else heading?.focus();
  }
  async function addLabel(event) {
    event.preventDefault();
    const label = labelDraft.trim();
    if (!label) return;
    if (labels.includes(label.toLowerCase())) { labelDraft = ''; return; }
    busy = true;
    labelProblem = await onlabels([...labels, label]);
    busy = false;
    if (!labelProblem) labelDraft = '';
    await focusLabels();
  }
  // The button that was used is gone or disabled: go on in the label field, or at the top when 20 labels are reached.
  async function focusLabels() {
    await tick();
    if (labelInput && !labelInput.disabled) labelInput.focus();
    else heading?.focus();
  }
  async function dropLabel(label) {
    busy = true;
    labelProblem = await onlabels(labels.filter((l) => l !== label));
    busy = false;
    await focusLabels();
  }
</script>

<dialog bind:this={dialog} class="sheet" aria-labelledby="fd-title" onclose={onclose}>
  <header class="head">
    <h2 id="fd-title" bind:this={heading} tabindex="-1">{entry.name}</h2>
    <button type="button" class="close" aria-label="Schließen" onclick={() => dialog.close()}>
      <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" aria-hidden="true"><path d="M6 6l12 12M18 6L6 18"/></svg>
    </button>
  </header>

  <div class="dock"><UndoNotice {notice} {onundo} {ondismiss} busy={noticeBusy} /></div>
  {#if renaming}
    <form class="rename" onsubmit={saveRename}>
      <label for="fd-name">Neuer Name</label>
      <input id="fd-name" class="field" bind:this={renameInput} bind:value={draft} maxlength="255" autocomplete="off" spellcheck="false" disabled={busy} aria-invalid={renameProblem ? 'true' : undefined} aria-describedby={renameProblem ? 'fd-name-err' : undefined} />
      <p id="fd-name-err" class="err" role="alert">{renameProblem}</p>
      <div class="row">
        <button type="button" class="btn sm" onclick={() => { renaming = false; renameProblem = ''; heading.focus(); }} disabled={busy}>Abbrechen</button>
        <button type="submit" class="btn sm primary" disabled={busy}>Umbenennen</button>
      </div>
    </form>
  {/if}

  {#if image}
    <button type="button" class="pic" onclick={onview} aria-label="Bild groß ansehen">
      <img src={`/api/files/${encodeURIComponent(entry.id)}/raw`} alt={entry.name} loading="lazy" decoding="async" />
    </button>
  {:else if textable}
    <div class="text" aria-live="polite">
      {#if preview.state === 'loading'}<p class="small">Die Vorschau wird geladen.</p>
      {:else if preview.state === 'error'}<p class="small">Die Vorschau lässt sich nicht laden.</p>
      {:else if preview.state === 'ready'}
        <!-- svelte-ignore a11y_no_noninteractive_tabindex -->
        <pre tabindex="0" aria-label="Textvorschau">{preview.text}</pre>
        {#if preview.cut}<p class="small">Die Vorschau zeigt nur den Anfang.</p>{/if}
      {/if}
    </div>
  {:else if !isDir}
    <p class="small nopreview">Für diesen Dateityp gibt es keine Vorschau. Du kannst die Datei herunterladen.</p>
  {/if}

  <div class="actions">
    {#if isDir}<button type="button" class="btn sm primary" onclick={onenter}>Ordner öffnen</button>{/if}
    {#if !isDir}<a class="btn sm" href={`/api/files/${encodeURIComponent(entry.id)}/download`}>Herunterladen</a>{/if}
    {#if !renaming}<button type="button" class="btn sm" onclick={startRename}>Umbenennen</button>{/if}
    <button type="button" class="btn sm" onclick={onmove}>Verschieben</button>
    {#if !isDir}<button type="button" class="btn sm" onclick={oncopy}>Kopieren</button>{/if}
    <button type="button" class="btn sm warn" onclick={ontrash}>In den Papierkorb</button>
  </div>

  <dl class="meta">
    <div><dt>Art</dt><dd>{isDir ? 'Ordner' : 'Datei'}</dd></div>
    {#if !isDir}<div><dt>Größe</dt><dd class="num">{sizeText(entry.size)}</dd></div>{/if}
    <div><dt>Geändert</dt><dd class="num">{dateText(entry.mtime)}</dd></div>
  </dl>

  <section class="tags" aria-labelledby="fd-tags">
    <h3 id="fd-tags">Etiketten</h3>
    {#if labels.length}
      <ul class="chips">
        {#each labels as label (label)}
          <li>
            <span>{label}</span>
            <button type="button" class="x" aria-label={`Etikett ${label} entfernen`} onclick={() => dropLabel(label)} disabled={busy}>×</button>
          </li>
        {/each}
      </ul>
    {:else}
      <p class="small">Noch keine Etiketten.</p>
    {/if}
    <form class="add" onsubmit={addLabel}>
      <label for="fd-label" class="sr">Neues Etikett</label>
      <input id="fd-label" class="field" bind:this={labelInput} bind:value={labelDraft} maxlength="40" placeholder="Etikett hinzufügen" autocomplete="off" list="fd-known" disabled={busy || labels.length >= 20} />
      <datalist id="fd-known">{#each suggestions as s (s)}<option value={s}></option>{/each}</datalist>
      <button type="submit" class="btn sm" disabled={busy || !labelDraft.trim() || labels.length >= 20}>Hinzufügen</button>
    </form>
    <p class="err" role="alert">{labelProblem}</p>
  </section>

</dialog>

<style>
  .sheet { width: 100%; max-width: none; max-height: 88dvh; margin: auto 0 0 0; border-radius: var(--r-surface) var(--r-surface) 0 0; padding: 20px 20px 24px; overflow: auto; box-sizing: border-box; }
  @media (min-width: 821px) {
    .sheet { width: min(440px, 100vw); max-height: 100dvh; height: 100dvh; margin: 0 0 0 auto; border-radius: 0; border-width: 0 0 0 1px; padding: 24px; }
  }
  .head { display: flex; align-items: flex-start; gap: 8px; }
  .head h2 { flex: 1; min-width: 0; margin: 0; font-size: 20px; line-height: 1.3; overflow-wrap: anywhere; padding-top: 8px; }
  .head h2:focus { outline: none; }
  .close { flex: none; width: 44px; height: 44px; display: grid; place-items: center; background: none; border: 0; border-radius: var(--r-control); color: var(--muted); }
  .close:hover { background: var(--raised); color: var(--text); }
  .close svg { width: 20px; height: 20px; }
  .rename { margin-top: 8px; }
  .rename label { margin-top: 0; }
  .rename .row { margin-top: 10px; }
  .pic { display: block; width: 100%; margin-top: 12px; padding: 0; background: var(--sunken); border: 1px solid var(--border); border-radius: var(--r-control); overflow: hidden; }
  .pic img { display: block; width: 100%; max-height: 200px; object-fit: contain; }
  .text { margin-top: 12px; }
  pre { margin: 0; max-height: 240px; overflow: auto; padding: 10px 12px; background: var(--sunken); border: 1px solid var(--border); border-radius: var(--r-control); font: 13px/1.5 ui-monospace, "SFMono-Regular", Menlo, monospace; white-space: pre-wrap; overflow-wrap: anywhere; }
  .nopreview { margin-top: 12px; }
  .meta { margin: 16px 0 0; }
  .meta > div { display: flex; justify-content: space-between; gap: 16px; padding: 9px 0; border-top: 1px solid var(--border); font-size: 15px; }
  .meta dt { color: var(--muted); }
  .meta dd { margin: 0; text-align: right; }
  .tags { margin-top: 16px; padding-top: 14px; border-top: 1px solid var(--border); }
  .tags h3 { font-size: 15px; margin-bottom: 8px; }
  .chips { margin-top: 0; }
  .chips li { display: inline-flex; align-items: center; gap: 2px; padding: 0 2px 0 12px; }
  .chips .x { width: 32px; height: 32px; border: 0; background: none; font-size: 18px; line-height: 1; border-radius: 999px; color: var(--muted); }
  .chips .x:hover { background: var(--raised); color: var(--text); }
  .add { display: flex; gap: 8px; margin-top: 10px; }
  .add .field { flex: 1; }
  .actions { display: flex; flex-wrap: wrap; gap: 8px; margin-top: 14px; }
  .actions .btn { flex: 1 1 140px; }
  .warn { border-color: var(--error); color: var(--error); }
  .warn:hover { background: var(--signal-soft); }
  .dock :global(.note) { margin-top: 8px; }
</style>
