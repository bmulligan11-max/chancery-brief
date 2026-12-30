"""Chancery Brief - daily build script (Gemini, two-step grounded fetch).

  python build.py            build today's brief (BJT) and publish it to docs/
                             (skips if today's page already exists, so re-runs cost nothing)
  python build.py --force    rebuild even if today's page exists
  python build.py --draft    write to draft/ only so you can review it first
  python build.py --publish  publish the saved draft (no API cost)
"""
import datetime
import email.utils
import html
import json
import os
import pathlib
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

ROOT = pathlib.Path(__file__).parent
try:
    BJT = ZoneInfo("Asia/Shanghai")
except ZoneInfoNotFoundError:
    BJT = datetime.timezone(datetime.timedelta(hours=8), name="CST")

MODEL = os.environ.get("GEMINI_MODEL") or "gemini-3.5-flash-lite"
_DEFAULT_FALLBACK = "gemini-3.8-flash" if MODEL == "gemini-3.5-flash-lite" else "gemini-3.5-flash-lite"
FALLBACK_MODELS = [
    m.strip()
    for m in os.environ.get("GEMINI_FALLBACK_MODELS", _DEFAULT_FALLBACK).split(",")
    if m.strip() and m.strip() != MODEL
]
POST_NAME = os.environ.get("BRIEF_POST") or "Beijing"
SITE_URL = (os.environ.get("SITE_URL") or "https://chancerybrief.org").rstrip("/")
# Soft cap passed in the prompt per research section: Gemini's google_search
# tool has no hard max_uses parameter. 7 sections x ~6 = ~42 searches/day,
# ~900/month on weekdays, inside the 5,000/month free tier.
MAX_SEARCHES = int(os.environ.get("SEARCHES_PER_SECTION") or os.environ.get("MAX_SEARCHES") or "6")
# Thinking tokens count toward output tokens, so leave extra headroom above the JSON size.
MAX_OUTPUT_TOKENS = 16384

# Paid Tier USD per million tokens (input, output incl. thinking), verified December 2026.
PRICES = {
    "gemini-3.5-flash-lite": (0.30, 2.50),
    "gemini-3.8-flash": (0.75, 3.75),
    "gemini-3.6-flash": (0.75, 3.75),
    "gemini-4-hydrogen": (1.50, 7.50),
    "gemini-3.1-pro-preview": (2.00, 12.00),
}
SEARCH_FREE_PER_MONTH = 5000
SEARCH_FEE_AFTER_FREE = 0.014

SOURCES = [
    "MFA", "PRC Embassy", "China Daily", "Xinhua", "Global Times", "People's Daily", "CGTN",
    "Qiushi", "NetEase", "TAO", "NPC", "12371", "CCDI", "PLA Daily", "MoD", "S&T Daily",
    "MOFCOM", "MOF", "MIIT", "CAC", "NBS", "BIS", "USTR", "Treasury", "DOJ", "State Dept",
    "White House", "DoD", "Taiwan MND", "Bloomberg", "NYT", "SCMP", "BBC", "Politico",
    "RealClearPolitics", "Sinocism", "Pekingnology", "China in Space", "TechNode", "Reuters",
]

# Standing leadership roster for the tracker (name, Chinese, role, group).
LEADERSHIP_ROSTER = [
    ("Xi Jinping", "习近平", "General Secretary / President / CMC Chairman", "psc"),
    ("Li Qiang", "李强", "Premier, State Council", "psc"),
    ("Zhao Leji", "赵乐际", "Chairman, NPC Standing Committee", "psc"),
    ("Wang Huning", "王沪宁", "Chairman, CPPCC National Committee", "psc"),
    ("Cai Qi", "蔡奇", "First Secretary, Central Secretariat", "psc"),
    ("Ding Xuexiang", "丁薛祥", "Executive Vice Premier", "psc"),
    ("Li Xi", "李希", "Secretary, Central Commission for Discipline Inspection", "psc"),
    ("Wang Yi", "王毅", "Foreign Minister / Politburo member", "key"),
    ("He Lifeng", "何立峰", "Vice Premier (economic and financial affairs)", "key"),
    ("Ma Zhaoxu", "马朝旭", "Executive Vice Foreign Minister", "key"),
    ("Wang Wentao", "王文涛", "Minister of Commerce", "key"),
    ("Song Tao", "宋涛", "Director, Taiwan Affairs Office", "key"),
]

# Phase 1: section-specific research calls. Each gets its own searches,
# source list and Chinese-language queries; a failed section never kills
# the edition. (key, heading, cover, sources, chinese_queries, quota)
RESEARCH_SECTIONS = [
    ("leadership", "Leadership, people and documents",
     "PSC and senior leadership activity, meetings, inspections, speeches, personnel moves, "
     "MFA briefings, white papers and major policy documents (title, date, main points)",
     "Xinhua, People's Daily, Qiushi, MFA, NPC, CCDI, 12371, SCMP, Reuters",
     "习近平 活动, 李强 国务院, 王毅 外交部, 白皮书 发布, 人事任免", "4-6 leadership/document items"),
    ("domestic", "Domestic policy and economy",
     "State Council, NPC Standing Committee, Party meetings, regulation, Five-Year Plan, "
     "property, employment, social policy, NBS data releases, PBOC/NDRC/MOF/MIIT/CAC actions",
     "Xinhua, People's Daily, Qiushi, NPC, MOFCOM, MOF, MIIT, CAC, NBS, China Daily, SCMP, Reuters, Bloomberg",
     "国务院 常务会议, 国家统计局 数据, 人民银行, 发改委 政策, 房地产 政策", "3-4 dispatches"),
    ("foreign", "Foreign policy, EU-China and US-China",
     "EU-China trade/tariffs/visits/summits, US-China trade, export controls and sanctions "
     "(BIS, USTR, Treasury, MOFCOM), Global South, Russia, Middle East, Asia-Pacific diplomacy",
     "MFA, MOFCOM, PRC Embassy, BIS, USTR, Treasury, State Dept, White House, Politico, BBC, Reuters, Bloomberg, SCMP",
     "外交部 发言人, 商务部 出口管制, 中欧 经贸, 中美 经贸", "3-4 dispatches"),
    ("security", "Taiwan, PLA and regional security",
     "Taiwan Strait activity, PLA exercises and signalling, MoD briefings, regional security, "
     "APEC and multilateral diplomacy, political/security posture",
     "PLA Daily, MoD, TAO, Taiwan MND, Global Times, MFA, DoD, Reuters, SCMP",
     "解放军 演习, 国防部 发言人, 台湾 事务, 解放军报", "2-3 dispatches plus posture"),
    ("tech", "Technology, AI and industry",
     "AI policy and regulation, semiconductors, Chinese commercial space, industrial policy, "
     "overcapacity, energy transition, company and sector developments",
     "MIIT, CAC, S&T Daily, China in Space, TechNode, NetEase, Bloomberg, Reuters, SCMP",
     "人工智能 政策, 芯片 出口管制, 工业和信息化部, 商业航天", "2-3 dispatches"),
    ("state_media", "State-media tone and narratives",
     "Official/state-media tone, editorials and recurring narratives; note Chinese headlines "
     "with English translation and key Chinese terms",
     "People's Daily, Xinhua, Qiushi, Global Times, China Daily, CGTN",
     "人民日报 社论, 新华社 通稿, 求是 文章, 环球时报 社评", "temperature plus 3-4 named narratives"),
    ("monitors", "Monitors and calendar",
     "Monitor wires: CN government portals (org, headline, date), U.S. official statements "
     "(org, headline, date, RELEVANT or ROUTINE), Western media monitor (source, desk, headline, "
     "date); upcoming calendar dates (summits, data releases, deadlines). Only items directly "
     "relevant to China; skip domestic filler",
     "MFA, NPC, MIIT, MOFCOM, MOF, CCDI, BIS, USTR, Treasury, DOJ, State Dept, White House, DoD, "
     "Bloomberg, NYT, SCMP, BBC, Politico, Sinocism, Pekingnology, Reuters",
     "外交部 例行记者会, 商务部 新闻发布", "about 5 items per monitor plus calendar"),
]

CN_SOURCES = {
    "mfa", "prc embassy", "china daily", "xinhua", "global times", "people's daily", "cgtn",
    "qiushi", "netease", "tao", "npc", "12371", "ccdi", "pla daily", "mod", "s&t daily",
    "mofcom", "mof", "miit", "cac", "nbs", "china in space", "technode",
}
US_SOURCES = {
    "bis", "ustr", "treasury", "doj", "state dept", "white house", "dod", "bloomberg",
    "nyt", "politico", "realclearpolitics",
}

SOURCE_ALIASES = {
    "ministry of foreign affairs": "MFA", "mfa china": "MFA", "china mfa": "MFA",
    "foreign ministry": "MFA", "ministry of commerce": "MOFCOM",
    "ministry of finance": "MOF", "ministry of industry and information technology": "MIIT",
    "ministry of national defense": "MoD", "ministry of national defence": "MoD",
    "people's daily online": "People's Daily", "peoples daily": "People's Daily",
    "state department": "State Dept", "u.s. state department": "State Dept",
    "us state department": "State Dept", "department of state": "State Dept",
    "department of defense": "DoD", "department of defence": "DoD",
    "u.s. department of defense": "DoD", "pentagon": "DoD",
    "department of the treasury": "Treasury", "u.s. treasury": "Treasury",
    "us treasury": "Treasury", "office of the united states trade representative": "USTR",
    "office of the u.s. trade representative": "USTR",
    "bureau of industry and security": "BIS",
    "south china morning post": "SCMP", "new york times": "NYT",
    "the new york times": "NYT", "taiwan ministry of national defense": "Taiwan MND",
    "national bureau of statistics": "NBS", "cyberspace administration of china": "CAC",
}


def canon_source(name):
    """Merge duplicate source names (e.g. MFA / Ministry of Foreign Affairs)."""
    n = re.sub(r"\s+", " ", str(name or "")).strip()
    return SOURCE_ALIASES.get(n.lower(), n)


SYSTEM = (
    "You are the analyst behind Chancery Brief, a daily political and economic brief on China for "
    "diplomats and policy readers. Accuracy matters more than volume. Only report verified facts, "
    "and never invent a number, quote or URL. If you cannot verify something, leave it out. "
    "Paraphrase in your own words; do not copy article text."
)

RESEARCH_PROMPT = """Today is <<TODAY>> (Beijing time, UTC+8). Build research notes for ONE section
of the <<POST>> brief: <<SECTION>>.

Use live Google Search queries (aim for at most <<MAXS>> distinct searches). Prefer official
sources and wire services, and items published after <<CUTOFF>>; a white paper or major policy
document may be older if clearly marked as background with its publication date.
Cover: <<COVER>>.
Quota for this section: <<QUOTA>>. If you find fewer verified items, say so explicitly
("searched, nothing verified") rather than padding with stale or weak items.
Prioritise these sources where relevant: <<SOURCELIST>>.
Also run Chinese-language searches where useful, e.g. <<CHINESE>>; give the Chinese headline
plus an English translation for Chinese-language items.
<<PREVIOUS>>
Reply with thorough plain-text research notes for this section only (NOT JSON).
Paraphrase in your own words. For every item include publication date, exact outlet name,
2-4 concise factual sentences, why it matters, and note anything you could not verify."""

FORMAT_PROMPT = """Today is <<TODAY>> (Beijing time, UTC+8).
Using ONLY the grounded research notes and verified source URLs below, build the <<POST>>
Chancery Brief JSON object for today. Do not invent any fact, date, number, quote, or URL.
Deduplicate stories that appear in more than one section.
<<PREVIOUS>>
--- RESEARCH NOTES ---
<<NOTES_TEXT>>

--- VERIFIED SOURCE URLS (copy URLs verbatim ONLY from this list) ---
<<URL_LIST>>

Rules:
- Give 12 to 15 flash items (or fewer if fewer distinct verified stories appear in the notes),
  most important first, spread across topics. Set level "high" only for genuinely major items,
  "moderate" for notable, "routine" otherwise; give 1-3 short topic tags each.
- For each flash item: "body" is what happened (2-4 sentences); add "what_changed",
  "so_what" and "watch_next" (one sentence each) only where the notes support them,
  otherwise leave them empty strings. Never speculate beyond the notes.
- Give 4 to 6 "leadership" items. Put white papers and major policy documents there titled
  "White paper: ..." or "Policy document: ..." with tier "doc"; PSC/senior leadership
  activity with tier "psc" or "key".
- Populate "leadership_tracker" for any roster official with reported activity in the notes
  (name exactly as in this list: <<ROSTER>>), with activity, date and sources. Omit officials
  with no reporting; do not invent activity.
- Populate "state_media" (bullets, one-sentence temperature labelled as your read, 3-4 named
  narratives) and "posture" (temperature, positions) from the notes.
- Populate "cn_portals", "us_statements" (signal RELEVANT or ROUTINE) and "western_monitor"
  with about 5 verified items each where the notes allow; omit any row you cannot verify.
  Skip items not relevant to China.
- "markets": only quotes verified in the notes (name, value, delta % where shown); a separate
  data feed adds FX rates, so do not guess index levels.
- Include "iso_date" (YYYY-MM-DD) on each watchlist entry when known, or leave it empty if approximate.
- Every source URL must be copied verbatim from VERIFIED SOURCE URLS above (leave "" only if no
  matching URL appears for a monitor row).
- Where a source is on this list use its exact name: <<SOURCELIST>>.
- Plain text only inside JSON values."""

_SRC_ITEM = {
    "type": "object",
    "properties": {
        "name": {"type": "string"},
        "url": {"type": "string"},
    },
    "required": ["name", "url"],
}

_TITLE_DETAIL = {
    "type": "object",
    "properties": {
        "title": {"type": "string"},
        "detail": {"type": "string"},
    },
    "required": ["title", "detail"],
}

BRIEF_JSON_SCHEMA = {
    "type": "object",
    "properties": {
        "flash": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "level": {"type": "string", "enum": ["high", "moderate", "routine"]},
                    "title": {"type": "string"},
                    "body": {"type": "string"},
                    "what_changed": {"type": "string"},
                    "so_what": {"type": "string"},
                    "watch_next": {"type": "string"},
                    "tags": {"type": "array", "items": {"type": "string"}},
                    "sources": {"type": "array", "items": _SRC_ITEM},
                },
                "required": ["level", "title", "body", "tags", "sources"],
            },
        },
        "leadership": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "title": {"type": "string"},
                    "tier": {"type": "string", "enum": ["psc", "key", "doc"]},
                    "location": {"type": "string"},
                    "date": {"type": "string"},
                    "bullets": {"type": "array", "items": {"type": "string"}},
                    "sources": {"type": "array", "items": _SRC_ITEM},
                },
                "required": ["title", "tier", "bullets", "sources"],
            },
        },
        "leadership_tracker": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "activity": {"type": "string"},
                    "date": {"type": "string"},
                    "sources": {"type": "array", "items": _SRC_ITEM},
                },
                "required": ["name", "activity", "sources"],
            },
        },
        "state_media": {
            "type": "object",
            "properties": {
                "bullets": {"type": "array", "items": {"type": "string"}},
                "temperature": {"type": "string"},
                "narratives": {"type": "array", "items": _TITLE_DETAIL},
            },
            "required": ["bullets", "temperature", "narratives"],
        },
        "posture": {
            "type": "object",
            "properties": {
                "temperature": {"type": "string"},
                "positions": {"type": "array", "items": _TITLE_DETAIL},
            },
            "required": ["temperature", "positions"],
        },
        "cn_portals": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "org": {"type": "string"},
                    "title": {"type": "string"},
                    "date": {"type": "string"},
                    "url": {"type": "string"},
                },
                "required": ["org", "title", "date", "url"],
            },
        },
        "us_statements": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "org": {"type": "string"},
                    "title": {"type": "string"},
                    "date": {"type": "string"},
                    "signal": {"type": "string", "enum": ["RELEVANT", "ROUTINE"]},
                    "url": {"type": "string"},
                },
                "required": ["org", "title", "date", "signal", "url"],
            },
        },
        "western_monitor": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "source": {"type": "string"},
                    "desk": {"type": "string"},
                    "title": {"type": "string"},
                    "date": {"type": "string"},
                    "url": {"type": "string"},
                },
                "required": ["source", "desk", "title", "date", "url"],
            },
        },
        "markets": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "value": {"type": "string"},
                    "delta": {"type": "number"},
                },
                "required": ["name", "value"],
            },
        },
        "watchlist": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "iso_date": {"type": "string"},
                    "date": {"type": "string"},
                    "event": {"type": "string"},
                },
                "required": ["date", "event"],
            },
        },
        "notes": {"type": "string"},
    },
    "required": [
        "flash", "leadership", "state_media", "posture",
        "cn_portals", "us_statements", "western_monitor",
        "markets", "watchlist", "notes",
    ],
}

MONTHS = {
    "jan": 1, "january": 1, "feb": 2, "february": 2, "mar": 3, "march": 3,
    "apr": 4, "april": 4, "may": 5, "jun": 6, "june": 6, "jul": 7, "july": 7,
    "aug": 8, "august": 8, "sep": 9, "sept": 9, "september": 9, "oct": 10,
    "october": 10, "nov": 11, "november": 11, "dec": 12, "december": 12,
}


def now_bjt():
    return datetime.datetime.now(BJT)


def _fill_template(tmpl, mapping):
    pat = re.compile("|".join(re.escape(k) for k in mapping))
    return pat.sub(lambda m: mapping[m.group(0)], tmpl)


def previous_data():
    p = ROOT / "data" / "latest.json"
    if not p.exists():
        return {}
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return {}


def previous_block(old=None):
    old = old if old is not None else previous_data()
    if not old:
        return "\n"
    titles = "; ".join(i.get("title", "") for i in old.get("flash", []) if isinstance(i, dict))[:900]
    if not titles:
        return "\n"
    return (f"\nYesterday's brief covered: {titles}\nRepeat a story only if there is a material "
            "update, and say what changed.\n")


def parse_watch_date(item, ref_date):
    iso = str(item.get("iso_date", "") or "").strip()
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", iso):
        try:
            return datetime.date.fromisoformat(iso)
        except ValueError:
            pass
    txt = str(item.get("date", "") or "").strip()
    m = re.match(r"^(\d{4})-(\d{2})-(\d{2})$", txt)
    if m:
        try:
            return datetime.date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except ValueError:
            pass
    m = re.match(r"^([A-Za-z]+)\.?\s+(\d{1,2})(?:,?\s*(\d{4}))?$", txt)
    if m:
        mon_s, day, yr_s = m.group(1).lower(), int(m.group(2)), m.group(3)
    else:
        m2 = re.match(r"^(\d{1,2})\s+([A-Za-z]+)\.?(?:,?\s*(\d{4}))?$", txt)
        if not m2:
            return None
        day, mon_s, yr_s = int(m2.group(1)), m2.group(2).lower(), m2.group(3)
    mon = MONTHS.get(mon_s)
    if not mon:
        return None
    if yr_s:
        yr = int(yr_s)
    else:
        yr = ref_date.year
        if mon < ref_date.month - 6:
            yr += 1
        elif mon > ref_date.month + 6:
            yr -= 1
    try:
        return datetime.date(yr, mon, day)
    except ValueError:
        return None


def merge_watchlist(new_items, old_items, today_dt, old_date=None):
    """Carry forward unelapsed watchlist entries while dropping past dates."""
    if isinstance(today_dt, str):
        today_dt = datetime.date.fromisoformat(today_dt[:10])
    old_iso = str(old_date or "").strip()[:10]
    try:
        old_ref = datetime.date.fromisoformat(old_iso) if re.fullmatch(r"\d{4}-\d{2}-\d{2}", old_iso) else today_dt
    except ValueError:
        old_ref = today_dt
    recent_cutoff = today_dt - datetime.timedelta(days=5)

    stop = {"the", "a", "an", "of", "to", "in", "on", "for", "and", "or", "is",
            "are", "will", "be", "by", "at", "with", "from", "as", "it", "its",
            "this", "that", "due", "expected", "scheduled", "set", "date"}

    def tokens(s):
        return {w for w in re.findall(r"[a-z0-9]+", s.lower())
                if w not in stop and len(w) > 2}

    def similar(a, b):
        ta, tb = tokens(a), tokens(b)
        if not ta or not tb:
            return False
        return len(ta & tb) / max(1, min(len(ta), len(tb))) >= 0.55

    entries = []  # list of (parsed_date_or_None, entry_dict)

    def add_entry(item, ref_dt, is_old):
        if not isinstance(item, dict):
            return
        date_str = str(item.get("date", "") or "").strip()
        event_str = str(item.get("event", "") or "").strip()
        if not event_str:
            return
        parsed = parse_watch_date(item, ref_dt)
        if parsed is not None and parsed < today_dt:
            return  # drop past dates
        if is_old and parsed is None and ref_dt < recent_cutoff:
            return
        entry = {"date": date_str or (parsed.isoformat() if parsed else today_dt.isoformat()),
                 "event": event_str}
        if parsed is not None:
            entry["iso_date"] = parsed.isoformat()
        for i, (p_date, existing) in enumerate(entries):
            same_date = (p_date == parsed) or (p_date is None and parsed is None)
            if same_date and similar(existing["event"], event_str):
                if not is_old:
                    entries[i] = (parsed, entry)  # newest wording wins
                return
        entries.append((parsed, entry))

    for item in old_items or []:
        add_entry(item, old_ref, is_old=True)
    for item in new_items or []:
        add_entry(item, today_dt, is_old=False)

    ordered = sorted(entries, key=lambda x: (x[0] or datetime.date(9999, 12, 31), x[1]["date"]))
    return [entry for _, entry in ordered[:20]]


def norm(u):
    u = str(u).strip().split("#")[0]
    u = re.sub(r"^https?://", "", u, flags=re.I)
    u = re.sub(r"^www\.", "", u, flags=re.I)
    u = re.sub(r"([?&])utm_[^&]*", "", u)
    return u.rstrip("/?&").lower()


def host(u):
    return norm(u).split("/")[0]


def words(u):
    return set(re.findall(r"[a-z0-9]{4,}", u.lower()))


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def resolve_redirect(url, cache=None, timeout=8):
    """Turn Gemini grounding-api-redirect URLs into the underlying publisher URL."""
    url = str(url or "").strip()
    if cache is not None and url in cache:
        return cache[url]
    resolved = url
    if "grounding-api-redirect" in url:
        opener = urllib.request.build_opener(_NoRedirect())
        current = url
        for _ in range(3):
            if "grounding-api-redirect" not in current:
                break
            next_url = None
            for method in ("HEAD", "GET"):
                try:
                    req = urllib.request.Request(
                        current,
                        method=method,
                        headers={"User-Agent": "ChanceryBriefBot/1.0"},
                    )
                    with opener.open(req, timeout=timeout):
                        pass
                    break
                except urllib.error.HTTPError as err:
                    loc = err.headers.get("Location") if err.headers else None
                    if err.code in (301, 302, 303, 307, 308) and loc:
                        next_url = urllib.parse.urljoin(current, loc)
                        break
                    if method == "HEAD" and err.code in (403, 405):
                        continue
                    break
                except Exception:
                    break
            if not next_url:
                break
            current = next_url
        resolved = current
    if cache is not None:
        cache[url] = resolved
    return resolved


def _is_retryable_server_error(err, server_err_cls=None):
    if server_err_cls is not None and isinstance(err, server_err_cls):
        return True
    code = getattr(err, "code", None) or getattr(err, "status_code", None)
    return code in (500, 502, 503, 504)


def call_with_fallback(client, models, contents, config, label="API call",
                       retries_per_model=2, base_delay=20, server_err_cls=None):
    """Retry transient 5xx capacity errors, then switch to fallback models."""
    last_err = None
    for model_idx, m in enumerate(models):
        for attempt in range(1, retries_per_model + 1):
            try:
                r = client.models.generate_content(model=m, contents=contents, config=config)
                if model_idx > 0 or attempt > 1:
                    print(f"{label}: succeeded with {m} on attempt {attempt}.")
                return r, m
            except Exception as err:
                if not _is_retryable_server_error(err, server_err_cls):
                    raise
                last_err = err
                code = getattr(err, "code", None) or getattr(err, "status_code", "5xx")
                print(f"{label}: {m} attempt {attempt}/{retries_per_model} hit {code} ({err}).")
                if attempt < retries_per_model:
                    wait = base_delay * attempt
                    print(f"{label}: waiting {wait}s before retrying {m}...")
                    time.sleep(wait)
        if model_idx + 1 < len(models):
            print(f"{label}: switching fallback model to {models[model_idx + 1]}.")
    raise last_err


def _debug_grounding(r, label):
    """Return a concise diagnostic summary of grounding_metadata."""
    cands = getattr(r, "candidates", None) or []
    if not cands:
        return f"{label}: no candidates returned."
    c0 = cands[0]
    gm = c0.get("grounding_metadata") if isinstance(c0, dict) else getattr(c0, "grounding_metadata", None)
    if not gm:
        return f"{label}: has_gm=False (no grounding_metadata on candidates[0])."
    if isinstance(gm, dict):
        queries = gm.get("web_search_queries") or []
        chunks = gm.get("grounding_chunks") or []
        gm_keys = sorted(k for k, v in gm.items() if v is not None)
    else:
        queries = getattr(gm, "web_search_queries", None) or []
        chunks = getattr(gm, "grounding_chunks", None) or []
        try:
            gm_keys = sorted(gm.model_dump(exclude_none=True).keys())
        except Exception:
            gm_keys = [
                k for k in ("web_search_queries", "grounding_chunks", "grounding_supports", "search_entry_point")
                if getattr(gm, k, None)
            ]
    sample_q = repr(list(queries)[:3])
    sample_c = repr(chunks[0])[:180] if chunks else "None"
    return (f"{label}: has_gm=True, gm_keys={gm_keys}, queries={len(queries)} {sample_q}, "
            f"chunks={len(chunks)}, sample_chunk={sample_c}")


def fetch():
    import google.genai as genai_pkg
    from google import genai
    from google.genai import types

    try:
        from google.genai import errors as genai_errors
        server_err_cls = genai_errors.ServerError
    except Exception:
        server_err_cls = None

    client = genai.Client()
    sdk_ver = getattr(genai_pkg, "__version__", "unknown")
    models = [MODEL] + FALLBACK_MODELS
    current = now_bjt()
    today_dt = current.date()
    today_label = today_dt.strftime("%A %d %B %Y")
    cutoff_label = (today_dt - datetime.timedelta(days=4)).strftime("%d %B %Y")
    old = previous_data()
    prev_txt = previous_block(old)
    src_list_txt = ", ".join(SOURCES)

    print(f"Using google-genai {sdk_ver}, models={models}, max_searches_hint={MAX_SEARCHES}.")

    stats = {"in": 0, "out": 0, "thinking": 0, "searches": 0, "by_model": {}}
    redirect_cache = {}
    url_lookup = {}
    redirect_map = {}
    grounded_sources = []
    seen_grounded = set()
    suggestions_html = ""

    def record_usage(r, model_name):
        u = getattr(r, "usage_metadata", None)
        if not u:
            return
        in_t = getattr(u, "prompt_token_count", 0) or 0
        out_t = getattr(u, "candidates_token_count", 0) or 0
        th_t = getattr(u, "thoughts_token_count", 0) or 0
        stats["in"] += in_t
        stats["out"] += out_t
        stats["thinking"] += th_t
        b = stats["by_model"].setdefault(model_name, {"in": 0, "out": 0, "thinking": 0, "searches": 0})
        b["in"] += in_t
        b["out"] += out_t
        b["thinking"] += th_t

    def record_grounding(r, model_name):
        nonlocal suggestions_html
        cands = getattr(r, "candidates", None) or []
        if not cands:
            return 0, 0
        c0 = cands[0]
        gm = c0.get("grounding_metadata") if isinstance(c0, dict) else getattr(c0, "grounding_metadata", None)
        if not gm:
            return 0, 0
        queries = (gm.get("web_search_queries") if isinstance(gm, dict) else getattr(gm, "web_search_queries", None)) or []
        chunks = (gm.get("grounding_chunks") if isinstance(gm, dict) else getattr(gm, "grounding_chunks", None)) or []
        stats["searches"] += len(queries)
        b = stats["by_model"].setdefault(model_name, {"in": 0, "out": 0, "thinking": 0, "searches": 0})
        b["searches"] += len(queries)
        for ch in chunks:
            web = ch.get("web") if isinstance(ch, dict) else getattr(ch, "web", None)
            if isinstance(web, dict):
                raw_uri = web.get("uri")
                title = web.get("title", "")
            else:
                raw_uri = getattr(web, "uri", None) if web else None
                title = getattr(web, "title", "") if web else ""
            raw_uri = str(raw_uri or "").strip()
            if not raw_uri:
                continue
            final_uri = resolve_redirect(raw_uri, cache=redirect_cache)
            final_n = norm(final_uri)
            redirect_map[norm(raw_uri)] = final_uri
            url_lookup[final_n] = final_uri
            if final_n not in seen_grounded:
                seen_grounded.add(final_n)
                grounded_sources.append((str(title or "source").strip(), final_uri))
        sep = gm.get("search_entry_point") if isinstance(gm, dict) else getattr(gm, "search_entry_point", None)
        rendered = sep.get("rendered_content") if isinstance(sep, dict) else getattr(sep, "rendered_content", None)
        if rendered:
            suggestions_html = rendered
        return len(queries), len(chunks)

    def finish_of(r):
        cands = getattr(r, "candidates", None) or []
        if not cands:
            return None
        c0 = cands[0]
        return c0.get("finish_reason") if isinstance(c0, dict) else getattr(c0, "finish_reason", None)

    # ---- Step 1: Section-specific grounded research calls ----
    # One call per section, each with its own searches/sources/Chinese queries.
    # A failed or empty section is noted and skipped; it never kills the edition.
    search_config = types.GenerateContentConfig(
        system_instruction=SYSTEM,
        max_output_tokens=MAX_OUTPUT_TOKENS,
        tools=[types.Tool(google_search=types.GoogleSearch())],
    )
    notes_parts = []
    section_gaps = []
    for key, heading, cover, sources, chinese, quota in RESEARCH_SECTIONS:
        prompt = _fill_template(RESEARCH_PROMPT, {
            "<<TODAY>>": today_label, "<<POST>>": POST_NAME,
            "<<CUTOFF>>": cutoff_label, "<<MAXS>>": str(MAX_SEARCHES),
            "<<SECTION>>": heading, "<<COVER>>": cover, "<<QUOTA>>": quota,
            "<<SOURCELIST>>": sources, "<<CHINESE>>": chinese,
            "<<PREVIOUS>>": prev_txt,
        })
        try:
            r, m = call_with_fallback(
                client, models, prompt, search_config,
                label=f"Research[{key}]", server_err_cls=server_err_cls,
                retries_per_model=1, base_delay=10,
            )
        except Exception as err:
            print(f"Research[{key}]: FAILED ({err}); continuing without this section.")
            section_gaps.append(heading)
            continue
        record_usage(r, m)
        q_count, c_count = record_grounding(r, m)
        text = getattr(r, "text", None) or ""
        print(f"Research[{key}]: model={m}, {len(text)} chars, {q_count} queries, "
              f"{c_count} chunks, {len(url_lookup)} distinct pages so far.")
        if q_count == 0 or not text.strip():
            print(_debug_grounding(r, f"Research[{key}] grounding debug"))
            section_gaps.append(heading)
        if text.strip():
            notes_parts.append(f"===== SECTION: {heading} =====\n{text.strip()}")
    research_text = "\n\n".join(notes_parts)
    print(f"Step 1 (research): {len(notes_parts)}/{len(RESEARCH_SECTIONS)} sections, "
          f"{len(research_text)} chars, {len(url_lookup)} distinct pages.")
    if not url_lookup or not research_text:
        report_cost(stats)
        raise RuntimeError(
            "Google Search grounding returned 0 usable source pages; refusing to publish. "
            "Check the grounding debug lines above (and confirm GEMINI_MODEL supports Google Search)."
        )

    # ---- Step 2: Structured JSON formatting (NO google_search tool; zero extra search fees) ----
    url_lines = "\n".join(
        f"{i}. [{t}] {u}" for i, (t, u) in enumerate(grounded_sources[:160], 1)
    )
    format_prompt = _fill_template(FORMAT_PROMPT, {
        "<<TODAY>>": today_label,
        "<<POST>>": POST_NAME,
        "<<PREVIOUS>>": prev_txt,
        "<<NOTES_TEXT>>": research_text,
        "<<URL_LIST>>": url_lines,
        "<<SOURCELIST>>": src_list_txt,
        "<<ROSTER>>": ", ".join(n for n, _, _, _ in LEADERSHIP_ROSTER),
    })
    json_config = types.GenerateContentConfig(
        system_instruction=SYSTEM,
        max_output_tokens=MAX_OUTPUT_TOKENS,
        response_mime_type="application/json",
        response_json_schema=BRIEF_JSON_SCHEMA,
    )
    r2, m2 = call_with_fallback(
        client, models, format_prompt, json_config,
        label="Step 2 (JSON)", server_err_cls=server_err_cls,
    )
    record_usage(r2, m2)
    json_text = getattr(r2, "text", None) or ""
    print(f"Step 2 (JSON): model={m2}, finish_reason={finish_of(r2)}, {len(json_text)} characters of text.")

    data = None
    try:
        data = parse(json_text)
    except ValueError:
        pass

    if not data or not data.get("flash"):
        print("Step 2 reply lacked usable flash dispatches; retrying JSON once. Reply began:",
              repr(json_text[:300]))
        retry_contents = [
            types.Content(role="user", parts=[types.Part.from_text(text=format_prompt)]),
            types.Content(role="model", parts=[types.Part.from_text(text=json_text or "(empty reply)")]),
            types.Content(
                role="user",
                parts=[types.Part.from_text(
                    text="Reply now with ONLY the valid JSON object matching the schema, "
                         "using URLs copied verbatim from VERIFIED SOURCE URLS."
                )],
            ),
        ]
        r3, m3 = call_with_fallback(
            client, models, retry_contents, json_config,
            label="Step 2 retry (JSON)", server_err_cls=server_err_cls,
        )
        record_usage(r3, m3)
        m2 = m3
        json_text = getattr(r3, "text", None) or ""
        print(f"Step 2 retry (JSON): model={m3}, finish_reason={finish_of(r3)}, "
              f"{len(json_text)} characters of text.")
        data = parse(json_text)

    print(f"Retrieved {len(url_lookup)} distinct pages; model proposed "
          f"{len(data.get('flash', []))} dispatches.")
    report_cost(stats)
    data = sanitize(data, url_lookup, redirect_map, redirect_cache)
    data["watchlist"] = merge_watchlist(data.get("watchlist"), old.get("watchlist"), today_dt, old.get("date"))
    if section_gaps:
        data["notes"] = (str(data.get("notes", "")) +
                         " Sections with no verified reporting this window: " +
                         "; ".join(section_gaps) + ".").strip()
    data["leadership_tracker"] = merge_leadership_tracker(data.get("leadership_tracker"))
    data["markets"] = merge_markets(fetch_fx_markets(), data.get("markets"))
    data["source_health"] = compute_source_health(data, len(url_lookup))
    # Search-entry-point HTML (raw query links) is deliberately not published.
    data["post"] = POST_NAME
    data["date"] = today_dt.isoformat()
    data["generated"] = current.strftime("%Y-%m-%d %H:%M BJT")
    used_models = sorted(stats["by_model"].keys()) or [MODEL]
    data["meta"] = {
        "model": ", ".join(used_models),
        "retrieved_pages": len(url_lookup),
        "searches": stats["searches"],
        "tokens_in": stats["in"],
        "tokens_out": stats["out"],
        "tokens_thinking": stats["thinking"],
    }
    return data


def merge_leadership_tracker(reported):
    """Standing roster + reported activity; silence is shown, not hidden."""
    by_name = {}
    for it in reported or []:
        if isinstance(it, dict) and it.get("name") and it.get("activity"):
            by_name[str(it["name"]).strip().lower()] = it
    out = []
    for name, chinese, role, group in LEADERSHIP_ROSTER:
        hit = by_name.get(name.lower())
        out.append({
            "name": name, "chinese": chinese, "role": role, "group": group,
            "activity": (hit or {}).get("activity") or "No reporting in current collection window.",
            "date": (hit or {}).get("date", ""),
            "sources": (hit or {}).get("sources", []),
        })
    return out


def fetch_fx_markets():
    """Deterministic FX from Frankfurter (ECB reference rates, no key needed).

    Returns [] on any failure; never invents figures. Index/commodity quotes
    remain model-verified-only (Stooq etc. are bot-blocked from Actions).
    """
    try:
        end = now_bjt().date()
        start = end - datetime.timedelta(days=10)
        url = (f"https://api.frankfurter.dev/v1/{start.isoformat()}..{end.isoformat()}"
               "?base=USD&symbols=CNY,EUR,GBP")
        req = urllib.request.Request(url, headers={"User-Agent": "ChanceryBrief/1.0"})
        with urllib.request.urlopen(req, timeout=10) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        rates = payload.get("rates") or {}
        days = sorted(rates)
        if len(days) < 1:
            return []
        last, prev = days[-1], (days[-2] if len(days) > 1 else None)
        def cross(day, sym):
            r = rates[day]
            return r["CNY"] if sym == "USD" else r["CNY"] / r[sym]
        out = []
        for sym, label in (("USD", "USD/CNY"), ("EUR", "EUR/CNY"), ("GBP", "GBP/CNY")):
            val = cross(last, sym)
            row = {"name": label, "value": f"{val:.4f}", "as_of": last,
                   "source": "ECB reference via Frankfurter"}
            if prev:
                row["delta"] = round((val / cross(prev, sym) - 1) * 100, 2)
            out.append(row)
        return out
    except Exception as err:
        print(f"FX feed unavailable ({err}); markets fall back to verified quotes only.")
        return []


def merge_markets(feed_rows, model_rows):
    seen = {str(r.get("name", "")).lower() for r in feed_rows}
    out = list(feed_rows)
    for r in model_rows or []:
        if isinstance(r, dict) and r.get("name") and str(r["name"]).lower() not in seen:
            out.append(r)
    return out


def compute_source_health(data, retrieved_count):
    counts = {}
    for sec in ("flash", "leadership"):
        for it in data.get(sec, []) or []:
            if not isinstance(it, dict):
                continue
            for s in it.get("sources", []) or []:
                if not isinstance(s, dict):
                    continue
                name = canon_source(s.get("name"))
                if name:
                    counts[name] = counts.get(name, 0) + 1
    for row in data.get("cn_portals", []) or []:
        if not isinstance(row, dict):
            continue
        name = canon_source(row.get("org"))
        if name:
            counts[name] = counts.get(name, 0) + 1
    for row in data.get("us_statements", []) or []:
        if not isinstance(row, dict):
            continue
        name = canon_source(row.get("org"))
        if name:
            counts[name] = counts.get(name, 0) + 1
    for row in data.get("western_monitor", []) or []:
        if not isinstance(row, dict):
            continue
        name = canon_source(row.get("source"))
        if name:
            counts[name] = counts.get(name, 0) + 1

    cn_total = sum(v for k, v in counts.items() if k.lower() in CN_SOURCES)
    us_total = sum(v for k, v in counts.items() if k.lower() in US_SOURCES)
    ranked = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
    return {
        "retrieved_pages": retrieved_count,
        "cn_mentions": cn_total,
        "us_mentions": us_total,
        "counts": [{"name": k, "count": v} for k, v in ranked],
    }


def model_prices(model):
    if model in ("gemini-3.8-flash", "gemini-3.6-flash") and now_bjt().date() >= datetime.date(2027, 1, 1):
        return (1.50, 7.50)
    return PRICES.get(model, (None, None))


def report_cost(s):
    by_model = s.get("by_model") or {MODEL: {"in": s["in"], "out": s["out"], "thinking": s["thinking"]}}
    total_tok_cost = 0.0
    all_priced = True
    parts = []
    for m_name, b in by_model.items():
        pin, pout = model_prices(m_name)
        billed_out = b["out"] + b["thinking"]
        if pin is None:
            all_priced = False
        else:
            total_tok_cost += b["in"] / 1e6 * pin + billed_out / 1e6 * pout
        parts.append(f"{m_name}: {b['in']} in / {b['out']} out / {b['thinking']} thinking")
    msg = (f"Usage ({'; '.join(parts)}), {s['searches']} surfaced search queries "
           f"(billed count can be higher; check Cloud Billing).")
    if all_priced and by_model:
        over_cost = s["searches"] * SEARCH_FEE_AFTER_FREE
        msg += (f" Token cost ~${total_tok_cost:.4f}. Search cost $0 while inside the "
                f"{SEARCH_FREE_PER_MONTH:,}/mo shared free tier (otherwise ~${over_cost:.3f} at $14/1,000).")
    print(msg)


def parse(text):
    """Find the JSON object in the reply (ignoring any chatter or fences around it)."""
    dec = json.JSONDecoder()
    best = None
    for m in re.finditer(r"\{", text):
        try:
            obj, _ = dec.raw_decode(text[m.start():])
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict) and obj.get("flash"):
            return obj
        if isinstance(obj, dict) and best is None:
            best = obj
    if best is not None:
        return best
    raise ValueError("no usable JSON found")


def sanitize(data, url_lookup, redirect_map, redirect_cache):
    """Resolve Gemini redirects, drop links not actually retrieved, and drop unsourced items."""
    removed = 0
    urls = set(url_lookup.keys())

    def clean_url(raw, title=""):
        nonlocal removed
        raw = str(raw or "").strip()
        if not raw:
            return ""
        raw_n = norm(raw)
        if raw_n in redirect_map:
            raw = redirect_map[raw_n]
        elif "grounding-api-redirect" in raw:
            raw = resolve_redirect(raw, cache=redirect_cache)
        u = norm(raw)
        if u in urls:
            return url_lookup[u]
        same = [x for x in urls if host(x) == host(u)]
        if same:
            ref = words(u) | words(title)
            best = max(same, key=lambda x: len(words(x) & ref))
            return url_lookup[best]
        removed += 1
        return ""

    def clean(srcs, title=""):
        out = []
        for s in srcs or []:
            if not isinstance(s, dict):
                continue
            cleaned = clean_url(s.get("url", ""), title)
            if cleaned:
                s["url"] = cleaned
                s["name"] = canon_source(s.get("name"))
                out.append(s)
        return out

    for sec in ("flash", "leadership"):
        kept = []
        for it in data.get(sec, []) or []:
            if not isinstance(it, dict):
                continue
            it["sources"] = clean(it.get("sources"), it.get("title", ""))
            if it["sources"]:
                kept.append(it)
        data[sec] = kept

    tracker = []
    roster_names = {n.lower() for n, _, _, _ in LEADERSHIP_ROSTER}
    for it in data.get("leadership_tracker", []) or []:
        if not isinstance(it, dict) or str(it.get("name", "")).strip().lower() not in roster_names:
            continue
        it["sources"] = clean(it.get("sources"), it.get("activity", ""))
        if it["sources"] and it.get("activity"):
            tracker.append(it)
    data["leadership_tracker"] = tracker

    for sec in ("cn_portals", "us_statements", "western_monitor"):
        cleaned_rows = []
        for row in data.get(sec, []) or []:
            if not isinstance(row, dict):
                continue
            title = str(row.get("title", "")).strip()
            if not title:
                continue
            row["url"] = clean_url(row.get("url", ""), title)
            for key in ("org", "source"):
                if row.get(key):
                    row[key] = canon_source(row[key])
            cleaned_rows.append(row)
        data[sec] = cleaned_rows[:25]

    if len(data.get("flash", [])) < 3:
        raise RuntimeError(f"Too few verified items; refusing to publish. "
                           f"({len(urls)} pages retrieved, {removed} links removed)")
    if removed:
        data["notes"] = (str(data.get("notes", "")) + f" {removed} cited link(s) were removed "
                         "because they did not match the pages retrieved today.").strip()
    return data


# ---------- rendering ----------
def e(s):
    return html.escape(str(s or ""))


def _is_http_url(url):
    return str(url or "").startswith(("http://", "https://"))


def src_line(sources):
    out = []
    for s in sources or []:
        if not isinstance(s, dict):
            continue
        url = str(s.get("url", ""))
        name = e(s.get("name", "source"))
        out.append(
            f'<a href="{e(url)}" rel="noopener noreferrer" target="_blank">{name}</a>'
            if _is_http_url(url) else name
        )
    return '<div class="via">' + " · ".join(out) + "</div>" if out else ""


def render_flash_traffic(items):
    """Top-of-page severity strip: the 4 most important items at a glance."""
    rank = {"high": 0, "moderate": 1, "routine": 2}
    top = sorted(items, key=lambda it: rank.get(str(it.get("level", "")).lower(), 2))[:4]
    if not top:
        return ""
    cards = []
    for it in top:
        lvl = str(it.get("level", "routine")).lower()
        if lvl not in rank:
            lvl = "routine"
        tags = " · ".join(e(t) for t in it.get("tags", []))
        cards.append(
            f'<div class="flash-card {lvl}"><span class="sev {lvl}">{lvl.upper()}</span>'
            f'<strong>{e(it.get("title"))}</strong>'
            + (f'<span class="desk">{tags}</span>' if tags else "") + "</div>")
    return '<div class="flash-grid">' + "".join(cards) + "</div>"


def render_flash(items):
    pri = {"high": "Priority", "moderate": "Notable"}
    out = []
    for i, it in enumerate(items, 1):
        lvl = str(it.get("level", "")).lower()
        label = pri.get(lvl, "Background")
        tags = " · ".join(e(t) for t in it.get("tags", []))
        cls = ("item lead " if i == 1 else "item ") + (lvl if lvl in pri else "bg")
        kick = label + (" · " + tags if tags else "")
        detail = ""
        for field, label2 in (("what_changed", "What changed"), ("so_what", "So what"),
                              ("watch_next", "Watch next")):
            if str(it.get(field) or "").strip():
                detail += f'<p class="detail"><strong>{label2}:</strong> {e(it[field])}</p>'
        out.append(f'<article class="{cls}"><div class="no">{i:02d}</div><div><p class="kicker">{kick}</p>'
                   f'<h3>{e(it.get("title"))}</h3><p>{e(it.get("body"))}</p>{detail}{src_line(it.get("sources"))}</div></article>')
    return "".join(out)


def render_leadership_tracker(data):
    rows = data.get("leadership_tracker")
    if not rows:
        rows = merge_leadership_tracker([])
    out = []
    for r in rows:
        group = "Politburo Standing Committee" if r.get("group") == "psc" else "Key officials"
        srcs = src_line(r.get("sources"))
        date = f' <span class="desk">{e(r["date"])}</span>' if r.get("date") else ""
        out.append(
            f'<tr><td>{e(r.get("name"))} <span class="desk">{e(r.get("chinese"))}</span>'
            f'<div class="via">{e(r.get("role"))} · {group}</div></td>'
            f'<td>{e(r.get("activity"))}{date}{srcs}</td></tr>')
    return f'<div class="tw"><table class="feed tracker">{"".join(out)}</table></div>' 


def render_leadership(items):
    boxes = []
    for it in items:
        tier = str(it.get("tier", "")).lower()
        meta_bits = [b for b in (it.get("location"), it.get("date")) if b]
        meta_html = f'<div class="meta-line">{e(" · ".join(meta_bits))}</div>' if meta_bits else ""
        bullets = "".join(f"<li>{e(b)}</li>" for b in it.get("bullets", []))
        cls = "card doc" if tier == "doc" else "card"
        boxes.append(f'<div class="{cls}"><h3>{e(it.get("title"))}</h3>{meta_html}<ul>{bullets}</ul>{src_line(it.get("sources"))}</div>')
    return '<div class="pair">' + "".join(boxes) + "</div>"


def render_markets(markets):
    if not markets:
        return '<div class="note">No market quotes verified in this collection window.</div>'
    tiles = []
    for m in markets[:30]:
        name = e(m.get("name"))
        val = e(m.get("value"))
        delta = m.get("delta")
        try:
            if delta is None or delta == "":
                raise ValueError("missing delta")
            d_num = float(delta)
            d_cls = "up" if d_num > 0 else ("down" if d_num < 0 else "flat")
            arrow = "▲" if d_num > 0 else ("▼" if d_num < 0 else "•")
            d_html = f'<span class="delta {d_cls}">{arrow} {abs(d_num):.2f}%</span>'
        except (TypeError, ValueError):
            d_html = ""
        prov = ""
        if m.get("as_of") or m.get("source"):
            prov = f'<span class="via">{e(m.get("source", ""))} · {e(m.get("as_of", ""))}</span>'
        tiles.append(f'<div class="mkt"><span class="mkt-name">{name}</span><span class="mkt-val">{val}</span>{d_html}{prov}</div>')
    return '<div class="mkt-grid">' + "".join(tiles) + "</div>"


def _row_title(r):
    url = r.get("url")
    title = e(r.get("title"))
    return f'<a href="{e(url)}" rel="noopener noreferrer" target="_blank">{title}</a>' if _is_http_url(url) else title


def render_monitors(data):
    cn_rows = [
        f'<tr><td>{e(r.get("org"))}</td><td>{_row_title(r)}</td><td>{e(r.get("date"))}</td></tr>'
        for r in data.get("cn_portals", [])
    ]
    us_rows = []
    for r in data.get("us_statements", []):
        sig = e(r.get("signal") or "")
        badge = f' <span class="sig">{sig}</span>' if sig else ""
        us_rows.append(f'<tr><td>{e(r.get("org"))}</td><td>{_row_title(r)}{badge}</td><td>{e(r.get("date"))}</td></tr>')
    west_rows = []
    for r in data.get("western_monitor", []):
        desk = e(r.get("desk") or "")
        west_rows.append(f'<tr><td>{e(r.get("source"))}</td><td>{_row_title(r)} <span class="desk">{desk}</span></td><td>{e(r.get("date"))}</td></tr>')

    cn_html = f'<div class="tw"><table class="feed">{"".join(cn_rows)}</table></div>' if cn_rows else '<p class="empty">No CN portal items in this window.</p>'
    us_html = f'<div class="tw"><table class="feed">{"".join(us_rows)}</table></div>' if us_rows else '<p class="empty">No US official statements in this window.</p>'
    west_html = f'<div class="tw"><table class="feed">{"".join(west_rows)}</table></div>' if west_rows else '<p class="empty">No Western media monitor items in this window.</p>'

    posture = data.get("posture") or {}
    pos_items = "".join(
        f'<li><strong>{e(p.get("title"))}</strong> — {e(p.get("detail"))}</li>'
        for p in posture.get("positions", []) if isinstance(p, dict) and (p.get("title") or p.get("detail"))
    )
    posture_temp = f'<div class="pull">{e(posture["temperature"])}</div>' if posture.get("temperature") else ""
    posture_html = (
        f'{posture_temp}<ul>{pos_items}</ul>'
        if (posture_temp or pos_items)
        else '<p class="empty">No posture summary verified in this window.</p>'
    )
    return cn_html, us_html, west_html, posture_html


def render_source_health(data):
    sh = data.get("source_health") or compute_source_health(data, 0)
    counts = sh.get("counts") or []
    if not counts:
        return '<div class="note">No source counts recorded.</div>'
    items = "".join(
        f'<span class="chip g">{e(row["name"])} <b>{int(row["count"])}</b></span>'
        for row in counts
    )
    return f'<div class="chips">{items}</div>'


def render_sidebar(data):
    parts = []
    for sec in ("flash", "leadership"):
        for it in data.get(sec, []) or []:
            if not isinstance(it, dict):
                continue
            for s in it.get("sources", []) or []:
                if isinstance(s, dict) and s.get("name"):
                    parts.append(str(s["name"]))
    for row in data.get("cn_portals", []) or []:
        if isinstance(row, dict) and row.get("org"):
            parts.append(str(row["org"]))
    for row in data.get("us_statements", []) or []:
        if isinstance(row, dict) and row.get("org"):
            parts.append(str(row["org"]))
    for row in data.get("western_monitor", []) or []:
        if isinstance(row, dict) and row.get("source"):
            parts.append(str(row["source"]))
    cited = " ".join(parts).lower()
    rows, used = [], 0
    for name in SOURCES:
        pat = r"(?<![a-z0-9])" + re.escape(name.lower()) + r"(?![a-z0-9])"
        ok = bool(re.search(pat, cited))
        used += ok
        rows.append(f'<span class="chip{" g" if ok else ""}">{e(name)}</span>')
    return "".join(rows), used


def render(data):
    tpl = (ROOT / "template.html").read_text(encoding="utf-8")
    sidebar, used = render_sidebar(data)
    sh = data.get("source_health") or compute_source_health(data, 0)
    sm = data.get("state_media", {}) or {}
    sm_html = "".join(f"<li>{e(b)}</li>" for b in sm.get("bullets", []))
    sm_temp = f'<div class="pull">{e(sm["temperature"])}</div>' if sm.get("temperature") else ""
    narr_items = "".join(
        f'<li><strong>{e(n.get("title"))}</strong> — {e(n.get("detail"))}</li>'
        for n in sm.get("narratives", []) if isinstance(n, dict) and (n.get("title") or n.get("detail"))
    )
    sm_narr = f'<ul class="narratives">{narr_items}</ul>' if narr_items else ""

    cn_html, us_html, west_html, posture_html = render_monitors(data)
    watch = "".join(
        f"<tr><td>{e(w.get('date'))}</td><td>{e(w.get('event'))}</td></tr>"
        for w in data.get("watchlist", []) if isinstance(w, dict)
    )

    date_iso = data.get("date") or now_bjt().date().isoformat()
    date_fmt = datetime.date.fromisoformat(date_iso).strftime("%A %d %B %Y")
    meta = data.get("meta") or {}
    meta_line = (
        f'Model: {e(meta.get("model") or MODEL)} · '
        f'Pages retrieved: {int(meta.get("retrieved_pages") or sh.get("retrieved_pages") or 0)} · '
        f'Searches: {int(meta.get("searches") or 0)}'
    )

    values = {
        "POST": e(data.get("post") or POST_NAME),
        "DATE": date_fmt,
        "FLASH": render_flash(data.get("flash", [])),
        "FLASH_TRAFFIC": render_flash_traffic(data.get("flash", [])),
        "LEADERSHIP_TRACKER": render_leadership_tracker(data),
        "LEADERSHIP": render_leadership(data.get("leadership", [])),
        "STATE_BULLETS": sm_html,
        "STATE_TEMP": sm_temp,
        "STATE_NARRATIVES": sm_narr,
        "POSTURE": posture_html,
        "MARKETS": render_markets(data.get("markets", [])),
        "CN_PORTALS": cn_html,
        "US_STATEMENTS": us_html,
        "WESTERN_MONITOR": west_html,
        "SOURCE_HEALTH": render_source_health(data),
        "CN_COUNT": str(sh.get("cn_mentions", 0)),
        "US_COUNT": str(sh.get("us_mentions", 0)),
        "RETRIEVED": str(sh.get("retrieved_pages", 0)),
        "WATCHLIST": watch,
        "NOTES": e(data.get("notes")),
        "SIDEBAR": sidebar,
        "USED": str(used),
        "TOTAL": str(len(SOURCES)),
        "ITEMS": str(len(data.get("flash", []))),
        "GENERATED": e(data.get("generated")),
        "META_LINE": meta_line,
        "CANONICAL_URL": f"{SITE_URL}/archive/{date_iso}.html",
        "SHARE_URL": urllib.parse.quote(f"{SITE_URL}/archive/{date_iso}.html", safe=""),
        "OG_DESC": e((data.get("flash") or [{}])[0].get("title")
                     or "Political and economic developments in China, for missions and policy readers."),
    }
    for k, v in values.items():
        tpl = tpl.replace("{{" + k + "}}", v)
    return tpl


def newsletter_md(data):
    """Plain markdown version, ready to paste into an email newsletter tool."""
    date = datetime.date.fromisoformat(data["date"]).strftime("%A %d %B %Y")
    lines = [f"# Chancery Brief — {data.get('post', POST_NAME)}, {date}", ""]
    top = [i for i in data.get("flash", []) if str(i.get("level", "")).lower() in ("high", "moderate")][:4]
    if top:
        lines += ["## Flash traffic", ""] + [
            f"- **{str(i.get('level')).upper()}** — {i.get('title', '')}" for i in top] + [""]
    for i, it in enumerate(data.get("flash", []), 1):
        links = ", ".join(f"[{s.get('name', 'source')}]({s['url']})" for s in it.get("sources", []))
        lines += [f"**{i}. {it.get('title', '')}**", it.get("body", "")]
        for field, label in (("what_changed", "What changed"), ("so_what", "So what"),
                             ("watch_next", "Watch next")):
            if str(it.get(field) or "").strip():
                lines.append(f"*{label}:* {it[field]}")
        lines += [f"Sources: {links}", ""]
    sm = data.get("state_media") or {}
    if sm.get("temperature") or sm.get("narratives"):
        lines += ["## Official voice", ""]
        if sm.get("temperature"):
            lines += [f"Temperature: {sm['temperature']}", ""]
        lines += [f"- **{n.get('title')}** — {n.get('detail')}"
                  for n in sm.get("narratives", []) if isinstance(n, dict)] + [""]
    active = [r for r in (data.get("leadership_tracker") or []) if r.get("sources")]
    if active:
        lines += ["## Leadership activity", ""] + [
            f"- **{r['name']}** ({r.get('chinese', '')}): {r.get('activity', '')}" for r in active] + [""]
    if data.get("markets"):
        lines += ["## Markets", ""] + [
            f"- {m.get('name')}: {m.get('value')}"
            + (f" ({m['delta']:+.2f}%)" if isinstance(m.get("delta"), (int, float)) else "")
            + (f" — {m['source']}, {m['as_of']}" if m.get("as_of") else "")
            for m in data["markets"] if isinstance(m, dict)] + [""]
    if data.get("watchlist"):
        lines += ["## Calendar ahead", ""] + [f"- **{w.get('date')}**: {w.get('event')}" for w in data["watchlist"]] + [""]
    lines.append("_AI-generated and published without human review; verify critical items at the source._")
    return "\n".join(lines)


def _editions(current=None, include_current=False):
    """All dated editions from data/*.json, newest first."""
    by_date = {}
    data_dir = ROOT / "data"
    if data_dir.exists():
        for f in data_dir.glob("*.json"):
            if re.fullmatch(r"\d{4}-\d{2}-\d{2}", f.stem):
                try:
                    by_date[f.stem] = json.loads(f.read_text(encoding="utf-8"))
                except Exception:
                    pass
    if current and include_current and current.get("date"):
        by_date[current["date"]] = current
    return [(d, by_date[d]) for d in sorted(by_date, reverse=True)]


def _aux_page(title, heading, body_html, path="", description=""):
    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{e(title)}</title>
<meta name="description" content="{e(description or 'Chancery Brief: a weekday political and economic brief on China for missions and policy readers.')}">
<link rel="canonical" href="{SITE_URL}/{path}">
<meta property="og:type" content="article"><meta property="og:site_name" content="Chancery Brief">
<meta property="og:title" content="{e(title)}">
<meta property="og:description" content="{e(description or 'Weekday political and economic brief on China for missions and policy readers.')}">
<meta property="og:url" content="{SITE_URL}/{path}">
<meta name="twitter:card" content="summary">
<link rel="alternate" type="application/rss+xml" title="Chancery Brief" href="{SITE_URL}/feed.xml">
<link rel="icon" type="image/svg+xml" href="{SITE_URL}/favicon.svg">
<style>:root{{--bg:#f6f1e7;--panel:#fffdf8;--ink:#1d2433;--mute:#6a6f7c;--line:#ddd5c4;--acc:#0b5d5e;--acc2:#a4571b}}
@media (prefers-color-scheme:dark){{:root{{--bg:#12171f;--panel:#1a212c;--ink:#e9e6df;--mute:#97a0ad;--line:#2d3644;--acc:#5fc2bd;--acc2:#e0a15c}}}}
body{{margin:0;background:var(--bg);color:var(--ink);font:17px/1.6 Georgia,serif}}
a{{color:var(--acc)}} .top{{border-bottom:3px double var(--line);text-align:center;padding:28px 16px 18px}}
.top .eyebrow{{font:600 12px system-ui,sans-serif;letter-spacing:.18em;text-transform:uppercase;color:var(--acc2)}}
.top h1{{font-size:42px;margin:10px 0 4px}} .tag{{color:var(--mute);font-style:italic;margin:0}}
.nav{{display:flex;justify-content:center;gap:20px;flex-wrap:wrap;font:600 13px system-ui,sans-serif;padding:10px 16px;border-bottom:1px solid var(--line)}}
.nav a{{text-decoration:none}} main{{max-width:820px;margin:0 auto;padding:18px 18px 40px}}
h2{{font:700 13px system-ui,sans-serif;letter-spacing:.14em;text-transform:uppercase;color:var(--acc);margin:34px 0 12px;border-bottom:1px solid var(--line);padding-bottom:8px}}
table{{width:100%;border-collapse:collapse;font:15px/1.45 system-ui,sans-serif}}
td{{padding:8px;border-bottom:1px solid var(--line);vertical-align:top}}
td.dt{{white-space:nowrap;color:var(--acc2);font-weight:600}} .via{{font:12px system-ui,sans-serif;color:var(--mute)}}
footer{{font:12px/1.6 system-ui,sans-serif;color:var(--mute);margin-top:26px}}</style></head>
<body><header class="top"><div class="eyebrow">Beijing · Daily brief</div><h1>Chancery Brief</h1>
<p class="tag">Political and economic developments in China, for missions and policy readers</p></header>
<nav class="nav"><a href="{SITE_URL}/">Latest brief</a><a href="{SITE_URL}/archive/">Archive</a><a href="{SITE_URL}/leadership.html">Leadership</a><a href="{SITE_URL}/rare-earths.html">Rare earths</a><a href="{SITE_URL}/export-controls.html">Export controls</a><a href="{SITE_URL}/about.html">About &amp; method</a><a href="{SITE_URL}/feed.xml">RSS</a><a href="{SITE_URL}/#subscribe">Subscribe</a></nav>
<main><h2>{e(heading)}</h2>{body_html}
<footer>AI-generated and published automatically without human review; verify critical items at the source.</footer>
</main></body></html>"""


# --- Topic dossiers: regenerated each edition from the archive JSON ---
DOSSIERS = [
    {
        "file": "rare-earths.html",
        "title": "China rare earth export controls — timeline | Chancery Brief",
        "heading": "China rare earth export controls: timeline",
        "description": "Timeline of China's rare-earth export controls and suspensions, key actors and upcoming deadlines, updated each weekday from Chancery Brief editions.",
        "intro": "China's rare-earth export controls are Beijing's principal counter-lever in the "
                 "technology contest with Washington: licensing requirements and suspensions are "
                 "tightened or eased in step with US semiconductor measures and trade-truce deadlines. "
                 "This page tracks what Chancery Brief has reported, edition by edition, with sources.",
        "keywords": ["rare earth", "rare-earth"],
        "actors": [
            ("MOFCOM (Ministry of Commerce)", "Issues and suspends rare-earth export-control measures; licensing authority."),
            ("General Administration of Customs (GAC)", "Enforces controls at the border alongside MOFCOM."),
            ("MFA", "Frames controls publicly as lawful, non-discriminatory export management."),
            ("US BIS / Congress", "US chip controls are the measures Beijing's curbs answer."),
            ("EU institutions & member states", "Major downstream consumers seeking supply assurances."),
        ],
        "watch": ["Whether MOFCOM suspensions lapse or are extended at each truce deadline",
                  "Licensing pace for magnet/oxide shipments to US, EU and Japanese buyers",
                  "Any move from licensing to outright bans on specific elements or end-users"],
    },
    {
        "file": "export-controls.html",
        "title": "US–China export controls — timeline | Chancery Brief",
        "heading": "US–China export controls: timeline",
        "description": "Timeline of US and Chinese export controls on chips, AI technology and dual-use goods, key actors and upcoming deadlines, updated each weekday.",
        "intro": "Export controls are now the central instrument of US–China technology competition: "
                 "Washington restricts advanced AI chips, tools and cloud access; Beijing answers with "
                 "its own dual-use lists and countermeasure threats. This page tracks both sides, "
                 "edition by edition, with sources.",
        "keywords": ["export control", "export-control", "chip curbs", "affiliates rule"],
        "actors": [
            ("US Bureau of Industry and Security (BIS)", "Administers US export controls, entity lists and the affiliates rule."),
            ("US Congress", "Legislates chip/AI restrictions (e.g. Export Controls Modernization Act)."),
            ("MOFCOM + GAC", "Issue China's dual-use export-control lists and licensing rules."),
            ("MFA", "Protests US measures; warns of countermeasures."),
            ("Netherlands / EU / Japan", "Allied controls on lithography and semiconductor equipment."),
        ],
        "watch": ["Effective dates and implementing rules for new US legislation",
                  "Affiliates-rule and trade-truce expiry/extension decisions",
                  "Additions to China's dual-use list and Beijing countermeasures",
                  "Licensing decisions for advanced AI chips and data-centre operators"],
    },
]


def _dossier_items(editions, keywords):
    """Archive items matching a dossier, newest first, deduplicated by title."""
    seen, out = set(), []
    for date_iso, d in editions:
        for sec in ("flash", "leadership", "posture"):
            for it in d.get(sec, []) or []:
                if not isinstance(it, dict):
                    continue
                title = (it.get("title") or "").strip()
                body = (it.get("body") or "").strip()
                if not title or title.lower() in seen:
                    continue
                if any(k in (title + " " + body).lower() for k in keywords):
                    seen.add(title.lower())
                    out.append((date_iso, title, body, it.get("sources") or []))
    return out


def _dossier_watch(editions, keywords):
    """Upcoming watchlist entries matching a dossier, from the latest edition."""
    if not editions:
        return []
    rows, seen = [], set()
    for w in editions[0][1].get("watchlist", []) or []:
        ev = (w.get("event") or "").strip()
        if ev and ev.lower() not in seen and any(k in ev.lower() for k in keywords):
            seen.add(ev.lower())
            rows.append((w.get("date", ""), ev))
    return rows


def write_dossiers(outdir, editions):
    subscribe = (
        '<h2>Subscribe</h2><p>Get the brief by email, free, Monday to Friday by 06:30 '
        'Beijing time. Unsubscribe anytime.</p>'
        '<form action="https://buttondown.com/api/emails/embed-subscribe/chancerybrief" method="post">'
        '<label for="bd-email">Email address</label> '
        '<input type="email" name="email" id="bd-email" placeholder="you@example.org" required> '
        '<input type="hidden" name="embed" value="1"><button type="submit">Subscribe</button></form>')
    for cfg in DOSSIERS:
        items = _dossier_items(editions, cfg["keywords"])
        latest = items[0] if items else None
        body = f"<p>{e(cfg['intro'])}</p>"
        if latest:
            body += (f"<h2>Latest development</h2><p><strong>{e(latest[0])} — {e(latest[1])}.</strong> "
                     f"{e(latest[2])}</p>")
        body += "<h2>Timeline (from Chancery Brief editions)</h2><table>"
        for date_iso, title, text, sources in items:
            src = " · ".join(
                f'<a href="{e(s.get("url"))}">{e(canon_source(s.get("name")))}</a>'
                for s in sources if isinstance(s, dict) and s.get("url"))
            body += (f'<tr><td class="dt"><a href="{SITE_URL}/archive/{date_iso}.html">{date_iso}</a></td>'
                     f'<td><strong>{e(title)}</strong><div>{e(text)}</div>'
                     + (f'<div class="via">Sources: {src}</div>' if src else "") + "</td></tr>")
        body += "</table>"
        body += "<h2>Key actors</h2><table>" + "".join(
            f'<tr><td class="dt">{e(a)}</td><td>{e(r)}</td></tr>' for a, r in cfg["actors"]) + "</table>"
        watch = _dossier_watch(editions, cfg["keywords"])
        body += "<h2>Watch next</h2>"
        if watch:
            body += "<table>" + "".join(
                f'<tr><td class="dt">{e(dt)}</td><td>{e(ev)}</td></tr>' for dt, ev in watch) + "</table>"
        body += "<ul>" + "".join(f"<li>{e(w)}</li>" for w in cfg["watch"]) + "</ul>"
        body += ('<p class="via">Compiled automatically from Chancery Brief editions; '
                 'verify consequential claims against the linked sources.</p>' + subscribe)
        (outdir / cfg["file"]).write_text(
            _aux_page(cfg["title"], cfg["heading"], body,
                      path=cfg["file"], description=cfg["description"]),
            encoding="utf-8")


def write_auxiliary(outdir, current=None, include_current=False):
    """Regenerate feed, archive index, sitemap, robots, about, 404, search, favicon."""
    editions = _editions(current, include_current)
    (outdir / "archive").mkdir(exist_ok=True)

    # RSS feed (correct chancerybrief.org links)
    items = []
    for date_iso, d in editions[:20]:
        flash = d.get("flash", []) or []
        lead = flash[0].get("title", "Chancery Brief") if flash else "Chancery Brief"
        desc = "".join(f"<li><b>{e(i.get('title'))}</b>: {e(i.get('body'))}</li>"
                       for i in flash if isinstance(i, dict))
        url = f"{SITE_URL}/archive/{date_iso}.html"
        pub = email.utils.format_datetime(
            datetime.datetime.fromisoformat(date_iso + "T06:30:00").replace(tzinfo=BJT))
        items.append(f"<item><title>{e(date_iso)} — {e(lead)}</title><link>{url}</link>"
                     f"<guid>{url}</guid><pubDate>{pub}</pubDate>"
                     f"<description>{e('<ul>' + desc + '</ul>')}</description></item>")
    (outdir / "feed.xml").write_text(
        '<?xml version="1.0" encoding="UTF-8"?>\n<rss version="2.0"><channel>'
        f"<title>Chancery Brief — {e(POST_NAME)}</title><link>{SITE_URL}/</link>"
        "<description>Weekday political and economic brief on China for missions and policy readers.</description>"
        "<language>en</language>" + "".join(items) + "</channel></rss>\n",
        encoding="utf-8")

    # Archive index + search index
    rows, search = [], []
    for date_iso, d in editions:
        flash = [i for i in (d.get("flash", []) or []) if isinstance(i, dict)]
        lead = flash[0].get("title", "") if flash else ""
        rows.append(f'<tr><td class="dt"><a href="{date_iso}.html">{date_iso}</a></td>'
                    f'<td><strong><a href="{date_iso}.html">{e(lead)}</a></strong>'
                    f'<div class="via">{len(flash)} dispatches</div></td></tr>')
        search.append({
            "date": date_iso, "lead": lead,
            "lead_body": flash[0].get("body", "") if flash else "", "term": "",
            "tags": sorted({t for i in flash for t in i.get("tags", [])}),
            "sources": sorted({canon_source(s.get("name")) for i in flash
                               for s in i.get("sources", []) if isinstance(s, dict)}),
            "titles": [i.get("title", "") for i in flash],
            "url": f"{date_iso}.html",
        })
    archive_body = (f'<p>Every edition, newest first. Follow new briefs by '
                    f'<a href="{SITE_URL}/feed.xml">RSS</a>. Topic dossiers: '
                    f'<a href="{SITE_URL}/rare-earths.html">rare earths</a> · '
                    f'<a href="{SITE_URL}/export-controls.html">export controls</a>.</p>'
                    f'<table>{"".join(rows)}</table>')
    (outdir / "archive" / "index.html").write_text(
        _aux_page("Chancery Brief — Archive", f"All editions ({len(editions)})", archive_body),
        encoding="utf-8")
    (outdir / "search.json").write_text(json.dumps(search, ensure_ascii=False), encoding="utf-8")

    # Sitemap + robots
    urls = [f"{SITE_URL}/", f"{SITE_URL}/archive/", f"{SITE_URL}/about.html", f"{SITE_URL}/leadership.html", f"{SITE_URL}/rare-earths.html", f"{SITE_URL}/export-controls.html"]
    if (outdir / "weekly.html").exists():
        urls.append(f"{SITE_URL}/weekly.html")
    urls += [f"{SITE_URL}/archive/{d}.html" for d, _ in editions]
    (outdir / "sitemap.xml").write_text(
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
        + "".join(f"<url><loc>{u}</loc></url>" for u in urls) + "</urlset>\n",
        encoding="utf-8")
    (outdir / "robots.txt").write_text(
        f"User-agent: *\nAllow: /\nSitemap: {SITE_URL}/sitemap.xml\n", encoding="utf-8")

    # Leadership tracker page (from current edition, else latest on file)
    tracker_data = current if (current and current.get("leadership_tracker")) else (editions[0][1] if editions else {})
    tracker_date = tracker_data.get("date", "")
    tracker_body = (
        f"<p>Standing tracker of the Politburo Standing Committee and key officials. "
        f"Latest reported activity as of the {e(tracker_date)} edition; "
        f"\u201cNo reporting\u201d means no verified activity in that collection window — "
        f"silence is information. Updated each weekday with the brief.</p>"
        + render_leadership_tracker(tracker_data))
    (outdir / "leadership.html").write_text(
        _aux_page("Leadership tracker — Chancery Brief", "PRC leadership tracker", tracker_body),
        encoding="utf-8")

    write_dossiers(outdir, editions)

    # About + 404 + favicon
    sources = ", ".join(SOURCES)
    about_body = f"""
<p>Chancery Brief is a weekday political and economic brief on China, written for
missions and policy readers. A new edition is published Monday to Friday by
06:30 Beijing time.</p>
<h2>Method</h2>
<p>Each edition is researched from live web sources, prioritising official
publications and wire reporting. Summaries are written in our own words and
every dispatch links to its sources. Cited links that cannot be matched to a
page actually retrieved that day are removed, and an edition is not published
if fewer than three verified dispatches remain.</p>
<h2>Sources monitored</h2><p>{e(sources)}.</p>
<h2>AI disclosure</h2>
<p>This brief is generated by an AI model from the sources cited in each
edition and is published automatically without human review. Verify
consequential claims against the linked sources before acting on them.</p>
<h2>Corrections</h2>
<p>If you spot an error, please check the linked source first; a correction
contact address will be published here shortly. <!-- TODO(owner): add public contact email and publisher identity --></p>
<h2>Subscribe</h2>
<p>Get the brief by email, free, Monday to Friday by 06:30 Beijing time.
Unsubscribe anytime.</p>
<form action="https://buttondown.com/api/emails/embed-subscribe/chancerybrief" method="post">
<label for="bd-email">Email address</label>
<input type="email" name="email" id="bd-email" placeholder="you@example.org" required>
<input type="hidden" name="embed" value="1">
<button type="submit">Subscribe</button>
</form>
<p>Prefer a reader? Use <a href="https://chancerybrief.org/feed.xml">RSS</a>
or browse the <a href="https://chancerybrief.org/archive/">archive</a>.</p>"""
    (outdir / "about.html").write_text(
        _aux_page("About & method — Chancery Brief", "About & method", about_body),
        encoding="utf-8")
    (outdir / "404.html").write_text(
        _aux_page("Page not found — Chancery Brief", "Page not found",
                  f'<p>That page does not exist. Read the <a href="{SITE_URL}/">latest brief</a> '
                  f'or browse the <a href="{SITE_URL}/archive/">archive</a>.</p>'),
        encoding="utf-8")
    (outdir / "favicon.svg").write_text(
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64">'
        '<rect width="64" height="64" fill="#0b5d5e"/>'
        '<text x="32" y="44" font-family="Georgia,serif" font-size="36" '
        'fill="#f6f1e7" text-anchor="middle">C</text></svg>\n', encoding="utf-8")


def write_site(data, outdir, archive=False):
    outdir.mkdir(exist_ok=True)
    page = render(data)
    (outdir / "index.html").write_text(page, encoding="utf-8")
    (outdir / "newsletter.md").write_text(newsletter_md(data), encoding="utf-8")
    if archive:
        (outdir / "archive").mkdir(exist_ok=True)
        (outdir / "archive" / f"{data['date']}.html").write_text(page, encoding="utf-8")
    write_auxiliary(outdir, current=data, include_current=archive)
    print("Wrote", outdir / "index.html")


def save(data):
    d = ROOT / "data"
    d.mkdir(exist_ok=True)
    txt = json.dumps(data, indent=2, ensure_ascii=False)
    (d / "latest.json").write_text(txt, encoding="utf-8")
    (d / f"{data['date']}.json").write_text(txt, encoding="utf-8")


def main():
    args = sys.argv[1:]
    if "--weekly" in args:
        print("--weekly is no longer supported; building a normal edition instead.")
    if "--publish" in args:
        data = json.loads((ROOT / "data" / "latest.json").read_text(encoding="utf-8"))
        write_site(data, ROOT / "docs", archive=True)
        return
    today = now_bjt().date().isoformat()
    if "--force" not in args and "--draft" not in args and (ROOT / "docs" / "archive" / f"{today}.html").exists():
        print(f"Today's brief ({today}) already exists; nothing to do. Use --force to rebuild.")
        return
    data = fetch()
    save(data)
    if "--draft" in args:
        write_site(data, ROOT / "draft")
        print("Review draft/index.html, then run: python build.py --publish")
    else:
        write_site(data, ROOT / "docs", archive=True)


if __name__ == "__main__":
    main()
