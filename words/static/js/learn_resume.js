// Keep one ordered stream of writes. Retrying a lost response uses the same revision.
class LearnResumeSync {
  constructor(config, url, status, recover) {
    this.key = url.includes('review-resume') ? 'vocab-review-sync-outbox' : 'vocab-learn-sync-outbox';
    this.url = url;
    this.status = status;
    this.inFlight = null;
    this.conflict = false;
    this.state = { previous: config.revision, operation: null, queued: false, local: null };
    if (recover) {
      try {
        const pending = JSON.parse(window.vocabLocalStorage.getItem(this.key) || 'null');
        if (pending && (pending.previous === config.revision || pending.operation?.revision === config.revision)) {
          this.state = pending;
          if (pending.operation?.revision === config.revision) {
            this.state.previous = config.revision;
            this.state.operation = null;
            this.store();
          }
        }
      } catch (error) {
        // The account checkpoint is still available when browser storage is blocked.
      }
    }
    this.setStatus(config.snapshot ? '进度已同步' : '');
    window.addEventListener('online', () => this.flush());
  }

  get pending() {
    return this.state.queued || this.state.operation !== null;
  }

  setStatus(text) {
    if (this.status) this.status.textContent = text;
  }

  store() {
    try {
      if (this.pending) {
        window.vocabLocalStorage.setItem(this.key, JSON.stringify(this.state));
      } else {
        const saved = JSON.parse(window.vocabLocalStorage.getItem(this.key) || 'null');
        if (saved?.operation?.revision === this.state.previous) window.vocabLocalStorage.removeItem(this.key);
      }
    } catch (error) {
      // Saving to the account does not require browser storage.
    }
  }

  save(snapshot) {
    if (this.conflict) return Promise.resolve(false);
    this.state.local = snapshot;
    this.state.queued = true;
    return this.flush();
  }

  flush() {
    if (this.conflict) return Promise.resolve(false);
    if (!this.pending) return Promise.resolve(true);
    if (this.inFlight) {
      this.store();
      return this.inFlight;
    }
    this.inFlight = this.send().finally(() => { this.inFlight = null; });
    return this.inFlight;
  }

  async send() {
    this.setStatus('正在同步进度…');
    let queuedLocally = false;
    while (this.pending) {
      if (!this.state.operation) {
        const local = this.state.local;
        let snapshot = null;
        if (local) {
          const { words, v, ts, ...progress } = local;
          const queue = words.map(word => [word.id, word.interleave_no || 0]);
          snapshot = { ...progress, queue };
        }
        this.state.operation = { revision: crypto.randomUUID(), snapshot };
        this.state.queued = false;
      }
      this.store();
      const operation = this.state.operation;
      try {
        const body = JSON.stringify({ previous: this.state.previous, ...operation });
        const response = await fetch(this.url, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json', 'X-CSRFToken': VOCAB_API.getCsrf() },
          body: body,
          keepalive: new Blob([body]).size <= 60_000,
          signal: AbortSignal.timeout(8000),
        });
        const result = await VOCAB_API.parseResponse(response);
        if (response.status === 409) {
          this.conflict = true;
          this.setStatus('进度已在另一页面更新。返回后可继续最新进度。');
          return false;
        }
        if (!result.success) throw new Error(result.error);
        queuedLocally = result.queued === true;
        this.state.previous = operation.revision;
        this.state.operation = null;
        this.store();
      } catch (error) {
        this.setStatus('进度暂未同步，联网后可重试。');
        return false;
      }
    }
    this.setStatus(queuedLocally ? '进度已保存，等待云端同步' : '进度已同步');
    return true;
  }
}
