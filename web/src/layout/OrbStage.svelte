<script>
  import { addStage } from '../lib/orb.js';

  // A host element for one canvas of the sphere; the canvas is removed again when the component goes.
  let host;
  $effect(() => addStage(host));
</script>

<span class="stage" bind:this={host}></span>
