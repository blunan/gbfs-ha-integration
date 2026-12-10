---
description: Set up a development environment for GBFS for Home Assistant, run the tests, contribute code, work on the docs and release new versions.
---

# Contributing & releases

Guidelines for setting up a local development environment, running tests, contributing code, and releasing new versions.

## Development setup

Use the first option that works: the dev container, then a throwaway container, and a local toolchain only without Docker.

### Dev container (recommended)

The dev container provides an isolated environment pre-configured with Python 3.14, Home Assistant test fixtures, and development tooling.

Requirements: [Docker](https://www.docker.com/) and VS Code with the [Dev Containers](https://marketplace.visualstudio.com/items?itemName=ms-vscode-remote.remote-containers) extension.

1. Open the project repository in VS Code.
2. Select **Reopen in Container** when prompted.
3. Wait for the container to install dependencies.
4. Run `scripts/develop` in the container terminal to start Home Assistant at `http://localhost:8123`.

### Throwaway container

With Docker but without the dev container, run the linters, type check and tests in the dev container's image. The checkout is mounted read-only and copied inside, so nothing on your machine changes:

```sh
docker run --rm -v "$PWD:/src:ro" -w /work mcr.microsoft.com/devcontainers/python:3.14-trixie sh -c '
  tar -C /src --exclude=.git --exclude=.venv --exclude=.venv-docs -cf - . | tar -xf - &&
  scripts/setup && ruff check . && ruff format --check . && python3 -m mypy && scripts/test'
```

`ruff check` and `ruff format --check` only report problems; `scripts/lint` fixes them in the dev container. `python3 -m mypy` has no fixer: fix the types in source.

### Local toolchain

Without Docker, set up a local virtual environment with Python 3.14. You need pip 26.1 or later, which a new virtual environment on Python 3.14.10 or later includes. `scripts/setup` stops with an error on older pip and installs only releases at least 14 days old.

```sh
python3.14 -m venv .venv
source .venv/bin/activate
scripts/setup
```

## Helper scripts

| Script | Purpose |
|---|---|
| `scripts/setup` | Installs development and test dependencies from `requirements.txt`, only releases at least 14 days old (needs pip 26.1 or later) |
| `scripts/develop` | Starts Home Assistant in debug mode with the local integration loaded |
| `scripts/lint` | Formats and lints code using Ruff (`ruff check . --fix && ruff format .`), then runs the `mypy` strict type check |
| `scripts/test` | Runs the test suite via pytest, passing through any arguments (e.g., `scripts/test -k ttl`) |
| `scripts/audit-feeds` | Runs the URL check and internal-address guard against every system in MobilityData's catalog; `--sizes` also checks feed body sizes (needs the network; not run in CI) |

## Auditing feeds against the catalog { #audit-feeds }

`scripts/audit-feeds` fetches the `gbfs.json` of every system in MobilityData's catalog (`systems.csv`) and runs the integration's own feed resolution and guard on it:

```sh
scripts/audit-feeds [--catalog PATH_OR_URL] [--sizes]
```

- **Catalog:** defaults to `https://raw.githubusercontent.com/MobilityData/gbfs/master/systems.csv`.
- **Checks:** runs the config flow's URL check on each catalog URL (a URL it would reject counts as rejected), then reads each fetched `gbfs.json` as the integration does and runs the feed resolution and guard on it. A `gbfs.json` that a lenient JSON parse reads but the integration can't (a UTF-8 byte-order mark, or UTF-16 or UTF-32 without a declared charset) counts as rejected; one no parse can read (HTML, an empty body) counts as not fetched. A language block that lists both required feeds counts as station-based whatever their URL type, so a URL the integration would reject is reported.
- **Sizes (`--sizes`):** also fetches each station-based system's `station_information.json` and `station_status.json`, parses each with the integration's own code and prints the largest bodies against the 32 MiB cap (`MAX_FEED_BYTES`). A body over the cap, or one the integration rejects as invalid JSON or as not a JSON object (a body that fails to decode included), counts as a failure. An HTTP 200 with an empty body is an operator fault: it's listed separately and doesn't count, like an HTTP error. For information, it also reports bodies that a parser that differs (orjson, Home Assistant's default) would treat differently, for example integers beyond 64 bits. It adds about two requests per station-based system. Without the flag, the script runs as described here.
- **Output:** lists every system the checks would reject, every optional feed they would drop, and the count of systems not fetched, by reason.
- **Exit status:** 1 if any system is listed or, with `--sizes`, any body fails (not an empty body or an HTTP error), 0 otherwise. Systems it can't reach are reported but don't change the status.
- **Requirements:** the network and the dev environment; run `scripts/setup` first, for example in the dev container.
- **Load:** it limits connections per host (at most 4) and backs off on HTTP 429, for the `Retry-After` seconds (1 to 30; 5 when the header isn't 1 to 4 digits), then sends that host one request at a time for the rest of the run. It still loads operators' servers, so CI doesn't run it.

Run it when you change the guard or the URL checks.

## Running Home Assistant locally

`scripts/develop` runs Home Assistant using `config/configuration.yaml`:

```yaml
default_config:

logger:
  default: info
  logs:
    custom_components.gbfs: debug
```

All generated database files, logs, and `.storage` items in `config/` are excluded from git. Access the local instance at `http://localhost:8123`, complete the onboarding wizard, and add a test feed (such as Ecobici: `https://gbfs.mex.lyftbikes.com/gbfs/gbfs.json`).

To reload code edits, restart `scripts/develop` (Ctrl+C and re-run). To reset the test configuration completely, run `git clean -fdX config/`.

## Project structure

```text
.
|-- .devcontainer/                 Dev container configuration
|-- .github/workflows/             CI and release automation
|-- config/                        Local Home Assistant test configuration
|-- custom_components/gbfs/        Integration source code
|-- docs/                          Documentation source files
|-- overrides/                     Docs theme override: search and link-preview metadata
|-- scripts/                       Development helper scripts
|-- tests/                         pytest test suite and feed fixtures
|-- .release-please-manifest.json  The last released version, kept by release-please
|-- AGENTS.md                      Instructions for AI coding agents
|-- CHANGELOG.md                   What changed in each version, kept by release-please
|-- hacs.json                      HACS and Marketplace metadata
|-- mkdocs.yml                     Documentation site configuration
|-- pyproject.toml                 Tool settings (Ruff, mypy, pytest)
|-- release-please-config.json     Release settings: changelog sections and version files
|-- renovate.json                  Automated dependency update policy
`-- requirements.txt               Development dependencies
```

## Code style and formatting

Code style is enforced via Ruff and types via mypy; both are configured in `pyproject.toml`:

- **Rule sets:** Pyflakes (`F`), pycodestyle (`E`, `W`), isort (`I`), flake8-bugbear (`B`), flake8-simplify (`SIM`), and pyupgrade (`UP`) targeting Python 3.14.
- **Formatting:** Handled automatically by `ruff format`.
- **Types:** `mypy --strict` checks `custom_components/gbfs` and `scripts/`. Run it as `python3 -m mypy`, on its own or through `scripts/lint`: in the dev container image, `/usr/local/py-utils/bin` comes before `/usr/local/bin` on `PATH`, so a bare `mypy` runs the image's copy instead of the version pinned in `requirements.txt`. mypy has no fixer, so fix the types in source. Don't add blanket ignores; use a per-line `# type: ignore[code]` only with a comment saying why no real fix exists. mypy rejects an ignore without a code.
- **Indentation:** 4 spaces for Python; 2 spaces for JSON, YAML, and TOML; LF line endings.
- **Commits:** Use [Conventional Commits](https://www.conventionalcommits.org/), such as `fix:`, `docs:`, or `chore(deps):`. A pull request's title decides the next version; see the [release process](#release-process).

Run `scripts/lint` before committing changes.

## Testing

The test suite runs on pytest using `pytest-homeassistant`. All HTTP requests are mocked via `aioclient_mock`; tests make no real network calls. Run them through `scripts/test`, never a bare `pytest`, which in the dev container image runs the image's copy instead of the pinned one.

```sh
scripts/test                        # Run entire test suite
scripts/test tests/test_sensor.py   # Run single test module
scripts/test -k options             # Run tests matching an expression
```

### Test fixtures

- `mock_feeds`: Mocks GBFS 1.x/2.x feeds using sample responses in `tests/fixtures/`.
- `mock_feeds_v3`: Mocks GBFS 3.0 feeds with translations and ISO 8601 timestamps.
- `config_entry`: Pre-configured config entry instance tracking sample stations.

## Adding a sensor

1. **Extract data:** If adding a new field from GBFS, add an attribute to `StationStatus` in `coordinator.py` and parse it in `StationStatus.from_feed`.
2. **Define entity:** Add a `GbfsSensorEntityDescription` to `SENSORS` in `sensor.py`:

    ```python
    GbfsSensorEntityDescription(
        key="new_metric",
        translation_key="new_metric",
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda station: station.new_metric,
        optional=True,
    )
    ```

3. **Add translations:** Add the entity label to `strings.json`, `translations/en.json`, `translations/es.json` and `translations/es-419.json` (same text as `es.json`).
4. **Add tests:** Update fixture files in `tests/fixtures/` and add test assertions in `tests/test_sensor.py`.
5. **Update docs:** Document the new sensor in [Entities](entities.md) and [Supported feeds](feeds.md).

## Translations

UI strings and entity labels live in `strings.json` and `translations/<lang>.json`.

To add a new language, create `translations/<lang>.json` copied from `translations/en.json` and translate the string values. Maintain matching keys and placeholder tokens (`{example_url}`). Home Assistant loads only the exact language tag and falls back to English, never to the base language, so a regional variant such as `es-419` needs its own file.

## Working on documentation

The documentation site is built with Material for MkDocs. Preview it in the first environment that works:

1. **Dev container:** run the commands below; VS Code forwards port 8000.
2. **Throwaway container:** without the dev container, preview it on the same Python version as CI (`python-version` in `.github/workflows/docs.yml`):

    ```sh
    docker run --rm -it -p 127.0.0.1:8000:8000 -v "$PWD:/work:ro" -w /work python:3.14-slim-trixie \
      sh -c 'pip install -q --root-user-action=ignore --require-hashes -r docs/requirements.txt && mkdocs serve -a 0.0.0.0:8000'
    ```

    Browse to `http://127.0.0.1:8000`. To run the strict build in the container, use `mkdocs build --strict --site-dir /tmp/site`, since the checkout is mounted read-only.

3. **Local toolchain:** run the commands below with Python 3.14.

```sh
python3 -m venv .venv-docs
.venv-docs/bin/pip install --require-hashes -r docs/requirements.txt
.venv-docs/bin/mkdocs serve
```

To validate links and formatting strictly (matching CI):

```sh
.venv-docs/bin/mkdocs build --strict
```

### Updating documentation dependencies

Dependency hashes are pinned in `docs/requirements.txt` from `docs/requirements.in`. To upgrade, update the version in `docs/requirements.in` and re-lock using the command specified in the file's header. Renovate ignores both files (`ignorePaths` in `renovate.json`): it would bump the hashed pins one package at a time instead of resolving them together, and it can't re-run the lock command with its Python version and `--uploaded-prior-to` cutoff.

The lock is resolved on the Python version that `.github/workflows/docs.yml` installs; change both together.

## CI workflows

GitHub Actions runs these workflows:

| Workflow | Trigger | Description |
|---|---|---|
| **Test** (`test.yml`) | Pull requests, pushes to `main`, manual runs | Runs the Ruff linter, formatting checks, the strict type check (`python3 -m mypy`), and the full pytest suite (`scripts/test`) on Python 3.14. Installs only releases at least 14 days old. |
| **Validate** (`validate.yml`) | Pull requests, pushes to `main`, daily schedule, manual runs | Runs Home Assistant `hassfest` validation and HACS repository checks. |
| **Docs** (`docs.yml`) | Pull requests, pushes to `main` that change the docs site, manual runs | Runs `mkdocs build --strict`. Runs on `main` also deploy the site to GitHub Pages. |
| **Release** (`release.yml`) | Pushes to `main` | Runs release-please, which keeps the release pull request up to date and, once it's merged, tags the version and publishes the GitHub release. |

## Dependency updates

[Renovate](https://docs.renovatebot.com/) manages dependency updates according to `renovate.json`:

- Checks monthly (first Thursday).
- Minor and patch updates are grouped into a single pull request.
- Pinned actions use immutable commit hashes.
- Only releases at least 14 days old are proposed.
- Python stays at the version Home Assistant requires, docs build included: `allowedVersions` caps the dev container image and the CI `python-version` below 3.15. When a Home Assistant update fails CI because it needs a newer Python, raise the cap. Renovate then opens a `Python` pull request; in it:
    - Bump `target-version` in `pyproject.toml`.
    - Change the image in the lock command in `docs/requirements.in` to the new version, then re-lock `docs/requirements.txt` with it; see [Updating documentation dependencies](#updating-documentation-dependencies).
    - Update the Python version on this page and in `AGENTS.md`.
    - Raise `homeassistant` in `hacs.json` and the minimum Home Assistant version the docs state to the first Home Assistant release that requires the new Python. The docs state it in the badge and install heading of `README.md`, `docs/index.md` and `docs/installation.md`.
    - Once the minimum Home Assistant version is 2026.9 or later, replace the `voluptuous`/`probatio` split in `config_flow.py` with `import probatio as vol`.
- All dependency pull requests require manual review and passing CI before merging.
- Updates are titled `chore(deps):` and release nothing: the integration has no runtime dependencies, so they only change development tooling.

## Release process

Versions come from `.github/workflows/release.yml`, which runs [release-please](https://github.com/googleapis/release-please) on every push to `main`. Pull request titles follow [Conventional Commits](https://www.conventionalcommits.org/), and since `main` takes squash merges only, each title becomes the commit release-please reads:

- `feat:` (new or changed behavior) proposes a minor version, and `fix:`, `perf:`, or `revert:` a patch. `feat!:` or a `BREAKING CHANGE:` footer proposes a major.
- Other types (`docs:`, `ci:`, `chore:`, `refactor:`, `test:`, `build:`, `style:`) propose none.

release-please keeps a release pull request open with the next version and its `CHANGELOG.md` entry. That pull request also bumps the `version` in `custom_components/gbfs/manifest.json`, so don't change it by hand. When a version should go out, merge the release pull request. That tags `vX.Y.Z` and publishes the [GitHub release](https://github.com/blunan/gbfs-ha-integration/releases), which Marketplace and HACS then offer as an update.

The workflow uses a GitHub App token (the `RELEASE_APP_CLIENT_ID` variable and the `RELEASE_APP_PRIVATE_KEY` secret), not `GITHUB_TOKEN`, because a pull request opened with `GITHUB_TOKEN` runs no workflows, so the required checks would never report on it.
