// L1-9: browser end-to-end run against the REAL web listener (never a stub).
//
//   node web/e2e/run.mjs
//
// Needs playwright-core and a Chromium that are NOT dependencies of this repo:
//   PA_E2E_PLAYWRIGHT  path to the playwright-core package folder
//                      (default ~/.local/share/browser-mcp/node_modules/playwright-core)
//   PA_E2E_CHROME      path to the chrome binary
//                      (default ~/.cache/ms-playwright/chromium-1228/chrome-linux64/chrome)
//   PA_E2E_SHOTS       optional folder for screenshots (never inside the repo; default: none)
//   PA_E2E_NO_SANDBOX  set to 1 where Chromium refuses to start with its sandbox (containers)
// If one of them is missing the run prints "E2E SKIP: ..." and exits 0. A failure exits 1.
//
// Every scenario starts web/e2e/server.py: the real listener on 127.0.0.1 with a fresh temporary state folder,
// the built app from src/personal_agent/web/dist, a made-up account and a fake telephony provider and notifier.
// The browser may reach localhost only (host resolver rules); nothing leaves the machine.
// Nothing secret is printed: the test password and the authenticator key exist in memory for one run only.

import { spawn } from 'node:child_process';
import { createHmac, randomBytes } from 'node:crypto';
import { existsSync, mkdirSync, mkdtempSync, rmSync } from 'node:fs';
import { createRequire } from 'node:module';
import { createServer } from 'node:net';
import { homedir, tmpdir } from 'node:os';
import { dirname, join, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';

const here = dirname(fileURLToPath(import.meta.url));
const repo = resolve(here, '..', '..');
const playwrightPath = process.env.PA_E2E_PLAYWRIGHT || join(homedir(), '.local/share/browser-mcp/node_modules/playwright-core');
const chromePath = process.env.PA_E2E_CHROME || join(homedir(), '.cache/ms-playwright/chromium-1228/chrome-linux64/chrome');
const shotsDir = process.env.PA_E2E_SHOTS || '';
const USER = 'testnutzer';

if (!existsSync(playwrightPath) || !existsSync(chromePath)) {
  console.log(`E2E SKIP: playwright-core (${existsSync(playwrightPath) ? 'found' : 'missing'}) or chrome (${existsSync(chromePath) ? 'found' : 'missing'}); set PA_E2E_PLAYWRIGHT and PA_E2E_CHROME`);
  process.exit(0);
}
if (!existsSync(join(repo, 'src/personal_agent/web/dist/index.html'))) {
  console.error('E2E FAIL: the app is not built (src/personal_agent/web/dist/index.html is missing)');
  process.exit(1);
}
const { chromium } = createRequire(import.meta.url)(playwrightPath);
if (shotsDir) mkdirSync(shotsDir, { recursive: true });

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const findings = []; // observations that are not failures (layout, console)
const log = (text) => console.log(text);

// --- authenticator code with the standard library only (RFC 6238: SHA-1, 30 s, 6 digits) ---

function base32Decode(text) {
  const alphabet = 'ABCDEFGHIJKLMNOPQRSTUVWXYZ234567'; // pragma: allowlist secret
  let bits = '';
  for (const ch of text.toUpperCase().replace(/=+$/, '')) bits += alphabet.indexOf(ch).toString(2).padStart(5, '0');
  const bytes = [];
  for (let i = 0; i + 8 <= bits.length; i += 8) bytes.push(parseInt(bits.slice(i, i + 8), 2));
  return Buffer.from(bytes);
}

function totp(secret, step) {
  const counter = Buffer.alloc(8);
  counter.writeBigUInt64BE(BigInt(step));
  const digest = createHmac('sha1', base32Decode(secret)).update(counter).digest();
  const offset = digest[digest.length - 1] & 0x0f;
  const value = digest.readUInt32BE(offset) & 0x7fffffff;
  return String(value % 1_000_000).padStart(6, '0');
}

const nowStep = () => Math.floor(Date.now() / 30000);

// The server accepts a step only once and only above the last one used (replay guard), within one step of drift.
class Authenticator {
  constructor(secret) { this.secret = secret; this.last = -1; }
  async next() {
    for (;;) {
      const step = Math.max(nowStep(), this.last + 1);
      if (step <= nowStep() + 1) { this.last = step; return totp(this.secret, step); }
      await sleep(1000);
    }
  }
  wrong() {
    const valid = new Set([-2, -1, 0, 1, 2].map((d) => totp(this.secret, nowStep() + d)));
    for (let n = 100000; ; n += 7) if (!valid.has(String(n))) return String(n);
  }
}

// --- the real listener as a child process ---

function freePort() {
  return new Promise((ok, fail) => {
    const probe = createServer();
    probe.once('error', fail);
    probe.listen(0, '127.0.0.1', () => { const { port } = probe.address(); probe.close(() => ok(port)); });
  });
}

async function startHost({ locked = false, password, points = 'none' }) {
  const stateDir = mkdtempSync(join(tmpdir(), 'pa-e2e-'));
  const port = await freePort();
  const args = [join(here, 'server.py'), '--state-dir', stateDir, '--port', String(port), ...(locked ? ['--locked'] : []), '--points', points];
  const child = spawn('python3', args, {
    cwd: repo,
    env: { ...process.env, PYTHONPATH: join(repo, 'src'), E2E_PASSWORD: password },
    stdio: ['ignore', 'pipe', 'pipe'],
  });
  let errors = '';
  child.stderr.on('data', (d) => { errors = (errors + d).slice(-2000); });
  const first = await new Promise((ok, fail) => {
    let buffer = '';
    const timer = setTimeout(() => fail(new Error('host did not start in 60 s')), 60000);
    child.stdout.on('data', (d) => {
      buffer += d;
      const line = buffer.split('\n')[0];
      if (buffer.includes('\n')) { clearTimeout(timer); try { ok(JSON.parse(line)); } catch (e) { fail(e); } }
    });
    child.once('exit', (code) => { clearTimeout(timer); fail(new Error(`host exited early (${code}): ${errors.replace(/\s+/g, ' ')}`)); });
  });
  const stop = async () => {
    if (child.exitCode === null) {
      const gone = new Promise((r) => child.once('exit', r));
      child.kill('SIGTERM');
      await Promise.race([gone, sleep(5000)]);
      if (child.exitCode === null) child.kill('SIGKILL'); // its own child, nothing else
    }
    rmSync(stateDir, { recursive: true, force: true }); // only the folder this run created
  };
  return { origin: first.origin, token: first.token, stop };
}

// --- helpers for the browser ---

async function launch() {
  const args = ['--host-resolver-rules=MAP * ~NOTFOUND , EXCLUDE localhost', '--disable-features=Translate'];
  if (process.env.PA_E2E_NO_SANDBOX === '1') args.push('--no-sandbox');
  return chromium.launch({ executablePath: chromePath, headless: true, args });
}

async function openPage(browser, viewport) {
  const context = await browser.newContext({ viewport, locale: 'de-DE', serviceWorkers: 'block', colorScheme: process.env.PA_E2E_DARK === '1' ? 'dark' : 'light' });
  const page = await context.newPage();
  const problems = [];
  page.on('pageerror', (e) => problems.push(`pageerror: ${e.message}`));
  page.on('console', (m) => {
    // refused calls the test provokes on purpose show up as "Failed to load resource": not a finding
    if (m.type() === 'error' && !/Failed to load resource/.test(m.text())) problems.push(`console: ${m.text()}`);
  });
  page.on('dialog', (d) => { problems.push(`dialog: ${d.type()}`); d.dismiss(); }); // an injected script would show one
  return { context, page, problems };
}

let shotCount = 0;
async function shot(page, name) {
  if (shotsDir) await page.screenshot({ path: join(shotsDir, `${String(++shotCount).padStart(2, '0')}-${name}.png`), fullPage: true });
}

async function step(page, label, work) {
  try {
    await work();
    log(`  ok   ${label}`);
  } catch (error) {
    await shot(page, `FAIL-${label.replace(/\W+/g, '_')}`).catch(() => {});
    error.message = `step "${label}": ${error.message}`;
    throw error;
  }
}

const ok = (condition, text) => { if (!condition) throw new Error(`expected: ${text}`); };
const heading = (page, name) => page.getByRole('heading', { name, level: 1 });
const T = { timeout: 15000 };

async function expectSignedOutForm(page) {
  await heading(page, 'Anmelden').waitFor(T);
}

// --- scenario 1: the whole way in, per viewport ---

async function mainFlow(browser, viewport, label, password) {
  log(`scenario main @ ${label} (${viewport.width}x${viewport.height})`);
  const host = await startHost({ password });
  const { context, page, problems } = await openPage(browser, viewport);
  try {
    const cdp = await context.newCDPSession(page);
    await cdp.send('WebAuthn.enable');
    const { authenticatorId } = await cdp.send('WebAuthn.addVirtualAuthenticator', {
      options: {
        protocol: 'ctap2', transport: 'internal', hasResidentKey: true, hasUserVerification: true,
        isUserVerified: true, automaticPresenceSimulation: true,
      },
    });
    let authenticator;

    await step(page, 'one-time link opens the setup', async () => {
      await page.goto(`${host.origin}/app/#setup=${host.token}`);
      await heading(page, 'Konto einrichten').waitFor(T);
      const secret = (await page.locator('#secret').innerText()).replace(/\s+/g, '');
      ok(/^[A-Z2-7]{32}$/.test(secret), `an authenticator key of 32 characters (got length ${secret.length})`);
      authenticator = new Authenticator(secret);
      await shot(page, `${label}-setup`);
    });

    await step(page, 'setup: password, first code, recovery codes', async () => {
      await page.locator('#newpw').fill(password);
      await page.locator('#repeat').fill(password);
      await page.locator('#code').fill(await authenticator.next());
      await page.getByRole('button', { name: 'Konto einrichten' }).click();
      await heading(page, 'Wiederherstellungscodes').waitFor(T);
      ok((await page.locator('.codes span').count()) === 10, 'ten recovery codes');
      await shot(page, `${label}-recovery-codes`);
      await page.getByRole('button', { name: 'Ich habe die Codes gespeichert' }).click();
    });

    await step(page, 'Heute is shown for the new account', async () => {
      await heading(page, new RegExp(USER, 'i')).waitFor(T);
      const state = await page.evaluate(() => fetch('/api/session').then((r) => r.json()));
      ok(state.authenticated === true && state.user === USER, 'session of the account');
      await shot(page, `${label}-heute`);
    });

    await step(page, 'passkey added in Einstellungen with the virtual authenticator', async () => {
      await page.getByRole('navigation', { name: 'Bereiche' }).getByRole('link', { name: 'Einstellungen' }).click();
      await heading(page, 'Einstellungen').waitFor(T);
      const card = page.locator('section', { has: page.locator('#pk-h') });
      await card.getByText('Noch kein Passkey angelegt.').waitFor(T);
      await card.getByLabel('Name für den neuen Passkey').fill('e2e passkey');
      await card.getByRole('button', { name: 'Passkey hinzufügen' }).click();
      await card.getByText('Der Passkey ist gespeichert.').waitFor(T);
      await card.getByText('e2e passkey').waitFor(T);
      await shot(page, `${label}-passkey-liste`);
      const list = await page.evaluate(() => fetch('/api/passkeys').then((r) => r.json()));
      ok(list.passkeys.length === 1 && list.passkeys[0].name === 'e2e passkey', 'one passkey with its name on the server');
      const { credentials } = await cdp.send('WebAuthn.getCredentials', { authenticatorId });
      ok(credentials.length === 1 && credentials[0].isResidentCredential, 'the virtual authenticator holds one resident credential');
    });

    await step(page, 'approval: listed as text, decided, gone', async () => {
      await page.getByRole('navigation', { name: 'Bereiche' }).getByRole('link', { name: 'Freigaben' }).click();
      await heading(page, 'Freigaben').waitFor(T);
      await page.getByText('1 offen').waitFor(T);
      await page.getByRole('link', { name: /^Prüfen/ }).click();
      await heading(page, /^Freigabe Nr\./).waitFor(T);
      const summary = await page.locator('.summary').innerText();
      ok(summary.includes('<script>'), 'the summary is shown as plain text, markup included');
      ok(!(await page.evaluate(() => 'pwned' in window || '__pwned' in window)), 'the injected script did not run');
      await shot(page, `${label}-freigabe`);
      await page.getByRole('button', { name: 'Freigeben', exact: true }).click();
      await page.getByText('Freigegeben.').first().waitFor(T);
      await page.getByText('Gerade wartet nichts auf dich.').waitFor(T);
      const left = await page.evaluate(() => fetch('/api/approvals').then((r) => r.json()));
      ok(left.approvals.length === 0, 'no open approval left on the server');
    });

    await step(page, 'setting changed, saved, still there after a reload', async () => {
      await page.getByRole('navigation', { name: 'Bereiche' }).getByRole('link', { name: 'Einstellungen' }).click();
      await heading(page, 'Einstellungen').waitFor(T);
      await page.locator('#f-PA_LANGUAGE').waitFor(T);
      await page.locator('#f-PA_LANGUAGE').selectOption('de');
      const card = page.locator('section', { has: page.locator('#g-language') });
      await card.getByRole('button', { name: 'Speichern' }).click();
      await card.getByText('Gespeichert.').waitFor(T);
      await shot(page, `${label}-einstellungen`);
      await page.reload();
      await heading(page, 'Einstellungen').waitFor(T);
      await page.locator('#f-PA_LANGUAGE').waitFor(T);
      ok((await page.locator('#f-PA_LANGUAGE').inputValue()) === 'de', 'the saved language is selected after a reload');
    });

    await step(page, 'sign out', async () => {
      await page.getByRole('button', { name: 'Abmelden' }).click();
      await expectSignedOutForm(page);
      const state = await page.evaluate(() => fetch('/api/session').then((r) => r.json()));
      ok(state.authenticated === false, 'the session is gone on the server');
    });

    await step(page, 'sign in with the passkey', async () => {
      await page.getByRole('button', { name: 'Mit Passkey anmelden' }).click();
      await page.getByRole('button', { name: 'Abmelden' }).waitFor(T); // the app keeps the route it was on
      const state = await page.evaluate(() => fetch('/api/session').then((r) => r.json()));
      ok(state.authenticated === true && state.user === USER, 'signed in by passkey');
      await shot(page, `${label}-passkey-angemeldet`);
    });

    await step(page, 'passkey removed after a question', async () => {
      await page.getByRole('navigation', { name: 'Bereiche' }).getByRole('link', { name: 'Einstellungen' }).click();
      await heading(page, 'Einstellungen').waitFor(T);
      const card = page.locator('section', { has: page.locator('#pk-h') });
      await card.getByText('e2e passkey').waitFor(T);
      await card.getByRole('button', { name: /entfernen$/ }).click();
      await card.getByText('Das ist dein letzter Passkey.').waitFor(T);
      await shot(page, `${label}-passkey-rueckfrage`);
      await card.getByRole('button', { name: 'Behalten' }).click();
      ok((await page.evaluate(() => fetch('/api/passkeys').then((r) => r.json()))).passkeys.length === 1, 'still one passkey after "Behalten"');
      await card.getByRole('button', { name: /entfernen$/ }).click();
      await card.getByRole('button', { name: 'Ja, entfernen' }).click();
      // a passkey sign-in counts as a fresh factor on the server: no send code is asked for here
      ok((await page.locator('#cd-code').count()) === 0, 'no send-code dialog after a passkey sign-in');
      await card.getByText('Der Passkey ist entfernt.').waitFor(T);
      await card.getByText('Noch kein Passkey angelegt.').waitFor(T);
      const list = await page.evaluate(() => fetch('/api/passkeys').then((r) => r.json()));
      ok(list.passkeys.length === 0, 'no passkey left on the server');
      await shot(page, `${label}-passkey-entfernt`);
      await page.getByRole('button', { name: 'Abmelden' }).click();
      await expectSignedOutForm(page);
    });

    await step(page, 'wrong authenticator code shows the error, then the right one signs in', async () => {
      await page.locator('#user').fill(USER);
      await page.locator('#password').fill(password);
      await page.getByRole('button', { name: 'Weiter zum Authenticator-Code' }).click();
      await heading(page, 'Code eingeben').waitFor(T);
      await page.locator('#code').fill(authenticator.wrong());
      await page.getByRole('button', { name: 'Anmelden', exact: true }).click();
      await page.getByRole('alert').filter({ hasText: 'Der Code stimmt nicht.' }).waitFor(T);
      await shot(page, `${label}-falscher-code`);
      await page.locator('#code').fill(await authenticator.next());
      await page.getByRole('button', { name: 'Anmelden', exact: true }).click();
      await page.getByRole('button', { name: 'Abmelden' }).waitFor(T);
    });

    await step(page, 'confirm dialog: double submit sends one request, Escape is blocked while it checks', async () => {
      // The server is fresh after a password sign-in, so the question is provoked in the browser: the first
      // /api/passkeys/begin answers "confirm required" and /api/confirm is held back for 1.5 s (browser side only,
      // the real server still checks the real code). That makes the busy window wide enough to test it.
      await page.getByRole('navigation', { name: 'Bereiche' }).getByRole('link', { name: 'Einstellungen' }).click();
      await heading(page, 'Einstellungen').waitFor(T);
      const card = page.locator('section', { has: page.locator('#pk-h') });
      await card.getByText('Noch kein Passkey angelegt.').waitFor(T);
      let confirms = 0;
      let begins = 0;
      await page.route('**/api/confirm', async (route) => { confirms += 1; await sleep(1500); await route.continue(); });
      await page.route('**/api/passkeys/begin', async (route) => {
        begins += 1;
        if (begins === 1) await route.fulfill({ status: 403, contentType: 'application/json', body: JSON.stringify({ error: 'confirm required' }) });
        else await route.continue();
      });
      try {
        await card.getByRole('button', { name: 'Passkey hinzufügen' }).click();
        await page.locator('#cd-code').waitFor(T);
        await page.locator('#cd-code').fill(await authenticator.next());
        // two submits in the same task, before the DOM could show the form as disabled
        await page.evaluate(() => { const f = document.querySelector('dialog form'); f.requestSubmit(); f.requestSubmit(); });
        await page.getByRole('button', { name: 'Wird geprüft' }).waitFor(T);
        await page.keyboard.press('Escape');
        await sleep(300);
        ok(await page.evaluate(() => !!document.querySelector('dialog[open]')), 'Escape does not close the dialog while the code is checked');
        await card.getByText('Der Passkey ist gespeichert.').waitFor(T); // confirmed once, the action ran once
        ok(confirms === 1, `exactly one /api/confirm request (got ${confirms})`);
        const list = await page.evaluate(() => fetch('/api/passkeys').then((r) => r.json()));
        ok(list.passkeys.length === 1, `one passkey registered (got ${list.passkeys.length})`);
        ok(begins === 2, `the registration started once after the confirmation (got ${begins - 1})`);
      } finally {
        await page.unroute('**/api/confirm');
        await page.unroute('**/api/passkeys/begin');
      }
    });

    await step(page, 'setting survived the sign-out, then sign out again', async () => {
      const settings = await page.evaluate(() => fetch('/api/settings').then((r) => r.json()));
      const language = settings.groups.flatMap((g) => g.keys).find((k) => k.key === 'PA_LANGUAGE');
      ok(language && language.value === 'de', 'PA_LANGUAGE is "de" on the server');
      await page.getByRole('button', { name: 'Abmelden' }).click();
      await expectSignedOutForm(page);
    });

    const overflow = await page.evaluate(() => document.documentElement.scrollWidth - window.innerWidth);
    if (overflow > 0) findings.push(`${label}: the page is ${overflow}px wider than the viewport (horizontal scroll)`);
    for (const problem of problems) {
      if (/^dialog:/.test(problem)) throw new Error(`an injected script opened a ${problem}`);
      findings.push(`${label}: ${problem}`);
    }
  } finally {
    await context.close();
    await host.stop();
  }
}

// --- scenario 2: the daily cap of wrong codes shows the HTTP-423 text ---

async function lockedFlow(browser, password) {
  log('scenario code lock (423) @ desktop');
  const host = await startHost({ locked: true, password });
  const { context, page } = await openPage(browser, { width: 1280, height: 800 });
  try {
    await step(page, 'password passes, the code step answers 423 with the notice', async () => {
      await page.goto(`${host.origin}/app/`);
      await expectSignedOutForm(page);
      await page.locator('#user').fill(USER);
      await page.locator('#password').fill(password);
      await page.getByRole('button', { name: 'Weiter zum Authenticator-Code' }).click();
      await heading(page, 'Code eingeben').waitFor(T);
      await page.locator('#code').fill('123456');
      await page.getByRole('button', { name: 'Anmelden', exact: true }).click();
      await page.getByRole('alert').filter({ hasText: 'Heute wurden zu viele falsche Codes eingegeben' }).waitFor(T);
      await page.getByRole('alert').filter({ hasText: 'Passkey oder einem Wiederherstellungscode' }).waitFor(T);
      await shot(page, 'sperre-423');
    });
  } finally {
    await context.close();
    await host.stop();
  }
}

// --- scenario 3: open points on Heute (steward V0, read only), three states ---

async function signUp(page, host, password) {
  await page.goto(`${host.origin}/app/#setup=${host.token}`);
  await heading(page, 'Konto einrichten').waitFor(T);
  const secret = (await page.locator('#secret').innerText()).replace(/\s+/g, '');
  await page.locator('#newpw').fill(password);
  await page.locator('#repeat').fill(password);
  await page.locator('#code').fill(totp(secret, nowStep()));
  await page.getByRole('button', { name: 'Konto einrichten' }).click();
  await heading(page, 'Wiederherstellungscodes').waitFor(T);
  await page.getByRole('button', { name: 'Ich habe die Codes gespeichert' }).click();
  await heading(page, new RegExp(USER, 'i')).waitFor(T);
}

async function pointsFlow(browser, viewport, label, how, password) {
  log(`scenario open points (${how}) @ ${label} (${viewport.width}x${viewport.height})`);
  const host = await startHost({ password, points: how });
  const { context, page, problems } = await openPage(browser, viewport);
  try {
    await signUp(page, host, password);
    const card = page.locator('section.points');
    await card.getByRole('heading', { name: 'Offene Punkte', level: 2 }).waitFor(T);
    const rows = page.locator('#points-list li.point');
    if (how === 'none') {
      await step(page, 'empty state', async () => {
        await card.getByText('Keine offenen Punkte.').waitFor(T);
        ok((await card.getByText('nichts offen').count()) === 1, 'count says "nichts offen"');
        ok((await rows.count()) === 0, 'no rows');
      });
    } else if (how === 'few') {
      await step(page, 'three points: overdue, deadline, condition; markup stays text', async () => {
        await rows.first().waitFor(T);
        ok((await rows.count()) === 3, 'three rows, no fold');
        ok((await card.getByRole('button').count()) === 0, 'no fold button below five points');
        const first = await rows.nth(0).innerText();
        ok(first.includes('<b>prüfen</b>'), 'the markup of the point text is shown as text');
        ok(/bis \d\d\.\d\d\./.test(first) && first.includes('überfällig') && first.includes('10 min'), 'deadline, "überfällig" and minutes on the overdue point');
        const second = await rows.nth(1).innerText();
        ok(/bis \d\d\.\d\d\./.test(second) && !second.includes('überfällig') && second.includes('25 min'), 'deadline without "überfällig"');
        ok((await rows.nth(2).innerText()).includes('wenn die Änderungen eingearbeitet sind'), 'condition as "wenn …"');
        ok((await card.locator('b, img, script').count()) === 0, 'no element was created from the text');
        ok(!(await page.evaluate(() => '__pwned' in window)), 'the injected handler did not run');
        ok((await card.getByRole('textbox').count()) === 0, 'read only: no input in the card');
      });
    } else {
      await step(page, 'six points: three shown, "+3 weitere" unfolds and folds', async () => {
        await rows.first().waitFor(T);
        ok((await rows.count()) === 3, 'three rows while folded');
        const more = card.getByRole('button', { name: '+3 weitere' });
        await more.waitFor(T);
        ok((await more.getAttribute('aria-expanded')) === 'false', 'aria-expanded is false');
        await shot(page, `${label}-punkte-zugeklappt`);
        await more.click();
        ok((await rows.count()) === 6, 'six rows after unfolding');
        await shot(page, `${label}-punkte-aufgeklappt`);
        await card.getByRole('button', { name: 'Weniger anzeigen' }).click();
        ok((await rows.count()) === 3, 'three rows again');
      });
    }
    if (how !== 'many') await shot(page, `${label}-punkte-${how}`);
    const overflow = await page.evaluate(() => document.documentElement.scrollWidth - window.innerWidth);
    if (overflow > 0) findings.push(`${label} points ${how}: the page is ${overflow}px wider than the viewport`);
    for (const problem of problems) {
      if (/^dialog:/.test(problem)) throw new Error(`an injected script opened a ${problem}`);
      findings.push(`${label} points ${how}: ${problem}`);
    }
  } finally {
    await context.close();
    await host.stop();
  }
}

// --- run ---

const started = Date.now();
const password = randomBytes(12).toString('base64url');
const browser = await launch();
let failure = null;
try {
  await mainFlow(browser, { width: 1280, height: 800 }, 'desktop', password);
  await mainFlow(browser, { width: 390, height: 844 }, 'phone', password);
  await lockedFlow(browser, password);
  for (const [vp, label] of [[{ width: 1280, height: 800 }, 'desktop'], [{ width: 390, height: 844 }, 'phone']]) {
    for (const how of ['none', 'few', 'many']) await pointsFlow(browser, vp, label, how, password);
  }
} catch (error) {
  failure = error;
} finally {
  await browser.close();
}
for (const text of findings) log(`  note ${text}`);
const seconds = Math.round((Date.now() - started) / 1000);
if (failure) {
  console.error(`E2E FAIL after ${seconds}s: ${failure.message}`);
  process.exit(1);
}
log(`E2E OK in ${seconds}s (9 scenarios, ${findings.length} notes)`);
