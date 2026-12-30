# Social Media Scrapers

Python scrapers that collect public posts and comments for a keyword from five platforms: X (Twitter), Instagram, Threads, TikTok, and YouTube. The output feeds text analysis such as sentiment and topic work.

This repository holds code only. It contains no scraped data, accounts, cookies, or API keys.

## Architecture

```mermaid
flowchart LR
  K[Keyword or hashtag] --> X[X: twscrape]
  K --> I[Instagram: public JSON + Playwright]
  K --> T[Threads: Playwright]
  K --> TT[TikTok: Playwright, then HTTP for comments]
  K --> Y[YouTube: Data API v3]
  X & I & T & TT & Y --> C[(Checkpoint per item)]
  C --> P[Normalize and remove duplicates]
  P --> O[CSV / JSON / JSONL]
```

| Folder | Collects | Method |
|---|---|---|
| [`Twitter/`](Twitter) | Tweets and full reply chains | twscrape |
| [`Instagram/`](Instagram) | Profile, search, and hashtag posts, plus comments | Public JSON endpoint, Playwright |
| [`Threads/`](Threads) | Search results and nested replies | Playwright |
| [`TikTok/`](TikTok) | Videos, comments, and replies | Playwright for discovery, HTTP for comments |
| [`YouTube/`](YouTube) | Videos, comments, and replies | YouTube Data API v3 |

## Shared design

- **Resumable:** every scraper saves a checkpoint, so running the same command again continues where it stopped.
- **Safe to interrupt:** results are written after each post or video, not at the end.
- **No duplicates:** items found through several routes are merged by their ID.
- **Raw first:** Instagram and Threads keep every original field and add normalized ones with a `_` prefix.

## Run

Each folder works on its own and has its own README (in Indonesian) and `requirements.txt`. For example:

```bash
pip install -r Threads/requirements.txt
playwright install chromium
cp Threads/config.yaml.example Threads/config.yaml
python -m Threads.main --keyword "bareksa" --limit 100 --with-replies
```

Credentials go in `config.yaml`, `accounts.json`, or the `YOUTUBE_API_KEY` variable. All of them are ignored by git.

## Responsible use

Only the YouTube scraper uses an official API. The others rely on unofficial access that can break at any time and may conflict with the platforms' terms, so check those terms first. Keep request rates low, and do not republish personal data.

Parts of this code are adapted from other projects, listed in [THIRD_PARTY.md](THIRD_PARTY.md).
