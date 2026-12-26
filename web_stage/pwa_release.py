"""Public frontend build fingerprint: only validated static bundle basenames."""
from html.parser import HTMLParser
from pathlib import Path
import re

FRONTEND_HEADER = "X-FreeDom-Frontend"
ASSET_NAME = re.compile(r"[A-Za-z0-9_-]{1,72}-[A-Za-z0-9_-]{8,64}\.(?:js|css)")

class _IndexAssets(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.names: set[str] = set()

    def handle_starttag(self, tag, attrs):
        values = dict(attrs)
        link = (values.get("src") if tag == "script" and values.get("type") == "module"
                else values.get("href") if tag == "link" and values.get("rel") == "stylesheet"
                else None)
        if isinstance(link, str) and link.startswith("/assets/"):
            name = link[len("/assets/"):]
            if ASSET_NAME.fullmatch(name):
                self.names.add(name)

def frontend_assets_header(dist: Path) -> str:
    """No absolute paths, query strings, data URLs, other resource names, or secrets."""
    try:
        index = dist / "index.html"
        if index.stat().st_size > 1_000_000:
            return ""
        parser = _IndexAssets()
        parser.feed(index.read_text(encoding="utf-8"))
        names = sorted(parser.names)
        if not names or len(names) > 12 or not any(name.endswith(".js") for name in names):
            return ""
        if any(not (dist / "assets" / name).is_file() for name in names):
            return ""
        return ",".join(names)
    except (OSError, UnicodeError, ValueError):
        return ""



def ios_standard_install_html(dist: Path) -> str:
    """Opt-in alternate install identity, same verified application bundle.
    Apple's standalone status-bar presentation is stored at installation.
    Both install identities now use the owner-confirmed standard status bar.
    """
    html = (dist / "index.html").read_text(encoding="utf-8")
    meta = '<meta name="apple-mobile-web-app-status-bar-style" content="black-translucent" />'
    original = 'rel="manifest" href="/assets/manifest.webmanifest"'
    title = '<meta name="apple-mobile-web-app-title" content="FreeDom Music" />'
    test_title = '<meta name="apple-mobile-web-app-title" content="FreeDom Test" />'
    if html.count(meta)+html.count(title)!=1 or html.count(original)!=1 or not (dist / "assets" / "manifest-ios-standard.webmanifest").is_file():
        raise ValueError("alternate install build missing")
    return html.replace(meta,test_title).replace(title,test_title).replace(original,'rel="manifest" href="/assets/manifest-ios-standard.webmanifest"')
