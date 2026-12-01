from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException

from typing import List, Union

from db.feed import Feed
from db.source import Source
from db.source_review import remove_source_articles, snooze
from db.source_template import SourceTemplate
from db.user import User
from ingest.jobs import ingest_source_now, rescrape_source
from route_models.item import ItemResponse
from route_models.acknowledge import AcknowledgeResponse
from route_models.source import SourceRouteModel
from route_models.source_scraped import ScrapedSourceCreate
from route_models.source_update import SourceUpdate
from routers.auth import authenticate

source_router = APIRouter()

# Distinguishes "leave config alone" from an explicit new value, mirroring
# Source.update()'s own sentinel.
_UNSET = object()


@source_router.post(
    "/create",
    summary="Create a source (within a feed)",
    response_model=AcknowledgeResponse,
)
def create_source(
    feed_name_hash: str,
    source_name: str,
    source_url: str,
    background_tasks: BackgroundTasks,
    user: User = Depends(authenticate),
) -> AcknowledgeResponse:
    feed = Feed.read(user_hash=user.name_hash, name_hash=feed_name_hash)
    if feed is None:
        raise HTTPException(status_code=404, detail="Feed not found")
    source = Source(
        user_hash=user.name_hash,
        feed_hash=feed_name_hash,
        name=source_name,
        url=source_url,
    )
    if source.exists():
        raise HTTPException(
            status_code=409,
            detail=f'A source named "{source_name}" already exists in this feed',
        )
    feed.add_source(source)
    # kick off the first ingest right away instead of waiting for the schedule
    background_tasks.add_task(ingest_source_now, source)
    return AcknowledgeResponse()


@source_router.post(
    "/create_scraped",
    summary="Create a source that scrapes a web page with CSS selectors",
    response_model=SourceRouteModel,
)
def create_scraped_source(
    request: ScrapedSourceCreate,
    background_tasks: BackgroundTasks,
    user: User = Depends(authenticate),
) -> SourceRouteModel:
    """Save the selectors a user approved in the analysis preview.

    Unlike a template source, this one carries its own selectors and is
    extracted in-process, so a page that only exists after JavaScript runs can
    be ingested the same way it was previewed.
    """
    feed = Feed.read(user_hash=user.name_hash, name_hash=request.feed_hash)
    if feed is None:
        raise HTTPException(status_code=404, detail="Feed not found")

    page_url = request.parameters.get("home_page")
    if not page_url:
        raise HTTPException(
            status_code=422, detail="A page URL (home_page) is required"
        )

    source = Source(
        user_hash=user.name_hash,
        feed_hash=request.feed_hash,
        name=request.source_name,
        url=page_url,
        kind="html",
        config={**request.parameters, "render": request.rendered},
    )
    if source.exists():
        raise HTTPException(
            status_code=409,
            detail=(
                f'A source named "{request.source_name}" already exists in '
                "this feed. Pick a different name."
            ),
        )

    feed.add_source(source)
    # kick off the first ingest right away instead of waiting for the schedule
    background_tasks.add_task(ingest_source_now, source)
    return SourceRouteModel.from_db_model(source)


@source_router.post(
    "/create_feed",
    summary="Add another feed as a source (shares its items and votes)",
    response_model=SourceRouteModel,
)
def create_feed_source(
    feed_name_hash: str,
    source_feed_name_hash: str,
    user: User = Depends(authenticate),
) -> SourceRouteModel:
    feed = Feed.read(user_hash=user.name_hash, name_hash=feed_name_hash)
    if feed is None:
        raise HTTPException(status_code=404, detail="Feed not found")

    origin_feed = Feed.read(user_hash=user.name_hash, name_hash=source_feed_name_hash)
    if origin_feed is None:
        raise HTTPException(status_code=404, detail="Source feed not found")

    try:
        source = feed.add_feed_source(origin_feed)
    except ValueError as e:
        raise HTTPException(status_code=409, detail=str(e))

    return SourceRouteModel.from_db_model(source)


@source_router.post(
    "/update",
    summary="Update a source's name, URL, or template parameters",
    response_model=SourceRouteModel,
)
def update_source(
    update: SourceUpdate,
    background_tasks: BackgroundTasks,
    user: User = Depends(authenticate),
) -> SourceRouteModel:
    try:
        source = Source.read(
            user_hash=user.name_hash,
            feed_hash=update.feed_name_hash,
            source_hash=update.source_name_hash,
        )
    except ValueError:
        raise HTTPException(status_code=404, detail="Source not found")

    new_name = update.source_name.strip()
    if not new_name:
        raise HTTPException(status_code=422, detail="Source name cannot be empty")

    # renaming must not collide with another source in the feed
    if new_name != source.name:
        other = Source(
            user_hash=user.name_hash,
            feed_hash=update.feed_name_hash,
            name=new_name,
            url=str(source.url),
        )
        if other.exists():
            raise HTTPException(
                status_code=409,
                detail=f'A source named "{new_name}" already exists in this feed',
            )

    new_url = str(source.url)
    new_parameters = None
    new_config = _UNSET
    if source.kind == "html" and update.parameters is not None:
        # Scraped sources keep their selectors in `config`, and the page they
        # scrape is one of those selectors' values.
        new_config = dict(update.parameters)
        new_url = new_config.get("home_page") or new_url
    elif source.template_name_hash and update.parameters is not None:
        template = SourceTemplate.read(name_hash=source.template_name_hash)
        if not template:
            raise HTTPException(status_code=404, detail="Source template not found")
        try:
            new_url = template.create_rss_url(**update.parameters)
        except Exception as e:
            raise HTTPException(status_code=422, detail=str(e))
        new_parameters = update.parameters
    elif update.source_url:
        new_url = update.source_url

    url_changed = new_url != str(source.url)
    update_kwargs = {}
    # null means "reset to server default", so only apply the interval when
    # the field was actually sent
    if "ingest_interval_minutes" in update.model_fields_set:
        update_kwargs["ingest_interval"] = update.ingest_interval_minutes
    if update.source_color is not None:
        update_kwargs["color"] = update.source_color
    if new_config is not _UNSET:
        update_kwargs["config"] = new_config
    source.update(
        name=new_name,
        url=new_url,
        template_parameters=new_parameters,
        **update_kwargs,
    )

    if url_changed and source.paused_at is None:
        # fetch the new URL right away instead of waiting for the schedule
        background_tasks.add_task(ingest_source_now, source)

    return SourceRouteModel.from_db_model(source)


@source_router.post(
    "/rescrape",
    summary="Re-scrape a source's items for content, media, and embeddings",
    response_model=AcknowledgeResponse,
)
def rescrape_source_route(
    feed_name_hash: str,
    source_name_hash: str,
    background_tasks: BackgroundTasks,
    user: User = Depends(authenticate),
) -> AcknowledgeResponse:
    try:
        source = Source.read(
            user_hash=user.name_hash,
            feed_hash=feed_name_hash,
            source_hash=source_name_hash,
        )
    except ValueError:
        raise HTTPException(status_code=404, detail="Source not found")

    # Re-collect images/content/media and regenerate embeddings in the
    # background; this does NOT re-fetch the RSS feed for new items.
    background_tasks.add_task(rescrape_source, source)
    return AcknowledgeResponse()


@source_router.get(
    "/items", summary="Get all items in a source", response_model=List[ItemResponse]
)
def get_items(
    feed_name_hash: str,
    source_name_hash: str,
    skip: Union[int, None] = None,
    limit: Union[int, None] = None,
    user: User = Depends(authenticate),
) -> List[ItemResponse]:
    try:
        source = Source.read(
            user_hash=user.name_hash,
            feed_hash=feed_name_hash,
            source_hash=source_name_hash,
        )
        items = source.query_items(skip=skip, limit=limit)
        return [ItemResponse.from_db_model(item) for item in items]
    except Exception:
        raise HTTPException(status_code=404, detail="Source not found")


@source_router.delete(
    "/delete",
    summary="Delete a source",
    response_model=AcknowledgeResponse,
)
def delete_source(
    feed_name_hash: str,
    source_name_hash: str,
    remove_articles: bool = False,
    user: User = Depends(authenticate),
) -> AcknowledgeResponse:
    """Delete a source. Its articles stay in the feed unless
    ``remove_articles`` is set, which also takes out the articles only this
    source brought in (see ``db.source_review.remove_source_articles`` for
    which ones are kept regardless)."""
    feed = Feed.read(user_hash=user.name_hash, name_hash=feed_name_hash)
    source = _read_source(user, feed_name_hash, source_name_hash)
    if remove_articles:
        remove_source_articles(source)
    feed.delete_source(source)
    return AcknowledgeResponse


def _read_source(user: User, feed_name_hash: str, source_name_hash: str) -> Source:
    try:
        return Source.read(
            user_hash=user.name_hash,
            feed_hash=feed_name_hash,
            source_hash=source_name_hash,
        )
    except ValueError:
        raise HTTPException(status_code=404, detail="Source not found")


@source_router.post(
    "/pause",
    summary="Stop checking a source, or start again",
    response_model=SourceRouteModel,
)
def pause_source(
    feed_name_hash: str,
    source_name_hash: str,
    paused: bool = True,
    user: User = Depends(authenticate),
) -> SourceRouteModel:
    source = _read_source(user, feed_name_hash, source_name_hash)
    if source.is_feed_source:
        raise HTTPException(
            status_code=422,
            detail="A feed source is never fetched, so there is nothing to pause",
        )
    source.set_paused(paused)
    return SourceRouteModel.from_db_model(source)


@source_router.post(
    "/keep",
    summary="Keep a source the review suggested removing, and stop suggesting it",
    response_model=AcknowledgeResponse,
)
def keep_source(
    feed_name_hash: str,
    source_name_hash: str,
    user: User = Depends(authenticate),
) -> AcknowledgeResponse:
    source = _read_source(user, feed_name_hash, source_name_hash)
    snooze(source)
    return AcknowledgeResponse()
