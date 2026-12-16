'use strict';
/* 语声 VoiceBot frontend: chat + rich voice library + auto speech. */

const $ = (s) => document.querySelector(s);
const $$ = (s) => Array.from(document.querySelectorAll(s));
const clamp = (n, a, b) => Math.min(b, Math.max(a, n));

const LS = {
  voice: 'vb.voice', settings: 'vb.settings', session: 'vb.session',
};

const state = {
  token: 'agent',
  config: { maxTtsChars: 1500 },
  voices: [],
  languages: [],
  presets: [],
  voice: {
    shortName: 'zh-CN-XiaoxiaoNeural', label: '小晓 · 温柔女声',
    locale: 'zh-CN', gender: 'Female', langLabel: '中文（普通话）', icon: '柔', desc: '温暖自然',
  },
  rate: 0,
  pitch: 0,
  volume: 0,
  autoRead: true,
  engine: 'local',
  session: '',
  busy: false,
  audio: null,
  audioUrl: null,
  abort: null,
  recognition: null,
  emptyHTML: '',
};

const GENDER_ZH = { Female: '女声', Male: '男声', Unknown: '中性' };

function loadLocal() {
  try {
    const v = JSON.parse(localStorage.getItem(LS.voice) || 'null');
    if (v && v.shortName) state.voice = Object.assign(state.voice, v);
  } catch (_) { /* ignore */ }
  try {
    const s = JSON.parse(localStorage.getItem(LS.settings) || 'null');
    if (s) {
      if (typeof s.rate === 'number') state.rate = s.rate;
      if (typeof s.pitch === 'number') state.pitch = s.pitch;
      if (typeof s.volume === 'number') state.volume = s.volume;
      if (typeof s.autoRead === 'boolean') state.autoRead = s.autoRead;
      if (s.engine === 'claude' || s.engine === 'local') state.engine = s.engine;
    }
  } catch (_) { /* ignore */ }
  state.session = localStorage.getItem(LS.session) ||
    'sess_' + Date.now().toString(36) + Math.random().toString(36).slice(2, 7);
  localStorage.setItem(LS.session, state.session);
}

function saveLocal() {
  localStorage.setItem(LS.voice, JSON.stringify(state.voice));
  localStorage.setItem(LS.settings, JSON.stringify({
    rate: state.rate, pitch: state.pitch, volume: state.volume,
    autoRead: state.autoRead, engine: state.engine,
  }));
}

function toast(msg, isError) {
  const el = $('#toast');
  el.textContent = msg;
  el.className = 'toast show' + (isError ? ' error' : '');
  clearTimeout(toast._t);
  toast._t = setTimeout(() => { el.className = 'toast'; }, 2600);
}

async function api(path, opts) {
  const res = await fetch(path, opts);
  const ct = res.headers.get('content-type') || '';
  const data = ct.includes('application/json') ? await res.json() : { ok: res.ok, text: await res.text() };
  if (!res.ok || data.ok === false) throw new Error(data.error || ('HTTP ' + res.status));
  return data;
}

/* ------------------------------------------------------------- voices */
function genderZh(g) { return GENDER_ZH[g] || '声音'; }

function renderCurrentVoice() {
  const v = state.voice;
  const fallbackIcon = (v.locale || 'zh').startsWith('zh') ? '声' : (v.shortName || 'V')[0].toUpperCase();
  $('#currentEmoji').textContent = v.icon || fallbackIcon;
  $('#currentName').textContent = v.label || v.shortName;
  $('#currentMeta').textContent = [v.locale, v.langLabel || '', genderZh(v.gender)].filter(Boolean).join(' · ');
  const rv = $('#readerVoiceName');
  if (rv) rv.textContent = v.label || v.shortName;
}

function renderPresets() {
  const strip = $('#presetStrip');
  strip.innerHTML = '';
  const list = state.presets.length ? state.presets : fallbackPresets();
  for (const p of list) {
    const card = document.createElement('button');
    card.type = 'button';
    card.className = 'preset-card' + (p.voice === state.voice.shortName ? ' active' : '');
    card.title = p.label + (p.desc ? ' · ' + p.desc : '');
    const top = document.createElement('div');
    top.className = 'pc-top';
    const icon = document.createElement('span');
    icon.className = 'pc-icon';
    icon.textContent = p.icon || (p.locale || 'zh').slice(0, 1).toUpperCase();
    const label = document.createElement('span');
    label.className = 'pc-label';
    label.textContent = p.label;
    top.append(icon, label);
    const desc = document.createElement('div');
    desc.className = 'pc-desc';
    desc.textContent = p.desc || (p.langLabel || p.locale || '');
    card.append(top, desc);
    card.addEventListener('click', () => {
      selectVoice({
        shortName: p.voice, label: p.label, locale: p.locale || p.lang, gender: p.gender,
        langLabel: p.langLabel || localeLabel(p.locale || p.lang), icon: p.icon, desc: p.desc,
      });
      if (p.rate != null) setRate(parseInt(p.rate, 10) || 0);
      if (p.pitch != null) setPitch(parseInt(p.pitch, 10) || 0);
      previewVoice();
    });
    strip.append(card);
  }
}

function fallbackPresets() {
  return [
    { label: '小晓 · 温柔女声', voice: 'zh-CN-XiaoxiaoNeural', locale: 'zh-CN', gender: 'Female', icon: '柔' },
    { label: '云希 · 阳光男声', voice: 'zh-CN-YunxiNeural', locale: 'zh-CN', gender: 'Male', icon: '阳' },
    { label: 'Aria · 英语女声', voice: 'en-US-AriaNeural', locale: 'en-US', gender: 'Female', icon: 'A' },
  ];
}

function localeLabel(code) {
  const hit = state.languages.find((l) => l.code === code);
  return hit ? hit.label : code;
}

function populateLangFilter() {
  const sel = $('#langFilter');
  sel.innerHTML = '<option value="">全部语言</option>';
  for (const l of state.languages) {
    const o = document.createElement('option');
    o.value = l.code;
    o.textContent = `${l.label} (${l.count})`;
    sel.append(o);
  }
}

function filteredVoices() {
  const q = $('#voiceSearch').value.trim().toLowerCase();
  const lang = $('#langFilter').value;
  const gender = $('#genderFilter').value;
  return state.voices.filter((v) => {
    if (lang && v.locale !== lang) return false;
    if (gender && v.gender !== gender) return false;
    if (!q) return true;
    const hay = [v.shortName, v.name, v.locale, v.langLabel, v.gender, v.language,
      ...(v.personalities || [])].join(' ').toLowerCase();
    return hay.includes(q);
  });
}

function renderVoiceList() {
  const box = $('#voiceList');
  box.innerHTML = '';
  const list = filteredVoices();
  $('#voiceCount').textContent = state.voices.length
    ? `${state.voices.length} 种 · ${state.languages.length} 语言`
    : '不可用';
  if (!list.length) {
    box.innerHTML = '<div class="list-note">没有匹配的声音，换个关键词试试。</div>';
    return;
  }
  const frag = document.createDocumentFragment();
  for (const v of list) {
    const row = document.createElement('div');
    row.className = 'voice-item' + (v.shortName === state.voice.shortName ? ' active' : '');
    row.setAttribute('role', 'option');
    row.tabIndex = 0;
    const dot = document.createElement('span');
    dot.className = 'vi-dot ' + (v.gender === 'Female' ? 'female' : v.gender === 'Male' ? 'male' : '');
    const text = document.createElement('span');
    text.className = 'vi-text';
    const name = document.createElement('span');
    name.className = 'vi-name';
    name.textContent = v.name || v.shortName;
    const meta = document.createElement('span');
    meta.className = 'vi-meta';
    meta.textContent = `${v.locale} · ${v.langLabel} · ${genderZh(v.gender)}`;
    text.append(name, meta);
    const play = document.createElement('button');
    play.type = 'button';
    play.className = 'vi-play';
    play.title = '试听';
    play.innerHTML = '<svg viewBox="0 0 24 24" width="13" height="13"><path fill="currentColor" d="M8 5v14l11-7z"/></svg>';
    play.addEventListener('click', (e) => {
      e.stopPropagation();
      selectVoice({
        shortName: v.shortName, label: v.name || v.shortName, locale: v.locale,
        gender: v.gender, langLabel: v.langLabel, icon: iconFor(v),
      });
      previewVoice();
    });
    row.append(dot, text, play);
    const pick = () => {
      selectVoice({
        shortName: v.shortName, label: v.name || v.shortName, locale: v.locale,
        gender: v.gender, langLabel: v.langLabel, icon: iconFor(v),
      });
    };
    row.addEventListener('click', pick);
    row.addEventListener('keydown', (e) => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); pick(); } });
    frag.append(row);
  }
  box.append(frag);
}

function iconFor(v) {
  const p = state.presets.find((x) => x.voice === v.shortName);
  if (p && p.icon) return p.icon;
  if (v.locale && v.locale.startsWith('zh')) return '声';
  return (v.name || v.shortName || 'V')[0].toUpperCase();
}

function selectVoice(v) {
  state.voice = Object.assign({}, state.voice, v);
  state.voice.langLabel = v.langLabel || localeLabel(v.locale);
  saveLocal();
  renderCurrentVoice();
  renderPresets();
  renderVoiceList();
}

function setRate(v) { state.rate = v; $('#rateRange').value = v; $('#rateVal').textContent = (v > 0 ? '+' : '') + v + '%'; saveLocal(); }
function setPitch(v) { state.pitch = v; $('#pitchRange').value = v; $('#pitchVal').textContent = (v > 0 ? '+' : '') + v + 'Hz'; saveLocal(); }
function setVolume(v) { state.volume = v; $('#volumeRange').value = v; $('#volumeVal').textContent = (v > 0 ? '+' : '') + v + '%'; saveLocal(); }

function sampleText() {
  const loc = state.voice.locale || 'zh-CN';
  if (loc.startsWith('zh-HK')) return '你好，我係你嘅語音助手，好高興為你朗讀。';
  if (loc.startsWith('zh-TW')) return '你好，我是你的語音助理，很高興為你朗讀。';
  if (loc.startsWith('zh')) return '你好，我是你的语音助手，很高兴为你朗读。';
  if (loc.startsWith('ja')) return 'こんにちは、音声アシスタントです。よろしくお願いします。';
  if (loc.startsWith('ko')) return '안녕하세요, 음성 비서입니다. 반갑습니다.';
  if (loc.startsWith('fr')) return 'Bonjour, je suis votre assistant vocal.';
  if (loc.startsWith('de')) return 'Hallo, ich bin dein Sprachassistent.';
  if (loc.startsWith('es')) return 'Hola, soy tu asistente de voz.';
  return 'Hello, I am your voice assistant. Nice to meet you.';
}

function previewVoice() {
  if (state.voices.length === 0) {
    browserSpeak(sampleText());
    return;
  }
  speak(sampleText());
}

function updateReadCount() {
  const ta = $('#readText');
  const el = $('#readCount');
  if (!ta || !el) return;
  el.textContent = ta.value.length + ' 字';
}

/* ------------------------------------------------------------- speech */
function setSpeaking(on) {
  $('#stopBtn').disabled = !on;
  document.body.classList.toggle('is-speaking', on);
}

function stopSpeech() {
  if (state.abort) { try { state.abort.abort(); } catch (_) { /* ignore */ } state.abort = null; }
  if (state.audio) { try { state.audio.pause(); } catch (_) { /* ignore */ } state.audio = null; }
  if (state.audioUrl) { URL.revokeObjectURL(state.audioUrl); state.audioUrl = null; }
  if ('speechSynthesis' in window) { try { window.speechSynthesis.cancel(); } catch (_) { /* ignore */ } }
  setSpeaking(false);
}

async function speak(text) {
  const clean = String(text || '').trim();
  if (!clean) return;
  stopSpeech();
  const ctrl = new AbortController();
  state.abort = ctrl;
  setSpeaking(true);
  try {
    const res = await fetch('/api/tts', {
      method: 'POST',
      signal: ctrl.signal,
      headers: { 'Content-Type': 'application/json', 'x-api-key': state.token },
      body: JSON.stringify({
        text: clean.slice(0, state.config.maxTtsChars || 1500),
        voice: state.voice.shortName,
        rate: state.rate, pitch: state.pitch, volume: state.volume,
      }),
    });
    if (!res.ok) {
      let msg = 'HTTP ' + res.status;
      try { const j = await res.json(); msg = j.error || msg; } catch (_) { /* ignore */ }
      throw new Error(msg);
    }
    const blob = await res.blob();
    if (ctrl.signal.aborted) return;
    state.audioUrl = URL.createObjectURL(blob);
    const audio = new Audio(state.audioUrl);
    state.audio = audio;
    audio.onended = () => { setSpeaking(false); cleanupAudio(); };
    audio.onerror = () => { setSpeaking(false); cleanupAudio(); };
    await audio.play();
  } catch (e) {
    if (e.name === 'AbortError') return;
    console.warn('[tts] server synthesis failed:', e.message);
    setSpeaking(false);
    toast('在线语音合成失败，已切换浏览器语音朗读', true);
    browserSpeak(clean);
  } finally {
    if (state.abort === ctrl) state.abort = null;
  }
}

function cleanupAudio() {
  if (state.audioUrl) { URL.revokeObjectURL(state.audioUrl); state.audioUrl = null; }
  state.audio = null;
}

function browserSpeak(text) {
  if (!('speechSynthesis' in window)) { toast('当前浏览器不支持语音朗读', true); return; }
  stopSpeech();
  const u = new SpeechSynthesisUtterance(text);
  const lang = state.voice.locale || 'zh-CN';
  const voices = window.speechSynthesis.getVoices();
  const match = voices.find((v) => v.lang.replace('_', '-').toLowerCase() === lang.toLowerCase()) ||
    voices.find((v) => v.lang.toLowerCase().startsWith(lang.split('-')[0].toLowerCase()));
  if (match) u.voice = match;
  u.lang = lang;
  u.rate = clamp(1 + state.rate / 100, 0.5, 2);
  u.pitch = clamp(1 + state.pitch / 100, 0, 2);
  u.volume = clamp(1 + state.volume / 100, 0, 1);
  u.onend = () => setSpeaking(false);
  u.onerror = () => setSpeaking(false);
  setSpeaking(true);
  window.speechSynthesis.speak(u);
}

/* ------------------------------------------------------------- chat UI */
function hideEmpty() {
  const el = $('#emptyState');
  if (el) el.style.display = 'none';
}

function restoreEmpty() {
  const box = $('#messages');
  box.innerHTML = '';
  const el = document.createElement('div');
  el.className = 'empty-state';
  el.id = 'emptyState';
  el.innerHTML = state.emptyHTML;
  box.append(el);
  bindEmptyChips();
}

function bindEmptyChips() {
  $$('.empty-chips button').forEach((b) => {
    b.addEventListener('click', () => send(b.dataset.say));
  });
}

function timeText(ts) {
  try {
    return new Date(ts).toLocaleTimeString('zh-CN', { hour: '2-digit', minute: '2-digit', hour12: false });
  } catch (_) { return ''; }
}

function addMessage(role, text, extra) {
  hideEmpty();
  const msgs = $('#messages');
  const wrap = document.createElement('div');
  wrap.className = 'msg ' + (role === 'user' ? 'user' : 'bot');
  const avatar = document.createElement('div');
  avatar.className = 'avatar';
  avatar.textContent = role === 'user' ? '你' : (state.voice.icon || '声');
  const body = document.createElement('div');
  body.className = 'bubble-wrap';
  const bubble = document.createElement('div');
  bubble.className = 'bubble';
  bubble.textContent = text;
  const meta = document.createElement('div');
  meta.className = 'msg-meta';
  const t = document.createElement('span');
  t.textContent = timeText((extra && extra.ts) || Date.now());
  meta.append(t);
  if (role === 'bot') {
    const replay = document.createElement('button');
    replay.type = 'button';
    replay.textContent = '朗读';
    replay.addEventListener('click', () => speak(text));
    const intent = document.createElement('span');
    intent.textContent = (extra && extra.intent) ? (extra.intent === 'claude' ? 'Claude AI' : '本地引擎') : '';
    meta.append(replay, intent);
  }
  body.append(bubble, meta);
  wrap.append(avatar, body);
  msgs.append(wrap);
  scrollBottom();
  return wrap;
}

function addTyping() {
  hideEmpty();
  const msgs = $('#messages');
  const wrap = document.createElement('div');
  wrap.className = 'msg bot';
  wrap.innerHTML = '<div class="avatar">' + (state.voice.icon || '声') + '</div>' +
    '<div class="bubble-wrap"><div class="bubble"><span class="typing"><i></i><i></i><i></i></span></div></div>';
  msgs.append(wrap);
  scrollBottom();
  return wrap;
}

function scrollBottom() {
  const msgs = $('#messages');
  msgs.scrollTop = msgs.scrollHeight;
}

function setSuggestions(list) {
  const box = $('#suggestions');
  box.innerHTML = '';
  for (const s of list || []) {
    const b = document.createElement('button');
    b.type = 'button';
    b.textContent = s;
    b.addEventListener('click', () => send(s));
    box.append(b);
  }
}

async function send(text) {
  const msg = String(text || '').trim();
  if (!msg || state.busy) return;
  state.busy = true;
  $('#sendBtn').disabled = true;
  addMessage('user', msg, {});
  setSuggestions([]);
  $('#input').value = '';
  autoResize();
  const typing = addTyping();
  try {
    const data = await api('/api/chat', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        message: msg, session: state.session, engine: state.engine,
        voice: state.voice.shortName,
      }),
    });
    typing.remove();
    addMessage('bot', data.reply, { intent: data.intent, ts: data.ts });
    if (data.warning) toast(data.warning, true);
    setSuggestions(data.suggestions || []);
    if (state.autoRead) speak((data.speech && data.speech.text) || data.reply);
  } catch (e) {
    typing.remove();
    addMessage('bot', '出错了：' + e.message, { intent: 'error' });
    toast(e.message, true);
  } finally {
    state.busy = false;
    $('#sendBtn').disabled = false;
    $('#input').focus();
    scrollBottom();
  }
}

async function loadHistory() {
  try {
    const data = await api('/api/history?session=' + encodeURIComponent(state.session));
    if (data.messages && data.messages.length) {
      hideEmpty();
      for (const m of data.messages) {
        addMessage(m.role === 'user' ? 'user' : 'bot', m.text, m);
      }
      scrollBottom();
    }
  } catch (e) {
    console.warn('history load failed:', e.message);
  }
}

async function clearHistory() {
  try {
    await api('/api/history?session=' + encodeURIComponent(state.session) + '&token=' + encodeURIComponent(state.token),
      { method: 'DELETE' });
  } catch (e) {
    toast('清空失败：' + e.message, true);
    return;
  }
  stopSpeech();
  restoreEmpty();
  setSuggestions([]);
  toast('对话已清空');
}

/* ------------------------------------------------------------- health */
async function checkHealth() {
  try {
    const data = await api('/health');
    $('#healthDot').className = 'dot ok';
    const v = data.voices ? ` · ${data.voices} 语音` : '';
    $('#healthText').textContent = '服务在线' + v;
  } catch (_) {
    $('#healthDot').className = 'dot bad';
    $('#healthText').textContent = '服务不可用';
  }
}

/* ------------------------------------------------------------- bootstrap */
function autoResize() {
  const el = $('#input');
  el.style.height = 'auto';
  el.style.height = Math.min(el.scrollHeight, 140) + 'px';
}

function setupMic() {
  const SR = window.SpeechRecognition || window.webkitSpeechRecognition;
  const btn = $('#micBtn');
  if (!SR) {
    btn.disabled = true;
    btn.title = '当前浏览器不支持语音输入';
    return;
  }
  btn.addEventListener('click', () => {
    if (state.recognition) {
      try { state.recognition.stop(); } catch (_) { /* ignore */ }
      return;
    }
    const rec = new SR();
    state.recognition = rec;
    rec.lang = state.voice.locale || 'zh-CN';
    rec.interimResults = false;
    rec.maxAlternatives = 1;
    btn.classList.add('recording');
    btn.title = '正在听…点击停止';
    rec.onresult = (ev) => {
      const text = ev.results[0] && ev.results[0][0] ? ev.results[0][0].transcript : '';
      if (text) send(text);
    };
    rec.onerror = (ev) => {
      if (ev.error !== 'aborted') toast('语音识别失败：' + ev.error, true);
    };
    rec.onend = () => {
      state.recognition = null;
      btn.classList.remove('recording');
      btn.title = '语音输入';
    };
    try { rec.start(); } catch (e) { toast('无法启动语音输入', true); rec.onend(); }
  });
}

function bindEvents() {
  $('#composer').addEventListener('submit', (e) => { e.preventDefault(); send($('#input').value); });
  $('#input').addEventListener('input', autoResize);
  $('#input').addEventListener('keydown', (e) => {
    if (e.key === 'Enter' && !e.shiftKey && !e.isComposing) {
      e.preventDefault();
      send($('#input').value);
    }
  });
  $$('.empty-chips button').forEach((b) => b.addEventListener('click', () => send(b.dataset.say)));
  $('#voiceSearch').addEventListener('input', renderVoiceList);
  $('#langFilter').addEventListener('change', renderVoiceList);
  $('#genderFilter').addEventListener('change', renderVoiceList);
  $('#rateRange').addEventListener('input', (e) => setRate(parseInt(e.target.value, 10)));
  $('#pitchRange').addEventListener('input', (e) => setPitch(parseInt(e.target.value, 10)));
  $('#volumeRange').addEventListener('input', (e) => setVolume(parseInt(e.target.value, 10)));
  $('#autoRead').addEventListener('change', (e) => { state.autoRead = e.target.checked; saveLocal(); });
  $$('#engineSwitch .seg').forEach((b) => {
    b.addEventListener('click', () => {
      state.engine = b.dataset.engine;
      $$('#engineSwitch .seg').forEach((x) => x.classList.toggle('active', x === b));
      $('#engineHint').textContent = state.engine === 'claude'
        ? 'Claude AI 模式：由容器内 Claude 生成回复，可能需要几十秒到数分钟（最长等待 15 分钟），请耐心等待。'
        : '本地引擎即时响应；Claude AI 由容器内 Claude 生成，可能较慢。';
      saveLocal();
    });
  });
  $('#previewCurrent').addEventListener('click', previewVoice);
  $('#readText').addEventListener('input', updateReadCount);
  $('#readBtn').addEventListener('click', () => {
    const text = $('#readText').value.trim();
    if (!text) { toast('请先粘贴要朗读的文字', true); return; }
    speak(text);
  });
  $('#openReader').addEventListener('click', () => $('#reader').classList.add('open'));
  $('#closeReader').addEventListener('click', () => $('#reader').classList.remove('open'));
  $('#stopBtn').addEventListener('click', stopSpeech);
  $('#clearBtn').addEventListener('click', clearHistory);
  $('#openSidebar').addEventListener('click', () => $('#sidebar').classList.add('open'));
  $('#closeSidebar').addEventListener('click', () => $('#sidebar').classList.remove('open'));
  $('#messages').addEventListener('click', () => { if (window.innerWidth <= 900) $('#sidebar').classList.remove('open'); });
  document.addEventListener('visibilitychange', () => { if (document.hidden) stopSpeech(); });
}

function applySettingsToUI() {
  $('#autoRead').checked = state.autoRead;
  setRate(state.rate);
  setPitch(state.pitch);
  setVolume(state.volume);
  $$('#engineSwitch .seg').forEach((b) => b.classList.toggle('active', b.dataset.engine === state.engine));
  if (state.engine === 'claude') {
    $('#engineHint').textContent = 'Claude AI 模式：由容器内 Claude 生成回复，可能需要几十秒到数分钟（最长等待 15 分钟），请耐心等待。';
  }
}

async function init() {
  loadLocal();
  state.emptyHTML = $('#emptyState').innerHTML;
  applySettingsToUI();
  renderCurrentVoice();
  renderPresets();
  bindEvents();
  updateReadCount();
  setupMic();
  setRate(state.rate); setPitch(state.pitch); setVolume(state.volume);
  checkHealth();
  setInterval(checkHealth, 60000);
  loadHistory();

  try {
    const cfg = await api('/api/ui-config');
    state.token = cfg.token || 'agent';
    state.config.maxTtsChars = cfg.maxTtsChars || state.config.maxTtsChars;
    if (cfg.defaults && !localStorage.getItem(LS.voice)) {
      state.voice = Object.assign(state.voice, {
        shortName: cfg.defaults.voice, label: '小晓 · 温柔女声', locale: 'zh-CN', icon: '柔',
      });
      renderCurrentVoice();
    }
    if (cfg.defaults) {
      const saved = localStorage.getItem(LS.settings);
      if (!saved) {
        state.rate = cfg.defaults.rate || 0;
        state.pitch = cfg.defaults.pitch || 0;
        state.volume = cfg.defaults.volume || 0;
        applySettingsToUI();
      }
    }
  } catch (e) {
    console.warn('ui-config failed:', e.message);
  }

  try {
    const lib = await api('/api/voices');
    state.voices = lib.voices || [];
    state.languages = lib.languages || [];
    state.presets = lib.presets || [];
    populateLangFilter();
    renderPresets();
    renderVoiceList();
    checkHealth();
    // if stored voice is not in the catalog, fall back to the first preset
    if (state.voices.length && !state.voices.some((v) => v.shortName === state.voice.shortName)) {
      const p = state.presets[0];
      if (p) selectVoice({ shortName: p.voice, label: p.label, locale: p.lang, gender: p.gender, icon: p.icon, langLabel: localeLabel(p.lang) });
    }
  } catch (e) {
    console.warn('voices failed:', e.message);
    $('#voiceCount').textContent = '目录不可用';
    $('#voiceList').innerHTML = '<div class="list-note">语音目录加载失败（可能暂时没有网络）。<br>聊天和浏览器语音仍可用，稍后可刷新重试。</div>';
    renderPresets();
  }
}

document.addEventListener('DOMContentLoaded', init);
