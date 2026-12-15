import re
import httpx
import respx
from kabooz.download.downloader import Downloader, _plan_chunks, _assemble_chunks


def make_track():
    from kabooz.models.track import Track
    return Track.from_dict({"id": 1, "title": "T", "duration": 100,
                            "track_number": 1, "media_number": 1})
def test_plan_chunks_even():
    r = _plan_chunks(1000, 250)
    assert r == [(0, 249), (250, 499), (500, 749), (750, 999)]

def test_plan_chunks_uneven():
    r = _plan_chunks(1001, 4)
    assert r[-1][1] == 1000
    for i in range(len(r) - 1):
        assert r[i][1] + 1 == r[i + 1][0]

def test_plan_chunks_last_truncated():
    r = _plan_chunks(1000, 300)
    assert r == [(0, 299), (300, 599), (600, 899), (900, 999)]


def test_plan_chunks_size_larger_than_total():
    r = _plan_chunks(3, 10)
    assert r == [(0, 2)]


def test_plan_chunks_exact_fit():
    r = _plan_chunks(500, 500)
    assert r == [(0, 499)]

def test_plan_chunks_min_size():
    # 1-byte chunks means one chunk per byte. Rare but valid.
    r = _plan_chunks(5, 1)
    assert r == [(0, 0), (1, 1), (2, 2), (3, 3), (4, 4)]

def test_plan_chunks_zero_total():
    assert _plan_chunks(0, 10) == [(0, 0)]

def test_assemble(tmp_path):
    c1 = tmp_path / "c.0"; c1.write_bytes(b"AAA")
    c2 = tmp_path / "c.1"; c2.write_bytes(b"BBB")
    dest = tmp_path / "out"
    _assemble_chunks([c1, c2], dest)
    assert dest.read_bytes() == b"AAABBB"
    assert not c1.exists()

def test_assemble_large(tmp_path):
    c1 = tmp_path / "c.0"; c1.write_bytes(b"X" * (3 * 1024 * 1024))
    c2 = tmp_path / "c.1"; c2.write_bytes(b"Y" * (2 * 1024 * 1024))
    dest = tmp_path / "out"
    _assemble_chunks([c1, c2], dest)
    assert dest.read_bytes() == b"X" * (3 * 1024 * 1024) + b"Y" * (2 * 1024 * 1024)

@respx.mock
def test_chunked_basic(tmp_path):
    url = "https://cdn.qobuz.com/f.flac"
    content = b"0123456789" * 1000
    respx.head(url).mock(return_value=httpx.Response(200, headers={"content-length": str(len(content))}))
    def handler(request):
        rh = request.headers.get("range", "")
        m = re.match(r"bytes=(\d+)-(\d+)$", rh)
        if m:
            s, e = int(m.group(1)), int(m.group(2))
            body = content[s:e+1]
            return httpx.Response(206, content=body, headers={"content-length": str(len(body))})
        return httpx.Response(200, content=content, headers={"content-length": str(len(content))})
    respx.get(url).mock(side_effect=handler)
    dl = Downloader()
    result = dl.download_track(track=make_track(), url_info={"url": url},
                               dest_dir=tmp_path, connections=4)
    assert result.path.read_bytes() == content

@respx.mock
def test_fallback_no_content_length(tmp_path):
    url = "https://cdn.qobuz.com/f.flac"
    content = b"Y" * 3000
    respx.head(url).mock(return_value=httpx.Response(200))
    respx.get(url).mock(return_value=httpx.Response(200, content=content,
                                                     headers={"content-length": str(len(content))}))
    dl = Downloader()
    result = dl.download_track(track=make_track(), url_info={"url": url},
                               dest_dir=tmp_path, connections=4)
    assert result.path.read_bytes() == content
