import { mount } from 'svelte';
import './app.css';
import App from './App.svelte';

const target = document.getElementById('app');
target.replaceChildren(); // the static shell of index.html gives way to the app
mount(App, { target });
