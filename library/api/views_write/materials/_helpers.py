import sys

from django.core.exceptions import ValidationError

from ....services.material_ops import normalize_version_notes
from ....views._helpers import _call_save_publication
from ....views.uploads import _ORIG_SAVE_PUBLICATION, _save_publication
from ...auth import api_error
from .._common import _pkg_attr


def _mat_pkg_attr(name: str, default=None):
    mat_pkg = sys.modules.get("library.api.views_write.materials")
    if mat_pkg is not None and hasattr(mat_pkg, name):
        candidate = getattr(mat_pkg, name)
        if candidate is not default:
            return candidate
    return _pkg_attr(name, default)


def _call_api_save_publication(material, values):
    save_pub_fn = _mat_pkg_attr("_save_publication", _save_publication)
    orig_save_pub_fn = _mat_pkg_attr("_ORIG_SAVE_PUBLICATION", _ORIG_SAVE_PUBLICATION)
    if save_pub_fn is not _save_publication and save_pub_fn is not orig_save_pub_fn:
        return save_pub_fn(material, values)
    return _call_save_publication(material, values)


def _parse_optional_version_notes(raw_change_note, raw_version_label):
    try:
        return normalize_version_notes(raw_change_note, raw_version_label), None
    except ValidationError as exc:
        err_dict = exc.message_dict if hasattr(exc, "message_dict") else {}
        field = next(iter(err_dict), "change_note")
        msg = "; ".join(exc.messages)
        return None, api_error("VALIDATION_ERROR", msg, details={"field": field, "errors": err_dict})


def _enrich_version_dict(ver_dict: dict | None, version_obj) -> dict | None:
    if ver_dict is not None and version_obj is not None:
        ver_dict["change_note"] = version_obj.change_note or ""
        ver_dict["version_label"] = version_obj.version_label or ""
    return ver_dict


def _enrich_detail_payload(detail_payload: dict, material) -> dict:
    notes_by_id = {
        vid: (note or "", label or "")
        for vid, note, label in material.versions.values_list("pk", "change_note", "version_label")
    }
    cur_ver = detail_payload.get("current_version")
    if isinstance(cur_ver, dict):
        note, label = notes_by_id.get(cur_ver.get("id"), ("", ""))
        cur_ver["change_note"] = note
        cur_ver["version_label"] = label
    for ver_dict in detail_payload.get("versions") or ():
        if isinstance(ver_dict, dict):
            note, label = notes_by_id.get(ver_dict.get("id"), ("", ""))
            ver_dict["change_note"] = note
            ver_dict["version_label"] = label
    detail_payload["has_file"] = detail_payload.get("current_version_id") is not None
    detail_payload["status"] = cur_ver.get("status", "none") if isinstance(cur_ver, dict) else "none"
    detail_payload["lifecycle_status"] = material.lifecycle_status
    detail_payload["is_locked"] = bool(material.is_locked)
    return detail_payload
