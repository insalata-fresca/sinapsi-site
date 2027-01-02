"""Page budget and hygiene checks for the static site. Standard library only.

Run: python3 tests/page_budget.py            (checks the working tree)
     python3 tests/page_budget.py --baseline REF   (also prints word counts at a git ref)

The rules come from docs/paper-style.md. Word counts describe the default view with
JavaScript on: closed <details>, inactive inspector panels (.pn) and inactive tab panels
are left out, and so is SVG text. Nav and footer sit outside <main> and never count.
"""
import re
import subprocess
import sys
import xml.etree.ElementTree as ET
from html.parser import HTMLParser
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

PILLAR = {"factory", "knowledge", "governance", "corridor", "control-room", "data-platform"}
DEEP = {"agents-md-ab-replay", "cervello", "duplicate-work-enforcement-pilot", "personal-data", "go-vs-csharp", "evidence", "experiments", "multi-agent-governance-study", "rattle-nats", "rattle-contract-adequacy", "rattle-corridor-experiment", "cross-provider-review-experiment", "review-gate"}
LONG = {"canon", "canon-field-audit"}
STORY = {"rattle-extended-core"}
REWORKED = DEEP | LONG | STORY
BUDGET = {**{p: 350 for p in PILLAR}, **{p: 550 for p in DEEP}, **{p: 750 for p in LONG}, **{p: 1500 for p in STORY}, "index": 1000}
BEFORE_VISUAL = 95
MAX_P = 55
MAX_SVG_TEXT = 9
MAX_SVG_BOX = 15

EM_DASHES = [chr(0x2014)] + ["&" + e for e in ("mdash;", "#8212;", "#x2014;", "#X2014;")]
SPACED_HYPHEN = re.compile(r"(?<=\S) - (?=\S)")
# Sinapsi is one person's lab: public text uses "I" or an impersonal voice, never "we".
# Case-sensitive on "us" so that "US" (United States) is not flagged.
ROYAL_PLURAL = re.compile(r"\b(?:[Ww]e(?:'(?:re|ve|ll|d))?|[Oo]ur(?:s|selves)?|[Uu]s)\b")
# Generic patterns that must never appear in public text: private IPv4 addresses,
# container ids and private key headers.
OPSEC = [
    ("private IPv4 address", re.compile(r"\b(?:10\.\d{1,3}|172\.(?:1[6-9]|2\d|3[01])|192\.168)\.\d{1,3}\.\d{1,3}\b")),
    ("container id", re.compile(r"\bCT\d{2,3}\b")),
    ("private key header", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
]
VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source", "track", "wbr",
        "path", "circle", "rect", "line", "polyline", "polygon", "ellipse", "use", "stop"}


class Node:
    def __init__(self, tag, attrs, parent):
        self.tag, self.attrs, self.parent, self.kids = tag, dict(attrs), parent, []

    def cls(self):
        return (self.attrs.get("class") or "").split()

    def text(self):
        return "".join(k if isinstance(k, str) else k.text() for k in self.kids)

    def walk(self):
        yield self
        for k in self.kids:
            if isinstance(k, Node):
                yield from k.walk()


class Tree(HTMLParser):
    def __init__(self, src):
        super().__init__(convert_charrefs=True)
        self.root = Node("#root", {}, None)
        self.cur = self.root
        self.feed(src)

    def handle_starttag(self, tag, attrs):
        node = Node(tag, attrs, self.cur)
        self.cur.kids.append(node)
        if tag not in VOID:
            self.cur = node

    def handle_startendtag(self, tag, attrs):
        self.cur.kids.append(Node(tag, attrs, self.cur))

    def handle_endtag(self, tag):
        n = self.cur
        while n is not self.root and n.tag != tag:
            n = n.parent
        if n is not self.root:
            self.cur = n.parent

    def handle_data(self, data):
        self.cur.kids.append(data)


def words(s):
    return [w for w in s.split() if re.search(r"[A-Za-z0-9]", w)]


def default_panels(main):
    """The .pn or tab panel that shows first in each group: data-default, else the first."""
    keep, groups = set(), {}
    for n in main.walk():
        if "pn" in n.cls() or n.attrs.get("role") == "tabpanel":
            groups.setdefault((id(n.parent), "pn" in n.cls()), []).append(n)
    for members in groups.values():
        chosen = [m for m in members if "data-default" in m.attrs] or members[:1]
        keep.update(id(m) for m in chosen)
    return keep


def visible_chunks(node, keep, svg=False):
    """Yield (kind, payload) in document order: ('t', text) for visible prose, ('v', node) at visuals."""
    for k in node.kids:
        if isinstance(k, str):
            if not svg:
                yield "t", k
            continue
        c = k.cls()
        if k.tag in ("script", "style", "template") or "hidden" in k.attrs:
            continue
        if k.tag == "svg" and "dg" in c or "stage" in c:
            yield "v", k
        if k.tag == "svg":
            continue
        if ("pn" in c or k.attrs.get("role") == "tabpanel") and id(k) not in keep:
            continue
        if k.tag == "details" and "open" not in k.attrs:
            for s in k.kids:
                if isinstance(s, Node) and s.tag == "summary":
                    yield "t", s.text()
            continue
        yield from visible_chunks(k, keep, svg)


def is_visible(node, keep):
    n = node
    while n is not None:
        c = n.cls()
        if n.tag in ("svg", "script", "style") or "hidden" in n.attrs:
            return False
        if ("pn" in c or n.attrs.get("role") == "tabpanel") and id(n) not in keep:
            return False
        if n.tag == "details" and "open" not in n.attrs and node.tag != "summary":
            return False
        n = n.parent
    return True


def measure(src):
    tree = Tree(src)
    main = next((n for n in tree.root.walk() if n.tag == "main"), None)
    if main is None:
        return None
    keep = default_panels(main)
    before, total, seen_visual = 0, 0, False
    for kind, payload in visible_chunks(main, keep):
        if kind == "v":
            seen_visual = True
            continue
        n = len(words(payload))
        total += n
        if not seen_visual:
            before += n
    return dict(tree=tree, main=main, keep=keep, total=total, before=before if seen_visual else None)


def prose_nodes(node, skip=("script", "style", "code", "pre")):
    for k in node.kids:
        if isinstance(k, str):
            yield k
        elif k.tag not in skip:
            for a in ("aria-label", "alt", "title"):
                if k.attrs.get(a):
                    yield k.attrs[a]
            if k.tag == "meta" and k.attrs.get("content"):
                yield k.attrs["content"]
            yield from prose_nodes(k, skip)


def check_links(pages, failures):
    ids = {}
    for name, m in pages.items():
        found = [n.attrs["id"] for n in m["tree"].root.walk() if n.attrs.get("id")]
        dup = sorted({i for i in found if found.count(i) > 1})
        if dup:
            failures.append(f"{name}: duplicate ids {dup}")
        ids[name] = set(found)
    for name, m in pages.items():
        for n in m["tree"].root.walk():
            href = n.attrs.get("href") if n.tag == "a" else None
            if href is None or re.match(r"^[a-z]+:|^//", href):
                continue
            path, _, frag = href.partition("#")
            target = name if path == "" else ("index.html" if path in ("./", "/", "index.html") else path.lstrip("/"))
            if not (ROOT / target).is_file():
                failures.append(f"{name}: broken link {href}")
            elif frag and target in ids and frag not in ids[target]:
                failures.append(f"{name}: missing fragment {href}")


def check_analytics(html, pages, failures):
    js = ROOT / "analytics.js"
    if not js.is_file():
        failures.append("analytics.js: missing tracker script")
        return
    m = re.search(
        r"(?m)^\s*const\s+pages\s*=\s*/\^\\/\(\?:([a-z0-9|-]+)\)\(\?:\\\.html\)\?\$/;",
        js.read_text(encoding="utf-8"),
    )
    if not m:
        failures.append("analytics.js: could not parse public page allowlist declaration")
        return
    allowed = {slug + ".html" for slug in m.group(1).split("|")}
    public = {p.name for p in html if p.name != "404.html"}
    for name in sorted(public - allowed):
        failures.append(f"{name}: missing from analytics.js allowlist")
    for name in sorted(allowed - public):
        failures.append(f"analytics.js: allowlist entry {name} has no matching HTML page")
    sitemap = ROOT / "sitemap.xml"
    if not sitemap.is_file():
        failures.append("sitemap.xml: missing")
    else:
        try:
            sm_root = ET.parse(sitemap).getroot()
        except ET.ParseError as exc:
            failures.append(f"sitemap.xml: invalid XML ({exc})")
        else:
            ns = "{http://www.sitemaps.org/schemas/sitemap/0.9}"
            prefix = "https://sinapsi.insalata-fresca.ch/"
            mapped = set()
            for loc in sm_root.findall(f".//{ns}loc"):
                url = (loc.text or "").strip()
                if not url.startswith(prefix):
                    failures.append(f"sitemap.xml: unexpected loc {url!r}")
                    continue
                rel = url[len(prefix):]
                mapped.add("index.html" if rel == "" else rel)
            for name in sorted(public - mapped):
                failures.append(f"{name}: missing from sitemap.xml")
            for name in sorted(mapped - public):
                failures.append(f"sitemap.xml: entry {name} has no matching HTML page")
    for name in sorted(public):
        m_page = pages.get(name)
        root = m_page["tree"].root if m_page is not None else Tree((ROOT / name).read_text(encoding="utf-8")).root
        has_script = any(
            n.tag == "script" and n.attrs.get("src") == "/analytics.js" and "defer" in n.attrs
            for n in root.walk()
        )
        if not has_script:
            failures.append(f"{name}: does not load <script defer src=\"/analytics.js\"></script>")
        has_ref = any(
            n.tag == "meta" and n.attrs.get("name") == "referrer" and n.attrs.get("content") == "strict-origin"
            for n in root.walk()
        )
        if not has_ref:
            failures.append(f"{name}: missing <meta name=\"referrer\" content=\"strict-origin\">")
        footer = next((n for n in root.walk() if n.tag == "footer"), None)
        details = next((n for n in footer.walk() if n.tag == "details"), None) if footer else None
        controls = {n.attrs.get("id"): n for n in details.walk() if n.attrs.get("id")} if details else {}
        pref = controls.get("analytics-preference")
        if pref is None or pref.tag != "button" or pref.attrs.get("type") != "button" or "disabled" in pref.attrs:
            failures.append(f"{name}: missing usable <button type=\"button\" id=\"analytics-preference\"> in <footer><details>")
        status = controls.get("analytics-status")
        if status is None or status.attrs.get("role") != "status":
            failures.append(f"{name}: missing #analytics-status[role=\"status\"] in <footer><details>")
    if (ROOT / "404.html").is_file():
        err_src = (ROOT / "404.html").read_text(encoding="utf-8")
        if "/analytics.js" in err_src or "analytics-preference" in err_src:
            failures.append("404.html: error page must not load analytics.js")


def check_shared_head(html, failures):
    """Every public page carries a link preview with an image and the same collapsible menu."""
    card = ROOT / "social-card.png"
    size = None
    if card.is_file():
        raw = card.read_bytes()
        if raw[:8] == b"\x89PNG\r\n\x1a\n":
            size = (int.from_bytes(raw[16:20], "big"), int.from_bytes(raw[20:24], "big"))
    if size != (1200, 630):
        failures.append(f"social-card.png: expected a 1200x630 PNG, found {size}")
    want = {
        "og:image": "https://sinapsi.insalata-fresca.ch/social-card.png",
        "og:image:width": "1200",
        "og:image:height": "630",
        "twitter:card": "summary_large_image",
    }
    menus = {}
    for p in html:
        if p.name == "404.html":
            continue
        nodes = list(Tree(p.read_text(encoding="utf-8")).root.walk())
        meta = {n.attrs.get("property") or n.attrs.get("name"): n.attrs.get("content") for n in nodes if n.tag == "meta"}
        for key, value in want.items():
            if meta.get(key) != value:
                failures.append(f"{p.name}: {key} is {meta.get(key)!r}, expected {value!r}")
        for key in ("og:title", "og:description", "og:url", "og:image:alt"):
            if not meta.get(key):
                failures.append(f"{p.name}: missing {key}")
        nav = next((n for n in nodes if n.tag == "nav" and "nav" in n.cls()), None)
        menu = next((n for n in nav.walk() if n.tag == "details"), None) if nav else None
        if menu is None:
            failures.append(f"{p.name}: page menu is not inside <nav class=\"nav\"><details>")
            continue
        menus.setdefault(tuple((a.attrs.get("href"), a.text()) for a in menu.walk() if a.tag == "a"), []).append(p.name)
    if len(menus) > 1:
        odd = sorted(min(menus.values(), key=len))
        failures.append(f"page menu differs between pages: {', '.join(odd)}")


def run():
    failures, rows = [], []
    html = sorted(p for p in ROOT.glob("*.html"))
    pages = {}
    for p in html:
        src = p.read_text(encoding="utf-8")
        m = measure(src)
        if m is not None:
            pages[p.name] = m
    # Hygiene over every text file the site or repo ships.
    texts = [p for p in ROOT.rglob("*") if p.is_file() and ".git" not in p.parts
             and p.suffix in (".html", ".md", ".js", ".css", ".xml", ".txt", ".py")]
    for p in texts:
        raw = p.read_text(encoding="utf-8")
        rel = p.relative_to(ROOT)
        for d in EM_DASHES:
            if d in raw:
                failures.append(f"{rel}: em dash {d!r}")
        if p.suffix == ".md":
            prose = re.sub(r"```.*?```", "", raw, flags=re.S)
            prose = re.sub(r"`[^`]*`", "", prose)
            for line in prose.splitlines():
                if SPACED_HYPHEN.search(line.lstrip(" -*>")):
                    failures.append(f"{rel}: spaced hyphen in {line.strip()[:70]!r}")
                for hit in ROYAL_PLURAL.finditer(line):
                    failures.append(f"{rel}: royal plural {hit.group(0)!r} in {line.strip()[:70]!r}")
        if p.suffix == ".html":
            for label, pattern in OPSEC:
                if pattern.search(raw):
                    failures.append(f"{rel}: {label} in public text")
    for name, m in pages.items():
        for t in prose_nodes(m["tree"].root):
            if SPACED_HYPHEN.search(t):
                failures.append(f"{name}: spaced hyphen in {t.strip()[:70]!r}")
            for hit in ROYAL_PLURAL.finditer(t):
                failures.append(f"{name}: royal plural {hit.group(0)!r} in {t.strip()[:70]!r}")
    check_links(pages, failures)
    check_analytics(html, pages, failures)
    check_shared_head(html, failures)

    for name, m in sorted(pages.items()):
        stem = name[:-5]
        if stem == "404":
            continue
        budget = BUDGET.get(stem)
        rows.append((stem, m["before"], m["total"], budget))
        if m["before"] is None:
            failures.append(f"{name}: no substantive visual (svg.dg or .stage) in <main>")
        elif m["before"] > BEFORE_VISUAL:
            failures.append(f"{name}: {m['before']} words before the first visual (max {BEFORE_VISUAL})")
        if budget is None:
            failures.append(f"{name}: no budget class; add it to tests/page_budget.py")
        elif m["total"] > budget:
            failures.append(f"{name}: {m['total']} default visible words (max {budget})")
        if stem not in REWORKED:
            continue
        main, keep = m["main"], m["keep"]
        for n in main.walk():
            if n.tag == "p" and is_visible(n, keep):
                w = len(words(n.text()))
                if w > MAX_P:
                    failures.append(f"{name}: visible paragraph of {w} words: {n.text().strip()[:60]!r}")
            if n.tag == "text":
                w = len(words(n.text()))
                if w > MAX_SVG_TEXT:
                    failures.append(f"{name}: SVG text of {w} words: {n.text().strip()[:60]!r}")
            if n.tag == "g" and "hit" in n.cls():
                w = len(words(" ".join(t.text() for t in n.walk() if t.tag == "text")))
                if w > MAX_SVG_BOX:
                    failures.append(f"{name}: SVG box {n.attrs.get('data-k')!r} holds {w} words (max {MAX_SVG_BOX})")
            c = n.cls()
            if ("pn" in c or n.attrs.get("role") == "tabpanel") and "hidden" in n.attrs:
                failures.append(f"{name}: panel hidden in markup; it must stay readable without JavaScript")
            if ("tour" in c or "hint" in c or "drawerbar" in c or "tabs" in c) and "hidden" not in n.attrs:
                failures.append(f"{name}: .{c[0]} must start hidden for the no-JS view")
            if n.tag == "details" and "drawer" in c and not n.attrs.get("id"):
                failures.append(f"{name}: drawer without a permanent id")
        src = (ROOT / name).read_text(encoding="utf-8")
        if 'src="stage.js"' not in src:
            failures.append(f"{name}: does not load stage.js")
        limits = [n for n in main.walk() if "limits" in n.cls()]
        if not any(is_visible(n, keep) for n in limits):
            failures.append(f"{name}: no visible limits box (Honest Labels)")
    return rows, failures


def baseline(ref):
    out = {}
    names = subprocess.run(["git", "-C", str(ROOT), "ls-tree", "--name-only", ref], capture_output=True,
                           text=True, check=True).stdout.split()
    for n in names:
        if n.endswith(".html"):
            src = subprocess.run(["git", "-C", str(ROOT), "show", f"{ref}:{n}"], capture_output=True,
                                 text=True, check=True).stdout
            m = measure(src)
            if m:
                out[n[:-5]] = (m["before"], m["total"])
    return out


def main():
    ref = sys.argv[sys.argv.index("--baseline") + 1] if "--baseline" in sys.argv else None
    rows, failures = run()
    base = baseline(ref) if ref else {}
    head = f"{'page':<19}{'before visual':>14}{'visible':>9}{'budget':>8}"
    if base:
        head += f"{'visible at ' + ref[:8]:>22}{'before visual at ' + ref[:8]:>26}"
    print(head)
    for stem, before, total, budget in rows:
        line = f"{stem:<19}{before if before is not None else '-':>14}{total:>9}{budget or '-':>8}"
        if base and stem in base:
            b_before, b_total = base[stem]
            line += f"{b_total:>22}{b_before if b_before is not None else '-':>26}"
        print(line)
    if failures:
        print(f"\nFAIL: {len(failures)} problem(s)")
        for f in failures:
            print("  " + f)
        sys.exit(1)
    print(f"\nPASS: {len(rows)} pages within budget; hygiene, opsec and link checks clean")


if __name__ == "__main__":
    main()
