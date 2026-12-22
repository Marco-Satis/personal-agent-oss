// Approval link in a real browser: the form POST of the one-time approval page (T1 to T4).
//
//   node web/e2e/approve.mjs
//
// The server side of the origin check is covered by unit tests with hand-made headers. This run adds what only a
// browser shows: which headers Chromium really sends when it submits the page's own form, when the page carries a
// stricter Referrer-Policy, and when another site submits a form to the approval address.
//
//   T1  the page's own form (default Referrer-Policy same-origin): 200, Origin is the page origin,
//       Sec-Fetch-Site is same-origin, the approval is granted once; a deny works the same way
//   T2  Referrer-Policy no-referrer (test switch in the host process only): the browser sends "Origin: null",
//       the server answers 403 and the approval stays open
//   T3  another origin submits an auto-submitting form with a valid one-time field: 403, approval stays open
//   T4  Back and a second submit of the same form: the link is spent (404), the decision does not change
//
// Same requirements as run.mjs: playwright-core and a Chromium that are NOT dependencies of this repo
// (PA_E2E_PLAYWRIGHT, PA_E2E_CHROME, PA_E2E_NO_SANDBOX, optional PA_E2E_SHOTS). A missing one prints
// "E2E SKIP: ..." and exits 0; a failure exits 1.
//
// Each host is web/e2e/approve_host.py: the real approval server on 127.0.0.1 with a fresh temporary state folder, a
// fake provider and notifier. The browser may reach localhost only. The test token for the status endpoint exists
// in memory for one run and is never printed.

import { spawn } from 'node:child_process';
import { existsSync, mkdirSync, mkdtempSync, rmSync } from 'node:fs';
import { createServer as createHttp } from 'node:http';
import { createRequire } from 'node:module';
import { createServer as createTcp } from 'node:net';
import { homedir, tmpdir } from 'node:os';
import { dirname, join, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';

const here = dirname(fileURLToPath(import.meta.url));
const repo = resolve(here, '..', '..');
const playwrightPath = process.env.PA_E2E_PLAYWRIGHT || join(homedir(), '.local/share/browser-mcp/node_modules/playwright-core');
const chromePath = process.env.PA_E2E_CHROME || join(homedir(), '.cache/ms-playwright/chromium-1228/chrome-linux64/chrome');
const shotsDir = process.env.PA_E2E_SHOTS || '';

if (!existsSync(playwrightPath) || !existsSync(chromePath)) {
  console.log(`E2E SKIP: playwright-core (${existsSync(playwrightPath) ? 'found' : 'missing'}) or chrome (${existsSync(chromePath) ? 'found' : 'missing'}); set PA_E2E_PLAYWRIGHT and PA_E2E_CHROME`);
  process.exit(0);
}
const { chromium } = createRequire(import.meta.url)(playwrightPath);
if (shotsDir) mkdirSync(shotsDir, { recursive: true });

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const log = (text) => console.log(text);
const findings = []; // observations that are not failures
const T = { timeout: 15000 };
const ok = (condition, text) => { if (!condition) throw new Error(`expected: ${text}`); };

function freePort() {
  return new Promise((done, fail) => {
    const probe = createTcp();
    probe.once('error', fail);
    probe.listen(0, '127.0.0.1', () => { const { port } = probe.address(); probe.close(() => done(port)); });
  });
}

// --- the real approval server as a child process ---

async function startHost({ count, noReferrer = false }) {
  const stateDir = mkdtempSync(join(tmpdir(), 'pa-e2e-approve-'));
  const port = await freePort();
  const args = [join(here, 'approve_host.py'), '--state-dir', stateDir, '--port', String(port), '--count', String(count), ...(noReferrer ? ['--no-referrer'] : [])];
  const child = spawn('python3', args, { cwd: repo, env: { ...process.env, PYTHONPATH: join(repo, 'src') }, stdio: ['ignore', 'pipe', 'pipe'] });
  let errors = '';
  child.stderr.on('data', (d) => { errors = (errors + d).slice(-2000); });
  const first = await new Promise((done, fail) => {
    let buffer = '';
    const timer = setTimeout(() => fail(new Error('host did not start in 60 s')), 60000);
    child.stdout.on('data', (d) => {
      buffer += d;
      if (buffer.includes('\n')) { clearTimeout(timer); try { done(JSON.parse(buffer.split('\n')[0])); } catch (e) { fail(e); } }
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
  // state of one approval from the server itself (not from the page): pending | allowed | denied | expired
  const state = async (id) => {
    const answer = await fetch(`${first.loopback}/internal/approvals/${id}?wait=0`, { headers: { Authorization: `Bearer ${first.token}` } });
    ok(answer.status === 200, `the status endpoint answers 200 (got ${answer.status})`);
    return (await answer.json()).state;
  };
  return { origin: first.origin, loopback: first.loopback, ids: first.ids, state, stop };
}

// --- helpers for the browser ---

async function launch() {
  // evil.test stands for another site: it maps to loopback, everything else except localhost does not resolve
  const args = ['--host-resolver-rules=MAP evil.test 127.0.0.1 , MAP * ~NOTFOUND , EXCLUDE localhost', '--disable-features=Translate'];
  if (process.env.PA_E2E_NO_SANDBOX === '1') args.push('--no-sandbox');
  return chromium.launch({ executablePath: chromePath, headless: true, args });
}

async function openPage(browser, viewport) {
  const context = await browser.newContext({ viewport, locale: 'de-DE', serviceWorkers: 'block', colorScheme: process.env.PA_E2E_DARK === '1' ? 'dark' : 'light' });
  const page = await context.newPage();
  const problems = [];
  page.on('pageerror', (e) => problems.push(`pageerror: ${e.message}`));
  page.on('dialog', (d) => { problems.push(`dialog: ${d.type()}`); d.dismiss(); }); // an injected script would show one
  return { context, page, problems };
}

let shotCount = 0;
async function shot(page, name) {
  if (shotsDir) await page.screenshot({ path: join(shotsDir, `approve-${String(++shotCount).padStart(2, '0')}-${name}.png`), fullPage: true });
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

const post = (page, click) => Promise.all([page.waitForResponse((r) => r.request().method() === 'POST', T), click()]).then(([r]) => r);
const approveUrl = (host, id) => `${host.origin}/approve/${id}`;
const csrfOf = (page) => page.locator('input[name=csrf]').getAttribute('value');

// --- scenarios ---

async function sameOrigin(browser, host) {
  const [idAllow, , idDeny] = host.ids;
  const { context, page, problems } = await openPage(browser, { width: 390, height: 844 });
  let csrf = '';
  await step(page, 'T1 allow: the page form posts same-origin and the approval is granted once', async () => {
    await page.goto(approveUrl(host, idAllow), T);
    ok((await page.locator('pre').innerText()).includes('<script>'), 'the summary is shown as plain text');
    csrf = await csrfOf(page);
    await shot(page, 'page');
    const response = await post(page, () => page.locator('button[name=decision][value=allow]').click());
    const headers = await response.request().allHeaders();
    ok(response.status() === 200, `status 200 (got ${response.status()})`);
    ok(headers.origin === host.origin, `Origin is the page origin (got ${headers.origin})`);
    ok(headers['sec-fetch-site'] === 'same-origin', `Sec-Fetch-Site same-origin (got ${headers['sec-fetch-site']})`);
    await page.getByText('Erlaubt.').waitFor(T);
    await shot(page, 'allowed');
    ok((await host.state(idAllow)) === 'allowed', 'the server shows the approval as allowed');
    ok((await page.evaluate(() => window.__pwned)) === undefined, 'no script from the summary ran');
  });
  await step(page, 'T4 Back and a second submit: the link is spent and the decision stays', async () => {
    await page.goBack();
    await page.waitForLoadState('domcontentloaded');
    if ((await page.locator('form').count()) > 0) findings.push('Back showed the old form again (page came from a cache)');
    // the same request the form would send again, with the one-time field the first page carried
    const replay = await post(page, () => page.evaluate(({ id, field }) => {
      const form = document.createElement('form');
      form.method = 'post';
      form.action = `/approve/${id}`;
      for (const [name, value] of [['csrf', field], ['decision', 'deny']]) {
        const input = document.createElement('input');
        input.type = 'hidden'; input.name = name; input.value = value;
        form.append(input);
      }
      document.body.append(form);
      form.submit();
    }, { id: idAllow, field: csrf }).catch(() => {})); // the navigation may end the evaluate call
    ok(replay.status() === 404, `the second submit is answered 404 (got ${replay.status()})`);
    await page.getByText('schon benutzt').waitFor(T);
    ok((await host.state(idAllow)) === 'allowed', 'the approval is still allowed, not flipped by the replay');
  });
  await step(page, 'T1 deny: the other button works the same way', async () => {
    await page.goto(approveUrl(host, idDeny), T);
    const response = await post(page, () => page.locator('button[name=decision][value=deny]').click());
    ok(response.status() === 200, `status 200 (got ${response.status()})`);
    await page.getByText('Abgelehnt.').waitFor(T);
    ok((await host.state(idDeny)) === 'denied', 'the server shows the approval as denied');
  });
  ok(problems.length === 0, `no page error or dialog (${problems.join('; ')})`);
  await context.close();
}

async function noReferrerPolicy(browser, host) {
  const [id] = host.ids;
  const { context, page, problems } = await openPage(browser, { width: 390, height: 844 });
  await step(page, 'T2 Referrer-Policy no-referrer: "Origin: null" is rejected and the approval stays open', async () => {
    await page.goto(approveUrl(host, id), T);
    const response = await post(page, () => page.locator('button[name=decision][value=allow]').click());
    const headers = await response.request().allHeaders();
    ok(headers.origin === 'null', `the browser sends Origin: null (got ${headers.origin})`);
    ok(response.status() === 403, `status 403 (got ${response.status()})`);
    await page.getByText('Anfrage abgewiesen.').waitFor(T);
    await shot(page, 'rejected');
    ok((await host.state(id)) === 'pending', 'the approval is still pending');
  });
  ok(problems.length === 0, `no page error or dialog (${problems.join('; ')})`);
  await context.close();
}

async function foreignOrigin(browser, host, servers) {
  const [, id] = host.ids;
  const { context, page, problems } = await openPage(browser, { width: 390, height: 844 });
  await step(page, 'T3 another origin submits a form with a valid one-time field: 403 and the approval stays open', async () => {
    const markup = await (await fetch(approveUrl({ origin: host.loopback }, id))).text();
    const found = /name="csrf"\s+value="([^"]+)"/.exec(markup);
    ok(found, 'the approval page carries the one-time field');
    // a second server under another host name (evil.test), so the browser sees a different site
    const evilPort = await freePort();
    const evil = createHttp((request, reply) => {
      reply.setHeader('Content-Type', 'text/html; charset=utf-8');
      reply.end(`<!doctype html><title>other site</title><form id="f" method="post" action="${approveUrl(host, id)}">`
        + `<input type="hidden" name="csrf" value="${found[1]}"><input type="hidden" name="decision" value="allow"></form>`
        + '<script>document.getElementById("f").submit()</script>');
    });
    servers.push(evil);
    await new Promise((done) => evil.listen(evilPort, '127.0.0.1', done));
    const [response] = await Promise.all([
      page.waitForResponse((r) => r.request().method() === 'POST' && r.url().startsWith(host.origin), T),
      page.goto(`http://evil.test:${evilPort}/`).catch(() => {}), // the auto-submit replaces this navigation
    ]);
    const headers = await response.request().allHeaders();
    ok(headers.origin === `http://evil.test:${evilPort}`, `Origin is the other site (got ${headers.origin})`);
    ok(headers['sec-fetch-site'] === 'cross-site', `Sec-Fetch-Site is cross-site (got ${headers['sec-fetch-site']})`);
    ok(response.status() === 403, `status 403 (got ${response.status()})`);
    await page.getByText('Anfrage abgewiesen.').waitFor(T);
    ok((await host.state(id)) === 'pending', 'the approval is still pending');
  });
  ok(problems.length === 0, `no page error or dialog (${problems.join('; ')})`);
  await context.close();
}

// --- main ---

const started = Date.now();
const hosts = [];
const servers = [];
let browser;
let failure = null;
try {
  browser = await launch();
  const normal = await startHost({ count: 3 });
  hosts.push(normal);
  await sameOrigin(browser, normal);
  await foreignOrigin(browser, normal, servers);
  const strict = await startHost({ count: 1, noReferrer: true });
  hosts.push(strict);
  await noReferrerPolicy(browser, strict);
} catch (error) {
  failure = error;
} finally {
  if (browser) await browser.close().catch(() => {});
  for (const server of servers) server.close();
  for (const host of hosts) await host.stop().catch(() => {});
}
const seconds = Math.round((Date.now() - started) / 1000);
for (const note of findings) log(`  note ${note}`);
if (failure) {
  console.error(`APPROVE E2E FAIL after ${seconds}s: ${failure.message}`);
  process.exit(1);
}
log(`APPROVE E2E OK in ${seconds}s (4 scenarios, ${findings.length} notes)`);
