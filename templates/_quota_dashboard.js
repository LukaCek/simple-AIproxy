(() => {
  'use strict';
  const id = name => document.getElementById(name);
  const el = (tag, cls, value) => {
    const node = document.createElement(tag);
    if (cls) node.className = cls;
    if (value !== undefined) node.textContent = String(value);
    return node;
  };
  const pageSize = 30;
  const nf = new Intl.NumberFormat(undefined, {maximumFractionDigits: 1});
  const df = new Intl.DateTimeFormat(undefined, {
    month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit', timeZoneName: 'short'
  });
  const num = value => Number.isFinite(value) ? nf.format(value) : '—';
  const validTime = ts => Number.isFinite(ts) && ts > 0 && Number.isFinite(new Date(ts * 1000).getTime());
  const datetime = ts => validTime(ts) ? df.format(ts * 1000) : 'Unknown';
  const now = () => Date.now() / 1000;
  let offset = 0, filter = '', snapshot = null, next = null, request = null, failed = false;
  let codexSignature = '', modelSignature = '', windowState = '';
  const expanded = new Set();

  function timeLeft(ts) {
    const seconds = Math.ceil(ts - now());
    if (seconds <= 0) return 'Reset due · awaiting data';
    const minutes = Math.ceil(seconds / 60);
    const days = Math.floor(minutes / 1440);
    const hours = Math.floor((minutes % 1440) / 60);
    return days ? days + 'd ' + hours + 'h'
      : hours ? hours + 'h ' + minutes % 60 + 'm' : minutes + 'm';
  }

  function clock(ts) {
    if (!validTime(ts)) return el('span', '', 'Reset time unknown');
    const t = el('time', '', timeLeft(ts));
    t.dateTime = new Date(ts * 1000).toISOString();
    t.dataset.reset = String(ts);
    t.title = datetime(ts);
    return t;
  }

  function empty(message) { return el('p', 'qd-empty', message); }
  function tag(label, state) {
    const node = el('span', 'qd-tag', label);
    if (state) node.dataset.state = state;
    return node;
  }
  function bar(remaining, label) {
    const node = el('div', 'qd-bar');
    const percent = Math.max(0, Math.min(100, remaining));
    const fill = el('div');
    fill.style.width = percent + '%';
    node.append(fill);
    node.dataset.level = percent === 0 ? 'empty' : percent <= 20 ? 'low' : 'normal';
    node.setAttribute('role', 'meter');
    node.setAttribute('aria-label', label);
    node.setAttribute('aria-valuemin', '0');
    node.setAttribute('aria-valuemax', '100');
    node.setAttribute('aria-valuenow', String(percent));
    return node;
  }

  function observerCurrent() { return !failed && snapshot?.status === 'ok'; }

  function fresh(w) {
    return observerCurrent() && !w.stale && validTime(w.observed_at)
      && now() - w.observed_at <= 360 && (!validTime(w.reset_at) || w.reset_at > now());
  }
  function windowName(w) {
    const s = w.window_seconds;
    const windows = [[18000, '5-hour window'], [86400, 'Daily window'],
      [604800, 'Weekly window'], [2592000, 'Monthly window']];
    for (const [seconds, label] of windows) {
      if (Number.isFinite(s) && Math.abs(s - seconds) <= seconds * 0.1) return label;
    }
    return w.window === 'primary' ? 'Primary window' : w.window === 'secondary' ? 'Secondary window'
      : w.window || 'Quota window';
  }

  function accounts(data) {
    const rows = new Map();
    for (const window of data?.codex ?? []) {
      if (!rows.has(window.provider)) rows.set(window.provider, []);
      rows.get(window.provider).push(window);
    }
    return [...rows].map(([name, windows]) => {
      const main = windows.filter(w => w.pool === 'main');
      const usable = w => fresh(w) && Number.isFinite(w.remaining_percent);
      const blocked = main.filter(w => usable(w) && w.remaining_percent === 0);
      const complete = main.length > 0 && main.every(usable);
      const state = blocked.length ? 'blocked' : complete ? 'capacity' : 'unknown';
      // A reset in one window is not enough if this account has another exhausted window.
      const reset = complete && blocked.length && blocked.every(w => validTime(w.reset_at))
        ? Math.max(...blocked.map(w => w.reset_at)) : null;
      return {name, windows, main, state, reset};
    });
  }

  function codexWindow(w) {
    const current = fresh(w), title = windowName(w);
    const known = Number.isFinite(w.remaining_percent);
    const node = el('div', 'qd-window');
    const head = el('div', 'qd-window-line');
    head.append(el('span', '', title), el('strong', !current ? 'qd-warning' : '',
      known ? num(w.remaining_percent) + '% left' + (current ? '' : ' · stale') : 'Unknown'));
    node.append(head);
    if (current && known) node.append(bar(w.remaining_percent, title + ' remaining'));
    const timing = el('small');
    if (current && validTime(w.reset_at)) timing.append('Reset in ', clock(w.reset_at), ' · ', datetime(w.reset_at));
    else timing.append(validTime(w.reset_at) ? 'Last reported reset: ' + datetime(w.reset_at) : 'Reset time unknown');
    node.append(timing);
    return node;
  }

  function collapsible(key, cls, summary, children) {
    const details = el('details', cls);
    details.open = expanded.has(key);
    details.addEventListener('toggle', () => {
      if (!details.isConnected) return;
      if (details.open) expanded.add(key);
      else expanded.delete(key);
    });
    details.append(summary, ...children);
    return details;
  }

  function accountCard(account) {
    const box = el('article', 'qd-account');
    const head = el('div', 'qd-account-head');
    const labels = {blocked: 'Limit reached', capacity: 'Quota left', unknown: 'Needs fresh data'};
    head.append(el('h3', '', account.name), tag(labels[account.state], account.state));
    box.append(head);
    const sub = el('p', 'qd-caption');
    if (account.reset) sub.append('Estimated unblock in ', clock(account.reset));
    else if (account.state === 'blocked') sub.append('Unblock time not confirmed');
    else if (account.state === 'unknown') sub.append('Availability cannot be inferred');
    else {
      const time = Math.min(...account.main.map(w => w.observed_at));
      sub.append('Observed ', datetime(time));
    }
    box.append(sub);
    const windows = el('div', 'qd-windows');
    if (account.main.length) windows.append(...account.main.map(codexWindow));
    else windows.append(el('small', '', 'No main account quota reported.'));
    box.append(windows);
    const extra = new Map();
    for (const window of account.windows.filter(w => w.pool !== 'main')) {
      if (!extra.has(window.pool)) extra.set(window.pool, []);
      extra.get(window.pool).push(window);
    }
    if (extra.size) {
      const pools = [...extra].map(([name, ws]) => {
        const node = el('div', 'qd-windows');
        node.append(el('p', 'qd-metric', name), ...ws.map(codexWindow));
        return node;
      });
      box.append(collapsible(JSON.stringify(['pool', account.name]), 'qd-extra',
        el('summary', 'qd-caption', 'Additional pools (' + extra.size + ')'), pools));
    }
    return box;
  }

  function metric(label, value, caption) {
    const box = el('div');
    const number = el('p', 'qd-number');
    number.append(value);
    box.append(el('p', 'qd-metric', label), number, el('p', 'qd-caption', caption));
    return box;
  }

  function renderAccounts() {
    const scope = accounts(snapshot);
    const view = id('q-account-view').value, order = id('q-sort').value;
    const sig = JSON.stringify([view, order, failed, scope]);
    if (sig === codexSignature) return;
    codexSignature = sig;
    const capacity = scope.filter(a => a.state === 'capacity').length;
    const blocked = scope.filter(a => a.state === 'blocked').length;
    const unknown = scope.length - capacity - blocked;
    const reset = scope.filter(a => a.reset).sort((a, b) => a.reset - b.reset)[0];
    id('q-summary').replaceChildren(
      metric('Accounts with quota left', scope.length ? String(capacity) : '—',
        scope.length ? 'Of ' + scope.length + ' accounts with reported windows' : 'No account windows reported'),
      metric('Accounts at a limit', scope.length ? String(blocked) : '—',
        scope.length ? (unknown === 1 ? '1 account needs fresh data' : unknown + ' accounts need fresh data')
          : 'Waiting for observations'),
      metric('Next known unblock', reset ? clock(reset.reset) : '—', reset
        ? reset.name + ' · ' + datetime(reset.reset) : 'No confirmed unblock time')
    );
    const rank = {blocked:0, unknown:1, capacity:2};
    const byName = (a,b) => a.name.localeCompare(b.name);
    const rows = scope.filter(a => view === 'all' || a.state === view);
    rows.sort((a,b) => order === 'name' ? byName(a,b)
      : order === 'reset' ? (a.reset ?? Infinity) - (b.reset ?? Infinity) || byName(a,b)
      : rank[a.state] - rank[b.state] || byName(a,b));
    id('q-codex').replaceChildren(...(rows.length ? rows.map(accountCard)
      : [empty(scope.length ? 'No accounts match this status.' : 'No cached Codex quota windows in this view.')]));
  }

  function modelWindow(w) {
    const box = el('div', 'qd-window');
    const unit = String(w.unit ?? 'Quota').replaceAll('_', ' ');
    const timedOut = validTime(w.reset_at) && w.reset_at <= now();
    const available = observerCurrent() && !w.stale && !w.partial && !timedOut && Number.isFinite(w.remaining);
    box.append(el('p', 'qd-metric', unit + ' · ' + (w.source ?? 'unknown')),
      el('p', '', available ? num(w.remaining) + ' / ' + num(w.limit) + ' remaining'
        : w.partial ? 'Partial coverage · remaining unknown'
        : w.stale || !observerCurrent() || timedOut ? 'Stale · remaining unconfirmed' : 'Remaining unknown'));
    if (available && Number.isFinite(w.limit) && w.limit > 0) box.append(bar(w.remaining / w.limit * 100, unit + ' remaining'));
    if (w.used !== undefined) box.append(el('small', '', 'Local used ' + num(w.used) + ' · reserved ' + num(w.reserved)));
    box.append(el('p', 'qd-caption', String(w.scope ?? 'unknown').replaceAll('_', ' ')
      + (validTime(w.reset_at) ? ' · reset ' + datetime(w.reset_at) : '')));
    return box;
  }

  function modelCard(row) {
    const day = row.day ?? {}, minute = row.minute ?? {};
    const summary = el('summary');
    const inner = el('span', 'qd-row-inner');
    const name = el('span', 'qd-model-name', row.model);
    name.append(el('span', 'qd-model-meta', ' · ' + row.provider + (row.configured ? '' : ' · historical')));
    inner.append(name, el('span', 'qd-model-meta', num(day.attempts) + ' attempts / 24h'),
      el('span', day.rate_limited > 0 ? 'qd-model-meta qd-warning' : 'qd-model-meta',
        num(day.rate_limited) + ' rate limited / 24h'));
    summary.append(inner);
    const body = el('div', 'qd-model-body');
    body.append(el('p', 'qd-caption', 'Health: ' + num(row.health_score) + ' · Circuit (shadow): ' + (row.circuit_shadow || '—')));
    if (validTime(row.retry_at)) {
      const retry = el('p', 'qd-warning', 'Reported retry: ');
      retry.append(clock(row.retry_at), ' · ', datetime(row.retry_at)); body.append(retry);
    }
    const stats = el('div', 'qd-model-stats');
    for (const [label, value] of [
      ['Active / 60s', minute.active], ['Reported tokens / 24h', day.reported_tokens],
      ['Estimated tokens / 24h', day.estimated_tokens], ['Reserved / 24h', day.reserved_tokens],
      ['Missing usage / 24h', day.missing_usage], ['Unbounded estimates', day.unbounded_estimates],
      ['Would exceed / 24h', day.would_exceed]
    ]) {
      const stat = el('div', 'qd-stat');
      stat.append(el('p', 'qd-metric', label), el('strong', '', num(value)));
      stats.append(stat);
    }
    body.append(stats);
    if (row.windows?.length) body.append(...row.windows.map(modelWindow));
    else body.append(el('p', 'qd-caption', 'Quota unknown · local usage only.'));
    return collapsible(JSON.stringify(['model', row.provider, row.model]), 'qd-detail', summary, [body]);
  }

  function renderModels() {
    const rows = snapshot?.models ?? [];
    const validity = rows.flatMap(row => (row.windows ?? []).map(w => validTime(w.reset_at) && w.reset_at <= now()));
    const sig = JSON.stringify([observerCurrent(), rows, validity]);
    if (sig === modelSignature) return;
    modelSignature = sig;
    id('q-models').replaceChildren(...(rows.length ? rows.map(modelCard)
      : [empty(snapshot ? 'No matching model observations.' : 'No model observations loaded.')]));
  }

  function render() {
    renderAccounts();
    renderModels();
    const length = snapshot?.models?.length ?? 0;
    id('q-count').textContent = snapshot
      ? (length ? (offset + 1) + '–' + (offset + length) + ' of ' + snapshot.total : '0') + ' model endpoints'
      : '';
    id('q-prev').disabled = !!request || offset === 0;
    id('q-next').disabled = !!request || next === null;
    id('q-clear').hidden = !filter;
    id('q-diagnostics').textContent = snapshot ? 'Saved ' + datetime(snapshot.persisted_at)
      + ' · Observer errors: ' + num(snapshot.observer_errors) + ' · Capacity drops: ' + num(snapshot.capacity_drops) : '';
    id('q-notes').replaceChildren(...(snapshot?.notes ?? []).map(note => el('li', '', note)));
  }

  function setStatus(s) {
    if (id('q-status').textContent !== s) id('q-status').textContent = s;
  }

  async function refresh({replace = false, force = false} = {}) {
    if ((!force && document.hidden) || (request && !replace)) return;
    if (request) request.abort();
    const controller = new AbortController();
    request = controller;
    const timeout = setTimeout(() => controller.abort(), 5000);
    id('q-refresh').disabled = true;
    id('q-prev').disabled = id('q-next').disabled = true;
    try {
      const response = await fetch('/admin/api/quotas?' + new URLSearchParams({
        provider: filter, offset: String(offset), limit: String(pageSize)
      }), {cache: 'no-store', signal: controller.signal});
      if (!response.ok) throw new Error('Unavailable');
      const data = await response.json();
      if (request !== controller) return;
      snapshot = data;
      failed = false;
      next = data.next_offset ?? null;
      setStatus((data.status === 'ready' || data.status === 'ok' ? 'Observer ready'
        : 'Observer: ' + String(data.status ?? 'unknown').replaceAll('_', ' '))
        + (filter ? ' · Filter: ' + filter : '') + ' · Snapshot: ' + datetime(data.generated_at));
    } catch {
      if (request !== controller) return;
      failed = true;
      setStatus('Could not refresh quota data. Previously shown numbers are not current.');
    } finally {
      clearTimeout(timeout);
      if (request === controller) {
        request = null;
        id('q-refresh').disabled = false;
        render();
      }
    }
  }

  function changePage(page, provider) {
    offset = page;
    filter = provider;
    snapshot = null;
    next = null;
    failed = false;
    setStatus('Loading observations…');
    refresh({replace: true, force: true});
    render();
  }

  function updateClocks() {
    if (document.hidden) return;
    const state = JSON.stringify((snapshot?.codex ?? []).map(fresh));
    if (state !== windowState) { windowState = state; renderAccounts(); }
    renderModels();
    for (const t of document.querySelectorAll('.quota-dashboard time[data-reset]')) {
      const text = timeLeft(Number(t.dataset.reset));
      if (t.textContent !== text) t.textContent = text;
    }
  }
  id('q-account-view').addEventListener('change', renderAccounts);
  id('q-sort').addEventListener('change', renderAccounts);
  id('q-refresh').addEventListener('click', () => refresh({force: true}));
  id('q-provider-form').addEventListener('submit', event => {
    event.preventDefault();
    changePage(0, id('q-filter').value.trim());
  });
  id('q-clear').addEventListener('click', () => { id('q-filter').value = ''; changePage(0, ''); });
  id('q-prev').addEventListener('click', () => { if (offset > 0) changePage(Math.max(0, offset - pageSize), filter); });
  id('q-next').addEventListener('click', () => { if (next !== null) changePage(next, filter); });
  document.addEventListener('visibilitychange', () => { if (!document.hidden) { updateClocks(); refresh(); } });
  render();
  refresh();
  setInterval(refresh, 10000);
  setInterval(updateClocks, 1000);
})();
