# Chancery Brief — weekday China brief

Chancery Brief (https://chancerybrief.org/) is a political and economic brief
on China for missions and policy readers, published **Monday to Friday by
06:30 Beijing time**.

Files: `build.py` (the build script), `template.html` (page design),
`requirements.txt`, `.github/workflows/daily.yml` (the schedule), `docs/`
(the GitHub Pages site) and `data/` (one JSON file per edition).

## How it runs

- GitHub Actions runs `build.py` at 22:30 UTC Sunday–Thursday
  (= 06:30 Beijing, Monday–Friday), or manually via
  Actions → "Daily Chancery Brief" → Run workflow (`force` rebuilds today).
- The build uses **Gemini** (`gemini-3.5-flash-lite` by default, with a
  fallback model): seven section-specific grounded Google Search research
  calls (leadership/documents, domestic policy/economy, foreign/EU/US-China,
  Taiwan/PLA/security, tech/AI/industry, state-media tone, monitors/calendar),
  each with its own sources, quotas and Chinese-language queries, merged and
  deduplicated, then structured JSON formatting from those notes only. A
  failed section is noted in Method & gaps and never kills the edition.
  Editions target 12-15 dispatches (with what-changed/so-what/watch-next),
  a Flash Traffic severity strip, a standing PRC leadership tracker
  (`docs/leadership.html`), and an FX strip from ECB reference rates via
  Frankfurter (no key; index quotes only when verified in research).
- It writes `docs/index.html`, a dated copy in `docs/archive/`,
  `docs/newsletter.md` (email-ready markdown), `docs/feed.xml` (RSS),
  `docs/archive/index.html`, `docs/sitemap.xml`, `docs/robots.txt`,
  `docs/about.html`, `docs/404.html`, `docs/search.json`, and commits
  `docs/` + `data/` back to `main`; GitHub Pages serves `docs/`.
- Cited links that were not actually retrieved are stripped, unsourced items
  are dropped, and the build refuses to publish with fewer than three
  verified dispatches (the previous edition stays live).
- If a scheduled run fails, the workflow opens a GitHub issue.
- Re-runs skip quietly if today's edition already exists, so they cost nothing.

## Setup

1. Add the `GEMINI_API_KEY` secret (Settings → Secrets and variables →
   Actions). Optional variables: `GEMINI_MODEL`, `GEMINI_WEEKLY_MODEL`,
   `MAX_SEARCHES` (searches per section, default 6), `SITE_URL` (defaults to `https://chancerybrief.org`).
2. Settings → Pages: deploy from branch `main`, folder `/docs`, custom
   domain `chancerybrief.org` (see `docs/CNAME`).

## Local use

```bash
pip install -r requirements.txt
GEMINI_API_KEY=... python build.py           # build + publish to docs/
python build.py --force                      # rebuild today
python build.py --draft                      # write draft/ for review
python build.py --publish                    # publish saved draft (no API cost)
```

## Email sending (Buttondown)

The subscribe form on the site posts to Buttondown
(https://buttondown.com/chancerybrief). Sending each edition is handled by
`send_newsletter.py`, which posts `docs/newsletter.md` to the Buttondown API.
It does nothing unless `BUTTONDOWN_API_KEY` is set, and creates a **draft**
unless `BUTTONDOWN_SEND=1`.

Owner steps to switch sending on:

1. In Buttondown: Settings → API, copy the API key. In GitHub: repo
   Settings → Secrets and variables → Actions → New repository secret,
   name `BUTTONDOWN_API_KEY`, paste the key. (Never commit the key.)
2. Paste this step into `.github/workflows/daily.yml`, after the
   "Publish" step (workflow files can only be edited by the owner):

```yaml
      - name: Email the brief via Buttondown
        env:
          BUTTONDOWN_API_KEY: ${{ secrets.BUTTONDOWN_API_KEY }}
          # Start with "0": creates a draft in Buttondown to check.
          # Change to "1" once the draft looks right, to send for real.
          BUTTONDOWN_SEND: "0"
        run: python send_newsletter.py
```


## Still to do (owner)

- (Done) Email subscriptions via Buttondown
  (https://buttondown.com/chancerybrief) — subscribe form is live on the
  site; see "Email sending" below for the two remaining owner steps.
- Public publisher identity / contact email for the About page
  (marked TODO in `docs/about.html`).
- Register the site with Google Search Console / Bing Webmaster Tools
  (sitemap: https://chancerybrief.org/sitemap.xml).

## Disclosure

The brief is AI-generated from the sources cited in each edition and is
published automatically without human review; verify consequential claims
against the linked sources.
