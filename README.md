# AI Job Finder

A bot that looks for jobs for you every day. It collects fresh postings from
**LinkedIn**, **company career sites** and **Adzuna**, throws out the obvious
misses for free, has **Claude** read every remaining posting and score it 0–10
against *your* profile, and sends the best ones to **Telegram** with an Excel
report attached.

It runs on **GitHub Actions** on a schedule, so there is no server to look
after. You only pay for the APIs you switch on, typically a few dollars a month.

```
🔎 Job digest · Mobile QA
Collected 212 → 31 in the report (Top: 6, Maybe: 9)

⭐️ Top
Senior Mobile QA Engineer
Acme Payments · score 9/10 · Remote · £65,000–£75,000/yr
👤 Jane Doe

QA Engineer (iOS / Android)
Example Travel · score 8/10 · Hybrid · £58,000–£68,000/yr
...
🟡 Maybe
...
📎 jobs_report.xlsx
```

Each job in the Excel report comes with Claude's one-line verdict, red flags
(too senior, office-only, below your salary floor, ...), work mode, salary and a
link. Two example profiles are included: a **Senior Mobile QA Engineer** and a
**UI/UX / Product Designer**, both in London. Copy one and make it yours.

---

## How it works

```
LinkedIn ─┐
Career    ├─► title gate ─► de-dup ─► Claude scores ─► office-location ─► Telegram digest
sites     │   (free)        (seen      each job 0-10    rule               + Excel report
Adzuna ───┘                 before?)   vs prompt.md
```

1. **Collect.** Each enabled source returns the last day or few of postings for
   your keywords and locations.
2. **Title gate (free).** A job is kept only if its title contains one of your
   `title_keep` words and none of your `title_reject` words. This throws out most
   of the noise before anything is paid for.
3. **De-dup.** The same role posted on several sites or for several cities
   becomes one job, and anything seen on an earlier run is skipped. The history
   lives in `profiles/<name>/jobs.db`.
4. **AI scoring.** Claude reads the full posting and returns a strict JSON
   verdict: is it the right kind of role at all, a 0–10 match score, a 0–10
   "focus" score of your choice (e.g. how mobile-focused, how good the product
   is), employment type, work mode, red flags and a one-line verdict. *Who you
   are and what you want* is written in plain English in `prompt.md`.
5. **Office-location rule.** Hybrid and on-site roles outside your `home_area`
   are kept but capped low. Remote roles are never affected.
6. **Deliver.** Scores 7–10 go to **Top**, 4–6 to **Maybe**, 0–3 to **Low**.
   The Telegram digest shows Top and Maybe; everything is in the Excel file.
   Each job is only ever sent once.

---

## What you need

| Service | What it's for | Needed? | Cost | GitHub secret(s) |
|---|---|---|---|---|
| [GitHub](https://github.com) | Runs the bot daily (Actions) and stores its memory | Yes | Free | – |
| [Anthropic](https://console.anthropic.com) | Claude reads and scores each job | Strongly recommended (without it jobs arrive unscored) | Pay as you go, about $0.001 per job with `claude-haiku-5-5` | `ANTHROPIC_API_KEY` |
| [Apify](https://apify.com) | LinkedIn jobs and company career sites (two scrapers) | Recommended | Free plan includes monthly credit; see [Costs](#costs) | `APIFY_API_TOKEN` |
| [Adzuna](https://developer.adzuna.com) | Job-board aggregator API | Optional | Free | `ADZUNA_APP_ID`, `ADZUNA_APP_KEY` |
| [Telegram](https://telegram.org) | The daily digest | Optional (without it, download the report from Actions) | Free | `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID` |

You need **at least one source** (Apify or Adzuna). Anything you leave out is
simply skipped.

---

## Quick start (on GitHub, nothing to install)

**1. Create your copy.** Click **Use this template → Create a new repository**
at the top of this page. Make it **Private**: the bot commits its history
(`jobs.db`, every job it has seen with its score) to your repo, and your
`prompt.md` describes you.

**2. Add your keys.** In your new repo go to **Settings → Secrets and variables
→ Actions → New repository secret** and add the secrets from the table above,
one by one, with exactly those names. [How to get each key](#getting-the-keys).

**3. Make a profile.** Open `profiles/example-qa/` or `profiles/example-designer/`
(whichever is closer to you) and edit, right on GitHub:
- `prompt.md`: who you are and what you want, in plain English. This matters
  most. See [Writing prompt.md](#writing-promptmd).
- `config.yaml`: your keywords, locations and salary floors. At the top, set
  `enabled: true`.

Want your own folder name instead (e.g. for several people)? Create
`profiles/<your-name>/config.yaml` and `prompt.md` with **Add file → Create new
file** and paste the example contents in.

**4. Run it.** Open the **Actions** tab (if GitHub asks, enable workflows),
pick **Job search → Run workflow**. In a few minutes you get the digest in
Telegram; the Excel report and logs are under the run's **Artifacts** either
way.

From then on it runs **every day at 07:00 UTC**. To change the time, edit the
`cron` line in `.github/workflows/run.yml` ([crontab.guru](https://crontab.guru)
helps).

---

## Getting the keys

### Anthropic (Claude) → `ANTHROPIC_API_KEY`
1. Sign up at [console.anthropic.com](https://console.anthropic.com).
2. **Billing**: add some prepaid credit (the minimum lasts months at this
   bot's usage).
3. **API keys → Create key**, copy it (it's shown once).

### Apify (LinkedIn + career sites) → `APIFY_API_TOKEN`
1. Sign up at [apify.com](https://apify.com) (free plan, no card needed).
2. **Settings → API & Integrations**, copy your **Personal API token**.

The bot calls two pay-per-result scrapers with your token; there is nothing to
install:
[LinkedIn Job Scraper](https://apify.com/cheap_scraper/linkedin-job-scraper)
(public job pages, no LinkedIn login) and
[Career Site Job Listing API](https://apify.com/fantastic-jobs/career-site-job-listing-api)
(jobs straight from employers' Greenhouse, Lever, Workable, ... pages).

### Adzuna → `ADZUNA_APP_ID` + `ADZUNA_APP_KEY`
Register at [developer.adzuna.com](https://developer.adzuna.com); your
**Application ID** and **Application Key** are on the dashboard.

### Telegram → `TELEGRAM_BOT_TOKEN` + `TELEGRAM_CHAT_ID`
1. In Telegram, open [@BotFather](https://t.me/BotFather), send `/newbot` and
   follow the steps. You get a token like `123456789:AAH...`.
2. Open your new bot and press **Start** (a bot can't message you first).
3. In a browser, open `https://api.telegram.org/bot<TOKEN>/getUpdates` (with your
   token) and find `"chat":{"id":123456789`. That number is your chat id.
   - For a **group**: add the bot to the group, write any message there, reload
     the link; group ids start with `-`.
   - For **several chats**: put them comma-separated, `111111111,222222222`.

---

## Writing prompt.md

`prompt.md` is the instruction Claude gets for every job. The examples have
these sections; rewrite the first ones about yourself and keep the rest:

- **CANDIDATE PROFILE**: your role, years of experience, strengths, gaps.
- **WANTS / DOES NOT WANT**: role types, seniority, remote or office,
  industries you love or avoid, dealbreakers.
- **EMPLOYMENT TYPE / WORK MODE / MONEY RULES**: how to read contract types,
  remote/hybrid and salary. These keep the model from inventing numbers; leave
  them unless you change country or currency.
- **SCORING**: what each JSON field means and what a 9 versus a 3 looks like
  for you. Concrete examples here help a lot.

Two technical rules:
- `{permanent_min_salary:,}`, `{preferred_min_salary:,}`,
  `{contract_min_day_rate}` and `{office_only_min_salary:,}` are filled in from
  the `analyzer` section of `config.yaml`. Any other literal `{` or `}` in the
  file must be doubled: `{{` `}}`.
- The field names in **SCORING** must match `analyzer.fields` in `config.yaml`
  (`role_gate` and `focus`), and the categories must match
  `analyzer.categories`.

Editing the prompt automatically invalidates cached scores, so the next run
re-scores with the new rules.

---

## config.yaml in short

Every setting is commented in [`profiles/example-qa/config.yaml`](profiles/example-qa/config.yaml).
The ones you'll most likely touch:

| Section | Key settings |
|---|---|
| `profile` | `label` (digest header), `enabled` |
| `fresh_days`, `timezone` | Age limit for jobs; your time zone |
| `home_area` | Where you can commute: `keywords` (substring, e.g. `london`), `places` (exact, e.g. boroughs), `max_score_outside` |
| `keywords` | `title_keep` / `title_reject` (the free title gate), `whole_word`, plus tag lists |
| `linkedin` | `keyword`, `locations`, `job_title_exclude` (free filter), `max_items`, `resume_keywords` + `resume_match_min_keywords` (free relevance check), `salary_currency` |
| `apify` | Career sites: `keywords`, `locations`, `countries`, `run_days`, `max_items` |
| `adzuna` | `country`, `queries`, `locations`, `title_only` |
| `analyzer` | `model` (any Claude model id; `temperature` only for models that accept it), salary floors, `fields`, `categories` |
| `telegram` | `chat_id_env`, `send_document` |
| `report` | `focus_column` (header for the focus score) |

**Several people.** Make one folder per person under `profiles/`. Each gets its
own history and report. To send each person their own digest, set
`telegram.chat_id_env: TELEGRAM_CHAT_ID_ALEX` in their config, add that secret,
and add a matching line to the `env:` block in `.github/workflows/run.yml`
(there is a commented example).

**Outside the UK.** Set `adzuna.country` (`us`, `de`, `fr`, `nl`, `pl`, `ca`,
`au`, ... see [Adzuna's docs](https://developer.adzuna.com/)), your
LinkedIn and career-site `locations`, `apify.countries`,
`linkedin.salary_currency`, your `home_area`, and rewrite the money rules in
`prompt.md` for your currency.

---

## Costs

Rough monthly figures for one profile running daily, at the prices at the time
of writing (check the linked pages for current ones):

| What | Typical | How to keep it down |
|---|---|---|
| GitHub Actions | $0 (a run takes a few minutes; private repos get 2,000 free minutes a month) | – |
| LinkedIn via Apify | ≈ $0.0007/job + $0.005/run, so at most ≈ $0.11/run with `max_items: 150` ≈ $3.4/month | `job_title_exclude`, fewer `keyword` × `locations`, lower `max_items` |
| Career sites via Apify | ≈ $0.012/job; 20 jobs twice a week ≈ $2/month | `run_days`, `max_items` (off in the examples) |
| Adzuna | $0 | – |
| Claude (`claude-haiku-5-5`) | 20–40 new jobs a day ≈ $1/month | `title_reject`, `resume_match_min_keywords` |
| Telegram | $0 | – |

Apify's free plan comes with a monthly usage credit ($5 at the time of
writing), which covers the LinkedIn scraper for one profile.

The **funnel** at the end of every run's log shows where jobs were cut:
collected → title gate → de-dup → analysed → reported, plus a per-keyword
breakdown for LinkedIn. Use it to tune keywords before spending more.

---

## Running it locally

Python 3.11+.

```bash
git clone https://github.com/<you>/<your-repo>.git && cd <your-repo>
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env        # fill in the keys you use

python -m jobbot --profile example-qa --check          # validates setup, costs nothing
python -m jobbot --profile example-qa --test-telegram  # sends a mock digest
python -m jobbot --profile example-qa                  # a real run
python -m unittest discover -s tests                   # offline tests
```

`--check` prints what is configured and what's missing, for example:

```
Profile 'example-qa' (Mobile QA)
  [ OK ] profile.enabled: true
Sources
  [ OK ] linkedin: 4 keyword(s) x 2 location(s), max 150 jobs/run
  [off ] apify (company career sites)
  [FAIL] adzuna: enabled, but ADZUNA_APP_ID / ADZUNA_APP_KEY are missing
...
```

A run writes `jobs_report.xlsx`, `jobs.db` and `logs/jobbot.log` into the
profile's folder (all git-ignored locally).

---

## Troubleshooting

- **The run is green but no Telegram message.** Nothing new since the last run
  (the bot doesn't send "nothing new"), or the Telegram secrets are missing:
  look for a `Telegram skipped` line in the log. `--test-telegram` checks
  delivery on its own.
- **"No enabled profiles"** in the log. Set `profile.enabled: true` in your
  `config.yaml`.
- **Jobs marked "Not analysed".** The Claude call failed: no credit, wrong key,
  or an outage. They're retried on the next run.
- **Good jobs land in Low.** Read their Verdict and Red flags columns. Usually
  `prompt.md` is too strict, or `home_area` doesn't cover the office location.
  Fix the prompt; cached scores are refreshed automatically.
- **The schedule stopped.** GitHub pauses scheduled workflows in public repos
  after 60 days without activity. The bot's daily commit normally prevents
  that; re-enable it in the Actions tab if needed.

---

## Project layout

```
jobbot/
├── main.py           # pipeline, funnel log, CLI (--profile, --check, --test-telegram)
├── config.py         # .env + profile config.yaml
├── sources/          # linkedin.py, apify.py (career sites), adzuna.py; base.py = interface
├── filters.py        # title gate + tags
├── storage.py        # SQLite: de-dup, analysis cache, sent ledger
├── analyzer.py       # Claude scoring (strict JSON) + office-location rule
├── location.py       # home_area matching
├── report.py         # Excel report
└── notifier.py       # Telegram digest
profiles/<name>/      # config.yaml + prompt.md (+ jobs.db, report, logs at runtime)
.github/workflows/    # run.yml (daily run), tests.yml (offline tests)
```

**Adding a source:** subclass `JobSource` in `jobbot/sources/`, map the results
onto the shared `Job` model, and register the class in
`jobbot/sources/__init__.py`. Filtering, de-dup, scoring and reporting need no
changes.

---

LinkedIn and career-site data come through third-party Apify scrapers; use them
in line with those sites' terms. MIT licensed, see [LICENSE](LICENSE).
