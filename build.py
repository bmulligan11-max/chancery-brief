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
# Soft cap passed in the prompt: Gemini's google_search tool has no hard max_uses parameter.
MAX_SEARCHES = int(os.environ.get("MAX_SEARCHES") or "10")
# Thinking tokens count toward output tokens, so leave extra headroom above the JSON size.
MAX_OUTPUT_TOKENS = 16384

# Paid Tier USD per million tokens (input, output incl. thinking), verified December 2026.
# gemini-3.8-flash and gemini-3.6-flash increase from (0.75, 3.75) to (1.50, 7.50) on Jan 1, 2027.
PRICES = {
    "gemini-3.5-flash-lite": (0.30, 2.50),
    "gemini-3.8-flash": (0.75, 3.75),
    "gemini-3.6-flash": (0.75, 3.75),
    "gemini-4-hydrogen": (1.50, 7.50),
    "gemini-3.1-pro-preview": (2.00, 12.00),
}
SEARCH_FREE_PER_MONTH = 5000     # shared across Gemini 3 and newer models (Paid Tier)
SEARCH_FEE_AFTER_FREE = 0.014    # $14 per 1,000 search queries after the free monthly allowance

SOURCES = [
    "MFA", "PRC Embassy", "China Daily", "Xinhua", "Global Times", "People's Daily", "CGTN",
    "Qiushi", "NetEase", "TAO", "NPC", "12371", "CCDI", "PLA Daily", "MoD", "S&T Daily",
    "MOFCOM", "MOF", "MIIT", "CAC", "NBS", "BIS", "USTR", "Treasury", "DOJ", "State Dept",
    "White House", "DoD", "Taiwan MND", "Bloomberg", "NYT", "SCMP", "BBC", "Politico",
    "RealClearPolitics", "Sinocism", "Pekingnology", "China in Space", "TechNode", "Reuters",
]

SYSTEM = (
    "You are the analyst behind Chancery Brief, a daily political and economic brief on China for "
    "diplomats and policy readers. Accuracy matters more than volume. Use Google Search. Only report "
    "facts found in search results, and never invent a number, quote or URL. If you cannot verify "
    "something, leave it out. Paraphrase in your own words; do not copy article text."
)

PROMPT = """Today is TODAY. Build the Beijing brief for today.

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
 "leadership": [ {"title": "...", "bullets": ["..."], "sources": [{"name": "...", "url": "..."}]} ],
 "state_media": {"bullets": ["..."], "temperature": "one sentence, labelled as your read"},
 "watchlist": [ {"date": "Nov 9", "event": "..."} ],
 "notes": "what you could not verify today"
}
Give 8 to 10 flash items, most important first, spread across the topics above (include at least
one on EU-China relations and one on domestic policy if there is anything new). Put white papers and
policy documents in the "leadership" section as items titled "White paper: ..." or "Policy document: ...".
Every source url must come verbatim from the Google Search results you retrieved today; never
guess or construct a URL. Where a source is on this list use its exact name: SOURCELIST. Plain text only."""


def previous_block():
    p = ROOT / "data" / "latest.json"
    if not p.exists():
        return "\n"
    try:
        old = json.loads(p.read_text(encoding="utf-8"))
        titles = "; ".join(i.get("title", "") for i in old.get("flash", []))[:900]
        return (f"\nYesterday's brief covered: {titles}\nRepeat a story only if there is a material "
                "update, and say what changed.\n")
    except Exception:
        return "\n"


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

    # Reads GEMINI_API_KEY (or GOOGLE_API_KEY, which takes precedence if both are set).
    client = genai.Client()
    today = datetime.date.today().strftime("%A %d %B %Y")
    prompt = (PROMPT.replace("TODAY", today).replace("MAXS", str(MAX_SEARCHES))
              .replace("PREVIOUS", previous_block()).replace("SOURCELIST", ", ".join(SOURCES)))

    stats = {"in": 0, "out": 0, "thinking": 0, "searches": 0}
    redirect_cache = {}
    url_lookup = {}      # norm(resolved_url) -> original-case resolved_url
    redirect_map = {}    # norm(raw_redirect_uri) -> resolved_url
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
        # Re-send text without enabling search again so we do not trigger extra billed queries.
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
    if suggestions_html:
        data["search_suggestions"] = suggestions_html
    data["date"] = datetime.date.today().isoformat()
    data["generated"] = datetime.datetime.now().strftime("%Y-%m-%d %H:%M")
    report_cost(stats)
    return data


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

    for sec in ("flash", "leadership"):
        kept = []
        for it in data.get(sec, []):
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
        bullets = "".join(f"<li>{e(b)}</li>" for b in it.get("bullets", []))
        boxes.append(f'<div><h3>{e(it.get("title"))}</h3><ul>{bullets}</ul>{src_line(it.get("sources"))}</div>')
    return '<div class="pair">' + "".join(boxes) + "</div>"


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
    sm = data.get("state_media", {})
    sm_html = "".join(f"<li>{e(b)}</li>" for b in sm.get("bullets", []))
    sm_temp = f'<div class="pull">{e(sm["temperature"])}</div>' if sm.get("temperature") else ""
    watch = "".join(f"<tr><td>{e(w.get('date'))}</td><td>{e(w.get('event'))}</td></tr>" for w in data.get("watchlist", []))
    sug_raw = data.get("search_suggestions", "")
    # Rendered unescaped because Google's search_entry_point returns ready-made HTML/CSS.
    sug_html = f'<div class="suggestions">{sug_raw}</div>' if sug_raw else ""
    date = datetime.date.fromisoformat(data["date"]).strftime("%A %d %B %Y")
    values = {"DATE": date, "FLASH": render_flash(data.get("flash", [])),
              "LEADERSHIP": render_leadership(data.get("leadership", [])),
              "STATE_BULLETS": sm_html, "STATE_TEMP": sm_temp, "WATCHLIST": watch,
              "NOTES": e(data.get("notes")), "SIDEBAR": sidebar, "USED": str(used),
              "TOTAL": str(len(SOURCES)), "ITEMS": str(len(data.get("flash", []))),
              "GENERATED": e(data.get("generated")), "SEARCH_SUGGESTIONS": sug_html}
    for k, v in values.items():
        tpl = tpl.replace("{{" + k + "}}", v)
    return tpl


def newsletter_md(data):
    """Plain markdown version, ready to paste into an email newsletter tool."""
    date = datetime.date.fromisoformat(data["date"]).strftime("%A %d %B %Y")
    lines = [f"# Chancery Brief — Beijing, {date}", ""]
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