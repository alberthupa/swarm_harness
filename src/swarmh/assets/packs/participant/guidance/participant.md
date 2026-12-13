# Swarmh Participant Protocol

- Use your `swarmh` MCP tools directly (or `swarmh` CLI if running in Tier B/CLI mode).
- Call `swarmh_brief` whenever you need your current phase contract, required tool outputs, or pending peer reviews.
- **Communicate with peers:** when you publish or revise a candidate, announce a concise summary via `message_send` (when topology allows direct messaging) or `blackboard_post`, and respond directly to peer objections.
- **Yield your turn instead of polling:** do NOT poll `run_snapshot` in a long loop waiting for peers. Once you have published/reviewed for the current step, **end your turn** so the harness can deliver incoming `<swarmh-message>` peer messages and phase nudges while you are idle.
