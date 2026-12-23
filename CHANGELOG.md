# Changelog

## [0.1.4] - 2026-12-23

### Added

- PostgreSQL packet-history storage alongside JSON Lines, with local instance scanning, manual connection details, and create-or-connect database setup.
- Secure PostgreSQL password storage in the operating system credential manager, encrypted connections by default, and localhost-only plaintext connections.
- App settings to enable or disable history saving, select the JSON Lines or PostgreSQL destination, and view the JSON file size.
- On-demand JSON-to-PostgreSQL sync that imports missing records, skips matching or repeated records, and never overwrites database entries.
- History graphs with compact time-axis labels, plus selected-device packet searches by date/time range with explicit, paged loading.
- Date-range and clear-all history deletion controls with confirmation prompts.
- GPL-3.0 licensing and updated setup, history, and database documentation with screenshots.

### Changed

- Package PostgreSQL and operating-system credential-manager dependencies in desktop builds.
- Clarify Apple Silicon and Intel macOS build labels.
