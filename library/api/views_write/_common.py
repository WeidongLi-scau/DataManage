import json
import re
import sys

from django import forms

from ...models import Journal, PublicationMetadata
from ...services.material_ops import (
    folder_depth_and_path as _folder_depth_and_path,
)
from ...services.material_ops import (
    subtree_max_depth_and_path as _subtree_max_depth_and_path,
)
from ...services.material_ops import (
    user_access_sets as _user_access_sets,
)
from ...services.validation import MAX_DB_INT32, parse_ascii_int, parse_safe_date
from ...templatetags.library_extras import split_tags
from ..auth import api_error

_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_MAX_BATCH_ITEMS = 200
_MAX_FOLDER_DEPTH = 20
_MAX_FOLDER_PATH_LEN = 2048
_MAX_ANNOTATION_LEN = 5000
_MAX_BIB_BYTES = 2 * 1024 * 1024
_UNSET = object()


def _pkg_attr(name: str, default=None):
    pkg = sys.modules.get("library.api.views_write")
    if pkg is not None and hasattr(pkg, name):
        return getattr(pkg, name)
    return default


def _parse_int_value(raw_val, *, field_name: str, min_value: int = 1, max_value: int = MAX_DB_INT32):
    if isinstance(raw_val, bool):
        return None, api_error(
            "VALIDATION_ERROR",
            f"Invalid integer for {field_name}.",
            details={"field": field_name},
        )
    parsed = parse_ascii_int(raw_val, min_value=min_value, max_value=max_value)
    if parsed is None:
        return None, api_error(
            "VALIDATION_ERROR",
            f"Invalid integer for {field_name}.",
            details={"field": field_name, "min": min_value, "max": max_value},
        )
    return parsed, None


def _parse_int_list(raw_val, *, field_name: str, min_value: int = 1, max_value: int = MAX_DB_INT32):
    if raw_val is None:
        return [], None
    if not isinstance(raw_val, list):
        return None, api_error(
            "VALIDATION_ERROR",
            f"{field_name} must be a list of integers.",
            details={"field": field_name},
        )
    result = []
    seen = set()
    for item in raw_val:
        parsed, err = _parse_int_value(item, field_name=field_name, min_value=min_value, max_value=max_value)
        if err is not None:
            return None, err
        if parsed not in seen:
            seen.add(parsed)
            result.append(parsed)
    return result, None


def _parse_multipart_int_list(post_data, key: str):
    raw_list = post_data.getlist(key)
    if not raw_list:
        return [], None
    tokens = []
    for raw in raw_list:
        stripped = (raw or "").strip()
        if not stripped:
            continue
        if stripped.startswith("["):
            try:
                loaded = json.loads(stripped)
            except json.JSONDecodeError:
                return None, api_error(
                    "VALIDATION_ERROR",
                    f"Invalid JSON list for {key}.",
                    details={"field": key},
                )
            if not isinstance(loaded, list):
                return None, api_error(
                    "VALIDATION_ERROR",
                    f"{key} must be a list of integers.",
                    details={"field": key},
                )
            tokens.extend(loaded)
        else:
            for part in stripped.split(","):
                part_s = part.strip()
                if part_s:
                    tokens.append(part_s)
    return _parse_int_list(tokens, field_name=key)


def _normalize_tags_input(raw_val, *, field_name: str = "tags"):
    if raw_val is None:
        return "", None
    if isinstance(raw_val, list):
        if any(not isinstance(item, str) for item in raw_val):
            return None, api_error(
                "VALIDATION_ERROR",
                f"{field_name} items must be strings.",
                details={"field": field_name},
            )
        items = split_tags(",".join(raw_val))
    elif isinstance(raw_val, str):
        items = split_tags(raw_val)
    else:
        return None, api_error(
            "VALIDATION_ERROR",
            f"{field_name} must be a string or list of strings.",
            details={"field": field_name},
        )
    joined = ", ".join(items)
    if len(joined) > 500:
        return None, api_error(
            "VALIDATION_ERROR",
            f"{field_name} exceeds maximum length of 500 characters.",
            details={"field": field_name, "max_length": 500},
        )
    return joined, None


def _merge_tags(existing_raw: str, *, add_raw=None, remove_raw=None, set_raw=None):
    if set_raw is not None:
        return _normalize_tags_input(set_raw, field_name="set_tags")
    current = split_tags(existing_raw or "")
    current_map = {t.casefold(): t for t in current}
    order = [t.casefold() for t in current]
    if remove_raw is not None:
        rem_norm, err = _normalize_tags_input(remove_raw, field_name="remove_tags")
        if err is not None:
            return None, err
        rem_keys = {t.casefold() for t in split_tags(rem_norm)}
        order = [k for k in order if k not in rem_keys]
        for k in rem_keys:
            current_map.pop(k, None)
    if add_raw is not None:
        add_norm, err = _normalize_tags_input(add_raw, field_name="add_tags")
        if err is not None:
            return None, err
        for tag in split_tags(add_norm):
            key = tag.casefold()
            if key not in current_map:
                current_map[key] = tag
                order.append(key)
    joined = ", ".join(current_map[k] for k in order)
    if len(joined) > 500:
        return None, api_error(
            "VALIDATION_ERROR",
            "Resulting tags exceed maximum length of 500 characters.",
            details={"field": "tags", "max_length": 500},
        )
    return joined, None


def _parse_publication_dict(raw_pub: dict, *, existing_pub: PublicationMetadata | None = None):
    if not isinstance(raw_pub, dict):
        return None, api_error(
            "VALIDATION_ERROR",
            "publication must be an object.",
            details={"field": "publication"},
        )
    url_validator = forms.URLField(required=False, max_length=500, assume_scheme="https")
    values = {
        "bibtex_raw": existing_pub.bibtex_raw if existing_pub else "",
        "authors": existing_pub.authors if existing_pub else "",
        "author_role": existing_pub.author_role if existing_pub else "",
        "corresponding_authors": existing_pub.corresponding_authors if existing_pub else "",
        "publication_date": existing_pub.publication_date if existing_pub else None,
        "publication_year": existing_pub.publication_year if existing_pub else None,
        "publication_month": existing_pub.publication_month if existing_pub else None,
        "journal": existing_pub.journal if existing_pub else None,
        "journal_name": existing_pub.journal_name if existing_pub else "",
        "volume": existing_pub.volume if existing_pub else "",
        "issue": existing_pub.issue if existing_pub else "",
        "pages": existing_pub.pages if existing_pub else "",
        "doi": existing_pub.doi if existing_pub else "",
        "url": existing_pub.url if existing_pub else "",
    }
    str_limits = {
        "bibtex_raw": None,
        "authors": None,
        "corresponding_authors": 500,
        "journal_name": 255,
        "volume": 80,
        "issue": 80,
        "pages": 120,
        "doi": 255,
    }
    for key, max_len in str_limits.items():
        if key in raw_pub:
            val = raw_pub[key]
            if val is None:
                values[key] = ""
            elif not isinstance(val, str):
                return None, api_error(
                    "VALIDATION_ERROR",
                    f"publication.{key} must be a string.",
                    details={"field": f"publication.{key}"},
                )
            else:
                cleaned = val.strip()
                if max_len is not None and len(cleaned) > max_len:
                    return None, api_error(
                        "VALIDATION_ERROR",
                        f"publication.{key} exceeds {max_len} characters.",
                        details={"field": f"publication.{key}", "max_length": max_len},
                    )
                values[key] = cleaned

    if "author_role" in raw_pub:
        raw_role = raw_pub["author_role"]
        if raw_role in (None, ""):
            values["author_role"] = ""
        elif not isinstance(raw_role, str) or raw_role.strip() not in set(PublicationMetadata.AuthorRole.values):
            return None, api_error(
                "VALIDATION_ERROR",
                "Invalid publication.author_role value.",
                details={
                    "field": "publication.author_role",
                    "allowed_values": ["", *PublicationMetadata.AuthorRole.values],
                },
            )
        else:
            values["author_role"] = raw_role.strip()

    if "journal_id" in raw_pub:
        jid = raw_pub["journal_id"]
        if jid is None or jid == "":
            values["journal"] = None
            if "journal_name" not in raw_pub:
                values["journal_name"] = ""
        else:
            parsed_jid, err = _parse_int_value(jid, field_name="publication.journal_id")
            if err is not None:
                return None, err
            journal = Journal.objects.filter(pk=parsed_jid, is_active=True).first()
            if journal is None:
                return None, api_error(
                    "VALIDATION_ERROR",
                    "Selected journal does not exist or is inactive.",
                    details={"field": "publication.journal_id"},
                )
            values["journal"] = journal
            if "journal_name" not in raw_pub or not values["journal_name"]:
                values["journal_name"] = journal.name
    elif "journal_name" in raw_pub:
        values["journal"] = None

    if "publication_date" in raw_pub:
        raw_d = raw_pub["publication_date"]
        if raw_d in (None, ""):
            values["publication_date"] = None
        elif not isinstance(raw_d, str):
            return None, api_error(
                "VALIDATION_ERROR",
                "publication.publication_date must be YYYY-MM-DD.",
                details={"field": "publication.publication_date"},
            )
        else:
            parsed_d = parse_safe_date(raw_d)
            if parsed_d is None:
                return None, api_error(
                    "VALIDATION_ERROR",
                    "publication.publication_date must be YYYY-MM-DD.",
                    details={"field": "publication.publication_date"},
                )
            values["publication_date"] = parsed_d

    if "publication_year" in raw_pub:
        raw_y = raw_pub["publication_year"]
        if raw_y in (None, ""):
            values["publication_year"] = None
        else:
            parsed_y, err = _parse_int_value(
                raw_y, field_name="publication.publication_year", min_value=1500, max_value=2200
            )
            if err is not None:
                return None, err
            values["publication_year"] = parsed_y

    if "publication_month" in raw_pub:
        raw_m = raw_pub["publication_month"]
        if raw_m in (None, ""):
            values["publication_month"] = None
        else:
            parsed_m, err = _parse_int_value(
                raw_m, field_name="publication.publication_month", min_value=1, max_value=12
            )
            if err is not None:
                return None, err
            values["publication_month"] = parsed_m

    if "url" in raw_pub:
        raw_u = raw_pub["url"]
        if raw_u in (None, ""):
            values["url"] = ""
        elif not isinstance(raw_u, str):
            return None, api_error(
                "VALIDATION_ERROR",
                "publication.url must be a string.",
                details={"field": "publication.url"},
            )
        else:
            try:
                values["url"] = url_validator.clean(raw_u.strip())
            except forms.ValidationError:
                return None, api_error(
                    "VALIDATION_ERROR",
                    "Invalid publication URL.",
                    details={"field": "publication.url"},
                )
    return values, None


__all__ = [
    "_MAX_ANNOTATION_LEN",
    "_MAX_BATCH_ITEMS",
    "_MAX_BIB_BYTES",
    "_MAX_FOLDER_DEPTH",
    "_MAX_FOLDER_PATH_LEN",
    "_SHA256_RE",
    "_UNSET",
    "_folder_depth_and_path",
    "_merge_tags",
    "_normalize_tags_input",
    "_parse_int_list",
    "_parse_int_value",
    "_parse_multipart_int_list",
    "_parse_publication_dict",
    "_pkg_attr",
    "_subtree_max_depth_and_path",
    "_user_access_sets",
]
