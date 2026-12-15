// The screens of the signed-in app. Stage A: Heute. Stage B adds Freigaben, Einstellungen and System by
// adding a component under screens/ and one row here (enabled: true shows it in the navigation).
import Today from './screens/Today.svelte';

export const ROUTES = [
  { id: 'heute', label: 'Heute', component: Today, enabled: true },
];
