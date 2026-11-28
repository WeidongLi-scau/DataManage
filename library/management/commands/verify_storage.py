import hashlib
import json
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from library.models import MaterialVersion


def _resolve_under(root: Path, rel_name: str) -> Path | None:
    if not rel_name or rel_name.startswith(("/", "\\")) or "\\" in rel_name:
        return None
    try:
        candidate = (root / rel_name).resolve()
    except (OSError, ValueError):
        return None
    if not candidate.is_relative_to(root):
        return None
    return candidate


def _file_sha256(path: Path, cache: dict[Path, tuple[bool, str | None]]) -> tuple[bool, str | None]:
    cached = cache.get(path)
    if cached is not None:
        return cached
    if not path.is_file():
        result = (False, None)
        cache[path] = result
        return result
    digest = hashlib.sha256()
    try:
        with path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
    except OSError:
        result = (False, None)
        cache[path] = result
        return result
    result = (True, digest.hexdigest())
    cache[path] = result
    return result


def _make_issue(version, status_label: str, issue_type: str, path_value: str, detail: str) -> dict:
    return {
        "version_id": version.pk,
        "material_id": version.material_id,
        "version_number": version.version_number,
        "status": status_label,
        "issue_type": issue_type,
        "path": path_value,
        "detail": detail,
    }


class Command(BaseCommand):
    help = "Verify disk file presence and SHA-256 integrity across MaterialVersion records."

    def add_arguments(self, parser):
        parser.add_argument(
            "--json",
            action="store_true",
            help="Emit machine-readable JSON verification report to stdout.",
        )
        parser.add_argument(
            "--strict",
            action="store_true",
            help="Fail with non-zero exit code on soft-deleted (recycle-bin) version issues too.",
        )

    def handle(self, *args, **options):
        as_json = bool(options["json"])
        strict = bool(options["strict"])
        media_root = Path(settings.MEDIA_ROOT).resolve()
        hash_cache: dict[Path, tuple[bool, str | None]] = {}

        checked_versions = 0
        active_versions = 0
        deleted_versions = 0
        active_issues = 0
        deleted_issues = 0
        issues: list[dict] = []

        versions_qs = (
            MaterialVersion.objects.select_related("material", "material__folder", "stored_file")
            .defer("extracted_text")
            .order_by("pk")
        )
        for version in versions_qs.iterator(chunk_size=100):
            checked_versions += 1
            is_active = version.material.deleted_at is None and (
                version.material.folder_id is None or version.material.folder.deleted_at is None
            )
            status_label = "active" if is_active else "deleted"
            if is_active:
                active_versions += 1
            else:
                deleted_versions += 1

            version_issues: list[dict] = []

            sf_name = version.stored_file.file.name if (version.stored_file_id and version.stored_file.file) else ""
            orig_name = version.original_file.name if version.original_file else ""
            if sf_name and orig_name and sf_name != orig_name:
                version_issues.append(
                    _make_issue(
                        version,
                        status_label,
                        "stored_file_mismatch",
                        orig_name,
                        f"stored_file.file ({sf_name}) != original_file ({orig_name})",
                    )
                )

            target_rel = sf_name or orig_name
            if not target_rel:
                version_issues.append(
                    _make_issue(
                        version,
                        status_label,
                        "missing_file",
                        "",
                        "MaterialVersion has neither stored_file.file nor original_file.",
                    )
                )
            else:
                resolved_blob = _resolve_under(media_root, target_rel)
                if resolved_blob is None:
                    version_issues.append(
                        _make_issue(
                            version,
                            status_label,
                            "missing_file",
                            target_rel,
                            "Unsafe or invalid path outside MEDIA_ROOT.",
                        )
                    )
                else:
                    exists, actual_sha256 = _file_sha256(resolved_blob, hash_cache)
                    if not exists or actual_sha256 is None:
                        version_issues.append(
                            _make_issue(
                                version,
                                status_label,
                                "missing_file",
                                target_rel,
                                "Blob file does not exist on disk.",
                            )
                        )
                    else:
                        if (
                            version.sha256
                            and version.stored_file_id
                            and version.stored_file.sha256
                            and version.sha256 != version.stored_file.sha256
                        ):
                            version_issues.append(
                                _make_issue(
                                    version,
                                    status_label,
                                    "sha256_metadata_mismatch",
                                    target_rel,
                                    (
                                        f"version.sha256 ({version.sha256}) != "
                                        f"stored_file.sha256 ({version.stored_file.sha256})"
                                    ),
                                )
                            )
                        expected_sha = (version.stored_file.sha256 if version.stored_file_id else "") or version.sha256
                        if expected_sha and actual_sha256 != expected_sha:
                            version_issues.append(
                                _make_issue(
                                    version,
                                    status_label,
                                    "sha256_mismatch",
                                    target_rel,
                                    f"expected {expected_sha}, got {actual_sha256}",
                                )
                            )

            preview_rel = version.preview_file.name if version.preview_file else ""
            if preview_rel:
                resolved_preview = _resolve_under(media_root, preview_rel)
                if resolved_preview is None or not resolved_preview.is_file():
                    version_issues.append(
                        _make_issue(
                            version,
                            status_label,
                            "missing_preview",
                            preview_rel,
                            "Referenced preview_file is missing on disk.",
                        )
                    )

            if version_issues:
                issues.extend(version_issues)
                if is_active:
                    active_issues += len(version_issues)
                else:
                    deleted_issues += len(version_issues)

        total_issues = len(issues)
        failed = active_issues > 0 or (strict and total_issues > 0)
        report = {
            "ok": not failed,
            "strict": strict,
            "checked_versions": checked_versions,
            "active_versions": active_versions,
            "deleted_versions": deleted_versions,
            "active_issues": active_issues,
            "deleted_issues": deleted_issues,
            "total_issues": total_issues,
            "issues": issues,
        }

        if as_json:
            self.stdout.write(json.dumps(report, ensure_ascii=False, indent=2))
        else:
            lines = [
                (
                    f"verify_storage: checked={checked_versions} "
                    f"(active={active_versions}, deleted={deleted_versions}), "
                    f"active_issues={active_issues}, deleted_issues={deleted_issues}"
                )
            ]
            for issue in issues:
                lines.append(
                    f"  [{issue['status']}] version={issue['version_id']} material={issue['material_id']} "
                    f"type={issue['issue_type']} path={issue['path'] or '-'} :: {issue['detail']}"
                )
            style_fn = self.style.ERROR if failed else self.style.SUCCESS
            self.stdout.write(style_fn("\n".join(lines)))

        if failed:
            raise CommandError(
                f"Storage verification failed: {active_issues} active issue(s), {deleted_issues} deleted issue(s)."
            )
