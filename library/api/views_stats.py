from ..services.stats import (
    StatsGroupNotFoundError,
    StatsValidationError,
    build_research_stats,
    parse_stats_filter_params,
)
from .auth import agent_method_dispatch, api_error, api_json_response


def _research_stats_get_view(request):
    try:
        group_id, year_from, year_to = parse_stats_filter_params(request.GET)
        stats = build_research_stats(
            request.user,
            group_id=group_id,
            year_from=year_from,
            year_to=year_to,
            token=getattr(request, "agent_token", None),
        )
    except StatsValidationError as exc:
        details = {"field": exc.field} if exc.field else {}
        return api_error("VALIDATION_ERROR", exc.message, status=400, details=details)
    except StatsGroupNotFoundError:
        return api_error("NOT_FOUND", "Research group not found.", status=404)
    return api_json_response({"ok": True, **stats})


research_stats = agent_method_dispatch({"GET": ("read", _research_stats_get_view)})
