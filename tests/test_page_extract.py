import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from conftest import capture_events, open_log_propagation

from mr_data.online.page_extract import PageExtractor


class _SimpleHTMLHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/redirect":
            self.send_response(302)
            self.send_header("Location", "/landing")
            self.end_headers()
            return
        if self.path == "/no-charset":
            body = (
                "<!DOCTYPE html><html><head><title>No Charset Page</title></head>"
                "<body><article><h1>重要文章标题</h1>"
                "<p>这是页面的主要内容，应当被正确提取。</p></article></body></html>"
            ).encode("utf-8")
            self.send_response(200)
            # 故意不带 charset 参数，模拟老站行为
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(body)
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()
        self.wfile.write(
            b"""
<!DOCTYPE html>
<html>
<head><title>Test Page</title></head>
<body>
<nav>Navigation</nav>
<article>
<h1>Important Article</h1>
<p>This is the main content of the page. It should be extracted.</p>
<p>Second paragraph with more details.</p>
</article>
<footer>Footer</footer>
</body>
</html>
"""
        )

    def log_message(self, format, *args):
        pass


@pytest.fixture
def local_html_server():
    server = HTTPServer(("127.0.0.1", 0), _SimpleHTMLHandler)
    # poll_interval 默认 0.5s：shutdown() 需等下一轮 poll 才返回，5 个用例
    # teardown 合计 ~2.7s；调小后 teardown 降到 ~0.05s 级。
    thread = threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
    )
    thread.start()
    host, port = server.server_address
    yield f"http://{host}:{port}"
    server.shutdown()


def test_page_extractor_extracts_article(local_html_server):
    extractor = PageExtractor(max_length=500)
    page = extractor.extract(local_html_server)
    assert page is not None
    assert "Important Article" in page.text
    assert "main content" in page.text
    assert "Navigation" not in page.text
    assert "Footer" not in page.text
    assert page.url.rstrip("/") == local_html_server


def test_page_extractor_no_charset_falls_back_to_apparent_encoding(local_html_server):
    extractor = PageExtractor(max_length=500)
    page = extractor.extract(f"{local_html_server}/no-charset")
    assert page is not None
    assert "重要文章标题" in page.text
    assert "主要内容" in page.text


def test_page_extractor_follows_redirect(local_html_server):
    extractor = PageExtractor(max_length=500)
    page = extractor.extract(f"{local_html_server}/redirect")
    assert page is not None
    assert "Important Article" in page.text
    assert page.url == f"{local_html_server}/landing"


def test_page_extractor_invalid_url():
    extractor = PageExtractor()
    assert extractor.extract("") is None
    assert extractor.extract("not-a-url") is None


def test_page_extractor_truncation_logs_event(local_html_server, caplog, monkeypatch):
    """正文超长截断记录 web.extract_truncated（截断调查改进项 A4/C1），

    截尾带省略标记，truncated_chars 为最终返回文本长度（含标记）。"""
    open_log_propagation(caplog, monkeypatch)
    extractor = PageExtractor(max_length=50)

    page = extractor.extract(local_html_server)

    assert page is not None
    # 行为面：头部保留、尾部截掉（省略标记文案不锁，截断事实由下方事件断言兜底）。
    assert "Important Article" in page.text
    assert "Second paragraph" not in page.text
    truncated = capture_events(caplog, "web.extract_truncated")
    assert len(truncated) == 1
    details = truncated[0].details
    assert details["url"] == page.url
    assert details["original_chars"] > 50
    assert details["truncated_chars"] == len(page.text)
    assert details["truncated_chars"] < details["original_chars"]


def test_trafilatura_returns_none_falls_back_to_beautifulsoup(local_html_server, monkeypatch):
    """T-8 降级链①：trafilatura 抽不出正文（返回 None）→ BeautifulSoup 兜底生效。"""
    extractor = PageExtractor(max_length=500)
    monkeypatch.setattr(extractor, "_extract_with_trafilatura", lambda html: None)

    page = extractor.extract(local_html_server)

    assert page is not None
    assert "Important Article" in page.text


def test_trafilatura_raises_falls_back_to_beautifulsoup(local_html_server, monkeypatch):
    """T-8 降级链②：trafilatura 抛错 → 被 _extract_with_trafilatura 守卫接住

    返回 None → BeautifulSoup 兜底，extract 不穿透。"""
    extractor = PageExtractor(max_length=500)

    def _boom(html, **kwargs):
        raise RuntimeError("trafilatura exploded")

    monkeypatch.setattr("trafilatura.extract", _boom)

    page = extractor.extract(local_html_server)

    assert page is not None
    assert "Important Article" in page.text


def test_fetch_connection_error_returns_none_without_propagation(monkeypatch, caplog):
    """T-8 降级链③：requests 抛 ConnectionError → extract 返回 None 不穿透，

    记 web.page_fetch_failed 事件。"""
    open_log_propagation(caplog, monkeypatch)
    extractor = PageExtractor()

    def _boom(url, timeout, headers):
        raise ConnectionError("connection refused")

    monkeypatch.setattr("requests.get", _boom)

    assert extractor.extract("http://example.com/x") is None

    events = capture_events(caplog, "web.page_fetch_failed")
    assert len(events) == 1
    assert events[0].details["url"] == "http://example.com/x"
