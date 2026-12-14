'use strict';
// Local, dependency-free chatbot engine. It keeps conversations coherent enough
// for a voice assistant demo and hands off to Claude when the user asks for more.

const JOKES = [
  '为什么程序员分不清万圣节和圣诞节？因为 Oct 31 等于 Dec 25。',
  '一只程序员的猫叫什么？Ctrl 喵。',
  '我问电脑：你冷吗？它说：我开了太多窗口，风有点大。',
  '为什么 Java 开发者要戴眼镜？因为他们看不见 J。',
  '老板说：这个 bug 今天必须修好。我说：可是它昨天还好好的。',
];
const EN_JOKES = [
  'Why do programmers prefer dark mode? Because light attracts bugs.',
  'Why did the developer go broke? Because he used up all his cache.',
  'I told my computer I needed a break, and it said: no problem, I will go to sleep.',
];

const TOPICS = {
  music: { zh: '音乐是个好话题！我最近在循环一些轻爵士，适合写代码时当背景。你平时喜欢什么曲风？', en: 'Music is a great topic. I have been looping light jazz for coding. What genres do you like?' },
  movie: { zh: '电影我聊得来。悬疑片适合一起推理，喜剧片适合放松。你最近看过哪部让你印象深刻的？', en: 'I enjoy movies too. Mystery films are great for reasoning, comedies for relaxing. What did you watch lately?' },
  food: { zh: '说到吃我就来劲了。今天想吃点热乎的，还是一杯冰饮？我可以帮你出菜单。', en: 'Food talk always works. Something warm today, or an iced drink? I can help you plan a menu.' },
  travel: { zh: '旅行最棒的是换一种节奏生活。你更偏爱海边、山林，还是城市漫步？', en: 'Travel is about changing your rhythm. Do you prefer the seaside, mountains, or city walks?' },
  study: { zh: '学习这件事，拆成小目标会轻松很多。你现在在学什么？我可以帮你拆计划。', en: 'Learning gets easier when split into small goals. What are you studying? I can help plan it.' },
  work: { zh: '工作上的事，先把最难的二十分钟留给最重要的一项，效率会高很多。最近卡在哪一步？', en: 'At work, give your most important task the first twenty focused minutes. What is blocking you?' },
  sleep: { zh: '睡不着的时候，试试把屏幕放下二十分钟，再做几次深呼吸。要我读一段白噪声脚本吗？', en: 'If you cannot sleep, put the screen down for twenty minutes and breathe slowly. Want a calm script?' },
  sport: { zh: '运动不用一上来就很猛，快走二十分钟就已经很有效。你更喜欢跑步还是力量训练？', en: 'You do not need an intense workout. A twenty minute brisk walk works. Running or strength training?' },
  code: { zh: '写代码遇到问题，先把错误信息读三遍，再缩小复现范围，通常就能定位。把报错发我看看？', en: 'When code breaks, read the error three times and shrink the reproduction. Paste the error here?' },
  weather: { zh: '我这个本地引擎拿不到实时天气，不过切到 Claude AI 模式可以让我联网帮你查。也可以告诉我城市，我先给你穿衣建议。', en: 'The local engine cannot fetch live weather, but Claude AI mode can look it up. Tell me the city and I can still suggest what to wear.' },
};

const FALLBACKS_ZH = [
  '我听到你说“{topic}”了。想让我从哪个角度陪你聊：给你建议、帮你梳理，还是讲个笑话？',
  '有意思，关于“{topic}”你更在意结果，还是过程中的感受？',
  '我先接住这句“{topic}”。如果把它拆成一件今天就能做的小事，你希望是什么？',
  '嗯，我在认真听。你可以再多说一点“{topic}”的背景吗？',
  '这个话题我陪你聊。你希望我给出直接建议，还是先听你说完？',
];
const FALLBACKS_EN = [
  'I heard you mention "{topic}". Want advice, a summary, or just a listening ear?',
  'Interesting. With "{topic}", do you care more about the outcome or the process?',
  'I am with you. Could you tell me a bit more about "{topic}"?',
];

function pick(arr) {
  return arr[Math.floor(Math.random() * arr.length)];
}

function safeMath(expr) {
  const cleaned = expr.replace(/[，,]/g, '').replace(/×/g, '*').replace(/÷/g, '/')
    .replace(/[０-９]/g, (d) => String.fromCharCode(d.charCodeAt(0) - 0xfee0))
    .replace(/[^0-9+\-*/().%\s]/g, '');
  if (!cleaned.trim() || !/[0-9]/.test(cleaned)) return null;
  try {
    // eslint-disable-next-line no-new-func
    const val = Function('"use strict";return (' + cleaned.replace(/\^/g, '**') + ')')();
    if (typeof val !== 'number' || !Number.isFinite(val)) return null;
    return { expr: cleaned.trim(), value: Math.round(val * 1e8) / 1e8 };
  } catch (_) {
    return null;
  }
}

function nowText(lang) {
  const d = new Date();
  try {
    return d.toLocaleString(lang === 'en' ? 'en-US' : 'zh-CN', {
      timeZone: 'Asia/Shanghai', hour12: false,
      year: 'numeric', month: '2-digit', day: '2-digit',
      hour: '2-digit', minute: '2-digit', weekday: 'long',
    });
  } catch (_) {
    return d.toISOString();
  }
}

function cleanForSpeech(text) {
  return String(text).replace(/^#+\s*/gm, '').replace(/[*_`>]/g, '').replace(/\n{3,}/g, '\n\n').trim();
}

/**
 * Generate a reply.
 * @param {string} raw user message
 * @param {{name?:string, langPref?:'zh'|'en'}} session mutable session
 * @returns {{reply:string, intent:string, lang:'zh'|'en', suggestions:string[]}}
 */
function generate(raw, session) {
  const text = String(raw || '').trim();
  const lower = text.toLowerCase();
  const lang = session.langPref === 'en' ? 'en' : 'zh';
  const zh = lang !== 'en';

  // language preference switches
  if (/(说|讲|用|切换成|换成).{0,4}(英文|英语)|speak english|in english|switch to english/i.test(text)) {
    session.langPref = 'en';
    return { reply: 'Sure, switching to English. What would you like to talk about?', intent: 'lang', lang: 'en', suggestions: ['Tell me a joke', 'What can you do?', 'What time is it?'] };
  }
  if (/(说|讲|用|切换成|换成).{0,4}(中文|汉语)|speak chinese|switch to chinese/i.test(text)) {
    session.langPref = 'zh';
    return { reply: '好，已切换成中文。想聊点什么？', intent: 'lang', lang: 'zh', suggestions: ['讲个笑话', '你会做什么', '现在几点'] };
  }

  // explicit "reply with: X" directives (useful for API probes and quick echoes)
  const direct = text.match(/^(?:请|帮我|麻烦)?\s*(?:只)?(?:回复|回答|说|输出)[^：:\n]{0,10}[：:]\s*([\s\S]+)$/);
  if (direct && direct[1].trim()) {
    const say = direct[1].trim().slice(0, 300);
    return { reply: say, intent: 'echo', lang, suggestions: zh ? ['讲个笑话', '换个话题'] : ['Tell me a joke', 'Change topic'] };
  }
  // "仅回复 ok 即可" / "只回复 ok 就行" without a colon (e.g. /ask/claude health probe)
  const shortReply = text.match(/(?:仅|只|请)?\s*回复\s*([A-Za-z0-9\u4e00-\u9fff._\-]{1,30}?)\s*(?:即可|就行|就好|就可以了?|就好了?)/);
  if (shortReply && shortReply[1]) {
    const say = shortReply[1].trim().slice(0, 300);
    return { reply: say, intent: 'echo', lang, suggestions: zh ? ['讲个笑话', '换个话题'] : ['Tell me a joke', 'Change topic'] };
  }

  // asking for the remembered name must be handled before the "我叫X" capture
  const askName = /(我叫什么|我叫啥|我是谁|我的名字是什么|what'?s my name|who am i)/i.test(text);
  if (askName) {
    if (session.name) {
      return zh ? { reply: `你叫${session.name}，我记着呢。`, intent: 'askname', lang, suggestions: ['讲个笑话', '继续聊天'] }
        : { reply: `You are ${session.name}. I remember.`, intent: 'askname', lang, suggestions: ['Tell me a joke'] };
    }
    return zh ? { reply: '你还没告诉我名字呢。可以这样说：我叫小明。', intent: 'askname', lang, suggestions: ['我叫小明'] }
      : { reply: 'You have not told me yet. Try: my name is Alex.', intent: 'askname', lang, suggestions: ['My name is Alex'] };
  }

  // remember user's name
  const nameMatch = text.match(/(?:我叫|我的名字(?:叫|是)|叫我)\s*([\u4e00-\u9fa5A-Za-z0-9]{1,12})/) ||
    text.match(/(?:my name is|call me)\s+([A-Za-z0-9]{1,16})/i);
  if (nameMatch && !/^(什么|啥|谁|什麼|甚麼)$/.test(nameMatch[1])) {
    session.name = nameMatch[1];
    return zh
      ? { reply: `记住了，${session.name}。很高兴认识你！想先从哪个话题开始？`, intent: 'name', lang, suggestions: ['讲个笑话', '你有什么声音', '今天适合做什么'] }
      : { reply: `Nice to meet you, ${session.name}. Where should we start?`, intent: 'name', lang, suggestions: ['Tell me a joke', 'Which voices do you have?', 'What should I do today?'] };
  }

  // math
  if (/(计算|算一下|等于多少|calculate|what is|\d\s*[+\-*/^×÷]\s*\d)/i.test(text)) {
    const m = text.match(/[-+0-9０-９.()\s×÷*/^%]{3,}/);
    if (m) {
      const res = safeMath(m[0]);
      if (res) {
        return zh
          ? { reply: `${res.expr} 的结果是 ${res.value}。`, intent: 'math', lang, suggestions: ['再算一个', '讲个笑话'] }
          : { reply: `${res.expr} equals ${res.value}.`, intent: 'math', lang, suggestions: ['Another one', 'Tell me a joke'] };
      }
    }
  }

  // greetings
  if (/^(你好|您好|嗨|哈喽|哈啰|早上好|中午好|下午好|晚上好|早安|在吗|hello|hi|hey|good morning|good evening)\b|^(你好|您好|嗨|哈喽)/i.test(text)) {
    const whoZh = session.name ? `${session.name}，` : '';
    const whoEn = session.name ? `, ${session.name}` : '';
    return zh
      ? { reply: `${whoZh}你好呀！我是语音聊天机器人，回复会自动用你选的声音朗读出来。今天想聊点什么？`, intent: 'greeting', lang, suggestions: ['讲个笑话', '你有什么声音', '现在几点'] }
      : { reply: `Hi${whoEn}! I am your voice chatbot. My replies are read aloud with the voice you pick. What is on your mind?`, intent: 'greeting', lang, suggestions: ['Tell me a joke', 'Which voices do you have?', 'What time is it?'] };
  }

  // identity
  if (/(你是谁|你叫什么|你的名字|介绍一下你自己|who are you|what are you)/i.test(text)) {
    return zh
      ? { reply: '我是语音聊天机器人，运行在你自己的项目里。我可以聊天、算数、讲笑话，并且内置了三百多种神经网络发音人，回复会直接朗读。需要更强的推理时，把模式切到 Claude AI 就行。', intent: 'identity', lang, suggestions: ['你有什么声音', '讲个笑话', '切到 AI 模式'] }
      : { reply: 'I am your local voice chatbot. I can chat, do math, tell jokes, and speak through 300+ neural voices. Switch to Claude AI mode when you need deeper reasoning.', intent: 'identity', lang, suggestions: ['Which voices do you have?', 'Tell me a joke'] };
  }

  // engines / api explanation
  if (/(本地快聊|本地引擎|claude\s*ai|claude)/i.test(text) && /(区别|不同|分别|接口|api|是什么|啥)/i.test(text)) {
    return zh
      ? { reply: '本地快聊是内置规则引擎，离线即时回复，擅长问候、算数、讲笑话这些；Claude AI 走容器内的 Claude，回复慢一些，但能做开放域推理。两者都调 POST /api/chat，用 engine 字段选 local 或 claude；平台标准入口是 GET 或 POST /ask/claude。Claude 不可用时会自动降级回本地引擎。', intent: 'engine', lang, suggestions: ['讲个笑话', '切到 AI 模式', '你有什么声音'] }
      : { reply: 'Local quick chat is a built-in rule engine: offline, instant, good for greetings, math and jokes. Claude AI uses the container Claude: slower, but handles open-ended reasoning. Both go through POST /api/chat with an engine field of local or claude; the platform standard entry is GET or POST /ask/claude. If Claude is unavailable it falls back to the local engine.', intent: 'engine', lang, suggestions: ['Tell me a joke', 'Switch to AI mode', 'Which voices do you have?'] };
  }

  // what is a rule engine
  if (/(规则引擎|规则机器人|rule[-\s]?based|rule engine)/i.test(text)) {
    return zh
      ? { reply: '规则引擎就是一组预先写好的 if/else 关键词判断：收到消息先做正则或关键词匹配，命中哪条规则就返回对应话术，不调用大模型。好处是毫秒级、离线可用、结果可控；代价是只能答预设过的情况。本项目的规则就在 lib/bot.js，比如命中「笑话」随机回一条段子，命中「25*4+6」就用安全表达式算出 106。开放域问题请切 Claude AI。', intent: 'ruleengine', lang, suggestions: ['讲个笑话', '本地快聊和 Claude AI 的区别', '25*4+6 等于多少'] }
      : { reply: 'A rule engine is just prewritten if/else plus keyword matching: each message is checked with regex or keywords, and the matching rule returns a canned reply, with no LLM involved. That makes it millisecond-fast, offline and predictable, but it only answers cases someone anticipated. In this project the rules live in lib/bot.js: saying "joke" returns a random joke, and "25*4+6" is evaluated safely to 106. For open-ended questions switch to Claude AI.', intent: 'ruleengine', lang, suggestions: ['Tell me a joke', 'Difference between local and Claude AI', 'What is 25*4+6?'] };
  }

  // capabilities
  if (/(你会做什么|你能做什么|帮助|帮助我|功能|怎么用|help|what can you do|features)/i.test(text)) {
    return zh
      ? { reply: '我能做这些：一，陪聊和日常问答；二，做四则运算；三，讲笑话；四，用三百多种声音朗读回复，还能调语速、音调和音量；五，切换 Claude AI 模式做深度对话。你想先试哪一个？', intent: 'help', lang, suggestions: ['讲个笑话', '25*4+6 等于多少', '推荐一个声音'] }
      : { reply: 'I can chat, do math, tell jokes, speak replies with 300+ neural voices with adjustable rate, pitch and volume, and switch to Claude AI mode for deeper conversations. What first?', intent: 'help', lang, suggestions: ['Tell me a joke', 'What is 25*4+6?', 'Recommend a voice'] };
  }

  // voices
  if (/(声音|语音|发音|音色|voice|speak|朗读|tts)/i.test(text)) {
    return zh
      ? { reply: '语音库是这台机器人的重头戏：内置三百一十五个神经网络发音人，覆盖中文普通话、粤语、台湾腔，以及英语、日语、韩语、法语、德语等几十种语言。左边语音库可以试听和搜索，还能调语速、音调、音量。选中后我每条回复都会自动朗读。', intent: 'voice', lang, suggestions: ['推荐一个声音', '试试粤语', '讲个笑话'] }
      : { reply: 'The voice library is the star here: 315 neural voices across Chinese, English, Japanese, Korean, French, German and dozens more. Try previews in the sidebar and tune rate, pitch and volume. Every reply is read aloud with your selection.', intent: 'voice', lang, suggestions: ['Recommend a voice', 'Tell me a joke'] };
  }

  // time/date
  if (/(几点|时间|日期|今天几号|星期几|what time|what day|date)/i.test(text)) {
    return zh
      ? { reply: `现在是 ${nowText('zh')}（北京时间）。`, intent: 'time', lang, suggestions: ['讲个笑话', '今天适合做什么'] }
      : { reply: `It is ${nowText('en')} in Beijing time.`, intent: 'time', lang, suggestions: ['Tell me a joke'] };
  }

  // joke follow-up: 再讲一个 / 再来一个
  if (/(再讲一个|再来一个|再来个|再讲个笑话)/i.test(text)) {
    return zh
      ? { reply: pick(JOKES), intent: 'joke', lang, suggestions: ['再来一个', '你也太冷了', '换个话题'] }
      : { reply: pick(EN_JOKES), intent: 'joke', lang, suggestions: ['Another one', 'Change topic'] };
  }

  // reaction to a cold joke (follow-up chip "你也太冷了")
  if (/(你也太冷|太冷了|冷死了|好冷啊|冷场了)/i.test(text)) {
    return zh
      ? { reply: '哈哈，冷笑话就是靠冷取胜的。要不要我再讲一个，或者你出个话题？', intent: 'mood', lang, suggestions: ['再来一个', '换个话题'] }
      : { reply: 'Ha, that one was ice-cold on purpose. Want another one or a different topic?', intent: 'mood', lang, suggestions: ['Another one', 'Change topic'] };
  }

  // jokes
  if (/(笑话|讲个.*笑|joke|funny)/i.test(text)) {
    return zh
      ? { reply: pick(JOKES), intent: 'joke', lang, suggestions: ['再来一个', '你也太冷了', '换个话题'] }
      : { reply: pick(EN_JOKES), intent: 'joke', lang, suggestions: ['Another one', 'Change topic'] };
  }

  // thanks
  if (/(谢谢|多谢|感谢|thank|thanks|thx)/i.test(text)) {
    return zh
      ? { reply: '不客气！能帮上忙就好。还想继续聊点什么？', intent: 'thanks', lang, suggestions: ['讲个笑话', '推荐一个声音'] }
      : { reply: 'You are welcome. What next?', intent: 'thanks', lang, suggestions: ['Tell me a joke'] };
  }

  // goodbye
  if (/(再见|拜拜|晚安|bye|goodbye|see you|good night)/i.test(text)) {
    return zh
      ? { reply: '好，那先聊到这。需要我时随时叫我，祝你今天顺顺利利！', intent: 'bye', lang, suggestions: ['再见'] }
      : { reply: 'See you soon. Call me whenever you need me!', intent: 'bye', lang, suggestions: ['Bye'] };
  }

  // mood
  if (/(难过|伤心|不开心|焦虑|压力|烦|sad|anxious|stressed|upset)/i.test(text)) {
    return zh
      ? { reply: '听起来你现在不太轻松。先别急着解决所有事，深呼吸一下。愿意的话，把最让你烦的那一件事说给我听，我陪你拆开。', intent: 'mood', lang, suggestions: ['我压力很大', '给我一点建议', '讲个笑话放松一下'] }
      : { reply: 'That sounds heavy. Take one slow breath before solving everything. Tell me the one thing bothering you most, and we will unpack it together.', intent: 'mood', lang, suggestions: ['I am stressed', 'Give me advice'] };
  }
  if (/(开心|高兴|太好了|happy|great|awesome)/i.test(text)) {
    return zh
      ? { reply: '听到你开心我也跟着高兴！好事值得多说两遍，是什么让你心情这么好？', intent: 'mood', lang, suggestions: ['讲个笑话庆祝一下', '继续聊聊'] }
      : { reply: 'Love that energy. What made your day?', intent: 'mood', lang, suggestions: ['Tell me a joke'] };
  }

  // topics
  for (const [key, val] of Object.entries(TOPICS)) {
    const words = {
      music: /音乐|歌|music|song/, movie: /电影|movie|film/, food: /吃|美食|饿|food|eat/,
      travel: /旅行|旅游|travel|trip/, study: /学习|考试|study|exam/,
      work: /工作|加班|work|office/, sleep: /失眠|睡眠|睡觉|sleep/,
      sport: /运动|跑步|健身|sport|run|gym/, code: /代码|编程|bug|code|program/,
      weather: /天气|下雨|weather|rain/,
    }[key];
    if (words && words.test(lower)) {
      let reply = val[lang];
      if (key === 'sleep' && session.name) reply = zh ? `${session.name}，` + reply : `${session.name}, ` + reply;
      const sugg = zh
        ? ['给我具体建议', '换个话题', '讲个笑话']
        : ['Give me specific advice', 'Change topic', 'Tell me a joke'];
      return { reply, intent: key, lang, suggestions: sugg };
    }
  }

  // fallback
  const topic = text.length > 30 ? text.slice(0, 30) + '…' : text;
  const reply = zh ? pick(FALLBACKS_ZH).replace('{topic}', topic) : pick(FALLBACKS_EN).replace('{topic}', topic);
  return {
    reply,
    intent: 'fallback',
    lang,
    suggestions: zh ? ['换个话题聊聊', '讲个笑话', '切到 AI 模式'] : ['Change topic', 'Tell me a joke', 'Use AI mode'],
  };
}

module.exports = { generate, cleanForSpeech, safeMath };
