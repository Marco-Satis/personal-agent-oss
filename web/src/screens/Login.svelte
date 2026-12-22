<script>
  import { untrack } from 'svelte';
  import { api, explain, ApiError } from '../lib/api.js';
  import { session, signedIn } from '../lib/session.svelte.js';
  import { fromB64, toB64 } from '../lib/b64.js';

  // Sign-in as the server offers it (routes.py): passkey; password then authenticator code (or a recovery code);
  // and the one-time setup link of `personal-agent web init` (#setup=<token>) for a new account.
  const SETUP = /^#setup=([A-Za-z0-9_-]{16,200})$/;

  let mode = $state('start'); // start | totp | recovery | setup | codes
  let busy = $state(false);
  let error = $state('');
  let user = $state('');
  let password = $state('');
  let repeat = $state('');
  let code = $state('');
  let setupToken = '';
  let setup = $state({ user: '', secret: '', uri: '' });
  let copied = $state('');
  let finished = null; // the answer of setup/finish, applied once the recovery codes are acknowledged
  let recoveryCodes = $state([]);
  const hasPasskeys = typeof window !== 'undefined' && 'PublicKeyCredential' in window && !!navigator.credentials;

  // Each step replaces the form that had the focus: put the focus on the new heading so keyboard and screen reader
  // users land on the new step. The first screen gets it only when it replaced the app (signed out or session over);
  // on a freshly opened page nothing was replaced yet.
  let landed = session.before;
  function landing(node) {
    if (landed) node.focus();
    landed = true;
  }

  async function run(task, failure) {
    busy = true;
    error = '';
    try {
      await task();
    } catch (e) {
      error = failure ? failure(e) : explain(e);
    } finally {
      busy = false;
    }
  }

  // The setup link carries its token in the fragment, which never reaches the server or its logs.
  // A link opened in a tab that already shows this screen only changes the fragment, so `hashchange` is heard too.
  function openSetup() {
    const found = SETUP.exec(location.hash);
    if (!found) return;
    history.replaceState(null, '', location.pathname + location.search); // it lets somebody in: out of the address bar
    if (mode === 'codes') return; // recovery codes are shown once: never replace them
    setupToken = found[1];
    run(async () => {
      const data = await api('/api/setup/begin', { method: 'POST', body: { token: setupToken } });
      const uri = String(data.otpauth_uri || '');
      // Only a real otpauth link becomes a link; anything else is dropped (the key as text stays).
      setup = { user: String(data.user || ''), secret: String(data.totp_secret || ''), uri: /^otpauth:\/\/totp\/[^\s"'<>]+$/.test(uri) ? uri : '' };
      code = '';
      mode = 'setup';
    }, (e) => (e instanceof ApiError && e.status === 401
      ? 'Der Einrichtungslink ist ungültig oder abgelaufen. Lass dir vom Betreiber einen neuen geben.'
      : explain(e)));
  }
  $effect(() => {
    untrack(openSetup);
    addEventListener('hashchange', openSetup);
    return () => removeEventListener('hashchange', openSetup);
  });

  function passwordStep(event) {
    event.preventDefault();
    run(async () => {
      await api('/api/login/password', { method: 'POST', body: { user: user.trim().toLowerCase(), password } });
      password = '';
      code = '';
      mode = 'totp';
    });
  }

  function codeStep(event) {
    event.preventDefault();
    const path = mode === 'recovery' ? '/api/recovery' : '/api/login/totp';
    run(async () => {
      const data = await api(path, { method: 'POST', body: { code: code.trim() } });
      signedIn(data);
    }, (e) => (e instanceof ApiError && e.status === 401
      ? 'Der Code stimmt nicht. Gib einen aktuellen Code ein oder fang mit dem Passwort noch einmal an.'
      : explain(e)));
  }

  function passkeyStep() {
    run(async () => {
      const begin = (await api('/api/login/passkey/begin', { method: 'POST', body: {} })).publicKey;
      const credential = await navigator.credentials.get({ publicKey: {
        challenge: fromB64(begin.challenge), rpId: begin.rpId, userVerification: begin.userVerification,
        timeout: begin.timeout, allowCredentials: [],
      } });
      const r = credential.response;
      signedIn(await api('/api/login/passkey/finish', { method: 'POST', body: {
        id: credential.id, clientDataJSON: toB64(r.clientDataJSON), authenticatorData: toB64(r.authenticatorData),
        signature: toB64(r.signature), userHandle: r.userHandle ? toB64(r.userHandle) : null,
      } }));
    }, (e) => (e && e.name === 'NotAllowedError'
      ? 'Die Passkey-Abfrage wurde abgebrochen oder lief ab. Versuche es noch einmal oder melde dich mit Passwort an.'
      : e instanceof ApiError && e.status === 401
        ? 'Dieser Passkey gehört zu keinem Konto auf diesem Server.'
        : explain(e)));
  }

  function finishSetup(event) {
    event.preventDefault();
    if (password !== repeat) { error = 'Die beiden Passwörter sind nicht gleich.'; return; }
    run(async () => {
      const data = await api('/api/setup/finish', { method: 'POST', body: { token: setupToken, password, code: code.trim() } });
      password = '';
      repeat = '';
      finished = data;
      recoveryCodes = Array.isArray(data.recovery_codes) ? data.recovery_codes.map(String) : [];
      mode = 'codes';
    }, (e) => (e instanceof ApiError && e.status === 400
      ? 'Das Passwort braucht mindestens 12 Zeichen, und der Code muss der aktuelle aus deiner Authenticator-App sein.'
      : e instanceof ApiError && e.status === 401
        ? 'Der Einrichtungslink ist abgelaufen. Lass dir vom Betreiber einen neuen geben.'
        : explain(e)));
  }

  async function copySecret() {
    try {
      await navigator.clipboard.writeText(setup.secret);
      copied = 'Schlüssel kopiert.';
    } catch {
      copied = 'Kopieren geht hier nicht. Markiere den Schlüssel und kopiere ihn von Hand.';
    }
  }

  function acknowledge() {
    recoveryCodes = [];
    signedIn(finished);
  }

  function restart() {
    mode = 'start';
    error = '';
    code = '';
    password = '';
  }

  const grouped = $derived((setup.secret.match(/.{1,4}/g) || []).join(' '));
</script>

<main class="login enter">
  <div class="login-card">
    {#if mode === 'start'}
      <form onsubmit={passwordStep}>
        <h1 tabindex="-1" use:landing>Anmelden</h1>
        <p>Dein Assistent läuft auf deinem eigenen Server. Melde dich mit Passkey an oder mit Passwort und Authenticator-Code.</p>
        {#if hasPasskeys}
          <button class="btn primary" type="button" disabled={busy} onclick={passkeyStep}>Mit Passkey anmelden</button>
          <p class="or">oder mit Passwort</p>
        {/if}
        <label for="user">Benutzername</label>
        <input class="field" id="user" name="username" autocomplete="username" autocapitalize="none" spellcheck="false" required bind:value={user}>
        <label for="password">Passwort</label>
        <input class="field" id="password" name="password" type="password" autocomplete="current-password" required bind:value={password}>
        <button class="btn" class:primary={!hasPasskeys} type="submit" disabled={busy}>Weiter zum Authenticator-Code</button>
        {#if error}<p class="error" role="alert">{error}</p>{/if}
        <p class="note">Neues Konto? Öffne den einmaligen Einrichtungslink, den dir der Betreiber gegeben hat.</p>
      </form>
    {:else if mode === 'totp' || mode === 'recovery'}
      <form onsubmit={codeStep}>
        <h1 tabindex="-1" use:landing>{mode === 'totp' ? 'Code eingeben' : 'Wiederherstellungscode'}</h1>
        <p>
          {#if mode === 'totp'}Der sechsstellige Code aus deiner Authenticator-App.{:else}Einer deiner Wiederherstellungscodes. Jeder gilt nur einmal.{/if}
        </p>
        <label for="code">{mode === 'totp' ? 'Sechsstelliger Code' : 'Wiederherstellungscode'}</label>
        <input class="field num" id="code" name="code" autocomplete="one-time-code" inputmode={mode === 'totp' ? 'numeric' : 'text'} autocapitalize="none" spellcheck="false" required bind:value={code}>
        <button class="btn primary" type="submit" disabled={busy}>Anmelden</button>
        {#if error}<p class="error" role="alert">{error}</p>{/if}
        <button class="linkish" type="button" onclick={() => { mode = mode === 'totp' ? 'recovery' : 'totp'; code = ''; error = ''; }}>
          {mode === 'totp' ? 'Stattdessen einen Wiederherstellungscode benutzen' : 'Zurück zum Authenticator-Code'}
        </button>
        <button class="linkish" type="button" onclick={restart}>Von vorn anfangen</button>
      </form>
    {:else if mode === 'setup'}
      <form onsubmit={finishSetup}>
        <h1 tabindex="-1" use:landing>Konto einrichten</h1>
        <p>Willkommen, {setup.user}. Du legst jetzt dein Passwort fest und koppelst eine Authenticator-App.</p>
        <label for="secret">1. Schlüssel in die Authenticator-App eintragen (zeitbasiert)</label>
        <div class="secret num" id="secret">{grouped}</div>
        <div class="secret-actions">
          {#if setup.uri}<a class="btn" href={setup.uri}>In Authenticator-App öffnen</a>{/if}
          <button class="btn" type="button" onclick={copySecret}>Schlüssel kopieren</button>
        </div>
        <p class="note" role="status">{copied}</p>
        <label for="newpw">2. Passwort festlegen (mindestens 12 Zeichen)</label>
        <input class="field" id="newpw" type="password" autocomplete="new-password" minlength="12" required bind:value={password}>
        <label for="repeat">Passwort wiederholen</label>
        <input class="field" id="repeat" type="password" autocomplete="new-password" minlength="12" required bind:value={repeat}>
        <label for="code">3. Aktuellen sechsstelligen Code aus der App eingeben</label>
        <input class="field num" id="code" autocomplete="one-time-code" inputmode="numeric" required bind:value={code}>
        <button class="btn primary" type="submit" disabled={busy}>Konto einrichten</button>
        {#if error}<p class="error" role="alert">{error}</p>{/if}
      </form>
    {:else}
      <h1 tabindex="-1" use:landing>Wiederherstellungscodes</h1>
      <p>Speichere diese Codes jetzt an einem sicheren Ort, zum Beispiel in deinem Passwortmanager. Sie werden nur dieses eine Mal angezeigt. Wenn du dein Telefon verlierst, kommst du nur mit ihnen wieder hinein.</p>
      <div class="codes num">
        {#each recoveryCodes as c (c)}<span>{c}</span>{/each}
      </div>
      <button class="btn primary" type="button" onclick={acknowledge}>Ich habe die Codes gespeichert</button>
    {/if}
    {#if busy && mode === 'start' && !error && !hasPasskeys}<span class="sr" role="status">Einen Moment</span>{/if}
  </div>
</main>
