# swarmharness.dev — static site

Source of truth for the public [swarmharness.dev](https://swarmharness.dev) website.

This directory is a zero-build static bundle deployed directly to Cloudflare Pages
(build output directory: `site`, no build step):

- `index.html` — single-page tabbed site (Intro, Swarm primitives, How it works, Architecture, Swarm RSI, Research)
- `styles.css` — stylesheet referencing bundled Geist fonts under `fonts/`
- `mark.svg` — site mark / favicon
- `app.js`, `explorer.js`, `swarm.js` — client-side tab navigation, interactive Architecture Explorer, and swarm visualization
- `fonts/` — self-hosted `geist.woff2`, `geist-latin-ext.woff2`, and `geist-mono.woff2`

## Local preview

```bash
task site:serve
# or
python3 -m http.server -d site 8080
```

## Security & deployment

The site hosts no user code, makes no outbound network requests, and collects no credentials.
Static-site invariants are enforced in CI by `tests/arch/test_release_metadata.py`.

See [docs/runbooks/website.md](../docs/runbooks/website.md) for Cloudflare Pages setup,
manual Wrangler deploys, edge settings (AI Search, managed `robots.txt`, caching), and
maintenance procedures.
