# PR #1175 — exact-head cold-load recordings

Tested source commit: `1af8c4c718ec311ae1774b5f7f303c99e531e2bf` (unmodified tracked files).

Chromium via CDP, against the production frontend build served by the real Atlas backend at loopback, with a synthetic debug identity, no configured models/MCP servers, and chat history disabled. Browser cache was disabled. The saved theme was seeded in localStorage before navigation. HTTP 404 responses were injected for the selected per-theme stylesheet via CDP Fetch interception after a deliberate 350 ms hold; the successful control received the actual stylesheet.

| Case | Requested stylesheet | Settled theme | Hidden duration | Result |
| --- | --- | --- | ---: | --- |
| Light failure | Windows XP Luna | Light | 473 ms | PASS |
| Dark failure | DOS CGA | Dark | 546 ms | PASS |
| Successful control | Windows XP Luna | Windows XP Luna | 44 ms | PASS |

Hidden duration is the observed time between the document root visibility guard being applied and released, not the entire navigation time. The original saved theme survived in all three cases. Both failed links were removed, the root became visible, and application content rendered. No token generation was involved.

- [Light fallback recording](404-light/recording.gif)
- [Dark fallback recording](404-dark/recording.gif)
- [Successful control recording](success-light/recording.gif)
- [Machine-readable report](cold-load-report.json)
- [Capture script](cold-load.mjs) (browser path made configurable; requires a running loopback instance on port 8976)
- [Served bootstrap](served-bootstrap.js), byte-compared with the exact source head during the run.

The GIFs are assembled from the original CDP screencast JPEG frames using their observed timestamps (rounded to GIF's 10 ms granularity, with a final one-second hold). Original frames, settled PNGs and individual timing/network traces are included in each case directory. This is a Chromium check of HTTP 404 handling, not a Firefox or stalled-proxy qualification. No proposed timeout or close-control patches were included in the tested build.
