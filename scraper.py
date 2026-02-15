#!/usr/bin/env python3
"""Reddit scraper using the Arctic Shift API."""

import csv
import os
import sys
import time
from datetime import datetime, timedelta, timezone

import requests
import yaml

BASE_URL = "https://arctic-shift.photon-reddit.com"

POST_FIELDS = [
    "id",
    "subreddit",
    "author",
    "title",
    "selftext",
    "url",
    "score",
    "ups",
    "num_comments",
    "created_utc",
    "created_datetime",
    "permalink",
    "over_18",
    "spoiler",
    "link_flair_text",
    "author_flair_text",
    "distinguished",
    "edited",
    "gilded",
]

COMMENT_FIELDS = [
    "id",
    "subreddit",
    "author",
    "body",
    "score",
    "ups",
    "downs",
    "created_utc",
    "created_datetime",
    "link_id",
    "parent_id",
    "permalink",
    "controversiality",
    "author_flair_text",
    "distinguished",
    "edited",
    "gilded",
]

MIN_CHUNK_SECONDS = 3600


def load_config(path="config.yaml"):
    with open(path, "r") as f:
        cfg = yaml.safe_load(f)
    for key in ("keyword", "author"):
        val = cfg.get(key)
        if val is None or (isinstance(val, str) and val.strip() == ""):
            cfg[key] = None
        else:
            cfg[key] = str(val).strip()
    raw_sub = cfg.get("subreddit")
    if raw_sub is None or (isinstance(raw_sub, str) and raw_sub.strip() == ""):
        cfg["subreddits"] = []
    elif isinstance(raw_sub, list):
        cfg["subreddits"] = [s.strip() for s in raw_sub if s and str(s).strip()]
    else:
        cfg["subreddits"] = [s.strip() for s in str(raw_sub).split(",") if s.strip()]
    for key in ("after", "before"):
        val = cfg.get(key)
        cfg[key] = str(val).strip() if val is not None and str(val).strip() else None
    return cfg


def parse_date(date_str):
    if date_str is None:
        return None
    s = str(date_str).strip()
    try:
        return datetime.fromtimestamp(int(s), tz=timezone.utc)
    except (ValueError, OSError):
        pass
    for fmt in ("%Y-%m-%d", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S"):
        try:
            return datetime.strptime(s, fmt).replace(tzinfo=timezone.utc)
        except ValueError:
            continue
    raise ValueError(f"Cannot parse date: {date_str}")


def ts_to_str(ts):
    if ts is None:
        return ""
    try:
        return datetime.fromtimestamp(int(ts), tz=timezone.utc).strftime(
            "%Y-%m-%d %H:%M:%S"
        )
    except (ValueError, TypeError, OSError):
        return ""


class ApiTimeoutError(Exception):
    pass


class ArcticShiftScraper:
    def __init__(self, config):
        self.config = config
        self.delay = config.get("delay_between_requests", 0.5)
        self.session = requests.Session()
        self.seen_post_ids: set[str] = set()
        self.seen_comment_ids: set[str] = set()

    def _get(self, endpoint, params):
        url = f"{BASE_URL}{endpoint}"
        resp = self.session.get(url, params=params, timeout=120)

        if resp.status_code == 422:
            raise ApiTimeoutError(resp.text[:200])

        if not resp.ok:
            try:
                body = resp.json()
                msg = body.get("error") or body.get("message") or resp.text[:200]
            except Exception:
                msg = resp.text[:200]
            raise requests.RequestException(f"{resp.status_code}: {msg}")

        remaining = resp.headers.get("X-RateLimit-Remaining")
        if remaining is not None and int(remaining) < 5:
            reset = resp.headers.get("X-RateLimit-Reset", "60")
            wait = min(int(reset), 60)
            print(f"  rate limit low ({remaining} left), waiting {wait}s...")
            time.sleep(wait)
        else:
            time.sleep(self.delay)

        return resp.json()

    # ── Post search ────────────────────────────────────────────

    def search_posts(self):
        kw = self.config["keyword"]
        subs = self.config["subreddits"]
        author = self.config["author"]

        if kw and not (subs or author):
            print("ERROR: keyword search for posts requires 'subreddit' or 'author'.")
            return []
        if not kw and not subs and not author:
            print("ERROR: need at least keyword+subreddit/author, or subreddit, or author.")
            return []

        targets = subs if subs else [None]
        all_posts: list[dict] = []
        for sub in targets:
            if sub:
                print(f"  [posts] r/{sub}")
            posts = self._search_posts_single(kw, sub, author)
            all_posts.extend(posts)

        print(f"  [posts] grand total: {len(all_posts)}")
        return all_posts

    def _search_posts_single(self, kw, sub, author):
        after = self.config["after"]
        before = self.config["before"]
        posts: list[dict] = []
        current_after = after
        page = 1

        while True:
            params: dict = {"limit": "100", "sort": "asc"}
            if kw:
                params["query"] = kw
            if sub:
                params["subreddit"] = sub
            if author:
                params["author"] = author
            if current_after:
                params["after"] = current_after
            if before:
                params["before"] = before

            print(f"    page {page} | after={current_after or 'start'}")

            try:
                data = self._get("/api/posts/search", params)
            except (requests.RequestException, ApiTimeoutError) as e:
                print(f"    ERROR: {e}")
                break

            results = data.get("data", [])
            if not results:
                break

            new = 0
            for item in results:
                pid = item.get("id")
                if pid and pid not in self.seen_post_ids:
                    self.seen_post_ids.add(pid)
                    posts.append(item)
                    new += 1

            last_ts = results[-1].get("created_utc")
            if last_ts is None or new == 0:
                break
            current_after = str(last_ts)
            page += 1

        print(f"    subtotal: {len(posts)}")
        return posts

    # ── Comment search ─────────────────────────────────────────

    def search_comments(self):
        kw = self.config["keyword"]
        subs = self.config["subreddits"]
        author = self.config["author"]
        after = self.config["after"]
        before = self.config["before"]

        if kw and not (subs or author):
            print("ERROR: keyword search for comments requires 'subreddit' or 'author'.")
            return []
        if not kw and not subs and not author:
            print("ERROR: need at least keyword+subreddit/author, or subreddit, or author.")
            return []

        targets = subs if subs else [None]
        all_comments: list[dict] = []
        for sub in targets:
            if sub:
                print(f"  [comments] r/{sub}")
            comments: list[dict] = []
            if kw:
                after_dt = parse_date(after)
                before_dt = parse_date(before)
                self._search_comments_adaptive(
                    kw, sub, author, after_dt, before_dt, comments
                )
            else:
                self._search_comments_paginated(None, sub, author, after, before, comments)
            all_comments.extend(comments)

        print(f"  [comments] grand total: {len(all_comments)}")
        return all_comments

    def _search_comments_paginated(self, kw, sub, author, after, before, out):
        """Standard sliding-window pagination for a single time window."""
        current_after = after

        while True:
            params: dict = {"limit": "100", "sort": "asc"}
            if kw:
                params["body"] = kw
            if sub:
                params["subreddit"] = sub
            if author:
                params["author"] = author
            if current_after:
                params["after"] = current_after
            if before:
                params["before"] = before

            data = self._get("/api/comments/search", params)
            results = data.get("data", [])
            if not results:
                break

            prev_count = len(out)
            for item in results:
                cid = item.get("id")
                if cid and cid not in self.seen_comment_ids:
                    self.seen_comment_ids.add(cid)
                    out.append(item)

            last_ts = results[-1].get("created_utc")
            new = len(out) - prev_count
            if last_ts is None or new == 0:
                break
            current_after = str(last_ts)

    def _search_comments_adaptive(self, kw, sub, author, after_dt, before_dt, out, depth=0):
        """Adaptive chunking: tries the full range, subdivides on timeout."""
        after_s = after_dt.strftime("%Y-%m-%dT%H:%M:%S") if after_dt else None
        before_s = before_dt.strftime("%Y-%m-%dT%H:%M:%S") if before_dt else None
        label = f"{after_s or 'start'} → {before_s or 'end'}"
        indent = "  " + "  " * depth

        print(f"{indent}[comments] {label} ({len(out)} so far)")

        try:
            self._search_comments_paginated(kw, sub, author, after_s, before_s, out)
        except ApiTimeoutError:
            if after_dt is None or before_dt is None:
                print(
                    f"{indent}  body search timed out. Set 'after' and 'before' in config to enable auto-chunking."
                )
                return
            span = (before_dt - after_dt).total_seconds()
            if span < MIN_CHUNK_SECONDS:
                print(f"{indent}  cannot subdivide further, skipping {label}")
                return
            mid_dt = after_dt + timedelta(seconds=span / 2)
            print(f"{indent}  timeout → splitting at {mid_dt.strftime('%Y-%m-%d %H:%M')}")
            self._search_comments_adaptive(kw, sub, author, after_dt, mid_dt, out, depth + 1)
            self._search_comments_adaptive(kw, sub, author, mid_dt, before_dt, out, depth + 1)
        except requests.RequestException as e:
            print(f"{indent}  ERROR: {e}")

    # ── Comment trees for matched posts ────────────────────────

    def fetch_post_comments(self, post_ids):
        all_comments: list[dict] = []
        total = len(post_ids)

        for i, pid in enumerate(post_ids, 1):
            print(f"  [comment tree] {i}/{total} | post {pid}")
            try:
                data = self._get(
                    "/api/comments/tree", {"link_id": pid, "limit": 9999}
                )
                flat = self._flatten_tree(data.get("data", []))
                for c in flat:
                    cid = c.get("id")
                    if cid and cid not in self.seen_comment_ids:
                        self.seen_comment_ids.add(cid)
                        all_comments.append(c)
            except (requests.RequestException, ApiTimeoutError) as e:
                print(f"    WARNING: failed for post {pid}: {e}")

        print(f"  [comment trees] total new: {len(all_comments)}")
        return all_comments

    def _flatten_tree(self, nodes):
        flat: list[dict] = []
        if not isinstance(nodes, list):
            return flat
        for node in nodes:
            if not isinstance(node, dict):
                continue
            if node.get("kind") == "more":
                continue
            children = node.pop("replies", None) or node.pop("children", None) or []
            flat.append(node)
            if isinstance(children, list):
                flat.extend(self._flatten_tree(children))
        return flat


# ── CSV output ─────────────────────────────────────────────────


def write_csv(rows, fields, path):
    with open(path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            row["created_datetime"] = ts_to_str(row.get("created_utc"))
            if row.get("permalink") and not row["permalink"].startswith("http"):
                row["permalink"] = f"https://www.reddit.com{row['permalink']}"
            writer.writerow(row)
    print(f"Saved {len(rows)} rows → {path}")


def _build_filename_prefix(config):
    import re

    parts = []
    if config.get("keyword"):
        parts.append(config["keyword"])
    if config.get("subreddits"):
        parts.append("r_" + "+".join(config["subreddits"]))
    if config.get("author"):
        parts.append(f"u_{config['author']}")
    if config.get("after"):
        parts.append(f"from_{config['after']}")
    if config.get("before"):
        parts.append(f"to_{config['before']}")

    name = "__".join(parts) if parts else "search"
    name = re.sub(r"[^\w\-.]", "_", name)
    return name


# ── Main ───────────────────────────────────────────────────────


def main():
    config_path = sys.argv[1] if len(sys.argv) > 1 else "config.yaml"
    if not os.path.exists(config_path):
        print(f"Config not found: {config_path}")
        sys.exit(1)

    config = load_config(config_path)
    output_dir = config.get("output_dir", "./results")
    os.makedirs(output_dir, exist_ok=True)

    prefix = _build_filename_prefix(config)

    scraper = ArcticShiftScraper(config)
    posts: list[dict] = []
    all_comments: list[dict] = []

    if config.get("search_posts", True):
        print("Searching posts...")
        posts = scraper.search_posts()

    if config.get("search_comments", True):
        print("Searching comments...")
        all_comments.extend(scraper.search_comments())

    if config.get("fetch_post_comments", False) and posts:
        print("Fetching comment trees for matched posts...")
        tree_comments = scraper.fetch_post_comments([p["id"] for p in posts])
        all_comments.extend(tree_comments)

    if posts:
        write_csv(posts, POST_FIELDS, os.path.join(output_dir, f"{prefix}_posts.csv"))
    if all_comments:
        write_csv(
            all_comments,
            COMMENT_FIELDS,
            os.path.join(output_dir, f"{prefix}_comments.csv"),
        )

    if not posts and not all_comments:
        print("No results found.")

    print("Done.")


if __name__ == "__main__":
    main()
