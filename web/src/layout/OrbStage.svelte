<script>
  import { addStage } from '../lib/orb.js';

  // A host element for one canvas of the sphere; the canvas is removed again when the component goes.
  // `still`: one resting picture, for places without a button to stop the movement.
  let { still = false } = $props();
  let host;
  $effect(() => addStage(host, { still }));
</script>

<span class="stage" bind:this={host}></span>
