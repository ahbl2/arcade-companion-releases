'use strict';

const byId = id => document.getElementById(id);
const field = key => byId('provider-' + key);
const status = byId('admin-status');
const login = byId('admin-login');
const panel = byId('admin-panel');
const form = field('form');
const listing = field('list');
const capability = field('capability');
const adapter = field('adapter');
const url = field('url');
const sourceType = {'/settings/manual-sources': 'manual', '/settings/cheat-sources': 'cheat'}[window.location.pathname];
const sourceTitles = {manual: 'Guide Sources', cheat: 'Cheat Sources'};
if (sourceType) {
  document.querySelector('h1').textContent = sourceTitles[sourceType];
  document.title = sourceTitles[sourceType] + ' · Arcade Companion';
  byId('maintenance-panel').hidden = true;
  byId('source-capability').textContent = (sourceType === 'manual'
    ? 'Recalbox owns native manual scraping. Companion has no installed supplemental manual scraper.'
    : 'Recalbox and RetroArch own native cheats. Companion has no installed supplemental cheat scraper.')
    + ' Enabled sources are saved preferences for future supported discovery.';
}
let csrf = '';
let registry;
let editing;
let formOpener;
let busy = false;

async function api(path, payload) {
  const options = {cache: 'no-store'};
  if (payload !== undefined) {
    options.method = 'POST';
    options.headers = {'Content-Type': 'application/json', 'X-Arcade-CSRF': csrf};
    options.body = JSON.stringify(payload);
  }
  const result = await fetch('/api/admin/' + path, options);
  const body = await result.json();
  if (result.status === 401) showLogin();
  if (!result.ok) throw new Error(body.error);
  return body;
}

function showLogin() {
  csrf = '';
  registry = undefined;
  editing = undefined;
  form.hidden = true;
  form.reset();
  listing.replaceChildren();
  panel.hidden = true;
  login.hidden = false;
}

async function run(action) {
  if (busy) return;
  busy = true;
  try {
    status.textContent = '';
    await action();
  } catch (error) {
    status.textContent = error.message;
  } finally {
    busy = false;
  }
}

function node(tag, text) {
  const element = document.createElement(tag);
  element.textContent = text;
  return element;
}

function button(label, name, onClick) {
  const element = node('button', label);
  element.className = 'secondary';
  element.setAttribute('aria-label', label + ' ' + name);
  element.addEventListener('click', onClick);
  return element;
}

function options(select, values, selected) {
  select.replaceChildren(...values.map(value => new Option(value, value)));
  if (values.includes(selected)) select.value = selected;
}

function selectDestination(selected) {
  const approved = registry.destinations[adapter.value] || [];
  url.value = selected ?? approved[0] ?? '';
}

function selectAdapter(selected, destination) {
  options(adapter, registry.capabilities[capability.value], selected);
  selectDestination(destination);
}

function edit(record, newCapability = 'manual') {
  editing = record;
  formOpener = document.activeElement;
  field('heading').textContent = record ? 'Edit ' + record.name
    : newCapability === 'cheat' ? 'Add cheat source' : 'Add manual source';
  options(capability, sourceType ? [sourceType] : Object.keys(registry.capabilities),
    record?.capability ?? newCapability);
  capability.disabled = Boolean(sourceType);
  selectAdapter(record?.adapter, record?.url);
  field('name').value = record?.name ?? '';
  field('priority').value = record?.priority ?? 10;
  field('priority').readOnly = record?.id === 'screenscraper';
  if (field('priority').readOnly) field('priority').title = 'Pinned native-first; priority cannot be changed.';
  else field('priority').removeAttribute('title');
  field('systems').value = record?.systems.join(', ') ?? '';
  field('language').value = record?.language ?? '';
  field('rate').value = record?.rate_limit ?? '';
  options(field('access-status'), registry.accessStatuses, record?.access_status ?? 'unreviewed');
  field('access-evidence').value = record?.access_evidence ?? '';
  field('notes').value = record?.access_notes ?? '';
  field('enabled').checked = record?.enabled ?? false;
  field('enabled').disabled = record?.id === 'screenscraper';
  form.hidden = false;
  field('name').focus();
}

async function change(payload, message) {
  await api('providers', payload);
  form.hidden = true;
  await refresh();
  status.textContent = message;
  status.tabIndex = -1;
  status.focus();
}

async function moveProvider(capabilityName, providerId, direction) {
  const ordered = registry.providers.filter(record => record.capability === capabilityName
    && !(capabilityName === 'manual' && record.id === 'screenscraper'));
  const from = ordered.findIndex(record => record.id === providerId);
  const to = from + direction;
  if (from < 0 || to < 0 || to >= ordered.length) return;
  const moved = ordered[from];
  [ordered[from], ordered[to]] = [ordered[to], ordered[from]];
  await api('providers', {action: 'reorder', capability: capabilityName,
    order: ordered.map(record => record.id)});
  form.hidden = true;
  await refresh();
  status.textContent = moved.name + (direction < 0 ? ' moved earlier in the provider preference order.' : ' moved later in the provider preference order.');
  status.tabIndex = -1;
  status.focus();
}

const maintenance = key => byId('maintenance-' + key);

async function refreshMaintenance() {
  const {settings, counts, reason} = await api('maintenance');
  maintenance('enabled').checked = settings.enabled;
  maintenance('idle').value = settings.idle_seconds;
  maintenance('start').value = settings.window_start;
  maintenance('end').value = settings.window_end;
  maintenance('transfer').value = settings.transfer_bytes;
  const summary = Object.entries(counts)
    .map(([state, count]) => count + ' ' + state.replaceAll('-', ' ')).join(', ');
  maintenance('status').textContent = (reason === 'disabled'
    ? 'Maintenance disabled.' : 'Paused. Verified cabinet activity observer unavailable.')
    + ' ' + (summary || 'No queued work.');
}

maintenance('refresh').addEventListener('click', () => run(refreshMaintenance));
maintenance('form').addEventListener('submit', event => {
  event.preventDefault();
  run(async () => {
    await api('maintenance', {
      enabled: maintenance('enabled').checked,
      idle_seconds: maintenance('idle').valueAsNumber,
      window_start: maintenance('start').value,
      window_end: maintenance('end').value,
      transfer_bytes: maintenance('transfer').valueAsNumber,
    });
    await refreshMaintenance();
    status.textContent = 'Maintenance settings saved.';
  });
});

async function refresh() {
  registry = await api('providers');
  csrf = registry.csrf;
  login.hidden = true;
  panel.hidden = false;
  listing.replaceChildren();
  for (const [type, heading] of [['manual', 'Guide providers (manuals)'], ['cheat', 'Cheat providers']]) {
    if (sourceType && type !== sourceType) continue;
    const section = document.createElement('section');
    if (!sourceType) section.append(node('h2', heading));
    const addActions = document.createElement('div');
    addActions.className = 'admin-actions';
    const add = button(type === 'manual' ? 'Add manual source' : 'Add cheat source', '', () => edit(null, type));
    add.id = type === 'manual' ? 'add-manual-provider' : 'add-cheat-provider';
    add.setAttribute('aria-label', type === 'manual' ? 'Add manual source' : 'Add cheat source');
    addActions.append(add);
    section.append(addActions);
    const rows = registry.providers.filter(record => record.capability === type);
    const movable = rows.filter(record => type !== 'manual' || record.id !== 'screenscraper');
    if (!rows.length) section.append(node('p', 'No providers configured.'));
    if (type === 'manual') {
      section.append(node('p', 'Recalbox is checked first for native manuals and documentation. ScreenScraper is a native-only reference; Companion does not independently search it.'));
      section.append(node('p', 'When supplemental discovery is enabled, use the controls below to set source preference order.'));
    } else {
      section.append(node('p', 'When compatible cheat discovery is enabled, sources follow this preference order after native Recalbox content is checked.'));
    }
    for (const record of rows) {
      const article = document.createElement('article');
      article.className = 'provider-row';
      const details = document.createElement('div');
      details.append(node('h3', record.name),
        node('p', [record.enabled ? 'Enabled in registry' : 'Disabled', record.adapter, 'Priority ' + record.priority].join(' · ')),
        node('p', record.url),
        node('p', record.destinationApproved
          ? 'Destination allowlisted for this adapter'
          : 'Unreviewed destination — stays disabled until reviewed and allowlisted'),
        node('p', 'Systems: ' + (record.systems.length ? record.systems.join(', ') : 'All systems')
          + ' · Language: ' + (record.language || 'Any')),
        node('p', 'Rate limit: ' + (record.rate_limit ? record.rate_limit + ' requests/minute' : 'Provider default')),
        node('p', 'Source access: ' + record.access_status),
        node('p', 'Access evidence: ' + (record.access_evidence || 'None recorded')),
        node('p', 'Review notes: ' + (record.access_notes || 'None recorded')));
      const actions = document.createElement('div');
      actions.className = 'admin-actions';
      const orderIndex = movable.findIndex(item => item.id === record.id);
      if (orderIndex >= 0) {
        const up = button('Move up', record.name, () => run(() => moveProvider(type, record.id, -1)));
        const down = button('Move down', record.name, () => run(() => moveProvider(type, record.id, 1)));
        up.disabled = orderIndex === 0;
        down.disabled = orderIndex === movable.length - 1;
        if (up.disabled) up.title = 'Already first in this source order.';
        if (down.disabled) down.title = 'Already last in this source order.';
        actions.append(up, down);
      } else if (type === 'manual' && record.id === 'screenscraper') {
        details.append(node('p', 'Pinned native-first; not part of supplemental source ordering.'));
      }
      const toggle = button(record.enabled ? 'Disable' : 'Enable', record.name, () => run(() =>
        change({action: 'edit', id: record.id, changes: {enabled: !record.enabled}},
          record.name + (record.enabled ? ' disabled.' : ' enabled.'))));
      if (record.id === 'screenscraper') {
        toggle.disabled = true;
        toggle.title = 'Recalbox owns ScreenScraper access; Companion does not enable an independent client.';
        toggle.setAttribute('aria-label', 'ScreenScraper is native-only and cannot be enabled in Companion');
      } else if (!record.destinationApproved && !record.enabled) {
        toggle.disabled = true;
        toggle.title = 'The destination must be reviewed and added to the adapter allowlist first.';
        toggle.setAttribute('aria-label', 'Enable unavailable for ' + record.name + ': destination not allowlisted');
      } else if (!record.accessAllowsEnablement && !record.enabled) {
        toggle.disabled = true;
        toggle.title = 'The source access status must permit enablement for this adapter.';
      }
      actions.append(button('Edit', record.name, () => edit(record)), toggle,
        button('Remove', record.name, () => run(async () => {
          if (window.confirm('Remove ' + record.name + '? Pending manual work may be reconsidered. Completed documents and their provenance are retained.')) {
            await change({action: 'delete', id: record.id, confirmed: true}, record.name + ' removed.');
          }
        })));
      article.append(details, actions);
      section.append(article);
    }
    listing.append(section);
  }
}

async function loadAdmin() {
  await refresh();
  if (!sourceType) await refreshMaintenance();
}

capability.addEventListener('change', () => selectAdapter());
adapter.addEventListener('change', () => selectDestination());
byId('cancel-provider').addEventListener('click', () => {
  form.hidden = true;
  (formOpener || byId('add-' + (sourceType || 'manual') + '-provider')).focus();
  formOpener = undefined;
});
byId('admin-logout').addEventListener('click', () => run(async () => {
  await api('logout', {});
  showLogin();
  byId('admin-password').focus();
  status.textContent = 'Signed out.';
}));
login.addEventListener('submit', event => {
  event.preventDefault();
  run(async () => {
    const password = byId('admin-password');
    const request = api('login', {password: password.value});
    login.reset();
    await request;
    await loadAdmin();
    byId('add-' + (sourceType || 'manual') + '-provider').focus();
  });
});
form.addEventListener('submit', event => {
  event.preventDefault();
  run(() => {
    const changes = {
      name: field('name').value.trim(), capability: capability.value, adapter: adapter.value,
      url: url.value, priority: field('priority').valueAsNumber,
      systems: field('systems').value.split(',').map(value => value.trim()).filter(Boolean),
      language: field('language').value.trim() || null,
      rate_limit: field('rate').value ? field('rate').valueAsNumber : null,
      access_status: field('access-status').value,
      access_evidence: field('access-evidence').value.trim(),
      access_notes: field('notes').value.trim(), enabled: field('enabled').checked,
    };
    if (editing) {
      for (const key of Object.keys(changes)) {
        if (JSON.stringify(changes[key]) === JSON.stringify(editing[key])) delete changes[key];
      }
    }
    return change({action: editing ? 'edit' : 'add', id: editing?.id, changes}, 'Provider saved.');
  });
});
run(loadAdmin);
