<script>
  import { untrack } from 'svelte';
  import { api, ApiError, explain } from '../lib/api.js';
  import { signedOut } from '../lib/session.svelte.js';
  import { GROUP_TEXT, HIDDEN, KEY_TEXT } from '../lib/settingsMeta.js';
  import { mergeDrafts, savedText, withSaved } from '../lib/settingsDrafts.js';
  import ConfirmDialog from '../components/ConfirmDialog.svelte';
  import Passkeys from '../components/Passkeys.svelte';

  // Einstellungen: exactly the groups and keys GET /api/settings lists, saved per group with PUT /api/settings.
  // A group the server marks `confirm` asks for a fresh send code (the server answers "confirm required").
  // No tokens, no passwords, no Telegram: the screen has no field for them.
  let data = $state(null); // { revision, groups }
  let load = $state('loading'); // loading | ready | error | forbidden
  let drafts = $state({}); // key -> text in the field
  let busy = $state('');
  let messages = $state({}); // group -> { kind: 'ok' | 'error', text }
  let asking = $state(null); // group name waiting for the send code
  let heading;

  const ON = new Set(['on', 'true', '1', 'yes']);
  const isOn = (v) => ON.has(String(v ?? '').toLowerCase());

  const groups = $derived(
    (data?.groups ?? [])
      .map((g) => ({ ...g, keys: g.keys.filter((k) => !HIDDEN.has(k.key)) }))
      .filter((g) => g.keys.length > 0),
  );

  // Unsaved input of the other groups survives; only the keys just saved take the server's value.
  function adopt(next, saved = []) {
    drafts = mergeDrafts(data, drafts, next, saved);
    data = next;
  }

  // True when the values on the screen are the server's. A failed reload keeps a form that is already there.
  async function refresh(saved = []) {
    try {
      adopt(await api('/api/settings'), saved);
      load = 'ready';
      return true;
    } catch (e) {
      if (e instanceof ApiError && e.status === 401) signedOut();
      else if (e instanceof ApiError && e.status === 403) load = 'forbidden';
      else if (!data) load = 'error';
      return false;
    }
  }

  $effect(() => {
    untrack(() => refresh());
    heading?.focus({ preventScroll: true });
  });

  const changed = (group) => group.keys.filter((k) => !k.locked && (drafts[k.key] ?? '') !== (k.value ?? ''));

  async function save(group) {
    const keys = changed(group);
    if (!keys.length) return;
    busy = group.name;
    messages = { ...messages, [group.name]: undefined };
    const changes = {};
    for (const k of keys) {
      const text = String(drafts[k.key] ?? '').trim();
      changes[k.key] = text === '' ? null : text; // null removes the saved value: the default applies again
    }
    try {
      const result = await api('/api/settings', { method: 'PUT', body: { revision: data.revision, changes } });
      const saved = Object.keys(changes);
      let text = savedText(result, saved);
      if (!(await refresh(saved))) {
        adopt(withSaved(data, changes, result?.revision), saved);
        text += ' Die Seite ließ sich danach nicht neu laden, der Wert ist trotzdem gespeichert.';
      }
      messages = { ...messages, [group.name]: { kind: 'ok', text } };
    } catch (e) {
      let text;
      if (e instanceof ApiError && e.status === 401) { signedOut(); return; }
      if (e instanceof ApiError && e.status === 403 && e.body.error === 'confirm required') {
        asking = group.name;
        return;
      }
      if (e instanceof ApiError && e.status === 409) {
        text = (await refresh())
          ? 'Zwischenzeitlich wurde gespeichert. Die übrigen Werte sind neu geladen, deine Änderung steht noch im Feld. Prüfe sie und speichere noch einmal.'
          : 'Zwischenzeitlich wurde gespeichert, und die neuen Werte ließen sich nicht laden. Deine Änderung steht noch im Feld. Versuche es gleich noch einmal.';
      } else if (e instanceof ApiError && e.status === 400) {
        text = 'Die Werte dieser Gruppe passen nicht. Prüfe Format und Grenzen in den Hinweisen.';
      } else if (e instanceof ApiError && e.status === 403) {
        text = 'Das darf dein Konto nicht ändern.';
      } else {
        text = explain(e);
      }
      messages = { ...messages, [group.name]: { kind: 'error', text } };
    } finally {
      busy = '';
    }
  }

  function confirmed() {
    const group = groups.find((g) => g.name === asking);
    asking = null;
    if (group) save(group);
  }
  function cancelled() {
    const name = asking;
    asking = null;
    messages = { ...messages, [name]: { kind: 'error', text: 'Nicht bestätigt, nichts wurde gespeichert.' } };
  }
</script>

<div class="panel enter">
  <h1 bind:this={heading} tabindex="-1">Einstellungen</h1>

  {#if load === 'loading'}
    <p class="empty" role="status">Die Einstellungen werden geladen.</p>
  {:else if load === 'forbidden'}
    <p class="lead">Dein Konto darf die Einstellungen nicht ändern.</p>
  {:else if load === 'error'}
    <p class="error" role="alert">
      Die Einstellungen konnten nicht geladen werden.
      <button class="linkish" type="button" onclick={() => { load = 'loading'; refresh(); }}>Noch einmal versuchen</button>
    </p>
  {:else}
    <p class="lead">Hier stellst du ein, wann und wie der Assistent meldet. Geändert wird je Gruppe. Gruppen mit dem Hinweis „Sende-Code“ verlangen eine frische Bestätigung.</p>
    {#if data.ignored}
      <p class="status-line warn"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true"><path d="M12 4l9 16H3z"/><path d="M12 10v4M12 17v.5"/></svg><span>Die gespeicherten Werte passen nicht mehr zur Umgebung und gelten nach dem nächsten Start nicht.</span></p>
    {/if}
    <div class="set-grid">
      {#each groups as group (group.name)}
        {@const text = GROUP_TEXT[group.name] ?? { title: group.name, hint: '' }}
        {@const dirty = changed(group).length}
        <section class="card set-card" aria-labelledby={`g-${group.name}`}>
          <div class="set-head">
            <h2 id={`g-${group.name}`}>{text.title}</h2>
            {#if group.confirm}<span class="lvl l3">Sende-Code</span>{/if}
          </div>
          {#if text.hint}<p class="small set-hint">{text.hint}</p>{/if}
          <div class="fields">
            {#each group.keys as k (k.key)}
              {@const meta = KEY_TEXT[k.key] ?? { label: k.key, mode: 'text' }}
              {@const id = `f-${k.key}`}
              <div class="opt">
                {#if meta.kind === 'switch'}
                  <span class="l" id={`${id}-l`}>{meta.label}{#if meta.hint}<small id={`${id}-h`}>{meta.hint}</small>{/if}</span>
                  <span class="switch-hit">
                    <button
                      type="button"
                      class="switch"
                      role="switch"
                      aria-checked={isOn(drafts[k.key])}
                      aria-labelledby={`${id}-l`}
                      aria-describedby={meta.hint ? `${id}-h` : undefined}
                      disabled={k.locked || busy === group.name}
                      onclick={() => { drafts[k.key] = isOn(drafts[k.key]) ? 'off' : 'on'; }}
                    ></button>
                  </span>
                {:else}
                  <div class="ctl">
                    <label for={id}>{meta.label}</label>
                    {#if meta.kind === 'select'}
                      <select {id} class="field" bind:value={drafts[k.key]} disabled={k.locked || busy === group.name} aria-describedby={meta.hint ? `${id}-h` : undefined}>
                        {#if !meta.options.some(([v]) => v === drafts[k.key])}<option value={drafts[k.key]}>{drafts[k.key] === '' ? 'Standard' : drafts[k.key]}</option>{/if}
                        {#each meta.options as [value, name] (value)}<option {value}>{name}</option>{/each}
                      </select>
                    {:else}
                      <input
                        {id}
                        class="field"
                        type="text"
                        inputmode={meta.mode === 'numeric' ? 'numeric' : meta.mode === 'decimal' ? 'decimal' : 'text'}
                        autocomplete="off"
                        autocapitalize="off"
                        spellcheck="false"
                        maxlength="200"
                        placeholder={meta.placeholder ?? ''}
                        bind:value={drafts[k.key]}
                        disabled={k.locked || busy === group.name}
                        aria-describedby={meta.hint ? `${id}-h` : undefined}
                      />
                    {/if}
                    {#if meta.hint}<small id={`${id}-h`}>{meta.hint}</small>{/if}
                  </div>
                {/if}
                {#if k.locked}<small class="locked">Vom Betreiber festgelegt, hier nicht änderbar.</small>{/if}
              </div>
            {/each}
          </div>
          <div class="save-row">
            <button type="button" class="btn primary sm" disabled={!dirty || busy === group.name} onclick={() => save(group)}>
              {busy === group.name ? 'Wird gespeichert' : 'Speichern'}
            </button>
            <div class="msg" role="status">
              {#if messages[group.name]?.kind === 'ok'}<span class="state"><i></i>{messages[group.name].text}</span>{/if}
              {#if messages[group.name]?.kind === 'error'}<span class="state warn"><i></i>{messages[group.name].text}</span>{/if}
            </div>
          </div>
        </section>
      {/each}
      <Passkeys />
    </div>
    <p class="small foot-note">Manche Änderungen gelten sofort, andere erst nach einem Neustart des Assistenten. Zugangsdaten, Mail-Passwörter und Schlüssel gehören nicht in diese Seite, sie liegen beim Betreiber.</p>
  {/if}
</div>

{#if asking}
  <ConfirmDialog onconfirmed={confirmed} oncancel={cancelled} reason="Diese Gruppe ist geschützt." />
{/if}
