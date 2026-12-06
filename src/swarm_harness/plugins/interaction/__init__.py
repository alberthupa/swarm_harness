"""Interaction protocol plugins (M4-T5, arch_summary.md §9, §10.4)."""

from swarm_harness.plugins.interaction.deliberation import DeliberationPlugin
from swarm_harness.plugins.interaction.independent_exploration import (
    IndependentExplorationPlugin,
)
from swarm_harness.plugins.interaction.peer_review import PeerReviewPlugin


def create_builtin_interaction_plugins() -> tuple[
    IndependentExplorationPlugin,
    DeliberationPlugin,
    PeerReviewPlugin,
]:
    """Instantiate the built-in M4 interaction protocol plugins."""
    return (
        IndependentExplorationPlugin(),
        DeliberationPlugin(),
        PeerReviewPlugin(),
    )


__all__ = [
    "DeliberationPlugin",
    "IndependentExplorationPlugin",
    "PeerReviewPlugin",
    "create_builtin_interaction_plugins",
]
