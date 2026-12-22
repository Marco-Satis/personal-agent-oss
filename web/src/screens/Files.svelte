<script>
  import { untrack, tick } from 'svelte';
  import { api, ApiError } from '../lib/api.js';
  import { session, signedOut } from '../lib/session.svelte.js';
  import { router } from '../lib/router.svelte.js';
  import { listen } from '../lib/live.js';
  import {
    isImage, sizeText, dateText, daysLeftText, change, undo as undoSeq, restoreFromTrash, problem, suggestion, upload,
    nextPage, pause, pauseSeconds, samePages,
    MAX_UPLOAD_BYTES, MAX_THUMB_BYTES,
  } from '../lib/files.js';
  import FileCard from '../components/FileCard.svelte';
  import FileDetail from '../components/FileDetail.svelte';
  import FileViewer from '../components/FileViewer.svelte';
  import FolderPicker from '../components/FolderPicker.svelte';
  import UndoNotice from '../components/UndoNotice.svelte';
  import ConfirmDialog from '../components/ConfirmDialog.svelte';

  // Dateien: the file area of one root (D7). Everything the file system delivers (names, labels, folder names, text)
  // is shown as text only, never as markup, never in a log line, never in the browser storage. The screen only uses
  // the routes of the server; every change names the version it saw (If-Match) and offers the way back.
  const enc = encodeURIComponent;
  const plural = (n, one, many) => (n === 1 ? one : many);
  const FILE_LIMIT = 20; // the server's limit for a permanent delete without naming the count (MAX_PERMANENT_FILES)
  const THUMBS = 16; // at most this many small pictures are loaded as previews per view (the server limits reads)

  const folder = $derived(router.param);

  let load = $state('loading'); // loading | ready | error | forbidden | off | noroot
  let stale = $state(false); // a reload failed after the view had loaded
  let viewError = $state(''); // the search, label or folder just chosen did not load: this text stands for the rows
  let live = $state('connecting');
  let root = $state(null);
  let entries = $state([]);
  let total = $state(0);
  let nextOffset = $state(null);
  let more = $state(false); // "load more" is running
  let trash = $state({ entries: [], total: 0, bytes: 0, keep_days: 30 });
  let trashLoad = $state('loading');
  let tab = $state('files'); // files | trash
  let view = $state(typeof matchMedia === 'function' && matchMedia('(min-width: 821px)').matches ? 'grid' : 'list');
  let query = $state('');
  let appliedQuery = $state('');
  let labelFilter = $state('');
  let labelPool = $state([]);
  let selecting = $state(false);
  let picked = $state([]);
  let detailId = $state('');
  let viewerId = $state('');
  let picker = $state(null); // { mode: 'move' | 'copy' | 'restore', targets: [...], hint }
  let asking = $state(null); // a purge waiting for the send code
  let purgeAsk = $state(null); // { kind: 'one' | 'all', item? } waiting for "really delete"
  let manyAsk = $state(null); // { target, count }: more files than the plain limit, the person confirms the exact number
  let notice = $state(null); // { kind: 'ok' | 'error', text, undo: [...] | null }
  let noticeBusy = $state(false);
  let uploads = $state([]);
  let dragging = $state(false);
  let working = 0; // changes of this screen in flight: live events wait until they are done (uploads do not count)
  let trail = $state([]);
  let shownFolder = $state(''); // the folder the rows on the screen belong to: writing goes there and nowhere else
  let shownView = ''; // folder, search and label of the rows on the screen
  let dockHeight = $state(0);
  let heading;
  let pickInput = $state();
  let photoInput = $state();
  let folderDialog;
  let folderName = $state('');
  let folderProblem = $state('');
  let folderBusy = $state(false);
  let folderParent = '';
  let folderInput;
  let purgeDialog;
  let manyDialog;
  let reqSeq = 0;
  let settledSeq = 0; // the list request that last answered for the view now shown
  let uploadKey = 0;
  let refreshTimer = 0;
  const names = new Map(); // folder id -> name, parent -> learned from the lists seen (for the way back up)
  const parents = new Map();

  const searching = $derived(Boolean(appliedQuery.trim() || labelFilter));
  const detail = $derived(detailId ? entries.find((e) => e.id === detailId) ?? null : null);
  const images = $derived(entries.filter((e) => e.kind === 'file' && isImage(e.name)));
  const viewerIndex = $derived(viewerId ? images.findIndex((e) => e.id === viewerId) : -1);
  const thumbIds = $derived(images.filter((e) => e.size <= MAX_THUMB_BYTES).slice(0, THUMBS).map((e) => e.id));
  const pickedEntries = $derived(entries.filter((e) => picked.includes(e.id)));
  const busyUploads = $derived(uploads.some((u) => u.state === 'wait' || u.state === 'run'));
  const rootName = $derived(root?.label || 'Dateien');

  // --- loading ---

  function learn(parentId, list) {
    if (parentId !== null) {
      for (const e of list) {
        if (e.kind === 'dir') { names.set(e.id, e.name); parents.set(e.id, parentId); }
      }
    }
    const pool = new Set(labelPool);
    for (const e of list) for (const l of e.labels || []) pool.add(l);
    if (pool.size !== labelPool.length) labelPool = [...pool].sort((a, b) => a.localeCompare(b, 'de'));
  }

  // The chain from the root down to the open folder, when the server sends it ([{ id, name }, ...]). Without it only the
  // folders seen on the way here have names.
  function learnPath(path) {
    let parent = '';
    for (const step of Array.isArray(path) ? path : []) {
      names.set(step.id, step.name);
      parents.set(step.id, parent);
      parent = step.id;
    }
  }

  function buildTrail() {
    const out = [];
    let id = folder;
    for (let guard = 0; id && guard < 40; guard += 1) {
      out.unshift({ id, name: names.get(id) || 'Ordner' });
      id = parents.get(id) || '';
    }
    trail = out;
  }

  function clearRows() {
    entries = [];
    picked = [];
    detailId = '';
    viewerId = '';
  }

  // `wanted`: the view a list request was for.
  function failed(e, kind, wanted = '') {
    if (e instanceof ApiError && e.status === 401) { signedOut(); return true; }
    if (kind === 'list') {
      if (e instanceof ApiError && e.status === 403) load = 'forbidden';
      else if (e instanceof ApiError && e.status === 404 && load === 'loading' && !folder) load = 'off';
      else if (e instanceof ApiError && e.status === 404 && folder) { // replaced, so that "back" does not lead here again
        fail('Diesen Ordner gibt es nicht mehr. Du siehst jetzt den obersten Ordner.');
        location.replace('#/dateien');
      } else if (load !== 'ready' || shownFolder !== folder) { // never show the rows of one folder under another one
        clearRows();
        load = 'error';
      } else if (wanted !== shownView) { // nor the rows of one search under another one; the search field stays
        clearRows();
        nextOffset = null;
        shownView = '';
        stale = false;
        viewError = searching ? 'Die Suche hat gerade nicht geklappt.' : 'Der Ordner konnte nicht geladen werden.';
      }
      else stale = true;
    }
    return false;
  }

  async function loadList(retry = true, background = false) {
    const mine = ++reqSeq;
    const q = appliedQuery.trim();
    const asked = folder;
    const base = q || labelFilter ? `/api/files/search?q=${enc(q)}&label=${enc(labelFilter)}` : `/api/files?parent=${enc(asked)}`;
    const wanted = JSON.stringify([asked, q, labelFilter]);
    try { // the same view again: as far down as "load more" had come, so no row and no selection gets lost
      const data = await samePages((offset) => api(`${base}&limit=200${offset ? `&offset=${offset}` : ''}`, { background }), wanted === shownView ? entries.length : 0);
      if (mine !== reqSeq) return;
      settledSeq = mine;
      shownFolder = asked;
      shownView = wanted;
      if (!data.root) { root = null; entries = []; load = 'noroot'; return; }
      root = data.root;
      entries = data.entries || [];
      total = data.total ?? entries.length;
      nextOffset = data.next_offset ?? null;
      learn(q || labelFilter ? null : folder, entries);
      learnPath(data.path);
      buildTrail();
      picked = picked.filter((id) => entries.some((e) => e.id === id));
      load = 'ready';
      stale = false;
      viewError = '';
    } catch (e) {
      if (mine !== reqSeq) return;
      if (e instanceof ApiError && e.status === 409 && retry) { setTimeout(() => loadList(false, background), 300); return; }
      if (wanted === shownView) settledSeq = mine;
      failed(e, 'list', wanted);
    }
  }

  // A late page belongs to the view it was asked for: while the list reloads (folder, search, label) the button waits,
  // and a page that arrives after the view changed is dropped, so nothing of the old view becomes selectable here.
  async function loadMore() {
    if (nextOffset === null || more || settledSeq !== reqSeq) return;
    more = true;
    const view = reqSeq;
    const offset = nextOffset;
    const q = appliedQuery.trim();
    try {
      const data = q || labelFilter
        ? await api(`/api/files/search?q=${enc(q)}&label=${enc(labelFilter)}&limit=200&offset=${offset}`)
        : await api(`/api/files?parent=${enc(folder)}&limit=200&offset=${offset}`);
      if (view !== reqSeq) return;
      const known = new Set(entries.map((e) => e.id));
      const add = (data.entries || []).filter((e) => !known.has(e.id));
      entries = [...entries, ...add];
      nextOffset = nextPage(offset, data);
      learn(q || labelFilter ? null : folder, add);
    } catch (e) {
      if (view !== reqSeq) return;
      if (failed(e, 'more')) return;
      fail(problem(e));
      if (e instanceof ApiError && (e.status === 404 || e.status === 409)) loadList(); // the text promises it
    } finally {
      more = false;
    }
  }

  async function loadTrash(background = false) {
    try {
      const data = await api('/api/files/trash', { background });
      trash = { entries: data.entries || [], total: data.total ?? 0, bytes: data.bytes ?? 0, keep_days: data.keep_days ?? 30 };
      trashLoad = 'ready';
    } catch (e) {
      if (e instanceof ApiError && e.status === 401) signedOut();
      else if (trashLoad !== 'ready') trashLoad = e instanceof ApiError && e.status === 403 ? 'forbidden' : 'error';
    }
  }

  const reloadAll = (background = false) => Promise.all([loadList(true, background), loadTrash(background)]);

  // The folder, the search and the tab decide what is shown; the typed search waits a moment for more letters.
  $effect(() => {
    const typed = query;
    const t = setTimeout(() => { appliedQuery = typed; }, 300);
    return () => clearTimeout(t);
  });
  $effect(() => {
    void folder; void appliedQuery; void labelFilter;
    untrack(() => { if (load !== 'loading') stale = false; loadList(); });
  });
  $effect(() => {
    void folder;
    untrack(() => { picked = []; });
  });
  $effect(() => {
    untrack(() => loadTrash());
  });

  // A change from elsewhere (another device, the assistant, an upload): load again without touching what is typed
  // or selected. During a change of this screen the events are dropped, because a reload follows it anyway. A running
  // upload sends one event per file: then one reload every few seconds is enough (reads are limited per minute).
  function scheduleRefresh(background) {
    if (working > 0 || (pumping && refreshTimer)) return;
    clearTimeout(refreshTimer);
    refreshTimer = setTimeout(() => { refreshTimer = 0; reloadAll(background); }, pumping ? 5000 : 200);
  }
  $effect(() => {
    const stop = listen(['files.changed', 'reset'], () => scheduleRefresh(true), (s) => { live = s; });
    const visible = () => { if (!document.hidden) scheduleRefresh(false); };
    document.addEventListener('visibilitychange', visible);
    return () => { stop(); clearTimeout(refreshTimer); document.removeEventListener('visibilitychange', visible); };
  });

  // A file dropped beside the list would be opened by the browser instead of the app, and a running upload would be lost.
  $effect(() => {
    const beside = (event) => {
      if (event.defaultPrevented || !event.dataTransfer?.types?.includes('Files')) return;
      event.preventDefault();
      event.dataTransfer.dropEffect = 'none';
    };
    addEventListener('dragover', beside);
    addEventListener('drop', beside);
    return () => { removeEventListener('dragover', beside); removeEventListener('drop', beside); };
  });

  // The bar at the bottom covers the page: focused controls scroll clear of it, however many rows it has.
  $effect(() => {
    const page = document.documentElement;
    page.style.scrollPaddingBottom = `${dockHeight + 8}px`;
    return () => { page.style.scrollPaddingBottom = ''; };
  });

  $effect(() => {
    void folder;
    heading?.focus({ preventScroll: true });
  });
  // When the control that was used is gone (closed sheet, closed bar), the keyboard goes on at the heading.
  async function keepFocus() {
    await tick();
    if (!document.activeElement || document.activeElement === document.body) heading?.focus({ preventScroll: true });
  }
  $effect(() => {
    if (detailId && load === 'ready' && !detail) detailId = '';
    if (viewerId && load === 'ready' && viewerIndex < 0) viewerId = '';
  });

  // --- messages ---

  const announce = (text, undos = []) => { notice = { kind: 'ok', text, undo: undos.length ? undos : null }; };
  const fail = (text) => { notice = { kind: 'error', text }; };
  const journaled = (r) => (r && r.journaled && Number.isInteger(r.seq) ? [{ kind: 'journal', seq: r.seq }] : []);

  async function settle() {
    working = Math.max(0, working - 1);
    if (working === 0) await reloadAll();
  }

  // Runs one change per entry (each names its own version). Returns what worked and what did not.
  async function batch(items, fn) {
    working += 1;
    const done = [];
    const errors = [];
    try {
      for (const item of items) {
        try { done.push(await fn(item)); } catch (e) {
          if (e instanceof ApiError && e.status === 401) { signedOut(); return { done, errors, out: true }; }
          errors.push(e);
        }
      }
    } finally {
      await settle();
    }
    return { done, errors, out: false };
  }

  function report(result, one, many, verb, extra = '') {
    const { done, errors } = result;
    if (!done.length) { if (errors.length) fail(`${problem(errors[0])}${extra}`); return; }
    const undos = done.flatMap((r) => (r.undo ? [r.undo] : []));
    let text = done.length === 1 ? one(done[0]) : `${done.length} Einträge ${many}.`;
    if (errors.length) text += ` ${errors.length} ${plural(errors.length, 'ließ sich', 'ließen sich')} nicht ${verb}: ${problem(errors[0])}`;
    announce(`${text}${extra}`, undos);
  }

  // --- undo ---

  async function doUndo() {
    if (!notice?.undo || noticeBusy) return;
    const steps = [...notice.undo].reverse();
    noticeBusy = true;
    working += 1;
    let bad = 0;
    try {
      for (const step of steps) {
        try {
          if (step.kind === 'journal') await undoSeq(step.seq);
          else await restoreFromTrash(step.nr);
        } catch (e) {
          if (e instanceof ApiError && e.status === 401) { signedOut(); return; }
          bad += 1;
        }
      }
      if (bad === 0) announce('Rückgängig gemacht.');
      else fail(bad === steps.length ? 'Das ließ sich nicht rückgängig machen, weil sich danach etwas geändert hat.' : 'Nur ein Teil ließ sich rückgängig machen. Der Rest hat sich danach geändert.');
    } finally {
      noticeBusy = false;
      await settle();
    }
  }

  // --- changes ---

  async function renameEntry(entry, name) {
    working += 1;
    try {
      const r = await change(entry.id, 'rename', entry.etag, { name });
      announce(`Umbenannt in „${r.entry.name}“.`, journaled(r.entry));
      if (r.entry.id && r.entry.id !== entry.id && detailId === entry.id) detailId = r.entry.id;
      return '';
    } catch (e) {
      if (e instanceof ApiError && e.status === 401) { signedOut(); return ''; }
      const s = suggestion(e);
      return s ? `${problem(e)} Vorschlag: ${s}` : problem(e);
    } finally {
      await settle();
    }
  }

  async function setLabels(entry, labels) {
    working += 1;
    try {
      const r = await change(entry.id, 'labels', entry.etag, { labels });
      announce('Etiketten geändert.', journaled(r.entry));
      return '';
    } catch (e) {
      if (e instanceof ApiError && e.status === 401) { signedOut(); return ''; }
      return problem(e);
    } finally {
      await settle();
    }
  }

  async function moveEntries(targets, parent) {
    const result = await batch(targets, async (e) => {
      const r = await change(e.id, 'move', e.etag, { parent });
      return { name: e.name, undo: journaled(r.entry)[0] };
    });
    report(result, (d) => `„${d.name}“ verschoben.`, 'verschoben', 'verschieben');
  }

  async function copyEntries(targets, parent) {
    const files = targets.filter((e) => e.kind === 'file');
    if (!files.length) { fail('Ordner lassen sich nicht kopieren.'); return; }
    const result = await batch(files, async (e) => {
      let r;
      try {
        r = await change(e.id, 'copy', e.etag, { parent });
      } catch (err) {
        const s = suggestion(err); // the copy lands next to the original: take the free name the server proposes
        if (!s) throw err;
        r = await change(e.id, 'copy', e.etag, { parent, name: s });
      }
      return { name: r.entry.name, undo: journaled(r.entry)[0] };
    });
    report(result, (d) => `„${d.name}“ kopiert.`, 'kopiert', 'kopieren', files.length < targets.length ? ' Ordner lassen sich nicht kopieren.' : '');
  }

  async function trashEntries(targets) {
    const result = await batch(targets, async (e) => {
      const r = await change(e.id, 'trash', e.etag, {});
      return { name: e.name, undo: r.entry && Number.isInteger(r.entry.nr) ? { kind: 'trash', nr: r.entry.nr } : null };
    });
    report(result, (d) => `„${d.name}“ liegt im Papierkorb.`, 'in den Papierkorb gelegt', 'in den Papierkorb legen');
    if (!result.out) endSelecting();
  }

  async function makeFolder(event) {
    event.preventDefault();
    const name = folderName.trim();
    if (!name) { folderProblem = 'Der Name darf nicht leer sein.'; folderInput?.focus(); return; }
    folderBusy = true;
    folderProblem = '';
    working += 1;
    try {
      const r = await api('/api/files/folders', { method: 'POST', body: { parent: folderParent, name } });
      folderDialog.close();
      announce(`Ordner „${r.entry.name}“ angelegt.`, journaled(r.entry));
    } catch (e) {
      if (e instanceof ApiError && e.status === 401) { signedOut(); return; }
      const s = suggestion(e);
      folderProblem = s ? `${problem(e)} Vorschlag: ${s}` : problem(e);
      folderBusy = false;
      await tick(); // the field is still disabled until the page is updated, and a disabled field takes no focus
      folderInput?.focus();
    } finally {
      folderBusy = false;
      await settle();
    }
  }

  function openFolderDialog() {
    folderName = '';
    folderProblem = '';
    folderParent = shownFolder;
    folderDialog.showModal();
    folderInput?.focus();
  }

  // --- move, copy, restore: the folder picker ---

  async function pickedTarget(parent) {
    const p = picker;
    picker = null;
    if (!p) return;
    if (p.mode === 'restore') { await restoreItem(p.item, { parent }); return; }
    detailId = '';
    keepFocus();
    if (p.mode === 'move') await moveEntries(p.targets, parent);
    else await copyEntries(p.targets, parent);
    if (!p.fromDetail) endSelecting();
  }

  // --- trash ---

  async function restoreItem(item, body) {
    working += 1;
    try {
      try {
        const r = await restoreFromTrash(item.nr, body);
        announce(`„${r.entry.name}“ ist wiederhergestellt.`);
      } catch (e) {
        const s = suggestion(e);
        if (!s || body) throw e;
        const r = await restoreFromTrash(item.nr, { name: s }); // the old name is taken: the free name of the server
        announce(`„${r.entry.name}“ ist wiederhergestellt, weil der alte Name schon vergeben war.`);
      }
    } catch (e) {
      if (e instanceof ApiError && e.status === 401) { signedOut(); return; }
      if (e instanceof ApiError && e.status === 409 && e.body.error === 'origin folder missing') {
        picker = { mode: 'restore', item, hint: 'Den alten Ordner gibt es nicht mehr. Wähle, wohin die Datei soll.' };
      } else {
        fail(problem(e));
      }
    } finally {
      await settle();
    }
  }

  async function askPurge(target) {
    purgeAsk = target;
    await tick();
    purgeDialog?.showModal();
  }

  async function doPurge(target, files) {
    working += 1;
    const options = files === undefined ? { method: 'DELETE' } : { method: 'DELETE', body: { files } };
    try {
      if (target.kind === 'all') {
        const r = await api('/api/files/trash', options);
        announce(`Papierkorb geleert: ${r.removed} ${plural(r.removed, 'Eintrag', 'Einträge')} endgültig gelöscht.${r.failed ? ` ${r.failed} ließen sich nicht löschen.` : ''}`);
      } else {
        await api(`/api/files/trash/${enc(target.item.nr)}`, options);
        announce(`„${target.item.name}“ ist endgültig gelöscht.`);
      }
    } catch (e) {
      if (e instanceof ApiError && e.status === 401) { signedOut(); return; }
      if (e instanceof ApiError && e.status === 403 && e.body.error === 'confirm required') { asking = target; return; }
      if (e instanceof ApiError && e.status === 409 && e.body.error === 'too many files' && Number(e.body.files) > 0) {
        manyAsk = { target, count: Number(e.body.files) }; // the server names the current number; nothing was touched
        await tick();
        manyDialog?.showModal();
        return;
      }
      fail(problem(e));
    } finally {
      await settle();
    }
  }

  function manyConfirmed() {
    const ask = manyAsk;
    manyAsk = null;
    manyDialog?.close();
    if (ask) doPurge(ask.target, ask.count);
  }

  function purgeConfirmed() {
    const target = purgeAsk;
    purgeAsk = null;
    purgeDialog?.close();
    if (target) doPurge(target);
  }
  function codeConfirmed() {
    const target = asking;
    asking = null;
    doPurge(target);
  }
  function codeCancelled() {
    asking = null;
    fail('Nicht bestätigt, es wurde nichts gelöscht.');
  }

  // --- selection ---

  const isPicked = (e) => picked.includes(e.id);
  function toggle(e) {
    picked = isPicked(e) ? picked.filter((id) => id !== e.id) : [...picked, e.id];
  }
  function longPress(e) {
    selecting = true;
    if (!isPicked(e)) picked = [...picked, e.id];
    navigator.vibrate?.(15);
  }
  function endSelecting() { selecting = false; picked = []; keepFocus(); }

  // --- opening ---

  function enterFolder(e) {
    query = ''; appliedQuery = ''; labelFilter = '';
    detailId = '';
    location.hash = `#/dateien/${e.id}`;
  }
  function openEntry(e) {
    if (e.kind === 'dir') enterFolder(e);
    else if (isImage(e.name)) viewerId = e.id;
    else detailId = e.id;
  }

  // --- upload ---

  function addFiles(list) {
    const files = [...(list || [])];
    if (!files.length || !root) return;
    for (const file of files) {
      const tooBig = file.size > MAX_UPLOAD_BYTES;
      uploads = [...uploads, {
        key: (uploadKey += 1), name: file.name, file, target: shownFolder || root.id, state: tooBig ? 'error' : 'wait', progress: 0, paused: false,
        message: tooBig ? `Die Datei ist zu groß. Erlaubt sind höchstens ${sizeText(MAX_UPLOAD_BYTES)}.` : '', controller: null, savedAs: '',
        user: session.user,
      }];
    }
    pump();
  }

  let pumping = false;
  async function pump() {
    if (pumping) return;
    pumping = true;
    const undos = [];
    let ok = 0;
    let lastName = '';
    try {
      for (;;) {
        const item = uploads.find((u) => u.state === 'wait');
        if (!item) break;
        const r = await send(item);
        if (r) { ok += 1; lastName = r.name; if (r.undo) undos.push(r.undo); }
        if (r === null && item.state === 'error' && item.message === '') item.message = 'Das hat nicht geklappt.';
      }
    } finally {
      pumping = false;
      if (ok) announce(ok === 1 ? `„${lastName}“ ist hochgeladen.` : `${ok} Dateien sind hochgeladen.`, undos);
      if (working === 0) await reloadAll(); // otherwise the change still running reloads when it is done
    }
  }

  async function send(item) {
    item.state = 'run';
    item.controller = new AbortController();
    let file = item.file;
    for (;;) {
      if (item.user !== session.user) { // the queue outlives this view: a file never goes out under somebody else's account
        item.state = 'error';
        item.message = 'Nicht hochgeladen, weil deine Anmeldung hier inzwischen beendet ist.';
        return null;
      }
      try {
        const r = await upload(item.target, file, { signal: item.controller.signal, onprogress: (p) => { item.progress = p; } });
        item.state = 'done';
        item.progress = 1;
        return { name: r.entry.name, undo: journaled(r.entry)[0] };
      } catch (e) {
        if (e instanceof DOMException && e.name === 'AbortError') { item.state = 'cancelled'; item.message = 'Abgebrochen.'; return null; }
        if (e instanceof ApiError && e.status === 401) { // the session is over: none of the waiting files may go out any more
          for (const u of uploads) if (u.state === 'wait' || u.state === 'run') { u.state = 'error'; u.message = problem(e); }
          signedOut();
          return null;
        }
        const wait = pauseSeconds(e);
        if (wait) { // the server takes a limited number per minute: go on after the wait it names
          item.paused = true;
          item.progress = 0;
          try { await pause(wait, item.controller.signal); } catch { item.state = 'cancelled'; item.message = 'Abgebrochen.'; return null; } finally { item.paused = false; }
          continue;
        }
        const s = suggestion(e);
        if (s && !item.savedAs) { // never overwrite: the file goes in under the free name the server proposes
          file = new File([item.file], s, { type: item.file.type });
          item.savedAs = s;
          item.progress = 0;
          continue;
        }
        item.state = 'error';
        item.message = problem(e);
        return null;
      }
    }
  }

  function cancelUpload(item) {
    if (item.state === 'run') item.controller?.abort();
    else if (item.state === 'wait') { item.state = 'cancelled'; item.message = 'Abgebrochen.'; }
  }
  const clearUploads = () => { uploads = uploads.filter((u) => u.state === 'wait' || u.state === 'run'); };

  function dragOver(event) {
    if (tab !== 'files' || !event.dataTransfer?.types?.includes('Files')) return;
    event.preventDefault();
    dragging = true;
  }
  function dropped(event) {
    if (!dragging) return;
    event.preventDefault();
    dragging = false;
    addFiles(event.dataTransfer?.files);
  }
  const picks = (event) => { addFiles(event.currentTarget.files); event.currentTarget.value = ''; };

  const retry = () => { load = 'loading'; loadList(); keepFocus(); };
</script>

<div class="panel enter files" style:padding-bottom={`${Math.max(72, dockHeight + 24)}px`}>
  <h1 bind:this={heading} tabindex="-1">Dateien</h1>

  {#if load === 'loading'}
    <p class="empty" role="status">Die Dateien werden geladen.</p>
  {:else if load === 'off'}
    <p class="lead">Die Dateiverwaltung ist noch nicht eingeschaltet.</p>
    <p class="hint-line"><a class="btn" href="#/einstellungen">Zu den Einstellungen</a></p>
  {:else if load === 'noroot'}
    <p class="lead">Es ist noch kein Ordner für Dateien festgelegt.</p>
    <p class="small hint-line">Lege in den Einstellungen den Ordner fest, den der Assistent verwalten darf.</p>
    <p class="hint-line"><a class="btn" href="#/einstellungen">Zu den Einstellungen</a></p>
  {:else if load === 'forbidden'}
    <p class="lead">Dein Konto verwaltet keine Dateien.</p>
  {:else if load === 'error'}
    <p class="error" role="alert">
      Die Dateien konnten nicht geladen werden.
      <button class="linkish" type="button" onclick={retry}>Noch einmal versuchen</button>
    </p>
  {:else}
    {#if stale}
      <p class="error" role="alert">Die Ansicht konnte nicht aktualisiert werden und ist vielleicht nicht mehr aktuell.
        <button class="linkish" type="button" onclick={() => loadList()}>Noch einmal laden</button></p>
    {/if}

    <div class="tabs" role="group" aria-label="Bereich">
      <button type="button" aria-pressed={tab === 'files'} onclick={() => (tab = 'files')}>Dateien</button>
      <button type="button" aria-pressed={tab === 'trash'} onclick={() => (tab = 'trash')}>
        Papierkorb{#if trash.total} <span class="count num">{trash.total}</span>{/if}
      </button>
    </div>

    {#if tab === 'files'}
      <nav class="crumbs" aria-label="Pfad">
        <ol>
          {#if searching}
            <li><button type="button" class="linkish end-search" onclick={() => { query = ''; appliedQuery = ''; labelFilter = ''; }}>← Suche beenden</button></li>
            <li aria-current="page">Suchergebnisse</li>
          {:else}
            <li>{#if trail.length}<a href="#/dateien">{rootName}</a>{:else}<span aria-current="page">{rootName}</span>{/if}</li>
            {#each trail as c, i (c.id)}
              <li>{#if i < trail.length - 1}<a href={`#/dateien/${c.id}`}>{c.name}</a>{:else}<span aria-current="page">{c.name}</span>{/if}</li>
            {/each}
          {/if}
        </ol>
      </nav>

      <div class="tools">
        <div class="find">
          <label for="f-search" class="sr">Dateien suchen</label>
          <input id="f-search" class="field" type="search" bind:value={query} placeholder="Nach Namen suchen" autocomplete="off" spellcheck="false" maxlength="100" />
        </div>
        {#if labelPool.length}
          <div class="lab">
            <label for="f-label" class="sr">Nach Etikett filtern</label>
            <select id="f-label" class="field" bind:value={labelFilter}>
              <option value="">Alle Etiketten</option>
              {#each labelPool as l (l)}<option value={l}>{l}</option>{/each}
            </select>
          </div>
        {/if}
        <div class="seg" role="group" aria-label="Darstellung">
          <button type="button" aria-pressed={view === 'list'} onclick={() => (view = 'list')}>Liste</button>
          <button type="button" aria-pressed={view === 'grid'} onclick={() => (view = 'grid')}>Kacheln</button>
        </div>
      </div>
      <div class="row acts">
        <button type="button" class="btn sm primary" onclick={() => pickInput.click()}>Hochladen</button>
        <button type="button" class="btn sm" onclick={() => photoInput.click()}>Foto</button>
        <button type="button" class="btn sm" onclick={openFolderDialog} disabled={searching}>Neuer Ordner</button>
        <button type="button" class="btn sm" aria-pressed={selecting} onclick={() => (selecting ? endSelecting() : (selecting = true))}>{selecting ? 'Auswahl beenden' : 'Auswählen'}</button>
        <input bind:this={pickInput} class="hidden" type="file" multiple onchange={picks} tabindex="-1" aria-hidden="true" />
        <input bind:this={photoInput} class="hidden" type="file" accept="image/*" multiple onchange={picks} tabindex="-1" aria-hidden="true" />
      </div>

      <p class="count-line small" role="status">
        {#if viewError}Nicht geladen{:else if searching}{total} Treffer{:else}{total} {plural(total, 'Eintrag', 'Einträge')}{/if}{#if live === 'off'} · Aktualisierung ausgefallen{/if}
      </p>

      <!-- svelte-ignore a11y_no_noninteractive_element_interactions -->
      <div
        class="zone"
        class:over={dragging}
        role="region"
        aria-label="Dateiliste, Dateien hierher ziehen zum Hochladen"
        ondragover={dragOver}
        ondragleave={() => (dragging = false)}
        ondrop={dropped}
      >
        {#if entries.length}
          <ul class={view === 'grid' ? 'grid' : 'list'} aria-label={searching ? 'Suchergebnisse' : 'Inhalt des Ordners'}>
            {#each entries as e (e.id)}
              <FileCard
                entry={e}
                {view}
                {selecting}
                selected={isPicked(e)}
                thumb={thumbIds.includes(e.id)}
                onopen={openEntry}
                ondetails={(x) => (detailId = x.id)}
                ontoggle={toggle}
                onlongpress={longPress}
              />
            {/each}
          </ul>
          {#if nextOffset !== null}
            <p class="more"><button type="button" class="btn sm" onclick={loadMore} disabled={more}>{more ? 'Wird geladen' : 'Mehr laden'}</button></p>
          {/if}
        {:else if viewError}
          <p class="error" role="alert">
            {viewError}
            <button class="linkish" type="button" onclick={() => loadList()}>Noch einmal versuchen</button>
          </p>
        {:else}
          <p class="empty">{searching ? 'Dazu gibt es keine Treffer.' : 'Dieser Ordner ist leer. Zieh Dateien hierher oder wähle „Hochladen“.'}</p>
        {/if}
        {#if dragging}<p class="drop-hint" aria-hidden="true">Zum Hochladen loslassen</p>{/if}
      </div>

      {#if uploads.length}
        <section class="queue" aria-labelledby="f-up">
          <div class="q-head">
            <h2 id="f-up">Uploads</h2>
            <button type="button" class="linkish" onclick={clearUploads} disabled={busyUploads && uploads.every((u) => u.state === 'wait' || u.state === 'run')}>Fertige entfernen</button>
          </div>
          <ul>
            {#each uploads as u (u.key)}
              <li class={`u ${u.state}`}>
                <div class="u-text">
                  <span class="u-name">{u.savedAs || u.name}</span>
                  <span class="small">
                    {#if u.state === 'wait'}Wartet{:else if u.paused}Wartet kurz, weil der Server nur eine begrenzte Zahl von Dateien pro Minute annimmt. Der Upload geht von selbst weiter.{:else if u.state === 'run'}{Math.round(u.progress * 100)} %{:else if u.state === 'done'}Fertig{#if u.savedAs}, unter neuem Namen, weil der Name vergeben war{/if}{:else}{u.message}{/if}
                  </span>
                  {#if u.state === 'run' || u.state === 'wait'}<progress max="1" value={u.progress} aria-label="Fortschritt des Uploads"></progress>{/if}
                </div>
                {#if u.state === 'run' || u.state === 'wait'}
                  <button type="button" class="btn sm" onclick={() => cancelUpload(u)} aria-label={`Upload von ${u.name} abbrechen`}>Abbrechen</button>
                {/if}
              </li>
            {/each}
          </ul>
        </section>
      {/if}
    {:else}
      <section class="trash" aria-labelledby="f-trash">
        <div class="q-head">
          <h2 id="f-trash">Papierkorb</h2>
          {#if trash.total}<button type="button" class="btn sm warn" onclick={() => askPurge({ kind: 'all' })}>Papierkorb leeren</button>{/if}
        </div>
        <p class="small">Gelöschtes bleibt {trash.keep_days} Tage im Papierkorb und kann bis dahin zurückgeholt werden.</p>
        {#if trashLoad === 'error'}
          <p class="error" role="alert">Der Papierkorb konnte nicht geladen werden. <button class="linkish" type="button" onclick={() => loadTrash()}>Noch einmal versuchen</button></p>
        {:else if trash.entries.length}
          <ul class="t-list" aria-label="Inhalt des Papierkorbs">
            {#each trash.entries as t (t.nr)}
              <li class="t-row">
                <div class="t-text">
                  <span class="t-name">{t.name}</span>
                  <span class="small num">{t.kind === 'dir' ? `Ordner mit ${t.files} ${plural(t.files, 'Datei', 'Dateien')}` : sizeText(t.size)} · gelöscht {dateText(t.deleted)} · {daysLeftText(t.days_left)}</span>
                </div>
                <div class="t-acts">
                  <button type="button" class="btn sm" onclick={() => restoreItem(t)} aria-label={`${t.name} wiederherstellen`}>Wiederherstellen</button>
                  <button type="button" class="btn sm warn" onclick={() => askPurge({ kind: 'one', item: t })} aria-label={`${t.name} endgültig löschen`}>Endgültig löschen</button>
                </div>
              </li>
            {/each}
          </ul>
        {:else}
          <p class="empty">Der Papierkorb ist leer.</p>
        {/if}
      </section>
    {/if}
  {/if}
</div>

<div class="dock" bind:offsetHeight={dockHeight}>
  <UndoNotice notice={detail ? null : notice} onundo={doUndo} ondismiss={() => (notice = null)} busy={noticeBusy} />
  {#if selecting && tab === 'files' && load === 'ready'}
    <div class="bar" role="toolbar" aria-label="Auswahl bearbeiten">
      <span class="count num" role="status">{picked.length} ausgewählt</span>
      <button type="button" class="btn sm" onclick={() => (picked = entries.map((e) => e.id))}>Alle</button>
      <button type="button" class="btn sm" disabled={!picked.length} onclick={() => (picker = { mode: 'move', targets: pickedEntries, exclude: pickedEntries.filter((e) => e.kind === 'dir').map((e) => e.id) })}>Verschieben</button>
      <button type="button" class="btn sm" disabled={!picked.length} onclick={() => (picker = { mode: 'copy', targets: pickedEntries })}>Kopieren</button>
      <button type="button" class="btn sm warn" disabled={!picked.length} onclick={() => trashEntries(pickedEntries)}>Papierkorb</button>
      <button type="button" class="btn sm" onclick={endSelecting}>Fertig</button>
    </div>
  {/if}
</div>

{#if detail}
  <FileDetail
    entry={detail}
    knownLabels={labelPool}
    {notice}
    {noticeBusy}
    onundo={doUndo}
    ondismiss={() => (notice = null)}
    onclose={() => (detailId = '')}
    onrename={(name) => renameEntry(detail, name)}
    onlabels={(labels) => setLabels(detail, labels)}
    onenter={() => enterFolder(detail)}
    onview={() => (viewerId = detail.id)}
    onmove={() => (picker = { mode: 'move', targets: [detail], fromDetail: true, exclude: detail.kind === 'dir' ? [detail.id] : [] })}
    oncopy={() => (picker = { mode: 'copy', targets: [detail], fromDetail: true })}
    ontrash={async () => { const target = detail; detailId = ''; keepFocus(); await trashEntries([target]); }}
  />
{/if}

{#if viewerId && viewerIndex >= 0}
  <FileViewer {images} index={viewerIndex} onindex={(i) => (viewerId = images[i].id)} onclose={() => (viewerId = '')} />
{/if}

{#if picker}
  <FolderPicker
    title={picker.mode === 'move' ? 'Verschieben nach' : picker.mode === 'copy' ? 'Kopieren nach' : 'Wiederherstellen nach'}
    confirmText={picker.mode === 'move' ? 'Hierher verschieben' : picker.mode === 'copy' ? 'Hierher kopieren' : 'Hierher zurücklegen'}
    rootLabel={rootName}
    exclude={picker.exclude || []}
    hint={picker.hint || ''}
    onpick={pickedTarget}
    oncancel={() => (picker = null)}
  />
{/if}

<dialog bind:this={folderDialog} class="small-dialog" aria-labelledby="f-new-title">
  <form onsubmit={makeFolder}>
    <h2 id="f-new-title">Neuer Ordner</h2>
    <label for="f-new">Name</label>
    <input id="f-new" class="field" bind:this={folderInput} bind:value={folderName} maxlength="255" autocomplete="off" spellcheck="false" disabled={folderBusy} aria-describedby="f-new-err" />
    <p id="f-new-err" class="err" role="alert">{folderProblem}</p>
    <div class="row">
      <button type="button" class="btn" onclick={() => folderDialog.close()} disabled={folderBusy}>Abbrechen</button>
      <button type="submit" class="btn primary" disabled={folderBusy}>Anlegen</button>
    </div>
  </form>
</dialog>

<dialog bind:this={purgeDialog} class="small-dialog" aria-labelledby="f-purge-title" onclose={() => (purgeAsk = null)}>
  <h2 id="f-purge-title">{purgeAsk?.kind === 'all' ? 'Papierkorb leeren?' : 'Endgültig löschen?'}</h2>
  <p class="small purge-text">
    {#if purgeAsk?.kind === 'all'}Alles im Papierkorb wird endgültig gelöscht.{:else if purgeAsk}„{purgeAsk.item.name}“ wird endgültig gelöscht.{/if}
    Das lässt sich nicht rückgängig machen.
  </p>
  <div class="row">
    <button type="button" class="btn" onclick={() => purgeDialog.close()}>Abbrechen</button>
    <button type="button" class="btn warn-fill" onclick={purgeConfirmed}>Endgültig löschen</button>
  </div>
</dialog>

<dialog bind:this={manyDialog} class="small-dialog" aria-labelledby="f-many-title" onclose={() => (manyAsk = null)}>
  <h2 id="f-many-title">{manyAsk ? `${manyAsk.count} ${plural(manyAsk.count, 'Datei', 'Dateien')} endgültig löschen?` : 'Endgültig löschen?'}</h2>
  <p class="small purge-text">
    {#if manyAsk?.target.kind === 'all'}Im Papierkorb liegen insgesamt {manyAsk.count} Dateien.{:else if manyAsk}„{manyAsk.target.item.name}“ enthält {manyAsk.count} Dateien.{/if}
    Das sind mehr als {FILE_LIMIT} auf einmal. Alle werden gelöscht, das lässt sich nicht rückgängig machen. Stimmt die Zahl nicht mehr, passiert nichts.
  </p>
  <div class="row">
    <button type="button" class="btn" onclick={() => manyDialog.close()}>Abbrechen</button>
    <button type="button" class="btn warn-fill" onclick={manyConfirmed}>{manyAsk?.count} {plural(manyAsk?.count, 'Datei', 'Dateien')} löschen</button>
  </div>
</dialog>

{#if asking}
  <ConfirmDialog
    onconfirmed={codeConfirmed}
    oncancel={codeCancelled}
    reason="Endgültig löschen braucht einen frischen Sende-Code."
  />
{/if}

<style>
  .hint-line { margin-top: 16px; }
  .tabs { display: inline-flex; gap: 2px; padding: 3px; margin-top: 20px; border: 1px solid var(--border); border-radius: 999px; background: var(--surface); }
  .tabs button { min-height: 44px; padding: 0 18px; border: 0; border-radius: 999px; background: none; color: var(--muted); font-weight: 500; font-size: 15px; }
  .tabs button:hover { color: var(--text); }
  .tabs button[aria-pressed="true"] { background: var(--sunken); color: var(--text); box-shadow: inset 0 0 0 1px var(--border-strong); }
  .count { font-size: 12px; font-weight: 600; padding: 1px 7px; border-radius: 999px; background: var(--sunken); border: 1px solid var(--border-strong); color: var(--text-2); }
  .crumbs { margin-top: 18px; }
  .crumbs ol { display: flex; flex-wrap: wrap; align-items: center; gap: 2px 0; margin: 0; padding: 0; list-style: none; }
  .crumbs li { display: inline-flex; align-items: center; min-height: 44px; overflow-wrap: anywhere; }
  .crumbs li + li::before { content: "/"; margin: 0 8px; color: var(--muted); }
  .crumbs a { color: var(--text-2); text-underline-offset: 3px; display: inline-flex; align-items: center; min-height: 44px; }
  .crumbs [aria-current="page"] { font-weight: 600; }
  .end-search { margin: 0; padding: 0; }
  .tools { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; margin-top: 4px; }
  .find { flex: 1 1 220px; min-width: 0; }
  .lab { flex: 0 1 200px; min-width: 0; }
  .seg { display: inline-flex; gap: 2px; padding: 3px; border: 1px solid var(--border); border-radius: var(--r-control); background: var(--surface); }
  .seg button { min-height: 44px; min-width: 44px; padding: 0 12px; border: 0; border-radius: 8px; background: none; color: var(--muted); font-size: 14px; font-weight: 500; }
  .seg button[aria-pressed="true"] { background: var(--sunken); color: var(--text); box-shadow: inset 0 0 0 1px var(--border-strong); }
  .acts { margin-top: 12px; }
  .acts .btn[aria-pressed="true"] { background: var(--sunken); border-color: var(--ink); }
  .hidden { display: none; }
  .count-line { margin-top: 14px; min-height: 20px; }
  .zone { position: relative; margin-top: 6px; border: 1px solid var(--border); border-radius: var(--r-surface); background: var(--surface); padding: 6px 8px; min-height: 120px; }
  .zone.over { border-style: dashed; border-color: var(--ink); background: var(--sunken); }
  .drop-hint { position: absolute; inset: 0; display: grid; place-items: center; font-weight: 600; background: color-mix(in srgb, var(--sunken) 82%, transparent); border-radius: inherit; pointer-events: none; }
  .zone .empty { padding: 28px 12px; text-align: center; }
  .list { margin: 0; padding: 0; list-style: none; }
  .grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(168px, 1fr)); gap: 12px; margin: 0; padding: 6px 0; list-style: none; }
  .more { margin: 8px 0 4px; text-align: center; }
  .queue, .trash { margin-top: 24px; max-width: 860px; }
  .queue h2, .trash h2 { font-size: 18px; }
  .q-head { display: flex; align-items: center; justify-content: space-between; gap: 12px; flex-wrap: wrap; min-height: 44px; }
  .q-head .linkish { margin: 0; min-height: 44px; padding: 0 8px; }
  .queue ul, .t-list { margin: 8px 0 0; padding: 0; list-style: none; border: 1px solid var(--border); border-radius: var(--r-control); background: var(--surface); }
  .u, .t-row { display: flex; align-items: center; gap: 12px; padding: 10px 12px; border-top: 1px solid var(--border); }
  .u:first-child, .t-row:first-child { border-top: 0; }
  .u-text, .t-text { flex: 1; min-width: 0; display: flex; flex-direction: column; gap: 2px; }
  .u-name, .t-name { font-weight: 500; overflow-wrap: anywhere; }
  .u.error .small { color: var(--error); }
  progress { width: 100%; height: 6px; accent-color: var(--ink); margin-top: 4px; }
  .t-acts { display: flex; flex-wrap: wrap; gap: 8px; flex: none; }
  .warn { border-color: var(--error); color: var(--error); }
  .warn:hover { background: var(--signal-soft); }
  .warn-fill { background: var(--error); border-color: var(--error); color: #fff; }
  .warn-fill:hover { filter: brightness(.92); }
  .purge-text { margin-top: 6px; overflow-wrap: anywhere; }
  .small-dialog form { margin: 0; }
  .small-dialog { width: min(420px, calc(100vw - 32px)); }
  .small-dialog h2 { font-size: 20px; }

  .dock { position: fixed; left: 0; right: 0; bottom: 0; z-index: 5; display: flex; flex-direction: column; gap: 8px; padding: 0 16px 12px; pointer-events: none; align-items: center; }
  .dock > :global(*) { pointer-events: auto; width: min(720px, 100%); }
  .bar { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; padding: 8px 10px; background: var(--surface); border: 1px solid var(--border-strong); border-radius: var(--r-surface); box-shadow: 0 6px 24px rgba(0, 0, 0, .14); }
  .bar .count { margin-right: auto; font-size: 14px; border: 0; background: none; padding: 0 4px; color: var(--text); font-weight: 600; }
  .dock > :global(.notice-wrap) { display: flex; flex-direction: column; gap: 8px; width: min(720px, 100%); }

  @media (max-width: 820px) {
    .tools .seg { display: none; }
    .acts { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); }
    .grid { grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 8px; }
    .t-row, .u { flex-wrap: wrap; }
    .t-acts { width: 100%; }
    .t-acts .btn { flex: 1; }
    .bar .btn { flex: 1 1 auto; }
  }
  @media (min-width: 821px) {
    .list :global(.fc) { border-radius: var(--r-control); }
  }
  @media (prefers-reduced-motion: reduce) { .zone, .zone.over { transition: none; } }
</style>
