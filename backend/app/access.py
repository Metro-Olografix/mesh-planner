"""Visibility rules for draft nodes, shared by every API route."""

from sqlalchemy import ColumnElement, or_

from app.models.node import Node, NodeStatus


def can_access_node(node: Node, user_sub: str | None) -> bool:
    """Drafts are private to their creator; every other node is shared."""
    return node.status != NodeStatus.draft or (
        user_sub is not None and node.created_by == user_sub
    )


def accessible_nodes_clause(user_sub: str | None) -> ColumnElement[bool]:
    """SQL equivalent of can_access_node, for use in .where()."""
    not_draft = Node.status != NodeStatus.draft
    if user_sub is None:
        return not_draft
    return or_(not_draft, Node.created_by == user_sub)


def event_audience(node: Node) -> str | None:
    """Subject allowed to see events about this node, or None for everyone."""
    return node.created_by if node.status == NodeStatus.draft else None
