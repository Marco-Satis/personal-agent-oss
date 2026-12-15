// The screens of the signed-in app (enabled: true shows a screen in the navigation).
import Today from './screens/Today.svelte';
import Approvals from './screens/Approvals.svelte';
import Files from './screens/Files.svelte';
import Settings from './screens/Settings.svelte';
import Connections from './screens/Connections.svelte';
import Roadmap from './screens/Roadmap.svelte';
import System from './screens/System.svelte';

export const ROUTES = [
  { id: 'heute', label: 'Heute', component: Today, enabled: true },
  { id: 'freigaben', label: 'Freigaben', component: Approvals, enabled: true },
  { id: 'dateien', label: 'Dateien', component: Files, enabled: true },
  { id: 'einstellungen', label: 'Einstellungen', component: Settings, enabled: true },
  { id: 'verbindungen', label: 'Verbindungen', component: Connections, enabled: true },
  { id: 'roadmap', label: 'Roadmap', component: Roadmap, enabled: true },
  { id: 'system', label: 'System', component: System, enabled: true },
];
