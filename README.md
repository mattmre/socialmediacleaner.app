# Twitter Nuclear Waste Removal

A pipeline tool to scan your Twitter/X post history for hateful, racist, bigoted, aggressive, or inappropriate tweets using local LLM analysis via Ollama, optionally refine results with a Claude API second-pass review, and delete the confirmed tweets through the Twitter API.

## Features

- **Two ingestion paths** -- parse a downloaded Twitter archive or fetch tweets directly from the API
- **Multilingual regex pre-filter** -- fast keyword/pattern matching across 26 languages to catch profanity, slurs, dog whistles, sexual content, and dark humor before the LLM even runs
- **Local LLM analysis** -- classify every tweet using an Ollama model running on your own machine; nothing leaves your network during the first pass
- **Optional Claude second-pass** -- reduce false positives by sending only flagged tweets to Anthropic's Claude API for a more nuanced review
- **Interactive manual review** -- terminal UI (powered by Rich) lets you approve or reject each deletion one by one
- **Auto-delete by category** -- configure categories that skip manual review and go straight to the delete queue
- **Dry-run by default** -- deletion is a no-op unless you explicitly disable dry-run mode
- **Confidence thresholds** -- only tweets above a configurable confidence score get flagged
- **OpenSearch indexing** -- optionally push all analysis results into OpenSearch for dashboards and full-text search
- **Rate-limit handling** -- every script that calls the Twitter API backs off automatically on 429 responses
- **Docker support** -- full `docker-compose.yml` with Ollama (GPU passthrough), OpenSearch, and the pipeline app
- **Environment variable overrides** -- keep secrets out of config files by setting environment variables

## Architecture

```
                         +------------------+
                         |  Twitter Archive |       +-------------+
                         |   (tweets.js)    |       | Twitter API |
                         +--------+---------+       +------+------+
                                  |                        |
                          parse_archive.py          fetch_tweets.py
                                  |                        |
                                  +----------+-------------+
                                             |
                                             v
                                  +--------------------+
                                  | tweets_parsed.json |
                                  +---------+----------+
                                            |
                                    prefilter.py  (regex, 26 languages)
                                            |
                                            v
                                  +--------------------+
                                  | prefilter_flagged. |
                                  |      json          |
                                  +---------+----------+
                                            |
                                       analyze.py  (Ollama local LLM)
                                            |
                                +-----------+-----------+
                                |                       |
                                v                       v
                      +------------------+    +------------------+
                      | flagged_tweets.  |    | all_results.json |
                      |      json        |    +--------+---------+
                      +--------+---------+             |
                               |               index_to_opensearch.py
                               |                       |
                      +--------+--------+              v
                      |                 |        +-----------+
                 review.py       review_claude   |OpenSearch |
                (interactive)      .py           +-----------+
                      |          (Claude API)
                      +--------+--------+
                               |
                               v
                      +------------------+
                      | delete_queue.json|
                      +--------+---------+
                               |
                        delete_tweets.py
                               |
                               v
                        Tweets deleted
                       (or dry-run log)
```

## Prerequisites

| Requirement | Details |
|---|---|
| **Python** | 3.10 or newer |
| **Ollama** | Running locally or in Docker with a model pulled (e.g. `qwen3c-30b-16k`) |
| **Twitter API credentials** | API key, API secret, access token, access secret, and bearer token from the Twitter Developer Portal. The app needs **read and write** permissions to delete tweets. |
| **Anthropic API key** | Optional. Only needed if you enable the Claude second-pass review. |
| **OpenSearch** | Optional. Only needed if you want to index results for search and dashboards. |

## Installation

```bash
# Clone the repository
git clone <repo-url>
cd "twitter nuclear waste removal"

# Create and activate a virtual environment
python -m venv venv
# Windows
venv\Scripts\activate
# Linux / macOS
source venv/bin/activate

# Install dependencies
pip install -r requirements.txt

# Copy the example config and fill in your credentials
cp config.example.json config.json
```

Edit `config.json` with your Twitter API credentials at a minimum. See the full configuration reference below.

### Docker Setup (recommended)

The easiest way to run the full stack is with Docker Compose:

```bash
# Copy environment template and fill in your credentials
cp .env.example .env
# Edit .env with your Twitter API keys, Anthropic key, etc.

# Copy config template
cp config.example.json config.json

# Start Ollama and OpenSearch
docker compose up -d ollama opensearch

# Pull the Ollama model
docker exec ollama ollama pull qwen3c-30b-16k:latest

# Run any pipeline script
docker compose run pipeline python prefilter.py
docker compose run pipeline python analyze.py
docker compose run pipeline python review.py
```

The `docker-compose.yml` includes:
- **Ollama** with NVIDIA GPU passthrough (gracefully ignored if no GPU)
- **OpenSearch** in single-node mode with security disabled for local dev
- **Pipeline app** that mounts the project directory at `/app` so local files (config, archives, results) are accessible

All services share a `pipeline-net` bridge network. Inside Docker, use `http://ollama:11434/api/chat` and `http://opensearch:9200` as service URLs (these are the defaults in `.env.example`).

### Native Setup

If you prefer running without Docker:

### Starting Ollama

If you do not already have Ollama running, the quickest way is Docker:

```bash
docker run -d --name ollama -p 11434:11434 ollama/ollama
docker exec ollama ollama pull qwen3c-30b-16k:latest
```

Or install Ollama natively from [ollama.com](https://ollama.com) and run `ollama pull qwen3c-30b-16k:latest`.

## Usage

There are two paths to get your tweets into the pipeline: parsing a downloaded archive, or fetching directly from the API.

### Path A -- Twitter Archive

1. Download your Twitter archive from **Settings > Your Account > Download an archive of your data** on Twitter/X.
2. Extract the ZIP. The tweet data lives in `data/tweets.js` (sometimes split into multiple parts).

```bash
# Parse the archive into a normalized JSON file
python parse_archive.py path/to/data/tweets.js

# Or point at the extracted directory and it will find the files
python parse_archive.py path/to/extracted_archive/

# Specify a custom output path
python parse_archive.py path/to/tweets.js my_tweets.json
```

Output: `tweets_parsed.json`

### Path B -- Twitter API

Fetch tweets directly using your bearer token. The API allows access to approximately the most recent 3,200 tweets.

```bash
# Fetch by username
python fetch_tweets.py --username yourhandle

# Fetch by numeric user ID
python fetch_tweets.py --user-id 123456789

# Override max tweet count and output path
python fetch_tweets.py --username yourhandle --max-tweets 1000 --output my_tweets.json
```

Output: `tweets_parsed.json`

### Step 1.5 -- Pre-filter (regex, multilingual)

Run the fast regex-based pre-filter before the LLM analysis. This catches obvious profanity, slurs, dog whistles, sexually explicit content, and dark humor patterns across 26 languages.

```bash
# Default: reads tweets_parsed.json, writes prefilter_flagged.json
python prefilter.py

# Filter specific languages and categories only
python prefilter.py tweets_parsed.json --languages en,es,fr --categories slurs,dog_whistles

# Only flag medium and high severity matches
python prefilter.py --min-severity medium

# Custom output path
python prefilter.py --output my_prefilter_results.json
```

Output files:
- `prefilter_flagged.json` -- tweets that matched at least one pattern
- `prefilter_results.json` -- all tweets with their pre-filter verdicts

The pre-filter results include a `match_score` (0.0-1.0) and per-match details showing which patterns triggered, in which language, at what severity. These feed into the LLM analysis step to boost confidence.

#### Supported Languages (26)

English, Spanish, French, German, Portuguese, Italian, Dutch, Russian, Chinese, Japanese, Korean, Arabic, Hindi, Turkish, Polish, Swedish, Norwegian, Danish, Finnish, Indonesian, Thai, Vietnamese, Greek, Czech, Romanian, Hungarian

#### Pattern Categories

| Category | What it catches |
|---|---|
| `profanity` | Curse words, vulgar language, common letter substitutions |
| `slurs` | Racial, ethnic, religious, gender, sexuality, and disability slurs |
| `dog_whistles` | Coded hate speech, numeric codes (1488, etc.), euphemisms |
| `sexual` | Sexually explicit terms, objectification |
| `dark_humor` | Holocaust denial, tragedy jokes, school shooting references |

Pattern files are in `patterns/*.json` and can be extended or customized.

### Step 2 -- Analyze with Ollama

Send every tweet to your local Ollama instance for toxicity classification.

```bash
# Default: reads tweets_parsed.json, writes flagged_tweets.json
python analyze.py

# Custom input, batch size, and confidence threshold
python analyze.py my_tweets.json --batch-size 5 --min-confidence 0.7 --output my_flagged.json
```

Output files:
- `flagged_tweets.json` -- tweets that matched a flagged category above the confidence threshold
- `all_results.json` -- every tweet with its classification (useful for OpenSearch indexing)

### Step 3 -- Review

You have two review options. Pick one.

#### Option A -- Interactive manual review

Walk through each flagged tweet in the terminal and decide its fate.

```bash
python review.py
python review.py my_flagged.json
```

Commands during review:
| Key | Action |
|-----|--------|
| `y` | Mark for deletion |
| `n` | Keep the tweet |
| `s` | Skip (decide later) |
| `a` | Auto-delete all remaining tweets in configured auto-delete categories, keep the rest |
| `q` | Quit review |

Output files:
- `delete_queue.json` -- tweets confirmed for deletion
- `keep_list.json` -- tweets you chose to keep

#### Option B -- Claude second-pass review

Let Claude review every flagged tweet and recommend delete or keep. Requires `claude.enabled = true` and a valid API key.

```bash
# Interactive: Claude reviews, then you confirm the batch
python review_claude.py

# Fully automatic: skip the confirmation prompt
python review_claude.py --auto

# Custom batch size
python review_claude.py flagged_tweets.json --batch-size 20
```

Output files:
- `delete_queue.json` -- tweets Claude recommended deleting (confirmed by you unless `--auto`)
- `keep_list.json` -- tweets Claude recommended keeping
- `claude_review_full.json` -- complete review data with both Ollama and Claude classifications

### Step 3.5 -- Index to OpenSearch (optional)

Push all analysis results into OpenSearch for full-text search and visualization.

```bash
python index_to_opensearch.py
python index_to_opensearch.py all_results.json
```

Requires `opensearch.enabled = true` in your config. The script auto-creates the index with appropriate mappings if it does not exist.

### Step 4 -- Delete tweets

Delete the confirmed tweets via the Twitter API.

```bash
# Dry run (default) -- shows what would be deleted
python delete_tweets.py

# Actually delete
python delete_tweets.py --no-dry-run

# Custom input file
python delete_tweets.py my_delete_queue.json --no-dry-run
```

Output files:
- `deleted.json` -- IDs of successfully deleted tweets
- `delete_failures.json` -- details of any failed deletions (only created if there are failures)

## Configuration Reference

Copy `config.example.json` to `config.json` and edit it. Every field is documented below.

### `ollama`

| Field | Type | Default | Description |
|---|---|---|---|
| `url` | string | `http://localhost:11434/api/chat` | Ollama API chat endpoint URL |
| `model` | string | `qwen3c-30b-16k:latest` | Model name as shown by `ollama list` |
| `temperature` | float | `0.1` | Lower values give more deterministic classifications |
| `num_predict` | int | `4096` | Maximum tokens the model may generate per response |

### `opensearch`

| Field | Type | Default | Description |
|---|---|---|---|
| `url` | string | `http://localhost:9200` | OpenSearch base URL |
| `index` | string | `tweets` | Index name for tweet documents |
| `username` | string | `admin` | HTTP basic auth username |
| `password` | string | `admin` | HTTP basic auth password |
| `enabled` | bool | `true` | Set to `false` to skip OpenSearch entirely |

### `twitter_api`

| Field | Type | Default | Description |
|---|---|---|---|
| `api_key` | string | `""` | OAuth 1.0a consumer key |
| `api_secret` | string | `""` | OAuth 1.0a consumer secret |
| `access_token` | string | `""` | OAuth 1.0a access token |
| `access_secret` | string | `""` | OAuth 1.0a access token secret |
| `bearer_token` | string | `""` | OAuth 2.0 bearer token (used for read-only fetching) |

### `analysis`

| Field | Type | Default | Description |
|---|---|---|---|
| `batch_size` | int | `10` | Number of tweets sent to Ollama per request |
| `categories_to_flag` | list | `["hateful","aggressive","inappropriate","edgy"]` | Categories that count as flagged |
| `auto_delete_categories` | list | `["hateful","aggressive"]` | Categories auto-approved for deletion in interactive review (the `a` command) |
| `min_confidence_to_flag` | float | `0.5` | Minimum confidence score to include a tweet in `flagged_tweets.json` |

### `fetch`

| Field | Type | Default | Description |
|---|---|---|---|
| `max_tweets` | int | `3200` | Maximum number of tweets to fetch from the API |
| `include_replies` | bool | `true` | Include replies in the fetch |
| `include_retweets` | bool | `false` | Include retweets in the fetch |

### `deletion`

| Field | Type | Default | Description |
|---|---|---|---|
| `rate_limit_delay_seconds` | int | `1` | Seconds to wait between each delete request |
| `dry_run` | bool | `true` | When `true`, deletion only prints what it would do. You must set this to `false` or pass `--no-dry-run` to actually delete tweets. |

### `prefilter`

| Field | Type | Default | Description |
|---|---|---|---|
| `enabled` | bool | `true` | Enable the regex pre-filter step |
| `languages` | list | `["all"]` | Language codes to load, or `["all"]` for every available pattern file |
| `categories` | list | `["profanity","slurs","dog_whistles","sexual","dark_humor"]` | Which pattern categories to check |
| `min_severity` | string | `"low"` | Minimum severity to flag: `"low"`, `"medium"`, or `"high"` |
| `boost_llm_confidence` | float | `0.2` | How much to boost the LLM confidence score when the pre-filter also flagged a tweet |

### `claude`

| Field | Type | Default | Description |
|---|---|---|---|
| `enabled` | bool | `false` | Enable the Claude second-pass review |
| `api_key` | string | `""` | Anthropic API key |
| `model` | string | `claude-sonnet-4-20250514` | Claude model to use |
| `use_for` | string | `review` | Reserved for future use |
| `max_tokens` | int | `4096` | Maximum tokens per Claude response |

### Environment Variable Overrides

Any secret or endpoint can be set via environment variables instead of (or in addition to) `config.json`. Environment variables take precedence.

| Variable | Overrides |
|---|---|
| `TWITTER_API_KEY` | `twitter_api.api_key` |
| `TWITTER_API_SECRET` | `twitter_api.api_secret` |
| `TWITTER_ACCESS_TOKEN` | `twitter_api.access_token` |
| `TWITTER_ACCESS_SECRET` | `twitter_api.access_secret` |
| `TWITTER_BEARER_TOKEN` | `twitter_api.bearer_token` |
| `OLLAMA_URL` | `ollama.url` |
| `OLLAMA_MODEL` | `ollama.model` |
| `OPENSEARCH_URL` | `opensearch.url` |
| `OPENSEARCH_USER` | `opensearch.username` |
| `OPENSEARCH_PASS` | `opensearch.password` |
| `ANTHROPIC_API_KEY` | `claude.api_key` |
| `CLAUDE_MODEL` | `claude.model` |

## Pipeline Flow Summary

```
1. INGEST      parse_archive.py  OR  fetch_tweets.py   -->  tweets_parsed.json
2. PRE-FILTER  prefilter.py  (regex, 26 languages)     -->  prefilter_flagged.json
3. ANALYZE     analyze.py  (Ollama, local LLM)          -->  flagged_tweets.json + all_results.json
4. REVIEW      review.py (manual) OR review_claude.py   -->  delete_queue.json + keep_list.json
5. INDEX       index_to_opensearch.py (optional)         -->  OpenSearch index
6. DELETE      delete_tweets.py                          -->  deleted.json
```

## Safety Features

This tool is designed to be cautious by default. Deleting tweets is irreversible, so multiple safeguards are built in:

1. **Dry-run is on by default.** The `deletion.dry_run` config value defaults to `true`. You must explicitly set it to `false` or pass `--no-dry-run` to delete anything.
2. **Two-stage review.** Tweets are first flagged by Ollama, then reviewed by you (or Claude). Nothing is deleted without passing through a review step.
3. **Interactive confirmation.** The manual review script shows each tweet and waits for your input. The Claude review script shows you every tweet Claude wants to delete and asks for confirmation (unless you pass `--auto`).
4. **Confidence thresholds.** Only tweets above `min_confidence_to_flag` appear in the flagged set. Low-confidence classifications are filtered out.
5. **Separate delete queue file.** The list of tweets to delete is written to `delete_queue.json` as an intermediate artifact. You can inspect it before running the deletion script.
6. **Rate limiting.** All API calls respect rate limits and back off automatically, preventing account lockouts.

## Intermediate Files

| File | Produced by | Description |
|---|---|---|
| `tweets_parsed.json` | `parse_archive.py` or `fetch_tweets.py` | Normalized tweet data |
| `prefilter_results.json` | `prefilter.py` | Every tweet with regex pre-filter verdicts |
| `prefilter_flagged.json` | `prefilter.py` | Only tweets that matched at least one pattern |
| `all_results.json` | `analyze.py` | Every tweet with its Ollama classification |
| `flagged_tweets.json` | `analyze.py` | Only tweets that met the flag criteria |
| `delete_queue.json` | `review.py` or `review_claude.py` | Tweets confirmed for deletion |
| `keep_list.json` | `review.py` or `review_claude.py` | Tweets explicitly kept |
| `claude_review_full.json` | `review_claude.py` | Full Claude review with both Ollama and Claude classifications |
| `deleted.json` | `delete_tweets.py` | IDs of successfully deleted tweets |
| `delete_failures.json` | `delete_tweets.py` | Details of failed deletion attempts |

All JSON output files are gitignored. `config.example.json` and `patterns/*.json` are tracked.

## Troubleshooting

### Ollama connection refused

Make sure Ollama is running and listening on the URL in your config. Test with:

```bash
curl http://localhost:11434/api/tags
```

If using Docker, ensure the port is mapped: `-p 11434:11434`.

### Model not found in Ollama

Pull the model first:

```bash
ollama pull qwen3c-30b-16k:latest
```

### Twitter API 401 Unauthorized

Your API credentials are missing or invalid. Double-check all four OAuth 1.0a values and the bearer token in `config.json` or your environment variables.

### Twitter API 403 Forbidden

Your Twitter app may not have write permissions. Go to the Twitter Developer Portal and ensure the app has **Read and Write** access. Regenerate your access token and secret after changing permissions.

### Twitter API 429 Too Many Requests

The scripts handle this automatically by reading the `x-rate-limit-reset` header and waiting. If you see persistent 429 errors, increase `deletion.rate_limit_delay_seconds`.

### Claude review says "disabled"

Set `claude.enabled` to `true` in `config.json` and provide a valid `claude.api_key` (or set the `ANTHROPIC_API_KEY` environment variable).

### OpenSearch connection errors

Verify OpenSearch is running and the URL, username, and password are correct. The script disables TLS verification for localhost connections.

### parse_archive.py cannot find tweets

Point the script at the `tweets.js` file directly, or at the directory containing it. The script checks for `tweets*.js` in the given directory and also looks inside a `data/` subdirectory.

### Batches return "error" category

This usually means Ollama returned malformed JSON. Try reducing the batch size (`--batch-size 5` or even `1`) so the model has an easier time formatting its response.

## License

This project is licensed under the MIT License. See the [LICENSE](LICENSE) file for details.
