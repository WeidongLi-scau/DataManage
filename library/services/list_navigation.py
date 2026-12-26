"""Locate a row after a filtered list changes between requests."""

from django.db.models import Case, F, When, Window
from django.db.models.functions import Abs, RowNumber


def resolve_position(ordered, item_id, slot, page_size):
    """Rank authorized keys with the list's own ordering, including ties and nulls.

    Return the original item, or the row occupying its old one-based slot.
    If the list shrank, use its last row. Empty lists have no anchor.
    """
    row = (
        ordered.annotate(position=Window(RowNumber(), order_by=ordered.query.order_by))
        .order_by(Case(When(pk=item_id, then=0), default=1), Abs(F("position") - slot))
        .values_list("pk", "position")
        .first()
    )
    if not row:
        return None, 1
    return row[0], (row[1] - 1) // page_size + 1
