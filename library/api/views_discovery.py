from django.views.decorators.http import require_GET

from ..permissions import accessible_groups
from ..templatetags.library_extras import display_name
from .auth import agent_api_endpoint, api_json_response


@agent_api_endpoint(scope="read")
@require_GET
def me(request):
    user = request.agent_user
    token = request.agent_token
    groups = accessible_groups(user).order_by("name", "pk")
    return api_json_response(
        {
            "user": {
                "id": user.pk,
                "username": user.username,
                "display_name": display_name(user),
                "is_staff": bool(user.is_staff),
                "is_superuser": bool(user.is_superuser),
            },
            "token": {
                "id": token.pk,
                "name": token.name,
                "prefix": token.prefix,
                "scopes": list(token.scopes),
                "expires_at": token.expires_at.isoformat() if token.expires_at else None,
                "last_used_at": token.last_used_at.isoformat() if token.last_used_at else None,
            },
            "accessible_groups": [
                {
                    "id": group.pk,
                    "name": group.name,
                    "is_public": bool(group.is_public),
                }
                for group in groups
            ],
        }
    )
