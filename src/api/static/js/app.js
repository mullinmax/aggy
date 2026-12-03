// Aggy app views: dashboard (feed grid) and feed (articles + sources).
// Built on core.js (h/render/router) and the generated sdk.js.

'use strict';

const sdk = new AggySDK();

// ---------- state ----------
const PAGE_SIZE = 20;
let currentFeed = null;
let currentList = null; // the list being browsed in the list-detail view
let itemSkip = 0;
let lastItemBand = null; // sort-band of the last rendered item, for threshold dividers
// filter/sort state for the current feed; sources and postTypes: null means
// "everything" (no filter), an array means only those
const defaultFilters = () =>
  ({ sort: 'predicted', includeRead: false, postTypes: null, maxAge: 'all', sources: null,
    onlyDuplicates: false });
// Post types a feed can be filtered by, matching the API's post_types values.
// They overlap on purpose — an illustrated article is both an image post and
// a text post — so ticking boxes widens the view rather than slicing it up.
const POST_TYPES = ['image', 'video', 'link', 'text'];
let feedFilters = defaultFilters();
let feedSourceList = []; // sources of the current feed, for the filter panel
let selectedTemplate = null;
let editingSource = null;
let editingTemplate = null;
let onboardingContinue = false; // set when the user creates their very first feed

// ---------- boot ----------
document.addEventListener('DOMContentLoaded', async () => {
  const token = auth.token();
  if (!token) { location.href = '/login'; return; }
  sdk.setToken(token);

  try {
    const info = await sdk.authUserInfo();
    $('usernameDisplay').textContent = info.username;
  } catch {
    auth.clear();
    location.href = '/login';
    return;
  }

  bindControls();

  router
    .add('', showDashboard)
    .add('stats', showArticleStats)
    .add('tasks', showTasks)
    .add('feed/:hash', ({ hash }) => showFeed(hash))
    .add('feed/:hash/graph', ({ hash }) => showFeedGraph(hash))
    .add('feed/:hash/duplicates', ({ hash }) => showFeedDuplicates(hash))
    .add('list/:hash', ({ hash }) => showList(hash))
    .start();
});

function bindControls() {
  $('logoutBtn').onclick = () => { auth.clear(); location.href = '/login'; };
  $('newFeedBtn').onclick = () => showModal('createFeedModal');
  $('createFeedForm').onsubmit = handleCreateFeed;

  $('importBtn').onclick = openImportModal;
  $('importParseBtn').onclick = handleImportParse;
  $('importCopyScriptBtn').onclick = copyImportScript;
  $('importBackBtn').onclick = () => setImportStep('input');
  $('importCreateBtn').onclick = handleImportCreate;
  $('importSelectAll').onchange = (e) => {
    importState.candidates.forEach((c) => { if (!c.error) c.selected = e.target.checked; });
    renderImportCandidates();
  };
  $('importAssignApplyBtn').onclick = applyImportFeedToSelected;
  $('importNewFeedBtn').onclick = createImportFeed;
  $('importGroupFeedsBtn').onclick = createImportFeedsFromGroups;

  $('deleteFeedBtn').onclick = confirmDeleteFeed;
  $('renameFeedBtn').onclick = openRenameFeed;
  $('renameFeedForm').onsubmit = handleRenameFeed;
  $('manageSourcesBtn').onclick = () => switchFeedTab('sources');
  $('filterBtn').onclick = toggleFilterPanel;
  $('statsBtn').onclick = openStatsModal;
  $('graphBtn').onclick = () => {
    if (currentFeed) router.go(`feed/${currentFeed.feed_name_hash}/graph`);
  };
  $('duplicatesBtn').onclick = () => {
    if (currentFeed) router.go(`feed/${currentFeed.feed_name_hash}/duplicates`);
  };
  $('duplicatesRefreshBtn').onclick = () => {
    if (currentFeed) startDuplicateReview();
  };
  $('filterSort').onchange = (e) => { feedFilters.sort = e.target.value; onFiltersChanged(); };
  postTypeCheckboxes().forEach((box) => {
    box.onchange = () => {
      const picked = postTypeCheckboxes()
        .filter((b) => b.checked)
        .map((b) => b.dataset.postType);
      // every type ticked is the same view as none ticked; keep the state as
      // "no filter" so the request stays clean
      feedFilters.postTypes = picked.length === POST_TYPES.length ? null : picked;
      onFiltersChanged();
    };
  });
  $('filterDate').onchange = (e) => { feedFilters.maxAge = e.target.value; onFiltersChanged(); };
  $('filterIncludeRead').onchange = (e) => { feedFilters.includeRead = e.target.checked; onFiltersChanged(); };
  $('filterOnlyDuplicates').onchange = (e) => { feedFilters.onlyDuplicates = e.target.checked; onFiltersChanged(); };
  $('sourcesBackBtn').onclick = () => { itemSkip = 0; switchFeedTab('items'); loadFeedItems(); };
  $('loadMoreBtn').onclick = () => { itemSkip += PAGE_SIZE; loadFeedItems(); };

  $('addSourceBtn').onclick = openAddSourceModal;
  $('suggestedRefreshBtn').onclick = refreshSuggestions;
  $('srcOptTemplate').onclick = () => switchSourceTab('template');
  $('srcOptAnalyze').onclick = () => switchSourceTab('analyze');
  $('srcOptFeed').onclick = () => switchSourceTab('feed');
  $('addSourceBackBtn').onclick = sourceViewBack;
  $('analyzeForm').onsubmit = handleAddByUrl;
  $('analyzeBackBtn').onclick = resetAnalyzeTab;
  $('analyzeAddBtn').onclick = handleCreateAnalyzedSource;
  $('analyzeFeedBackBtn').onclick = resetAnalyzeTab;
  $('analyzeFeedAddBtn').onclick = handleAddDetectedFeed;
  $('templateSearch').oninput = debounce(searchTemplates, 300);
  $('templateBackBtn').onclick = clearTemplateSelection;
  $('templateAddBtn').onclick = handleCreateSourceFromTemplate;
  $('editSourceSaveBtn').onclick = handleUpdateSource;

  $('statsRefreshBtn').onclick = refreshArticleStats;

  $('createListForm').onsubmit = handleCreateList;
  $('listSaveBtn').onclick = handleListSave;
  $('deleteListBtn').onclick = confirmDeleteList;

  // stop gifs/videos/embeds when the reader closes: destroy the youtube
  // player first (halts audio, clears its timers), then empty the media host
  // to unload any <video>/iframe
  $('readerModal').addEventListener('close', () => {
    finishReaderOpen();
    destroyPlayersIn($('readerMedia'));
    render($('readerMedia'));
    render($('readerVotes'));
    updateGifPlayback();
  });

  // Closing the explanation drops the stream behind it. The fields land one at
  // a time over several seconds, and there is nothing left to paint them into.
  $('explainModal').addEventListener('close', stopExplaining);
  $('duplicatePickerModal').addEventListener('close', onDuplicatePickerClosed);
  $('duplicatePickerMerge').onclick = mergeSelectedDuplicates;
  $('duplicatePickerAnyTime').addEventListener('change', (e) => {
    if (duplicatePicker.item) openDuplicatePicker(duplicatePicker.item, { anyTime: e.target.checked });
  });
  $('readerModal').addEventListener('close', closeItemMenu);
  initReaderHeader();

  // infinite scroll: when the load-more button scrolls near the viewport,
  // click it automatically
  new IntersectionObserver((entries) => {
    const btn = $('loadMoreBtn');
    if (entries.some((en) => en.isIntersecting) && !btn.classList.contains('hidden')) btn.click();
  }, { rootMargin: '600px' }).observe($('loadMoreBtn'));

  setupAutoHideNav();
}

// Hide-on-scroll navbar: tuck it away when scrolling down, bring it back when
// scrolling up (and always show it near the very top). A small threshold keeps
// tiny/jittery scrolls from flickering it.
function setupAutoHideNav() {
  const nav = $('appNavbar');
  if (!nav) return;
  let lastY = window.scrollY;
  let ticking = false;
  const THRESHOLD = 8;
  const update = () => {
    ticking = false;
    const y = Math.max(0, window.scrollY);
    if (Math.abs(y - lastY) < THRESHOLD) return;
    // near the top, or scrolling up -> show; scrolling down past the bar -> hide
    const hide = y > nav.offsetHeight && y > lastY;
    nav.classList.toggle('-translate-y-full', hide);
    lastY = y;
  };
  window.addEventListener('scroll', () => {
    if (!ticking) { ticking = true; requestAnimationFrame(update); }
  }, { passive: true });
}

function setView(name) {
  $('viewDashboard').classList.toggle('hidden', name !== 'dashboard');
  $('viewFeed').classList.toggle('hidden', name !== 'feed');
  $('viewList').classList.toggle('hidden', name !== 'list');
  $('viewStats').classList.toggle('hidden', name !== 'stats');
  $('viewTasks').classList.toggle('hidden', name !== 'tasks');
  $('viewGraph').classList.toggle('hidden', name !== 'graph');
  $('viewDuplicates').classList.toggle('hidden', name !== 'duplicates');
  // never leave the navbar tucked away when switching views
  $('appNavbar')?.classList.remove('-translate-y-full');
}

// ---------- dashboard ----------
function showDashboard() {
  setView('dashboard');
  currentFeed = null;
  currentList = null;
  loadFeeds();
  loadLists();
}

// The lists section only appears once the user has at least one list; lists
// are created by bookmarking articles from a feed.
async function loadLists() {
  const section = $('listsSection');
  const grid = $('listGrid');
  try {
    const lists = await sdk.listList({});
    if (!lists.length) { section.classList.add('hidden'); return; }
    section.classList.remove('hidden');
    render(grid, lists.map(listCard));
  } catch {
    section.classList.add('hidden');
  }
}

async function loadFeeds() {
  const grid = $('feedGrid');
  render(grid, h('div', { class: 'col-span-full' }, spinner()));
  try {
    const feeds = await sdk.feedList();
    // the article-stats link only means something once a feed exists
    $('statsLinkFooter').classList.toggle('hidden', !feeds.length);
    if (!feeds.length) {
      render(grid, h('div', { class: 'col-span-full' }, onboardingWelcome()));
      return;
    }
    render(grid, feeds.map(feedCard));
  } catch (err) {
    $('statsLinkFooter').classList.add('hidden');
    render(grid, h('div', { class: 'col-span-full text-center py-16 text-base-content/50' }, 'Failed to load feeds'));
    toast(err.message, 'alert-error');
  }
}

// First-run onboarding shown in place of the feed grid when the user has no feeds.
function onboardingWelcome() {
  const step = (num, title, message, active) =>
    h('li', { class: 'flex gap-4 items-start' },
      h('div', {
        class: `badge ${active ? 'badge-primary' : 'badge-ghost'} badge-lg font-bold flex-shrink-0`,
      }, String(num)),
      h('div', {},
        h('div', { class: `font-semibold text-sm ${active ? '' : 'text-base-content/50'}` }, title),
        h('div', { class: 'text-xs text-base-content/60 mt-0.5' }, message)));

  return h('div', { class: 'card bg-base-200 border border-base-300 max-w-lg mx-auto mt-8' },
    h('div', { class: 'card-body' },
      h('p', { class: 'text-4xl mb-1' }, '\u{1F44B}'),
      h('h2', { class: 'card-title' }, 'Welcome to Aggy!'),
      h('p', { class: 'text-sm text-base-content/60 mb-4' },
        'Aggy pulls articles from sources you choose into feeds, then learns what you like as you vote. Getting set up takes three quick steps:'),
      h('ul', { class: 'flex flex-col gap-4 mb-5' },
        step(1, 'Create a feed', 'A feed is a topic bucket, like "Technology" or "Sports".', true),
        step(2, 'Add sources', 'Point the feed at websites via templates or RSS URLs.', false),
        step(3, 'Read & vote', 'Articles roll in; upvote and downvote to tune your ranking.', false)),
      h('div', { class: 'card-actions flex-col gap-2' },
        h('button', {
          class: 'btn btn-primary w-full',
          onclick: () => { onboardingContinue = true; showModal('createFeedModal'); $('newFeedName').focus(); },
        }, 'Create your first feed'),
        h('button', { class: 'btn btn-ghost btn-sm w-full', onclick: openImportModal },
          'or import your Reddit / YouTube / Bluesky subscriptions'))));
}

function feedCard(feed) {
  // summary line: unread count (or total when nothing's unread) + posts/day
  const stats = [];
  if (feed.feed_item_count != null) {
    if (feed.feed_unread_count) stats.push(`${feed.feed_unread_count} unread`);
    else stats.push(`${feed.feed_item_count} post${feed.feed_item_count === 1 ? '' : 's'}`);
    if (feed.feed_posts_per_day != null) stats.push(`~${feed.feed_posts_per_day}/day`);
  }
  return h('div', {
    class: 'card bg-base-200 border border-base-300 hover:border-primary transition-colors cursor-pointer',
    onclick: () => router.go(`feed/${feed.feed_name_hash}`),
  },
    h('div', { class: 'card-body p-3 gap-1' },
      h('h2', { class: 'font-semibold text-sm leading-snug line-clamp-2' }, feed.feed_name),
      stats.length ? h('div', { class: 'text-xs text-base-content/50 truncate' }, stats.join(' · ')) : null));
}

// Compact card for a saved list, mirroring the feed cards but visually
// distinct (a bookmark glyph + secondary hover accent).
function listCard(list) {
  const count = list.list_item_count ?? 0;
  return h('div', {
    class: 'card bg-base-200 border border-base-300 hover:border-secondary transition-colors cursor-pointer',
    onclick: () => router.go(`list/${list.list_name_hash}`),
  },
    h('div', { class: 'card-body p-3 gap-1' },
      h('h2', { class: 'font-semibold text-sm leading-snug line-clamp-2' }, list.list_name),
      h('div', { class: 'text-xs text-base-content/50 truncate' },
        `${count} item${count === 1 ? '' : 's'}`)));
}

async function handleCreateFeed(e) {
  e.preventDefault();
  const name = $('newFeedName').value.trim();
  if (!name) return;
  try {
    const feed = await sdk.feedCreate({ feed_name: name });
    closeModal('createFeedModal');
    $('newFeedName').value = '';
    toast(`Feed "${name}" created`);
    router.go(`feed/${feed.feed_name_hash}`);
  } catch (err) {
    toast(err.message, 'alert-error');
  }
}

function confirmDeleteFeed() {
  if (!currentFeed) return;
  confirmDialog({
    title: 'Delete Feed',
    message: `Are you sure you want to delete "${currentFeed.feed_name}"? This cannot be undone.`,
    action: 'Delete Feed',
    onConfirm: async () => {
      await sdk.feedDelete({ feed_name_hash: currentFeed.feed_name_hash });
      toast('Feed deleted');
      router.go('');
    },
  });
}

function openRenameFeed() {
  if (!currentFeed) return;
  $('renameFeedName').value = currentFeed.feed_name;
  showModal('renameFeedModal');
  $('renameFeedName').focus();
}

async function handleRenameFeed(e) {
  e.preventDefault();
  if (!currentFeed) return;
  const name = $('renameFeedName').value.trim();
  if (!name) return;
  if (name === currentFeed.feed_name) { closeModal('renameFeedModal'); return; }
  try {
    const feed = await sdk.feedRename({ feed_name_hash: currentFeed.feed_name_hash, new_name: name });
    closeModal('renameFeedModal');
    toast(`Feed renamed to "${name}"`);
    // the name_hash (and the feed's URL) changes on rename; drop the cached
    // feed and navigate to the new hash
    currentFeed = null;
    router.go(`feed/${feed.feed_name_hash}`);
  } catch (err) {
    toast(err.message, 'alert-error');
  }
}

// ---------- feed view ----------
async function showFeed(hash) {
  setView('feed');
  adoptFilterPanel('feedFilterHost');
  currentList = null; // leaving any list-detail context
  itemSkip = 0;
  render($('itemList'), spinner());
  // A prior feed may have left the load-more button visible; hide it now so the
  // infinite-scroll observer can't auto-click it (and load items with no feed
  // context) while we await feedGet below.
  $('loadMoreBtn').classList.add('hidden');

  if (!currentFeed || currentFeed.feed_name_hash !== hash) {
    feedFilters = defaultFilters();
    feedSourceList = [];
    $('filterPanel').classList.add('hidden');
    syncFilterControls();
  }

  if (!currentFeed || currentFeed.feed_name_hash !== hash) {
    try {
      currentFeed = await sdk.feedGet({ feed_name_hash: hash });
    } catch (err) {
      toast(err.message, 'alert-error');
      router.go('');
      return;
    }
  }

  $('feedTitle').textContent = currentFeed.feed_name;
  $('feedBreadcrumb').textContent = currentFeed.feed_name;

  // A scheduled retrain may be running already; light the indicator rather
  // than making the user open the panel to find out.
  checkTrainingOnFeedOpen(currentFeed.feed_name_hash);

  // Continue first-run onboarding: land the user on the next step (adding
  // a source) instead of an empty articles list.
  if (onboardingContinue) {
    onboardingContinue = false;
    switchFeedTab('sources');
    openAddSourceModal();
    toast('Feed created! Now add a source — search a template or paste an RSS URL.', 'alert-info');
    return;
  }

  switchFeedTab('items');
  loadFeedItems();
}

function switchFeedTab(tab) {
  $('tabItems').classList.toggle('hidden', tab !== 'items');
  $('tabSources').classList.toggle('hidden', tab !== 'sources');
  // The filter only applies to the article list; hide the button (and any
  // open panel) on the sources/settings tab.
  $('filterBtn').classList.toggle('hidden', tab !== 'items');
  // the graph is a view of the articles, so it belongs with them
  $('graphBtn').classList.toggle('hidden', tab !== 'items');
  // and so is the duplicate queue: it is about which articles you are shown
  $('duplicatesBtn').classList.toggle('hidden', tab !== 'items');
  if (tab !== 'items') $('filterPanel').classList.add('hidden');
  if (tab === 'sources') loadSources();
}

// ---------- list detail view ----------
// A list browses like a feed's article list, but with no recommendation
// engine: no sort/filter, model stats, predictions, or vote buttons — just
// the saved articles, newest-added first.
async function showList(hash) {
  setView('list');
  currentFeed = null; // no feed context: the reader won't record vote state
  render($('listItemList'), spinner());

  if (!currentList || currentList.list_name_hash !== hash) {
    try {
      currentList = await sdk.listGet({ list_name_hash: hash });
    } catch (err) {
      toast(err.message, 'alert-error');
      router.go('');
      return;
    }
  }

  $('listTitle').textContent = currentList.list_name;
  $('listBreadcrumb').textContent = currentList.list_name;
  loadListItems();
}

async function loadListItems() {
  const list = $('listItemList');
  render(list, spinner());
  try {
    const items = await sdk.listItems({ list_name_hash: currentList.list_name_hash });
    if (!items.length) {
      render(list, emptyState('\u{1F516}', 'This list is empty',
        'Save articles to this list from any feed with the bookmark button.'));
      return;
    }
    render(list);
    items.forEach((item) => list.append(itemCard(item, { listMode: true })));
  } catch (err) {
    render(list, h('div', { class: 'text-center py-16 text-base-content/50' }, 'Failed to load list'));
    toast(err.message, 'alert-error');
  }
}

function confirmDeleteList() {
  if (!currentList) return;
  confirmDialog({
    title: 'Delete List',
    message: `Delete "${currentList.list_name}"? The articles stay in their feeds; only the list is removed.`,
    action: 'Delete List',
    onConfirm: async () => {
      await sdk.listDelete({ list_name_hash: currentList.list_name_hash });
      currentList = null;
      toast('List deleted');
      router.go('');
    },
  });
}

// ---------- filters ----------
function postTypeCheckboxes() {
  return Array.from($('filterPostTypes').querySelectorAll('input[data-post-type]'));
}

function syncFilterControls() {
  $('filterSort').value = feedFilters.sort;
  $('filterDate').value = feedFilters.maxAge;
  $('filterIncludeRead').checked = feedFilters.includeRead;
  $('filterOnlyDuplicates').checked = feedFilters.onlyDuplicates;
  const types = feedFilters.postTypes; // null = every type
  postTypeCheckboxes().forEach((box) => {
    box.checked = types === null || types.includes(box.dataset.postType);
  });
}

function reloadItems() {
  itemSkip = 0;
  loadFeedItems();
}

// The filter panel is one set of controls over one piece of state, shown on
// whichever of the two screens is open. Which one has to reload is therefore
// decided here rather than by each handler.
function onFiltersChanged() {
  if (!$('viewGraph').classList.contains('hidden')) {
    loadFeedGraph();
    return;
  }
  reloadItems();
}

// Move the shared panel to the screen that is being shown. One element rather
// than two copies: a graph that filtered by its own controls would quietly
// drift out of step with the list it is a picture of.
function adoptFilterPanel(hostId) {
  const panel = $('filterPanel');
  const host = $(hostId);
  if (panel && host && panel.parentElement !== host) host.appendChild(panel);

  // The same control, honestly labelled for the screen it is on. In the list
  // it orders the articles; in the graph nothing is in an order, so all it
  // does is choose which ones get drawn — and a box marked "Sort by" over a
  // picture invites you to read the arrangement as the sort, which it never is.
  const label = $('filterSortLabel');
  if (label) {
    label.textContent = hostId === 'graphFilterHost' ? 'Show first' : 'Sort by';
  }
}

// Whether anything but the sort is currently hiding articles.
function isFiltered() {
  return feedFilters.postTypes !== null
    || feedFilters.sources !== null
    || feedFilters.maxAge !== 'all'
    || feedFilters.onlyDuplicates;
}

function clearFilters() {
  const sort = feedFilters.sort;
  const includeRead = feedFilters.includeRead;
  feedFilters = { ...defaultFilters(), sort, includeRead };
  syncFilterControls();
  renderFilterSources();
  onFiltersChanged();
}

async function toggleFilterPanel() {
  const panel = $('filterPanel');
  panel.classList.toggle('hidden');
  if (!panel.classList.contains('hidden') && !feedSourceList.length) {
    try {
      feedSourceList = await sdk.feedSources({ feed_name_hash: currentFeed.feed_name_hash });
    } catch { feedSourceList = []; }
    renderFilterSources();
  }
}

// Source checkboxes; all checked (sources: null) by default. Always read
// and re-render from feedFilters.sources so repeated toggles never work
// against a stale snapshot of the selection.
function renderFilterSources() {
  const selected = feedFilters.sources; // null = all
  // "Toggle all" checks/unchecks every source at once; only shown when the
  // feed has sources. Checked when all are selected (sources === null).
  const toggleAllLabel = $('filterSourcesToggleAllLabel');
  const toggleAll = $('filterSourcesToggleAll');
  if (toggleAllLabel && toggleAll) {
    toggleAllLabel.classList.toggle('hidden', !feedSourceList.length);
    toggleAll.checked = selected === null;
    toggleAll.onchange = (e) => {
      // Checking selects all (null); unchecking clears the selection.
      feedFilters.sources = e.target.checked ? null : [];
      renderFilterSources();
      reloadItems();
    };
  }
  render($('filterSources'),
    feedSourceList.length
      ? feedSourceList.map((s) =>
          h('label', { class: 'label cursor-pointer gap-1.5 py-0 px-2 border border-base-300 rounded-lg bg-base-100' },
            h('input', {
              type: 'checkbox', class: 'checkbox checkbox-xs checkbox-primary',
              checked: selected === null || selected.includes(s.source_name_hash),
              onchange: (e) => {
                const all = feedSourceList.map((x) => x.source_name_hash);
                let picked = feedFilters.sources === null ? all.slice() : feedFilters.sources.slice();
                if (e.target.checked) { if (!picked.includes(s.source_name_hash)) picked.push(s.source_name_hash); }
                else picked = picked.filter((hsh) => hsh !== s.source_name_hash);
                feedFilters.sources = picked.length === all.length ? null : picked;
                renderFilterSources();
                reloadItems();
              },
            }),
            h('span', {
              class: 'inline-block w-2 h-2 rounded-full',
              style: `background:${sourceColor(s.source_name, s.source_color)}`,
            }),
            h('span', { class: 'label-text text-xs' }, s.source_name)))
      : h('span', { class: 'text-xs text-base-content/40' }, 'No sources in this feed'));
}

// ---------- model training ----------
function formatMetric(v, digits = 3) {
  return v == null ? '—' : Number(v).toFixed(digits);
}

// Human labels for the backend model names.
const MODEL_LABELS = {
  random: 'Random guessing (baseline)',
  global_mean: 'Global mean (baseline)',
  source_mean: 'Source average',
  knn_embedding: 'Similar posts (kNN)',
  source_prior_knn: 'Source and author prior',
  ridge: 'Linear model (ridge)',
  logistic: 'Logistic regression',
  svr: 'Support vector regression',
  svr_prior_blend: 'SVR blended with source and author prior',
  random_forest: 'Random forest',
  gradient_boost: 'Gradient boosting',
  neural_net: 'Neural net (shallow)',
  deep_neural_net: 'Deep neural net',
};

const modelLabel = (name) => MODEL_LABELS[name] || name || '';

// What each phase of a run is actually doing, in the user's terms.
const TRAINING_PHASES = {
  loading: 'Reading your votes',
  evaluating: 'Testing models against your votes',
  training: 'Training the model',
  predicting: 'Scoring the articles in this feed',
};

// How often the training progress is re-read while a run is going.
const TRAINING_POLL_MS = 1500;

// A run outlives this screen: the poll keeps going while the modal is closed
// (and while the user is off browsing another feed), so the indicator on the
// stats button stays honest and the feed reloads itself when the new ranking
// lands.
let trainingTimer = null;
let trainingFeedHash = null;

function trainingDot(on) {
  const dot = $('statsTrainingDot');
  if (dot) dot.classList.toggle('hidden', !on);
}

function stopTrainingWatch() {
  if (trainingTimer) clearInterval(trainingTimer);
  trainingTimer = null;
  trainingFeedHash = null;
  trainingDot(false);
}

// Follow a run to its end. Safe to call whenever a run might be in flight —
// it replaces any watch on another feed and does nothing on a second call for
// the same one.
function watchTraining(feedHash) {
  if (trainingTimer && trainingFeedHash === feedHash) return;
  stopTrainingWatch();
  trainingFeedHash = feedHash;
  trainingDot(true);
  trainingTimer = setInterval(async () => {
    if (!currentFeed || currentFeed.feed_name_hash !== feedHash) { stopTrainingWatch(); return; }
    let status;
    try {
      status = await sdk.feedTrainingStatus({ feed_name_hash: feedHash });
    } catch {
      stopTrainingWatch(); // the feed went away, or the session did
      return;
    }
    const run = status.training;
    if (run && run.status === 'running') {
      if ($('statsModal').open) renderTrainingPanel(status);
      return;
    }
    stopTrainingWatch();
    if (run && run.status === 'error') {
      toast(`Training failed: ${run.error}`, 'alert-error');
    } else if (run) {
      toast(`Models retrained${status.trained_model ? ` — now using ${modelLabel(status.trained_model)}` : ''}`);
      // the ranking the feed is sorted by has just changed underneath it
      reloadItems();
    }
    if ($('statsModal').open) loadStats();
  }, TRAINING_POLL_MS);
}

// Called when a feed is opened: a scheduled retrain may already be running,
// and the indicator should show it without the user going looking.
async function checkTrainingOnFeedOpen(feedHash) {
  try {
    const status = await sdk.feedTrainingStatus({ feed_name_hash: feedHash });
    if (status.training && status.training.status === 'running') watchTraining(feedHash);
  } catch { /* not worth surfacing: the feed itself has already loaded */ }
}

// The block at the top of the stats modal: when the models were last built,
// how far behind the votes they are, and the progress of a run in flight.
function renderTrainingPanel(status) {
  const host = $('statsTraining');
  if (!host) return;
  const run = status.training;
  const running = !!run && run.status === 'running';
  // the button sits beside "Last trained", the line it changes, rather than
  // at the foot of the modal with the experiments panel in between
  const rerankBtn = h('button', {
    type: 'button',
    id: 'rerankBtn',
    class: 'btn btn-primary btn-sm shrink-0',
    onclick: handleRerank,
  }, running ? 'Training…' : 'Retrain now');
  rerankBtn.disabled = running;

  const lastTrained = status.last_trained_at
    ? h('span', { title: new Date(status.last_trained_at).toLocaleString() },
        `Last trained ${timeAgo(status.last_trained_at)}`)
    : h('span', {}, 'Not trained yet');

  const trainedOn = status.last_trained_at
    ? h('span', { class: 'text-base-content/60' },
        `${status.trained_model ? `${modelLabel(status.trained_model)} · ` : ''}`
        + `learned from ${status.trained_labels} vote${status.trained_labels === 1 ? '' : 's'}`)
    : null;

  const pending = status.votes_since_training;
  const pendingLine = pending > 0
    ? h('span', { class: 'text-warning' },
        `${pending} new vote${pending === 1 ? '' : 's'} since — retrain to use ${pending === 1 ? 'it' : 'them'}`)
    : h('span', { class: 'text-success' }, 'Up to date with your votes');

  // Progress is reported in steps: reading the votes, one per model
  // cross-validated (only when a comparison was asked for), the live model's
  // fit, then the scoring pass. The step
  // is fractional within a model, so the bar keeps moving through the slow
  // ones instead of sitting still for half a minute.
  const step = Math.min(Math.floor(run ? run.step : 0) + 1, run ? run.total_steps : 1);
  const elapsed = run && run.elapsed_seconds >= 1
    ? `${Math.round(run.elapsed_seconds)}s` : null;
  const progress = running
    ? h('div', { class: 'mt-2' },
        h('progress', {
          class: 'progress progress-primary w-full h-2',
          value: String(run.step), max: String(run.total_steps),
        }),
        h('div', { class: 'flex flex-wrap justify-between gap-2 text-xs mt-1' },
          h('span', {},
            TRAINING_PHASES[run.phase] || 'Training',
            run.model_name ? h('span', { class: 'font-medium' }, ` · ${modelLabel(run.model_name)}`) : null,
            // what it is doing inside this step: "fold 3 of 5", "scoring 4812
            // articles" — the long steps are otherwise indistinguishable from
            // a stall
            run.note ? h('span', { class: 'text-base-content/50' }, ` · ${run.note}`) : null),
          h('span', { class: 'text-base-content/50 whitespace-nowrap' },
            `step ${step} of ${run.total_steps}${elapsed ? ` · ${elapsed}` : ''}`)))
    : null;

  render(host,
    h('div', { class: 'rounded-lg border border-base-300 p-3 text-xs flex flex-col gap-1' },
      h('div', { class: 'flex flex-wrap items-center justify-between gap-2' },
        h('div', { class: 'flex flex-col gap-1 min-w-0 flex-1 basis-60' },
          h('div', { class: 'flex flex-wrap items-center gap-x-2 gap-y-1 font-medium' },
            lastTrained, trainedOn),
          pendingLine),
        rerankBtn),
      progress));
}

function renderStats(stats) {
  const votes = stats.up_votes + stats.down_votes + stats.neutral_votes;
  const row = (m) =>
    h('tr', { class: m.chosen ? 'bg-primary/10' : '' },
      h('td', { class: 'text-sm' },
        modelLabel(m.model_name),
        m.chosen ? h('span', { class: 'badge badge-primary badge-xs ml-2' }, 'in use') : null),
      h('td', { class: 'text-sm text-right' }, formatMetric(m.mae)),
      h('td', { class: 'text-sm text-right' }, formatMetric(m.rmse)),
      h('td', { class: 'text-sm text-right' },
        m.sign_accuracy == null ? '—' : `${Math.round(m.sign_accuracy * 100)}%`));

  render($('statsBody'),
    h('div', { id: 'statsTraining', class: 'mb-4' }),
    h('div', { class: 'stats stats-horizontal shadow-none border border-base-300 w-full mb-4' },
      h('div', { class: 'stat py-2' },
        h('div', { class: 'stat-title text-xs' }, 'Votes'),
        h('div', { class: 'stat-value text-lg' }, String(votes)),
        h('div', { class: 'stat-desc' }, `▲ ${stats.up_votes} · ● ${stats.neutral_votes} · ▼ ${stats.down_votes}`)),
      h('div', { class: 'stat py-2' },
        h('div', { class: 'stat-title text-xs' }, 'Articles ranked'),
        h('div', { class: 'stat-value text-lg' }, `${stats.predicted_items}/${stats.total_items}`))),
    stats.models.length
      ? h('div', { class: 'overflow-x-auto' },
          h('table', { class: 'table table-sm' },
            h('thead', {},
              h('tr', {},
                h('th', {}, 'Model'),
                h('th', { class: 'text-right', title: 'Mean absolute error (lower is better)' }, 'MAE'),
                h('th', { class: 'text-right', title: 'Root mean squared error (lower is better)' }, 'RMSE'),
                h('th', { class: 'text-right', title: 'How often the predicted vote direction matches yours' }, 'Direction'))),
            h('tbody', {}, stats.models.map(row))),
          h('p', { class: 'text-xs text-base-content/50 mt-2' },
            'Error figures are from the last time "Retrain now" compared the models. '
            + 'The model in use is also measured whenever a retrain switches to it. '
            + 'A blank row has not been compared yet.'))
      : h('p', { class: 'text-sm text-base-content/50' },
          'No model stats yet — vote on a few articles, then hit "Retrain now".'));

  renderTrainingPanel(stats);
}

async function loadStats() {
  try {
    const stats = await sdk.feedRankingStats({ feed_name_hash: currentFeed.feed_name_hash });
    renderStats(stats);
    if (stats.training && stats.training.status === 'running') {
      watchTraining(currentFeed.feed_name_hash);
    }
  } catch (err) {
    render($('statsBody'), h('p', { class: 'text-sm text-error' }, err.message));
  }
}

async function openStatsModal() {
  showModal('statsModal');
  render($('statsBody'), spinner());
  // the experiments panel is the account's, not the feed's, and reads its
  // own endpoint: neither waits on the other
  loadExperiments();
  await loadStats();
}

async function handleRerank() {
  const btn = $('rerankBtn');
  if (btn) {
    btn.disabled = true;
    btn.textContent = 'Training…';
  }
  try {
    // the run happens on the server; this returns as soon as it has started
    renderStats(await sdk.feedRerank({ feed_name_hash: currentFeed.feed_name_hash }));
    watchTraining(currentFeed.feed_name_hash);
  } catch (err) {
    toast(err.message, 'alert-error');
    // the panel may have been redrawn while the request was out
    const current = $('rerankBtn');
    if (current) {
      current.disabled = false;
      current.textContent = 'Retrain now';
    }
  }
}

// ---------- items ----------
let itemsRequestSeq = 0; // discards out-of-order responses

// Threshold dividers: as you scroll a ranked feed, mark where the model's
// verdict crosses a meaningful line so a run of cards reads as labeled bands.
//
// For the predicted sorts, votes live on a -1..1 scale (down / neutral / up),
// so the midpoints +0.5 and -0.5 split "more likely an upvote" from "more
// likely neutral" from "more likely a downvote". For the confidence sorts we
// split the 0..1 confidence range into thirds. Each `band` maps an item to a
// zone; `labels` gives the divider text shown when entering that zone from the
// one above it (the very first zone in view never gets a divider).
function predictionBand(item) {
  const s = item.item_predicted_score;
  if (s == null) return null;
  if (s >= 0.5) return 'up';
  if (s >= -0.5) return 'neutral';
  return 'down';
}

function confidenceBand(item) {
  const c = item.item_predicted_confidence;
  if (c == null) return null;
  if (c >= 2 / 3) return 'high';
  if (c >= 1 / 3) return 'mid';
  return 'low';
}

const SORT_BANDS = {
  predicted: {
    band: predictionBand,
    labels: {
      neutral: 'More likely neutral than an upvote',
      down: 'More likely a downvote than neutral',
    },
  },
  predicted_asc: {
    band: predictionBand,
    labels: {
      neutral: 'More likely neutral than a downvote',
      up: 'More likely an upvote than neutral',
    },
  },
  controversial: {
    band: confidenceBand,
    labels: {
      mid: 'Middle third — model moderately unsure',
      high: 'Least controversial — model most confident',
    },
  },
  confident: {
    band: confidenceBand,
    labels: {
      mid: 'Model moderately confident',
      low: 'Model least confident',
    },
  },
};

// Horizontal rule with a centered note, marking a threshold in the sort order.
function sortDivider(text) {
  return h('div', { class: 'flex items-center gap-3 my-1 text-xs text-base-content/40 select-none' },
    h('div', { class: 'flex-1 border-t border-base-300' }),
    h('span', { class: 'whitespace-nowrap uppercase tracking-wide' }, text),
    h('div', { class: 'flex-1 border-t border-base-300' }));
}

// Append `item`'s card to `list`, first inserting a threshold divider when the
// item's sort-band differs from the previous card's. `lastItemBand` carries the
// band across paginated loads so dividers land correctly on infinite scroll.
function appendItemWithDivider(list, item) {
  const cfg = SORT_BANDS[feedFilters.sort];
  if (cfg) {
    const band = cfg.band(item);
    if (band) {
      if (lastItemBand && band !== lastItemBand && cfg.labels[band]) {
        list.append(sortDivider(cfg.labels[band]));
      }
      lastItemBand = band;
    }
  }
  list.append(itemCard(item));
}

async function loadFeedItems() {
  // The infinite-scroll observer watches the load-more button for the whole
  // session, so it can fire while we're still awaiting feedGet in showFeed (or
  // after navigating away) — before currentFeed is set. Bail rather than throw
  // a "Cannot read properties of null (reading 'feed_name_hash')" the catch
  // below would surface as an error toast.
  if (!currentFeed) { $('loadMoreBtn').classList.add('hidden'); return; }

  const seq = ++itemsRequestSeq;
  const list = $('itemList');
  if (itemSkip === 0) { render(list, spinner()); lastItemBand = null; }
  // hide while loading so the infinite-scroll observer can't double-fire
  $('loadMoreBtn').classList.add('hidden');

  try {
    const items = await sdk.feedItems({
      feed_name_hash: currentFeed.feed_name_hash,
      skip: itemSkip,
      limit: PAGE_SIZE,
      sort: feedFilters.sort,
      include_read: feedFilters.includeRead,
      sources: feedFilters.sources === null ? null : feedFilters.sources.join(','),
      // an empty string is meaningful here: no post type ticked shows nothing
      post_types: feedFilters.postTypes === null ? null : feedFilters.postTypes.join(','),
      max_age: feedFilters.maxAge,
      only_duplicates: feedFilters.onlyDuplicates,
    });
    if (seq !== itemsRequestSeq) return; // a newer request superseded this one
    if (itemSkip === 0) render(list);

    if (!items.length && itemSkip === 0) {
      // "nothing here" and "nothing matches what you asked for" are different
      // problems; offering to add a source when the filter is doing the
      // hiding sends the user off in the wrong direction
      render(list, isFiltered()
        ? emptyState('\u{1F50D}', 'No articles match these filters',
            'Widen the post types, sources or date range to see more',
            h('button', { class: 'btn btn-ghost btn-sm', onclick: clearFilters }, 'Clear filters'))
        : emptyState('\u{1F4F0}', 'No articles yet',
            'Add some sources and articles will appear here once ingested',
            h('button', { class: 'btn btn-primary btn-sm', onclick: openAddSourceModal }, '+ Add Source')));
      $('loadMoreBtn').classList.add('hidden');
      return;
    }

    items.forEach((item) => appendItemWithDivider(list, item));
    $('loadMoreBtn').classList.toggle('hidden', items.length < PAGE_SIZE);
  } catch (err) {
    if (seq !== itemsRequestSeq) return;
    if (itemSkip === 0) render(list, h('div', { class: 'text-center py-16 text-base-content/50' }, 'Failed to load articles'));
    toast(err.message, 'alert-error');
  }
}

// Parse an item's (server-sanitized) content once to pull out the pieces the
// UI cares about: a usable image and whether it's reddit-style boilerplate.
function parseItemContent(item) {
  const root = document.createElement('div');
  root.innerHTML = item.item_content || '';
  const img = root.querySelector('img');
  const isReddit = Array.from(root.querySelectorAll('a'))
    .some((a) => a.textContent.trim() === '[comments]');
  return {
    root,
    isReddit,
    imageUrl: item.item_image_url || (img ? img.src : null),
    imageFromContent: !item.item_image_url && !!img,
  };
}

// Excerpts for reddit posts are mostly "submitted by /u/x [link] [comments]"
// noise — strip that so cards show real text or nothing.
function cleanExcerpt(item) {
  let text = (item.item_excerpt || '').replace(/\s+/g, ' ').trim();
  text = text.replace(/submitted by\s+\/u\/\S+.*$/i, '').trim();
  if (/^submitted by\b/i.test(text)) return '';
  return text;
}

// ---------- source colors ----------

// Mirrors SOURCE_COLORS in db/source.py: sources created before colors
// existed get a deterministic fallback from the same palette.
const SOURCE_COLOR_PALETTE = [
  '#ef5350', '#ec407a', '#ab47bc', '#7e57c2', '#5c6bc0', '#42a5f5', '#26c6da',
  '#26a69a', '#66bb6a', '#9ccc65', '#d4b106', '#ffa726', '#ff7043', '#8d6e63',
];

function sourceColor(name, stored) {
  if (stored) return stored;
  let hash = 0;
  for (const ch of String(name || '')) hash = (hash * 31 + ch.codePointAt(0)) >>> 0;
  return SOURCE_COLOR_PALETTE[hash % SOURCE_COLOR_PALETTE.length];
}

function sourceBadge(name, storedColor) {
  if (!name) return null;
  const color = sourceColor(name, storedColor);
  return h('span', {
    class: 'badge badge-outline badge-xs aggy-source-badge',
    style: `border-color:${color};color:${color}`,
    title: name,
  }, h('span', { class: 'truncate min-w-0' }, name));
}

// The same article often reaches a feed through several sources, under a
// different URL from each. The feed shows one of them -- whichever the model
// scores highest -- and this badge says how many others it stands for, opening
// them inline when tapped.
function duplicateBadge(item) {
  const count = item.item_duplicate_count || 0;
  const group = item.item_duplicate_group;
  if (!count || !group) return null;

  const panel = h('div', { class: 'hidden mt-1 w-full' });
  let loaded = false;

  const badge = h('button', {
    type: 'button',
    class: 'badge badge-ghost badge-xs text-base-content/50 hover:text-base-content',
    title: 'The same article from other sources',
    onclick: async (e) => {
      // the card itself opens the reader on click
      e.stopPropagation();
      const nowHidden = panel.classList.toggle('hidden');
      if (nowHidden || loaded) return;
      render(panel, spinner());
      try {
        const data = await sdk.feedItemDuplicates({
          feed_name_hash: currentFeed.feed_name_hash,
          group_hash: group,
        });
        // the shown copy is in the response so it can be marked rather than
        // guessed at; the others are what this badge is about
        render(panel, duplicateMemberLinks(data.members, { showShownMarker: true }));
        loaded = true;
      } catch (err) {
        render(panel, h('p', { class: 'text-xs text-error' }, err.message));
      }
    },
  }, `also in ${count} other source${count === 1 ? '' : 's'}`);

  return [badge, panel];
}

// ---------- related articles ----------

// Bumped whenever the reader moves to another article, so a slow "open this
// copy" lookup cannot swap the article out from under the one now on screen.
let readerDuplicateOpenToken = 0;

function duplicateMemberLinks(members, { showShownMarker = false } = {}) {
  return h('ul', { class: 'text-xs text-base-content/60 space-y-1' },
    members.map((m) => h('li', { class: 'flex items-center gap-2 min-w-0' },
      showShownMarker && h('span', { class: 'shrink-0 text-base-content/30' }, m.item_is_shown ? '●' : '○'),
      sourceBadge(m.item_source_name),
      h('a', {
        href: m.item_url, target: '_blank', rel: 'noopener noreferrer',
        class: 'link link-hover truncate min-w-0',
        onclick: (ev) => ev.stopPropagation(),
      }, m.item_title || m.item_url))));
}

// One entry in the related list: a thumbnail, the title, and how alike the
// two articles are. Tapping it opens that article in the reader, which is why
// the endpoint returns whole items rather than summaries.
function relatedCard(related) {
  const thumb = related.item_image_url
    ? h('img', {
        src: related.item_image_url, alt: '', loading: 'lazy',
        class: 'w-12 h-12 rounded object-cover bg-base-300 shrink-0',
        onerror: (e) => e.target.remove(),
      })
    : null;
  // A percentage reads as "how alike", which is what the number means here --
  // the raw cosine similarity would be precision nobody asked for.
  const pct = Math.round((related.item_similarity || 0) * 100);
  return h('button', {
    type: 'button',
    class: 'w-full text-left flex gap-2 p-2 rounded-lg hover:bg-base-300/60 transition-colors',
    onclick: () => { closeItemMenu(); openReader(related); },
  },
    thumb,
    h('div', { class: 'min-w-0 flex-1' },
      h('p', { class: 'text-xs font-medium line-clamp-2' }, related.item_title || related.item_url),
      h('div', { class: 'flex items-center gap-1.5 mt-1 min-w-0' },
        sourceBadge(related.item_source_name, related.item_source_color),
        h('span', { class: 'text-[10px] text-base-content/40 shrink-0' }, `${pct}% alike`))));
}

// A copy of this article from another source. The row opens that copy in the
// reader; the icon beside it goes straight to the original instead.
function duplicateReaderCard(duplicate) {
  const open = async () => {
    const token = ++readerDuplicateOpenToken;
    try {
      const full = await sdk.feedItem({
        feed_name_hash: currentFeed.feed_name_hash,
        item_url_hash: duplicate.item_hash,
      });
      if (token !== readerDuplicateOpenToken) return;
      closeItemMenu();
      openReader(full);
    } catch (err) {
      if (token === readerDuplicateOpenToken) toast(err.message, 'alert-error');
    }
  };
  return h('div', { class: 'flex items-center gap-1 rounded-lg hover:bg-base-300/60 transition-colors' },
    h('button', { type: 'button', class: 'flex-1 min-w-0 text-left p-2', onclick: open },
      h('p', { class: 'text-xs font-medium line-clamp-2' }, duplicate.item_title || duplicate.item_url),
      h('div', { class: 'flex items-center gap-1.5 mt-1 min-w-0' },
        sourceBadge(duplicate.item_source_name),
        h('span', { class: 'text-[10px] text-base-content/40 shrink-0' }, 'Same story'))),
    openLinkButton(duplicate.item_url, 'btn btn-ghost btn-xs btn-square text-base-content/60 mr-1'));
}

// What else in this feed is about the same thing as an article: its nearest
// neighbours, and the copies of it that other sources carried. Kept for the
// article last asked about, so the reader can fetch it on opening and the
// menu shows it without a wait, and reopening the menu does not ask again.
let relatedLookup = { key: null, promise: null };

function fetchRelated(item) {
  const key = `${currentFeed.feed_name_hash}:${item.item_hash}`;
  if (relatedLookup.key === key) return relatedLookup.promise;
  const relatedReq = sdk.feedRelatedItems({
    feed_name_hash: currentFeed.feed_name_hash,
    item_url_hash: item.item_hash,
    limit: 5,
  });
  const duplicateReq = item.item_duplicate_count && item.item_duplicate_group
    ? sdk.feedItemDuplicates({
      feed_name_hash: currentFeed.feed_name_hash,
      group_hash: item.item_duplicate_group,
    })
    : Promise.resolve({ members: [] });
  const promise = Promise.allSettled([relatedReq, duplicateReq]).then(([related, duplicates]) => {
    // the copies are a bonus beside the related list; only the list failing
    // is worth reporting
    if (related.status !== 'fulfilled') throw related.reason;
    return {
      related: related.value.related || [],
      duplicates: duplicates.status === 'fulfilled'
        ? (duplicates.value.members || []).filter((member) => !member.item_is_shown)
        : [],
    };
  });
  relatedLookup = { key, promise };
  // a failure is not worth remembering: the next look asks again
  promise.catch(() => { if (relatedLookup.promise === promise) relatedLookup = { key: null, promise: null }; });
  return promise;
}

function relatedSectionHeading(text) {
  return h('h3', { class: 'px-2 pt-2 pb-1 text-[11px] font-semibold text-base-content/50 uppercase tracking-wide' }, text);
}

// The "Related articles" page of the article menu. `settled` is called once
// the list is in, so the menu can fit itself around its final height.
async function fillRelatedPanel(host, item, settled) {
  render(host, h('div', { class: 'flex justify-center py-8' },
    h('span', { class: 'loading loading-spinner loading-sm text-base-content/40' })));
  let found;
  try {
    found = await fetchRelated(item);
  } catch (err) {
    render(host, h('p', { class: 'px-3 py-6 text-xs text-error text-center' }, err.message));
    settled();
    return;
  }
  const { related, duplicates } = found;
  if (!related.length && !duplicates.length) {
    // An article ingested minutes ago has not been linked into the similarity
    // graph yet, so say "not yet" rather than "none".
    render(host, h('p', { class: 'px-3 py-6 text-xs text-base-content/50 text-center' },
      'Nothing related in this feed yet.'));
    settled();
    return;
  }
  render(host,
    duplicates.length ? [
      relatedSectionHeading(`Same story from ${duplicates.length} other source${duplicates.length === 1 ? '' : 's'}`),
      duplicates.map(duplicateReaderCard),
    ] : null,
    related.length ? [
      relatedSectionHeading('Related in this feed'),
      related.map(relatedCard),
    ] : null);
  settled();
}

// "Open in new tab" icon (matches the modal close button's size/style),
// shown next to titles to open the source's original link.
function openInNewTabIcon() {
  const svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
  svg.setAttribute('viewBox', '0 0 24 24');
  svg.setAttribute('fill', 'none');
  svg.setAttribute('stroke', 'currentColor');
  svg.setAttribute('stroke-width', '1.8');
  svg.setAttribute('class', 'w-4 h-4');
  const path = document.createElementNS('http://www.w3.org/2000/svg', 'path');
  path.setAttribute('stroke-linecap', 'round');
  path.setAttribute('stroke-linejoin', 'round');
  path.setAttribute('d', 'M13.5 6H5.25A2.25 2.25 0 003 8.25v10.5A2.25 2.25 0 '
    + '005.25 21h10.5A2.25 2.25 0 0018 18.75V10.5m-10.5 6L21 3m0 0h-5.25M21 3v5.25');
  svg.appendChild(path);
  return svg;
}

// "Open original" button, shown next to titles.
// `itemHash`, when given, records the click as an open of that article: going
// out to the original is as much "looked at it" as opening the reader is.
function openLinkButton(url, cls = 'btn btn-ghost btn-xs btn-square text-base-content/60', itemHash = null) {
  if (!url) return null;
  return h('a', {
    class: cls, href: url, target: '_blank', rel: 'noopener', title: 'Open original',
    onclick: (e) => {
      e.stopPropagation();
      if (itemHash) recordItemOpen(itemHash, 'link');
    },
  }, openInNewTabIcon());
}

// ---------- media ----------

const isVideoFile = (url) => /\.(mp4|webm)(\?|$)/i.test(url || '');

// Video id for youtube watch/short/embed/youtu.be links, else null.
function youtubeId(url) {
  try {
    const u = new URL(url);
    const host = u.hostname.replace(/^www\.|^m\./, '');
    if (host === 'youtu.be') return u.pathname.slice(1).split('/')[0] || null;
    if (host === 'youtube.com' || host === 'youtube-nocookie.com') {
      if (u.pathname === '/watch') return u.searchParams.get('v');
      const m = u.pathname.match(/^\/(?:embed|shorts|live|v)\/([\w-]{6,})/);
      if (m) return m[1];
    }
  } catch { /* not a URL */ }
  return null;
}

// ---------- youtube player (Plyr + SponsorBlock) ----------

// Local sprite: Plyr's default iconUrl points at its CDN, which the app
// can't rely on (and shouldn't, being self-hosted). Ships in /static/vendor.
const PLYR_SPRITE_URL = '/static/vendor/plyr.svg';

// SponsorBlock categories auto-skipped by default: paid sponsors, unpaid
// self-promotion, and subscribe/like reminders — the extension's default
// "skip" set. Intro/outro/music are deliberately left alone.
const SPONSORBLOCK_CATEGORIES = ['sponsor', 'selfpromo', 'interaction'];
const SPONSORBLOCK_API = 'https://sponsor.ajay.app/api/skipSegments';

// Human-readable segment names for the countdown chip.
const SPONSOR_LABELS = {
  sponsor: 'sponsor',
  selfpromo: 'self promotion',
  interaction: 'interaction reminder',
};

// videoId -> Promise<[{start, end, category}]>. Cached for the page so many
// feed cards (or a revisit) don't re-hit the API, which asks not to be abused.
const sponsorCache = new Map();

function fetchSponsorSegments(videoId) {
  if (sponsorCache.has(videoId)) return sponsorCache.get(videoId);
  const cats = encodeURIComponent(JSON.stringify(SPONSORBLOCK_CATEGORIES));
  const url = `${SPONSORBLOCK_API}?videoID=${encodeURIComponent(videoId)}&categories=${cats}`;
  // 404 = "no segments for this video"; network errors -> behave as none.
  const p = fetch(url)
    .then((r) => (r.ok ? r.json() : []))
    .then((rows) => (Array.isArray(rows) ? rows : [])
      .map((row) => ({ start: row.segment[0], end: row.segment[1], category: row.category }))
      .filter((s) => Number.isFinite(s.start) && Number.isFinite(s.end) && s.end > s.start)
      .sort((a, b) => a.start - b.start))
    .catch(() => []);
  sponsorCache.set(videoId, p);
  return p;
}

// Fullscreen orientation: force landscape on the way in (so it rotates even
// when the phone's auto-rotate is off), release it again on the way out.
// Best-effort — the Screen Orientation API isn't everywhere and lock() only
// works while fullscreen; on iOS the native video fullscreen handles rotation.
function lockLandscape() {
  try { screen.orientation?.lock?.('landscape')?.catch?.(() => {}); } catch { /* unsupported */ }
}
function unlockOrientation() {
  try { screen.orientation?.unlock?.(); } catch { /* unsupported */ }
}

// Only build the real player when a card nears the viewport, mirroring the
// old loading="lazy" iframes so a feed full of videos doesn't spin up dozens
// of players at once.
const ytPlayerObserver = new IntersectionObserver((entries) => {
  for (const entry of entries) {
    if (!entry.isIntersecting) continue;
    ytPlayerObserver.unobserve(entry.target);
    initYouTubePlayer(entry.target);
  }
}, { rootMargin: '300px' });

// A YouTube video id -> placeholder element that upgrades itself into a full
// Plyr player (skip buttons, real fullscreen, SponsorBlock) once on screen.
function youtubeEmbed(id) {
  const wrap = h('div', {
    class: 'aggy-player relative w-full',
    // in the feed the card opens the reader on click; player clicks are its own
    onclick: (e) => e.stopPropagation(),
  });
  wrap.dataset.videoId = id;
  // 16:9 poster + play glyph so the box isn't blank (and doesn't shift)
  // before the player initialises. Plyr provides its own ratio afterwards.
  wrap.append(
    h('div', { class: 'aspect-video w-full bg-black relative overflow-hidden' },
      h('img', {
        class: 'absolute inset-0 w-full h-full object-cover',
        src: `https://i.ytimg.com/vi/${id}/hqdefault.jpg`, alt: '', loading: 'lazy',
        onerror: (e) => e.target.remove(),
      }),
      h('div', { class: 'absolute inset-0 grid place-items-center pointer-events-none' },
        h('div', { class: 'aggy-play-badge' }))));
  ytPlayerObserver.observe(wrap);
  return wrap;
}

function initYouTubePlayer(wrap) {
  if (wrap._plyr) return;
  const id = wrap.dataset.videoId;
  const embed = h('div', { 'data-plyr-provider': 'youtube', 'data-plyr-embed-id': id });
  render(wrap, embed); // drop the poster, hand the box to Plyr

  // library missing (offline shell without vendor JS): plain nocookie iframe
  if (typeof Plyr === 'undefined') {
    render(wrap, h('div', { class: 'aspect-video w-full' },
      h('iframe', {
        class: 'w-full h-full', src: `https://www.youtube-nocookie.com/embed/${id}`,
        title: 'YouTube video player', loading: 'lazy', allowfullscreen: true,
        allow: 'accelerometer; encrypted-media; gyroscope; picture-in-picture',
      })));
    return;
  }

  const player = new Plyr(embed, {
    iconUrl: PLYR_SPRITE_URL,
    controls: ['play-large', 'rewind', 'play', 'fast-forward', 'progress',
      'current-time', 'mute', 'volume', 'settings', 'fullscreen'],
    settings: ['quality', 'speed'],
    ratio: '16:9',
    youtube: { noCookie: true, rel: 0, modestbranding: 1, playsinline: 1 },
    fullscreen: { enabled: true, iosNative: true },
    storage: { enabled: false },
  });
  wrap._plyr = player;
  player.on('ready', () => setupPlayerOverlays(player, id));
}

// SponsorBlock auto-skip + fullscreen skip zones, both living inside Plyr's
// container so they show (and rotate) in fullscreen too.
function setupPlayerOverlays(player, id) {
  const container = player.elements.container;

  // Force landscape in fullscreen, release it on the way out, and flag the
  // container so the tap-to-skip zones only arm while fullscreen.
  player.on('enterfullscreen', () => { container.classList.add('aggy-fs'); lockLandscape(); });
  player.on('exitfullscreen', () => { container.classList.remove('aggy-fs'); unlockOrientation(); });

  // --- SponsorBlock ---------------------------------------------------------
  // Segments load on first play so idle feed cards don't hit the API. Each is
  // skipped only after a 5s countdown the viewer can cancel by tapping.
  let segments = null;
  const cancelled = new Set(); // segments the viewer chose to keep
  const loadSegments = () => {
    if (segments !== null) return;
    segments = []; // guard against a second fetch while the first is in flight
    fetchSponsorSegments(id).then((s) => { segments = s; });
  };
  player.on('playing', loadSegments);

  // Countdown chip: appears ~5s before a skip, tap to cancel that skip.
  let chipSeg = null;
  const chipText = h('span', {});
  const chip = h('button', {
    type: 'button', class: 'aggy-sb-chip hidden', title: 'Tap to cancel the skip',
    onclick: (e) => { e.stopPropagation(); if (chipSeg) cancelled.add(chipSeg); hideChip(); },
  }, chipText, h('span', { class: 'aggy-sb-chip-hint' }, 'tap to cancel'));
  const showChip = (seg, secs) => {
    chipSeg = seg;
    const label = SPONSOR_LABELS[seg.category] || seg.category;
    chipText.textContent = `Skipping ${label} in ${secs}s`;
    chip.classList.remove('hidden');
  };
  const hideChip = () => { chipSeg = null; chip.classList.add('hidden'); };

  player.on('timeupdate', () => {
    if (!segments || !segments.length) return hideChip();
    const t = player.currentTime;
    let upcoming = null;
    for (const seg of segments) {
      if (seg.end - 0.15 <= t) continue;   // already behind us
      if (cancelled.has(seg)) continue;    // viewer opted to keep it
      if (t >= seg.start) {                // inside the segment -> skip now
        player.currentTime = seg.end;
        return hideChip();
      }
      upcoming = seg;                       // first still-pending segment ahead
      break;
    }
    if (upcoming && upcoming.start - t <= 5) showChip(upcoming, Math.max(1, Math.ceil(upcoming.start - t)));
    else hideChip();
  });

  // --- Tap-to-skip zones (fullscreen only) ---------------------------------
  // Left/right edges rewind/forward; they clear the bottom control bar and
  // leave the centre free so play/pause and the controls still work.
  const seek = player.config?.seekTime || 10;
  const tapZone = (side, action) => h('button', {
    type: 'button', class: `aggy-tap aggy-tap-${side}`,
    'aria-label': side === 'left' ? `Rewind ${seek} seconds` : `Forward ${seek} seconds`,
    onclick: (e) => { e.stopPropagation(); action(); flashTap(e.currentTarget); },
  }, h('span', { class: 'aggy-tap-icon' }, side === 'left' ? `« ${seek}` : `${seek} »`));

  container.append(
    tapZone('left', () => player.rewind()),
    tapZone('right', () => player.forward()),
    chip);
}

// Briefly flash a tap zone's label so a skip tap gives visible feedback.
function flashTap(el) {
  el.classList.remove('aggy-tap-active');
  void el.offsetWidth; // restart the animation
  el.classList.add('aggy-tap-active');
}

// Destroy any players inside a host (stops audio, clears timers) before it's
// emptied — used when the reader modal closes.
function destroyPlayersIn(host) {
  host.querySelectorAll('.aggy-player').forEach((wrap) => {
    ytPlayerObserver.unobserve(wrap);
    if (wrap._plyr) { try { wrap._plyr.destroy(); } catch { /* already gone */ } wrap._plyr = null; }
  });
  host.querySelectorAll('.aggy-stream').forEach(destroyStream);
}

// Release an hls.js instance: it keeps a worker and a buffer of downloaded
// segments alive, which outlast the `video` element it was feeding.
function destroyStream(wrap) {
  if (!wrap._hls) return;
  try { wrap._hls.destroy(); } catch { /* already gone */ }
  wrap._hls = null;
}

// Gif playback policy: pause everything offscreen, and of the gifs on
// screen play only the topmost fully-visible one, so a feed full of gifs
// doesn't churn bandwidth and CPU or fight for attention.
const gifRatios = new Map(); // gif <video> -> latest intersection ratio

function updateGifPlayback() {
  // gifs in an open reader modal take priority over the feed behind it
  const readerOpen = Array.from(gifRatios.keys())
    .some((v) => v.isConnected && v.closest('dialog[open]'));
  let playing = null;
  for (const [video, ratio] of gifRatios) {
    if (!video.isConnected) { gifRatios.delete(video); continue; }
    if (readerOpen && !video.closest('dialog[open]')) continue;
    if (ratio < 0.98) continue; // fully visible only
    const top = video.getBoundingClientRect().top;
    if (!playing || top < playing.top) playing = { video, top };
  }
  // nothing fully visible (e.g. mid-scroll between gifs): fall back to the
  // most-visible one so playback doesn't stall
  if (!playing) {
    for (const [video, ratio] of gifRatios) {
      if (readerOpen && !video.closest('dialog[open]')) continue;
      if (ratio > 0.5 && (!playing || ratio > playing.ratio)) playing = { video, ratio };
    }
  }
  gifRatios.forEach((_, video) => {
    if (playing && video === playing.video) video.play().catch(() => {});
    else video.pause();
  });
}

const gifVisibility = new IntersectionObserver((entries) => {
  entries.forEach((en) => gifRatios.set(en.target, en.intersectionRatio));
  updateGifPlayback();
}, { threshold: [0, 0.25, 0.5, 0.75, 0.98, 1] });

// Which gif is "topmost" can change while scrolling without crossing an
// intersection threshold; re-evaluate on scroll (rAF-throttled).
let gifScrollTick = false;
document.addEventListener('scroll', () => {
  if (gifScrollTick || !gifRatios.size) return;
  gifScrollTick = true;
  requestAnimationFrame(() => { gifScrollTick = false; updateGifPlayback(); });
}, { passive: true, capture: true });

// Preview card for a "link" media entry: a reddit post that points off-site.
// Clicking opens the destination directly (stopPropagation) rather than the
// reader, and it surfaces a link that would otherwise stay buried in the post.
function linkCard(m) {
  let host = m.domain || '';
  if (!host) { try { host = new URL(m.url).hostname.replace(/^www\./, ''); } catch { /* leave blank */ } }
  return h('a', {
    class: 'flex items-stretch gap-3 bg-base-100 hover:bg-base-300 transition-colors',
    href: m.url, target: '_blank', rel: 'noopener',
    onclick: (e) => e.stopPropagation(),
  },
    m.poster
      ? h('img', {
          src: m.poster, alt: '', loading: 'lazy',
          class: 'w-24 sm:w-32 flex-none object-cover bg-base-300',
          onerror: (e) => e.target.remove(),
        })
      : null,
    h('div', { class: 'flex flex-col justify-center gap-1 min-w-0 py-3 px-3' },
      h('div', { class: 'flex items-center gap-1.5 text-xs font-medium text-base-content/60' },
        openInNewTabIcon(), h('span', { class: 'truncate' }, host || 'External link')),
      h('div', { class: 'text-sm text-primary break-all line-clamp-2' }, m.url)));
}

// Video-site items keep no playable URL: the ones sites hand out are signed
// and expire within hours, so one stored at ingest time would already be dead.
// The thumbnail stands in until the viewer presses play, and only then does
// the API resolve a stream that plays straight from the origin.
//
// Everything here has a way to fail politely. A site can refuse the lookup, a
// thumbnail can 404, a resolved stream can be region-locked or in a format
// this browser won't take — and in each case the frame steps down to the next
// best thing it has (another thumbnail, a compact play strip, a link to the
// page) rather than leaving a dead play button on an empty grey box.
function streamPlayer(m, item) {
  const pageUrl = m.url || (item && item.item_url) || null;
  // thumbnails to try, best first: the media entry's own poster, then the
  // item's picture, which a re-scrape may have filled in later
  const posters = [m.poster, item && item.item_image_url].filter(Boolean);
  const wrap = h('div', { class: 'relative w-full' });
  wrap.classList.add('aggy-stream');

  const openOnSiteLink = (label) =>
    pageUrl
      ? h('a', {
          class: 'flex items-center gap-1.5 bg-base-100 hover:bg-base-300 '
            + 'text-xs text-primary px-3 py-2',
          href: pageUrl, target: '_blank', rel: 'noopener',
          onclick: (e) => e.stopPropagation(),
        }, openInNewTabIcon(), h('span', { class: 'truncate' }, label))
      : null;

  // Last-resort preview: one line with a play glyph. No poster to show, so
  // showing a 16:9 grey rectangle would only take up the screen a card's
  // title and link could use.
  const playStrip = () =>
    h('div', { class: 'flex items-center gap-2 bg-base-100 px-3 py-2 text-sm' },
      h('span', { class: 'aggy-play-badge aggy-play-badge-sm' }),
      h('span', {}, 'Play video'));

  // The poster, stepping through the candidates as they fail. A video site
  // signs its thumbnails and refuses them to pages it doesn't know, exactly
  // as it does its streams, so a picture that won't load direct is worth one
  // more ask: the API finds one that works and serves it from here.
  let askedForAPicture = false;
  const posterFrame = () => {
    let index = 0;
    const img = h('img', {
      class: 'absolute inset-0 w-full h-full object-cover',
      src: posters[0], alt: '', loading: 'lazy',
      onerror: async (e) => {
        index += 1;
        if (index < posters.length) { e.target.src = posters[index]; return; }
        if (!askedForAPicture && item && item.item_hash) {
          askedForAPicture = true;
          try {
            const found = await sdk.itemThumbnail({ item_url_hash: item.item_hash });
            if (found && found.url) {
              // the player's own poster too, so pressing play doesn't go blank
              posters.unshift(found.url);
              e.target.src = found.url;
              return;
            }
          } catch { /* no picture to be had: fall through to the step down */ }
        }
        posterFailed = true; // out of thumbnails: step the frame down
        paint();
      },
    });
    return h('div', { class: 'aspect-video w-full bg-base-300 relative overflow-hidden' },
      img,
      h('div', { class: 'absolute inset-0 grid place-items-center pointer-events-none' },
        h('div', { class: 'aggy-play-badge' })));
  };

  // How far the frame has had to step down: a thumbnail if one loads, else a
  // one-line play strip, and with no thumbnail *and* nothing playable, just
  // the link — which the card's own title sits above.
  let posterFailed = !posters.length;
  let failLabel = null;

  const paint = () => {
    const preview = posterFailed
      ? (failLabel ? null : playStrip())
      : posterFrame();
    render(wrap, preview, failLabel ? openOnSiteLink(failLabel) : null);
  };

  // Nothing playable here: offer the page itself rather than a play button
  // that does nothing.
  const showUnplayable = (label) => {
    failLabel = label;
    destroyStream(wrap);
    wrap.onclick = null;
    wrap.classList.remove('cursor-pointer');
    paint();
  };

  wrap.classList.add('cursor-pointer');
  paint();

  // Play a resolved stream, once directly and, if the site turns the browser
  // away, once more through the API. The second route is slower and costs the
  // server bandwidth, so it is a fallback rather than the way in.
  const play = async (stream, viaProxy) => {
    const source = viaProxy ? { ...stream, url: stream.proxy_url } : stream;
    let handled = false; // a failing stream fires `error` more than once
    const video = h('video', {
      class: 'w-full aspect-video bg-black',
      poster: stream.poster || posters[0] || null,
      controls: true, playsinline: true,
      onclick: (ev) => ev.stopPropagation(),
      // The API found a stream, but the browser still has to fetch it from
      // the site, and that is its own request with its own ways to fail.
      onerror: (ev) => {
        if (handled) return;
        handled = true;
        const label = playbackFailureLabel(ev.target, source, viaProxy);
        if (!viaProxy && stream.proxy_url) {
          play(stream, true).catch((err) => showUnplayable(streamFailureLabel(err)));
          return;
        }
        showUnplayable(label);
      },
    });
    destroyStream(wrap);
    wrap._hls = await attachStream(video, source);
    wrap._playing = true;
    wrap.classList.remove('cursor-pointer');
    render(wrap, video);
    video.play().catch(() => { /* autoplay blocked: the controls are there */ });
  };

  wrap.onclick = async (e) => {
    e.stopPropagation(); // don't open the reader behind the player
    if (wrap._loading || wrap._playing) return;
    wrap._loading = true;
    render(wrap, h('div', { class: 'aspect-video w-full grid place-items-center' }, spinner()));
    try {
      const stream = await sdk.itemStreamUrl({ item_url_hash: item && item.item_hash });
      await play(stream, false);
    } catch (err) {
      // Not every item has a rendition a browser can play, and a site can
      // simply refuse the lookup. Say which of those it was when the API told
      // us — a bare "can't play here" leaves nothing to act on. A gateway
      // error in front of the API carries no message of its own, so that one
      // keeps the generic wording.
      showUnplayable(streamFailureLabel(err));
      console.warn('stream playback failed', err);
    } finally {
      wrap._loading = false;
    }
  };
  return wrap;
}

// The one line shown in place of the player when nothing can be played.
// Keeps the reason short enough for a card, and always offers the page.
function streamFailureLabel(err) {
  const reason = (err && err.message) || '';
  // the SDK's fallback message when the response body was not the API's own
  // JSON — i.e. something between the browser and the API answered instead
  const isGatewayError = /^Request failed \(\d+\)$/.test(reason);
  if (!reason || isGatewayError) return "Can't play here — open on the site";
  const trimmed = reason.length > 90 ? `${reason.slice(0, 89)}…` : reason;
  return `${trimmed} — open on the site`;
}

// Why the browser could not play a stream the API resolved. The three cases
// are worth telling apart because only one of them is about the video itself:
// a site can hand this server a URL that the *viewer* is then refused (signed
// URLs are often pinned to whoever asked for them), the page can be blocked
// from loading it at all, or the format can genuinely be one this browser
// does not have.
const MEDIA_ERRORS = {
  1: 'Playback was stopped',
  2: "The stream would not load from the site",
  3: "This video's format can't be decoded here",
  4: 'The site refused the stream',
};

function playbackFailureLabel(video, stream, viaProxy) {
  const error = video && video.error;
  const label = (error && MEDIA_ERRORS[error.code]) || "Can't play here";
  // Everything needed to tell the three apart, in one line, since the card
  // has room for a sentence and not for a diagnosis.
  let origin = null;
  try { const parsed = new URL(stream.url); origin = `${parsed.protocol}//${parsed.hostname}`; }
  catch { /* the label matters more than the diagnosis */ }
  console.warn('playback failed', {
    code: error && error.code,
    message: error && error.message,
    hls: !!(stream && stream.is_hls),
    origin, // the URL itself is a signed credential; its shape is the useful part
    page: location.protocol,
    // which route this was: a direct failure is about to be retried through
    // the API, a proxied one has already been
    route: viaProxy ? 'proxied' : 'direct',
  });
  return `${label} — open on the site`;
}

// A page served over https cannot load media over http: the browser blocks it
// before the request is made. Sites that answer on both get upgraded rather
// than failing for a reason nobody can see from the card.
function secureStreamUrl(url) {
  if (location.protocol !== 'https:' || !url.startsWith('http://')) return url;
  console.warn('upgrading an insecure stream URL to https', new URL(url).hostname);
  return `https://${url.slice('http://'.length)}`;
}

// ---------- HLS ----------

// Sites increasingly publish only adaptive streams, which a bare `video` tag
// plays on Safari and nowhere else. hls.js fills that gap; it is loaded the
// first time a stream actually needs it rather than shipped with every page,
// since most media in a feed is a plain file.
const HLS_SCRIPT_URL = '/static/vendor/hls.light.min.js';
let hlsScript = null;

function loadHls() {
  if (window.Hls) return Promise.resolve(window.Hls);
  if (!hlsScript) {
    hlsScript = new Promise((resolve, reject) => {
      const script = document.createElement('script');
      script.src = HLS_SCRIPT_URL;
      script.onload = () => resolve(window.Hls);
      script.onerror = () => {
        hlsScript = null; // a later attempt may succeed (offline shell, flaky net)
        reject(new Error('The video player could not be loaded'));
      };
      document.head.append(script);
    });
  }
  return hlsScript;
}

// Point a `video` element at a resolved stream. Returns the hls.js instance
// when one was needed, so the caller can tear it down with the player.
async function attachStream(video, stream) {
  const url = secureStreamUrl(stream.url);
  const nativeHls = video.canPlayType('application/vnd.apple.mpegurl');
  if (!stream.is_hls || nativeHls) {
    video.src = url;
    return null;
  }
  const Hls = await loadHls();
  if (!Hls || !Hls.isSupported()) throw new Error('This video format is not supported here');
  const hls = new Hls({ enableWorker: true });
  hls.on(Hls.Events.ERROR, (_event, data) => {
    // Non-fatal errors are hls.js's normal recovery chatter; a fatal one means
    // the stream is done for, and the `video` error handler takes it from here.
    if (data && data.fatal) {
      // hls.js fetches the playlist and its segments over XHR, so unlike a
      // plain `video` src it needs the CDN to allow this origin. Say which it
      // was, since "no CORS header" and "the site refused us" look identical
      // from the card.
      console.warn('hls failed', { type: data.type, details: data.details, fatal: data.fatal });
      video.dispatchEvent(new Event('error'));
    }
  });
  hls.loadSource(url);
  hls.attachMedia(video);
  return hls;
}

// One media entry ({type, url, poster?}) -> element. Gifs autoplay muted
// and loop like the reddit app; videos get controls, so their clicks must
// reach the player instead of opening the reader. `item` is the article the
// entry belongs to, which gives the stream player its hash and a fallback
// thumbnail.
function mediaElement(m, cls = 'w-full max-h-[70vh] object-contain', item = null) {
  // reddit link posts point off-site: show a preview card, not a media frame
  if (m.type === 'link') return linkCard(m);
  // a video site's item: resolved to a playable URL on demand
  if (m.type === 'stream') return streamPlayer(m, item);
  // third-party players (e.g. an embedded clip host) embed as an iframe; their
  // clicks never bubble, so they don't open the reader
  if (m.type === 'embed') {
    return h('div', { class: 'aspect-video w-full' },
      h('iframe', {
        class: 'w-full h-full', src: m.url, loading: 'lazy',
        allowfullscreen: true, allow: 'autoplay; fullscreen; picture-in-picture',
      }));
  }
  if (m.type === 'video' || (m.type === 'gif' && isVideoFile(m.url))) {
    const isGif = m.type === 'gif';
    const video = h('video', {
      class: cls, src: m.url, poster: m.poster || null,
      loop: isGif, autoplay: isGif, controls: !isGif,
      playsinline: true, preload: isGif ? 'auto' : 'metadata',
      onclick: isGif ? null : (e) => e.stopPropagation(),
      // a video the browser can't fetch or decode leaves a black box behind;
      // drop the frame and let the card stand on its title and link
      onerror: (e) => { (e.target.closest('figure') || e.target).remove(); },
    });
    // autoplay is only allowed when the muted IDL property is set; the
    // attribute alone isn't enough in Chrome
    video.muted = true;
    if (isGif) gifVisibility.observe(video);
    return video;
  }
  // a picture that 404s leaves an empty frame behind, so take the frame with
  // it — the card keeps its title, excerpt and link
  return h('img', {
    class: cls, src: m.url, alt: '', loading: 'lazy',
    onerror: (e) => { (e.target.closest('figure') || e.target).remove(); },
  });
}

// A media list -> single element or a swipeable snap-scrolling gallery
// strip with an index badge.
function mediaGallery(mediaList, item = null) {
  if (mediaList.length === 1) return mediaElement(mediaList[0], undefined, item);
  const counter = h('div', {
    class: 'badge badge-neutral badge-sm absolute top-2 right-2 pointer-events-none',
  }, `1/${mediaList.length}`);
  const strip = h('div', { class: 'flex overflow-x-auto snap-x snap-mandatory' },
    mediaList.map((m) =>
      h('div', { class: 'w-full flex-none snap-center flex items-center justify-center bg-base-300' },
        mediaElement(m, undefined, item))));
  strip.addEventListener('scroll', () => {
    const index = Math.min(Math.round(strip.scrollLeft / strip.clientWidth) + 1, mediaList.length);
    counter.textContent = `${index}/${mediaList.length}`;
  }, { passive: true });
  return h('div', { class: 'relative' }, strip, counter);
}

// ---------- voting ----------

// The three vote buttons, as one row. The same row is used by a feed card and
// by the open article, and every copy on the page is refreshed together after
// a vote (see refreshVoteRows), so they never disagree about what was voted.
const VOTE_OPTIONS = [
  { label: '\u25B2', score: 1, title: 'Upvote', cls: 'text-success' },
  { label: '\u25CF', score: 0, title: 'Neutral — seen it, no strong feelings', cls: 'text-warning' },
  { label: '\u25BC', score: -1, title: 'Downvote', cls: 'text-error' },
];

function voteRow(item, { size = 'btn-sm', padding = 'px-4' } = {}) {
  const row = h('div', { class: 'flex items-center gap-1' },
    VOTE_OPTIONS.map((option) =>
      h('button', {
        class: `btn btn-ghost ${size} ${padding}`,
        'data-score': String(option.score),
        title: option.title,
        onclick: (e) => { e.stopPropagation(); voteItem(item, option.score); },
      }, option.label)));
  row.dataset.voteItem = item.item_hash;
  paintVoteRow(row, item.item_user_score);
  return row;
}

// Colour the button matching the current vote and clear the others.
function paintVoteRow(row, score) {
  row.querySelectorAll('button').forEach((button) => {
    const option = VOTE_OPTIONS.find((o) => String(o.score) === button.dataset.score);
    button.classList.remove('text-success', 'text-error', 'text-warning');
    if (option && score != null && option.score === score) button.classList.add(option.cls);
  });
}

// Every vote row on the page for this article — the card, and the reader when
// it's open on the same one. Compared by value rather than by selector: an
// item hash isn't guaranteed to be safe to embed in one.
function voteRowsFor(item) {
  return Array.from(document.querySelectorAll('[data-vote-item]'))
    .filter((row) => row.dataset.voteItem === item.item_hash);
}

function refreshVoteRows(item) {
  voteRowsFor(item).forEach((row) => paintVoteRow(row, item.item_user_score));
}

// Reddit-app-style card: meta row and title up top, full-feed-width media
// below, then the action row. In `listMode` the recommendation-engine bits
// (the "why recommended" button, the predicted-match badge, and the vote
// buttons) are dropped — a list is a plain saved collection.
// `review` is the duplicate queue's reading of a card: the same article, drawn
// the same way, with nothing on it that acts. The queue asks one question and
// has two buttons of its own for it, so a vote row, a list button and an
// explain button beside them are three more ways to answer the wrong one. It
// also stops clamping the title and the excerpt and shows the text alongside
// the picture rather than instead of it -- deciding whether two articles are
// the same story is exactly the case where the two lines a feed card spares
// you are the two lines you need.
function itemCard(item, { listMode = false, review = false } = {}) {
  const published = item.item_date_published ? timeAgo(item.item_date_published) : '';
  const ytId = youtubeId(item.item_url);
  const media = !ytId && (item.item_media || []).length ? item.item_media : null;
  const imageUrl = ytId || media ? null : (item.item_image_url || parseItemContent(item).imageUrl);
  const excerpt = cleanExcerpt(item);

  const mediaBlock = ytId
    ? h('figure', { class: 'bg-base-300 aggy-card-media' }, youtubeEmbed(ytId))
    : media
    ? h('figure', { class: 'bg-base-300 aggy-card-media' }, mediaGallery(media, item))
    : imageUrl
      ? h('figure', { class: 'bg-base-300 aggy-card-media' },
          h('img', {
            src: imageUrl, class: 'w-full max-h-[70vh] object-contain', alt: '', loading: 'lazy',
            onerror: (e) => { e.target.closest('figure').remove(); },
          }))
      : null;

  // model's take on this article, when a prediction exists
  const predicted = item.item_predicted_score;
  const predictedBadge = predicted != null
    ? h('span', {
        class: 'badge badge-ghost badge-xs text-base-content/50',
        title: `Predicted vote ${predicted.toFixed(2)} · confidence ${((item.item_predicted_confidence ?? 0) * 100).toFixed(0)}%`,
      }, `${predicted > 0 ? '+' : ''}${(predicted * 100).toFixed(0)}% match`)
    : null;

  const actions = review
    ? null
    : h('div', { class: 'flex items-center gap-1 ml-auto' },
        listButton(item),
        listMode ? null : voteRow(item));

  return h('div', {
    class: 'card bg-base-200 border border-base-300 hover:border-primary/50 transition-colors cursor-pointer overflow-hidden',
    onclick: () => openReader(item),
  },
    h('div', { class: 'px-4 pt-3 pb-2' },
      h('div', { class: 'flex items-start gap-2' },
        h('h3', {
          class: `font-semibold leading-snug flex-1 min-w-0 ${review ? '' : 'line-clamp-2'}`,
        }, item.item_title || 'Untitled'),
        listMode || review ? null : itemMenuButton(item),
        openLinkButton(item.item_url, undefined, item.item_hash)),
      (review || !mediaBlock) && excerpt
        && h('p', {
          class: `text-xs text-base-content/50 mt-1 ${review ? '' : 'line-clamp-2'}`,
        }, excerpt)),
    mediaBlock,
    h('div', { class: 'flex items-center gap-1 px-2 py-1.5' },
      h('div', { class: 'flex flex-wrap items-center gap-2 text-xs text-base-content/50 min-w-0 pl-2' },
        sourceBadge(item.item_source_name, item.item_source_color),
        item.item_author && h('span', { class: 'truncate max-w-32' }, item.item_author),
        published && h('span', { class: 'whitespace-nowrap' }, published),
        listMode ? null : predictedBadge,
        listMode ? null : duplicateBadge(item)),
      actions));
}

// ---------- why recommended ----------

// A field's contribution rendered as up to two green "+" or red "−" marks,
// or a muted dash when it had no measurable effect on the prediction.
function contributionMarks(sign, level) {
  if (!level || !sign) return h('span', { class: 'text-base-content/30' }, '·');
  const symbol = sign > 0 ? '+' : '−';
  const cls = sign > 0 ? 'text-success' : 'text-error';
  return h('span', { class: `font-bold ${cls}` }, symbol.repeat(level));
}

// Render ONLY the one piece this field evaluates for the article — a thumbnail
// for Image, the text for Text, a chip for Source/Author/Recency/Media — so you
// can see exactly what was scored, never the whole article.
function fieldPreview(p, field) {
  if (field === 'image') {
    const thumb = p.image_url
      ? h('img', {
          src: p.image_url, alt: '', loading: 'lazy',
          class: 'w-24 h-16 object-cover rounded bg-base-300',
        })
      : h('div', { class: 'w-24 h-16 rounded bg-base-300 flex items-center justify-center text-[10px] text-base-content/40' },
          p.has_image ? 'image' : 'no image');
    // spell out whether the picture is scored by a vision embedding or only by
    // its presence, so it's clear what the model actually sees.
    const note = !p.has_image
      ? { txt: 'no image to score', cls: 'text-base-content/40' }
      : p.image_embedded
        ? { txt: '✓ scored by image embedding', cls: 'text-success' }
        : { txt: 'presence only — no image embedding', cls: 'text-base-content/50' };
    return h('div', { class: 'shrink-0' },
      thumb,
      h('p', { class: `text-[10px] mt-1 ${note.cls}` }, note.txt));
  }
  if (field === 'text') {
    return h('div', { class: 'w-full rounded bg-base-200 border border-base-300 p-2' },
      h('p', { class: 'text-[11px] leading-snug line-clamp-4 text-base-content/80' }, p.text || '(no text)'));
  }
  let txt = '';
  if (field === 'source') txt = p.source || '(no source)';
  else if (field === 'author') txt = p.author ? `@${p.author}` : '(no author)';
  else if (field === 'recency') txt = p.date_published ? timeAgo(p.date_published) : '(no date)';
  else if (field === 'media') txt = p.has_media ? 'video / audio' : 'no media';
  // How many of the nearest articles you had actually voted on. Zero is worth
  // spelling out: it means the field had nothing to go on, which is a
  // different thing from the model looking and deciding it did not matter.
  else if (field === 'similar') {
    const n = p.voted_neighbors || 0;
    txt = n ? `${n} similar article${n === 1 ? '' : 's'} you voted on` : 'no votes nearby';
  }
  return h('span', { class: 'shrink-0 badge badge-outline whitespace-nowrap' }, txt);
}

// The panel revealed when a field is tapped: what the field feeds the model,
// and a preview of exactly what this article contributed to it.
function fieldDetail(f) {
  return h('div', { class: 'pl-6 pr-1 pb-3 -mt-0.5' },
    f.description ? h('p', { class: 'text-xs text-base-content/60' }, f.description) : null,
    f.preview
      ? h('div', { class: 'mt-2' },
          h('p', { class: 'text-[11px] font-semibold text-base-content/50 mb-1' }, 'Evaluated here'),
          fieldPreview(f.preview, f.field))
      : null);
}

// A tappable field row: the label + marks, expanding to show fieldDetail().
//
// The marks arrive after the row does. The row is built from what the model is
// shown, which is known immediately, while a mark waits on the model being
// fitted and that field being ablated. So the marks live in their own element
// the caller holds on to and writes into as each measurement lands.
function fieldRow(f) {
  const detail = fieldDetail(f);
  detail.classList.add('hidden');
  const chevron = h('span', { class: 'text-base-content/30 text-xs w-3' }, '▸');
  const marks = h('span', { class: 'text-lg leading-none tracking-widest' },
    h('span', { class: 'loading loading-dots loading-xs opacity-30' }));
  const header = h('button', {
    type: 'button', class: 'w-full flex items-center justify-between py-1.5 text-left',
    onclick: () => {
      const nowHidden = detail.classList.toggle('hidden');
      chevron.textContent = nowHidden ? '▸' : '▾';
    },
  },
    h('span', { class: 'flex items-center gap-2' }, chevron, h('span', { class: 'text-sm' }, f.label)),
    marks);
  const row = h('div', { class: 'border-b border-base-300 last:border-b-0' }, header, detail);
  return { row, marks };
}

// Read an NDJSON stream a line at a time, calling back with each parsed
// object. The generated SDK parses a whole body as one JSON document, which is
// exactly what this is not, so the request is made by hand -- and with fetch
// rather than EventSource, which cannot send the Authorization header.
async function streamNdjson(path, query, onEvent, signal) {
  const params = new URLSearchParams();
  for (const [k, v] of Object.entries(query)) {
    if (v != null) params.append(k, String(v));
  }
  const headers = {};
  if (sdk.token) headers['Authorization'] = `Bearer ${sdk.token}`;
  const resp = await fetch(`${sdk.baseUrl}${path}?${params}`, { headers, signal });
  if (!resp.ok) {
    if (resp.status === 401) sdk.token = null;
    const err = await resp.json().catch(() => ({}));
    throw new Error(err.detail || `Request failed (${resp.status})`);
  }
  const reader = resp.body.getReader();
  const decoder = new TextDecoder();
  let buffer = '';
  for (;;) {
    const { done, value } = await reader.read();
    if (done) break;
    buffer += decoder.decode(value, { stream: true });
    // A chunk can split a line anywhere, so everything up to the last newline
    // is whole and whatever follows it waits for the next chunk.
    const lines = buffer.split('\n');
    buffer = lines.pop();
    for (const line of lines) {
      if (line.trim()) onEvent(JSON.parse(line));
    }
  }
  if (buffer.trim()) onEvent(JSON.parse(buffer));
}

// Only one explanation is ever on screen, and the modal can be closed or
// pointed at another article long before the model has finished with this one.
let explainRun = null;

function stopExplaining() {
  if (explainRun) explainRun.abort();
  explainRun = null;
}

// The article the explanation modal is showing, so a re-scrape that finishes
// after it has moved on to another one doesn't paint over it. The stream has
// its own guard in `explainRun`, which covers the explanation itself; this
// one is about the re-scrape button beside it.
let explainingItem = null;

// Fetch the explanation and paint it as it arrives. Separate from opening the
// modal because a re-scrape reloads it in place, against the article already
// on screen.
async function loadExplanation(item) {
  stopExplaining();
  const controller = new AbortController();
  explainRun = controller;
  render($('explainBody'), spinner());

  // The footer says which model this is and what it predicted, neither of
  // which is known until it has been fitted.
  const footer = h('p', { class: 'text-xs text-base-content/50 mt-4' },
    'Scoring each piece…');
  const markHosts = new Map();

  try {
    await streamNdjson('/feed/item_explanation_stream', {
      feed_name_hash: currentFeed.feed_name_hash,
      item_url_hash: item.item_hash,
    }, (event) => {
      if (event.type === 'started') {
        // Everything the model is shown, on screen before it has been fitted.
        markHosts.clear();
        const rows = event.fields.map((f) => {
          const { row, marks } = fieldRow({ ...f, preview: event.preview });
          markHosts.set(f.field, marks);
          return row;
        });
        render($('explainBody'), h('div', { class: 'flex flex-col' }, rows), footer);
      } else if (event.type === 'baseline') {
        const pct = Math.round(event.baseline_score * 100);
        footer.textContent = `Predicted match ${pct > 0 ? '+' : ''}${pct}% · model: `
          + `${MODEL_LABELS[event.model_name] || event.model_name}`;
      } else if (event.type === 'field') {
        // Every mark measured so far, not just this field's: a mark is a rank
        // among the fields, so a new measurement can move an earlier one.
        for (const mark of event.marks) {
          const host = markHosts.get(mark.field);
          if (host) render(host, contributionMarks(mark.sign, mark.level));
        }
      } else if (event.type === 'error') {
        footer.textContent = event.detail;
      }
    }, controller.signal);
    // A field the stream never reached would otherwise spin forever.
    for (const host of markHosts.values()) {
      if (host.querySelector('.loading')) render(host, contributionMarks(0, 0));
    }
  } catch (err) {
    if (controller.signal.aborted) return;
    // Nothing is drawn yet when the request itself fails; once the fields are
    // up, the previews are still worth keeping and only the footer carries
    // the bad news.
    if (markHosts.size) footer.textContent = err.message;
    else render($('explainBody'), h('p', { class: 'text-sm text-base-content/60' }, err.message));
  } finally {
    if (explainRun === controller) explainRun = null;
  }
}

function openExplanationModal(item) {
  explainingItem = item;
  showModal('explainModal');
  const btn = $('explainRescrapeBtn');
  btn.disabled = false;
  btn.textContent = 'Re-scrape article';
  // never carried over from the last article: a wipe has to be asked for
  const fresh = $('explainRescrapeFresh');
  fresh.checked = false;
  $('explainUnreachable').classList.add('hidden');
  btn.onclick = () => rescrapeItem(item, btn, fresh.checked);
  loadExplanation(item);
}

// The fields a re-scrape can change. Everything else on the item (the vote,
// the prediction, the source it's shown under) belongs to this feed and stays.
const RESCRAPED_FIELDS = [
  'item_title', 'item_author', 'item_date_published', 'item_domain',
  'item_excerpt', 'item_content', 'item_image_url', 'item_media',
];

// Fetch the article from its site again, then show what the model makes of
// the fresh copy: the explanation reloads, and the card behind it repaints.
// `fresh` throws away what was stored instead of adding to it, so a post that
// was taken down stops being scored on content it no longer has.
async function rescrapeItem(item, btn, fresh = false, wipeIfUnreachable = false) {
  btn.disabled = true;
  btn.textContent = 'Re-scraping…';
  $('explainUnreachable').classList.add('hidden');
  let result = null;
  try {
    result = await sdk.itemRescrape({
      item_url_hash: item.item_hash,
      feed_hash: currentFeed.feed_name_hash,
      fresh,
      wipe_if_unreachable: wipeIfUnreachable || null,
    });
  } catch (err) {
    toast(err.message, 'alert-error');
  }
  if (explainingItem === item) {
    btn.disabled = false;
    btn.textContent = 'Re-scrape article';
  }
  if (!result) return;
  if (result.unreachable) {
    // Nothing answered, which says nothing about whether the content is
    // gone. Ask rather than guess.
    if (explainingItem === item) askDeleteUnreachable(item, btn);
    return;
  }
  if (!result.changed) {
    toast('Re-scraped, but nothing new turned up', 'alert-info');
    return;
  }

  RESCRAPED_FIELDS.forEach((field) => { item[field] = result.item[field]; });
  voteRowsFor(item)
    .map((row) => row.closest('.card'))
    .filter(Boolean)
    .forEach((card) => card.replaceWith(itemCard(item)));
  if (fresh) {
    $('explainRescrapeFresh').checked = false;
    toast(result.feeds_retraining
      ? 'Article rebuilt from scratch. Rescoring it in the background.'
      : 'Article rebuilt from scratch');
  } else {
    toast(result.feeds_retraining
      ? 'Article updated. Retraining on it in the background.'
      : 'Article updated');
  }
  if (explainingItem === item) loadExplanation(item);
}

function askDeleteUnreachable(item, btn) {
  const box = $('explainUnreachable');
  box.classList.remove('hidden');
  $('explainUnreachableKeep').onclick = () => {
    box.classList.add('hidden');
    $('explainRescrapeFresh').checked = false;
    toast('Kept the existing article', 'alert-info');
  };
  $('explainUnreachableDelete').onclick = () => {
    box.classList.add('hidden');
    rescrapeItem(item, btn, true, true);
  };
}

// ---------- article menu ----------

// One "⋯" button per article for the actions that are not voting or opening
// it. Each gets a full-width row, which is easier to hit than another small
// icon squeezed into the card's header, and the card stays uncluttered as
// actions are added.
//
// An entry either does something (`action`) or opens a second page inside the
// same menu (`panel`), with a back arrow to the first. Related articles are
// such a page: a list to pick from, not a thing to do.
//
// The menu is drawn into the open dialog when the button is inside one (the
// reader), because a dialog shown with showModal sits above everything else
// on the page and would hide a menu drawn into the body.

let itemMenuEl = null;
let itemMenuAnchor = null;

function closeItemMenu() {
  if (!itemMenuEl) return;
  itemMenuEl.remove();
  itemMenuEl = null;
  itemMenuAnchor = null;
  document.removeEventListener('pointerdown', onItemMenuOutside, true);
  document.removeEventListener('keydown', onItemMenuKey, true);
  window.removeEventListener('scroll', onItemMenuScroll, true);
  window.removeEventListener('resize', closeItemMenu);
}

function onItemMenuOutside(e) {
  if (!itemMenuEl || itemMenuEl.contains(e.target)) return;
  // a tap on the menu's own button is that button's to handle: it closes the
  // menu, where closing it here first would have the same tap open it again
  if (itemMenuAnchor && itemMenuAnchor.contains(e.target)) return;
  closeItemMenu();
}

function onItemMenuKey(e) {
  if (e.key === 'Escape') { e.preventDefault(); e.stopPropagation(); closeItemMenu(); }
}

// The page moving under the menu leaves it pointing at nothing, so it goes.
// Scrolling a long list inside the menu is not that.
function onItemMenuScroll(e) {
  if (itemMenuEl && e.target instanceof Node && itemMenuEl.contains(e.target)) return;
  closeItemMenu();
}

// Below the button, right-aligned with it, flipped above when there is more
// room there. Never taller than the room it has: a long page scrolls inside.
function placeItemMenu() {
  if (!itemMenuEl || !itemMenuAnchor) return;
  const menu = itemMenuEl;
  menu.style.maxHeight = '';
  const box = itemMenuAnchor.getBoundingClientRect();
  const width = menu.offsetWidth;
  const height = menu.offsetHeight;
  const left = Math.max(8, Math.min(box.right - width, window.innerWidth - width - 8));
  const roomBelow = window.innerHeight - 8 - (box.bottom + 4);
  const roomAbove = box.top - 4 - 8;
  const above = height > roomBelow && roomAbove > roomBelow;
  const room = Math.max(120, above ? roomAbove : roomBelow);
  menu.style.maxHeight = `${room}px`;
  menu.style.left = `${left}px`;
  menu.style.top = `${above ? Math.max(8, box.top - 4 - Math.min(height, room)) : box.bottom + 4}px`;
}

function chevronIcon(direction) {
  const svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
  svg.setAttribute('viewBox', '0 0 24 24');
  svg.setAttribute('fill', 'none');
  svg.setAttribute('stroke', 'currentColor');
  svg.setAttribute('stroke-width', '1.8');
  svg.setAttribute('class', 'w-4 h-4');
  const path = document.createElementNS('http://www.w3.org/2000/svg', 'path');
  path.setAttribute('stroke-linecap', 'round');
  path.setAttribute('stroke-linejoin', 'round');
  path.setAttribute('d', direction === 'left' ? 'M15 5l-7 7 7 7' : 'M9 5l7 7-7 7');
  svg.appendChild(path);
  return svg;
}

// The menu's first page: one row per entry.
function showItemMenuEntries(entries) {
  if (!itemMenuEl) return;
  itemMenuEl.classList.replace('w-80', 'w-64');
  render(itemMenuEl, h('ul', { class: 'menu p-1 w-full', role: 'menu' },
    entries.map((entry) => h('li', { role: 'none' },
      h('button', {
        type: 'button', role: 'menuitem', class: 'py-3 flex items-start gap-3',
        'aria-haspopup': entry.panel ? 'true' : null,
        onclick: () => {
          if (entry.panel) { showItemMenuPanel(entry, entries); return; }
          closeItemMenu();
          entry.action();
        },
      },
        entry.icon ? h('span', { class: 'mt-0.5 text-base-content/70' }, entry.icon()) : null,
        h('span', { class: 'flex flex-col items-start flex-1 min-w-0' },
          h('span', { class: 'text-sm' }, entry.label),
          entry.hint && h('span', { class: 'text-xs text-base-content/50' }, entry.hint)),
        entry.panel ? h('span', { class: 'self-center text-base-content/40' }, chevronIcon('right')) : null)))));
  placeItemMenu();
  itemMenuEl.querySelector('button')?.focus();
}

// A second page: the entry's name with a way back, over whatever the entry
// puts in the body. The body is the part that scrolls.
function showItemMenuPanel(entry, entries) {
  if (!itemMenuEl) return;
  const menu = itemMenuEl;
  menu.classList.replace('w-64', 'w-80');
  const back = h('button', {
    type: 'button', class: 'btn btn-ghost btn-sm btn-circle text-base-content/60',
    title: 'Back', 'aria-label': 'Back',
    onclick: () => showItemMenuEntries(entries),
  }, chevronIcon('left'));
  const body = h('div', { class: 'p-1 min-h-0 overflow-y-auto overscroll-contain' });
  render(menu,
    h('div', { class: 'flex items-center gap-1 p-1 border-b border-base-300 shrink-0' },
      back, h('span', { class: 'text-sm font-semibold' }, entry.label)),
    body);
  placeItemMenu();
  back.focus();
  // only refit while this page is still the one showing
  entry.panel(body, () => { if (itemMenuEl === menu && body.isConnected) placeItemMenu(); });
}

// `panel` names an entry (by its `id`) whose page to open straight away.
function openItemMenu(anchor, entries, { panel = null } = {}) {
  const wasOpenHere = itemMenuEl && itemMenuEl.dataset.anchorId === anchor.dataset.menuId;
  closeItemMenu();
  if (wasOpenHere && !panel) return; // a second tap on the same button closes it

  entries = entries.filter(Boolean);
  const host = anchor.closest('dialog[open]') || document.body;
  const menu = h('div', {
    class: 'bg-base-200 rounded-box shadow-xl border border-base-300 w-64 max-w-[calc(100vw-1rem)] z-[100] flex flex-col overflow-hidden',
    style: 'position: fixed;',
    onclick: (e) => e.stopPropagation(),
  });
  menu.dataset.anchorId = anchor.dataset.menuId;
  host.append(menu);

  itemMenuEl = menu;
  itemMenuAnchor = anchor;
  document.addEventListener('pointerdown', onItemMenuOutside, true);
  document.addEventListener('keydown', onItemMenuKey, true);
  window.addEventListener('scroll', onItemMenuScroll, true);
  window.addEventListener('resize', closeItemMenu);

  const opened = panel && entries.find((entry) => entry.id === panel && entry.panel);
  if (opened) showItemMenuPanel(opened, entries);
  else showItemMenuEntries(entries);
}

function moreIcon() {
  const svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
  svg.setAttribute('viewBox', '0 0 24 24');
  svg.setAttribute('fill', 'currentColor');
  svg.setAttribute('class', 'w-4 h-4');
  [5, 12, 19].forEach((cx) => {
    const dot = document.createElementNS('http://www.w3.org/2000/svg', 'circle');
    dot.setAttribute('cx', String(cx));
    dot.setAttribute('cy', '12');
    dot.setAttribute('r', '1.8');
    svg.appendChild(dot);
  });
  return svg;
}

function explainIcon() {
  const svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
  svg.setAttribute('viewBox', '0 0 24 24');
  svg.setAttribute('fill', 'none');
  svg.setAttribute('stroke', 'currentColor');
  svg.setAttribute('stroke-width', '1.8');
  svg.setAttribute('class', 'w-4 h-4');
  const path = document.createElementNS('http://www.w3.org/2000/svg', 'path');
  path.setAttribute('stroke-linecap', 'round');
  path.setAttribute('stroke-linejoin', 'round');
  path.setAttribute('d', 'M4 20V10M10 20V4M16 20v-7M20 20H3');
  svg.appendChild(path);
  return svg;
}

function relatedIcon() {
  const svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
  svg.setAttribute('viewBox', '0 0 24 24');
  svg.setAttribute('fill', 'none');
  svg.setAttribute('stroke', 'currentColor');
  svg.setAttribute('stroke-width', '1.8');
  svg.setAttribute('class', 'w-4 h-4');
  const path = document.createElementNS('http://www.w3.org/2000/svg', 'path');
  path.setAttribute('stroke-linecap', 'round');
  path.setAttribute('stroke-linejoin', 'round');
  // a stack of pages: this one, and the ones like it behind
  path.setAttribute('d', 'M8 7V5.5A1.5 1.5 0 019.5 4h9A1.5 1.5 0 0120 5.5v9a1.5 1.5 0 01-1.5 1.5H17M5.5 8h9A1.5 1.5 0 0116 9.5v9a1.5 1.5 0 01-1.5 1.5h-9A1.5 1.5 0 014 18.5v-9A1.5 1.5 0 015.5 8z');
  svg.appendChild(path);
  return svg;
}

// What the "⋯" menu offers for an article. Related articles and the ranking
// explanation both need a feed to look within, so a list (`inFeed` off) gets
// neither.
function itemMenuEntries(item, { inFeed = Boolean(currentFeed && !currentList) } = {}) {
  return [
    inFeed && {
      id: 'related',
      label: 'Related articles',
      hint: 'More in this feed about the same thing',
      icon: relatedIcon,
      panel: (host, settled) => fillRelatedPanel(host, item, settled),
    },
    {
      label: 'Seen this before?',
      hint: 'Mark it as a duplicate of another article',
      icon: duplicateIcon,
      action: () => openDuplicatePicker(item),
    },
    inFeed && {
      label: 'Why this article?',
      hint: 'How its score was worked out, and re-scraping',
      icon: explainIcon,
      action: () => openExplanationModal(item),
    },
  ];
}

let itemMenuSeq = 0;

function itemMenuButton(item, { cls = 'btn btn-ghost btn-xs btn-square text-base-content/60' } = {}) {
  const btn = h('button', {
    type: 'button', class: cls, title: 'More actions', 'aria-label': 'More actions', 'aria-haspopup': 'menu',
    onclick: (e) => { e.stopPropagation(); openItemMenu(btn, itemMenuEntries(item)); },
  }, moreIcon());
  btn.dataset.menuId = String(++itemMenuSeq);
  return btn;
}

// ---------- mark as duplicate ----------

// "I have seen this before." Detection only collapses what it is sure of, so
// some copies get through, and the person reading is the one who notices. The
// picker answers with the few articles most likely to be the other copy, from
// any feed and read or not, each with the reason it is listed, so finding it
// is a glance rather than a search. Tick every copy that applies (one post
// can turn up on several subreddits), merge them in one go, and Undo puts all
// of it back.

const duplicatePicker = {
  item: null,
  // Bumped on every open so a slow answer for the last article cannot paint
  // over the one now on screen.
  token: 0,
  // Whether anything was merged while the picker was open, so closing it
  // knows to reload the feed.
  changed: false,
  // The ticked candidates, by hash. Kept across the "search further back"
  // toggle, so picks from both lists can be merged together.
  selected: new Map(),
};

function updateDuplicateMergeButton() {
  const count = duplicatePicker.selected.size;
  const btn = $('duplicatePickerMerge');
  btn.disabled = count === 0;
  btn.textContent = count > 1 ? `Merge ${count} selected` : 'Merge selected';
}

function duplicateIcon() {
  const svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
  svg.setAttribute('viewBox', '0 0 24 24');
  svg.setAttribute('fill', 'none');
  svg.setAttribute('stroke', 'currentColor');
  svg.setAttribute('stroke-width', '1.8');
  svg.setAttribute('class', 'w-4 h-4');
  const path = document.createElementNS('http://www.w3.org/2000/svg', 'path');
  path.setAttribute('stroke-linecap', 'round');
  path.setAttribute('stroke-linejoin', 'round');
  // arrows pointing in: two copies becoming one. Deliberately not the
  // stacked squares the header uses for the review queue.
  path.setAttribute('d', 'M9 9V4.5M9 9H4.5M9 9L3.75 3.75M9 15v4.5M9 15H4.5M9 15l-5.25 5.25M15 9h4.5M15 9V4.5M15 9l5.25-5.25M15 15h4.5M15 15v4.5m0-4.5l5.25 5.25');
  svg.appendChild(path);
  return svg;
}

const DUPLICATE_REASON_LABELS = {
  same_picture: () => 'Same picture',
  similar_picture: (v) => `Similar picture ${Math.round(v * 100)}%`,
  similar_text: (v) => `Similar text ${Math.round(v * 100)}%`,
  similar_title: (v) => `Similar title ${Math.round(v * 100)}%`,
};

function duplicateReasonChip(reason) {
  const label = (DUPLICATE_REASON_LABELS[reason.kind] || (() => reason.kind))(reason.value);
  const strong = reason.kind === 'same_picture';
  return h('span', {
    class: `badge badge-xs whitespace-nowrap ${strong ? 'badge-primary' : 'badge-ghost'}`,
  }, label);
}

function duplicateThumb(url) {
  return url
    ? h('img', {
        src: url, alt: '', loading: 'lazy',
        class: 'w-20 h-14 object-cover rounded bg-base-300 shrink-0',
        onerror: (e) => { e.target.replaceWith(h('div', { class: 'w-20 h-14 rounded bg-base-300 shrink-0' })); },
      })
    : h('div', { class: 'w-20 h-14 rounded bg-base-300 shrink-0' });
}

function duplicateCandidateRow(candidate) {
  const meta = [
    candidate.item_source_name,
    candidate.item_feed_name && candidate.item_feed_name !== currentFeed?.feed_name
      ? `in ${candidate.item_feed_name}` : null,
    candidate.item_date_published ? timeAgo(candidate.item_date_published) : null,
    candidate.item_is_read ? 'read' : null,
    candidate.item_duplicate_count > 1 ? `${candidate.item_duplicate_count} copies already` : null,
  ].filter(Boolean).join(' · ');
  const box = h('input', {
    type: 'checkbox', class: 'checkbox checkbox-sm checkbox-primary mt-4 shrink-0',
    'aria-label': `Copy: ${candidate.item_title || candidate.item_url}`,
  });
  box.checked = duplicatePicker.selected.has(candidate.item_hash);
  box.onchange = () => {
    if (box.checked) duplicatePicker.selected.set(candidate.item_hash, candidate);
    else duplicatePicker.selected.delete(candidate.item_hash);
    updateDuplicateMergeButton();
  };
  // The whole row is the label, so a tap anywhere on it ticks the box.
  return h('label', {
    class: 'flex items-start gap-3 p-2 rounded-lg cursor-pointer hover:bg-base-200 has-[:checked]:bg-base-200 w-full',
  },
    box,
    duplicateThumb(candidate.item_thumbnail_url),
    h('div', { class: 'flex-1 min-w-0' },
      h('p', { class: 'text-sm font-medium line-clamp-2' }, candidate.item_title || candidate.item_url),
      meta && h('p', { class: 'text-xs text-base-content/50 truncate' }, meta),
      h('div', { class: 'flex flex-wrap gap-1 mt-1' }, (candidate.reasons || []).map(duplicateReasonChip))));
}

function duplicatePickerSubject(item) {
  const parsed = parseItemContent(item);
  const thumb = item.item_image_url || parsed.imageUrl
    || (item.item_media || []).map((m) => m.poster || (m.type !== 'video' ? m.url : null)).find(Boolean);
  return h('div', { class: 'flex items-center gap-3 p-2 rounded-lg border border-base-300' },
    duplicateThumb(thumb),
    h('div', { class: 'min-w-0' },
      h('p', { class: 'text-xs text-base-content/50' }, 'This article'),
      h('p', { class: 'text-sm font-medium line-clamp-2' }, item.item_title || item.item_url)));
}

async function openDuplicatePicker(item, { anyTime = false } = {}) {
  const token = ++duplicatePicker.token;
  if (duplicatePicker.item !== item) duplicatePicker.selected.clear();
  duplicatePicker.item = item;
  $('duplicatePickerMerge').classList.remove('hidden');
  updateDuplicateMergeButton();
  duplicatePicker.anyTime = anyTime;
  $('duplicatePickerAnyTime').checked = anyTime;
  $('duplicatePickerAnyTime').disabled = false;
  render($('duplicatePickerSubject'), duplicatePickerSubject(item));
  render($('duplicatePickerList'), spinner());
  $('duplicatePickerNone').textContent = 'None of these';
  if (!$('duplicatePickerModal').open) showModal('duplicatePickerModal');
  try {
    const result = await sdk.itemDuplicateCandidates({
      item_url_hash: item.item_hash, limit: 8, any_time: anyTime,
    });
    if (token !== duplicatePicker.token) return;
    const candidates = result.candidates || [];
    if (result.window_days) {
      $('duplicatePickerAnyTimeLabel').textContent =
        `Search further back than ${result.window_days} days`;
    }
    // nothing to tick and nothing ticked from the other list: no merge to offer
    $('duplicatePickerMerge').classList.toggle(
      'hidden', !candidates.length && !duplicatePicker.selected.size);
    render($('duplicatePickerList'), candidates.length
      ? candidates.map(duplicateCandidateRow)
      : h('p', { class: 'text-sm text-base-content/60 p-2' }, anyTime
          ? 'Nothing you have looks like this one, however far back. If the '
            + 'copy you saw was in a feed you have since deleted, there is '
            + 'nothing left to merge it with.'
          : 'Nothing from around the same time looks like this one. If you saw '
            + 'it longer ago, turn on "Search further back" above.'));
  } catch (err) {
    if (token !== duplicatePicker.token) return;
    render($('duplicatePickerList'), h('p', { class: 'text-sm text-error p-2' }, err.message));
  }
}

async function mergeSelectedDuplicates() {
  const item = duplicatePicker.item;
  const picks = [...duplicatePicker.selected.values()];
  if (!item || !picks.length) return;
  const token = ++duplicatePicker.token;
  $('duplicatePickerMerge').classList.add('hidden');
  render($('duplicatePickerList'), spinner());
  try {
    const result = await sdk.itemMarkDuplicate({
      body: { item_url_hash: item.item_hash, other_hashes: picks.map((c) => c.item_hash) },
    });
    if (token !== duplicatePicker.token) return;
    duplicatePicker.changed = true;
    duplicatePicker.selected.clear();
    $('duplicatePickerAnyTime').disabled = true;
    const undoBtn = h('button', {
      type: 'button', class: 'btn btn-sm btn-outline',
      onclick: async () => {
        undoBtn.disabled = true;
        try {
          await sdk.itemUndoDuplicate({ body: result.undo });
          toast('Undone. They are separate articles again.');
          closeModal('duplicatePickerModal');
        } catch (err) {
          undoBtn.disabled = false;
          toast(err.message, 'alert-error');
        }
      },
    }, 'Undo');
    // Not a count: a pick that was already in a group brings its whole
    // group along, so "merged N" would undercount.
    const message = result.outcome === 'merged'
      ? 'Merged. Your feed now shows these as one article.'
      : 'These were already merged.';
    render($('duplicatePickerList'),
      h('div', { class: 'flex flex-col items-center gap-3 p-4 text-center' },
        h('p', { class: 'text-sm' }, message),
        h('div', { class: 'flex flex-col gap-2 text-left' }, picks.map((pick) =>
          h('div', { class: 'flex items-center gap-3' },
            duplicateThumb(pick.item_thumbnail_url),
            h('p', { class: 'text-xs text-base-content/60 line-clamp-2 max-w-xs' },
              pick.item_title || pick.item_url)))),
        result.outcome === 'merged' ? undoBtn : null));
    $('duplicatePickerNone').textContent = 'Done';
  } catch (err) {
    if (token !== duplicatePicker.token) return;
    toast(err.message, 'alert-error');
    openDuplicatePicker(item, { anyTime: duplicatePicker.anyTime });
  }
}

function onDuplicatePickerClosed() {
  duplicatePicker.token += 1;
  duplicatePicker.selected.clear();
  duplicatePicker.item = null;
  if (!duplicatePicker.changed) return;
  duplicatePicker.changed = false;
  // The merged copy should leave the feed, and the one that stays should
  // carry the duplicate badge, so redraw what is on screen.
  if ($('readerModal').open) closeModal('readerModal');
  if (currentFeed && !currentList) reloadItems();
}

// ---------- duplicate review ----------

// Detection collapses two articles when one number clears a fixed cutoff.
// This is where you tell it when that was wrong, and where enough of those
// answers turn into a model that decides better than the cutoff did.
//
// One pair at a time, rather than a page of them. Judging whether two articles
// are the same story means actually reading both, and a list invites skimming
// the headlines and clicking down the column. It also makes "what am I looking
// at" unambiguous: there is one question on screen and the answers under it,
// plus Skip for a pair you cannot honestly call either way.

const duplicatesState = {
  // Pairs fetched and not yet answered. The queue is kept a few deep so
  // answering one shows the next immediately rather than after a round trip.
  queue: [],
  model: null,
  // Bumped on every reload and on leaving the view, so a response that arrives
  // late cannot paint over a queue it is no longer part of.
  token: 0,
  loading: false,
  done: false,
  // How many you have answered in this sitting, for the "N judged" line. The
  // model's own totals are the authority on how many exist.
  answered: 0,
  // Pairs answered in this sitting. The server filters out what you have
  // judged, but a refill already in flight when you answer was asked before
  // the verdict existed, so its reply can still carry that pair -- and the
  // queue it lands in no longer holds it to be deduplicated against.
  judged: new Set(),
};

// How many pairs to hold. Three is enough that the next one is always ready
// and the one after that is being decoded, without asking the server for a
// screenful of articles nobody may ever look at.
const DUPLICATES_AHEAD = 3;
const DUPLICATES_FETCH = 8;

// Pull the next pair's pictures into the browser cache while you are still
// reading this one. Without it the card appears instantly and then visibly
// fills in, which reads as slower than waiting would have.
function prefetchPairMedia(pair) {
  if (!pair) return;
  for (const article of [pair.candidate, pair.anchor]) {
    const urls = [article.item_image_url, ...(article.item_media || []).map((m) => m.poster || m.url)];
    for (const url of urls) {
      if (!url) continue;
      const img = new Image();
      img.decoding = 'async';
      img.src = url;
    }
  }
}

// Progress towards a model, with a mark at the point it starts deciding.
//
// The bar deliberately runs past that mark rather than ending at it: answers
// given afterwards still improve the model, and a bar that fills up and stops
// says the opposite.
function duplicateProgress(model, answered) {
  const judged = model.confirmed + model.rejected;
  const span = Math.max(model.needed * 2, judged + 2);
  const pct = (value) => `${Math.min(100, (value / span) * 100)}%`;

  const bar = h('div', { class: 'relative h-3 rounded-full bg-base-300 overflow-hidden' },
    h('div', {
      class: `h-full ${model.trained ? 'bg-success' : 'bg-primary'} transition-all duration-500`,
      style: `width:${pct(judged)}`,
    }));
  // The mark sits on top of the track rather than inside the fill, so it stays
  // visible once the fill has passed it.
  const mark = h('div', {
    class: 'absolute top-0 bottom-0 w-0.5 bg-base-content/40',
    style: `left:${pct(model.needed)}`,
  });
  bar.append(mark);

  const caption = model.trained
    ? `Aggy is learning from your ${judged} answers`
    : `${judged} of ${model.needed} before Aggy starts learning from them`;

  return h('div', { class: 'flex flex-col gap-1.5' },
    bar,
    h('div', { class: 'flex flex-wrap items-center gap-x-3 gap-y-1 text-xs' },
      h('span', { class: 'text-base-content/60' }, caption),
      h('span', { class: 'text-success font-semibold' }, `${model.confirmed} same`),
      h('span', { class: 'text-error font-semibold' }, `${model.rejected} different`),
      answered
        ? h('span', { class: 'text-base-content/40 ml-auto' }, `${answered} this session`)
        : null));
}

// What the model line says. It spends most of its life saying "not yet", and
// that state has to explain itself: a bare count reads as broken rather than
// as the beginning of something.
function duplicateModelPanel(model, answered) {
  const judged = model.confirmed + model.rejected;
  const pct = model.accuracy == null ? null : Math.round(model.accuracy * 100);

  let note;
  if (model.trained) {
    note = h('div', { class: 'flex flex-wrap items-center gap-2' },
      h('span', { class: 'text-xs text-base-content/60' },
        'Your answers now decide, not the fixed cutoff.'),
      pct != null
        ? h('span', { class: 'badge badge-sm badge-ghost' }, `${pct}% on held-out pairs`)
        : null,
      // Which signals actually separated the answers: a positive weight pushes
      // towards "same story", a negative one away from it.
      ...model.coefficients.slice(0, 3).map(([name, weight]) =>
        h('span', {
          class: `badge badge-sm ${weight >= 0 ? 'badge-success' : 'badge-error'} badge-outline`,
          title: `weight ${weight.toFixed(2)}`,
        }, `${weight >= 0 ? '↑' : '↓'} ${name}`)));
  } else if (judged >= model.needed) {
    note = h('p', { class: 'text-xs text-base-content/60' },
      'A model needs to have seen both answers. Everything judged so far points '
      + 'the same way, so there is no line to draw yet.');
  } else {
    note = h('p', { class: 'text-xs text-base-content/60' },
      'Until then the fixed cutoff decides, exactly as it does today. Your '
      + 'answers already count though: a pair you reject is never collapsed '
      + 'again, and one you confirm collapses now.');
  }

  return h('div', { class: 'rounded-box border border-base-300 bg-base-200 p-4 flex flex-col gap-3' },
    duplicateProgress(model, answered),
    note);
}

// The pair on screen: two feed cards side by side, and the two buttons.
function duplicatePairView(pair, onAnswer) {
  const stage = h('div', { class: 'flex flex-col gap-4' });

  const buttons = h('div', { class: 'flex flex-wrap justify-center items-center gap-3' });
  const differentBtn = h('button', {
    type: 'button', class: 'btn btn-error btn-outline gap-2 min-w-40',
    onclick: (e) => onAnswer(false, e.currentTarget),
  }, h('span', { class: 'text-lg leading-none' }, '✕'), 'Different');
  const sameBtn = h('button', {
    type: 'button', class: 'btn btn-success gap-2 min-w-40',
    onclick: (e) => onAnswer(true, e.currentTarget),
  }, h('span', { class: 'text-lg leading-none' }, '✓'), 'Same story');
  // For a pair too close to call, like two long posts on one subject. It
  // leaves the queue without teaching the model anything, which beats a
  // guess in either direction.
  const skipBtn = h('button', {
    type: 'button', class: 'btn btn-ghost gap-2',
    title: 'Not sure. Skip this pair without answering.',
    onclick: (e) => onAnswer(null, e.currentTarget),
  }, 'Skip');
  render(buttons, differentBtn, skipBtn, sameBtn);

  render(stage,
    // Stacked on a phone, side by side from `md` up. The cards carry their own
    // media and body, so on a narrow screen two columns would be two slivers.
    h('div', { class: 'grid grid-cols-1 md:grid-cols-2 gap-4 items-start' },
      itemCard(pair.candidate, { review: true }),
      itemCard(pair.anchor, { review: true })),
    buttons);
  return stage;
}

async function showFeedDuplicates(feedHash) {
  setView('duplicates');
  currentList = null;

  // Reuse the feed the list view already fetched when it is the same one, the
  // same way the graph does.
  if (!currentFeed || currentFeed.feed_name_hash !== feedHash) {
    try {
      currentFeed = await sdk.feedGet({ feed_name_hash: feedHash });
    } catch (err) {
      toast(err.message, 'alert-error');
      router.go('');
      return;
    }
  }

  render($('duplicatesBreadcrumb'),
    h('a', { href: `#/feed/${feedHash}` }, currentFeed.feed_name));
  startDuplicateReview();
}

function startDuplicateReview() {
  duplicatesState.token += 1;
  duplicatesState.queue = [];
  duplicatesState.model = null;
  duplicatesState.done = false;
  duplicatesState.answered = 0;
  duplicatesState.judged = new Set();
  // A request still in flight for the old token will not clear this itself,
  // and leaving it set would have the next refill wait on a promise whose
  // result is thrown away.
  duplicatesState.loading = false;
  render($('duplicatesModel'));
  render($('duplicatesBody'), spinner());
  refillDuplicateQueue().then(showNextDuplicatePair);
}

// Top the queue up, skipping pairs already in hand so a refill mid-session
// does not offer the same pair twice.
//
// Returns the in-flight request when there is one rather than doing nothing,
// so a caller that needs a pair *now* can wait on the refill already running
// instead of concluding there are none.
function refillDuplicateQueue() {
  if (duplicatesState.done) return Promise.resolve();
  if (duplicatesState.loading) return duplicatesState.loading;
  const token = duplicatesState.token;

  duplicatesState.loading = (async () => {
    try {
      const data = await sdk.feedDuplicateReview({
        feed_name_hash: currentFeed.feed_name_hash,
        limit: DUPLICATES_FETCH,
      });
      if (token !== duplicatesState.token) return;
      duplicatesState.model = data.model;
      const held = new Set(duplicatesState.queue.map(pairKeyOf));
      duplicatesState.queue.push(...data.pairs.filter((pair) => {
        const key = pairKeyOf(pair);
        return !held.has(key) && !duplicatesState.judged.has(key);
      }));
      // Done means the server had nothing at all, not that nothing it sent was
      // new: a refill while three pairs are still in hand gets those three
      // back, and treating that as "run out" would end the session early.
      if (!data.pairs.length) duplicatesState.done = true;
    } catch (err) {
      if (token === duplicatesState.token) toast(err.message, 'alert-error');
    } finally {
      if (token === duplicatesState.token) duplicatesState.loading = false;
    }
  })();
  return duplicatesState.loading;
}

function pairKeyOf(pair) {
  return [pair.candidate.item_hash, pair.anchor.item_hash].sort().join(':');
}

async function showNextDuplicatePair() {
  const token = duplicatesState.token;
  if (duplicatesState.model) {
    render($('duplicatesModel'),
      duplicateModelPanel(duplicatesState.model, duplicatesState.answered));
  }

  // Answering the last pair in hand while the next batch is still on its way
  // is not the same as having run out, so wait for the refill rather than
  // telling you there is nothing left.
  if (!duplicatesState.queue.length && !duplicatesState.done) {
    render($('duplicatesBody'), spinner());
    await refillDuplicateQueue();
    if (token !== duplicatesState.token) return;
  }

  const pair = duplicatesState.queue[0];
  if (!pair) {
    render($('duplicatesBody'), emptyState(
      '🧐',
      duplicatesState.answered ? 'That is everything for now' : 'Nothing to judge right now',
      'Every pair Aggy is unsure about has been answered or skipped. More will turn up as '
      + 'articles arrive and the similarity pass links them.'));
    return;
  }

  // The one after this, warmed while you read.
  prefetchPairMedia(duplicatesState.queue[1]);
  if (duplicatesState.queue.length <= DUPLICATES_AHEAD) refillDuplicateQueue();

  const onAnswer = async (isDuplicate, button) => {
    const token = duplicatesState.token;
    view.querySelectorAll('button').forEach((b) => { b.disabled = true; });
    button.classList.add('loading');
    try {
      if (isDuplicate === null) {
        // Skip: out of the queue for good, no verdict, nothing regrouped.
        await sdk.feedDuplicateSkip({
          feed_name_hash: currentFeed.feed_name_hash,
          candidate_hash: pair.candidate.item_hash,
          anchor_hash: pair.anchor.item_hash,
        });
        if (token !== duplicatesState.token) return;
        duplicatesState.judged.add(pairKeyOf(pair));
        duplicatesState.queue.shift();
        showNextDuplicatePair();
        return;
      }
      const result = await sdk.feedDuplicateVerdict({
        feed_name_hash: currentFeed.feed_name_hash,
        candidate_hash: pair.candidate.item_hash,
        anchor_hash: pair.anchor.item_hash,
        is_duplicate: isDuplicate,
      });
      if (token !== duplicatesState.token) return;
      duplicatesState.judged.add(pairKeyOf(pair));
      duplicatesState.queue.shift();
      duplicatesState.model = result.model;
      duplicatesState.answered += 1;
      if (result.outcome === 'split') toast('Put back in your feed', 'alert-success');
      else if (result.outcome === 'grouped') toast('Collapsed into one', 'alert-success');
      showNextDuplicatePair();
    } catch (err) {
      if (token !== duplicatesState.token) return;
      toast(err.message, 'alert-error');
      view.querySelectorAll('button').forEach((b) => { b.disabled = false; });
      button.classList.remove('loading');
    }
  };

  const view = duplicatePairView(pair, onAnswer);
  render($('duplicatesBody'), view);
}

// Animate a voted card shrinking away, then drop it from the DOM.
function collapseCard(card) {
  card.style.height = `${card.offsetHeight}px`;
  card.style.overflow = 'hidden';
  requestAnimationFrame(() => {
    card.style.transition = 'height 0.3s ease, opacity 0.3s ease';
    card.style.height = '0px';
    card.style.opacity = '0';
    card.style.pointerEvents = 'none';
  });
  setTimeout(() => card.remove(), 320);
}

async function voteItem(item, score) {
  try {
    await sdk.itemSetState({
      feed_hash: currentFeed.feed_name_hash,
      item_url_hash: item.item_hash,
      score,
      is_read: true,
    });
    item.item_user_score = score;
    refreshVoteRows(item);
    // voted items leave the feed unless the user opted to keep them visible.
    // Voting from the open article collapses the card behind it: the reader
    // stays put so you can finish reading, and the feed has already moved on
    // by the time you close it.
    if (!feedFilters.includeRead) {
      voteRowsFor(item).forEach((row) => {
        const card = row.closest('.card');
        if (card) collapseCard(card);
      });
    }
  } catch (err) {
    toast(err.message, 'alert-error');
  }
}

// ---------- lists ----------
// The current item + its list button while the list modal is open, so a save
// can update the card in place.
let listModalItem = null;
let listModalBtn = null;

// Bookmark icon; filled when the article is saved to at least one list.
function listIconSvg(filled) {
  const svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
  svg.setAttribute('viewBox', '0 0 24 24');
  svg.setAttribute('fill', filled ? 'currentColor' : 'none');
  svg.setAttribute('stroke', 'currentColor');
  svg.setAttribute('stroke-width', '1.8');
  svg.setAttribute('class', 'w-5 h-5');
  const path = document.createElementNS('http://www.w3.org/2000/svg', 'path');
  path.setAttribute('stroke-linecap', 'round');
  path.setAttribute('stroke-linejoin', 'round');
  path.setAttribute('d', 'M6.32 2.577a49.255 49.255 0 0111.36 0c1.497.174 2.57 '
    + '1.46 2.57 2.93V21a.75.75 0 01-1.085.67L12 18.089l-7.165 3.583A.75.75 0 '
    + '013.75 21V5.507c0-1.47 1.073-2.756 2.57-2.93z');
  svg.appendChild(path);
  return svg;
}

// The "add to list" button shown in each card's action row.
function listButton(item) {
  return h('button', {
    class: `btn btn-ghost btn-sm btn-square ${item.item_in_list ? 'text-primary' : 'text-base-content/60'}`,
    title: 'Add to a list',
    onclick: (e) => { e.stopPropagation(); openListModal(item, e.currentTarget); },
  }, listIconSvg(!!item.item_in_list));
}

// One row of the list checklist: a checkbox + name + item count.
function listChecklistRow(l) {
  return h('label', {
    class: 'label cursor-pointer justify-start gap-3 py-1.5 px-2 rounded-lg hover:bg-base-200',
  },
    h('input', {
      type: 'checkbox', class: 'checkbox checkbox-sm checkbox-primary',
      checked: !!l.list_contains_item, 'data-list-hash': l.list_name_hash,
    }),
    h('span', { class: 'label-text flex-1 min-w-0 truncate' }, l.list_name),
    h('span', { class: 'text-xs text-base-content/40' }, String(l.list_item_count ?? 0)));
}

async function openListModal(item, btn) {
  listModalItem = item;
  listModalBtn = btn || null;
  $('newListName').value = '';
  showModal('listModal');
  render($('listChecklist'), spinner());
  try {
    const lists = await sdk.listList({ item_url_hash: item.item_hash });
    renderListChecklist(lists);
  } catch (err) {
    render($('listChecklist'), h('p', { class: 'text-sm text-error py-2' }, err.message));
  }
}

function renderListChecklist(lists) {
  if (!lists.length) {
    render($('listChecklist'),
      h('p', { class: 'text-sm text-base-content/50 py-2' }, 'No lists yet — create one below.'));
    return;
  }
  render($('listChecklist'), lists.map(listChecklistRow));
}

// Create a new list from the inline field and add its (pre-checked) row without
// reloading, so any boxes the user already ticked stay ticked.
async function handleCreateList(e) {
  e.preventDefault();
  const name = $('newListName').value.trim();
  if (!name) return;
  try {
    const created = await sdk.listCreate({ list_name: name });
    $('newListName').value = '';
    const box = $('listChecklist');
    if (!box.querySelector('input')) render(box); // clear the "no lists yet" note
    box.append(listChecklistRow({ ...created, list_contains_item: true }));
  } catch (err) {
    toast(err.message, 'alert-error');
  }
}

async function handleListSave() {
  if (!listModalItem) return;
  const hashes = Array.from($('listChecklist').querySelectorAll('input:checked'))
    .map((i) => i.getAttribute('data-list-hash'));
  try {
    await sdk.listSetItemLists({
      item_url_hash: listModalItem.item_hash,
      list_hashes: hashes.join(','),
    });
    const inList = hashes.length > 0;
    listModalItem.item_in_list = inList;
    if (listModalBtn) {
      listModalBtn.classList.toggle('text-primary', inList);
      listModalBtn.classList.toggle('text-base-content/60', !inList);
      render(listModalBtn, listIconSvg(inList));
    }
    closeModal('listModal');
    toast(inList ? 'Saved to lists' : 'Removed from all lists');
    // while browsing a list, membership changes can add/remove the card
    if (currentList) loadListItems();
  } catch (err) {
    toast(err.message, 'alert-error');
  }
}

// ---------- reader ----------

// Reddit RSS content wraps everything in a "submitted by /u/x [link]
// [comments]" table that duplicates the title link, the author, and the
// original link already shown in the reader header — strip it.
function stripRedditBoilerplate(root, removeImage) {
  root.querySelectorAll('a').forEach((a) => {
    const t = a.textContent.trim();
    if (t === '[link]' || t === '[comments]') a.remove();
  });
  if (removeImage) {
    const img = root.querySelector('img');
    if (img) (img.closest('a') || img).remove();
  }
  root.querySelectorAll('td, p').forEach((el) => {
    const text = el.textContent.replace(/\s+/g, ' ').trim();
    if (/^submitted by\b/i.test(text) && text.length < 120) el.remove();
  });
  root.querySelectorAll('table').forEach((t) => {
    if (!t.textContent.trim() && !t.querySelector('img')) t.remove();
  });
}

function openReader(item) {
  readerDuplicateOpenToken += 1;
  $('readerTitle').textContent = item.item_title || 'Untitled';
  const parsed = parseItemContent(item);

  $('readerOpenLink').href = item.item_url;
  $('readerOpenLink').onclick = () => { recordItemOpen(item.item_hash, 'link'); };
  const menuButton = itemMenuButton(item, { cls: 'btn btn-ghost btn-sm btn-circle text-base-content/60' });
  render($('readerMenu'), menuButton);

  // Where it came from and who posted it sit in the header with the actions,
  // so they are there on the first scroll up from anywhere in the article.
  const inFeed = Boolean(currentFeed && !currentList);
  const copies = inFeed && item.item_duplicate_group ? (item.item_duplicate_count || 0) : 0;
  render($('readerMeta'),
    sourceBadge(item.item_source_name, item.item_source_color),
    item.item_author && h('span', { class: 'truncate max-w-[12rem]', title: item.item_author }, `by ${item.item_author}`),
    item.item_date_published && h('time', {
      class: 'shrink-0', datetime: item.item_date_published,
      title: new Date(item.item_date_published).toLocaleString(),
    }, timeAgo(item.item_date_published)),
    item.item_domain && h('span', { class: 'truncate max-w-[12rem]' }, item.item_domain),
    // the other sources carrying this story are listed with the related
    // articles; this is the shortcut to that page of the menu
    copies > 0 && h('button', {
      type: 'button',
      class: 'badge badge-ghost badge-xs text-base-content/50 hover:text-base-content',
      title: 'The same article from other sources',
      onclick: () => openItemMenu(menuButton, itemMenuEntries(item), { panel: 'related' }),
    }, `also in ${copies} other source${copies === 1 ? '' : 's'}`));

  // YouTube links embed the actual player; ingested media (gifs, videos,
  // galleries) takes the hero slot. Otherwise non-reddit articles keep
  // their images inline in the content and only reddit-style posts promote
  // a content image to the hero.
  const ytId = youtubeId(item.item_url);
  const media = ytId ? [] : item.item_media || [];
  const heroUrl = ytId || media.length
    ? null
    : item.item_image_url || (parsed.isReddit ? parsed.imageUrl : null);
  const mediaHost = $('readerMedia');
  if (ytId) {
    render(mediaHost, youtubeEmbed(ytId));
    // the content's thumbnails would just duplicate the player
    parsed.root.querySelectorAll('img').forEach((img) => (img.closest('a') || img).remove());
  } else if (media.length) {
    render(mediaHost, mediaGallery(media, item));
  } else if (heroUrl) {
    render(mediaHost, h('img', {
      src: heroUrl, class: 'rounded-lg max-w-full max-h-[60vh] object-contain mx-auto',
      alt: '', onerror: (e) => e.target.remove(),
    }));
  } else {
    render(mediaHost);
  }

  // item_content is sanitized server-side (bleach) before storage; it is the
  // only place raw HTML is intentionally rendered.
  if (parsed.isReddit) {
    // the hero media above already shows the content image
    stripRedditBoilerplate(parsed.root, media.length > 0 || parsed.imageFromContent);
  }
  if (parsed.root.textContent.trim() || parsed.root.querySelector('img')) {
    $('readerContent').innerHTML = parsed.root.innerHTML;
  } else if (!heroUrl && !media.length) {
    render($('readerContent'), h('p', {}, cleanExcerpt(item) || 'No content available.'));
  } else {
    render($('readerContent'));
  }
  // Vote without closing the article first: the same row the card carries,
  // at the foot of the piece you just read. A list has no recommendation
  // engine behind it, so it gets no vote row.
  render($('readerVotes'), currentFeed && !currentList
    ? [h('span', { class: 'text-xs text-base-content/50' }, 'How was this article?'),
      voteRow(item, { size: 'btn-md', padding: 'px-5' })]
    : []);

  // Moving from one article to another inside the open reader (a related
  // one, another copy) starts the new one from its top, header showing.
  closeItemMenu();
  resetReaderHeader();
  if (!$('readerModal').open) showModal('readerModal');
  $('readerScroll').scrollTop = 0;
  // ask now, so the related list is there by the time the menu is opened
  if (inFeed) fetchRelated(item).catch(() => {});

  if (currentFeed) {
    sdk.itemSetState({
      feed_hash: currentFeed.feed_name_hash,
      item_url_hash: item.item_hash,
      is_read: true,
    }).catch(() => {});
  }
  startReaderOpen(item);
}

// The reader's header gets out of the way while reading down and comes back
// on the first scroll up, however small, from anywhere in the article. It is
// always there at the top, where there is nothing yet to make room for.
function resetReaderHeader() {
  $('readerHeader').classList.remove('aggy-reader-header-hidden', 'aggy-reader-header-raised');
}

function initReaderHeader() {
  const scroller = $('readerScroll');
  const header = $('readerHeader');
  let last = 0;
  scroller.addEventListener('scroll', () => {
    // clamped to the real range: the rubber-band bounce past either end on a
    // phone would otherwise read as a scroll the other way
    const max = scroller.scrollHeight - scroller.clientHeight;
    const y = Math.min(Math.max(scroller.scrollTop, 0), Math.max(max, 0));
    const delta = y - last;
    if (!delta) return;
    last = y;
    header.classList.toggle('aggy-reader-header-raised', y > 0);
    header.classList.toggle('aggy-reader-header-hidden', delta > 0 && y > header.offsetHeight);
  }, { passive: true });
}

// ---------- opens ----------
// A vote says what you thought of an article; most articles never get one.
// Recording that one was opened, and for how long it was actually on screen,
// is the only evidence there is about the rest. Nothing ranks on it yet: the
// prediction experiments use it to find out what goes with an upvote.
//
// All of it is best effort. A failed report is dropped silently, because
// nothing the reader does may depend on bookkeeping.
let readerOpen = null; // { id: Promise<number|null>, visibleMs, since }

const openFeedHash = () => (currentFeed && !currentList ? currentFeed.feed_name_hash : null);

function recordItemOpen(itemHash, surface) {
  const feedHash = openFeedHash();
  if (!feedHash || !itemHash) return Promise.resolve(null);
  return sdk.itemOpened({ feed_hash: feedHash, item_url_hash: itemHash, surface })
    .then((r) => r.open_id)
    .catch(() => null);
}

function startReaderOpen(item) {
  finishReaderOpen();
  if (!openFeedHash()) return;
  readerOpen = {
    id: recordItemOpen(item.item_hash, 'reader'),
    visibleMs: 0,
    since: document.hidden ? null : performance.now(),
  };
}

// Time on screen, not time since opening: a reader left in a background tab
// is not being read.
function readerOpenSeconds(open) {
  const running = open.since == null ? 0 : performance.now() - open.since;
  return (open.visibleMs + running) / 1000;
}

function reportReaderOpen(open) {
  const seconds = readerOpenSeconds(open);
  open.id.then((id) => {
    if (id != null) sdk.itemOpenSeconds({ open_id: id, seconds }).catch(() => {});
  });
}

function finishReaderOpen() {
  if (!readerOpen) return;
  reportReaderOpen(readerOpen);
  readerOpen = null;
}

// Hiding the tab is often the last thing a page gets to see (a phone switching
// apps never fires an unload), so the time so far is reported then too. The
// server keeps the longest figure, so reporting again later is harmless.
document.addEventListener('visibilitychange', () => {
  if (!readerOpen) return;
  if (document.hidden) {
    if (readerOpen.since != null) {
      readerOpen.visibleMs += performance.now() - readerOpen.since;
      readerOpen.since = null;
    }
    reportReaderOpen(readerOpen);
  } else {
    readerOpen.since = performance.now();
  }
});

// ---------- sources ----------
async function loadSources() {
  const list = $('sourceList');
  render(list, spinner());
  try {
    const sources = await sdk.feedSources({ feed_name_hash: currentFeed.feed_name_hash });
    if (!sources.length) {
      render(list, emptyState('\u{1F517}', 'No sources',
        'Add sources to pull content into this feed',
        h('button', { class: 'btn btn-primary btn-sm', onclick: openAddSourceModal }, '+ Add Source')));
      return;
    }
    render(list, sources.map(sourceRow));
  } catch (err) {
    render(list, h('div', { class: 'text-center py-16 text-base-content/50' }, 'Failed to load sources'));
    toast(err.message, 'alert-error');
  }
  loadSourceReview();
}

// ---------- "Consider removing" ----------

const REVIEW_REASON_LABELS = {
  quiet: 'Gone quiet',
  broken: 'Broken',
  downvoted: 'Mostly downvoted',
};

// Sources the server thinks are no longer earning their place, shown above
// the source list. Hidden entirely when there are none: a healthy feed
// shouldn't carry an empty box.
async function loadSourceReview() {
  const box = $('sourceReview');
  if (!currentFeed) return;
  const feedHash = currentFeed.feed_name_hash;
  let rows = [];
  try {
    rows = await sdk.feedSourceReview({ feed_name_hash: feedHash });
  } catch (err) {
    // the review is a suggestion; failing to load it must not cost the list
    console.warn('Source review failed', err);
  }
  if (!currentFeed || currentFeed.feed_name_hash !== feedHash) return;
  if (!rows.length) {
    box.classList.add('hidden');
    render(box);
    return;
  }
  box.classList.remove('hidden');
  render(box,
    h('div', { class: 'border border-warning/40 bg-warning/5 rounded-lg p-3' },
      h('div', { class: 'font-medium text-sm mb-1' }, `Consider removing (${rows.length})`),
      h('div', { class: 'text-xs text-base-content/60 mb-3' },
        'These sources have gone quiet, keep failing, or bring in articles you mostly downvote.'),
      ...rows.map(sourceReviewCard)));
}

function sourceReviewCard({ source, reasons }) {
  return h('div', { class: 'flex flex-col sm:flex-row sm:items-start justify-between gap-2 sm:gap-3 p-3 bg-base-200 border border-base-300 rounded-lg mb-2 last:mb-0' },
    h('div', { class: 'min-w-0' },
      h('div', { class: 'font-medium text-sm flex items-center gap-2 flex-wrap' },
        h('span', {
          class: 'inline-block w-2.5 h-2.5 rounded-full flex-shrink-0',
          style: `background:${sourceColor(source.source_name, source.source_color)}`,
        }),
        source.source_name,
        ...reasons.map((r) => h('span', {
          class: `badge badge-sm whitespace-nowrap ${r.kind === 'broken' ? 'badge-error' : 'badge-warning'} badge-outline`,
        }, REVIEW_REASON_LABELS[r.kind] || r.kind))),
      ...reasons.map((r) => h('div', { class: 'text-xs text-base-content/60 mt-1 break-words' }, r.summary))),
    h('div', { class: 'flex gap-1 flex-shrink-0 flex-wrap sm:justify-end -ml-2 sm:ml-0' },
      h('button', {
        class: 'btn btn-ghost btn-xs',
        title: "Keep this source and don't suggest removing it for 90 days",
        onclick: () => keepReviewedSource(source),
      }, 'Keep it'),
      h('button', {
        class: 'btn btn-ghost btn-xs',
        title: 'Keep the source and its articles, but stop fetching it',
        onclick: () => setSourcePaused(source, true),
      }, 'Stop checking'),
      h('button', {
        class: 'btn btn-ghost btn-xs text-error',
        onclick: () => openRemoveSourceModal(source),
      }, 'Remove…')));
}

async function keepReviewedSource(source) {
  try {
    await sdk.sourceKeep({
      feed_name_hash: currentFeed.feed_name_hash,
      source_name_hash: source.source_name_hash,
    });
    toast(`Keeping "${source.source_name}"`);
    loadSourceReview();
  } catch (err) {
    toast(err.message, 'alert-error');
  }
}

async function setSourcePaused(source, paused) {
  try {
    await sdk.sourcePause({
      feed_name_hash: currentFeed.feed_name_hash,
      source_name_hash: source.source_name_hash,
      paused,
    });
    toast(paused
      ? `Stopped checking "${source.source_name}"`
      : `Checking "${source.source_name}" again`);
    loadSources();
  } catch (err) {
    toast(err.message, 'alert-error');
  }
}

// "60" -> "every hour", "1440" -> "daily" — for the source list row.
function intervalLabel(mins) {
  if (!mins) return '';
  if (mins % 1440 === 0) { const days = mins / 1440; return days === 1 ? 'daily' : `every ${days} days`; }
  if (mins % 60 === 0) { const hours = mins / 60; return hours === 1 ? 'hourly' : `every ${hours} hours`; }
  return `every ${mins} min`;
}

function sourceRow(source) {
  const count = source.source_item_count ?? 0;
  const isFeed = !!source.source_feed_hash;
  // Feed sources mirror another feed rather than fetching an RSS URL, so they
  // show the origin feed instead of a URL and skip the fetch-related actions.
  const subtitle = isFeed
    ? `\u{1F517} Feed: ${source.source_feed_name || source.source_name}`
    : source.source_url;
  const checked = source.source_last_ingested_at
    ? `checked ${timeAgo(source.source_last_ingested_at)}`
    : 'not checked yet';
  const interval = intervalLabel(source.source_ingest_interval_minutes);
  const paused = !!source.source_paused_at;
  const meta = isFeed
    ? `${count} article${count === 1 ? '' : 's'} · shared from another feed`
    : paused
      ? `${count} article${count === 1 ? '' : 's'} · paused ${timeAgo(source.source_paused_at)}`
      : `${count} article${count === 1 ? '' : 's'} · ${checked}${interval ? ` · checks ${interval}` : ''}`;
  const actions = [
    h('button', {
      class: 'btn btn-ghost btn-xs',
      title: 'Show only this source in the feed',
      onclick: () => viewSourceInFeed(source),
    }, 'View'),
  ];
  if (!isFeed) {
    actions.push(h('button', {
      class: 'btn btn-ghost btn-xs',
      title: 'Re-collect images, content and previews for this source',
      onclick: (e) => rescrapeSource(source, e.currentTarget),
    }, 'Re-scrape'));
    actions.push(h('button', {
      class: 'btn btn-ghost btn-xs',
      onclick: () => openEditSourceModal(source),
    }, 'Edit'));
    if (paused) {
      actions.push(h('button', {
        class: 'btn btn-ghost btn-xs',
        title: 'Start fetching this source again',
        onclick: () => setSourcePaused(source, false),
      }, 'Resume'));
    }
  }
  actions.push(h('button', {
    class: 'btn btn-ghost btn-xs text-error',
    onclick: () => (isFeed ? confirmDeleteSource(source) : openRemoveSourceModal(source)),
  }, 'Remove'));
  return h('div', { class: 'flex flex-col sm:flex-row sm:items-center justify-between gap-2 sm:gap-3 p-3 bg-base-200 border border-base-300 rounded-lg mb-2' },
    h('div', { class: 'min-w-0 w-full sm:w-auto' },
      h('div', { class: 'font-medium text-sm flex items-center gap-2' },
        h('span', {
          class: 'inline-block w-2.5 h-2.5 rounded-full flex-shrink-0',
          style: `background:${sourceColor(source.source_name, source.source_color)}`,
        }),
        source.source_name,
        paused && h('span', { class: 'badge badge-sm badge-ghost' }, 'Paused')),
      h('div', { class: 'text-xs text-base-content/40 truncate' }, subtitle),
      h('div', { class: 'text-xs text-base-content/60 mt-1' }, meta),
      source.source_last_ingest_error && h('div', { class: 'text-xs text-error mt-1' },
        `Last check failed: ${source.source_last_ingest_error}`)),
    h('div', { class: 'flex gap-1 flex-shrink-0 flex-wrap -ml-2 sm:ml-0' }, ...actions));
}

// Jump to the article list showing only this source, by seeding the source
// filter with just this one and switching back to the items tab.
function viewSourceInFeed(source) {
  feedFilters.sources = [source.source_name_hash];
  syncFilterControls();
  renderFilterSources();
  itemSkip = 0;
  switchFeedTab('items');
  loadFeedItems();
}

// Ask the API to re-collect content/images/previews (and regenerate
// embeddings) for this source's existing items, without re-ingesting the feed.
async function rescrapeSource(source, btn) {
  btn.disabled = true;
  const original = btn.textContent;
  btn.textContent = 'Re-scraping…';
  try {
    await sdk.sourceRescrape({
      feed_name_hash: currentFeed.feed_name_hash,
      source_name_hash: source.source_name_hash,
    });
    toast(`Re-scraping "${source.source_name}" — this runs in the background`);
  } catch (err) {
    toast(err.message, 'alert-error');
  } finally {
    btn.disabled = false;
    btn.textContent = original;
  }
}

async function openEditSourceModal(source) {
  editingSource = source;
  editingTemplate = null;
  $('editSourceTitle').textContent = `Edit ${source.source_name}`;
  $('editSourceName').value = source.source_name;
  $('editSourceColor').value = sourceColor(source.source_name, source.source_color);

  // custom intervals (set via the API) get their own option so they survive
  // a save that doesn't touch the frequency
  const intervalSelect = $('editSourceInterval');
  const saved = source.source_ingest_interval_minutes;
  if (saved && !Array.from(intervalSelect.options).some((o) => o.value === String(saved))) {
    intervalSelect.append(h('option', { value: String(saved) }, `Every ${saved} minutes`));
  }
  intervalSelect.value = saved ? String(saved) : '';

  const fields = $('editSourceFields');
  if (source.source_template_name_hash) {
    render(fields, spinner());
    showModal('editSourceModal');
    try {
      editingTemplate = await sdk.sourceTemplateGet({ name_hash: source.source_template_name_hash });
      const saved = source.source_template_parameters || {};
      render(fields,
        Object.entries(editingTemplate.parameters || {}).map(([key, param]) =>
          templateParamField(key, param, saved[key])));
    } catch (err) {
      // template no longer exists — fall back to editing the raw URL
      render(fields, editSourceUrlField(source));
    }
  } else {
    render(fields, editSourceUrlField(source));
    showModal('editSourceModal');
  }
}

function editSourceUrlField(source) {
  return h('div', { class: 'form-control mb-3' },
    h('label', { class: 'label' }, h('span', { class: 'label-text' }, 'RSS Feed URL')),
    h('input', {
      type: 'url', class: 'input input-bordered w-full', name: 'source_url',
      value: source.source_url, required: true,
    }));
}

async function handleUpdateSource() {
  if (!editingSource || !currentFeed) return;
  const name = $('editSourceName').value.trim();
  if (!name) { toast('Please enter a source name', 'alert-error'); return; }

  const intervalValue = $('editSourceInterval').value;
  const body = {
    feed_name_hash: currentFeed.feed_name_hash,
    source_name_hash: editingSource.source_name_hash,
    source_name: name,
    source_color: $('editSourceColor').value,
    // null resets the source to the server default frequency
    ingest_interval_minutes: intervalValue ? Number(intervalValue) : null,
  };

  const urlInput = $('editSourceFields').querySelector('input[name="source_url"]');
  if (urlInput) {
    const url = urlInput.value.trim();
    if (!url) { toast('Please enter a URL', 'alert-error'); return; }
    body.source_url = url;
  } else if (editingTemplate) {
    const parameters = {};
    let missing = null;
    $('editSourceFields').querySelectorAll('.input-error').forEach((el) => el.classList.remove('input-error'));
    $('editSourceFields').querySelectorAll('input, select').forEach((el) => {
      const value = el.type === 'checkbox' ? (el.checked ? 'on' : '') : el.value.trim();
      if (el.required && !value && !missing) missing = el;
      parameters[el.name] = value;
    });
    if (missing) {
      missing.classList.add('input-error');
      missing.focus();
      const label = (editingTemplate.parameters[missing.name] || {}).title || missing.name;
      toast(`"${label}" is required`, 'alert-error');
      return;
    }
    body.parameters = parameters;
  }

  try {
    await sdk.sourceUpdate({ body });
    closeModal('editSourceModal');
    toast(`Source "${name}" updated`);
    editingSource = null;
    editingTemplate = null;
    loadSources();
    // an ingest may run in the background after a URL change; refresh
    setTimeout(loadSources, 5000);
  } catch (err) {
    toast(err.message, 'alert-error');
  }
}

// The three ways to let go of a fetched source. A feed source (a mirror of
// another feed) has no articles of its own and is never fetched, so it keeps
// the plain confirm below.
function openRemoveSourceModal(source) {
  $('removeSourceTitle').textContent = `Remove "${source.source_name}"?`;
  const feedHash = currentFeed.feed_name_hash;
  const remove = async (removeArticles) => {
    try {
      await sdk.sourceDelete({
        feed_name_hash: feedHash,
        source_name_hash: source.source_name_hash,
        remove_articles: removeArticles,
      });
      closeModal('removeSourceModal');
      toast(removeArticles ? 'Source and its articles removed' : 'Source removed');
      loadSources();
    } catch (err) {
      toast(err.message, 'alert-error');
    }
  };
  $('removeSourceKeepBtn').onclick = () => remove(false);
  // the only answer here that can't be taken back asks twice
  const allBtn = $('removeSourceAllBtn');
  allBtn.dataset.armed = '';
  allBtn.querySelector('.font-medium').textContent = 'Remove with its articles';
  allBtn.onclick = () => {
    if (!allBtn.dataset.armed) {
      allBtn.dataset.armed = '1';
      allBtn.querySelector('.font-medium').textContent = 'Click again to remove with its articles';
      return;
    }
    remove(true);
  };
  const pauseBtn = $('removeSourcePauseBtn');
  pauseBtn.classList.toggle('hidden', !!source.source_paused_at);
  pauseBtn.onclick = async () => {
    closeModal('removeSourceModal');
    await setSourcePaused(source, true);
  };
  showModal('removeSourceModal');
}

function confirmDeleteSource(source) {
  confirmDialog({
    title: 'Remove Source',
    message: `Remove "${source.source_name}" from this feed?`,
    action: 'Remove',
    onConfirm: async () => {
      await sdk.sourceDelete({
        feed_name_hash: currentFeed.feed_name_hash,
        source_name_hash: source.source_name_hash,
      });
      toast('Source removed');
      loadSources();
    },
  });
}

// The Add Source window is a home view (suggestions plus the other ways to
// add a source) and one view per way. 'suggested' is the home view too.
const SOURCE_VIEW_TITLES = {
  home: 'Add Source',
  template: 'Choose a template',
  analyze: 'Add from a URL',
  feed: 'Add another feed',
};
let sourceView = 'home';

function switchSourceTab(tab) {
  if (tab === 'suggested') tab = 'home';
  sourceView = tab;
  $('sourceTabHome').classList.toggle('hidden', tab !== 'home');
  $('sourceTabTemplate').classList.toggle('hidden', tab !== 'template');
  $('sourceTabAnalyze').classList.toggle('hidden', tab !== 'analyze');
  $('sourceTabFeed').classList.toggle('hidden', tab !== 'feed');
  $('addSourceBackBtn').classList.toggle('hidden', tab === 'home');
  updateSourceTitle();
  $('addSourceBody').scrollTop = 0;
  if (tab === 'feed') loadFeedSourceOptions();
}

function updateSourceTitle() {
  $('addSourceTitle').textContent = sourceView === 'template' && selectedTemplate
    ? `Configure ${selectedTemplate.user_friendly_name || selectedTemplate.name}`
    : SOURCE_VIEW_TITLES[sourceView];
}

// The header's back arrow: one step back inside a view that has steps,
// otherwise back to the home view.
function sourceViewBack() {
  if (sourceView === 'template' && selectedTemplate) {
    clearTemplateSelection();
  } else if (sourceView === 'analyze' && $('analyzeInputStep').classList.contains('hidden')) {
    resetAnalyzeTab();
  } else {
    switchSourceTab('home');
  }
  $('addSourceBody').scrollTop = 0;
}

// List the user's other feeds as candidate feed-sources. The current feed and
// any feed already added as a source are excluded.
async function loadFeedSourceOptions() {
  const list = $('feedSourceList');
  render(list, spinner());
  try {
    const [feeds, existing] = await Promise.all([
      sdk.feedList(),
      sdk.feedSources({ feed_name_hash: currentFeed.feed_name_hash }),
    ]);
    const alreadySourced = new Set(
      existing.filter((s) => s.source_feed_hash).map((s) => s.source_feed_hash));
    const candidates = feeds.filter((f) =>
      f.feed_name_hash !== currentFeed.feed_name_hash
      && !alreadySourced.has(f.feed_name_hash));
    if (!candidates.length) {
      render(list, h('div', { class: 'p-4 text-center text-sm text-base-content/50' },
        'No other feeds available to add'));
      return;
    }
    render(list, candidates.map((f) =>
      h('div', { class: 'flex items-center justify-between gap-3 p-3 border-b border-base-300 last:border-0' },
        h('div', { class: 'min-w-0' },
          h('div', { class: 'font-medium text-sm truncate' }, f.feed_name),
          h('div', { class: 'text-xs text-base-content/50' },
            `${f.feed_item_count ?? 0} article${(f.feed_item_count ?? 0) === 1 ? '' : 's'}`)),
        h('button', {
          class: 'btn btn-primary btn-sm flex-shrink-0',
          onclick: (e) => handleAddFeedSource(f, e.currentTarget),
        }, 'Add'))));
  } catch (err) {
    render(list, h('div', { class: 'p-4 text-center text-sm text-base-content/50' },
      'Failed to load feeds'));
    toast(err.message, 'alert-error');
  }
}

async function handleAddFeedSource(feed, btn) {
  if (!currentFeed) return;
  if (btn) { btn.disabled = true; btn.textContent = 'Adding…'; }
  try {
    await sdk.sourceCreateFeed({
      feed_name_hash: currentFeed.feed_name_hash,
      source_feed_name_hash: feed.feed_name_hash,
    });
    closeModal('addSourceModal');
    toast(`Added feed "${feed.feed_name}" as a source`);
    loadSources();
  } catch (err) {
    if (btn) { btn.disabled = false; btn.textContent = 'Add'; }
    toast(err.message, 'alert-error');
  }
}

// ---------- add a source from a URL (From URL tab) ----------
//
// One entry point for both feeds and websites: the backend fetches the URL
// and reports whether it's an RSS/Atom feed (added directly) or an HTML page
// that needs the Ollama selector analysis below.

// The backend asks Ollama for candidate CSS selectors per rss-bridge
// parameter; the user can switch between candidates and watch the preview
// (rendered by rss-bridge itself) update before saving the source.
const ANALYZE_FIELDS = [
  { key: 'entry_element_selector', label: 'Article entries', required: true },
  { key: 'title_selector', label: 'Title', none: 'Page default' },
  { key: 'url_selector', label: 'Article link', none: 'First link in entry' },
  { key: 'author_selector', label: 'Author', none: 'None' },
  { key: 'time_selector', label: 'Published date', none: 'None' },
];

let analyzeState = null; // { suggestion, params } while the result step is open
let analyzePreviewSeq = 0; // ignore out-of-order preview responses
let detectedFeed = null; // { kind, url, template_name_hash } while the confirm step is open

function resetAnalyzeTab() {
  analyzeState = null;
  detectedFeed = null;
  analyzePreviewSeq += 1;
  $('analyzeInputStep').classList.remove('hidden');
  $('analyzeFeedStep').classList.add('hidden');
  $('analyzeResultStep').classList.add('hidden');
  $('analyzeProgress').classList.add('hidden');
  $('analyzeBtn').disabled = false;
}

// Analysis runs server-side as a background job (LLM passes can take minutes
// on CPU, longer than most reverse-proxy timeouts allow a request to live),
// so we start it and poll for the result every couple of seconds.
const ANALYZE_POLL_MS = 2000;
const ANALYZE_TIMEOUT_MS = 8 * 60 * 1000;

async function pollAnalyzeJob(jobId) {
  const started = Date.now();
  for (;;) {
    await new Promise((resolve) => setTimeout(resolve, ANALYZE_POLL_MS));
    const job = await sdk.sourceAnalyzeSuggestResult({ job_id: jobId });
    if (job.status === 'done') return job.result;
    if (Date.now() - started > ANALYZE_TIMEOUT_MS) {
      throw new Error('Analysis timed out — Ollama may be overloaded or the model is still loading');
    }
    const seconds = Math.round((Date.now() - started) / 1000);
    $('analyzeProgressText').textContent =
      `Asking Ollama for selectors — ${seconds}s. The first run after a restart is slowest (the model loads into memory).`;
  }
}

async function handleAddByUrl(e) {
  e.preventDefault();
  const url = $('analyzeUrl').value.trim();
  if (!url) return;
  const cookie = $('analyzeCookie').value.trim() || null;

  $('analyzeBtn').disabled = true;
  $('analyzeProgress').classList.remove('hidden');
  $('analyzeProgressText').textContent = 'Checking the URL…';
  try {
    // First find out what we're dealing with: an RSS/Atom feed we can add
    // straight away, or a website that needs the selector analysis.
    const detected = await sdk.sourceAnalyzeDetect({ body: { url, cookie } });
    // Both a real feed and a recognized video listing skip the selector
    // analysis entirely — they just need a name and a confirmation.
    if (detected.kind === 'feed' || detected.kind === 'video') {
      const isVideo = detected.kind === 'video';
      detectedFeed = {
        kind: detected.kind,
        url: isVideo ? url : (detected.feed_url || url),
        template_name_hash: detected.template_name_hash,
      };
      $('analyzeFeedNotice').textContent = isVideo
        ? '✓ Recognized as a video listing. Read as metadata only, nothing is downloaded.'
        : '✓ Detected an RSS/Atom feed. No scraping needed.';
      $('analyzeFeedUrlLabel').textContent = isVideo ? 'Listing URL' : 'Feed URL';
      $('analyzeFeedName').value = detected.suggested_source_name || '';
      $('analyzeFeedUrl').textContent = detectedFeed.url;
      $('analyzeInputStep').classList.add('hidden');
      $('analyzeFeedStep').classList.remove('hidden');
      return;
    }

    $('analyzeProgressText').textContent =
      'Scraping the page and asking Ollama for selectors — this can take a minute or two…';
    const job = await sdk.sourceAnalyzeSuggest({ body: { url, cookie } });
    const suggestion = await pollAnalyzeJob(job.job_id);
    // custom: fields where the user typed a selector instead of picking one
    analyzeState = { suggestion, params: { ...suggestion.defaults }, custom: {} };
    $('analyzeSourceName').value = suggestion.suggested_source_name || '';
    renderAnalyzeFields();
    $('analyzeInputStep').classList.add('hidden');
    $('analyzeResultStep').classList.remove('hidden');
    loadAnalyzePreview();
  } catch (err) {
    toast(err.message, 'alert-error');
  } finally {
    $('analyzeBtn').disabled = false;
    $('analyzeProgress').classList.add('hidden');
  }
}

// Add a source straight from a detected RSS/Atom feed URL (no scraping).
async function handleAddDetectedFeed() {
  if (!detectedFeed || !currentFeed) return;
  const name = $('analyzeFeedName').value.trim();
  if (!name) { toast('Please enter a source name', 'alert-error'); return; }

  const btn = $('analyzeFeedAddBtn');
  btn.disabled = true;
  try {
    if (detectedFeed.kind === 'video') {
      await sdk.sourceTemplateCreate({
        body: {
          source_template_name_hash: detectedFeed.template_name_hash,
          feed_hash: currentFeed.feed_name_hash,
          source_name: name,
          parameters: { url: detectedFeed.url },
        },
      });
    } else {
      await sdk.sourceCreate({
        feed_name_hash: currentFeed.feed_name_hash,
        source_name: name,
        source_url: detectedFeed.url,
      });
    }
    closeModal('addSourceModal');
    toast(`Source "${name}" added`);
    resetAnalyzeTab();
    $('analyzeUrl').value = '';
    loadSources();
    // the first ingest runs in the background; refresh to pick up its result
    setTimeout(loadSources, 5000);
  } catch (err) {
    toast(err.message, 'alert-error');
  } finally {
    btn.disabled = false;
  }
}

// A candidate's extracted samples, one per line so it's obvious where each
// title/link ends and the next begins (a bad parse looks like one long run).
function analyzeFieldSamples(field) {
  if (analyzeState.custom[field.key]) return [];
  const candidates = analyzeState.suggestion.candidates[field.key] || [];
  const current = candidates.find((c) => c.selector === analyzeState.params[field.key]);
  return current ? current.samples : [];
}

const ANALYZE_CUSTOM = '__custom__';

function renderAnalyzeFields() {
  render($('analyzeFields'), ANALYZE_FIELDS.map((field) => {
    const candidates = analyzeState.suggestion.candidates[field.key] || [];
    const isCustom = !!analyzeState.custom[field.key];

    const select = h('select', {
      class: 'select select-bordered select-sm w-full font-mono',
      onchange: (e) => {
        if (e.target.value === ANALYZE_CUSTOM) {
          analyzeState.custom[field.key] = true;
        } else {
          analyzeState.custom[field.key] = false;
          analyzeState.params[field.key] = e.target.value;
          if (field.key === 'time_selector') {
            // the bridge needs the matching PHP format alongside the selector
            const chosen = candidates.find((c) => c.selector === e.target.value);
            analyzeState.params.time_format = (chosen && chosen.time_format) || '';
          }
          scheduleAnalyzePreview();
        }
        renderAnalyzeFields();
      },
    },
      field.none ? h('option', {
        value: '', selected: !isCustom && !analyzeState.params[field.key],
      }, `(${field.none})`) : null,
      candidates.map((c) => h('option', {
        value: c.selector,
        selected: !isCustom && analyzeState.params[field.key] === c.selector,
      }, `${c.selector}  (${c.match_count} match${c.match_count === 1 ? '' : 'es'})`)),
      h('option', { value: ANALYZE_CUSTOM, selected: isCustom }, 'Custom selector…'));

    // free-text override, so a wrong or missing suggestion is always fixable
    const customInput = isCustom && h('input', {
      type: 'text',
      class: 'input input-bordered input-sm w-full font-mono mt-1',
      value: analyzeState.params[field.key] || '',
      placeholder: field.required ? 'div.article' : '.byline a',
      oninput: (e) => { analyzeState.params[field.key] = e.target.value.trim(); scheduleAnalyzePreview(); },
    });

    // the date needs a parse format next to its selector; keep it editable so
    // an off-by-hours or misparsed date can be corrected by hand
    const showTimeFormat = field.key === 'time_selector'
      && (isCustom || analyzeState.params.time_selector);
    const timeFormatInput = showTimeFormat && h('div', { class: 'mt-1' },
      h('label', { class: 'label py-0' },
        h('span', { class: 'label-text-alt text-base-content/50' },
          'Date format (PHP date(), e.g. Y-m-d\\TH:i:sP or d/m/Y H:i)')),
      h('input', {
        type: 'text',
        class: 'input input-bordered input-sm w-full font-mono',
        value: analyzeState.params.time_format || '',
        oninput: (e) => { analyzeState.params.time_format = e.target.value.trim(); scheduleAnalyzePreview(); },
      }));

    const samples = analyzeFieldSamples(field);
    return h('div', { class: 'form-control mb-2' },
      h('label', { class: 'label py-1' },
        h('span', { class: 'label-text text-xs font-medium' },
          field.label + (field.required ? ' *' : ''))),
      select,
      customInput,
      timeFormatInput,
      samples.length ? h('div', { class: 'mt-0.5' },
        samples.map((s) => h('div', { class: 'text-xs text-base-content/40 truncate' }, `‣ ${s}`))) : null);
  }));
}

const scheduleAnalyzePreview = debounce(loadAnalyzePreview, 500);

async function loadAnalyzePreview() {
  if (!analyzeState) return;
  const seq = ++analyzePreviewSeq;
  const rendered = !!analyzeState.suggestion.rendered;
  $('analyzePreviewStatus').textContent = rendered
    ? 'rendering in a headless browser…'
    : 'rendering via rss-bridge…';
  render($('analyzePreview'), h('div', { class: 'p-6' }, spinner()));
  try {
    const preview = await sdk.sourceAnalyzePreview({
      body: { parameters: analyzeState.params, rendered },
    });
    if (seq !== analyzePreviewSeq || !analyzeState) return;
    $('analyzePreviewStatus').textContent =
      `${preview.items.length} item${preview.items.length === 1 ? '' : 's'}`;
    if (!preview.items.length) {
      render($('analyzePreview'), h('div', { class: 'p-4 text-center text-sm text-base-content/50' },
        'No items — try a different "Article entries" selector'));
      return;
    }
    render($('analyzePreview'), preview.items.map((item) =>
      h('div', { class: 'flex gap-3 px-3 py-2 border-b border-base-300 last:border-b-0' },
        item.image && h('img', {
          src: item.image, class: 'w-14 h-14 object-cover rounded flex-shrink-0', loading: 'lazy',
        }),
        h('div', { class: 'min-w-0' },
          h('a', {
            class: 'text-sm font-medium link link-hover', href: item.url || '#',
            target: '_blank', rel: 'noopener',
          }, item.title || '(no title)'),
          (item.author || item.date_published) && h('div', { class: 'text-xs text-base-content/40' },
            [item.author, item.date_published].filter(Boolean).join(' · ')),
          item.excerpt && h('div', { class: 'text-xs text-base-content/60 line-clamp-2' },
            item.excerpt)))));
  } catch (err) {
    if (seq !== analyzePreviewSeq || !analyzeState) return;
    $('analyzePreviewStatus').textContent = '';
    render($('analyzePreview'), h('div', { class: 'p-4 text-sm text-error' }, err.message));
  }
}

async function handleCreateAnalyzedSource() {
  if (!analyzeState || !currentFeed) return;
  const name = $('analyzeSourceName').value.trim();
  if (!name) { toast('Please enter a source name', 'alert-error'); return; }

  const btn = $('analyzeAddBtn');
  btn.disabled = true;
  try {
    if (analyzeState.suggestion.rendered) {
      // the articles only exist after the page runs, so the source keeps its
      // selectors and is scraped by aggy itself rather than by rss-bridge
      await sdk.sourceCreateScraped({
        body: {
          feed_hash: currentFeed.feed_name_hash,
          source_name: name,
          parameters: analyzeState.params,
          rendered: true,
        },
      });
    } else {
      await sdk.sourceTemplateCreate({
        body: {
          source_template_name_hash: analyzeState.suggestion.template_name_hash,
          feed_hash: currentFeed.feed_name_hash,
          source_name: name,
          parameters: analyzeState.params,
        },
      });
    }
    closeModal('addSourceModal');
    toast(`Source "${name}" added`);
    resetAnalyzeTab();
    $('analyzeUrl').value = '';
    loadSources();
    // the first ingest runs in the background; refresh to pick up its result
    setTimeout(loadSources, 5000);
  } catch (err) {
    toast(err.message, 'alert-error');
  } finally {
    btn.disabled = false;
  }
}

// ---------- bulk import ----------

// Wizard for onboarding many sources at once: pick a platform and provide
// subscription data (export file, pasted list, or username), review the
// detected sources and assign each to a feed, then import.

// Reddit's official data export can take up to 30 days, so we offer a
// browser-console script that pulls subscriptions instantly instead.
const REDDIT_EXPORT_SCRIPT = `(async () => {
  const subs = [];
  let after = null;

  do {
    const url = new URL('https://www.reddit.com/subreddits/mine/subscriber.json');
    url.searchParams.set('limit', '100');
    if (after) url.searchParams.set('after', after);

    const res = await fetch(url, { credentials: 'include' });
    if (!res.ok) throw new Error(\`Request failed: \${res.status} \${res.statusText}\`);

    const json = await res.json();
    for (const child of json.data.children) {
      subs.push(child.data.display_name_prefixed);
    }
    after = json.data.after;
  } while (after);

  subs.sort((a, b) => a.localeCompare(b));
  console.log(\`Found \${subs.length} subscriptions\`);
  console.table(subs);

  const blob = new Blob([subs.join('\\n')], { type: 'text/plain' });
  const a = document.createElement('a');
  a.href = URL.createObjectURL(blob);
  a.download = 'my-subreddits.txt';
  a.click();

  window.mySubs = subs;
})();`;

const IMPORT_PLATFORMS = {
  reddit: {
    label: 'Reddit',
    help: 'While logged in to reddit.com, open your browser console '
      + '(F12 → Console), paste the copied script, and press Enter — it downloads '
      + 'my-subreddits.txt with all your subscriptions. Upload or paste that below.',
    script: REDDIT_EXPORT_SCRIPT,
    fileAccept: '.csv,.txt,text/csv,text/plain',
    textPlaceholder: 'r/selfhosted\nr/alligators\nhttps://www.reddit.com/r/aquariums',
  },
  youtube: {
    label: 'YouTube',
    help: 'Upload subscriptions.csv from Google Takeout (takeout.google.com → '
      + 'deselect all → YouTube → subscriptions only), or paste channel links or @handles below.',
    fileAccept: '.csv,text/csv',
    textPlaceholder: '@veritasium\nhttps://www.youtube.com/@kurzgesagt\nUCXuqSBlHAE6Xw-yeJA0Tunw',
  },
  bluesky: {
    label: 'Bluesky',
    help: 'Enter a Bluesky handle — every account it follows is fetched via '
      + "Bluesky's public API, no login needed.",
    username: true,
  },
  opml: {
    label: 'RSS / OPML',
    help: 'Upload the OPML file exported by your RSS reader or podcast app '
      + '(Feedly, Inoreader, NewsBlur, AntennaPod, ...). Folders can become feeds.',
    fileAccept: '.opml,.xml,text/xml,text/x-opml',
    textPlaceholder: 'or paste OPML here',
  },
};

let importState = { platform: 'reddit', candidates: [], feeds: [] };

function openImportModal() {
  importState = { platform: importState.platform, candidates: [], feeds: [] };
  selectImportPlatform(importState.platform);
  setImportStep('input');
  showModal('importModal');
  // feeds populate the per-row dropdowns on the review step
  sdk.feedList().then((feeds) => { importState.feeds = feeds; }).catch(() => {});
}

function setImportStep(step) {
  $('importStepInput').classList.toggle('hidden', step !== 'input');
  $('importStepReview').classList.toggle('hidden', step !== 'review');
  $('importStepResults').classList.toggle('hidden', step !== 'results');
}

function selectImportPlatform(platform) {
  importState.platform = platform;
  const cfg = IMPORT_PLATFORMS[platform];
  render($('importPlatformTabs'),
    Object.entries(IMPORT_PLATFORMS).map(([key, p]) =>
      h('a', {
        role: 'tab',
        class: `tab${key === platform ? ' tab-active' : ''}`,
        onclick: () => selectImportPlatform(key),
      }, p.label)));
  $('importHelp').textContent = cfg.help;
  $('importScriptControl').classList.toggle('hidden', !cfg.script);
  $('importFileControl').classList.toggle('hidden', !cfg.fileAccept);
  $('importTextControl').classList.toggle('hidden', !cfg.textPlaceholder);
  $('importUsernameControl').classList.toggle('hidden', !cfg.username);
  if (cfg.fileAccept) $('importFile').setAttribute('accept', cfg.fileAccept);
  $('importFile').value = '';
  $('importText').value = '';
  $('importText').placeholder = cfg.textPlaceholder || '';
}

async function copyImportScript() {
  const cfg = IMPORT_PLATFORMS[importState.platform];
  if (!cfg.script) return;
  try {
    await navigator.clipboard.writeText(cfg.script);
    toast('Script copied — paste it into the browser console on reddit.com');
  } catch {
    toast('Couldn\'t access the clipboard — copy the script manually', 'alert-error');
  }
}

const readFileText = (file) => new Promise((resolve, reject) => {
  const reader = new FileReader();
  reader.onload = () => resolve(reader.result);
  reader.onerror = () => reject(new Error(`Couldn't read ${file.name}`));
  reader.readAsText(file);
});

async function handleImportParse() {
  const cfg = IMPORT_PLATFORMS[importState.platform];
  const body = { platform: importState.platform };
  if (cfg.username) {
    body.username = $('importUsername').value.trim();
    if (!body.username) { toast('Enter a handle first', 'alert-error'); return; }
  } else {
    // file and pasted text are combined so users can top up an export
    const parts = [];
    const file = $('importFile').files[0];
    try {
      if (file) parts.push(await readFileText(file));
    } catch (err) {
      toast(err.message, 'alert-error');
      return;
    }
    if ($('importText').value.trim()) parts.push($('importText').value);
    body.data = parts.join('\n');
    if (!body.data.trim()) { toast('Upload a file or paste your subscriptions first', 'alert-error'); return; }
  }

  const btn = $('importParseBtn');
  btn.disabled = true;
  btn.textContent = 'Looking up…';
  try {
    const parsed = await sdk.importParse({ body });
    // rows keep UI state (selected + target feed) alongside the candidate
    const defaultFeed = importState.feeds.length === 1 ? importState.feeds[0].feed_name_hash : '';
    importState.candidates = parsed.candidates.map((c) => ({
      ...c,
      selected: !c.error,
      feedHash: defaultFeed,
    }));
    render($('importWarnings'), (parsed.warnings || []).map((w) =>
      h('div', { class: 'text-xs text-warning' }, w)));
    $('importGroupFeedsBtn').classList.toggle('hidden',
      !importState.candidates.some((c) => c.group));
    $('importSelectAll').checked = true;
    renderImportFeedOptions();
    renderImportCandidates();
    setImportStep('review');
  } catch (err) {
    toast(err.message, 'alert-error');
  } finally {
    btn.disabled = false;
    btn.textContent = 'Find sources';
  }
}

// The bulk-assign dropdown mirrors the per-row feed dropdowns.
function renderImportFeedOptions() {
  render($('importAssignFeed'),
    h('option', { value: '' }, 'Pick a feed…'),
    importState.feeds.map((f) => h('option', { value: f.feed_name_hash }, f.feed_name)));
}

function importFeedSelect(row) {
  return h('select', {
    class: `select select-bordered select-xs${row.feedHash ? '' : ' select-warning'}`,
    onchange: (e) => { row.feedHash = e.target.value; renderImportCandidates(); },
  },
    h('option', { value: '', selected: !row.feedHash }, 'Pick a feed…'),
    importState.feeds.map((f) =>
      h('option', { value: f.feed_name_hash, selected: row.feedHash === f.feed_name_hash }, f.feed_name)));
}

function renderImportCandidates() {
  const rows = importState.candidates;
  const selected = rows.filter((r) => r.selected);
  $('importSelectedCount').textContent =
    `${selected.length} of ${rows.length} selected`;
  $('importCreateBtn').disabled = !selected.length || selected.some((r) => !r.feedHash);
  $('importCreateBtn').textContent = selected.length
    ? `Import ${selected.length} source${selected.length === 1 ? '' : 's'}`
    : 'Import';

  render($('importCandidateList'), rows.map((row) =>
    h('div', { class: `flex items-center gap-2 px-3 py-2 border-b border-base-300 last:border-b-0${row.error ? ' opacity-50' : ''}` },
      h('input', {
        type: 'checkbox', class: 'checkbox checkbox-sm checkbox-primary flex-shrink-0',
        checked: row.selected, disabled: !!row.error,
        onchange: (e) => { row.selected = e.target.checked; renderImportCandidates(); },
      }),
      h('div', { class: 'flex-1 min-w-0' },
        h('input', {
          type: 'text', class: 'input input-ghost input-xs w-full font-medium px-0',
          value: row.name, title: 'Source name (editable)',
          onchange: (e) => { row.name = e.target.value.trim() || row.name; },
        }),
        h('div', { class: `text-xs truncate ${row.error ? 'text-error' : 'text-base-content/40'}` },
          row.error || [row.group, row.url].filter(Boolean).join(' · '))),
      row.error ? null : importFeedSelect(row))));
}

function applyImportFeedToSelected() {
  const feedHash = $('importAssignFeed').value;
  if (!feedHash) { toast('Pick a feed to assign first', 'alert-error'); return; }
  importState.candidates.forEach((row) => { if (row.selected) row.feedHash = feedHash; });
  renderImportCandidates();
}

// Inline feed creation so the wizard works before any feed exists. The new
// feed only fills in selected rows that don't have a feed picked yet —
// dropdowns the user already set are left alone.
async function createImportFeed() {
  const name = prompt('Name for the new feed:');
  if (!name || !name.trim()) return;
  try {
    const feed = await sdk.feedCreate({ feed_name: name.trim() });
    if (!importState.feeds.some((f) => f.feed_name_hash === feed.feed_name_hash)) {
      importState.feeds.push(feed);
    }
    renderImportFeedOptions();
    $('importAssignFeed').value = feed.feed_name_hash;
    importState.candidates.forEach((row) => {
      if (row.selected && !row.feedHash) row.feedHash = feed.feed_name_hash;
    });
    renderImportCandidates();
    toast(`Feed "${feed.feed_name}" created and assigned to unassigned selected sources`);
  } catch (err) {
    toast(err.message, 'alert-error');
  }
}

// OPML folders map naturally onto Aggy feeds: create a feed per folder and
// assign each source to its folder's feed.
async function createImportFeedsFromGroups() {
  const groups = [...new Set(importState.candidates.map((c) => c.group).filter(Boolean))];
  if (!groups.length) return;
  const btn = $('importGroupFeedsBtn');
  btn.disabled = true;
  try {
    for (const group of groups) {
      // feed/create returns the existing feed when the name is already taken
      const feed = await sdk.feedCreate({ feed_name: group });
      if (!importState.feeds.some((f) => f.feed_name_hash === feed.feed_name_hash)) {
        importState.feeds.push(feed);
      }
      importState.candidates.forEach((row) => {
        if (row.group === group) row.feedHash = feed.feed_name_hash;
      });
    }
    renderImportFeedOptions();
    renderImportCandidates();
    toast(`Assigned sources to ${groups.length} feed${groups.length === 1 ? '' : 's'} from folders`);
  } catch (err) {
    toast(err.message, 'alert-error');
  } finally {
    btn.disabled = false;
  }
}

async function handleImportCreate() {
  const rows = importState.candidates.filter((r) => r.selected);
  if (!rows.length) return;
  if (rows.some((r) => !r.feedHash)) {
    toast('Every selected source needs a feed', 'alert-error');
    return;
  }

  const btn = $('importCreateBtn');
  btn.disabled = true;
  btn.textContent = 'Importing…';
  try {
    const response = await sdk.importCreate({
      body: {
        sources: rows.map((r) => ({
          feed_name_hash: r.feedHash,
          source_name: r.name,
          source_url: r.url,
          template_name_hash: r.template_name_hash,
          template_parameters: r.template_parameters,
        })),
      },
    });
    renderImportResults(response);
    setImportStep('results');
    loadFeeds();
  } catch (err) {
    toast(err.message, 'alert-error');
  } finally {
    btn.disabled = false;
    renderImportCandidates();
  }
}

function renderImportResults(response) {
  const failed = response.results.filter((r) => r.status !== 'created');
  const feedName = (hash) =>
    (importState.feeds.find((f) => f.feed_name_hash === hash) || {}).feed_name || '';
  render($('importResultsBody'),
    h('div', { class: 'stats stats-horizontal shadow-none border border-base-300 w-full mb-3' },
      h('div', { class: 'stat py-2' },
        h('div', { class: 'stat-title text-xs' }, 'Imported'),
        h('div', { class: 'stat-value text-lg text-success' }, String(response.created))),
      h('div', { class: 'stat py-2' },
        h('div', { class: 'stat-title text-xs' }, 'Already existed'),
        h('div', { class: 'stat-value text-lg' }, String(response.duplicates))),
      h('div', { class: 'stat py-2' },
        h('div', { class: 'stat-title text-xs' }, 'Failed'),
        h('div', { class: 'stat-value text-lg text-error' }, String(response.errors)))),
    response.created
      ? h('p', { class: 'text-xs text-base-content/60 mb-3' },
          'Articles will roll in over the next hour or so as each new source is checked for the first time.')
      : null,
    failed.length
      ? h('div', { class: 'max-h-[40vh] overflow-y-auto border border-base-300 rounded-lg' },
          failed.map((r) =>
            h('div', { class: 'px-3 py-2 border-b border-base-300 last:border-b-0' },
              h('div', { class: 'text-sm font-medium' },
                r.source_name,
                h('span', { class: 'text-base-content/40 font-normal' }, ` → ${feedName(r.feed_name_hash)}`)),
              h('div', { class: `text-xs ${r.status === 'error' ? 'text-error' : 'text-base-content/50'}` },
                r.detail || r.status))))
      : null);
}

// ---------- source templates ----------

// Which service produces a template's feed. Aggy's own templates fetch the
// site directly; the other two go through a bridge, and RSSHub's imported
// catalog is large enough that saying so matters.
const PROVIDER_BADGE = {
  'Built-in': 'badge-primary',
  'RSS-Bridge': 'badge-secondary',
  'RSSHub': 'badge-accent',
};

// How the source will be read, when it isn't a plain feed.
const KIND_BADGE = {
  ytdlp: { label: 'Video', title: 'Read with yt-dlp: metadata only, nothing is downloaded' },
  html: { label: 'Scraped', title: 'Read by applying CSS selectors to the page' },
};

function templateBadges(t) {
  const badges = [];
  if (t.provider) {
    badges.push(h('span', {
      class: `badge badge-sm ${PROVIDER_BADGE[t.provider] || 'badge-ghost'}`,
      title: `Feed provided by ${t.provider}`,
    }, t.provider));
  }
  const kind = KIND_BADGE[t.kind];
  if (kind) {
    badges.push(h('span', { class: 'badge badge-sm badge-outline', title: kind.title }, kind.label));
  }
  return badges;
}

// The line under a template's name: which site it pulls from, and what it
// will ask for. Imported route names are often just "User posts", so the
// domain is what tells two of them apart.
function templateMeta(t) {
  const bits = [];
  if (t.site_domain) bits.push(t.site_domain);
  const required = t.required_parameters || [];
  if (required.length) {
    bits.push(`needs ${required.join(', ')}`);
  } else {
    bits.push('no setup needed');
  }
  if (t.optional_parameter_count) {
    bits.push(`${t.optional_parameter_count} optional`);
  }
  return h('div', { class: 'text-xs text-base-content/40 mt-0.5' }, bits.join(' · '));
}

function openAddSourceModal() {
  showModal('addSourceModal');
  clearTemplateSelection();
  resetAnalyzeTab();
  searchTemplates();
  // hold the home view back until we know whether there are suggestions, so
  // it doesn't rearrange itself under the person's finger
  $('sourceHomeLoading').classList.remove('hidden');
  $('sourceSuggestedSection').classList.add('hidden');
  $('sourceOptionsSection').classList.add('hidden');
  switchSourceTab('home');
  loadSuggestions();
}

// Lay out the home view. With suggestions they lead, and the other ways to
// add a source sit in a compact row pinned below them; without, the other
// ways lead as full cards and the suggestions shrink to a line of status
// text underneath.
function layoutSourceHome(hasSuggestions) {
  $('sourceHomeLoading').classList.add('hidden');
  $('sourceSuggestedSection').classList.remove('hidden');
  $('sourceOptionsSection').classList.remove('hidden');
  $('sourceSuggestedSection').classList.toggle('order-last', !hasSuggestions);
  $('sourceOptionsSection').toggleAttribute('data-compact', hasSuggestions);
  $('suggestedIntro').classList.toggle('hidden', !hasSuggestions);
  $('suggestedHeading').textContent = hasSuggestions ? 'Suggested for this feed' : 'Suggestions';
  $('sourceOptionsHeading').textContent = hasSuggestions
    ? 'Or add one yourself' : 'How do you want to add a source?';
}

// ---------- suggested sources ----------

let suggestionPoll = null;

// Renders the suggestions on the home view and returns how many there are.
async function loadSuggestions() {
  const list = $('suggestedList');
  const badge = $('srcTabSuggestedCount');
  if (!currentFeed) { layoutSourceHome(false); return 0; }
  const feedHash = currentFeed.feed_name_hash;
  let data;
  try {
    data = await sdk.suggestionList({ feed_name_hash: feedHash });
  } catch (err) {
    render(list, h('div', { class: 'text-sm text-base-content/50' }, 'Couldn\'t load suggestions'));
    layoutSourceHome(false);
    return 0;
  }
  if (!currentFeed || currentFeed.feed_name_hash !== feedHash) return 0;
  const { suggestions, votes, votes_needed: needed, checking } = data;
  const total = data.total || suggestions.length;
  badge.textContent = total;
  badge.classList.toggle('hidden', !suggestions.length);
  $('suggestedRefreshBtn').disabled = checking || votes < needed;
  // with too few votes there is nothing to check; the message below says so
  $('suggestedRefreshBtn').classList.toggle('hidden', votes < needed);
  $('suggestedRefreshBtn').textContent = checking ? 'Checking…' : 'Check for more';

  clearTimeout(suggestionPoll);
  if (checking) suggestionPoll = setTimeout(loadSuggestions, 5000);

  if (!suggestions.length) {
    let message;
    if (votes < needed) {
      const more = needed - votes;
      message = `Vote on ${more} more article${more === 1 ? '' : 's'} in this feed and Aggy will start suggesting sources for it.`;
    } else if (checking) {
      message = 'Looking for sources now. This can take a minute.';
    } else if (data.last_checked_at) {
      message = `Nothing to suggest right now. Last checked ${timeAgo(data.last_checked_at)}.`;
    } else {
      message = 'No suggestions yet. Aggy looks once a day, or press "Check for more".';
    }
    render(list, h('div', { class: 'text-sm text-base-content/50' }, message));
    layoutSourceHome(false);
    return 0;
  }
  const waiting = total - suggestions.length;
  render(list, [
    ...suggestions.map(suggestionCard),
    waiting > 0 && h('div', { class: 'text-xs text-base-content/50 mt-2' },
      `${waiting} more after these. Add or dismiss one to see the next.`),
  ]);
  layoutSourceHome(true);
  return suggestions.length;
}

function suggestionCard(s) {
  const titles = (s.titles || []).filter(Boolean);
  const nameInput = h('input', {
    type: 'text', class: 'input input-bordered input-sm w-full hidden mt-2', value: s.label,
    'aria-label': 'Source name',
  });
  const addBtn = h('button', { class: 'btn btn-primary btn-sm px-5' }, 'Add');
  addBtn.onclick = () => addSuggestion(s, nameInput, addBtn);
  return h('div', { class: 'p-3 bg-base-200 border border-base-300 rounded-lg mb-2 last:mb-0' },
    h('div', { class: 'flex flex-col sm:flex-row sm:items-start justify-between gap-2' },
      h('div', { class: 'min-w-0' },
        h('div', { class: 'font-medium text-sm flex items-center gap-2 flex-wrap' },
          s.label,
          h('span', { class: 'badge badge-sm badge-ghost whitespace-nowrap' }, s.source_type)),
        h('div', { class: 'text-xs text-base-content/70 mt-1' },
          'Best recent post',
          s.best_title && ': ',
          s.best_title && (s.best_url
            ? h('a', { class: 'link', href: s.best_url, target: '_blank', rel: 'noopener noreferrer' }, s.best_title)
            : s.best_title),
          ` is a ${s.best_percent}% match for this feed.`),
        h('div', { class: 'text-xs text-base-content/50 mt-0.5' }, s.why),
        titles.length ? h('ul', { class: 'text-xs text-base-content/50 mt-1 list-disc ml-4' },
          titles.map((t) => h('li', { class: 'truncate' }, t))) : null),
      h('div', { class: 'flex gap-1 flex-shrink-0 justify-end' },
        h('button', {
          class: 'btn btn-ghost btn-sm',
          title: "Don't suggest this source again",
          onclick: () => dismissSuggestion(s),
        }, 'Not interested'),
        addBtn)),
    nameInput);
}

async function addSuggestion(s, nameInput, btn) {
  btn.disabled = true;
  try {
    await sdk.suggestionAdd({
      feed_name_hash: currentFeed.feed_name_hash,
      candidate_key: s.candidate_key,
      source_name: nameInput.value.trim() || s.label,
    });
    toast(`Source "${nameInput.value.trim() || s.label}" added`);
    loadSuggestions();
    loadSources();
    setTimeout(loadSources, 5000);
  } catch (err) {
    btn.disabled = false;
    // most likely a name clash: let the person pick another name
    nameInput.classList.remove('hidden');
    nameInput.focus();
    toast(err.message, 'alert-error');
  }
}

async function dismissSuggestion(s) {
  try {
    await sdk.suggestionDismiss({
      feed_name_hash: currentFeed.feed_name_hash,
      candidate_key: s.candidate_key,
    });
    loadSuggestions();
  } catch (err) {
    toast(err.message, 'alert-error');
  }
}

async function refreshSuggestions() {
  try {
    await sdk.suggestionRefresh({ feed_name_hash: currentFeed.feed_name_hash });
    setTimeout(loadSuggestions, 500);
  } catch (err) {
    toast(err.message, 'alert-error');
  }
}

async function searchTemplates() {
  // An empty query returns the full template list (alphabetized); a query
  // filters and sorts it by fuzzy-match relevance.
  const query = $('templateSearch').value.trim();
  const list = $('templateList');
  try {
    const templates = await sdk.sourceTemplateSearch({ query });
    if (!templates.length) {
      render(list, h('div', { class: 'p-4 text-center text-sm text-base-content/50' }, 'No templates found'));
      return;
    }
    render(list, templates.map((t) =>
      h('div', {
        class: 'p-3 border-b border-base-300 last:border-b-0 cursor-pointer hover:bg-base-300 transition-colors',
        onclick: () => selectTemplate(t.name_hash),
      },
        h('div', { class: 'flex items-center gap-2 flex-wrap' },
          h('span', { class: 'font-medium text-sm' }, t.user_friendly_name || t.name),
          ...templateBadges(t)),
        templateMeta(t),
        t.description && h('div', { class: 'text-xs text-base-content/50 line-clamp-2 mt-0.5' }, t.description))));
  } catch (err) {
    toast(err.message, 'alert-error');
  }
}

async function selectTemplate(hash) {
  try {
    const tmpl = await sdk.sourceTemplateGet({ name_hash: hash });
    selectedTemplate = tmpl;
    // swap the modal from browse mode to a clean configure view
    updateSourceTitle();
    // keep the provenance visible while configuring: which service will fetch
    // this, from which site, and how it will be read
    render($('templateAbout'),
      h('div', { class: 'flex items-center gap-2 flex-wrap' }, ...templateBadges(tmpl)),
      tmpl.site_domain && h('div', { class: 'text-xs text-base-content/40 mt-1' }, tmpl.site_domain),
      tmpl.description && h('div', { class: 'text-xs text-base-content/50 mt-1' }, tmpl.description));
    $('templateSearchBar').classList.add('hidden');
    $('templateList').classList.add('hidden');
    $('templateParams').classList.remove('hidden');
    $('addSourceBody').scrollTop = 0;
    const nameInput = $('templateSourceName');
    const baseName = tmpl.user_friendly_name || tmpl.name || '';
    nameInput.value = baseName;
    render($('templateParamFields'),
      Object.entries(tmpl.parameters || {}).map(([key, param]) => templateParamField(key, param)));

    // Suggest a distinct name from the first required text parameter until
    // the user edits the name field, so adding several sources from the same
    // template doesn't collide. Reddit sources read best as "r/name" and
    // "u/name"; other templates get "Template - value".
    let nameEdited = false;
    nameInput.oninput = () => { nameEdited = true; };
    const firstParam = $('templateParamFields').querySelector('input[type="text"][required]');
    if (firstParam) {
      const suggestName = (value) => {
        if (!value) return baseName;
        if (firstParam.name === 'subreddit') return `r/${value.replace(/^\/?r\//i, '')}`;
        if (firstParam.name === 'username' && /reddit/i.test(baseName)) return `u/${value.replace(/^\/?u\//i, '')}`;
        return `${baseName} - ${value}`;
      };
      firstParam.addEventListener('input', () => {
        if (nameEdited) return;
        nameInput.value = suggestName(firstParam.value.trim());
      });
    }
  } catch (err) {
    toast(err.message, 'alert-error');
  }
}

// Renders one template parameter input. `current` (optional) prefills the
// field with a previously saved value when editing an existing source.
function templateParamField(key, param, current) {
  const label = param.title || param.name || key;
  let input;
  if (param.type === 'select' && param.options) {
    const selected = current != null && current !== '' ? current : param.default;
    input = h('select', { class: 'select select-bordered w-full', name: key, required: !!param.required },
      Object.entries(param.options).map(([value, text]) =>
        h('option', { value, selected: value === selected }, text || value)));
  } else if (param.type === 'checkbox') {
    const checked = current != null ? current === 'on' : param.default === 'checked';
    input = h('input', { type: 'checkbox', class: 'checkbox', name: key, checked });
  } else {
    input = h('input', {
      type: param.type === 'number' ? 'number' : 'text',
      class: 'input input-bordered w-full',
      name: key,
      value: current != null && current !== '' ? current : (param.default || ''),
      placeholder: param.example || '',
      required: !!param.required,
    });
  }
  return h('div', { class: 'form-control mb-3' },
    h('label', { class: 'label' },
      h('span', { class: 'label-text' }, label + (param.required ? ' *' : ''))),
    input);
}

function clearTemplateSelection() {
  selectedTemplate = null;
  updateSourceTitle();
  $('templateSearchBar').classList.remove('hidden');
  $('templateList').classList.remove('hidden');
  $('templateParams').classList.add('hidden');
}

async function handleCreateSourceFromTemplate() {
  if (!selectedTemplate || !currentFeed) return;
  const name = $('templateSourceName').value.trim();
  if (!name) { toast('Please enter a source name', 'alert-error'); return; }

  const parameters = {};
  let missing = null;
  $('templateParamFields').querySelectorAll('.input-error').forEach((el) => el.classList.remove('input-error'));
  $('templateParamFields').querySelectorAll('input, select').forEach((el) => {
    const value = el.type === 'checkbox' ? (el.checked ? 'on' : '') : el.value.trim();
    if (el.required && !value && !missing) missing = el;
    parameters[el.name] = value;
  });
  if (missing) {
    missing.classList.add('input-error');
    missing.focus();
    const label = (selectedTemplate.parameters[missing.name] || {}).title || missing.name;
    toast(`"${label}" is required`, 'alert-error');
    return;
  }

  try {
    await sdk.sourceTemplateCreate({
      body: {
        source_template_name_hash: selectedTemplate.name_hash,
        feed_hash: currentFeed.feed_name_hash,
        source_name: name,
        parameters,
      },
    });
    closeModal('addSourceModal');
    toast(`Source "${name}" added`);
    loadSources();
    // the first ingest runs in the background; refresh to pick up its result
    setTimeout(loadSources, 5000);
  } catch (err) {
    toast(err.message, 'alert-error');
  }
}
