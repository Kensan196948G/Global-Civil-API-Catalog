import socket
from pathlib import Path

import pytest

from web.server import (
    DESIGN_HTML_PATH,
    ROOT,
    CatalogHTTPServer,
    category_counts,
    detect_lan_ip,
    filter_catalog,
    find_free_port,
    format_startup_banner,
    latest_verification,
    live_map_payload,
    parse_args,
    resolve_port,
    status_counts,
    write_port_lock,
)


def test_latest_verification_prefers_newer_record() -> None:
    results = [
        {
            "api_id": "A",
            "verified_at": "2026-01-01T00:00:00+09:00",
            "result": "failure",
        },
        {
            "api_id": "A",
            "verified_at": "2026-06-18T00:00:00+09:00",
            "result": "success",
        },
    ]

    assert latest_verification(results)["A"]["result"] == "success"


def test_claude_design_html_is_available() -> None:
    assert DESIGN_HTML_PATH.exists()
    text = DESIGN_HTML_PATH.read_text(encoding="utf-8")
    assert "Global Civil API Catalog" in text
    assert "__bundler/manifest" in text


def test_production_ui_sections_are_available() -> None:
    text = Path(ROOT / "web" / "static" / "index.html").read_text(encoding="utf-8")

    assert 'id="dashboard"' in text
    assert 'id="catalog"' in text
    assert 'id="live-map"' in text
    assert 'id="exports"' in text


def test_live_map_ui_has_base_map_and_opacity_controls() -> None:
    html = Path(ROOT / "web" / "static" / "index.html").read_text(encoding="utf-8")
    js = Path(ROOT / "web" / "static" / "app.js").read_text(encoding="utf-8")

    assert 'id="baseMapList"' in html
    assert 'id="overlayOpacity"' in html
    # Overlays must not be stacked on the base map by default.
    assert "setBaseMap" in js
    assert "tileLayer.addTo(state.map)" not in js


def test_dashboard_has_fitness_map_and_osm_base_variants() -> None:
    html = Path(ROOT / "web" / "static" / "index.html").read_text(encoding="utf-8")
    js = Path(ROOT / "web" / "static" / "app.js").read_text(encoding="utf-8")

    assert 'id="fitnessMap"' in html
    assert "renderFitnessMap" in js
    assert "採用ダッシュボード" in js
    # OSM live-connection base map variants from the design bundle.
    for catalog_id in ("OSM-TILE-001", "OSM-HOT", "OSM-CYCLOSM"):
        assert catalog_id in js


def test_ui_has_six_status_palette_and_design_enhancements() -> None:
    html = Path(ROOT / "web" / "static" / "index.html").read_text(encoding="utf-8")
    css = Path(ROOT / "web" / "static" / "styles.css").read_text(encoding="utf-8")
    js = Path(ROOT / "web" / "static" / "app.js").read_text(encoding="utf-8")

    # Six-status connection palette classes.
    for klass in (
        "statusColor-impl",
        "statusColor-full",
        "statusColor-verified",
        "statusColor-candidate",
        "statusColor-survey",
        "statusColor-hold",
    ):
        assert f".{klass}" in css
        assert klass in js

    # Fitness scatter axis ticks and design-spec coordinate mapping.
    assert "fitnessTick" in js
    assert "fitnessTick" in css
    assert "fitnessMap01" in js

    # Current-layer overlay badge on the live map.
    assert "currentLayerBadge" in js
    assert ".currentLayerBadge" in css

    # Light/dark theme toggle.
    assert 'id="themeToggle"' in html
    assert 'data-theme="dark"' in css
    assert "localStorage" in js

    # Sidebar nav count badges.
    assert 'id="navBadgeCatalog"' in html
    assert ".navBadge" in css
    assert "setNavBadges" in js


def test_catalog_links_are_scheme_validated() -> None:
    js = Path(ROOT / "web" / "static" / "app.js").read_text(encoding="utf-8")

    assert "function safeUrl" in js
    # Every dynamic href must go through safeUrl, not bare escapeHtml.
    assert 'href="${escapeHtml(' not in js
    assert 'href="${item.' not in js


def test_pwa_manifest_and_service_worker_available() -> None:
    static = ROOT / "web" / "static"
    html = (static / "index.html").read_text(encoding="utf-8")
    js = (static / "app.js").read_text(encoding="utf-8")

    assert (static / "manifest.webmanifest").exists()
    assert (static / "sw.js").exists()
    assert 'rel="manifest"' in html
    assert 'navigator.serviceWorker.register("/sw.js")' in js
    sw = (static / "sw.js").read_text(encoding="utf-8")
    assert '"/api/catalog"' in sw


def test_try_it_ui_and_accessibility_quick_wins_available() -> None:
    static = ROOT / "web" / "static"
    html = (static / "index.html").read_text(encoding="utf-8")
    js = (static / "app.js").read_text(encoding="utf-8")
    css = (static / "styles.css").read_text(encoding="utf-8")

    assert "runTryIt" in js
    assert 'data-try-url="' in js
    assert '"/api/v1/try-it"' in js
    assert ".tryItResult" in css
    assert 'class="skipLink" href="#mainContent"' in html
    assert 'id="mainContent"' in html
    assert (static / "icon.svg").exists()
    assert '"/icon.svg"' in (static / "manifest.webmanifest").read_text(encoding="utf-8")


def test_live_map_payload_uses_catalog_data() -> None:
    catalog = [
        {
            "id": "A",
            "name": "標準地図",
            "category": "地図",
            "provider": "Provider",
            "region": "JP",
            "endpoint_template": "https://example.test/{z}/{x}/{y}.png",
            "data_formats": ["XYZ Tile", "PNG"],
            "connection_status": "本格利用候補",
            "trust_rank": "A",
            "connection_priority": 5,
            "usage_summary": "summary",
            "sample_endpoint": "https://example.test/1/1/1.png",
            "official_url": "https://example.test",
            "license_note": "attribution",
        }
    ]
    results = [{"api_id": "A", "verified_at": "2026-06-18T00:00:00+09:00", "result": "success"}]

    payload = live_map_payload(catalog, results)

    assert payload["features"][0]["id"] == "A"
    assert payload["features"][0]["latest_verification"] == "success"
    assert payload["layers"][0]["tile_url"] == "https://example.test/{z}/{x}/{y}.png"


_SAMPLE_CATALOG = [
    {
        "category": "地図",
        "connection_status": "本格利用候補",
        "name": "標準地図",
    },
    {
        "category": "地図",
        "connection_status": "接続検証済",
        "name": "淡色地図",
    },
    {
        "category": "防災",
        "connection_status": "本格利用候補",
        "name": "洪水ハザード",
    },
]


def test_filter_catalog_by_category() -> None:
    result = filter_catalog(_SAMPLE_CATALOG, category="防災")
    assert len(result) == 1
    assert result[0]["name"] == "洪水ハザード"


def test_filter_catalog_by_status() -> None:
    result = filter_catalog(_SAMPLE_CATALOG, status="接続検証済")
    assert len(result) == 1
    assert result[0]["name"] == "淡色地図"


def test_filter_catalog_by_keyword() -> None:
    result = filter_catalog(_SAMPLE_CATALOG, keyword="標準")
    assert len(result) == 1
    assert result[0]["name"] == "標準地図"


def test_filter_catalog_no_match_returns_empty() -> None:
    result = filter_catalog(_SAMPLE_CATALOG, keyword="存在しないキーワード")
    assert result == []


def test_filter_catalog_multi_token_keyword_and_tags() -> None:
    catalog = [
        {
            "id": "A",
            "name": "標準地図",
            "category": "地図",
            "tags": ["map", "tile"],
            "connection_status": "本格利用候補",
            "usage_notes": "出典表記必須",
        },
        {
            "id": "B",
            "name": "洪水ハザード",
            "category": "防災",
            "tags": ["flood"],
            "connection_status": "接続候補",
            "usage_notes": "要キー",
        },
    ]
    assert filter_catalog(catalog, keyword="地図 tile") == [catalog[0]]
    assert filter_catalog(catalog, keyword="flood, 要キー") == [catalog[1]]


def test_filter_catalog_combined_filters() -> None:
    result = filter_catalog(_SAMPLE_CATALOG, category="地図", status="本格利用候補")
    assert len(result) == 1
    assert result[0]["name"] == "標準地図"


def test_status_counts_aggregates_correctly() -> None:
    catalog = [
        {"connection_status": "本格利用候補"},
        {"connection_status": "本格利用候補"},
        {"connection_status": "接続検証済"},
        {},
    ]
    counts = status_counts(catalog)
    assert counts["本格利用候補"] == 2
    assert counts["接続検証済"] == 1
    assert counts["未設定"] == 1


def test_category_counts_aggregates_correctly() -> None:
    catalog = [
        {"category": "地図"},
        {"category": "地図"},
        {"category": "防災"},
    ]
    counts = category_counts(catalog)
    assert counts["地図"] == 2
    assert counts["防災"] == 1


def test_find_free_port_returns_high_int() -> None:
    port = find_free_port("127.0.0.1")
    assert isinstance(port, int)
    assert port >= 1024


def test_resolve_port_returns_free_port_unchanged() -> None:
    free = find_free_port("127.0.0.1")
    assert resolve_port("127.0.0.1", free, auto_port=False) == free


def test_resolve_port_falls_back_when_in_use() -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as occupied:
        occupied.bind(("127.0.0.1", 0))
        occupied.listen()
        busy_port = occupied.getsockname()[1]

        resolved = resolve_port("127.0.0.1", busy_port, auto_port=True)

    assert resolved != busy_port
    assert resolved >= 1024


def test_resolve_port_raises_when_in_use_without_auto() -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as occupied:
        occupied.bind(("127.0.0.1", 0))
        occupied.listen()
        busy_port = occupied.getsockname()[1]

        with pytest.raises(OSError):
            resolve_port("127.0.0.1", busy_port, auto_port=False)


def test_detect_lan_ip_returns_dotted_string() -> None:
    ip = detect_lan_ip()
    assert isinstance(ip, str)
    assert "." in ip


def test_format_startup_banner_loopback_hides_lan_url() -> None:
    for host, url in (
        ("127.0.0.1", "http://127.0.0.1:8080"),
        ("127.0.0.2", "http://127.0.0.2:8080"),
        ("localhost", "http://localhost:8080"),
        ("::1", "http://[::1]:8080"),
    ):
        banner = format_startup_banner(host, 8080, "192.168.0.5")
        assert "LAN" not in banner
        assert "192.168.0.5" not in banner
        assert f"(local access only: {url})" in banner


def test_format_startup_banner_lan_bind_shows_lan_url() -> None:
    banner = format_startup_banner("0.0.0.0", 8080, "192.168.0.5")
    assert "(LAN: http://192.168.0.5:8080)" in banner


def test_parse_args_default_host_is_localhost(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CATALOG_HOST", raising=False)
    args = parse_args([])
    assert args.host == "127.0.0.1"


def test_parse_args_host_overridable_via_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CATALOG_HOST", "0.0.0.0")
    args = parse_args([])
    assert args.host == "0.0.0.0"


def test_write_port_lock_writes_port_number(tmp_path: Path) -> None:
    lock = tmp_path / "port.lock"
    write_port_lock(str(lock), 12345)
    assert lock.read_text(encoding="utf-8") == "12345\n"


def test_manage_ui_sections_are_available() -> None:
    html = Path(ROOT / "web" / "static" / "index.html").read_text(encoding="utf-8")

    assert 'id="navManage"' in html
    assert 'id="authArea"' in html
    assert 'id="loginButton"' in html
    assert 'data-view="manage"' in html
    assert 'id="manage"' in html
    assert 'id="entryForm"' in html
    assert 'id="reasonDialog"' in html
    assert 'id="versionsDialog"' in html
    assert 'id="auditRows"' in html


def test_manage_js_wires_rbac_api() -> None:
    js = Path(ROOT / "web" / "static" / "app.js").read_text(encoding="utf-8")

    assert "/auth/me" in js
    assert "/api/v1/entries" in js
    assert "/transitions" in js
    assert "/restore" in js
    assert "/api/v1/audit" in js
    # Client-side role checks are UX gating only; the server RBAC is
    # authoritative. The manage table escapes every dynamic value.
    assert "hasRole" in js
    assert "escapeHtml(item.id)" in js


def test_http_server_accept_queue_tolerates_bursts() -> None:
    """The accept queue must be far above socketserver's default of 5.

    Measured before the fix: 10 concurrent clients produced 66% connection
    errors (kernel reset) while 5 concurrent clients passed. This is an
    invariant on the production server class, not a functional detail.
    """
    assert CatalogHTTPServer.request_queue_size >= 128
