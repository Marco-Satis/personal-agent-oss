<script>
  import { tick } from 'svelte';

  // One line to add an entry to one list. The label is always visible (no placeholder as a label). The text goes
  // out once to the server, which cleans and limits it; the field is emptied only after the server took it.
  let { id, label, button = 'Hinzufügen', onadd, disabled = false } = $props();

  let text = $state('');
  let busy = $state(false);
  let input;

  async function submit(event) {
    event.preventDefault();
    const sent = text.trim();
    if (!sent || busy) return;
    busy = true;
    try {
      if (await onadd(sent)) text = '';
    } finally {
      busy = false;
      await tick(); // the field is still disabled until the page is updated, and a disabled field takes no focus
      input?.focus();
    }
  }
</script>

<form class="add" onsubmit={submit} autocomplete="off">
  <label for={id}>{label}</label>
  <div class="add-row">
    <input bind:this={input} bind:value={text} {id} class="field" type="text" maxlength="300" enterkeyhint="done" disabled={disabled || busy} />
    <button type="submit" class="btn sm" disabled={disabled || busy || !text.trim()}>{button}</button>
  </div>
</form>
