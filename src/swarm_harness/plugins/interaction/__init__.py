"""Interaction protocol plugins (M4-T5, M9-T2, arch_summary.md §9, §10.4)."""

from swarm_harness.core.domain import PluginInterface
from swarm_harness.plugins.interaction.argumentation import (
    AdversarialReasoningPlugin,
    NegotiationPlugin,
    SynthesisPlugin,
)
from swarm_harness.plugins.interaction.coordination import (
    BlackboardCollaborationPlugin,
    CompetitionPlugin,
    DelegationPlugin,
    EmergentCoordinationPlugin,
)
from swarm_harness.plugins.interaction.deliberation import DeliberationPlugin
from swarm_harness.plugins.interaction.independent_exploration import (
    IndependentExplorationPlugin,
)
from swarm_harness.plugins.interaction.peer_review import PeerReviewPlugin


def create_builtin_interaction_plugins() -> tuple[PluginInterface, ...]:
    """Instantiate every built-in interaction protocol plugin (all ten of arch §10.4)."""
    return (
        IndependentExplorationPlugin(),
        DeliberationPlugin(),
        PeerReviewPlugin(),
        CompetitionPlugin(),
        DelegationPlugin(),
        BlackboardCollaborationPlugin(),
        NegotiationPlugin(),
        AdversarialReasoningPlugin(),
        SynthesisPlugin(),
        EmergentCoordinationPlugin(),
    )


__all__ = [
    "AdversarialReasoningPlugin",
    "BlackboardCollaborationPlugin",
    "CompetitionPlugin",
    "DelegationPlugin",
    "DeliberationPlugin",
    "EmergentCoordinationPlugin",
    "IndependentExplorationPlugin",
    "NegotiationPlugin",
    "PeerReviewPlugin",
    "SynthesisPlugin",
    "create_builtin_interaction_plugins",
]
