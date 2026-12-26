"""PWA local/static contract. No network, no browser account, no private caching."""
import json
from pathlib import Path
import pytest
from PIL import Image, ImageChops

ROOT = Path(__file__).resolve().parents[1]
ASSETS = ROOT / "web/public/assets"
MANIFEST = json.loads((ASSETS / "manifest.webmanifest").read_text(encoding="utf-8"))

def test_install_scope_and_identity():
    assert MANIFEST["id"] == MANIFEST["scope"] == MANIFEST["start_url"] == "/"
    assert MANIFEST["display"] == "standalone"
    assert MANIFEST["orientation"]=="portrait-primary"
    assert json.loads((ASSETS/"manifest-ios-standard.webmanifest").read_text(encoding="utf-8"))["orientation"]=="portrait-primary"
    assert MANIFEST["name"] == "FreeDom Music"
    assert MANIFEST["theme_color"] == MANIFEST["background_color"] == "#090a0d"

@pytest.mark.parametrize("filename,size", [
    ("fd-icon-192.png",192), ("fd-icon-512.png",512),
    ("fd-maskable-512.png",512), ("fd-apple-touch-180.png",180),
])
def test_local_png_icon(filename,size):
    with Image.open(ASSETS / filename) as icon:
        assert icon.format == "PNG"
        assert icon.size == (size,size)
        assert icon.mode == "RGB"
        assert icon.getpixel((0,0)) == (9,10,13)
        assert icon.getcolors(size*size) is not None
        assert len(icon.getcolors(size*size)) > 2

def test_maskable_foreground_inside_safe_circle():
    with Image.open(ASSETS / "fd-maskable-512.png") as icon:
        delta = ImageChops.difference(icon, Image.new("RGB", icon.size, "#090a0d"))
        bbox = delta.getbbox()
        assert bbox is not None
        # The foreground and antialias fringe are safely inside the central 80% diameter.
        for x in (bbox[0],bbox[2]-1):
            for y in (bbox[1],bbox[3]-1):
                assert ((x-255.5)**2+(y-255.5)**2)**.5 < 512*.4

def test_manifest_icons_are_local_and_real():
    assert {i["purpose"] for i in MANIFEST["icons"]} == {"any","maskable"}
    assert {i["sizes"] for i in MANIFEST["icons"]} == {"192x192","512x512"}
    for i in MANIFEST["icons"]:
        assert i["src"].startswith("/assets/")
        assert "/" not in i["src"][len("/assets/"):]
        assert i["type"] == "image/png"
        assert (ASSETS / Path(i["src"]).name).is_file()
    assert "shortcuts" not in MANIFEST  # No private/account-specific or callback start routes.

def test_html_references_manifest_apple_icon_and_safe_viewport():
    html = (ROOT / "web/index.html").read_text(encoding="utf-8")
    assert 'rel="manifest" href="/assets/manifest.webmanifest"' in html
    assert 'rel="apple-touch-icon" href="/assets/fd-apple-touch-180.png"' in html
    assert 'viewport-fit=cover' in html
    assert 'interactive-widget=resizes-content' in html

def test_no_worker_registration_or_private_cache_in_pwa_sources():
    # Deliberately no service worker: installing the shell must not create persistent
    # offline copies of authenticated JSON, OAuth responses, or audio.
    assert not list((ROOT / "web/public").rglob("*service-worker*"))
    assert not list((ROOT / "web/public").rglob("sw.js"))
    for source in (ROOT / "web/src").rglob("*"):
        if source.suffix in (".ts",".tsx",".js",".jsx"):
            assert "serviceWorker.register" not in source.read_text(encoding="utf-8")
