"""Source adapters for GitHub, Confluence, and Google Docs."""

from amy_docs.adapters.base import (
    AdapterError,
    ChildRef,
    FetchedDocument,
    FetchedTab,
    HttpError,
)
from amy_docs.adapters.confluence import (
    ConfluenceClient,
    fetch_confluence_document,
    parse_confluence_url,
)
from amy_docs.adapters.gdocs import (
    GDocsNotFoundError,
    fetch_gdoc_from_scraper,
    pack_gdoc_payload,
    parse_gdoc_url,
)
from amy_docs.adapters.github import (
    GitHubDocClient,
    fetch_github_document,
    parse_github_url,
)

__all__ = [
    "AdapterError",
    "ChildRef",
    "ConfluenceClient",
    "FetchedDocument",
    "FetchedTab",
    "GDocsNotFoundError",
    "GitHubDocClient",
    "HttpError",
    "fetch_confluence_document",
    "fetch_gdoc_from_scraper",
    "fetch_github_document",
    "pack_gdoc_payload",
    "parse_confluence_url",
    "parse_gdoc_url",
    "parse_github_url",
]
