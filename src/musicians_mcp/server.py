from __future__ import annotations

import logging
from typing import Any

from mcp.server.fastmcp import FastMCP

from musicians_mcp.db import (
    approve_staged_musician_query,
    create_import_job_query,
    detect_staged_profile_conflicts_query,
    fetch_musicbrainz_artist_query,
    fetch_wikidata_profile_query,
    get_musician_profile_query,
    get_review_queue_query,
    health_check_query,
    process_import_job_batch_query,
    process_import_job_next_query,
    resolve_musician_identity_query,
    search_musicians_query,
    stage_musician_from_sources_query,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
)
logger = logging.getLogger(__name__)

mcp = FastMCP("musicians-mcp")


@mcp.tool()
def health_check() -> dict[str, Any]:
    """Return whether the server can connect to Supabase."""
    logger.info("Tool called: health_check")
    return health_check_query()


@mcp.tool()
def search_musicians(query: str, limit: int = 10) -> list[dict[str, Any]]:
    """Search musicians across key profile fields."""
    logger.info("Tool called: search_musicians query=%r limit=%s", query, limit)
    return search_musicians_query(query=query, limit=limit)


@mcp.tool()
def get_musician_profile(musician_id: str) -> dict[str, Any]:
    """Return a musician profile with fact claims and external identifiers."""
    logger.info("Tool called: get_musician_profile musician_id=%s", musician_id)
    return get_musician_profile_query(musician_id=musician_id)


@mcp.tool()
def create_import_job(names: list[str], job_name: str | None = None) -> dict[str, Any]:
    """Create a new musician import job."""
    logger.info(
        "Tool called: create_import_job names_count=%s job_name=%r",
        len(names),
        job_name,
    )
    return create_import_job_query(names=names, job_name=job_name)


@mcp.tool()
def get_review_queue(limit: int = 20) -> list[dict[str, Any]]:
    """Return staged musician profiles awaiting review."""
    logger.info("Tool called: get_review_queue limit=%s", limit)
    return get_review_queue_query(limit=limit)


@mcp.tool()
def approve_staged_musician(staged_profile_id: str) -> dict[str, Any]:
    """Approve a staged musician via the database RPC function."""
    logger.info("Tool called: approve_staged_musician staged_profile_id=%s", staged_profile_id)
    return approve_staged_musician_query(staged_profile_id=staged_profile_id)


@mcp.tool()
def resolve_musician_identity(name: str, limit: int = 5) -> dict[str, Any]:
    """Search Wikidata and MusicBrainz for ranked musician identity candidates."""
    logger.info("Tool called: resolve_musician_identity name=%r limit=%s", name, limit)
    return resolve_musician_identity_query(name=name, limit=limit)


@mcp.tool()
def fetch_wikidata_profile(qid: str) -> dict[str, Any]:
    """Fetch and normalize one Wikidata item."""
    logger.info("Tool called: fetch_wikidata_profile qid=%s", qid)
    return fetch_wikidata_profile_query(qid=qid)


@mcp.tool()
def fetch_musicbrainz_artist(mbid: str) -> dict[str, Any]:
    """Fetch and normalize one MusicBrainz artist."""
    logger.info("Tool called: fetch_musicbrainz_artist mbid=%s", mbid)
    return fetch_musicbrainz_artist_query(mbid=mbid)


@mcp.tool()
def stage_musician_from_sources(
    input_name: str,
    import_job_id: str | None = None,
    wikidata_qid: str | None = None,
    musicbrainz_artist_id: str | None = None,
) -> dict[str, Any]:
    """Resolve, normalize, and stage a musician profile from trusted external sources."""
    logger.info(
        "Tool called: stage_musician_from_sources input_name=%r import_job_id=%r wikidata_qid=%r musicbrainz_artist_id=%r",
        input_name,
        import_job_id,
        wikidata_qid,
        musicbrainz_artist_id,
    )
    return stage_musician_from_sources_query(
        input_name=input_name,
        import_job_id=import_job_id,
        wikidata_qid=wikidata_qid,
        musicbrainz_artist_id=musicbrainz_artist_id,
    )


@mcp.tool()
def detect_staged_profile_conflicts(staged_profile_id: str) -> dict[str, Any]:
    """Compare staged facts for a profile and return property-level conflicts."""
    logger.info("Tool called: detect_staged_profile_conflicts staged_profile_id=%s", staged_profile_id)
    return detect_staged_profile_conflicts_query(staged_profile_id=staged_profile_id)


@mcp.tool()
def process_import_job_next(import_job_id: str) -> dict[str, Any]:
    """Process exactly one pending name from an import job."""
    logger.info("Tool called: process_import_job_next import_job_id=%s", import_job_id)
    return process_import_job_next_query(import_job_id=import_job_id)


@mcp.tool()
def process_import_job_batch(import_job_id: str, max_names: int = 5) -> dict[str, Any]:
    """Process up to max_names pending names from an import job without approval."""
    logger.info(
        "Tool called: process_import_job_batch import_job_id=%s max_names=%s",
        import_job_id,
        max_names,
    )
    return process_import_job_batch_query(import_job_id=import_job_id, max_names=max_names)


def main() -> None:
    logger.info("Starting musicians MCP server")
    mcp.run()


if __name__ == "__main__":
    main()