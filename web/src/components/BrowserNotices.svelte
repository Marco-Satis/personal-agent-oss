<script>
  import { api, ApiError, explain } from '../lib/api.js';
  import { signedOut } from '../lib/session.svelte.js';

  // "Hinweise im Browser": web push for this one device. The switch asks for the permission, registers the
  // service worker (/app/sw.js), subscribes with the server's public key and tells the server; off reverses it.
  // The notice itself carries only a fixed title and a time (see sw.js), never an address or a code.
  let { pushKey = '' } = $props();

  const supported =
    typeof navigator !== 'undefined' && 'serviceWorker' in navigator &&
    typeof window !== 'undefined' && 'PushManager' in window && 'Notification' in window;

  // checking | unsupported | off | on | unsure | denied. `on` means the server has confirmed this device; `unsure` that
  // the browser is subscribed but the server has not said yes.
  let state = $state(supported ? 'checking' : 'unsupported');
  let busy = $state(false);
  let problem = $state('');

  function keyBytes(text) {
    const pad = '='.repeat((4 - (text.length % 4)) % 4);
    const raw = atob((text + pad).replace(/-/g, '+').replace(/_/g, '/'));
    return Uint8Array.from(raw, (c) => c.charCodeAt(0));
  }

  async function current() {
    const registration = await navigator.serviceWorker.getRegistration('/app/');
    return registration ? registration.pushManager.getSubscription() : null;
  }

  async function look() {
    if (!supported) return;
    try {
      if (Notification.permission === 'denied') { state = 'denied'; return; }
      const subscription = await current();
      if (!subscription) { state = 'off'; return; }
      // The server drops a device it can no longer reach, or for a newer one. Sending the subscription again is
      // harmless and is the only way to know that notices arrive here.
      await api('/api/push/subscribe', { method: 'POST', body: subscription.toJSON() });
      state = 'on';
    } catch (e) {
      if (e instanceof ApiError && e.status === 401) { signedOut(); return; }
      state = e instanceof ApiError ? 'unsure' : 'off';
    }
  }

  // The switch after a failed change: what the browser itself says, never a guess.
  async function subscribed() {
    try { return Boolean(await current()); } catch { return false; }
  }

  $effect(() => { look(); });

  async function enable() {
    busy = true;
    problem = '';
    let subscription = null;
    try {
      if (!pushKey) { problem = 'Der Server hat noch keinen Schlüssel für Hinweise geliefert. Lade die Seite neu.'; return; }
      const permission = await Notification.requestPermission();
      if (permission === 'denied') { state = 'denied'; return; }
      if (permission !== 'granted') { problem = 'Die Erlaubnis wurde nicht erteilt. Der Schalter bleibt aus.'; return; }
      await navigator.serviceWorker.register('/app/sw.js', { scope: '/app/' });
      const registration = await navigator.serviceWorker.ready;
      subscription = (await registration.pushManager.getSubscription()) ??
        (await registration.pushManager.subscribe({ userVisibleOnly: true, applicationServerKey: keyBytes(pushKey) }));
      await api('/api/push/subscribe', { method: 'POST', body: subscription.toJSON() });
      state = 'on';
    } catch (e) {
      try { await subscription?.unsubscribe(); } catch { /* the next try starts clean anyway */ }
      if (e instanceof ApiError && e.status === 401) { signedOut(); return; }
      problem = e instanceof ApiError
        ? (e.status === 400 ? 'Dieser Browser nutzt einen Dienst, den der Assistent nicht ansprechen darf.' : explain(e))
        : 'Die Hinweise konnten nicht eingeschaltet werden. Der Browser hat die Anmeldung abgelehnt.';
      state = (await subscribed()) ? 'unsure' : 'off';
    } finally {
      busy = false;
    }
  }

  async function disable() {
    busy = true;
    problem = '';
    let dropped = false;
    try {
      const subscription = await current();
      if (subscription) {
        try {
          await api('/api/push/subscribe', { method: 'DELETE', body: { endpoint: subscription.endpoint } });
        } catch (e) {
          if (e instanceof ApiError && e.status === 401) { signedOut(); return; }
          if (!(e instanceof ApiError && e.status === 404)) throw e; // 404: the server had dropped it already
        }
        dropped = true;
        await subscription.unsubscribe();
      }
      state = 'off';
    } catch (e) {
      problem = e instanceof ApiError ? explain(e) : 'Die Hinweise konnten nicht ausgeschaltet werden. Versuche es noch einmal.';
      if (dropped) state = (await subscribed()) ? 'unsure' : 'off'; // the server sends nothing to this device any more
    } finally {
      busy = false;
    }
  }

  const on = $derived(state === 'on');
  const locked = $derived(busy || state === 'checking' || state === 'unsupported' || state === 'denied');
</script>

<section class="card set-card" aria-labelledby="bn-h">
  <h2 id="bn-h">Hinweise im Browser</h2>
  <p class="small set-hint">Dieses Gerät meldet Sicherheitshinweise und wartende Freigaben, auch wenn die App geschlossen ist.</p>
  <div class="opt">
    <span class="l" id="bn-l">Hinweise auf diesem Gerät<small id="bn-s">Gilt nur für diesen Browser. Andere Geräte schaltest du dort selbst ein.</small></span>
    <span class="switch-hit">
      <button
        type="button"
        class="switch"
        role="switch"
        aria-checked={on}
        aria-labelledby="bn-l"
        aria-describedby="bn-s bn-t"
        disabled={locked}
        onclick={() => (on ? disable() : enable())}
      ></button>
    </span>
  </div>
  <div class="msg" id="bn-t" role="status">
    {#if state === 'checking'}
      <span class="state off"><i aria-hidden="true"></i>Der Zustand wird geprüft.</span>
    {:else if state === 'unsupported'}
      <span class="state off"><i aria-hidden="true"></i>Dieser Browser kann keine Hinweise anzeigen. Auf dem iPhone geht es nur, wenn du die App zum Home-Bildschirm hinzufügst.</span>
    {:else if state === 'denied'}
      <span class="state warn"><i aria-hidden="true"></i>Der Browser blockiert Hinweise für diese Seite. Erlaube sie in den Website-Einstellungen des Browsers und lade die Seite neu.</span>
    {:else if state === 'unsure'}
      <span class="state warn"><i aria-hidden="true"></i>Der Server hat dieses Gerät nicht bestätigt, darum kommen Hinweise vielleicht nicht an. Schalte sie noch einmal ein.</span>
    {:else if on}
      <span class="state"><i aria-hidden="true"></i>Eingeschaltet. Dieses Gerät bekommt Hinweise.</span>
    {:else}
      <span class="state off"><i aria-hidden="true"></i>Ausgeschaltet. Dieses Gerät bekommt keine Hinweise.</span>
    {/if}
    {#if problem}<span class="state warn"><i aria-hidden="true"></i>{problem}</span>{/if}
  </div>
</section>
