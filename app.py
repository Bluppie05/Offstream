import hmac
import json
import os
import platform
import re
import secrets
import socket
import stat
import subprocess
import tempfile
import threading
from collections import namedtuple
from urllib.parse import quote

from flask import (
    Flask,
    abort,
    current_app,
    redirect,
    render_template,
    request,
    send_from_directory,
    session,
    url_for,
)
from flask_basicauth import BasicAuth
from readsettings import ReadSettings
from tmdbv3api import Movie, TMDb
from werkzeug.exceptions import BadRequest, Forbidden, HTTPException
from werkzeug.security import check_password_hash, generate_password_hash


data = ReadSettings("settings.json")
api = data["the_movie_database_apikey"]

tmdb = TMDb()
tmdb.api_key = str(api)
tmdb.language = 'en'
tmdb.debug = True

movie = Movie()


if(platform.system() == "Linux"):
    system = "linux"
    if(platform.architecture()[0] == "64bit" or platform.architecture()[0] == "32bit"):
        architecture = "amd64"
    elif(platform.architecture()[0] == "arm64"):
        architecture = "arm64"
    else:
        architecture = "amd64"
    ffmpeg = "./ffmpeg/"+system+"/"+architecture+"/ffmpeg"
elif(platform.system() == "Windows"):
    system = "windows"
    if(platform.architecture()[0] == "64bit"):
        architecture = "win64"
    elif(platform.architecture()[0] == "32bit"):
        architecture = "win32"
    else:
        architecture = "win64"
    ffmpeg = "ffmpeg\\"+system+"\\"+architecture+"\\ffmpeg.exe"
else:
    system = "linux"
    if(platform.architecture()[0] == "64bit" or platform.architecture()[0] == "32bit"):
        architecture = "amd64"
    elif(platform.architecture()[0] == "arm64"):
        architecture = "arm64"
    else:
        architecture = "amd64"
    ffmpeg = "./ffmpeg/"+system+"/"+architecture+"/ffmpeg"

app = Flask(__name__.split('.')[0], static_url_path="")
app.config.update(
    VIDEOS_DIR=os.environ.get("OFFSTREAM_VIDEOS_DIR", "videos"),
    THUMBNAILS_DIR=os.environ.get("OFFSTREAM_THUMBNAILS_DIR", "thumbnails"),
    CREDENTIALS_FILE=os.environ.get("OFFSTREAM_CREDENTIALS_FILE", "credentials.json"),
)
app.secret_key = os.environ.get("OFFSTREAM_SECRET_KEY") or secrets.token_hex(32)

with open(app.config["CREDENTIALS_FILE"], encoding="utf-8") as credentials_file:
    credentialdata = json.load(credentials_file)
usrname = str(credentialdata["Username"])
app.config.update(
    BASIC_AUTH_USERNAME=usrname,
    BASIC_AUTH_PASSWORD=str(credentialdata["Password"]),
)
credentials_lock = threading.Lock()


class HashedBasicAuth(BasicAuth):
    def check_credentials(self, username, password):
        if not username or not password:
            return False

        with credentials_lock:
            config = current_app.config
            stored_username = config["BASIC_AUTH_USERNAME"]
            stored_password = config["BASIC_AUTH_PASSWORD"]
        if not hmac.compare_digest(username.encode("utf-8"), stored_username.encode("utf-8")):
            return False

        if stored_password.startswith(("scrypt:", "pbkdf2:")):
            return check_password_hash(stored_password, password)
        return hmac.compare_digest(password.encode("utf-8"), stored_password.encode("utf-8"))


basic_auth = HashedBasicAuth(app)


def filter(fname):
        file_name = str(fname).casefold()
        file_name = str(file_name).replace(".mp4", "")
        file_name = str(file_name).replace(".mkv", "")
        file_name = str(file_name).replace(".webm", "")
        file_name = str(file_name).replace(".avi", "")
        file_name = str(file_name).replace(".", " ")
        file_name = str(file_name).replace("-", " ")
        file_name = str(file_name).replace("720p", "")
        file_name = str(file_name).replace("1080p", "")
        file_name = str(file_name).replace("480p", "")
        file_name = str(file_name).replace("144p", "")
        file_name = str(file_name).replace("720p", "")
        file_name = str(file_name).replace("torrent", "")
        file_name = str(file_name).replace("fullhd", "")
        file_name = str(file_name).replace("full", "")
        file_name = str(file_name).replace("hdts", "")
        file_name = str(file_name).replace("hd", "")
        file_name = str(file_name).replace("2019", "")
        file_name = str(file_name).replace("2020", "")
        file_name = str(file_name).replace("2018", "")
        file_name = str(file_name).replace("2017", "")
        file_name = str(file_name).replace("2016", "")
        file_name = str(file_name).replace("2015", "")
        file_name = str(file_name).replace("2014", "")
        file_name = str(file_name).replace("2013", "")
        file_name = str(file_name).replace("2012", "")
        file_name = str(file_name).replace("2011", "")
        file_name = str(file_name).replace("2010", "")
        file_name = str(file_name).replace("2009", "")
        file_name = str(file_name).replace("2008", "")
        file_name = str(file_name).replace("2007", "")
        file_name = str(file_name).replace("2006", "")
        file_name = str(file_name).replace("2005", "")
        file_name = str(file_name).replace("2004", "")
        file_name = str(file_name).replace("2003", "")
        file_name = str(file_name).replace("2002", "")
        file_name = str(file_name).replace("2001", "")
        file_name = str(file_name).replace("2000", "")
        file_name = str(file_name).replace("xvid", "")
        file_name = str(file_name).replace("etrg", "")

        return file_name


def resolve_safe_path(base_dir, user_path):
    if not isinstance(user_path, str) or not user_path.strip() or "\x00" in user_path:
        abort(400)

    normalized = user_path.replace("\\", "/")
    parts = [part for part in normalized.split("/") if part]
    if normalized.startswith("/") or any(
        part in (".", "..") or re.match(r"^[A-Za-z]:", part) for part in parts
    ):
        abort(403)
    if os.name == "nt" and any(":" in part or part.endswith((".", " ")) for part in parts):
        abort(403)

    try:
        base_real = os.path.realpath(base_dir)
        target_real = os.path.realpath(os.path.join(base_real, *parts))
        common_root = os.path.commonpath([base_real, target_real])
    except (OSError, ValueError):
        abort(403)

    root = os.path.normcase(base_real)
    if os.path.normcase(common_root) != root or os.path.normcase(target_real) == root:
        abort(403)
    return "/".join(parts), target_real


def _video_file(user_v):
    rel_posix, video_path = resolve_safe_path(app.config["VIDEOS_DIR"], user_v)
    if not os.path.isfile(video_path):
        abort(404)
    return rel_posix, video_path


def _run_ffmpeg(*args):
    try:
        return subprocess.run([ffmpeg, *args], check=False)
    except OSError:
        abort(500)


ConversionResult = namedtuple(
    "ConversionResult",
    (
        "returncode",
        "rel_mp4_posix",
        "video_input_path",
        "mp4_output_path",
        "source_entry",
        "source_identity",
        "reused_existing",
    ),
)


def _entry_path(base_dir, rel_posix):
    return os.path.join(os.path.realpath(base_dir), *rel_posix.split("/"))


def _file_identity(path):
    try:
        file_stat = os.lstat(path)
    except OSError:
        return None
    if not stat.S_ISREG(file_stat.st_mode):
        return None
    return (
        file_stat.st_dev,
        file_stat.st_ino,
        file_stat.st_size,
        file_stat.st_mtime_ns,
    )


def _realpath_is_within(base_dir, path):
    try:
        base_real = os.path.realpath(base_dir)
        target_real = os.path.realpath(path)
        common_root = os.path.commonpath([base_real, target_real])
    except (OSError, ValueError):
        return False
    return os.path.normcase(common_root) == os.path.normcase(base_real) and os.path.normcase(
        target_real
    ) != os.path.normcase(base_real)


def _generate_thumbnail(user_v):
    rel_posix, video_input_path = _video_file(user_v)
    thumbnails_dir = app.config["THUMBNAILS_DIR"]
    _, img_output_path = resolve_safe_path(thumbnails_dir, rel_posix + ".jpg")
    img_output_entry = _entry_path(thumbnails_dir, rel_posix + ".jpg")
    try:
        if (
            _file_identity(img_output_entry) is not None
            and _realpath_is_within(thumbnails_dir, img_output_entry)
            and os.path.getsize(img_output_entry) > 0
        ):
            return "/thumbnails/" + quote(rel_posix, safe="/") + ".jpg"
    except OSError:
        pass

    os.makedirs(os.path.dirname(img_output_path), exist_ok=True)
    result = _run_ffmpeg(
        "-n", "-i", video_input_path, "-ss", "00:00:00.000", "-vframes", "1", img_output_path,
    )
    try:
        if (
            result.returncode != 0
            or _file_identity(img_output_path) is None
            or not _realpath_is_within(thumbnails_dir, img_output_path)
            or os.path.getsize(img_output_path) <= 0
        ):
            abort(500)
    except OSError:
        abort(500)
    return "/thumbnails/" + quote(rel_posix, safe="/") + ".jpg"


def _convert_video(user_v, expected_ext):
    videos_dir = app.config["VIDEOS_DIR"]
    rel_posix, video_input_path = resolve_safe_path(videos_dir, user_v)
    if os.path.basename(rel_posix).lower() == expected_ext:
        abort(400)
    if not rel_posix.lower().endswith(expected_ext):
        abort(400)
    if not os.path.isfile(video_input_path):
        abort(404)

    source_entry = _entry_path(videos_dir, rel_posix)
    source_identity = _file_identity(source_entry)
    if source_identity is None:
        abort(403)

    mp4_name = rel_posix[:-len(expected_ext)] + ".mp4"
    rel_mp4_posix, mp4_output_path = resolve_safe_path(videos_dir, mp4_name)
    mp4_output_entry = _entry_path(videos_dir, rel_mp4_posix)
    try:
        output_stat = os.lstat(mp4_output_entry)
    except FileNotFoundError:
        output_stat = None
    except OSError:
        abort(403)
    if output_stat is not None and not stat.S_ISREG(output_stat.st_mode):
        abort(403)
    if os.path.normcase(video_input_path) == os.path.normcase(mp4_output_path):
        abort(500)

    if (
        _file_identity(mp4_output_entry) is not None
        and _realpath_is_within(videos_dir, mp4_output_entry)
    ):
        try:
            if os.path.getsize(mp4_output_entry) > 0 and not os.path.samefile(source_entry, mp4_output_entry):
                return ConversionResult(
                    0,
                    rel_mp4_posix,
                    video_input_path,
                    mp4_output_path,
                    source_entry,
                    source_identity,
                    True,
                )
        except OSError:
            pass

    result = _run_ffmpeg("-n", "-i", video_input_path, mp4_output_path)
    return ConversionResult(
        result.returncode,
        rel_mp4_posix,
        video_input_path,
        mp4_output_path,
        source_entry,
        source_identity,
        False,
    )


def _require_conversion_output(conversion):
    if conversion.returncode != 0:
        abort(500)

    try:
        if (
            _file_identity(conversion.mp4_output_path) is None
            or os.path.getsize(conversion.mp4_output_path) == 0
            or os.path.normcase(os.path.realpath(conversion.mp4_output_path))
            != os.path.normcase(conversion.mp4_output_path)
            or os.path.samefile(conversion.video_input_path, conversion.mp4_output_path)
        ):
            abort(500)
    except OSError:
        abort(500)


def _collect_media_items():
    movies, videos = [], []
    videos_dir = app.config["VIDEOS_DIR"]
    with os.scandir(videos_dir) as entries:
        for entry in entries:
            try:
                resolve_safe_path(videos_dir, entry.name)
            except (BadRequest, Forbidden):
                continue
            if not entry.is_file():
                continue

            display_name = filter(entry.name)
            title = display_name
            poster_path = None
            try:
                search = movie.search(display_name)
                if search:
                    for result in search:
                        poster_path = getattr(result, "poster_path", None)
                        title = getattr(result, "overview", None) or display_name
            except Exception:
                poster_path = None
                title = display_name

            href = url_for("player", v=entry.name)
            poster_parts = poster_path.split("/")[1:] if isinstance(poster_path, str) else []
            valid_poster_path = bool(
                isinstance(poster_path, str)
                and re.fullmatch(r"/[A-Za-z0-9._-]+(?:/[A-Za-z0-9._-]+)*", poster_path)
                and all(".." not in part for part in poster_parts)
            )
            if valid_poster_path:
                img_src = "https://image.tmdb.org/t/p/w500" + poster_path
                items = movies
            else:
                try:
                    img_src = _generate_thumbnail(entry.name)
                except HTTPException:
                    # The entry can disappear during a conversion, or its thumbnail can be unsafe.
                    continue
                items = videos
            items.append(dict(href=href, title=title, img_src=img_src, display_name=display_name))
    return movies, videos


@app.route('/')
@basic_auth.required
def index():
    movies, videos = _collect_media_items()
    return render_template("index.html", movies=movies, videos=videos)


@app.route('/lib')
@basic_auth.required
def lib():
    movies, videos = _collect_media_items()
    return render_template("lib.html", movies=movies, videos=videos)


@app.route('/settings')
@basic_auth.required
def settings():
    pipver = platform.python_version()
    ver = 'v1'
    ipv4 = socket.gethostbyname(socket.gethostname()) + ":5000"
    libdir = app.config["VIDEOS_DIR"]
    return render_template("settings.html", pipver=pipver, ver=ver, ipv4=ipv4, libdir=libdir, username=usrname)


@app.route('/player')
@basic_auth.required
def player():
    requested_v = request.args.get("v")
    candidate_rel_posix, _ = resolve_safe_path(app.config["VIDEOS_DIR"], requested_v)
    if os.path.basename(candidate_rel_posix).lower() in (".mkv", ".avi"):
        abort(400)
    rel_posix, _ = _video_file(candidate_rel_posix)
    if rel_posix.lower().endswith((".mkv", ".avi")):
        conversion = _convert_video(rel_posix, rel_posix[-4:].lower())
        _require_conversion_output(conversion)
        if not conversion.reused_existing and _file_identity(conversion.source_entry) == conversion.source_identity:
            os.remove(conversion.source_entry)
        return redirect(url_for("player", v=conversion.rel_mp4_posix))

    return render_template("player.html", video=quote(rel_posix, safe="/"))


@app.route('/thumbnail')
@basic_auth.required
def thumbnail():
    img_link = _generate_thumbnail(request.args.get("v"))
    return render_template("thumbnail.html", img=img_link)


def _converted_video_response(expected_ext):
    conversion = _convert_video(request.args.get("v"), expected_ext)
    _require_conversion_output(conversion)
    return render_template("thumbnail.html", img="/videos/" + quote(conversion.rel_mp4_posix, safe="/"))


@app.route('/mkv')
@basic_auth.required
def mkv():
    return _converted_video_response(".mkv")


@app.route('/avi')
@basic_auth.required
def avi():
    return _converted_video_response(".avi")


def _write_credentials(username, password_hash):
    path = os.path.abspath(app.config["CREDENTIALS_FILE"])
    temporary_path = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=os.path.dirname(path), delete=False,
        ) as temporary_file:
            temporary_path = temporary_file.name
            json.dump({"Username": username, "Password": password_hash}, temporary_file, indent=2)
        os.replace(temporary_path, path)
        temporary_path = None
    finally:
        if temporary_path is not None:
            os.unlink(temporary_path)


@app.route('/account', methods=['POST', 'GET'])
@basic_auth.required
def login():
    global usrname

    csrf_token = session.get("csrf_token")
    if request.method == 'POST':
        submitted_token = request.form.get("csrf_token", "")
        if not csrf_token or not hmac.compare_digest(submitted_token.encode("utf-8"), csrf_token.encode("utf-8")):
            abort(403)

        username = request.form.get("username", "")
        password = request.form.get("password", "")
        if not username.strip() or ":" in username or not password.strip():
            message = "Enter a non-empty username without a colon and a non-empty password."
            return render_template("account.html", csrf_token=csrf_token, message=message), 400

        password_hash = generate_password_hash(password)
        with credentials_lock:
            try:
                _write_credentials(username, password_hash)
            except OSError:
                abort(500)
            app.config.update(BASIC_AUTH_USERNAME=username, BASIC_AUTH_PASSWORD=password_hash)
            usrname = username

        csrf_token = session["csrf_token"] = secrets.token_urlsafe(32)
        return render_template("account.html", csrf_token=csrf_token, message="Account credentials updated!")

    if not csrf_token:
        csrf_token = session["csrf_token"] = secrets.token_urlsafe(32)
    return render_template("account.html", csrf_token=csrf_token)


# serve static path vidjs
@app.route('/videojs/<path:path>')
def send_config(path):
    return send_from_directory('videojs', path)


def _send_media(base_dir, path):
    base_real = os.path.realpath(base_dir)
    _, target_real = resolve_safe_path(base_real, path)
    relative_path = os.path.relpath(target_real, base_real).replace(os.sep, "/")
    return send_from_directory(base_real, relative_path)


@app.route('/videos/<path:path>')
@basic_auth.required
def send_videos(path):
    return _send_media(app.config["VIDEOS_DIR"], path)

# serve static path css
@app.route('/css/<path:path>')
def send_css(path):
    return send_from_directory('css', path)

@app.route('/thumbnails/<path:path>')
@basic_auth.required
def send_thumbnails(path):
    return _send_media(app.config["THUMBNAILS_DIR"], path)

# serve static path img
@app.route('/img/<path:path>')
def send_img(path):
    return send_from_directory('img', path)

@app.route('/fonts/<path:path>')
def send_fonts(path):
    return send_from_directory('fonts', path)
