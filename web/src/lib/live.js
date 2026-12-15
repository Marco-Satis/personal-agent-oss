// Server-sent events of the app: the server sends ids and fixed words only (never text), so a screen reacts by
// loading again. Returns a function that closes the stream. `state` is 'connecting' | 'on' | 'off'.
export function listen(kinds, onEvent, onState) {
  const source = new EventSource('/api/events');
  source.onopen = () => onState?.('on');
  source.onerror = () => onState?.(source.readyState === EventSource.CLOSED ? 'off' : 'connecting');
  for (const kind of kinds) source.addEventListener(kind, () => onEvent(kind));
  return () => source.close();
}
