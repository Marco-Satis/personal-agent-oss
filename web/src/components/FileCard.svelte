<script>
  import { isImage, sizeText, dateText } from '../lib/files.js';

  // One entry of the file area as a row (list) or a tile (grid). The name, the labels and every other text come from
  // the file system: they are shown as text only, never as markup. A tap opens the entry; in selection mode it
  // toggles the selection. A long press (finger or mouse held) starts the selection.
  let {
    entry,
    view = 'list',
    selecting = false,
    selected = false,
    thumb = false, // load the picture itself as a small preview (the caller keeps this to a few small images)
    onopen,
    ondetails,
    ontoggle,
    onlongpress,
  } = $props();

  let broken = $state(false);
  let timer = 0;
  let from = null;
  let held = false; // the press just turned into a long press: the click that follows must not open the entry

  const isDir = $derived(entry.kind === 'dir');
  const showThumb = $derived(thumb && !broken && !isDir && isImage(entry.name));
  const meta = $derived(isDir ? 'Ordner' : [sizeText(entry.size), dateText(entry.mtime)].filter(Boolean).join(' · '));
  const shown = $derived((entry.labels || []).slice(0, 3));

  function down(event) {
    if (selecting || event.button > 0) return;
    held = false;
    from = { x: event.clientX, y: event.clientY };
    timer = setTimeout(() => {
      held = true;
      onlongpress?.(entry);
    }, 520);
  }
  function move(event) {
    if (from && Math.hypot(event.clientX - from.x, event.clientY - from.y) > 10) cancel();
  }
  function cancel() {
    clearTimeout(timer);
    from = null;
  }
  function click(event) {
    cancel();
    if (held) {
      held = false;
      event.preventDefault();
      return;
    }
    if (selecting) ontoggle?.(entry);
    else onopen?.(entry);
  }
</script>

<li class="fc" class:grid={view === 'grid'} class:selected>
  {#if selecting}
    <input
      class="pick"
      type="checkbox"
      checked={selected}
      aria-label={`${entry.name} auswählen`}
      onchange={() => ontoggle?.(entry)}
    />
  {/if}
  <button
    type="button"
    class="main"
    onpointerdown={down}
    onpointermove={move}
    onpointerup={cancel}
    onpointercancel={cancel}
    onpointerleave={cancel}
    oncontextmenu={(e) => { if (held) e.preventDefault(); }}
    onclick={click}
  >
    <span class="ico" class:dir={isDir} aria-hidden="true">
      {#if showThumb}
        <img src={`/api/files/${encodeURIComponent(entry.id)}/raw`} alt="" loading="lazy" decoding="async" draggable="false" onerror={() => (broken = true)} />
      {:else if isDir}
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linejoin="round"><path d="M3.5 6.5a1.5 1.5 0 0 1 1.5-1.5h4l2 2.2h8a1.5 1.5 0 0 1 1.5 1.5v8.3a1.5 1.5 0 0 1-1.5 1.5H5a1.5 1.5 0 0 1-1.5-1.5z"/></svg>
      {:else if isImage(entry.name)}
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linejoin="round" stroke-linecap="round"><rect x="3.5" y="4.5" width="17" height="15" rx="1.5"/><circle cx="9" cy="10" r="1.6"/><path d="M4 17.5l5-4.5 3.5 3 3-2.5 4.5 4"/></svg>
      {:else}
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linejoin="round" stroke-linecap="round"><path d="M6.5 3.5h7l4 4v13h-11z"/><path d="M13.5 3.5v4h4M9 12.5h6M9 15.5h6"/></svg>
      {/if}
    </span>
    <span class="body">
      <span class="name" title={entry.name}>{entry.name}</span>
      <span class="sub num">{meta}</span>
      {#if shown.length}
        <span class="tags">{#each shown as label (label)}<span class="tag">{label}</span>{/each}</span>
      {/if}
    </span>
  </button>
  <button type="button" class="more" aria-label={`Details zu ${entry.name}`} onclick={() => ondetails?.(entry)}>
    <svg viewBox="0 0 24 24" fill="currentColor" aria-hidden="true"><circle cx="5.5" cy="12" r="1.6"/><circle cx="12" cy="12" r="1.6"/><circle cx="18.5" cy="12" r="1.6"/></svg>
  </button>
</li>

<style>
  .fc { position: relative; display: flex; align-items: center; gap: 4px; border-top: 1px solid var(--border); min-height: 56px; }
  .fc:first-child { border-top: 0; }
  .fc.selected { background: var(--sunken); }
  .main { flex: 1; min-width: 0; display: flex; align-items: center; gap: 12px; padding: 8px 4px 8px 8px; min-height: 56px; background: none; border: 0; text-align: left; border-radius: var(--r-control); color: inherit; -webkit-touch-callout: none; -webkit-user-select: none; user-select: none; touch-action: pan-y; }
  .main:hover { background: var(--raised); }
  .ico { flex: none; width: 40px; height: 40px; display: grid; place-items: center; border-radius: 8px; background: var(--sunken); border: 1px solid var(--border); color: var(--text-2); overflow: hidden; }
  .ico svg { width: 22px; height: 22px; }
  .ico.dir { color: var(--text); }
  .ico img { width: 100%; height: 100%; object-fit: cover; display: block; }
  .body { min-width: 0; display: flex; flex-direction: column; gap: 1px; }
  .name { font-weight: 500; overflow-wrap: anywhere; line-height: 1.3; display: -webkit-box; -webkit-box-orient: vertical; -webkit-line-clamp: 2; line-clamp: 2; overflow: hidden; }
  .sub { font-size: 13px; color: var(--muted); }
  .tags { display: flex; flex-wrap: wrap; gap: 4px; margin-top: 3px; }
  .tag { font-size: 12px; line-height: 18px; padding: 0 7px; border: 1px solid var(--border-strong); border-radius: 999px; color: var(--text-2); background: var(--surface); overflow-wrap: anywhere; }
  .more { flex: none; width: 44px; height: 44px; display: grid; place-items: center; background: none; border: 0; border-radius: var(--r-control); color: var(--muted); }
  .more:hover { background: var(--raised); color: var(--text); }
  .more svg { width: 20px; height: 20px; }
  .pick { flex: none; width: 24px; height: 24px; margin: 0 0 0 10px; accent-color: var(--ink); }

  .fc.grid { flex-direction: column; align-items: stretch; gap: 0; border: 1px solid var(--border); border-radius: var(--r-surface); background: var(--surface); min-height: 0; overflow: hidden; }
  .fc.grid:first-child { border-top: 1px solid var(--border); }
  .fc.grid.selected { border-color: var(--ink); box-shadow: inset 0 0 0 1px var(--ink); }
  .fc.grid .main { flex-direction: column; align-items: stretch; gap: 10px; padding: 10px; border-radius: 0; min-height: 0; }
  .fc.grid .ico { width: 100%; height: 112px; border-radius: 10px; }
  .fc.grid .ico svg { width: 32px; height: 32px; }
  .fc.grid .more { position: absolute; top: 6px; right: 6px; background: var(--surface); border: 1px solid var(--border); width: 44px; height: 44px; }
  .fc.grid .pick { position: absolute; top: 14px; left: 14px; margin: 0; z-index: 1; }
  .fc.grid .name { font-size: 14px; }
</style>
