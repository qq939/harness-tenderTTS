'use strict';
/**
 * Voice Chatbot · 8082
 * webapp:  GET /            human-facing chat + rich voice library page
 * api:     GET /health
 *          GET|POST /ask/claude?q=...     platform standard (calls run_claude.js)
 *          GET  /api/voices               full neural voice catalog + presets
 *          GET|POST /api/voices
 *          POST /api/chat                 {message,session,engine,voice}
 *          GET  /api/history?session=     chat history
 *          DELETE /api/history?session=   (token required)
 *          GET|POST /api/tts              text -> mp3 (token required)
 *          GET  /api/ui-config            page bootstrap (token, defaults)
 */
const http = require('http');
const fs = require('fs');
const path = require('path');
const crypto = require('crypto');
const { spawn } = require('child_process');
const { generate, cleanForSpeech } = require('./lib/bot');
const { buildLibrary } = require('./lib/voices');

const ROOT = __dirname;
const PUBLIC_DIR = path.join(ROOT, 'public');
const DATA_DIR = path.join(ROOT, 'data');
const TTS_DIR = path.join(DATA_DIR, 'tts');
const VOICE_CACHE = path.join(DATA_DIR, 'voices.json');
const HISTORY_FILE = path.join(DATA_DIR, 'history.json');
const TTS_SCRIPT = path.join(ROOT, 'scripts', 'tts.py');
const RUN_CLAUDE = path.join(ROOT, 'run_claude.js');

const PORT = Number(process.env.PORT || 8082);
const API_TOKEN = process.env.API_TOKEN || 'agent';
const ASK_TIMEOUT_MS = Number(process.env.ASK_TIMEOUT_MS || 600000);
const TTS_TIMEOUT_MS = Number(process.env.TTS_TIMEOUT_MS || 60000);
const VOICE_CACHE_MS = 7 * 24 * 3600 * 1000;

fs.mkdirSync(TTS_DIR, { recursive: true });

// ---------------------------------------------------------------- persistence
let history = {};
try { history = JSON.parse(fs.readFileSync(HISTORY_FILE, 'utf8')) || {}; } catch (_) { history = {}; }
let historyTimer = null;
function flushHistory() {
  try {
    const keys = Object.keys(history).slice(-200);
    const trimmed = {};
    for (const k of keys) {
      const s = history[k] || {};
      trimmed[k] = {
        name: s.name || '',
        langPref: s.langPref === 'en' ? 'en' : 'zh',
        messages: Array.isArray(s.messages) ? s.messages.slice(-60) : [],
      };
    }
    fs.writeFileSync(HISTORY_FILE, JSON.stringify(trimmed));
  } catch (e) { console.error('[history] save failed:', e.message); }
}
function saveHistorySoon() {
  if (historyTimer) return;
  historyTimer = setTimeout(() => {
    historyTimer = null;
    flushHistory();
  }, 300);
}
function sessionId(raw) {
  return String(raw || 'default').replace(/[^A-Za-z0-9_-]/g, '').slice(0, 64) || 'default';
}
function getSession(id) {
  if (!history[id]) history[id] = { name: '', langPref: 'zh', messages: [] };
  if (!Array.isArray(history[id].messages)) history[id].messages = [];
  return history[id];
}
function appendMessage(id, role, text, extra) {
  const s = getSession(id);
  s.messages.push(Object.assign({ role, text, ts: Date.now() }, extra || {}));
  if (s.messages.length > 60) s.messages = s.messages.slice(-60);
  saveHistorySoon();
}

// ---------------------------------------------------------------- voice cache
let voicesCache = null;
let voicesLoading = null;
function readVoiceCacheSync() {
  try {
    const st = fs.statSync(VOICE_CACHE);
    if (Date.now() - st.mtimeMs < VOICE_CACHE_MS) {
      return JSON.parse(fs.readFileSync(VOICE_CACHE, 'utf8'));
    }
  } catch (_) { /* miss */ }
  return null;
}
function runPython(args, input, timeoutMs) {
  return new Promise((resolve, reject) => {
    const child = spawn('python3', args, { cwd: ROOT });
    let out = '';
    let err = '';
    let done = false;
    const timer = setTimeout(() => {
      if (done) return;
      done = true;
      child.kill('SIGKILL');
      reject(new Error('python timeout after ' + timeoutMs + 'ms'));
    }, timeoutMs);
    child.stdout.on('data', (d) => { out += d.toString(); });
    child.stderr.on('data', (d) => { err += d.toString(); });
    child.on('error', (e) => { if (!done) { done = true; clearTimeout(timer); reject(e); } });
    child.on('close', (code) => {
      if (done) return;
      done = true;
      clearTimeout(timer);
      if (code !== 0) return reject(new Error((err || out || 'python exited ' + code).trim().slice(0, 500)));
      resolve(out);
    });
    if (input != null) child.stdin.end(input); else child.stdin.end();
  });
}
async function getVoices(force) {
  if (voicesCache && !force) return voicesCache;
  if (voicesLoading) return voicesLoading;
  const cached = readVoiceCacheSync();
  if (cached && !force) {
    voicesCache = buildLibrary(cached);
    return voicesCache;
  }
  voicesLoading = (async () => {
    const out = await runPython([TTS_SCRIPT, '--list'], null, 45000);
    const parsed = JSON.parse(out);
    if (!parsed.ok || !Array.isArray(parsed.voices)) throw new Error('bad voice list');
    fs.writeFileSync(VOICE_CACHE, JSON.stringify(parsed.voices));
    voicesCache = buildLibrary(parsed.voices);
    console.log('[voices] fetched ' + parsed.count + ' voices from Edge TTS');
    return voicesCache;
  })();
  try {
    return await voicesLoading;
  } catch (e) {
    // fall back to stale cache if the network is unavailable
    try {
      const stale = JSON.parse(fs.readFileSync(VOICE_CACHE, 'utf8'));
      voicesCache = buildLibrary(stale);
      console.error('[voices] refresh failed, using stale cache:', e.message);
      return voicesCache;
    } catch (_) {
      throw e;
    }
  } finally {
    voicesLoading = null;
  }
}

// ---------------------------------------------------------------------- TTS
function normalizeSigned(v, suffix) {
  let s = String(v == null ? '' : v).trim();
  if (!s) return '+0' + suffix;
  if (s.endsWith(suffix)) s = s.slice(0, -suffix.length);
  const n = Number(s);
  if (!Number.isFinite(n)) return '+0' + suffix;
  return (n >= 0 ? '+' : '') + Math.round(n) + suffix;
}
async function synthesize(opts) {
  const text = String(opts.text || '').trim();
  if (!text) throw new Error('text is required');
  if (text.length > 1500) throw new Error('text too long (max 1500 chars)');
  const voice = String(opts.voice || 'zh-CN-XiaoxiaoNeural').trim();
  if (!/^[A-Za-z0-9-]{3,64}$/.test(voice)) throw new Error('invalid voice name');
  const rate = normalizeSigned(opts.rate, '%');
  const pitch = normalizeSigned(opts.pitch, 'Hz');
  const volume = normalizeSigned(opts.volume, '%');
  const key = crypto.createHash('sha1')
    .update([voice, rate, pitch, volume, text].join('\u0000')).digest('hex');
  const file = path.join(TTS_DIR, key + '.mp3');
  if (fs.existsSync(file) && fs.statSync(file).size > 100) return { file, cached: true };
  const tmp = file + '.' + process.pid + '.tmp';
  try {
    await runPython(
      [TTS_SCRIPT, '--say', '--out', tmp, '--voice', voice, '--rate', rate, '--pitch', pitch, '--volume', volume],
      text, TTS_TIMEOUT_MS
    );
    if (!fs.existsSync(tmp) || fs.statSync(tmp).size < 100) throw new Error('tts produced empty audio');
    fs.renameSync(tmp, file);
    return { file, cached: false };
  } catch (e) {
    try { if (fs.existsSync(tmp)) fs.unlinkSync(tmp); } catch (_) { /* ignore */ }
    throw e;
  }
}

// ------------------------------------------------------------------- claude
function decodeQuery(q) {
  const s = String(q == null ? '' : q);
  if (!s) return '';
  const tryB64 = (str) => {
    try {
      // 长度不是 4 的倍数时 Node 会静默丢掉尾部字节，导致中文错位；
      // 先补 '=' 再解，能救回被截断几个字符的 base64。
      const t = str.replace(/=+$/, '');
      const padded = t + '='.repeat((4 - (t.length % 4)) % 4);
      const buf = Buffer.from(padded, 'base64');
      if (buf.length < 2) return null;
      const txt = new TextDecoder('utf-8', { fatal: true }).decode(buf);
      if (!txt) return null;
      if (/[\u0000-\u0008\u000b\u000c\u000e-\u001f]/.test(txt)) return null;
      return /[\u4e00-\u9fffA-Za-z0-9]/.test(txt) ? txt : null;
    } catch (_) { return null; }
  };
  // URLSearchParams turns a literal '+' into a space. Restore those bytes
  // before trying base64, otherwise the payload is shifted and unusable.
  const restored = s.replace(/\s+/g, '+');
  if (restored.length >= 16 && /^[A-Za-z0-9+/=]+$/.test(restored)) {
    const txt = tryB64(restored);
    if (txt) return txt;
  }
  const compact = s.replace(/\s+/g, '');
  if (compact.length >= 16 && /^[A-Za-z0-9+/=]+$/.test(compact)) {
    const txt = tryB64(compact);
    if (txt) return txt;
  }
  // Chat transports sometimes collapse the space that replaced a base64 '+',
  // losing the byte entirely. Try re-inserting '+' at every position and keep
  // the first variant that decodes to real CJK text.
  if (s.length >= 8 && s.length <= 512 && /^[A-Za-z0-9+/=]+$/.test(s)) {
    for (let i = 1; i < s.length; i++) {
      if (s[i] === '+' || s[i] === '=') continue;
      const txt = tryB64(s.slice(0, i) + '+' + s.slice(i));
      if (txt && /[\u4e00-\u9fff]/.test(txt)) return txt;
    }
    // Looks like broken base64 but nothing decodable: don't feed garbage to Claude.
    if (s.length >= 16) {
      console.error('[decodeQuery] undecodable base64-like message, len=' + s.length
        + ' head=' + s.slice(0, 48));
      return '';
    }
  }
  // 走到这里说明两种解码都没成。如果它长得像 base64（只有 base64 字符和空白、
  // 且长度够），说明传进来的消息本身就是坏的（典型：URL 里的 '+' 变成空格，
  // 同时掉了几个字符）。这种串绝不能当普通消息丢给 Claude —— 那会把一串乱码
  // 写进会话、白烧 token，模型还得自己猜着解 base64。直接判为无效，
  // 让上层返回 400，并在日志里留证据。
  if (s.length >= 16 && /^[A-Za-z0-9+/=\s]+$/.test(s) && /\s/.test(s)) {
    console.error('[decodeQuery] undecodable base64-like message, len=' + s.length
      + ' head=' + s.slice(0, 48));
    return '';
  }
  if (s.includes(' ') || s.length < 50) return s;
  return tryB64(s) || s;
}
function runClaude(message, timeoutMs) {
  return new Promise((resolve, reject) => {
    const msg = String(message || '').trim();
    if (!msg) return reject(new Error('message is required'));
    const child = spawn('node', [RUN_CLAUDE], {
      cwd: ROOT,
      stdio: ['ignore', 'pipe', 'pipe'],
      env: Object.assign({}, process.env, {
        ANTHROPIC_DISABLE_PREFLIGHT: '1',
        CLAUDE_CAPTURE_STDIO: '1',
        CLAUDE_MSG: Buffer.from(msg).toString('base64'),
      }),
    });
    let out = '';
    let err = '';
    let done = false;
    const timer = setTimeout(() => {
      if (done) return;
      done = true;
      child.kill('SIGKILL');
      reject(new Error('Claude timeout after ' + Math.round(timeoutMs / 1000) + 's'));
    }, timeoutMs);
    child.stdout.on('data', (d) => { out += d.toString(); });
    child.stderr.on('data', (d) => { err += d.toString(); });
    child.on('error', (e) => { if (!done) { done = true; clearTimeout(timer); reject(e); } });
    child.on('close', (code) => {
      if (done) return;
      done = true;
      clearTimeout(timer);
      const text = out.replace(/\x1b\[[0-9;]*m/g, '').trim();
      if (code !== 0 && !text) return reject(new Error((err || 'claude exited ' + code).slice(0, 800)));
      resolve(text || err.trim() || '(Claude returned no output)');
    });
  });
}

// ---------------------------------------------------------------- http utils
function sendJson(res, code, obj) {
  const body = JSON.stringify(obj);
  res.writeHead(code, {
    'Content-Type': 'application/json; charset=utf-8',
    'Content-Length': Buffer.byteLength(body),
    'Access-Control-Allow-Origin': '*',
  });
  res.end(body);
}
function sendText(res, code, text) {
  res.writeHead(code, {
    'Content-Type': 'text/plain; charset=utf-8',
    'Content-Length': Buffer.byteLength(text),
    'Access-Control-Allow-Origin': '*',
  });
  res.end(text);
}
function readBody(req, limit) {
  return new Promise((resolve, reject) => {
    let size = 0;
    const chunks = [];
    req.on('data', (c) => {
      size += c.length;
      if (size > limit) { reject(new Error('body too large')); req.destroy(); return; }
      chunks.push(c);
    });
    req.on('end', () => resolve(Buffer.concat(chunks).toString('utf8')));
    req.on('error', reject);
  });
}
async function readJson(req, limit) {
  const raw = await readBody(req, limit || 1024 * 1024);
  if (!raw) return {};
  try {
    return JSON.parse(raw);
  } catch (e) {
    const err = new Error('invalid JSON body');
    err.statusCode = 400;
    throw err;
  }
}
function authOk(req, url) {
  const token = url.searchParams.get('token') ||
    req.headers['x-api-key'] || req.headers['authorization']?.replace(/^Bearer\s+/i, '');
  return token === API_TOKEN;
}
function serveStatic(req, res, urlPath) {
  const rel = urlPath === '/' ? 'index.html' : urlPath.replace(/^\/+/, '');
  const file = path.join(PUBLIC_DIR, rel);
  if (!file.startsWith(PUBLIC_DIR + path.sep) && file !== path.join(PUBLIC_DIR, 'index.html')) {
    return sendText(res, 403, 'forbidden');
  }
  fs.readFile(file, (err, buf) => {
    if (err) return sendText(res, 404, 'Not found');
    const ext = path.extname(file).toLowerCase();
    const mime = {
      '.html': 'text/html; charset=utf-8', '.js': 'application/javascript; charset=utf-8',
      '.css': 'text/css; charset=utf-8', '.svg': 'image/svg+xml', '.json': 'application/json; charset=utf-8',
      '.png': 'image/png', '.ico': 'image/x-icon', '.mp3': 'audio/mpeg',
    }[ext] || 'application/octet-stream';
    res.writeHead(200, { 'Content-Type': mime, 'Cache-Control': ext === '.html' ? 'no-cache' : 'public, max-age=300' });
    res.end(buf);
  });
}

// ------------------------------------------------------------------ handlers
async function handle(req, res, url) {
  const p = url.pathname;

  if (req.method === 'OPTIONS') {
    res.writeHead(204, {
      'Access-Control-Allow-Origin': '*',
      'Access-Control-Allow-Methods': 'GET,POST,DELETE,OPTIONS',
      'Access-Control-Allow-Headers': 'Content-Type,x-api-key,Authorization',
    });
    return res.end();
  }

  if (p === '/health') {
    let voices = voicesCache ? voicesCache.total : null;
    return sendJson(res, 200, {
      ok: true, service: 'voice-chatbot', port: PORT, voices,
      tts: 'edge-tts', engine: 'local+claude', time: new Date().toISOString(),
    });
  }

  // platform standard
  if (p === '/ask/claude') {
    let q = url.searchParams.get('q') || '';
    if (req.method === 'POST') {
      const body = await readBody(req, 1024 * 1024);
      try {
        const j = JSON.parse(body);
        q = j.q || j.message || j.prompt || q;
      } catch (_) {
        q = body || q;
      }
    }
    const message = decodeQuery(q);
    if (!message) return sendText(res, 400, 'missing q');
    // "reply with: X" directives are answered instantly, without spawning Claude.
    const quick = generate(message, { name: '', langPref: 'zh' });
    if (quick.intent === 'echo') return sendText(res, 200, quick.reply);
    try {
      const text = await runClaude(message, ASK_TIMEOUT_MS);
      return sendText(res, 200, text);
    } catch (e) {
      // The nested claude CLI can be blocked upstream (401/502). Keep the
      // platform endpoint usable by degrading to the local engine.
      console.error('[/ask/claude] claude unavailable, local fallback:', e.message);
      res.setHeader('X-Fallback', 'local');
      return sendText(res, 200, generate(message, { name: '', langPref: 'zh' }).reply);
    }
  }

  if (p === '/api/ui-config') {
    return sendJson(res, 200, {
      ok: true, token: API_TOKEN,
      defaults: { voice: 'zh-CN-XiaoxiaoNeural', rate: 0, pitch: 0, volume: 0, engine: 'local' },
      maxTtsChars: 1500,
    });
  }

  if (p === '/api/voices') {
    try {
      const force = url.searchParams.get('refresh') === '1';
      const lib = await getVoices(force);
      return sendJson(res, 200, lib);
    } catch (e) {
      return sendJson(res, 502, { ok: false, error: 'voice catalog unavailable: ' + e.message });
    }
  }

  if (p === '/api/history') {
    const id = sessionId(url.searchParams.get('session'));
    if (req.method === 'DELETE') {
      if (!authOk(req, url)) return sendJson(res, 401, { ok: false, error: 'token required' });
      delete history[id];
      saveHistorySoon();
      return sendJson(res, 200, { ok: true, session: id, cleared: true });
    }
    const s = getSession(id);
    return sendJson(res, 200, { ok: true, session: id, name: s.name, messages: s.messages });
  }

  if (p === '/api/chat') {
    if (req.method !== 'POST') return sendJson(res, 405, { ok: false, error: 'POST only' });
    const body = await readJson(req, 256 * 1024);
    const message = decodeQuery(String(body.message || body.q || '').trim());
    if (!message) return sendJson(res, 400, { ok: false, error: 'message is required' });
    const id = sessionId(body.session);
    const engine = body.engine === 'claude' ? 'claude' : 'local';
    const session = getSession(id);
    appendMessage(id, 'user', message);
    try {
      let reply, intent, replyLang, suggestions;
      let engineUsed = engine;
      let warning = null;
      if (engine === 'claude') {
        try {
          const out = await runClaude(message, Number(body.timeout_ms) || 300000);
          reply = cleanForSpeech(out.slice(0, 8000));
          intent = 'claude';
          replyLang = /[\u4e00-\u9fff]/.test(reply) ? 'zh' : 'en';
          suggestions = replyLang === 'zh'
            ? ['继续追问', '讲个笑话', '换个话题'] : ['Follow up', 'Tell me a joke', 'Change topic'];
        } catch (ce) {
          // Claude channel unavailable: keep the conversation alive locally.
          const r = generate(message, session);
          reply = r.reply; intent = 'local-fallback'; replyLang = r.lang; suggestions = r.suggestions;
          engineUsed = 'local-fallback';
          warning = 'Claude 暂不可用，已用本地引擎回复。原因：' + ce.message.slice(0, 160);
          console.error('[/api/chat] claude fallback:', ce.message.slice(0, 200));
        }
      } else {
        const r = generate(message, session);
        reply = r.reply; intent = r.intent; replyLang = r.lang; suggestions = r.suggestions;
      }
      appendMessage(id, 'assistant', reply, { intent, engine: engineUsed });
      return sendJson(res, 200, {
        ok: true, session: id, engine: engineUsed, reply, intent, lang: replyLang,
        suggestions, voice: body.voice || null, warning,
        speech: { text: reply.slice(0, 1500) },
        ts: Date.now(),
      });
    } catch (e) {
      console.error('[/api/chat]', e.message);
      return sendJson(res, 502, { ok: false, error: e.message });
    }
  }

  if (p === '/api/tts') {
    if (!authOk(req, url)) return sendJson(res, 401, { ok: false, error: 'token required (default: agent)' });
    let opts;
    if (req.method === 'POST') {
      const body = await readJson(req, 64 * 1024);
      opts = { text: body.text, voice: body.voice, rate: body.rate, pitch: body.pitch, volume: body.volume };
    } else {
      opts = {
        text: url.searchParams.get('q') || url.searchParams.get('text') || '',
        voice: url.searchParams.get('voice') || '',
        rate: url.searchParams.get('rate') || 0,
        pitch: url.searchParams.get('pitch') || 0,
        volume: url.searchParams.get('volume') || 0,
      };
    }
    try {
      const { file, cached } = await synthesize(opts);
      const stat = fs.statSync(file);
      res.writeHead(200, {
        'Content-Type': 'audio/mpeg',
        'Content-Length': stat.size,
        'Cache-Control': 'public, max-age=86400',
        'X-TTS-Cache': cached ? 'hit' : 'miss',
        'Access-Control-Allow-Origin': '*',
      });
      return fs.createReadStream(file).pipe(res);
    } catch (e) {
      console.error('[/api/tts]', e.message);
      return sendJson(res, 502, { ok: false, error: e.message });
    }
  }

  if (p === '/api/claude') {
    if (req.method !== 'POST') return sendJson(res, 405, { ok: false, error: 'POST only' });
    const body = await readJson(req, 256 * 1024);
    const message = decodeQuery(String(body.message || body.q || '').trim());
    if (!message) return sendJson(res, 400, { ok: false, error: 'message is required' });
    try {
      const text = await runClaude(message, Number(body.timeout_ms) || ASK_TIMEOUT_MS);
      return sendJson(res, 200, { ok: true, reply: text });
    } catch (e) {
      return sendJson(res, 502, { ok: false, error: e.message });
    }
  }

  // static webapp
  if (req.method === 'GET' || req.method === 'HEAD') return serveStatic(req, res, p);
  return sendJson(res, 404, { ok: false, error: 'not found' });
}

const server = http.createServer((req, res) => {
  let url;
  try {
    url = new URL(req.url, 'http://localhost');
  } catch (_) {
    return sendText(res, 400, 'bad request');
  }
  const started = Date.now();
  res.on('finish', () => {
    console.log(new Date().toISOString(), req.method, url.pathname, res.statusCode, (Date.now() - started) + 'ms');
  });
  handle(req, res, url).catch((e) => {
    const code = e.statusCode || 500;
    if (code >= 500) console.error('[unhandled]', e);
    if (!res.headersSent) sendJson(res, code, { ok: false, error: e.message });
    else res.end();
  });
});

server.listen(PORT, '0.0.0.0', () => {
  console.log(`[voice-chatbot] listening on http://0.0.0.0:${PORT}`);
  // Warm the voice catalog in the background so /api/voices is instant.
  getVoices().then((lib) => console.log(`[voices] ready: ${lib.total} voices, ${lib.languages.length} locales`))
    .catch((e) => console.error('[voices] warmup failed:', e.message));
});

function shutdown() {
  flushHistory();
  server.close(() => process.exit(0));
  setTimeout(() => process.exit(0), 1500).unref();
}
process.on('SIGTERM', shutdown);
process.on('SIGINT', shutdown);
