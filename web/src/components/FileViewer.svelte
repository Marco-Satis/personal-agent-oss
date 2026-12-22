<script>
  // Full-screen picture viewer: only pictures the server delivers inline (safe raster images, route /raw). Swipe,
  // arrow keys, pinch, buttons and double tap/click zoom; Escape closes; focus stays inside and returns to the opener.
  // The file name is the alt text and is shown as text only.
  let { images, index, onindex, onclose } = $props();

  let dialog;
  let stage;
  let scale = $state(1);
  let tx = $state(0);
  let ty = $state(0);
  let failed = $state(false);
  const pointers = new Map();
  let drag = null; // { x, y, tx, ty, moved }
  let pinch = 0; // distance of two fingers at the start, with the scale then
  let pinchScale = 1;

  const current = $derived(images[index]);
  const MAX = 5;

  $effect(() => {
    dialog.showModal();
    stage.focus();
  });

  // A new picture starts unzoomed. The list behind it may load again meanwhile: the same picture keeps its zoom, and
  // one that had not loaded gets another try.
  let shownId;
  $effect(() => {
    const id = current?.id;
    failed = false;
    if (id === shownId) return;
    shownId = id;
    scale = 1; tx = 0; ty = 0;
  });

  const clamp = (v, lo, hi) => Math.min(hi, Math.max(lo, v));
  function zoom(to) {
    scale = clamp(to, 1, MAX);
    if (scale === 1) { tx = 0; ty = 0; }
  }
  function step(by) {
    const next = index + by;
    if (next >= 0 && next < images.length) onindex(next);
  }

  function keydown(event) {
    if (event.key === 'ArrowLeft') { event.preventDefault(); step(-1); }
    else if (event.key === 'ArrowRight') { event.preventDefault(); step(1); }
    else if (event.key === '+' || event.key === '=') { event.preventDefault(); zoom(scale + 0.5); }
    else if (event.key === '-') { event.preventDefault(); zoom(scale - 0.5); }
    else if (event.key === '0') { event.preventDefault(); zoom(1); }
  }

  function down(event) {
    stage.setPointerCapture?.(event.pointerId);
    pointers.set(event.pointerId, { x: event.clientX, y: event.clientY });
    if (pointers.size === 2) {
      const [a, b] = [...pointers.values()];
      pinch = Math.hypot(a.x - b.x, a.y - b.y) || 1;
      pinchScale = scale;
      drag = null;
    } else {
      drag = { x: event.clientX, y: event.clientY, tx, ty, moved: false };
    }
  }
  function move(event) {
    if (!pointers.has(event.pointerId)) return;
    pointers.set(event.pointerId, { x: event.clientX, y: event.clientY });
    if (pointers.size === 2 && pinch) {
      const [a, b] = [...pointers.values()];
      zoom(pinchScale * (Math.hypot(a.x - b.x, a.y - b.y) / pinch));
      return;
    }
    if (!drag) return;
    const dx = event.clientX - drag.x;
    const dy = event.clientY - drag.y;
    if (Math.hypot(dx, dy) > 6) drag.moved = true;
    if (scale > 1) { tx = drag.tx + dx; ty = drag.ty + dy; }
  }
  function up(event) {
    pointers.delete(event.pointerId);
    if (pointers.size < 2) pinch = 0;
    if (drag && pointers.size === 0) {
      const dx = event.clientX - drag.x;
      const dy = event.clientY - drag.y;
      // A horizontal swipe on an unzoomed picture turns the page.
      if (scale === 1 && Math.abs(dx) > 60 && Math.abs(dx) > Math.abs(dy) * 1.5) step(dx < 0 ? 1 : -1);
      drag = null;
    }
  }
  function double() {
    zoom(scale > 1 ? 1 : 2.5);
  }
</script>

<dialog bind:this={dialog} class="viewer" aria-label="Bildansicht" onclose={onclose}>
  <div class="bar">
    <p class="count num" role="status">{index + 1} von {images.length}</p>
    <p class="title">{current.name}</p>
    <div class="tools">
      <button type="button" class="tool" onclick={() => zoom(scale - 0.5)} disabled={scale <= 1} aria-label="Verkleinern">−</button>
      <button type="button" class="tool" onclick={() => zoom(scale + 0.5)} disabled={scale >= MAX} aria-label="Vergrößern">+</button>
      <a class="tool" href={`/api/files/${encodeURIComponent(current.id)}/download`} aria-label="Herunterladen">
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M12 4v11M7.5 10.5L12 15l4.5-4.5M5 19.5h14"/></svg>
      </a>
      <button type="button" class="tool" onclick={() => dialog.close()} aria-label="Schließen">
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" aria-hidden="true"><path d="M6 6l12 12M18 6L6 18"/></svg>
      </button>
    </div>
  </div>

  <!-- svelte-ignore a11y_no_noninteractive_tabindex, a11y_no_noninteractive_element_interactions -->
  <div
    bind:this={stage}
    class="stage"
    tabindex="0"
    role="group"
    aria-roledescription="Bildbetrachter"
    aria-label={`${current.name}, Pfeiltasten wechseln das Bild, Plus und Minus zoomen`}
    onkeydown={keydown}
    onpointerdown={down}
    onpointermove={move}
    onpointerup={up}
    onpointercancel={up}
    ondblclick={double}
  >
    {#if failed}
      <p class="gone">Dieses Bild lässt sich nicht anzeigen.</p>
    {:else}
      <img
        src={`/api/files/${encodeURIComponent(current.id)}/raw`}
        alt={current.name}
        draggable="false"
        style:transform={`translate(${tx}px, ${ty}px) scale(${scale})`}
        onerror={() => (failed = true)}
      />
    {/if}
  </div>

  {#if images.length > 1}
    <button type="button" class="nav prev" onclick={() => step(-1)} disabled={index === 0} aria-label="Vorheriges Bild">
      <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.25" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M15 5l-7 7 7 7"/></svg>
    </button>
    <button type="button" class="nav next" onclick={() => step(1)} disabled={index === images.length - 1} aria-label="Nächstes Bild">
      <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.25" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M9 5l7 7-7 7"/></svg>
    </button>
  {/if}
</dialog>

<style>
  .viewer { padding: 0; margin: 0; border: 0; border-radius: 0; width: 100vw; height: 100dvh; max-width: none; max-height: none; background: #0d0f11; color: #eceef1; box-shadow: none; overflow: hidden; }
  .viewer::backdrop { background: #0d0f11; }
  .bar { position: absolute; z-index: 2; top: 0; left: 0; right: 0; display: flex; align-items: center; gap: 12px; padding: 8px 8px 8px 16px; background: linear-gradient(#0d0f11 60%, transparent); }
  .count { margin: 0; font-size: 14px; color: #c6cbd2; flex: none; }
  .title { margin: 0; flex: 1; min-width: 0; font-weight: 500; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .tools { display: flex; gap: 4px; flex: none; }
  .tool { width: 44px; height: 44px; display: grid; place-items: center; background: #1d2024; border: 1px solid #3a3f46; border-radius: 10px; color: #eceef1; font-size: 22px; line-height: 1; text-decoration: none; }
  .tool:hover:not([disabled]) { background: #25292e; }
  .tool[disabled] { opacity: .4; cursor: default; }
  .tool svg { width: 20px; height: 20px; }
  .stage { position: absolute; inset: 0; display: grid; place-items: center; overflow: hidden; touch-action: none; cursor: zoom-in; outline-offset: -4px; }
  .stage img { max-width: 100%; max-height: 100%; object-fit: contain; user-select: none; -webkit-user-select: none; transform-origin: center; }
  .gone { color: #c6cbd2; padding: 24px; text-align: center; }
  .nav { position: absolute; z-index: 2; top: 50%; margin-top: -24px; width: 48px; height: 48px; display: grid; place-items: center; background: #1d2024; border: 1px solid #3a3f46; border-radius: 50%; color: #eceef1; }
  .nav:hover:not([disabled]) { background: #25292e; }
  .nav[disabled] { opacity: .35; cursor: default; }
  .nav svg { width: 22px; height: 22px; }
  .prev { left: 12px; }
  .next { right: 12px; }
  :global(.viewer .tool:focus-visible), :global(.viewer .nav:focus-visible), :global(.viewer .stage:focus-visible) { outline-color: #5cc3d6; }
</style>
