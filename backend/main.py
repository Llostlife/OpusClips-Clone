"""ClipForge local API. Processing is genuine and only runs when dependencies are installed."""
from __future__ import annotations
import json, os, re, shutil, sqlite3, subprocess, tempfile, time, uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from fastapi import BackgroundTasks, FastAPI, File, Form, HTTPException, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

ROOT = Path(__file__).resolve().parent.parent
from dotenv import load_dotenv
load_dotenv(ROOT / ".env")
DATA = Path(os.environ.get("CLIPFORGE_DATA_DIR", ROOT / "data")).resolve()
UPLOADS, OUTPUTS, TEMP = DATA / "uploads", DATA / "clips", DATA / "tmp"
DB_PATH = DATA / "clipforge.sqlite3"
MAX_BYTES = int(os.environ.get("CLIPFORGE_MAX_UPLOAD_BYTES", 5 * 1024**3))
ALLOWED = {".mp4", ".mov", ".m4v", ".webm", ".mkv", ".avi"}
for folder in (UPLOADS, OUTPUTS, TEMP): folder.mkdir(parents=True, exist_ok=True)
app = FastAPI(title="ClipForge Local API", version="0.1.0")
app.add_middleware(CORSMiddleware, allow_origins=["http://127.0.0.1:8000", "http://localhost:8000", "null"], allow_methods=["GET", "POST", "PATCH", "DELETE"], allow_headers=["*"])


@contextmanager
def db():
    c = sqlite3.connect(DB_PATH, timeout=30); c.row_factory = sqlite3.Row
    c.execute("PRAGMA journal_mode=WAL")
    c.executescript("""CREATE TABLE IF NOT EXISTS projects(id TEXT PRIMARY KEY,title TEXT NOT NULL,filename TEXT NOT NULL,path TEXT NOT NULL,size INTEGER NOT NULL,duration REAL DEFAULT 0,width INTEGER DEFAULT 0,height INTEGER DEFAULT 0,status TEXT NOT NULL DEFAULT 'uploaded',progress INTEGER NOT NULL DEFAULT 0,error TEXT,created_at INTEGER NOT NULL,stage TEXT NOT NULL DEFAULT 'Queued',min_duration INTEGER NOT NULL DEFAULT 15,max_duration INTEGER NOT NULL DEFAULT 30,max_clips INTEGER NOT NULL DEFAULT 10);
    CREATE TABLE IF NOT EXISTS clips(id TEXT PRIMARY KEY,project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,title TEXT NOT NULL,description TEXT,start REAL NOT NULL,end REAL NOT NULL,score REAL DEFAULT 0,reason TEXT,caption TEXT,transcript_json TEXT NOT NULL,path TEXT,created_at INTEGER NOT NULL);""")
    columns={r[1] for r in c.execute("PRAGMA table_info(projects)").fetchall()}
    for name,definition in (("stage","TEXT NOT NULL DEFAULT 'Queued'"),("min_duration","INTEGER NOT NULL DEFAULT 15"),("max_duration","INTEGER NOT NULL DEFAULT 30"),("max_clips","INTEGER NOT NULL DEFAULT 10")):
        if name not in columns:c.execute(f"ALTER TABLE projects ADD COLUMN {name} {definition}")
    try:
        yield c
        c.commit()
    except Exception:
        c.rollback()
        raise
    finally:
        c.close()

@app.on_event("startup")
def recover_interrupted_jobs():
    # FastAPI background tasks do not survive a server restart. Keep source files,
    # surface the interruption, and let the user retry from the project card.
    with db() as c:
        c.execute("UPDATE projects SET status='error',stage='Interrupted',error='Processing stopped before the server restarted. Your source video is safe; choose Retry to run it again.' WHERE status IN ('queued','processing')")

def row(r): return dict(r) if r else None

def ffmpeg_path(): return shutil.which("ffmpeg")
def probe(path: Path) -> dict[str, Any]:
    exe = shutil.which("ffprobe")
    if not exe: raise RuntimeError("FFprobe was not found. Install FFmpeg and ensure ffprobe is on PATH.")
    result = subprocess.run([exe,"-v","error","-show_entries","format=duration:stream=codec_type,width,height","-of","json",str(path)],capture_output=True,text=True,timeout=90)
    if result.returncode: raise RuntimeError("FFprobe could not read this video: " + result.stderr[-500:])
    data=json.loads(result.stdout); streams=data.get("streams",[]); v=next((s for s in streams if s.get("codec_type")=="video"),{})
    return {"duration":float(data.get("format",{}).get("duration",0) or 0),"width":int(v.get("width",0)),"height":int(v.get("height",0))}

def set_project(pid: str, **values):
    if not values:return
    keys=list(values); sql=", ".join(f"{k}=?" for k in keys)
    with db() as c: c.execute(f"UPDATE projects SET {sql} WHERE id=?", [values[k] for k in keys]+[pid])

@app.get("/api/health")
def health():
    try:
        import faster_whisper  # noqa
        whisper=True
    except ImportError: whisper=False
    return {"status":"ok","ffmpeg":bool(ffmpeg_path()),"faster_whisper":whisper,"gemini_configured":bool(os.getenv("GEMINI_API_KEY")),"data_dir":str(DATA)}

@app.get("/api/projects")
def projects():
    with db() as c: rows=c.execute("SELECT * FROM projects ORDER BY created_at DESC").fetchall()
    return [dict(r) for r in rows]

@app.post("/api/projects")
async def create_project(background: BackgroundTasks, file: UploadFile=File(...), title: str=Form(""), min_duration: int=Form(15), max_duration: int=Form(30), max_clips: int=Form(10)):
    suffix=Path(file.filename or "").suffix.lower()
    if suffix not in ALLOWED: raise HTTPException(415,"Unsupported video format. Use MP4, MOV, WEBM, MKV, M4V, or AVI.")
    pid=uuid.uuid4().hex; target=UPLOADS / f"{pid}{suffix}"; size=0
    try:
        with target.open("xb") as out:
            while chunk:=await file.read(1024*1024):
                size+=len(chunk)
                if size>MAX_BYTES: raise HTTPException(413,"Video exceeds the configured upload limit.")
                out.write(chunk)
        meta=probe(target)
        if not meta["duration"]: raise ValueError("Video duration could not be determined.")
    except HTTPException:
        target.unlink(missing_ok=True); raise
    except Exception as e:
        target.unlink(missing_ok=True); raise HTTPException(422,f"Video validation failed: {e}") from e
    name=(title or Path(file.filename or "Video").stem).strip()[:100] or "Video"
    with db() as c: c.execute("INSERT INTO projects(id,title,filename,path,size,duration,width,height,status,progress,created_at,min_duration,max_duration,max_clips) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",(pid,name,file.filename or target.name,str(target),size,meta["duration"],meta["width"],meta["height"],"queued",0,int(time.time()),int(min_duration),int(max_duration),int(max_clips)))
    background.add_task(process_project,pid,int(min_duration),int(max_duration),int(max_clips))
    with db() as c: result=row(c.execute("SELECT * FROM projects WHERE id=?",(pid,)).fetchone())
    return result

@app.get("/api/projects/{pid}")
def get_project(pid: str):
    with db() as c:
        p=c.execute("SELECT * FROM projects WHERE id=?",(pid,)).fetchone()
        if not p: raise HTTPException(404,"Project not found")
        clips=c.execute("SELECT * FROM clips WHERE project_id=? ORDER BY start",(pid,)).fetchall()
    out=dict(p); out["clips"]=[dict(x) for x in clips]; return out

@app.get("/api/projects/{pid}/source")
def source(pid: str):
    with db() as c:r=c.execute("SELECT path,filename FROM projects WHERE id=?",(pid,)).fetchone()
    if not r or not Path(r["path"]).is_file(): raise HTTPException(404,"Video not found")
    return FileResponse(r["path"],filename=r["filename"])

@app.get("/api/clips")
def clips():
    with db() as c: rows=c.execute("SELECT clips.*,projects.title AS project_title FROM clips JOIN projects ON projects.id=clips.project_id ORDER BY clips.created_at DESC").fetchall()
    return [dict(r) for r in rows]

@app.get("/api/clips/{cid}/download")
def download_clip(cid: str):
    with db() as c:r=c.execute("SELECT path,title FROM clips WHERE id=?",(cid,)).fetchone()
    if not r or not r["path"] or not Path(r["path"]).is_file(): raise HTTPException(404,"Rendered clip not found")
    return FileResponse(r["path"],media_type="video/mp4",filename=Path(r["path"]).name)

@app.get("/api/projects/{pid}/download.zip")
def download_zip(pid: str):
    import zipfile
    with db() as c:
        p=c.execute("SELECT title FROM projects WHERE id=?",(pid,)).fetchone(); clips=c.execute("SELECT path FROM clips WHERE project_id=?",(pid,)).fetchall()
    if not p: raise HTTPException(404,"Project not found")
    if not clips: raise HTTPException(404,"No rendered clips are available")
    out=TEMP/f"{pid}-clips.zip"
    with zipfile.ZipFile(out,"w",zipfile.ZIP_DEFLATED) as z:
        for item in clips:
            path=Path(item["path"] or "")
            if path.is_file(): z.write(path,path.name)
    return FileResponse(out,media_type="application/zip",filename=f"{p['title']}-clips.zip")

@app.delete("/api/projects/{pid}")
def delete_project(pid: str):
    with db() as c:
        r=c.execute("SELECT path,status FROM projects WHERE id=?",(pid,)).fetchone()
        if not r: raise HTTPException(404,"Project not found")
        if r["status"] in {"queued","processing"}: raise HTTPException(409,"This project is still processing. Wait for it to finish before deleting it.")
        clip_paths=[x["path"] for x in c.execute("SELECT path FROM clips WHERE project_id=?",(pid,)).fetchall()]
        c.execute("DELETE FROM clips WHERE project_id=?",(pid,)); c.execute("DELETE FROM projects WHERE id=?",(pid,))
    for path in [r["path"],*clip_paths]:
        if path: Path(path).unlink(missing_ok=True)
    return {"deleted":pid}

class RegenerateRequest(BaseModel): min_duration:int|None=None; max_duration:int|None=None; max_clips:int|None=None
@app.post("/api/projects/{pid}/process")
def process_again(pid: str, body: RegenerateRequest, background: BackgroundTasks):
    with db() as c:
        p=c.execute("SELECT id,status,min_duration,max_duration,max_clips FROM projects WHERE id=?",(pid,)).fetchone()
        if not p: raise HTTPException(404,"Project not found")
        if p["status"] in {"queued","processing"}: raise HTTPException(409,"Project is already processing")
        minimum=int(body.min_duration if body.min_duration is not None else p["min_duration"])
        maximum=int(body.max_duration if body.max_duration is not None else p["max_duration"])
        limit=int(body.max_clips if body.max_clips is not None else p["max_clips"])
        c.execute("UPDATE projects SET status='queued',progress=0,error=NULL,stage='Queued for processing',min_duration=?,max_duration=?,max_clips=? WHERE id=?",(minimum,maximum,limit,pid))
    background.add_task(process_project,pid,minimum,maximum,limit)
    return {"id":pid,"status":"queued"}

@app.patch("/api/clips/{cid}")
def update_clip(cid: str, body: dict[str,Any]):
    allowed={"title","caption"}; changes={k:str(v)[:500] for k,v in body.items() if k in allowed}
    if not changes: raise HTTPException(400,"No editable fields supplied")
    with db() as c:
        c.execute("UPDATE clips SET "+", ".join(k+"=?" for k in changes)+" WHERE id=?",[*changes.values(),cid])
        r=c.execute("SELECT * FROM clips WHERE id=?",(cid,)).fetchone()
    if not r: raise HTTPException(404,"Clip not found")
    return dict(r)

@app.delete("/api/clips/{cid}")
def delete_clip(cid: str):
    with db() as c:
        r=c.execute("SELECT path FROM clips WHERE id=?",(cid,)).fetchone()
        if not r: raise HTTPException(404,"Clip not found")
        c.execute("DELETE FROM clips WHERE id=?",(cid,))
    if r["path"]: Path(r["path"]).unlink(missing_ok=True)
    return {"deleted":cid}

def whisper_segments(video: Path, pid: str, duration: float) -> list[dict]:
    from faster_whisper import WhisperModel
    set_project(pid,status="processing",progress=0,stage="Loading Whisper model · first run may take longer")
    model_name=os.getenv("WHISPER_MODEL","small"); device=os.getenv("WHISPER_DEVICE","cpu"); compute=os.getenv("WHISPER_COMPUTE_TYPE","int8")
    model=WhisperModel(model_name,device=device,compute_type=compute)
    set_project(pid,progress=0,stage="Transcribing audio · waiting for first segment")
    segments,info=model.transcribe(str(video),word_timestamps=True,vad_filter=True,beam_size=5)
    out=[]; last_coverage=-1
    for s in segments:
        words=[{"start":float(w.start),"end":float(w.end),"text":w.word} for w in (s.words or [])]
        out.append({"start":float(s.start),"end":float(s.end),"text":s.text.strip(),"words":words})
        # Faster-Whisper is lazy; only emitted timestamps provide a real progress signal.
        coverage=min(100,max(0,int(float(s.end)/max(duration,1)*100)))
        if coverage>last_coverage:
            set_project(pid,progress=int(46*coverage/100),stage=f"Transcribing audio · {coverage}% of source")
            last_coverage=coverage
    set_project(pid,progress=46,stage="Transcription complete")
    return out

def group_segments(segments: list[dict], duration: float, minimum: int, maximum: int, limit: int) -> list[dict]:
    """Rank real transcript windows; sparse speech can use a source-timed window with enough spoken content."""
    if not segments:return []
    minimum=max(8,min(90,minimum)); maximum=max(minimum,min(90,maximum)); candidates=[]
    def add_candidate(start_index: int,end_index: int,start: float,end: float,text: str,reason: str):
        words={w.strip(".,!?;:").lower() for w in re.findall(r"[\w'-]+",text) if len(w)>3}
        emotional=sum(1 for w in words if w in {"because","secret","mistake","truth","never","always","wrong","best","worst","learned","important","surprising","changed","believe","actually","why","how"})
        score=min(98,max(38,47+emotional*6+int(min(len(words),18)/3)))
        candidates.append({"start_index":start_index,"end_index":end_index,"start":start,"end":end,"text":text,"score":score,"reason":reason})
    # Test each speech-segment pair. The former max-duration-first scan could
    # step over every valid 15–30 second window when speech had long gaps.
    for start_index,first in enumerate(segments):
        start=float(first["start"])
        for end_index in range(start_index+1,len(segments)):
            end=float(segments[end_index]["end"]); span=end-start
            if span>maximum+3:break
            if span<minimum:continue
            text=" ".join(s["text"] for s in segments[start_index:end_index+1]).strip()
            if text:add_candidate(start_index,end_index,start,end,text,"Transcript-based moment.")
            if len(candidates)>=400:break
        if len(candidates)>=400:break
    # If no utterance-aligned window meets the requested length, try a fixed
    # source window around speech. Keep it only when actual Whisper segments
    # cover enough of it; the clip still comes from the untouched source video.
    if not candidates and duration>=minimum:
        threshold=max(3.0,min(8.0,minimum*0.30)); seen=set()
        for i,segment in enumerate(segments):
            start=max(0.0,min(float(segment["start"])-2.0,duration-minimum)); end=start+minimum
            if round(start,1) in seen:continue
            seen.add(round(start,1))
            overlap=[s for s in segments if float(s["end"])>start and float(s["start"])<end]
            spoken=sum(max(0.0,min(end,float(s["end"]))-max(start,float(s["start"]))) for s in overlap)
            if spoken<threshold:continue
            word_text=[w.get("text","").strip() for s in overlap for w in s.get("words",[]) if float(w.get("end",0))>start and float(w.get("start",0))<end]
            text=" ".join(x for x in word_text if x) or " ".join(s["text"] for s in overlap).strip()
            if text:add_candidate(i,i,start,end,text,"Speech-centered source window with transcript-grounded captions.")
    candidates.sort(key=lambda c:c["score"],reverse=True)
    chosen=[]
    for c in candidates:
        if all(c["end"]<=x["start"] or c["start"]>=x["end"] for x in chosen): chosen.append(c)
        if len(chosen)>=max(1,min(30,limit)):break
    chosen.sort(key=lambda c:c["start"])
    return [{**c,"title":make_title(c["text"],i+1),"description":c["text"][:240],"reason":c["reason"]+" Add Gemini to improve editorial selection."} for i,c in enumerate(chosen)]

def make_title(text: str, i: int) -> str:
    clean=re.sub(r"\s+"," ",text).strip(" .?!")
    words=clean.split()
    if not words:return f"Moment {i:02d}"
    title=" ".join(words[:7])
    return (title[:56].rsplit(" ",1)[0] if len(title)>56 else title).capitalize()

def gemini_highlights(segments: list[dict], candidates: list[dict], minimum: int, maximum: int, limit: int) -> list[dict] | None:
    key=os.getenv("GEMINI_API_KEY")
    if not key or not candidates:return None
    from google import genai
    client=genai.Client(api_key=key); transcript="\n".join(f"[{s['start']:.2f}-{s['end']:.2f}] {s['text']}" for s in segments)
    prompt=f"""Select up to {limit} compelling vertical video clip moments from this timestamped transcript. Allowed duration {minimum}-{maximum} seconds. Avoid overlap and incomplete thoughts. Return only JSON array, each object start (seconds), end (seconds), title, description, caption, score (0-100), reason. Timestamps must lie inside transcript speech and text must be grounded in it. Transcript:\n{transcript}"""
    response=client.models.generate_content(model=os.getenv("GEMINI_MODEL","gemini-2.0-flash"),contents=prompt,config={"response_mime_type":"application/json"})
    raw=json.loads(response.text); output=[]
    for x in raw:
        try:
            start=max(0,float(x["start"])); end=min(float(segments[-1]["end"]),float(x["end"]))
            if end-start<minimum-2 or end-start>maximum+3:continue
            text=" ".join(s["text"] for s in segments if float(s["end"])>=start and float(s["start"])<=end)
            output.append({"start":start,"end":end,"text":text,"title":str(x.get("title") or make_title(text,len(output)+1))[:100],"description":str(x.get("description") or text)[:500],"caption":str(x.get("caption") or text)[:500],"score":max(0,min(100,float(x.get("score",70)))),"reason":str(x.get("reason") or "Selected from transcript context")[:500]})
        except (KeyError,TypeError,ValueError):continue
    output.sort(key=lambda x:x["score"],reverse=True); nonoverlap=[]
    for x in output:
        if all(x["end"]<=q["start"] or x["start"]>=q["end"] for q in nonoverlap):nonoverlap.append(x)
        if len(nonoverlap)>=limit:break
    return sorted(nonoverlap,key=lambda x:x["start"])

def ass_timestamp(seconds: float) -> str:
    centis=int(max(0,seconds)*100); hours,rem=divmod(centis,360000); minutes,rem=divmod(rem,6000); secs,cs=divmod(rem,100)
    return f"{hours}:{minutes:02d}:{secs:02d}.{cs:02d}"

def create_ass(clip: dict, outfile: Path):
    """Emit readable word-highlight subtitles aligned to Whisper word timestamps."""
    lines=["[Script Info]","ScriptType: v4.00+","PlayResX: 1080","PlayResY: 1920","ScaledBorderAndShadow: yes","","[V4+ Styles]","Format: Name,Fontname,Fontsize,PrimaryColour,SecondaryColour,OutlineColour,BackColour,Bold,Italic,Underline,StrikeOut,ScaleX,ScaleY,Spacing,Angle,BorderStyle,Outline,Shadow,Alignment,MarginL,MarginR,MarginV,Encoding","Style: Default,Arial,64,&H00FFFFFF,&H0000FF70,&H00101210,&H88000000,-1,0,0,0,100,100,1,0,1,4,2,2,68,68,225,1","","[Events]","Format: Layer,Start,End,Style,Name,MarginL,MarginR,MarginV,Effect,Text"]
    events=[]
    for seg in clip.get("segments",[]):
        words=[w for w in seg.get("words",[]) if clip["start"]<=w["start"]<=clip["end"]]
        if words:
            for pos in range(0,len(words),5):
                chunk=words[pos:pos+5]; start=max(0,chunk[0]["start"]-clip["start"]); end=max(start+.12,chunk[-1]["end"]-clip["start"])
                rendered=" ".join(("{\\c&H70FF00&}" if j==min(1,len(chunk)-1) else "{\\c&HFFFFFF&}")+w["text"].replace("{","\\{").replace("}","\\}") for j,w in enumerate(chunk))
                events.append(f"Dialogue: 0,{ass_timestamp(start)},{ass_timestamp(end)},Default,,0,0,0,,{rendered}")
        else:
            st=max(0,seg["start"]-clip["start"]); en=max(st+.3,seg["end"]-clip["start"])
            events.append(f"Dialogue: 0,{ass_timestamp(st)},{ass_timestamp(en)},Default,,0,0,0,,{seg['text'].replace(chr(10),' ')}")
    outfile.write_text("\n".join(lines+events),encoding="utf-8-sig")

def render_clip(project: dict, clip: dict, index: int):
    ff=ffmpeg_path()
    if not ff: raise RuntimeError("FFmpeg is required to generate clips. Install FFmpeg and add it to PATH.")
    cid=uuid.uuid4().hex; target=OUTPUTS/f"{project['id']}-{index:02d}-{cid[:6]}.mp4"
    height=1920; width=1080
    # Scale to fill 9:16 and center-crop. This preserves aspect ratio and never stretches.
    if project["width"]>project["height"]:
        vf=f"scale=-2:{height}:force_original_aspect_ratio=increase,crop={width}:{height},setsar=1"
    else:
        vf=f"scale=-2:{height}:force_original_aspect_ratio=increase,crop={width}:{height},setsar=1"
    ass=TEMP/f"{cid}.ass"; create_ass(clip,ass)
    ass_filter="subtitles='"+str(ass).replace("\\","/").replace(":","\\:").replace("'","\\'")+"'"
    vf+=","+ass_filter
    cmd=[ff,"-hide_banner","-loglevel","error","-ss",f"{clip['start']:.3f}","-i",project["path"],"-t",f"{clip['end']-clip['start']:.3f}","-vf",vf,"-c:v","libx264","-preset",os.getenv("FFMPEG_PRESET","veryfast"),"-crf","21","-c:a","aac","-b:a","160k","-movflags","+faststart","-y",str(target)]
    result=subprocess.run(cmd,capture_output=True,text=True,timeout=1800); ass.unlink(missing_ok=True)
    if result.returncode: raise RuntimeError("FFmpeg rendering failed: "+result.stderr[-1200:])
    return cid,target

def process_project(pid: str, minimum: int, maximum: int, limit: int):
    try:
        with db() as c:r=c.execute("SELECT * FROM projects WHERE id=?",(pid,)).fetchone()
        if not r:return
        project=dict(r); set_project(pid,status="processing",progress=0,error=None,stage="Preparing source video")
        segments=whisper_segments(Path(project["path"]),pid,float(project["duration"] or 0))
        if not segments: raise RuntimeError("Transcription completed but returned no speech segments.")
        transcript_file=TEMP/f"{pid}-transcript.json"; transcript_file.write_text(json.dumps(segments,ensure_ascii=False),encoding="utf-8")
        set_project(pid,progress=48,stage="Finding promising moments")
        candidates=group_segments(segments,project["duration"],minimum,maximum,limit)
        try:
            ai=gemini_highlights(segments,candidates,minimum,maximum,limit)
            if ai:candidates=ai
        except Exception as e:
            # Local, transcript-based selection remains genuine; report optional model failure in the log.
            print(f"Gemini analysis unavailable for {pid}: {e}")
        if not candidates:
            spoken=sum(max(0.0,float(s["end"])-float(s["start"])) for s in segments)
            threshold=max(3.0,min(8.0,minimum*0.30))
            raise RuntimeError(f"Whisper detected about {spoken:.1f} seconds of speech, but no {minimum}–{maximum}-second window contained at least {threshold:.1f} seconds of it. No clips were made. Try 8–15 seconds or check that the source has clear speech.")
        with db() as c:c.execute("DELETE FROM clips WHERE project_id=?",(pid,))
        total=len(candidates)
        for i,clip in enumerate(candidates,1):
            set_project(pid,stage=f"Rendering clip {i} of {total}")
            clip["segments"]=[s for s in segments if float(s["end"])>=clip["start"] and float(s["start"])<=clip["end"]]
            cid,path=render_clip(project,clip,i)
            with db() as c:c.execute("INSERT INTO clips(id,project_id,title,description,start,end,score,reason,caption,transcript_json,path,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",(cid,pid,clip["title"],clip["description"],clip["start"],clip["end"],clip.get("score",0),clip.get("reason","Transcript-based moment"),clip.get("caption",clip["text"]),json.dumps(clip["segments"],ensure_ascii=False),str(path),int(time.time())))
            set_project(pid,progress=50+int(49*i/total),stage=f"Rendered {i} of {total} clips")
        set_project(pid,status="complete",progress=100,stage="Complete")
    except Exception as e:
        set_project(pid,status="error",stage="Failed",error=str(e)[:2000])
        print(f"ClipForge processing failed for {pid}: {e}")
    finally:
        (TEMP/f"{pid}-transcript.json").unlink(missing_ok=True)

@app.get("/")
def index(): return FileResponse(ROOT / "index.html")

@app.get("/styles.css")
def styles(): return FileResponse(ROOT / "styles.css")

@app.get("/app.js")
def script(): return FileResponse(ROOT / "app.js")