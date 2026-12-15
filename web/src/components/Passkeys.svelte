<script>
  import { api, ApiError, explain } from '../lib/api.js';
  import { signedOut } from '../lib/session.svelte.js';
  import { fromB64, toB64 } from '../lib/b64.js';
  import { when } from '../lib/format.js';
  import ConfirmDialog from './ConfirmDialog.svelte';

  // Passkeys of the signed-in account: list (GET /api/passkeys), add (begin + finish) and remove (DELETE). Adding and
  // removing are protected: without a fresh send code the server answers "confirm required", then the same
  // dialog as in the settings asks and the action runs again. The list carries id, name and creation time only.
  const supported = typeof window !== 'undefined' && 'PublicKeyCredential' in window && !!navigator.credentials;

  let keys = $state(null); // null = not loaded yet
  let failed = $state(false);
  let busy = $state(false);
  let name = $state('');
  let message = $state(null); // { kind: 'ok' | 'error', text }
  let removing = $state(''); // id of the entry that shows the question
  let asking = $state(null); // { kind: 'add' } | { kind: 'remove', id }

  async function refresh() {
    try {
      keys = (await api('/api/passkeys')).passkeys ?? [];
      failed = false;
    } catch (e) {
      if (e instanceof ApiError && e.status === 401) signedOut();
      else failed = true;
    }
  }

  $effect(() => { refresh(); });

  const needsConfirm = (e) => e instanceof ApiError && e.status === 403 && e.body.error === 'confirm required';

  function explainPasskey(e, kind) {
    if (e && e.name === 'NotAllowedError') return 'Die Passkey-Abfrage wurde abgebrochen oder lief ab. Versuche es noch einmal.';
    if (e && e.name === 'InvalidStateError') return 'Dieses Gerät hat für dieses Konto schon einen Passkey.';
    if (e instanceof ApiError && e.status === 409) return 'Das Anlegen ist abgelaufen. Tippe noch einmal auf „Passkey hinzufügen“.';
    if (e instanceof ApiError && e.status === 400) {
      return 'Der Passkey konnte nicht gespeichert werden. Entweder ist er schon eingetragen, oder es sind bereits zehn Passkeys angelegt.';
    }
    if (e instanceof ApiError && e.status === 404 && kind === 'remove') return 'Diesen Passkey gibt es nicht mehr. Die Liste ist neu geladen.';
    return explain(e);
  }

  async function run(task, kind) {
    if (busy) return; // fast repeated clicks start before the buttons are rendered disabled
    busy = true;
    message = null;
    try {
      await task();
    } catch (e) {
      if (e instanceof ApiError && e.status === 401 && e.body.error === 'unauthorized') { signedOut(); return; }
      if (needsConfirm(e)) { asking = { ...task.what }; return; }
      message = { kind: 'error', text: explainPasskey(e, kind) };
      if (kind === 'remove') await refresh();
    } finally {
      busy = false;
    }
  }

  function addPasskey() {
    const task = async () => {
      const begin = (await api('/api/passkeys/begin', { method: 'POST', body: {} })).publicKey;
      const credential = await navigator.credentials.create({ publicKey: {
        challenge: fromB64(begin.challenge), rp: begin.rp,
        user: { id: fromB64(begin.user.id), name: begin.user.name, displayName: begin.user.displayName },
        pubKeyCredParams: begin.pubKeyCredParams, authenticatorSelection: begin.authenticatorSelection,
        attestation: 'none', timeout: begin.timeout,
        excludeCredentials: (begin.excludeCredentials ?? []).map((c) => ({ type: 'public-key', id: fromB64(c.id) })),
      } });
      const r = credential.response;
      await api('/api/passkeys/finish', { method: 'POST', body: {
        clientDataJSON: toB64(r.clientDataJSON), attestationObject: toB64(r.attestationObject), name: name.trim() || 'Passkey',
      } });
      name = '';
      await refresh();
      message = { kind: 'ok', text: 'Der Passkey ist gespeichert. Du kannst dich jetzt damit anmelden.' };
    };
    task.what = { kind: 'add' };
    return run(task, 'add');
  }

  function removePasskey(id) {
    const task = async () => {
      await api('/api/passkeys', { method: 'DELETE', body: { id } });
      removing = '';
      await refresh();
      message = { kind: 'ok', text: 'Der Passkey ist entfernt.' };
    };
    task.what = { kind: 'remove', id };
    return run(task, 'remove');
  }

  function confirmed() {
    const next = asking;
    asking = null;
    if (next?.kind === 'add') addPasskey();
    else if (next?.kind === 'remove') removePasskey(next.id);
  }
  function cancelled() {
    asking = null;
    message = { kind: 'error', text: 'Nicht bestätigt, nichts wurde geändert.' };
  }
</script>

<section class="card set-card" aria-labelledby="pk-h">
  <div class="set-head">
    <h2 id="pk-h">Passkeys</h2>
    <span class="lvl l3">Sende-Code</span>
  </div>
  <p class="small set-hint">Mit einem Passkey meldest du dich ohne Passwort an. Anlegen und Entfernen verlangt eine frische Bestätigung.</p>

  {#if failed}
    <p class="error" role="alert">
      Die Passkeys konnten nicht geladen werden.
      <button class="linkish" type="button" onclick={refresh}>Noch einmal versuchen</button>
    </p>
  {:else if keys === null}
    <p class="empty" role="status">Die Passkeys werden geladen.</p>
  {:else if keys.length === 0}
    <p class="empty">Noch kein Passkey angelegt. Anmelden geht mit Passwort und Authenticator-Code.</p>
  {:else}
    <ul class="svc">
      {#each keys as k (k.id)}
        <li>
          <span class="nm">{k.name || 'Passkey'}<small class="when">angelegt {when(k.created)}</small></span>
          {#if removing === k.id}
            <div class="ask" role="group" aria-label={`Passkey ${k.name || ''} entfernen?`}>
              <p class="small">
                {keys.length === 1
                  ? 'Das ist dein letzter Passkey. Danach meldest du dich mit Passwort und Authenticator-Code an.'
                  : 'Mit diesem Passkey kannst du dich danach nicht mehr anmelden.'}
              </p>
              <div class="row">
                <button type="button" class="btn sm" disabled={busy} onclick={() => { removing = ''; }}>Behalten</button>
                <button type="button" class="btn primary sm" disabled={busy} onclick={() => removePasskey(k.id)}>Ja, entfernen</button>
              </div>
            </div>
          {:else}
            <button type="button" class="btn sm" disabled={busy} aria-label={`Passkey ${k.name || ''} entfernen`} onclick={() => { removing = k.id; message = null; }}>Entfernen</button>
          {/if}
        </li>
      {/each}
    </ul>
  {/if}

  {#if supported}
    <div class="pk-add">
      <label for="pk-name">Name für den neuen Passkey (optional)</label>
      <input id="pk-name" class="field" type="text" maxlength="40" autocomplete="off" spellcheck="false" placeholder="zum Beispiel Laptop" bind:value={name} disabled={busy}>
    </div>
    <div class="save-row">
      <button type="button" class="btn primary sm" disabled={busy} onclick={addPasskey}>{busy && !removing ? 'Einen Moment' : 'Passkey hinzufügen'}</button>
      <div class="msg" role="status">
        {#if message?.kind === 'ok'}<span class="state"><i></i>{message.text}</span>{/if}
        {#if message?.kind === 'error'}<span class="state warn"><i></i>{message.text}</span>{/if}
      </div>
    </div>
  {:else}
    <p class="status-line warn">Dieser Browser kann keine Passkeys anlegen. Öffne die App in einem aktuellen Browser über die HTTPS-Adresse.</p>
    <div class="msg" role="status">
      {#if message?.kind === 'ok'}<span class="state"><i></i>{message.text}</span>{/if}
      {#if message?.kind === 'error'}<span class="state warn"><i></i>{message.text}</span>{/if}
    </div>
  {/if}
</section>

{#if asking}
  <ConfirmDialog onconfirmed={confirmed} oncancel={cancelled} reason={asking.kind === 'add' ? 'Ein neuer Passkey ist ein weiterer Zugang zu deinem Konto.' : 'Das Entfernen eines Passkeys ändert, wie du dich anmelden kannst.'} />
{/if}

<style>
  .nm { display: flex; flex-direction: column; min-width: 0; overflow-wrap: anywhere; }
  .nm .when { margin-top: 2px; font-weight: 400; }
  .ask { flex-basis: 100%; }
  .ask .row { margin-top: 8px; }
  .pk-add { margin-top: 18px; padding-top: 14px; border-top: 1px solid var(--border); }
  .pk-add label { display: block; font-size: 14px; font-weight: 500; margin-bottom: 6px; }
  .status-line { margin-top: 14px; }
</style>
