from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException, Response, status
from sqlalchemy import func, or_
from sqlalchemy.orm import Session

from app.api.dependencies import get_current_user, require_admin
from app.config import settings
from app.core.content_filters import is_off_topic_story
from app.core.geo_tags import in_country, in_region, story_places
from app.database import get_db
from app.models.article import Article
from app.models.article_category import ArticleCategory
from app.models.category import Category
from app.models.country import Country
from app.models.newsletter import Newsletter
from app.models.newsletter_article import NewsletterArticle
from app.models.region import Region
from app.models.source import Source
from app.services.feed_text import split_paragraphs
from app.services.newsletter_pdf import PdfArticle, PdfNewsletter, PdfRelated, build_newsletter_pdf

router = APIRouter(
    prefix="",
    tags=["Articles"],
    dependencies=[Depends(get_current_user)],
)


def _visible_filter():
    """SQL predicate for stories worth showing.

    Below-threshold stories are collected and stored deliberately, so every read path
    has to exclude them. Rows scored before this feature existed are null and are let
    through here, then screened by the keyword filter in `_is_visible`.
    """
    return or_(
        Article.relevance_score.is_(None),
        Article.relevance_score >= settings.relevance_threshold,
    )


def _is_visible(article: Article) -> bool:
    """Row-level counterpart to `_visible_filter`, including the legacy-null fallback."""
    if article.relevance_score is not None:
        return article.relevance_score >= settings.relevance_threshold
    return not is_off_topic_story(article.title, article.summary or article.description)


def _rank_key(article: Article):
    """Defense relevance first, then importance, then recency."""
    return (
        article.relevance_score or 0,
        article.importance_score or 0,
        article.published_at or article.collected_at,
    )


def _serialize_article(db: Session, article: Article, category_names: list[str] | None = None) -> dict:
    if category_names is None:
        category_names = [
            name
            for (name,) in db.query(Category.name)
            .join(ArticleCategory, ArticleCategory.category_id == Category.id)
            .filter(ArticleCategory.article_id == article.id)
            .order_by(ArticleCategory.position.asc().nullslast(), Category.name.asc())
            .all()
        ]

    return {
        "id": article.id,
        "source_id": article.source_id,
        "title": article.title,
        "summary": article.summary,
        "description": article.description,
        "content_excerpt": article.content_excerpt,
        "image_url": article.image_url,
        "image_credit": article.image_credit,
        "text_credit": article.text_credit,
        "original_url": article.original_url,
        "canonical_url": article.canonical_url,
        "author": article.author,
        "language": article.language,
        "country_id": article.country_id,
        "region_id": article.region_id,
        "published_at": article.published_at.isoformat() if article.published_at else None,
        "collected_at": article.collected_at.isoformat() if article.collected_at else None,
        "importance_score": article.importance_score,
        "relevance_score": article.relevance_score,
        "reliability_score": article.reliability_score,
        "key_points": article.key_points,
        "categories": category_names,
        "processing_status": article.processing_status,
        "duplicate_status": article.duplicate_status,
        "created_at": article.created_at.isoformat() if article.created_at else None,
        "updated_at": article.updated_at.isoformat() if article.updated_at else None,
    }


def _serialize_articles(db: Session, articles: list[Article]) -> list[dict]:
    names_by_article: dict[int, list[str]] = defaultdict(list)
    if articles:
        rows = (
            db.query(ArticleCategory.article_id, Category.name)
            .join(Category, Category.id == ArticleCategory.category_id)
            .filter(ArticleCategory.article_id.in_([article.id for article in articles]))
            .order_by(ArticleCategory.position.asc().nullslast(), Category.name.asc())
            .all()
        )
        for article_id, name in rows:
            names_by_article[article_id].append(name)
    return [_serialize_article(db, article, names_by_article[article.id]) for article in articles]


@router.get("/dashboard")
def get_dashboard(db: Session = Depends(get_db)) -> dict:
    # Counts come from SQL for scored rows; only the legacy unscored rows need the keyword
    # pass, so just their text columns are loaded.
    scored = db.query(Article).filter(Article.relevance_score >= settings.relevance_threshold)
    legacy = [
        row.importance_score
        for row in db.query(
            Article.title, Article.summary, Article.description, Article.importance_score
        ).filter(Article.relevance_score.is_(None))
        if not is_off_topic_story(row.title, row.summary or row.description)
    ]
    total_news = scored.count() + len(legacy)
    important_news = scored.filter(Article.importance_score >= 80).count() + sum(
        score is not None and score >= 80 for score in legacy
    )
    category_count = db.query(Category.id).count()
    source_count = db.query(Source.id).count()

    def first_visible(order_by, limit: int) -> list[Article]:
        # Over-fetch so legacy rows dropped by the keyword filter don't leave the list short.
        rows = db.query(Article).filter(_visible_filter()).order_by(*order_by).limit(limit * 5).all()
        return [article for article in rows if _is_visible(article)][:limit]

    top_developments = first_visible(
        (  # SQL form of _rank_key
            func.coalesce(Article.relevance_score, 0).desc(),
            func.coalesce(Article.importance_score, 0).desc(),
            func.coalesce(Article.published_at, Article.collected_at).desc(),
        ),
        4,
    )
    latest_news = first_visible((Article.published_at.desc().nullslast(), Article.collected_at.desc()), 6)

    latest_newsletter = db.query(Newsletter).order_by(Newsletter.newsletter_date.desc()).first()
    newsletter_payload = {"available": False}
    if latest_newsletter is not None:
        newsletter_payload = {
            "available": True,
            "id": latest_newsletter.id,
            "title": latest_newsletter.title,
            "newsletter_date": latest_newsletter.newsletter_date.isoformat(),
        }

    return {
        "statistics": {
            "total_news": total_news,
            "important_news": important_news,
            "categories": category_count,
        },
        "source_count": source_count,
        "top_developments": _serialize_articles(db, top_developments),
        "latest_news": _serialize_articles(db, latest_news),
        "newsletter": newsletter_payload,
    }


@router.get("/countries")
def list_countries(db: Session = Depends(get_db)) -> list[dict]:
    countries = db.query(Country).order_by(Country.name.asc()).all()
    return [
        {
            "id": country.id,
            "name": country.name,
            "code": country.code,
            "is_active": country.is_active,
        }
        for country in countries
    ]


@router.get("/regions")
def list_regions(db: Session = Depends(get_db)) -> list[dict]:
    regions = db.query(Region).order_by(Region.name.asc()).all()
    return [
        {
            "id": region.id,
            "name": region.name,
            "is_active": region.is_active,
        }
        for region in regions
    ]


@router.get("/categories")
def list_categories(db: Session = Depends(get_db)) -> list[dict]:
    categories = db.query(Category).order_by(Category.name.asc()).all()
    return [
        {
            "id": category.id,
            "name": category.name,
            "slug": category.slug,
            "description": category.description,
            "is_active": category.is_active,
        }
        for category in categories
    ]


@dataclass
class ArticleFilters:
    q: str | None = None
    category_id: int | None = None
    country_id: int | None = None
    region_id: int | None = None
    source_id: int | None = None
    # Calendar days in NEWS_TIMEZONE, matched against when the story was published.
    published_from: date | None = None
    published_to: date | None = None


def article_filters(
    q: str | None = None,
    category_id: int | None = None,
    country_id: int | None = None,
    region_id: int | None = None,
    source_id: int | None = None,
    published_from: date | None = None,
    published_to: date | None = None,
) -> ArticleFilters:
    if published_from and published_to and published_from > published_to:
        raise HTTPException(
            status_code=422,
            detail="The start date must be on or before the end date.",
        )
    return ArticleFilters(q, category_id, country_id, region_id, source_id, published_from, published_to)


def _day_start(day: date) -> datetime:
    """Midnight at the start of `day` in the newsroom's timezone."""
    return datetime.combine(day, time.min, tzinfo=ZoneInfo(settings.news_timezone))


def _matching_ids(db: Session, filters: ArticleFilters) -> list[int]:
    """Ids of every visible story matching `filters`, newest first."""
    query = db.query(Article).filter(_visible_filter())
    if filters.q and filters.q.strip():
        term = f"%{filters.q.strip()}%"
        category_match = (
            db.query(ArticleCategory.article_id)
            .join(Category, Category.id == ArticleCategory.category_id)
            .filter(Category.name.ilike(term))
        )
        query = query.filter(
            or_(
                Article.title.ilike(term),
                Article.summary.ilike(term),
                Article.description.ilike(term),
                Article.id.in_(category_match),
            )
        )
    if filters.category_id is not None:
        query = query.filter(
            Article.id.in_(
                db.query(ArticleCategory.article_id).filter(ArticleCategory.category_id == filters.category_id)
            )
        )
    # Country and region are matched below on the places each story names, not in SQL:
    # the stored ones are the source's, which says nothing about most stories' subject.
    country_name = region_name = None
    if filters.country_id is not None:
        country_name = db.query(Country.name).filter(Country.id == filters.country_id).scalar()
        if country_name is None:
            return []
    if filters.region_id is not None:
        region_name = db.query(Region.name).filter(Region.id == filters.region_id).scalar()
        if region_name is None:
            return []
    if filters.source_id is not None:
        query = query.filter(Article.source_id == filters.source_id)
    # Stories without a publication date can't be placed in a range, so a date filter
    # leaves them out rather than guessing from when they were collected.
    if filters.published_from is not None:
        query = query.filter(Article.published_at >= _day_start(filters.published_from))
    if filters.published_to is not None:
        query = query.filter(Article.published_at < _day_start(filters.published_to + timedelta(days=1)))

    # Scored rows are already excluded in SQL; only the legacy nulls still need the
    # keyword pass, so just the id and text columns are loaded for the whole result set.
    candidates = query.with_entities(
        Article.id, Article.title, Article.summary, Article.description, Article.relevance_score,
        Article.country_id, Article.region_id,
    ).order_by(
        Article.published_at.desc().nullslast(), Article.collected_at.desc()
    ).all()
    rows = [
        row
        for row in candidates
        if row.relevance_score is not None
        or not is_off_topic_story(row.title, row.summary or row.description)
    ]
    if country_name is None and region_name is None:
        return [row.id for row in rows]

    country_names = dict(db.query(Country.id, Country.name).all())
    region_names = dict(db.query(Region.id, Region.name).all())
    matching = []
    for row in rows:
        text = f"{row.title} {row.summary or row.description or ''}"
        countries, regions = story_places(text, country_names.get(row.country_id), region_names.get(row.region_id))
        if country_name is not None and not in_country(country_name, countries, text):
            continue
        if region_name is not None and not in_region(region_name, regions, text):
            continue
        matching.append(row.id)
    return matching


@router.get("/articles")
def list_articles(
    page: int = 1,
    page_size: int = 12,
    filters: ArticleFilters = Depends(article_filters),
    db: Session = Depends(get_db),
) -> dict:
    page = max(page, 1)
    page_size = max(1, min(page_size, 100))
    ordered_ids = _matching_ids(db, filters)

    start = (page - 1) * page_size
    page_ids = ordered_ids[start:start + page_size]
    by_id = {article.id: article for article in db.query(Article).filter(Article.id.in_(page_ids)).all()} if page_ids else {}
    return {
        "items": _serialize_articles(db, [by_id[article_id] for article_id in page_ids]),
        "total": len(ordered_ids),
        "page": page,
        "page_size": page_size,
    }


# Declared before /articles/{article_id}, which would otherwise try to read "selection" as an id.
@router.get("/articles/selection")
def select_matching_articles(
    limit: int = 500,
    filters: ArticleFilters = Depends(article_filters),
    db: Session = Depends(get_db),
) -> dict:
    """Every story matching the filters, in brief, for "Select all" across pages."""
    ordered_ids = _matching_ids(db, filters)
    selected_ids = ordered_ids[: max(1, min(limit, 500))]
    rows = (
        db.query(Article.id, Article.title, Article.source_id, Article.published_at, Article.image_url)
        .filter(Article.id.in_(selected_ids))
        .all()
        if selected_ids
        else []
    )
    by_id = {row.id: row for row in rows}
    return {
        "items": [
            {
                "id": by_id[article_id].id,
                "title": by_id[article_id].title,
                "source_id": by_id[article_id].source_id,
                "published_at": by_id[article_id].published_at.isoformat() if by_id[article_id].published_at else None,
                "image_url": by_id[article_id].image_url,
            }
            for article_id in selected_ids
        ],
        "total": len(ordered_ids),
    }


@router.get("/articles/{article_id}")
def get_article(article_id: int, db: Session = Depends(get_db)) -> dict:
    article = db.query(Article).filter(Article.id == article_id).first()
    if article is None or not _is_visible(article):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Article not found")
    return _serialize_article(db, article)


def _related_articles(db: Session, exclude_ids: set[int], limit: int) -> list[Article]:
    """Most recent stories sharing the most categories with `exclude_ids`, topped up with the latest news."""
    category_ids = [
        category_id
        for (category_id,) in db.query(ArticleCategory.category_id)
        .filter(ArticleCategory.article_id.in_(exclude_ids))
        .distinct()
    ]
    candidates: list[Article] = []
    if category_ids:
        shared = func.count(ArticleCategory.category_id).label("shared")
        candidates = [
            article
            for article, _ in db.query(Article, shared)
            .join(ArticleCategory, ArticleCategory.article_id == Article.id)
            .filter(
                ArticleCategory.category_id.in_(category_ids),
                Article.id.notin_(exclude_ids),
                _visible_filter(),
            )
            .group_by(Article.id)
            .order_by(shared.desc(), Article.published_at.desc().nullslast())
            .limit(limit * 4)
        ]
    if len(candidates) < limit * 4:
        seen = exclude_ids | {article.id for article in candidates}
        candidates += (
            db.query(Article)
            .filter(Article.id.notin_(seen), _visible_filter())
            .order_by(Article.published_at.desc().nullslast(), Article.collected_at.desc())
            .limit(limit * 4)
            .all()
        )

    related: list[Article] = []
    seen_titles: set[str] = set()
    for article in candidates:
        if article.normalized_title in seen_titles:
            continue
        if not _is_visible(article):
            continue
        seen_titles.add(article.normalized_title)
        related.append(article)
        if len(related) == limit:
            break
    return related


@router.get("/articles/{article_id}/related")
def get_related_articles(article_id: int, limit: int = 4, db: Session = Depends(get_db)) -> list[dict]:
    if db.query(Article.id).filter(Article.id == article_id).first() is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Article not found")
    limit = max(1, min(limit, 12))
    return _serialize_articles(db, _related_articles(db, {article_id}, limit))


@router.delete("/articles", dependencies=[Depends(require_admin)])
def clear_all_articles(db: Session = Depends(get_db)) -> dict:
    # Newsletters and their join rows cascade-delete when articles go; clear newsletters first
    # so their FK to articles is gone, then bulk-delete articles (which cascade article_categories).
    deleted_newsletters = db.query(Newsletter).delete(synchronize_session=False)
    deleted_articles = db.query(Article).delete(synchronize_session=False)
    db.commit()
    return {"deleted_articles": deleted_articles, "deleted_newsletters": deleted_newsletters}


@router.get("/newsletters/{newsletter_id}")
def get_newsletter(newsletter_id: int, db: Session = Depends(get_db)) -> dict:
    newsletter = db.query(Newsletter).filter(Newsletter.id == newsletter_id).first()
    if newsletter is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Newsletter not found")

    article_rows = (
        db.query(Article)
        .join(NewsletterArticle, NewsletterArticle.article_id == Article.id)
        .filter(NewsletterArticle.newsletter_id == newsletter.id)
        .order_by(NewsletterArticle.position.asc())
        .all()
    )
    article_rows = [article for article in article_rows if _is_visible(article)]

    return {
        "id": newsletter.id,
        "title": newsletter.title,
        "newsletter_date": newsletter.newsletter_date.isoformat(),
        "intro": newsletter.intro,
        "status": newsletter.status,
        "generated_at": newsletter.generated_at.isoformat() if newsletter.generated_at else None,
        "published_at": newsletter.published_at.isoformat() if newsletter.published_at else None,
        "articles": _serialize_articles(db, article_rows),
    }


@router.post("/newsletters/generate", dependencies=[Depends(require_admin)])
def generate_newsletter(db: Session = Depends(get_db)) -> dict:
    # The brief is dated in the newsroom's timezone; the server itself runs on UTC.
    newsletter_date = datetime.now(ZoneInfo(settings.news_timezone)).date()
    newsletter = db.query(Newsletter).filter(Newsletter.newsletter_date == newsletter_date).first()
    # An existing brief with no stories (e.g. generated before any collection ran) is
    # refilled rather than kept, so it doesn't block the day's real brief.
    is_empty = newsletter is not None and not db.query(
        db.query(NewsletterArticle.article_id).filter(NewsletterArticle.newsletter_id == newsletter.id).exists()
    ).scalar()
    if newsletter is None or is_empty:
        article_candidates = (
            db.query(Article)
            .filter(_visible_filter())
            .order_by(Article.published_at.desc().nullslast(), Article.collected_at.desc())
            .limit(200)
            .all()
        )
        recent = [article for article in article_candidates if _is_visible(article)][:40]
        if not recent:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="No stories to include yet. Collect the latest news first.",
            )
        # Strongest defense stories first, then full-text publishers ahead of summary-only
        # ones; sorted() is stable, so each pass preserves the order of the one before.
        ranked = sorted(recent, key=_rank_key, reverse=True)
        ranked = sorted(ranked, key=lambda article: not article.content_excerpt)
        article_candidates = []
        per_source: dict[int, int] = {}
        for article in ranked:
            if per_source.get(article.source_id, 0) >= 2:
                continue
            per_source[article.source_id] = per_source.get(article.source_id, 0) + 1
            article_candidates.append(article)
            if len(article_candidates) == 5:
                break
        if len(article_candidates) < 5:
            article_candidates += [article for article in ranked if article not in article_candidates][: 5 - len(article_candidates)]

        if newsletter is None:
            newsletter = Newsletter(
                newsletter_date=newsletter_date,
                title=f"Defense Brief - {newsletter_date.isoformat()}",
                intro="Today's defense briefing highlights the key developments across the monitored theaters.",
                status="draft",
            )
            db.add(newsletter)
        newsletter.generated_at = datetime.now(timezone.utc)
        db.flush()

        for position, article in enumerate(article_candidates):
            db.add(
                NewsletterArticle(
                    newsletter_id=newsletter.id,
                    article_id=article.id,
                    position=position,
                )
            )

        db.commit()
        db.refresh(newsletter)

    return get_newsletter(newsletter.id, db)


@router.get("/newsletters/{newsletter_id}/pdf")
def download_newsletter_pdf(newsletter_id: int, db: Session = Depends(get_db)) -> Response:
    newsletter = db.query(Newsletter).filter(Newsletter.id == newsletter_id).first()
    if newsletter is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Newsletter not found")

    article_rows = (
        db.query(Article)
        .join(NewsletterArticle, NewsletterArticle.article_id == Article.id)
        .filter(NewsletterArticle.newsletter_id == newsletter.id)
        .order_by(NewsletterArticle.position.asc())
        .all()
    )
    article_rows = [article for article in article_rows if _is_visible(article)]

    related_rows = _related_articles(db, {article.id for article in article_rows}, 5) if article_rows else []

    source_names = dict(
        db.query(Source.id, Source.name)
        .filter(Source.id.in_({article.source_id for article in article_rows + related_rows}))
        .all()
    )

    def category_names(article_id: int) -> list[str]:
        return [
            name
            for (name,) in db.query(Category.name)
            .join(ArticleCategory, ArticleCategory.category_id == Category.id)
            .filter(ArticleCategory.article_id == article_id)
            .order_by(Category.name.asc())
            .all()
        ]

    pdf_articles = []
    for position, article in enumerate(article_rows, start=1):
        key_points = [
            line.lstrip("-* ").strip()
            for line in (article.key_points or "").splitlines()
            if line.strip()
        ]
        pdf_articles.append(
            PdfArticle(
                position=position,
                title=article.title,
                summary=article.summary or article.description,
                body=split_paragraphs(article.content_excerpt),
                key_points=key_points,
                categories=category_names(article.id),
                source_name=source_names.get(article.source_id),
                author=article.author,
                published_at=article.published_at,
                url=article.original_url,
                image_url=article.image_url,
            )
        )

    pdf_related = [
        PdfRelated(
            title=article.title,
            source_name=source_names.get(article.source_id),
            published_at=article.published_at,
            url=article.original_url,
            categories=category_names(article.id),
        )
        for article in related_rows
    ]

    pdf_bytes = build_newsletter_pdf(
        PdfNewsletter(
            title=newsletter.title,
            newsletter_date=newsletter.newsletter_date,
            intro=newsletter.intro,
            generated_at=newsletter.generated_at,
            articles=pdf_articles,
            related=pdf_related,
            edition=newsletter.id,
        )
    )
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={
            "Content-Disposition": f'attachment; filename="defense-brief-{newsletter.newsletter_date.isoformat()}.pdf"',
        },
    )
