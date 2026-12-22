"""Run with Python Playwright, Chromium, OpenSSL and the locally cached service image."""
import json
import os
import re
import ssl
import subprocess
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[1]
HOST = "sinapsi.insalata-fresca.ch"
SITE = "https://" + HOST
COLLECTOR = "analytics.insalata-fresca.ch"
WEBSITE = "bafaf651-4991-4284-9911-19354564cc5c"
IMAGE = "ghcr.io/umami-software/umami@sha256:3a7d6bc4a873db874c0674fd38cddb2507d416dc7beccacd19e2d196d02222a0"
CAMPAIGN = "utm_source=linkedin&utm_medium=social&utm_campaign=paper-launch"
GITHUB = "https://github.com/insalata-fresca/"
ESSAY = "03-the-trust-plane"
# Every public HTML page except 404.html must be in analytics.js (and the collector's allowlist).
TRACKED = re.search(
    r"(?m)^\s*const\s+pages\s*=\s*/\^\\/\(\?:([a-z0-9|-]+)\)\(\?:\\\.html\)\?\$/;",
    (ROOT / "analytics.js").read_text(),
).group(1).split("|")
PAGES = {name + ".html" for name in TRACKED}
PUBLIC_PAGES = {p.name for p in ROOT.glob("*.html")} - {"404.html"}


class Fixture(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_CONNECT(self):
        # Terminate every tunnel locally, including requests for external assets.
        self.send_response(200)
        self.end_headers()
        with self.server.tls.wrap_socket(self.connection, server_side=True) as stream:
            Fixture(stream, self.client_address, self.server)
        self.close_connection = True

    def respond(self):
        host = self.headers["Host"]
        path = urlsplit(self.path).path
        status, mime, body = 200, "text/html", b""
        if host == COLLECTOR:
            raw = self.rfile.read(int(self.headers.get("Content-Length", 0)))
            receipt = (self.command, self.path, dict(self.headers.items()), raw)
            self.server.received.append(receipt)
            self.server.history.append(receipt)
            if path == "/script.js":
                status = 503 if self.server.mode == "no-script" else 200
                mime, body = "application/javascript", self.server.script
            elif path == "/api/send":
                if self.command == "POST" and json.loads(raw)["payload"].get("name"):
                    if self.server.mode == "stall":
                        self.server.release.wait(10)
                    elif self.server.mode == "reject":
                        status = 503
                mime, body = "application/json", b"{}"
            else:
                status = 404
        elif host in (HOST, "preview.test"):
            if self.headers.get("Cookie") == "sentinel=private-marker":
                self.server.saw_site_cookie = True
            name = path.lstrip("/") or "index.html"
            if name == "analytics.js":
                mime, body = "application/javascript", (ROOT / name).read_bytes()
            elif name in PAGES or name == "404.html":
                body = (ROOT / name).read_bytes()
            else:
                status, body = 404, (ROOT / "404.html").read_bytes()
        self.send_response(status)
        if host == COLLECTOR:
            self.send_header("Access-Control-Allow-Origin", SITE)
            self.send_header("Access-Control-Allow-Methods", "POST")
            self.send_header("Access-Control-Allow-Headers", self.headers.get("Access-Control-Request-Headers", "content-type"))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Type", mime)
        self.end_headers()
        self.wfile.write(body)

    do_GET = do_POST = do_OPTIONS = respond


def verify(browser, server):
    context = browser.new_context(ignore_https_errors=True)
    context.add_cookies([dict(name="sentinel", value="private-marker", domain=".insalata-fresca.ch",
                              path="/", secure=True, httpOnly=True, sameSite="Lax")])
    page = context.new_page()
    session = context.new_cdp_session(page)
    session.send("Page.enable")
    activations = []
    session.on("Page.frameRequestedNavigation", lambda e: activations.append(e["url"]))

    def posts():
        return [json.loads(raw) for method, _, _, raw in server.received if method == "POST"]

    def check_posts(expected):
        for _ in range(100):
            if len(posts()) >= len(expected):
                break
            page.wait_for_timeout(20)
        assert posts() == [{"type": "event", "payload": dict(website=WEBSITE, hostname=HOST, **p)}
                           for p in expected], posts()

    assert PAGES == PUBLIC_PAGES, f"analytics.js allowlist mismatch: {sorted(PAGES ^ PUBLIC_PAGES)}"
    assert len(PAGES) >= 14 and "rattle-corridor-experiment.html" in PAGES
    notices = set()
    for name in sorted(PAGES):
        server.received.clear()
        page.goto(SITE + "/" + name + "?utm_source=linkedin&private-marker=yes#private-marker",
                  referer="https://elsewhere.test/private-marker")
        check_posts([dict(url="/" + name)])
        assert page.locator('script[defer][src="/analytics.js"]').count() == 1
        tracker = page.locator(f'script[src="https://{COLLECTOR}/script.js"]')
        assert tracker.get_attribute("data-website-id") == WEBSITE
        assert tracker.get_attribute("data-domains") == HOST
        notices.add(page.locator("footer details:has(#analytics-preference)").text_content())
        pref_btn = page.locator("footer details #analytics-preference")
        assert pref_btn.get_attribute("hidden") is None and pref_btn.is_enabled()
        assert pref_btn.text_content() == "Turn analytics off in this browser"
        assert all("cookie" not in {k.lower() for k in headers} and "private-marker" not in str((url, headers, raw))
                   for _, url, headers, raw in server.received)
    assert len(notices) == 1
    for tag, x_referer, x_origin in (
        ("x", "https://x.com/example/status/123", "https://x.com"),
        ("tco", "https://t.co/private-marker", "https://t.co"),
        ("gh", "https://github.com/alt-research/awesome-rattle/issues/58?private-marker=1", "https://github.com"),
        ("rattle", "https://rattle.to/docs/private-marker", "https://rattle.to"),
        ("hn", "https://news.ycombinator.com/item?id=12345", "https://news.ycombinator.com"),
    ):
        server.received.clear()
        page.goto(SITE + f"/rattle-corridor-experiment.html?private-marker={tag}#frag", referer=x_referer)
        check_posts([dict(url="/rattle-corridor-experiment.html", referrer=x_origin)])
        assert all("private-marker" not in str(r) for r in server.received)
    for tag, bad_referer in (
        ("self", SITE + "/index.html"),
        ("priv", "https://node.private/private-marker"),
        ("ip", "https://192.0.2.1/private-marker"),
        ("http", "http://github.com/private-marker"),
        ("ts", "https://node.ts.net/private-marker"),
    ):
        server.received.clear()
        page.goto(SITE + f"/rattle-corridor-experiment.html?private-marker=bad-{tag}#frag", referer=bad_referer)
        check_posts([dict(url="/rattle-corridor-experiment.html")])
        assert all("private-marker" not in str(r) for r in server.received)
    server.received.clear()
    page.goto(SITE + "/rattle-corridor-experiment.html")
    check_posts([dict(url="/rattle-corridor-experiment.html")])
    page.locator(f'a[href="{GITHUB}sinapsi-site/issues"]').first.click()
    check_posts([dict(url="/rattle-corridor-experiment.html")])
    page.goto(SITE + "/rattle-corridor-experiment.html?src=sshgw")
    check_posts([dict(url="/rattle-corridor-experiment.html"), dict(url="/rattle-corridor-experiment.html")])
    page.locator(f'a[href^="{GITHUB}sinapsi-sshgw/"]').first.click()
    check_posts([
        dict(url="/rattle-corridor-experiment.html"),
        dict(url="/rattle-corridor-experiment.html"),
        dict(url="/rattle-corridor-experiment.html", name="github_click", data={"repo": "sinapsi-sshgw"}),
    ])
    # Unlisted essays under sinapsi-design must not be misclassified as github_click.
    server.received.clear()
    page.goto(SITE + "/cervello.html")
    check_posts([dict(url="/cervello.html")])
    page.locator(f'.last a[href="{GITHUB}sinapsi-design/blob/main/21-the-private-memory-plane.md"]').click()
    page.wait_for_timeout(150)
    check_posts([dict(url="/cervello.html")])
    server.received.clear()
    page.goto(SITE + "/?" + CAMPAIGN + "&private-marker=x#private-marker", referer="https://www.linkedin.com/private-marker")
    landing = dict(url="/?" + CAMPAIGN, referrer="https://www.linkedin.com")
    check_posts([landing])
    page.locator('a[href="factory.html"]').first.click()
    check_posts([landing, dict(url="/factory.html")])
    assert all("private-marker" not in str(r) for r in server.received)
    server.received.clear()
    page.goto(SITE + "/")
    check_posts([dict(url="/")])

    profile = "https://github.com/insalata-fresca"
    page.locator(f'a[href="{profile}"]').first.click()
    assert page.url == profile
    check_posts([dict(url="/")])

    # Duplicate campaign keys invalidate the triple, including for named events.
    server.received.clear()
    page.goto(SITE + "/?" + CAMPAIGN + "&utm_medium=private-marker")
    check_posts([dict(url="/")])
    page.locator(f'a[href="{GITHUB}sinapsi-design"]').first.click()
    check_posts([dict(url="/"), dict(url="/", name="github_click", data={"repo": "sinapsi-design"})])

    for mode in ("no-script", "reject", "stall"):
        server.mode = mode
        for selector, destination, event in [
            (f'a[href="{GITHUB}sinapsi-design/blob/main/{ESSAY}.md"]', GITHUB + f"sinapsi-design/blob/main/{ESSAY}.md",
             dict(name="essay_click", data={"essay_slug": ESSAY})),
            (f'a[href="{GITHUB}sinapsi-mcp"]', GITHUB + "sinapsi-mcp", dict(name="github_click", data={"repo": "sinapsi-mcp"})),
            ("#mail", "mailto:", dict(name="contact_click")),
        ]:
            server.received.clear()
            page.goto(SITE + "/")
            expected = []
            if mode != "no-script":
                expected.append(dict(url="/"))
                check_posts(expected)
            server.release.clear()
            activations.clear()
            try:
                page.locator(selector).first.click(timeout=3000)
                page.wait_for_timeout(150)
                if destination == "mailto:":
                    assert len([u for u in activations if u.startswith(destination)]) == 1, activations
                else:
                    assert page.url == destination and activations.count(destination) == 1, activations
                if mode != "no-script":
                    expected.append(dict(url="/", **event))
                check_posts(expected)
                assert all("mailto:" not in str(r) and "@gmail" not in str(r) and "private-marker" not in str(r)
                           for r in server.received)
            finally:
                server.release.set()
    server.received.clear()
    server.mode = "normal"
    page.goto(SITE + "/")
    check_posts([dict(url="/")])
    page.locator("summary").filter(has_text="Site analytics").click()
    page.get_by_role("button", name="Turn analytics off in this browser").click()
    assert page.locator("#analytics-status").inner_text() == "Analytics are off in this browser."
    server.received.clear()
    assert page.evaluate("localStorage.getItem('umami.disabled')") == "1"
    page.goto(SITE + "/canon.html")
    assert page.locator("#analytics-status").text_content() == "Analytics are off in this browser."
    page.goto(SITE + "/rattle-corridor-experiment.html")
    assert page.locator("#analytics-status").text_content() == "Analytics are off in this browser."
    assert page.locator("#analytics-preference").text_content() == "Turn analytics on in this browser"
    page.goto(SITE + "/")
    page.reload()
    page.locator("#mail").click()
    page.locator('a[href*="/blob/main/"]').first.click()
    assert not server.received
    page.goto(SITE + "/")
    page.locator("summary").filter(has_text="Site analytics").click()
    page.get_by_role("button", name="Turn analytics on in this browser").click()
    check_posts([dict(url="/")])
    server.received.clear()
    requests = []
    page.on("request", lambda request: requests.append(request.url))
    for path, status in (("/404.html", 200), ("/missing", 404), ("/missing/page.html", 404)):
        assert page.goto(SITE + path).status == status
        assert not page.locator('script[src*="analytics"]').count()
        assert not any(urlsplit(url).path.endswith("/analytics.js") or urlsplit(url).hostname == COLLECTOR
                       for url in requests), requests
        assert not server.received
    page.goto("https://preview.test/")
    page.wait_for_timeout(200)
    assert not server.received
    assert server.saw_site_cookie
    assert {method for method, _, _, _ in server.history} == {"GET", "POST", "OPTIONS"}
    for method, path, headers, raw in server.history:
        assert path == ("/script.js" if method == "GET" else "/api/send")
        assert "cookie" not in {key.lower() for key in headers}
        assert "private-marker" not in str((path, headers, raw))
    assert [c["name"] for c in context.cookies()] == ["sentinel"]
    context.close()


def main():
    script = subprocess.check_output(["docker", "run", "--rm", "--pull=never", "--network", "none",
                                      "--entrypoint", "cat", IMAGE, "public/script.js"])
    with tempfile.TemporaryDirectory() as tmp, ThreadingHTTPServer(("127.0.0.1", 0), Fixture) as server:
        cert, key = Path(tmp) / "cert", Path(tmp) / "key"
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                        "-subj", "/CN=localhost", "-keyout", key, "-out", cert], check=True, stderr=subprocess.DEVNULL)
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        tls.load_cert_chain(cert, key)
        server.history = []
        server.saw_site_cookie = False
        server.tls = tls
        server.script, server.received, server.mode, server.release = script, [], "normal", threading.Event()
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            with sync_playwright() as api:
                browser = api.chromium.launch(executable_path=os.environ.get("UMAMI_TEST_CHROMIUM"), args=[
                    f"--proxy-server=http://127.0.0.1:{server.server_port}", "--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1",
                    "--ignore-certificate-errors", "--disable-quic", "--disable-background-networking"])
                verify(browser, server)
                print("PASS: isolated TLS, Chromium", browser.version, "and Umami 3.5.1")
                browser.close()
        finally:
            server.shutdown()


if __name__ == "__main__":
    main()
