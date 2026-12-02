"""
EmoGo backend — FastAPI + MongoDB (GridFS for vlog videos)

Endpoints
  POST /api/records          frontend uploads one check-in (sentiment + GPS + vlog)
  GET  /api/health           health check
  GET  /export               data-exporting page for TAs (view + download)
  GET  /export/{kind}.csv    kind = sentiments | gps | vlogs
  GET  /export/{kind}.json
  GET  /export/vlogs.zip     all vlog video files in one zip
  GET  /vlogs/{file_id}      download / play a single vlog video

Environment variable
  MONGODB_URI   MongoDB Atlas connection string (mongodb+srv://...)
"""

import csv
import html
import io
import json
import os
import uuid
import zipfile
from datetime import datetime, timezone
from typing import Optional
from zoneinfo import ZoneInfo

import gridfs
from bson import ObjectId
from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, RedirectResponse, Response, StreamingResponse
from pymongo import ASCENDING, MongoClient

TAIPEI = ZoneInfo("Asia/Taipei")
KINDS = ("sentiments", "gps", "vlogs")
MOODS = {1: "😞 Very negative", 2: "🙁 Negative", 3: "😐 Neutral", 4: "🙂 Positive", 5: "😄 Very positive"}

app = FastAPI(title="EmoGo Backend")
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])

_client = None


def get_db():
    global _client
    if _client is None:
        uri = os.environ.get("MONGODB_URI")
        if not uri:
            raise HTTPException(500, "MONGODB_URI is not set on the server")
        _client = MongoClient(uri, serverSelectionTimeoutMS=10000)
    return _client["emogo"]


def get_fs():
    return gridfs.GridFS(get_db(), collection="vlogfiles")


def to_taipei(dt: datetime) -> str:
    if dt is None:
        return ""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(TAIPEI).strftime("%Y-%m-%d %H:%M:%S")


def clean(doc: dict) -> dict:
    """Make a Mongo document JSON/CSV friendly."""
    out = {}
    for k, v in doc.items():
        if k == "_id":
            out["id"] = str(v)
        elif isinstance(v, ObjectId):
            out[k] = str(v)
        elif isinstance(v, datetime):
            out[k] = v.replace(tzinfo=timezone.utc).isoformat() if v.tzinfo is None else v.isoformat()
            if k == "server_time":
                out["server_time_taipei"] = to_taipei(v)
        else:
            out[k] = v
    return out


def fetch(kind: str) -> list:
    if kind not in KINDS:
        raise HTTPException(404, "Unknown data type")
    return [clean(d) for d in get_db()[kind].find().sort("server_time", ASCENDING)]


# ---------------------------------------------------------------- API

@app.get("/")
def root():
    return RedirectResponse("/export")


@app.get("/api/health")
def health():
    get_db().command("ping")
    return {"ok": True, "time": datetime.now(timezone.utc).isoformat()}


@app.post("/api/records")
def create_record(
    mood: int = Form(...),
    note: str = Form(""),
    latitude: Optional[float] = Form(None),
    longitude: Optional[float] = Form(None),
    accuracy: Optional[float] = Form(None),
    client_time: str = Form(""),
    device: str = Form(""),
    participant: str = Form(""),
    video: Optional[UploadFile] = File(None),
):
    if mood not in MOODS:
        raise HTTPException(400, "mood must be an integer 1-5")

    db = get_db()
    now = datetime.now(timezone.utc)
    record_id = str(uuid.uuid4())
    base = {"record_id": record_id, "participant": participant.strip(), "server_time": now,
            "client_time": client_time, "device": device}
    saved = {}

    db.sentiments.insert_one({**base, "mood": mood, "mood_label": MOODS[mood], "note": note})
    saved["sentiment"] = True

    if latitude is not None and longitude is not None:
        db.gps.insert_one({**base, "latitude": latitude, "longitude": longitude, "accuracy_m": accuracy})
        saved["gps"] = True

    if video is not None:
        data = video.file.read()
        if data:
            filename = video.filename or f"{record_id}.mp4"
            content_type = video.content_type or "video/mp4"
            file_id = get_fs().put(data, filename=filename, content_type=content_type, record_id=record_id)
            db.vlogs.insert_one({
                **base,
                "file_id": str(file_id),
                "filename": filename,
                "content_type": content_type,
                "size_bytes": len(data),
            })
            saved["vlog"] = True

    return {"ok": True, "record_id": record_id, "saved": saved, "server_time": now.isoformat()}


@app.get("/vlogs/{file_id}")
def get_vlog(file_id: str, download: bool = False):
    try:
        f = get_fs().get(ObjectId(file_id))
    except Exception:
        raise HTTPException(404, "Video not found")
    disposition = "attachment" if download else "inline"
    headers = {"Content-Disposition": f'{disposition}; filename="{f.filename}"'}
    return StreamingResponse(iter([f.read()]), media_type=f.content_type or "video/mp4", headers=headers)


# ---------------------------------------------------------------- export

@app.get("/export/vlogs.zip")
def export_vlogs_zip():
    fs = get_fs()
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_STORED) as z:
        for v in fetch("vlogs"):
            try:
                data = fs.get(ObjectId(v["file_id"])).read()
            except Exception:
                continue
            ext = os.path.splitext(v.get("filename", ""))[1] or ".mp4"
            stamp = v["server_time_taipei"].replace(":", "").replace(" ", "_")
            z.writestr(f"vlog_{stamp}_{v['record_id'][:8]}{ext}", data)
        z.writestr("vlogs.json", json.dumps(fetch("vlogs"), ensure_ascii=False, indent=2))
    return Response(buf.getvalue(), media_type="application/zip",
                    headers={"Content-Disposition": 'attachment; filename="emogo_vlogs.zip"'})


@app.get("/export/{kind}.json")
def export_json(kind: str):
    body = json.dumps(fetch(kind), ensure_ascii=False, indent=2)
    return Response(body, media_type="application/json",
                    headers={"Content-Disposition": f'attachment; filename="emogo_{kind}.json"'})


@app.get("/export/{kind}.csv")
def export_csv(kind: str):
    rows = fetch(kind)
    buf = io.StringIO()
    if rows:
        fields = []
        for r in rows:
            for k in r:
                if k not in fields:
                    fields.append(k)
        w = csv.DictWriter(buf, fieldnames=fields)
        w.writeheader()
        w.writerows(rows)
    # BOM so Excel opens Chinese/emoji correctly
    return Response("﻿" + buf.getvalue(), media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="emogo_{kind}.csv"'})


def span_info(rows: list) -> str:
    if len(rows) < 2:
        return "—"
    first = datetime.fromisoformat(rows[0]["server_time"])
    last = datetime.fromisoformat(rows[-1]["server_time"])
    hours = (last - first).total_seconds() / 3600
    mark = "✅" if hours > 12 else "⏳"
    return f"{hours:.1f} h {mark}"


def table(headers: list, body_rows: list) -> str:
    if not body_rows:
        return "<p class='empty'>No records yet.</p>"
    th = "".join(f"<th>{html.escape(h)}</th>" for h in headers)
    trs = "".join("<tr>" + "".join(f"<td>{c}</td>" for c in r) + "</tr>" for r in body_rows)
    return f"<div class='scroll'><table><thead><tr>{th}</tr></thead><tbody>{trs}</tbody></table></div>"


def e(x) -> str:
    return html.escape("" if x is None else str(x))


@app.get("/export", response_class=HTMLResponse)
def export_page():
    s, g, v = fetch("sentiments"), fetch("gps"), fetch("vlogs")

    s_rows = [[e(r["server_time_taipei"]), e(r.get("participant")), e(r.get("mood")), e(r.get("mood_label")), e(r.get("note")),
               e(r["record_id"][:8])] for r in s]
    g_rows = [[e(r["server_time_taipei"]), e(r.get("participant")), e(r.get("latitude")), e(r.get("longitude")), e(r.get("accuracy_m")),
               f"<a href='https://www.google.com/maps?q={e(r.get('latitude'))},{e(r.get('longitude'))}' target='_blank'>map</a>",
               e(r["record_id"][:8])] for r in g]
    v_rows = [[e(r["server_time_taipei"]), e(r.get("participant")),
               f"<video src='/vlogs/{e(r['file_id'])}' controls preload='metadata' width='180'></video>",
               f"<a href='/vlogs/{e(r['file_id'])}?download=true'>download</a>",
               e(round(r.get("size_bytes", 0) / 1024)) + " KB", e(r["record_id"][:8])] for r in v]

    def section(title, kind, rows_data, headers, rows, extra=""):
        return f"""
        <section>
          <h2>{title} <span class="count">{len(rows_data)} records · span {span_info(rows_data)}</span></h2>
          <p class="dl">Download:
            <a href="/export/{kind}.csv">CSV</a>
            <a href="/export/{kind}.json">JSON</a>{extra}
          </p>
          {table(headers, rows)}
        </section>"""

    page = f"""<!doctype html>
<html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>EmoGo Data Export</title>
<style>
  body {{ font-family: -apple-system, system-ui, sans-serif; max-width: 1000px; margin: 24px auto; padding: 0 16px; color:#222; }}
  h1 {{ margin-bottom: 4px; }}
  .sub {{ color:#666; margin-top:0; }}
  section {{ margin: 28px 0; }}
  h2 {{ border-bottom: 2px solid #eee; padding-bottom: 6px; }}
  .count {{ font-size: 14px; font-weight: normal; color:#666; margin-left: 8px; }}
  .dl a {{ display:inline-block; margin-right:8px; padding:4px 12px; background:#2563eb; color:#fff; border-radius:6px; text-decoration:none; font-size:14px; }}
  .scroll {{ overflow-x:auto; }}
  table {{ border-collapse: collapse; width: 100%; font-size: 14px; }}
  th, td {{ border: 1px solid #e5e5e5; padding: 6px 8px; text-align:left; vertical-align: middle; }}
  th {{ background: #f7f7f7; }}
  .empty {{ color:#999; }}
</style></head>
<body>
  <h1>EmoGo Data Export</h1>
  <p class="sub">All times are Asia/Taipei (UTC+8). Span = last record − first record.</p>
  {section("😊 Sentiments", "sentiments", s, ["Time", "Participant", "Mood (1-5)", "Label", "Note", "Record"], s_rows)}
  {section("📍 GPS Coordinates", "gps", g, ["Time", "Participant", "Latitude", "Longitude", "Accuracy (m)", "Map", "Record"], g_rows)}
  {section("🎥 Vlogs", "vlogs", v, ["Time", "Participant", "Preview", "File", "Size", "Record"], v_rows,
           ' <a href="/export/vlogs.zip">All videos (ZIP)</a>')}
</body></html>"""
    return HTMLResponse(page)
