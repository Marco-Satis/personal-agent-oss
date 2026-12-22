<script>
  import { tick } from 'svelte';
  import { api, ApiError, explain } from '../lib/api.js';
  import { signedOut } from '../lib/session.svelte.js';

  // Feedback to the operator of this installation (POST /api/feedback). The text is the person's own words: it goes
  // out once in a JSON body, is never stored in the browser and never shown anywhere else.
  let { onclose } = $props();

  const MAX = 2000;
  const KINDS = [
    { id: 'fehler', label: 'Fehler' },
    { id: 'wunsch', label: 'Wunsch' },
    { id: 'lob', label: 'Lob' },
  ];

  let dialog;
  let area;
  let kindBox;
  let doneButton;
  let kind = $state('');
  let text = $state('');
  let busy = $state(false);
  let problem = $state('');
  let sent = $state(false);

  const used = $derived([...text].length);
  const left = $derived(MAX - used);
  const near = $derived(left <= 100);

  $effect(() => {
    dialog.showModal(); // the browser traps focus, closes on Escape and gives focus back to the opener
  });

  function closed() {
    onclose();
  }

  async function submit(event) {
    event.preventDefault();
    if (busy) return;
    const body = text.trim();
    if (!kind) {
      problem = 'Bitte wähle, worum es geht: Fehler, Wunsch oder Lob.';
      kindBox.querySelector('input')?.focus();
      return;
    }
    if (!body) {
      problem = 'Bitte schreib etwas, bevor du sendest.';
      area.focus();
      return;
    }
    if ([...body].length > MAX) {
      problem = `Der Text ist zu lang. Erlaubt sind ${MAX} Zeichen.`;
      area.focus();
      return;
    }
    busy = true;
    problem = '';
    try {
      await api('/api/feedback', { method: 'POST', body: { category: kind, text: body } });
      sent = true;
      text = '';
      await tick();
      doneButton?.focus();
    } catch (e) {
      if (e instanceof ApiError && e.status === 401) {
        dialog.close();
        signedOut();
        return;
      }
      problem = e instanceof ApiError && e.status === 400
        ? `Das konnte nicht gesendet werden. Prüfe die Auswahl und den Text (höchstens ${MAX} Zeichen).`
        : e instanceof ApiError && e.status === 403
          ? 'Dafür fehlt dieser Anmeldung die Berechtigung.'
          : explain(e);
      busy = false;
      await tick(); // the field is still disabled until the page is updated, and a disabled field takes no focus
      area?.focus();
    } finally {
      busy = false;
    }
  }
</script>

<dialog class="fb" bind:this={dialog} aria-labelledby="fb-title" onclose={closed}>
  {#if sent}
    <div role="status">
      <h2 id="fb-title">Gesendet</h2>
      <p class="fb-lead">Danke, dein Feedback ist angekommen. Es geht an den Betreiber dieser Installation.</p>
    </div>
    <div class="row">
      <button type="button" class="btn primary" bind:this={doneButton} onclick={() => dialog.close()}>Schließen</button>
    </div>
  {:else}
    <form onsubmit={submit} novalidate>
      <h2 id="fb-title">Feedback</h2>
      <p class="fb-lead">Was klappt nicht, was wünschst du dir, was läuft gut? Dein Text geht an den Betreiber dieser Installation und an sonst niemanden.</p>
      <fieldset class="fb-kinds" bind:this={kindBox} aria-describedby={problem && !kind ? 'fb-err' : undefined}>
        <legend>Worum geht es?</legend>
        <div class="fb-opts">
          {#each KINDS as k (k.id)}
            <label class="fb-opt">
              <input type="radio" name="fb-kind" value={k.id} bind:group={kind} onchange={() => (problem = '')} disabled={busy} />
              <span>{k.label}</span>
            </label>
          {/each}
        </div>
      </fieldset>
      <label for="fb-text">Dein Text</label>
      <textarea
        bind:this={area}
        bind:value={text}
        oninput={() => (problem = '')}
        id="fb-text"
        class="field area"
        rows="6"
        maxlength={MAX}
        autocomplete="off"
        aria-describedby={problem && kind ? 'fb-count fb-err' : 'fb-count'}
        aria-invalid={problem && kind ? 'true' : undefined}
        disabled={busy}
      ></textarea>
      <p id="fb-count" class="fb-count num" class:near>{used} von {MAX} Zeichen</p>
      <span class="sr" role="status">{near ? `Noch ${left} Zeichen frei.` : ''}</span>
      <p id="fb-err" class="err" role="alert">{problem}</p>
      <div class="row">
        <button type="button" class="btn" onclick={() => dialog.close()} disabled={busy}>Abbrechen</button>
        <button type="submit" class="btn primary" disabled={busy}>{busy ? 'Wird gesendet' : 'Senden'}</button>
      </div>
    </form>
  {/if}
</dialog>
