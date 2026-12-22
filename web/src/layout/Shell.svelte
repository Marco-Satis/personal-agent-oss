<script>
  import { ROUTES } from '../routes.js';
  import { router } from '../lib/router.svelte.js';
  import { session, logout } from '../lib/session.svelte.js';
  import { theme, setTheme } from '../lib/theme.svelte.js';
  import { BRAND } from '../lib/brand.js';
  import { refreshColors } from '../lib/orb.js';
  import OrbStage from './OrbStage.svelte';
  import FeedbackDialog from '../components/FeedbackDialog.svelte';

  let { signedIn = false, children } = $props();

  const modes = [
    { id: 'light', label: 'Hell' },
    { id: 'dark', label: 'Dunkel' },
    { id: 'system', label: 'System' },
  ];
  const initial = $derived((session.user || '?').slice(0, 1).toUpperCase());
  const nav = ROUTES.filter((r) => r.enabled);
  let feedbackOpen = $state(false);
</script>

<div class="page">
  <header class="top">
    <div class="brand"><span class="brand-mark" aria-hidden="true"></span>{BRAND}</div>
    {#if signedIn}
      <div class="who" role="img" aria-label={`Angemeldet als ${session.user}`}>
        <span class="avatar" aria-hidden="true">{initial}</span><span aria-hidden="true">{session.user}</span>
      </div>
    {/if}
    <div class="theme" role="group" aria-label="Farbschema">
      {#each modes as m (m.id)}
        <button type="button" aria-pressed={theme.value === m.id} onclick={() => { setTheme(m.id); refreshColors(); }}>
          {#if m.id === 'light'}
            <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true"><circle cx="12" cy="12" r="4"/><path d="M12 2v2M12 20v2M4.9 4.9l1.4 1.4M17.7 17.7l1.4 1.4M2 12h2M20 12h2M4.9 19.1l1.4-1.4M17.7 6.3l1.4-1.4"/></svg>
          {:else if m.id === 'dark'}
            <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true"><path d="M20 14.5A8 8 0 0 1 9.5 4a8 8 0 1 0 10.5 10.5z"/></svg>
          {:else}
            <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true"><circle cx="12" cy="12" r="8"/><path d="M12 4a8 8 0 0 1 0 16z" fill="currentColor"/></svg>
          {/if}
          <span class="lbl">{m.label}</span>
        </button>
      {/each}
    </div>
    {#if signedIn}
      <span class="head-orb" aria-hidden="true"><OrbStage still={router.id !== 'heute'} /></span>
    {/if}
  </header>

  {@render children()}

  {#if signedIn}
    <footer class="foot">
      <span>Gespeichert wird auf deinem Server. Was der Assistent liest, verarbeitet der Anbieter des Hauptmodells. Abgeschickt wird erst nach deiner Freigabe.</span>
      <nav aria-label="Bereiche">
        {#each nav as r (r.id)}
          <a href={`#/${r.id}`} aria-current={router.id === r.id ? 'page' : undefined}>{r.label}</a>
        {/each}
        <button type="button" onclick={() => (feedbackOpen = true)}>Feedback</button>
        <button type="button" onclick={logout}>Abmelden</button>
      </nav>
    </footer>
    {#if feedbackOpen}
      <FeedbackDialog onclose={() => (feedbackOpen = false)} />
    {/if}
  {/if}
</div>
