"""Stage 6: actual generated audio and authenticated exact-file HTTP regression.

Only short original tones in pytest's isolated staging directory. FFmpeg never
receives owner files. This is encoded/decoded PCM evidence, not iOS or CarPlay
device-speaker evidence. No live network, database or production credentials.
"""
from array import array
from dataclasses import replace
import hashlib
import json
import math
import shutil
import subprocess
import pytest
from fastapi.testclient import TestClient
from web_stage.owner_media import OwnerStagingMusic
from web_stage.staging import create_staging
from web_stage.store import connect
from web_tests.provider import Provider
from web_tests.test_stage4_music import config, login, A, M


ENCODINGS = (
    (510, "mp3", 32000, 330, ["-c:a", "libmp3lame", "-b:a", "96k"]),
    (511, "m4a", 44100, 440, ["-c:a", "aac", "-b:a", "96k", "-movflags", "+faststart"]),
    (512, "mp3", 48000, 550, ["-c:a", "libmp3lame", "-q:a", "3"]),
    # Keep ordinary MP4 layout with moov at the tail: not all real sources are fast-start.
    (513, "m4a", 48000, 660, ["-c:a", "aac", "-b:a", "128k"]),
    (515, "mp3", 48000, 700, ["-c:a", "libmp3lame", "-b:a", "320k"]),
)


def run_tool(cmd):
    proc = subprocess.run(cmd, capture_output=True, timeout=30)
    assert proc.returncode == 0, proc.stderr.decode(errors="replace")[-2000:]
    return proc.stdout


@pytest.fixture
def encoded_pilot(config, monkeypatch):
    ffmpeg, ffprobe = shutil.which("ffmpeg"), shutil.which("ffprobe")
    if not ffmpeg or not ffprobe:
        pytest.skip("actual media encoder/decoder not present")
    owner, uid, batch = 890000000001, 27, "synthetic-stage6-audio"
    cfg = replace(config, allowed_ids=frozenset({owner}), admin_ids=frozenset({owner}))
    root = cfg.data_dir / "owner_media"
    root.mkdir()
    assets, manifest_rows = {}, []
    with connect(cfg.db_path) as db:
        db.execute("INSERT INTO users(id,telegram_id,username) VALUES(?,?,?)",
                   (uid, owner, "Synthetic owner"))
        db.execute("CREATE TABLE web_owner_pilot(owner_telegram_id INTEGER NOT NULL, owner_uid INTEGER NOT NULL, batch_id TEXT NOT NULL)")
        db.execute("INSERT INTO web_owner_pilot VALUES(?,?,?)", (owner, uid, batch))
        db.execute("CREATE TABLE web_owner_likes_map(source_id TEXT PRIMARY KEY, track_id INTEGER UNIQUE NOT NULL, audio_available INTEGER NOT NULL, fingerprint TEXT NOT NULL)")
        for tid, ext, rate, frequency, opts in ENCODINGS:
            file = root / (hashlib.sha256(str(tid).encode()).hexdigest() + "." + ext)
            run_tool([ffmpeg, "-nostdin", "-v", "error", "-f", "lavfi", "-i",
                      f"sine=frequency={frequency}:sample_rate={rate}:duration={60 if tid==515 else 2.2}",
                      "-threads", "1", *opts, str(file)])
            raw = file.read_bytes()
            info = json.loads(run_tool([ffprobe, "-v", "error", "-select_streams", "a:0",
                "-show_entries", "stream=codec_name,sample_rate:format=duration",
                "-of", "json", str(file)]))
            assert info["streams"][0]["codec_name"] == ("mp3" if ext == "mp3" else "aac")
            assert int(info["streams"][0]["sample_rate"]) == rate
            seconds = float(info["format"]["duration"])
            st = file.stat()
            assets[tid] = (file, raw, ext, frequency)
            manifest_rows.append(dict(track_id=tid, file=file.name,
                sha256=hashlib.sha256(raw).hexdigest(), size=st.st_size,
                mtime_ns=st.st_mtime_ns, device=st.st_dev, inode=st.st_ino,
                duration=seconds))
            db.execute("INSERT INTO tracks(id,title,artist,duration,status,uploaded_by,import_source) VALUES(?,?,?,?,?,?,?)",
                       (tid, f"Synthetic tone {frequency}", "Test artist", round(seconds),
                        "approved", uid, "web_local"))
            db.execute("INSERT INTO web_owner_likes_map VALUES(?,?,?,?)", (str(tid), tid, 1, "synthetic"))
            db.execute("INSERT INTO likes(user_id,track_id) VALUES(?,?)", (uid, tid))
        db.execute("INSERT INTO tracks(id,title,artist,duration,status,uploaded_by,import_source) VALUES(?,?,?,?,?,?,?)",
                   (514, "Unavailable test", "Test artist", 2, "approved", uid, "web_local"))
        db.execute("INSERT INTO web_owner_likes_map VALUES(?,?,?,?)", ("514", 514, 0, "synthetic"))
        db.execute("INSERT INTO likes(user_id,track_id) VALUES(?,?)", (uid, 514))
    manifest = cfg.data_dir / "owner-media.json"
    manifest.write_text(json.dumps(dict(owner_telegram_id=owner, batch_id=batch, assets=manifest_rows)),
                        encoding="utf-8")
    manifest.chmod(0o600)
    monkeypatch.setattr("web_stage.owner_media._read_only_mounts", lambda: {x[0] for x in assets.values()})
    return cfg, create_staging(cfg, owner_media_manifest=manifest), assets, ffmpeg


def test_sequential_encoded_audio_ranges_and_pcm(encoded_pilot, tmp_path, monkeypatch):
    cfg, app, assets, ffmpeg = encoded_pilot
    # Preparation only checks the targeted asset, never a full inventory scan.
    def forbidden(*args):
        raise AssertionError("prepare unexpectedly scans inventory")
    monkeypatch.setattr(OwnerStagingMusic, "available_ids", forbidden)
    provider = Provider()
    with TestClient(app, base_url=cfg.origin, follow_redirects=False) as c, provider.mock():
        assert c.get(M + "/stream/510", headers={"Range":"bytes=0-1"}).status_code == 401
        login(c, provider, cfg)
        headers = {"Accept-Encoding": "gzip, br", "Origin": cfg.origin}
        # MP3->AAC->MP3->MP3->ordinary AAC->MP3, repeat old source after other sources.
        time_order = [510, 511, 512, 510, 513, 512, 511]
        frequencies = []
        for n, tid in enumerate(time_order):
            file, raw, ext, freq = assets[tid]
            total = len(raw)
            mime = "audio/mpeg" if ext == "mp3" else "audio/mp4"
            prep = c.get(M + f"/prepare/{tid}")
            assert prep.status_code == 200, prep.text
            assert prep.json()["mime"] == mime
            assert prep.json()["track"]["id"] == tid
            url = prep.json()["url"]
            head = c.head(url, headers=headers)
            assert head.status_code == 200 and not head.content
            assert head.headers["content-length"] == str(total)
            assert head.headers["accept-ranges"] == "bytes"
            parts = []
            for range_header, start, end in [("bytes=0-1", 0, 1), ("bytes=2-", 2, total-1)]:
                h = {**headers, "Range":range_header}
                r = c.get(url, headers=h)
                assert r.status_code == 206 and r.content == raw[start:end+1]
                assert r.headers["content-range"] == f"bytes {start}-{end}/{total}"
                assert r.headers["content-length"] == str(end-start+1)
                assert r.headers["content-type"] == mime
                assert r.headers["cache-control"] == "private, no-store"
                assert r.headers["accept-ranges"] == "bytes"
                assert "content-encoding" not in r.headers
                rh = c.head(url, headers=h)
                assert rh.status_code == 206 and rh.content == b""
                assert rh.headers["content-range"] == r.headers["content-range"]
                assert rh.headers["content-length"] == r.headers["content-length"]
                parts.append(r.content)
            assert b"".join(parts) == raw
            full = c.get(url, headers=headers)
            assert full.status_code == 200 and full.content == raw
            assert full.headers["content-length"] == str(total)
            assert "content-encoding" not in full.headers
            assert full.headers["cache-control"] == "private, no-store"
            tail = c.get(url, headers={**headers, "Range":"bytes=-128"})
            assert tail.status_code == 206 and tail.content == raw[-128:]
            mid = c.get(url, headers={**headers, "Range":"bytes=100-199"})
            assert mid.status_code == 206 and mid.content == raw[100:200]
            matching = c.get(url, headers={**headers, "Range":"bytes=0-1", "If-Range":full.headers["etag"]})
            assert matching.status_code == 206 and matching.content == raw[:2]
            stale = c.get(url, headers={**headers, "Range":"bytes=0-1", "If-Range":'"old"'})
            assert stale.status_code == 200 and stale.content == raw
            unsat = c.get(url, headers={**headers, "Range":f"bytes={total}-"})
            assert unsat.status_code == 416 and unsat.headers["content-range"] == f"bytes */{total}"
            # Decode reconstruction of the actual authenticated HTTP bytes, not original file.
            received = tmp_path / f"received-{n}.{ext}"
            received.write_bytes(b"".join(parts))
            pcm = array("h")
            pcm.frombytes(run_tool([ffmpeg, "-nostdin", "-v", "error", "-i", str(received),
                "-map", "0:a:0", "-threads", "1", "-ac", "1", "-ar", "8000", "-f", "s16le", "pipe:1"]))
            assert len(pcm) >= 16000
            central = pcm[4000:12000]
            rms = math.sqrt(sum(x*x for x in central)/len(central))
            crossings = sum(a <= 0 < b for a,b in zip(central,central[1:]))
            assert rms > 1000, (tid, rms)
            assert abs(crossings-freq) < 8, (tid, crossings, freq)
            frequencies.append(crossings)
        assert len(frequencies) == 7
        assert c.get(M+"/prepare/514").status_code == 503
        # Session revocation takes effect on the next range even for a known URL.
        with connect(cfg.db_path) as db:
            db.execute("UPDATE web_sessions SET expires=0")
        assert c.get(M+"/stream/510",headers={"Range":"bytes=2-"}).status_code == 401
        assert c.get(M+"/prepare/510").status_code == 401
        login(c,provider,cfg)
        assert c.get(M+"/stream/510",headers={"Range":"bytes=2-"}).content == assets[510][1][2:]


def test_owner_stream_invalidated_between_requests(encoded_pilot):
    cfg, app, assets, _ = encoded_pilot
    provider = Provider()
    with TestClient(app,base_url=cfg.origin,follow_redirects=False) as c,provider.mock():
        login(c,provider,cfg)
        url=c.get(M+"/prepare/510").json()["url"]
        assert c.get(url,headers={"Range":"bytes=0-1"}).status_code == 206
        # Only the disposable tone file is altered. Actual owner originals are untouched.
        test_file, raw, _, _=assets[510]
        test_file.write_bytes(raw+b"x")
        assert c.get(url,headers={"Range":"bytes=2-"}).status_code == 503
        assert c.get(M+"/prepare/510").status_code == 503
        assert c.get(M+"/stream/511",headers={"Range":"bytes=0-1"}).content == assets[511][1][:2]
        with TestClient(app,base_url=cfg.origin,follow_redirects=False) as other:
            assert other.get(M+"/stream/511",headers={"Range":"bytes=0-1"}).status_code == 401

def test_real_local_http_disconnect_followed_by_fresh_range(encoded_pilot, monkeypatch):
    """Client abandons a long stream at the socket, then reads a different range.

    No remote network. Uvicorn uses an already-bound ephemeral loopback socket.
    Track response file-context cleanup to ensure a discontinued request does
    not leave the active file context stuck across subsequent playback.
    """
    import socket
    import threading
    import time
    from contextlib import asynccontextmanager
    from starlette.responses import FileResponse
    import uvicorn
    cfg, app, assets, _ = encoded_pilot
    provider = Provider()
    with TestClient(app, base_url=cfg.origin, follow_redirects=False) as c, provider.mock():
        login(c, provider, cfg)
        value = c.cookies.get("__Host-fm")
        assert value
    # The token belongs exclusively to this temporary synthetic session.
    original = FileResponse._open_file
    entered, closed = threading.Event(), threading.Event()

    @asynccontextmanager
    async def tracked_file(response):
        is_long = response.path == assets[515][0]
        try:
            async with original(response) as result:
                if is_long:
                    entered.set()
                yield result
        finally:
            if is_long:
                closed.set()

    monkeypatch.setattr(FileResponse, "_open_file", tracked_file)
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(("127.0.0.1", 0))
    listener.listen(8)
    port = listener.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, log_level="error", access_log=False,
                                            lifespan="off", timeout_graceful_shutdown=3))
    worker = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
    worker.start()
    try:
        until = time.monotonic() + 8
        while not server.started and time.monotonic() < until:
            time.sleep(.025)
        assert server.started
        sock = socket.create_connection(("127.0.0.1", port), timeout=5)
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
            sock.sendall((f"GET {M}/stream/515 HTTP/1.1\r\nHost: freedommusic.test\r\n"
                          f"Cookie: __Host-fm={value}\r\nRange: bytes=0-\r\nConnection: close\r\n\r\n").encode("ascii"))
            received = b""
            while b"\r\n\r\n" not in received:
                chunk = sock.recv(4096)
                assert chunk
                received += chunk
            assert received.startswith(b"HTTP/1.1 206")
            headers, sample = received.split(b"\r\n\r\n", 1)
            assert b"content-range: bytes 0-" in headers.lower()
            if not sample:
                sample = sock.recv(4096)
            assert sample and len(sample) < len(assets[515][1])
            assert sample == assets[515][1][:len(sample)]
            assert entered.wait(1)
            # Simulate skipping/connection loss. Do not consume the old response.
            sock.shutdown(socket.SHUT_RDWR)
        finally:
            sock.close()
        assert closed.wait(5), "abandoned response retained its file context"
        import httpx
        with httpx.Client(base_url=f"http://127.0.0.1:{port}", trust_env=False, timeout=5,
                          headers={"Host":"freedommusic.test", "Cookie":f"__Host-fm={value}"}) as client:
            response = client.get(M+"/stream/513", headers={"Range":"bytes=100-199"})
            assert response.status_code == 206 and response.content == assets[513][1][100:200]
            response = client.get(M+"/stream/515", headers={"Range":"bytes=409600-409999"})
            assert response.status_code == 206 and response.content == assets[515][1][409600:410000]
    finally:
        server.should_exit = True
        worker.join(timeout=8)
        listener.close()
        assert not worker.is_alive()
