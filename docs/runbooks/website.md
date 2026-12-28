# Website & Cloudflare Management (`swarmharness.dev`)

This runbook covers how the public website at **https://swarmharness.dev** is structured,
tested, previewed locally, and deployed on **Cloudflare Pages**.

---

## 1. Repository Layout

The entire deployable website lives in [`site/`](../../site/) as a **zero-build static bundle**
with no bundler, no npm dependencies, and no server-side runtime:

```text
site/
├── index.html          # Single-page tabbed site (Intro, Primitives, How it works, Architecture, RSI, Research)
├── styles.css          # Stylesheet referencing bundled Geist fonts
├── mark.svg            # Brand mark and favicon
├── app.js              # Tab routing, keyboard navigation, interactive page controls
├── explorer.js         # Embedded interactive Swarm Architecture Explorer
├── swarm.js            # Interactive swarm topology visualization
├── README.md           # Short directory index
└── fonts/
    ├── geist.woff2
    ├── geist-latin-ext.woff2
    └── geist-mono.woff2
```

### Keep `site/` deploy-clean
Because Cloudflare Pages publishes `site/` directly as the build output directory:
- Do **not** place internal drafts, scratch files, secrets, or generated previews inside `site/`.
- Keep all external assets self-hosted (fonts, SVG, JS, CSS) so the site satisfies its strict
  self-only `Content-Security-Policy`.

---

## 2. Local Preview & Verification

Serve `site/` locally on loopback:

```bash
task site:serve
# equivalent to:
python3 -m http.server -d site 8080 --bind 127.0.0.1
```

Then open `http://127.0.0.1:8080` in a browser and check:
1. All tabs switch cleanly and update URL hashes (`#intro`, `#primitives`, `#how-it-works`, etc.).
2. The Architecture Explorer and swarm visualization render with zero browser console or CSP errors.
3. No 404s in the network tab (`styles.css`, `mark.svg`, `app.js`, `explorer.js`, `swarm.js`, `fonts/*.woff2`).

### Automated CI Guard
[`tests/arch/test_release_metadata.py`](../../tests/arch/test_release_metadata.py)
(`test_hub_site_is_static_and_collects_nothing`) runs as part of `task arch` and `task check`.
It enforces:
- Only static web asset extensions (`.html`, `.css`, `.js`, `.md`, `.svg`, `.ico`, `.woff2`) exist in `site/`.
- No `<form>` or `<input>` elements (the public site never collects user data or credentials).
- Every `.html` page declares a `Content-Security-Policy` meta tag.
- Every `<script>` tag references a local relative file inside `site/` (no inline `<script>` blocks and no third-party CDN URLs).

Run the guard directly after editing `site/`:

```bash
uv run --no-sync pytest tests/arch/test_release_metadata.py
```

---

## 3. Cloudflare Pages Deployment

### Option A: Git-Connected Auto-Deploy (Recommended)

Connect the GitHub repository directly in the **Cloudflare Dashboard** so every push to `main`
automatically deploys `swarmharness.dev` (and PRs get preview URLs):

1. Open **Cloudflare Dashboard → Workers & Pages → Create → Pages → Connect to Git**.
2. Select repository: `alberthupa/swarm_harness`.
3. Configure build settings:
   - **Production branch**: `main`
   - **Framework preset**: `None`
   - **Build command**: *(leave empty)*
   - **Build output directory**: `site`
4. Under **Custom domains**, attach `swarmharness.dev` (and optionally `www.swarmharness.dev`
   with a redirect rule to apex `swarmharness.dev`).
5. *(Optional)* Configure **Build watch paths** to `site/**` if you only want Cloudflare Pages
   deployments to trigger when files under `site/` change.

### Option B: Manual / CLI Deploy with Wrangler

If you need to push a direct deployment from a local checkout without waiting for Git sync:

```bash
# Authenticate once (opens browser OAuth flow)
npx wrangler login

# Deploy site/ to your Cloudflare Pages project
npx wrangler pages deploy site --project-name swarm-harness
```

*(Replace `swarm-harness` with the exact Pages project name shown in your Cloudflare Dashboard.
List existing Pages projects with `npx wrangler pages project list`.)*

---

## 4. Cloudflare Edge Settings & Managed Features

Several responses served from `https://swarmharness.dev` are managed by Cloudflare at the edge
rather than committed into `site/`:

| Feature | Behavior at the Edge | Repo Policy |
| :--- | :--- | :--- |
| **AI Search / Search for Agents** | Injects `<meta name="agent:...">` tags and serves `/.well-known/search?q={query}` | Do **not** commit injected `agent:*` meta tags into `site/index.html` (they would duplicate on delivery). |
| **Managed `robots.txt` / Content Signals** | Cloudflare serves `/robots.txt` with Content Signals directives | Managed in Cloudflare Dashboard → AI Crawl Control / Content Signals; only add `site/robots.txt` if you want to override it. |
| **Caching** | Cloudflare Pages serves static files with `cache-control: public, max-age=0, must-revalidate` and ETags | Deployments take effect immediately; if an asset appears stale, purge via **Cloudflare Dashboard → Caching → Configuration → Purge Everything**. |
| **SSL/TLS & HTTP/3** | Managed automatically by Cloudflare (`Full (strict)` recommended, Always Use HTTPS enabled) | No certificates or keys are stored in the repository. |

---

## 5. Content & Architecture Explorer Maintenance

- **Standalone Architecture Explorer parity**: The repo also ships an offline developer explorer
  at [`docs/guides/swarm-explorer.html`](../guides/swarm-explorer.html) (guarded against file-path
  drift by [`tests/arch/test_explorer_doc_paths_exist.py`](../../tests/arch/test_explorer_doc_paths_exist.py)).
  When updating architectural components or RSI descriptions in `docs/guides/swarm-explorer.html`,
  review whether `site/explorer.js` and `site/index.html` should be updated to match.
- **Content Security Policy**: `site/index.html` enforces:
  ```text
  default-src 'none'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self'; font-src 'self'; base-uri 'none'; form-action 'none'
  ```
  If you add new local media (e.g. `.png`/`.webp`) or styles, keep them under `site/` and update
  the allowed suffix list in `tests/arch/test_release_metadata.py` if needed.
- **Syncing from live Cloudflare**: If emergency edits are ever made outside Git, inspect the live
  headers/assets (`curl -sSL https://swarmharness.dev/...`) and fold them back into `site/` via
  a clean commit on `main` (stripping edge-injected `agent:*` meta tags).
