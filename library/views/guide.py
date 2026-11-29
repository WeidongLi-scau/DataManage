from django.contrib.auth.decorators import login_required
from django.http import Http404
from django.shortcuts import render

from ..services.guide import (
    GUIDE_CHAPTERS,
    get_adjacent_chapters,
    get_chapter_or_404,
    render_guide_chapter,
)


@login_required
def user_guide(request, slug=None):
    chapter = get_chapter_or_404(slug)
    try:
        rendered = render_guide_chapter(chapter)
    except OSError as exc:
        raise Http404("使用教程文件不可用。") from exc

    prev_chapter, next_chapter = get_adjacent_chapters(chapter.slug)
    return render(
        request,
        "library/guide.html",
        {
            "chapters": GUIDE_CHAPTERS,
            "current_chapter": chapter,
            "page_title": rendered.title,
            "rendered_html": rendered.html,
            "toc_items": rendered.toc,
            "prev_chapter": prev_chapter,
            "next_chapter": next_chapter,
            "is_guide_home": chapter.slug == "overview",
        },
    )
