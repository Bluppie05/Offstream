import base64
import importlib.util
import json
import os
import re
import sys
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
from urllib.parse import parse_qs, quote, urlsplit

import pytest
from markupsafe import escape
from werkzeug.security import check_password_hash
from werkzeug.exceptions import InternalServerError


APP_PATH = Path(__file__).resolve().parents[1] / "app.py"
OLD_ACCOUNT = {"Username": "legacy-user", "Password": "legacy-password"}
MEDIA_ROUTES = (("/player", ".mkv"), ("/thumbnail", ".mp4"), ("/mkv", ".mkv"), ("/avi", ".avi"))


def _authorization(username, password):
    encoded = base64.b64encode(f"{username}:{password}".encode("utf-8")).decode("ascii")
    return {"Authorization": f"Basic {encoded}"}


def _load_app(monkeypatch):
    spec = importlib.util.spec_from_file_location("offstream_under_test", APP_PATH)
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, module)
    spec.loader.exec_module(module)
    module.app.config["TESTING"] = True
    return module


@pytest.fixture
def media(tmp_path, monkeypatch):
    videos = tmp_path / "videos"
    thumbnails = tmp_path / "thumbnails"
    credentials = tmp_path / "credentials" / "account.json"
    videos.mkdir()
    thumbnails.mkdir()
    credentials.parent.mkdir()
    credentials.write_text(json.dumps(OLD_ACCOUNT), encoding="utf-8")
    (tmp_path / "settings.json").write_text(
        json.dumps({"the_movie_database_apikey": "test-fixture"}), encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("OFFSTREAM_VIDEOS_DIR", str(videos))
    monkeypatch.setenv("OFFSTREAM_THUMBNAILS_DIR", str(thumbnails))
    monkeypatch.setenv("OFFSTREAM_CREDENTIALS_FILE", str(credentials))
    monkeypatch.delenv("OFFSTREAM_SECRET_KEY", raising=False)
    module = _load_app(monkeypatch)

    def write_output(args, *, check):
        assert check is False
        output = Path(args[-1])
        if not output.exists():
            output.write_bytes(b"mock media output")
        return SimpleNamespace(returncode=0)

    ffmpeg = Mock(side_effect=write_output)
    search = Mock(return_value=[])
    monkeypatch.setattr(module, "subprocess", SimpleNamespace(run=ffmpeg))
    monkeypatch.setattr(module.movie, "search", search)
    monkeypatch.setattr(
        module, "socket",
        SimpleNamespace(gethostname=lambda: "offstream.test", gethostbyname=lambda host: "127.0.0.1"),
    )
    return SimpleNamespace(
        module=module, client=module.app.test_client(), headers=_authorization(*OLD_ACCOUNT.values()),
        videos=videos, thumbnails=thumbnails, credentials=credentials, ffmpeg=ffmpeg, search=search,
    )


@contextmanager
def _directory_link(link, target):
    if os.name == "nt":
        import _winapi

        _winapi.CreateJunction(str(target), str(link))
    else:
        link.symlink_to(target, target_is_directory=True)
    try:
        yield
    finally:
        if os.name == "nt":
            link.rmdir()
        else:
            link.unlink()


@pytest.mark.parametrize("route, query", [
    ("/", {}), ("/lib", {}), ("/settings", {}), ("/account", {}),
    ("/player", {"v": "clip.mp4"}), ("/thumbnail", {"v": "clip.mp4"}),
    ("/mkv", {"v": "clip.mkv"}), ("/avi", {"v": "clip.avi"}),
    ("/videos/clip.mp4", {}), ("/thumbnails/clip.mp4.jpg", {}),
])
def test_sensitive_routes_require_basic_auth(media, route, query):
    for extension in (".mp4", ".mkv", ".avi"):
        (media.videos / ("clip" + extension)).write_bytes(b"fixture")
    (media.thumbnails / "clip.mp4.jpg").write_bytes(b"poster")

    unauthenticated = media.client.get(route, query_string=query)
    assert unauthenticated.status_code == 401
    assert unauthenticated.headers["WWW-Authenticate"].startswith("Basic ")
    media.ffmpeg.assert_not_called()
    authenticated = media.client.get(route, query_string=query, headers=media.headers)
    assert authenticated.status_code == 200
    if route.startswith("/videos/"):
        assert authenticated.data == b"fixture"
    if route.startswith("/thumbnails/"):
        assert authenticated.data == b"poster"
    authenticated.close()


def test_account_post_requires_basic_auth(media):
    assert media.client.post("/account").status_code == 401


@pytest.mark.parametrize("route, extension", MEDIA_ROUTES)
@pytest.mark.parametrize("invalid_v", [None, "", " \t", "clip\x00.mp4"])
def test_missing_or_malformed_media_parameter_is_400(media, route, extension, invalid_v):
    query = {} if invalid_v is None else {"v": invalid_v}
    assert media.client.get(route, query_string=query, headers=media.headers).status_code == 400
    media.ffmpeg.assert_not_called()


@pytest.mark.parametrize("route, extension", MEDIA_ROUTES)
def test_rejects_paths_outside_the_library(media, route, extension):
    direct_neighbor = media.videos.parent / "secret.txt"
    direct_neighbor.write_bytes(b"local fixture")
    sibling_dir = media.videos.with_name("videos-secret")
    sibling_dir.mkdir()
    sibling_file = sibling_dir / ("neighbor" + extension)
    sibling_file.write_bytes(b"sibling fixture")

    invalid_paths = (
        "../secret.txt", r"..\secret.txt", "../videos-secret/" + sibling_file.name,
        str(sibling_file), "C:/media/clip" + extension, "C:clip" + extension,
        "/clip" + extension, "./clip" + extension, "nested/../clip" + extension,
        "nested/./clip" + extension, ".",
    )
    for candidate in invalid_paths:
        response = media.client.get(route, query_string={"v": candidate}, headers=media.headers)
        assert response.status_code == 403, candidate
    assert direct_neighbor.read_bytes() == b"local fixture"
    assert sibling_file.read_bytes() == b"sibling fixture"
    media.ffmpeg.assert_not_called()


@pytest.mark.parametrize("route, extension", MEDIA_ROUTES)
def test_non_file_media_is_404(media, route, extension):
    directory_name = "folder" + extension
    (media.videos / directory_name).mkdir()
    for candidate in ("missing" + extension, directory_name):
        response = media.client.get(route, query_string={"v": candidate}, headers=media.headers)
        assert response.status_code == 404
    media.ffmpeg.assert_not_called()


def test_directory_links_cannot_escape_video_or_thumbnail_roots(media):
    outside = media.videos.with_name("videos-secret")
    outside.mkdir()
    for extension in (".mp4", ".mkv", ".avi", ".jpg"):
        (outside / ("private" + extension)).write_bytes(b"private fixture")

    with _directory_link(media.videos / "linked", outside):
        for route, extension in MEDIA_ROUTES:
            response = media.client.get(
                route, query_string={"v": "linked/private" + extension}, headers=media.headers,
            )
            assert response.status_code == 403
        assert media.client.get("/videos/linked/private.mp4", headers=media.headers).status_code == 403

    nested = media.videos / "linked"
    nested.mkdir()
    video = nested / "private.mp4"
    video.write_bytes(b"video fixture")
    with _directory_link(media.thumbnails / "linked", outside):
        assert media.client.get("/thumbnails/linked/private.jpg", headers=media.headers).status_code == 403
        response = media.client.get("/thumbnail", query_string={"v": "linked/private.mp4"}, headers=media.headers)
        assert response.status_code == 403

    assert video.read_bytes() == b"video fixture"
    assert not (outside / "private.mp4.jpg").exists()
    for extension in (".mp4", ".mkv", ".avi", ".jpg"):
        assert (outside / ("private" + extension)).read_bytes() == b"private fixture"
    media.ffmpeg.assert_not_called()


def test_conversion_rejects_output_link_outside_the_library(media):
    source = media.videos / "clip.mkv"
    source.write_bytes(b"video fixture")
    outside = media.videos.with_name("videos-secret")
    outside.mkdir()

    with _directory_link(source.with_suffix(".mp4"), outside):
        for route in ("/player", "/mkv"):
            response = media.client.get(route, query_string={"v": source.name}, headers=media.headers)
            assert response.status_code == 403

    assert source.read_bytes() == b"video fixture"
    assert not list(outside.iterdir())
    media.ffmpeg.assert_not_called()


def test_nested_thumbnail_uses_absolute_paths_and_quotes_the_url(media):
    rel_path = "nested/- clip & 'preview' #.mp4"
    source = media.videos / rel_path
    source.parent.mkdir()
    source.write_bytes(b"video fixture")
    response = media.client.get("/thumbnail", query_string={"v": rel_path.replace("/", "\\")}, headers=media.headers)
    output = media.thumbnails / (rel_path + ".jpg")
    assert response.status_code == 200
    assert response.text == "/thumbnails/" + quote(rel_path, safe="/") + ".jpg"
    media.ffmpeg.assert_called_once_with([
        media.module.ffmpeg, "-n", "-i", str(source.resolve()), "-ss", "00:00:00.000", "-vframes", "1",
        str(output.resolve()),
    ], check=False)


@pytest.mark.parametrize("extension", [".MKV", ".AVI"])
def test_player_converts_only_the_final_extension_and_redirects(media, extension):
    filename = "clip.mkv & 'title' #" + extension
    source = media.videos / filename
    source.write_bytes(b"original")
    output = source.with_suffix(".mp4")

    response = media.client.get("/player", query_string={"v": filename}, headers=media.headers)
    location = urlsplit(response.headers["Location"])
    assert (response.status_code, location.path) == (302, "/player")
    assert parse_qs(location.query) == {"v": [output.name]}
    assert not source.exists()
    assert output.read_bytes() == b"mock media output"
    media.ffmpeg.assert_called_once_with([
        media.module.ffmpeg, "-n", "-i", str(source.resolve()), str(output.resolve()),
    ], check=False)


def test_player_keeps_a_replaced_source_after_conversion(media):
    source = media.videos / "clip.mkv"
    source.write_bytes(b"original source")
    replacement = b"replacement source that must remain"
    output = source.with_suffix(".mp4")

    def replace_source(args, *, check):
        assert check is False
        temporary = source.with_name("replacement.tmp")
        temporary.write_bytes(replacement)
        os.replace(temporary, source)
        Path(args[-1]).write_bytes(b"converted output")
        return SimpleNamespace(returncode=0)

    media.ffmpeg.side_effect = replace_source
    response = media.client.get("/player", query_string={"v": source.name}, headers=media.headers)

    location = urlsplit(response.headers["Location"])
    assert (response.status_code, location.path) == (302, "/player")
    assert parse_qs(location.query) == {"v": [output.name]}
    assert source.read_bytes() == replacement
    assert output.read_bytes() == b"converted output"


@pytest.mark.parametrize(("route", "filename"), [
    ("/player", ".mkv"), ("/player", ".avi"), ("/mkv", ".mkv"), ("/avi", ".avi"),
])
def test_conversion_rejects_a_filename_that_is_only_an_extension(media, route, filename):
    (media.videos / filename).write_bytes(b"source")
    response = media.client.get(route, query_string={"v": filename}, headers=media.headers)
    assert response.status_code == 400
    media.ffmpeg.assert_not_called()


def test_player_reuses_existing_mp4_and_keeps_the_source(media):
    source = media.videos / "clip.mkv"
    output = source.with_suffix(".mp4")
    source.write_bytes(b"original source")
    output.write_bytes(b"existing valid mp4")

    conversion_response = media.client.get("/mkv", query_string={"v": source.name}, headers=media.headers)
    player_response = media.client.get("/player", query_string={"v": source.name}, headers=media.headers)

    assert conversion_response.status_code == 200
    location = urlsplit(player_response.headers["Location"])
    assert (player_response.status_code, location.path) == (302, "/player")
    assert parse_qs(location.query) == {"v": [output.name]}
    assert source.read_bytes() == b"original source"
    assert output.read_bytes() == b"existing valid mp4"
    media.ffmpeg.assert_not_called()


def test_thumbnail_returns_500_when_ffmpeg_fails_without_output(media):
    source = media.videos / "clip.mp4"
    source.write_bytes(b"video")

    def fail_conversion(args, *, check):
        assert check is False
        return SimpleNamespace(returncode=1)

    media.ffmpeg.side_effect = fail_conversion

    response = media.client.get("/thumbnail", query_string={"v": source.name}, headers=media.headers)

    assert response.status_code == 500
    assert not (media.thumbnails / "clip.mp4.jpg").exists()


def test_thumbnail_reuses_a_valid_cache(media):
    source = media.videos / "clip.mp4"
    source.write_bytes(b"video")
    cached = media.thumbnails / "clip.mp4.jpg"
    cached.write_bytes(b"cached poster")

    response = media.client.get("/thumbnail", query_string={"v": source.name}, headers=media.headers)

    assert response.status_code == 200
    assert "/thumbnails/clip.mp4.jpg" in response.text
    media.ffmpeg.assert_not_called()


def test_media_page_skips_a_video_when_thumbnail_generation_fails(media, monkeypatch):
    (media.videos / "clip.mp4").write_bytes(b"video")

    def fail_thumbnail(_):
        raise InternalServerError()

    monkeypatch.setattr(media.module, "_generate_thumbnail", fail_thumbnail)
    response = media.client.get("/lib", headers=media.headers)

    assert response.status_code == 200


@pytest.mark.parametrize("poster_path", [
    "//evil.com/a.jpg", "/a.jpg?x=1", "/a.jpg#frag", '/" onclick="x', "/../bad.jpg",
])
def test_invalid_tmdb_poster_paths_fall_back_to_local_thumbnail(media, poster_path):
    source = media.videos / "movie.mp4"
    source.write_bytes(b"video")
    media.search.return_value = [SimpleNamespace(poster_path=poster_path, overview="Movie")]

    response = media.client.get("/lib", headers=media.headers)

    assert response.status_code == 200
    assert "/thumbnails/movie.mp4.jpg" in response.text
    assert "https://image.tmdb.org/t/p/w500" not in response.text


@pytest.mark.parametrize("returncode, output", [(1, b"partial output"), (0, None), (0, b"")])
def test_player_retains_original_when_conversion_fails(media, returncode, output):
    source = media.videos / "clip.mkv"
    source.write_bytes(b"original")

    def failed_conversion(args, *, check):
        if output is not None:
            Path(args[-1]).write_bytes(output)
        return SimpleNamespace(returncode=returncode)

    media.ffmpeg.side_effect = failed_conversion
    response = media.client.get("/player", query_string={"v": source.name}, headers=media.headers)
    assert response.status_code == 500
    assert source.read_bytes() == b"original"


def test_player_retains_original_if_output_is_an_alias_of_source(media):
    source = media.videos / "clip.avi"
    source.write_bytes(b"original")
    output = source.with_suffix(".mp4")
    os.link(source, output)

    response = media.client.get("/player", query_string={"v": source.name}, headers=media.headers)
    assert response.status_code == 500
    assert source.read_bytes() == b"original"
    assert output.read_bytes() == b"original"


def test_player_quotes_media_urls_without_converting_mp4(media):
    filename = "clip.mkv & 'title' #.mp4"
    source = media.videos / filename
    source.write_bytes(b"original")

    response = media.client.get("/player", query_string={"v": filename}, headers=media.headers)
    encoded = quote(filename, safe="/")
    assert response.status_code == 200
    assert f'poster="/thumbnails/{encoded}.jpg"' in response.text
    assert f'src="/videos/{encoded}"' in response.text
    assert source.read_bytes() == b"original"
    media.ffmpeg.assert_not_called()


@pytest.mark.parametrize("route", ["/mkv", "/avi"])
def test_conversion_route_rejects_wrong_suffix(media, route):
    source = media.videos / ("clip" + route.replace("/", ".") + ".mp4")
    source.write_bytes(b"original")
    response = media.client.get(route, query_string={"v": source.name}, headers=media.headers)
    assert response.status_code == 400
    assert source.read_bytes() == b"original"
    media.ffmpeg.assert_not_called()


def test_media_pages_escape_filenames_and_tmdb_fields(media, monkeypatch):
    local_name = "x' onmouseover='preview & sample.mp4"
    (media.videos / local_name).write_bytes(b"local video")
    (media.videos / "ignored directory").mkdir()
    synthetic_name = "<script>poster & sample.mp4"
    overview = "\"><script></script> & preview"
    poster_path = "/poster.jpg"
    poster_movie = SimpleNamespace(poster_path=poster_path, overview=overview)
    invalid_poster = SimpleNamespace(poster_path="https://example.invalid/poster.jpg", overview=overview)
    media.search.side_effect = lambda name: [poster_movie if "<script>" in name else invalid_poster]

    real_scandir = os.scandir

    @contextmanager
    def simulated_scan(path):
        with real_scandir(path) as entries:
            synthetic = SimpleNamespace(name=synthetic_name, is_file=lambda: True)
            yield [*entries, synthetic]

    with monkeypatch.context() as scanner:
        scanner.setattr(media.module.os, "scandir", simulated_scan)
        index = media.client.get("/", headers=media.headers)
        library = media.client.get("/lib", headers=media.headers)

    for response in (index, library):
        assert response.status_code == 200
        assert "<script>" not in response.text
        assert "<img src=x onerror=" not in response.text
        assert "decodeURIComponent" not in response.text
        assert "innerHTML" not in response.text
        assert str(escape(overview)) in response.text
        assert "ignored directory" not in response.text
    assert "&lt;script&gt;poster &amp; sample" in index.text
    assert str(escape("https://image.tmdb.org/t/p/w500" + poster_path)) in index.text
    assert "x&#39; onmouseover=&#39;preview &amp; sample" in library.text
    assert "/thumbnails/" + quote(local_name, safe="/") + ".jpg" in library.text
    assert "https://example.invalid/poster.jpg" not in library.text
    assert re.search(r'<a [^>]+href="/lib">Library</a>', index.text)
    assert re.search(r'<a [^>]+href="/">Movies</a>', library.text)


def _csrf_token(media):
    response = media.client.get("/account", headers=media.headers)
    assert response.status_code == 200
    return re.search(r'name="csrf_token" value="([^"]+)"', response.text).group(1)


@pytest.mark.parametrize("submitted_token", [None, "wrong-token", "非 ASCII"])
def test_account_rejects_missing_or_wrong_csrf(media, submitted_token):
    _csrf_token(media)
    before = media.credentials.read_bytes()
    form = {"username": "updated-user", "password": "updated-password"}
    if submitted_token is not None:
        form["csrf_token"] = submitted_token
    assert media.client.post("/account", data=form, headers=media.headers).status_code == 403
    assert media.credentials.read_bytes() == before


def test_account_requires_token_from_current_session(media):
    token = _csrf_token(media)
    another_client = media.module.app.test_client()
    form = {"username": "updated-user", "password": "updated-password", "csrf_token": token}
    assert another_client.post("/account", data=form, headers=media.headers).status_code == 403
    assert json.loads(media.credentials.read_text(encoding="utf-8")) == OLD_ACCOUNT


@pytest.mark.parametrize("invalid_field", ["username", "password"])
@pytest.mark.parametrize("invalid_value", [None, "", " \t"])
def test_account_rejects_blank_credentials_and_preserves_old_account(media, invalid_field, invalid_value):
    before = media.credentials.read_bytes()
    form = {"username": "updated-user", "password": "updated-password", "csrf_token": _csrf_token(media)}
    if invalid_value is None:
        form.pop(invalid_field)
    else:
        form[invalid_field] = invalid_value
    response = media.client.post("/account", data=form, headers=media.headers)
    assert response.status_code == 400
    assert "non-empty" in response.text
    assert media.credentials.read_bytes() == before
    assert media.client.get("/account", headers=media.headers).status_code == 200


def test_account_saves_hash_and_switches_authentication_immediately(media, monkeypatch):
    token = _csrf_token(media)
    username, password = "updated-用户", "updated-密码"
    response = media.client.post(
        "/account", data={"username": username, "password": password, "csrf_token": token}, headers=media.headers,
    )
    assert response.status_code == 200
    stored = json.loads(media.credentials.read_text(encoding="utf-8"))
    assert stored["Username"] == username
    assert stored["Password"].startswith(("scrypt:", "pbkdf2:"))
    assert stored["Password"] != password
    assert check_password_hash(stored["Password"], password)
    assert media.module.usrname == username
    assert media.client.get("/account", headers=media.headers).status_code == 401
    new_headers = _authorization(username, password)
    assert media.client.get("/account", headers=new_headers).status_code == 200
    assert sorted(media.credentials.parent.iterdir()) == [media.credentials]
    reloaded = _load_app(monkeypatch).app.test_client()
    assert reloaded.get("/account", headers=new_headers).status_code == 200
    assert reloaded.get("/account", headers=media.headers).status_code == 401


def test_account_keeps_disk_and_memory_in_sync_on_write_failure(media, monkeypatch):
    def fail_replace(source, destination):
        assert Path(source).parent == media.credentials.parent
        assert Path(destination) == media.credentials
        raise OSError("simulated replace failure")

    token = _csrf_token(media)
    monkeypatch.setattr(media.module.os, "replace", fail_replace)
    response = media.client.post(
        "/account", data={"username": "updated-user", "password": "updated-password", "csrf_token": token},
        headers=media.headers,
    )
    assert response.status_code == 500
    assert json.loads(media.credentials.read_text(encoding="utf-8")) == OLD_ACCOUNT
    assert media.client.get("/account", headers=media.headers).status_code == 200
    assert media.client.get("/account", headers=_authorization("updated-user", "updated-password")).status_code == 401
    assert sorted(media.credentials.parent.iterdir()) == [media.credentials]
