from datetime import datetime, time, timedelta
import ipaddress
import logging
import re
import shutil
from pathlib import Path

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import authenticate, login, logout, update_session_auth_hash
from django.contrib.auth.decorators import login_required
from django.contrib.auth.forms import PasswordChangeForm
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.db import connections, transaction
from django.db.models import Case, F, OrderBy, Q, When
from django.http import FileResponse, Http404, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.dateparse import parse_date
from django.utils.http import content_disposition_header, url_has_allowed_host_and_scheme
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_POST
from PIL import Image

from .forms import LoginForm, MaterialMetadataForm, UploadMetadataForm
from .models import ArchiveGroup, AuditLog, Folder, Journal, Material, MaterialCategory, MaterialVersion, PublicationMetadata, UploadBatch, UploadBatchItem, UserAccountState
from .permissions import accessible_collections, accessible_groups, accessible_materials, can_manage_material
from .search import enqueue_index_versions, search_materials
from .services.uploads import clean_upload_filename, rollback_blob_cleanup
from .templatetags.library_extras import can_preview_version

logger = logging.getLogger(__name__)
_SAFE_EXTENSION_RE = re.compile(r"[a-z0-9][a-z0-9._+-]{0,19}")


def _parse_ascii_int(value):
    if value is None:
        return None
    text = value if isinstance(value, str) else str(value)
    if text and text.isascii() and text.isdigit():
        return int(text)
    return None


def _audit(request, action, obj=None, **details):
    AuditLog.objects.create(
        actor=request.user if request.user.is_authenticated else None,
        action=action,
        object_type=obj.__class__.__name__ if obj else "",
        object_id=str(obj.pk) if obj else "",
        details=details,
    )


def _group_queryset(user):
    return accessible_groups(user).order_by("name")


def _trusted_proxy_networks():
    networks = []
    for cidr in getattr(settings, "TRUSTED_PROXY_CIDRS", []):
        try:
            networks.append(ipaddress.ip_network(cidr, strict=False))
        except ValueError:
            logger.warning("Ignoring invalid TRUSTED_PROXY_CIDRS entry: %s", cidr)
    return networks


def _parse_ip(raw_value):
    try:
        return ipaddress.ip_address((raw_value or "").strip())
    except ValueError:
        return None


def _get_client_ip(request):
    remote_raw = (request.META.get("REMOTE_ADDR") or "").strip()
    remote_ip = _parse_ip(remote_raw)
    trusted_networks = _trusted_proxy_networks()
    if not remote_ip or not trusted_networks or not any(remote_ip in net for net in trusted_networks):
        return str(remote_ip) if remote_ip else remote_raw

    forwarded_for = request.META.get("HTTP_X_FORWARDED_FOR", "")
    if forwarded_for:
        for candidate_raw in reversed([part.strip() for part in forwarded_for.split(",") if part.strip()]):
            candidate_ip = _parse_ip(candidate_raw)
            if candidate_ip and not any(candidate_ip in net for net in trusted_networks):
                return str(candidate_ip)

    real_ip = _parse_ip(request.META.get("HTTP_X_REAL_IP", ""))
    if real_ip and not any(real_ip in net for net in trusted_networks):
        return str(real_ip)
    if real_ip:
        return str(real_ip)
    return str(remote_ip)


def _is_login_throttled(username, client_ip):
    window_seconds = getattr(settings, "LOGIN_THROTTLE_WINDOW_SECONDS", 300)
    user_limit = getattr(settings, "LOGIN_THROTTLE_LIMIT", 5)
    ip_limit = getattr(settings, "LOGIN_THROTTLE_IP_LIMIT", 20)
    if window_seconds <= 0 or (user_limit <= 0 and ip_limit <= 0):
        return False

    cutoff = timezone.now() - timedelta(seconds=window_seconds)
    if ip_limit > 0:
        ip_failures = AuditLog.objects.filter(
            action="login.failure",
            created_at__gte=cutoff,
            details__remote_ip=client_ip,
        ).count()
        if ip_failures >= ip_limit:
            return True

    raw_username = (username or "").strip()
    user_key = raw_username.casefold()
    if user_limit > 0 and user_key:
        entries = (
            AuditLog.objects.filter(created_at__gte=cutoff)
            .filter(
                Q(action="login.failure", details__remote_ip=client_ip)
                | Q(action="login.success", actor__username__iexact=raw_username)
            )
            .select_related("actor")
            .order_by("-created_at", "-pk")
        )
        consecutive_user_failures = 0
        for entry in entries:
            if entry.action == "login.success":
                if entry.actor_id and entry.actor.username.casefold() == user_key:
                    break
                continue
            details = entry.details or {}
            if (
                (details.get("username") or "").strip().casefold() == user_key
                and details.get("remote_ip") == client_ip
            ):
                consecutive_user_failures += 1
                if consecutive_user_failures >= user_limit:
                    return True
    return False


@never_cache
def login_view(request):
    if request.user.is_authenticated:
        return redirect("home")
    form = LoginForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        client_ip = _get_client_ip(request)
        username = form.cleaned_data["username"].strip()
        if _is_login_throttled(username, client_ip):
            form.add_error(None, "登录尝试过于频繁，请 5 分钟后再试。")
            return render(request, "library/login.html", {"form": form}, status=429)
        user = authenticate(
            request,
            username=form.cleaned_data["username"],
            password=form.cleaned_data["password"],
        )
        if user is not None and user.is_active:
            account_state, _ = UserAccountState.objects.get_or_create(user=user, defaults={"must_change_password": user.last_login is None})
            login(request, user)
            AuditLog.objects.create(actor=user, action="login.success", details={"remote_ip": client_ip})
            if account_state.must_change_password:
                request.session["must_change_password"] = True
                return redirect("first_password_change")
            target = request.POST.get("next") or request.GET.get("next", "")
            if url_has_allowed_host_and_scheme(target, {request.get_host()}, require_https=request.is_secure()):
                return redirect(target)
            return redirect("home")
        AuditLog.objects.create(
            action="login.failure",
            details={
                "username": username,
                "remote_ip": client_ip,
            },
        )
        form.add_error(None, "用户名或密码不正确，或账户已停用。")
    return render(request, "library/login.html", {"form": form})


@login_required
@never_cache
def first_password_change(request):
    if not request.session.get("must_change_password") and not UserAccountState.objects.filter(user=request.user, must_change_password=True).exists():
        return redirect("home")
    form = PasswordChangeForm(request.user, request.POST or None)
    if request.method == "POST" and form.is_valid():
        with transaction.atomic():
            user = form.save()
            UserAccountState.objects.update_or_create(user=user, defaults={"must_change_password": False})
        update_session_auth_hash(request, user)
        request.session.pop("must_change_password", None)
        _audit(request, "account.initial_password.changed")
        messages.success(request, "密码已更新。")
        return redirect("home")
    return render(request, "library/password_change.html", {"form": form, "must_change_password": True})


@login_required
@require_POST
def logout_view(request):
    _audit(request, "logout")
    logout(request)
    return redirect("login")


@login_required
def home(request):
    from .services.folders import folder_choices

    allowed_groups = list(_group_queryset(request.user))
    allowed_group_ids = [group.pk for group in allowed_groups]
    folder_options = folder_choices(request.user)
    folder_map = {folder.pk: folder for folder in folder_options}
    folder_path_map = {folder.pk: f"{folder.group.name} / {folder.display_path}" for folder in folder_options}

    query = request.GET.get("q", "").strip()[:200]
    extension = request.GET.get("type", "").strip().lower().lstrip(".")
    category = request.GET.get("category", "").strip()[:120]
    group_id = request.GET.get("group", "").strip()
    folder_id = request.GET.get("folder", "").strip()
    category_pk = _parse_ascii_int(category)
    group_pk = _parse_ascii_int(group_id)
    folder_pk = _parse_ascii_int(folder_id)
    selected_folder = None
    folder_error = ""
    folder_ids = set()
    if folder_id:
        if folder_pk is not None:
            candidate_folder = folder_map.get(folder_pk)
            if candidate_folder and (group_pk is None or candidate_folder.group_id == group_pk):
                selected_folder = candidate_folder
        if selected_folder:
            children_map = {}
            for folder in folder_options:
                children_map.setdefault(folder.parent_id, []).append(folder.pk)
            pending = [selected_folder.pk]
            while pending:
                pk = pending.pop()
                if pk in folder_ids:
                    continue
                folder_ids.add(pk)
                pending.extend(children_map.get(pk, []))
        else:
            folder_error = "所选文件夹不属于当前项目或已不可访问，请重新选择。"

    uploader_id = request.GET.get("uploader", "").strip()
    uploaded_after = parse_date(request.GET.get("after", ""))
    uploaded_before = parse_date(request.GET.get("before", ""))
    document_after = parse_date(request.GET.get("document_after", ""))
    document_before = parse_date(request.GET.get("document_before", ""))
    collection_id = request.GET.get("collection", "").strip()
    record_type = request.GET.get("record_type", "").strip()
    author_filter = request.GET.get("author", "").strip()[:200]
    journal_filter = request.GET.get("journal", "").strip()[:200]
    year_filter = request.GET.get("year", "").strip()[:4]
    uploader_pk = _parse_ascii_int(uploader_id)
    collection_pk = _parse_ascii_int(collection_id)
    year_int = _parse_ascii_int(year_filter)
    volume_filter = request.GET.get("volume", "").strip()[:80]
    issue_filter = request.GET.get("issue", "").strip()[:80]
    doi_filter = request.GET.get("doi", "").strip()[:255]
    sort = request.GET.get("sort", "-created_at")
    filters = ("-created_at", "created_at", "-document_date", "document_date")

    meili_filters = []
    if folder_id and selected_folder:
        meili_filters.append(f"folder_id IN [{','.join(str(fid) for fid in sorted(folder_ids))}]")
    if extension and _SAFE_EXTENSION_RE.fullmatch(extension):
        meili_filters.append(f'extension = ".{extension}"')
    if category_pk is not None:
        meili_filters.append(f"category_id = {category_pk}")
    if group_pk is not None:
        meili_filters.append(f"group_ids = {group_pk}")
    if uploader_pk is not None:
        meili_filters.append(f"uploaded_by_id = {uploader_pk}")
    if uploaded_after:
        start_ts = int(timezone.make_aware(datetime.combine(uploaded_after, time.min)).timestamp())
        meili_filters.append(f"uploaded_at >= {start_ts}")
    if uploaded_before:
        end_ts = int(timezone.make_aware(datetime.combine(uploaded_before, time.max)).timestamp())
        meili_filters.append(f"uploaded_at <= {end_ts}")
    if collection_pk is not None:
        meili_filters.append(f"collection_ids = {collection_pk}")
    if record_type in dict(Material.RecordType.choices):
        meili_filters.append(f'record_type = "{record_type}"')
    if document_after:
        meili_filters.append(f'document_date >= "{document_after.isoformat()}"')
    if document_before:
        meili_filters.append(f'document_date <= "{document_before.isoformat()}"')
    if year_int is not None:
        meili_filters.append(f'record_type = "{Material.RecordType.PUBLICATION}" AND publication_year = {year_int}')

    meili_sort = None
    if sort in filters:
        if sort == "-created_at":
            meili_sort = ["uploaded_at:desc"]
        elif sort == "created_at":
            meili_sort = ["uploaded_at:asc"]
        elif sort == "-document_date":
            meili_sort = ["document_date:desc", "uploaded_at:desc"]
        elif sort == "document_date":
            meili_sort = ["document_date:asc", "uploaded_at:desc"]

    if folder_id and not selected_folder:
        results = accessible_materials(request.user, allowed_group_ids=allowed_group_ids).none()
    elif query:
        results = search_materials(request.user, query, meili_filters=meili_filters, meili_sort=meili_sort)
    else:
        results = search_materials(request.user, query)
        if folder_id:
            results = results.filter(folder_id__in=folder_ids)

    def item_document_date(item):
        if item.record_type == Material.RecordType.PUBLICATION:
            if hasattr(item, "publication"):
                return item.publication.publication_date
            return None
        return item.document_date

    if isinstance(results, list):
        if folder_id:
            results = [item for item in results if item.folder_id in folder_ids]
        if extension:
            results = [item for item in results if item.extension.lstrip(".").lower() == extension]
        if category_pk is not None:
            results = [item for item in results if item.category_id == category_pk]
        if group_pk is not None:
            results = [item for item in results if any(g.pk == group_pk for g in item.groups.all())]
        if uploader_pk is not None:
            results = [item for item in results if item.uploaded_by_id == uploader_pk]
        if uploaded_after:
            results = [item for item in results if timezone.localdate(item.created_at) >= uploaded_after]
        if uploaded_before:
            results = [item for item in results if timezone.localdate(item.created_at) <= uploaded_before]
        if collection_pk is not None:
            results = [item for item in results if any(c.pk == collection_pk for c in item.collections.all())]
        if record_type in dict(Material.RecordType.choices):
            results = [item for item in results if item.record_type == record_type]
        if document_after:
            results = [item for item in results if item_document_date(item) and item_document_date(item) >= document_after]
        if document_before:
            results = [item for item in results if item_document_date(item) and item_document_date(item) <= document_before]
        if author_filter:
            results = [item for item in results if item.record_type == Material.RecordType.PUBLICATION and hasattr(item, "publication") and author_filter.casefold() in item.publication.authors.casefold()]
        if journal_filter:
            results = [item for item in results if item.record_type == Material.RecordType.PUBLICATION and hasattr(item, "publication") and journal_filter.casefold() in item.publication.displayed_journal.casefold()]
        if year_int is not None:
            results = [
                item
                for item in results
                if item.record_type == Material.RecordType.PUBLICATION
                and hasattr(item, "publication")
                and (
                    item.publication.publication_year == year_int
                    or (item.publication.publication_date and item.publication.publication_date.year == year_int)
                )
            ]
        if volume_filter:
            results = [item for item in results if item.record_type == Material.RecordType.PUBLICATION and hasattr(item, "publication") and volume_filter.casefold() in item.publication.volume.casefold()]
        if issue_filter:
            results = [item for item in results if item.record_type == Material.RecordType.PUBLICATION and hasattr(item, "publication") and issue_filter.casefold() in item.publication.issue.casefold()]
        if doi_filter:
            results = [item for item in results if item.record_type == Material.RecordType.PUBLICATION and hasattr(item, "publication") and doi_filter.casefold() in item.publication.doi.casefold()]
        if sort in filters:
            reverse = sort.startswith("-")
            sort_field = sort.lstrip("-")
            if sort_field == "document_date":
                dated = [item for item in results if item_document_date(item) is not None]
                undated = [item for item in results if item_document_date(item) is None]
                dated.sort(key=lambda item: (item_document_date(item), item.created_at), reverse=reverse)
                undated.sort(key=lambda item: item.created_at, reverse=True)
                results = dated + undated
            else:
                results.sort(key=lambda item: getattr(item, sort_field), reverse=reverse)
    else:
        if folder_id:
            results = results.filter(folder_id__in=folder_ids)
        if extension:
            results = results.filter(current_version__extension__iexact=f".{extension}")
        if category_pk is not None:
            results = results.filter(category_id=category_pk)
        if group_pk is not None:
            results = results.filter(groups__id=group_pk)
        if uploader_pk is not None:
            results = results.filter(uploaded_by_id=uploader_pk)
        if uploaded_after:
            results = results.filter(created_at__date__gte=uploaded_after)
        if uploaded_before:
            results = results.filter(created_at__date__lte=uploaded_before)
        if collection_pk is not None:
            results = results.filter(collections__id=collection_pk)
        if record_type in dict(Material.RecordType.choices):
            results = results.filter(record_type=record_type)
        if document_after:
            results = results.filter(
                Q(record_type=Material.RecordType.MATERIAL, document_date__gte=document_after)
                | Q(record_type=Material.RecordType.PUBLICATION, publication__publication_date__gte=document_after)
            )
        if document_before:
            results = results.filter(
                Q(record_type=Material.RecordType.MATERIAL, document_date__lte=document_before)
                | Q(record_type=Material.RecordType.PUBLICATION, publication__publication_date__lte=document_before)
            )
        if author_filter:
            results = results.filter(record_type=Material.RecordType.PUBLICATION, publication__authors__icontains=author_filter)
        if journal_filter:
            results = results.filter(
                Q(record_type=Material.RecordType.PUBLICATION)
                & (Q(publication__journal_name__icontains=journal_filter) | Q(publication__journal__name__icontains=journal_filter))
            )
        if year_int is not None:
            results = results.filter(
                Q(record_type=Material.RecordType.PUBLICATION)
                & (Q(publication__publication_year=year_int) | Q(publication__publication_date__year=year_int))
            )
        if volume_filter:
            results = results.filter(record_type=Material.RecordType.PUBLICATION, publication__volume__icontains=volume_filter)
        if issue_filter:
            results = results.filter(record_type=Material.RecordType.PUBLICATION, publication__issue__icontains=issue_filter)
        if doi_filter:
            results = results.filter(record_type=Material.RecordType.PUBLICATION, publication__doi__icontains=doi_filter)
        if sort in filters:
            if sort.lstrip("-") == "document_date":
                effective_expr = Case(
                    When(record_type=Material.RecordType.PUBLICATION, then=F("publication__publication_date")),
                    default=F("document_date"),
                )
                results = results.annotate(effective_date=effective_expr).order_by(
                    OrderBy(F("effective_date"), descending=sort.startswith("-"), nulls_last=True),
                    "-created_at",
                )
            else:
                results = results.order_by(sort)
        results = (
            results.select_related("folder", "folder__group", "category", "publication", "publication__journal")
            .prefetch_related("collections")
            .distinct()
        )

    paginator = Paginator(results, 20)
    page_obj = paginator.get_page(request.GET.get("page"))
    pagination_params = request.GET.copy()
    pagination_params.pop("page", None)
    base_materials = accessible_materials(request.user, allowed_group_ids=allowed_group_ids)
    context = {
        "page_obj": page_obj,
        "has_filters": any(request.GET.get(key) for key in ("q", "type", "category", "group", "folder", "uploader", "after", "before", "document_after", "document_before", "collection", "record_type", "author", "journal", "year", "volume", "issue", "doi")),
        "query": query,
        "type_filter": extension,
        "category_filter": category,
        "group_filter": group_id,
        "folder_filter": folder_id,
        "folder_error": folder_error,
        "selected_folder": selected_folder,
        "folder_options": folder_options,
        "folder_path_map": folder_path_map,
        "allowed_group_ids": set(allowed_group_ids),
        "uploader_filter": uploader_id,
        "uploaded_after": request.GET.get("after", ""),
        "uploaded_before": request.GET.get("before", ""),
        "document_after": request.GET.get("document_after", ""),
        "document_before": request.GET.get("document_before", ""),
        "collection_filter": collection_id,
        "record_type_filter": record_type,
        "sort_filter": sort,
        "author_filter": author_filter,
        "journal_filter": journal_filter,
        "year_filter": year_filter,
        "volume_filter": volume_filter,
        "issue_filter": issue_filter,
        "doi_filter": doi_filter,
        "pagination_query": pagination_params.urlencode(),
        "groups": allowed_groups,
        "collections": accessible_collections(request.user),
        "categories": MaterialCategory.objects.filter(is_active=True),
        "extensions": base_materials
        .filter(current_version__isnull=False)
        .exclude(current_version__extension="")
        .order_by()
        .values_list("current_version__extension", flat=True)
        .distinct(),
        "uploaders": base_materials
        .order_by("uploaded_by__username")
        .values("uploaded_by_id", "uploaded_by__username", "uploaded_by__first_name", "uploaded_by__last_name")
        .distinct(),
    }
    return render(request, "library/home.html", context)


@login_required
def upload(request):
    import json
    from .services.folders import can_create, folder_path, get_or_create_folder, resolve_upload_folder, upload_parts, visible_folders

    folder_id = request.POST.get("folder") if request.method == "POST" else request.GET.get("folder")
    folder_pk = _parse_ascii_int(folder_id)
    if folder_id and folder_pk is None:
        raise Http404
    selected_folder = get_object_or_404(visible_folders(request.user), pk=folder_pk) if folder_pk is not None else None
    if selected_folder and not can_create(request.user, selected_folder.group):
        raise Http404
    allowed_groups = _group_queryset(request.user)
    allowed_collections = accessible_collections(request.user).filter(groups__in=allowed_groups).distinct()
    form = UploadMetadataForm(
        request.POST if request.method == "POST" else None,
        group_queryset=allowed_groups,
        collection_queryset=allowed_collections,
    )
    if request.method == "GET":
        private_groups = list(allowed_groups.filter(is_public=False)[:2])
        if selected_folder:
            form.initial["groups"] = [selected_folder.group_id]
        elif len(private_groups) == 1:
            form.initial["groups"] = [private_groups[0].pk]
    if request.method == "POST":
        files = request.FILES.getlist("files") + request.FILES.getlist("directory_files")
        relative_paths = []
        form.is_valid()
        try:
            raw_paths = json.loads(request.POST.get("relative_paths", "[]"))
            if not isinstance(raw_paths, list) or (raw_paths and len(raw_paths) != len(files)) or any(not isinstance(path, str) for path in raw_paths):
                raise ValidationError("上传文件与目录路径数量不一致，请重新选择文件。")
            relative_paths = [upload_parts(path) for path in raw_paths] if raw_paths else [[] for _ in files]
            if any(parts and parts[-1] != clean_upload_filename(uploaded.name) for parts, uploaded in zip(relative_paths, files)):
                raise ValidationError("文件名与目录路径不一致，请重新选择文件。")
        except (ValueError, ValidationError) as exc:
            form.add_error(None, "；".join(exc.messages) if isinstance(exc, ValidationError) else "上传路径格式无效。")
        if not files:
            form.add_error(None, "请选择至少一个文件。")
        max_upload_files = getattr(settings, "MAX_UPLOAD_FILES", 500)
        if len(files) > max_upload_files:
            form.add_error(None, f"单次最多上传 {max_upload_files} 个文件，请分批上传。")
        parsed_file_dates = []
        for file_index in range(len(files)):
            raw_date = request.POST.get(f"file_{file_index}_document_date", "").strip()
            parsed_date = None
            if raw_date:
                try:
                    parsed_date = parse_date(raw_date)
                except ValueError:
                    parsed_date = None
                if parsed_date is None:
                    form.add_error(None, f"第 {file_index + 1} 个文件的资料日期格式无效（应为 YYYY-MM-DD）。")
            parsed_file_dates.append(parsed_date)
        if form.is_valid() and files and not form.errors:
            if not form.cleaned_data["groups"]:
                form.add_error("groups", "请至少选择一个可见分组。")
            selected_group_ids = set(form.cleaned_data["groups"].values_list("pk", flat=True))
            for collection in form.cleaned_data["collections"]:
                if not collection.groups.filter(pk__in=selected_group_ids).exists():
                    form.add_error("collections", f"资料集合“{collection.name}”与所选项目组不匹配。")
            oversized = [item.name for item in files if item.size > settings.MAX_UPLOAD_SIZE]
            if oversized:
                form.add_error(None, f"以下文件超过 100 MB 上限：{', '.join(oversized[:5])}")
            max_batch_size = getattr(settings, "MAX_BATCH_UPLOAD_SIZE", 1024 * 1024 * 1024)
            if sum(item.size for item in files) > max_batch_size:
                form.add_error(None, "本次批量上传总量超过 1 GB 上限，请分批上传。")
        if form.is_valid() and files and not form.errors:
            if selected_folder and set(form.cleaned_data["groups"].values_list("pk", flat=True)) != {selected_folder.group_id}:
                form.add_error("groups", "目录上传只能使用该目录所属项目的授权。")
            if selected_folder is None and not form.errors:
                primary = form.cleaned_data["groups"].order_by("is_public", "pk").first()
                selected_folder, _ = get_or_create_folder(primary, None, "待整理资料", request.user)
        if form.is_valid() and files and not form.errors:
            batch = UploadBatch.objects.create(created_by=request.user, title=f"批量上传 {timezone.localtime():%Y-%m-%d %H:%M}")
            failed_count = 0
            selected_group_ids = sorted(form.cleaned_data["groups"].values_list("pk", flat=True))
            shared_title = form.cleaned_data["title"].strip()
            for file_index, uploaded in enumerate(files):
                clean_name = clean_upload_filename(uploaded.name)
                prefix = f"file_{file_index}"
                file_category_id = request.POST.get(f"{prefix}_category", "")
                file_category_pk = _parse_ascii_int(file_category_id)
                file_category = MaterialCategory.objects.filter(pk=file_category_pk, is_active=True).first() if file_category_pk is not None else form.cleaned_data["category"]
                item_values = {
                    "title": (request.POST.get(f"{prefix}_title", "").strip() or shared_title or Path(clean_name).stem)[:255],
                    "description": request.POST.get(f"{prefix}_description", "").strip() or form.cleaned_data["description"],
                    "category": file_category,
                    "tags": (request.POST.get(f"{prefix}_tags", "").strip() or form.cleaned_data["tags"])[:500],
                    "record_type": form.cleaned_data["record_type"],
                    "document_date": parsed_file_dates[file_index] or form.cleaned_data["document_date"],
                    "journal": form.cleaned_data["journal"],
                    "journal_name": form.cleaned_data["journal_name"],
                    "authors": form.cleaned_data["authors"],
                    "publication_date": form.cleaned_data["publication_date"],
                    "publication_year": form.cleaned_data["publication_year"],
                    "publication_month": form.cleaned_data["publication_month"],
                    "bibtex_raw": form.cleaned_data["bibtex_raw"],
                    "volume": form.cleaned_data["volume"],
                    "issue": form.cleaned_data["issue"],
                    "pages": form.cleaned_data["pages"],
                    "doi": form.cleaned_data["doi"],
                    "url": form.cleaned_data["url"],
                }
                try:
                    with rollback_blob_cleanup(), transaction.atomic():
                        locked_groups = list(
                            ArchiveGroup.objects.select_for_update()
                            .filter(pk__in=selected_group_ids, is_active=True)
                            .order_by("pk")
                        )
                        if len(locked_groups) != len(selected_group_ids):
                            raise ValidationError("所选项目分组已停用或不可用。")
                        locked_folder = Folder.objects.select_for_update().filter(pk=selected_folder.pk, deleted_at__isnull=True).first()
                        if locked_folder is None:
                            raise ValidationError("目标文件夹已删除或不可用。")
                        target_folder = resolve_upload_folder(locked_folder, relative_paths[file_index], request.user)
                        material = Material.objects.create(
                            title=item_values["title"],
                            description=item_values["description"],
                            category=item_values["category"],
                            tags=item_values["tags"],
                            record_type=item_values["record_type"],
                            document_date=item_values["document_date"] if item_values["record_type"] == Material.RecordType.MATERIAL else None,
                            uploaded_by=request.user,
                            upload_batch=batch,
                            folder=target_folder,
                        )
                        material.groups.set(locked_groups)
                        material.collections.set(form.cleaned_data["collections"])
                        from .services.uploads import create_version

                        version = create_version(material=material, uploaded_file=uploaded, user=request.user, version_number=1)
                        material.current_version = version
                        material.save(update_fields=["current_version", "updated_at"])
                        if form.cleaned_data["record_type"] == Material.RecordType.PUBLICATION:
                            _save_publication(material, item_values)
                        UploadBatchItem.objects.create(batch=batch, material=material, original_name=version.original_name)
                        _audit(request, "material.upload", material, file_name=clean_name, size=uploaded.size, batch=batch.pk)
                        transaction.on_commit(lambda version_id=version.pk: _enqueue_processing(version_id))
                except Exception as exc:
                    logger.exception("Could not save uploaded file %s in batch %s", clean_name, batch.pk)
                    UploadBatchItem.objects.create(
                        batch=batch,
                        original_name=clean_name,
                        status=MaterialVersion.Status.FAILED,
                        error_message="资料记录创建失败；请检查文件后重试。",
                    )
                    _audit(request, "material.upload.failure", batch, file_name=clean_name, error=type(exc).__name__)
                    failed_count += 1
            success_count = len(files) - failed_count
            messages.success(request, f"批量上传已处理：{success_count} 个成功，{failed_count} 个失败。")
            return redirect("upload_batch_detail", batch_id=batch.pk)
    return render(request, "library/upload.html", {
        "form": form,
        "categories": MaterialCategory.objects.filter(is_active=True),
        "journals": Journal.objects.filter(is_active=True),
        "max_size_mb": settings.MAX_UPLOAD_SIZE // (1024 * 1024),
        "selected_folder": selected_folder,
        "folder_choices": [(f.pk, folder_path(f), f.group_id) for f in visible_folders(request.user)],
    })


def _enqueue_processing(version_id):
    if settings.DEV_SYNC_FILE_PROCESSING:
        from .tasks import process_version

        try:
            process_version(version_id)
        except Exception:
            logger.exception("Could not process material version %s synchronously", version_id)
            version = MaterialVersion.objects.get(pk=version_id)
            version.status = MaterialVersion.Status.FAILED
            version.error_message = "本地文件处理失败；原件已保存，可重试。"
            version.save(update_fields=["status", "error_message"])
            UploadBatchItem.objects.filter(material=version.material).update(status=version.status, error_message=version.error_message)
        return
    from django_rq import enqueue

    try:
        enqueue("library.tasks.process_version", version_id, job_timeout=600)
    except Exception:
        logger.exception("Could not enqueue material processing job %s", version_id)
        version = MaterialVersion.objects.get(pk=version_id)
        version.status = MaterialVersion.Status.FAILED
        version.error_message = "后台处理服务暂不可用；原文件已保存，可稍后重试。"
        version.save(update_fields=["status", "error_message"])
        if hasattr(version.material, "batch_item"):
            UploadBatchItem.objects.filter(material=version.material).update(status=version.status, error_message=version.error_message)
        from .search import index_version

        index_version(version)


def _save_publication(material, values):
    journal = values.get("journal")
    journal_name = values.get("journal_name", "").strip()
    if not journal and journal_name:
        normalized_name = " ".join(journal_name.split()).casefold()
        journal = Journal.objects.filter(Q(normalized_name=normalized_name) | Q(abbreviation__iexact=journal_name), is_active=True).first()
    if journal and not journal_name:
        journal_name = journal.name
    publication_date = values.get("publication_date")
    publication_year = values.get("publication_year") or (publication_date.year if publication_date else None)
    publication_month = values.get("publication_month") or (publication_date.month if publication_date else None)
    publication, _ = PublicationMetadata.objects.update_or_create(
        material=material,
        defaults={
            "bibtex_raw": values.get("bibtex_raw", ""),
            "authors": values.get("authors", ""),
            "publication_date": values.get("publication_date"),
            "publication_year": publication_date.year if publication_date else publication_year,
            "publication_month": publication_date.month if publication_date else publication_month,
            "journal": journal,
            "journal_name": journal_name,
            "volume": values.get("volume", ""),
            "issue": values.get("issue", ""),
            "pages": values.get("pages", ""),
            "doi": values.get("doi", ""),
            "url": values.get("url", ""),
        },
    )
    return publication


@login_required
@never_cache
def upload_batch_detail(request, batch_id):
    batch = get_object_or_404(UploadBatch.objects.prefetch_related("items__material"), pk=batch_id)
    if not (request.user.is_staff or request.user.is_superuser or batch.created_by_id == request.user.id):
        raise Http404
    return render(request, "library/upload_batch.html", {"batch": batch})


def _can_retry_version(user, material, version, *, now=None):
    if not can_manage_material(user, material):
        return False
    if version.status == MaterialVersion.Status.FAILED:
        return True
    if version.status in {MaterialVersion.Status.PENDING, MaterialVersion.Status.PROCESSING}:
        if user.is_staff or user.is_superuser:
            return True
        now = now or timezone.now()
        return version.created_at <= now - timedelta(minutes=10)
    return False


@login_required
@require_POST
def retry_processing(request, material_id, version_id):
    material = get_object_or_404(accessible_materials(request.user), pk=material_id)
    if not can_manage_material(request.user, material):
        raise Http404
    with transaction.atomic():
        if material.folder_id:
            Folder.objects.select_for_update().filter(pk=material.folder_id, deleted_at__isnull=True).first()
        locked = Material.objects.select_for_update().select_related("folder").filter(pk=material.pk, deleted_at__isnull=True).first()
        if (
            not locked
            or (locked.folder_id and locked.folder.deleted_at is not None)
            or not accessible_materials(request.user).filter(pk=locked.pk).exists()
            or not can_manage_material(request.user, locked)
        ):
            raise Http404
        version = get_object_or_404(MaterialVersion.objects.select_for_update(), pk=version_id, material=locked)
        if not _can_retry_version(request.user, locked, version):
            messages.info(request, "该版本不需要重新处理。")
        else:
            version.status = MaterialVersion.Status.PENDING
            version.error_message = ""
            version.save(update_fields=["status", "error_message"])
            if locked.current_version_id == version.pk:
                UploadBatchItem.objects.filter(material=locked).update(
                    status=MaterialVersion.Status.PENDING,
                    error_message="",
                )
            _audit(request, "material.processing.retry", locked, version=version.version_number)
            transaction.on_commit(lambda vid=version.pk: _enqueue_processing(vid))
            messages.success(request, "已重新提交文件处理任务。")
    return redirect("material_detail", material_id=material.pk)


@login_required
@never_cache
def material_detail(request, material_id):
    material = get_object_or_404(
        accessible_materials(request.user)
        .select_related("folder", "folder__group", "folder__parent", "category", "publication", "publication__journal")
        .prefetch_related("collections"),
        pk=material_id,
    )
    can_manage = can_manage_material(request.user, material)
    now = timezone.now()
    versions = list(material.versions.select_related("created_by").all())
    for version in versions:
        version.can_preview = can_preview_version(version)
        version.can_retry = _can_retry_version(request.user, material, version, now=now)
    return render(
        request,
        "library/detail.html",
        {
            "material": material,
            "versions": versions,
            "can_manage": can_manage,
            "can_preview": can_preview_version(material.current_version),
        },
    )


@login_required
def edit_material(request, material_id):
    material = get_object_or_404(
        accessible_materials(request.user).select_related("folder", "publication", "publication__journal"),
        pk=material_id,
    )
    if not can_manage_material(request.user, material):
        messages.error(request, "只有上传者或管理员可以编辑该资料。")
        return redirect("material_detail", material_id=material.pk)
    include_groups = True
    allowed_groups = ArchiveGroup.objects.filter(is_active=True) if request.user.is_staff or request.user.is_superuser else _group_queryset(request.user)
    allowed_collections = accessible_collections(request.user).filter(groups__in=allowed_groups).distinct()
    current_journal_id = getattr(getattr(material, "publication", None), "journal_id", None)
    form = MaterialMetadataForm(
        request.POST or None,
        group_queryset=allowed_groups,
        collection_queryset=allowed_collections,
        include_groups=include_groups,
        category_id=material.category_id,
        journal_id=current_journal_id,
        initial={
            "title": material.title,
            "description": material.description,
            "category": material.category_id,
            "tags": material.tags,
            "groups": material.groups.filter(pk__in=allowed_groups),
            "collections": material.collections.filter(pk__in=allowed_collections),
            "record_type": material.record_type,
            "document_date": material.document_date,
            "bibtex_raw": getattr(getattr(material, "publication", None), "bibtex_raw", ""),
            "authors": getattr(getattr(material, "publication", None), "authors", ""),
            "publication_date": getattr(getattr(material, "publication", None), "publication_date", None),
            "publication_year": getattr(getattr(material, "publication", None), "publication_year", None),
            "publication_month": getattr(getattr(material, "publication", None), "publication_month", None),
            "journal": current_journal_id,
            "journal_name": getattr(getattr(material, "publication", None), "displayed_journal", ""),
            "volume": getattr(getattr(material, "publication", None), "volume", ""),
            "issue": getattr(getattr(material, "publication", None), "issue", ""),
            "pages": getattr(getattr(material, "publication", None), "pages", ""),
            "doi": getattr(getattr(material, "publication", None), "doi", ""),
            "url": getattr(getattr(material, "publication", None), "url", ""),
        },
    )
    if request.method == "POST" and form.is_valid():
        try:
            with transaction.atomic():
                post_group_ids = {group.pk for group in form.cleaned_data["groups"]}
                group_ids_to_lock = sorted(
                    post_group_ids
                    | ({material.folder.group_id} if material.folder_id else set())
                    | set(material.groups.values_list("pk", flat=True))
                )
                if group_ids_to_lock:
                    list(ArchiveGroup.objects.select_for_update().filter(pk__in=group_ids_to_lock).order_by("pk"))
                if material.folder_id:
                    Folder.objects.select_for_update().filter(pk=material.folder_id, deleted_at__isnull=True).first()
                locked = (
                    Material.objects.select_for_update()
                    .select_related("folder")
                    .filter(pk=material.pk, deleted_at__isnull=True)
                    .first()
                )
                if (
                    not locked
                    or (locked.folder_id and locked.folder.deleted_at is not None)
                    or not accessible_materials(request.user).filter(pk=locked.pk).exists()
                    or not can_manage_material(request.user, locked)
                ):
                    raise Http404
                preserved_groups = list(locked.groups.exclude(pk__in=allowed_groups))
                preserved_collections = list(locked.collections.exclude(pk__in=allowed_collections))
                selected_groups = list(form.cleaned_data["groups"]) + preserved_groups
                selected_collections = list(form.cleaned_data["collections"]) + preserved_collections
                selected_group_ids = {group.pk for group in selected_groups}
                invalid_collection = any(
                    not collection.groups.filter(pk__in=selected_group_ids).exists()
                    for collection in selected_collections
                )
                if not selected_groups:
                    form.add_error("groups", "资料至少需要归属一个分组。")
                    raise ValidationError("groups")
                if locked.folder_id and locked.folder.group_id not in selected_group_ids:
                    form.add_error("groups", "所属目录的项目授权不可在此移除；请使用跨项目移动调整归档与授权。")
                    raise ValidationError("groups")
                if invalid_collection:
                    form.add_error("collections", "所选资料集合不属于资料的任一授权分组。")
                    raise ValidationError("collections")

                locked.title = form.cleaned_data["title"]
                locked.description = form.cleaned_data["description"]
                locked.category = form.cleaned_data["category"]
                locked.tags = form.cleaned_data["tags"]
                locked.record_type = form.cleaned_data["record_type"]
                locked.document_date = form.cleaned_data["document_date"] if locked.record_type == Material.RecordType.MATERIAL else None
                locked.save(
                    update_fields=[
                        "title",
                        "description",
                        "category",
                        "tags",
                        "record_type",
                        "document_date",
                        "updated_at",
                    ]
                )
                locked.groups.set(selected_groups)
                locked.collections.set(selected_collections)
                if locked.record_type == Material.RecordType.PUBLICATION:
                    _save_publication(locked, form.cleaned_data)
                _audit(request, "material.update", locked)
                if locked.current_version_id:
                    transaction.on_commit(lambda vid=locked.current_version_id: enqueue_index_versions([vid]))
            messages.success(request, "资料信息已更新。")
            return redirect("material_detail", material_id=material.pk)
        except ValidationError:
            pass
    journals_qs = (
        Journal.objects.filter(Q(is_active=True) | Q(pk=current_journal_id))
        if current_journal_id
        else Journal.objects.filter(is_active=True)
    )
    return render(
        request,
        "library/edit.html",
        {"form": form, "material": material, "include_groups": include_groups, "journals": journals_qs},
    )


@login_required
@require_POST
def replace_material(request, material_id):
    material = get_object_or_404(accessible_materials(request.user), pk=material_id)
    if not can_manage_material(request.user, material):
        messages.error(request, "只有上传者或管理员可以替换文件。")
        return redirect("material_detail", material_id=material.pk)
    uploaded = request.FILES.get("file")
    if not uploaded:
        messages.error(request, "请选择要替换的新文件。")
    elif uploaded.size > settings.MAX_UPLOAD_SIZE:
        messages.error(request, "单个文件不能超过 100 MB。")
    else:
        from .services.uploads import create_version

        with rollback_blob_cleanup(), transaction.atomic():
            if material.folder_id:
                Folder.objects.select_for_update().filter(pk=material.folder_id, deleted_at__isnull=True).first()
            locked = (
                Material.objects.select_for_update()
                .select_related("folder")
                .filter(pk=material.pk, deleted_at__isnull=True)
                .first()
            )
            if (
                not locked
                or (locked.folder_id and locked.folder.deleted_at is not None)
                or not accessible_materials(request.user).filter(pk=locked.pk).exists()
                or not can_manage_material(request.user, locked)
            ):
                raise Http404
            version = create_version(
                material=locked,
                uploaded_file=uploaded,
                user=request.user,
                version_number=(locked.versions.order_by("-version_number").values_list("version_number", flat=True).first() or 0) + 1,
            )
            locked.current_version = version
            locked.save(update_fields=["current_version", "updated_at"])
            _audit(request, "material.replace", locked, version=version.version_number)
            transaction.on_commit(lambda version_id=version.pk: _enqueue_processing(version_id))
        messages.success(request, "已接收新版本，旧版本仍保留。")
    return redirect("material_detail", material_id=material.pk)


@login_required
def download_material(request, material_id, version_id=None):
    material = get_object_or_404(accessible_materials(request.user), pk=material_id)
    version = get_object_or_404(material.versions, pk=version_id) if version_id else material.current_version
    if not version or not version.original_file:
        raise Http404
    try:
        file_handle = version.original_file.open("rb")
    except OSError:
        logger.warning("Missing or unreadable file for material %s version %s", material.pk, version.pk, exc_info=True)
        messages.error(request, "原文件暂时无法读取，请联系管理员检查存储。")
        return redirect("material_detail", material_id=material.pk)
    _audit(request, "material.download", material, version=version.version_number)
    response = FileResponse(
        file_handle,
        as_attachment=True,
        filename=version.original_name,
        content_type="application/octet-stream",
    )
    response["X-Content-Type-Options"] = "nosniff"
    response["Cache-Control"] = "private, no-store"
    return response


@login_required
@never_cache
def preview_material(request, material_id, version_id=None):
    material = get_object_or_404(accessible_materials(request.user), pk=material_id)
    version = get_object_or_404(material.versions, pk=version_id) if version_id else material.current_version
    try:
        file_field, filename, content_type = _preview_asset(version)
    except (Http404, OSError, ValueError):
        messages.info(request, "该文件类型暂不支持在线预览，请下载查看。")
        return redirect("material_detail", material_id=material.pk)
    _audit(request, "material.preview", material, version=version.version_number)
    return render(request, "library/preview.html", {
        "material": material,
        "preview_name": filename,
        "preview_type": content_type,
        "preview_url": reverse("version_preview_content", args=[material.pk, version.pk]) if version_id else reverse("preview_content", args=[material.pk]),
        "preview_version": version,
        "download_url": reverse("version_download", args=[material.pk, version.pk]) if version_id else reverse("download_material", args=[material.pk]),
    })


def _preview_asset(version):
    if not version or not version.original_file:
        raise Http404
    extension = version.extension.lower()
    if extension == ".pdf":
        file_field = version.original_file
        filename = version.original_name
    elif extension == ".docx" and version.preview_file:
        file_field = version.preview_file
        filename = f"{Path(version.original_name).stem}.pdf"
    elif extension == ".png":
        file_field = version.original_file
        filename = version.original_name
    else:
        raise Http404

    with file_field.open("rb") as source:
        signature = source.read(8)
        source.seek(0)
        if extension == ".png":
            if signature != b"\x89PNG\r\n\x1a\n":
                raise Http404
            with Image.open(source) as image:
                image.verify()
            return file_field, filename, "image/png"
        if not signature.startswith(b"%PDF-"):
            raise Http404
    return file_field, filename, "application/pdf"


@login_required
def preview_content(request, material_id, version_id=None):
    material = get_object_or_404(accessible_materials(request.user), pk=material_id)
    version = get_object_or_404(material.versions, pk=version_id) if version_id else material.current_version
    try:
        file_field, filename, content_type = _preview_asset(version)
    except (Http404, OSError, ValueError):
        raise Http404
    _audit(request, "material.preview.content", material, version=version.version_number)
    response = FileResponse(file_field.open("rb"), content_type=content_type)
    response["Content-Disposition"] = content_disposition_header(False, filename)
    response["X-Content-Type-Options"] = "nosniff"
    response["Cache-Control"] = "private, no-store"
    response["Content-Security-Policy"] = "default-src 'none'; frame-ancestors 'self'; object-src 'none'; base-uri 'none'"
    return response


@login_required
@require_POST
def delete_material(request, material_id):
    material = get_object_or_404(accessible_materials(request.user), pk=material_id)
    if not can_manage_material(request.user, material):
        messages.error(request, "只有上传者或管理员可以移入回收站。")
        return redirect("home")
    with transaction.atomic():
        if material.folder_id:
            Folder.objects.select_for_update().filter(pk=material.folder_id, deleted_at__isnull=True).first()
        locked = (
            Material.objects.select_for_update()
            .select_related("folder")
            .filter(pk=material.pk, deleted_at__isnull=True)
            .first()
        )
        if (
            not locked
            or (locked.folder_id and locked.folder.deleted_at is not None)
            or not accessible_materials(request.user).filter(pk=locked.pk).exists()
        ):
            raise Http404
        if not can_manage_material(request.user, locked):
            messages.error(request, "只有上传者或管理员可以移入回收站。")
            return redirect("home")
        locked.deleted_at = timezone.now()
        locked.deleted_by = request.user
        locked.save(update_fields=["deleted_at", "deleted_by", "updated_at"])
        _audit(request, "material.delete", locked)
        if locked.current_version_id:
            transaction.on_commit(lambda vid=locked.current_version_id: enqueue_index_versions([vid]))
    messages.success(request, "资料已移入回收站，管理员可随时恢复。")
    return redirect("home")


@login_required
@never_cache
def recycle_bin(request):
    if not (request.user.is_staff or request.user.is_superuser):
        raise Http404
    materials = accessible_materials(request.user, include_deleted=True).filter(deleted_at__isnull=False)
    folders = Folder.objects.filter(deleted_at__isnull=False).select_related("group", "parent")
    folders = [folder for folder in folders if not folder.parent or folder.parent.deletion_batch != folder.deletion_batch]
    return render(request, "library/recycle_bin.html", {"materials": materials, "folders": folders})


@login_required
@require_POST
def restore_material(request, material_id):
    material = get_object_or_404(accessible_materials(request.user, include_deleted=True), pk=material_id, deleted_at__isnull=False)
    if not (request.user.is_staff or request.user.is_superuser or material.uploaded_by_id == request.user.id):
        raise Http404
    with transaction.atomic():
        if material.folder_id:
            Folder.objects.select_for_update().filter(pk=material.folder_id).first()
        locked = (
            Material.objects.select_for_update()
            .select_related("folder")
            .filter(pk=material.pk, deleted_at__isnull=False)
            .first()
        )
        if not locked or not accessible_materials(request.user, include_deleted=True).filter(pk=locked.pk).exists():
            raise Http404
        if not (request.user.is_staff or request.user.is_superuser or locked.uploaded_by_id == request.user.id):
            raise Http404
        if locked.folder and locked.folder.deleted_at:
            messages.error(request, "请先从回收站恢复所属文件夹。")
            return redirect("recycle_bin")
        locked.deleted_at = None
        locked.deleted_by = None
        locked.save(update_fields=["deleted_at", "deleted_by", "updated_at"])
        _audit(request, "material.restore", locked)
        if locked.current_version_id:
            transaction.on_commit(lambda vid=locked.current_version_id: enqueue_index_versions([vid]))
    messages.success(request, "资料已恢复。")
    return redirect("recycle_bin" if request.user.is_staff or request.user.is_superuser else "home")


def health(request):
    try:
        with connections["default"].cursor() as cursor:
            cursor.execute("SELECT 1")
            cursor.fetchone()
    except Exception:
        logger.exception("Database health check failed")
        return JsonResponse({"status": "error", "database": "unavailable"}, status=503)
    return JsonResponse({"status": "ok", "database": "ok"})


@login_required
@require_POST
def parse_bibtex(request):
    from .services.bibliography import parse_bibtex as parse_entry

    try:
        values = parse_entry(request.POST.get("bibtex", ""))
    except Exception:
        return JsonResponse({"error": "无法识别这段 BibTeX；可保留原文并手动填写书目信息。"}, status=400)
    journal_name = values.get("journal_name", "")
    normalized_journal = " ".join(journal_name.split()).casefold()
    journal = Journal.objects.filter(
        (Q(normalized_name=normalized_journal) | Q(abbreviation__iexact=journal_name)) & Q(is_active=True)
    ).first() if normalized_journal else None
    values["journal_id"] = journal.pk if journal else None
    values["journal_name"] = journal.name if journal else journal_name
    for field in ("publication_date",):
        if values[field]:
            values[field] = values[field].isoformat()
    return JsonResponse(values)


@login_required
@never_cache
def system_status(request):
    if not (request.user.is_staff or request.user.is_superuser):
        raise Http404
    from django.contrib.auth import get_user_model
    from django.db.models import Sum
    import requests

    root = settings.DATA_ROOT
    root.mkdir(parents=True, exist_ok=True)
    usage = shutil.disk_usage(root)
    from .models import StoredFile

    storage_bytes = StoredFile.objects.aggregate(total=Sum("file_size"))["total"] or 0
    search_enabled = settings.MEILI_ENABLED
    if search_enabled:
        try:
            response = requests.get(f"{settings.MEILI_URL}/health", timeout=2)
            search_available = response.ok
        except requests.RequestException:
            search_available = False
    else:
        search_available = False

    queue_mode = "sync" if settings.DEV_SYNC_FILE_PROCESSING else "async"
    redis_available = False
    rq_worker_count = 0
    if not settings.DEV_SYNC_FILE_PROCESSING:
        try:
            import redis
            from rq import Worker

            redis_url = settings.RQ_QUEUES["default"]["URL"]
            conn = redis.from_url(redis_url, socket_connect_timeout=2, socket_timeout=2)
            redis_available = bool(conn.ping())
            rq_worker_count = len(Worker.all(connection=conn))
        except Exception:
            logger.warning("Redis/RQ status check failed", exc_info=True)
            redis_available = False
            rq_worker_count = 0

    context = {
        "disk_total": usage.total,
        "disk_used": usage.used,
        "disk_free": usage.free,
        "disk_percent": round((usage.used / usage.total) * 100) if usage.total else 0,
        "stored_bytes": storage_bytes,
        "material_count": Material.objects.filter(deleted_at__isnull=True).count(),
        "version_count": MaterialVersion.objects.count(),
        "pending_count": MaterialVersion.objects.filter(status__in=["pending", "processing"]).count(),
        "failed_count": MaterialVersion.objects.filter(status="failed").count(),
        "user_count": get_user_model().objects.filter(is_active=True).count(),
        "group_count": ArchiveGroup.objects.filter(is_active=True).count(),
        "search_enabled": search_enabled,
        "search_available": search_available,
        "queue_mode": queue_mode,
        "redis_available": redis_available,
        "rq_worker_count": rq_worker_count,
        "low_disk": usage.free < 2 * 1024 * 1024 * 1024,
    }
    return render(request, "library/system_status.html", context)
