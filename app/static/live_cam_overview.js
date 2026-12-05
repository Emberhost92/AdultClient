(function (root) {
  'use strict';

  const domain = root.LiveCamDomain;
  let request;
  let timer;
  let entries = [];

  function element(tag, label, className) {
    const node = document.createElement(tag);
    if (label) node.textContent = label;
    if (className) node.className = className;
    return node;
  }

  function button(label, action) {
    const node = element('button', label);
    node.type = 'button';
    node.addEventListener('click', action);
    return node;
  }

  function card(row, context) {
    const node = element('article');
    node.className = 'cam-overview-card';
    node.dataset.modelId = row.id;
    const name = row.displayName || row.name;
    const thumbnail = button('', () => context.openSingle(row));
    thumbnail.className = 'cam-overview-thumbnail';
    thumbnail.setAttribute('aria-label', name + ' · Singlecam');
    const url = context.imageURL(row.cover || row.thumb || '');
    if (url) {
      const image = element('img');
      image.alt = '';
      image.loading = 'lazy';
      image.addEventListener('error', () => image.remove(), {once: true});
      image.src = url;
      thumbnail.append(image);
    }
    if (row.status === 'live') thumbnail.append(element('span', 'Live', 'cam-overview-live'));
    const provider = domain.SITES.find(([id]) => id === row.site)?.[1] || row.site;
    const profile = element('a', name);
    profile.href = context.profileURL(row);
    profile.target = '_blank';
    profile.rel = 'noopener noreferrer';
    node.append(thumbnail, profile, element('small', provider, 'muted'));
    return node;
  }

  function section(title) {
    const node = element('section', '', 'cam-overview-section');
    const content = element('div');
    node.append(element('h4', title), content);
    return {node, content};
  }

  function populate(content, rows, empty, context) {
    if (!rows.length) {
      content.replaceChildren(element('p', empty, 'muted'));
      return;
    }
    const grid = element('div', '', 'cam-overview-cards');
    grid.append(...rows.map(row => card(row, context)));
    content.replaceChildren(grid);
  }

  function leave() {
    request?.abort();
    request = null;
    clearInterval(timer);
    entries = [];
  }

  async function mount(panel, context, open) {
    leave();
    const current = new AbortController();
    request = current;

    const shortcuts = element('div', '', 'cam-overview-shortcuts');
    shortcuts.setAttribute('role', 'group');
    shortcuts.setAttribute('aria-label', 'Live-Schnellzugriffe');
    shortcuts.append(button('Favoriten & Merkliste', () => open('favs')),
      button('Gruppen', () => open('groups')), button('Statistiken', () => open('statistics')));
    const live = section('Jetzt live');
    const recent = section('Zuletzt angesehen');
    const sections = element('div', '', 'cam-overview-sections');
    sections.append(live.node, recent.node);
    panel.replaceChildren(element('h3', 'Deine Live-Übersicht'), shortcuts, sections);
    const status = element('p', 'Gespeicherte Live-Daten werden geladen …', 'muted');
    status.setAttribute('role', 'status');
    live.content.append(status);

    let running = false;
    let last = '';
    async function refresh() {
      if (running || current.signal.aborted) return;
      running = true;
      try {
        await root.LiveCamAnalytics.start();
        if (current.signal.aborted) return;
        const recorder=root.LiveCamAnalytics.recorder,watched=new Map();
        const remember=(id,at)=>{if(domain.room(id)&&at>0)watched.set(id,Math.max(watched.get(id)||0,at));};
        for(const [id,model] of Object.entries(recorder.store.value.models))remember(id,model.lastVisit);
        for(const [id,model] of Object.entries(recorder.data?.camclient?.models||{}))remember(id,model.last);
        for(const day of Object.values(recorder.data?.camclient?.days||{}))for(const [id,model] of Object.entries(day.models||{}))remember(id,model.sessions?.at(-1)?.[0]);
        const recentIds=[...watched].sort((a,b)=>b[1]-a[1]).slice(0,6).map(([id])=>id);
        const result = await context.modelsPost({op: 'overview', recent:recentIds}, current.signal);
        if (current.signal.aborted) return;
        if (!result.ok) throw Error(result.error);
        const key = JSON.stringify([result.live, result.recent]);
        if (key === last) return;
        last = key;
        const focusTag = document.activeElement?.tagName;
        const focused = document.activeElement?.closest('.cam-overview-card');
        const focusedSection = focused?.closest('.cam-overview-section');
        entries = [...new Map([...result.live, ...result.recent].map(row => [row.id, row])).values()];
        populate(live.content, result.live, 'Aktuell liegen keine frischen Live-Bestätigungen vor.', context);
        populate(recent.content, result.recent, 'Hier erscheinen Models aus deinem gespeicherten Verlauf.', context);
        if (!result.live.length) live.content.append(button('Räume öffnen', () => open('rooms')));
        if (focusedSection && panel.contains(focusedSection)) {
          [...focusedSection.querySelectorAll('.cam-overview-card')].find(card => card.dataset.modelId === focused.dataset.modelId)?.querySelector(focusTag)?.focus();
        }
      } catch (error) {
        if (current.signal.aborted) return;
        last = '';
        status.textContent = error?.message || 'Live-Daten konnten nicht geladen werden.';
        status.setAttribute('role', 'alert');
        live.content.replaceChildren(status, button('Erneut versuchen', refresh));
      } finally {
        running = false;
      }
    }
    timer = setInterval(() => { if (!document.hidden) refresh(); }, 30_000);
    await refresh();
  }

  root.LiveCamOverview = {
    mount,
    leave,
    get active() { return Boolean(request); },
    rooms() { return entries; },
  };
})(globalThis);
