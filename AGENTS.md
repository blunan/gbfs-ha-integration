# For AI agents

## Project overview

This repository contains **GBFS for Home Assistant**, a custom integration that discovers station-based bike-share systems and exposes station availability as Home Assistant sensors and binary sensors.

Key compatibility requirements:

- Support GBFS 1.x, 2.x, and 3.0 without requiring users to select a feed version.
- Normalize version-specific feed representations into the integration's internal model.
- Use Home Assistant's shared asynchronous HTTP session and coordinator patterns.
- Create optional entities only when the feed provides the relevant data.
- Poll once per bike-share system, not once per station.
- Preserve stable device/entity registry identity across reloads and options changes.

Read the relevant files and tests before changing behavior. Treat the repository's implementation, `pyproject.toml`, CI workflows, and documentation as authoritative if this file becomes stale.

## Repository map

- `custom_components/gbfs/`: Home Assistant integration source.
  - `manifest.json`: integration metadata, dependencies, platforms, and version.
  - `__init__.py`: config-entry setup/unload, platform forwarding, and device cleanup.
  - `config_flow.py`: feed discovery, station selection, reconfigure and options flows.
  - `coordinator.py`: feed resolution, HTTP fetching, GBFS normalization, station state, and polling.
  - `entity.py`: shared entity behavior, device association, unique IDs, and availability.
  - `sensor.py`: sensor descriptions and value extraction.
  - `binary_sensor.py`: renting/returning binary sensors.
  - `diagnostics.py`: diagnostics payload.
  - `const.py`: constants and integration exceptions.
  - `icons.json`: entity icons, including state icons.
  - `strings.json`, `translations/`: config-flow, entity and update-error translations.
  - `brand/`: integration branding assets.
- `tests/`: pytest tests and feed fixtures.
- `config/`: local Home Assistant development configuration; generated runtime data is ignored.
- `scripts/`: setup, development, lint, and test helpers.
- `docs/`: MkDocs documentation source.
- `overrides/`: MkDocs theme override that adds the docs site's search and link-preview metadata.
- `.devcontainer/`: the dev container (Python 3.14; forwards Home Assistant's port 8123).
- `.github/workflows/`: test, validation, documentation, and release automation.
- `pyproject.toml`: Ruff and pytest configuration.
- `requirements.txt`: development/test dependencies.
- `hacs.json`: HACS/Marketplace metadata.
- `release-please-config.json`, `.release-please-manifest.json`, `CHANGELOG.md`: release automation; see [Versions and releases](#versions-and-releases).

## Development environment

Use the first option that works. Agents follow the same order: on a host with Docker, run checks in a throwaway container instead of installing tools.

1. **Dev container (recommended):** needs Docker and VS Code with the Dev Containers extension (plus Remote - SSH for a remote host). It ships every tool the quality gates need.
2. **Throwaway container:** Docker without the dev container, such as another editor or an agent on the host. Run one-off checks with `docker run --rm` in the dev container's image. The checkout is mounted read-only and copied inside, so nothing on the host changes.
3. **Local toolchain:** only without Docker. Install the versions the dev container pins.

### Dev container

Python 3.14 with the development and test dependencies (`scripts/setup` runs on creation). `scripts/develop` starts Home Assistant at `http://localhost:8123`, which VS Code forwards.

### Throwaway container

Lint and tests in the dev container's image:

```sh
docker run --rm -v "$PWD:/src:ro" -w /work mcr.microsoft.com/devcontainers/python:3.14-trixie sh -c '
  tar -C /src --exclude=.git --exclude=.venv --exclude=.venv-docs -cf - . | tar -xf - &&
  scripts/setup && ruff check . && ruff format --check . && python3 -m mypy && scripts/test'
```

`ruff check` and `ruff format --check` report what `scripts/lint` would fix; apply fixes in the dev container. `python3 -m mypy` has no fixer: fix the types in source.

### Local toolchain

Python 3.14 and pip 26.1 or later, which a new virtual environment on Python 3.14.10 or later includes (`scripts/setup` exits with an error on older pip and installs only releases at least 14 days old):

```sh
python3.14 -m venv .venv
source .venv/bin/activate
scripts/setup
```

## Commands and quality gates

```sh
scripts/lint                         # Ruff lint fixes and formatting, then the mypy strict type check
python3 -m mypy                      # Strict type check of custom_components/gbfs and scripts/ (CI runs it)
scripts/test                         # Full pytest suite
scripts/test tests/test_sensor.py    # One test module
scripts/test -k options              # Tests matching an expression
scripts/develop                      # Run local Home Assistant with this integration
scripts/audit-feeds                  # Check the guard against every system in MobilityData's catalog (network; not in CI)
scripts/audit-feeds --sizes          # Also fetch and parse station feeds; report the largest against the 32 MiB cap; an over-cap body, or one that isn't a valid JSON object, fails (about 2 extra requests per system)
```

Use the helper scripts rather than inventing alternate commands. Run `mypy` as `python3 -m mypy` and tests through `scripts/test`: in the dev container image, `/usr/local/py-utils/bin` comes before `/usr/local/bin` on `PATH`, so a bare `mypy` or `pytest` runs the image's copy instead of the version pinned in `requirements.txt`. Check `scripts/*`, `requirements.txt`, and workflow files if a command changes.

- Run `scripts/lint` (which includes `mypy`) and the narrowest relevant tests first, then `scripts/test` for meaningful changes.
- For documentation changes, run `mkdocs build --strict` using the locked docs dependencies (see [Docs site](#docs-site)).
- CI also runs Home Assistant `hassfest` and HACS validation. Keep metadata and platform declarations valid.

Do not claim checks passed unless they were actually run.

## Architecture and invariants

### Config-entry lifecycle

The integration is configured through the Home Assistant UI. The config flow accepts a GBFS auto-discovery URL, resolves the required feeds and system/station metadata, and lets the user select stations. The options flow allows stations to be changed without reinstalling.

Keep setup, unload, reload, platform forwarding, and device-registry cleanup consistent with current Home Assistant APIs. Do not introduce YAML configuration as a replacement for the existing UI flow. The options flow is an `OptionsFlowWithReload`; never add `add_update_listener` with it, since Home Assistant raises `ValueError` if both are used.

### Feed discovery and HTTP

- Resolve feed URLs from `gbfs.json` according to the published GBFS version.
- GBFS 3.0 publishes feeds under `data.feeds`; GBFS 1.x/2.x use language-keyed feed data. Preserve language matching and fallback behavior.
- `station_information` and `station_status` are required for this station-based integration. Reject unsupported/incomplete feeds with the integration's established exception types.
- Only the feeds the integration requests (`USED_FEEDS`) are read from `gbfs.json`; the rest are ignored. Their URLs must be absolute `http(s)` URLs with a host. When the discovery host is public, reject internal sub-feed hosts (required feed: `InvalidFeed`; optional feed: skip with a warning). URLs in messages, logs and diagnostics go through `sanitize_url`. Run `scripts/audit-feeds` after changing either rule.
- Use Home Assistant's shared `aiohttp` client session; do not create an independent session for routine requests.
- Preserve the existing request timeout and decoding behavior: the content type is ignored (feeds that return JSON with a non-JSON content-type header work), and a declared charset is honored only if its `codecs.lookup(...).name` is in `TEXT_CODECS`; anything else is read as UTF-8. Don't loosen this: decoders such as punycode, idna and unicode_escape take quadratic time or misread data, so a feed could stall the event loop. Parse with the standard `json` module, not Home Assistant's default orjson: it's much cheaper on adversarial input (a 32 MiB body of empty objects: 850 MB and 2 s, against 1,208 MB and 10 s) and no catalog feed parses differently. Keep it unless you measure again. It accepts `NaN`, `Infinity` and integers beyond 64 bits. Decode before skipping whitespace: never strip bytes first, which breaks UTF-16 and UTF-32. Every response is capped at 32 MiB of decompressed bytes (`MAX_FEED_BYTES`): reject a larger `Content-Length` unread, and stop reading chunks once the cap is passed. An oversized response is `InvalidFeed`.
- Every `UpdateFailed` needs a translation key with an `{error}` placeholder in the `exceptions` section of `strings.json`, `translations/en.json`, `translations/es.json` and `translations/es-419.json`.
- Map connection/HTTP failures and malformed or structurally invalid feed data to the existing `GbfsError` hierarchy. Avoid leaking raw implementation exceptions into config-flow or coordinator UX.
- Never make requests to the outside network in unit tests; mock requests using `aioclient_mock`.

### Version normalization

Keep GBFS-specific differences at the feed boundary. Normalize them into the common internal representation before entities consume them.

Pay particular attention to:

- Renamed GBFS 3.0 vehicle-count fields versus earlier bike-count fields.
- Localized text represented as plain strings in older feeds and localized objects in GBFS 3.0.
- Timestamps represented as epoch seconds in older feeds and RFC 3339 strings in GBFS 3.0; normalize timestamps to timezone-aware UTC datetimes.
- Boolean-like feed values represented as either booleans or `0`/`1`.
- E-bike counts supplied directly or inferred from `vehicle_types` metadata and per-station vehicle-type counts. An e-bike type with an invalid count makes the sensor unknown, not a partial sum.

`StationStatus` is the normalized, immutable station-state model. Extend its parsing path when adding a new GBFS field; do not make each entity independently interpret raw feed versions.

### Coordinator and polling

- `GbfsCoordinator` owns system-wide station-status polling and cached station metadata.
- Fetch `station_status.json` once per update, regardless of how many stations the user selected.
- `coordinator.data` holds only the selected stations present in the feed; `raw_status` keeps the whole feed for diagnostics. The coordinator relies on `always_update=False`, so a poll must not put anything into `data` that changes without the selected stations changing. Apply the feed ttl inside `_async_update_data`: a poll that leaves `data` unchanged notifies no listener.
- Preserve the default 60-second polling interval and respect a valid feed `ttl` when it is greater than the default, capped at `MAX_SCAN_INTERVAL` (300 seconds, the GBFS latency limit).
- Keep transient network failures within Home Assistant's coordinator retry/backoff behavior.
- Preserve diagnostics data such as raw station records and observed/published field names when changing the update pipeline.
- Do not move network I/O into individual entities.

### Entities and registry behavior

- Reuse the shared `GbfsEntity` base and `CoordinatorEntity` lifecycle. Both platforms set `PARALLEL_UPDATES = 0`, since the entities do no I/O.
- Keep device identifiers scoped by config-entry ID and station ID to avoid collisions between different operators.
- Keep unique IDs stable. Changing an entity's unique ID or device identifier is a migration-level change and must be deliberate.
- Entity availability must reflect coordinator update success and whether that station is present in current coordinator data.
- Optional sensors should be instantiated only when the feed actually exposes the relevant capability; avoid permanent `unknown` entities for unsupported fields.
- Only the bikes-available sensor should provide station map coordinates, so a station produces one map marker.
- Preserve the existing device-removal guard: a selected station's device must not be removable if it would be recreated on reload; devices for stations no longer selected may be removed.

## Making changes

### Adding or changing a GBFS field or sensor

1. Update the normalized `StationStatus` model and `StationStatus.from_feed` parsing in `coordinator.py`.
2. Add or update a `GbfsSensorEntityDescription` in `sensor.py`, including the correct translation key, value function, and optional/state-class metadata.
3. Ensure optional entities are gated by actual feed capability rather than fabricated defaults. Detect it over the whole feed with `feed_statuses()` at platform setup, never per poll: `data` holds only the selected stations.
4. Update relevant GBFS fixtures in `tests/fixtures/` and tests in the appropriate `tests/test_*.py` module.
5. Update `strings.json`, `translations/en.json`, `translations/es.json` and `translations/es-419.json` with matching keys and placeholders.
6. Add an entry for the translation key to `icons.json`; descriptions set no `icon=`, and `tests/test_quality_scale.py` fails without the entry.
7. Update the Entities and Supported feeds documentation.

For new numeric measurements, choose Home Assistant device class, unit, and `state_class` only when semantically correct. Preserve `measurement` semantics for continuously measured numeric values where appropriate; do not assign measurement metadata to timestamps or categorical values.

### Config flow and options

- Keep user-facing setup and station selection resilient to incomplete feeds and connection errors.
- Preserve the existing config-entry data/options contract unless a migration is included.
- Reconfigure keeps the entry's title. It checks duplicates against the other entries only (`_abort_if_unique_id_configured` would match the entry's own ID), ignored entries and legacy unique IDs with userinfo included. It updates the URL, unique ID and options together.
- Check duplicates again right before a flow creates or moves an entry, after any fetch or form, with no `await` between the check and the change. Home Assistant doesn't refuse a taken unique ID: creating an entry replaces the existing one and removes its devices, and moving an entry onto it leaves two entries with one ID.
- Test first setup, invalid/unreachable feeds, station selection, options changes, reconfigure, and reload behavior when affected.
- Keep user-visible strings in translation files rather than hardcoding them in Python.

### Translations

- Keep `strings.json` and language translation files structurally aligned.
- Supported languages: English (`en.json`), Spanish (`es.json`) and Latin American Spanish (`es-419.json`).
- `es-419.json` has the same text as `es.json`: Home Assistant loads `translations/<language>.json` for the exact configured language and never falls back from `es-419` to `es`. Edit both together; a test keeps them identical.
- Preserve placeholder names exactly across languages (for example, `{example_url}`).
- When adding a language, copy the key structure from `translations/en.json` and translate values only.

### Diagnostics and privacy

- Keep diagnostics useful for debugging feed and coordinator behavior.
- Write non-finite numbers a feed sends (`NaN`, `Infinity`, `-Infinity`) as the strings `"NaN"`, `"Infinity"` and `"-Infinity"`, so the downloaded file is valid JSON; Home Assistant would otherwise write bare literals that most JSON tools reject.
- Follow Home Assistant diagnostics conventions and redact credentials or other sensitive values if the data model ever introduces them.
- Do not add secrets, private tokens, or personal data to fixtures, logs, or diagnostics.

## Testing

- Tests use pytest and `pytest-homeassistant`.
- HTTP interactions must be mocked with the repository's `aioclient_mock` fixtures. The exception: when the mock can't reproduce the behavior under test (streaming, compression, a `Content-Length` sent before the body), a test may run a local `aiohttp_server` on loopback with `socket_enabled`.
- Reuse the existing GBFS 1.x/2.x and GBFS 3.0 fixture patterns (`mock_feeds`, `mock_feeds_v3`, and `config_entry`) where applicable.
- Add regression tests for bug fixes; do not rely only on manual Home Assistant testing.
- Put a value matrix in the unit test of the function that handles it; an end-to-end test through `hass` keeps one case per branch or stage. Fetch tests that need only a client session use the `fetch_session` fixture, not `hass`.
- Cover version-specific parsing, missing/optional fields, malformed data, timestamps, language selection, TTL behavior, coordinator failures, and entity availability when relevant.

## Code style

- Follow Ruff configuration in `pyproject.toml`; current target is Python 3.14.
- Enabled Ruff rule families include `B`, `E`, `F`, `I`, `SIM`, `UP`, and `W`; `E501` is ignored.
- Use `ruff format` formatting via `scripts/lint`.
- The code passes `mypy --strict` (`[tool.mypy]` in `pyproject.toml`). Fix types in source; don't add blanket ignores, and use a per-line `# type: ignore[code]` only with a comment saying why no real fix exists. mypy rejects an ignore without a code.
- In `config_flow.py`, `voluptuous` is imported at runtime and `probatio` under `TYPE_CHECKING`, both as `vol`. Home Assistant 2026.9 and later alias voluptuous to probatio and type schemas with it, while mypy reads the real voluptuous package. Keep that split until the minimum Home Assistant version is 2026.9 or later.
- Python indentation: 4 spaces. JSON, YAML, and TOML indentation: 2 spaces. Use LF line endings.
- Prefer clear typed functions and small parsing helpers. Keep version-specific parsing centralized.
- Follow current Home Assistant APIs and established patterns already used in this integration; avoid speculative compatibility abstractions.
- Comments and docstrings follow [Writing style](#writing-style): explain feed quirks and non-obvious invariants, preserving full correctness and edge-case clarity.

## Dependencies and CI

- Keep runtime dependencies minimal and justified; prefer Home Assistant-provided facilities.
- Dependency updates are managed by Renovate. Review compatibility and CI results rather than accepting automated updates blindly.
- Renovate caps Python (`allowedVersions` in `renovate.json`) at the version Home Assistant requires; the whole project, docs build included, uses that one version. A Home Assistant update that fails to install because its `requires-python` rose is the signal to raise the cap; then move the dev container, both workflows, Ruff `target-version`, the docs lock (change the image in `docs/requirements.in`'s lock command, then re-lock `docs/requirements.txt` with it) and the Python mentions in this file and `docs/development.md` together. Also raise `homeassistant` in `hacs.json` and the minimum Home Assistant version the docs state (the badge and install heading in `README.md`, `docs/index.md`, `docs/installation.md`) to the first Home Assistant release that requires the new Python. Once that minimum is 2026.9 or later, replace the `voluptuous`/`probatio` split in `config_flow.py` with `import probatio as vol`.
- GitHub Actions validates tests/style, Home Assistant/HACS metadata, documentation, and releases.
- Releases are automated by release-please, which keeps the version in `custom_components/gbfs/manifest.json`; see [Versions and releases](#versions-and-releases).

## Agent workflow

Before editing:

1. Inspect the target code, its callers, relevant fixtures/tests, and current documentation.
2. Identify which architectural invariant(s) the change could affect.
3. Prefer the smallest coherent change; avoid unrelated refactors.

While editing:

1. Keep feed-version compatibility and Home Assistant registry stability in mind.
2. Update tests, translations, and docs alongside behavior changes.
3. Keep all comments, docstrings, and documentation easy to read, concise, and technically accurate without over-explaining.
4. Do not add dependencies or change public entity IDs without a clear requirement.

Before finishing:

1. Run relevant tests and lint/format checks when the environment permits.
2. Review the diff for accidental changes, generated files, secrets, wordy documentation, and stale comments.
3. Report exactly what changed and which checks were run; call out anything not run or any remaining uncertainty.

## Documentation

### Writing style

Applies to README.md, AGENTS.md, docs and code comments.

- **Concise and direct:** no filler, conversational prose or over-explaining.
- **Scannable:** bullets, short tables and short paragraphs; essential commands and facts first.
- **Why, not what:** explain non-obvious choices, constraints and security rules; never narrate self-evident code.
- **Correct first:** never drop a constraint, error condition, edge case or exact command for brevity.
- **Voice:** plain second person, steps as commands, present tense; contractions are fine. No filler words (please, simply, just, easy, easily) and no wordplay.
- **Headings and bold labels:** sentence case; capitalize only the first word, proper nouns and acronyms. A README's title and each `##` heading start with an emoji (or the project's icon in the title); deeper headings don't.
- **Markdown:** `-` bullets, `**Term:** text` for definitions, no horizontal rules, GitHub alerts (`> [!NOTE]`, `> [!TIP]`, `> [!IMPORTANT]`, `> [!WARNING]`) for callouts outside `docs/`.
- **Code fences:** always name the language, one name each: `sh`, `js`, `ts`, `yaml`, `python`, `json`, and `text` for output, trees and diagrams. Never `bash`, `shell`, `javascript`, `typescript`, `yml`, `txt` or `py`.
- **Characters:** ASCII trees (`|--`, `` `-- ``, `|`) and flows (`->`); no box-drawing or arrow characters. Menu paths read **Settings** > **Devices & services**; name icons in words ("the three-dots menu").
- **English** only; no phase labels, scratch notes, obsolete comments or commented-out code.

### README

`README.md` is the landing page on GitHub and anywhere else it's shown (HACS, GHCR). It says what the project does and gets a user started; the docs site covers the rest.

- **Outline:** icon and name; badges; a summary paragraph; the docs pointer (`> 📖 **Full documentation at [host](url):** what's there.`); `✨ Features`; getting started; project-specific sections, each ending with a link to its docs page; `📖 Documentation`, a table with one row per docs page in nav order; `🤝 Contributing`; `📄 License`.
- **Features:** `- <emoji> **Name** — what it does.`
- **Badges:** one per line, in this order: CI status of each required check, latest release, docs site, license, then compatibility and stack. shields.io, lowercase labels (acronyms excepted), the product's logo where shields has one, ranges or majors rather than exact versions.
- **Links:** absolute URLs for docs pages, repository files and images, so the README works wherever it's shown.
- **Sync:** when a README section changes, update the docs page it summarizes in the same change.

### Docs site

- Material for MkDocs, from `docs/`, `overrides/` and `mkdocs.yml`, published at <https://gbfs-ha-integration.blunan.com/>. It must build with `mkdocs build --strict`; the `Docs` workflow runs it on every pull request.
- `docs/stylesheets/blunan-brand.css` is the vendored brand theme; never edit it by hand.
- The build tool is locked in `docs/requirements.txt`; regenerate it with the command in `docs/requirements.in`, on the Python version that `.github/workflows/docs.yml` installs.
- Link to repository files outside `docs/` with absolute GitHub URLs. Give headings that the README links to an explicit `{ #id }`.
- **Search and link previews:** `overrides/main.html` adds Open Graph tags to every page. On the home page it also adds the `WebSite` structured data that Google names the site from: `site_name`, with `extra.site_alternate_names` as fallbacks. Without it, Google can show the parent domain's name (www.blunan.com's) instead.
- **Page descriptions:** each page sets `description:` in its front matter: one plain sentence of about 110 to 160 characters, unique to the page. It's the search snippet and the link-preview text. No double quotes and no Markdown, since Material writes it into `<meta name="description">` unescaped, and no colon followed by a space, which breaks the YAML: MkDocs then drops the front matter without an error.
- **Icons and preview card:** `docs/favicon.ico` and `docs/assets/apple-touch-icon.png` exist because Google Search ignores SVG favicons; they're rendered from `docs/assets/icon-tile.svg`. `docs/assets/og-image.png` is rendered from `docs/assets/og-image.svg`. After changing either source or `site_name`, render them again from the repository root:

  ```sh
  docker run --rm -e DEBIAN_FRONTEND=noninteractive -v "$PWD/docs:/docs" -w /docs debian:trixie-slim sh -euc '
    apt-get update -qq
    apt-get install -qq -y --no-install-recommends ca-certificates curl icoutils librsvg2-bin woff2 >/dev/null
    for f in source-sans-3-latin-700-normal ibm-plex-mono-latin-500-normal; do
      curl -fsSL -o "/tmp/$f.woff2" "https://www.blunan.com/fonts/brand/$f.woff2"
      woff2_decompress "/tmp/$f.woff2"
    done
    mkdir -p /usr/local/share/fonts && mv /tmp/*.ttf /usr/local/share/fonts/
    for s in 16 32 48 180; do rsvg-convert -w "$s" -h "$s" -o "/tmp/$s.png" assets/icon-tile.svg; done
    icotool -c -o favicon.ico /tmp/16.png /tmp/32.png /tmp/48.png
    cp /tmp/180.png assets/apple-touch-icon.png
    rsvg-convert -w 2400 -h 1260 -o assets/og-image.png assets/og-image.svg
    chown "$(stat -c %u:%g .)" favicon.ico assets/apple-touch-icon.png assets/og-image.png
  '
  ```
- Keep README claims, docs, entity descriptions, translations, and actual implementation consistent. Update architecture, supported-feed, entity, configuration, or troubleshooting pages when behavior changes.
- Use concise examples that match current Home Assistant entity IDs and configuration.

Preview and build it in the first environment that works:

- **Dev container:** the commands below; VS Code forwards port 8000.
- **Throwaway container:** `docker run --rm -it -p 127.0.0.1:8000:8000 -v "$PWD:/work:ro" -w /work python:3.14-slim-trixie sh -c 'pip install -q --root-user-action=ignore --require-hashes -r docs/requirements.txt && mkdocs serve -a 0.0.0.0:8000'`. For the strict build, run `mkdocs build --strict --site-dir /tmp/site` instead of `mkdocs serve`, since the checkout is mounted read-only.
- **Local toolchain:** the commands below, with Python 3.14.

```sh
python3 -m venv .venv-docs
.venv-docs/bin/pip install --require-hashes -r docs/requirements.txt
.venv-docs/bin/mkdocs serve
.venv-docs/bin/mkdocs build --strict
```

### Docs formatting

Follow these rules on every edit under `docs/`, including files embedded with `--8<--`. They keep pages consistent and inside fonts' character set.

- **Characters:** Latin letters, digits, common punctuation, typographic quotes and dashes only. No box drawing (`├──`), arrows (`→`, `►`) or symbols (`⋮`, `✔`): the brand fonts lack them, so they render in a fallback font and break code-block alignment.
- **Diagrams:** ASCII in a `text` fence. Trees use `|--`, `` `-- `` and `|`; flows use `->`.
- **Menu paths:** write **Settings** > **Devices & services**. Name icons in words ("the three-dots menu").
- **Program output:** keep it ASCII, or paraphrase it.
- **Code fences:** always name the language, using one name per language: `sh`, `js`, `yaml`, `python`, `json`, and `text` for output and diagrams. Never `bash`, `shell`, `javascript`, `yml`, `txt` or `py`.
- **Callouts:** only `note`, `abstract`, `info`, `tip`, `success`, `question`, `warning`, `failure`, `danger`, `bug`, `example` and `quote`.
- **Emphasis:** bold or italic, never both at once.
- **Headings:** sentence case. Capitalize only the first word, proper nouns and acronyms. Proper nouns here: Home Assistant, GBFS, HACS, Marketplace, StationStatus and DataUpdateCoordinator.
- **Page outline:** each page has one `#` title that equals its nav label (the home page uses the project name), a summary paragraph before the first `##`, and heading levels that never skip.
- **Voice:** plain second person ("you"), steps as commands, present tense; contractions are fine. No filler words (please, simply, just, easy, easily) and no wordplay.

## Git and commits

- Always use the Conventional Commits specification.
- Never commit secrets, credentials, environment files, personal configuration or build artifacts.
- Keep pull requests focused and document intentional compatibility changes.

### Versions and releases

`main` takes squash merges only, so a PR's title becomes its commit on `main`, and release-please reads that title to pick the next version. A new version means what users install (`custom_components/gbfs/`) changed:

- `feat:`: new or changed behavior. Minor version.
- `fix:`, `perf:`, `revert:`: a bug fix, a performance improvement, or a reverted change. Patch version.
- `feat!:` / `fix!:`, or a `BREAKING CHANGE:` footer: a change that breaks existing setups, such as removing an entity or changing the config-entry contract without a migration. Major version.
- `docs:`, `ci:`, `chore:`, `refactor:`, `test:`, `build:`, `style:`: no version. Use these when what users install stays the same.

Renovate titles its updates `chore(deps):`, because the integration has no runtime dependencies, so they release nothing.

The `Release` workflow (`.github/workflows/release.yml`) runs release-please on every push to `main`. It keeps a release PR open (`chore(main): release X.Y.Z`) with the next version and its `CHANGELOG.md` entry. Merging that PR manually tags `vX.Y.Z` and publishes the GitHub release. The workflow uses a GitHub App token (`RELEASE_APP_CLIENT_ID` variable, `RELEASE_APP_PRIVATE_KEY` secret), not `GITHUB_TOKEN`, because a PR opened with `GITHUB_TOKEN` runs no workflows and the required checks (`Lint and pytest`, `Hassfest`, `HACS`, `Docs build`) would never report.

- Don't edit `CHANGELOG.md`, `.release-please-manifest.json`, or the `version` in `manifest.json` by hand; release-please updates them in its release PR.
- To correct a merged PR's type before its release, add the corrected message to that PR's description between a `BEGIN_COMMIT_OVERRIDE` line and an `END_COMMIT_OVERRIDE` line; release-please reads it instead of the commit. To force a version, end that message with a `Release-As: X.Y.Z` footer.
- This project doesn't publish pre-releases. Don't force a version with a suffix such as `0.3.0-rc1`: it would go out to every user as a normal stable release. release-please's `prerelease` option can't prevent that here, because it would also flag every 0.x release.
- Don't start a paragraph in a commit body with `feat:`, `fix:` or another type: release-please reads it as another commit.

## Security guardrails

- Never commit secrets, credentials, tokens, or private keys.
- Always validate untrusted input at appropriate boundaries.
- Always use parameterized queries and safe APIs for external input.
- Avoid logging sensitive information.
- Always follow least-privilege principles.
- Never disable security controls to bypass errors.
