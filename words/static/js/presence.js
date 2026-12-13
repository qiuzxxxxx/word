(() => {
  function poll(task, interval) {
    let running = false;
    let timer;

    async function refresh() {
      clearTimeout(timer);
      if (document.hidden || running) return;
      running = true;
      const request = new AbortController();
      const deadline = setTimeout(() => request.abort(), 10000);
      try {
        await task(request.signal);
      } finally {
        clearTimeout(deadline);
        running = false;
        if (!document.hidden) timer = setTimeout(refresh, interval);
      }
    }

    document.addEventListener('visibilitychange', refresh);
    refresh();
  }

  const presence = document.querySelector('[data-web-presence]');
  if (presence) {
    poll(async signal => {
      try {
        await fetch(presence.dataset.webPresence, {
          method: 'POST',
          headers: { 'X-CSRFToken': presence.dataset.csrf },
          signal,
        });
      } catch {
        // Retry on the next visible interval.
      }
    }, 60000);
  }

  const online = document.querySelector('[data-control-online]');
  if (online) {
    const count = online.querySelector('[data-online-count]');
    const time = online.querySelector('[data-online-time]');
    const label = online.querySelector('[data-online-label]');
    poll(async signal => {
      try {
        const response = await fetch(online.dataset.controlOnline, {
          headers: { Accept: 'application/json' },
          cache: 'no-store',
          redirect: 'error',
          signal,
        });
        if (!response.ok) throw new Error('Unable to refresh online count');
        const result = await response.json();
        if (Number(count.textContent) !== result.count) count.textContent = result.count;
        label.textContent = '更新时间';
        time.textContent = result.updated_at;
      } catch {
        label.textContent = '刷新失败 · 上次更新';
      }
    }, 30000);
  }
})();
