<script>
  import Shell from './layout/Shell.svelte';
  import Login from './screens/Login.svelte';
  import { ROUTES } from './routes.js';
  import { router, startRouter } from './lib/router.svelte.js';
  import { session, load } from './lib/session.svelte.js';
  import { initTheme } from './lib/theme.svelte.js';

  initTheme();
  startRouter(ROUTES);
  load();

  const Screen = $derived((ROUTES.find((r) => r.id === router.id) || ROUTES[0]).component);

  // The tab title follows the state, so a screen reader hears where it is.
  $effect(() => {
    const route = ROUTES.find((r) => r.id === router.id) || ROUTES[0];
    document.title = session.state === 'in' ? `${route.label} · Personal Agent`
      : session.state === 'error' ? 'Keine Verbindung · Personal Agent' : 'Anmelden · Personal Agent';
  });
</script>

{#if session.state === 'loading'}
  <Shell>
    <main class="login"><div class="login-card"><p role="status">Einen Moment, die Sitzung wird geprüft.</p></div></main>
  </Shell>
{:else if session.state === 'error'}
  <Shell>
    <main class="login">
      <div class="login-card">
        <h1>Der Server antwortet nicht</h1>
        <p role="alert">Ob du noch angemeldet bist, ließ sich nicht prüfen. Prüfe die Verbindung und versuche es noch einmal.</p>
        <button class="btn primary" type="button" onclick={load}>Noch einmal versuchen</button>
      </div>
    </main>
  </Shell>
{:else if session.state === 'in'}
  {#key session.user}
    <Shell signedIn>
      <main>
        <Screen />
      </main>
    </Shell>
  {/key}
{:else}
  <Shell>
    <Login />
  </Shell>
{/if}
