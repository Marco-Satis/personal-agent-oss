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
    document.title = session.state === 'in' ? `${route.label} · Personal Agent` : 'Anmelden · Personal Agent';
  });
</script>

{#if session.state === 'loading'}
  <Shell>
    <main class="login"><div class="login-card"><p role="status">Einen Moment, die Sitzung wird geprüft.</p></div></main>
  </Shell>
{:else if session.state === 'in'}
  <Shell signedIn>
    <main>
      <Screen />
    </main>
  </Shell>
{:else}
  <Shell>
    <Login />
  </Shell>
{/if}
