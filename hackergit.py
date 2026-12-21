"""HackerGit: every GitHub repo shared on Hacker News, searchable by points, comments and poster karma.

Data sources (all free, no keys needed):
  - Algolia HN Search API (hn.algolia.com/api) for stories whose URL points at github.com
  - Official HN Firebase API (hacker-news.firebaseio.com) for each poster's karma
  - GitHub GraphQL API for stars/language/description/homepage (optional, needs GITHUB_TOKEN)

Usage:
  python hackergit.py backfill      # one-time: pull every GitHub story since 2007 (~10-20 min)
  python hackergit.py update        # pull recent stories, refresh karma, rebuild the index
  python hackergit.py stats
"""
import json
import os
import re
import sqlite3
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor

DB_PATH = os.environ.get("HACKERGIT_DB", os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "hackergit.db"))
GITHUB_TOKEN = os.environ.get("GITHUB_TOKEN", "")
UA = "HackerGit/1.0 (+https://hackergit.org)"

ALGOLIA = "https://hn.algolia.com/api/v1/search_by_date"
FIREBASE_USER = "https://hacker-news.firebaseio.com/v0/user/{}.json"

# First path segments on github.com that are site pages, not users or orgs.
RESERVED = {
    "about", "account", "apps", "blog", "collections", "contact", "customer-stories", "enterprise",
    "events", "explore", "features", "git-guides", "login", "join", "marketplace", "new", "notifications",
    "orgs", "organizations", "pricing", "readme", "search", "security", "settings", "site", "sponsors",
    "topics", "trending", "users", "codespaces", "education", "mobile", "team", "home", "premium-support",
    "resources", "solutions", "signup", "copilot", "pulls", "issues", "dashboard", "watching", "stars",
    "sessions", "password_reset", "community", "partners", "case-studies", "open-source", "why-github",
    "accelerator", "github-copilot", "mcp", "models", "status", "shop", "logos", "careers", "press",
}
REPO_RE = re.compile(r"^https?://(?:www\.)?github\.com/([A-Za-z0-9][A-Za-z0-9-]{0,38})/([A-Za-z0-9._-]{1,100})", re.I)


def parse_repo(url):
    """Return 'owner/name' for a github.com repo URL, or None."""
    if not url:
        return None
    m = REPO_RE.match(url.strip())
    if not m:
        return None
    owner, name = m.group(1), m.group(2)
    if name.lower().endswith(".git"):
        name = name[:-4]
    if owner.lower() in RESERVED or name in ("", ".", ".."):
        return None
    return f"{owner}/{name}"


# ---------------------------------------------------------------- database

SCHEMA = """
PRAGMA journal_mode=WAL;
CREATE TABLE IF NOT EXISTS stories (
  id INTEGER PRIMARY KEY, repo TEXT NOT NULL, url TEXT, title TEXT, author TEXT,
  points INTEGER DEFAULT 0, comments INTEGER DEFAULT 0, time INTEGER
);
DROP INDEX IF EXISTS stories_repo;
CREATE INDEX IF NOT EXISTS stories_rkey ON stories(lower(repo));
CREATE INDEX IF NOT EXISTS stories_author ON stories(author);
CREATE INDEX IF NOT EXISTS stories_time ON stories(time);
CREATE TABLE IF NOT EXISTS users (name TEXT PRIMARY KEY, karma INTEGER, created INTEGER, fetched INTEGER);
CREATE TABLE IF NOT EXISTS github (
  key TEXT PRIMARY KEY, stars INTEGER, lang TEXT, descr TEXT, homepage TEXT,
  archived INTEGER, missing INTEGER DEFAULT 0, fetched INTEGER,
  avatar TEXT, og_image TEXT, og_custom INTEGER
);
CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT);
-- Cleaned README text per repo, with its own search index kept up to date incrementally (never rebuilt).
CREATE TABLE IF NOT EXISTS readmes (key TEXT PRIMARY KEY, text TEXT, fetched INTEGER, missing INTEGER DEFAULT 0);
CREATE INDEX IF NOT EXISTS readmes_missing ON readmes(missing);  -- counts without reading README text
CREATE VIRTUAL TABLE IF NOT EXISTS readme_fts USING fts5(text, content='readmes', content_rowid='rowid', tokenize='unicode61 tokenchars ''-_''');
CREATE TRIGGER IF NOT EXISTS readmes_ai AFTER INSERT ON readmes BEGIN
  INSERT INTO readme_fts(rowid, text) VALUES (new.rowid, new.text);
END;
CREATE TRIGGER IF NOT EXISTS readmes_ad AFTER DELETE ON readmes BEGIN
  INSERT INTO readme_fts(readme_fts, rowid, text) VALUES ('delete', old.rowid, old.text);
END;
CREATE TRIGGER IF NOT EXISTS readmes_au AFTER UPDATE OF text ON readmes BEGIN
  INSERT INTO readme_fts(readme_fts, rowid, text) VALUES ('delete', old.rowid, old.text);
  INSERT INTO readme_fts(rowid, text) VALUES (new.rowid, new.text);
END;
-- Tiny rowid -> repo map so README search hits don't have to read the (large) README rows.
CREATE TABLE IF NOT EXISTS readme_map (rid INTEGER PRIMARY KEY, key TEXT);
CREATE TRIGGER IF NOT EXISTS readmes_map_ai AFTER INSERT ON readmes BEGIN
  INSERT OR REPLACE INTO readme_map(rid, key) VALUES (new.rowid, new.key);
END;
CREATE TRIGGER IF NOT EXISTS readmes_map_ad AFTER DELETE ON readmes BEGIN
  DELETE FROM readme_map WHERE rid = old.rowid;
END;
-- Time series (recorded live from now on; HN keeps no history).
CREATE TABLE IF NOT EXISTS rank_log (id INTEGER, list TEXT, t INTEGER, pos INTEGER);
CREATE INDEX IF NOT EXISTS rank_log_id ON rank_log(id, t);
CREATE TABLE IF NOT EXISTS points_log (id INTEGER, t INTEGER, points INTEGER, comments INTEGER);
CREATE INDEX IF NOT EXISTS points_log_id ON points_log(id, t);
CREATE TABLE IF NOT EXISTS stars_log (key TEXT, day TEXT, stars INTEGER, PRIMARY KEY (key, day));
-- Live HN rankings, recorded by polling the official API (HN keeps no history of positions).
-- list: 'front' (front page, /v0/topstories) or 'show' (Show HN page, /v0/showstories).
CREATE TABLE IF NOT EXISTS ranks (
  id INTEGER, list TEXT, best_pos INTEGER, best_at INTEGER, first_seen INTEGER, last_seen INTEGER,
  minutes_top30 REAL DEFAULT 0, minutes_listed REAL DEFAULT 0,
  PRIMARY KEY (id, list)
);
-- Derived tables, rebuilt by rebuild(). One row per repo; one row per post with karma joined in.
CREATE TABLE IF NOT EXISTS repos (
  key TEXT PRIMARY KEY, repo TEXT, owner TEXT, name TEXT,
  subs INTEGER, points INTEGER, total_points INTEGER, comments INTEGER,
  first_time INTEGER, last_time INTEGER,
  top_id INTEGER, top_title TEXT, top_author TEXT, karma INTEGER, max_karma INTEGER,
  stars INTEGER, lang TEXT, descr TEXT, homepage TEXT,
  kinds TEXT,                      -- e.g. ",show,ask," : HN post types this repo has
  show_id INTEGER, show_title TEXT, show_points INTEGER, show_comments INTEGER,  -- best Show HN post
  show_author TEXT, show_karma INTEGER,
  ach_id INTEGER, ach_points INTEGER, ach_rank INTEGER,          -- best achievement (see rebuild)
  ach_period TEXT, ach_scope TEXT, ach_date TEXT,
  avatar TEXT,                      -- owner's GitHub avatar URL (direct, no redirect)
  og_image TEXT, og_custom INTEGER  -- the repo's GitHub social preview image (custom or GitHub's generated one)
);
CREATE INDEX IF NOT EXISTS repos_points ON repos(points);
CREATE INDEX IF NOT EXISTS repos_comments ON repos(comments);
CREATE INDEX IF NOT EXISTS repos_karma ON repos(karma);
CREATE INDEX IF NOT EXISTS repos_last ON repos(last_time);
CREATE INDEX IF NOT EXISTS repos_stars ON repos(stars);
CREATE INDEX IF NOT EXISTS repos_subs ON repos(subs);
CREATE INDEX IF NOT EXISTS repos_show_points ON repos(show_points);
CREATE INDEX IF NOT EXISTS repos_name ON repos(lower(name));
CREATE INDEX IF NOT EXISTS users_lname ON users(lower(name));
CREATE VIRTUAL TABLE IF NOT EXISTS repos_fts USING fts5(key UNINDEXED, repo, titles, descr, tokenize='unicode61 tokenchars ''-_''');
CREATE VIRTUAL TABLE IF NOT EXISTS stories_fts USING fts5(title, repo, content='stories', content_rowid='id', tokenize='unicode61 tokenchars ''-_''');
CREATE TRIGGER IF NOT EXISTS stories_ai AFTER INSERT ON stories BEGIN
  INSERT INTO stories_fts(rowid, title, repo) VALUES (new.id, new.title, replace(new.repo, '/', ' '));
END;
CREATE TRIGGER IF NOT EXISTS stories_ad AFTER DELETE ON stories BEGIN
  INSERT INTO stories_fts(stories_fts, rowid, title, repo) VALUES ('delete', old.id, old.title, replace(old.repo, '/', ' '));
END;
CREATE TRIGGER IF NOT EXISTS stories_au AFTER UPDATE OF title, repo ON stories BEGIN
  INSERT INTO stories_fts(stories_fts, rowid, title, repo) VALUES ('delete', old.id, old.title, replace(old.repo, '/', ' '));
  INSERT INTO stories_fts(rowid, title, repo) VALUES (new.id, new.title, replace(new.repo, '/', ' '));
END;
"""


def connect(readonly=False):
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    if readonly:
        con = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True, check_same_thread=False, timeout=30)
        con.execute("PRAGMA cache_size = -8000")       # ~8 MB page cache per connection
    else:
        con = sqlite3.connect(DB_PATH, timeout=60)
        # after each checkpoint, shrink the write-ahead log back to at most 64 MB instead of keeping its peak size
        con.execute("PRAGMA journal_size_limit = 67108864")
        cols = {r[1] for r in con.execute("PRAGMA table_info(repos)")}
        migrate = bool(cols) and ("og_image" not in cols or "homepage" not in cols)
        gcols = {r[1] for r in con.execute("PRAGMA table_info(github)")}
        for col, typ in (("avatar", "TEXT"), ("og_image", "TEXT"), ("og_custom", "INTEGER"),
                         ("homepage", "TEXT")):
            if gcols and col not in gcols:
                con.execute(f"ALTER TABLE github ADD COLUMN {col} {typ}")
        if migrate:
            con.execute("DROP TABLE repos")
        con.executescript(SCHEMA)
        if con.execute("SELECT (SELECT count(*) FROM readme_map) < (SELECT count(*) FROM readmes)").fetchone()[0]:
            con.execute("INSERT OR REPLACE INTO readme_map(rid, key) SELECT rowid, key FROM readmes")
            con.commit()
        if migrate:
            con.row_factory = sqlite3.Row
            rebuild(con)
    con.row_factory = sqlite3.Row
    return con


def meta_get(con, k, default=None):
    r = con.execute("SELECT v FROM meta WHERE k=?", (k,)).fetchone()
    return r[0] if r else default


def meta_set(con, k, v):
    con.execute("INSERT INTO meta(k,v) VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v", (k, str(v)))


# ---------------------------------------------------------------- HTTP helpers

def http_json(url, data=None, headers=None, retries=4, timeout=60):
    h = {"User-Agent": UA, "Accept": "application/json"}
    h.update(headers or {})
    body = json.dumps(data).encode() if data is not None else None
    if body:
        h["Content-Type"] = "application/json"
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, data=body, headers=h)
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read())
        except urllib.error.HTTPError as e:
            if e.code in (401, 403, 404) and attempt >= 1:
                raise
            wait = 2 ** attempt * (5 if e.code == 429 else 1)
        except Exception:
            wait = 2 ** attempt
        if attempt == retries - 1:
            raise
        time.sleep(wait)


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


# ---------------------------------------------------------------- stories (Algolia)

def algolia_page(before, after=0):
    """Up to 1000 stories with a github.com URL, newest first, with after <= time < before."""
    params = {
        "tags": "story",
        "query": "github.com",
        "restrictSearchableAttributes": "url",
        "typoTolerance": "false",
        "hitsPerPage": "1000",
        "attributesToRetrieve": "title,url,author,points,num_comments,created_at_i",
        "attributesToHighlight": "",
        "numericFilters": f"created_at_i>={after},created_at_i<{before}",
    }
    d = http_json(ALGOLIA + "?" + urllib.parse.urlencode(params))
    return d.get("hits", [])


def upsert_stories(con, hits):
    rows = []
    for h in hits:
        repo = parse_repo(h.get("url"))
        if not repo or not h.get("author"):
            continue
        rows.append((int(h["objectID"]), repo, h["url"], h.get("title") or "", h["author"],
                     h.get("points") or 0, h.get("num_comments") or 0, h.get("created_at_i")))
    con.executemany("""INSERT INTO stories(id,repo,url,title,author,points,comments,time) VALUES(?,?,?,?,?,?,?,?)
        ON CONFLICT(id) DO UPDATE SET points=excluded.points, comments=excluded.comments,
          title=excluded.title, url=excluded.url, repo=excluded.repo""", rows)
    return len(rows)


def fetch_window(con, after, before, label=""):
    """Walk backwards from `before` to `after`, 1000 stories at a time."""
    cur, total, seen = before, 0, 0
    while cur > after:
        hits = algolia_page(cur, after)
        if not hits:
            break
        total += upsert_stories(con, hits)
        seen += len(hits)
        con.commit()
        oldest = min(h["created_at_i"] for h in hits)
        if len(hits) < 1000:
            break
        # Re-query the oldest second so stories sharing that timestamp aren't lost (upsert dedupes).
        cur = oldest + 1 if oldest + 1 < cur else oldest
        if label:
            log(f"{label} {time.strftime('%Y-%m-%d', time.gmtime(oldest))}  repo-stories so far: {total}")
        time.sleep(0.25)
    return total


def backfill(con):
    start = int(meta_get(con, "backfill_cursor", int(time.time()) + 60))
    log("backfill: walking back from", time.strftime("%Y-%m-%d", time.gmtime(start)))
    year = 365 * 86400
    before = start
    while before > 1160000000:  # HN launched Oct 2006
        after = max(before - year // 4, 1160000000)
        fetch_window(con, after, before, label="backfill")
        before = after
        meta_set(con, "backfill_cursor", before)
        con.commit()
    meta_set(con, "backfill_done", int(time.time()))
    con.commit()


def update_recent(con, days=3):
    """Fetch new stories and refresh points/comments for anything posted in the last few days."""
    latest = con.execute("SELECT max(time) FROM stories").fetchone()[0] or int(time.time()) - days * 86400
    after = min(latest, int(time.time())) - days * 86400
    return fetch_window(con, after, int(time.time()) + 60)


# ---------------------------------------------------------------- live rankings (HN Firebase API)

RANK_LISTS = {"front": "https://hacker-news.firebaseio.com/v0/topstories.json",
              "show": "https://hacker-news.firebaseio.com/v0/showstories.json"}


def track_ranks(con, interval_min):
    """Record where every story sits on the front page and the Show HN page right now.
    Keeps, per story and list: best position (and when), and minutes spent in the top 30 (page one).
    For GitHub posts it also logs the position and live points/comments, for trend lines."""
    now = int(time.time())
    last = int(meta_get(con, "ranks_last_poll", 0) or 0)
    # credit the time since the last poll, but never more than two intervals (e.g. after a restart)
    step = min(max(now - last, 0), interval_min * 120) / 60 if last else interval_min
    gh_ids = set()
    for lst, url in RANK_LISTS.items():
        try:
            ids = http_json(url, retries=2, timeout=30) or []
        except Exception as e:
            log(f"ranks: {lst} fetch failed: {e}")
            continue
        rows = [(sid, lst, pos, now, now, now, step if pos <= 30 else 0, step) for pos, sid in enumerate(ids, 1)]
        con.executemany("""INSERT INTO ranks(id, list, best_pos, best_at, first_seen, last_seen, minutes_top30, minutes_listed)
            VALUES (?,?,?,?,?,?,?,?)
            ON CONFLICT(id, list) DO UPDATE SET
              best_at = CASE WHEN excluded.best_pos < ranks.best_pos THEN excluded.best_at ELSE ranks.best_at END,
              best_pos = min(ranks.best_pos, excluded.best_pos),
              last_seen = excluded.last_seen,
              minutes_top30 = ranks.minutes_top30 + excluded.minutes_top30,
              minutes_listed = ranks.minutes_listed + excluded.minutes_listed""", rows)
        # positions of GitHub posts only (the ids we know)
        known = {r[0] for r in con.execute(
            f"SELECT id FROM stories WHERE id IN ({','.join('?' * len(ids))})", ids)} if ids else set()
        con.executemany("INSERT INTO rank_log(id, list, t, pos) VALUES (?,?,?,?)",
                        [(sid, lst, now, pos) for pos, sid in enumerate(ids, 1) if sid in known])
        gh_ids |= known
    # live points / comments for GitHub posts currently on a list
    if gh_ids:
        def item(i):
            try:
                return http_json(f"https://hacker-news.firebaseio.com/v0/item/{i}.json", retries=2, timeout=20)
            except Exception:
                return None
        with ThreadPoolExecutor(12) as ex:
            items = [x for x in ex.map(item, sorted(gh_ids)) if x and x.get("id")]
        con.executemany("INSERT INTO points_log(id, t, points, comments) VALUES (?,?,?,?)",
                        [(x["id"], now, x.get("score") or 0, x.get("descendants") or 0) for x in items])
        con.executemany("UPDATE stories SET points = max(points, ?), comments = max(comments, ?) WHERE id = ?",
                        [(x.get("score") or 0, x.get("descendants") or 0, x["id"]) for x in items])
        # carry the new numbers into those repos' summary rows now (badges, repo pages, trending), instead of
        # waiting for the next full rebuild; rankings themselves still update with the rebuild
        keys = sorted({r[0] for r in con.execute(
            f"SELECT DISTINCT lower(repo) FROM stories WHERE id IN ({','.join('?' * len(items))})", [x["id"] for x in items])})
        if keys:
            con.execute(f"""UPDATE repos SET
                  points = (SELECT max(points) FROM stories WHERE lower(repo) = repos.key),
                  total_points = (SELECT sum(points) FROM stories WHERE lower(repo) = repos.key),
                  comments = (SELECT sum(comments) FROM stories WHERE lower(repo) = repos.key),
                  show_points = (SELECT points FROM stories WHERE id = repos.show_id),
                  show_comments = (SELECT comments FROM stories WHERE id = repos.show_id),
                  ach_points = coalesce((SELECT points FROM stories WHERE id = repos.ach_id), ach_points)
                WHERE key IN ({','.join('?' * len(keys))})""", keys)
    meta_set(con, "ranks_last_poll", now)
    if not meta_get(con, "ranks_since"):
        meta_set(con, "ranks_since", now)
    # once a day: thin time series older than 7 days to one row per hour
    if int(meta_get(con, "series_pruned", 0) or 0) < now - 86400:
        cutoff = now - 7 * 86400
        con.execute("""DELETE FROM rank_log WHERE t < ? AND rowid NOT IN
            (SELECT min(rowid) FROM rank_log WHERE t < ? GROUP BY id, list, t / 3600)""", (cutoff, cutoff))
        con.execute("""DELETE FROM points_log WHERE t < ? AND rowid NOT IN
            (SELECT min(rowid) FROM points_log WHERE t < ? GROUP BY id, t / 3600)""", (cutoff, cutoff))
        meta_set(con, "series_pruned", now)
    con.commit()


# ---------------------------------------------------------------- karma (HN Firebase API)

def fetch_user(name):
    try:
        d = http_json(FIREBASE_USER.format(urllib.parse.quote(name)), retries=3, timeout=30)
    except Exception:
        return None
    if not d:
        return (name, 0, 0)  # account deleted
    return (name, d.get("karma", 0), d.get("created", 0))


def refresh_karma(con, limit=None, stale_days=7, workers=24):
    now = int(time.time())
    missing = [r[0] for r in con.execute(
        "SELECT DISTINCT s.author FROM stories s LEFT JOIN users u ON u.name=s.author WHERE u.name IS NULL")]
    stale = [r[0] for r in con.execute(
        "SELECT name FROM users WHERE fetched < ? ORDER BY fetched LIMIT ?", (now - stale_days * 86400, limit or 500))]
    names = missing + stale
    if limit:
        names = names[:limit]
    if not names:
        return 0
    log(f"karma: fetching {len(names)} users ({len(missing)} new)")
    done = 0
    with ThreadPoolExecutor(workers) as ex:
        batch = []
        for res in ex.map(fetch_user, names):
            if res:
                batch.append((*res, now))
            if len(batch) >= 500:
                con.executemany("INSERT OR REPLACE INTO users(name,karma,created,fetched) VALUES(?,?,?,?)", batch)
                con.commit()
                done += len(batch)
                batch = []
                log(f"karma: {done}/{len(names)}")
        con.executemany("INSERT OR REPLACE INTO users(name,karma,created,fetched) VALUES(?,?,?,?)", batch)
        con.commit()
        done += len(batch)
    return done


# ---------------------------------------------------------------- GitHub stars (optional)

def refresh_github(con, limit=25000, stale_days=14):
    if not GITHUB_TOKEN:
        meta_set(con, "github_status", "no token set")
        con.commit()
        return 0
    now = int(time.time())
    keys = [r[0] for r in con.execute("""
        SELECT r.key FROM repos r LEFT JOIN github g ON g.key=r.key
        WHERE g.key IS NULL OR ((g.avatar IS NULL OR g.og_custom IS NULL OR g.homepage IS NULL) AND g.missing = 0)
           OR g.fetched < ? OR (r.last_time > ? AND g.fetched < ?) OR (r.last_time > ? AND g.fetched < ?)
        ORDER BY g.fetched IS NOT NULL,
                 (g.avatar IS NOT NULL AND g.og_custom IS NOT NULL AND g.homepage IS NOT NULL),
                 r.points DESC LIMIT ?""",
        (now - stale_days * 86400, now - 30 * 86400, now - 86400, now - 3 * 86400, now - 3600, limit))]
    done = 0
    for i in range(0, len(keys), 80):
        chunk = keys[i:i + 80]
        parts = []
        for j, k in enumerate(chunk):
            owner, name = k.split("/", 1)
            parts.append(f'r{j}: repository(owner: {json.dumps(owner)}, name: {json.dumps(name)}) '
                         '{ stargazerCount isArchived description homepageUrl primaryLanguage { name } '
                         'owner { avatarUrl(size: 80) } openGraphImageUrl usesCustomOpenGraphImage }')
        q = "query {" + "\n".join(parts) + "}"
        try:
            d = http_json("https://api.github.com/graphql", data={"query": q},
                          headers={"Authorization": f"bearer {GITHUB_TOKEN}"}, retries=3)
        except Exception as e:
            log("github: request failed:", e)
            meta_set(con, "github_status", f"error: {e}"[:200])
            con.commit()
            break
        data = d.get("data")
        if not data:  # bad token, rate limit, etc.: keep the repos queued instead of marking them missing
            msg = "; ".join(x.get("message", "") for x in d.get("errors") or []) or "no data returned"
            log("github: error:", msg)
            meta_set(con, "github_status", f"error: {msg}"[:200])
            con.commit()
            break
        rows = []
        for j, k in enumerate(chunk):
            r = data.get(f"r{j}")
            if r:
                homepage = (r.get("homepageUrl") or "").strip()
                if not re.match(r"^https?://", homepage, re.I):
                    homepage = ""
                rows.append((k, r["stargazerCount"], (r.get("primaryLanguage") or {}).get("name"),
                             (r.get("description") or "")[:400], homepage[:1000], int(r["isArchived"]), 0, now,
                             (r.get("owner") or {}).get("avatarUrl"), r.get("openGraphImageUrl"),
                             int(bool(r.get("usesCustomOpenGraphImage")))))
            else:
                rows.append((k, None, None, None, None, None, 1, now, None, None, None))
        con.executemany("""INSERT OR REPLACE INTO github(
            key,stars,lang,descr,homepage,archived,missing,fetched,avatar,og_image,og_custom)
            VALUES(?,?,?,?,?,?,?,?,?,?,?)""", rows)
        day = time.strftime("%Y-%m-%d", time.gmtime(now))
        con.executemany("INSERT OR REPLACE INTO stars_log(key, day, stars) VALUES (?,?,?)",
                        [(r[0], day, r[1]) for r in rows if r[1] is not None])
        con.commit()
        done += len(rows)
        time.sleep(0.5)
    if done:
        log(f"github: refreshed {done} repos")
        meta_set(con, "github_status", f"ok: {done} repos refreshed at {time.strftime('%Y-%m-%d %H:%M UTC', time.gmtime())}")
        con.commit()
    return keys[:done]


# ---------------------------------------------------------------- READMEs

README_NAMES = ["README.md", "readme.md", "Readme.md", "README.markdown", "README.rst", "README.txt", "README"]
README_MAX = 16000  # characters of cleaned text kept per repo


def clean_readme(text):
    """Keep the prose that describes a project; drop badges, images, HTML, URLs and code blocks."""
    if not text:
        return ""
    t = text.replace("\r", "")
    t = re.sub(r"<!--.*?-->", " ", t, flags=re.S)
    t = re.sub(r"^(```|~~~).*?^\1", " ", t, flags=re.S | re.M)      # fenced code blocks
    t = re.sub(r"\[!\[[^\]]*\]\([^)]*\)\]\([^)]*\)", " ", t)            # linked badges
    t = re.sub(r"!\[[^\]]*\]\([^)]*\)", " ", t)                        # images and badges
    t = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", t)                      # [text](url) -> text
    t = re.sub(r"^\[[^\]]+\]:\s*\S+.*$", " ", t, flags=re.M)            # reference-style link definitions
    t = re.sub(r"<[^>]+>", " ", t)                                       # HTML tags
    t = re.sub(r"https?://\S+", " ", t)                                  # bare URLs
    t = re.sub(r"`([^`]*)`", r"\1", t)
    t = re.sub(r"[#*_>|=~-]{2,}", " ", t)                                # markdown/rst decoration
    t = re.sub(r"&[a-z]+;|&#\d+;", " ", t)
    t = re.sub(r"\s+", " ", t).strip()
    return t[:README_MAX]


def _readmes_graphql(chunk):
    """{key: text or None} for a batch of repos, via GitHub GraphQL (needs GITHUB_TOKEN)."""
    parts = []
    for j, k in enumerate(chunk):
        owner, name = k.split("/", 1)
        objs = " ".join(f'f{i}: object(expression: {json.dumps("HEAD:" + n)}) {{ ... on Blob {{ text isBinary }} }}'
                        for i, n in enumerate(README_NAMES))
        parts.append(f"r{j}: repository(owner: {json.dumps(owner)}, name: {json.dumps(name)}) {{ {objs} }}")
    d = http_json("https://api.github.com/graphql", data={"query": "query {" + "\n".join(parts) + "}"},
                  headers={"Authorization": f"bearer {GITHUB_TOKEN}"}, retries=3, timeout=90)
    data = d.get("data")
    if not data:
        raise RuntimeError("; ".join(x.get("message", "") for x in d.get("errors") or []) or "no data returned")
    out = {}
    for j, k in enumerate(chunk):
        repo = data.get(f"r{j}") or {}
        text = None
        for i in range(len(README_NAMES)):
            b = repo.get(f"f{i}")
            if b and not b.get("isBinary") and b.get("text"):
                text = b["text"]
                break
        out[k] = text
    return out


def _readme_raw(key):
    """README text via raw.githubusercontent.com (no token needed). None on network errors."""
    for n in README_NAMES:
        try:
            req = urllib.request.Request(f"https://raw.githubusercontent.com/{key}/HEAD/{n}", headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=30) as r:
                return r.read(400_000).decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            if e.code != 404:
                return None
        except Exception:
            return None
    return ""


def refresh_readmes(con, limit=3000, stale_days=30):
    """Fetch READMEs for repos that don't have one yet (best repos first), then refresh old ones."""
    now = int(time.time())
    keys = [r[0] for r in con.execute("""
        SELECT r.key FROM repos r LEFT JOIN readmes m ON m.key = r.key
        WHERE m.key IS NULL OR m.fetched < ?
        ORDER BY m.key IS NOT NULL, r.points DESC LIMIT ?""", (now - stale_days * 86400, limit))]
    if not keys:
        return 0
    done, err = 0, None
    batch = 20 if GITHUB_TOKEN else 8
    for i in range(0, len(keys), batch):
        chunk = keys[i:i + batch]
        got = None
        if GITHUB_TOKEN:
            try:
                got = _readmes_graphql(chunk)
            except Exception as e:  # e.g. GitHub timing out on huge READMEs: fall back to raw files for this batch
                err = str(e)[:200]
                log("readmes: GraphQL batch failed, using raw files:", err)
        if got is None:
            with ThreadPoolExecutor(8) as ex:
                got = dict(zip(chunk, ex.map(_readme_raw, chunk)))
            got = {k: v for k, v in got.items() if v is not None}  # network errors: try again later
            if not got and len(chunk) > 1:
                err = err or "network errors"
                break
        rows = [(k, clean_readme(v or ""), now, 0 if v else 1) for k, v in got.items()]
        con.executemany("""INSERT INTO readmes(key, text, fetched, missing) VALUES (?,?,?,?)
            ON CONFLICT(key) DO UPDATE SET text = excluded.text, fetched = excluded.fetched, missing = excluded.missing""", rows)
        con.commit()
        done += len(rows)
        if GITHUB_TOKEN:
            time.sleep(0.5)
    have = con.execute("SELECT count(*) FROM readmes WHERE missing = 0").fetchone()[0]
    meta_set(con, "readme_status", f"error: {err}" if err and not done else
             f"ok: {done} fetched at {time.strftime('%Y-%m-%d %H:%M UTC', time.gmtime())}, {have:,} indexed")
    con.commit()
    log(f"readmes: fetched {done}, {have:,} indexed")
    return done


# ---------------------------------------------------------------- derived index

def rebuild(con, keys=None):
    """Recompute per-repo aggregates and the repo search index in one transaction.
    With `keys`, only those repos are recomputed (new posts, fresh points, new stars) and their rankings are kept
    as they were: a few hundred rows instead of all 150k, so it can run every few minutes on a small server.
    The full rebuild (rankings included) runs hourly."""
    t = time.time()
    con.execute("BEGIN IMMEDIATE")
    con.execute("DROP TABLE IF EXISTS temp.only")
    con.execute("CREATE TEMP TABLE only (k TEXT PRIMARY KEY)")
    if keys is not None:
        con.executemany("INSERT OR IGNORE INTO temp.only VALUES (?)", [(k.lower(),) for k in keys])
        con.execute("DROP TABLE IF EXISTS temp.ach")
        con.execute("""CREATE TEMP TABLE ach AS SELECT key AS k, ach_id AS id, ach_points AS points, ach_rank AS rk,
                       ach_period AS per, ach_scope AS sc, ach_date AS dt FROM repos WHERE key IN (SELECT k FROM temp.only)""")
        _fill_repos(con, partial=True)
        meta_set(con, "last_rebuild", int(time.time()))
        con.commit()
        log(f"rebuild: {len(keys)} repos in {time.time() - t:.1f}s")
        return
    # Each repo's best achievement: its rank among GitHub posts on HN (by points) for the day / week / month /
    # year of the post, or among Show HN posts, or its best live position on the front page / Show HN page.
    # Lower score = more impressive (a #2 of the year beats a #1 of the day).
    con.execute("DROP TABLE IF EXISTS temp.ach")
    con.execute("""
        CREATE TEMP TABLE ach AS
        WITH s AS (
          SELECT id, lower(repo) AS k, points, (title LIKE 'Show HN%') AS sh,
                 date(time, 'unixepoch') AS d, date(time, 'unixepoch', '-6 days', 'weekday 1') AS w,
                 strftime('%Y-%m', time, 'unixepoch') AS m, strftime('%Y', time, 'unixepoch') AS y
          FROM stories WHERE points >= 20
        ), r AS (
          SELECT *, rank() OVER (PARTITION BY d ORDER BY points DESC) AS rd,
                    rank() OVER (PARTITION BY w ORDER BY points DESC) AS rw,
                    rank() OVER (PARTITION BY m ORDER BY points DESC) AS rm,
                    rank() OVER (PARTITION BY y ORDER BY points DESC) AS ry,
                    rank() OVER (PARTITION BY sh, d ORDER BY points DESC) AS sd,
                    rank() OVER (PARTITION BY sh, w ORDER BY points DESC) AS sw,
                    rank() OVER (PARTITION BY sh, m ORDER BY points DESC) AS sm,
                    rank() OVER (PARTITION BY sh, y ORDER BY points DESC) AS sy
          FROM s
        ), c AS (
          SELECT k, id, points, rd AS rk, 'day' AS per, 'all' AS sc, d AS dt, rd * 10.0 AS score FROM r WHERE rd <= 10
          UNION ALL SELECT k, id, points, rw, 'week', 'all', w, rw * 4.0 FROM r WHERE rw <= 10
          UNION ALL SELECT k, id, points, rm, 'month', 'all', m, rm * 2.0 FROM r WHERE rm <= 10
          UNION ALL SELECT k, id, points, ry, 'year', 'all', y, ry * 1.0 FROM r WHERE ry <= 10
          UNION ALL SELECT k, id, points, sd, 'day', 'show', d, sd * 20.0 FROM r WHERE sh AND sd <= 10
          UNION ALL SELECT k, id, points, sw, 'week', 'show', w, sw * 8.0 FROM r WHERE sh AND sw <= 10
          UNION ALL SELECT k, id, points, sm, 'month', 'show', m, sm * 4.0 FROM r WHERE sh AND sm <= 10
          UNION ALL SELECT k, id, points, sy, 'year', 'show', y, sy * 2.0 FROM r WHERE sh AND sy <= 10
          UNION ALL SELECT lower(st.repo), st.id, st.points, rk.best_pos, 'live', rk.list,
                           date(rk.best_at, 'unixepoch'), rk.best_pos * (CASE rk.list WHEN 'front' THEN 1.5 ELSE 3.0 END)
                    FROM ranks rk JOIN stories st ON st.id = rk.id WHERE rk.best_pos <= 30 AND st.points >= 10
        )
        SELECT k, id, points, rk, per, sc, dt FROM (
          SELECT *, row_number() OVER (PARTITION BY k ORDER BY score, rk, points DESC) AS rn FROM c
        ) WHERE rn = 1
    """)
    _fill_repos(con, partial=False)
    meta_set(con, "last_rebuild", int(time.time()))
    meta_set(con, "last_full_rebuild", int(time.time()))
    con.commit()
    log(f"rebuild: {con.execute('SELECT count(*) FROM repos').fetchone()[0]} repos in {time.time() - t:.1f}s")


def _fill_repos(con, partial):
    """(Re)write rows of `repos` and `repos_fts` from stories: all of them, or only the keys in temp.only."""
    only = "WHERE lower(st.repo) IN (SELECT k FROM temp.only)" if partial else ""
    if partial:
        con.execute("DELETE FROM repos WHERE key IN (SELECT k FROM temp.only)")
        con.execute("DELETE FROM repos_fts WHERE key IN (SELECT k FROM temp.only)")
    else:
        con.execute("DELETE FROM repos")
    con.execute(f"""
        INSERT INTO repos(key, repo, owner, name, subs, points, total_points, comments, first_time, last_time,
                          top_id, top_title, top_author, karma, max_karma, stars, lang, descr, homepage,
                          kinds, show_id, show_title, show_points, show_comments, show_author, show_karma,
                          ach_id, ach_points, ach_rank, ach_period, ach_scope, ach_date, avatar, og_image, og_custom)
        WITH s AS (
          SELECT st.*, lower(st.repo) AS k, coalesce(u.karma, 0) AS karma,
                 row_number() OVER (PARTITION BY lower(st.repo) ORDER BY st.points DESC, st.time) AS rn
          FROM stories st LEFT JOIN users u ON u.name = st.author {only}
        ), agg AS (
          SELECT k, count(*) subs, max(points) points, sum(points) total_points, sum(comments) comments,
                 min(time) first_time, max(time) last_time, max(karma) max_karma,
                 ',' || (CASE WHEN max(title LIKE 'Show HN%') THEN 'show,' ELSE '' END)
                     || (CASE WHEN max(title LIKE 'Launch HN%') THEN 'launch,' ELSE '' END)
                     || (CASE WHEN max(title LIKE 'Ask HN%') THEN 'ask,' ELSE '' END)
                     || (CASE WHEN max(title LIKE 'Tell HN%') THEN 'tell,' ELSE '' END) AS kinds
          FROM s GROUP BY k
        ), sh AS (
          SELECT k, id, title, points, comments, author, karma,
                 row_number() OVER (PARTITION BY k ORDER BY points DESC, time) AS rn
          FROM s WHERE title LIKE 'Show HN%'
        )
        SELECT a.k, t.repo, substr(t.repo, 1, instr(t.repo, '/') - 1), substr(t.repo, instr(t.repo, '/') + 1),
               a.subs, a.points, a.total_points, a.comments, a.first_time, a.last_time,
               t.id, t.title, t.author, t.karma, a.max_karma, g.stars, g.lang, g.descr, g.homepage,
               a.kinds, sh.id, sh.title, sh.points, sh.comments, sh.author, sh.karma,
               ac.id, ac.points, ac.rk, ac.per, ac.sc, ac.dt, g.avatar, g.og_image, g.og_custom
        FROM agg a JOIN s t ON t.k = a.k AND t.rn = 1
        LEFT JOIN sh ON sh.k = a.k AND sh.rn = 1
        LEFT JOIN temp.ach ac ON ac.k = a.k
        LEFT JOIN github g ON g.key = a.k
    """)
    if not partial:
        con.execute("DELETE FROM repos_fts")
    con.execute(f"""
        INSERT INTO repos_fts(key, repo, titles, descr)
        SELECT r.key, replace(r.repo, '/', ' ') || ' ' || r.repo, t.titles, coalesce(r.descr, '')
        FROM repos r JOIN (SELECT lower(st.repo) AS k, group_concat(st.title, ' | ') AS titles
                           FROM stories st {only} GROUP BY lower(st.repo)) t ON t.k = r.key
    """)


def update(con, karma_limit=None):
    n = update_recent(con)
    log(f"update: {n} recent repo-stories fetched")
    refresh_karma(con, limit=karma_limit)
    gh = refresh_github(con) or []
    # Full rebuild (all repos, rankings) once an hour; in between, only the repos that can have changed:
    # posted in the last 3 days, or with fresh GitHub data.
    if int(meta_get(con, "last_full_rebuild", 0) or 0) < time.time() - 3600:
        rebuild(con)
    else:
        recent = [r[0] for r in con.execute(
            "SELECT DISTINCT lower(repo) FROM stories WHERE time > ?", (int(time.time()) - 3 * 86400,))]
        rebuild(con, keys=sorted(set(recent) | {k.lower() for k in gh}))
    refresh_readmes(con)  # incremental index: no rebuild needed
    meta_set(con, "last_update", int(time.time()))
    con.commit()


def checkpoint(con):
    """Copy the write-ahead log into the database and empty it. Without this the log only grows while the site
    is being read (it reached 9 GB once), and every read gets slower."""
    try:
        busy, frames, done = con.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        if busy:
            con.execute("PRAGMA wal_checkpoint(PASSIVE)")
    except Exception as e:
        log("checkpoint failed:", e)


def daemon(minutes=10, rank_minutes=1):
    """All background work, meant to run as its own low-priority process next to the web server."""
    import threading

    def ranks_loop():
        con = connect()
        n = 0
        while True:
            try:
                track_ranks(con, rank_minutes)
            except Exception as e:
                log("ranks: error:", e)
            n += 1
            if n % 5 == 0:
                checkpoint(con)
            time.sleep(rank_minutes * 60)

    if rank_minutes > 0:
        threading.Thread(target=ranks_loop, daemon=True).start()
    while True:
        if minutes <= 0:
            time.sleep(3600)
            continue
        try:
            con = connect()
            if not meta_get(con, "backfill_done"):
                log("daemon: no data yet, running backfill (takes ~10-20 min)")
                backfill(con)
                rebuild(con)  # show results now; karma fills in next
                refresh_karma(con)
                rebuild(con)
            update(con)
            checkpoint(con)
            con.close()
        except Exception as e:
            log("daemon: update failed:", e)
        time.sleep(minutes * 60)


def stats(con):
    q = lambda s: con.execute(s).fetchone()[0]
    return {
        "stories": q("SELECT count(*) FROM stories"),
        "repos": q("SELECT count(*) FROM repos"),
        "users": q("SELECT count(*) FROM users"),
        "with_stars": q("SELECT count(*) FROM github WHERE stars IS NOT NULL"),
        "first": q("SELECT min(time) FROM stories"),
        "last": q("SELECT max(time) FROM stories"),
        "last_update": int(meta_get(con, "last_update", 0) or 0),
        "github_status": meta_get(con, "github_status", "not run yet"),
        "readme_status": meta_get(con, "readme_status", "not run yet"),
        "with_readme": con.execute("SELECT count(*) FROM readmes WHERE missing = 0").fetchone()[0],
        "version": meta_get(con, "last_rebuild", "0"),
        "ranks_since": int(meta_get(con, "ranks_since", 0) or 0),
    }


def main():
    cmd = sys.argv[1] if len(sys.argv) > 1 else "help"
    con = connect()
    if cmd == "backfill":
        backfill(con)
        refresh_karma(con)
        rebuild(con)
        refresh_github(con, limit=10 ** 9) and rebuild(con)
        meta_set(con, "last_update", int(time.time()))
        con.commit()
    elif cmd == "daemon":
        daemon(float(sys.argv[2]) if len(sys.argv) > 2 else 10, float(sys.argv[3]) if len(sys.argv) > 3 else 2)
    elif cmd == "update":
        update(con)
    elif cmd == "karma":
        refresh_karma(con)
        rebuild(con)
    elif cmd == "readmes":
        refresh_readmes(con, limit=int(sys.argv[2]) if len(sys.argv) > 2 else 10 ** 9)
    elif cmd == "github":
        refresh_github(con, limit=10 ** 9)
        rebuild(con)
    elif cmd == "rebuild":
        rebuild(con)
    elif cmd == "stats":
        print(json.dumps(stats(con), indent=2))
    else:
        print(__doc__)


if __name__ == "__main__":
    main()
