# quiet-pipelines

**A watchdog that notices, from the outside, when an unattended automation has quietly stopped.**

## Why this exists

My YouTube automation ran on GitHub Actions for about six months with every run green and
zero videos published. An OAuth token had expired, the job caught the error and exited
cleanly, and nothing looked wrong until I checked the channel by hand.
quiet-pipelines checks whether the output actually appeared, not whether the job said it succeeded.

## What it watches

- **Outcome checks.** Did something new actually appear? Each check finds the newest output
  and compares its age with `max_age_hours`.

  | type | looks at |
  |---|---|
  | `youtube_latest_upload` | newest **public** video on a channel (OAuth token or API key) |
  | `rss_freshness` | newest item in an RSS/Atom feed |
  | `http_freshness` | an endpoint's own "updated" time (`Last-Modified`, a JSON field, or a regex) |
  | `repo_file_freshness` | last commit that touched a file (e.g. a registry your pipeline commits) |
  | `jsonl_rows` | the JSONL file each run writes: is it new, and does it hold about as many rows as usual? ([details](#row-counts-jsonl_rows)) |

- **Log inspection.**
  - When a check turns abnormal, it reads the newest failed run of the workflows you list.
    That includes failed earlier attempts of runs that were later re-run green.
  - It can also ask Claude for a diagnosis: one of `expired_or_auth`, `external_change`,
    `quota`, `code_bug` or `unknown`, with quoted evidence and steps for a human.
  - Low-confidence answers are forced to `unknown` in code, so a guess is never presented as a cause.
  - Separately, it scans the logs of **successful** runs for failures that were swallowed
    (`git push || true`, `continue-on-error`): HTTP 401/403, `invalid_grant`, `quotaExceeded`,
    tracebacks and the like.
- **Expiry ledger.**
  - You list everything that can expire: tokens, PATs, API keys, model names and free tiers.
    You record names and locations only, never values.
  - Items expiring within `warn_within_days`, or marked `expired` / `broken`, open one ledger Issue.
- **Issues without noise.**
  - Each problem gets one Issue, found again later by a hidden key.
  - While a problem lasts, the Issue gets at most one reminder comment per `repeat_comment_hours`.
  - When the check is healthy again, the Issue is **closed automatically**.

## What it cannot see

- **The content of the output.** It knows *that* a new video, post or file appeared, not
  whether it is right. A video that was published without its custom thumbnail looks
  healthy to quiet-pipelines. I had exactly that case, without anyone noticing.
  `jsonl_rows` goes one step further and counts rows, but a row with wrong data in it still
  counts as a row.
- **The whole of a huge log.** The diagnosis sends an excerpt of at most `max_log_chars`
  (60,000 by default): the error-like lines from the beginning plus the end of the log. If the
  real error sits in the middle of a 30 MB test log, the diagnosis will not see it, and it
  will answer `unknown`.
- Also out of reach:
  - A cause that lives in a *different* run, e.g. a job that timed out waiting for another CI run.
  - GitHub Actions itself not running, because the watchdog runs there too. Pair it with
    something outside, e.g. a local cron of `quiet-pipelines check`.

## In use

Running on my own pipelines since 2026-11-17: on its first run it opened two Issues (a channel
with no new video, and a model retiring on 11/30). After I migrated the model, the next run
closed the ledger Issue by itself.

## How accurate the diagnosis is

These are measured numbers, not claims.

| set | result |
|---|---|
| 3 real failures from my own pipelines | 3 of 3 classified correctly |
| 7 real failures from other people's public repositories | 3 correct, 1 partly correct, **0 wrong**, 3 answered `unknown` |

The first set, one line each:

- YouTube upload job, OAuth refresh token revoked (`invalid_grant`): `expired_or_auth`. Fixed by re-authorizing.
- Video job crashing at start because a config file was never committed: `code_bug`. Fixed by committing it.
- Analysis job whose `git push` and `gh secret set` got 403 from a PAT without enough permissions: `expired_or_auth`. Fixed by recreating the PAT.

These are the cases I looked at while building the prompt, so treat them as in-sample. The second set is the fairer measure.

About the second set:

- **How the correct answers were set:** for each case, from the commit that fixed it, written
  down before the diagnosis ran.
- **The "partly correct" case:** the steps matched the fix, but the category did not. The
  upstream API changed a field type, and the model called it `code_bug`. The prompt now says
  that a change in upstream data is `external_change`. Re-running that one case once with the
  new prompt gave `external_change` (medium confidence), with the same fix steps. That is one
  run of the case the rule was written for, so the table above keeps the original result.
- **Why the three `unknown`s:** each time the deciding evidence was not in the log excerpt.
  There was a log too large to fit, a cause in another run, and a tool that printed no details.
- **This set is biased toward easy cases.** Cases were only usable if a fixing commit made the
  correct answer clear, so clear-cut failures were favoured. For the same reason it contains
  **no expired-credential and no quota cases**: those are fixed by rotating a secret or
  waiting, which leaves no commit to compare against. Expect more `unknown` answers in
  real use than this table suggests.

## What you need

- **`GITHUB_TOKEN`:** the built-in token is enough, with these permissions:
  - `contents: read`
  - `actions: read` (to read run logs)
  - `issues: write` (to open, comment on and close Issues)

  No personal access token is needed, so the watchdog keeps working when the PAT you are
  watching expires.
- **`ANTHROPIC_API_KEY`:** only if you want the diagnosis. Without it, everything else works
  and Issues simply have no "likely cause" section.
- The secrets your checks reference (e.g. a YouTube OAuth token JSON). They are passed **by
  env var name only**.

## What happens to your logs

To diagnose a failure, quiet-pipelines sends **part of the failed job's log** to the
Anthropic API: the excerpt described above, together with the check result. Secrets are
masked twice before anything is sent:

1. **GitHub itself** replaces the values of registered secrets with `***` in run logs.
2. **quiet-pipelines** then masks again:
   - the exact values of every environment variable whose name looks secret (`*_TOKEN`,
     `*_KEY`, `*_SECRET`, …), including the string fields of JSON-valued secrets;
   - known token formats (GitHub, Anthropic, OpenAI, Google, AWS, Slack, Hugging Face, JWTs,
     private keys);
   - credentials in URLs, `Authorization` headers and `password=`-style assignments;
   - long mixed-case blobs.

The model's answer, and any error text, is masked again before it is written into an Issue.
Redaction is best effort, not a guarantee. If sending log text to an API is not acceptable
for you, set `diagnose.enabled: false`.

Cost is about $0.08 per diagnosis on `claude-sonnet-5-5` with a full 60,000-character
excerpt. A diagnosis runs only when an Issue opens or its category changes.

## Example setup

`quiet-pipelines.yml` in the repository you want to watch (full version:
[`examples/quiet-pipelines.yml`](examples/quiet-pipelines.yml)):

```yaml
version: 1
defaults:
  max_age_hours: 36                    # abnormal when the newest output is older than this
checks:
  - name: youtube-channel
    type: youtube_latest_upload
    auth: oauth
    token_json_env: YT_TOKEN_JSON      # env var holding the authorized-user token JSON
    expect_channel_name_contains: My Channel
    workflows: [daily_post.yml]        # where to look for failed runs
ledger:
  items:
    - id: github_pat
      kind: pat
      name: GitHub Secret GH_PAT
      expires: 2027-02-15
      check: GitHub > Settings > Developer settings > Personal access tokens
diagnose:
  model: claude-sonnet-5-5
```

`.github/workflows/quiet-pipelines.yml` ([`examples/workflow.yml`](examples/workflow.yml)):

```yaml
name: quiet-pipelines
on:
  schedule: [{cron: "17 */6 * * *"}]
  workflow_dispatch:
permissions: {contents: read, actions: read, issues: write}
jobs:
  watch:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - uses: hisatsuneharukiq5-spec/quiet-pipelines@v0.2.0
        env:
          YT_TOKEN_JSON: ${{ secrets.YT_TOKEN_JSON }}
        with:
          anthropic-api-key: ${{ secrets.ANTHROPIC_API_KEY }}   # optional
```

Start with a manual run with `dry-run: "true"`: it prints what it would do, opens no Issues
and calls no API.

Locally:

```bash
pip install .
quiet-pipelines validate      # check the config
quiet-pipelines check         # outcome checks only
quiet-pipelines ledger        # expiry ledger only
GITHUB_REPOSITORY=owner/repo GITHUB_TOKEN=... quiet-pipelines run --dry-run
```

## Row counts (`jsonl_rows`)

A job that writes a new JSONL file on every run can deliver its file on time and still have
written almost nothing into it. `jsonl_rows` counts the rows itself, one row per line that
parses as JSON, and compares each run with the median of the runs before it. It never reads
a number the job prints about itself.

```yaml
checks:
  - name: profiles-export
    type: jsonl_rows
    path: /data/exports/profiles/*.jsonl   # one new file per run (*.jsonl.gz works too)
    max_age_hours: 36                      # no new file for this long -> no_output
    window: 7                              # compare with the median of the last 7 runs
    min_ratio: 0.5                         # flag a run below half of that median (0 turns it off)
    # min_rows: 1                          # a floor in rows, for jobs that write only a handful
```

- **Always flagged:** a run with zero rows (unless `allow_zero: true`), and a file whose last
  line is not valid JSON, which usually means the job died while writing (category `bad_output`).
  A run below the line is `low_output`.
- **The line is set per job.** A share of the median suits a job that writes thousands of rows.
  For a job that writes a handful, the median is too jumpy for a share (half of 4 is 2), so set
  `min_ratio: 0` and a floor such as `min_rows: 1`. The median is used once `min_history`
  runs (3 by default) are on record.
- **No calendar of days off.** A quiet weekend or holiday only gets flagged if it falls below
  the line, and a few quiet days barely move a median. If your quiet days write less than half
  of a normal day, lower `min_ratio` for that job.
- **Where the counts live.** Each file is counted once, and the result goes into
  `.quiet-pipelines-counts.jsonl` in the same folder, one line per run (file, rows, when it was
  counted). Old output files can be deleted without losing the history. `counts_file` puts it
  somewhere else; it is required when `path` has a wildcard in its folder part.
- **The first check** records every file already on disk as history and judges only the newest
  run. After that, each run counted since the last check is judged on its own, so a bad run in
  the middle is not hidden by a good one after it.
- **Files still being written** wait for the next check: anything modified in the last
  `settle_minutes` (10 by default) is not counted yet.
- **The Issue** shows the run's row count next to the median and the line, and the counts of
  the recent runs, so a quiet Sunday and a real drop look different at a glance.

The files have to be on a disk quiet-pipelines can read, so run it from cron next to the job.
On GitHub-hosted runners the disk is wiped after every job, and the counts file with it.

```bash
# exits 1 when a check looks off
quiet-pipelines check --config /etc/quiet-pipelines.yml
# the same, and it also opens, updates and closes the Issue in the repository you name
GITHUB_REPOSITORY=owner/repo GITHUB_TOKEN=... quiet-pipelines run --config /etc/quiet-pipelines.yml
```

The token for `run` needs `issues: write` on that repository, plus `actions: read` if
`log_scan` stays on. For a job that does not run in GitHub Actions, turn `log_scan` and
`diagnose` off: there are no Actions logs to read.

## License

MIT. See [LICENSE](LICENSE).

## Reproducing the evals

```bash
pip install -e ".[dev]" && pytest          # unit tests: no network, no API calls
ANTHROPIC_API_KEY=... python evals/unknown_cases.py --models claude-sonnet-5-5 --budget 0.30
```

`unknown_cases.py` uses synthetic logs and costs about $0.03-0.06. The real-failure sets above are not in this repository.
