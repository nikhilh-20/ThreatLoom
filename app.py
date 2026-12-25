import json
import logging
import os
import socket
import webbrowser
import threading

from flask import Flask, jsonify, render_template, request

from config import DEFAULT_ANTHROPIC_MODEL, load_config, save_config
from cost_tracker import cost_tracker, _lookup_pricing
from database import (
    _compute_category_hash,
    article_exists,
    clear_articles_before_days,
    clear_database,
    delete_article_summary,
    get_article,
    delete_failed_summaries,
    get_articles,
    get_articles_for_category,
    get_available_tags,
    get_categorized_articles,
    get_category_insight,
    get_duplicate_articles,
    get_embedding_stats,
    get_failure_articles,
    get_sources,
    get_stats,
    get_subcategories,
    get_trend_analyses,
    init_db,
    insert_article,
    reset_scrape_failed_articles,
    save_category_insight,
    update_article_tags,
    upsert_source,
)
from scheduler import (
    abort_pipeline,
    approve_cost,
    decline_cost,
    dismiss_actual_cost,
    get_actual_cost,
    get_cost_estimate,
    get_pipeline_stage,
    is_aborting,
    is_digesting,
    is_embedding_only,
    is_refreshing,
    reschedule_digest,
    start_scheduler,
    trigger_embed,
    trigger_manual_refresh,
    trigger_process_pending,
    trigger_send_digest,
)

# Configure logging
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)

app = Flask(__name__)


@app.after_request
def add_no_cache_headers(response):
    """Prevent browsers from serving stale JSON for dynamic API endpoints."""
    if request.path.startswith("/api/"):
        response.headers["Cache-Control"] = "no-store, max-age=0"
    return response


# === Page Routes ===

@app.route("/")
def index():
    """Render the main dashboard page."""
    return render_template("index.html")


@app.route("/article/<int:article_id>")
def article_detail(article_id):
    """Render the article detail page.

    Parses JSON ``tags`` and ``key_points`` fields for the template.

    Args:
        article_id: The article's integer ID from the URL path.

    Returns:
        Rendered HTML, or a 404 response if the article is not found.
    """
    article = get_article(article_id)
    if not article:
        return "Article not found", 404

    # Parse JSON fields for template
    try:
        article["tags"] = json.loads(article.get("tags") or "[]")
    except (json.JSONDecodeError, TypeError):
        article["tags"] = []
    try:
        article["key_points"] = json.loads(article.get("key_points") or "[]")
    except (json.JSONDecodeError, TypeError):
        article["key_points"] = []

    article["duplicates"] = get_duplicate_articles(article_id)

    return render_template("article.html", article=article)


@app.route("/settings")
def settings_page():
    """Render the settings configuration page."""
    config = load_config()
    sources = get_sources()
    source_map = {s["url"]: s for s in sources}
    return render_template("settings.html", config=config, source_map=source_map)


@app.route("/intelligence")
def intelligence_page():
    """Render the intelligence search and chat page."""
    category = request.args.get("category")
    return render_template("intelligence.html", category=category)


# === API Routes ===

@app.route("/api/articles")
def api_articles():
    """Return a paginated JSON list of articles.

    Query params:
        source_id: Filter by source ID.
        search: Full-text search substring.
        tag: Filter by exact tag.
        page: Page number (default 1).
        limit: Results per page (default 20, max 100).

    Returns:
        JSON array of article objects.
    """
    source_id = request.args.get("source_id", type=int)
    search = request.args.get("search", "").strip() or None
    tag = request.args.get("tag", "").strip() or None
    page = request.args.get("page", 1, type=int)
    limit = request.args.get("limit", 20, type=int)
    limit = min(limit, 100)

    articles = get_articles(source_id=source_id, search=search, tag=tag, page=page, limit=limit)
    return jsonify(articles)


@app.route("/api/articles/failures")
def api_article_failures():
    """Return a paginated list of articles for a given failure type.

    Query params:
        type: 'unsummarized', 'scrape_failed', or 'failed_summaries'
        page: page number (default 1)
        limit: results per page (default 15, max 50)

    Returns:
        JSON with ``articles`` list and ``total`` count.
    """
    failure_type = request.args.get("type", "").strip()
    valid_types = {"unsummarized", "scrape_failed", "failed_summaries"}
    if failure_type not in valid_types:
        return jsonify({"error": "Invalid type"}), 400

    page = request.args.get("page", 1, type=int)
    limit = request.args.get("limit", 15, type=int)
    limit = min(limit, 50)

    result = get_failure_articles(failure_type, page, limit)
    return jsonify(result)


@app.route("/api/articles/reprocess", methods=["POST"])
def api_articles_reprocess():
    """Reprocess a set of articles that failed at some pipeline stage.

    Body JSON:
        article_ids: list of integer article IDs (max 100)
        failure_type: 'unsummarized', 'scrape_failed', or 'failed_summaries'

    Returns:
        JSON with ``status`` of 'started' or 'already_running'.
    """
    data = request.get_json(force=True) or {}
    article_ids = data.get("article_ids", [])
    failure_type = data.get("failure_type", "")

    valid_types = {"unsummarized", "scrape_failed", "failed_summaries"}
    if not article_ids or not isinstance(article_ids, list):
        return jsonify({"error": "article_ids must be a non-empty list"}), 400
    if len(article_ids) > 100:
        return jsonify({"error": "Too many article IDs (max 100)"}), 400
    if failure_type not in valid_types:
        return jsonify({"error": "Invalid failure_type"}), 400

    article_ids = [int(i) for i in article_ids]

    if is_refreshing():
        return jsonify({"status": "already_running"}), 409

    if failure_type == "scrape_failed":
        reset_scrape_failed_articles(article_ids)
    elif failure_type == "failed_summaries":
        delete_failed_summaries(article_ids)

    trigger_process_pending(article_ids=article_ids)
    return jsonify({"status": "started"})


@app.route("/api/articles/<int:article_id>")
def api_article(article_id):
    """Return a single article as JSON.

    Args:
        article_id: The article's integer ID from the URL path.

    Returns:
        JSON object with article data, or 404 error.
    """
    article = get_article(article_id)
    if not article:
        return jsonify({"error": "Not found"}), 404
    return jsonify(article)


@app.route("/api/articles/categorized")
def api_articles_categorized():
    """Return articles grouped by threat category as JSON.

    Query params:
        limit: Max articles per category (default 10).
        days: Only include articles from the last N days (0 = all).

    Returns:
        JSON array of category objects with nested article arrays.
    """
    limit = request.args.get("limit", 10, type=int)
    days = request.args.get("days", 0, type=int)
    since_days = days if days > 0 else None
    categories = get_categorized_articles(limit_per_category=limit, since_days=since_days)
    return jsonify(categories)


@app.route("/api/sources")
def api_sources():
    """Return all feed sources as JSON."""
    sources = get_sources()
    return jsonify(sources)


@app.route("/api/stats")
def api_stats():
    """Return aggregate dashboard statistics as JSON."""
    from llm_client import has_api_key
    stats = get_stats()
    stats["has_api_key"] = has_api_key()
    cfg = load_config()
    stats["email_mode"] = cfg.get("email_mode", "per_article")
    stats["digest_period"] = cfg.get("digest_period", "day")
    return jsonify(stats)


@app.route("/api/refresh", methods=["POST"])
def api_refresh():
    """Trigger a manual pipeline refresh.

    Request body (JSON):
        since_last_fetch: If true, use incremental fetch mode.
        days: Lookback period in days (default 1, max 365).

    Returns:
        JSON with ``status`` (``"started"`` or ``"already_running"``).
    """
    data = request.get_json(silent=True) or {}
    since_last_fetch = bool(data.get("since_last_fetch", False))
    days = data.get("days", 1)
    try:
        days = max(1, min(int(days), 365))
    except (ValueError, TypeError):
        days = 1
    started = trigger_manual_refresh(lookback_days=days, since_last_fetch=since_last_fetch)
    if started:
        return jsonify({"status": "started", "days": days, "since_last_fetch": since_last_fetch})
    return jsonify({"status": "already_running"})


@app.route("/api/clear-db", methods=["POST"])
def api_clear_db():
    """Clear articles from the database, optionally limited by age.

    Request body (JSON, optional):
        days: If provided and > 0, delete only articles fetched more
              than this many days ago. If 0 or absent, clear everything.

    Returns:
        JSON with ``status`` (``"ok"`` or ``"error"``), and ``deleted``
        count when using the ``days`` filter. Returns 409 if a refresh
        is currently running.
    """
    if is_refreshing():
        return jsonify({"status": "error", "error": "Cannot clear while refresh is running"}), 409
    try:
        data = request.get_json(silent=True) or {}
        days = data.get("days", 0)
        try:
            days = int(days)
        except (ValueError, TypeError):
            days = 0

        if days > 0:
            deleted = clear_articles_before_days(days)
            return jsonify({"status": "ok", "deleted": deleted})
        else:
            clear_database()
            return jsonify({"status": "ok"})
    except Exception as e:
        return jsonify({"status": "error", "error": str(e)}), 500


@app.route("/api/refresh-status")
def api_refresh_status():
    """Check pipeline refresh status including cost confirmation state.

    Returns:
        JSON with ``is_refreshing``, ``is_embedding``, ``is_aborting``,
        ``is_digesting``, ``stage``, ``cost_estimate``, ``actual_cost``.
    """
    return jsonify({
        "is_refreshing": is_refreshing() or is_embedding_only(),
        "is_embedding": is_embedding_only(),
        "is_aborting": is_aborting(),
        "is_digesting": is_digesting(),
        "stage": get_pipeline_stage(),
        "cost_estimate": get_cost_estimate(),
        "actual_cost": get_actual_cost(),
    })


@app.route("/api/send-digest", methods=["POST"])
def api_send_digest():
    """Trigger the digest email job immediately.

    Returns:
        JSON with ``status`` (``"started"`` or ``"error"``).
    """
    ok = trigger_send_digest()
    if ok:
        return jsonify({"status": "started"})
    return jsonify({"status": "error", "error": "Pipeline busy or digest already running"}), 409


@app.route("/api/abort", methods=["POST"])
def api_abort():
    """Request the running pipeline or embed job to stop between stages.

    Returns:
        JSON with ``status`` (``"ok"``).
    """
    abort_pipeline()
    return jsonify({"status": "ok"})


@app.route("/api/embed", methods=["POST"])
def api_embed():
    """Trigger embedding generation for all pending summarized articles.

    Returns:
        JSON with ``status`` (``"started"`` or ``"already_running"`` or ``"error"``).
    """
    if is_refreshing():
        return jsonify({"status": "error", "error": "Cannot embed while refresh is running"})
    if is_embedding_only():
        return jsonify({"status": "already_running"})
    started = trigger_embed()
    if started:
        return jsonify({"status": "started"})
    return jsonify({"status": "already_running"})


@app.route("/api/articles/<int:article_id>/summary", methods=["DELETE"])
def api_delete_article_summary(article_id):
    """Delete all database artifacts for a single article.

    Removes the article row, its summary, embeddings, and correlations so
    it will be treated as brand-new on the next feed fetch.

    Args:
        article_id: The article's integer ID from the URL path.

    Returns:
        JSON with ``status`` (``"ok"`` or ``"error"``).
    """
    try:
        delete_article_summary(article_id)
        return jsonify({"status": "ok"})
    except Exception as e:
        return jsonify({"status": "error", "error": str(e)}), 500


@app.route("/api/available-tags")
def api_available_tags():
    """Return the predefined tag list for the article tag editor.

    Returns:
        JSON with ``categories`` and ``entities`` lists.
    """
    return jsonify(get_available_tags())


@app.route("/api/articles/<int:article_id>/tags", methods=["PATCH"])
def api_update_article_tags(article_id):
    """Update the tags for a single article.

    Args:
        article_id: The article's integer ID from the URL path.

    Returns:
        JSON with ``status`` and updated ``tags`` on success, or
        ``status``/``error`` on failure.
    """
    data = request.get_json(silent=True) or {}
    tags = data.get("tags")
    if not isinstance(tags, list) or not all(isinstance(t, str) for t in tags):
        return jsonify({"status": "error", "error": "tags must be a list of strings"}), 400
    tags = [t.strip().lower() for t in tags if t.strip()]
    try:
        update_article_tags(article_id, tags)
        return jsonify({"status": "ok", "tags": tags})
    except ValueError as e:
        return jsonify({"status": "error", "error": str(e)}), 404
    except Exception as e:
        return jsonify({"status": "error", "error": str(e)}), 500


@app.route("/api/ingest-urls", methods=["POST"])
def api_ingest_urls():
    """Ingest a list of article URLs for one-time processing.

    Inserts each URL into the database under a ``Manual`` source (if
    not already present), then triggers scrape → summarize → embed in
    the background. Requires that no other pipeline job is running.

    Request body (JSON):
        urls: List of article URL strings (http/https only).

    Returns:
        JSON with ``status``, ``inserted`` count, and ``skipped`` count.
    """
    if is_refreshing():
        return jsonify({"status": "error", "error": "Cannot ingest while refresh is running"}), 409

    data = request.get_json(silent=True) or {}
    raw_urls = data.get("urls", [])

    valid_urls = [
        u.strip() for u in raw_urls
        if isinstance(u, str) and u.strip().startswith(("http://", "https://"))
    ]
    if not valid_urls:
        return jsonify({"status": "error", "error": "No valid URLs provided"}), 400

    source_id = upsert_source("Manual", "manual://ingested", enabled=True)

    inserted = 0
    skipped = 0
    inserted_ids = []
    for url in valid_urls:
        if article_exists(url):
            skipped += 1
            continue
        import os as _os
        title = _os.path.basename(url.rstrip("/")) or url
        art_id = insert_article(source_id, title, url)
        if art_id:
            inserted += 1
            inserted_ids.append(art_id)

    if inserted > 0:
        started = trigger_process_pending(article_ids=inserted_ids)
        if not started:
            return jsonify({
                "status": "ok",
                "inserted": inserted,
                "skipped": skipped,
                "note": "URLs inserted; processing will start on next refresh (pipeline busy)",
            })

    return jsonify({"status": "ok", "inserted": inserted, "skipped": skipped})


@app.route("/api/cost/approve", methods=["POST"])
def api_cost_approve():
    """Approve the pending cost estimate to proceed with summarization."""
    approve_cost()
    return jsonify({"status": "ok"})


@app.route("/api/cost/decline", methods=["POST"])
def api_cost_decline():
    """Decline the pending cost estimate to skip summarization."""
    decline_cost()
    return jsonify({"status": "ok"})


@app.route("/api/cost/dismiss", methods=["POST"])
def api_cost_dismiss():
    """Dismiss the actual cost dialog after summarization."""
    dismiss_actual_cost()
    return jsonify({"status": "ok"})


@app.route("/api/settings", methods=["POST"])
def api_settings():
    """Update application settings.

    Accepts a JSON body with any subset of config keys: ``openai_api_key``,
    ``malpedia_api_key``, ``openai_model``, ``fetch_interval_minutes``,
    ``feeds``. Syncs feed sources to the database after saving.

    Returns:
        JSON with ``status`` (``"ok"`` or ``"error"``).
    """
    try:
        data = request.get_json()
        config = load_config()

        if "llm_provider" in data:
            config["llm_provider"] = data["llm_provider"]
        if "openai_api_key" in data:
            config["openai_api_key"] = data["openai_api_key"]
        if "openai_model" in data:
            config["openai_model"] = data["openai_model"]
        if "anthropic_api_key" in data:
            config["anthropic_api_key"] = data["anthropic_api_key"]
        if "anthropic_model" in data:
            config["anthropic_model"] = data["anthropic_model"]
        if "malpedia_api_key" in data:
            config["malpedia_api_key"] = data["malpedia_api_key"]
        if "fetch_interval_minutes" in data:
            config["fetch_interval_minutes"] = int(data["fetch_interval_minutes"])
        if "feeds" in data:
            safe_feeds = [
                f for f in data["feeds"]
                if isinstance(f.get("url"), str)
                and (f["url"].startswith("http://") or f["url"].startswith("https://"))
            ]
            config["feeds"] = safe_feeds

        # Email notification settings
        for key in ("smtp_host", "smtp_username", "smtp_password", "notification_email"):
            if key in data:
                config[key] = data[key]
        if "smtp_port" in data:
            config["smtp_port"] = int(data["smtp_port"])
        if "smtp_use_tls" in data:
            config["smtp_use_tls"] = bool(data["smtp_use_tls"])
        if "email_notifications_enabled" in data:
            config["email_notifications_enabled"] = bool(data["email_notifications_enabled"])
        if "email_mode" in data and data["email_mode"] in ("per_article", "digest"):
            config["email_mode"] = data["email_mode"]
        if "digest_period" in data and data["digest_period"] in ("day", "week"):
            config["digest_period"] = data["digest_period"]
        if "dedup_enabled" in data:
            config["dedup_enabled"] = bool(data["dedup_enabled"])
        if "dedup_threshold" in data:
            config["dedup_threshold"] = max(0.0, min(1.0, float(data["dedup_threshold"])))
        if "kaido_blog_enabled" in data:
            config["kaido_blog_enabled"] = bool(data["kaido_blog_enabled"])

        save_config(config)
        reschedule_digest()

        # Sync sources to database
        for feed in config.get("feeds", []):
            upsert_source(feed["name"], feed["url"], feed.get("enabled", True))

        return jsonify({"status": "ok"})
    except Exception as e:
        return jsonify({"status": "error", "error": str(e)}), 400


@app.route("/api/test-key", methods=["POST"])
def api_test_key():
    """Validate an OpenAI API key by listing models.

    Request body (JSON):
        api_key: The OpenAI API key to test.

    Returns:
        JSON with ``valid`` boolean and optional ``error`` string.
    """
    data = request.get_json()
    api_key = data.get("api_key", "").strip()
    if not api_key:
        return jsonify({"valid": False, "error": "No API key provided"})

    try:
        from openai import OpenAI

        client = OpenAI(api_key=api_key)
        client.models.list()
        return jsonify({"valid": True})
    except Exception as e:
        return jsonify({"valid": False, "error": str(e)})


@app.route("/api/test-anthropic-key", methods=["POST"])
def api_test_anthropic_key():
    """Validate an Anthropic API key by sending a minimal message.

    Request body (JSON):
        api_key: The Anthropic API key to test.

    Returns:
        JSON with ``valid`` boolean and optional ``error`` string.
    """
    data = request.get_json()
    api_key = data.get("api_key", "").strip()
    if not api_key:
        return jsonify({"valid": False, "error": "No API key provided"})

    try:
        import anthropic

        client = anthropic.Anthropic(api_key=api_key)
        client.messages.create(
            model=DEFAULT_ANTHROPIC_MODEL,
            max_tokens=10,
            messages=[{"role": "user", "content": "Hi"}],
        )
        return jsonify({"valid": True})
    except Exception as e:
        return jsonify({"valid": False, "error": str(e)})


@app.route("/api/test-malpedia-key", methods=["POST"])
def api_test_malpedia_key():
    """Validate a Malpedia API key by hitting the check endpoint.

    Request body (JSON):
        api_key: The Malpedia API key to test.

    Returns:
        JSON with ``valid`` boolean and optional ``error`` string.
    """
    data = request.get_json()
    api_key = data.get("api_key", "").strip()
    if not api_key:
        return jsonify({"valid": False, "error": "No API key provided"})

    try:
        import requests as req

        resp = req.get(
            "https://malpedia.caad.fkie.fraunhofer.de/api/check/apikey",
            headers={"Authorization": f"APIToken {api_key}"},
            timeout=15,
        )
        if resp.status_code == 200:
            return jsonify({"valid": True})
        return jsonify({"valid": False, "error": f"HTTP {resp.status_code}"})
    except Exception as e:
        return jsonify({"valid": False, "error": str(e)})


@app.route("/api/test-email", methods=["POST"])
def api_test_email():
    """Send a test email notification.

    Returns:
        JSON with ``success`` boolean and optional ``error`` string.
    """
    from notifier import send_test_email

    data = request.get_json(silent=True) or {}
    smtp_cfg = None
    if data.get("smtp_host"):
        smtp_cfg = {
            "host": data["smtp_host"],
            "port": int(data.get("smtp_port", 587)),
            "username": data.get("smtp_username", ""),
            "password": data.get("smtp_password", ""),
            "use_tls": bool(data.get("smtp_use_tls", True)),
            "recipient": data.get("notification_email", ""),
        }

    success, error = send_test_email(smtp_cfg=smtp_cfg)
    return jsonify({"success": success, "error": error})


@app.route("/api/report", methods=["POST"])
def api_report():
    cfg = load_config()
    token = cfg.get("report_token", "").strip()
    data = request.get_json(silent=True) or {}

    # Optional token check — skip if no token is configured
    if token and data.get("token") != token:
        return jsonify({"error": "Unauthorized"}), 403

    report_type = data.get("type", "Unknown")
    identifier  = data.get("identifier", "")
    llm_content = data.get("llm_content", "")
    metadata    = data.get("metadata", {})
    user_note   = data.get("user_note", "")

    from notifier import send_report_email
    ok, err = send_report_email(report_type, identifier, llm_content, metadata, user_note)
    if ok:
        return jsonify({"ok": True})
    return jsonify({"ok": False, "error": err}), 500


@app.route("/api/subcategories")
def api_subcategories():
    """Return sub-categories for a broad threat category as JSON.

    Query params:
        category: The broad category name (required).
        limit: Max articles per sub-category (default 50).
        days: Only include articles from the last N days (0 = all).

    Returns:
        JSON array of sub-category objects.
    """
    category = request.args.get("category", "").strip()
    if not category:
        return jsonify([])
    limit = request.args.get("limit", 50, type=int)
    days = request.args.get("days", 0, type=int)
    since_days = days if days > 0 else None
    subs = get_subcategories(category, limit_per_sub=limit, since_days=since_days)
    return jsonify(subs)


@app.route("/api/insight-estimate")
def api_insight_estimate():
    """Return a cost estimate before running a Trend Analysis or Forecast.

    Query params:
        category: The broad category name (required).
        subcategory: Optional entity tag for narrower focus.
        days: Only include articles from the last N days (0 = all).
        type: ``"trend"`` or ``"forecast"`` (default ``"forecast"``).

    Returns:
        JSON with ``article_count``, ``estimated_cost``, ``model``,
        and for trend: ``n_quarters``, ``n_years``.
    """
    from llm_client import get_model_name, has_api_key
    from summarizer import estimate_insight_cost, estimate_trend_cost

    category = request.args.get("category", "").strip()
    if not category:
        return jsonify({"error": "missing category parameter"}), 400

    subcategory = request.args.get("subcategory", "").strip() or None
    days = request.args.get("days", 0, type=int)
    since_days = days if days > 0 else None
    insight_type = request.args.get("type", "forecast")

    if not has_api_key():
        return jsonify({"error": "api_key_missing"})

    articles = get_articles_for_category(category, subcategory_tag=subcategory, since_days=since_days)
    if len(articles) < 3:
        return jsonify({"error": "insufficient_data", "article_count": len(articles)})

    model = get_model_name()

    if insight_type == "trend":
        estimated_cost, n_quarters, n_years = estimate_trend_cost(articles, model)
        return jsonify({
            "article_count": len(articles),
            "estimated_cost": estimated_cost,
            "model": model,
            "n_quarters": n_quarters,
            "n_years": n_years,
        })
    else:
        estimated_cost = estimate_insight_cost(len(articles), model)
        return jsonify({
            "article_count": len(articles),
            "estimated_cost": estimated_cost,
            "model": model,
        })


@app.route("/api/trend-analysis")
def api_trend_analysis():
    """Generate or return cached quarterly and yearly trend analyses for a category.

    Query params:
        category: The broad category name (required).
        subcategory: Optional entity tag for narrower focus.

    Returns:
        JSON with ``quarterly`` list, ``yearly`` list, ``model_used``,
        or an error object.
    """
    from summarizer import generate_trend_analysis

    category = request.args.get("category", "").strip()
    if not category:
        return jsonify({"error": "missing category parameter"}), 400

    subcategory = request.args.get("subcategory", "").strip() or None
    days = request.args.get("days", 0, type=int)
    since_days = days if days > 0 else None

    articles = get_articles_for_category(category, subcategory_tag=subcategory, since_days=since_days)
    if len(articles) < 3:
        return jsonify({"error": "insufficient_data", "article_count": len(articles)})

    pre_it, pre_cc, pre_cr, pre_ot = cost_tracker.get_tokens()
    result = generate_trend_analysis(category, subcategory_tag=subcategory, since_days=since_days)
    if result is None:
        return jsonify({"error": "generation_failed"}), 500

    post_it, post_cc, post_cr, post_ot = cost_tracker.get_tokens()
    inp_price, cache_read_price, out_price = _lookup_pricing(result["model_used"])
    cache_write_price = inp_price * 1.25
    actual_cost = (
        (post_it - pre_it)  * inp_price
        + (post_cc - pre_cc) * cache_write_price
        + (post_cr - pre_cr) * cache_read_price
        + (post_ot - pre_ot) * out_price
    ) / 1_000_000
    result["actual_cost"] = actual_cost

    return jsonify(result)


@app.route("/api/category-insight")
def api_category_insight():
    """Return or generate a trend/forecast insight for a category.

    Checks the cache first (valid for 24 hours if article hash
    matches). Generates a fresh insight via LLM if the cache is stale
    or missing.

    Query params:
        category: The broad category name (required).
        subcategory: Optional entity tag for narrower focus.

    Returns:
        JSON with ``trend``, ``forecast``, ``article_count``,
        ``model_used``, ``cached`` boolean, and ``generated_at``.
    """
    from datetime import datetime, timedelta
    from summarizer import generate_category_insight

    category = request.args.get("category", "").strip()
    if not category:
        return jsonify({"error": "missing category parameter"}), 400

    subcategory = request.args.get("subcategory", "").strip() or None
    days = request.args.get("days", 0, type=int)
    since_days = days if days > 0 else None

    # Build cache key: include time-filter suffix so filtered results don't
    # overwrite the all-time cache entry.
    cache_key = f"{category}::{subcategory}" if subcategory else category
    if since_days:
        cache_key = f"{cache_key}::days{since_days}"

    # Get articles for this category/subcategory and check minimum count
    articles = get_articles_for_category(category, subcategory_tag=subcategory, since_days=since_days)
    if len(articles) < 3:
        return jsonify({"error": "insufficient_data", "article_count": len(articles)})

    current_hash = _compute_category_hash(articles)

    # Check cache
    cached = get_category_insight(cache_key)
    if cached:
        cache_age_ok = False
        if cached["created_date"]:
            try:
                created = datetime.fromisoformat(cached["created_date"])
                cache_age_ok = (datetime.utcnow() - created) < timedelta(hours=24)
            except (ValueError, TypeError):
                pass

        if cached["article_hash"] == current_hash and cache_age_ok:
            return jsonify({
                "trend": cached["trend_text"],
                "forecast": cached["forecast_text"],
                "article_count": cached["article_count"],
                "model_used": cached["model_used"],
                "cached": True,
                "actual_cost": 0.0,
                "generated_at": cached["created_date"],
            })

    # Generate fresh insight, snapshot tokens to compute actual cost
    pre_it, pre_cc, pre_cr, pre_ot = cost_tracker.get_tokens()
    result = generate_category_insight(category, subcategory_tag=subcategory, since_days=since_days)
    if result is None:
        return jsonify({"error": "generation_failed"}), 500

    post_it, post_cc, post_cr, post_ot = cost_tracker.get_tokens()
    inp_price, cache_read_price, out_price = _lookup_pricing(result["model_used"])
    cache_write_price = inp_price * 1.25
    actual_cost = (
        (post_it - pre_it)  * inp_price
        + (post_cc - pre_cc) * cache_write_price
        + (post_cr - pre_cr) * cache_read_price
        + (post_ot - pre_ot) * out_price
    ) / 1_000_000

    # Save to cache
    save_category_insight(
        category_name=cache_key,
        trend_text=result["trend"],
        forecast_text=result["forecast"],
        article_count=result["article_count"],
        article_hash=current_hash,
        model_used=result["model_used"],
    )

    return jsonify({
        "trend": result["trend"],
        "forecast": result["forecast"],
        "article_count": result["article_count"],
        "model_used": result["model_used"],
        "cached": False,
        "actual_cost": actual_cost,
        "generated_at": datetime.utcnow().isoformat(),
    })


# === Intelligence API ===

@app.route("/api/intelligence/chat", methods=["POST"])
def api_intelligence_chat():
    """RAG-based chat endpoint for threat intelligence queries.

    Request body (JSON):
        messages: List of conversation message objects.
        category: Optional broad category name to scope retrieval to.

    Returns:
        JSON with ``response``, ``articles``, ``model_used``, ``error``.
    """
    from intelligence import chat as intelligence_chat
    data = request.get_json(silent=True) or {}
    messages = data.get("messages", [])
    if not messages:
        return jsonify({"error": "No messages provided"}), 400
    # Optional: explicit time window override (0 = search all, omit = auto-detect from query)
    since_days = data.get("since_days")
    if since_days is not None:
        try:
            since_days = int(since_days)
        except (ValueError, TypeError):
            since_days = None
    category = data.get("category")
    if category is not None and not isinstance(category, str):
        category = None
    result = intelligence_chat(messages, since_days=since_days, category=category)
    return jsonify(result)


@app.route("/api/intelligence/search", methods=["POST"])
def api_intelligence_search():
    """Semantic search endpoint over article embeddings.

    Request body (JSON):
        query: The search query string.
        top_k: Number of results to return (default 15, max 50).

    Returns:
        JSON with ``articles`` array and ``error`` field.
    """
    from embeddings import semantic_search
    data = request.get_json(silent=True) or {}
    query = data.get("query", "").strip()
    if not query:
        return jsonify({"articles": [], "error": "No query provided"})
    top_k = min(data.get("top_k", 15), 50)
    articles = semantic_search(query, top_k=top_k)
    return jsonify({"articles": articles, "error": None})


@app.route("/api/intelligence/status")
def api_intelligence_status():
    """Return embedding generation progress statistics.

    Returns:
        JSON with ``total_summarized`` and ``total_embedded`` counts.
    """
    stats = get_embedding_stats()
    return jsonify(stats)


# === Startup ===

def find_free_port(start=5000):
    """Find an available TCP port starting from the given port number.

    Tries ``start``, ``start + 1``, and falls back to ``start + 2``.

    Args:
        start: The first port number to try.

    Returns:
        An available port number.
    """
    for port in (start, start + 1):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            try:
                s.bind(("127.0.0.1", port))
                return port
            except OSError:
                continue
    return start + 2


def open_browser(port):
    """Open the application in the default web browser.

    Args:
        port: The port number the server is listening on.
    """
    webbrowser.open(f"http://127.0.0.1:{port}")


if __name__ == "__main__":
    # Initialize
    init_db()
    config = load_config()

    # Sync configured feeds into database
    for feed in config.get("feeds", []):
        upsert_source(feed["name"], feed["url"], feed.get("enabled", True))

    # Start background scheduler
    start_scheduler(app)

    host = os.environ.get("HOST", "127.0.0.1")
    port = int(os.environ.get("PORT", 0)) or find_free_port()

    logging.info(f"Starting Threat Loom on http://{host}:{port}")

    # Only open browser for local development (not inside Docker)
    if host == "127.0.0.1":
        threading.Timer(1.5, open_browser, args=[port]).start()

    app.run(host=host, port=port, debug=False)
