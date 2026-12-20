"""Chancery Brief - daily build script (Gemini edition).

  python build.py                build today's brief (BJT) and publish to docs/
                                 (skips if today's page already exists, so re-runs cost nothing)
  python build.py --force        rebuild today's brief even if it already exists
  python build.py --draft        write to draft/ only so you can review it first
  python build.py --publish      publish the saved draft (no API cost)
  python build.py --weekly       generate docs/weekly.html from the past 7 daily JSON files
                                 (no Google Search calls; token cost only)
  python build.py --rebuild-site re-render docs/, archive index, RSS & search.json from data/
                                 (no API cost)
"""
import datetime
from email.utils import format_datetime
import html
import json
import os
import pathlib
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

ROOT = pathlib.Path(__file__).parent
try:
    BJT = ZoneInfo("Asia/Shanghai")
except ZoneInfoNotFoundError:
    # Fallback for Windows environments without tzdata installed (UTC+8; China has no DST).
    BJT = datetime.timezone(datetime.timedelta(hours=8), name="CST")

MODEL = os.environ.get("GEMINI_MODEL") or "gemini-3.5-flash-lite"
WEEKLY_MODEL = os.environ.get("GEMINI_WEEKLY_MODEL") or MODEL
# Soft cap passed in the prompt: Gemini's google_search tool has no hard max_uses parameter.
MAX_SEARCHES = int(os.environ.get("MAX_SEARCHES") or "10")
# Thinking tokens count toward output tokens, so leave headroom above the JSON size.
MAX_OUTPUT_TOKENS = 16384
# Opt-in flag: combining response_json_schema with google_search has caused empty grounding_metadata
# on some Gemini 3 configurations. Default keeps response_mime_type="application/json" on the
# search call and uses response_json_schema on non-search calls (retry & weekly digest).
USE_RESPONSE_SCHEMA_WITH_SEARCH = os.environ.get("USE_RESPONSE_SCHEMA", "").lower() in ("1", "true", "yes")
WEEKLY_WEEKDAYS = {6, 0}  # Sunday (6) and Monday (0) in Beijing time

# Paid Tier Gemini Developer API USD per 1M tokens (input, output incl. thinking), checked Dec 2026.
# gemini-3.8-flash and gemini-3.6-flash increase from (0.75, 3.75) to (1.50, 7.50) on Jan 1, 2027.
PRICES = {
    "gemini-3.5-flash-lite": (0.30, 2.50),
    "gemini-3.8-flash": (0.75, 3.75),
    "gemini-3.6-flash": (0.75, 3.75),
    "gemini-4-hydrogen": (1.50, 7.50),
    "gemini-3.1-pro-preview": (2.00, 12.00),
    "gemini-4-neon": (3.00, 15.00),
    "gemini-4-carbon": (4.00, 20.00),
}
SEARCH_FREE_PER_MONTH = 5000     # shared across Gemini 3 and newer models (Paid Tier)
SEARCH_FEE_AFTER_FREE = 0.014    # $14 per 1,000 search queries after the free monthly allowance

# Monitored sources grouped for source-balance counts in the brief header.
SOURCE_GROUPS = {
    "official_prc": [
        "MFA", "PRC Embassy", "China Daily", "Xinhua", "Global Times", "People's Daily",
        "CGTN", "Qiushi", "TAO", "NPC", "12371", "CCDI", "PLA Daily", "MoD", "S&T Daily",
        "MOFCOM", "MOF", "MIIT", "CAC", "NBS",
    ],
    "foreign_gov": [
        "BIS", "USTR", "Treasury", "DOJ", "State Dept", "White House", "DoD", "Taiwan MND",
    ],
    "wire_intl": [
        "Reuters", "Bloomberg", "NYT", "SCMP", "BBC", "Politico", "Caixin Global",
    ],
    "specialist": [
        "Sinocism", "Pekingnology", "China in Space", "TechNode", "DigiChina",
        "China Law Translate", "China Open Source Observatory", "MERICS",
        "Tracking People's Daily", "Trivium China", "The Wire China", "ChinaTalk",
        "Rhodium Group", "CSET",
    ],
}
GROUP_LABELS = {
    "official_prc": "Official PRC",
    "foreign_gov": "Gov/Security",
    "wire_intl": "Wire/Intl",
    "specialist": "Specialist",
}
SOURCES = [name for grp in SOURCE_GROUPS.values() for name in grp]
SOURCE_TO_GROUP = {name.lower(): grp for grp, names in SOURCE_GROUPS.items() for name in names}

SYSTEM = (
    "You are the analyst behind Chancery Brief, a daily political and economic brief on China for "
    "diplomats and policy readers. Accuracy matters more than volume. Use Google Search across "
    "both English- and Chinese-language primary pages when useful. Only report facts found in "
    "search results, and never invent a number, quote, Chinese phrase, or URL. If you cannot "
    "verify something, leave it out. Paraphrase in your own words; do not copy article text."
)

PROMPT = """Today is TODAY (Beijing time, UTC+8). Build the Beijing brief for today.

Aim for at most MAXS distinct Google searches, chosen to cover: PRC leadership and MFA briefings;
foreign policy (China's positions and diplomacy worldwide, including the Global South, Russia, the
Middle East and the Asia-Pacific); domestic policy (State Council, NPC Standing Committee, Party
meetings, regulation, the 15th Five-Year Plan 2026–2030, property, employment and social policy);
EU-China relations (trade, tariffs, Brussels and member-state visits, summits, investment and
export-control disputes); white papers and other major policy documents published by the State
Council Information Office or ministries (give the original Chinese title when verified, date
published, and main points); US-China trade, export controls and sanctions (BIS, USTR, Treasury,
MOFCOM); technology, data and AI policy; Chinese commercial space; the economy; Taiwan and
regional security; APEC and other diplomacy. Prefer official sources, wire services, and
specialist trackers, and items from the last 4 days (after CUTOFF); a white paper or major policy
document may be older, but label it as background and give its publication date.

Check Chinese-language official messaging alongside external English outlets (Global Times,
China Daily, CGTN) where relevant so you can note meaningful differences in framing or omissions.
PREVIOUS
Reply with ONLY a JSON object, no markdown fences or commentary, in this shape:
{
 "flash": [
   {
     "level": "high|moderate|routine",
     "title": "Concise English headline",
     "zh_title": "Original Chinese headline or official term, or empty string if none verified",
     "body": "2-3 sentences of straight reporting, paraphrased in your own words.",
     "so_what": "One crisp analytical sentence on why this matters to policy readers.",
     "tags": ["EU-China", "Trade"],
     "sources": [{"name": "Reuters", "url": "https://..."}]
   }
 ],
 "leadership": [
   {
     "title": "Short heading (prefix white papers with 'White paper: ' or 'Policy document: ')",
     "zh_title": "Original Chinese title if verified, else empty string",
     "bullets": ["..."],
     "sources": [{"name": "...", "url": "..."}]
   }
 ],
 "policy_tracker": [
   {
     "date": "YYYY-MM-DD",
     "category": "15th FYP|Export controls|AI & Cyber|Regulation",
     "title": "Title of new directive, notice, white paper, or rule (include only genuinely new or landmark items)",
     "zh_title": "Original Chinese title if verified, else empty string",
     "status": "Draft|Issued|Effective|Consultation|Background",
     "sources": [{"name": "...", "url": "..."}]
   }
 ],
 "term_of_day": {
   "zh": "Simplified Chinese policy phrase from today's official or state-media coverage",
   "pinyin": "Tone-marked pinyin",
   "literal": "Literal English gloss",
   "official_en": "Official English rendering if different, else empty string",
   "why_it_matters": "1-2 sentences explaining how this wording signals policy intent or shifts"
 },
 "state_media": {
   "bullets": ["..."],
   "domestic_vs_external": "1-2 sentences noting any contrast or omission between domestic Chinese messaging and English-language state outlets (or say none observed today).",
   "temperature": "One sentence summary, labelled as your read"
 },
 "watchlist": [
   {"iso_date": "YYYY-MM-DD", "date": "Dec 28", "event": "..."}
 ],
 "notes": "What you could not verify today"
}
Rules:
- Give 8 to 10 flash items, most important first, spread across the topics above (include at least
  one on EU-China relations and one on domestic policy if there is anything new).
- Keep tags short and consistent (e.g. Diplomacy, Domestic, EU-China, US-China, Trade, Economy,
  Tech & AI, Space, Taiwan, Security, 15th FYP, White Paper).
- Keep 0 to 3 entries in policy_tracker (only verified laws, directives, export-control actions,
  AI/data rules, or 15th Five-Year Plan implementation documents).
- Leave term_of_day fields empty if no verifiable Chinese phrase came up in today's search results.
- Every watchlist entry should include iso_date (YYYY-MM-DD) when known, or "" if only approximate.
- Every source url must come verbatim from the Google Search results you retrieved today; never
  guess or construct a URL. Where a source is on this list use its exact name: SOURCELIST.
- Plain text only inside JSON values."""

RESEARCH_PROMPT = """Today is TODAY (Beijing time, UTC+8).

Perform live Google Search queries (aim for at most MAXS distinct queries) to gather verified,
recent reporting on China for Chancery Brief, a daily political and economic brief for diplomats
and policy readers. Prioritize items from the last 4 days (after CUTOFF) from official sources,
wire services, and specialist trackers:
SOURCELIST

Search across these beats (including both English- and Chinese-language primary pages where helpful):
1. PRC leadership activity, MFA briefings, and foreign policy (Global South, Russia, Middle East, Asia-Pacific)
2. Domestic policy (State Council, NPC Standing Committee, Party meetings, regulation, 15th Five-Year Plan 2026–2030, property, employment, social policy)
3. EU-China relations (trade, tariffs, Brussels and member-state visits, summits, investment, export-control disputes)
4. White papers and major policy documents from the State Council Information Office or ministries (note exact title, original Chinese title if verified, publication date — older documents allowed if marked as background — and main points)
5. US-China trade, export controls and sanctions (BIS, USTR, Treasury, MOFCOM)
6. Technology, data and AI policy; Chinese commercial space; macroeconomic indicators
7. Taiwan and regional security; APEC and multilateral diplomacy
8. State media tone: compare domestic Chinese messaging (People's Daily, Xinhua, Qiushi) with external English outlets (Global Times, China Daily, CGTN), noting any meaningful contrast or omission
9. One notable Simplified Chinese policy phrase (with tone-marked pinyin, literal gloss, official English if distinct, and why it matters)
10. Upcoming calendar dates (summits, data releases, deadlines, NPCSC/Party meetings)
PREVIOUS
Write thorough, factual plain-text research notes grouped under clear headings (NOT JSON).
Paraphrase in your own words. For every item, include: publication date, exact outlet name,
original Chinese headline/title if verified, 2-4 concise factual sentences, why it matters, and
anything you could not verify."""

FORMAT_PROMPT = """Today is TODAY (Beijing time, UTC+8).
Using ONLY the grounded research notes and verified source URLs below, build the Chancery Brief
JSON object for today. Do not invent any fact, date, number, quote, Chinese phrase, or URL.
PREVIOUS
--- RESEARCH NOTES ---
NOTES_TEXT

--- VERIFIED SOURCE URLS (use ONLY URLs copied verbatim from this list) ---
URL_LIST

Rules:
- Populate 8 to 10 flash items (or fewer if fewer distinct verified stories exist in the notes),
  most important first, spread across topics (include EU-China and domestic policy if present).
- Put white papers and major policy documents in "leadership" titled "White paper: ..." or "Policy document: ...".
- Include 0 to 3 verified entries in "policy_tracker" (laws, directives, export controls, AI/data rules, or 15th FYP items).
- Keep tags short and consistent (e.g. Diplomacy, Domestic, EU-China, US-China, Trade, Economy,
  Tech & AI, Space, Taiwan, Security, 15th FYP, White Paper).
- Leave term_of_day fields empty if no verifiable Chinese phrase appears in the notes.
- Every watchlist entry should include iso_date (YYYY-MM-DD) when known, or "" if only approximate.
- Every source URL must be copied verbatim from the VERIFIED SOURCE URLS list above.
- Where a source is on this list use its exact name: SOURCELIST.
- Plain text only inside JSON values."""

WEEKLY_PROMPT = """You are writing the "Week in Beijing" digest for Chancery Brief, covering WEEK_RANGE.
Using ONLY the daily brief records supplied below (do not invent facts, dates, or URLs),
synthesize the week for diplomats and policy readers.

Return ONLY valid JSON matching the requested schema:
- headline: crisp week-in-review headline
- executive_summary: 2-3 sentences capturing the week's overarching arc
- themes: 3 to 5 thematic sections (title, summary of 2-4 sentences, sources using exact urls from the records)
- policy_moves: 0 to 6 notable 15th Five-Year Plan, regulatory, or export-control developments from the week (date, title, status, note)
- terms_recap: up to 5 Chinese phrases worth remembering from the week (zh, pinyin, meaning)
- week_ahead: concise upcoming calendar items (date, event)
- caveats: one short line noting any gaps or items flagged unverified during the week

Daily records:
RECORDS"""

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
                    "zh_title": {"type": "string"},
                    "body": {"type": "string"},
                    "so_what": {"type": "string"},
                    "tags": {"type": "array", "items": {"type": "string"}},
                    "sources": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {"name": {"type": "string"}, "url": {"type": "string"}},
                            "required": ["name", "url"],
                        },
                    },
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
                    "zh_title": {"type": "string"},
                    "bullets": {"type": "array", "items": {"type": "string"}},
                    "sources": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {"name": {"type": "string"}, "url": {"type": "string"}},
                            "required": ["name", "url"],
                        },
                    },
                },
                "required": ["title", "bullets", "sources"],
            },
        },
        "policy_tracker": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "date": {"type": "string"},
                    "category": {"type": "string"},
                    "title": {"type": "string"},
                    "zh_title": {"type": "string"},
                    "status": {"type": "string"},
                    "sources": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {"name": {"type": "string"}, "url": {"type": "string"}},
                            "required": ["name", "url"],
                        },
                    },
                },
                "required": ["date", "category", "title", "status", "sources"],
            },
        },
        "term_of_day": {
            "type": "object",
            "properties": {
                "zh": {"type": "string"},
                "pinyin": {"type": "string"},
                "literal": {"type": "string"},
                "official_en": {"type": "string"},
                "why_it_matters": {"type": "string"},
            },
        },
        "state_media": {
            "type": "object",
            "properties": {
                "bullets": {"type": "array", "items": {"type": "string"}},
                "domestic_vs_external": {"type": "string"},
                "temperature": {"type": "string"},
            },
            "required": ["bullets", "temperature"],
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
    "required": ["flash", "leadership", "state_media", "watchlist", "notes"],
}

WEEKLY_JSON_SCHEMA = {
    "type": "object",
    "properties": {
        "headline": {"type": "string"},
        "executive_summary": {"type": "string"},
        "themes": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "title": {"type": "string"},
                    "summary": {"type": "string"},
                    "sources": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {"name": {"type": "string"}, "url": {"type": "string"}},
                            "required": ["name", "url"],
                        },
                    },
                },
                "required": ["title", "summary"],
            },
        },
        "policy_moves": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "date": {"type": "string"},
                    "title": {"type": "string"},
                    "status": {"type": "string"},
                    "note": {"type": "string"},
                },
                "required": ["date", "title", "status"],
            },
        },
        "terms_recap": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "zh": {"type": "string"},
                    "pinyin": {"type": "string"},
                    "meaning": {"type": "string"},
                },
                "required": ["zh", "meaning"],
            },
        },
        "week_ahead": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {"date": {"type": "string"}, "event": {"type": "string"}},
                "required": ["date", "event"],
            },
        },
        "caveats": {"type": "string"},
    },
    "required": ["headline", "executive_summary", "themes"],
}


def now_bjt():
    return datetime.datetime.now(BJT)


def get_site_url():
    """Return base site URL for RSS and Open Graph tags (no trailing slash)."""
    explicit = (os.environ.get("SITE_URL") or "").strip().rstrip("/")
    if explicit:
        return explicit
    repo = (os.environ.get("GITHUB_REPOSITORY") or "").strip()
    if "/" in repo:
        owner, name = repo.split("/", 1)
        if name.lower() == f"{owner.lower()}.github.io":
            return f"https://{owner.lower()}.github.io"
        return f"https://{owner.lower()}.github.io/{name}"
    return ""


def daily_json_files(reverse=True):
    d = ROOT / "data"
    if not d.exists():
        return []
    return sorted(
        (p for p in d.glob("20??-??-??.json") if re.fullmatch(r"\d{4}-\d{2}-\d{2}\.json", p.name)),
        reverse=reverse,
    )


def weekly_json_files(reverse=True):
    d = ROOT / "data"
    if not d.exists():
        return []
    return sorted(
        (p for p in d.glob("weekly-20??-??-??.json") if re.fullmatch(r"weekly-\d{4}-\d{2}-\d{2}\.json", p.name)),
        reverse=reverse,
    )


def load_json(path, default=None):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def previous_block(today_iso=None):
    """Feed the last 7 daily editions back so the model tracks ongoing threads and avoids repeats."""
    files = [p for p in daily_json_files(reverse=True) if p.stem != today_iso][:7]
    if not files:
        return "\n"
    lines = ["\nCoverage from the past 7 days (oldest to newest):"]
    for p in reversed(files):
        old = load_json(p)
        if not old:
            continue
        titles = "; ".join(str(i.get("title", "")).strip() for i in old.get("flash", []) if i.get("title"))
        term = (old.get("term_of_day") or {}).get("zh", "")
        line = f"- {p.stem}: {titles[:380]}"
        if term:
            line += f" [phrase: {term}]"
        lines.append(line)
    if len(lines) == 1:
        return "\n"
    lines.append(
        "Repeat a prior story only if there is a material update; explicitly note what changed "
        "and connect ongoing threads where relevant.\n"
    )
    return "\n".join(lines) + "\n"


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


def tag_slug(t):
    return re.sub(r"[^a-z0-9]+", "-", str(t or "").lower()).strip("-")


MONTHS = {
    "jan": 1, "january": 1, "feb": 2, "february": 2, "mar": 3, "march": 3,
    "apr": 4, "april": 4, "may": 5, "jun": 6, "june": 6, "jul": 7, "july": 7,
    "aug": 8, "august": 8, "sep": 9, "sept": 9, "september": 9, "oct": 10,
    "october": 10, "nov": 11, "november": 11, "dec": 12, "december": 12,
}


def parse_watch_date(item, ref_date):
    """Best-effort ISO date extraction for watchlist sorting and past-date pruning."""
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
    if not m:
        m2 = re.match(r"^(\d{1,2})\s+([A-Za-z]+)\.?(?:,?\s*(\d{4}))?$", txt)
        if m2:
            day, mon_s, yr_s = int(m2.group(1)), m2.group(2).lower(), m2.group(3)
        else:
            return None
    else:
        mon_s, day, yr_s = m.group(1).lower(), int(m.group(2)), m.group(3)
    mon = MONTHS.get(mon_s)
    if not mon:
        return None
    if yr_s:
        yr = int(yr_s)
    else:
        yr = ref_date.year
        # Handle Dec -> Jan rollover (e.g. "Jan 10" listed in late Dec means next year).
        if mon < ref_date.month - 6:
            yr += 1
        elif mon > ref_date.month + 6:
            yr -= 1
    try:
        return datetime.date(yr, mon, day)
    except ValueError:
        return None


def merge_watchlist(today_items, today_date):
    """Merge today's watchlist with future-dated entries from the previous 14 editions."""
    combined = {}
    recent_cutoff = today_date - datetime.timedelta(days=5)

    def add_entry(w, source_date):
        ev = str(w.get("event", "") or "").strip()
        dt_label = str(w.get("date", "") or "").strip()
        if not ev or not dt_label:
            return
        parsed = parse_watch_date(w, source_date)
        if parsed is not None and parsed < today_date:
            return
        if parsed is None and source_date < recent_cutoff:
            return
        ev_key = re.sub(r"[^a-z0-9]+", " ", ev.lower()).strip()[:80]
        dedup_key = (parsed.isoformat() if parsed else dt_label.lower(), ev_key)
        entry = {"date": dt_label, "event": ev}
        if parsed:
            entry["iso_date"] = parsed.isoformat()
        combined[dedup_key] = (parsed or datetime.date(9999, 12, 31), entry)

    for p in reversed([f for f in daily_json_files(reverse=True) if f.stem < today_date.isoformat()][:14]):
        old = load_json(p)
        if not old:
            continue
        try:
            src_dt = datetime.date.fromisoformat(p.stem)
        except ValueError:
            src_dt = today_date
        for w in old.get("watchlist", []) or []:
            add_entry(w, src_dt)

    for w in today_items or []:
        add_entry(w, today_date)

    # Deduplicate same-date items with strongly overlapping wording.
    ordered = sorted(combined.values(), key=lambda x: (x[0], x[1]["date"]))
    out, seen_words = [], []
    for dt_obj, entry in ordered:
        ew = words(entry["event"])
        dup = False
        for prev_dt, prev_w in seen_words:
            if dt_obj == prev_dt and ew and prev_w:
                overlap = len(ew & prev_w) / min(len(ew), len(prev_w))
                if overlap >= 0.7:
                    dup = True
                    break
        if not dup:
            out.append(entry)
            seen_words.append((dt_obj, ew))
    return out[:14]


def update_policy_tracker(new_entries, today_iso):
    """Persist verified 15th FYP & regulatory items in data/tracker.json."""
    tpath = ROOT / "data" / "tracker.json"
    existing = load_json(tpath, default=[]) or []
    by_key = {}

    def key_of(it):
        return (
            str(it.get("date", "")).strip()[:10],
            re.sub(r"[^a-z0-9]+", " ", str(it.get("title", "")).lower()).strip()[:70],
        )

    for it in existing:
        if isinstance(it, dict) and it.get("title"):
            by_key[key_of(it)] = it
    for it in new_entries or []:
        if not isinstance(it, dict) or not it.get("title") or not it.get("sources"):
            continue
        entry = {
            "date": str(it.get("date") or today_iso).strip()[:10],
            "category": str(it.get("category") or "Regulation").strip(),
            "title": str(it.get("title", "")).strip(),
            "zh_title": str(it.get("zh_title", "")).strip(),
            "status": str(it.get("status") or "Issued").strip(),
            "sources": it.get("sources", []),
        }
        by_key[key_of(entry)] = entry

    merged = sorted(by_key.values(), key=lambda x: str(x.get("date", "")), reverse=True)[:25]
    tpath.parent.mkdir(exist_ok=True)
    tpath.write_text(json.dumps(merged, indent=2, ensure_ascii=False), encoding="utf-8")
    return merged


def load_policy_tracker():
    return load_json(ROOT / "data" / "tracker.json", default=[]) or []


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
                    opener.open(req, timeout=timeout)
                    break
                except urllib.error.HTTPError as err:
                    loc = err.headers.get("Location")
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


def model_prices(model, ref_date=None):
    ref_date = ref_date or now_bjt().date()
    if model in ("gemini-3.8-flash", "gemini-3.6-flash") and ref_date >= datetime.date(2027, 1, 1):
        return (1.50, 7.50)
    return PRICES.get(model, (None, None))


def report_cost(s, model=MODEL, has_search=True):
    pin, pout = model_prices(model)
    billed_out = s["out"] + s["thinking"]
    msg = (f"Usage ({model}): {s['in']} in / {s['out']} out / {s['thinking']} thinking tokens")
    if has_search:
        msg += f", {s['searches']} surfaced search queries (billed count can be higher; check Cloud Billing)."
    else:
        msg += ", 0 search queries."
    if pin is not None:
        tok_cost = s["in"] / 1e6 * pin + billed_out / 1e6 * pout
        msg += f" Token cost ~${tok_cost:.4f}."
        if has_search:
            over_cost = s["searches"] * SEARCH_FEE_AFTER_FREE
            msg += (f" Search cost $0 while inside the {SEARCH_FREE_PER_MONTH:,}/mo shared free tier "
                    f"(otherwise ~${over_cost:.3f} at $14/1,000).")
    print(msg)


def _debug_grounding(r, label):
    """Return a concise diagnostic summary of grounding_metadata."""
    cands = getattr(r, "candidates", None) or []
    if not cands:
        return f"{label}: no candidates returned."
    gm = getattr(cands[0], "grounding_metadata", None)
    if not gm:
        return f"{label}: has_gm=False (no grounding_metadata on candidates[0])."
    queries = getattr(gm, "web_search_queries", None) or []
    chunks = getattr(gm, "grounding_chunks", None) or []
    gm_keys = []
    try:
        gm_keys = sorted(gm.model_dump(exclude_none=True).keys())
    except Exception:
        gm_keys = [k for k in ("web_search_queries", "grounding_chunks", "grounding_supports", "search_entry_point")
                   if getattr(gm, k, None)]
    sample_q = repr(list(queries)[:3])
    sample_c = repr(chunks[0])[:180] if chunks else "None"
    return (f"{label}: has_gm=True, gm_keys={gm_keys}, queries={len(queries)} {sample_q}, "
            f"chunks={len(chunks)}, sample_chunk={sample_c}")


def fetch():
    import google.genai as genai_pkg
    from google import genai
    from google.genai import types

    # Reads GEMINI_API_KEY (or GOOGLE_API_KEY, which takes precedence if both are set).
    client = genai.Client()
    sdk_ver = getattr(genai_pkg, "__version__", "unknown")
    current = now_bjt()
    today_dt = current.date()
    today_label = today_dt.strftime("%A %d %B %Y")
    cutoff_label = (today_dt - datetime.timedelta(days=4)).strftime("%d %B %Y")
    prev_txt = previous_block(today_iso=today_dt.isoformat())
    src_list_txt = ", ".join(SOURCES)

    print(f"Using google-genai {sdk_ver}, model={MODEL}, max_searches_hint={MAX_SEARCHES}.")

    stats = {"in": 0, "out": 0, "thinking": 0, "searches": 0}
    redirect_cache = {}
    url_lookup = {}       # norm(resolved_url) -> original-case resolved_url
    redirect_map = {}     # norm(raw_redirect_uri) -> resolved_url
    grounded_sources = [] # ordered unique (title, final_uri) pairs for Step 2
    seen_grounded = set()
    suggestions_html = ""

    def record_usage(r):
        u = getattr(r, "usage_metadata", None)
        if not u:
            return
        stats["in"] += getattr(u, "prompt_token_count", 0) or 0
        stats["out"] += getattr(u, "candidates_token_count", 0) or 0
        stats["thinking"] += getattr(u, "thoughts_token_count", 0) or 0

    def record_grounding(r):
        nonlocal suggestions_html
        cands = getattr(r, "candidates", None) or []
        if not cands:
            return 0, 0
        gm = getattr(cands[0], "grounding_metadata", None)
        if not gm:
            return 0, 0
        queries = getattr(gm, "web_search_queries", None) or []
        chunks = getattr(gm, "grounding_chunks", None) or []
        stats["searches"] += len(queries)
        for ch in chunks:
            web = getattr(ch, "web", None)
            raw_uri = getattr(web, "uri", None) if web else None
            if not raw_uri and isinstance(ch, dict):
                raw_uri = (ch.get("web") or {}).get("uri")
            if not raw_uri:
                continue
            title = getattr(web, "title", "") if web else ""
            if not title and isinstance(ch, dict):
                title = (ch.get("web") or {}).get("title", "")
            final_uri = resolve_redirect(raw_uri, cache=redirect_cache)
            final_n = norm(final_uri)
            redirect_map[norm(raw_uri)] = final_uri
            url_lookup[final_n] = final_uri
            if final_n not in seen_grounded:
                seen_grounded.add(final_n)
                grounded_sources.append((str(title or "source").strip(), final_uri))
        sep = getattr(gm, "search_entry_point", None)
        if sep and getattr(sep, "rendered_content", None):
            suggestions_html = sep.rendered_content
        return len(queries), len(chunks)

    def finish_of(r):
        cands = getattr(r, "candidates", None) or []
        return getattr(cands[0], "finish_reason", None) if cands else None

    # ---- Step 1: Plain-text Google Search research (NO response_mime_type / schema) ----
    # Keeping JSON mode off during the search call avoids Gemini skipping search or dropping
    # grounding_metadata / grounding_chunks.
    research_prompt = (
        RESEARCH_PROMPT.replace("TODAY", today_label)
        .replace("CUTOFF", cutoff_label)
        .replace("MAXS", str(MAX_SEARCHES))
        .replace("PREVIOUS", prev_txt)
        .replace("SOURCELIST", src_list_txt)
    )
    search_config = types.GenerateContentConfig(
        system_instruction=SYSTEM,
        max_output_tokens=MAX_OUTPUT_TOKENS,
        tools=[types.Tool(google_search=types.GoogleSearch())],
    )
    r1 = client.models.generate_content(model=MODEL, contents=research_prompt, config=search_config)
    record_usage(r1)
    q_count, c_count = record_grounding(r1)
    research_text = r1.text or ""
    print(f"Step 1 (search): finish_reason={finish_of(r1)}, {len(research_text)} chars, "
          f"{q_count} queries, {c_count} chunks, {len(url_lookup)} distinct pages.")

    # If the model skipped firing Google Search altogether (0 queries), nudge once explicitly.
    if not url_lookup and q_count == 0:
        print(_debug_grounding(r1, "Step 1 grounding debug"))
        print("Step 1 invoked 0 searches; retrying once with an explicit search instruction.")
        nudge = (
            "IMPORTANT: You did not execute Google Search on the previous turn. "
            "You MUST invoke live Google Search queries right now to verify recent China news "
            "before writing your plain-text research notes.\n\n" + research_prompt
        )
        r1b = client.models.generate_content(model=MODEL, contents=nudge, config=search_config)
        record_usage(r1b)
        q_count, c_count = record_grounding(r1b)
        if r1b.text:
            research_text = r1b.text
        print(f"Step 1 retry (search): finish_reason={finish_of(r1b)}, {len(research_text)} chars, "
              f"{q_count} queries, {c_count} chunks, {len(url_lookup)} distinct pages.")
        if not url_lookup:
            print(_debug_grounding(r1b, "Step 1 retry grounding debug"))
    elif not url_lookup:
        print(_debug_grounding(r1, "Step 1 grounding debug"))

    if not url_lookup:
        report_cost(stats, model=MODEL, has_search=True)
        raise RuntimeError(
            "Google Search grounding returned 0 usable source pages; refusing to publish. "
            "Check the grounding debug lines above (and confirm GEMINI_MODEL supports Google Search)."
        )

    # ---- Step 2: Structured JSON formatting (NO google_search tool; zero extra search fees) ----
    url_lines = "\n".join(
        f"{i}. [{t}] {u}" for i, (t, u) in enumerate(grounded_sources[:60], 1)
    )
    format_prompt = (
        FORMAT_PROMPT.replace("TODAY", today_label)
        .replace("PREVIOUS", prev_txt)
        .replace("NOTES_TEXT", research_text)
        .replace("URL_LIST", url_lines)
        .replace("SOURCELIST", src_list_txt)
    )
    json_config = types.GenerateContentConfig(
        system_instruction=SYSTEM,
        max_output_tokens=MAX_OUTPUT_TOKENS,
        response_mime_type="application/json",
        response_json_schema=BRIEF_JSON_SCHEMA,
    )
    r2 = client.models.generate_content(model=MODEL, contents=format_prompt, config=json_config)
    record_usage(r2)
    json_text = r2.text or ""
    print(f"Step 2 (JSON): finish_reason={finish_of(r2)}, {len(json_text)} characters of text.")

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
        r3 = client.models.generate_content(model=MODEL, contents=retry_contents, config=json_config)
        record_usage(r3)
        json_text = r3.text or ""
        print(f"Step 2 retry (JSON): finish_reason={finish_of(r3)}, {len(json_text)} characters of text.")
        data = parse(json_text)

    print(f"Retrieved {len(url_lookup)} distinct pages; model proposed "
          f"{len(data.get('flash', []))} dispatches.")
    report_cost(stats, model=MODEL, has_search=True)
    data = sanitize(data, url_lookup, redirect_map, redirect_cache)
    data["watchlist"] = merge_watchlist(data.get("watchlist", []), today_dt)
    data["policy_tracker"] = update_policy_tracker(data.get("policy_tracker", []), today_dt.isoformat())
    if suggestions_html:
        data["search_suggestions"] = suggestions_html
    data["date"] = today_dt.isoformat()
    data["generated"] = current.strftime("%Y-%m-%d %H:%M BJT")
    return data

def fetch_weekly():
    """Synthesize the past 7 saved daily JSON briefs with Google Search disabled."""
    from google import genai
    from google.genai import types

    files = daily_json_files(reverse=True)[:7]
    if not files:
        print("No daily JSON files found; skipping weekly digest.")
        return None
    files_chrono = list(reversed(files))
    start_d = datetime.date.fromisoformat(files_chrono[0].stem)
    end_d = datetime.date.fromisoformat(files_chrono[-1].stem)
    week_range = f"{start_d.strftime('%d %B %Y')} to {end_d.strftime('%d %B %Y')}"

    chunks = []
    allowed_urls = {}
    for p in files_chrono:
        d = load_json(p)
        if not d:
            continue
        slim = {
            "date": d.get("date"),
            "flash": [
                {
                    "level": x.get("level"),
                    "title": x.get("title"),
                    "zh_title": x.get("zh_title", ""),
                    "body": x.get("body"),
                    "so_what": x.get("so_what", ""),
                    "tags": x.get("tags", []),
                    "sources": x.get("sources", []),
                }
                for x in d.get("flash", [])
            ],
            "leadership": d.get("leadership", []),
            "policy_tracker": d.get("policy_tracker", [])[:5],
            "term_of_day": d.get("term_of_day", {}),
            "watchlist": d.get("watchlist", []),
            "notes": d.get("notes", ""),
        }
        for sec in ("flash", "leadership", "policy_tracker"):
            for it in slim.get(sec, []) or []:
                for s in it.get("sources", []) or []:
                    if s.get("url"):
                        allowed_urls[norm(s["url"])] = s["url"]
        chunks.append(json.dumps(slim, ensure_ascii=False))

    prompt = WEEKLY_PROMPT.replace("WEEK_RANGE", week_range).replace("RECORDS", "\n\n".join(chunks))
    client = genai.Client()
    cfg = types.GenerateContentConfig(
        system_instruction=SYSTEM,
        max_output_tokens=MAX_OUTPUT_TOKENS,
        response_mime_type="application/json",
        response_json_schema=WEEKLY_JSON_SCHEMA,
    )
    r = client.models.generate_content(model=WEEKLY_MODEL, contents=prompt, config=cfg)
    u = getattr(r, "usage_metadata", None)
    stats = {
        "in": getattr(u, "prompt_token_count", 0) or 0 if u else 0,
        "out": getattr(u, "candidates_token_count", 0) or 0 if u else 0,
        "thinking": getattr(u, "thoughts_token_count", 0) or 0 if u else 0,
        "searches": 0,
    }
    report_cost(stats, model=WEEKLY_MODEL, has_search=False)
    weekly = parse(r.text or "")
    # Only keep URLs that genuinely appeared in the week's daily JSON files.
    for th in weekly.get("themes", []) or []:
        th["sources"] = [
            {"name": s.get("name", "source"), "url": allowed_urls[norm(s.get("url", ""))]}
            for s in th.get("sources", []) or []
            if norm(s.get("url", "")) in allowed_urls
        ]
    weekly["week_start"] = start_d.isoformat()
    weekly["week_end"] = end_d.isoformat()
    weekly["days_covered"] = len(files_chrono)
    weekly["generated"] = now_bjt().strftime("%Y-%m-%d %H:%M BJT")
    return weekly


def parse(text):
    """Find the JSON object in the reply (ignoring any chatter or fences around it)."""
    dec = json.JSONDecoder()
    best = None
    for m in re.finditer(r"\{", text):
        try:
            obj, _ = dec.raw_decode(text[m.start():])
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict) and (obj.get("flash") or obj.get("themes")):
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

    def clean(srcs, title=""):
        nonlocal removed
        out = []
        for s in srcs or []:
            raw = str(s.get("url", "")).strip()
            if not raw:
                removed += 1
                continue
            raw_n = norm(raw)
            if raw_n in redirect_map:
                s["url"] = redirect_map[raw_n]
            elif "grounding-api-redirect" in raw:
                s["url"] = resolve_redirect(raw, cache=redirect_cache)
            u = norm(s.get("url", ""))
            if u in urls:
                s["url"] = url_lookup[u]
                out.append(s)
                continue
            same = [x for x in urls if host(x) == host(u)]
            if same:  # right site, wrong page: use the closest page actually retrieved
                ref = words(u) | words(title)
                best = max(same, key=lambda x: len(words(x) & ref))
                s["url"] = url_lookup[best]
                out.append(s)
            else:
                removed += 1
        return out

    for sec in ("flash", "leadership", "policy_tracker"):
        kept = []
        for it in data.get(sec, []) or []:
            it["sources"] = clean(it.get("sources"), it.get("title", ""))
            if it["sources"]:
                kept.append(it)
        data[sec] = kept
    if len(data.get("flash", [])) < 3:
        raise RuntimeError(f"Too few verified items; refusing to publish. "
                           f"({len(urls)} pages retrieved, {removed} links removed)")
    if removed:
        data["notes"] = (str(data.get("notes", "")) + f" {removed} cited link(s) were removed "
                         "because they did not match the pages retrieved today.").strip()
    return data


# ---------- rendering helpers ----------
def e(s):
    return html.escape(str(s or ""))


def safe_json_for_script(obj):
    return json.dumps(obj, ensure_ascii=False).replace("</", "<\\/")


def truncate(s, limit=185):
    s = re.sub(r"\s+", " ", str(s or "")).strip()
    if len(s) <= limit:
        return s
    return s[:limit - 1].rsplit(" ", 1)[0].rstrip(",.;:") + "…"


def src_line(sources):
    out = []
    for s in sources or []:
        url = str(s.get("url", ""))
        name = e(s.get("name", "source"))
        out.append(f'<a href="{e(url)}" rel="noopener noreferrer" target="_blank">{name}</a>'
                   if url.startswith("http") else name)
    return '<div class="via">' + " · ".join(out) + "</div>" if out else ""


def source_balance(data):
    """Count distinct cited sources per category."""
    seen = {}
    for sec in ("flash", "leadership", "policy_tracker"):
        for it in data.get(sec, []) or []:
            for s in it.get("sources", []) or []:
                raw = str(s.get("name", "")).strip()
                if not raw:
                    continue
                low = raw.lower()
                grp = SOURCE_TO_GROUP.get(low)
                if not grp:
                    for k, g in SOURCE_TO_GROUP.items():
                        if k in low:
                            grp = g
                            break
                seen[low] = grp or "wire_intl"
    counts = {g: 0 for g in GROUP_LABELS}
    for grp in seen.values():
        counts[grp] = counts.get(grp, 0) + 1
    parts = [f"{label}: <b>{counts[g]}</b>" for g, label in GROUP_LABELS.items() if counts.get(g)]
    return " · ".join(parts) if parts else "—"


def render_tag_filters(items):
    counts = {}
    labels = {}
    for it in items or []:
        for t in it.get("tags", []) or []:
            clean_t = str(t).strip()
            slug = tag_slug(clean_t)
            if not slug:
                continue
            counts[slug] = counts.get(slug, 0) + 1
            labels.setdefault(slug, clean_t)
    if not counts:
        return ""
    ordered = sorted(counts.keys(), key=lambda k: (-counts[k], labels[k].lower()))
    btns = ['<button type="button" class="fchip active" data-filter="all">All</button>']
    for slug in ordered[:10]:
        btns.append(f'<button type="button" class="fchip" data-filter="{e(slug)}">'
                    f'{e(labels[slug])} <span>{counts[slug]}</span></button>')
    return '<div class="filters" aria-label="Filter dispatches by topic">' + "".join(btns) + "</div>"


def render_flash(items):
    pri = {"high": "Priority", "moderate": "Notable"}
    out = []
    for i, it in enumerate(items, 1):
        lvl = str(it.get("level", "")).lower()
        label = pri.get(lvl, "Background")
        raw_tags = [str(t).strip() for t in (it.get("tags") or []) if str(t).strip()]
        slugs = " ".join(tag_slug(t) for t in raw_tags if tag_slug(t))
        tags = " · ".join(e(t) for t in raw_tags)
        cls = ("item lead " if i == 1 else "item ") + (lvl if lvl in pri else "bg")
        kick = label + (" · " + tags if tags else "")
        zh = str(it.get("zh_title", "") or "").strip()
        zh_html = f'<div class="zh-sub" lang="zh-Hans">{e(zh)}</div>' if zh else ""
        so = str(it.get("so_what", "") or "").strip()
        so_html = f'<p class="sowhat"><strong>Why it matters:</strong> {e(so)}</p>' if so else ""
        out.append(
            f'<article class="{cls}" data-tags="{e(slugs)}">'
            f'<div class="no">{i:02d}</div><div><p class="kicker">{kick}</p>'
            f'<h3>{e(it.get("title"))}</h3>{zh_html}<p>{e(it.get("body"))}</p>{so_html}'
            f'{src_line(it.get("sources"))}</div></article>'
        )
    return "".join(out)


def render_leadership(items):
    boxes = []
    for it in items:
        zh = str(it.get("zh_title", "") or "").strip()
        zh_html = f'<div class="zh-sub" lang="zh-Hans">{e(zh)}</div>' if zh else ""
        bullets = "".join(f"<li>{e(b)}</li>" for b in it.get("bullets", []))
        boxes.append(f'<div><h3>{e(it.get("title"))}</h3>{zh_html}<ul>{bullets}</ul>'
                     f'{src_line(it.get("sources"))}</div>')
    return '<div class="pair">' + "".join(boxes) + "</div>"


def render_term(term):
    if not isinstance(term, dict) or not str(term.get("zh", "")).strip():
        return ""
    zh = e(term.get("zh", "").strip())
    py = str(term.get("pinyin", "") or "").strip()
    lit = str(term.get("literal", "") or "").strip()
    off = str(term.get("official_en", "") or "").strip()
    why = str(term.get("why_it_matters", "") or "").strip()
    meta_parts = []
    if py:
        meta_parts.append(f'<span class="py">{e(py)}</span>')
    if lit:
        meta_parts.append(f'<span><em>Lit.</em> “{e(lit)}”</span>')
    if off:
        meta_parts.append(f'<span><em>Official:</em> {e(off)}</span>')
    meta_html = " · ".join(meta_parts)
    why_html = f'<p>{e(why)}</p>' if why else ""
    return (
        '<h2>Phrase to watch</h2>'
        '<div class="term-box">'
        f'<div class="term-zh" lang="zh-Hans">{zh}</div>'
        f'<div class="term-meta">{meta_html}</div>'
        f'{why_html}</div>'
    )


def render_tracker(items):
    if not items:
        return ""
    rows = []
    for it in items[:12]:
        zh = str(it.get("zh_title", "") or "").strip()
        zh_html = f' <span class="zh-inline" lang="zh-Hans">({e(zh)})</span>' if zh else ""
        status = e(it.get("status", ""))
        cat = e(it.get("category", ""))
        srcs = src_line(it.get("sources", []))
        rows.append(
            f'<tr><td class="dt">{e(it.get("date"))}</td>'
            f'<td><span class="badge">{cat}</span> <span class="status">{status}</span><br>'
            f'<strong>{e(it.get("title"))}</strong>{zh_html}{srcs}</td></tr>'
        )
    return (
        '<h2>15th FYP &amp; regulatory tracker</h2>'
        '<div class="tw"><table class="tracker">' + "".join(rows) + "</table></div>"
    )


def render_state_voice(sm):
    sm = sm or {}
    bullets = "".join(f"<li>{e(b)}</li>" for b in sm.get("bullets", []) or [])
    dve = str(sm.get("domestic_vs_external", "") or "").strip()
    dve_html = (f'<div class="contrast"><strong>Domestic vs. external framing:</strong> {e(dve)}</div>'
                if dve else "")
    temp = str(sm.get("temperature", "") or "").strip()
    temp_html = f'<div class="pull">{e(temp)}</div>' if temp else ""
    return f'<ul style="margin-top:0">{bullets}</ul>{dve_html}{temp_html}'


def render_sidebar(data):
    cited = " ".join(
        s.get("name", "")
        for sec in ("flash", "leadership", "policy_tracker")
        for it in data.get(sec, []) or []
        for s in it.get("sources", []) or []
    ).lower()
    rows, used = [], 0
    for name in SOURCES:
        pat = r"(?<![a-z0-9])" + re.escape(name.lower()) + r"(?![a-z0-9])"
        ok = bool(re.search(pat, cited))
        used += ok
        rows.append(f'<span class="chip{" g" if ok else ""}">{e(name)}</span>')
    return "".join(rows), used


def render_nav(base="", prev_date=None, next_date=None, has_weekly=False):
    parts = []
    if prev_date:
        parts.append(f'<a href="{base}archive/{prev_date}.html">← {prev_date}</a>')
    else:
        parts.append('<span class="nav-mute">← Older</span>')
    if base:
        parts.append(f'<a href="{base}index.html">Latest</a>')
    parts.append(f'<a href="{base}archive/index.html">Archive</a>')
    if has_weekly:
        parts.append(f'<a href="{base}weekly.html">Weekly</a>')
    parts.append(f'<a href="{base}feed.xml">RSS</a>')
    parts.append(f'<a href="{base}newsletter.md">Plain text</a>')
    parts.append('<button type="button" class="copy-btn" id="copy-brief">Copy brief</button>')
    if next_date:
        parts.append(f'<a href="{base}archive/{next_date}.html">{next_date} →</a>')
    elif base:
        parts.append(f'<a href="{base}index.html">Today →</a>')
    else:
        parts.append('<span class="nav-mute">Newer →</span>')
    return " · ".join(parts)


def meta_tags(data, page_path=""):
    lead = (data.get("flash") or [{}])[0]
    date_iso = data.get("date", "")
    title = f"Chancery Brief ({date_iso}): {lead.get('title', 'Daily China Brief')}"
    desc = truncate(lead.get("body") or "A daily political and economic brief on China for missions and policy readers.")
    site_url = get_site_url()
    og_url = f'<meta property="og:url" content="{e(site_url + "/" + page_path.lstrip("/"))}">' if site_url else ""
    return "\n".join(filter(None, [
        f'<meta name="description" content="{e(desc)}">',
        '<meta property="og:type" content="article">',
        '<meta property="og:site_name" content="Chancery Brief — Beijing">',
        f'<meta property="og:title" content="{e(title)}">',
        f'<meta property="og:description" content="{e(desc)}">',
        og_url,
        '<meta name="twitter:card" content="summary">',
        f'<meta name="twitter:title" content="{e(title)}">',
        f'<meta name="twitter:description" content="{e(desc)}">',
    ]))


def render(data, base="", prev_date=None, next_date=None, has_weekly=False, tracker_items=None, page_path=""):
    tpl = (ROOT / "template.html").read_text(encoding="utf-8")
    sidebar, used = render_sidebar(data)
    watch = "".join(
        f"<tr><td class='dt'>{e(w.get('date'))}</td><td>{e(w.get('event'))}</td></tr>"
        for w in data.get("watchlist", []) or []
    )
    sug_raw = data.get("search_suggestions", "")
    # Rendered unescaped because Google's search_entry_point returns ready-made HTML/CSS.
    sug_html = f'<div class="suggestions">{sug_raw}</div>' if sug_raw else ""
    date_fmt = datetime.date.fromisoformat(data["date"]).strftime("%A %d %B %Y")
    tracker = tracker_items if tracker_items is not None else load_policy_tracker()
    copy_payload = safe_json_for_script({"text": newsletter_md(data)})

    values = {
        "BASE": base,
        "META": meta_tags(data, page_path=page_path),
        "NAV": render_nav(base=base, prev_date=prev_date, next_date=next_date, has_weekly=has_weekly),
        "DATE": date_fmt,
        "BALANCE": source_balance(data),
        "TAG_FILTERS": render_tag_filters(data.get("flash", [])),
        "FLASH": render_flash(data.get("flash", [])),
        "TERM_SECTION": render_term(data.get("term_of_day")),
        "LEADERSHIP": render_leadership(data.get("leadership", [])),
        "TRACKER_SECTION": render_tracker(tracker),
        "STATE_VOICE": render_state_voice(data.get("state_media")),
        "WATCHLIST": watch,
        "NOTES": e(data.get("notes")),
        "SIDEBAR": sidebar,
        "USED": str(used),
        "TOTAL": str(len(SOURCES)),
        "ITEMS": str(len(data.get("flash", []))),
        "GENERATED": e(data.get("generated")),
        "SEARCH_SUGGESTIONS": sug_html,
        "COPY_PAYLOAD": copy_payload,
    }
    for k, v in values.items():
        tpl = tpl.replace("{{" + k + "}}", v)
    return tpl


def newsletter_md(data):
    """Plain markdown version, ready to paste into an email newsletter or morning cable."""
    date_fmt = datetime.date.fromisoformat(data["date"]).strftime("%A %d %B %Y")
    lines = [f"# Chancery Brief — Beijing, {date_fmt}", ""]
    term = data.get("term_of_day") or {}
    if term.get("zh"):
        lines += [
            f"**Phrase to watch:** {term.get('zh')} ({term.get('pinyin', '')}) — {term.get('literal', '')}",
            term.get("why_it_matters", ""),
            "",
        ]
    for i, it in enumerate(data.get("flash", []), 1):
        links = ", ".join(f"[{s.get('name', 'source')}]({s['url']})" for s in it.get("sources", []))
        title = it.get("title", "")
        if it.get("zh_title"):
            title += f" ({it['zh_title']})"
        lines += [f"**{i}. {title}**", it.get("body", "")]
        if it.get("so_what"):
            lines.append(f"_Why it matters:_ {it['so_what']}")
        lines += [f"Sources: {links}", ""]
    sm = data.get("state_media") or {}
    if sm.get("bullets") or sm.get("domestic_vs_external"):
        lines += ["## The official voice", ""]
        lines += [f"- {b}" for b in sm.get("bullets", [])]
        if sm.get("domestic_vs_external"):
            lines.append(f"\n_Domestic vs. external framing:_ {sm['domestic_vs_external']}")
        if sm.get("temperature"):
            lines.append(f"\n_Temperature:_ {sm['temperature']}")
        lines.append("")
    if data.get("watchlist"):
        lines += ["## Calendar ahead", ""]
        lines += [f"- **{w.get('date')}**: {w.get('event')}" for w in data["watchlist"]]
        lines.append("")
    lines.append("_AI-generated and published without human review; verify critical items at the source._")
    return "\n".join(lines)


def standalone_shell(title, eyebrow, subtitle, body_html, base="", extra_head="", nav_html=""):
    """Minimal shared page shell reusing template.html's styling and dark mode."""
    tpl = (ROOT / "template.html").read_text(encoding="utf-8")
    style_m = re.search(r"<style>.*?</style>", tpl, re.S)
    style = style_m.group(0) if style_m else ""
    cf_m = re.search(r"<!-- Cloudflare Web Analytics -->.*?<!-- End Cloudflare Web Analytics -->", tpl, re.S)
    cf = cf_m.group(0) if cf_m else ""
    return (
        f'<!DOCTYPE html>\n<html lang="en">\n<head>\n<meta charset="utf-8">\n'
        f'<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">\n'
        f'<title>{e(title)}</title>\n'
        f'<link rel="alternate" type="application/rss+xml" title="Chancery Brief — Beijing" href="{base}feed.xml">\n'
        f'{extra_head}\n{style}\n{cf}\n</head>\n<body>\n'
        f'<header class="top"><div class="eyebrow">{e(eyebrow)}</div>'
        f'<h1>Chancery Brief</h1><p class="tag">{e(subtitle)}</p></header>\n'
        f'<nav class="nav">{nav_html}</nav>\n'
        f'<main>{body_html}'
        f'<footer>Summaries are written in our own words from linked sources. AI-generated and published '
        f'automatically without human review; verify critical items at the source.</footer></main>\n'
        f'</body>\n</html>'
    )


def write_weekly_html(weekly, outdir):
    nav = f'<a href="index.html">Latest brief</a> · <a href="archive/index.html">Archive</a> · <a href="feed.xml">RSS</a>'
    rng = f"{weekly.get('week_start', '')} to {weekly.get('week_end', '')}"
    body = [
        f'<div class="bar"><span><b>Week in Beijing</b></span><span>{e(rng)}</span>'
        f'<span><b>{e(weekly.get("days_covered", 0))}</b> briefs synthesized</span>'
        f'<span>Updated <b>{e(weekly.get("generated", ""))}</b></span></div>',
        f'<h2 style="margin-top:26px">{e(weekly.get("headline", "Week in Beijing"))}</h2>',
        f'<p class="lead-p">{e(weekly.get("executive_summary", ""))}</p>',
        '<h2>Key themes</h2>',
    ]
    for i, th in enumerate(weekly.get("themes", []) or [], 1):
        body.append(
            f'<article class="item"><div class="no">{i:02d}</div><div>'
            f'<h3>{e(th.get("title"))}</h3><p>{e(th.get("summary"))}</p>'
            f'{src_line(th.get("sources"))}</div></article>'
        )
    if weekly.get("policy_moves"):
        rows = "".join(
            f'<tr><td class="dt">{e(m.get("date"))}</td><td><strong>{e(m.get("title"))}</strong> '
            f'<span class="status">{e(m.get("status"))}</span>'
            + (f'<br>{e(m.get("note"))}' if m.get("note") else "") + "</td></tr>"
            for m in weekly["policy_moves"]
        )
        body.append(f'<h2>15th FYP &amp; policy moves</h2><div class="tw"><table class="tracker">{rows}</table></div>')
    if weekly.get("terms_recap"):
        rows = "".join(
            f'<tr><td class="dt" lang="zh-Hans">{e(t.get("zh"))}</td>'
            f'<td><em>{e(t.get("pinyin", ""))}</em> — {e(t.get("meaning"))}</td></tr>'
            for t in weekly["terms_recap"]
        )
        body.append(f'<h2>Phrases of the week</h2><div class="tw"><table>{rows}</table></div>')
    if weekly.get("week_ahead"):
        rows = "".join(
            f'<tr><td class="dt">{e(w.get("date"))}</td><td>{e(w.get("event"))}</td></tr>'
            for w in weekly["week_ahead"]
        )
        body.append(f'<h2>Week ahead</h2><div class="tw"><table>{rows}</table></div>')
    if weekly.get("caveats"):
        body.append(f'<h2>Method and gaps</h2><div class="note">{e(weekly["caveats"])}</div>')

    desc = truncate(weekly.get("executive_summary", "Weekly China policy synthesis."))
    meta = (
        f'<meta name="description" content="{e(desc)}">'
        f'<meta property="og:title" content="Week in Beijing: {e(weekly.get("headline", ""))}">'
        f'<meta property="og:description" content="{e(desc)}">'
    )
    page = standalone_shell(
        title=f"Chancery Brief — Week in Beijing ({weekly.get('week_end', '')})",
        eyebrow="Beijing · Weekly synthesis",
        subtitle="Seven-day synthesis of political, regulatory, and economic developments in China",
        body_html="".join(body),
        base="",
        extra_head=meta,
        nav_html=nav,
    )
    outdir.mkdir(exist_ok=True)
    (outdir / "weekly.html").write_text(page, encoding="utf-8")
    print("Wrote", outdir / "weekly.html")


def write_search_index(outdir):
    """Export slim docs/search.json for client-side archive search."""
    entries = []
    for p in daily_json_files(reverse=True)[:365]:
        d = load_json(p)
        if not d:
            continue
        flash = d.get("flash", []) or []
        term = d.get("term_of_day") or {}
        tags = sorted({str(t).strip() for it in flash for t in (it.get("tags") or []) if str(t).strip()})
        srcs = sorted({
            str(s.get("name", "")).strip()
            for sec in ("flash", "leadership", "policy_tracker")
            for it in (d.get(sec) or [])
            for s in (it.get("sources") or [])
            if str(s.get("name", "")).strip()
        })
        entries.append({
            "date": d["date"],
            "url": f"{d['date']}.html",
            "lead": flash[0].get("title", "") if flash else "",
            "lead_body": truncate(flash[0].get("body", ""), 160) if flash else "",
            "tags": tags,
            "term": term.get("zh", ""),
            "sources": srcs,
            "titles": [
                " ".join(filter(None, [it.get("title", ""), it.get("zh_title", ""), it.get("body", "")]))
                for it in flash
            ],
        })
    (outdir / "search.json").write_text(json.dumps(entries, ensure_ascii=False), encoding="utf-8")
    print("Wrote", outdir / "search.json")


def write_archive_index(outdir):
    """Build docs/archive/index.html with live client-side search across all editions."""
    arch_dir = outdir / "archive"
    arch_dir.mkdir(parents=True, exist_ok=True)
    files = daily_json_files(reverse=True)
    rows = []
    for p in files:
        d = load_json(p)
        if not d:
            continue
        lead = (d.get("flash") or [{}])[0].get("title", "Daily brief")
        term = (d.get("term_of_day") or {}).get("zh", "")
        term_html = f' · <span lang="zh-Hans">{e(term)}</span>' if term else ""
        cnt = len(d.get("flash") or [])
        rows.append(
            f'<tr><td class="dt"><a href="{e(d["date"])}.html">{e(d["date"])}</a></td>'
            f'<td><strong><a href="{e(d["date"])}.html">{e(lead)}</a></strong>'
            f'<div class="via">{cnt} dispatches{term_html}</div></td></tr>'
        )
    has_weekly = (outdir / "weekly.html").exists()
    weekly_html = ""
    if has_weekly:
        wfiles = weekly_json_files(reverse=True)
        whead = load_json(wfiles[0], {}).get("headline", "Latest Week in Beijing") if wfiles else "Latest Week in Beijing"
        weekly_html = (
            '<h2>Weekly synthesis</h2>'
            f'<p><a href="../weekly.html"><strong>Week in Beijing:</strong> {e(whead)}</a></p>'
        )
    nav = '<a href="../index.html">Latest brief</a>'
    if has_weekly:
        nav += ' · <a href="../weekly.html">Weekly</a>'
    nav += ' · <a href="../feed.xml">RSS</a> · <a href="../newsletter.md">Plain text</a>'

    search_js = """<script>
(function(){
  const input = document.getElementById('arch-q');
  const box = document.getElementById('arch-results');
  const table = document.getElementById('arch-table');
  let index = null;
  function esc(s){return String(s||'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));}
  async function load(){
    if(index) return index;
    try { const r = await fetch('../search.json'); index = await r.json(); }
    catch(e) { index = []; }
    return index;
  }
  async function run(){
    const q = input.value.trim().toLowerCase();
    if(!q){ box.innerHTML = ''; table.style.display = ''; return; }
    const data = await load();
    const hits = data.filter(d => {
      const hay = [d.date, d.lead, d.lead_body, d.term, (d.tags||[]).join(' '),
                   (d.sources||[]).join(' '), (d.titles||[]).join(' ')].join(' ').toLowerCase();
      return q.split(/\\s+/).every(tok => hay.includes(tok));
    });
    table.style.display = 'none';
    if(!hits.length){ box.innerHTML = '<p class="via">No editions match “' + esc(input.value) + '”.</p>'; return; }
    box.innerHTML = '<table class="tracker">' + hits.map(d =>
      '<tr><td class="dt"><a href="' + esc(d.url) + '">' + esc(d.date) + '</a></td>' +
      '<td><strong><a href="' + esc(d.url) + '">' + esc(d.lead) + '</a></strong>' +
      '<div class="via">' + esc((d.tags||[]).join(' · ')) + (d.term ? ' · ' + esc(d.term) : '') + '</div></td></tr>'
    ).join('') + '</table>';
  }
  input.addEventListener('input', run);
})();
</script>"""

    body = (
        f'{weekly_html}'
        '<h2 id="search">Search the archive</h2>'
        '<input type="search" id="arch-q" class="search-in" placeholder="Search headlines, Chinese terms, tags, or sources (e.g. EU-China, 十五五, Reuters)…">'
        '<div id="arch-results"></div>'
        f'<h2>All daily editions ({len(rows)})</h2>'
        f'<div class="tw"><table id="arch-table" class="tracker">{"".join(rows)}</table></div>'
        f'{search_js}'
    )
    page = standalone_shell(
        title="Chancery Brief — Archive",
        eyebrow="Beijing · Archive",
        subtitle="Past daily briefs, weekly syntheses, and full-text edition search",
        body_html=body,
        base="../",
        nav_html=nav,
    )
    (arch_dir / "index.html").write_text(page, encoding="utf-8")
    print("Wrote", arch_dir / "index.html")


def write_rss(outdir):
    """Build docs/feed.xml from the latest 14 daily editions (plus latest weekly digest)."""
    site_url = get_site_url()
    base_url = site_url.rstrip("/") + "/" if site_url else ""
    items = []
    for f in daily_json_files(reverse=True)[:14]:
        d = load_json(f)
        if not d:
            continue
        day = datetime.date.fromisoformat(d["date"])
        pub = format_datetime(datetime.datetime(day.year, day.month, day.day, 6, 30, tzinfo=BJT))
        link = f"{base_url}archive/{d['date']}.html"
        lead = (d.get("flash") or [{}])[0].get("title", "Daily brief")
        bullets = "".join(
            f"<li><b>{e(x.get('title'))}</b>: {e(x.get('body'))}</li>"
            for x in (d.get("flash") or [])[:5]
        )
        term = d.get("term_of_day") or {}
        if term.get("zh"):
            bullets += f"<li><b>Phrase to watch:</b> {e(term['zh'])} ({e(term.get('pinyin', ''))}) — {e(term.get('literal', ''))}</li>"
        desc = html.escape(f"<ul>{bullets}</ul>", quote=False)
        items.append(
            f"<item><title>{e(d['date'])} — {e(lead)}</title>"
            f"<link>{e(link)}</link><guid>{e(link)}</guid>"
            f"<pubDate>{pub}</pubDate><description>{desc}</description></item>"
        )
    wfiles = weekly_json_files(reverse=True)[:2]
    for wf in wfiles:
        w = load_json(wf)
        if not w:
            continue
        end = datetime.date.fromisoformat(w.get("week_end", wf.stem.replace("weekly-", "")))
        pub = format_datetime(datetime.datetime(end.year, end.month, end.day, 9, 0, tzinfo=BJT))
        link = f"{base_url}weekly.html#{end.isoformat()}"
        desc = html.escape(f"<p>{e(w.get('executive_summary', ''))}</p>", quote=False)
        items.append(
            f"<item><title>Week in Beijing ({e(end.isoformat())}) — {e(w.get('headline', ''))}</title>"
            f"<link>{e(link)}</link><guid>{e(link)}</guid>"
            f"<pubDate>{pub}</pubDate><description>{desc}</description></item>"
        )
    channel_link = base_url or "./"
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<rss version="2.0"><channel>'
        '<title>Chancery Brief — Beijing</title>'
        f'<link>{e(channel_link)}</link>'
        '<description>Daily political and economic brief on China for missions and policy readers.</description>'
        '<language>en</language>'
        + "".join(items) + "</channel></rss>"
    )
    (outdir / "feed.xml").write_text(xml, encoding="utf-8")
    print("Wrote", outdir / "feed.xml")


def rebuild_all_archive_pages(outdir, has_weekly):
    """Re-render all dated archive pages so prev/next navigation and templates stay in sync."""
    files = daily_json_files(reverse=False)  # oldest -> newest
    arch_dir = outdir / "archive"
    arch_dir.mkdir(parents=True, exist_ok=True)
    tracker = load_policy_tracker()
    for idx, p in enumerate(files):
        d = load_json(p)
        if not d:
            continue
        prev_d = files[idx - 1].stem if idx > 0 else None
        next_d = files[idx + 1].stem if idx + 1 < len(files) else None
        page = render(
            d, base="../", prev_date=prev_d, next_date=next_d,
            has_weekly=has_weekly, tracker_items=tracker,
            page_path=f"archive/{d['date']}.html",
        )
        (arch_dir / f"{d['date']}.html").write_text(page, encoding="utf-8")


def write_site(data, outdir, archive=False):
    outdir.mkdir(exist_ok=True)
    has_weekly = (outdir / "weekly.html").exists()
    dates = [p.stem for p in daily_json_files(reverse=False)]
    prev_date = None
    next_date = None
    if data["date"] in dates:
        i = dates.index(data["date"])
        prev_date = dates[i - 1] if i > 0 else None
        next_date = dates[i + 1] if i + 1 < len(dates) else None
    elif dates:
        prev_date = dates[-1]

    page = render(
        data, base="", prev_date=prev_date, next_date=next_date,
        has_weekly=has_weekly, page_path="index.html",
    )
    (outdir / "index.html").write_text(page, encoding="utf-8")
    (outdir / "newsletter.md").write_text(newsletter_md(data), encoding="utf-8")
    if archive:
        rebuild_all_archive_pages(outdir, has_weekly=has_weekly)
        write_search_index(outdir)
        write_archive_index(outdir)
        write_rss(outdir)
    print("Wrote", outdir / "index.html")


def save(data):
    d = ROOT / "data"
    d.mkdir(exist_ok=True)
    txt = json.dumps(data, indent=2, ensure_ascii=False)
    (d / "latest.json").write_text(txt, encoding="utf-8")
    (d / f"{data['date']}.json").write_text(txt, encoding="utf-8")


def build_weekly(outdir):
    weekly = fetch_weekly()
    if not weekly:
        return
    d = ROOT / "data"
    d.mkdir(exist_ok=True)
    (d / f"weekly-{weekly['week_end']}.json").write_text(
        json.dumps(weekly, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    write_weekly_html(weekly, outdir)
    # Refresh nav/archive/RSS so Weekly links appear immediately.
    latest = load_json(d / "latest.json")
    if latest:
        write_site(latest, outdir, archive=True)


def main():
    args = sys.argv[1:]
    if "--rebuild-site" in args:
        latest = load_json(ROOT / "data" / "latest.json")
        if not latest:
            raise RuntimeError("No data/latest.json found to rebuild from.")
        wfiles = weekly_json_files(reverse=True)
        if wfiles:
            w = load_json(wfiles[0])
            if w:
                write_weekly_html(w, ROOT / "docs")
        write_site(latest, ROOT / "docs", archive=True)
        return
    if "--weekly" in args:
        build_weekly(ROOT / "docs")
        return
    if "--publish" in args:
        data = load_json(ROOT / "data" / "latest.json")
        if not data:
            raise RuntimeError("No saved draft found in data/latest.json.")
        write_site(data, ROOT / "docs", archive=True)
        return

    current = now_bjt()
    today = current.date().isoformat()
    if "--force" not in args and "--draft" not in args and (ROOT / "docs" / "archive" / f"{today}.html").exists():
        print(f"Today's brief ({today} BJT) already exists; nothing to do. Use --force to rebuild.")
        return

    data = fetch()
    save(data)
    if "--draft" in args:
        write_site(data, ROOT / "draft", archive=False)
        print("Review draft/index.html, then run: python build.py --publish")
    else:
        write_site(data, ROOT / "docs", archive=True)
        # Automatically synthesize Week in Beijing on Sunday or Monday (BJT) if not already built today.
        if current.weekday() in WEEKLY_WEEKDAYS and not (ROOT / "data" / f"weekly-{today}.json").exists():
            try:
                build_weekly(ROOT / "docs")
            except Exception as err:
                print(f"Weekly digest skipped due to error: {err}")


if __name__ == "__main__":
    main()
