# Paper style for public pages

How a dense page on this site is laid out, how much text it may show by default, and what it must never hide. `tests/page_budget.py` checks the numbers; the rest is review.

## The shape: manifest, stage, proof, drawers

1. **Manifest.** Breadcrumb, an eyebrow with a date or status stamp, a headline that states the verdict, and at most two sentences. Optional takeaway chips put a metric and its confounder side by side. A one-line provenance stamp says when and how the evidence was gathered, and says "AI-assisted" where that applies. Everything before the first visual stays within 95 words.
2. **Interactive stage.** The main visual comes next: an SVG diagram (a tall variant for phones, a wide one for desktops) or a grid of selectable controls. Selecting a block opens one inspector panel beside it, with Back, "N of M" and Next to walk the blocks in order. Tabs switch between views or slices of the same data.
3. **Proof and limits.** Compact numbers, meters, timelines and comparison cards. Every page keeps one visible limits box: what the evidence does not show.
4. **Drawers.** Depth goes into `<details class="drawer">` with a descriptive summary and an item count: verbatim source text, methods, full tables, chronologies. The page ends with the essay that argues it.

Never narrate a diagram below it, and never repeat a board as a second table.

## Budgets

| Measure | Limit |
| --- | --- |
| Words in `<main>` before the first visual (`svg.dg` or `.stage`) | 95 |
| Default visible words, pillar pages (factory, knowledge, governance, corridor, control room, data platform) | 350 |
| Default visible words, deep dives and evidence (cervello, personal data, Go and C#, evidence) | 550 |
| Default visible words, long constitutional or field pages (canon, canon field audit) | 750 |
| Default visible words, overview | 1000 |
| One visible paragraph, on reworked pages | 55 |
| One SVG `<text>` line | 9 |
| One selectable SVG block (`g.hit`) | 15 |

Default visible means the view with JavaScript on: closed drawers, inactive inspector panels, inactive tab panels and SVG text do not count. Navigation and footer sit outside `<main>`.

## Honest Labels

- Every status carries colour and a text label together: Enforced, Observes, Written rule, Design only, Running, Shadow, Gated, Unmeasured.
- A drawer may add depth, verbatim text or tables. It never holds a qualification whose absence would make visible text overclaim. A limit stays next to the claim it limits: in the same panel, the same tab, or the visible limits box.
- Keep every verified number with its denominator, range and date. Shorten the words around a number, never the number.

## Interaction, accessibility, print

- `stage.js` is the only script the pattern needs, with no libraries. It reads markup conventions:
  - `.stage` holds `.hit[data-k]` blocks and `.pn[data-for]` panels; one panel carries `data-default`; `data-order` sets the walk.
  - `.tabs[role=tablist]` buttons point at `[role=tabpanel]` elements by `aria-controls`; one panel carries `data-default`; each panel opens with a `.tabh` heading.
  - `details.drawer` needs a permanent `id`; a link to that id, or to anything inside it, opens it. A `.drawerbar` offers Expand all and Collapse all.
- Without JavaScript every panel, tab panel and drawer summary is readable: `.tour`, `.hint`, `.tabs` and `.drawerbar` start `hidden`, and no panel is hidden in markup.
- SVG blocks get `role="button"`, `tabindex="0"`, `aria-pressed` and `aria-controls`; Enter and Space select. Tabs follow the arrow keys. The step counter is an `aria-live` region.
- Touch targets are at least 44 pixels high. Motion respects `prefers-reduced-motion`.
- Printing opens every drawer and shows every panel.
- Every public HTML page (every root `*.html` page except `404.html`, matching `sitemap.xml`) loads `<meta name="referrer" content="strict-origin">` and `<script defer src="/analytics.js"></script>`, includes the standard `Site analytics` opt-out block (`#analytics-preference` and `#analytics-status`), and belongs to the allowlist in both `analytics.js` and the collector's configuration. Update the collector's allowlist first when adding a new page. `tests/page_budget.py` and `tests/analytics_browser.py` fail if any public page is missing from tracking, `sitemap.xml`, or the `analytics.js` allowlist (they check the site side, not the collector).

## Text floor

- No em dashes, in characters or entities, anywhere in HTML or Markdown.
- No spaced hyphen used as a dash in prose. Use a colon, a comma or a new sentence.
- No royal plural (`we`, `we're`, `we've`, `we'll`, `we'd`, `our`, `ours`, `ourselves`, `us`) in public text. Sinapsi is one person's lab: write in first-person singular (`I`, `my`) or direct impersonal voice.
- No operational details of a real system: no host names, addresses, target counts, key material, bypass techniques or open weaknesses. Describe the lesson, not the attack surface.

## Checks

```
python3 tests/page_budget.py                    # budgets, hygiene, opsec patterns, links
python3 tests/page_budget.py --baseline <ref>   # same, with word counts at a git ref
python3 tests/analytics_browser.py              # analytics allowlist, in Chromium
```
