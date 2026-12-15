<script>
  // Offene Punkte (Verwalter V0): read only. The server sends them already sorted (overdue, deadline, age).
  // Point text and condition are user, model or mail text: rendered as plain text, never as markup.
  let { points = [] } = $props();

  const FOLD_FROM = 5; // from this many points on only the first three show, the rest sits behind "+N weitere"
  const SHOWN = 3;
  let open = $state(false);

  const folded = $derived(points.length >= FOLD_FROM && !open);
  const visible = $derived(folded ? points.slice(0, SHOWN) : points);
  const hidden = $derived(points.length - SHOWN);

  // "2026-12-20" -> "20.12." (with the year when it is not this year)
  function dateText(iso) {
    const m = /^(\d{4})-(\d{2})-(\d{2})$/.exec(iso || '');
    if (!m) return iso || '';
    return `${m[3]}.${m[2]}.` + (Number(m[1]) === new Date().getFullYear() ? '' : m[1]);
  }
  const conditionText = (c) => (/^wenn\b/i.test(c) ? c : `wenn ${c}`);
</script>

<section class="points" aria-labelledby="points-h">
  <div class="sec-head">
    <h2 id="points-h">Offene Punkte</h2>
    <span class="count num">{points.length ? `${points.length} offen` : 'nichts offen'}</span>
  </div>
  {#if points.length}
    <ul id="points-list">
      {#each visible as p (p.id)}
        <li class="point">
          <span class="t">{p.text}</span>
          <span class="pmeta num">
            {#if p.due}
              <span class="nw" class:late={p.overdue}>bis {dateText(p.due)}</span>{#if p.overdue}<span class="nw late">{' · '}<strong>überfällig</strong></span>{/if}
            {:else if p.condition}
              <span>{conditionText(p.condition)}</span>
            {:else}
              <span>Frist offen</span>
            {/if}
            <span class="nw">{' · '}{p.minutes} min</span>
          </span>
        </li>
      {/each}
    </ul>
    {#if points.length >= FOLD_FROM}
      <button class="linkish" type="button" aria-expanded={open} aria-controls="points-list" onclick={() => { open = !open; }}>
        {open ? 'Weniger anzeigen' : `+${hidden} weitere`}
      </button>
    {/if}
  {:else}
    <p class="empty">Keine offenen Punkte. Was später dran ist, nennst du dem Assistenten.</p>
  {/if}
</section>
