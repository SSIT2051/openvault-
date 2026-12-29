"""Canonical tags for the catalogue.

Crawlers keep the source site's own tags, and those mix three different things:
site names ("pornhub", "91porna", "jav"), several spellings of one genre
("big-tits", "big-boobs", "huge-tits", "busty") and plain noise ("all tags",
"sexy"). A viewer searching the catalogue wants one word per idea, so every raw
tag is folded into a canonical tag here, once, and the result is stored in
``media.tags_canon`` for the website and the cloud mirror to read.

``TAGS_VERSION`` fingerprints the table: edit an alias and the next start
recomputes every row (one pass over 60k rows) and queues the changed ones for the
cloud mirror.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterable
from typing import Any

# One entry per idea the site offers. The first raw tag of a group is the name
# the catalogue shows; every other spelling folds into it.
GROUPS: dict[str, tuple[str, ...]] = {
    # --- origin and language ------------------------------------------------
    "Japanese": ("japanese", "jav", "japanese-porn", "jap", "日本", "日本語", "日韩"),
    "Chinese": (
        "chinese",
        "china",
        "中文",
        "国产",
        "国产自拍",
        "91porna",
        "91porn",
        "91",
        "麻豆",
        "麻豆传媒",
        "madou",
        "swag",
    ),
    "Korean": ("korean", "korea", "韩国"),
    "Vanilla": (
        "pornhub",
        "xnxx",
        "xvideos",
        "xhamster",
        "txxx",
        "spankbang",
        "eporner",
        "brazzers",
        "tube",
        "mainstream",
    ),
    "Cosplay": (
        "cosplay",
        "video cosplay",
        "cosplay nude",
        "cosplay ero",
        "cosplay game",
        "cosplay free style",
        "cosplay animemanga",
        "cosplaytele",
    ),
    "Uncensored": ("uncensored", "无码"),
    "Censored": ("censored", "有码"),
    # --- people -------------------------------------------------------------
    "Asian": ("asian",),
    "Ebony": ("ebony", "black"),
    "Latina": ("latina", "gostosa"),
    "Brazil": ("brazil", "brazilian"),
    "European": ("european",),
    "Indian": ("indian",),
    "Arabic": ("arabic", "arab", "arabe"),
    "Thai": ("thai",),
    "Amateur": ("amateur", "homemade", "自拍", "业馀", "real-amateur"),
    "MILF": ("milf", "mature", "熟女", "少妇", "御姐", "mom"),
    "Wife": ("wife", "少妇", "housewife", "人妻"),
    "Hotwife": ("hotwife",),
    "Teen": ("teen", "teens"),
    "18-25": ("18-25", "teens-18", "young", "少女"),
    "Petite": ("petite", "skinny", "slim"),
    "Curvy": ("curvy", "chubby", "bbw", "thick"),
    "Pornstar": ("pornstar", "porn-star"),
    "Slut": ("slut", "母狗", "骚逼", "反差婊", "whore", "骚货", "反差"),
    "Influencer": ("网红",),
    "Cam": ("主播", "webcam", "cam", "裸聊"),
    "Beautiful": ("高颜值", "beautiful", "女神", "美女正妹"),
    "Legs": ("美腿", "long-legs", "大长腿", "黑丝美腿"),
    # --- look ---------------------------------------------------------------
    "Blonde": ("blonde",),
    "Brunette": ("brunette",),
    "Redhead": ("redhead", "ginger"),
    "Big Tits": ("big-tits", "big-boobs", "huge-tits", "busty", "巨乳", "美乳", "bigtits", "big-natural-tits"),
    "Small Tits": ("small-tits", "flat-chested"),
    "Natural Tits": ("natural-tits",),
    "Big Ass": ("美臀", "big-ass", "big-butt", "huge-ass", "big-booty", "booty", "bigass", "perfect-ass"),
    "Ass": ("ass", "butt"),
    "Big Cock": ("big-cock", "big-dick", "huge-cock", "bigdick"),
    "Tattoo": ("tattoo", "tattoos"),
    "Piercing": ("piercing",),
    # --- acts ---------------------------------------------------------------
    "Blowjob": ("blowjob", "blow-job", "口交", "fellatio", "sucking"),
    "Deepthroat": ("deepthroat", "deep-throat", "深喉"),
    "Handjob": ("handjob", "hand-job"),
    "Anal": ("anal", "肛交", "anal-sex"),
    "Creampie": ("creampie", "中出", "内射", "cream-pie"),
    "Cumshot": ("cumshot", "cum-in-mouth", "cum", "cumshots"),
    "Facial": ("facial", "facial-cumshot"),
    "JOI": ("joi", "jerk-off-instruction"),
    "Masturbation": ("masturbation", "自慰", "wanking", "female-masturbation"),
    "Squirting": ("squirting", "squirt", "高潮", "潮喷"),
    "POV": ("pov", "point-of-view"),
    "Doggy Style": ("doggystyle", "doggy-style", "后入"),
    "Cowgirl": ("cowgirl", "女上位", "上位骑乘"),
    "Reverse Cowgirl": ("reverse-cowgirl",),
    "Riding": ("riding", "骑乘"),
    "Missionary": ("missionary",),
    "Cunnilingus": ("pussy-licking", "pussy-eating", "cunnilingus", "舔阴"),
    "Rough": ("rough", "rough-sex", "强奸", "爆操"),
    "Hardcore": ("hardcore",),
    "Fetish": ("fetish",),
    "BDSM": ("bdsm", "domination", "调教", "调教凌辱", "bondage"),
    "Toys": ("dildo", "道具", "sex-toys", "toys"),
    "Interracial": ("interracial",),
    "BBC": ("bbc",),
    "Lesbian": ("lesbian", "女同"),
    "Threesome": ("threesome", "3p", "3some", "3-some"),
    "Gangbang": ("gangbang", "gang-bang"),
    "Orgy": ("orgy",),
    "Swingers": ("swingers", "swinger"),
    "Cuckold": ("cuckold",),
    "Cheating": ("cheating", "affair", "偷情"),
    "Taboo": ("taboo", "乱伦"),
    "Story": ("剧情",),
    "AI": ("ai短剧", "ai成人短剧", "ai", "ai-generated"),
    "Bareback": ("无套", "bareback"),
    # --- setting and costume ------------------------------------------------
    "Stockings": ("stockings", "丝袜", "黑丝", "pantyhose"),
    "High Heels": ("high-heels", "heels"),
    "Lingerie": ("lingerie",),
    "Panties": ("panties",),
    "Uniform": ("uniform", "制服"),
    "Schoolgirl": ("schoolgirl", "学生", "school"),
    "Outdoor": ("outdoor", "public", "户外", "野战", "露出"),
    "Massage": ("massage",),
    "Casting": ("casting", "interview"),
    "Office": ("office", "secretary"),
    "Nurse": ("nurse",),
    "Student": ("student",),
    "Girlfriend": ("girlfriend", "gf"),
    "Couple": ("couple", "情侣"),
    "Orgasm": ("orgasm", "real-orgasm", "orgasms"),
    "Fingering": ("fingering", "指插"),
    "Licking": ("licking", "ass-licking"),
    "Kissing": ("kissing",),
    "Rimjob": ("rimjob", "rimming"),
    "Spanking": ("spanking",),
    "Gagging": ("gagging",),
    "Moaning": ("moaning",),
    "Hairy": ("hairy",),
    "Shaved": ("shaved", "shaved-pussy", "白虎"),
    "Glasses": ("glasses", "眼镜"),
    "First Time": ("first-time",),
    "Nude": ("nude", "naked"),
    "Reality": ("reality", "reality-porn"),
    "Hookup": ("hookup", "one-night-stand", "约炮"),
    "Group Sex": ("group-sex", "群p", "群交"),
    "Leaked": ("leaked", "泄密", "黑料泄密", "漏出"),
    "Dance": ("dance", "striptease", "骚舞"),
    "Hijab": ("hijab",),
    "Muslim": ("muslim",),
    "3D": ("3d", "3d-animation", "hentai"),
    "Pussy Fucking": ("pussy-fucking", "pussyfucking"),
    "American": ("american", "usa"),
    "Turkish": ("turkish", "turk"),
    "Polish": ("polish", "poland"),
    "French": ("french",),
    "German": ("german",),
    "Russian": ("russian",),
    "Teacher": ("teacher",),
    "Feet": ("feet", "footjob", "足交"),
    "Latex": ("latex",),
    "Piss": ("piss", "golden-shower"),
    "Fisting": ("fisting",),
    "Pregnant": ("pregnant",),
    "Solo": ("solo", "only-women", "only-girls"),
    "Hidden Cam": ("偷拍", "hidden-cam", "spy", "voyeur"),
    "Vintage": ("vintage", "retro"),
    # --- quality ------------------------------------------------------------
    "4K": ("4k", "2160p", "uhd"),
    "HD": ("1080p", "720p", "hd", "full-hd", "fhd"),
}


def _fingerprint() -> str:
    """A short hash of the table, so an edit is detected without a version bump."""
    blob = json.dumps(sorted((key, sorted(raws)) for key, raws in GROUPS.items()))
    return "v3-" + hashlib.sha1(blob.encode()).hexdigest()[:10]


TAGS_VERSION = _fingerprint()

# Tags that say nothing about the video.
DROP = {
    "all tags",
    "amxf",
    "hd videos",
    "hd video",
    "los angeles",
    "sexy",
    "hot",
    "babe",
    "beauty",
    "cute",
    "real",
    "amaf",
    "抖音风",
    "害羞",
    "清纯",
    "粉嫩",
    "原创",
    "极品",
    "优选",
    "颜值",
    "蜜桃酱",
    "嫩模",
    "直播",
    "big",
    "las vegas",
    "fuck",
    "fucking",
    "video",
    "videos",
    "porn",
    "sex",
    "update",
    "hq",
    "full",
    "free",
    "new",
    "latest",
    "best",
    "watch",
    "pussy",
    "hardcore-porn",
}

# Origin tags come first on a card, then the acts a viewer filters by, then the
# rest in the order the source gave them.
ORDER: tuple[str, ...] = (
    "Japanese",
    "Chinese",
    "Korean",
    "Asian",
    "Vanilla",
    "Cosplay",
    "JAV",
    "Uncensored",
    "Censored",
    "Amateur",
    "Lesbian",
    "Threesome",
    "Anal",
    "Blowjob",
    "Deepthroat",
    "Creampie",
    "Cumshot",
    "Facial",
    "POV",
    "MILF",
    "Wife",
    "18-25",
    "Teen",
    "Big Tits",
    "Big Ass",
    "Big Cock",
    "Latina",
    "Ebony",
    "Rough",
    "BDSM",
    "Squirting",
    "Masturbation",
    "Solo",
    "Stockings",
    "Lingerie",
    "Uniform",
    "Schoolgirl",
    "Outdoor",
    "Massage",
    "Casting",
    "4K",
)

_ORDER_INDEX = {tag: index for index, tag in enumerate(ORDER)}

_RAW_TO_CANON: dict[str, str] = {}
for _canon, _raws in GROUPS.items():
    for _raw in _raws:
        _RAW_TO_CANON.setdefault(_raw, _canon)

_CJK = re.compile(r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff]")
_HANZI = re.compile(r"[\u3400-\u9fff]+")
_KANA = re.compile(r"[\u3040-\u30ff]")
_JAV_CODE = re.compile(r"\b[A-Z]{2,6}-\d{2,5}\b")
_UNCENSORED = re.compile(r"\buncensored\b", re.I)
_CENSORED = re.compile(r"\bcensored\b|有码", re.I)
_4K = re.compile(r"\b(4k|2160p|uhd)\b", re.I)
_1080 = re.compile(r"\b(1080p|720p)\b", re.I)

# Words in a title that name an act or a setting the source tags missed.
_TITLE_WORDS: tuple[tuple[str, str], ...] = (
    ("lesbian", "Lesbian"),
    ("threesome", "Threesome"),
    ("gangbang", "Gangbang"),
    ("creampie", "Creampie"),
    ("deepthroat", "Deepthroat"),
    ("blowjob", "Blowjob"),
    ("anal", "Anal"),
    ("milf", "MILF"),
    ("squirt", "Squirting"),
    ("bdsm", "BDSM"),
    ("bondage", "BDSM"),
    ("facial", "Facial"),
    ("cosplay", "Cosplay"),
    ("massage", "Massage"),
    ("cheating", "Cheating"),
    ("office", "Office"),
    ("nurse", "Nurse"),
    ("teacher", "Teacher"),
    ("stepsister", "Taboo"),
    ("stepmom", "Taboo"),
    ("stepbrother", "Taboo"),
    ("stepfather", "Taboo"),
    ("wife", "Wife"),
    ("pregnant", "Pregnant"),
    ("tattoo", "Tattoo"),
    ("redhead", "Redhead"),
    ("blonde", "Blonde"),
    ("brunette", "Brunette"),
    ("petite", "Petite"),
    ("bbw", "Curvy"),
    ("latex", "Latex"),
    ("feet", "Feet"),
    ("piss", "Piss"),
    ("orgy", "Orgy"),
    ("fisting", "Fisting"),
    ("vintage", "Vintage"),
    ("interracial", "Interracial"),
    ("ebony", "Ebony"),
    ("asian", "Asian"),
    ("latina", "Latina"),
    ("偷拍", "Hidden Cam"),
    ("中出", "Creampie"),
    ("内射", "Creampie"),
    ("口交", "Blowjob"),
    ("肛交", "Anal"),
    ("乱伦", "Taboo"),
    ("母狗", "Slut"),
    ("巨乳", "Big Tits"),
    ("后入", "Doggy Style"),
    ("自慰", "Masturbation"),
    ("骑乘", "Riding"),
    ("熟女", "MILF"),
    ("人妻", "Wife"),
    ("制服", "Uniform"),
    ("学生", "Schoolgirl"),
    ("户外", "Outdoor"),
    ("调教", "BDSM"),
    ("女同", "Lesbian"),
    ("深喉", "Deepthroat"),
    ("无套", "Bareback"),
    ("丝袜", "Stockings"),
    ("美腿", "Legs"),
    ("高颜值", "Beautiful"),
    ("剧情", "Story"),
)


def _clean(raw: str) -> str:
    return re.sub(r"\s+", " ", str(raw or "").strip().lower())


def _squash(tag: str) -> str:
    """Compare spellings that differ only in punctuation or spacing."""
    return re.sub(r"[^a-z0-9\u3400-\u9fff]+", "", tag)


_SQUASHED: dict[str, str] = {}
for _canon, _raws in GROUPS.items():
    for _raw in _raws:
        _SQUASHED.setdefault(_squash(_raw), _canon)


def _lookup(key: str) -> str | None:
    """The canonical tag for one raw spelling, by name or by squashed name."""
    tag = _RAW_TO_CANON.get(key) or _SQUASHED.get(_squash(key))
    if tag:
        return tag
    if key.startswith("cosplay"):
        # "cosplay genshin impact", "cosplay nude": the character is detail.
        return "Cosplay"
    if key.endswith(" 3d") or key.endswith("-3d"):
        return "3D"
    return None


def canonical(raw_tags: Iterable[str] | str, title: str = "", source: str = "") -> list[str]:
    """The display tags for one video, most useful first."""
    raws = raw_tags.split(",") if isinstance(raw_tags, str) else list(raw_tags or [])
    found: dict[str, None] = {}
    origin: set[str] = set()

    for raw in raws:
        key = _clean(raw)
        if not key or key in DROP:
            continue
        tag = _lookup(key)
        if tag is None:
            # Unknown tags survive only when they look like a word a viewer
            # would type: short, ASCII or Chinese, no URLs and no counts. A
            # long hanzi string is a sentence a source site used as a tag.
            if len(key) > 28 or "/" in key or "http" in key or key.isdigit():
                continue
            if len(key) > 4 and _HANZI.fullmatch(key):
                continue
            tag = key.replace("-", " ").title()
            if key in {"jav", "japanese"}:
                tag = "Japanese"
        found[tag] = None
        if tag in {"Japanese", "Chinese", "Korean", "Vanilla", "Cosplay"}:
            origin.add(tag)

    text = str(title or "")
    # A Japanese title is usually written in kana; a Chinese one in hanzi only.
    if "Japanese" not in origin and (_KANA.search(text) or _JAV_CODE.search(text)):
        found["Japanese"] = None
        origin.add("Japanese")
    elif not origin and _CJK.search(text):
        found["Chinese"] = None
        origin.add("Chinese")
    # "JAV" is added for a catalogue code in the title ("SSIS-123"), not for the
    # source tag: a card reading "Japanese · JAV" says the same thing twice.
    if "Japanese" in origin and _JAV_CODE.search(text):
        found["JAV"] = None
    if "Japanese" not in origin and "Chinese" not in origin and _CJK.search(str(source or "")):
        found.setdefault("Chinese", None)

    lowered = text.lower()
    if _UNCENSORED.search(text):
        found["Uncensored"] = None
    if _CENSORED.search(text):
        found["Censored"] = None
    if _4K.search(text):
        found["4K"] = None
    elif _1080.search(text):
        found["HD"] = None
    for word, tag in _TITLE_WORDS:
        if word in lowered:
            found.setdefault(tag, None)

    return sorted(found, key=lambda tag: (_ORDER_INDEX.get(tag, len(ORDER)), tag))


def store(raw_tags: Iterable[str] | str, title: str = "", source: str = "") -> str:
    """The column value: a JSON array, so SQL can count and match tags."""
    return json.dumps(canonical(raw_tags, title, source), ensure_ascii=False)


def load(value: str | None) -> list[str]:
    """Read a stored column back, tolerating old rows and bad JSON."""
    text = str(value or "").strip()
    if not text:
        return []
    try:
        parsed = json.loads(text)
    except ValueError:
        # A column written by an older build: recompute rather than trust it.
        return []
    return [str(tag) for tag in parsed] if isinstance(parsed, list) else []


def raw_for(tag: str) -> list[str]:
    """Every raw spelling that folds into one canonical tag (for LIKE search)."""
    key = _clean(tag)
    for canon, raws in GROUPS.items():
        if canon.lower() == key:
            return list(raws)
    return [key]


def counts(rows: Iterable[dict[str, Any]], limit: int = 24) -> list[dict[str, Any]]:
    """Canonical tag counts over stored rows, for the site's chip row."""
    tally: dict[str, int] = {}
    for row in rows:
        for tag in load(row.get("tags_canon")):
            tally[tag] = tally.get(tag, 0) + 1
    ordered = sorted(tally.items(), key=lambda kv: (-kv[1], kv[0]))
    return [{"tag": tag, "count": n} for tag, n in ordered[:limit]]
