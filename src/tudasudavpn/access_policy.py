"""Shared predicates for the acknowledged administrative revocation fence."""

import sqlalchemy as sa

from tudasudavpn.bot_store import access_events
from tudasudavpn.control_store import nodes


def revoked_after(user_id: int, revision):
    """Only explicit audited admin actions supersede previous entitlement jobs."""
    return sa.exists(sa.select(1).where(
        access_events.c.user_id == user_id,
        access_events.c.action.in_(("block", "revoke")),
        access_events.c.access_revision > revision,
    ).correlate_except(access_events))


def pending_revocation(user_id: int):
    return sa.exists(sa.select(1).select_from(access_events.outerjoin(
        nodes, access_events.c.node_id == nodes.c.id,
    )).where(
        access_events.c.user_id == user_id,
        access_events.c.node_revision.is_not(None),
        sa.or_(nodes.c.id.is_(None),
               nodes.c.applied_revision < access_events.c.node_revision),
    ))
