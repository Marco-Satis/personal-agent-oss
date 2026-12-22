// The fields of the settings screen against the values of the server. Pure functions, so they can be tested alone.
const valuesOf = (data) => {
  const values = {};
  for (const g of data?.groups ?? []) for (const k of g.keys) values[k.key] = k.value ?? '';
  return values;
};

// The drafts after the server was asked again: what the person has typed but not saved stays, everything else takes
// the new value. `saved` names the keys that were just saved; for those the server's value counts.
export function mergeDrafts(before, drafts, next, saved = []) {
  const old = valuesOf(before);
  const merged = valuesOf(next);
  for (const key of Object.keys(merged)) {
    if (saved.includes(key) || !(key in old) || !(key in drafts)) continue;
    if (drafts[key] !== old[key]) merged[key] = drafts[key];
  }
  return merged;
}

// When only the reload after a save failed: the known data with the values that were saved and the new revision.
export function withSaved(data, changes, revision) {
  return {
    ...data,
    revision: revision ?? data.revision,
    groups: data.groups.map((g) => ({
      ...g,
      keys: g.keys.map((k) => (k.key in changes ? { ...k, value: changes[k.key] ?? '' } : k)),
    })),
  };
}

// The message after a save. The server names the keys that take effect at once in `applies_now`; without that field
// the screen must not promise that nothing happens before the next start.
export function savedText(result, keys) {
  if (!Array.isArray(result?.applies_now)) {
    return 'Gespeichert. Manche Änderungen gelten sofort, andere ab dem nächsten Start des Assistenten.';
  }
  const now = keys.filter((k) => result.applies_now.includes(k)).length;
  if (now === keys.length) return 'Gespeichert. Es gilt sofort.';
  if (now === 0) return 'Gespeichert. Es gilt ab dem nächsten Start des Assistenten.';
  return 'Gespeichert. Ein Teil gilt sofort, der Rest ab dem nächsten Start des Assistenten.';
}
