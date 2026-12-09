import json
import logging
import math
import urllib.error
import urllib.request

from django.conf import settings

logger = logging.getLogger(__name__)


def is_semantic_search_enabled() -> bool:
    return bool(
        getattr(settings, "SEMANTIC_SEARCH_ENABLED", False)
        and str(getattr(settings, "EMBEDDING_API_URL", "") or "").strip()
    )


def build_meili_embedders_config() -> dict | None:
    if not is_semantic_search_enabled():
        return None
    dimensions = max(1, int(getattr(settings, "EMBEDDING_DIMENSIONS", 1024)))
    return {
        "default": {
            "source": "userProvided",
            "dimensions": dimensions,
        }
    }


def build_embedding_text_for_material(material, version=None) -> str:
    if material is None:
        return ""
    ver = version if version is not None else getattr(material, "current_version", None)
    parts: list[str] = []
    if getattr(material, "title", ""):
        parts.append(str(material.title).strip())
    if getattr(material, "tags", ""):
        parts.append(str(material.tags).strip())
    if getattr(material, "description", ""):
        parts.append(str(material.description).strip()[:1000])
    pub = getattr(material, "publication", None) if getattr(material, "record_type", "") == "publication" else None
    if pub is not None:
        if getattr(pub, "authors", ""):
            parts.append(str(pub.authors).strip()[:400])
        if getattr(pub, "displayed_journal", ""):
            parts.append(str(pub.displayed_journal).strip()[:200])
    if ver is not None and getattr(ver, "extracted_text", ""):
        parts.append(str(ver.extracted_text).strip()[:4000])
    return "\n".join(part for part in parts if part)[:6000]


def _extract_vector_from_response(payload) -> list[float] | None:
    candidate = None
    if isinstance(payload, dict):
        data = payload.get("data")
        if isinstance(data, list) and data and isinstance(data[0], dict):
            candidate = data[0].get("embedding")
        elif isinstance(payload.get("embedding"), list):
            candidate = payload.get("embedding")
        elif isinstance(payload.get("embeddings"), list) and payload["embeddings"]:
            first = payload["embeddings"][0]
            if isinstance(first, list):
                candidate = first
    elif isinstance(payload, list):
        if payload and isinstance(payload[0], list):
            candidate = payload[0]
        else:
            candidate = payload

    if not isinstance(candidate, list) or not candidate:
        return None
    vector: list[float] = []
    for item in candidate:
        if isinstance(item, bool) or not isinstance(item, (int, float)):
            return None
        val = float(item)
        if not math.isfinite(val):
            return None
        vector.append(val)
    return vector


def fetch_embedding(text: str, *, timeout: float | None = None) -> list[float] | None:
    if not is_semantic_search_enabled():
        return None
    cleaned = (text or "").strip()
    if not cleaned:
        return None
    url = str(getattr(settings, "EMBEDDING_API_URL", "") or "").strip()
    if not url.startswith(("http://", "https://")):
        return None

    model = str(getattr(settings, "EMBEDDING_MODEL", "") or "").strip()
    api_key = str(getattr(settings, "EMBEDDING_API_KEY", "") or "").strip()
    eff_timeout = float(timeout if timeout is not None else getattr(settings, "EMBEDDING_TIMEOUT_SECONDS", 10))
    eff_timeout = max(0.2, eff_timeout)

    lowered_path = url.split("?", 1)[0].rstrip("/").lower()
    if lowered_path.endswith("/api/embeddings"):
        body_dict: dict = {"prompt": cleaned}
    else:
        body_dict = {"input": cleaned}
    if model:
        body_dict["model"] = model

    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    req = urllib.request.Request(
        url,
        data=json.dumps(body_dict, ensure_ascii=False).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=eff_timeout) as resp:
            status = getattr(resp, "status", 200)
            if status >= 400:
                return None
            raw = resp.read()
        payload = json.loads(raw.decode("utf-8"))
    except (urllib.error.URLError, TimeoutError, OSError, ValueError, json.JSONDecodeError) as exc:
        logger.warning("search.embedding_fallback err=%s", type(exc).__name__)
        return None

    vec = _extract_vector_from_response(payload)
    if vec is None:
        logger.warning("search.embedding_invalid_payload")
        return None
    expected_dim = int(getattr(settings, "EMBEDDING_DIMENSIONS", 0) or 0)
    if expected_dim > 0 and len(vec) != expected_dim:
        logger.warning("search.embedding_dim_mismatch got=%s expected=%s", len(vec), expected_dim)
        return None
    return vec


def build_hybrid_search_params(query: str, *, semantic_ratio: float = 0.5) -> dict:
    if not is_semantic_search_enabled():
        return {}
    vector = fetch_embedding(query)
    if not vector:
        return {}
    ratio = max(0.0, min(1.0, float(semantic_ratio)))
    return {
        "vector": vector,
        "hybrid": {"embedder": "default", "semanticRatio": ratio},
    }
