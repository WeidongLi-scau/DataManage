"""Offline journal/conference ranking catalog, series normalization, merge, and sync."""

from __future__ import annotations

import csv
from decimal import Decimal, InvalidOperation
from functools import lru_cache
import io
import json
from pathlib import Path
import re
import unicodedata

from django.db import transaction
from django.db.models import Count
from django.http import HttpResponse
from django.utils import timezone

from ..models import AuditLog, Journal, Material, PublicationMetadata
from .exports import (
    _cell_to_str,
    _validate_xlsx_zip_safety,
    sanitize_csv_cell,
    spreadsheet,
)
from .material_query import cas_partition_bucket, normalize_ccf_rank, parse_cas_partition_input
from .validation import strip_nul

BUILTIN_RANKINGS_PATH = Path(__file__).resolve().parent.parent / "data" / "journal_rankings.json"

_CONFERENCE_CUE_RE = re.compile(
    r"\b(?:IEEE|ACM|CIC|IFAC|CVF|RSJ|USENIX|SIAM|Proceedings|Proc\.?|Conference|Congress|Symposium|Workshop|Conf\.?|Annual)\b"
    r"|会议|研讨会|大会|学术年会|第\s*\d+\s*届",
    re.IGNORECASE,
)
_PROC_PREFIX_RE = re.compile(
    r"^(?:in\s*:?\s*)?(?:proceedings\s+of\s+the|proceedings\s+of|proc\.?\s+of\s+the|proc\.?\s+of|proc\.?)\s+",
    re.IGNORECASE,
)
_LEADING_YEAR_ORDINAL_RE = re.compile(
    r"^(?:(?:19|20)\d{2}\s+|\d+(?:st|nd|rd|th)\s+|annual\s+|第\s*\d+\s*届\s*)+",
    re.IGNORECASE,
)
_INLINE_ORDINAL_RE = re.compile(r"\b\d+(?:st|nd|rd|th)\b", re.IGNORECASE)
_INLINE_YEAR_RE = re.compile(r"\b(?:19|20)\d{2}\b")
_ZH_EDITION_RE = re.compile(r"第\s*\d+\s*届")
_TRAILING_LOCATION_RE = re.compile(
    r"\s*,\s*(?:[A-Z][A-Za-z.\- ]+(?:,\s*[A-Z][A-Za-z.\- ]+){0,2}|"
    r"China|USA|Japan|UK|Germany|France|Canada|Australia|Singapore|Korea|India|Italy|Spain|Brazil)\s*$",
    re.IGNORECASE,
)
_PAREN_TOKEN_RE = re.compile(r"\(([A-Za-z0-9][A-Za-z0-9'/\-\s]{1,24})\)")
_SHORT_ACRONYM_MAX_LEN = 5
_PUBLISHER_PREFIX_RE = re.compile(r"^(?:IEEE/CIC|IEEE/CVF|IEEE/ACM|IEEE/RSJ|ACM/IEEE|IEEE|ACM)\s+", re.IGNORECASE)

JOURNAL_IO_HEADERS = [
    "期刊名称",
    "缩写",
    "别名列表",
    "中科院分区",
    "是否Top",
    "CCF等级",
    "影响因子",
    "ISSN",
    "分级来源",
    "启用",
]

_JOURNAL_IO_COL_ALIASES: dict[str, str] = {
    "name": "name",
    "journal": "name",
    "journal_name": "name",
    "期刊名称": "name",
    "期刊": "name",
    "期刊/会议名称": "name",
    "abbreviation": "abbreviation",
    "abbr": "abbreviation",
    "short_name": "abbreviation",
    "缩写": "abbreviation",
    "简称": "abbreviation",
    "aliases": "aliases",
    "alias": "aliases",
    "别名": "aliases",
    "别名列表": "aliases",
    "别名与届次列表": "aliases",
    "cas_partition": "cas_partition",
    "cas": "cas_partition",
    "中科院分区": "cas_partition",
    "分区": "cas_partition",
    "is_top": "is_top",
    "top": "is_top",
    "是否top": "is_top",
    "中科院top": "is_top",
    "中科院top期刊": "is_top",
    "ccf_rank": "ccf_rank",
    "ccf": "ccf_rank",
    "ccf等级": "ccf_rank",
    "impact_factor": "impact_factor",
    "if": "impact_factor",
    "影响因子": "impact_factor",
    "影响因子(if)": "impact_factor",
    "issn": "issn",
    "ranking_source": "ranking_source",
    "source": "ranking_source",
    "分级来源": "ranking_source",
    "来源": "ranking_source",
    "is_active": "is_active",
    "active": "is_active",
    "启用": "is_active",
    "状态": "is_active",
}

MAX_JOURNAL_IMPORT_BYTES = 5 * 1024 * 1024
MAX_JOURNAL_IMPORT_ROWS = 5000


def _clean_text(value: object) -> str:
    return " ".join(unicodedata.normalize("NFKC", strip_nul(str(value or ""))).split()).strip()


def normalize_issn(raw_issn: str | None) -> str:
    compact = re.sub(r"[^0-9Xx]", "", _clean_text(raw_issn)).upper()
    if len(compact) == 8:
        return f"{compact[:4]}-{compact[4:]}"
    return _clean_text(raw_issn).upper()


def _issn_lookup_key(raw_issn: str | None) -> str:
    compact = re.sub(r"[^0-9Xx]", "", _clean_text(raw_issn)).upper()
    return compact if len(compact) >= 7 else ""


def _parse_aliases_value(raw_val: object) -> list[str]:
    if isinstance(raw_val, list):
        candidates = [str(item) for item in raw_val]
    elif isinstance(raw_val, tuple):
        candidates = [str(item) for item in raw_val]
    else:
        text = strip_nul(str(raw_val or "")).strip()
        if not text:
            return []
        if text.startswith("["):
            try:
                parsed = json.loads(text)
                candidates = [str(item) for item in parsed] if isinstance(parsed, list) else [text]
            except json.JSONDecodeError:
                candidates = re.split(r"[,，;；|\r\n]+", text)
        else:
            candidates = re.split(r"[,，;；|\r\n]+", text)
    cleaned: list[str] = []
    seen: set[str] = set()
    for item in candidates:
        val = _clean_text(item)[:255]
        if not val:
            continue
        cf = val.casefold()
        if cf not in seen:
            seen.add(cf)
            cleaned.append(val)
    return cleaned


def _has_conference_cue(text: str) -> bool:
    return bool(_CONFERENCE_CUE_RE.search(text or ""))


def _is_short_acronym(token: str) -> bool:
    compact = re.sub(r"[^A-Za-z0-9]", "", token or "")
    return 0 < len(compact) <= _SHORT_ACRONYM_MAX_LEN


def normalize_conference_series_name(raw_name: str) -> tuple[str, str]:
    """Normalize a conference/proceedings edition string to `(series_name, acronym)`."""
    cleaned = _clean_text(raw_name)
    if not cleaned:
        return "", ""

    acronym = ""
    working = cleaned

    # Extract trailing or inline parenthesized acronym such as "(CEC)" or "(CEC 2015)" or "(IEEE CEC'24)"
    def _extract_paren(match: re.Match[str]) -> str:
        nonlocal acronym
        inner = _clean_text(match.group(1))
        # Strip trailing/leading 2-4 digit year or apostrophe year inside parentheses
        inner_no_year = _clean_text(re.sub(r"(?:['’]\d{2}|\b(?:19|20)\d{2}\b)", "", inner))
        tokens = [tok for tok in inner_no_year.split() if tok]
        candidate = tokens[-1] if tokens else ""
        if (
            candidate
            and re.fullmatch(r"[A-Z][A-Za-z0-9/\-]{1,15}", candidate)
            and candidate.upper() not in {"USA", "UK", "CHINA", "JAPAN", "GERMANY", "ONLINE"}
        ):
            if not acronym:
                acronym = candidate
            return " "
        return match.group(0)

    working = _PAREN_TOKEN_RE.sub(_extract_paren, working)
    working = _TRAILING_LOCATION_RE.sub("", working)
    working = _PROC_PREFIX_RE.sub("", working)
    working = _LEADING_YEAR_ORDINAL_RE.sub("", working)
    working = _ZH_EDITION_RE.sub(" ", working)
    working = _INLINE_ORDINAL_RE.sub(" ", working)
    working = _INLINE_YEAR_RE.sub(" ", working)
    # Remove trailing location/date remnants or stray punctuation
    working = re.sub(r"\s*[,:;\-–—]+\s*$", "", working)
    working = re.sub(r"^\s*[,:;\-–—]+\s*", "", working)
    working = _clean_text(working)

    if not working and acronym:
        working = acronym
    return working, acronym


@lru_cache(maxsize=1)
def load_builtin_rankings() -> dict:
    raw = json.loads(BUILTIN_RANKINGS_PATH.read_text(encoding="utf-8"))
    entries = []
    for raw_entry in raw.get("entries") or []:
        name = _clean_text(raw_entry.get("name"))
        if not name:
            continue
        raw_cas = _clean_text(raw_entry.get("cas_partition"))
        cas_canon = ""
        parsed_top = False
        if raw_cas:
            cas_canon, parsed_top = parse_cas_partition_input(raw_cas, allow_bare_top=True)
        is_top = bool(raw_entry.get("is_top") or parsed_top)
        ccf_raw = _clean_text(raw_entry.get("ccf_rank"))
        ccf_norm = normalize_ccf_rank(ccf_raw) if ccf_raw else ""
        raw_if = raw_entry.get("impact_factor")
        impact_factor = None
        if raw_if not in (None, ""):
            try:
                impact_factor = Decimal(str(raw_if)).quantize(Decimal("0.001"))
            except (InvalidOperation, ValueError):
                impact_factor = None
        abbr_cleaned = _clean_text(raw_entry.get("abbreviation"))
        aliases_cleaned = _merge_distinct_aliases(
            [],
            _parse_aliases_value(raw_entry.get("aliases") or []),
            exclude_names={name, abbr_cleaned},
        )
        entries.append(
            {
                "name": name,
                "abbreviation": abbr_cleaned,
                "aliases": aliases_cleaned,
                "venue_type": _clean_text(raw_entry.get("venue_type") or "journal").lower(),
                "ccf_rank": ccf_norm,
                "cas_partition": cas_canon,
                "is_top": is_top,
                "impact_factor": impact_factor,
                "issn": normalize_issn(raw_entry.get("issn")),
                "category": _clean_text(raw_entry.get("category")),
            }
        )
    return {
        "schema_version": int(raw.get("schema_version") or 1),
        "source": _clean_text(raw.get("source") or "CCF-6th & CAS-2025 Builtin Reference"),
        "updated_at": _clean_text(raw.get("updated_at") or ""),
        "entries": entries,
    }


@lru_cache(maxsize=1)
def _builtin_lookup_tables() -> dict:
    catalog = load_builtin_rankings()
    by_issn: dict[str, dict] = {}
    by_name: dict[str, dict] = {}
    by_abbr: dict[str, dict] = {}
    by_alias: dict[str, dict] = {}
    by_series: dict[str, dict] = {}
    by_acro: dict[str, dict] = {}

    for entry in catalog["entries"]:
        issn_key = _issn_lookup_key(entry["issn"])
        if issn_key and issn_key not in by_issn:
            by_issn[issn_key] = entry
        name_cf = entry["name"].casefold()
        by_name.setdefault(name_cf, entry)
        no_pub = _PUBLISHER_PREFIX_RE.sub("", entry["name"]).strip().casefold()
        if no_pub and no_pub != name_cf:
            by_series.setdefault(no_pub, entry)
        series_name, _ = normalize_conference_series_name(entry["name"])
        if series_name:
            by_series.setdefault(series_name.casefold(), entry)
        abbr = entry["abbreviation"]
        if abbr:
            abbr_cf = abbr.casefold()
            by_abbr.setdefault(abbr_cf, entry)
            if _is_short_acronym(abbr):
                by_acro.setdefault(abbr_cf, entry)
            else:
                by_alias.setdefault(abbr_cf, entry)
        for alias in entry["aliases"]:
            alias_cf = alias.casefold()
            if _is_short_acronym(alias):
                by_acro.setdefault(alias_cf, entry)
            else:
                by_alias.setdefault(alias_cf, entry)
    return {
        "by_issn": by_issn,
        "by_name": by_name,
        "by_abbr": by_abbr,
        "by_alias": by_alias,
        "by_series": by_series,
        "by_acro": by_acro,
    }


def _match_short_acronym_with_guard(
    raw_text: str,
    extracted_acro: str,
    acro_map: dict[str, object],
    *,
    allow_exact_bare: bool = True,
):
    cleaned = _clean_text(raw_text)
    if not cleaned:
        return None
    cleaned_cf = cleaned.casefold()
    has_cue = _has_conference_cue(cleaned)

    # Exact full-string match (e.g. "CEC", "IEEE TEVC"): safe when not a bare ambiguous index term like "SSCI" or "TR"
    # Wait: if raw string is literally "SSCI" or "TR" with zero conference cues, guard against false positives
    if allow_exact_bare and cleaned_cf in acro_map:
        if has_cue or cleaned.upper() not in {"SSCI", "TR"}:
            return acro_map[cleaned_cf]

    # Extracted parenthesized acronym "(ACRO)" requires conference cue or series context
    if extracted_acro:
        acro_cf = extracted_acro.casefold()
        if acro_cf in acro_map and has_cue:
            return acro_map[acro_cf]

    # Conference-context token match (requires conference cue word + standalone acronym token)
    if has_cue:
        tokens = re.findall(r"[A-Za-z0-9\-]+", cleaned)
        for tok in tokens:
            tok_cf = tok.casefold()
            if tok_cf in acro_map and _is_short_acronym(tok):
                return acro_map[tok_cf]
    return None


def match_builtin_ranking(
    name: str,
    *,
    abbreviation: str = "",
    issn: str = "",
    aliases=(),
) -> dict | None:
    tables = _builtin_lookup_tables()
    issn_key = _issn_lookup_key(issn)
    if issn_key and issn_key in tables["by_issn"]:
        return tables["by_issn"][issn_key]

    candidates = [name, abbreviation, *_parse_aliases_value(aliases)]
    # Pass 1: exact normalized name, long abbreviation, or long alias
    for cand in candidates:
        cleaned = _clean_text(cand)
        if not cleaned:
            continue
        cf = cleaned.casefold()
        if cf in tables["by_name"]:
            return tables["by_name"][cf]
        if cf in tables["by_alias"]:
            return tables["by_alias"][cf]
        if cf in tables["by_abbr"] and not _is_short_acronym(cleaned):
            return tables["by_abbr"][cf]

    # Pass 2: conference series normalization (full stripped series name)
    for cand in candidates:
        cleaned = _clean_text(cand)
        if not cleaned:
            continue
        series_name, _ = normalize_conference_series_name(cleaned)
        if series_name:
            scf = series_name.casefold()
            if scf in tables["by_name"]:
                return tables["by_name"][scf]
            if scf in tables["by_series"]:
                return tables["by_series"][scf]
            no_pub = _PUBLISHER_PREFIX_RE.sub("", series_name).strip().casefold()
            if no_pub and no_pub in tables["by_series"]:
                return tables["by_series"][no_pub]

    # Pass 3: short-acronym match with strict collision guard
    for cand in candidates:
        cleaned = _clean_text(cand)
        if not cleaned:
            continue
        _, extracted_acro = normalize_conference_series_name(cleaned)
        hit = _match_short_acronym_with_guard(cleaned, extracted_acro, tables["by_acro"], allow_exact_bare=True)
        if hit is not None:
            return hit
    return None


def build_journal_match_index(journals) -> dict:
    by_norm: dict[str, Journal] = {}
    by_abbr: dict[str, Journal] = {}
    by_alias: dict[str, Journal] = {}
    by_issn: dict[str, Journal] = {}
    by_series: dict[str, Journal] = {}
    by_acro: dict[str, Journal] = {}

    for journal in journals:
        norm = _clean_text(journal.name).casefold()
        if norm:
            by_norm.setdefault(norm, journal)
        series_name, extracted_acro = normalize_conference_series_name(journal.name)
        if series_name:
            scf = series_name.casefold()
            by_series.setdefault(scf, journal)
            no_pub = _PUBLISHER_PREFIX_RE.sub("", series_name).strip().casefold()
            if no_pub and no_pub != scf:
                by_series.setdefault(no_pub, journal)
        if extracted_acro and _has_conference_cue(journal.name):
            by_acro.setdefault(extracted_acro.casefold(), journal)

        abbr = _clean_text(journal.abbreviation)
        if abbr:
            abbr_cf = abbr.casefold()
            by_abbr.setdefault(abbr_cf, journal)
            if _is_short_acronym(abbr):
                by_acro.setdefault(abbr_cf, journal)
            else:
                by_alias.setdefault(abbr_cf, journal)

        issn_key = _issn_lookup_key(journal.issn)
        if issn_key:
            by_issn.setdefault(issn_key, journal)

        raw_aliases = journal.aliases if isinstance(getattr(journal, "aliases", None), list) else []
        for alias in raw_aliases:
            cleaned_alias = _clean_text(alias)
            if not cleaned_alias:
                continue
            acf = cleaned_alias.casefold()
            if _is_short_acronym(cleaned_alias):
                by_acro.setdefault(acf, journal)
            else:
                by_alias.setdefault(acf, journal)
            a_series, _ = normalize_conference_series_name(cleaned_alias)
            if a_series:
                by_series.setdefault(a_series.casefold(), journal)

    return {
        "by_norm": by_norm,
        "by_abbr": by_abbr,
        "by_alias": by_alias,
        "by_issn": by_issn,
        "by_series": by_series,
        "by_acro": by_acro,
    }


def match_journal_from_index(
    journal_name: str,
    index: dict,
    *,
    issn: str = "",
) -> Journal | None:
    issn_key = _issn_lookup_key(issn)
    if issn_key and issn_key in index["by_issn"]:
        return index["by_issn"][issn_key]

    cleaned = _clean_text(journal_name)
    if not cleaned:
        return None
    cf = cleaned.casefold()

    if cf in index["by_norm"]:
        return index["by_norm"][cf]
    if cf in index["by_alias"]:
        return index["by_alias"][cf]
    if cf in index["by_abbr"] and (
        not _is_short_acronym(cleaned) or _has_conference_cue(cleaned) or cleaned.upper() not in {"SSCI", "TR"}
    ):
        return index["by_abbr"][cf]

    series_name, extracted_acro = normalize_conference_series_name(cleaned)
    if series_name:
        scf = series_name.casefold()
        if scf in index["by_norm"]:
            return index["by_norm"][scf]
        if scf in index["by_series"]:
            return index["by_series"][scf]
        no_pub = _PUBLISHER_PREFIX_RE.sub("", series_name).strip().casefold()
        if no_pub and no_pub in index["by_series"]:
            return index["by_series"][no_pub]

    hit = _match_short_acronym_with_guard(cleaned, extracted_acro, index["by_acro"], allow_exact_bare=True)
    if hit is not None:
        return hit

    # Last-resort: if input matches a builtin catalog entry, look up an existing Journal matching that catalog entry
    builtin = match_builtin_ranking(cleaned, issn=issn)
    if builtin is not None:
        b_issn = _issn_lookup_key(builtin["issn"])
        if b_issn and b_issn in index["by_issn"]:
            return index["by_issn"][b_issn]
        b_name = builtin["name"].casefold()
        if b_name in index["by_norm"]:
            return index["by_norm"][b_name]
        if b_name in index["by_series"]:
            return index["by_series"][b_name]
        b_abbr = (builtin["abbreviation"] or "").casefold()
        if b_abbr and b_abbr in index["by_abbr"]:
            return index["by_abbr"][b_abbr]
        for alias in builtin["aliases"]:
            acf = alias.casefold()
            if acf in index["by_norm"]:
                return index["by_norm"][acf]
            if acf in index["by_alias"]:
                return index["by_alias"][acf]
    return None


def _journal_cluster_key(journal: Journal) -> tuple[str, str]:
    builtin = match_builtin_ranking(
        journal.name,
        abbreviation=journal.abbreviation,
        issn=journal.issn,
        aliases=journal.aliases or [],
    )
    if builtin is not None:
        return f"builtin:{builtin['name'].casefold()}", builtin["name"]

    issn_key = _issn_lookup_key(journal.issn)
    if issn_key:
        return f"issn:{issn_key}", journal.name

    series_name, _ = normalize_conference_series_name(journal.name)
    cleaned_name = _clean_text(journal.name)
    if series_name and (series_name.casefold() != cleaned_name.casefold() or _has_conference_cue(cleaned_name)):
        return f"series:{series_name.casefold()}", series_name

    return f"id:{journal.pk}", journal.name


def _journal_ranking_completeness(journal: Journal) -> int:
    score = 0
    if (journal.cas_partition or "").strip():
        score += 2
    if (journal.ccf_rank or "").strip():
        score += 2
    if journal.impact_factor is not None:
        score += 1
    if (journal.issn or "").strip():
        score += 1
    if (journal.abbreviation or "").strip():
        score += 1
    return score


def detect_duplicate_journals(journals=None) -> list[dict]:
    if journals is None:
        journal_list = list(Journal.objects.annotate(pub_count=Count("publications")).order_by("-is_active", "pk"))
    else:
        journal_list = list(journals)

    buckets: dict[str, list[Journal]] = {}
    labels: dict[str, str] = {}
    for journal in journal_list:
        key, label = _journal_cluster_key(journal)
        buckets.setdefault(key, []).append(journal)
        labels.setdefault(key, label)

    clusters: list[dict] = []
    for key, members in buckets.items():
        if len(members) < 2:
            continue
        ordered = sorted(
            members,
            key=lambda j: (
                not bool(j.is_active),
                1 if normalize_conference_series_name(j.name)[0].casefold() != _clean_text(j.name).casefold() else 0,
                -int(getattr(j, "pub_count", 0) or 0),
                -_journal_ranking_completeness(j),
                j.pk,
            ),
        )
        target = ordered[0]
        sources = ordered[1:]
        clusters.append(
            {
                "cluster_key": key,
                "canonical_name": labels.get(key, target.name),
                "target": target,
                "sources": sources,
                "journals": ordered,
            }
        )
    clusters.sort(key=lambda c: c["canonical_name"].casefold())
    return clusters


def _merge_distinct_aliases(
    target_aliases: list[str],
    candidates: list[str],
    *,
    exclude_names: set[str],
) -> list[str]:
    merged: list[str] = []
    seen = {val.casefold() for val in exclude_names if val}
    for item in [*target_aliases, *candidates]:
        cleaned = _clean_text(item)[:255]
        if not cleaned:
            continue
        cf = cleaned.casefold()
        if cf in seen:
            continue
        seen.add(cf)
        merged.append(cleaned)
    return merged


def merge_journals(
    target_id: int,
    source_ids: list[int],
    *,
    actor=None,
    source_channel: str = "web",
) -> dict:
    clean_source_ids = list(dict.fromkeys(int(sid) for sid in source_ids if sid and int(sid) != int(target_id)))
    if not clean_source_ids:
        raise ValueError("请至少选择一个待合并的重复期刊/会议。")

    with transaction.atomic():
        locked_rows = {
            j.pk: j
            for j in Journal.objects.select_for_update()
            .filter(pk__in=[int(target_id), *clean_source_ids])
            .order_by("pk")
        }
        target = locked_rows.get(int(target_id))
        if target is None:
            raise LookupError("目标期刊不存在。")
        sources = [locked_rows[sid] for sid in clean_source_ids if sid in locked_rows]
        if len(sources) != len(clean_source_ids):
            raise LookupError("部分待合并的源期刊不存在。")

        affected_mat_ids = list(
            Material.objects.filter(
                deleted_at__isnull=True,
                record_type=Material.RecordType.PUBLICATION,
                publication__journal_id__in=clean_source_ids,
            ).values_list("pk", flat=True)
        )
        repointed_count = PublicationMetadata.objects.filter(journal_id__in=clean_source_ids).update(journal=target)

        alias_candidates: list[str] = []
        for src in sources:
            if src.name:
                alias_candidates.append(src.name)
            if src.abbreviation:
                alias_candidates.append(src.abbreviation)
            if isinstance(src.aliases, list):
                alias_candidates.extend(str(a) for a in src.aliases)

            if not (target.abbreviation or "").strip() and (src.abbreviation or "").strip():
                target.abbreviation = src.abbreviation.strip()
            if not (target.cas_partition or "").strip() and (src.cas_partition or "").strip():
                target.cas_partition = cas_partition_bucket(src.cas_partition)
            if not target.is_top and src.is_top:
                target.is_top = True
            if not (target.ccf_rank or "").strip() and (src.ccf_rank or "").strip():
                target.ccf_rank = src.ccf_rank.strip().upper()
            if target.impact_factor is None and src.impact_factor is not None:
                target.impact_factor = src.impact_factor
            if not (target.issn or "").strip() and (src.issn or "").strip():
                target.issn = normalize_issn(src.issn)
            if not (target.ranking_source or "").strip() and (src.ranking_source or "").strip():
                target.ranking_source = src.ranking_source.strip()
            if target.ranking_updated_at is None and src.ranking_updated_at is not None:
                target.ranking_updated_at = src.ranking_updated_at

        existing_aliases = target.aliases if isinstance(target.aliases, list) else []
        target.aliases = _merge_distinct_aliases(
            existing_aliases,
            alias_candidates,
            exclude_names={target.name, target.abbreviation},
        )
        target.save()

        merged_names = [src.name for src in sources]
        Journal.objects.filter(pk__in=clean_source_ids).delete()

        AuditLog.objects.create(
            actor=actor if getattr(actor, "pk", None) else None,
            action="journal.merge",
            object_type="Journal",
            object_id=str(target.pk),
            source=source_channel[:24],
            details={
                "target_id": target.pk,
                "target_name": target.name,
                "merged_source_ids": clean_source_ids,
                "merged_source_names": merged_names,
                "repointed_publications": int(repointed_count),
                "aliases": target.aliases,
            },
        )

        if affected_mat_ids:
            from .search import enqueue_index_materials

            transaction.on_commit(lambda ids=list(affected_mat_ids): enqueue_index_materials(ids))

        from ..views.search import bump_facet_catalog_version

        transaction.on_commit(bump_facet_catalog_version)

    return {
        "target_id": target.pk,
        "target_name": target.name,
        "merged_source_ids": clean_source_ids,
        "merged_source_names": merged_names,
        "repointed_publications": int(repointed_count),
        "aliases": target.aliases,
    }


def _compute_journal_sync_diff(
    existing: Journal, entry: dict, *, overwrite: bool, source_label: str
) -> dict[str, tuple]:
    diffs: dict[str, tuple] = {}
    raw_existing_cas = _clean_text(existing.cas_partition)
    existing_bucket = cas_partition_bucket(raw_existing_cas)
    is_legacy_bare_top = raw_existing_cas.casefold() in {"top", "中科院top", "castop"}

    entry_cas = entry["cas_partition"]
    entry_top = bool(entry["is_top"])
    entry_ccf = entry["ccf_rank"]
    entry_if = entry["impact_factor"]
    entry_issn = entry["issn"]
    entry_abbr = entry["abbreviation"]

    # Abbreviation
    if entry_abbr:
        cur_abbr = (existing.abbreviation or "").strip()
        if (not cur_abbr) or (overwrite and cur_abbr != entry_abbr):
            diffs["abbreviation"] = (cur_abbr, entry_abbr)

    # CAS partition (canonical comparison without overwrite)
    if is_legacy_bare_top:
        diffs["cas_partition"] = (raw_existing_cas, "1区")
        if not existing.is_top:
            diffs["is_top"] = (False, True)
    elif entry_cas:
        if not existing_bucket:
            diffs["cas_partition"] = (raw_existing_cas, entry_cas)
        elif overwrite and raw_existing_cas != entry_cas:
            diffs["cas_partition"] = (raw_existing_cas, entry_cas)

    # is_top
    if entry_top and not existing.is_top:
        # Only backfill is_top if partition is empty or already matches the entry's CAS bucket (or overwrite=True)
        if overwrite or not existing_bucket or existing_bucket == entry_cas:
            diffs["is_top"] = (False, True)
    elif overwrite and existing.is_top != entry_top:
        diffs["is_top"] = (bool(existing.is_top), entry_top)

    # CCF rank
    cur_ccf = (existing.ccf_rank or "").strip().upper()
    if entry_ccf:
        if (not cur_ccf) or (overwrite and cur_ccf != entry_ccf):
            diffs["ccf_rank"] = (cur_ccf, entry_ccf)
    elif overwrite and cur_ccf:
        diffs["ccf_rank"] = (cur_ccf, "")

    # Impact factor
    if entry_if is not None:
        if existing.impact_factor is None or (overwrite and existing.impact_factor != entry_if):
            diffs["impact_factor"] = (
                str(existing.impact_factor) if existing.impact_factor is not None else "",
                str(entry_if),
            )

    # ISSN
    cur_issn = (existing.issn or "").strip()
    if entry_issn:
        if (not cur_issn) or (overwrite and _issn_lookup_key(cur_issn) != _issn_lookup_key(entry_issn)):
            diffs["issn"] = (cur_issn, entry_issn)

    # Aliases: add missing catalog aliases without deleting manual aliases
    existing_aliases = existing.aliases if isinstance(existing.aliases, list) else []
    merged_aliases = _merge_distinct_aliases(
        existing_aliases,
        entry["aliases"],
        exclude_names={existing.name, diffs.get("abbreviation", (None, existing.abbreviation))[1] or ""},
    )
    if merged_aliases != existing_aliases:
        diffs["aliases"] = (existing_aliases, merged_aliases)

    # ranking_source: set if blank or overwrite when ranking metadata exists
    cur_source = (existing.ranking_source or "").strip()
    if diffs or not cur_source:
        if (not cur_source and (diffs or existing_bucket or cur_ccf or existing.impact_factor is not None)) or (
            overwrite and cur_source != source_label
        ):
            if cur_source != source_label:
                diffs["ranking_source"] = (cur_source, source_label)

    return diffs


def sync_journals_from_builtin(
    *,
    dry_run: bool = False,
    overwrite: bool = False,
    merge_conferences: bool = False,
    create_missing: bool = True,
    actor=None,
    source_channel: str = "cli",
) -> dict:
    catalog = load_builtin_rankings()
    source_label = catalog["source"][:120]

    merge_results: list[dict] = []
    if merge_conferences:
        clusters = detect_duplicate_journals()
        for cluster in clusters:
            if dry_run:
                merge_results.append(
                    {
                        "target_id": cluster["target"].pk,
                        "target_name": cluster["target"].name,
                        "source_ids": [s.pk for s in cluster["sources"]],
                        "source_names": [s.name for s in cluster["sources"]],
                    }
                )
            else:
                res = merge_journals(
                    cluster["target"].pk,
                    [s.pk for s in cluster["sources"]],
                    actor=actor,
                    source_channel=source_channel,
                )
                merge_results.append(res)

    all_journals = list(Journal.objects.order_by("-is_active", "pk"))
    index = build_journal_match_index(all_journals)
    used_journal_ids: set[int] = set()
    known_normalized_names = {j.normalized_name for j in all_journals}

    created_items: list[dict] = []
    updated_items: list[dict] = []
    unchanged_count = 0
    matched_journal_ids: list[int] = []
    reindexed_material_ids: list[int] = []

    now = timezone.now()

    def _apply_entry_to_journal(existing: Journal, entry: dict):
        nonlocal unchanged_count
        diffs = _compute_journal_sync_diff(existing, entry, overwrite=overwrite, source_label=source_label)
        if not diffs:
            unchanged_count += 1
            return
        updated_items.append(
            {
                "id": existing.pk,
                "name": existing.name,
                "catalog_name": entry["name"],
                "changes": {k: {"before": v[0], "after": v[1]} for k, v in diffs.items()},
            }
        )
        if dry_run:
            return
        if "abbreviation" in diffs:
            existing.abbreviation = diffs["abbreviation"][1]
        if "cas_partition" in diffs:
            existing.cas_partition = diffs["cas_partition"][1]
        if "is_top" in diffs:
            existing.is_top = diffs["is_top"][1]
        if "ccf_rank" in diffs:
            existing.ccf_rank = diffs["ccf_rank"][1]
        if "impact_factor" in diffs:
            existing.impact_factor = entry["impact_factor"]
        if "issn" in diffs:
            existing.issn = diffs["issn"][1]
        if "aliases" in diffs:
            existing.aliases = diffs["aliases"][1]
        if "ranking_source" in diffs:
            existing.ranking_source = diffs["ranking_source"][1]
        existing.ranking_updated_at = now
        existing.save()
        matched_journal_ids.append(existing.pk)

    with transaction.atomic():
        for entry in catalog["entries"]:
            matched = match_journal_from_index(entry["name"], index, issn=entry["issn"])
            if matched is None and entry["abbreviation"]:
                matched = match_journal_from_index(entry["abbreviation"], index, issn=entry["issn"])
            if matched is None:
                for alias in entry["aliases"]:
                    matched = match_journal_from_index(alias, index, issn=entry["issn"])
                    if matched is not None:
                        break
            if matched is not None and matched.pk not in used_journal_ids:
                used_journal_ids.add(matched.pk)
                _apply_entry_to_journal(matched, entry)
                continue

            # Collision check against ALL rows (including is_active=False) on normalized_name
            entry_norm = " ".join(entry["name"].split()).casefold()
            if entry_norm in known_normalized_names:
                existing_by_norm = next((j for j in all_journals if j.normalized_name == entry_norm), None)
                if existing_by_norm is not None and existing_by_norm.pk not in used_journal_ids:
                    used_journal_ids.add(existing_by_norm.pk)
                    _apply_entry_to_journal(existing_by_norm, entry)
                continue

            if not create_missing:
                continue

            created_items.append(
                {
                    "name": entry["name"],
                    "abbreviation": entry["abbreviation"],
                    "cas_partition": entry["cas_partition"],
                    "is_top": entry["is_top"],
                    "ccf_rank": entry["ccf_rank"],
                    "issn": entry["issn"],
                }
            )
            known_normalized_names.add(entry_norm)
            if not dry_run:
                new_obj = Journal.objects.create(
                    name=entry["name"],
                    abbreviation=entry["abbreviation"],
                    aliases=_merge_distinct_aliases(
                        [],
                        entry["aliases"],
                        exclude_names={entry["name"], entry["abbreviation"]},
                    ),
                    cas_partition=entry["cas_partition"],
                    is_top=bool(entry["is_top"]),
                    ccf_rank=entry["ccf_rank"],
                    impact_factor=entry["impact_factor"],
                    issn=entry["issn"],
                    ranking_source=source_label,
                    ranking_updated_at=now,
                    is_active=True,
                )
                all_journals.append(new_obj)
                used_journal_ids.add(new_obj.pk)

        # Match any remaining existing journals that weren't directly picked by entry loop (e.g. multiple journals matching same builtin via conference series)
        for journal in all_journals:
            if journal.pk in used_journal_ids:
                continue
            hit = match_builtin_ranking(
                journal.name,
                abbreviation=journal.abbreviation,
                issn=journal.issn,
                aliases=journal.aliases or [],
            )
            if hit is not None:
                used_journal_ids.add(journal.pk)
                _apply_entry_to_journal(journal, hit)

        if not dry_run and (created_items or updated_items):
            if matched_journal_ids:
                reindexed_material_ids = list(
                    Material.objects.filter(
                        deleted_at__isnull=True,
                        record_type=Material.RecordType.PUBLICATION,
                        publication__journal_id__in=matched_journal_ids,
                    ).values_list("pk", flat=True)
                )
                if reindexed_material_ids:
                    from .search import enqueue_index_materials

                    transaction.on_commit(lambda ids=list(reindexed_material_ids): enqueue_index_materials(ids))

            AuditLog.objects.create(
                actor=actor if getattr(actor, "pk", None) else None,
                action="journal.sync",
                object_type="Journal",
                object_id="",
                source=source_channel[:24],
                details={
                    "source": source_label,
                    "overwrite": bool(overwrite),
                    "merge_conferences": bool(merge_conferences),
                    "created_count": len(created_items),
                    "updated_count": len(updated_items),
                    "unchanged_count": unchanged_count,
                    "merged_count": len(merge_results),
                },
            )
            from ..views.search import bump_facet_catalog_version

            transaction.on_commit(bump_facet_catalog_version)

    return {
        "dry_run": bool(dry_run),
        "overwrite": bool(overwrite),
        "source": source_label,
        "created_count": len(created_items),
        "updated_count": len(updated_items),
        "unchanged_count": unchanged_count,
        "merged_count": len(merge_results),
        "created_items": created_items,
        "updated_items": updated_items,
        "merge_clusters": merge_results,
    }


def export_journals_csv_xlsx(queryset, fmt: str = "csv") -> HttpResponse:
    cleaned_fmt = (fmt or "csv").strip().lower()
    if cleaned_fmt == "template":
        rows = [
            JOURNAL_IO_HEADERS,
            [
                "IEEE Transactions on Evolutionary Computation",
                "IEEE TEVC",
                "TEVC, IEEE Trans. Evol. Comput.",
                "1区",
                "1",
                "A",
                "11.700",
                "1089-778X",
                "CCF-6th & CAS-2025",
                "1",
            ],
        ]
        xlsx_bytes = spreadsheet(rows, sheet_name="期刊分区模板", styled=True)
        resp = HttpResponse(
            xlsx_bytes,
            content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )
        resp["Content-Disposition"] = 'attachment; filename="journal-rankings-template.xlsx"'
        resp["Cache-Control"] = "private, no-store"
        resp["X-Content-Type-Options"] = "nosniff"
        return resp

    rows = [JOURNAL_IO_HEADERS]
    for journal in queryset:
        aliases_str = ", ".join(journal.aliases) if isinstance(journal.aliases, list) else ""
        rows.append(
            [
                journal.name,
                journal.abbreviation,
                aliases_str,
                journal.cas_partition,
                "1" if journal.is_top else "0",
                journal.ccf_rank,
                str(journal.impact_factor) if journal.impact_factor is not None else "",
                journal.issn,
                journal.ranking_source,
                "1" if journal.is_active else "0",
            ]
        )

    if cleaned_fmt == "xlsx":
        xlsx_bytes = spreadsheet(rows, sheet_name="期刊分区目录", styled=True)
        resp = HttpResponse(
            xlsx_bytes,
            content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )
        resp["Content-Disposition"] = 'attachment; filename="journal-rankings.xlsx"'
        resp["Cache-Control"] = "private, no-store"
        resp["X-Content-Type-Options"] = "nosniff"
        return resp

    output = io.StringIO()
    output.write("\ufeff")
    writer = csv.writer(output)
    for idx, row in enumerate(rows):
        if idx == 0:
            writer.writerow(row)
        else:
            writer.writerow([sanitize_csv_cell(cell) for cell in row])
    resp = HttpResponse(output.getvalue(), content_type="text/csv; charset=utf-8")
    resp["Content-Disposition"] = 'attachment; filename="journal-rankings.csv"'
    resp["Cache-Control"] = "private, no-store"
    resp["X-Content-Type-Options"] = "nosniff"
    return resp


def _canonicalize_journal_io_header(raw_header: object) -> str:
    cleaned = _clean_text(raw_header)
    compact = re.sub(r"\s+", "", cleaned).casefold()
    return _JOURNAL_IO_COL_ALIASES.get(compact, _JOURNAL_IO_COL_ALIASES.get(cleaned.casefold(), ""))


def _parse_bool_cell(raw_val: str, *, default: bool | None = None) -> bool | None:
    lowered = _clean_text(raw_val).casefold()
    if not lowered:
        return default
    if lowered in {"1", "true", "yes", "on", "y", "是", "启用", "top"}:
        return True
    if lowered in {"0", "false", "no", "off", "n", "否", "停用"}:
        return False
    raise ValueError(f"无法识别的布尔值：{raw_val!r}")


def _parse_journal_io_rows(uploaded_file) -> list[dict]:
    if uploaded_file is None:
        raise ValueError("请选择要导入的 CSV 或 XLSX 文件。")
    file_size = getattr(uploaded_file, "size", None)
    if file_size is not None and file_size > MAX_JOURNAL_IMPORT_BYTES:
        raise ValueError("导入文件不能超过 5 MB。")
    name = (getattr(uploaded_file, "name", "") or "").lower()
    ext = Path(name).suffix.lower()
    if ext not in {".csv", ".xlsx"}:
        raise ValueError("仅支持 .csv 或 .xlsx 格式文件。")

    uploaded_file.seek(0)
    raw_bytes = uploaded_file.read(MAX_JOURNAL_IMPORT_BYTES + 1)
    if len(raw_bytes) > MAX_JOURNAL_IMPORT_BYTES:
        raise ValueError("导入文件不能超过 5 MB。")

    raw_rows: list[list[str]] = []
    if ext == ".csv":
        from .bibliography import decode_bib_bytes

        text = decode_bib_bytes(raw_bytes)
        for row in csv.reader(io.StringIO(text)):
            raw_rows.append([_cell_to_str(c) for c in row])
    else:
        from openpyxl import load_workbook

        _validate_xlsx_zip_safety(raw_bytes)
        wb = None
        try:
            wb = load_workbook(io.BytesIO(raw_bytes), read_only=True, data_only=True)
            ws = wb.active
            for row in ws.iter_rows(values_only=True):
                raw_rows.append([_cell_to_str(c) for c in row])
        except Exception as exc:
            raise ValueError("无效的 XLSX 表格文件。") from exc
        finally:
            if wb is not None:
                try:
                    wb.close()
                except Exception:
                    pass

    non_empty = [r for r in raw_rows if any(c.strip() for c in r)]
    if len(non_empty) < 2:
        raise ValueError("导入文件中未包含有效的表头与数据行。")
    if len(non_empty) - 1 > MAX_JOURNAL_IMPORT_ROWS:
        raise ValueError(f"单次最多导入 {MAX_JOURNAL_IMPORT_ROWS} 条期刊记录。")

    header_row = non_empty[0]
    col_map: dict[int, str] = {}
    for idx, raw_col in enumerate(header_row):
        canon = _canonicalize_journal_io_header(raw_col)
        if canon and canon not in col_map.values():
            col_map[idx] = canon
    if "name" not in col_map.values():
        raise ValueError("缺少必需的「期刊名称 / name」列。")

    parsed: list[dict] = []
    for row_num, raw_row in enumerate(non_empty[1:], start=2):
        entry: dict[str, object] = {"row_number": row_num}
        for idx, field_name in col_map.items():
            entry[field_name] = raw_row[idx].strip() if idx < len(raw_row) else ""
        parsed.append(entry)
    return parsed


def import_journals_csv_xlsx(
    uploaded_file,
    *,
    dry_run: bool = True,
    overwrite: bool = False,
    actor=None,
    source_channel: str = "web",
) -> dict:
    raw_rows = _parse_journal_io_rows(uploaded_file)
    all_journals = list(Journal.objects.order_by("-is_active", "pk"))
    index = build_journal_match_index(all_journals)
    known_norm_map = {j.normalized_name: j for j in all_journals}

    errors: list[dict] = []
    creates: list[dict] = []
    updates: list[dict] = []
    unchanged_count = 0
    now = timezone.now()

    seen_in_file: set[str] = set()
    validated_ops: list[tuple[str, Journal | None, dict]] = []

    for row in raw_rows:
        row_num = int(row["row_number"])
        name = _clean_text(row.get("name"))[:255]
        if not name:
            errors.append({"row": row_num, "error": "期刊名称不能为空。"})
            continue
        name_norm = name.casefold()
        if name_norm in seen_in_file:
            errors.append({"row": row_num, "error": f"文件内存在重复期刊名称：{name}"})
            continue
        seen_in_file.add(name_norm)

        abbr = _clean_text(row.get("abbreviation"))[:80]
        aliases = _parse_aliases_value(row.get("aliases"))
        issn = normalize_issn(row.get("issn"))[:32]
        source_val = _clean_text(row.get("ranking_source"))[:120]

        cas_canon = ""
        parsed_top = False
        raw_cas = _clean_text(row.get("cas_partition"))
        if raw_cas:
            try:
                cas_canon, parsed_top = parse_cas_partition_input(raw_cas, allow_bare_top=False)
            except ValueError as exc:
                errors.append({"row": row_num, "error": str(exc)})
                continue

        try:
            explicit_top = _parse_bool_cell(str(row.get("is_top") or ""), default=None)
        except ValueError as exc:
            errors.append({"row": row_num, "error": str(exc)})
            continue
        is_top = bool(parsed_top or (explicit_top is True))

        ccf_norm = ""
        raw_ccf = _clean_text(row.get("ccf_rank"))
        if raw_ccf:
            try:
                ccf_norm = normalize_ccf_rank(raw_ccf)
            except Exception as exc:
                errors.append({"row": row_num, "error": str(exc)})
                continue

        impact_factor = None
        raw_if = _clean_text(row.get("impact_factor"))
        if raw_if:
            try:
                parsed_if = Decimal(raw_if)
                if not parsed_if.is_finite():
                    raise ValueError("影响因子必须是有限数值。")
                if parsed_if < 0 or parsed_if >= Decimal("1000"):
                    raise ValueError("影响因子须在 0 到 999.999 之间。")
                impact_factor = parsed_if.quantize(Decimal("0.001"))
            except (InvalidOperation, ValueError):
                errors.append({"row": row_num, "error": f"无效的影响因子：{raw_if!r}"})
                continue

        try:
            is_active = _parse_bool_cell(str(row.get("is_active") or ""), default=True)
        except ValueError as exc:
            errors.append({"row": row_num, "error": str(exc)})
            continue

        matched = known_norm_map.get(name_norm) or match_journal_from_index(name, index, issn=issn)
        if matched is None and abbr:
            matched = match_journal_from_index(abbr, index, issn=issn)

        entry_data = {
            "row": row_num,
            "name": name,
            "abbreviation": abbr,
            "aliases": aliases,
            "cas_partition": cas_canon,
            "is_top": is_top,
            "ccf_rank": ccf_norm,
            "impact_factor": impact_factor,
            "issn": issn,
            "ranking_source": source_val or "批量表格导入",
            "is_active": bool(is_active),
        }
        if matched is not None:
            diffs = _compute_journal_sync_diff(
                matched,
                entry_data,
                overwrite=overwrite,
                source_label=entry_data["ranking_source"],
            )
            if not diffs:
                unchanged_count += 1
            else:
                updates.append(
                    {
                        "row": row_num,
                        "id": matched.pk,
                        "name": matched.name,
                        "changes": {k: {"before": v[0], "after": v[1]} for k, v in diffs.items()},
                    }
                )
                validated_ops.append(("update", matched, {"entry": entry_data, "diffs": diffs}))
        else:
            creates.append(
                {
                    "row": row_num,
                    "name": name,
                    "abbreviation": abbr,
                    "cas_partition": cas_canon,
                    "is_top": is_top,
                    "ccf_rank": ccf_norm,
                    "issn": issn,
                }
            )
            validated_ops.append(("create", None, {"entry": entry_data}))

    if not dry_run and not errors and validated_ops:
        updated_ids: list[int] = []
        with transaction.atomic():
            for op_kind, target_obj, op_data in validated_ops:
                edata = op_data["entry"]
                if op_kind == "create":
                    Journal.objects.create(
                        name=edata["name"],
                        abbreviation=edata["abbreviation"],
                        aliases=edata["aliases"],
                        cas_partition=edata["cas_partition"],
                        is_top=edata["is_top"],
                        ccf_rank=edata["ccf_rank"],
                        impact_factor=edata["impact_factor"],
                        issn=edata["issn"],
                        ranking_source=edata["ranking_source"],
                        ranking_updated_at=now,
                        is_active=edata["is_active"],
                    )
                else:
                    locked = Journal.objects.select_for_update().get(pk=target_obj.pk)
                    diffs = op_data["diffs"]
                    if "abbreviation" in diffs:
                        locked.abbreviation = diffs["abbreviation"][1]
                    if "cas_partition" in diffs:
                        locked.cas_partition = diffs["cas_partition"][1]
                    if "is_top" in diffs:
                        locked.is_top = diffs["is_top"][1]
                    if "ccf_rank" in diffs:
                        locked.ccf_rank = diffs["ccf_rank"][1]
                    if "impact_factor" in diffs:
                        locked.impact_factor = edata["impact_factor"]
                    if "issn" in diffs:
                        locked.issn = diffs["issn"][1]
                    if "aliases" in diffs:
                        locked.aliases = diffs["aliases"][1]
                    if "ranking_source" in diffs:
                        locked.ranking_source = diffs["ranking_source"][1]
                    locked.ranking_updated_at = now
                    locked.save()
                    updated_ids.append(locked.pk)

            if updated_ids:
                mat_ids = list(
                    Material.objects.filter(
                        deleted_at__isnull=True,
                        record_type=Material.RecordType.PUBLICATION,
                        publication__journal_id__in=updated_ids,
                    ).values_list("pk", flat=True)
                )
                if mat_ids:
                    from .search import enqueue_index_materials

                    transaction.on_commit(lambda ids=list(mat_ids): enqueue_index_materials(ids))

            AuditLog.objects.create(
                actor=actor if getattr(actor, "pk", None) else None,
                action="journal.import",
                object_type="Journal",
                object_id="",
                source=source_channel[:24],
                details={
                    "overwrite": bool(overwrite),
                    "created_count": len(creates),
                    "updated_count": len(updates),
                    "unchanged_count": unchanged_count,
                },
            )
            from ..views.search import bump_facet_catalog_version

            transaction.on_commit(bump_facet_catalog_version)

    return {
        "dry_run": bool(dry_run),
        "overwrite": bool(overwrite),
        "total_rows": len(raw_rows),
        "created_count": len(creates),
        "updated_count": len(updates),
        "unchanged_count": unchanged_count,
        "error_count": len(errors),
        "creates": creates,
        "updates": updates,
        "errors": errors,
    }
