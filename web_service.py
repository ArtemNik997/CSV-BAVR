import hashlib
import json
import os
import re
import sys
import tempfile
import csv
import io
import posixpath
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import quote, urlsplit

from psycopg2.extras import Json
from flask import (
    Flask,
    request,
    jsonify,
    g,
    send_from_directory,
    render_template_string,
    make_response,
)

import apply_zoom
from db import COMPANIES_COLUMNS, CompanyStatus, connect, init_db as init_db_tables
from links.player_page import PLAYER_PAGE
from links.video_links import MIN_VIEW_SECONDS, ProgressError, parse_progress

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
UPLOAD_DIR = os.path.join(BASE_DIR, "uploads")

HOST = os.environ.get("FLASK_HOST", "0.0.0.0")
PORT = int(os.environ.get("FLASK_PORT", 8000))

ALLOWED_EXTENSIONS = {".webm", ".mp4", ".ogv"}

PROCESSED_DIR = os.path.join(UPLOAD_DIR, "processed")

AUTO_PROCESS = os.environ.get("AUTO_PROCESS", "1").strip().lower() in (
    "1",
    "true",
    "yes",
)
ZOOM_WORKERS = max(1, int(os.environ.get("ZOOM_WORKERS", "1")))
FFMPEG_BIN = os.environ.get("FFMPEG_BIN", "ffmpeg")
ZOOM_TIMEOUT = float(os.environ.get("ZOOM_TIMEOUT", "900"))
MAX_SIDECAR_BYTES = 1024 * 1024

EXECUTOR = ThreadPoolExecutor(max_workers=ZOOM_WORKERS, thread_name_prefix="zoom")

COMPANY_CSV_COLUMNS = (
    ("Language", "language"),
    ("Country", "country"),
    ("Postcode", "postcode"),
    ("City", "city"),
    ("Street", "street"),
    ("HouseNo", "house_no"),
    ("Web", "web"),
)

UPSERT_COMPANY_SQL = """
    INSERT INTO companies
        (company_name, language, country, postcode, city, street, house_no, web)
    VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
    ON CONFLICT (company_name) DO UPDATE SET
        language = EXCLUDED.language,
        country = EXCLUDED.country,
        postcode = EXCLUDED.postcode,
        city = EXCLUDED.city,
        street = EXCLUDED.street,
        house_no = EXCLUDED.house_no,
        web = EXCLUDED.web,
        updated_at = NOW()
    RETURNING (xmax = 0) AS inserted
"""

PRIVATE_COMPANY_COLUMNS = {"link_token"}  # never returned by the public API
COMPANY_SELECT = "id, company_name, " + ", ".join(
    n for n, _ in COMPANIES_COLUMNS if n not in PRIVATE_COMPANY_COLUMNS
)

UPLOAD_COMPANIES_PAGE = """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Upload companies</title>
  <style>
    body { font-family: system-ui, sans-serif; max-width: 40rem; margin: 2rem auto;
           padding: 0 1rem; line-height: 1.5; color-scheme: light dark; }
    code { word-break: break-all; }
  </style>
</head>
<body>
  <h1>Upload companies CSV</h1>
  <form method="post" action="{{ url_for('upload_companies') }}"
        enctype="multipart/form-data">
    <p><input type="file" name="file" accept=".csv" required></p>
    <p><button type="submit">Upload</button></p>
  </form>
  <p>UTF-8, delimiter <code>;</code>, header:<br>
     <code>URL;Company Name;Language;Country;Postcode;City;Street;HouseNo;Web</code></p>
  <p>Only <code>Company Name</code> is required. Re-uploading updates existing
     companies and keeps the extracted data.</p>
  <p><a href="{{ url_for('list_companies') }}">View companies (JSON)</a></p>
</body>
</html>
"""

VIDEO_MIME_TYPES = {".webm": "video/webm", ".mp4": "video/mp4", ".ogv": "video/ogg"}

WATCH_SQL = """
    SELECT c.company_name, v.video_url
    FROM companies c
    JOIN videos v ON v.company_name = c.company_name
    WHERE c.link_token = %s
"""

MAX_PROGRESS_BYTES = 4096

UPDATE_VIDEO_OPENED_SQL = """
    UPDATE companies
    SET video_opened = GREATEST(video_opened, %s), updated_at = NOW()
    WHERE link_token = %s
    RETURNING video_opened
"""
SELECT_VIDEO_OPENED_SQL = "SELECT video_opened FROM companies WHERE link_token = %s"


VIDEO_BASE_URL = os.environ.get("VIDEO_BASE_URL", "http://localhost:8000").rstrip("/")


app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 500 * 1024 * 1024


def init_db(retries=60, delay=2):
    os.makedirs(UPLOAD_DIR, exist_ok=True)
    init_db_tables(retries=retries, delay=delay)


def get_db():
    if "db" not in g:
        g.db = connect()
    return g.db


@app.teardown_appcontext
def close_db(exception):
    db = g.pop("db", None)
    if db is not None:
        db.close()


def fetch_one(db, sql, params=()):
    with db.cursor() as cur:
        cur.execute(sql, params)
        return cur.fetchone()


def make_filename(db, company_name, original_filename):
    _, ext = os.path.splitext(original_filename)
    if ext.lower() not in ALLOWED_EXTENSIONS:
        ext = ".webm"

    safe_name = re.sub(r"[^\w.-]+", "_", company_name.strip()).strip("._")
    if not safe_name:
        safe_name = "video"

    filename = f"{safe_name}{ext}"

    dest_path = os.path.abspath(os.path.join(UPLOAD_DIR, filename))
    owner = fetch_one(
        db, "SELECT company_name FROM videos WHERE file_path = %s", (dest_path,)
    )

    if owner and owner["company_name"] != company_name:
        name_hash = hashlib.sha1(company_name.encode("utf-8")).hexdigest()[:8]
        filename = f"{safe_name}_{name_hash}{ext}"

    return filename


def build_video_url(filename):
    return f"{request.host_url}media/{quote(filename)}"


def _log(message):
    print(message, file=sys.stderr, flush=True)


def _remove_quietly(path):
    try:
        os.remove(path)
    except OSError:
        pass


def read_zoom_upload(zoom_file):
    if zoom_file is None or not zoom_file.filename:
        return None
    raw = zoom_file.read(MAX_SIDECAR_BYTES + 1)
    if len(raw) > MAX_SIDECAR_BYTES:
        raise ValueError("file is too large")
    try:
        data = json.loads(raw.decode("utf-8-sig"))
    except ValueError as e:
        raise ValueError(f"not valid JSON: {e}")
    parsed = apply_zoom.parse_sidecar(data)
    return data if parsed.events else None


def build_processed_url(video_url, stem):
    base = video_url.rsplit("/", 1)[0]
    return f"{base}/processed/{quote(stem + '.webm')}"


def submit_job(video_id):
    EXECUTOR.submit(run_job, video_id)


def _claim_job(conn, video_id):
    with conn, conn.cursor() as cur:
        cur.execute(
            """
            UPDATE videos
            SET process_status = 'processing', process_error = NULL
            WHERE id = %s AND process_status = 'pending'
            RETURNING id, company_name, file_path, video_url, zoom_sidecar, updated_at
            """,
            (video_id,),
        )
        return cur.fetchone()


def _process_record(rec):
    stem = os.path.splitext(os.path.basename(rec["file_path"]))[0]
    out_path = os.path.join(PROCESSED_DIR, stem + ".webm")
    out_url = build_processed_url(rec["video_url"], stem)

    sidecar_path = None
    try:
        if rec["zoom_sidecar"] is not None:
            fd, sidecar_path = tempfile.mkstemp(suffix=".zoom.json")
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(rec["zoom_sidecar"], f)
        apply_zoom.process_video(
            rec["file_path"],
            sidecar_path=sidecar_path,
            output_path=out_path,
            ffmpeg=FFMPEG_BIN,
            timeout=ZOOM_TIMEOUT,
        )
    finally:
        if sidecar_path:
            _remove_quietly(sidecar_path)
    return out_path, out_url


def _finish_job(conn, rec, status, error, out_path, out_url):
    with conn, conn.cursor() as cur:
        if status == "done":
            cur.execute(
                """
                UPDATE videos
                SET process_status = 'done', process_error = NULL,
                    processed_file_path = %s, processed_video_url = %s,
                    processed_at = NOW()
                WHERE id = %s AND updated_at = %s AND process_status = 'processing'
                """,
                (out_path, out_url, rec["id"], rec["updated_at"]),
            )
        else:
            cur.execute(
                """
                UPDATE videos
                SET process_status = 'failed', process_error = %s
                WHERE id = %s AND updated_at = %s AND process_status = 'processing'
                """,
                (error, rec["id"], rec["updated_at"]),
            )
        applied = cur.rowcount == 1
        if not applied and out_path:
            cur.execute(
                "SELECT 1 FROM videos WHERE processed_file_path = %s", (out_path,)
            )
            if cur.fetchone() is None:
                _remove_quietly(out_path)


def run_job(video_id):
    conn = None
    try:
        conn = connect()
        rec = _claim_job(conn, video_id)
        if rec is None:
            return
        out_path = out_url = error = None
        try:
            out_path, out_url = _process_record(rec)
            status = "done"
        except Exception as e:
            status, error = "failed", str(e)[-2000:]
            _log(f"[job {video_id}] failed: {e}")
        _finish_job(conn, rec, status, error, out_path, out_url)
    except Exception as e:
        _log(f"[job {video_id}] unexpected error: {e}")
    finally:
        if conn is not None:
            conn.close()


class CompanyCsvError(ValueError):
    pass


def _clean(value):
    value = (value or "").strip()
    return value or None


def parse_companies_csv(text):
    reader = csv.DictReader(io.StringIO(text, newline=""), delimiter=";", quotechar='"')
    if not reader.fieldnames:
        raise CompanyCsvError("CSV file is empty")
    reader.fieldnames = [h.strip() for h in reader.fieldnames]
    if "Company Name" not in reader.fieldnames:
        raise CompanyCsvError(
            "Column 'Company Name' not found (delimiter must be ';'). "
            "Found columns: " + ", ".join(reader.fieldnames)
        )

    rows, total = [], 0
    for raw in reader:
        total += 1
        name = _clean(raw.get("Company Name"))
        if name is None:
            continue
        rows.append(
            (name, *[_clean(raw.get(header)) for header, _ in COMPANY_CSV_COLUMNS])
        )
    return rows, total


def company_to_dict(record):
    data = dict(record)
    for key in PRIVATE_COMPANY_COLUMNS:
        data.pop(key, None)

    status = data.get("status")
    try:
        data["status_name"] = CompanyStatus(status).name if status is not None else None
    except ValueError:
        data["status_name"] = None
    for key in ("created_at", "updated_at"):
        if data.get(key) is not None:
            data[key] = data[key].isoformat()
    return data


def video_src_and_type(video_url):
    """Relative /media/... path and MIME type for the <source> tag."""
    path = urlsplit(video_url).path  # "/media/ACME.webm", still percent-encoded
    ext = posixpath.splitext(path)[1].lower()
    return path, VIDEO_MIME_TYPES.get(ext, "video/webm")


@app.route("/upload", methods=["POST"])
def upload_video():
    if "file" not in request.files:
        return jsonify({"error": "No file provided"}), 400

    file = request.files["file"]
    company_name = request.form.get("company_name", "").strip()

    if not company_name:
        return jsonify({"error": "Company name is required"}), 400

    if file.filename == "":
        return jsonify({"error": "Empty filename"}), 400

    try:
        zoom_sidecar = read_zoom_upload(request.files.get("zoom"))
    except ValueError as e:
        return jsonify({"error": f"Invalid zoom sidecar: {e}"}), 400

    db = get_db()
    filename = make_filename(db, company_name, file.filename)
    dest_path = os.path.join(UPLOAD_DIR, filename)

    temp_path = dest_path + ".part"
    try:
        file.save(temp_path)
        os.replace(temp_path, dest_path)
    except Exception as e:
        if os.path.exists(temp_path):
            os.remove(temp_path)
        return jsonify({"error": f"Failed to save file: {str(e)}"}), 500

    video_url = build_video_url(filename)
    abs_file_path = os.path.abspath(dest_path)
    status = "pending" if (zoom_sidecar is not None and AUTO_PROCESS) else "none"

    try:
        old_record = fetch_one(
            db,
            "SELECT file_path, processed_file_path FROM videos WHERE company_name = %s",
            (company_name,),
        )

        if old_record and old_record["file_path"] != abs_file_path:
            try:
                os.remove(old_record["file_path"])
            except OSError:
                pass

        with db.cursor() as cur:
            cur.execute(
                """
                INSERT INTO videos (company_name, file_path, video_url, zoom_sidecar, process_status)
                VALUES (%s, %s, %s, %s, %s)
                ON CONFLICT(company_name) DO UPDATE SET
                    file_path = EXCLUDED.file_path,
                    video_url = EXCLUDED.video_url,
                    zoom_sidecar = EXCLUDED.zoom_sidecar,
                    process_status = EXCLUDED.process_status,
                    process_error = NULL,
                    processed_file_path = NULL,
                    processed_video_url = NULL,
                    processed_at = NULL,
                    updated_at = NOW()
                RETURNING id
                """,
                (
                    company_name,
                    abs_file_path,
                    video_url,
                    Json(zoom_sidecar) if zoom_sidecar is not None else None,
                    status,
                ),
            )
            video_id = cur.fetchone()["id"]

        db.commit()
    except Exception as e:
        db.rollback()
        return jsonify({"error": f"Database error: {str(e)}"}), 500

    if old_record and old_record["processed_file_path"]:
        _remove_quietly(old_record["processed_file_path"])

    if status == "pending":
        submit_job(video_id)

    return (
        jsonify(
            {
                "company_name": company_name,
                "video_url": video_url,
                "id": video_id,
                "process_status": status,
            }
        ),
        200,
    )


@app.route("/get_video_url", methods=["GET"])
def get_video_url():
    company_name = request.args.get("company_name", "").strip()

    if not company_name:
        return jsonify({"error": "Company name parameter is required"}), 400

    db = get_db()
    record = fetch_one(
        db,
        """
        SELECT company_name, video_url, process_status, processed_video_url
        FROM videos WHERE company_name = %s
        """,
        (company_name,),
    )

    if record:
        return (
            jsonify(
                {
                    "company_name": record["company_name"],
                    "video_url": record["video_url"],
                    "process_status": record["process_status"],
                    "processed_video_url": record["processed_video_url"],
                }
            ),
            200,
        )

    else:
        return jsonify({"error": "Company not found"}), 404


@app.route("/media/<path:filename>", methods=["GET"])
def serve_media(filename):
    return send_from_directory(UPLOAD_DIR, filename)


@app.route("/videos", methods=["GET"])
def list_videos():
    db = get_db()
    with db.cursor() as cur:
        cur.execute("SELECT * FROM videos ORDER BY updated_at DESC")
        records = cur.fetchall()

    videos_list = []
    for record in records:
        videos_list.append(
            {
                "id": record["id"],
                "company_name": record["company_name"],
                "file_path": record["file_path"],
                "video_url": record["video_url"],
                "created_at": record["created_at"].isoformat(),
                "updated_at": record["updated_at"].isoformat(),
                "process_status": record["process_status"],
                "processed_video_url": record["processed_video_url"],
                "processed_at": (
                    record["processed_at"].isoformat()
                    if record["processed_at"]
                    else None
                ),
            }
        )

    return jsonify(videos_list), 200


@app.route("/jobs/<int:video_id>/process", methods=["POST"])
def start_job(video_id):
    db = get_db()
    try:
        with db.cursor() as cur:
            cur.execute(
                """
                UPDATE videos
                SET process_status = 'pending', process_error = NULL
                WHERE id = %s AND process_status NOT IN ('pending', 'processing')
                RETURNING id
                """,
                (video_id,),
            )
            started = cur.fetchone()
        db.commit()
    except Exception as e:
        db.rollback()
        return jsonify({"error": f"Database error: {str(e)}"}), 500

    if started:
        submit_job(video_id)
        return jsonify({"id": video_id, "status": "pending"}), 202

    record = fetch_one(
        db, "SELECT process_status FROM videos WHERE id = %s", (video_id,)
    )
    if record is None:
        return jsonify({"error": "Job not found"}), 404
    return jsonify({"id": video_id, "status": record["process_status"]}), 409


@app.route("/jobs/<int:video_id>", methods=["GET"])
def job_status(video_id):
    db = get_db()
    record = fetch_one(
        db,
        """
        SELECT id, company_name, process_status, process_error, processed_video_url
        FROM videos WHERE id = %s
        """,
        (video_id,),
    )
    if record is None:
        return jsonify({"error": "Job not found"}), 404
    return (
        jsonify(
            {
                "id": record["id"],
                "company_name": record["company_name"],
                "status": record["process_status"],
                "error": record["process_error"],
                "processed_video_url": record["processed_video_url"],
            }
        ),
        200,
    )


@app.route("/upload_companies", methods=["GET"])
def upload_companies_form():
    return render_template_string(UPLOAD_COMPANIES_PAGE)


@app.route("/upload_companies", methods=["POST"])
def upload_companies():
    file = request.files.get("file")
    if file is None or not file.filename:
        return jsonify({"error": "No file provided"}), 400

    try:
        text = file.read().decode("utf-8-sig")
    except UnicodeDecodeError:
        return jsonify({"error": "CSV must be UTF-8 encoded"}), 400

    try:
        rows, total = parse_companies_csv(text)
    except CompanyCsvError as e:
        return jsonify({"error": str(e)}), 400

    skipped = total - len(rows)
    if skipped:
        _log(f"[upload_companies] skipped {skipped} row(s) without Company Name")

    db = get_db()
    imported = updated = 0
    try:
        with db.cursor() as cur:
            for values in rows:
                cur.execute(UPSERT_COMPANY_SQL, values)
                if cur.fetchone()["inserted"]:
                    imported += 1
                else:
                    updated += 1
        db.commit()
    except Exception as e:
        db.rollback()
        return jsonify({"error": f"Database error: {str(e)}"}), 500

    return jsonify({"imported": imported, "updated": updated, "total_rows": total}), 200


@app.route("/companies", methods=["GET"])
def list_companies():
    sql = f"SELECT {COMPANY_SELECT} FROM companies"
    params = ()

    status_arg = request.args.get("status")
    if status_arg is not None:
        value = status_arg.strip().lower()
        if value == "pending":
            sql += " WHERE status IS NULL"
        else:
            try:
                code = CompanyStatus(int(value))
            except ValueError:
                return (
                    jsonify({"error": "status must be an integer 0-5 or 'pending'"}),
                    400,
                )
            sql += " WHERE status = %s"
            params = (int(code),)
    sql += " ORDER BY id"

    db = get_db()
    with db.cursor() as cur:
        cur.execute(sql, params)
        records = cur.fetchall()
    return jsonify([company_to_dict(r) for r in records]), 200


@app.route("/companies/<path:company_name>", methods=["GET"])
def get_company(company_name):
    db = get_db()
    record = fetch_one(
        db,
        f"SELECT {COMPANY_SELECT} FROM companies WHERE company_name = %s",
        (company_name.strip(),),
    )
    if record is None:
        return jsonify({"error": "Company not found"}), 404
    return jsonify(company_to_dict(record)), 200


@app.route("/watch", methods=["GET"])
def watch():
    token = request.args.get("id", "").strip()
    if not token:
        return jsonify({"error": "Link token is required"}), 400

    record = fetch_one(get_db(), WATCH_SQL, (token,))
    if record is None:
        return jsonify({"error": "Link invalid or unknown"}), 404

    video_src, mime_type = video_src_and_type(record["video_url"])
    response = make_response(
        render_template_string(
            PLAYER_PAGE,
            company_name=record["company_name"],
            video_src=video_src,
            mime_type=mime_type,
            token=token,
        )
    )
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["X-Robots-Tag"] = "noindex, nofollow"
    return response


@app.route("/watch_progress", methods=["POST"])
def watch_progress():
    raw = request.stream.read(MAX_PROGRESS_BYTES + 1)
    if len(raw) > MAX_PROGRESS_BYTES:
        return jsonify({"error": "Request too large"}), 413

    try:
        payload = json.loads(raw)
    except (ValueError, RecursionError):
        return jsonify({"error": "Invalid JSON"}), 400

    try:
        token, seconds = parse_progress(payload)
    except ProgressError as e:
        return jsonify({"error": str(e)}), 400

    db = get_db()
    try:
        with db.cursor() as cur:
            if seconds > MIN_VIEW_SECONDS:
                cur.execute(UPDATE_VIDEO_OPENED_SQL, (int(round(seconds)), token))
            else:  # too short to count: only check the token, store nothing
                cur.execute(SELECT_VIDEO_OPENED_SQL, (token,))
            row = cur.fetchone()
        db.commit()
    except Exception as e:
        db.rollback()
        _log(f"[watch_progress] database error: {e}")
        return jsonify({"error": "Database error"}), 500

    if row is None:
        return jsonify({"error": "Link invalid or unknown"}), 404
    return jsonify({"video_opened": row["video_opened"]}), 200


if __name__ == "__main__":
    init_db()
    app.run(host=HOST, port=PORT, threaded=True, debug=False)
