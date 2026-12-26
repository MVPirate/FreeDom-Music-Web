"""Stage 6 PWA build identity is public, bounded and never a private path."""
from web_stage.pwa_release import frontend_assets_header

def build(tmp_path,markup,files=()):
    assets=tmp_path/"assets"
    assets.mkdir()
    for name in files:
        (assets/name).write_text("public")
    (tmp_path/"index.html").write_text(markup,encoding="utf-8")
    return tmp_path

def test_html_module_and_css_match_actual_static_files(tmp_path):
    dist=build(tmp_path, """
      <script type="module" crossorigin src="/assets/index-ABCDEFG2.js"></script>
      <link rel="stylesheet" crossorigin href="/assets/index-ABCDEFG1.css">
      <script type="module" src="/assets/index-ABCDEFG2.js"></script>
    """,("index-ABCDEFG1.css","index-ABCDEFG2.js"))
    assert frontend_assets_header(dist)=="index-ABCDEFG1.css,index-ABCDEFG2.js"

def test_malformed_private_paths_and_nonentry_resources_excluded(tmp_path):
    dist=build(tmp_path, """
      <script type="module" src="/assets/index-ABCDEFG2.js"></script>
      <script type="module" src="https://elsewhere.test/assets/index-ABCDEFG3.js"></script>
      <script type="module" src="/assets/index-ABCDEFG4.js?private=token"></script>
      <script src="/assets/index-ABCDEFG5.js"></script>
      <script type="module" src="/assets/../index-ABCDEFG6.js"></script>
      <img src="/assets/index-ABCDEFG7.png">
      <link rel="prefetch" href="/assets/index-ABCDEFG8.js">
      <link rel="stylesheet" href="/api/private/index-ABCDEFG9.css">
    """,("index-ABCDEFG2.js",))
    assert frontend_assets_header(dist)=="index-ABCDEFG2.js"

def test_missing_generated_asset_fails_closed(tmp_path):
    dist=build(tmp_path,'<script type="module" src="/assets/index-ABCDEFG2.js"></script>')
    assert frontend_assets_header(dist)==""

def test_missing_or_unbounded_index_fails_closed(tmp_path):
    assert frontend_assets_header(tmp_path)==""
    (tmp_path/"index.html").write_bytes(b"x"*1_000_001)
    assert frontend_assets_header(tmp_path)==""

def test_no_module_or_too_many_assets_fail_closed(tmp_path):
    assets=[f"index-ABCDEFG{i:02}.js" for i in range(13)]
    dist=build(tmp_path,"".join(f'<script type="module" src="/assets/{f}"></script>' for f in assets),assets)
    assert frontend_assets_header(dist)==""
    (dist/"index.html").write_text('<link rel="stylesheet" href="/assets/index-ABCDEFG2.css">',encoding="utf-8")
    assert frontend_assets_header(dist)==""



def test_alternate_ios_install_preserves_bundle_and_original(tmp_path):
    import json
    from web_stage.pwa_release import ios_standard_install_html
    source = '<meta name="apple-mobile-web-app-status-bar-style" content="black-translucent" /><link rel="manifest" href="/assets/manifest.webmanifest"><script type="module" src="/assets/index-ABCDEFG2.js"></script>'
    dist=build(tmp_path,source,("index-ABCDEFG2.js","manifest-ios-standard.webmanifest"))
    alternate=ios_standard_install_html(dist)
    assert 'apple-mobile-web-app-status-bar-style' not in alternate
    assert 'manifest-ios-standard.webmanifest' in alternate
    assert '/assets/index-ABCDEFG2.js' in alternate
    assert (dist/'index.html').read_text(encoding="utf-8")==source
    assets = __import__("pathlib").Path(__file__).resolve().parents[1]/"web/public/assets"
    main=json.loads((assets/"manifest.webmanifest").read_text(encoding="utf-8"))
    alt=json.loads((assets/"manifest-ios-standard.webmanifest").read_text(encoding="utf-8"))
    assert alt["id"]==alt["start_url"]=="/?ios-layout=standard"
    assert alt["scope"]==main["scope"]=="/"
    assert alt["icons"]==main["icons"]
    assert alt["id"]!=main["id"]


def test_default_install_now_matches_owner_confirmed_standard_status_bar(tmp_path):
    from pathlib import Path
    from web_stage.pwa_release import ios_standard_install_html
    source=Path(__file__).resolve().parents[1]/"web"
    html=(source/"index.html").read_text(encoding="utf-8")
    assert 'apple-mobile-web-app-status-bar-style' not in html
    assert 'apple-mobile-web-app-title" content="FreeDom Music"' in html
    dist=build(tmp_path,html,("manifest-ios-standard.webmanifest",))
    alternate=ios_standard_install_html(dist)
    assert "apple-mobile-web-app-status-bar-style" not in alternate
    assert 'apple-mobile-web-app-title" content="FreeDom Test"' in alternate
