// Hash routes (#/heute, #/freigaben/<id>): the listener serves /app/* as plain files, so no server rule is needed
// for a new screen. A screen is one row of routes.js; the optional second segment is its detail (`router.param`).
// The route table is handed in by App.svelte (startRouter), so screens can import `router` without a cycle.
export const router = $state({ id: '', param: '' });

let table = [];

function fromHash() {
  const [id, param = ''] = location.hash.replace(/^#\/?/, '').split(/[?&]/)[0].split('/');
  const found = table.find((r) => r.id === id && r.enabled);
  router.id = (found || table[0]).id;
  router.param = found && /^[A-Za-z0-9_-]{1,64}$/.test(param) ? param : '';
}

export function startRouter(routes) {
  table = routes;
  fromHash();
  addEventListener('hashchange', fromHash);
}
