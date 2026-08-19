# AI Sales-Intelligence Enrichment (Phase 2 — v2 "consultant, not describer")

Turns your final Reoon data into **ready-to-send, CRO-focused campaign emails** —
either a **Google Sheet** (in place) or a **CSV**. The v2 redesign fixes the
"everything sounds generic" problem: instead of paraphrasing the CSV category, it
**visits the live website**, analyses the business like a technology consultant,
scores the opportunity, decides which services actually fit, writes one sharp
opening insight, and Python assembles the finished email.

```
website ─▶ RESEARCH live site ─▶ UNDERSTAND business ─▶ SCORE opportunity
        ─▶ DECIDE services (matrix) ─▶ WRITE one sharp insight ─▶ ASSEMBLE email
```

The AI's job is **not** to describe the site and **not** to write the whole
email — it identifies the best conversation to start and returns structured JSON.
Python turns that into consistent outreach (no signature; a **rotating "up to 10
complimentary development hours" offer lives in the P.S.**).

## Why v2 is different

| Old (v1) | New (v2) |
|---|---|
| Saw only the CSV row | **Fetches the homepage + about/services/pricing** |
| "I saw you sell bakery products" | Names the **business opportunity** ("room to turn traffic into orders") |
| Pitched one generic service | Leads with the best-fit service **and mentions the other relevant services**, chosen by a service-decision matrix + platform |
| A first line to paste | A **finished, human, CRO email** + subject — two clean columns |
| gpt-4o-mini | Strong **reasoning** model (this is analysis, not summarizing) |

## Files

- `ai_enrich_research.py` — **NEW.** Visits each site (requests + BeautifulSoup),
  extracts title/meta/H1s, nav, CTAs, forms/booking/cart, mobile & platform
  signals, and a copy excerpt. Returns a prompt-ready "research brief". Shallow
  and cheap (homepage + ≤2 inner pages); never raises.
- `ai_enrich_core.py` — the engine (normalize → research → prompt → LLM → columns
  → assembled email). The consultant prompt + service matrix live here.
- `ai_enrich_csv.py` — CSV in → enriched CSV out. **Best way to validate.**
- `ai_enrich_sheet.py` — enrich a Google Sheet in place.
- `ai_enrich_gui.py` — the point-and-click front end.

## What it writes — just **two columns**

The model does full consultant analysis + live site research **internally**, but
only two deliverable columns are written to your file:

| Column | Meaning |
|---|---|
| `ai_subject` | one strong, human subject line |
| **`ai_campaign_email`** | the finished campaign body, ready to paste/merge |

The email is assembled as: **greeting → personalized opening (the biggest
opportunity, not a description) → value paragraph that leads with the best-fit
service and also mentions the other relevant services → soft CTA → a rotating
trust-building P.S.** (the "up to 10 complimentary development hours" offer).
**No signature** is added — your sending tool appends yours.

**Rotating P.S.** — `PS_VARIANTS` in `ai_enrich_core.py` holds 8 versions of the
free-hours offer; the engine cycles a shuffled pool so no two emails in a run
carry the same P.S. Edit that list to change the wording or the number of hours.

Resume works off `ai_campaign_email` (a row that already has one is skipped, never
re-billed).

---

## Step 1 — Install deps & keys

```powershell
pip install -r requirements.txt
copy .env.example .env
```
Edit `.env`:
```ini
OPENAI_API_KEY=sk-....
OPENAI_MODEL=gpt-4o          # use the strongest reasoning model on your account
# AI_RESEARCH=1              # visit each live site (default on)
# AI_RESEARCH_PAGES=3
# AI_EMAIL_GREETING=Hi there,
```

## Step 2 — Validate FREE on a CSV first

```powershell
# offline dry-run — see the exact columns + assembled email on 5 rows, $0
python ai_enrich_csv.py final_reoon.csv preview.csv --mock --limit 5

# real run on a small batch (uses OPENAI_API_KEY + live research)
python ai_enrich_csv.py final_reoon.csv final_reoon_ai.csv --workers 8 --limit 25
```
Re-running skips rows already `ok` — you're never billed twice. Open the output
and read `ai_campaign_email` — that's what your sending tool merges.

> **Platform:** if your CSV has a `platform` (or `cms`/`technology`) column, it is
> treated as authoritative and the pitch is tailored to it (Squarespace →
> customization/CRO, Shopify → store/apps, WordPress → theme/plugin/WooCommerce).

## Step 3 — Google Sheets (one-time setup)

Same service-account setup as before (enable Sheets + Drive API, create a service
account, download `creds.json`, share the sheet with its `client_email` as
Editor). Then:
```powershell
python ai_enrich_sheet.py --sheet-url "<url>" -c creds.json --worksheet "Sheet1" --limit 50
```
It appends the `ai_*` columns and is resumable (rows already `ok` are skipped).

---

## Cost & speed

- **LLM:** ~$0.008–0.015/record on `gpt-4o` (bigger prompt/output than v1). Run
  high-value segments on the strong model; drop to `gpt-4o-mini` only if budget
  forces it (quality falls).
- **Research:** free, but adds ~1–3s/site of network time. Keep `--workers` at
  8–12 so you don't hammer sites or hit LLM rate limits. Turn off with
  `AI_RESEARCH=0` for a CSV-only run.

## Extending

- **Other providers** (Claude/Gemini): add a client class with a
  `complete_json(system, user)` method in `ai_enrich_core.py` — nothing else
  changes.
- **Tune the pitch:** edit `SERVICE_CATALOG` / `SERVICE_MATRIX` / `SYSTEM_PROMPT`
  in `ai_enrich_core.py`. **Change the email shape** in `assemble_email()`, and
  the P.S. wording / hours in `PS_VARIANTS`. The two-column output, I/O, and
  resume logic stay the same.
