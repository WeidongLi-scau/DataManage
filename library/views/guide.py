from django.contrib.auth.decorators import login_required
from django.http import Http404
from django.shortcuts import render
from django.urls import reverse

from ..services.guide import (
    GUIDE_CHAPTERS,
    GUIDE_SEARCH_LIMIT,
    chapter_url,
    get_adjacent_chapters,
    get_chapter_or_404,
    render_guide_chapter,
    search_guide,
)


@login_required
def user_guide(request, slug=None):
    chapter = get_chapter_or_404(slug)
    try:
        rendered = render_guide_chapter(chapter)
    except OSError as exc:
        raise Http404("使用教程文件不可用。") from exc

    is_guide_home = chapter.slug == "overview"
    search_query = (request.GET.get("q") or "").strip()[:120]
    search_hits = search_guide(search_query, limit=GUIDE_SEARCH_LIMIT + 1) if is_guide_home and search_query else []

    chapter_cards = []
    if is_guide_home and not search_query:
        for item in GUIDE_CHAPTERS:
            if item.slug == "overview":
                continue
            try:
                item_rendered = render_guide_chapter(item)
                minutes = item_rendered.reading_minutes
                section_count = sum(1 for toc in item_rendered.toc if toc.level == 2)
            except OSError:
                minutes = 3
                section_count = 0
            chapter_cards.append(
                {
                    "chapter": item,
                    "url": chapter_url(item.slug),
                    "reading_minutes": minutes,
                    "section_count": section_count,
                }
            )

    action_url = ""
    action_label = ""
    if chapter.action_url_name:
        if chapter.staff_only_action and not (request.user.is_staff or request.user.is_superuser):
            action_url = reverse("projects")
            action_label = "前往项目资料"
        else:
            action_url = reverse(chapter.action_url_name)
            action_label = chapter.action_label

    prev_chapter, next_chapter = get_adjacent_chapters(chapter.slug)
    return render(
        request,
        "library/guide.html",
        {
            "chapters": GUIDE_CHAPTERS,
            "chapter_cards": chapter_cards,
            "current_chapter": chapter,
            "page_title": rendered.title,
            "rendered_html": rendered.html,
            "toc_items": rendered.toc,
            "reading_minutes": rendered.reading_minutes,
            "prev_chapter": prev_chapter,
            "next_chapter": next_chapter,
            "is_guide_home": is_guide_home,
            "search_query": search_query,
            "search_hits": search_hits[:GUIDE_SEARCH_LIMIT],
            "has_more_hits": len(search_hits) > GUIDE_SEARCH_LIMIT,
            "action_url": action_url,
            "action_label": action_label,
        },
    )
