"""Chancery Brief - daily build script (Gemini, built for low cost).

  python build.py            build today's brief and publish it to docs/
                             (skips if today's page already exists, so re-runs cost nothing)
  python build.py --force    rebuild even if today's page exists
  python build.py --draft    write to draft/ only so you can review it first
  python build.py --publish  publish the saved draft (no API cost)
"""
import datetime
import html
import json
import os
import pathlib
import re
import sys
import urllib.error
import urllib.parse
import urllib.request

ROOT = pathlib.Path(__file__).parent
MODEL = os.environ.get("GEMINI_MODEL") or "gemini-3.5-flash-lite"
POST_NAME = os.environ.get("BRIEF_POST") or "Beijing"
# Soft cap passed in the prompt: Gemini's google_search tool has no hard max_uses parameter.
MAX_SEARCHES = int(os.environ.get("MAX_SEARCHES") or "10")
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

CN_SOURCES = {
    "mfa", "prc embassy", "china daily", "xinhua", "global times", "people's daily", "cgtn",
    "qiushi", "netease", "tao", "npc", "12371", "ccdi", "pla daily", "mod", "s&t daily",
    "mofcom", "mof", "miit", "cac", "nbs", "china in space", "technode",
}
US_SOURCES = {
    "bis", "ustr", "treasury", "doj", "state dept", "white house", "dod", "bloomberg",
    "nyt", "politico", "realclearpolitics",
}

SYSTEM = (
    "You are the analyst behind Chancery Brief, a daily political and economic brief on China for "
    "diplomats and policy readers. Accuracy matters more than volume. Use Google Search. Only report "
    "facts found in search results, and never invent a number, quote or URL. If you cannot verify "
    "something, leave it out. Paraphrase in your own words; do not copy article text."
)

PROMPT = """Today is TODAY. Build the POST brief for today.

Aim for at most MAXS distinct Google searches, chosen to cover: PRC leadership and MFA briefings;
foreign policy (China's positions and diplomacy worldwide, including the Global South, Russia, the
Middle East and the Asia-Pacific); domestic policy (State Council, NPC Standing Committee, Party
meetings, regulation, the Five-Year Plan, property, employment and social policy); EU-China
relations (trade, tariffs, Brussels and member-state visits, summits, investment and export-control
disputes); white papers and other major policy documents published by the State Council Information
Office or ministries (say when one was published, its title and its main points); US-China trade,
export controls and sanctions (BIS, USTR, Treasury, MOFCOM); technology and AI policy; Chinese
commercial space; the economy; Taiwan and regional security; APEC and other diplomacy. Prefer
official sources and wire services, and items from the last 4 days; a white paper or policy
document may be older, but label it as background and give its publication date.
PREVIOUS
Reply with ONLY a JSON object, no markdown fences or commentary, in this shape:
{
 "flash": [ {"level": "high|moderate|routine", "title": "...", "body": "2-3 sentences",
             "tags": ["..."], "sources": [{"name": "Reuters", "url": "https://..."}]} ],
 "leadership": [ {"title": "...", "tier": "psc|key|doc", "location": "...", "date": "...",
                  "bullets": ["..."], "sources": [{"name": "...", "url": "..."}]} ],
 "state_media": {"bullets": ["..."], "temperature": "one sentence, labelled as your read",
                 "narratives": [{"title": "...", "detail": "..."}]},
 "posture": {"temperature": "...", "positions": [{"title": "...", "detail": "..."}]},
 "cn_portals": [ {"org": "MOFCOM", "title": "...", "date": "YYYY-MM-DD", "url": "https://..."} ],
 "us_statements": [ {"org": "State Dept", "title": "...", "date": "YYYY-MM-DD", "signal": "RELEVANT|ROUTINE", "url": "https://..."} ],
 "western_monitor": [ {"source": "Bloomberg", "desk": "Markets", "title": "...", "date": "YYYY-MM-DD", "url": "https://..."} ],
 "markets": [ {"name": "SSE Composite", "value": "3,583.72", "delta": 0.14} ],
 "watchlist": [ {"date": "Nov 9", "event": "..."} ],
 "notes": "what you could not verify today"
}
Give 8 to 10 flash items, most important first, spread across the topics above (include at least
one on EU-China relations and one on domestic policy if there is anything new). Put white papers and
policy documents in the "leadership" section as items titled "White paper: ..." or "Policy document: ..."
with tier "doc". Include concise verified items for cn_portals, us_statements, western_monitor,
and markets (omit any market/portal row you cannot verify from search results).
Every source url must come verbatim from the Google Search results you retrieved today; never
guess or construct a URL. Where a source is on this list use its exact name: SOURCELIST. Plain text only."""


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
    titles = "; ".join(i.get("title", "") for i in old.get("flash", []))[:900]
    if not titles:
        return "\n"
    return (f"\nYesterday's brief covered: {titles}\nRepeat a story only if there is a material "
            "update, and say what changed.\n")


def merge_watchlist(new_items, old_items, today_iso):
    """Carry forward unelapsed watchlist entries while letting today's items win on duplicates."""
    merged = []
    seen = set()
    for item in (new_items or []) + (old_items or []):
        date_str = str(item.get("date", "")).strip()
        event_str = str(item.get("event", "")).strip()
        if not event_str:
            continue
        key = re.sub(r"\W+", " ", f"{date_str} {event_str}".lower()).strip()
        if key in seen:
            continue
        seen.add(key)
        merged.append({"date": date_str or today_iso, "event": event_str})
    return merged[:20]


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


def fetch():
    from google import genai
    from google.genai import types

    client = genai.Client()
    today_dt = datetime.date.today()
    today = today_dt.strftime("%A %d %B %Y")
    old = previous_data()
    prompt = (
        PROMPT.replace("TODAY", today)
        .replace("POST", POST_NAME)
        .replace("MAXS", str(MAX_SEARCHES))
        .replace("PREVIOUS", previous_block(old))
        .replace("SOURCELIST", ", ".join(SOURCES))
    )

    stats = {"in": 0, "out": 0, "thinking": 0, "searches": 0}
    redirect_cache = {}
    url_lookup = {}
    redirect_map = {}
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
            return
        gm = getattr(cands[0], "grounding_metadata", None)
        if not gm:
            return
        queries = getattr(gm, "web_search_queries", None) or []
        stats["searches"] += len(queries)
        for ch in getattr(gm, "grounding_chunks", None) or []:
            web = getattr(ch, "web", None)
            raw_uri = getattr(web, "uri", None) if web else None
            if not raw_uri:
                continue
            final_uri = resolve_redirect(raw_uri, cache=redirect_cache)
            redirect_map[norm(raw_uri)] = final_uri
            url_lookup[norm(final_uri)] = final_uri
        sep = getattr(gm, "search_entry_point", None)
        if sep and getattr(sep, "rendered_content", None):
            suggestions_html = sep.rendered_content

    def finish_of(r):
        cands = getattr(r, "candidates", None) or []
        return getattr(cands[0], "finish_reason", None) if cands else None

    search_config = types.GenerateContentConfig(
        system_instruction=SYSTEM,
        max_output_tokens=MAX_OUTPUT_TOKENS,
        tools=[types.Tool(google_search=types.GoogleSearch())],
        response_mime_type="application/json",
    )
    r = client.models.generate_content(model=MODEL, contents=prompt, config=search_config)
    record_usage(r)
    record_grounding(r)
    text = r.text or ""
    print(f"First reply: finish_reason={finish_of(r)}, {len(text)} characters of text.")

    data = None
    try:
        data = parse(text)
    except ValueError:
        pass

    if not data or not data.get("flash"):
        print("No usable dispatches in the first reply; asking for the JSON again. Reply began:",
              repr(text[:300]))
        retry_config = types.GenerateContentConfig(
            system_instruction=SYSTEM,
            max_output_tokens=MAX_OUTPUT_TOKENS,
            response_mime_type="application/json",
        )
        contents = [
            types.Content(role="user", parts=[types.Part.from_text(text=prompt)]),
            types.Content(role="model", parts=[types.Part.from_text(text=text or "(empty reply)")]),
            types.Content(
                role="user",
                parts=[types.Part.from_text(
                    text="Using the search results you already found, reply now with only the "
                         "JSON object described above, with 8 to 10 flash items."
                )],
            ),
        ]
        r2 = client.models.generate_content(model=MODEL, contents=contents, config=retry_config)
        record_usage(r2)
        text = r2.text or ""
        print(f"Second reply: finish_reason={finish_of(r2)}, {len(text)} characters of text.")
        data = parse(text)

    print(f"Retrieved {len(url_lookup)} distinct pages; model proposed "
          f"{len(data.get('flash', []))} dispatches.")
    data = sanitize(data, url_lookup, redirect_map, redirect_cache)
    data["watchlist"] = merge_watchlist(data.get("watchlist"), old.get("watchlist"), today_dt.isoformat())
    data["source_health"] = compute_source_health(data, len(url_lookup))
    if suggestions_html:
        data["search_suggestions"] = suggestions_html
    data["post"] = POST_NAME
    data["date"] = today_dt.isoformat()
    data["generated"] = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    data["meta"] = {
        "model": MODEL,
        "retrieved_pages": len(url_lookup),
        "searches": stats["searches"],
        "tokens_in": stats["in"],
        "tokens_out": stats["out"],
        "tokens_thinking": stats["thinking"],
    }
    report_cost(stats)
    return data


def compute_source_health(data, retrieved_count):
    counts = {}
    for sec in ("flash", "leadership"):
        for it in data.get(sec, []):
            for s in it.get("sources", []):
                name = str(s.get("name", "")).strip()
                if name:
                    counts[name] = counts.get(name, 0) + 1
    for row in data.get("cn_portals", []):
        name = str(row.get("org", "")).strip()
        if name:
            counts[name] = counts.get(name, 0) + 1
    for row in data.get("us_statements", []):
        name = str(row.get("org", "")).strip()
        if name:
            counts[name] = counts.get(name, 0) + 1
    for row in data.get("western_monitor", []):
        name = str(row.get("source", "")).strip()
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
    if model in ("gemini-3.8-flash", "gemini-3.6-flash") and datetime.date.today() >= datetime.date(2027, 1, 1):
        return (1.50, 7.50)
    return PRICES.get(model, (None, None))


def report_cost(s):
    pin, pout = model_prices(MODEL)
    billed_out = s["out"] + s["thinking"]
    msg = (f"Usage ({MODEL}): {s['in']} in / {s['out']} out / {s['thinking']} thinking tokens, "
           f"{s['searches']} surfaced search queries (billed count can be higher; check Cloud Billing).")
    if pin is not None:
        tok_cost = s["in"] / 1e6 * pin + billed_out / 1e6 * pout
        over_cost = s["searches"] * SEARCH_FEE_AFTER_FREE
        msg += (f" Token cost ~${tok_cost:.4f}. Search cost $0 while inside the "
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
            cleaned = clean_url(s.get("url", ""), title)
            if cleaned:
                s["url"] = cleaned
                out.append(s)
        return out

    for sec in ("flash", "leadership"):
        kept = []
        for it in data.get(sec, []):
            it["sources"] = clean(it.get("sources"), it.get("title", ""))
            if it["sources"]:
                kept.append(it)
        data[sec] = kept

    for sec in ("cn_portals", "us_statements", "western_monitor"):
        cleaned_rows = []
        for row in data.get(sec, []):
            title = str(row.get("title", "")).strip()
            if not title:
                continue
            url = clean_url(row.get("url", ""), title)
            if url:
                row["url"] = url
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


def src_line(sources):
    out = []
    for s in sources or []:
        url = str(s.get("url", ""))
        name = e(s.get("name", "source"))
        out.append(f'<a href="{e(url)}" rel="noopener noreferrer" target="_blank">{name}</a>' if url.startswith("http") else name)
    return '<div class="via">' + " · ".join(out) + "</div>" if out else ""


def render_flash(items):
    pri = {"high": "Priority", "moderate": "Notable"}
    out = []
    for i, it in enumerate(items, 1):
        lvl = str(it.get("level", "")).lower()
        label = pri.get(lvl, "Background")
        tags = " · ".join(e(t) for t in it.get("tags", []))
        cls = ("item lead " if i == 1 else "item ") + (lvl if lvl in pri else "bg")
        kick = label + (" · " + tags if tags else "")
        out.append(f'<article class="{cls}"><div class="no">{i:02d}</div><div><p class="kicker">{kick}</p>'
                   f'<h3>{e(it.get("title"))}</h3><p>{e(it.get("body"))}</p>{src_line(it.get("sources"))}</div></article>')
    return "".join(out)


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
            d_num = float(delta)
            d_cls = "up" if d_num > 0 else ("down" if d_num < 0 else "flat")
            arrow = "▲" if d_num > 0 else ("▼" if d_num < 0 else "•")
            d_html = f'<span class="delta {d_cls}">{arrow} {abs(d_num):.2f}%</span>'
        except (TypeError, ValueError):
            d_html = ""
        tiles.append(f'<div class="mkt"><span class="mkt-name">{name}</span><span class="mkt-val">{val}</span>{d_html}</div>')
    return '<div class="mkt-grid">' + "".join(tiles) + "</div>"


def render_monitors(data):
    cn_rows = []
    for r in data.get("cn_portals", []):
        title = f'<a href="{e(r["url"])}" rel="noopener noreferrer" target="_blank">{e(r["title"])}</a>' if r.get("url") else e(r.get("title"))
        cn_rows.append(f'<tr><td>{e(r.get("org"))}</td><td>{title}</td><td>{e(r.get("date"))}</td></tr>')
    us_rows = []
    for r in data.get("us_statements", []):
        sig = e(r.get("signal") or "")
        badge = f' <span class="sig">{sig}</span>' if sig else ""
        title = f'<a href="{e(r["url"])}" rel="noopener noreferrer" target="_blank">{e(r["title"])}</a>' if r.get("url") else e(r.get("title"))
        us_rows.append(f'<tr><td>{e(r.get("org"))}</td><td>{title}{badge}</td><td>{e(r.get("date"))}</td></tr>')
    west_rows = []
    for r in data.get("western_monitor", []):
        desk = e(r.get("desk") or "")
        title = f'<a href="{e(r["url"])}" rel="noopener noreferrer" target="_blank">{e(r["title"])}</a>' if r.get("url") else e(r.get("title"))
        west_rows.append(f'<tr><td>{e(r.get("source"))}</td><td>{title} <span class="desk">{desk}</span></td><td>{e(r.get("date"))}</td></tr>')

    cn_html = f'<div class="tw"><table class="feed">{"".join(cn_rows)}</table></div>' if cn_rows else '<p class="empty">No CN portal items in this window.</p>'
    us_html = f'<div class="tw"><table class="feed">{"".join(us_rows)}</table></div>' if us_rows else '<p class="empty">No US official statements in this window.</p>'
    west_html = f'<div class="tw"><table class="feed">{"".join(west_rows)}</table></div>' if west_rows else '<p class="empty">No Western media monitor items in this window.</p>'

    posture = data.get("posture") or {}
    pos_items = "".join(
        f'<li><strong>{e(p.get("title"))}</strong> — {e(p.get("detail"))}</li>'
        for p in posture.get("positions", []) if p.get("title") or p.get("detail")
    )
    posture_temp = f'<div class="pull">{e(posture["temperature"])}</div>' if posture.get("temperature") else ""
    posture_html = f'{posture_temp}<ul>{pos_items}</ul>' if (posture_temp or pos_items) else ""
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
    cited = " ".join(s.get("name", "") for sec in ("flash", "leadership") for it in data.get(sec, [])
                     for s in it.get("sources", [])).lower()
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
    sm = data.get("state_media", {})
    sm_html = "".join(f"<li>{e(b)}</li>" for b in sm.get("bullets", []))
    sm_temp = f'<div class="pull">{e(sm["temperature"])}</div>' if sm.get("temperature") else ""
    narr_items = "".join(
        f'<li><strong>{e(n.get("title"))}</strong> — {e(n.get("detail"))}</li>'
        for n in sm.get("narratives", []) if n.get("title") or n.get("detail")
    )
    sm_narr = f'<ul class="narratives">{narr_items}</ul>' if narr_items else ""

    cn_html, us_html, west_html, posture_html = render_monitors(data)
    watch = "".join(f"<tr><td>{e(w.get('date'))}</td><td>{e(w.get('event'))}</td></tr>" for w in data.get("watchlist", []))
    sug_raw = data.get("search_suggestions", "")
    sug_html = f'<div class="suggestions">{sug_raw}</div>' if sug_raw else ""

    date_iso = data.get("date") or datetime.date.today().isoformat()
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
        "SEARCH_SUGGESTIONS": sug_html,
    }
    for k, v in values.items():
        tpl = tpl.replace("{{" + k + "}}", v)
    return tpl


def newsletter_md(data):
    """Plain markdown version, ready to paste into an email newsletter tool."""
    date = datetime.date.fromisoformat(data["date"]).strftime("%A %d %B %Y")
    lines = [f"# Chancery Brief — {data.get('post', POST_NAME)}, {date}", ""]
    for i, it in enumerate(data.get("flash", []), 1):
        links = ", ".join(f"[{s.get('name', 'source')}]({s['url']})" for s in it.get("sources", []))
        lines += [f"**{i}. {it.get('title', '')}**", it.get("body", ""), f"Sources: {links}", ""]
    if data.get("watchlist"):
        lines += ["## Calendar ahead", ""] + [f"- **{w.get('date')}**: {w.get('event')}" for w in data["watchlist"]] + [""]
    lines.append("_AI-generated and published without human review; verify critical items at the source._")
    return "\n".join(lines)


def write_site(data, outdir, archive=False):
    outdir.mkdir(exist_ok=True)
    page = render(data)
    (outdir / "index.html").write_text(page, encoding="utf-8")
    (outdir / "newsletter.md").write_text(newsletter_md(data), encoding="utf-8")
    if archive:
        (outdir / "archive").mkdir(exist_ok=True)
        (outdir / "archive" / f"{data['date']}.html").write_text(page, encoding="utf-8")
    print("Wrote", outdir / "index.html")


def save(data):
    d = ROOT / "data"
    d.mkdir(exist_ok=True)
    txt = json.dumps(data, indent=2, ensure_ascii=False)
    (d / "latest.json").write_text(txt, encoding="utf-8")
    (d / f"{data['date']}.json").write_text(txt, encoding="utf-8")


def main():
    args = sys.argv[1:]
    if "--publish" in args:
        data = json.loads((ROOT / "data" / "latest.json").read_text(encoding="utf-8"))
        write_site(data, ROOT / "docs", archive=True)
        return
    today = datetime.date.today().isoformat()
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