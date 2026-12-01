"""Turning a recommended ``SourceOption`` into a ``Source``.

Shared by the browser extension's "create this source" and by source
suggestions, which build the same source twice: once unsaved, to fetch a
sample of its posts for the taste check, and again for real when the person
presses Add.
"""

from typing import Dict, Optional

from db.source import Source
from db.source_template import SourceTemplate
from route_models.extension import SourceOption


class OptionError(ValueError):
    """The option can't be turned into a source. ``status`` is the HTTP code
    the extension answers with."""

    def __init__(self, message: str, status: int = 422):
        super().__init__(message)
        self.status = status


def source_from_option(
    user_hash: str,
    feed_hash: str,
    option: SourceOption,
    name: str,
    parameters: Optional[Dict[str, str]] = None,
    cookie: Optional[str] = None,
    rendered: bool = False,
) -> Source:
    """The (unsaved) source this option describes."""
    if option.strategy == "scrape":
        parameters = dict(parameters or {})
        if not parameters.get("home_page"):
            raise OptionError(
                "A scraped source needs the selectors from an analysis "
                "pass (parameters, including home_page)"
            )
        if cookie:
            parameters["cookie"] = cookie
        return Source(
            user_hash=user_hash,
            feed_hash=feed_hash,
            name=name,
            url=parameters["home_page"],
            kind="html",
            config={**parameters, "render": rendered},
        )
    if option.strategy == "template":
        template = SourceTemplate.read(name_hash=option.template_name_hash or "")
        if template is None:
            raise OptionError("Source template not found", status=404)
        template_parameters = dict(option.template_parameters or {})
        if cookie and "cookie" in template.parameters:
            template_parameters["cookie"] = cookie
        try:
            source_url = template.create_rss_url(**template_parameters)
        except Exception as e:
            raise OptionError(str(e))
        return Source(
            user_hash=user_hash,
            feed_hash=feed_hash,
            name=name,
            url=source_url,
            template_name_hash=template.name_hash,
            template_parameters=template_parameters,
            kind=template.kind,
        )
    if option.strategy == "rss":
        if not option.feed_url:
            raise OptionError("This option has no feed URL")
        return Source(
            user_hash=user_hash, feed_hash=feed_hash, name=name, url=option.feed_url
        )
    raise OptionError(f"Unknown strategy '{option.strategy}'")
