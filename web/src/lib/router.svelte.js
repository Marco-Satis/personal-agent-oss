// Hash routes (#/heute): the listener serves /app/* as plain files, so no server rule is needed for a new screen.
// A screen is one row of routes.js; stage B adds its rows there.
import { ROUTES } from '../routes.js';

export const router = $state({ id: ROUTES[0].id });

function fromHash() {
  const id = location.hash.replace(/^#\/?/, '').split(/[?&]/)[0];
  const found = ROUTES.find((r) => r.id === id && r.enabled);
  router.id = (found || ROUTES[0]).id;
}

export function startRouter() {
  fromHash();
  addEventListener('hashchange', fromHash);
}
