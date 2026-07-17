from __future__ import annotations

import json
import logging
import os
from datetime import datetime, timezone
from functools import lru_cache
from typing import Any, Iterable

from dotenv import load_dotenv
from supabase import Client, create_client

from musicians_mcp.external_sources import (
    fetch_musicbrainz_artist_profile,
    fetch_wikidata_profile_data,
    normalize_name,
    resolve_musician_identity,
    score_identity_match,
)

load_dotenv()

logger = logging.getLogger(__name__)

HIGH_CONFIDENCE_MATCH_SCORE = 92.0
SECONDARY_SUPPORT_MATCH_SCORE = 88.0
MIN_SCORE_GAP = 7.5
CONFLICT_PROPERTIES = {
    "birth_date",
    "death_date",
    "nationality",
    "country",
    "country_of_citizenship",
    "primary_role",
    "occupation",
    "role",
}


class ConfigurationError(RuntimeError):
    """Raised when required environment configuration is missing."""


class DatabaseOperationError(RuntimeError):
    """Raised when a Supabase operation fails."""


def _require_env(name: str) -> str:
    value = os.getenv(name)
    if not value:
        raise ConfigurationError(f"Missing required environment variable: {name}")
    return value


@lru_cache(maxsize=1)
def get_supabase_client() -> Client:
    url = _require_env("SUPABASE_URL")
    key = _require_env("SUPABASE_SERVICE_ROLE_KEY")
    logger.info("Creating Supabase client for %s", url)
    return create_client(url, key)


def _rows_from_response(response: Any) -> list[dict[str, Any]]:
    data = getattr(response, "data", None)
    if data is None:
        return []
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        return [data]
    return [{"value": data}]


def _normalize_limit(limit: int, default: int, maximum: int) -> int:
    if limit <= 0:
        return default
    return min(limit, maximum)


def _normalize_search_query(query: str) -> str:
    cleaned = " ".join(query.strip().replace(",", " ").split())
    if not cleaned:
        raise ValueError("query must not be empty")
    return cleaned


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _dedupe_strings(values: Iterable[Any]) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for value in values:
        if value is None:
            continue
        text = str(value).strip()
        if not text:
            continue
        if text not in seen:
            seen.add(text)
            result.append(text)
    return result


def _maybe_json_dict(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return value
    if isinstance(value, str):
        try:
            loaded = json.loads(value)
            return loaded if isinstance(loaded, dict) else {}
        except json.JSONDecodeError:
            return {}
    return {}


def _string_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, list):
        return _dedupe_strings(value)
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            return []
        if stripped.startswith("["):
            try:
                loaded = json.loads(stripped)
                if isinstance(loaded, list):
                    return _dedupe_strings(loaded)
            except json.JSONDecodeError:
                pass
        if "," in stripped:
            return _dedupe_strings(part.strip() for part in stripped.split(","))
        return [stripped]
    return []


def _first_present(mapping: dict[str, Any], keys: Iterable[str]) -> Any:
    for key in keys:
        value = mapping.get(key)
        if value not in (None, "", [], {}):
            return value
    return None


def _row_identifier(row: dict[str, Any]) -> Any:
    return row.get("id") or row.get("job_id") or row.get("staged_profile_id")


def _single_row_by_candidate_keys(
    table: str,
    identifier_value: str,
    candidate_keys: Iterable[str],
) -> dict[str, Any]:
    client = get_supabase_client()
    errors: list[str] = []
    for key in candidate_keys:
        try:
            logger.info("DB fetch from %s where %s=%s", table, key, identifier_value)
            response = (
                client.table(table).select("*").eq(key, identifier_value).limit(1).execute()
            )
            rows = _rows_from_response(response)
            if rows:
                return rows[0]
        except Exception as exc:
            errors.append(f"{key}: {exc}")
    raise DatabaseOperationError(
        f"No row found in {table} for value {identifier_value}. Attempts: {' | '.join(errors) or 'no matching rows'}"
    )


def _insert_row_with_fallback(table: str, payloads: list[dict[str, Any]]) -> dict[str, Any]:
    client = get_supabase_client()
    errors: list[str] = []
    for payload in payloads:
        cleaned_payload = {key: value for key, value in payload.items() if value is not None}
        try:
            logger.info("DB insert into %s with keys=%s", table, sorted(cleaned_payload.keys()))
            response = client.table(table).insert(cleaned_payload).execute()
            rows = _rows_from_response(response)
            return rows[0] if rows else {}
        except Exception as exc:
            errors.append(f"keys {sorted(cleaned_payload.keys())}: {exc}")
            logger.warning("DB insert fallback failed for %s: %s", table, errors[-1])
    raise DatabaseOperationError(
        f"Failed to insert into {table}. Attempts: {' | '.join(errors)}"
    )


def _update_row_with_fallback(
    table: str,
    identifier_value: str,
    identifier_keys: Iterable[str],
    payloads: list[dict[str, Any]],
) -> dict[str, Any]:
    client = get_supabase_client()
    errors: list[str] = []
    for identifier_key in identifier_keys:
        for payload in payloads:
            cleaned_payload = {key: value for key, value in payload.items() if value is not None}
            try:
                logger.info(
                    "DB update %s where %s=%s with keys=%s",
                    table,
                    identifier_key,
                    identifier_value,
                    sorted(cleaned_payload.keys()),
                )
                response = (
                    client.table(table)
                    .update(cleaned_payload)
                    .eq(identifier_key, identifier_value)
                    .execute()
                )
                rows = _rows_from_response(response)
                return rows[0] if rows else {}
            except Exception as exc:
                errors.append(f"{identifier_key} / keys {sorted(cleaned_payload.keys())}: {exc}")
                logger.warning("DB update fallback failed for %s: %s", table, errors[-1])
    raise DatabaseOperationError(
        f"Failed to update {table}. Attempts: {' | '.join(errors)}"
    )


def _log_import_audit(
    *,
    action: str,
    message: str,
    import_job_id: str | None = None,
    staged_profile_id: str | None = None,
    input_name: str | None = None,
    status: str = "info",
    source_name: str | None = None,
    details: dict[str, Any] | None = None,
) -> None:
    payloads = [
        {
            "action": action,
            "message": message,
            "status": status,
            "source_name": source_name,
            "import_job_id": import_job_id,
            "staged_profile_id": staged_profile_id,
            "input_name": input_name,
            "details": details or {},
            "created_at": _now_iso(),
        },
        {
            "event_type": action,
            "log_message": message,
            "level": status,
            "source_name": source_name,
            "import_job_id": import_job_id,
            "staged_profile_id": staged_profile_id,
            "input_name": input_name,
            "metadata": details or {},
            "created_at": _now_iso(),
        },
        {
            "action": action,
            "notes": message,
            "status": status,
            "import_job_id": import_job_id,
            "staged_profile_id": staged_profile_id,
            "payload": details or {},
            "source_name": source_name,
            "input_name": input_name,
        },
    ]
    try:
        _insert_row_with_fallback("import_audit_logs", payloads)
    except Exception as exc:  # pragma: no cover
        logger.warning("Audit log insert failed for action %s: %s", action, exc)


def _extract_names_from_job(job_row: dict[str, Any]) -> list[str]:
    names = _string_list(_first_present(job_row, ["names", "input_names", "requested_names"]))
    if names:
        return names
    payload = _maybe_json_dict(job_row.get("payload"))
    for key in ("names", "input_names", "requested_names"):
        names = _string_list(payload.get(key))
        if names:
            return names
    return []


def _extract_processed_names_from_job(job_row: dict[str, Any]) -> list[str]:
    processed = _string_list(_first_present(job_row, ["processed_names", "completed_names"]))
    if processed:
        return processed
    payload = _maybe_json_dict(job_row.get("payload"))
    for key in ("processed_names", "completed_names"):
        processed = _string_list(payload.get(key))
        if processed:
            return processed
    return []


def _build_import_job_update_payloads(
    job_row: dict[str, Any],
    processed_names: list[str],
    *,
    status: str,
) -> list[dict[str, Any]]:
    total_names = len(_extract_names_from_job(job_row))
    payload = _maybe_json_dict(job_row.get("payload"))
    payload.update(
        {
            "processed_names": processed_names,
            "names": payload.get("names") or _extract_names_from_job(job_row),
        }
    )
    return [
        {
            "processed_names": processed_names,
            "processed_count": len(processed_names),
            "status": status,
            "total_names": job_row.get("total_names", total_names),
        },
        {
            "completed_names": processed_names,
            "processed_count": len(processed_names),
            "status": status,
            "total_names": job_row.get("total_names", total_names),
        },
        {
            "payload": payload,
            "status": status,
            "processed_count": len(processed_names),
            "total_names": job_row.get("total_names", total_names),
        },
    ]


def _fact_property_name(row: dict[str, Any]) -> str | None:
    return _first_present(row, ["property_name", "claim_type", "property", "field_name", "fact_type"])


def _fact_value(row: dict[str, Any]) -> str | None:
    value = _first_present(
        row,
        ["value", "claim_value", "value_text", "field_value", "fact_value", "normalized_value"],
    )
    if value is None:
        return None
    if isinstance(value, (dict, list)):
        return json.dumps(value, sort_keys=True)
    return str(value)


def _fact_source(row: dict[str, Any]) -> str | None:
    return _first_present(row, ["source_name", "source", "provider_name"])


def _detect_conflicts_from_fact_rows(fact_rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    grouped: dict[str, list[dict[str, Any]]] = {}
    for row in fact_rows:
        property_name = _fact_property_name(row)
        value = _fact_value(row)
        if not property_name or value is None:
            continue
        grouped.setdefault(property_name, []).append(row)

    conflicts: list[dict[str, Any]] = []
    for property_name, rows in grouped.items():
        if property_name not in CONFLICT_PROPERTIES:
            continue
        normalized_values = {
            (_fact_value(row) or "").strip().lower(): _fact_value(row) for row in rows if _fact_value(row)
        }
        if len(normalized_values) <= 1:
            continue
        conflicts.append(
            {
                "property": property_name,
                "values": list(normalized_values.values()),
                "sources": _dedupe_strings(_fact_source(row) for row in rows),
                "rows": len(rows),
            }
        )
    return conflicts


def _summary_source_entry(profile: dict[str, Any]) -> dict[str, Any]:
    return {
        "source": profile.get("source"),
        "external_id": profile.get("external_id"),
        "name": profile.get("name"),
        "match_score": profile.get("match_score"),
        "source_url": profile.get("source_url"),
    }


def _build_fact_entries_from_profile(profile: dict[str, Any]) -> list[dict[str, Any]]:
    source_name = str(profile.get("source") or "unknown")
    source_url = str(profile.get("source_url") or "")
    external_id = str(profile.get("external_id") or "")
    confidence = round(float(profile.get("match_score") or 0) / 100.0, 3)
    fact_entries: list[dict[str, Any]] = []

    def add_fact(property_name: str, value: Any) -> None:
        if value is None:
            return
        if isinstance(value, list):
            for item in value:
                add_fact(property_name, item)
            return
        text = str(value).strip()
        if not text:
            return
        fact_entries.append(
            {
                "property_name": property_name,
                "value": text,
                "source_name": source_name,
                "source_url": source_url,
                "external_id": external_id,
                "confidence": confidence,
                "status": "needs_review",
            }
        )

    add_fact("birth_date", profile.get("birth_date"))
    add_fact("death_date", profile.get("death_date"))
    add_fact("country_of_citizenship", profile.get("countries") or profile.get("country"))
    add_fact("occupation", profile.get("roles"))
    add_fact("instrument", profile.get("instruments"))
    add_fact("notable_work", profile.get("notable_works"))
    add_fact("official_website", profile.get("official_website"))
    add_fact("alias", profile.get("aliases"))
    source_identifier_property = "wikidata_qid" if source_name == "wikidata" else "musicbrainz_artist_id"
    add_fact(source_identifier_property, profile.get("external_id"))
    for key, value in (profile.get("external_identifiers") or {}).items():
        add_fact(key, value)

    deduped: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str]] = set()
    for entry in fact_entries:
        unique_key = (
            entry["property_name"],
            entry["value"].strip().lower(),
            entry["source_name"],
        )
        if unique_key not in seen:
            seen.add(unique_key)
            deduped.append(entry)
    return deduped


def _insert_staged_profile(
    *,
    input_name: str,
    import_job_id: str | None,
    status: str,
    confidence: float,
    selected_sources: list[dict[str, Any]],
    warnings: list[str],
    profile_summary: dict[str, Any],
) -> dict[str, Any]:
    notes = "; ".join(warnings) if warnings else None
    payload_json = {
        "selected_sources": selected_sources,
        "warnings": warnings,
        "profile_summary": profile_summary,
    }
    payloads = [
        {
            "input_name": input_name,
            "full_name": profile_summary.get("name") or input_name,
            "display_name": profile_summary.get("name") or input_name,
            "birth_date": profile_summary.get("birth_date"),
            "death_date": profile_summary.get("death_date"),
            "nationality": profile_summary.get("country"),
            "primary_role": profile_summary.get("primary_role"),
            "status": status,
            "confidence": confidence,
            "import_job_id": import_job_id,
            "review_notes": notes,
        },
        {
            "input_name": input_name,
            "proposed_name": profile_summary.get("name") or input_name,
            "birth_date": profile_summary.get("birth_date"),
            "death_date": profile_summary.get("death_date"),
            "status": status,
            "confidence": confidence,
            "import_job_id": import_job_id,
            "notes": notes,
        },
        {
            "input_name": input_name,
            "status": status,
            "confidence": confidence,
            "import_job_id": import_job_id,
            "payload": payload_json,
        },
    ]
    return _insert_row_with_fallback("staged_musician_profiles", payloads)


def _insert_staged_fact(staged_profile_id: str, fact: dict[str, Any]) -> dict[str, Any]:
    payloads = [
        {
            "staged_profile_id": staged_profile_id,
            "property_name": fact["property_name"],
            "value": fact["value"],
            "source_name": fact["source_name"],
            "source_url": fact["source_url"],
            "external_id": fact.get("external_id"),
            "confidence": fact.get("confidence"),
            "status": fact.get("status", "needs_review"),
        },
        {
            "staged_profile_id": staged_profile_id,
            "claim_type": fact["property_name"],
            "claim_value": fact["value"],
            "source_name": fact["source_name"],
            "source_url": fact["source_url"],
            "external_id": fact.get("external_id"),
            "confidence": fact.get("confidence"),
            "status": fact.get("status", "needs_review"),
        },
        {
            "profile_id": staged_profile_id,
            "field_name": fact["property_name"],
            "field_value": fact["value"],
            "source_name": fact["source_name"],
            "source_url": fact["source_url"],
            "external_id": fact.get("external_id"),
            "status": fact.get("status", "needs_review"),
        },
    ]
    return _insert_row_with_fallback("staged_fact_claims", payloads)


def _fetch_import_job(import_job_id: str) -> dict[str, Any]:
    return _single_row_by_candidate_keys("musician_import_jobs", import_job_id, ["id", "job_id"])


def _fetch_profiles_for_candidates(input_name: str, candidates: list[dict[str, Any]]) -> list[dict[str, Any]]:
    profiles: list[dict[str, Any]] = []
    for candidate in candidates:
        source = candidate.get("source")
        external_id = candidate.get("external_id")
        if not source or not external_id:
            continue
        if source == "wikidata":
            profile_data = fetch_wikidata_profile_data(str(external_id))
        elif source == "musicbrainz":
            profile_data = fetch_musicbrainz_artist_profile(str(external_id))
        else:
            continue
        profile = dict(profile_data.get("profile") or {})
        profile["match_score"] = candidate.get("match_score") or score_identity_match(input_name, profile)
        profiles.append(profile)
    return profiles


def _is_high_confidence_selection(candidates: list[dict[str, Any]]) -> bool:
    if not candidates:
        return False
    top_score = float(candidates[0].get("match_score") or 0)
    second_score = float(candidates[1].get("match_score") or 0) if len(candidates) > 1 else 0.0
    if top_score < HIGH_CONFIDENCE_MATCH_SCORE:
        return False
    return len(candidates) == 1 or (top_score - second_score) >= MIN_SCORE_GAP


def _choose_supporting_candidate(primary: dict[str, Any], candidates: list[dict[str, Any]]) -> dict[str, Any] | None:
    primary_source = primary.get("source")
    primary_name = normalize_name(str(primary.get("name") or ""))
    primary_birth = str(primary.get("birth_date") or "")
    for candidate in candidates:
        if candidate.get("source") == primary_source:
            continue
        score = float(candidate.get("match_score") or 0)
        if score < SECONDARY_SUPPORT_MATCH_SCORE:
            continue
        same_name = normalize_name(str(candidate.get("name") or "")) == primary_name
        same_birth = primary_birth and str(candidate.get("birth_date") or "") == primary_birth
        if same_name or same_birth:
            return candidate
    return None


def _build_profile_summary(profiles: list[dict[str, Any]], input_name: str) -> dict[str, Any]:
    if not profiles:
        return {"name": input_name}
    primary = sorted(profiles, key=lambda item: float(item.get("match_score") or 0), reverse=True)[0]
    roles = primary.get("roles") or []
    countries = primary.get("countries") or []
    return {
        "name": primary.get("name") or input_name,
        "birth_date": primary.get("birth_date"),
        "death_date": primary.get("death_date"),
        "country": primary.get("country") or (countries[0] if countries else None),
        "primary_role": roles[0] if roles else None,
    }


def health_check_query() -> dict[str, Any]:
    try:
        client = get_supabase_client()
        response = client.table("musicians").select("id").limit(1).execute()
        rows = _rows_from_response(response)
        return {
            "ok": True,
            "message": "Connected to Supabase successfully.",
            "sample_rows_returned": len(rows),
        }
    except Exception as exc:  # pragma: no cover
        logger.exception("Supabase health check failed")
        return {"ok": False, "message": f"Supabase health check failed: {exc}"}


def search_musicians_query(query: str, limit: int = 10) -> list[dict[str, Any]]:
    client = get_supabase_client()
    cleaned_query = _normalize_search_query(query)
    normalized_limit = _normalize_limit(limit, default=10, maximum=100)
    pattern = f"%{cleaned_query}%"
    or_filter = ",".join(
        [
            f"full_name.ilike.{pattern}",
            f"display_name.ilike.{pattern}",
            f"sort_name.ilike.{pattern}",
            f"nationality.ilike.{pattern}",
            f"primary_role.ilike.{pattern}",
        ]
    )
    try:
        response = (
            client.table("musicians")
            .select(
                "id, full_name, display_name, nationality, primary_role, birth_date, death_date, confidence, is_verified"
            )
            .or_(or_filter)
            .limit(normalized_limit)
            .execute()
        )
        return _rows_from_response(response)
    except Exception as exc:  # pragma: no cover
        logger.exception("search_musicians query failed")
        raise DatabaseOperationError(f"Failed to search musicians: {exc}") from exc


def get_musician_profile_query(musician_id: str) -> dict[str, Any]:
    if not musician_id.strip():
        raise ValueError("musician_id must not be empty")
    client = get_supabase_client()
    try:
        profile_response = client.table("musicians").select("*").eq("id", musician_id).limit(1).execute()
        profile_rows = _rows_from_response(profile_response)
        if not profile_rows:
            raise DatabaseOperationError(f"No musician found for id: {musician_id}")
        fact_claims_response = client.table("fact_claims").select("*").eq("musician_id", musician_id).execute()
        external_ids_response = (
            client.table("external_identifiers").select("*").eq("musician_id", musician_id).execute()
        )
        return {
            "profile": profile_rows[0],
            "fact_claims": _rows_from_response(fact_claims_response),
            "external_identifiers": _rows_from_response(external_ids_response),
        }
    except DatabaseOperationError:
        raise
    except Exception as exc:  # pragma: no cover
        logger.exception("get_musician_profile query failed")
        raise DatabaseOperationError(f"Failed to fetch musician profile for {musician_id}: {exc}") from exc


def create_import_job_query(names: list[str], job_name: str | None = None) -> dict[str, Any]:
    clean_names = [name.strip() for name in names if name and name.strip()]
    if not clean_names:
        raise ValueError("names must contain at least one non-empty value")
    effective_job_name = job_name or f"Import job {_now_iso()}"
    base_payload = {
        "job_name": effective_job_name,
        "total_names": len(clean_names),
        "status": "pending",
        "processed_count": 0,
    }
    payloads = [
        {**base_payload, "names": clean_names, "processed_names": []},
        {**base_payload, "input_names": clean_names, "processed_names": []},
        {**base_payload, "requested_names": clean_names, "completed_names": []},
        {**base_payload, "payload": {"names": clean_names, "processed_names": []}},
    ]
    row = _insert_row_with_fallback("musician_import_jobs", payloads)
    job_id = _row_identifier(row)
    _log_import_audit(
        action="create_import_job",
        message=f"Created import job for {len(clean_names)} names.",
        import_job_id=str(job_id) if job_id else None,
        details={"job_name": effective_job_name, "total_names": len(clean_names)},
        status="info",
    )
    return {
        "job_id": job_id,
        "total_names": row.get("total_names", len(clean_names)),
        "status": row.get("status", "pending"),
    }


def get_review_queue_query(limit: int = 20) -> list[dict[str, Any]]:
    client = get_supabase_client()
    normalized_limit = _normalize_limit(limit, default=20, maximum=100)
    try:
        response = client.table("staged_musician_review_queue").select("*").limit(normalized_limit).execute()
        return _rows_from_response(response)
    except Exception as exc:  # pragma: no cover
        logger.exception("get_review_queue query failed")
        raise DatabaseOperationError(f"Failed to fetch review queue: {exc}") from exc


def approve_staged_musician_query(staged_profile_id: str) -> dict[str, Any]:
    if not staged_profile_id.strip():
        raise ValueError("staged_profile_id must not be empty")
    client = get_supabase_client()
    try:
        response = client.rpc("approve_staged_musician", {"p_staged_profile_id": staged_profile_id}).execute()
        data = getattr(response, "data", None)
        musician_id: Any = None
        if isinstance(data, dict):
            musician_id = data.get("musician_id") or data.get("id") or data
        elif isinstance(data, list):
            first_item = data[0] if data else None
            if isinstance(first_item, dict):
                musician_id = first_item.get("musician_id") or first_item.get("id")
            else:
                musician_id = first_item
        else:
            musician_id = data
        return {"musician_id": musician_id, "raw": data}
    except Exception as exc:  # pragma: no cover
        logger.exception("approve_staged_musician RPC failed")
        raise DatabaseOperationError(f"Failed to approve staged musician {staged_profile_id}: {exc}") from exc


def resolve_musician_identity_query(name: str, limit: int = 5) -> dict[str, Any]:
    cleaned_name = _normalize_search_query(name)
    normalized_limit = _normalize_limit(limit, default=5, maximum=10)
    logger.info("Resolving musician identity for %r", cleaned_name)
    return resolve_musician_identity(cleaned_name, normalized_limit)


def fetch_wikidata_profile_query(qid: str) -> dict[str, Any]:
    if not qid.strip():
        raise ValueError("qid must not be empty")
    logger.info("Fetching Wikidata profile for %s", qid)
    return fetch_wikidata_profile_data(qid)


def fetch_musicbrainz_artist_query(mbid: str) -> dict[str, Any]:
    if not mbid.strip():
        raise ValueError("mbid must not be empty")
    logger.info("Fetching MusicBrainz artist for %s", mbid)
    return fetch_musicbrainz_artist_profile(mbid)


def stage_musician_from_sources_query(
    input_name: str,
    import_job_id: str | None = None,
    wikidata_qid: str | None = None,
    musicbrainz_artist_id: str | None = None,
) -> dict[str, Any]:
    cleaned_name = _normalize_search_query(input_name)
    logger.info(
        "Staging musician from sources input_name=%r import_job_id=%r wikidata_qid=%r musicbrainz_artist_id=%r",
        cleaned_name,
        import_job_id,
        wikidata_qid,
        musicbrainz_artist_id,
    )

    warnings: list[str] = []
    selected_candidates: list[dict[str, Any]] = []
    resolution_result: dict[str, Any] | None = None

    if wikidata_qid:
        selected_candidates.append(
            {"source": "wikidata", "external_id": wikidata_qid, "name": cleaned_name, "match_score": 100.0}
        )
    if musicbrainz_artist_id:
        selected_candidates.append(
            {
                "source": "musicbrainz",
                "external_id": musicbrainz_artist_id,
                "name": cleaned_name,
                "match_score": 100.0,
            }
        )

    if not selected_candidates:
        resolution_result = resolve_musician_identity(cleaned_name, limit=5)
        candidates = list(resolution_result.get("candidates") or [])
        if not candidates:
            warnings.append("No external candidates found.")
        elif _is_high_confidence_selection(candidates):
            primary = candidates[0]
            selected_candidates.append(primary)
            supporting = _choose_supporting_candidate(primary, candidates[1:])
            if supporting:
                selected_candidates.append(supporting)
        else:
            warnings.append("Identity resolution was ambiguous; no source was auto-selected.")

    selected_profiles = _fetch_profiles_for_candidates(cleaned_name, selected_candidates)
    if selected_profiles:
        for profile in selected_profiles:
            if not profile.get("match_score"):
                profile["match_score"] = score_identity_match(cleaned_name, profile)

    if selected_profiles:
        confidence = round(
            sum(float(profile.get("match_score") or 0) for profile in selected_profiles) / len(selected_profiles) / 100.0,
            3,
        )
    elif resolution_result and resolution_result.get("candidates"):
        confidence = round(float(resolution_result["candidates"][0].get("match_score") or 0) / 100.0, 3)
    else:
        confidence = 0.0

    fact_entries: list[dict[str, Any]] = []
    for profile in selected_profiles:
        fact_entries.extend(_build_fact_entries_from_profile(profile))

    preinsert_conflicts = _detect_conflicts_from_fact_rows(fact_entries)
    conflicting_properties = {conflict["property"] for conflict in preinsert_conflicts}
    if conflicting_properties:
        warnings.append("Source conflicts detected for: " + ", ".join(sorted(conflicting_properties)))
        for fact_entry in fact_entries:
            if fact_entry["property_name"] in conflicting_properties:
                fact_entry["status"] = "conflicting"

    if not selected_profiles:
        status = "needs_review"
    elif conflicting_properties:
        status = "conflicting"
    else:
        status = "needs_review"

    profile_summary = _build_profile_summary(selected_profiles, cleaned_name)
    staged_profile_row = _insert_staged_profile(
        input_name=cleaned_name,
        import_job_id=import_job_id,
        status=status,
        confidence=confidence,
        selected_sources=[_summary_source_entry(profile) for profile in selected_profiles],
        warnings=warnings,
        profile_summary=profile_summary,
    )
    staged_profile_id = _row_identifier(staged_profile_row)
    for fact_entry in fact_entries:
        _insert_staged_fact(str(staged_profile_id), fact_entry)

    candidate_summaries = []
    if resolution_result:
        candidate_summaries = [
            {
                "source": candidate.get("source"),
                "external_id": candidate.get("external_id"),
                "name": candidate.get("name"),
                "match_score": candidate.get("match_score"),
            }
            for candidate in list(resolution_result.get("candidates") or [])[:5]
        ]

    _log_import_audit(
        action="stage_musician_from_sources",
        message=f"Staged profile for {cleaned_name} with status {status}.",
        import_job_id=import_job_id,
        staged_profile_id=str(staged_profile_id) if staged_profile_id else None,
        input_name=cleaned_name,
        status="warning" if warnings else "info",
        details={
            "confidence": confidence,
            "selected_sources": [_summary_source_entry(profile) for profile in selected_profiles],
            "candidate_summaries": candidate_summaries,
            "warnings": warnings,
            "fact_count": len(fact_entries),
        },
    )

    return {
        "staged_profile_id": staged_profile_id,
        "status": status,
        "confidence": confidence,
        "selected_sources": [_summary_source_entry(profile) for profile in selected_profiles],
        "warnings": warnings,
    }


def detect_staged_profile_conflicts_query(staged_profile_id: str) -> dict[str, Any]:
    if not staged_profile_id.strip():
        raise ValueError("staged_profile_id must not be empty")
    client = get_supabase_client()
    errors: list[str] = []
    fact_rows: list[dict[str, Any]] = []
    for key in ("staged_profile_id", "profile_id"):
        try:
            logger.info("Checking staged fact conflicts for %s using key %s", staged_profile_id, key)
            response = client.table("staged_fact_claims").select("*").eq(key, staged_profile_id).execute()
            fact_rows = _rows_from_response(response)
            if fact_rows:
                break
        except Exception as exc:
            errors.append(f"{key}: {exc}")
    if not fact_rows and errors:
        logger.warning("Conflict detection fallback messages: %s", " | ".join(errors))
    conflicts = _detect_conflicts_from_fact_rows(fact_rows)
    return {
        "staged_profile_id": staged_profile_id,
        "conflict_count": len(conflicts),
        "conflicts": conflicts,
    }


def process_import_job_next_query(import_job_id: str) -> dict[str, Any]:
    if not import_job_id.strip():
        raise ValueError("import_job_id must not be empty")
    job_row = _fetch_import_job(import_job_id)
    names = _extract_names_from_job(job_row)
    processed_names = _extract_processed_names_from_job(job_row)
    pending_names = [name for name in names if name not in processed_names]
    if not pending_names:
        return {
            "import_job_id": import_job_id,
            "status": "completed",
            "message": "No unprocessed names remain in this import job.",
        }

    next_name = pending_names[0]
    _log_import_audit(
        action="process_import_job_next",
        message=f"Processing next import job name: {next_name}",
        import_job_id=import_job_id,
        input_name=next_name,
        status="info",
    )
    result = stage_musician_from_sources_query(next_name, import_job_id=import_job_id)
    updated_processed_names = processed_names + [next_name]
    updated_status = "completed" if len(updated_processed_names) >= len(names) else "in_progress"
    _update_row_with_fallback(
        "musician_import_jobs",
        import_job_id,
        ["id", "job_id"],
        _build_import_job_update_payloads(job_row, updated_processed_names, status=updated_status),
    )
    _log_import_audit(
        action="process_import_job_next",
        message=f"Processed import job name successfully: {next_name}",
        import_job_id=import_job_id,
        staged_profile_id=str(result.get("staged_profile_id") or "") or None,
        input_name=next_name,
        status="info",
        details={"result": result, "updated_status": updated_status},
    )
    return {
        "import_job_id": import_job_id,
        "processed_name": next_name,
        "job_status": updated_status,
        "result": result,
    }


def process_import_job_batch_query(import_job_id: str, max_names: int = 5) -> dict[str, Any]:
    if not import_job_id.strip():
        raise ValueError("import_job_id must not be empty")
    normalized_max = _normalize_limit(max_names, default=5, maximum=20)
    job_row = _fetch_import_job(import_job_id)
    names = _extract_names_from_job(job_row)
    processed_names = _extract_processed_names_from_job(job_row)
    pending_names = [name for name in names if name not in processed_names][:normalized_max]

    results: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    current_processed = list(processed_names)
    for name in pending_names:
        try:
            result = stage_musician_from_sources_query(name, import_job_id=import_job_id)
            current_processed.append(name)
            job_status = "completed" if len(current_processed) >= len(names) else "in_progress"
            _update_row_with_fallback(
                "musician_import_jobs",
                import_job_id,
                ["id", "job_id"],
                _build_import_job_update_payloads(job_row, current_processed, status=job_status),
            )
            results.append({"input_name": name, "result": result, "job_status": job_status})
        except Exception as exc:  # pragma: no cover
            logger.exception("Batch processing failed for %s", name)
            errors.append({"input_name": name, "error": str(exc)})
            _log_import_audit(
                action="process_import_job_batch_error",
                message=f"Failed to process import job name: {name}",
                import_job_id=import_job_id,
                input_name=name,
                status="error",
                details={"error": str(exc)},
            )

    final_status = "completed" if len(current_processed) >= len(names) else "in_progress"
    return {
        "import_job_id": import_job_id,
        "job_status": final_status,
        "processed_count": len(results),
        "results": results,
        "errors": errors,
    }
