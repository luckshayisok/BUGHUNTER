import gzip

from bughunter.crawler import extract_page_info, normalize_url, parse_sitemap, site_key


def test_normalize_url():
    assert normalize_url("/a/b?x=1#top", "https://Example.com/start") == "https://example.com/a/b?x=1"
    assert normalize_url("https://example.com:443") == "https://example.com/"
    assert normalize_url("http://example.com:80/x") == "http://example.com/x"
    assert normalize_url("mailto:hi@example.com") is None
    assert normalize_url("javascript:void(0)", "https://example.com/") is None
    assert normalize_url("tel:+911234", "https://example.com/") is None
    assert normalize_url("http://[bad", "https://example.com/") is None


def test_site_key_ignores_www():
    assert site_key("https://www.example.com/x") == site_key("https://example.com") == "example.com"
    assert site_key("blog.example.com") == "blog.example.com"


def test_parse_urlset_ignores_image_locs():
    xml = b"""<?xml version="1.0"?>
    <urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9"
            xmlns:image="http://www.google.com/schemas/sitemap-image/1.1">
      <url><loc> https://example.com/a </loc>
        <image:image><image:loc>https://example.com/pic.jpg</image:loc></image:image></url>
      <url><loc>https://example.com/b</loc></url>
    </urlset>"""
    assert parse_sitemap(xml) == (["https://example.com/a", "https://example.com/b"], [])


def test_parse_sitemap_index_and_gzip():
    xml = b"""<sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
      <sitemap><loc>https://example.com/s1.xml</loc></sitemap>
    </sitemapindex>"""
    assert parse_sitemap(gzip.compress(xml)) == ([], ["https://example.com/s1.xml"])


def test_extract_page_info():
    html = """<html><head><title> Home  </title>
      <link rel="stylesheet" href="http://cdn.example.com/s.css"><link rel="canonical" href="/x"></head>
      <body><svg><title>icon</title></svg>
      <a href="/a">A</a><a href="/a#again">A again</a><a href="mailto:x@y.z">mail</a>
      <a href="https://other.com/p">ext</a><img src="/img.png"><img src="data:image/png;base64,xx">
      </body></html>"""
    info = extract_page_info(html, "https://example.com/")
    assert info.title == "Home"
    assert info.links == ["https://example.com/a", "https://other.com/p"]
    assert "http://cdn.example.com/s.css" in info.resources
    assert "https://example.com/img.png" in info.resources
    assert "https://example.com/x" not in info.resources  # canonical is not a loaded file


def test_title_streamed_into_body_still_counts():
    html = "<html><head><meta charset='utf-8'></head><body><svg><title>icon</title></svg><title>Real</title></body></html>"
    assert extract_page_info(html, "https://example.com/").title == "Real"


def test_base_tag_changes_link_resolution():
    html = '<head><base href="https://example.com/docs/"></head><a href="page">p</a>'
    assert extract_page_info(html, "https://example.com/").links == ["https://example.com/docs/page"]


def test_cloudflare_email_links_are_not_followed():
    # Cloudflare's script turns these into mailto: links in the browser; the bare URL 404s for crawlers.
    html = ('<a href="/cdn-cgi/l/email-protection#a1d2d4d1d1ced3d5e1">Email us</a>'
            '<a href="/cdn-cgi/l/email-protection">x</a><a href="/about/">About</a>')
    assert extract_page_info(html, "https://example.com/").links == ["https://example.com/about/"]
