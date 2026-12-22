import os
import re
import subprocess
import time
import uuid
from pathlib import Path
from urllib.parse import unquote, quote

import pytest
import requests

from video_client import GetJobStatus, ProcessVideo, UploadVideoEx, WaitForJob

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        os.environ.get("RUN_DOCKER_TESTS") != "1",
        reason="set RUN_DOCKER_TESTS=1 (requires Docker)",
    ),
]

ROOT = Path(__file__).resolve().parents[1]
BASE = os.environ.get("SERVER_URL", "http://localhost:8000")
PROCESS_TIMEOUT = float(os.environ.get("PROCESS_TIMEOUT", "300"))
DB_USER = os.environ.get("POSTGRES_USER", "video_user")
DB_NAME = os.environ.get("POSTGRES_DB", "videos")


def dc(*args, check=True):
    return subprocess.run(
        ["docker", "compose", *args],
        cwd=ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=check,
    )


def wait_for_api(timeout=180):
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            if requests.get(f"{BASE}/videos", timeout=3).status_code == 200:
                return
        except requests.RequestException:
            pass
        time.sleep(2)
    pytest.fail(f"service did not become ready at {BASE}")


def company():
    return "it-" + uuid.uuid4().hex[:8]


@pytest.fixture(scope="module")
def stack():
    started = False
    try:
        requests.get(f"{BASE}/videos", timeout=3).raise_for_status()
    except requests.RequestException:
        dc("up", "-d", "--build")
        started = True
        wait_for_api()
    yield
    if started:
        dc("down")


def make_clip(path):
    dc(
        "exec",
        "-T",
        "web",
        "ffmpeg",
        "-y",
        "-v",
        "error",
        "-f",
        "lavfi",
        "-i",
        "testsrc=size=1280x720:rate=25:duration=3",
        "-c:v",
        "libvpx-vp9",
        "-crf",
        "40",
        "-b:v",
        "0",
        "-f",
        "webm",
        "/tmp/it_clip.webm",
    )
    dc("cp", "web:/tmp/it_clip.webm", str(path))


@pytest.fixture(scope="module")
def processed_job(stack, tmp_path_factory):
    folder = tmp_path_factory.mktemp("it")
    clip = folder / "clip.webm"
    make_clip(clip)
    Path(str(clip) + ".zoom.json").write_text(
        '{"viewport":{"width":1280,"height":720},"fps":25,"zoom_factor":2.0,"ramp_sec":0.5,'
        '"events":[{"t":0.5,"x":640,"y":360,"type":"in"},{"t":2.0,"x":640,"y":360,"type":"out"}]}',
        encoding="utf-8",
    )
    info = UploadVideoEx(BASE, str(clip), company())
    if info["process_status"] == "none":  # AUTO_PROCESS=0
        ProcessVideo(BASE, info["id"])
    job = WaitForJob(BASE, info["id"], timeout=PROCESS_TIMEOUT, interval=1.0)
    assert job["status"] == "done", job.get("error")
    return {"id": info["id"], "job": job}


def test_web_image_has_ffmpeg_with_vp9(stack):
    out = dc("exec", "-T", "web", "ffmpeg", "-hide_banner", "-encoders").stdout
    assert "libvpx-vp9" in out


def test_processed_video_is_served(processed_job):
    r = requests.get(processed_job["job"]["processed_video_url"], timeout=30)
    assert r.status_code == 200
    assert len(r.content) > 0


def test_result_is_stored_in_postgres(processed_job):
    sql = f"select processed_video_url from videos where id={int(processed_job['id'])}"
    out = dc(
        "exec", "-T", "db", "psql", "-U", DB_USER, "-d", DB_NAME, "-tAc", sql
    ).stdout
    assert out.strip() == processed_job["job"]["processed_video_url"]


def test_processed_video_keeps_the_input_resolution(processed_job):
    name = unquote(processed_job["job"]["processed_video_url"].rsplit("/", 1)[1])
    probe = dc(
        "exec",
        "-T",
        "web",
        "ffmpeg",
        "-hide_banner",
        "-i",
        f"/app/uploads/processed/{name}",
        check=False,
    )
    m = re.search(r"Video:.*?,\s*(\d{2,5})x(\d{2,5})", probe.stderr)
    assert m and (int(m.group(1)), int(m.group(2))) == (1280, 720)


def test_video_without_zoom_is_copied_unchanged(stack, tmp_path):
    clip = tmp_path / "plain.webm"
    clip.write_bytes(b"not a real video, copy path never starts ffmpeg")
    info = UploadVideoEx(BASE, str(clip), company())
    assert info["process_status"] == "none"
    ProcessVideo(BASE, info["id"])
    job = WaitForJob(BASE, info["id"], timeout=60, interval=1.0)
    assert job["status"] == "done", job.get("error")
    assert (
        requests.get(job["processed_video_url"], timeout=30).content
        == clip.read_bytes()
    )


def test_invalid_zoom_sidecar_is_rejected(stack):
    r = requests.post(
        f"{BASE}/upload",
        files={
            "file": ("x.webm", b"123", "video/webm"),
            "zoom": ("bad.json", b"{not json", "application/json"),
        },
        data={"company_name": company()},
        timeout=30,
    )
    assert r.status_code == 400
    assert "zoom" in r.json()["error"].lower()


def test_unknown_job_returns_404(stack):
    assert requests.get(f"{BASE}/jobs/99999999", timeout=10).status_code == 404
    assert requests.post(f"{BASE}/jobs/99999999/process", timeout=10).status_code == 404


def test_data_survives_down_and_up(processed_job):
    dc("down")
    dc("up", "-d")
    wait_for_api()
    job = GetJobStatus(BASE, processed_job["id"])
    assert job["status"] == "done"
    assert requests.get(job["processed_video_url"], timeout=30).status_code == 200


# ---------------------------------------------------------------- video links

LINK_RE = re.compile(r"^https?://[^/]+/watch\?id=(?P<token>[0-9a-f]{64})$")


def make_links(*args):
    return dc(
        "exec",
        "-T",
        "web",
        "python",
        "make_video_links.py",
        "--base-url",
        BASE,
        *args,
        check=False,
    )


def post_progress(token, seconds):
    return requests.post(
        f"{BASE}/watch_progress",
        json={"token": token, "seconds": seconds},
        timeout=30,
    )


def video_opened(name):
    r = requests.get(f"{BASE}/companies/{quote(name)}", timeout=30)
    assert r.status_code == 200
    return r.json()["video_opened"]


@pytest.fixture(scope="module")
def shared_link(stack, tmp_path_factory):
    """A company with an uploaded video and a freshly generated /watch link."""
    name = company()
    csv_text = (
        "URL;Company Name;Language;Country;Postcode;City;Street;HouseNo;Web\n"
        f'"";"{name}";"";"";"";"";"";"";""\n'
    )
    r = requests.post(
        f"{BASE}/upload_companies",
        files={"file": ("it.csv", csv_text.encode("utf-8"))},
        timeout=30,
    )
    assert r.status_code == 200, r.text

    clip = tmp_path_factory.mktemp("it_link") / "clip.webm"
    make_clip(clip)
    UploadVideoEx(BASE, str(clip), name)

    out = make_links("--company", name)
    assert out.returncode == 0, f"make_video_links.py failed: {out.stderr}"
    url = out.stdout.strip().splitlines()[-1].split("\t")[1].strip()
    match = LINK_RE.match(url)
    assert match, f"unexpected link: {url}"
    return {"name": name, "url": url, "token": match["token"]}


def test_make_video_links_is_idempotent(shared_link):
    again = make_links("--company", shared_link["name"])
    assert again.returncode == 0 and again.stdout.strip() == ""  # already has a token

    forced = make_links("--company", shared_link["name"], "--force")
    assert shared_link["url"] in forced.stdout  # same token, same link


def test_watch_page_shows_the_company_video(shared_link):
    r = requests.get(shared_link["url"], timeout=30)
    assert r.status_code == 200
    assert "<video" in r.text and "controls" in r.text
    assert f'src="/media/{shared_link["name"]}.webm"' in r.text
    assert "Try our Demo Shop" in r.text
    assert "company_id" not in r.text
    assert r.headers.get("Referrer-Policy") == "no-referrer"


def test_watch_rejects_missing_and_unknown_tokens(shared_link):
    token = shared_link["token"]
    wrong = token[:-1] + ("0" if token[-1] != "0" else "1")
    assert requests.get(f"{BASE}/watch", timeout=30).status_code == 400
    assert requests.get(f"{BASE}/watch?id=", timeout=30).status_code == 400
    assert requests.get(f"{BASE}/watch?id={wrong}", timeout=30).status_code == 404
    assert requests.get(f"{BASE}/watch?id=1", timeout=30).status_code == 404


def test_video_supports_range_requests(shared_link):
    page = requests.get(shared_link["url"], timeout=30).text
    src = re.search(r'<source src="([^"]+)"', page).group(1)
    r = requests.get(f"{BASE}{src}", headers={"Range": "bytes=0-99"}, timeout=30)
    assert r.status_code == 206
    assert r.headers["Content-Range"].startswith("bytes 0-99/")
    assert r.headers["Content-Type"] == "video/webm"
    assert len(r.content) == 100


def test_media_is_served_by_apache(shared_link):
    page = requests.get(shared_link["url"], timeout=30).text
    src = re.search(r'<source src="([^"]+)"', page).group(1)
    r = requests.get(f"{BASE}{src}", headers={"Range": "bytes=0-9"}, timeout=30)
    assert "Apache" in r.headers.get("Server", "")


def test_longest_view_is_kept(shared_link):
    name, token = shared_link["name"], shared_link["token"]
    assert post_progress(token, 12.4).json() == {"video_opened": 12}
    assert post_progress(token, 8).json() == {"video_opened": 12}  # shorter: ignored
    assert post_progress(token, 3).json() == {
        "video_opened": 12
    }  # too short: nothing stored
    assert video_opened(name) == 12
    assert post_progress(token, 20).json() == {"video_opened": 20}
    assert video_opened(name) == 20


def test_progress_with_an_unknown_token_is_404(stack):
    for seconds in (3, 30):
        r = post_progress("0" * 64, seconds)
        assert r.status_code == 404
        assert r.json() == {"error": "Link invalid or unknown"}


def test_public_api_does_not_leak_link_tokens(shared_link):
    token, name = shared_link["token"], quote(shared_link["name"])
    for path in (
        "/companies",
        f"/companies/{name}",
        "/videos",
        f"/get_video_url?company_name={name}",
    ):
        text = requests.get(f"{BASE}{path}", timeout=30).text
        assert token not in text, path
        assert "link_token" not in text, path
