"""Opt-in saved search delivery. No outbound webhooks or material titles in notices."""

from datetime import timedelta
import logging

from django.db import transaction
from django.db.models import BigIntegerField, Exists, OuterRef, Q, Value
from django.db.models.functions import Coalesce
from django.http import QueryDict
from django.urls import reverse
from django.utils import timezone

from library.models import FilterSubscription, Folder, Notification, SavedFilter, SubscriptionHit
from library.permissions import accessible_collections, accessible_groups

from .material_query import (
    apply_material_queryset_filters,
    build_publication_queryset,
    normalize_cas_partition,
    normalize_ccf_rank,
    parse_optional_bool_param,
    parse_tag_filter_values,
    parse_year_bound,
)
from .search.lexical import search_materials
from .validation import parse_ascii_int, parse_safe_date

logger = logging.getLogger(__name__)


def matches(saved):
    user = saved.user
    params = QueryDict(saved.query_string)
    if saved.scope == SavedFilter.Scope.PUBLICATIONS:
        return build_publication_queryset(user, params, search_fn=_local_search)
    qs = _local_search(user, params.get("q", "")[:200])
    if saved.scope != SavedFilter.Scope.HOME:
        return qs.none()
    options = {}
    for key in ("category", "group", "folder", "collection", "uploader"):
        if raw := params.get(key):
            value = parse_ascii_int(raw, min_value=1)
            if not value:
                return qs.none()
            options[key + "_pk"] = value
    if "group_pk" in options and not accessible_groups(user).filter(pk=options["group_pk"]).exists():
        return qs.none()
    if "collection_pk" in options and not accessible_collections(user).filter(pk=options["collection_pk"]).exists():
        return qs.none()
    if (
        "folder_pk" in options
        and not Folder.objects.filter(
            group__in=accessible_groups(user), pk=options["folder_pk"], deleted_at=None
        ).exists()
    ):
        return qs.none()
    for key in ("record_type", "lifecycle_status", "legal_status", "project_stage", "degree_level", "semester"):
        options[key] = params.get(key, "")
    for key in ("author", "author_role", "journal", "volume", "issue", "doi", "status", "starred"):
        options[key + "_filter"] = params.get(key, "")
    for key, target in (
        ("after", "uploaded_after"),
        ("before", "uploaded_before"),
        ("document_after", "document_after"),
        ("document_before", "document_before"),
    ):
        options[target] = parse_safe_date(params.get(key))
        if params.get(key) and options[target] is None:
            return qs.none()
    options["starred_filter"] = parse_optional_bool_param(params.get("starred"))
    return apply_material_queryset_filters(
        qs,
        user=user,
        **options,
        raw_ext=params.get("type", params.get("ext", "")).lstrip(".").lower(),
        recursive=parse_optional_bool_param(params.get("recursive")) is not False,
        year_int=parse_ascii_int(params.get("year"), min_value=1, max_value=9999),
        year_from=parse_year_bound(params.get("year_from")),
        year_to=parse_year_bound(params.get("year_to"), field_name="year_to"),
        cas_partition=normalize_cas_partition(params.get("cas_partition", ""), allow_unclassified=True)[0],
        ccf_rank=normalize_ccf_rank(params.get("ccf_rank", ""), allow_unclassified=True),
        tag_filters=parse_tag_filter_values(params.getlist("tag") + params.getlist("tags")),
        has_file=parse_optional_bool_param(params.get("has_file")),
    )


def _local_search(user, query, **kwargs):
    return search_materials(user, query, database_only=True)


def dispatch_subscriptions(*, now=None, dry_run=False):
    now = now or timezone.now()
    due = FilterSubscription.objects.filter(next_run__lte=now, saved_filter__user__is_active=True)
    created = 0
    for pk in due.values_list("pk", flat=True).iterator():
        try:
            with transaction.atomic():
                sub = due.select_for_update(of=("self",)).select_related("saved_filter__user").filter(pk=pk).first()
                if not sub:
                    continue
                saved = sub.saved_filter
                # A late text extraction can make an earlier version match for the first time.
                prior = SubscriptionHit.objects.filter(
                    subscription=sub,
                    material_id=OuterRef("pk"),
                    version_key=Coalesce(OuterRef("current_version_id"), Value(0), output_field=BigIntegerField()),
                )
                changed = (
                    matches(saved)
                    .filter(
                        Q(created_at__gt=sub.started_at, created_at__lte=now)
                        | Q(current_version__created_at__gt=sub.started_at, current_version__created_at__lte=now)
                    )
                    .exclude(Exists(prior))
                )
                batch = list(changed.order_by("pk").values_list("pk", "current_version_id").distinct()[:500])
                if batch and not dry_run:
                    hits = SubscriptionHit.objects.bulk_create(
                        [
                            SubscriptionHit(subscription=sub, material_id=mid, version_key=vid or 0, delivered_at=now)
                            for mid, vid in batch
                        ]
                    )
                    Notification.objects.create(
                        recipient=saved.user,
                        kind="subscription",
                        title="订阅检索有新资料或新版本",
                        body=saved.name,
                        link_url=reverse("research_updates", args=[saved.pk]) + f"?batch={hits[0].pk}",
                        dedup_key=f"subscription:{sub.pk}:{sub.last_run.isoformat()}",
                    )
                    created += 1
                if not dry_run:
                    sub.last_run = now
                    sub.next_run = now + timedelta(days=7 if sub.weekly else 1)
                    sub.save(update_fields=["last_run", "next_run"])
        except (ValueError, LookupError):
            logger.warning("Invalid or unavailable saved filter for subscription %s", pk)
        except Exception as exc:
            # The atomic block has rolled back. Keep this subscription due for retry.
            logger.error("Subscription %s deferred after %s", pk, type(exc).__name__)
    return created
