<script>
  import { tick } from 'svelte';
  import { api, ApiError, explain } from '../lib/api.js';
  import { signedOut } from '../lib/session.svelte.js';

  // The fresh second factor (POST /api/confirm, valid for 5 minutes). The code lives only in this input: it goes
  // out once in a JSON body, is wiped right after, and is never stored, logged or put in a URL.
  let { onconfirmed, oncancel, reason = 'Für diese Aktion braucht es einen frischen Sende-Code.' } = $props();

  let dialog;
  let input;
  let code = $state('');
  let busy = $state(false);
  let problem = $state('');
  let finished = false; // the dialog is done (confirmed or signed out): closing it is not a cancel
  let cancelled = false; // oncancel already ran: the confirmation must never start the action afterwards

  $effect(() => {
    dialog.showModal(); // the browser traps focus, closes on Escape and gives focus back to the opener
    input.focus();
  });

  function closed() {
    if (finished || cancelled) return;
    cancelled = true;
    oncancel();
  }

  // Escape would close the dialog while the code is being checked; the answer would then still start the action.
  function cancelling(event) {
    if (busy) event.preventDefault();
  }

  async function submit(event) {
    event.preventDefault();
    if (busy || finished || cancelled) return; // a second submit before Svelte disabled the form: one request only
    const sent = code.trim();
    if (!/^\d{6,8}$/.test(sent)) {
      problem = 'Der Code besteht aus sechs Ziffern.';
      input.focus();
      return;
    }
    busy = true;
    problem = '';
    try {
      await api('/api/confirm', { method: 'POST', body: { code: sent } });
      if (cancelled) return; // closed meanwhile (oncancel ran): do not start the action
      finished = true;
      code = '';
      dialog.close();
      onconfirmed();
    } catch (e) {
      code = '';
      if (cancelled) return;
      if (e instanceof ApiError && e.status === 401 && e.body.error === 'unauthorized') {
        finished = true;
        signedOut();
        return;
      }
      problem = e instanceof ApiError && e.status === 401
        ? 'Der Code stimmt nicht. Er wechselt alle 30 Sekunden, nimm den aktuellen aus der App.'
        : explain(e);
      busy = false;
      await tick(); // the field is still disabled until the page is updated, and a disabled field takes no focus
      input?.focus();
    } finally {
      busy = false;
    }
  }
</script>

<dialog bind:this={dialog} aria-labelledby="cd-title" aria-describedby="cd-reason" oncancel={cancelling} onclose={closed}>
  <form onsubmit={submit} autocomplete="off">
    <h2 id="cd-title">Sende-Code eingeben</h2>
    <p id="cd-reason" class="small">{reason} Der Code kommt aus deiner Authenticator-App, wird nur zur Prüfung gesendet und nicht gespeichert.</p>
    <label for="cd-code">Sechsstelliger Code</label>
    <input
      bind:this={input}
      bind:value={code}
      id="cd-code"
      class="field code-field num"
      type="text"
      inputmode="numeric"
      autocomplete="one-time-code"
      autocapitalize="off"
      spellcheck="false"
      maxlength="8"
      aria-invalid={problem ? 'true' : undefined}
      aria-describedby={problem ? 'cd-err' : undefined}
      disabled={busy}
    />
    <p id="cd-err" class="err" role="alert">{problem}</p>
    <div class="row">
      <button type="button" class="btn" onclick={() => dialog.close()} disabled={busy}>Abbrechen</button>
      <button type="submit" class="btn primary" disabled={busy}>{busy ? 'Wird geprüft' : 'Bestätigen'}</button>
    </div>
  </form>
</dialog>
