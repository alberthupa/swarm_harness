# swarmharness.dev — static hub (stub)

The public site (arch §18.4): installers, documentation links, and, later, a research
leaderboard / trajectory explorer fed by exported run bundles. Plain HTML + CSS, no scripts,
no build step; deployable to any static host. It hosts no user code and handles no
credentials (guarded by `tests/arch/test_release_metadata.py`).
