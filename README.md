# sinapsi-site

Source of the site at https://sinapsi.insalata-fresca.ch/. Static pages, no build step.

Sinapsi is a personal engineering lab for agentic software delivery. The site is a case study of a platform approach to running AI agents:

- `index.html`: the overview, with the four-block architecture (the Sinapsi Dev Factory, the platform of services, applications and governance as code) and the two personal planes.
- `factory.html`, `governance.html`, `canon.html`, `knowledge.html`, `corridor.html`, `data-platform.html`, `control-room.html`, `evidence.html`: one deep dive each, built around a larger diagram and ending at the essay that argues it. `data-platform.html` is a design study, not a running system.
- `cervello.html`, `personal-data.html`: the two personal planes, the private memory plane and the photo and document vault, with status labels for what runs and what is gated.
- `canon-field-audit.html`, `go-vs-csharp.html`: measured field studies, each with its dates, samples and limits.
- `rattle-corridor-experiment.html`: a pre-registered experiment on the corridor's effect classifier, with its protocol and stop rules published before any result.

## Analytics and tests

`analytics.js` measures only the pages in its path allowlist, which must match the collector's site configuration. The field studies and the personal-plane pages are unmeasured: they ship without `analytics.js` and without the analytics notice. `tests/analytics_browser.py` reads the allowlist from `analytics.js` and checks both sides: measured pages send only the allowed envelopes, and every other page loads nothing from the collector. Run it with Python Playwright, Chromium, OpenSSL and the locally cached Umami image.

Dense pages follow the paper style in `docs/paper-style.md`: a short manifest, an interactive visual driven by `stage.js`, visible proof and limits, and drawers for depth. `tests/page_budget.py` checks its word budgets, the text floor and internal links; run it with plain Python 3.

Public text uses no em dashes, and names no internal hosts, addresses, private repositories, family or colleague names, or private folders.

Related repositories:

- [sinapsi-mcp](https://github.com/insalata-fresca/sinapsi-mcp): the MCP servers and shared libraries.
- [sinapsi-design](https://github.com/insalata-fresca/sinapsi-design): the design essays.
