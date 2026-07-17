from __future__ import annotations

import logging
import os
import re
import time
import unicodedata
from functools import lru_cache
from typing import Any, Iterable

import httpx
from dotenv import load_dotenv
from rapidfuzz import fuzz
from tenacity import retry, retry_if_exception_type, stop_after_attempt, wait_exponential

load_dotenv()

logger = logging.getLogger(__name__)

MUSICBRAINZ_BASE_URL = "https://musicbrainz.org/ws/2"
WIKIDATA_API_URL = "https://www.wikidata.org/w/api.php"


class ExternalSourceError(RuntimeError):
    """Raised when an external source request or normalization fails."""


def normalize_name(value: str) -> str:
    text = unicodedata.normalize("NFKD", value or "")
    text = "".join(char for char in text if not unicodedata.combining(char))
    text = text.lower()
    text = re.sub(r"[^a-z0-9]+", " ", text)
    return " ".join(text.split())


def parse_wikidata_time(value: str | None) -> str | None:
    if not value:
        return None
    cleaned = value.lstrip("+")
    date_part = cleaned.split("T", 1)[0]
    if date_part.startswith("-"):
        return cleaned
    parts = date_part.split("-")
    year = parts[0]
    month = parts[1] if len(parts) > 1 else None
    day = parts[2] if len(parts) > 2 else None
    if not month or month == "00":
        return year
    if not day or day == "00":
        return f"{year}-{month}"
    return f"{year}-{month}-{day}"


def _dedupe_list(values: Iterable[Any]) -> list[str]:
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


def score_identity_match(input_name: str, candidate: dict[str, Any]) -> float:
    normalized_input = normalize_name(input_name)
    candidate_name = normalize_name(str(candidate.get("name") or ""))
    aliases = [normalize_name(alias) for alias in candidate.get("aliases") or []]

    scores = [
        fuzz.ratio(normalized_input, candidate_name),
        fuzz.token_sort_ratio(normalized_input, candidate_name),
        fuzz.token_set_ratio(normalized_input, candidate_name),
    ]
    for alias in aliases:
        scores.extend(
            [
                fuzz.ratio(normalized_input, alias),
                fuzz.token_sort_ratio(normalized_input, alias),
                fuzz.token_set_ratio(normalized_input, alias),
            ]
        )

    score = max(scores) if scores else 0.0
    if candidate_name == normalized_input:
        score += 4.0
    if aliases and normalized_input in aliases:
        score += 3.0
    if candidate.get("birth_date"):
        score += 1.0
    if candidate.get("description") or candidate.get("disambiguation"):
        score += 1.0
    return round(min(score, 100.0), 2)


def _musicbrainz_source_url(mbid: str) -> str:
    return f"https://musicbrainz.org/artist/{mbid}"


def _wikidata_source_url(qid: str) -> str:
    return f"https://www.wikidata.org/wiki/{qid}"


def _extract_identifier_from_resource(resource: str, pattern: str) -> str | None:
    match = re.search(pattern, resource)
    return match.group(1) if match else None


class _BaseHttpClient:
    def __init__(self, user_agent_env_var: str, source_name: str) -> None:
        user_agent = os.getenv(user_agent_env_var)
        if not user_agent:
            raise ExternalSourceError(
                f"Missing required environment variable for {source_name}: {user_agent_env_var}"
            )
        self.source_name = source_name
        self._last_request_ts = 0.0
        self.client = httpx.Client(
            timeout=20.0,
            headers={
                "User-Agent": user_agent,
                "Accept": "application/json",
            },
        )

    def _pace_request(self) -> None:
        elapsed = time.monotonic() - self._last_request_ts
        minimum_gap_seconds = 1.0
        if elapsed < minimum_gap_seconds:
            time.sleep(minimum_gap_seconds - elapsed)
        self._last_request_ts = time.monotonic()

    @retry(
        retry=retry_if_exception_type((httpx.HTTPError, ExternalSourceError)),
        wait=wait_exponential(multiplier=1, min=1, max=8),
        stop=stop_after_attempt(3),
        reraise=True,
    )
    def _get_json(self, url: str, params: dict[str, Any]) -> dict[str, Any]:
        self._pace_request()
        logger.info(
            "External API request [%s] GET %s params=%s",
            self.source_name,
            url,
            params,
        )
        response = self.client.get(url, params=params)
        response.raise_for_status()
        payload = response.json()
        if not isinstance(payload, dict):
            raise ExternalSourceError(
                f"Unexpected non-object JSON payload from {self.source_name}"
            )
        return payload


class MusicBrainzClient(_BaseHttpClient):
    def __init__(self) -> None:
        super().__init__("MUSICBRAINZ_USER_AGENT", "musicbrainz")

    def search_artists(self, name: str, limit: int = 5) -> list[dict[str, Any]]:
        payload = self._get_json(
            f"{MUSICBRAINZ_BASE_URL}/artist",
            {"query": name, "fmt": "json", "limit": limit},
        )
        artists = payload.get("artists") or []
        return [normalize_external_candidate("musicbrainz", artist) for artist in artists]

    def fetch_artist(self, mbid: str) -> dict[str, Any]:
        payload = self._get_json(
            f"{MUSICBRAINZ_BASE_URL}/artist/{mbid}",
            {"fmt": "json", "inc": "aliases+url-rels"},
        )
        profile = normalize_external_candidate("musicbrainz", payload)
        raw_key_fields = {
            "aliases": payload.get("aliases") or [],
            "life-span": payload.get("life-span") or {},
            "relations": payload.get("relations") or [],
            "country": payload.get("country"),
            "area": payload.get("area") or {},
            "type": payload.get("type"),
            "disambiguation": payload.get("disambiguation"),
            "sort-name": payload.get("sort-name"),
        }
        return {"profile": profile, "raw_key_fields": raw_key_fields}


class WikidataClient(_BaseHttpClient):
    def __init__(self) -> None:
        super().__init__("WIKIMEDIA_USER_AGENT", "wikidata")

    def search_entities(self, name: str, limit: int = 5) -> list[dict[str, Any]]:
        payload = self._get_json(
            WIKIDATA_API_URL,
            {
                "action": "wbsearchentities",
                "search": name,
                "language": "en",
                "format": "json",
                "type": "item",
                "limit": limit,
            },
        )
        search_results = payload.get("search") or []
        return [normalize_external_candidate("wikidata", item) for item in search_results]

    def _fetch_entity_labels(self, entity_ids: list[str]) -> dict[str, str]:
        if not entity_ids:
            return {}
        payload = self._get_json(
            WIKIDATA_API_URL,
            {
                "action": "wbgetentities",
                "ids": "|".join(entity_ids),
                "languages": "en",
                "format": "json",
                "props": "labels",
            },
        )
        entities = payload.get("entities") or {}
        labels: dict[str, str] = {}
        for entity_id, entity in entities.items():
            label = (((entity or {}).get("labels") or {}).get("en") or {}).get("value")
            if label:
                labels[entity_id] = label
        return labels

    def fetch_entity(self, qid: str) -> dict[str, Any]:
        payload = self._get_json(
            WIKIDATA_API_URL,
            {
                "action": "wbgetentities",
                "ids": qid,
                "languages": "en",
                "format": "json",
                "props": "labels|descriptions|aliases|claims|sitelinks",
            },
        )
        entity = (payload.get("entities") or {}).get(qid)
        if not isinstance(entity, dict):
            raise ExternalSourceError(f"Wikidata item not found: {qid}")

        related_entity_ids = _collect_wikidata_related_entity_ids(entity)
        related_labels = self._fetch_entity_labels(related_entity_ids)
        profile = normalize_external_candidate(
            "wikidata",
            {"entity": entity, "related_labels": related_labels},
        )
        raw_key_fields = {
            "claims": entity.get("claims") or {},
            "aliases": entity.get("aliases") or {},
            "labels": entity.get("labels") or {},
            "descriptions": entity.get("descriptions") or {},
        }
        return {"profile": profile, "raw_key_fields": raw_key_fields}


def _first_datavalue(claims: list[dict[str, Any]]) -> Any:
    for claim in claims:
        mainsnak = claim.get("mainsnak") or {}
        datavalue = mainsnak.get("datavalue") or {}
        if datavalue:
            return datavalue.get("value")
    return None


def _all_datavalues(claims: list[dict[str, Any]]) -> list[Any]:
    values: list[Any] = []
    for claim in claims:
        mainsnak = claim.get("mainsnak") or {}
        datavalue = mainsnak.get("datavalue") or {}
        if datavalue:
            values.append(datavalue.get("value"))
    return values


def _extract_entity_ids_from_values(values: list[Any]) -> list[str]:
    entity_ids: list[str] = []
    for value in values:
        if isinstance(value, dict):
            entity_id = value.get("id")
            if entity_id:
                entity_ids.append(str(entity_id))
    return _dedupe_list(entity_ids)


def _collect_wikidata_related_entity_ids(entity: dict[str, Any]) -> list[str]:
    claims = entity.get("claims") or {}
    property_ids = ["P19", "P20", "P27", "P106", "P1303", "P800"]
    related_ids: list[str] = []
    for property_id in property_ids:
        related_ids.extend(
            _extract_entity_ids_from_values(_all_datavalues(claims.get(property_id) or []))
        )
    return _dedupe_list(related_ids)


def _normalize_musicbrainz_candidate(payload: dict[str, Any]) -> dict[str, Any]:
    artist_id = str(payload.get("id") or "")
    aliases = _dedupe_list(alias.get("name") for alias in payload.get("aliases") or [])
    relations = payload.get("relations") or []
    official_website = None
    external_identifiers: dict[str, str] = {}

    for relation in relations:
        relation_type = str(relation.get("type") or "").lower()
        resource = str((relation.get("url") or {}).get("resource") or "")
        if relation_type in {"official homepage", "official site", "homepage"} and resource:
            official_website = resource
        if resource:
            wikidata_qid = _extract_identifier_from_resource(resource, r"/wiki/(Q\d+)")
            viaf_id = _extract_identifier_from_resource(resource, r"viaf\.org/viaf/(\d+)")
            isni = _extract_identifier_from_resource(resource, r"isni\.org/isni/([0-9Xx ]+)")
            if wikidata_qid:
                external_identifiers["wikidata_qid"] = wikidata_qid
            if viaf_id:
                external_identifiers["viaf_id"] = viaf_id
            if isni:
                external_identifiers["isni"] = isni.replace(" ", "")

    roles = _dedupe_list([payload.get("type")])
    country = payload.get("country") or ((payload.get("area") or {}).get("name"))
    life_span = payload.get("life-span") or {}
    return {
        "source": "musicbrainz",
        "external_id": artist_id,
        "name": payload.get("name"),
        "display_name": payload.get("name"),
        "sort_name": payload.get("sort-name") or payload.get("name"),
        "description": payload.get("disambiguation"),
        "disambiguation": payload.get("disambiguation"),
        "short_bio": payload.get("disambiguation"),
        "aliases": aliases,
        "type": payload.get("type"),
        "country": country,
        "countries": _dedupe_list([country]),
        "birth_date": life_span.get("begin"),
        "death_date": life_span.get("end"),
        "birth_place": None,
        "death_place": None,
        "roles": roles,
        "instruments": [],
        "notable_works": [],
        "official_website": official_website,
        "external_identifiers": external_identifiers,
        "score": payload.get("score"),
        "source_url": _musicbrainz_source_url(artist_id) if artist_id else None,
    }


def _normalize_wikidata_candidate(payload: dict[str, Any]) -> dict[str, Any]:
    if "entity" not in payload:
        qid = str(payload.get("id") or payload.get("title") or "")
        label = payload.get("label")
        return {
            "source": "wikidata",
            "external_id": qid,
            "name": label,
            "display_name": label,
            "sort_name": label,
            "description": payload.get("description"),
            "disambiguation": payload.get("description"),
            "short_bio": payload.get("description"),
            "aliases": _dedupe_list(payload.get("aliases") or []),
            "country": None,
            "countries": [],
            "birth_date": None,
            "death_date": None,
            "birth_place": None,
            "death_place": None,
            "roles": [],
            "instruments": [],
            "notable_works": [],
            "official_website": None,
            "external_identifiers": {},
            "source_url": _wikidata_source_url(qid) if qid else payload.get("concepturi"),
        }

    entity = payload["entity"]
    related_labels = payload.get("related_labels") or {}
    claims = entity.get("claims") or {}
    qid = str(entity.get("id") or "")

    label = (((entity.get("labels") or {}).get("en") or {}).get("value"))
    description = (((entity.get("descriptions") or {}).get("en") or {}).get("value"))
    aliases = _dedupe_list(
        alias.get("value")
        for alias in ((entity.get("aliases") or {}).get("en") or [])
        if isinstance(alias, dict)
    )

    birth_value = _first_datavalue(claims.get("P569") or [])
    death_value = _first_datavalue(claims.get("P570") or [])
    birth_date = parse_wikidata_time(
        birth_value.get("time") if isinstance(birth_value, dict) else None
    )
    death_date = parse_wikidata_time(
        death_value.get("time") if isinstance(death_value, dict) else None
    )

    birth_places = _dedupe_list(
        related_labels.get(entity_id)
        for entity_id in _extract_entity_ids_from_values(_all_datavalues(claims.get("P19") or []))
    )
    death_places = _dedupe_list(
        related_labels.get(entity_id)
        for entity_id in _extract_entity_ids_from_values(_all_datavalues(claims.get("P20") or []))
    )
    countries = _dedupe_list(
        related_labels.get(entity_id)
        for entity_id in _extract_entity_ids_from_values(_all_datavalues(claims.get("P27") or []))
    )
    occupations = _dedupe_list(
        related_labels.get(entity_id)
        for entity_id in _extract_entity_ids_from_values(_all_datavalues(claims.get("P106") or []))
    )
    instruments = _dedupe_list(
        related_labels.get(entity_id)
        for entity_id in _extract_entity_ids_from_values(_all_datavalues(claims.get("P1303") or []))
    )
    notable_works = _dedupe_list(
        related_labels.get(entity_id)
        for entity_id in _extract_entity_ids_from_values(_all_datavalues(claims.get("P800") or []))
    )

    official_website_value = _first_datavalue(claims.get("P856") or [])
    official_website = official_website_value if isinstance(official_website_value, str) else None

    external_identifier_properties = {
        "P434": "musicbrainz_artist_id",
        "P214": "viaf_id",
        "P213": "isni",
        "P227": "gnd_id",
        "P244": "loc_id",
        "P268": "bnf_id",
        "P269": "idref_id",
    }
    external_identifiers: dict[str, str] = {}
    for property_id, property_name in external_identifier_properties.items():
        value = _first_datavalue(claims.get(property_id) or [])
        if isinstance(value, str) and value.strip():
            external_identifiers[property_name] = value.strip()

    return {
        "source": "wikidata",
        "external_id": qid,
        "name": label,
        "display_name": label,
        "sort_name": label,
        "description": description,
        "disambiguation": description,
        "short_bio": description,
        "aliases": aliases,
        "country": countries[0] if countries else None,
        "countries": countries,
        "birth_date": birth_date,
        "death_date": death_date,
        "birth_place": birth_places[0] if birth_places else None,
        "death_place": death_places[0] if death_places else None,
        "roles": occupations,
        "instruments": instruments,
        "notable_works": notable_works,
        "official_website": official_website,
        "external_identifiers": external_identifiers,
        "source_url": _wikidata_source_url(qid),
    }


def normalize_external_candidate(source: str, payload: dict[str, Any]) -> dict[str, Any]:
    if source == "musicbrainz":
        return _normalize_musicbrainz_candidate(payload)
    if source == "wikidata":
        return _normalize_wikidata_candidate(payload)
    raise ExternalSourceError(f"Unsupported external source: {source}")


@lru_cache(maxsize=1)
def get_musicbrainz_client() -> MusicBrainzClient:
    return MusicBrainzClient()


@lru_cache(maxsize=1)
def get_wikidata_client() -> WikidataClient:
    return WikidataClient()


def resolve_musician_identity(name: str, limit: int = 5) -> dict[str, Any]:
    normalized_limit = max(1, min(limit, 10))
    wikidata_candidates = get_wikidata_client().search_entities(name, normalized_limit)
    musicbrainz_candidates = get_musicbrainz_client().search_artists(name, normalized_limit)

    combined_candidates: list[dict[str, Any]] = []
    for candidate in wikidata_candidates + musicbrainz_candidates:
        scored_candidate = dict(candidate)
        scored_candidate["match_score"] = score_identity_match(name, scored_candidate)
        combined_candidates.append(scored_candidate)

    combined_candidates.sort(
        key=lambda item: (float(item.get("match_score") or 0), item.get("source") == "wikidata"),
        reverse=True,
    )
    return {
        "input_name": name,
        "candidates": combined_candidates[:normalized_limit],
    }


def fetch_wikidata_profile_data(qid: str) -> dict[str, Any]:
    return get_wikidata_client().fetch_entity(qid)


def fetch_musicbrainz_artist_profile(mbid: str) -> dict[str, Any]:
    return get_musicbrainz_client().fetch_artist(mbid)