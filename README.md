# Lead Pipeline

A small toolkit that turns a raw list of Shopify/store websites into
campaign-ready, AI-personalized leads. Every step has a friendly window — you
don't need the command line.

## Start here (double-click)

**`Start Here.bat`** → opens the **Launcher**, a menu with one button per step.
Each tool opens in its own window; work top to bottom.

| Step | Tool | What it does |
|------|------|--------------|
| **A. Unattended** | `auto_pipeline_gui.py` | **Pick a folder and walk away.** Every CSV inside goes through the whole pipeline by itself. No further clicks, resumes after a restart. |
| **1. Verify** | `verifier_gui.py` | Clean the input CSV, check which sites are live, pre-filter emails (syntax / disposable / duplicates) so only good rows go to the paid tool (Reoon). |
| **+ Find emails** | `email_extractor_gui.py` | *Optional.* Crawl the sites of rows that had no email and fill in any address found. |
| **+ Extraction queue** | `extract_queue.py` | The same crawl, run **separately** from everything else. Unattended runs drop their no-email stores here; this drains the queue in its own process, at its own pace. |
| **2. AI enrichment** | `ai_enrich_gui.py` | Add `ai_*` personalization columns (subject lines, opening line, industry, platform, suggested services…) to your final Reoon data — **CSV or Google Sheet**. |
| **+ Split by category** | `split_by_category_gui.py` | Turn processed leads into one file per industry / category. |

---

## Unattended mode — a whole folder, no supervision

Pick a folder. Every CSV in it (**subfolders included**) is put through the
entire pipeline, one file after another, with nothing to click:

1. **clean** — expand emails, dedupe, drop government / military / education / research
2. **check** — which websites are alive (one call per unique domain, cache-aware)
3. **sort** — offline email pre-filter → `02_` / `03_` / `04_`
4. **queue** — hand the Active stores that had *no* email to the extraction
   queue, and move straight on to the next file

Each input file gets its own campaign folder under the output root — the same
layout the wizard produces, just made for you.

> **Crawling is no longer part of a run.** It used to be: step 4 crawled every
> no-email store before the next file was touched. Steps 1–3 are cheap — mostly
> cached lookups — while a crawl downloads real pages from tens of thousands of
> real sites. Bolted together, a folder that should take an hour took **two or
> three days**, with the Reoon-ready files finished on day one and stuck behind
> the crawl. And a crawl being told *"429 Too Many Requests"* needs to back off
> for a while, which inside the pipeline meant stopping everything.
>
> Step 4 now takes milliseconds. See
> [The extraction queue](#the-extraction-queue) — same output folder, same file
> names, just no longer in the way. `--extract` puts the old inline crawl back
> for one run if you ever want it.

**It is built to be left alone.**

- **Resumable.** Progress is saved after every file. Shut the machine down mid-run
  and the next start continues at the next unfinished file — nothing is redone.
- **Restart-proof.** Tick *"Carry on automatically after a Windows restart"* and
  a shortcut goes into your Startup folder; unfinished runs resume at logon.
  (Nothing can run while the PC is off — it continues the moment you're back.)
- **Paced.** A rest between files, **4 minutes by default**, so the machine stays
  usable and the network isn't hammered for hours. Set it to anything, or `0`.
- **Stop any time.** *"Stop after current file"* finishes the file in flight and
  exits cleanly; pressing Start again picks up from there.

Unlike the wizard, rows **without** an email are processed too — they're exactly
the ones the extractor can rescue, and the point of an unattended run is to end
up with addresses. (`--skip-no-email` to park them instead; `--no-queue` to keep
them in `04_` without queueing them.)

Duplicate addresses are removed **across the whole folder**, not just within one
file — the same address in two files is still one Reoon credit.

```powershell
python auto_pipeline.py "D:\leads"                 # start (or resume)
python auto_pipeline.py "D:\leads" --outdir "D:\out" --rest-minutes 5 --workers 15
python auto_pipeline.py --stop "D:\leads"          # stop after this file
python auto_pipeline.py --resume-all               # everything unfinished
```

### Is it actually running?

Three ways, and they check the **process**, not just a file that says "running":

```powershell
python auto_pipeline.py --status    # RUNNING / NOT RUNNING, + what it's doing
python auto_pipeline.py --watch     # the same, refreshed every 5s
python auto_pipeline.py --log       # the last 40 lines of the run's own log
```

The green dot at the top of the unattended window says the same thing live.

A run started with `pythonw` is detached and has no console, so **everything it
does is appended to `_auto_log.txt` in the output folder** — that file is the
ground truth for what happened while you were away. The window's *Open log*
button opens it.

`--status` believes the **process id**, not the state file. A run killed by a
power cut leaves `"running"` written on disk forever; only the pid check can
tell that apart from a run that is genuinely busy. Equally, a live process is
never reported dead just because it has been quiet — one step can legitimately
run for hours — and nothing that is alive is ever restarted on top of itself.

### Staying alive across a weekend

| | Fires when | Covers |
|---|---|---|
| `--install-autostart` | you **log in** | shutdown / restart |
| `--install-watchdog` | every 15 min | **sleep→wake**, crashes, a run that just stopped |

The Startup shortcut only runs at **logon**. A machine that sleeps and wakes
never logs in again, so nothing there fires — which is how a run can sit dead
all weekend. The watchdog is a scheduled task that checks on a timer and
restarts the run only if it is not going; while the run is alive it does
nothing. Use both.

```powershell
python auto_pipeline.py --install-autostart     # resume at logon
python auto_pipeline.py --install-watchdog      # …and check every 15 min
python auto_pipeline.py --install-watchdog 30   # …or every 30
python auto_pipeline.py --remove-watchdog
```

---

## Split by category / industry

Point it at a finished campaign folder (or any folder of CSVs) and get one file
per category, plus a `_Category_Summary.csv` counting them.

The column is detected for you — `Vertical` (BuiltWith), `categories`
(Storeleads) or `ai_industry` (AI enrichment). A row listing several categories
goes into each of them; `--first-only` files it under just the first.

```powershell
python split_by_category.py "D:\out\Camp\02_Active_Ready_For_Reoon"
python split_by_category.py leads.csv --column ai_industry --min-rows 50
```

*(You can also skip the menu and double-click **`Start AI Enrichment.bat`** to go
straight to Step 2.)*

---

## Step 1 — verify, in detail

**Just upload the file.** There is no data-source to pick: BuiltWith,
Storeleads and any file this pipeline made earlier all go through the same code.
Only two columns matter, and every file the pipeline writes starts with them:

| # | Column | How it is found |
|---|--------|-----------------|
| 1 | `website` | by name (`Root Domain`, `domain`, `website`, `url`, …), else **the first column** |
| 2 | `email` | by name (`Emails`, `email`, …), else the first column whose values really are addresses |

That is why the step is **re-runnable** — feed `01_Cleaned_With_Emails.csv`, or
an export with headers nobody has seen before, straight back in. If the wrong
column ever gets picked, type the right one into the *URL column* / *Email
column* boxes (blank = detect it).

**Government and institutional records are removed here.** Mailing a `.gov.in`,
`.mil` or `.ac.uk` address is a compliance problem, so those records are pulled
out at cleanup — before the with-email/no-email split — and can therefore never
reach the Reoon folders, the no-email file, or the email extractor.

| Removed (`campaign_eligible = NO`) | Examples |
|---|---|
| Government | `.gov.in` `.nic.in` `.gov` `.gov.uk` `.parliament.uk` `.nhs.uk` `.police.uk` `.gov.au` `.gc.ca` `.govt.nz` `.gov.za` `.gov.sg` `.gov.ie` `.europa.eu` … |
| Military | `.mil` `.mil.in` `.mil.nz` … |
| Education | `.edu` `.edu.in` `.ac.in` `.ac.uk` `.edu.au` `.edu.sg` `.edu.my` `.edu.cn` `.edu.br` `.edu.za` … |
| Research | `.res.in` and country research TLDs |
| Institutional | `.int` |
| Reserved | `example.com`, `localhost`, `test`, `invalid` … |
| No usable domain | blank / malformed website cell |

The **email address is checked too** — a shop on a `.com` whose contact address
is `@tourism.gov.in` is still a government address, and that is what you'd mail.

**What is NOT removed.** `.org` stays eligible — it belongs to plenty of real
businesses and trade associations. Nor are `.com .net .co .io .ai .biz .info
.in .co.in` or any other ordinary extension touched. And a company is never
dropped for a word in its name: *Academy Sports*, *Research Chemicals Ltd*,
*Institute of Beauty* and *Govinda Store* all sail through. A name that reads
like a public body (*"Ministry of…"*, *"Municipal Corporation"*) only marks the
row for **REVIEW** — it stays in the campaign.

Two extra files are written to `01_Cleaned_Input/`, so nothing is ever silently
lost: `01_Excluded_Records.csv` (everything removed, with the reason) and
`01_Review_Records.csv` (rows still in the campaign but worth a glance).

To add a country, add one line to the dictionaries at the top of
[domain_rules.py](domain_rules.py) — that is the only place these rules live.

```powershell
python domain_rules.py                       # try the classifier
python domain_rules.py mysite.co.in x.gov.in # …on your own domains
```

**Which columns survive:**

- **`01_Cleaned_Input/`** keeps **every column** of your file, just reordered
  (website first, email second). Nothing is thrown away here.
- **Everything after that** is trimmed to website + email + whichever of the
  ~40 useful columns your file happens to have (`KEEP_COLUMNS` in
  `websitechk.py`). A file with nothing but website + email works fine — it
  simply comes out with those two.

**Cleanup produces two files, in `01_Cleaned_Input/`:**

| File | What happens to it |
|------|--------------------|
| `01_Cleaned_With_Emails.csv` | **Processed now** — website check → email pre-filter → Reoon-ready. |
| `01_Cleaned_No_Emails.csv` | **Parked.** Not processed. After the run finishes you are asked whether to process it too — the default is **No**. You can also just re-upload this file later. |

**The campaign folder** (names all live in `pipeline_layout.py`):

```
00_Summary_Report.csv            stats for the run
01_Cleaned_Input/                cleanup output — ALL columns
    01_Cleaned_With_Emails.csv       processed now
    01_Cleaned_No_Emails.csv         parked
    01_Excluded_Records.csv          gov / military / edu / research
    01_Review_Records.csv            eligible, but worth a look
02_Active_Ready_For_Reoon/       SEND to Reoon
    active_ready_001.csv             from the verifier
    Extracted_Emails_Ready_For_Reoon.csv   from the email extractor
03_Inactive_Ready_For_Reoon/     inactive, valid email
04_Stores_Without_Email/         Active stores with no email (25k rows/file)
```

**Websites are checked once, ever.** Every unique domain is checked one time per
run (an export repeats the same domain on many rows), and the verdict is stored
in `domain_status_cache.sqlite3` next to the scripts. Any domain verified in a
previous campaign is answered from that file instead of the network. Step 2 shows
how many domains it skipped, and has buttons to **re-check inactive ones** or
**clear the cache** if you ever want a fresh look.

To force a periodic re-check, set **"Re-check if older than (days)"** — `0` means
never.

```powershell
# same thing without the GUI (columns are detected — no --source any more)
python websitechk.py leads.csv --workers 20
python websitechk.py leads.csv --include-no-email
python websitechk.py leads.csv --url-col "Root Domain"   # only if detection is wrong
python domain_cache.py --stats          # what's cached
python domain_cache.py --forget Dead    # re-check everything marked inactive
```

---

## The extraction queue

Crawling is separate from everything else now, and it has its own worker.

An unattended run finishes its three fast steps and **queues** each campaign's
`04_Stores_Without_Email/` folder. Nothing crawls during the run. Later — when
you choose, at whatever pace you choose — the queue runner works through it and
writes what it finds into the campaign's own `02_Active_Ready_For_Reoon/`, next
to the verifier's files, exactly as before. **Nothing downstream changes; only
the timing does.**

```powershell
python extract_queue.py list              # what is waiting, and how much
python extract_queue.py run --detach      # start crawling, in the background
python extract_queue.py status            # is it going, and how far
python extract_queue.py watch             # the same, refreshing
python extract_queue.py stop              # finish the file in flight, then exit
python extract_queue.py add "D:\campaign"  # queue a campaign by hand
python extract_queue.py add -r "D:\out"    # ...every campaign under a folder
python extract_queue.py --install-autostart   # drain the queue at every logon
```

`add -r` is how campaigns produced **before** the queue existed get crawled:
point it at the output root of a finished run and everything still without an
address goes on at once. Campaigns already extracted are skipped, so it is safe
to run over a whole drive.

**One exception, and it matters:** a campaign extracted *while the IP was being
rate-limited* has an output that only looks finished. Those runs recorded a
blocked site as a site with no address and ticked it off, so the sites are lost
inside the file. `add --redo` (works with `-r`) crawls such a campaign again
from scratch and replaces its extraction output:

```powershell
python extract_queue.py add -r --redo "D:\out"
```

One runner at a time, one campaign at a time — deliberately. The politeness
limits below are per-process, so a second runner would double the request rate
they exist to hold down.

### Not getting blocked

This is what "Too Many Requests" was about. Twenty workers, no pause between
requests, and a list where thousands of rows sit on **one platform** (Wix,
Square Online, Squarespace) — every store a different domain, all of them
behind the same edge. To that edge it is one client hammering it from one IP,
so it starts answering **429** and the run spends its time crawling block pages.

Three brakes now sit under every request (`crawler/throttle.py`):

- **Per host** — never two requests to the same hostname closer than a second
  apart; a host that answers 429 gets an exponential cooldown of its own, and
  its `Retry-After` is honoured.
- **Per platform** — the important one. The platform is recognised from the
  response headers (`x-wix-*`, `server: Pepyaka`, `Weebly`, `Squarespace`…),
  so when enough of them push back, **every** site on that platform is paused
  at once and the queue carries on with the rows that aren't affected. Generic
  servers (nginx, Apache, Cloudflare) are never treated as a platform — one 429
  must not pause half the internet.
- **Global** — 429s arriving from everywhere means the IP itself is throttled.
  Everything pauses briefly.

**A rate-limited site is never recorded as a site with no email.** It was never
read, so it is not written to the output and not checkpointed — it is crawled
again in a retry round, and anything still blocked at the end leaves the file
*unfinished* so the next pass picks up exactly those sites and nothing else.
A campaign in that state goes back on the queue with a cooldown.

Defaults are gentler than the old inline step: **6 workers, not 20**, one
request per host per second, 8 requests/second overall. Raise or lower them per
run:

```powershell
python extract_queue.py run --workers 4 --host-interval 2 --max-rps 4
```

Every knob also lives in `email-extractor-final-main/config.py` (the
`THROTTLE_*` block) and can be overridden by an environment variable of the same
name, e.g. `set THROTTLE_MAX_RPS=4`.

---

## The Email Extractor (optional step)

Crawls the sites in `04_Stores_Without_Email/` and fills in any address it finds.

**It creates no folder and leaves exactly one file.** What it finds is
Reoon-ready, so it goes straight into the campaign's
`02_Active_Ready_For_Reoon/` as **`Extracted_Emails_Ready_For_Reoon.csv`** —
no `05_`/`06_` folders, no `_extracted` working copy, no `_ready_for_reoon`
suffix stacked onto an already-long input name. Extract a loose CSV from
somewhere else and the result is written beside it instead.

(A *folder* batch has several inputs, so those get a number to tell them apart:
`Extracted_Emails_Ready_For_Reoon_001.csv`, `…_002.csv`.)

**Its columns are identical to `active_ready_001.csv`** — same fields, same
order — because both files sit in `02_` and go to Reoon together. Everything
your source data carried (Company, City, Status, `campaign_eligible` …) comes
through untouched, and the crawler's own `scrape_status` is dropped.

**What it visits: the homepage, then the contact page. That is all.**

- Header and footer are part of the homepage, so they cost no extra request.
- If the homepage has an address, it stops there — most sites are **one**
  download.
- Otherwise it follows the contact link the homepage shows, and only probes
  `/contact` and `/contact-us` blindly if there is no such link.
- about / team / careers / privacy / terms are **not** visited. No address on
  the homepage or contact page → the site is left empty and skipped.

**Nothing is guessed.** The old behaviour of inventing `info@`, `sales@`,
`contact@`, `hello@` and `support@` for every site that came up empty is gone —
those were five unverified rows per domain that you paid to validate. Every
address in the output was really found on the site.

### If a run is interrupted

Results are written as they go, and a `.checkpoint` records every site already
crawled, so a power cut, a reboot or a killed process loses nothing.

- The **Background jobs** panel shows anything left half-done, with a count.
- **↻ Resume unfinished jobs** restarts them; each continues from its own
  checkpoint, so no site is crawled twice.
- **Resume automatically after a Windows restart** puts a small `.cmd` in your
  Startup folder that does the same at every logon. (Nothing can run while the
  PC is off — the work continues once you log back in.)

```powershell
python email_extract_worker.py --list-unfinished     # what is half-done
python email_extract_worker.py --resume-unfinished   # restart all of it
python email_extract_worker.py --install-autostart   # do that at every logon
python email_extract_worker.py --remove-autostart
```

A folder that ends **rate-limited** is in the same boat: it keeps its
checkpoints on purpose, and running it again crawls only the sites that never
answered. Queued campaigns handle that by themselves.

---

## One-time setup

1. **Install dependencies** (once):
   ```powershell
   cd c:\python\websiteurl
   pip install -r requirements.txt
   ```
2. **Add your OpenAI key** (needed for Step 2 only):
   - In the Launcher (or the AI Enrichment window) click **Open .env**.
   - Replace `sk-your-openai-key-here` with your real key. Save.
   - The window shows **✓ OpenAI key detected** once it's set. `.env` is
     git-ignored, so your key is never committed.

---

## Step 2 — AI enrichment, in detail

Open it from the Launcher, or double-click **`Start AI Enrichment.bat`**.

Pick one of two sources at the top:

- **📄 CSV file** *(recommended, the default)* — choose your input CSV; it writes
  a new `..._ai_enriched.csv` next to it. Your original file is untouched.
- **🟩 Google Sheet** — enrich a sheet **in place** (the `ai_*` columns are added
  to the sheet). Needs the one-time Google setup below.

Options:
- **Test mode** — runs an offline mock model: **no API key, $0**. Use it first to
  preview exactly what columns you'll get.
- **Row limit** — set e.g. `20` for a small first real run before doing the whole
  file.
- **Model** — `gpt-4o-mini` (≈ **$25 / 100k rows**) or `gpt-4o` (better, pricier).

Before any paid run it shows an **estimated cost and asks you to confirm**. Runs
are **resumable** — rows already done (`ai_status = ok`) are skipped and never
billed twice, so you can stop and re-run any time.

### Google Sheet setup (only if you use that mode)

1. In <https://console.cloud.google.com/> create a project.
2. **APIs & Services → Library** → enable **Google Sheets API** and **Google
   Drive API**.
3. **Credentials → Create credentials → Service account**, then **Keys → Add key
   → JSON**. Save the file as **`creds.json`** next to these scripts.
4. Open the JSON, copy the `client_email`, and **Share** your sheet with that
   address as **Editor**.

Full detail is in [AI_ENRICHMENT_README.md](AI_ENRICHMENT_README.md).

---

## For the command line (optional)

The GUIs just drive these scripts, which still work directly:

```powershell
# preview 20 rows, free
python ai_enrich_csv.py in.csv out.csv --mock --limit 20
# real run
python ai_enrich_csv.py in.csv out.csv --workers 8
# google sheet
python ai_enrich_sheet.py --sheet-url "<url>" -c creds.json
```

## Files

- `launcher.py` — the main-menu hub.
- `ai_enrich_gui.py` — Step 2 GUI (CSV + Google Sheet).
- `ai_enrich_core.py` / `ai_enrich_csv.py` / `ai_enrich_sheet.py` — the engine
  and its two adapters (swap the model/provider in one place).
- `verifier_gui.py`, `email_extractor_gui.py` — Step 1 and the email extractor.
- `auto_pipeline.py` / `auto_pipeline_gui.py` — unattended folder runs
  (resume, pacing, restart-proofing). Steps 1-3 only; step 4 queues.
- `extract_queue.py` — the extraction queue and its runner. This is where
  crawling happens now, in its own process.
- `email_extract_core.py` — the crawl itself, shared by the queue, the worker
  and the GUI. Owns the rate-limit deferral and retry rounds.
- `email-extractor-final-main/crawler/throttle.py` — the politeness brakes:
  per host, per hosting platform, and per IP. Settings in that project's
  `config.py` (`THROTTLE_*`), overridable by environment variables.
- `pipeline_steps.py` — the three steps with no GUI attached. The wizard and the
  unattended runner both call these, so they cannot drift apart.
- `autostart.py` — the Startup-folder shortcut that resumes work at logon.
- `split_by_category.py` / `split_by_category_gui.py` — one file per industry.
- `websitechk.py` — cleanup + website checking. Column detection and the
  downstream `KEEP_COLUMNS` list live at the top of this file.
- `domain_rules.py` — which domains may never be mailed (government, military,
  education, research). One configurable dictionary per country.
- `pipeline_layout.py` — the campaign folder/file names, in one place.
- `domain_cache.py` — the "already verified" domain store (`--stats`, `--forget`,
  `--prune`, `--clear`).
- `.env` — your OpenAI key (git-ignored). `.env.example` is the template.
"# lead_generator" 
