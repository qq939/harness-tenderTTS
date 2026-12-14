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
const ASK_TIMEOUT_MS = Number(process.env.ASK_TIMEOUT_MS || 900000); // 15 min: wait for slow Claude instead of early fallback
const TTS_TIMEOUT_MS = Number(process.env.TTS_TIMEOUT_MS || 60000);
const VOICE_CACHE_MS = 7 * 24 * 3600 * 1000;
const LOG_DIR = path.join(ROOT, 'logs');
const ACCESS_LOG = path.join(LOG_DIR, 'access.log');

fs.mkdirSync(TTS_DIR, { recursive: true });
fs.mkdirSync(LOG_DIR, { recursive: true });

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
const B64_CHARS = /^[A-Za-z0-9+/=]+$/;

// 严格 base64 解码：成功返回文本，失败返回 null（不会静默返回乱码）。
function tryDecodeB64(str) {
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
}

// 普通自然语言（英文/中文）长这样：每个词以字母开头、词长正常。
// 用来避免把 "hello how are you" 这类正常英文误判成坏掉的 base64。
function looksLikeNaturalText(s) {
  const t = String(s || '').trim();
  if (!t || !/\s/.test(t)) return false;
  const words = t.split(/\s+/);
  if (words.length < 2) return false;
  if (!/\p{L}{2,}/u.test(t)) return false;
  return words.every((w) => w.length <= 24 && /^\p{L}[\p{L}\p{N}'’.,!?;:_-]*$/u.test(w));
}

// 是否"看起来就是 base64"（只有 base64 字符和空白、长度够、且带编码特征）。
// 这类串如果解不出来，说明消息在传输中损坏了，绝不能当普通消息喂给 TUI/模型。
function looksBase64Like(s) {
  const str = String(s == null ? '' : s);
  const compact = str.replace(/\s+/g, '');
  if (compact.length < 16 || !B64_CHARS.test(compact)) return false;
  if (looksLikeNaturalText(str)) return false;
  if (/[+/=]/.test(compact)) return true;                       // 典型 base64 符号
  if (/[0-9]/.test(compact) && /[A-Z]/.test(compact)) return true; // 大小写+数字混合
  if (/[0-9]/.test(compact) && /\s/.test(str)) return true;     // '+' 被吃成空格后常带数字
  return compact.length >= 40 && /[0-9]/.test(compact);
}

// 是否值得尝试 base64 解码（合法 base64 没有空白，比如 "5L2g5aW9"）。
// 带空白/换行的串一律不算合法 base64 —— 那正是被 URL/聊天层破坏后的典型形态。
function isBase64Candidate(s) {
  const t = String(s == null ? '' : s).trim();
  if (t.length < 8 || !B64_CHARS.test(t)) return false;
  if (/[+/=]/.test(t)) return true;
  if (/[a-z]/.test(t) && /[A-Z0-9]/.test(t)) return true;
  return t.length >= 12 && t.length % 4 === 0;
}

function decodeQuery(q) {
  const s = String(q == null ? '' : q);
  if (!s) return '';
  const t = s.trim();

  // 1) 合法 base64（无空白）才解码；解不开时尝试补回传输中丢失的 '+'。
  if (isBase64Candidate(t)) {
    const txt = tryDecodeB64(t);
    if (txt) return txt;
    // A transport may swallow a '+' (URL decoding). Try re-inserting '+' at every
    // position and keep the first variant that decodes to real CJK text.
    if (t.length >= 8 && t.length <= 512) {
      for (let i = 1; i < t.length; i++) {
        if (t[i] === '+' || t[i] === '=') continue;
        const r = tryDecodeB64(t.slice(0, i) + '+' + t.slice(i));
        if (r && /[\u4e00-\u9fff]/.test(r)) return r;
      }
    }
  }

  // 2) 长得就是 base64（含空白/+/=/、长度够），却解不出来：消息已损坏
  //    （典型：URL 里的 '+' 变成空格、丢了字符）。绝不能把这种乱码当用户消息
  //    写进 TUI 或喂给模型 —— 返回 ''，让上层回 400，并在日志里留下证据。
  if (looksBase64Like(s)) {
    console.error('[decodeQuery] rejected malformed base64 len=' + s.length
      + ' head=' + JSON.stringify(s.slice(0, 48)));
    return '';
  }

  // 3) 普通短文本（"你好"、"hello" 等）原样返回。
  return s;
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

// ---------------------------------------------------------------- access log
// 是否 base64 输入：形似 base64，或已按 base64 成功解码（短串如 "5L2g5aW9"）。
function wasBase64(raw, decoded) {
  const t = String(raw == null ? '' : raw).trim();
  if (!t) return false;
  if (looksBase64Like(t)) return true;
  return !!decoded && decoded !== t && B64_CHARS.test(t);
}

// 只记录元数据（长度/来源），绝不打印消息正文和 token，避免日志泄漏隐私或密钥。
function logAccess(req, pathname, info) {
  const rec = {
    ts: new Date().toISOString(),
    path: pathname,
    method: req.method,
    ip: (req.socket && req.socket.remoteAddress) || '',
    xff: String(req.headers['x-forwarded-for'] || '').slice(0, 200),
    ua: String(req.headers['user-agent'] || '').slice(0, 200),
    len: info.len,
    b64: info.b64 === true,
    decodedLen: info.decodedLen,
    ok: info.ok !== false,
  };
  if (info.note) rec.note = String(info.note).slice(0, 120);
  const line = JSON.stringify(rec);
  console.log('[access] ' + line);
  fs.appendFile(ACCESS_LOG, line + '\n', (e) => {
    if (e) console.error('[access] append failed:', e.message);
  });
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
    const rawQ = String(q == null ? '' : q);
    const message = decodeQuery(q);
    logAccess(req, p, {
      len: rawQ.length,
      b64: wasBase64(rawQ, message),
      decodedLen: message.length,
      ok: !!message,
      note: message ? '' : 'rejected: missing/malformed q',
    });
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
    const rawMsg = String(body.message || body.q || '').trim();
    const message = decodeQuery(rawMsg);
    logAccess(req, p, {
      len: rawMsg.length,
      b64: wasBase64(rawMsg, message),
      decodedLen: message.length,
      ok: !!message,
      note: message ? '' : 'rejected: missing/malformed message',
    });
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
          const out = await runClaude(message, Number(body.timeout_ms) || ASK_TIMEOUT_MS);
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
