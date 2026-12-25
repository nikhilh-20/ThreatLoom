import hashlib
import json as _json
import re
import sqlite3
import os
import threading

from config import DATA_DIR
from mitre_data import KNOWN_THREAT_ACTORS, KNOWN_SOFTWARE

DB_PATH = os.path.join(DATA_DIR, "threatlandscape.db")

_local = threading.local()


def get_connection():
    """Get or create a thread-local SQLite database connection.

    Each thread receives its own connection with WAL journal mode and
    foreign keys enabled. Connections are cached in thread-local storage.

    Returns:
        A ``sqlite3.Connection`` with ``Row`` row factory.
    """
    if not hasattr(_local, "conn") or _local.conn is None:
        _local.conn = sqlite3.connect(DB_PATH, check_same_thread=False)
        _local.conn.row_factory = sqlite3.Row
        _local.conn.execute("PRAGMA journal_mode=WAL")
        _local.conn.execute("PRAGMA foreign_keys=ON")
    return _local.conn


def init_db():
    """Initialize the database schema.

    Creates all tables and indexes if they do not already exist:
    ``sources``, ``articles``, ``summaries``, ``article_correlations``,
    ``category_insights``, ``article_embeddings``, and
    ``article_dedup_embeddings``.
    """
    conn = get_connection()
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS sources (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            url TEXT NOT NULL UNIQUE,
            enabled INTEGER DEFAULT 1,
            last_fetched TIMESTAMP
        );

        CREATE TABLE IF NOT EXISTS articles (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            source_id INTEGER NOT NULL,
            title TEXT NOT NULL,
            url TEXT NOT NULL UNIQUE,
            author TEXT,
            published_date TIMESTAMP,
            fetched_date TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            content_raw TEXT,
            image_url TEXT,
            FOREIGN KEY (source_id) REFERENCES sources(id)
        );

        CREATE TABLE IF NOT EXISTS summaries (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            article_id INTEGER NOT NULL UNIQUE,
            summary_text TEXT NOT NULL,
            key_points TEXT,
            tags TEXT,
            novelty_notes TEXT,
            network_traffic_reason TEXT,
            model_used TEXT,
            created_date TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (article_id) REFERENCES articles(id)
        );

        CREATE TABLE IF NOT EXISTS article_correlations (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            article_id_1 INTEGER NOT NULL,
            article_id_2 INTEGER NOT NULL,
            correlation_type TEXT,
            confidence REAL,
            description TEXT,
            created_date TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (article_id_1) REFERENCES articles(id),
            FOREIGN KEY (article_id_2) REFERENCES articles(id)
        );

        CREATE TABLE IF NOT EXISTS category_insights (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            category_name TEXT NOT NULL UNIQUE,
            trend_text TEXT,
            forecast_text TEXT,
            article_count INTEGER,
            article_hash TEXT,
            model_used TEXT,
            created_date TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );

        CREATE TABLE IF NOT EXISTS trend_analyses (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            category_name TEXT NOT NULL,
            period_type TEXT NOT NULL,
            period_label TEXT NOT NULL,
            trend_text TEXT,
            article_count INTEGER,
            article_hash TEXT,
            model_used TEXT,
            created_date TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(category_name, period_type, period_label)
        );

        CREATE TABLE IF NOT EXISTS article_embeddings (
            article_id INTEGER PRIMARY KEY,
            embedding BLOB NOT NULL,
            model_used TEXT NOT NULL,
            created_date TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (article_id) REFERENCES articles(id)
        );

        CREATE TABLE IF NOT EXISTS article_dedup_embeddings (
            article_id INTEGER PRIMARY KEY,
            embedding BLOB NOT NULL,
            model_used TEXT NOT NULL,
            created_date TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (article_id) REFERENCES articles(id)
        );

        CREATE TABLE IF NOT EXISTS digest_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            sent_at TEXT NOT NULL,
            article_ids TEXT NOT NULL,
            story_count INTEGER NOT NULL,
            status TEXT DEFAULT 'sent'
        );

        CREATE INDEX IF NOT EXISTS idx_articles_url ON articles(url);
        CREATE INDEX IF NOT EXISTS idx_articles_source ON articles(source_id);
        CREATE INDEX IF NOT EXISTS idx_articles_published ON articles(published_date DESC);
        CREATE INDEX IF NOT EXISTS idx_summaries_article ON summaries(article_id);
    """)
    conn.commit()

    # Migrations: add columns that may not exist in older databases
    for col_sql in [
        "ALTER TABLE summaries ADD COLUMN network_traffic_reason TEXT",
        "ALTER TABLE articles ADD COLUMN duplicate_of_id INTEGER",
    ]:
        try:
            conn.execute(col_sql)
            conn.commit()
        except Exception:
            pass  # Column already exists


def upsert_source(name, url, enabled=True):
    """Insert a source or update it if the URL already exists.

    Args:
        name: Display name of the feed source.
        url: Feed URL (used as the unique key).
        enabled: Whether the source is active.

    Returns:
        The integer ID of the upserted source row.
    """
    conn = get_connection()
    conn.execute(
        "INSERT INTO sources (name, url, enabled) VALUES (?, ?, ?) "
        "ON CONFLICT(url) DO UPDATE SET name=excluded.name, enabled=excluded.enabled",
        (name, url, int(enabled)),
    )
    conn.commit()
    row = conn.execute("SELECT id FROM sources WHERE url = ?", (url,)).fetchone()
    return row["id"]


def get_source_id(url):
    """Look up a source's ID by its URL.

    Args:
        url: The feed URL to search for.

    Returns:
        The integer source ID, or None if not found.
    """
    conn = get_connection()
    row = conn.execute("SELECT id FROM sources WHERE url = ?", (url,)).fetchone()
    return row["id"] if row else None


def get_source_last_fetched(source_id):
    """Get the ``last_fetched`` timestamp for a source.

    Args:
        source_id: The source's integer ID.

    Returns:
        The ISO-format timestamp string, or None if never fetched.
    """
    conn = get_connection()
    row = conn.execute("SELECT last_fetched FROM sources WHERE id = ?", (source_id,)).fetchone()
    return row["last_fetched"] if row and row["last_fetched"] else None


def article_exists(url):
    """Check whether an article with the given URL already exists.

    Args:
        url: The article URL to check.

    Returns:
        True if the article exists in the database.
    """
    conn = get_connection()
    row = conn.execute("SELECT 1 FROM articles WHERE url = ?", (url,)).fetchone()
    return row is not None


def insert_article(source_id, title, url, author=None, published_date=None, image_url=None):
    """Insert a new article into the database.

    Skips insertion if an article with the same URL already exists.

    Args:
        source_id: Foreign key to the source that produced this article.
        title: Article headline.
        url: Original article URL (unique constraint).
        author: Article author name.
        published_date: ISO-format publication date string.
        image_url: Thumbnail or hero image URL.

    Returns:
        The new article's integer ID, or None if it already exists or
        insertion fails due to an integrity error.
    """
    if article_exists(url):
        return None
    conn = get_connection()
    try:
        cur = conn.execute(
            "INSERT INTO articles (source_id, title, url, author, published_date, image_url) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (source_id, title, url, author, published_date, image_url),
        )
        conn.commit()
        return cur.lastrowid
    except sqlite3.IntegrityError:
        return None


def update_article_content(article_id, content_raw):
    """Store scraped article text.

    Args:
        article_id: The article's integer ID.
        content_raw: The scraped article text (may be empty string).
    """
    conn = get_connection()
    conn.execute("UPDATE articles SET content_raw = ? WHERE id = ?", (content_raw, article_id))
    conn.commit()


def update_source_fetched(source_id):
    """Update a source's ``last_fetched`` timestamp to now.

    Args:
        source_id: The source's integer ID.
    """
    conn = get_connection()
    conn.execute(
        "UPDATE sources SET last_fetched = CURRENT_TIMESTAMP WHERE id = ?", (source_id,)
    )
    conn.commit()


def get_articles(source_id=None, search=None, tag=None, page=1, limit=20):
    """Retrieve a paginated list of articles with optional filtering.

    Joins articles with their source and summary data. Supports
    filtering by source, full-text search across title/summary/tags,
    and exact tag matching.

    Args:
        source_id: Filter by this source ID.
        search: Substring to search in title, summary, or tags.
        tag: Exact tag string to filter by (JSON substring match).
        page: Page number (1-indexed).
        limit: Maximum articles per page.

    Returns:
        List of article dicts with source and summary fields.
    """
    conn = get_connection()
    query = """
        SELECT a.id, a.title, a.url, a.author, a.published_date, a.fetched_date,
               a.image_url, s.name as source_name,
               sm.summary_text, sm.key_points, sm.tags, sm.novelty_notes
        FROM articles a
        JOIN sources s ON a.source_id = s.id
        LEFT JOIN summaries sm ON sm.article_id = a.id
        WHERE 1=1
    """
    params = []

    if source_id:
        query += " AND a.source_id = ?"
        params.append(source_id)

    if search:
        query += " AND (a.title LIKE ? OR sm.summary_text LIKE ? OR sm.tags LIKE ?)"
        like = f"%{search}%"
        params.extend([like, like, like])

    if tag:
        query += " AND sm.tags LIKE ?"
        params.append(f'%"{tag}"%')

    query += " ORDER BY a.published_date DESC NULLS LAST, a.fetched_date DESC"
    query += " LIMIT ? OFFSET ?"
    params.extend([limit, (page - 1) * limit])

    rows = conn.execute(query, params).fetchall()
    return [dict(r) for r in rows]


def get_article(article_id):
    """Retrieve a single article with its source and summary data.

    Args:
        article_id: The article's integer ID.

    Returns:
        An article dict with source name and summary fields, or None
        if the article does not exist.
    """
    conn = get_connection()
    row = conn.execute(
        """
        SELECT a.*, s.name as source_name,
               sm.summary_text, sm.key_points, sm.tags, sm.novelty_notes,
               sm.network_traffic_reason, sm.model_used
        FROM articles a
        JOIN sources s ON a.source_id = s.id
        LEFT JOIN summaries sm ON sm.article_id = a.id
        WHERE a.id = ?
        """,
        (article_id,),
    ).fetchone()
    return dict(row) if row else None


def save_summary(article_id, summary_text, key_points, tags, novelty_notes, model_used,
                 network_traffic_reason=None):
    """Upsert a summary for an article.

    Inserts a new summary or updates an existing one if the article
    already has a summary (ON CONFLICT on ``article_id``).

    Args:
        article_id: The article's integer ID.
        summary_text: Markdown-formatted summary text.
        key_points: JSON string of attack flow steps or bullet points.
        tags: JSON array string of categorization tags.
        novelty_notes: What is novel about this threat, or None.
        model_used: The OpenAI model name, or ``"failed"``.
        network_traffic_reason: 1-3 sentence explanation of why the
            network-traffic tag was applied, or None.
    """
    conn = get_connection()
    conn.execute(
        "INSERT INTO summaries (article_id, summary_text, key_points, tags, novelty_notes, "
        "network_traffic_reason, model_used) "
        "VALUES (?, ?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(article_id) DO UPDATE SET "
        "summary_text=excluded.summary_text, key_points=excluded.key_points, "
        "tags=excluded.tags, novelty_notes=excluded.novelty_notes, "
        "network_traffic_reason=excluded.network_traffic_reason, "
        "model_used=excluded.model_used, created_date=CURRENT_TIMESTAMP",
        (article_id, summary_text, key_points, tags, novelty_notes,
         network_traffic_reason, model_used),
    )
    conn.commit()


def get_unsummarized_articles(limit=10, article_ids=None):
    """Fetch articles that have scraped content but no summary yet.

    Args:
        limit: Maximum number of articles to return.
        article_ids: Optional list of article IDs to restrict results to.

    Returns:
        List of dicts with ``id``, ``title``, ``url``, ``content_raw``, and
        ``source_name``.
    """
    conn = get_connection()
    if article_ids:
        placeholders = ",".join("?" * len(article_ids))
        rows = conn.execute(
            f"""
            SELECT a.id, a.title, a.url, a.content_raw, s.name AS source_name
            FROM articles a
            JOIN sources s ON a.source_id = s.id
            LEFT JOIN summaries sm ON sm.article_id = a.id
            WHERE sm.id IS NULL AND a.content_raw IS NOT NULL AND a.content_raw != ''
              AND a.duplicate_of_id IS NULL
              AND a.id IN ({placeholders})
            ORDER BY a.fetched_date DESC
            LIMIT ?
            """,
            (*article_ids, limit),
        ).fetchall()
    else:
        rows = conn.execute(
            """
            SELECT a.id, a.title, a.url, a.content_raw, s.name AS source_name
            FROM articles a
            JOIN sources s ON a.source_id = s.id
            LEFT JOIN summaries sm ON sm.article_id = a.id
            WHERE sm.id IS NULL AND a.content_raw IS NOT NULL AND a.content_raw != ''
              AND a.duplicate_of_id IS NULL
            ORDER BY a.fetched_date DESC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
    return [dict(r) for r in rows]


def get_unscraped_articles(limit=20, article_ids=None):
    """Fetch articles that have not been scraped yet.

    Args:
        limit: Maximum number of articles to return.
        article_ids: Optional list of article IDs to restrict results to.

    Returns:
        List of dicts with ``id`` and ``url``.
    """
    conn = get_connection()
    if article_ids:
        placeholders = ",".join("?" * len(article_ids))
        rows = conn.execute(
            f"""
            SELECT id, url FROM articles
            WHERE content_raw IS NULL
              AND id IN ({placeholders})
            ORDER BY fetched_date DESC
            LIMIT ?
            """,
            (*article_ids, limit),
        ).fetchall()
    else:
        rows = conn.execute(
            """
            SELECT id, url FROM articles
            WHERE content_raw IS NULL
            ORDER BY fetched_date DESC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
    return [dict(r) for r in rows]


def get_sources():
    """Retrieve all feed sources ordered by name.

    Returns:
        List of source dicts with all columns.
    """
    conn = get_connection()
    rows = conn.execute("SELECT * FROM sources ORDER BY name").fetchall()
    return [dict(r) for r in rows]


def get_unsummarized_count():
    """Count articles with scraped content but no summary."""
    conn = get_connection()
    return conn.execute(
        """
        SELECT COUNT(*) as c FROM articles a
        LEFT JOIN summaries sm ON sm.article_id = a.id
        WHERE sm.id IS NULL AND a.content_raw IS NOT NULL AND a.content_raw != ''
          AND a.duplicate_of_id IS NULL
        """
    ).fetchone()["c"]


def get_scrape_failed_count():
    """Count articles where scraping was attempted but returned empty content."""
    conn = get_connection()
    return conn.execute(
        "SELECT COUNT(*) as c FROM articles WHERE content_raw = ''"
    ).fetchone()["c"]


def get_failure_articles(failure_type, page, limit):
    """Return a paginated list of articles for a given failure type.

    Args:
        failure_type: One of 'unsummarized', 'scrape_failed', 'failed_summaries'.
        page: 1-based page number.
        limit: Number of results per page.

    Returns:
        Dict with keys ``articles`` (list of dicts) and ``total`` (int).
    """
    conn = get_connection()
    offset = (page - 1) * limit

    source_join = "LEFT JOIN sources s ON s.id = a.source_id "

    if failure_type == "unsummarized":
        base_where = (
            "FROM articles a "
            "LEFT JOIN summaries sm ON sm.article_id = a.id "
            f"{source_join}"
            "WHERE sm.id IS NULL AND a.content_raw IS NOT NULL AND a.content_raw != ''"
        )
        total = conn.execute(f"SELECT COUNT(*) as c {base_where}").fetchone()["c"]
        rows = conn.execute(
            f"SELECT a.id, a.title, a.url, a.fetched_date, s.name as source_name {base_where} "
            "ORDER BY a.fetched_date DESC LIMIT ? OFFSET ?",
            (limit, offset),
        ).fetchall()
    elif failure_type == "scrape_failed":
        total = conn.execute(
            "SELECT COUNT(*) as c FROM articles WHERE content_raw = ''"
        ).fetchone()["c"]
        rows = conn.execute(
            f"SELECT a.id, a.title, a.url, a.fetched_date, s.name as source_name "
            f"FROM articles a {source_join}"
            "WHERE a.content_raw = '' ORDER BY a.fetched_date DESC LIMIT ? OFFSET ?",
            (limit, offset),
        ).fetchall()
    else:  # failed_summaries
        base_where = (
            "FROM articles a "
            "JOIN summaries sm ON sm.article_id = a.id "
            f"{source_join}"
            "WHERE (sm.model_used = 'failed' OR sm.summary_text IS NULL OR sm.summary_text = '') "
            "AND a.content_raw IS NOT NULL AND a.content_raw != ''"
        )
        total = conn.execute(f"SELECT COUNT(*) as c {base_where}").fetchone()["c"]
        rows = conn.execute(
            f"SELECT a.id, a.title, a.url, a.fetched_date, s.name as source_name {base_where} "
            "ORDER BY a.fetched_date DESC LIMIT ? OFFSET ?",
            (limit, offset),
        ).fetchall()

    return {
        "articles": [dict(r) for r in rows],
        "total": total,
    }


def reset_scrape_failed_articles(article_ids):
    """Reset content_raw to NULL for scrape-failed articles so they can be re-scraped.

    Args:
        article_ids: List of integer article IDs.
    """
    if not article_ids:
        return
    conn = get_connection()
    placeholders = ",".join("?" * len(article_ids))
    conn.execute(
        f"UPDATE articles SET content_raw = NULL WHERE id IN ({placeholders})",
        article_ids,
    )
    conn.commit()


def delete_failed_summaries(article_ids):
    """Delete failed summary rows so articles can be re-summarized.

    Args:
        article_ids: List of integer article IDs.
    """
    if not article_ids:
        return
    conn = get_connection()
    placeholders = ",".join("?" * len(article_ids))
    conn.execute(
        f"DELETE FROM summaries WHERE article_id IN ({placeholders}) "
        "AND (model_used = 'failed' OR summary_text IS NULL OR summary_text = '')",
        article_ids,
    )
    conn.commit()


def get_stats():
    """Compute aggregate statistics for the dashboard.

    Returns:
        A dict with keys ``total_articles``, ``total_sources``,
        ``total_summaries``, ``articles_last_24h``, ``unsummarized``,
        ``scrape_failed``, ``failed_summaries``, ``total_embedded``, and
        ``unembedded``.
    """
    conn = get_connection()
    total_articles = conn.execute("SELECT COUNT(*) as c FROM articles").fetchone()["c"]
    total_sources = conn.execute("SELECT COUNT(*) as c FROM sources WHERE enabled=1").fetchone()["c"]
    total_summaries = conn.execute(
        "SELECT COUNT(*) as c FROM summaries "
        "WHERE model_used != 'failed' AND summary_text IS NOT NULL AND summary_text != ''"
    ).fetchone()["c"]
    recent = conn.execute(
        "SELECT COUNT(*) as c FROM articles WHERE fetched_date >= datetime('now', '-24 hours')"
    ).fetchone()["c"]
    unsummarized = get_unsummarized_count()
    scrape_failed = get_scrape_failed_count()
    failed_summaries = conn.execute(
        "SELECT COUNT(*) as c FROM summaries sm "
        "JOIN articles a ON a.id = sm.article_id "
        "WHERE (sm.model_used = 'failed' OR sm.summary_text IS NULL OR sm.summary_text = '') "
        "AND a.content_raw IS NOT NULL AND a.content_raw != ''"
    ).fetchone()["c"]
    embedding_stats = get_embedding_stats()
    return {
        "total_articles": total_articles,
        "total_sources": total_sources,
        "total_summaries": total_summaries,
        "articles_last_24h": recent,
        "unsummarized": unsummarized,
        "scrape_failed": scrape_failed,
        "failed_summaries": failed_summaries,
        "total_embedded": embedding_stats["total_embedded"],
        "unembedded": embedding_stats["total_summarized"] - embedding_stats["total_embedded"],
    }


def save_embedding(article_id, embedding_bytes, model_used):
    """Upsert an embedding BLOB for an article.

    Args:
        article_id: The article's integer ID.
        embedding_bytes: Raw bytes of the float32 numpy embedding vector.
        model_used: The embedding model name (e.g. ``"text-embedding-3-small"``).
    """
    conn = get_connection()
    conn.execute(
        "INSERT INTO article_embeddings (article_id, embedding, model_used) "
        "VALUES (?, ?, ?) "
        "ON CONFLICT(article_id) DO UPDATE SET "
        "embedding=excluded.embedding, model_used=excluded.model_used, "
        "created_date=CURRENT_TIMESTAMP",
        (article_id, embedding_bytes, model_used),
    )
    conn.commit()


def save_dedup_embedding(article_id, embedding_bytes, model_used):
    """Upsert a pre-summary dedup embedding BLOB for an article.

    Stored separately from ``article_embeddings`` (which holds post-summary
    title+summary vectors used by semantic search); this table holds
    title+content vectors computed before summarization for duplicate
    detection.

    Args:
        article_id: The article's integer ID.
        embedding_bytes: Raw bytes of the float32 numpy embedding vector.
        model_used: The embedding model name (e.g. ``"text-embedding-3-small"``).
    """
    conn = get_connection()
    conn.execute(
        "INSERT INTO article_dedup_embeddings (article_id, embedding, model_used) "
        "VALUES (?, ?, ?) "
        "ON CONFLICT(article_id) DO UPDATE SET "
        "embedding=excluded.embedding, model_used=excluded.model_used, "
        "created_date=CURRENT_TIMESTAMP",
        (article_id, embedding_bytes, model_used),
    )
    conn.commit()


def get_dedup_candidates(limit=None):
    """Fetch scraped, unsummarized articles not yet marked as duplicates.

    These are the candidates for the pre-summary dedup pass.

    Args:
        limit: Optional maximum number of candidates to return.

    Returns:
        List of dicts with ``id``, ``title``, ``content_raw``,
        ``published_date``, and ``fetched_date``.
    """
    conn = get_connection()
    query = """
        SELECT a.id, a.title, a.content_raw, a.published_date, a.fetched_date
        FROM articles a
        LEFT JOIN summaries sm ON sm.article_id = a.id
        WHERE sm.id IS NULL AND a.content_raw IS NOT NULL AND a.content_raw != ''
          AND a.duplicate_of_id IS NULL
        ORDER BY a.fetched_date DESC
    """
    params = []
    if limit is not None:
        query += " LIMIT ?"
        params.append(limit)
    rows = conn.execute(query, params).fetchall()
    return [dict(r) for r in rows]


def get_dedup_reference_embeddings(cutoff_iso):
    """Fetch dedup embeddings of already-summarized, non-duplicate articles.

    Used as the reference set for the cross-run dedup pass: a fresh candidate
    matching one of these is the duplicate (the reference is already
    summarized and should not be re-summarized).

    Args:
        cutoff_iso: ISO-format timestamp; only articles fetched at or after
            this time are considered.

    Returns:
        List of dicts with ``article_id``, ``embedding`` (raw bytes),
        ``published_date``, and ``fetched_date``.
    """
    conn = get_connection()
    rows = conn.execute(
        """
        SELECT de.article_id, de.embedding, a.published_date, a.fetched_date
        FROM article_dedup_embeddings de
        JOIN articles a ON a.id = de.article_id
        JOIN summaries sm ON sm.article_id = a.id
        WHERE a.fetched_date >= ?
          AND a.duplicate_of_id IS NULL
          AND sm.model_used != 'failed'
        """,
        (cutoff_iso,),
    ).fetchall()
    return [dict(r) for r in rows]


def set_duplicate_of(dup_id, kept_id):
    """Mark an article as a duplicate of another (the kept representative).

    Args:
        dup_id: ID of the article being marked as a duplicate.
        kept_id: ID of the article retained as the canonical version.
    """
    conn = get_connection()
    conn.execute(
        "UPDATE articles SET duplicate_of_id = ? WHERE id = ?",
        (kept_id, dup_id),
    )
    conn.commit()


def save_correlation(article_id_1, article_id_2, correlation_type, confidence, description):
    """Insert a correlation linking two articles.

    Args:
        article_id_1: First (kept/canonical) article ID.
        article_id_2: Second (related/duplicate) article ID.
        correlation_type: Kind of correlation (e.g. ``"duplicate"``).
        confidence: Confidence score (e.g. cosine similarity, 0.0--1.0).
        description: Human-readable description of the correlation.
    """
    conn = get_connection()
    conn.execute(
        "INSERT INTO article_correlations "
        "(article_id_1, article_id_2, correlation_type, confidence, description) "
        "VALUES (?, ?, ?, ?, ?)",
        (article_id_1, article_id_2, correlation_type, confidence, description),
    )
    conn.commit()


def get_duplicate_articles(article_id):
    """Return articles marked as duplicate coverage of the given article.

    Reads the ``article_correlations`` table for ``"duplicate"`` links where
    the given article is the kept/canonical one, then resolves the duplicates'
    source and title data for display.

    Args:
        article_id: The kept article's integer ID.

    Returns:
        List of article dicts (as from ``get_articles_by_ids``) for the
        duplicates, or an empty list if there are none.
    """
    conn = get_connection()
    rows = conn.execute(
        "SELECT article_id_2 FROM article_correlations "
        "WHERE correlation_type = 'duplicate' AND article_id_1 = ?",
        (article_id,),
    ).fetchall()
    dup_ids = [r["article_id_2"] for r in rows]
    if not dup_ids:
        return []
    return get_articles_by_ids(dup_ids)


def get_all_embeddings(model_used=None):
    """Fetch all stored embeddings from the database.

    Args:
        model_used: If provided, filter to embeddings generated by
            this model only.

    Returns:
        List of dicts with ``article_id`` and ``embedding`` (BLOB).
    """
    conn = get_connection()
    if model_used:
        rows = conn.execute(
            "SELECT article_id, embedding FROM article_embeddings WHERE model_used = ?",
            (model_used,),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT article_id, embedding FROM article_embeddings"
        ).fetchall()
    return [dict(r) for r in rows]


def get_unembedded_articles(limit=50, article_ids=None):
    """Fetch articles that have summaries but no embedding yet.

    Excludes articles whose summary has ``model_used='failed'``.

    Args:
        limit: Maximum number of articles to return.
        article_ids: Optional list of article IDs to restrict results to.

    Returns:
        List of dicts with ``id``, ``title``, and ``summary_text``.
    """
    conn = get_connection()
    if article_ids:
        placeholders = ",".join("?" * len(article_ids))
        rows = conn.execute(
            f"""
            SELECT a.id, a.title, sm.summary_text
            FROM articles a
            JOIN summaries sm ON sm.article_id = a.id
            LEFT JOIN article_embeddings ae ON ae.article_id = a.id
            WHERE ae.article_id IS NULL
              AND sm.summary_text IS NOT NULL AND sm.summary_text != ''
              AND sm.model_used != 'failed'
              AND a.id IN ({placeholders})
            ORDER BY a.fetched_date DESC
            LIMIT ?
            """,
            (*article_ids, limit),
        ).fetchall()
    else:
        rows = conn.execute(
            """
            SELECT a.id, a.title, sm.summary_text
            FROM articles a
            JOIN summaries sm ON sm.article_id = a.id
            LEFT JOIN article_embeddings ae ON ae.article_id = a.id
            WHERE ae.article_id IS NULL
              AND sm.summary_text IS NOT NULL AND sm.summary_text != ''
              AND sm.model_used != 'failed'
            ORDER BY a.fetched_date DESC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
    return [dict(r) for r in rows]


def get_embedding_stats():
    """Get counts of embedded vs summarized articles.

    ``total_embedded`` is restricted to articles that also have a valid
    (non-failed, non-empty) summary, so it can never exceed
    ``total_summarized`` even if stale embeddings exist for articles
    whose summaries were later invalidated or regenerated as failed.

    Returns:
        A dict with ``total_summarized`` and ``total_embedded`` counts.
    """
    conn = get_connection()
    total_summarized = conn.execute(
        "SELECT COUNT(*) as c FROM summaries "
        "WHERE model_used != 'failed' "
        "AND summary_text IS NOT NULL AND summary_text != ''"
    ).fetchone()["c"]
    total_embedded = conn.execute(
        """
        SELECT COUNT(*) as c
        FROM article_embeddings ae
        JOIN summaries sm ON sm.article_id = ae.article_id
        WHERE sm.model_used != 'failed'
          AND sm.summary_text IS NOT NULL AND sm.summary_text != ''
        """
    ).fetchone()["c"]
    return {
        "total_summarized": total_summarized,
        "total_embedded": total_embedded,
    }


def get_article_ids_since_days(since_days, model_used=None):
    """Return the set of article IDs that have embeddings and were published within ``since_days`` days.

    Uses ``published_date`` when available, falling back to ``fetched_date``.

    Args:
        since_days: Number of days to look back from now.
        model_used: If provided, restrict to embeddings from this model.

    Returns:
        A set of integer article IDs.
    """
    conn = get_connection()
    cutoff = f"-{int(since_days)} days"
    if model_used:
        rows = conn.execute(
            """
            SELECT ae.article_id FROM article_embeddings ae
            JOIN articles a ON a.id = ae.article_id
            WHERE ae.model_used = ?
              AND date(COALESCE(a.published_date, a.fetched_date)) >= date('now', ?)
            """,
            (model_used, cutoff),
        ).fetchall()
    else:
        rows = conn.execute(
            """
            SELECT ae.article_id FROM article_embeddings ae
            JOIN articles a ON a.id = ae.article_id
            WHERE date(COALESCE(a.published_date, a.fetched_date)) >= date('now', ?)
            """,
            (cutoff,),
        ).fetchall()
    return {row["article_id"] for row in rows}


def get_article_ids_for_category(category_name):
    """Return the set of article IDs whose tags map to the given broad category.

    Args:
        category_name: Broad category name (e.g. ``"Malware"``).

    Returns:
        A set of integer article IDs.
    """
    conn = get_connection()
    rows = conn.execute(
        """
        SELECT a.id, sm.tags
        FROM articles a
        JOIN summaries sm ON sm.article_id = a.id
        WHERE sm.tags IS NOT NULL AND sm.tags != '[]'
        """
    ).fetchall()
    ids = set()
    for row in rows:
        try:
            tags = _json.loads(row["tags"] or "[]")
        except (_json.JSONDecodeError, TypeError):
            tags = []
        for tag in tags:
            if _tag_to_category(tag) == category_name:
                ids.add(row["id"])
                break
    return ids


def get_articles_by_ids(article_ids):
    """Fetch full article and summary data for a list of IDs.

    Results are returned in the same order as the input ``article_ids``.

    Args:
        article_ids: List of article integer IDs.

    Returns:
        List of article dicts with source and summary fields,
        preserving the order of ``article_ids``.
    """
    if not article_ids:
        return []
    conn = get_connection()
    ph = ",".join("?" * len(article_ids))
    rows = conn.execute(
        f"""
        SELECT a.id, a.title, a.url, a.author, a.published_date, a.fetched_date,
               a.image_url, s.name as source_name,
               sm.summary_text, sm.key_points, sm.tags, sm.novelty_notes
        FROM articles a
        JOIN sources s ON a.source_id = s.id
        LEFT JOIN summaries sm ON sm.article_id = a.id
        WHERE a.id IN ({ph})
        """,
        list(article_ids),
    ).fetchall()
    # Preserve the ranked order from article_ids
    by_id = {r["id"]: dict(r) for r in rows}
    return [by_id[aid] for aid in article_ids if aid in by_id]


# Mapping from specific tags to broad categories.
# Tags not matching any pattern are ignored (the article still appears
# under whichever broad categories its other tags match).
_CATEGORY_RULES = [
    ("Kaido's Blog", ["kaidos-blog"]),
    ("Malware", [
        "malware", "trojan", "backdoor", "infostealer", "info-stealer",
        "stealer", "loader", "dropper", "rootkit", "spyware", "adware",
        "keylogger", "rat", "worm", "cryptominer", "cryptojack", "miner",
        "ransomware", "lockbit", "blackcat", "alphv", "clop", "cl0p", "revil",
        "conti", "hive", "akira", "play", "medusa", "rhysida", "blackbasta",
        "black basta", "royal", "phobos", "babuk", "ragnar", "vice society",
        "bianlian", "8base", "noescape", "cactus", "hunters international",
        "emotet", "qakbot", "qbot", "trickbot", "icedid", "bumblebee",
        "pikabot", "darkgate", "asyncrat", "remcos", "redline", "raccoon",
        "vidar", "lumma", "stealc", "amadey", "smokeloader",
    ]),
    ("Vulnerabilities", [
        "vulnerability", "cve", "zero-day", "0-day", "0day", "exploit",
        "rce", "remote-code-execution", "buffer-overflow", "use-after-free",
        "deserialization", "proof-of-concept", "poc", "patch", "security-update",
        "security-flaw", "privilege-escalation", "code-execution",
    ]),
    ("Threat Actors", [
        "apt", "threat-actor", "nation-state", "cyber-espionage", "espionage",
        "campaign", "lazarus", "lazarus-group", "apt29", "apt28", "cozy-bear",
        "fancy-bear", "turla", "sandworm", "kimsuky", "mustang-panda",
        "charming-kitten", "hafnium", "nobelium", "volt-typhoon",
        "salt-typhoon", "scattered-spider", "lapsus",
    ]),
    ("Data Leaks", [
        "data-leak", "data-breach", "breach", "data-exposure",
        "data leak", "data breach", "data exposure", "exfiltration",
    ]),
    ("Phishing & Social Engineering", [
        "phishing", "spear-phishing", "social-engineering", "smishing",
        "vishing", "business-email-compromise", "bec", "credential-stuffing",
        "credential-theft",
    ]),
    ("Supply Chain", [
        "supply-chain", "supply chain", "dependency-confusion",
        "typosquatting", "malicious-package", "npm", "pypi",
    ]),
    ("Botnet & DDoS", [
        "botnet", "ddos", "dos", "mirai",
    ]),
    ("C2 & Offensive Tooling", [
        "c2", "command-and-control", "cobalt-strike", "metasploit",
        "sliver", "brute-ratel", "havoc", "mythic", "implant",
    ]),
    ("IoT & Hardware", [
        "iot", "firmware", "hardware", "embedded", "scada", "ics",
        "ot-security", "industrial",
    ]),
]

# Manual additions for entities commonly referenced in threat intelligence
# but absent from MITRE ATT&CK or listed under a different (versioned/full) name.
_EXTRA_THREAT_ACTORS = {
    "lapsus": "LAPSUS$",
    "lazarus": "Lazarus Group",
}

_EXTRA_SOFTWARE = {
    # Unversioned / short forms of MITRE entries
    "lockbit": "LockBit",
    "redline": "RedLine Stealer",
    "raccoon": "Raccoon Stealer",
    "lumma": "Lumma Stealer",
    "smokeloader": "SmokeLoader",
    # Alternate spellings
    "cl0p": "Clop",
    "blackbasta": "Black Basta",
    "ragnar": "Ragnar Locker",
    # Entities not (yet) catalogued in MITRE ATT&CK
    "hive": "Hive",
    "rhysida": "Rhysida",
    "phobos": "Phobos",
    "vice-society": "Vice Society",
    "bianlian": "BianLian",
    "8base": "8Base",
    "noescape": "NoEscape",
    "cactus": "Cactus",
    "hunters-international": "Hunters International",
    "stealc": "StealC",
    "vidar": "Vidar",
    "phorpiex": "Phorpiex",
    "globeimposter": "GlobeImposter",
    "medusalocker": "MedusaLocker",
    "trigona": "Trigona",
    "snatch": "Snatch",
    "mallox": "Mallox",
    "fog": "Fog",
    "interlock": "Interlock",
}

# Allowlist of known entities per subcategorizable category.
# Only tags that appear in these dicts become sub-categories.
# Everything else is grouped into "General".
# Core data from MITRE ATT&CK (enterprise-attack-18.1.json),
# supplemented with manual extras above.
_KNOWN_ENTITIES = {
    "Threat Actors": {**KNOWN_THREAT_ACTORS, **_EXTRA_THREAT_ACTORS},
    "Malware": {**KNOWN_SOFTWARE, **_EXTRA_SOFTWARE},
    "C2 & Offensive Tooling": {**KNOWN_SOFTWARE, **_EXTRA_SOFTWARE},
}


def _tag_to_category(tag):
    """Map a single tag to a broad category name.

    Uses safe matching for short keywords (<=3 chars): exact match,
    hyphen-component match, or prefix+digit match (e.g. ``"apt"``
    matches ``"apt29"``). Longer keywords use substring matching.
    Falls back to MITRE ATT&CK entity lookup for tags not covered
    by ``_CATEGORY_RULES``.

    Args:
        tag: A lowercase tag string.

    Returns:
        The category name string, or None if the tag is unmapped.
    """
    tag_lower = tag.strip().lower()
    parts = tag_lower.split("-")
    for category_name, keywords in _CATEGORY_RULES:
        for kw in keywords:
            # "kaidos-blog" is a synthetic, force-assigned tag, not a natural-language
            # keyword — it must match exactly, since substring matching would
            # false-positive on any tag containing "ai" or "dos" (both are substrings
            # of "kaidos-blog").
            if category_name == "Kaido's Blog":
                if tag_lower == kw:
                    return category_name
                continue
            if len(kw) <= 3:
                # Short keywords: exact, component, or prefix+digit
                if tag_lower == kw or kw in parts:
                    return category_name
                if tag_lower.startswith(kw) and tag_lower[len(kw):].isdigit():
                    return category_name
            else:
                if kw in tag_lower or tag_lower in kw:
                    return category_name
    # Fallback: check MITRE ATT&CK known entities (merged with extras)
    if tag_lower in _KNOWN_ENTITIES.get("Threat Actors", {}):
        return "Threat Actors"
    if tag_lower in _KNOWN_ENTITIES.get("Malware", {}):
        return "Malware"
    return None


# Regex to strip version suffixes from tags/display names.
# Matches: "-3.0", "-v2", "-_v2", " 2.0", etc. at end of string.
_VERSION_SUFFIX_RE = re.compile(r'[-_.\s]*(v?\d+(\.\d+)?|_v\d+)\s*$', re.IGNORECASE)


def _canonical_entity_tag(tag_lower, category_name):
    """Consolidate versioned entity variants under their base family name.

    Examples::

        'lockbit-3.0' -> 'lockbit'   (known entity base)
        'apt29'       -> 'apt29'     (no version suffix)
        'emotet'      -> 'emotet'    (unchanged)

    Only strips the version suffix if the resulting base name is itself
    a known entity, preventing over-stripping (e.g. ``'apt29'`` does
    NOT become ``'apt'``).

    Args:
        tag_lower: Lowercase tag string, possibly with version suffix.
        category_name: The broad category to look up known entities in.

    Returns:
        The canonical base tag string.
    """
    entities = _KNOWN_ENTITIES.get(category_name, {})

    # 1. Try stripping version directly from the tag
    m = _VERSION_SUFFIX_RE.search(tag_lower)
    if m:
        base = tag_lower[:m.start()].rstrip("-_. ")
        if base and base != tag_lower and base in entities:
            return base

    # 2. Try stripping version from the entity's display name
    #    Handles aliases like "lockbit-black" → display "LockBit 3.0" → "LockBit"
    if tag_lower in entities:
        display = entities[tag_lower]
        m2 = _VERSION_SUFFIX_RE.search(display)
        if m2:
            base_display = display[:m2.start()].strip()
            if base_display and base_display != display:
                base_tag = base_display.lower().replace(" ", "-")
                if base_tag in entities:
                    return base_tag

    return tag_lower


def _is_generic_tag(tag, category_name):
    """Check whether a tag is a generic keyword rather than a named entity.

    Uses an allowlist approach: only tags matching a known MITRE ATT&CK
    threat actor, malware family, or tool name are considered entities.
    Versioned variants (e.g. ``'lockbit-3.0'``) are recognized via
    canonicalization. Everything else is generic and falls into the
    ``"General"`` bucket.

    Args:
        tag: The tag string to classify.
        category_name: The broad category to check entities against.

    Returns:
        True if the tag is generic (not a known entity).
    """
    entities = _KNOWN_ENTITIES.get(category_name)
    if entities is None:
        return True  # not a subcategorizable category
    tag_lower = tag.strip().lower()
    # Direct lookup
    if tag_lower in entities:
        return False
    # Check if it's a versioned variant of a known entity
    canonical = _canonical_entity_tag(tag_lower, category_name)
    return canonical == tag_lower  # True (generic) if canonicalization didn't change it


def _format_entity_name(tag):
    """Return a human-friendly display name for a tag.

    Looks up the tag in the merged MITRE ATT&CK entity dicts (threat
    actors first, then software/tools). Falls back to title-cased
    formatting with hyphens replaced by spaces.

    Args:
        tag: The lowercase tag string to format.

    Returns:
        A display-friendly name string.
    """
    key = tag.strip().lower()
    for entities in _KNOWN_ENTITIES.values():
        if key in entities:
            return entities[key]
    return tag.replace("-", " ").title()


def get_subcategories(category_name, limit_per_sub=50, since_days=None):
    """Return sub-categories for a broad category based on named entities.

    Only works for categories listed in ``_KNOWN_ENTITIES`` (currently
    ``"Threat Actors"``, ``"Malware"``, ``"C2 & Offensive Tooling"``).
    Groups articles by their entity tags and returns named-entity
    sub-categories sorted by article count descending, plus a
    ``"General"`` bucket for unmatched articles.

    Args:
        category_name: Broad category name (e.g. ``"Malware"``).
        limit_per_sub: Maximum articles to include per sub-category.
        since_days: If provided, only include articles published within
            this many days.

    Returns:
        List of sub-category dicts with keys ``tag``, ``display_name``,
        ``count``, and ``articles``. Returns an empty list if the
        category is not subcategorizable.
    """
    if category_name not in _KNOWN_ENTITIES:
        return []

    articles = get_articles_for_category(category_name, since_days=since_days)

    # tag -> {article_id: article_dict}
    sub_map = {}
    sub_order = []
    matched_ids = set()

    for article in articles:
        try:
            tags = _json.loads(article.get("tags") or "[]")
        except (_json.JSONDecodeError, TypeError):
            tags = []

        for tag in tags:
            cat = _tag_to_category(tag)
            if cat == category_name and not _is_generic_tag(tag, category_name):
                # Canonicalize to base family name for grouping
                tag_lower = tag.strip().lower()
                canonical = _canonical_entity_tag(tag_lower, category_name)
                if canonical not in sub_map:
                    sub_map[canonical] = {}
                    sub_order.append(canonical)
                if article["id"] not in sub_map[canonical]:
                    sub_map[canonical][article["id"]] = article
                    matched_ids.add(article["id"])

    result = []
    for tag_key in sorted(sub_order, key=lambda t: -len(sub_map[t])):
        arts = list(sub_map[tag_key].values())
        result.append({
            "tag": tag_key,
            "display_name": _format_entity_name(tag_key),
            "count": len(arts),
            "articles": arts[:limit_per_sub],
        })

    # "General" bucket: articles not matched to any known entity
    general_articles = [a for a in articles if a["id"] not in matched_ids]
    if general_articles:
        result.append({
            "tag": "__general__",
            "display_name": "General",
            "count": len(general_articles),
            "articles": general_articles[:limit_per_sub],
        })

    return result


def get_categorized_articles(limit_per_category=10, since_days=None):
    """Return articles grouped into broad threat categories.

    Tags are consolidated into a small set of meaningful categories
    via ``_tag_to_category``. Articles with tags spanning multiple
    categories appear in each relevant category.

    Args:
        limit_per_category: Maximum articles to include per category.
        since_days: If provided, only include articles published within
            this many days.

    Returns:
        List of category dicts sorted by count descending, each with
        keys ``name``, ``count``, and ``articles``.
    """
    conn = get_connection()
    params = []
    date_filter = ""
    if since_days:
        date_filter = f" AND date(a.published_date) >= date('now', ?)"
        params.append(f"-{since_days} days")
    rows = conn.execute(
        f"""
        SELECT a.id, a.title, a.url, a.author, a.published_date, a.fetched_date,
               a.image_url, s.name as source_name,
               sm.summary_text, sm.key_points, sm.tags, sm.novelty_notes
        FROM articles a
        JOIN sources s ON a.source_id = s.id
        LEFT JOIN summaries sm ON sm.article_id = a.id
        WHERE sm.tags IS NOT NULL AND sm.tags != '[]'{date_filter}
        ORDER BY a.published_date DESC NULLS LAST, a.fetched_date DESC
        """,
        params,
    ).fetchall()

    # Build category -> articles map (deduplicate by article id)
    cat_map = {}      # category_name -> {article_id: article_dict}
    cat_order = []     # preserve insertion order for stable sorting

    for row in rows:
        article = dict(row)
        try:
            tags = _json.loads(article.get("tags") or "[]")
        except (_json.JSONDecodeError, TypeError):
            tags = []

        assigned = set()
        for tag in tags:
            cat = _tag_to_category(tag)
            if cat and cat not in assigned:
                assigned.add(cat)
                if cat not in cat_map:
                    cat_map[cat] = {}
                    cat_order.append(cat)
                if article["id"] not in cat_map[cat]:
                    cat_map[cat][article["id"]] = article

    # Build result sorted by article count descending; cap per category
    categories = []
    for cat_name in sorted(cat_order, key=lambda c: -len(cat_map[c])):
        articles = list(cat_map[cat_name].values())
        categories.append({
            "name": cat_name,
            "count": len(articles),
            "articles": articles[:limit_per_category],
        })

    return categories


def _compute_category_hash(articles):
    """Compute a content hash for cache invalidation.

    Produces a truncated SHA-256 hash of sorted ``(article_id,
    summary_length)`` tuples so that adding or modifying articles
    invalidates the cached insight.

    Args:
        articles: List of article dicts with ``id`` and ``summary_text``.

    Returns:
        A 16-character hex string.
    """
    tuples = sorted(
        (a["id"], len(a.get("summary_text") or "")) for a in articles
    )
    raw = str(tuples).encode()
    return hashlib.sha256(raw).hexdigest()[:16]


def get_articles_for_category(category_name, subcategory_tag=None, since_days=None):
    """Return all summarized articles belonging to a broad category.

    Scans all articles with tags and filters to those whose tags map
    to the given category via ``_tag_to_category``.

    Args:
        category_name: Broad category name (e.g. ``"Malware"``).
        subcategory_tag: If provided, further filters to articles
            whose tags contain a match for this specific entity.
        since_days: If provided, only include articles published within
            this many days.

    Returns:
        List of article dicts with summary data, ordered by
        publication date descending.
    """
    conn = get_connection()
    params = []
    date_filter = ""
    if since_days:
        date_filter = f" AND date(a.published_date) >= date('now', ?)"
        params.append(f"-{since_days} days")
    rows = conn.execute(
        f"""
        SELECT a.id, a.title, a.url, a.published_date,
               sm.summary_text, sm.tags
        FROM articles a
        JOIN summaries sm ON sm.article_id = a.id
        WHERE sm.tags IS NOT NULL AND sm.tags != '[]'{date_filter}
        ORDER BY a.published_date DESC NULLS LAST, a.fetched_date DESC
        """,
        params,
    ).fetchall()

    articles = []
    seen_ids = set()
    sub_lower = subcategory_tag.strip().lower() if subcategory_tag else None

    for row in rows:
        article = dict(row)
        try:
            tags = _json.loads(article.get("tags") or "[]")
        except (_json.JSONDecodeError, TypeError):
            tags = []

        for tag in tags:
            cat = _tag_to_category(tag)
            if cat != category_name:
                continue
            if sub_lower is not None:
                tag_lower = tag.strip().lower()
                if not (sub_lower in tag_lower or tag_lower in sub_lower):
                    continue
            if article["id"] not in seen_ids:
                seen_ids.add(article["id"])
                articles.append(article)
                break

    return articles


def get_category_insight(category_name):
    """Fetch a cached trend/forecast insight for a category.

    Args:
        category_name: The cache key (e.g. ``"Malware"`` or
            ``"Malware::lockbit"`` for subcategories).

    Returns:
        A dict with all ``category_insights`` columns, or None if
        no cached insight exists.
    """
    conn = get_connection()
    row = conn.execute(
        "SELECT * FROM category_insights WHERE category_name = ?",
        (category_name,),
    ).fetchone()
    return dict(row) if row else None


def save_category_insight(category_name, trend_text, forecast_text,
                          article_count, article_hash, model_used):
    """Upsert a category insight into the cache.

    Args:
        category_name: Cache key (e.g. ``"Malware"`` or
            ``"Malware::lockbit"``).
        trend_text: Markdown trend analysis text.
        forecast_text: Markdown forecast text.
        article_count: Number of articles used to generate the insight.
        article_hash: Content hash for cache invalidation.
        model_used: The OpenAI model that generated the insight.
    """
    conn = get_connection()
    conn.execute(
        "INSERT INTO category_insights "
        "(category_name, trend_text, forecast_text, article_count, article_hash, model_used, created_date) "
        "VALUES (?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP) "
        "ON CONFLICT(category_name) DO UPDATE SET "
        "trend_text=excluded.trend_text, forecast_text=excluded.forecast_text, "
        "article_count=excluded.article_count, article_hash=excluded.article_hash, "
        "model_used=excluded.model_used, created_date=CURRENT_TIMESTAMP",
        (category_name, trend_text, forecast_text, article_count, article_hash, model_used),
    )
    conn.commit()


def get_articles_by_source(source_id):
    """Fetch id/url pairs for every article from a given source.

    Args:
        source_id: Foreign key of the source to scope the query to.

    Returns:
        List of dicts with ``id`` and ``url``.
    """
    conn = get_connection()
    rows = conn.execute(
        "SELECT id, url FROM articles WHERE source_id = ?", (source_id,)
    ).fetchall()
    return [dict(r) for r in rows]


def delete_article(article_id):
    """Delete an article and all its related records.

    Removes the article's embeddings, summary, correlations, and
    finally the article row itself.

    Args:
        article_id: The article's integer ID.
    """
    conn = get_connection()
    conn.execute("DELETE FROM article_embeddings WHERE article_id = ?", (article_id,))
    conn.execute("DELETE FROM article_dedup_embeddings WHERE article_id = ?", (article_id,))
    conn.execute("DELETE FROM summaries WHERE article_id = ?", (article_id,))
    conn.execute(
        "DELETE FROM article_correlations WHERE article_id_1 = ? OR article_id_2 = ?",
        (article_id, article_id),
    )
    # Un-mark any article that pointed to this one as its duplicate representative.
    conn.execute("UPDATE articles SET duplicate_of_id = NULL WHERE duplicate_of_id = ?", (article_id,))
    conn.execute("DELETE FROM articles WHERE id = ?", (article_id,))
    conn.commit()


def delete_file_url_articles():
    """Delete articles whose URLs point to downloadable files.

    Scans all articles and removes those with file-based URLs
    (PDF, DOC, ZIP, etc.) that cannot be meaningfully scraped.
    Also deletes their associated embeddings, summaries, and
    correlations.

    Returns:
        Number of articles deleted.
    """
    from urllib.parse import urlparse

    skip_ext = {
        ".pdf", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx",
        ".zip", ".rar", ".7z", ".gz", ".tar", ".tgz",
        ".exe", ".msi", ".dmg", ".apk", ".iso",
    }
    conn = get_connection()
    rows = conn.execute("SELECT id, url FROM articles").fetchall()

    ids = []
    for row in rows:
        try:
            path = urlparse(row["url"]).path.lower()
            if any(path.endswith(ext) for ext in skip_ext):
                ids.append(row["id"])
        except Exception:
            continue

    if not ids:
        return 0

    ph = ",".join("?" * len(ids))
    conn.execute(f"DELETE FROM article_embeddings WHERE article_id IN ({ph})", ids)
    conn.execute(f"DELETE FROM article_dedup_embeddings WHERE article_id IN ({ph})", ids)
    conn.execute(f"DELETE FROM summaries WHERE article_id IN ({ph})", ids)
    conn.execute(
        f"DELETE FROM article_correlations WHERE article_id_1 IN ({ph}) OR article_id_2 IN ({ph})",
        ids + ids,
    )
    conn.execute(f"UPDATE articles SET duplicate_of_id = NULL WHERE duplicate_of_id IN ({ph})", ids)
    conn.execute(f"DELETE FROM articles WHERE id IN ({ph})", ids)
    conn.commit()
    return len(ids)


def clear_database():
    """Delete all data and reset source timestamps.

    Removes all articles, summaries, embeddings, correlations, and
    category insights. Resets every source's ``last_fetched`` to NULL.
    """
    conn = get_connection()
    conn.executescript("""
        DELETE FROM article_embeddings;
        DELETE FROM article_dedup_embeddings;
        DELETE FROM trend_analyses;
        DELETE FROM category_insights;
        DELETE FROM article_correlations;
        DELETE FROM summaries;
        UPDATE articles SET duplicate_of_id = NULL;
        DELETE FROM articles;
        DELETE FROM digest_log;
        UPDATE sources SET last_fetched = NULL;
    """)
    conn.commit()


def clear_articles_before_days(days):
    """Delete articles (and their summaries/embeddings) fetched more than ``days`` days ago.

    Args:
        days: Number of days. Articles with ``fetched_date`` older than
            this threshold are deleted along with their summaries,
            embeddings, and correlations.

    Returns:
        Number of articles deleted.
    """
    conn = get_connection()
    cutoff = f"-{int(days)} days"
    rows = conn.execute(
        "SELECT id FROM articles WHERE fetched_date < datetime('now', ?)",
        (cutoff,),
    ).fetchall()
    ids = [r[0] for r in rows]
    if not ids:
        return 0
    ph = ",".join("?" * len(ids))
    conn.execute(f"DELETE FROM article_embeddings WHERE article_id IN ({ph})", ids)
    conn.execute(f"DELETE FROM article_dedup_embeddings WHERE article_id IN ({ph})", ids)
    conn.execute(f"DELETE FROM summaries WHERE article_id IN ({ph})", ids)
    conn.execute(
        f"DELETE FROM article_correlations "
        f"WHERE article_id_1 IN ({ph}) OR article_id_2 IN ({ph})",
        ids + ids,
    )
    conn.execute(f"UPDATE articles SET duplicate_of_id = NULL WHERE duplicate_of_id IN ({ph})", ids)
    conn.execute(f"DELETE FROM articles WHERE id IN ({ph})", ids)
    conn.commit()
    return len(ids)


def delete_article_summary(article_id):
    """Delete all database artifacts for a single article.

    Removes entries from ``article_embeddings``, ``article_correlations``,
    ``summaries``, and the ``articles`` row itself so that the article will
    be treated as brand-new the next time it is encountered in a feed.

    Args:
        article_id: The article's integer ID.
    """
    conn = get_connection()
    conn.execute("DELETE FROM article_embeddings WHERE article_id = ?", (article_id,))
    conn.execute("DELETE FROM article_dedup_embeddings WHERE article_id = ?", (article_id,))
    conn.execute(
        "DELETE FROM article_correlations WHERE article_id_1 = ? OR article_id_2 = ?",
        (article_id, article_id),
    )
    conn.execute("DELETE FROM summaries WHERE article_id = ?", (article_id,))
    conn.execute("UPDATE articles SET duplicate_of_id = NULL WHERE duplicate_of_id = ?", (article_id,))
    conn.execute("DELETE FROM articles WHERE id = ?", (article_id,))
    conn.commit()


def update_article_tags(article_id, tags):
    """Update (or create) the tags for an article.

    If the article already has a ``summaries`` row the tags column is
    updated in place.  If no summary row exists yet, a minimal row is
    inserted so the tags are still persisted.

    Args:
        article_id: The article's integer ID.
        tags: A list of lowercase tag strings.

    Raises:
        ValueError: If the article does not exist in the ``articles`` table.
    """
    conn = get_connection()
    exists = conn.execute(
        "SELECT 1 FROM articles WHERE id = ?", (article_id,)
    ).fetchone()
    if not exists:
        raise ValueError(f"Article {article_id} not found")
    tags_json = _json.dumps(tags)
    has_summary = conn.execute(
        "SELECT 1 FROM summaries WHERE article_id = ?", (article_id,)
    ).fetchone()
    if has_summary:
        conn.execute(
            "UPDATE summaries SET tags = ? WHERE article_id = ?",
            (tags_json, article_id),
        )
    else:
        conn.execute(
            """INSERT INTO summaries (article_id, summary_text, tags)
               VALUES (?, '', ?)
               ON CONFLICT(article_id) DO UPDATE SET tags = excluded.tags""",
            (article_id, tags_json),
        )
    conn.commit()


def get_available_tags():
    """Return the full predefined tag list for the article tag editor.

    Returns a dict with two keys:

    * ``categories`` – the 9 broad-category tags, each with ``tag`` and
      ``label`` fields.
    * ``entities`` – every known MITRE entity (threat actors + software),
      deduplicated by tag key, each with ``tag``, ``label``, and
      ``category`` fields.

    Returns:
        dict with ``categories`` and ``entities`` lists.
    """
    categories = [
        {"tag": "kaidos-blog", "label": "Kaido's Blog"},
        {"tag": "malware", "label": "Malware"},
        {"tag": "vulnerability", "label": "Vulnerabilities"},
        {"tag": "threat-actor", "label": "Threat Actors"},
        {"tag": "data-breach", "label": "Data Leaks"},
        {"tag": "phishing", "label": "Phishing & Social Engineering"},
        {"tag": "supply-chain", "label": "Supply Chain"},
        {"tag": "botnet", "label": "Botnet & DDoS"},
        {"tag": "c2", "label": "C2 & Offensive Tooling"},
        {"tag": "iot", "label": "IoT & Hardware"},
    ]

    seen = set()
    entities = []

    def _add_entities(mapping, category):
        for tag_key, display_name in sorted(mapping.items()):
            if tag_key in seen:
                continue
            seen.add(tag_key)
            entities.append({"tag": tag_key, "label": display_name, "category": category})

    _add_entities(_KNOWN_ENTITIES.get("Threat Actors", {}), "Threat Actors")
    _add_entities(_KNOWN_ENTITIES.get("Malware", {}), "Malware")
    _add_entities(_KNOWN_ENTITIES.get("C2 & Offensive Tooling", {}), "C2 & Offensive Tooling")

    return {"categories": categories, "entities": entities}


def get_trend_analyses(category_name):
    """Return all trend analysis rows for a category, ordered by period.

    Args:
        category_name: Category name (e.g. ``"Malware"``).

    Returns:
        List of row dicts ordered by ``period_type, period_label``.
    """
    conn = get_connection()
    rows = conn.execute(
        "SELECT * FROM trend_analyses WHERE category_name = ? ORDER BY period_type, period_label",
        (category_name,),
    ).fetchall()
    return [dict(r) for r in rows]


def get_trend_analysis(category_name, period_type, period_label):
    """Return a single trend analysis row, or None if not cached.

    Args:
        category_name: Category name.
        period_type: ``"quarterly"`` or ``"yearly"``.
        period_label: Period string (e.g. ``"2024-Q1"`` or ``"2024"``).

    Returns:
        Row dict or None.
    """
    conn = get_connection()
    row = conn.execute(
        "SELECT * FROM trend_analyses WHERE category_name = ? AND period_type = ? AND period_label = ?",
        (category_name, period_type, period_label),
    ).fetchone()
    return dict(row) if row else None


def save_trend_analysis(category_name, period_type, period_label, trend_text, article_count, article_hash, model_used):
    """Upsert a trend analysis row.

    Args:
        category_name: Category name.
        period_type: ``"quarterly"`` or ``"yearly"``.
        period_label: Period string.
        trend_text: Markdown trend text.
        article_count: Number of articles used.
        article_hash: Content hash for cache invalidation.
        model_used: Model name string.
    """
    conn = get_connection()
    conn.execute(
        """INSERT INTO trend_analyses
               (category_name, period_type, period_label, trend_text, article_count, article_hash, model_used, created_date)
           VALUES (?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
           ON CONFLICT(category_name, period_type, period_label) DO UPDATE SET
               trend_text = excluded.trend_text,
               article_count = excluded.article_count,
               article_hash = excluded.article_hash,
               model_used = excluded.model_used,
               created_date = CURRENT_TIMESTAMP""",
        (category_name, period_type, period_label, trend_text, article_count, article_hash, model_used),
    )
    conn.commit()


# ============================================================
# Digest helpers
# ============================================================

def get_last_digest_sent_at():
    """Return the ISO timestamp of the most recent digest, or None."""
    conn = get_connection()
    row = conn.execute(
        "SELECT sent_at FROM digest_log ORDER BY id DESC LIMIT 1"
    ).fetchone()
    return row["sent_at"] if row else None


def log_digest_sent(sent_at, article_ids, story_count):
    """Record a sent digest in digest_log.

    Args:
        sent_at: ISO datetime string of when the digest was sent.
        article_ids: List of integer article IDs included in the digest.
        story_count: Number of story clusters in the digest.
    """
    conn = get_connection()
    conn.execute(
        "INSERT INTO digest_log (sent_at, article_ids, story_count) VALUES (?, ?, ?)",
        (sent_at, _json.dumps(article_ids), story_count),
    )
    conn.commit()


def get_articles_with_embeddings_since(since_dt):
    """Return articles that have summaries and embeddings created after since_dt.

    Args:
        since_dt: ISO datetime string (exclusive lower bound on summaries.created_date).

    Returns:
        List of dicts with keys: id, title, url, source_name, summary_text,
        executive_summary, details, mitigations, embedding (bytes blob).
    """
    conn = get_connection()
    rows = conn.execute(
        """
        SELECT a.id, a.title, a.url, s.name AS source_name,
               sm.summary_text, sm.novelty_notes, ae.embedding
        FROM articles a
        JOIN sources s ON a.source_id = s.id
        JOIN summaries sm ON sm.article_id = a.id
        JOIN article_embeddings ae ON ae.article_id = a.id
        WHERE sm.created_date > ?
          AND sm.model_used IS NOT NULL
          AND sm.model_used != 'failed'
          AND sm.model_used != ''
        ORDER BY sm.created_date ASC
        """,
        (since_dt,),
    ).fetchall()
    return [dict(r) for r in rows]
