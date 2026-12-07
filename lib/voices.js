'use strict';
// Voice metadata helpers: language labels + curated character presets.

const LANG_LABELS = {
  'zh-CN': '中文（普通话）', 'zh-HK': '中文（粤语）', 'zh-TW': '中文（台湾）',
  'en-US': '英语（美国）', 'en-GB': '英语（英国）', 'en-AU': '英语（澳洲）',
  'en-CA': '英语（加拿大）', 'en-IN': '英语（印度）', 'en-IE': '英语（爱尔兰）',
  'en-NZ': '英语（新西兰）', 'en-ZA': '英语（南非）',
  'ja-JP': '日语', 'ko-KR': '韩语', 'fr-FR': '法语', 'fr-CA': '法语（加拿大）',
  'de-DE': '德语', 'es-ES': '西班牙语', 'es-MX': '西班牙语（墨西哥）',
  'es-AR': '西班牙语（阿根廷）', 'it-IT': '意大利语', 'pt-BR': '葡萄牙语（巴西）',
  'pt-PT': '葡萄牙语', 'ru-RU': '俄语', 'ar-SA': '阿拉伯语', 'ar-EG': '阿拉伯语（埃及）',
  'hi-IN': '印地语', 'th-TH': '泰语', 'vi-VN': '越南语', 'id-ID': '印尼语',
  'ms-MY': '马来语', 'tr-TR': '土耳其语', 'nl-NL': '荷兰语', 'pl-PL': '波兰语',
  'sv-SE': '瑞典语', 'da-DK': '丹麦语', 'fi-FI': '芬兰语', 'nb-NO': '挪威语',
  'cs-CZ': '捷克语', 'el-GR': '希腊语', 'he-IL': '希伯来语', 'hu-HU': '匈牙利语',
  'uk-UA': '乌克兰语', 'ro-RO': '罗马尼亚语', 'sk-SK': '斯洛伐克语',
  'bg-BG': '保加利亚语', 'hr-HR': '克罗地亚语', 'ca-ES': '加泰罗尼亚语',
  'et-EE': '爱沙尼亚语', 'lt-LT': '立陶宛语', 'lv-LV': '拉脱维亚语',
  'sl-SI': '斯洛文尼亚语', 'sr-RS': '塞尔维亚语', 'fil-PH': '菲律宾语',
  'ta-IN': '泰米尔语', 'te-IN': '泰卢固语', 'bn-IN': '孟加拉语',
  'gu-IN': '古吉拉特语', 'kn-IN': '卡纳达语', 'ml-IN': '马拉雅拉姆语',
  'mr-IN': '马拉地语', 'ur-PK': '乌尔都语', 'fa-IR': '波斯语', 'af-ZA': '南非荷兰语',
  'sw-KE': '斯瓦希里语', 'zu-ZA': '祖鲁语', 'am-ET': '阿姆哈拉语',
  'is-IS': '冰岛语', 'mt-MT': '马耳他语', 'ga-IE': '爱尔兰语', 'cy-GB': '威尔士语',
};

// Curated "characters": friendly preset on top of the 300+ Edge voices.
// rate/pitch are signed strings understood by edge-tts.
const PRESETS = [
  { id: 'xiaoxiao', label: '小晓 · 温柔女声', icon: '柔', voice: 'zh-CN-XiaoxiaoNeural', lang: 'zh-CN', gender: 'Female', rate: '+0%', pitch: '+0Hz', desc: '温暖自然，适合日常聊天' },
  { id: 'xiaoyi', label: '晓伊 · 元气少女', icon: '甜', voice: 'zh-CN-XiaoyiNeural', lang: 'zh-CN', gender: 'Female', rate: '+4%', pitch: '+8Hz', desc: '活泼可爱，节奏轻快' },
  { id: 'xiaobei', label: '晓北 · 幽默东北腔', icon: '趣', voice: 'zh-CN-liaoning-XiaobeiNeural', lang: 'zh-CN', gender: 'Female', rate: '+0%', pitch: '+2Hz', desc: '自带笑点的东北女声' },
  { id: 'xiaoni', label: '晓妮 · 明亮陕西腔', icon: '亮', voice: 'zh-CN-shaanxi-XiaoniNeural', lang: 'zh-CN', gender: 'Female', rate: '+0%', pitch: '+3Hz', desc: '爽朗明亮的陕西女声' },
  { id: 'yunxi', label: '云希 · 阳光男声', icon: '阳', voice: 'zh-CN-YunxiNeural', lang: 'zh-CN', gender: 'Male', rate: '+0%', pitch: '+0Hz', desc: '阳光少年感，聊天首选' },
  { id: 'yunjian', label: '云健 · 沉稳解说', icon: '稳', voice: 'zh-CN-YunjianNeural', lang: 'zh-CN', gender: 'Male', rate: '-3%', pitch: '-4Hz', desc: '低沉有磁性，适合听书' },
  { id: 'yunyang', label: '云扬 · 新闻主播', icon: '播', voice: 'zh-CN-YunyangNeural', lang: 'zh-CN', gender: 'Male', rate: '+0%', pitch: '+0Hz', desc: '专业可靠，播报感强' },
  { id: 'yunxia', label: '云夏 · 可爱少年', icon: '童', voice: 'zh-CN-YunxiaNeural', lang: 'zh-CN', gender: 'Male', rate: '+5%', pitch: '+10Hz', desc: '童声感，俏皮可爱' },
  { id: 'hiugaai', label: '曉佳 · 粤语女声', icon: '粤', voice: 'zh-HK-HiuGaaiNeural', lang: 'zh-HK', gender: 'Female', rate: '+0%', pitch: '+0Hz', desc: '友好自然的粤语' },
  { id: 'wanlung', label: '雲龍 · 粤语男声', icon: '龍', voice: 'zh-HK-WanLungNeural', lang: 'zh-HK', gender: 'Male', rate: '+0%', pitch: '+0Hz', desc: '亲切的粤语男声' },
  { id: 'hsiaochen', label: '曉臻 · 台湾女声', icon: '台', voice: 'zh-TW-HsiaoChenNeural', lang: 'zh-TW', gender: 'Female', rate: '+0%', pitch: '+0Hz', desc: '温柔台湾腔' },
  { id: 'aria', label: 'Aria · 自信女声', icon: 'A', voice: 'en-US-AriaNeural', lang: 'en-US', gender: 'Female', rate: '+0%', pitch: '+0Hz', desc: 'Positive & confident English' },
  { id: 'emma', label: 'Emma · 明亮女声', icon: 'E', voice: 'en-US-EmmaNeural', lang: 'en-US', gender: 'Female', rate: '+0%', pitch: '+0Hz', desc: 'Cheerful conversational English' },
  { id: 'andrew', label: 'Andrew · 温暖男声', icon: 'N', voice: 'en-US-AndrewNeural', lang: 'en-US', gender: 'Male', rate: '+0%', pitch: '+0Hz', desc: 'Warm confident English' },
  { id: 'brian', label: 'Brian · 随性男声', icon: 'B', voice: 'en-US-BrianNeural', lang: 'en-US', gender: 'Male', rate: '+0%', pitch: '+0Hz', desc: 'Casual sincere English' },
  { id: 'sonia', label: 'Sonia · 英伦女声', icon: 'S', voice: 'en-GB-SoniaNeural', lang: 'en-GB', gender: 'Female', rate: '+0%', pitch: '+0Hz', desc: 'Friendly British English' },
  { id: 'nanami', label: 'Nanami · 日语女声', icon: '日', voice: 'ja-JP-NanamiNeural', lang: 'ja-JP', gender: 'Female', rate: '+0%', pitch: '+0Hz', desc: 'やさしい日本語' },
  { id: 'sunhi', label: 'SunHi · 韩语女声', icon: '韩', voice: 'ko-KR-SunHiNeural', lang: 'ko-KR', gender: 'Female', rate: '+0%', pitch: '+0Hz', desc: '친근한 한국어' },
];

function langLabel(locale) {
  return LANG_LABELS[locale] || locale;
}

function decorate(voice) {
  return {
    shortName: voice.shortName,
    name: String(voice.name || voice.shortName || '').replace(/^Microsoft\s+/, '').replace(/\s+Online.*$/, ''),
    locale: voice.locale,
    language: String(voice.locale || '').split('-')[0],
    langLabel: langLabel(voice.locale),
    gender: voice.gender || 'Unknown',
    personalities: voice.personalities || [],
    categories: voice.categories || [],
  };
}

function buildLibrary(rawVoices) {
  const voices = rawVoices.map(decorate).sort((a, b) => {
    if (a.locale === b.locale) return a.name.localeCompare(b.name);
    return a.locale.localeCompare(b.locale);
  });
  const counts = {};
  for (const v of voices) counts[v.locale] = (counts[v.locale] || 0) + 1;
  const languages = Object.keys(counts).sort().map((code) => ({
    code,
    label: langLabel(code),
    base: code.split('-')[0],
    count: counts[code],
  }));
  return {
    ok: true,
    total: voices.length,
    languages,
    presets: PRESETS.filter((p) => voices.some((v) => v.shortName === p.voice)),
    voices,
  };
}

module.exports = { PRESETS, LANG_LABELS, langLabel, buildLibrary };
