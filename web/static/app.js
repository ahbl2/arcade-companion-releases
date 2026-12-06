'use strict';

const main = document.querySelector('main');
const query = document.querySelector('#query');
const message = document.querySelector('#message');
const favoriteKey = 'arcade-companion.favorites.v1';
const viewKey = 'arcade-companion.layout.v1';
let layout = 'grid';
try { if (localStorage.getItem(viewKey) === 'list') layout = 'list'; } catch {}
const idPattern = /^[0-9a-f]{32}$/;
let home;
let generation = 0;
let request;
let detailView;

function el(tag, content, className) {
  const node = document.createElement(tag);
  if (content !== undefined) node.textContent = content;
  if (className) node.className = className;
  return node;
}

function link(label, href, className) {
  const node = el('a', label, className);
  node.href = href;
  node.dataset.nav = '';
  return node;
}

function button(label, action, className = 'secondary') {
  const node = el('button', label, className);
  node.type = 'button';
  node.addEventListener('click', action);
  return node;
}

async function api(path, options) {
  const response = await fetch(path, options);
  const data = await response.json();
  if (!response.ok) throw new Error(data.error || 'request-failed');
  return data;
}

function favoriteIds() {
  try {
    const ids = JSON.parse(localStorage.getItem(favoriteKey) || '[]');
    return Array.isArray(ids) ? [...new Set(ids.filter(id => typeof id === 'string' && idPattern.test(id)))] : [];
  } catch {
    return [];
  }
}

const nativeFavorites = () => Boolean(home.generation || home.savedNative);

// Recalbox owns cabinet favorites and the shared write gate is closed, so native
// mode shows a non-interactive badge only for a confirmed favorite. Unknown or
// false states show nothing rather than a disabled control that looks actionable.
function favoriteBadge(game, compact) {
  if (game.cabinetFavorite !== true) return null;
  const node = el('span', compact ? '♥' : '♥ Cabinet favorite', compact ? 'fav-badge' : 'fav-badge wide');
  node.setAttribute('role', 'img');
  node.setAttribute('aria-label', 'Cabinet favorite');
  node.title = 'Cabinet favorite · snapshot read-only';
  return node;
}

function favoriteButton(game, compact) {
  if (nativeFavorites()) return favoriteBadge(game, compact);
  const update = node => {
    const saved = favoriteIds().includes(game.id);
    node.textContent = compact ? (saved ? '♥' : '♡') : 'Favorite';
    node.setAttribute('aria-pressed', saved);
    node.setAttribute('aria-label', 'Favorite ' + game.title);
  };
  const node = button('', () => {
    const ids = new Set(favoriteIds());
    const removed = ids.delete(game.id);
    if (!removed) ids.add(game.id);
    try {
      localStorage.setItem(favoriteKey, JSON.stringify([...ids]));
      document.querySelectorAll('[data-favorite="' + game.id + '"]').forEach(update);
      message.textContent = removed ? 'Removed from browser favorites.' : 'Saved to browser favorites.';
      if (location.pathname === '/' && [null, 'favorites'].includes(new URLSearchParams(location.search).get('view'))) {
        render(true);
      }
    } catch {
      message.textContent = 'Browser storage is unavailable.';
    }
  }, compact ? 'heart' : 'secondary');
  node.dataset.favorite = game.id;
  update(node);
  return node;
}

const systemName = id => Object.hasOwn(home.systemNames, id) ? home.systemNames[id] : id.toUpperCase();
const gameURL = game => '/game/' + game.id;
const browseURL = params => '/?' + new URLSearchParams({view: 'browse', ...params});
const count = number => number.toLocaleString();
const calendarDate = new Intl.DateTimeFormat('en-US', {
  timeZone: 'UTC', month: 'short', day: 'numeric', year: 'numeric',
});

function readableDate(value) {
  const date = /^(\d{4}-\d{2}-\d{2})(?:T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})?)?$/.exec(value)?.[1];
  if (!date) return value;
  // Format only the saved calendar day. Don't infer a timezone for the clock value.
  const day = new Date(date);
  return Number.isNaN(day.getTime()) ? value : calendarDate.format(day);
}

function artwork(game, alt = '') {
  const img = el('img');
  img.alt = alt;
  img.loading = 'lazy';
  img.decoding = 'async';
  img.dataset.artKind = game.artKind || '';
  img.src = game.art;
  return img;
}

function onArtworkError(image, game, fallback) {
  const nativeArtwork = /^\/shared\/[0-9a-f]{32}\/artwork$/.test(game.art);
  let retried = false;
  const alternatives = (game.artFallbacks || []).entries();
  image.addEventListener('error', () => {
    // Image admission can return 503 during a burst of lazy card requests.
    if (nativeArtwork && !retried) {
      retried = true;
      setTimeout(() => {
        if (image.isConnected) image.src = image.src;
      }, 1100);
      return;
    }
    const next = alternatives.next();
    if (next.done) fallback();
    else {
      const [index, url] = next.value;
      image.dataset.artKind = game.artFallbackKinds?.[index] || '';
      image.src = url;
    }
  });
}

function card(game, history) {
  const item = el('article', undefined, 'card');
  const anchor = link(undefined, gameURL(game));
  const visual = el('div', undefined, 'visual');
  visual.dataset.tone = parseInt(game.id[0], 16) % 4;
  const fallback = el('span', systemName(game.system));
  fallback.setAttribute('aria-hidden', 'true');
  if (game.art) {
    const image = artwork(game);
    onArtworkError(image, game, () => visual.replaceChildren(fallback));
    visual.append(image);
  } else {
    visual.append(fallback);
  }
  const copy = el('div', undefined, 'card-copy');
  const title = el('strong', game.title);
  title.title = game.title;
  copy.append(title, el('small', systemName(game.system)));
  if (history) copy.append(el('small', readableDate(history.receipt), 'receipt'));
  anchor.append(visual, copy);
  item.append(anchor);
  const favorite = favoriteButton(game, true);
  if (favorite) item.append(favorite);
  return item;
}

function rail(title, games, destination, empty, receipts = []) {
  const section = el('section', undefined, 'rail');
  const heading = el('div', undefined, 'section-head');
  heading.append(el('h2', title));
  if (destination) heading.append(link('See all', destination));
  section.append(heading);
  if (!games.length) {
    section.append(el('p', empty, 'empty'));
    return section;
  }
  const strip = el('div', undefined, 'strip');
  games.forEach((game, i) => strip.append(card(game, receipts[i])));
  section.append(strip);
  return section;
}

function collection(title, values, filter, displayName, order) {
  const section = el('section', undefined, 'rail');
  const head = el('div', undefined, 'section-head');
  head.append(el('h2', title), link('Browse all', browseURL({})));
  const tags = el('div', undefined, 'tags');
  const entries = order ? order.map(key => [key, values[key]]) :
    Object.entries(values).sort((a, b) => b[1] - a[1]);
  entries.slice(0, 10).forEach(([value, total]) => {
    const tag = link(displayName(value), browseURL({[filter]: value}), 'tag');
    tag.append(el('small', count(total)));
    tags.append(tag);
  });
  section.append(head, tags);
  return section;
}

function hero(title, eyebrow, description, game) {
  const box = el('div', undefined, 'hero');
  if (game?.art) {
    const image = artwork(game);
    onArtworkError(image, game, () => image.remove());
    box.append(image);
  }
  const copy = el('div', undefined, 'copy');
  copy.append(el('p', eyebrow, 'kicker'), el('h1', title), el('p', description, 'muted'));
  if (game?.artCredit) copy.append(el('p', game.artCredit, 'credit'));
  box.append(copy);
  return [box, copy];
}

function favorites(ids, signal, params = new URLSearchParams()) {
  if (!ids.length) return Promise.resolve({games: [], page: 1, pages: 1});
  return api('/api/favorites', {method: 'POST', signal, headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({ids, sort: params.get('sort') || '', page: params.get('page') || ''})});
}

function savedNativeNote() {
  const {cacheOnly, staleScopes, userdataStaleScopes} = home.savedNative;
  if (cacheOnly) return staleScopes || userdataStaleScopes
    ? 'Saved Recalbox cache · partial coverage · freshness unchecked'
    : 'Saved Recalbox snapshot unavailable · showing the catalog';
  return 'Saved Recalbox snapshot · partial coverage' +
    (staleScopes || userdataStaleScopes ? ' · includes older data from unavailable sources' : '');
}

async function homePage(signal) {
  const native = Boolean(home.generation);
  const saved = native || home.savedNative ? null : await favorites(favoriteIds().slice(-8).reverse(), signal);
  const genreNames = new Map(home.genreDefinitions?.map(genre => [genre.id, genre.label]));
  const banner = el('div', undefined, 'library-title');
  banner.append(el('p', count(home.total) + ' cabinet titles', 'kicker'), el('h1', 'The arcade library'));
  if (home.savedNative) banner.append(el('p', savedNativeNote(), 'muted'));
  else if (native) banner.append(el('p', 'History and favorites come from the native library snapshot.', 'muted'));
  else banner.append(el('p', 'Play history comes from the cabinet archive. Cabinet favorites come from the catalog snapshot.', 'muted'));
  const content = document.createDocumentFragment();
  content.append(banner,
    rail('Recently played', home.history.map(entry => entry.game), '/?view=history',
      home.savedNative ? 'No last-played dates available in this saved snapshot.' :
      native && !home.historyDataAvailable ? 'Play history was unavailable in this export.' :
        'No cabinet-confirmed play history available.', home.history),
    rail('Cabinet favorites', home.cabinetFavorites, native || home.savedNative ? '/?view=favorites' : '/?view=cabinet-favorites',
      home.savedNative ? 'No saved favorite entries available in this saved snapshot.' :
      native && !home.favoriteDataAvailable ? 'Cabinet favorites were unavailable in this export.' : 'No saved cabinet favorites in the snapshot.'),
    rail('Top rated · catalog scores', home.rated, browseURL({sort: 'rating'}), 'No catalog scores available.'),
    rail('Multiplayer', home.multiplayer, browseURL({players: 'multi'}), 'No multiplayer entries available.'),
    collection('Browse by genre', home.genres, 'genre', id => genreNames.get(id) ?? id,
      home.genreDefinitions?.map(genre => genre.id)),
    collection('Browse systems', home.systems, 'system', systemName, home.systemOrder));
  if (native) {
    const collections = home.collections;
    if (collections.length) content.append(collection('Native collections',
      Object.fromEntries(collections.map(item => [item.id, item.count])), 'collection',
      id => collections.find(item => item.id === id).label, collections.map(item => item.id)));
  } else if (saved) {
    content.append(rail('Favorites · this browser', saved.games, '/?view=favorites', 'Select the heart on a game to save it here.'));
  }
  return content;
}

function select(label, field, options, params) {
  const group = el('label', label);
  const input = el('select');
  options.forEach(([value, name]) => input.add(new Option(name, value)));
  input.value = options.some(([value]) => value === params.get(field)) ? params.get(field) : options[0][0];
  input.addEventListener('change', () => {
    const next = new URLSearchParams(location.search);
    if (input.value) next.set(field, input.value);
    else next.delete(field);
    next.delete('page');
    navigate('/?' + next, false);
  });
  group.append(input);
  return group;
}

function pager(page, pages, params) {
  const nav = el('nav', undefined, 'pagination');
  nav.setAttribute('aria-label', 'Result pages');
  for (const [label, next] of [['Previous', page - 1], ['Next', page + 1]]) {
    if (label === 'Next') nav.append(el('span', 'Page ' + page + ' of ' + pages, 'muted'));
    const destination = new URLSearchParams(params);
    destination.set('page', next);
    if (next >= 1 && next <= pages) nav.append(link(label, '/?' + destination, 'secondary'));
  }
  return nav;
}

function viewControls() {
  const group = el('div', undefined, 'views');
  group.setAttribute('role', 'group');
  group.setAttribute('aria-label', 'Collection layout');
  for (const mode of ['grid', 'list']) {
    const control = button(mode === 'grid' ? 'Grid' : 'List', async () => {
      layout = mode;
      try { localStorage.setItem(viewKey, mode); } catch {}
      await render(false);
      main.querySelector('[data-layout="' + mode + '"]')?.focus();
    });
    control.dataset.layout = mode;
    control.setAttribute('aria-pressed', String(mode === layout));
    group.append(control);
  }
  return group;
}

function sortLink(label, sort, params) {
  const next = new URLSearchParams(params);
  next.set('sort', sort);
  next.delete('page');
  return link(label, '/?' + next);
}

function gameList(games, params, state) {
  const table = el('table', undefined, 'game-list');
  const head = el('thead');
  const columns = [['Game', params.get('sort') === 'az' ? 'za' : 'az'], ['System', 'system'],
    ['Genre', 'genre'], ['Year', 'year'], ['Players', 'players'], ['Actions', null]];
  const row = el('tr');
  for (const [label, sort] of columns) {
    const heading = el('th');
    heading.scope = 'col';
    heading.append(sort ? sortLink(label, sort, params) : el('span', label));
    const active = params.get('sort');
    if (active && (active === sort || label === 'Game' && ['az', 'za'].includes(active))) {
      heading.setAttribute('aria-sort', ['za', 'players'].includes(active) ? 'descending' : 'ascending');
    }
    row.append(heading);
  }
  head.append(row);
  const body = el('tbody');
  const modes = games.map(game => gameLaunchState(game, state));
  const reasons = launchReasons(modes);
  const native = nativeFavorites();
  games.forEach((game, index) => {
    const item = el('tr');
    const title = el('th');
    title.scope = 'row';
    const anchor = link(undefined, gameURL(game));
    const thumb = el('span', undefined, 'thumb');
    if (game.art) {
      const image = artwork(game);
      onArtworkError(image, game, () => image.remove());
      thumb.append(image);
    }
    anchor.append(thumb, el('span', game.title, 'row-title'));
    // Native favorites are a status mark beside the title; Play is the only row action.
    const badge = native ? favoriteBadge(game, true) : null;
    if (badge) anchor.append(badge);
    title.append(anchor);
    item.append(title);
    for (const [name, value] of [['System', systemName(game.system)], ['Genre', game.genre],
      ['Year', game.year], ['Players', game.players]]) {
      const cell = el('td');
      cell.dataset.col = name.toLowerCase();
      cell.append(el('span', name + ' ', 'mobile-label'), document.createTextNode(value || 'Unknown'));
      item.append(cell);
    }
    const actions = el('td', undefined, 'row-actions');
    const play = button('Play', () => openLaunch(game));
    play.setAttribute('aria-label', 'Play on Arcade: ' + game.title);
    const mode = modes[index];
    play.disabled = !launchReady(mode);
    play.title = launchMessages[mode] || '';
    if (play.disabled && reasons.ids.has(mode)) play.setAttribute('aria-describedby', reasons.ids.get(mode));
    if (!native) actions.append(favoriteButton(game, true));
    actions.append(play);
    item.append(actions);
    body.append(item);
  });
  if (reasons.caption) table.append(reasons.caption);
  table.append(head, body);
  return table;
}

const launchReady = mode => ['mock-ready', 'pilot-ready', 'native-ready'].includes(mode);

// Disabled Play buttons explain themselves in visible text (touch has no
// tooltips): one line when every row shares the reason, otherwise one line per
// reason, each referenced from the matching buttons with aria-describedby.
function launchReasons(modes) {
  const blocked = [...new Set(modes.filter(mode => !launchReady(mode)))];
  const ids = new Map();
  if (!blocked.length) return {ids};
  const caption = el('caption', undefined, 'launch-note');
  const every = blocked.length === 1 && modes.every(mode => mode === blocked[0]);
  for (const mode of blocked) {
    const id = 'launch-reason-' + mode;
    ids.set(mode, id);
    const line = el('span', (every ? 'Play unavailable · ' : 'Some games · Play unavailable · ') +
      (launchMessages[mode] || 'Launch status unavailable.'));
    line.id = id;
    caption.append(line);
  }
  return {ids, caption};
}

function collectionResults(games, empty, params, state) {
  if (!games.length) return el('p', empty, 'empty');
  if (layout === 'list') return gameList(games, params, state);
  const grid = el('div', undefined, 'grid');
  games.forEach(game => grid.append(card(game)));
  return grid;
}

async function collectionStatus(signal) {
  return layout === 'list' ? api('/api/status', {signal}) : {state: 'disabled'};
}

async function browsePage(params, signal, scope) {
  const allowed = new URLSearchParams();
  for (const field of ['q', 'system', 'genre', 'players', 'sort', 'page', 'collection']) {
    if (params.has(field)) allowed.set(field, params.get(field));
  }
  if (scope) {
    allowed.delete('collection');
    allowed.set('scope', scope);
  }
  const [results, state] = await Promise.all([api('/api/games?' + allowed, {signal}), collectionStatus(signal)]);
  const content = document.createDocumentFragment();
  const filters = el('div', undefined, 'filters');
  const systems = home.systemOrder ?? Object.keys(home.systems).sort((a, b) => systemName(a).localeCompare(systemName(b)));
  const genres = home.genreDefinitions?.map(genre => [genre.id, genre.label]) ??
    Object.keys(home.genres).sort().map(genre => [genre, genre]);
  const currentCollection = home.collections?.find(item => item.id === params.get('collection'));
  const filterFields = scope ? ['system', 'genre', 'players'] : ['collection', 'system', 'genre', 'players'];
  const active = filterFields.filter(field => params.get(field)).length;
  // Clearing filters keeps the search text and sort order; the search box clears the query.
  const clear = new URLSearchParams(scope ? {view: scope} : {view: 'browse'});
  for (const field of ['q', 'sort']) if (params.get(field)) clear.set(field, params.get(field));
  if (!scope && home.collections?.length) {
    filters.append(select('Collection', 'collection',
      [['', 'All games'], ...home.collections.map(item => [item.id, item.label])], params));
  }
  filters.append(select('System', 'system', [['', 'All systems'], ...systems.map(s => [s, systemName(s)])], params),
    select('Genre', 'genre', [['', 'All genres'], ...genres], params),
    select('Players', 'players', [['', 'Any'], ['solo', 'Single player'], ['multi', '2+ players'], ['unknown', 'Unknown']], params));
  if (active) filters.append(link('Clear filters', '/?' + clear, 'secondary clear-filters'));
  const sort = select('Sort', 'sort', [['', scope === 'history' ? 'Most recent' : currentCollection ? 'Collection order' : 'Title A–Z'], ['az', 'Title A–Z'], ['za', 'Title Z–A'], ['rating', 'Catalog rating'], ['players', 'Player count'], ['system', 'System'], ['genre', 'Genre'], ['year', 'Year']], params);
  const name = scope === 'history' ? 'Recently played' : scope === 'favorites' ? 'Cabinet favorites' :
    currentCollection?.label ?? (params.has('collection') ? 'Collection unavailable' : 'Browse games');
  const q = params.get('q')?.trim();
  const title = !q ? name : scope || currentCollection ? name + ' matching “' + q + '”' : 'Results for “' + q + '”';
  content.append(el('h1', title, 'page-title'));
  if (scope) {
    const available = scope === 'history' ? home.historyDataAvailable : home.favoriteDataAvailable;
    content.append(el('p', home.savedNative ? savedNativeNote() :
      available ? 'From the native library snapshot.' : 'This export did not supply this data.', 'muted'));
    if (scope === 'favorites' && favoriteIds().length) {
      content.append(link('View previous browser favorites', '/?view=browser-favorites'));
    }
  }
  content.append(filterBar(filters, active, sort), el('p', count(results.total) + ' games', 'muted result-count'),
    collectionResults(results.games, 'No games match these filters.', params, state));
  if (results.pages > 1) content.append(pager(results.page, results.pages, params));
  return content;
}

// Phone filters collapse behind one summary so results start near the top;
// wider screens always show them inline. The open state survives re-renders.
const wideFilters = typeof matchMedia === 'function' ? matchMedia('(min-width: 651px)') : null;
let filtersOpen = false;
wideFilters?.addEventListener?.('change', event => {
  if (event.matches) document.querySelectorAll('.filter-panel').forEach(panel => { panel.open = true; });
});

function filterBar(filters, active, sort) {
  const bar = el('div', undefined, 'collection-bar');
  const panel = el('details', undefined, 'filter-panel');
  panel.append(el('summary', active ? 'Filters · ' + active + ' active' : 'Filters'), filters);
  panel.open = Boolean(wideFilters?.matches || filtersOpen || !wideFilters);
  panel.addEventListener('toggle', () => {
    if (!wideFilters?.matches) filtersOpen = panel.open;
  });
  bar.append(panel, sort, viewControls());
  return bar;
}

async function savedPage(view, params, signal) {
  const recent = view === 'history';
  if ((home.generation || home.savedNative) && view !== 'browser-favorites') {
    return browsePage(params, signal, view === 'history' ? 'history' : 'favorites');
  }
  const local = view === 'favorites' || view === 'browser-favorites';
  const title = recent ? 'Recently played' : local ? 'Browser favorites' : 'Cabinet favorites';
  const note = recent ? 'Confirmed launches from the B156–B157 cabinet archive.' :
    local ? 'Saved in this browser.' : 'Favorites in the cabinet catalog snapshot.';
  const ids = recent ? home.history.map(entry => entry.game.id) :
    local ? favoriteIds().reverse() : home.cabinetFavorites.map(game => game.id);
  const [results, state] = await Promise.all([favorites(ids, signal, params), collectionStatus(signal)]);
  const content = document.createDocumentFragment();
  const options = [['', recent ? 'Cabinet archive order' : 'Saved order'], ['az', 'Title A–Z'],
    ['za', 'Title Z–A'], ['system', 'System'], ['genre', 'Genre'], ['year', 'Year'], ['players', 'Player count']];
  const filters = el('div', undefined, 'filters');
  filters.append(select('Sort', 'sort', options, params), viewControls());
  content.append(el('h1', title, 'page-title'), el('p', note, 'muted'), filters,
    collectionResults(results.games, local ? 'Select the heart on a game to save it here.' : 'Nothing in this collection.', params, state));
  if (results.pages > 1) content.append(pager(results.page, results.pages, params));
  return content;
}

function controls(game) {
  const section = el('section', undefined, 'detail-block');
  section.append(el('h2', 'Cabinet controls'));
  if (!game.controls.length) section.append(el('p', 'Game-specific cabinet actions are unavailable for this title.', 'muted'));
  const archived = game.controls.filter(entry => entry.status === 'archived mapping');
  if (archived.length) {
    const panels = el('div', undefined, 'detail-layout');
    for (const player of [1, 2]) {
      const entries = archived.filter(entry => entry.player === player);
      const panel = el('div', undefined, 'panel');
      panel.dataset.player = player;
      const slots = el('div', undefined, 'slots');
      entries.sort((a, b) => Number(a.slot) - Number(b.slot)).forEach(entry => {
        const slot = el('div', undefined, 'slot');
        slot.append(el('strong', 'Button ' + entry.slot), el('span', entry.action));
        slots.append(slot);
      });
      panel.append(el('h3', 'Player ' + player), slots, el('p', entries[0]?.source || '', 'evidence'));
      panels.append(panel);
    }
    section.append(panels);
  }
  if (game.geometry.some(entry => entry.slot === 'start') && game.geometry.some(entry => entry.slot === 'select')) {
    section.append(el('p', 'Cabinet panel · Start is the left person icon. Select / hotkey is the right blank button. B150 cabinet calibration.', 'muted'));
  }
  const notes = game.controls.filter(entry => entry.status !== 'archived mapping');
  if (notes.length) {
    const list = el('ul');
    notes.forEach(entry => {
      const item = el('li', 'P' + entry.player + ' · ' + entry.slot + ' · ' + entry.action);
      item.append(el('small', [entry.status, entry.core, entry.source].filter(Boolean).join(' · '), 'evidence'));
      list.append(item);
    });
    section.append(list);
  }
  return section;
}

function tips(game) {
  const section = el('section', undefined, 'detail-block');
  section.append(el('h2', 'Tips'));
  if (!game.tips.length) section.append(el('p', 'No sourced tips available.', 'muted'));
  else {
    const list = el('ul');
    game.tips.forEach(entry => {
      const item = el('li', entry.text);
      item.append(el('small', [entry.status, entry.source].filter(Boolean).join(' · '), 'evidence'));
      list.append(item);
    });
    section.append(list);
  }
  return section;
}

const launchMessages = {
  disabled: 'Cabinet launch is disabled.',
  'native-ready': 'The request goes to the cabinet. Keep the cabinet at the menu.',
  'unsupported-target': 'Web launch is unavailable for this game.',
  'launch-unconfirmed': 'Request outcome unknown. Check the cabinet before trying again.',
  requested: 'Launch requested. Check the cabinet for the game.',

  'pilot-ready': 'Enter the operator PIN on a trusted LAN. This HTTP connection sends the PIN in plaintext.',
  'pilot-ineligible': 'This game is outside the cabinet launch pilot.',
  'pilot-authentication': 'The operator PIN was rejected.',
  'pilot-unconfirmed': 'The launch could not be confirmed. Check the cabinet. Further web launches are blocked.',
  'target-mismatch': 'The cabinet’s effective game or core selection could not be matched.',
  'rate-limit': 'Too many launch attempts. Wait a minute before trying again.',
  'unknown-game': 'This game is outside the cabinet launch pilot.',
  confirmed: 'The cabinet confirmed the game is running.',
  'mock-ready': 'Mock mode · simulation only.',
  busy: 'The cabinet or launch broker is busy.',
  unknown: 'Mock state is unknown. Restart the local prototype to reset it.',
  simulated: 'Mock request confirmed. Cabinet history is unchanged.',
  authentication: 'The mock access token was rejected.',
  unconfirmed: 'The simulated launch could not be confirmed.',
  'game-in-session': 'A game is already running. Exit it on the cabinet, then try again.',
  'state-unknown': 'Launch blocked because state is unknown.'
};

function gameLaunchState(game, status) {
  if (status.state === 'native-ready' && !status.ids?.includes(game.id)) return 'unsupported-target';
  return status.state === 'pilot-ready' && !status.ids?.includes(game.id)
    ? 'pilot-ineligible' : status.state;
}

function launchPanel(game, state) {
  const area = el('section', undefined, 'detail-block launch');
  const status = el('p', launchMessages[state] || 'Launch status unavailable.', 'muted');
  status.setAttribute('role', 'status');
  area.append(el('h2', 'Launch status'), status);
  if (state === 'native-ready') {
    const play = button('Play on Arcade', async () => {
      play.disabled = true;
      status.textContent = 'Sending launch request…';
      try {
        const result = await api('/api/launch', {method: 'POST', headers: {
          'Content-Type': 'application/json'
        }, body: JSON.stringify({id: game.id})});
        status.textContent = launchMessages[result.state] || launchMessages['launch-unconfirmed'];
      } catch (error) {
        status.textContent = launchMessages[error.message] || launchMessages['launch-unconfirmed'];
        play.disabled = !['busy', 'game-in-session', 'state-unknown'].includes(error.message);
      }
    }, 'primary');
    area.append(play);
    return area;
  }
  const pilot = state === 'pilot-ready';
  if (pilot || state === 'mock-ready') {
    const label = el('label', pilot ? 'Operator PIN ' : 'Mock access token ');
    const token = el('input');
    token.type = 'password';
    token.autocomplete = 'off';
    if (pilot) {
      token.inputMode = 'numeric';
      token.maxLength = 12;
    }
    label.append(token);
    const actions = el('div', undefined, 'actions');
    const submit = button(pilot ? 'Launch game' : 'Simulate launch', async () => {
      submit.disabled = true;
      status.textContent = pilot ? 'Checking cabinet launch…' : 'Checking simulated launch…';
      try {
        const result = await api('/api/launch', {method: 'POST', headers: {
          'Content-Type': 'application/json',
          ...(pilot ? {'X-Arcade-PIN': token.value} : {Authorization: 'Bearer ' + token.value})
        }, body: JSON.stringify({id: game.id})});
        status.textContent = launchMessages[result.state];
      } catch (error) {
        const key = pilot && ['authentication', 'unconfirmed'].includes(error.message)
          ? 'pilot-' + error.message : error.message;
        status.textContent = launchMessages[key] || (pilot ? 'Launch status unavailable.' : 'Mock request failed.');
      } finally {
        token.value = '';
        submit.disabled = false;
      }
    });
    actions.append(label, submit);
    area.append(actions);
  }
  return area;
}

async function openLaunch(game) {
  const modal = el('dialog');
  modal.setAttribute('aria-label', 'Play on Arcade');
  modal.append(el('h2', game.title), el('p', 'Checking launch status…'),
    button('Close', () => modal.close()));
  modal.addEventListener('close', () => modal.remove(), {once: true});
  document.body.append(modal);
  modal.showModal();
  try {
    const status = await api('/api/status');
    if (modal.open) modal.children[1].replaceWith(launchPanel(game, gameLaunchState(game, status)));
  } catch {
    if (modal.open) modal.children[1].textContent = 'Launch status unavailable.';
  }
}

function detailTabs(game) {
  const tabs = el('nav', undefined, 'tabs');
  tabs.setAttribute('aria-label', 'Game details');
  // Special Moves and Manual appear only when applicable; Overview says what is missing.
  const choices = [['overview', 'Overview'], ['controls', 'Controls'],
    ...(Array.isArray(game.guideLinks) ? [['guides', 'Guides']] : []),
    ...(hasMoves(game) ? [['moves', 'Special Moves']] : []),
    ...(hasManual(game) ? [['manual', 'Manual']] : [])];
  if (game.screenshot || game.video) choices.push(['screenshots', 'Screenshots']);
  if (game.cheats) choices.push(['cheats', 'Cheats']);
  const links = new Map();
  for (const [key, label] of choices) {
    const tab = link(label, gameURL(game) + (key === 'overview' ? '' : '?tab=' + key));
    tab.id = 'detail-tab-' + key;
    links.set(key, tab);
    tabs.append(tab);
  }
  return {tabs, links};
}

const hasMoves = game => Boolean(game.moves?.length || game.guide || verifiedGuides(game, 'moves').length);
const hasManual = game => Boolean(game.nativeManual || game.localManual || game.manual ||
  verifiedGuides(game, 'manual').length);

// Scroll only the tab strip horizontally so the active tab is visible without
// moving the page vertically (scrollIntoView could also scroll the window).
function revealTab(tab) {
  const strip = tab?.parentElement;
  if (!strip || !(strip.scrollWidth > strip.clientWidth)) return;
  const start = tab.offsetLeft;
  const end = start + tab.offsetWidth;
  const margin = 24;
  if (start - margin < strip.scrollLeft) strip.scrollLeft = Math.max(0, start - margin);
  else if (end + margin > strip.scrollLeft + strip.clientWidth) strip.scrollLeft = end + margin - strip.clientWidth;
}

function selectDetailTab(view, params, scroll, restoreFocus = false) {
  const {game, links, panels, panel, scrolls} = view;
  const requested = params.get('tab');
  const active = links.has(requested) ? requested : 'overview';
  const previous = view.active;
  if (active === previous) return;
  if (previous) {
    scrolls.set(previous, window.scrollY);
    const oldPanel = panels.get(previous);
    oldPanel.querySelector('video')?.pause();
    oldPanel.hidden = true;
    links.get(previous).removeAttribute('aria-current');
  }
  if (!panels.has(active)) {
    const content = extraDetail(game, active);
    panels.set(active, content);
    content.id = 'detail-panel-' + active;
    content.setAttribute('aria-labelledby', links.get(active).id);
    links.get(active).setAttribute('aria-controls', content.id);
    panel.append(content);
  }
  view.active = active;
  panels.get(active).hidden = false;
  const selected = links.get(active);
  selected.setAttribute('aria-current', 'page');
  revealTab(selected);
  if (restoreFocus) selected.focus({preventScroll: true});
  if (previous) window.scrollTo(0, scrolls.get(active) ?? scroll ?? 0);
}

function reuseDetailTab(scroll, restoreFocus = false) {
  if (detailView?.path !== location.pathname) return false;
  selectDetailTab(detailView, new URLSearchParams(location.search), scroll, restoreFocus);
  return true;
}

function moveSearch(game) {
  const group = el('div', undefined, 'move-search');
  const label = el('label', 'Find a character or move');
  const input = el('input');
  input.type = 'search';
  label.append(input);
  const list = el('ul');
  const summary = el('p', undefined, 'muted');
  summary.setAttribute('role', 'status');
  function update() {
    const words = input.value.trim().toLowerCase().split(/\s+/);
    const found = game.moves.filter(move => words.every(word =>
      (move.character + ' ' + move.name).toLowerCase().includes(word)));
    summary.textContent = found.length > 18 ? 'Showing 18 of ' + found.length + ' moves. Refine the search for more.'
      : found.length + (found.length === 1 ? ' move' : ' moves');
    list.replaceChildren(...found.slice(0, 18).map(move => {
      const item = el('li');
      item.append(el('strong', move.character + ' · ' + move.name), el('p', move.sequence),
        el('small', 'Pinned command.dat · line ' + move.line, 'evidence'));
      return item;
    }));
  }
  input.addEventListener('input', update);
  update();
  group.append(label, summary, list);
  return group;
}

function nativeDocument(url, label) {
  const link = el('a', label, 'secondary');
  link.href = url;
  link.target = '_blank';
  link.rel = 'noopener noreferrer';
  return link;
}

// Optional game.guideLinks: [{title, url, provider, kind, language, status}].
// Only "verified" (content reviewed) and "catalog-linked" (trusted title and
// platform catalog match, page content not reviewed) with a safe public HTTPS
// URL become clickable. Catalog-linked links stay in their own labelled group
// and never stand in for verified moves or manuals on other tabs.
const guideKinds = [
  ['gameplay', 'How to play'], ['moves', 'Special moves'], ['tips', 'Tips & secrets'],
  ['walkthrough', 'Walkthroughs'], ['manual', 'Original manuals'],
];
const guideStatusLabels = {
  verified: 'Verified', 'catalog-linked': 'Catalog match · not content-reviewed',
  candidate: 'Candidate · not verified', broken: 'Broken link',
  ambiguous: 'Ambiguous match · not verified', unknown: 'Unverified',
};
const guideLinkable = new Set(['verified', 'catalog-linked']);
const guideLimit = 60;
const guideText = (value, limit) => typeof value === 'string' ? value.trim().slice(0, limit) : '';
const privateHost = /^(localhost|.*\.(localhost|local|lan|home|internal|home\.arpa|invalid|test|example))$/;

function safeGuideURL(value) {
  if (typeof value !== 'string' || value.length > 2048 || /[\s\x00-\x1f\x7f\\]/.test(value)) return '';
  let url;
  try { url = new URL(value); } catch { return ''; }
  const host = url.hostname.toLowerCase();
  if (url.protocol !== 'https:' || url.username || url.password || url.port) return '';
  if (!host.includes('.') || host.startsWith('[') || /^[0-9.]+$/.test(host) || privateHost.test(host)) return '';
  // Reject links that carry another destination, a common open-redirect pattern.
  if (/(https?:|%3a%2f%2f|\/\/)/i.test(url.search + url.hash)) return '';
  return url.href;
}

function guideEntries(game) {
  if (!Array.isArray(game.guideLinks)) return [];
  const kinds = new Set(guideKinds.map(([kind]) => kind));
  return game.guideLinks.slice(0, guideLimit).flatMap(entry => {
    if (!entry || typeof entry !== 'object' || !kinds.has(entry.kind)) return [];
    const title = guideText(entry.title, 160);
    if (!title) return [];
    const status = Object.hasOwn(guideStatusLabels, entry.status) ? entry.status : 'unknown';
    const href = guideLinkable.has(status) ? safeGuideURL(entry.url) : '';
    return [{title, kind: entry.kind, status, href, provider: guideText(entry.provider, 80),
      language: guideText(entry.language, 16).toLowerCase(), blocked: guideLinkable.has(status) && !href}];
  });
}

function guideItem(entry) {
  const item = el('li');
  const language = entry.language && entry.language !== 'en' ? 'Language: ' + entry.language : '';
  if (entry.href) {
    const catalog = entry.status === 'catalog-linked';
    const anchor = el('a', entry.title, 'guide-link');
    anchor.href = entry.href;
    anchor.target = '_blank';
    anchor.rel = 'noopener noreferrer external';
    anchor.referrerPolicy = 'no-referrer';
    anchor.setAttribute('aria-label', entry.title + (catalog ? ' (catalog match, not content-reviewed; ' : ' (')
      + 'opens external site in a new tab)');
    item.append(anchor, el('small', [entry.provider, new URL(entry.href).hostname, language,
      catalog ? guideStatusLabels[entry.status] : '', 'External site'].filter(Boolean).join(' · '), 'evidence'));
  } else {
    item.append(el('span', entry.title), el('small', [entry.provider,
      entry.blocked ? 'Link blocked · not a safe public HTTPS address' : guideStatusLabels[entry.status],
      language].filter(Boolean).join(' · '), 'evidence'));
  }
  return item;
}

function guideList(entries) {
  const list = el('ul', undefined, 'guide-links');
  entries.forEach(entry => list.append(guideItem(entry)));
  return list;
}

function verifiedGuides(game, kind) {
  return guideEntries(game).filter(entry => entry.kind === kind && entry.href && entry.status === 'verified');
}

function guidesPanel(game) {
  const section = el('section', undefined, 'detail-block guides');
  section.append(el('h2', 'Game guides'));
  const entries = guideEntries(game);
  const usable = entries.filter(entry => entry.href && entry.status === 'verified');
  const catalog = entries.filter(entry => entry.href && entry.status === 'catalog-linked');
  section.append(el('p', usable.length
    ? 'Verified links to external guide sites. They open in a new tab. Recalbox content and cabinet controls on this page come first.'
    : catalog.length ? 'No reviewed guide links for this game yet. Catalog matches are listed below.'
      : 'No verified guide links for this game yet.', 'muted'));
  for (const [kind, label] of guideKinds) {
    const group = usable.filter(entry => entry.kind === kind);
    if (group.length) section.append(el('h3', label), guideList(group));
  }
  if (catalog.length) {
    const group = el('div', undefined, 'guide-catalog');
    group.append(el('h3', 'Catalog matches · not content-reviewed'),
      el('p', 'A public catalog links these pages to this title and platform. Nobody has reviewed the pages yet, '
        + 'so check that they fit this edition.', 'muted'), guideList(catalog));
    section.append(group);
  }
  const pending = entries.filter(entry => !entry.href);
  if (pending.length) {
    const details = el('details', undefined, 'guide-pending');
    details.append(el('summary', 'Unverified or unavailable links (' + pending.length + ')'),
      el('p', 'These are not opened from here until a link is verified.', 'muted'), guideList(pending));
    section.append(details);
  }
  return section;
}

function extraDetail(game, active) {
  if (active === 'controls') return controls(game);
  if (active === 'guides') return guidesPanel(game);
  if (active === 'overview') {
    const section = el('section', undefined, 'detail-block overview');
    section.append(el('h2', 'Overview'),
      el('p', game.description || 'No description in the cabinet catalog.', 'muted'));
    if (game.description && game.descriptionSource) section.append(el('small', game.descriptionSource, 'evidence'));
    if (game.artCredit) section.append(el('small', 'Artwork · ' + game.artCredit, 'evidence'));
    section.append(tips(game), game.nativeTips ? nativeDocument(game.nativeTips, 'Open Recalbox Tips & Tricks')
      : el('p', 'No approved Recalbox Tips & Tricks available.', 'muted'));
    const missing = [hasMoves(game) ? '' : 'special moves guide', hasManual(game) ? '' : 'manual'].filter(Boolean);
    if (missing.length) {
      section.append(el('p', 'No matched ' + missing.join(' or ') + ' available for this game yet.', 'muted availability'));
    }
    return section;
  }
  if (active === 'screenshots') {
    const section = el('section', undefined, 'detail-block');
    section.append(el('h2', game.screenshot ? 'Screenshots' : 'Gameplay video'));
    if (game.screenshot) {
      const shot = artwork({art: game.screenshot}, game.title + ' screenshot');
      shot.className = 'guide';
      shot.addEventListener('error', () => shot.replaceWith(el('p', 'Screenshot unavailable.', 'muted')));
      section.append(shot);
    }
    if (game.video) {
      const play = button('Load gameplay video', () => {
        const video = el('video');
        video.controls = true;
        video.preload = 'none';
        video.className = 'guide';
        video.setAttribute('aria-label', game.title + ' gameplay video');
        video.src = game.video;
        video.addEventListener('error', () => video.replaceWith(el('p', 'Video unavailable.', 'muted')));
        play.replaceWith(video);
        video.tabIndex = 0;
        video.focus();
      }, 'secondary');
      section.append(play);
    }
    return section;
  }
  const section = el('section', undefined, 'detail-block');
  if (active === 'moves') {
    section.append(el('h2', 'Special moves'));
    if (game.moves.length) {
      section.append(el('p', 'Exact archived FBNeo title and source legend. Commands await gameplay execution checks.', 'muted'),
        moveSearch(game));
    }
    if (game.guide) {
      section.append(el('p', 'Archived B154 FBNeo guide sample. Move commands are source-matched and await gameplay execution checks.', 'muted'));
      const guide = artwork({art: game.guide}, 'Archived sample of the cabinet special moves guide');
      guide.className = 'guide';
      section.append(guide);
      const full = el('a', 'Open full-size guide', 'secondary');
      full.href = game.guide;
      full.target = '_blank';
      full.rel = 'noopener';
      section.append(full);
    }
    const external = verifiedGuides(game, 'moves');
    if (external.length) section.append(el('h3', 'External move guides'), guideList(external));
    else if (!game.guide && !game.moves.length) section.append(el('p', 'No matched special moves guide available.', 'muted'));
  } else if (active === 'cheats' && game.cheats) {
    const cheat = game.cheats;
    section.append(el('h2', 'Cheats'),
      el('p', cheat.supplemental ? 'Reviewed supplemental cheats for the matched game edition.'
        : cheat.format ? 'Reviewed native instructions for the matched game edition.'
        : 'Offline fixture instructions for the matched game edition.', 'muted'),
      el('p', [cheat.system, cheat.emulator + ' ' + cheat.emulatorVersion,
        cheat.core + ' ' + cheat.coreVersion, cheat.region, cheat.revision].join(' · '), 'evidence'),
      el('p', 'Cheats can affect saves, save states, achievements, and high scores. Keep a separate backup before use.'));
    if (cheat.supplemental && /^\/cheat\/[0-9a-f]{32}$/.test(cheat.url)) {
      const download = el('a', 'Download reviewed cheat file', 'secondary');
      download.href = cheat.url;
      section.append(download);
    }
    if (cheat.menu) section.append(el('p', cheat.menu, 'evidence'));
    const steps = el('ol');
    for (const step of cheat.instructions) steps.append(el('li', step));
    const labels = el('ul');
    for (const label of cheat.labels) labels.append(el('li', label));
    section.append(steps, el('h3', 'Matched cheat entries'), labels,
      el('p', [cheat.format, cheat.source, cheat.release, cheat.provenance].filter(Boolean).join(' · '), 'evidence'));
  } else {
    section.append(el('h2', 'Manual'));
    if (game.nativeManual) section.append(nativeDocument(game.nativeManual, 'Open Recalbox manual (PDF)'));
    if (game.localManual) {
      const pdf = el('a', 'Open local PDF', 'secondary');
      pdf.href = game.localManual.url;
      pdf.target = '_blank';
      pdf.rel = 'noopener';
      const meta = game.localManual;
      section.append(pdf, el('p', [meta.edition, meta.source, meta.rights, meta.readability].join(' · '), 'evidence'));
    }
    if (game.manual) {
      const manual = el('a', game.manual[0], 'secondary');
      manual.href = game.manual[1];
      manual.target = '_blank';
      manual.rel = 'noopener noreferrer';
      section.append(manual, el('p', 'Arcade edition source. Exact ROM revision coverage is unconfirmed.', 'evidence'));
    }
    const external = verifiedGuides(game, 'manual');
    if (external.length) section.append(el('h3', 'External manuals'), guideList(external));
    else if (!game.manual && !game.localManual && !game.nativeManual) {
      section.append(el('p', 'No matched manual available.', 'muted'));
    }
  }
  return section;
}

async function detailPage(id, params, signal) {
  const [game, status] = await Promise.all([
    api('/api/games/' + id, {signal}), api('/api/status', {signal})
  ]);
  if (signal.aborted) return {};
  const content = document.createDocumentFragment();
  const banner = el('header', undefined, 'game-header');
  const copy = el('div', undefined, 'game-heading');
  const placeholder = el('span', undefined, 'game-art-placeholder');
  placeholder.setAttribute('aria-hidden', 'true');
  if (game.art) {
    const image = artwork(game);
    onArtworkError(image, game, () => image.replaceWith(placeholder));
    banner.append(image);
  } else {
    banner.append(placeholder);
  }
  copy.append(el('p', systemName(game.system), 'kicker'), el('h1', game.title));
  banner.append(copy);
  const metadata = [game.genre, game.year, Number.isInteger(game.playCount) ? count(game.playCount) + (home.savedNative ? ' saved plays' : ' plays') : '', game.players ? game.players + (game.players === 1 ? ' player' : ' players') : 'Players unknown',
    game.publisher, game.developer && game.developer !== game.publisher ? game.developer : ''].filter(Boolean);
  const actions = el('div', undefined, 'actions');
  const play = button('Play on Arcade', () => openLaunch(game), 'primary');
  const launchState = gameLaunchState(game, status);
  play.disabled = !launchReady(launchState);
  const reason = el('p', launchMessages[launchState] || 'Launch status unavailable.', 'evidence');
  reason.id = 'launch-reason-detail';
  if (play.disabled) play.setAttribute('aria-describedby', reason.id);
  actions.append(play);
  const favorite = favoriteButton(game, false);
  if (favorite) actions.append(favorite);
  if (game.lastPlayed) copy.append(el('p', 'Last played · ' + readableDate(game.lastPlayed), 'muted'));
  copy.append(el('p', metadata.join(' · '), 'muted'), actions, reason);
  const {tabs, links} = detailTabs(game);
  const panel = el('div', undefined, 'detail-panels');
  // Keep previously visited panels mounted so inputs and media survive navigation.
  const view = {game, path: gameURL(game), links, panel, panels: new Map(), scrolls: new Map()};
  selectDetailTab(view, params);
  const back = link('← Back to library', history.state?.library || browseURL({}), 'return');
  back.dataset.scroll = String(history.state?.libraryScroll || 0);
  content.append(back, banner, tabs, panel);
  return {content, view};
}

async function updatesPage(signal) {
  const content = el('section', undefined, 'application-updates');
  const details = el('div');
  const instructions = el('p');
  const controls = el('div');
  const feedback = el('p');
  feedback.setAttribute('role', 'status');
  let armedAction = '';
  let submitting = false;
  let watching = false;
  let watchUntil = 0;
  let requested;

  function showArm(arm) {
    const identity = arm ? JSON.stringify(arm) : '';
    if (identity === armedAction) return;
    armedAction = identity;
    controls.replaceChildren();
    if (!arm || !['install', 'rollback'].includes(arm.action)) return;
    const verb = arm.action === 'install' ? 'Install ' : 'Roll back to ';
    const form = el('form');
    const label = el('label', 'One-time code from the cabinet terminal ');
    const code = el('input');
    code.type = 'password';
    code.autocomplete = 'off';
    code.required = true;
    code.pattern = '[0-9a-f]{32}';
    label.append(code);
    const submit = el('button', verb + arm.target);
    submit.type = 'submit';
    form.append(el('p', 'Current release ' + arm.current), label, submit);
    form.addEventListener('submit', async event => {
      event.preventDefault();
      if (submitting) return;
      submitting = true;
      submit.disabled = true;
      requested = arm;
      watchUntil = Date.now() + 5 * 60 * 1000;
      const authorization = code.value;
      code.value = '';
      try {
        await api('/api/application-updates', {
          method: 'POST', signal, headers: {'Content-Type': 'application/json'},
          body: JSON.stringify({action: arm.action, code: authorization})
        });
        watching = true;
        feedback.textContent = 'Request accepted. Confirm the quiet menu in the cabinet terminal. The website may disconnect during the switch.';
        showArm(null);
      } catch (error) {
        if (signal.aborted) return;
        const errors = {
          authentication: 'The code was refused. Check the cabinet terminal.',
          'rate-limit': 'Too many attempts. Wait a minute and check the cabinet terminal.',
          'worker-unavailable': 'The update worker is unavailable. Check the cabinet terminal.'
        };
        feedback.textContent = errors[error.message] ||
          'Connection lost. Check the cabinet terminal before sending another request.';
        if (!errors[error.message]) watching = true;
      } finally {
        submitting = false;
        submit.disabled = false;
      }
    });
    controls.append(form);
  }
  const status = el('p');
  status.setAttribute('role', 'status');
  const phases = {
    idle: 'No local update activity reported.',
    staged: 'Verified by the local installer. Awaiting a local operator.',
    switching: 'The local installer is switching releases. The website may briefly disconnect.',
    trial: 'Trial running. The local operator must verify service health and confirm.',
    confirmed: 'The local operator confirmed this release.',
    restored: 'The previous release was restored.',
    unavailable: 'The local update status service is unavailable.'
  };
  const refresh = async (remaining = 30) => {
    if (signal.aborted) return;
    let retry = false;
    try {
      const update = await api('/api/application-updates', {signal, cache: 'no-store'});
      if (signal.aborted) return;
      details.replaceChildren(el('p', 'Current version: ' + (update.current || 'Unavailable')),
        el('p', 'Verified staged update: ' + (update.staged || 'None reported')));
      if (update.notes) details.append(el('h3', 'Release notes'), el('p', update.notes, 'update-notes'));
      instructions.textContent = 'Use the cabinet Settings page for installed application updates.';
      status.textContent = phases[update.status] || phases.unavailable;
      showArm(watching ? null : update.armed);
      if (watching && ((update.status === 'restored'
          && update.current === (requested.action === 'rollback' ? requested.target : requested.current))
          || (requested.action === 'install' && update.status === 'trial' && update.current === requested.target))) {
        feedback.textContent = update.status === 'trial'
          ? 'Website reconnected. Check application and LCD health before confirming in the terminal.'
          : 'Website reconnected after restoration. Verify application and LCD health.';
        watching = false;
      }
      retry = watching || Object.hasOwn(update, 'armed') || ['staged', 'switching', 'trial'].includes(update.status);
    } catch (error) {
      if (signal.aborted) return;
      showArm(null);
      if (watching && requested.action === 'rollback' && error.message === 'not-found') {
        status.textContent = 'The website responded without update status. Check the restored release in the cabinet terminal.';
        feedback.textContent = '';
        watching = false;
        return;
      }
      const willRetry = remaining > 0 || (watching && Date.now() < watchUntil);
      status.textContent = willRetry ? 'Website unavailable. Trying to reconnect…' : 'Website unavailable.';
      retry = true;
    }
    if (retry && (remaining > 0 || (watching && Date.now() < watchUntil))) {
      setTimeout(() => refresh(remaining - 1), 5000);
    }
  };
  content.append(el('h1', 'Settings'), el('h2', 'Application Updates'), status, details,
    instructions,
    controls, feedback,
    button('Refresh status', () => render()));
  await refresh();
  return content;
}

const sourceSettings = [
  // The path and 'manual' capability are unchanged for compatibility; only the label is renamed.
  ['/settings/manual-sources', 'Guide Sources', 'manual',
    'Recalbox owns native manual scraping. Manage supplemental searches in Guide Sources.'],
  ['/settings/cheat-sources', 'Cheat Sources', 'cheat',
    'Recalbox and RetroArch own native cheats. Manage supplemental searches in Cheat Sources.'],
];

function sourceSettingsPage([, title, , description]) {
  const section = el('section', undefined, 'provider-admin');
  const back = el('a', '← Settings');
  back.href = '/?view=settings';
  back.setAttribute('data-nav', '');
  section.append(back, el('h1', title), el('p', description),
    el('p', 'Viewing and editing saved source preferences require protected operator access.'));
  return section;
}

function addSourceSettings(content) {
  const links = el('nav', undefined, 'admin-actions');
  links.setAttribute('aria-label', 'Settings sections');
  for (const [path, title] of sourceSettings) {
    const link = el('a', title);
    link.href = path;
    links.append(link);
  }
  content.querySelector('h1').after(links);
}

// Exactly one primary navigation link is current: SPA links match path and
// view; the server-rendered /settings link matches only the settings views.
function navCurrent(href, pathname, view) {
  const url = new URL(href, 'http://local');
  if (pathname.startsWith('/game/')) return false;
  if (url.pathname === '/settings') return view === 'settings';
  return url.pathname === pathname && url.searchParams.get('view') === view;
}

let loadingTimer;
const loadingDelay = 250;

function errorPage(view, error, params) {
  const settings = view === 'settings';
  const missing = error.message === 'not-found';
  const onGame = location.pathname.startsWith('/game/');
  const title = settings ? 'Application Updates unavailable' : missing && onGame ? 'Game unavailable'
    : missing ? 'Page unavailable' : 'Library unavailable';
  const reason = missing && onGame ? 'This game is not in the current cabinet library. Recalbox may have removed or renamed it.'
    : missing ? 'This page is not in the current cabinet library.'
    : 'The cabinet did not respond. Check that it is switched on and connected, then try again.';
  const content = document.createDocumentFragment();
  const destination = onGame ? history.state?.library || browseURL({}) : '/';
  const atHome = location.pathname === '/' && !params.get('view');
  if (!atHome) {
    const back = link(onGame ? '← Back to library' : '← Home', destination, 'return');
    if (onGame) back.dataset.scroll = String(history.state?.libraryScroll || 0);
    content.append(back);
  }
  content.append(el('h1', title, 'page-title'), el('p', reason, 'muted error-reason'));
  // A missing game or page will not reappear on retry; only offer it for transient failures.
  if (!missing) content.append(button('Try again', () => render(true)));
  return content;
}

async function render(focus = false, scroll = 0) {
  const current = ++generation;
  detailView = undefined;
  request?.abort();
  request = new AbortController();
  const {signal} = request;
  const params = new URLSearchParams(location.search);
  const sources = sourceSettings.find(([path]) => path === location.pathname);
  const view = sources ? 'settings' : params.get('view');
  const detail = location.pathname.startsWith('/game/') ? location.pathname.slice(6) : '';
  query.value = params.get('q') || '';
  document.querySelectorAll('nav[aria-label="Library"] a').forEach(anchor => {
    if (navCurrent(anchor.href, location.pathname, view)) anchor.setAttribute('aria-current', 'page');
    else anchor.removeAttribute('aria-current');
  });
  main.setAttribute('aria-busy', 'true');
  // Dim stale content only when loading is noticeably slow, to discourage repeat taps.
  clearTimeout(loadingTimer);
  loadingTimer = setTimeout(() => {
    if (current === generation) main.classList.add('loading');
  }, loadingDelay);
  try {
    if (!home && view !== 'settings') {
      const result = await api('/api/home', {signal});
      if (current !== generation) return;
      home = result;
    }
    document.querySelector('#provider-admin-link').hidden = home?.providerAdmin !== true;
    let content, viewModel;
    if (detail) {
      ({content, view: viewModel} = await detailPage(detail, params, signal));
    } else if (sources) content = sourceSettingsPage(sources);
    else if (view === 'settings') {
      content = await updatesPage(signal);
      addSourceSettings(content);
    } else if (view === 'browse') content = await browsePage(params, signal);
    else if (['favorites', 'history', 'cabinet-favorites', 'browser-favorites'].includes(view)) content = await savedPage(view, params, signal);
    else content = await homePage(signal);
    if (current !== generation) return;
    const focusedLabel = document.activeElement instanceof HTMLSelectElement
      ? document.activeElement.parentElement.firstChild.textContent : '';
    detailView = viewModel;
    main.replaceChildren(content);
    if (detailView) revealTab(detailView.links.get(detailView.active));
    document.title = main.querySelector('h1').textContent + ' · Arcade Companion';
    if (focus) {
      main.focus();
      window.scrollTo(0, scroll);
    } else if (focusedLabel) {
      [...main.querySelectorAll('label')].find(label => label.firstChild.textContent === focusedLabel)
        ?.querySelector('select')?.focus();
    }
  } catch (error) {
    if (error.name === 'AbortError' || current !== generation) return;
    main.replaceChildren(errorPage(view, error, params));
    document.title = main.querySelector('h1').textContent + ' · Arcade Companion';
  } finally {
    if (current === generation) {
      clearTimeout(loadingTimer);
      main.classList.remove('loading');
      main.setAttribute('aria-busy', 'false');
    }
  }
}

function navigate(destination, focus = true, scroll = 0) {
  const target = new URL(destination, location.href);
  const inDetail = location.pathname.startsWith('/game/');
  const library = target.pathname.startsWith('/game/') ?
    (inDetail ? history.state?.library : location.pathname + location.search) : undefined;
  const libraryScroll = library ? (inDetail ? history.state?.libraryScroll : window.scrollY) : undefined;
  if (inDetail && target.pathname === location.pathname) {
    // Switching tabs on the same game replaces the entry: the URL stays
    // shareable and one Back returns to the library.
    history.replaceState({...history.state, library, libraryScroll}, '', target);
  } else {
    history.replaceState({...history.state, scroll: window.scrollY}, '', location.href);
    history.pushState({library, libraryScroll}, '', target);
  }
  if (!reuseDetailTab(undefined, focus)) render(focus, scroll);
}

function setupScraperTabs(panel) {
  const nav = document.querySelector('.scraper-tabs');
  const tabs = Array.from(nav.querySelectorAll('a'));
  const sections = Array.from(panel.querySelectorAll('[data-scraper-tabpanel]'));
  nav.setAttribute('role', 'tablist');
  for (const [index, tab] of tabs.entries()) {
    tab.setAttribute('role', 'tab');
    tab.setAttribute('aria-controls', sections[index].id);
    sections[index].setAttribute('role', 'tabpanel');
    sections[index].setAttribute('aria-labelledby', tab.id);
    sections[index].tabIndex = 0;
  }
  function select(index) {
    for (const [position, tab] of tabs.entries()) {
      const active = position === index;
      tab.setAttribute('aria-selected', String(active));
      tab.tabIndex = active ? 0 : -1;
      sections[position].hidden = !active;
    }
  }
  function activate(index) {
    history.replaceState(history.state, '', tabs[index].hash);
    select(index);
  }
  function fromLocation() {
    select(Math.max(0, tabs.findIndex(tab => tab.hash === location.hash)));
  }
  tabs.forEach((tab, index) => {
    tab.addEventListener('click', event => {
      event.preventDefault();
      activate(index);
    });
    tab.addEventListener('keydown', event => {
      const next = {
        ArrowLeft: (index + tabs.length - 1) % tabs.length,
        ArrowRight: (index + 1) % tabs.length,
        Home: 0,
        End: tabs.length - 1,
      }[event.key];
      if (next === undefined) return;
      event.preventDefault();
      activate(next);
      tabs[next].focus();
    });
  });
  panel.addEventListener('submit', event => {
    if (event.target.closest('#sources')) event.target.action += '#sources';
  });
  window.addEventListener('hashchange', fromLocation);
  fromLocation();
}

function watchScraperProgress(panel) {
  const status = document.querySelector('[data-scraper-refresh]');
  let timer;
  let pending = false;
  let delay = 6000;

  async function refresh() {
    if (pending || document.hidden) return;
    pending = true;
    try {
      const response = await fetch(panel.dataset.scraperProgress, {
        cache: 'no-store', signal: AbortSignal.timeout(4000),
      });
      if (response.status === 403) {
        status.textContent = 'Settings session ended. Refresh sources to sign in.';
        document.removeEventListener('visibilitychange', schedule);
        return;
      }
      if (!response.ok) throw new Error('progress unavailable');
      const markup = new DOMParser().parseFromString(await response.text(), 'text/html');
      const report = markup.querySelector('[data-progress-report]');
      if (!report) throw new Error('progress unavailable');
      for (const section of panel.querySelectorAll('[data-progress-part]')) {
        const next = report.querySelector(`[data-progress-part="${section.dataset.progressPart}"]`);
        if (!next) throw new Error('progress unavailable');
        if (section.innerHTML !== next.innerHTML) section.replaceChildren(...next.childNodes);
      }
      delay = 6000;
      status.textContent = '';
    } catch {
      delay = 18000;
      status.textContent = 'Progress refresh unavailable. Retrying while this page is visible.';
    } finally {
      pending = false;
    }
    schedule();
  }

  function schedule() {
    clearTimeout(timer);
    if (!document.hidden) timer = setTimeout(refresh, delay);
  }

  document.addEventListener('visibilitychange', schedule);
  schedule();
}

function startPage() {
  const panel = document.querySelector('[data-scraper-progress]');
  if (panel) {
    setupScraperTabs(panel);
    watchScraperProgress(panel);
    return;
  }
  if (document.body.classList.contains('settings-body')) return;

  document.addEventListener('click', event => {
    const anchor = event.target.closest('a[data-nav]');
    if (!anchor || event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
    event.preventDefault();
    navigate(anchor.href, true, Number(anchor.dataset.scroll || 0));
  });

  document.querySelector('#search').addEventListener('submit', event => {
    event.preventDefault();
    const params = new URLSearchParams(location.search);
    if (!(home?.generation || home?.savedNative) || !['favorites', 'history', 'cabinet-favorites'].includes(params.get('view'))) {
      params.set('view', 'browse');
    }
    params.set('q', query.value.trim());
    params.delete('page');
    navigate('/?' + params);
  });

  history.scrollRestoration = 'manual';
  window.addEventListener('popstate', () => {
    const scroll = history.state?.scroll;
    const focus = main.contains(document.activeElement);
    if (!reuseDetailTab(scroll, focus)) render(true, scroll || 0);
  });
  render();
}

startPage();
