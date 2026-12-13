// ===== TTS 发音引擎（全局单例）=====
// Windows 桌面窗口使用本机语音，网页端单词和短语优先使用有道发音。
(function () {
  var synth = window.speechSynthesis;
  var voices = [];
  var preferences = JSON.parse(document.getElementById('vocab-pronunciation-preferences').textContent);
  var runtime = document.getElementById('vocab-runtime').dataset;
  var localOnly = runtime.desktop === '1';
  var nativeWindow = runtime.nativeWindow === '1';
  var nativeReady = false;
  var nativePlayback = false;
  var pendingNativePlayback = null;
  var lastNativeCommand = 0;
  var currentAudio = null;
  var playbackVersion = 0;
  var automaticPlayback = false;
  var updateKey = 'vocab-pronunciation-update';
  var lastUpdate = null;
  try { lastUpdate = window.vocabLocalStorage.getItem(updateKey); } catch (e) {}

  function getVoiceType() {
    return preferences.voice_type === 'uk' ? 'uk' : 'us';
  }

  function stopPlayback() {
    playbackVersion++;
    automaticPlayback = false;
    pendingNativePlayback = null;
    if (nativePlayback) {
      nativePlayback = false;
      sendNativeSpeech('')?.catch(function () {});
    }
    var audio = currentAudio;
    currentAudio = null;
    if (audio) audio.pause();
    if (synth) synth.cancel();
  }

  function applyPreferences(next) {
    preferences = next;
    if (!preferences.pronunciation_on || (automaticPlayback && !preferences.auto_read)) {
      stopPlayback();
    }
  }

  function receiveUpdate(value) {
    if (!value || value === lastUpdate) return;
    try {
      var update = JSON.parse(value);
      if (update && update.preferences) {
        applyPreferences(update.preferences);
        lastUpdate = value;
      }
    } catch (e) {}
  }

  window.VOCAB_UPDATE_PRONUNCIATION = function (next) {
    applyPreferences(next);
    lastUpdate = JSON.stringify({ preferences: next, savedAt: Date.now() });
    try { window.vocabLocalStorage.setItem(updateKey, lastUpdate); } catch (e) {}
  };
  window.addEventListener('storage', function (event) {
    if (event.key === window.vocabStorageKey(updateKey)) receiveUpdate(event.newValue);
  });
  window.addEventListener('pageshow', function (event) {
    if (!event.persisted) return;
    try { receiveUpdate(window.vocabLocalStorage.getItem(updateKey)); } catch (e) {}
  });
  window.addEventListener('pagehide', stopPlayback);

  function sendNativeSpeech(text) {
    var api = window.pywebview?.api;
    if (typeof api?.desktop_pronunciation !== 'function') return null;
    var now = performance.timeOrigin + performance.now();
    lastNativeCommand = Math.max(now, lastNativeCommand + 0.001);
    return api.desktop_pronunciation(text, getVoiceType(), Number(preferences.speech_rate), lastNativeCommand);
  }

  function speakDesktop(text, version) {
    function fallback() {
      if (version !== playbackVersion) return;
      nativePlayback = false;
      speakSystem(text, version);
    }

    var request = sendNativeSpeech(text);
    if (!request) {
      fallback();
      return;
    }
    nativePlayback = true;
    request.then(function (started) { if (!started) fallback(); }, fallback);
  }

  if (nativeWindow) window.addEventListener('pywebviewready', function () {
    nativeReady = true;
    var pending = pendingNativePlayback;
    pendingNativePlayback = null;
    if (pending && pending.version === playbackVersion) speakDesktop(pending.text, pending.version);
  });

  function enVoices() {
    return voices.filter(function (v) {
      return v.lang && v.lang.toLowerCase().indexOf('en') === 0;
    });
  }

  // 按语言前缀选最优语音：优先神经/在线语音（Natural、Online 等）
  function pickVoice(prefix) {
    var pool = voices.filter(function (v) {
      return v.lang && v.lang.toLowerCase().indexOf(prefix) === 0;
    });
    if (!pool.length) pool = enVoices();
    if (!pool.length) return null;
    var neuralRe = /natural|online|neural|jenny|aria|guy|sonia|ryan|davis|sara|michelle|google/i;
    for (var i = 0; i < pool.length; i++) {
      if (neuralRe.test(pool[i].name)) return pool[i];
    }
    return pool[0];
  }

  function loadVoices() {
    if (synth) {
      voices = synth.getVoices() || [];
      if (localOnly) voices = voices.filter(function (voice) { return voice.localService; });
    }
  }
  if (synth) {
    loadVoices();
    synth.addEventListener('voiceschanged', loadVoices);
    setTimeout(loadVoices, 300);
    setTimeout(loadVoices, 1200); // 部分内核语音列表加载较晚
  }

  // ----- 系统合成：分句队列播放，句间停顿 -----
  function splitSentences(text) {
    var matches = text.match(/[^.!?。！？,;，；\n]+[.!?。！？,;，；]?/g) || [text];
    return matches.map(function (s) { return s.trim(); }).filter(Boolean);
  }

  function reportSpeechUnavailable(version) {
    if (localOnly && version === playbackVersion && !automaticPlayback && typeof window.showToast === 'function') {
      window.showToast('无法播放发音。请检查 Windows 音频输出和已安装的英语语音。', 'error');
    }
  }

  function speakSystem(text, version, opts) {
    if (!synth || typeof window.SpeechSynthesisUtterance !== 'function') {
      reportSpeechUnavailable(version);
      return;
    }
    opts = opts || {};
    var type = getVoiceType();
    if (localOnly) loadVoices();
    var v = pickVoice(type === 'uk' ? 'en-gb' : 'en-us');
    if (localOnly && !v) {
      reportSpeechUnavailable(version);
      return;
    }
    var parts = splitSentences(text);
    var baseRate = opts.rate || preferences.speech_rate;
    var pauseMs = opts.pauseMs != null ? opts.pauseMs : 180;
    var idx = 0;

    function playNext() {
      if (version !== playbackVersion || idx >= parts.length) return;
      var seg = parts[idx++];
      // 逗号等短停顿处多停一点：通过延迟下一句实现，这里先排队当前句
      var u = new window.SpeechSynthesisUtterance(seg);
      u.lang = type === 'uk' ? 'en-GB' : 'en-US';
      // 片段结尾是逗号类短停顿时语速不变，停顿由下一句前延迟控制
      var isCommaPause = /[,;，；]$/.test(seg);
      u.rate = baseRate;
      u.pitch = 1;
      if (v) u.voice = v;
      u.onend = function () {
        setTimeout(playNext, isCommaPause ? pauseMs : Math.round(pauseMs * 1.6));
      };
      u.onerror = function () {
        if (localOnly) reportSpeechUnavailable(version);
        else setTimeout(playNext, pauseMs);
      };
      synth.speak(u);
    }
    playNext();
  }

  // ----- 有道真人发音 -----
  function speakHuman(text, version) {
    var type = getVoiceType() === 'uk' ? 2 : 1; // 1=美音 2=英音
    var url = 'https://dict.youdao.com/dictvoice?audio=' +
              encodeURIComponent(text) + '&type=' + type;
    var audio = new Audio(url);
    currentAudio = audio;
    function fallback() {
      if (version !== playbackVersion || currentAudio !== audio) return;
      currentAudio = null;
      audio.pause();
      // 拿不到真人发音（无网络/无该词条）：系统合成慢速朗读
      speakSystem(text, version, { rate: 0.85, pauseMs: 0 });
    }
    audio.addEventListener('error', fallback);
    audio.play().catch(fallback);
  }

  function isWordOrPhrase(t) {
    if (t.length > 40) return false;
    // 不含句末标点，且不超过 3 个词 → 视为单词/短语
    if (/[.!?。！？]/.test(t)) return false;
    return t.split(/\s+/).length <= 3;
  }

  window.VOCAB_SPEAK = function (text, options) {
    var automatic = Boolean(options && options.automatic);
    if (!text || !preferences.pronunciation_on || (automatic && !preferences.auto_read)) return;
    var t = String(text).trim();
    if (!t) return;
    stopPlayback();
    automaticPlayback = automatic;
    if (nativeWindow) {
      if (nativeReady || typeof window.pywebview?.api?.desktop_pronunciation === 'function') {
        speakDesktop(t, playbackVersion);
      } else {
        pendingNativePlayback = { text: t, version: playbackVersion };
      }
    } else if (!localOnly && isWordOrPhrase(t)) {
      speakHuman(t, playbackVersion);
    } else {
      speakSystem(t, playbackVersion); // 例句：自定语速 + 分句停顿
    }
  };
})();
