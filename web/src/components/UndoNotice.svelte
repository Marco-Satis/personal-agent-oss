<script>
  // The message after a change, with the way back ("Rückgängig") while there is one. It stays until it is closed
  // or replaced: a message with a button must not vanish on a timer (WCAG 2.2.1). The text may contain a file
  // name; it is shown as text only.
  let { notice, onundo, ondismiss, busy = false } = $props();
</script>

<div class="notice-wrap">
  <div role="status" class="slot">
    {#if notice && notice.kind !== 'error'}
      <p class="note">
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M5 12.5l4.5 4.5L19 7.5"/></svg>
        <span class="txt">{notice.text}</span>
        {#if notice.undo}<button type="button" class="act" onclick={onundo} disabled={busy}>Rückgängig</button>{/if}
        <button type="button" class="x" aria-label="Meldung schließen" onclick={ondismiss}>×</button>
      </p>
    {/if}
  </div>
  <div role="alert" class="slot">
    {#if notice && notice.kind === 'error'}
      <p class="note bad">
        <span class="txt">{notice.text}</span>
        <button type="button" class="x" aria-label="Meldung schließen" onclick={ondismiss}>×</button>
      </p>
    {/if}
  </div>
</div>

<style>
  .notice-wrap { display: contents; }
  .slot:empty { display: none; }
  .note { display: flex; align-items: center; gap: 10px; margin: 0; padding: 6px 6px 6px 14px; min-height: 52px; background: var(--surface); border: 1px solid var(--border-strong); border-radius: var(--r-control); box-shadow: 0 6px 24px rgba(0, 0, 0, .14); font-size: 15px; }
  .note svg { flex: none; width: 18px; height: 18px; color: var(--ok); }
  .note.bad { border-color: var(--error); padding-left: 14px; }
  .txt { flex: 1; min-width: 0; overflow-wrap: anywhere; }
  .act { flex: none; min-height: 44px; padding: 0 14px; border-radius: 8px; border: 1px solid var(--border-strong); background: var(--sunken); font-weight: 600; font-size: 14px; }
  .act:hover:not([disabled]) { background: var(--raised); border-color: var(--border-input); }
  .act[disabled] { opacity: .5; cursor: default; }
  .x { flex: none; width: 44px; height: 44px; border: 0; background: none; border-radius: 8px; font-size: 22px; line-height: 1; color: var(--muted); }
  .x:hover { background: var(--raised); color: var(--text); }
</style>
