# Changelog

## [0.3.1](https://github.com/blunan/gbfs-ha-integration/compare/v0.3.0...v0.3.1) (2026-12-10)


### Bug Fixes

* build diagnostics from one poll and reject zoned IPv6 literals ([#54](https://github.com/blunan/gbfs-ha-integration/issues/54)) ([6163c66](https://github.com/blunan/gbfs-ha-integration/commit/6163c66a8298f8a7ffa86a833ff96f97a46b6223))
* close embedded-multicast and URL-masking gaps ([#49](https://github.com/blunan/gbfs-ha-integration/issues/49)) ([6163c66](https://github.com/blunan/gbfs-ha-integration/commit/6163c66a8298f8a7ffa86a833ff96f97a46b6223))
* decode padded UTF-16 and UTF-32 feeds and keep diagnostics valid JSON ([#48](https://github.com/blunan/gbfs-ha-integration/issues/48)) ([6163c66](https://github.com/blunan/gbfs-ha-integration/commit/6163c66a8298f8a7ffa86a833ff96f97a46b6223))
* re-check duplicate feeds before creating or moving an entry ([#50](https://github.com/blunan/gbfs-ha-integration/issues/50)) ([6163c66](https://github.com/blunan/gbfs-ha-integration/commit/6163c66a8298f8a7ffa86a833ff96f97a46b6223))
* show Spanish to es-419 users ([#47](https://github.com/blunan/gbfs-ha-integration/issues/47)) ([6163c66](https://github.com/blunan/gbfs-ha-integration/commit/6163c66a8298f8a7ffa86a833ff96f97a46b6223))

## [0.3.0](https://github.com/blunan/gbfs-ha-integration/compare/v0.2.1...v0.3.0) (2026-12-09)


### Features

* add entity icons and translated errors, and reload only on option changes ([#43](https://github.com/blunan/gbfs-ha-integration/issues/43)) ([b651573](https://github.com/blunan/gbfs-ha-integration/commit/b651573dc277fdf9833e2a21e8490643c97f0f30))
* change a system's feed URL without losing its stations ([#46](https://github.com/blunan/gbfs-ha-integration/issues/46)) ([b670f91](https://github.com/blunan/gbfs-ha-integration/commit/b670f91e4923b72b637e4f7e75c29f79b2f7b20f))

## [0.2.1](https://github.com/blunan/gbfs-ha-integration/compare/v0.2.0...v0.2.1) (2026-12-09)


### Bug Fixes

* cap feed responses at 32 MiB and ignore unsafe charsets ([#41](https://github.com/blunan/gbfs-ha-integration/issues/41)) ([45b3151](https://github.com/blunan/gbfs-ha-integration/commit/45b31514ef084639dfc478e3f605101135b57ce4))
* open the options flow when the entry isn't loaded ([#36](https://github.com/blunan/gbfs-ha-integration/issues/36)) ([4f8a6c0](https://github.com/blunan/gbfs-ha-integration/commit/4f8a6c0d89809455172a2fbcc6335f932c952a1d))
* poll station_status at least every 5 minutes ([#40](https://github.com/blunan/gbfs-ha-integration/issues/40)) ([2096770](https://github.com/blunan/gbfs-ha-integration/commit/2096770b94c20c718e692cf3a3b5d80b1d7b768c))
* skip malformed station values instead of failing the poll ([#38](https://github.com/blunan/gbfs-ha-integration/issues/38)) ([65933df](https://github.com/blunan/gbfs-ha-integration/commit/65933df9659845b6f1e28914dd90828fbcfe6cd8))
* validate feed URLs and keep credentials out of logs ([#39](https://github.com/blunan/gbfs-ha-integration/issues/39)) ([f8f3658](https://github.com/blunan/gbfs-ha-integration/commit/f8f36589fe4680e4119da5122ebff8b27d71570c))


### Performance Improvements

* update entities only when the selected stations change ([#42](https://github.com/blunan/gbfs-ha-integration/issues/42)) ([641bc36](https://github.com/blunan/gbfs-ha-integration/commit/641bc364dcf2306b4db94902c32607c883023a3b))

## [0.2.0](https://github.com/blunan/gbfs-ha-integration/compare/v0.1.0...v0.2.0) (2026-11-03)

- Support GBFS 3.0 feeds: renamed vehicle counts, RFC 3339 timestamps, and station and system names translated into Home Assistant's language ([#10](https://github.com/blunan/gbfs-ha-integration/pull/10)).
- Count e-bikes by vehicle type, so feeds with vehicle types but no `num_ebikes_available`, such as Buenos Aires' Ecobici, gain an E-bikes available sensor ([#10](https://github.com/blunan/gbfs-ha-integration/pull/10)).
- Allow deleting the devices of stations that are no longer selected ([#10](https://github.com/blunan/gbfs-ha-integration/pull/10)).
- Add a documentation site at [gbfs-ha-integration.blunan.com](https://gbfs-ha-integration.blunan.com/) ([#10](https://github.com/blunan/gbfs-ha-integration/pull/10)).
- Fix the manifest's documentation and issue tracker links, which pointed to a repository that doesn't exist.
- Fix a Hassfest failure by moving the example feed URL out of the translations and into a description placeholder.

## [0.1.0](https://github.com/blunan/gbfs-ha-integration/releases/tag/v0.1.0) (2026-11-03)

First release of the GBFS integration for Home Assistant.

- Set up from the UI, discovering a bike-share system's feeds from its `gbfs.json` URL.
- Sensors for available bikes, e-bikes and docks, disabled bikes and docks, occupancy, and last report time, plus renting and returning binary sensors.
- Diagnostics for troubleshooting feeds.
- Stable station identifiers and normalized feed URLs, which prevent duplicates.
- Local brand icons, and English and Spanish translations.
- Dev: test suite with pytest, and linting in CI.
