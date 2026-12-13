(function () {
  'use strict';

  const dialog = document.getElementById('achievementCelebration');
  if (!dialog) return;
  const url = dialog.dataset.url;
  const gallery = document.getElementById('achievementsCard');
  const recent = document.getElementById('recentAchievements');
  const grid = document.getElementById('achievementGrid');
  const toggle = document.getElementById('toggleAchievements');
  const wornDisplay = document.getElementById('wornAchievement');
  const profileWorn = document.getElementById('profileWornAchievement');
  const galleryStatus = document.getElementById('achievementStatus');
  const emblem = document.getElementById('achievementCelebrationArt');
  const heading = document.getElementById('achievementCelebrationTitle');
  const rule = document.getElementById('achievementCelebrationRule');
  const date = document.getElementById('achievementCelebrationDate');
  const quote = document.getElementById('achievementCelebrationQuote');
  const picks = document.getElementById('achievementCelebrationPicks');
  const wearButton = document.getElementById('achievementCelebrateWear');
  const modalStatus = document.getElementById('achievementCelebrationStatus');
  const categories = {streak: '连续打卡', words: '单词数量', accuracy: '正确率', time: '学习时长', special: '特殊成就'};
  const dismissed = new Set();
  const unconfirmed = new Set();
  let channel;
  try { channel = new BroadcastChannel(window.vocabStorageKey('achievements')); } catch (error) { /* optional tab sync */ }

  let pending = [];
  let batch = [];
  let selected;
  let restoredFocus;
  let openTimer;
  let checking = false;
  let checkAgain = false;
  let writing = false;
  let fullData;

  function node(tag, className, text) {
    const element = document.createElement(tag);
    if (className) element.className = className;
    if (text) element.textContent = text;
    return element;
  }

  function badgeArt(badge) {
    const art = node('span', 'achievement-art');
    art.setAttribute('aria-hidden', 'true');
    if (Number.isInteger(badge.art) && badge.art >= 0 && badge.art < 14) {
      art.classList.add('has-sprite');
      art.dataset.art = badge.art;
    } else {
      const icon = /^ph-[a-z0-9-]+$/.test(badge.icon) ? badge.icon : 'ph-medal';
      art.append(node('i', 'ph ' + icon));
    }
    return art;
  }

  function earnedAt(badge) {
    if (!badge.unlocked_at || !badge.unlocked_label) return null;
    const timestamp = node('time', 'achievement-earned-at', '获得于 ' + badge.unlocked_label);
    timestamp.dateTime = badge.unlocked_at;
    return timestamp;
  }

  function identity(badge) {
    const chip = node('span', 'achievement-identity');
    chip.append(badgeArt(badge), node('span', '', badge.name));
    return chip;
  }

  function renderProfileBadge(worn) {
    if (!profileWorn) return;
    profileWorn.hidden = !worn;
    profileWorn.replaceChildren();
    if (!worn) return;
    profileWorn.append(identity(worn));
    const timestamp = earnedAt(worn);
    if (timestamp) profileWorn.append(timestamp);
  }

  function tile(badge, worn) {
    const item = node('div', 'achievement-tile' + (badge.unlocked ? '' : ' is-locked'));
    const copy = node('div', 'achievement-tile-copy');
    copy.append(node('strong', '', badge.name), node('span', '', badge.description));
    const timestamp = earnedAt(badge);
    if (timestamp) copy.append(timestamp);
    item.append(badgeArt(badge), copy);
    if (badge.unlocked) {
      const equipped = worn?.key === badge.key;
      const button = node('button', 'achievement-tile-action', equipped ? '取消佩戴' : '佩戴');
      button.type = 'button';
      button.dataset.badgeKey = badge.key;
      button.setAttribute('aria-label', (equipped ? '取消佩戴 ' : '佩戴 ') + badge.name);
      button.addEventListener('click', () => wearFromGallery(badge, equipped, button));
      if (equipped) item.classList.add('is-worn');
      item.append(button);
    } else {
      item.append(node('span', 'achievement-tile-locked', '未解锁'));
    }
    return item;
  }

  function renderGallery(data) {
    if (!gallery || !data.all) return;
    fullData = data;
    document.getElementById('achievementCount').textContent = `${data.unlocked_count} / ${data.total_count} 已解锁`;
    galleryStatus.textContent = data.recent.length ? '' : '达到学习里程碑后，勋章会出现在这里。';
    recent.replaceChildren(...data.recent.map(badge => tile(badge, data.worn)));
    renderCollection();
    wornDisplay.hidden = !data.worn;
    wornDisplay.replaceChildren();
    if (data.worn) wornDisplay.append(badgeArt(data.worn), node('span', '', data.worn.name));
  }

  function renderCollection() {
    if (grid.hidden || !fullData) return;
    const groups = Object.entries(categories).flatMap(([key, name]) => {
      const badges = fullData.all.filter(badge => badge.category === key);
      if (!badges.length) return [];
      const group = node('section', 'achievement-group');
      const tiles = node('div', 'achievement-tiles');
      tiles.append(...badges.map(badge => tile(badge, fullData.worn)));
      group.append(node('h3', '', name), tiles);
      return [group];
    });
    grid.replaceChildren(...groups);
  }

  function setSelected(badge) {
    selected = badge;
    emblem.replaceChildren(badgeArt(badge));
    heading.textContent = `解锁「${badge.name}」`;
    rule.textContent = badge.description;
    const timestamp = earnedAt(badge);
    date.hidden = !timestamp;
    date.replaceChildren(...(timestamp ? [timestamp] : []));
    quote.textContent = badge.quote;
    Array.from(picks.children).forEach(button => button.setAttribute('aria-pressed', String(button.dataset.badgeKey === badge.key)));
  }

  function openPending() {
    if (document.hidden || dialog.open || !pending.length || typeof dialog.showModal !== 'function') return;
    const existingModal = Array.from(document.querySelectorAll(
      'dialog[open], .app-dialog-mask, .onboarding-modal, .modal-overlay, #webUsageGuide'
    )).some(element => element.getClientRects().length && getComputedStyle(element).visibility !== 'hidden');
    if (existingModal) {
      if (!openTimer) openTimer = setTimeout(() => { openTimer = null; openPending(); }, 300);
      return;
    }

    batch = pending.slice();
    restoredFocus = document.activeElement;
    modalStatus.hidden = true;
    picks.hidden = batch.length === 1;
    picks.replaceChildren(...batch.map(badge => {
      const button = node('button', 'achievement-celebration-pick');
      button.type = 'button';
      button.dataset.badgeKey = badge.key;
      button.setAttribute('aria-label', badge.name);
      button.append(badgeArt(badge));
      button.addEventListener('click', () => setSelected(badge));
      return button;
    }));
    setSelected(batch[0]);
    dialog.showModal();
    heading.focus({preventScroll: true});
  }

  function applyData(data) {
    renderGallery(data);
    if ('worn' in data) renderProfileBadge(data.worn);
    pending = data.pending.filter(badge => !dismissed.has(badge.key));
    openPending();
  }

  async function check(reconcile = false) {
    if (document.hidden) return;
    if (checking || writing) {
      checkAgain = true;
      return;
    }
    checking = true;
    try {
      const data = reconcile ? await VOCAB_API.post(url, {action: 'check'})
        : await VOCAB_API.get(gallery || profileWorn ? url : url + '?scope=pending');
      if (!data.success) throw new Error(data.error);
      if (writing) checkAgain = true;
      else applyData(data);
    } catch (error) {
      if (gallery && !fullData) {
        document.getElementById('achievementCount').textContent = '加载失败';
        galleryStatus.textContent = '暂时无法读取成就，点击「查看全部」重试。';
      }
    } finally {
      checking = false;
      runQueuedCheck();
    }
  }

  function runQueuedCheck() {
    if (checkAgain && !checking && !writing) {
      checkAgain = false;
      check();
    }
  }

  async function update(data) {
    const result = await VOCAB_API.post(url, {action: 'update', ...data}, {keepalive: true});
    if (!result.success) throw new Error(result.error);
    return result;
  }

  function closeCelebration(keys) {
    keys.forEach(key => dismissed.add(key));
    pending = pending.filter(badge => !dismissed.has(badge.key));
    batch = [];
    dialog.close();
    if (restoredFocus?.isConnected) restoredFocus.focus({preventScroll: true});
  }

  async function acknowledge() {
    if (!unconfirmed.size || writing) return;
    const keys = Array.from(unconfirmed);
    writing = true;
    try {
      const data = await update({seen: keys});
      keys.forEach(key => unconfirmed.delete(key));
      channel?.postMessage({seen: keys});
      applyData(data);
    } catch (error) {
      // Keep acknowledgments until the next network or visibility event.
    } finally {
      writing = false;
      runQueuedCheck();
    }
  }

  function dismiss() {
    if (wearButton.disabled) return;
    const keys = batch.map(badge => badge.key);
    keys.forEach(key => unconfirmed.add(key));
    closeCelebration(keys);
    acknowledge();
    openPending();
  }

  async function wearFromCelebration() {
    if (writing) return;
    const keys = batch.map(badge => badge.key);
    wearButton.disabled = true;
    writing = true;
    try {
      const data = await update({wear: selected.key, seen: keys});
      closeCelebration(keys);
      channel?.postMessage({seen: keys, wear: true});
      applyData(data);
      if (galleryStatus) galleryStatus.textContent = `已佩戴「${data.worn.name}」到首页。`;
      else if (typeof showToast === 'function') showToast('勋章已佩戴到首页', 'success');
    } catch (error) {
      modalStatus.textContent = '暂时无法佩戴，请重试。';
      modalStatus.hidden = false;
    } finally {
      wearButton.disabled = false;
      writing = false;
      runQueuedCheck();
    }
  }

  async function wearFromGallery(badge, equipped, button) {
    if (writing) return;
    writing = true;
    button.disabled = true;
    const parent = button.closest('#achievementGrid') ? grid : recent;
    try {
      const data = await update({wear: equipped ? '' : badge.key});
      channel?.postMessage({wear: true});
      applyData(data);
      galleryStatus.textContent = equipped ? '已取消佩戴。' : `已佩戴「${badge.name}」到首页。`;
      Array.from(parent.querySelectorAll('button')).find(item => item.dataset.badgeKey === badge.key)?.focus({preventScroll: true});
    } catch (error) {
      galleryStatus.textContent = '暂时无法保存，请重试。';
    } finally {
      button.disabled = false;
      writing = false;
      runQueuedCheck();
    }
  }

  wearButton.addEventListener('click', wearFromCelebration);
  dialog.querySelectorAll('[data-achievement-dismiss]').forEach(button => button.addEventListener('click', dismiss));
  dialog.addEventListener('keydown', event => event.stopPropagation());
  dialog.addEventListener('cancel', event => { event.preventDefault(); dismiss(); });
  toggle?.addEventListener('click', () => {
    if (!fullData) check(true);
    grid.hidden = !grid.hidden;
    renderCollection();
    toggle.setAttribute('aria-expanded', String(!grid.hidden));
    toggle.textContent = grid.hidden ? '查看全部' : '收起';
  });
  wornDisplay?.addEventListener('click', () => { if (grid.hidden) toggle.click(); });
  document.addEventListener('visibilitychange', () => {
    if (!document.hidden) { acknowledge(); check(); }
  });
  window.addEventListener('online', () => { acknowledge(); check(); });
  if (channel) channel.onmessage = ({data}) => {
    const seen = data?.seen || [];
    seen.forEach(key => dismissed.add(key));
    if (dialog.open && !wearButton.disabled && batch.every(badge => dismissed.has(badge.key))) closeCelebration([]);
    if (seen.length || data?.wear) check();
  };

  window.VocabAchievements = {check};
  check(Boolean(gallery));
})();
