"""The failure type for an ingest that went wrong in a way we understand.

Ingest talks to the open web on a schedule, so most of what goes wrong is
ordinary: a site is down, a bridge is misconfigured, a host is rate limiting,
a feed answers with nothing. Those are conditions to report, not crashes to
debug — the message is already written for a person to read, it is stored on
the source and shown in the UI, and printing a stack trace for each one
buries the traces that do mean a bug.

So the backends and scrapers raise `IngestError` for anything they can
explain, and the jobs log it as a single line. Anything else that escapes
keeps its traceback, because anything else is a bug.
"""


class IngestError(Exception):
    """An ingest failure with a reason worth showing the person who added
    the source."""


class FeedRetired(IngestError):
    """The site has deliberately stopped serving this kind of feed.

    Different from an outage in one way that matters: the site is answering,
    it just won't serve the feed again. So it says nothing about whether the
    site is up and must not count toward the per-site breaker, whose generic
    "failing every request" message would otherwise hide this one.
    """
