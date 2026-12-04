"""Lumi Gateway: đăng nhập Google + hạn mức/ngày + điều phối nhiều model (giải đáp -> kiểm tra chéo -> sửa).
Chạy: pip install -r requirements.txt; cp .env.example .env (rồi điền); uvicorn main:app --host 0.0.0.0 --port 8000"""
import os, re, json, time, sqlite3, hashlib, asyncio
from collections import defaultdict, deque
from datetime import datetime, timedelta, timezone
import httpx, jwt
from dotenv import load_dotenv
from fastapi import FastAPI, Depends, HTTPException, Header, Request
from fastapi.responses import StreamingResponse
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
from google.oauth2 import id_token
from google.auth.transport import requests as grequests

load_dotenv()
CLIENT_ID, JWT_SECRET = os.environ["GOOGLE_CLIENT_ID"], os.environ["JWT_SECRET"]
DAILY_LIMIT = int(os.getenv("DAILY_LIMIT", "30"))
PROVIDERS = json.loads(os.environ["PROVIDERS"])
app = FastAPI()
app.add_middleware(CORSMiddleware, allow_origins=[o.strip() for o in os.getenv("ALLOWED_ORIGINS", "*").split(",")], allow_methods=["*"], allow_headers=["*"])
db = sqlite3.connect(os.getenv("DB_PATH", "usage.db"), check_same_thread=False)
db.execute("CREATE TABLE IF NOT EXISTS usage(email TEXT, day TEXT, n INTEGER, PRIMARY KEY(email, day))")
db.execute("CREATE TABLE IF NOT EXISTS userdata(email TEXT PRIMARY KEY, data TEXT, updated INTEGER)")
cache: dict = {}
stats = defaultdict(int)  # đếm model thành công/lỗi (mất khi khởi động lại)
ADMINS = {e.strip().lower() for e in os.getenv("ADMIN_EMAILS", "").split(",") if e.strip()}
def is_admin(email): return email.lower() in ADMINS
hits = defaultdict(deque)
def throttle(key, limit, window=60):  # giới hạn tốc độ (trượt theo thời gian)
    now = time.time(); q = hits[key]
    while q and now - q[0] > window: q.popleft()
    if len(q) >= limit: raise HTTPException(429, "Bạn thao tác quá nhanh, vui lòng chờ một chút.")
    q.append(now)
def client_ip(req: Request): return (req.headers.get("x-forwarded-for") or req.client.host).split(",")[0].strip()
COMPLEX = re.compile(r"code|lỗi|tính|giải|chứng minh|bài tập|trắc nghiệm|quiz|flashcard|so sánh|tại sao|\d\s*[+\-*/^=]\s*\d", re.I)

def today(): return datetime.now(timezone(timedelta(hours=7))).strftime("%Y-%m-%d")
def used(email):
    r = db.execute("SELECT n FROM usage WHERE email=? AND day=?", (email, today())).fetchone()
    return r[0] if r else 0
def remaining(email): return 9999 if is_admin(email) else remaining(email)
def bump(email):
    db.execute("INSERT INTO usage VALUES(?,?,1) ON CONFLICT(email,day) DO UPDATE SET n=n+1", (email, today())); db.commit()
def user_from(authorization: str = Header(None)):
    try: return jwt.decode((authorization or "").removeprefix("Bearer "), JWT_SECRET, algorithms=["HS256"])
    except Exception: raise HTTPException(401, "Phiên đăng nhập hết hạn")

class GoogleIn(BaseModel): credential: str
class ChatIn(BaseModel):
    prompt: str
    history: list[dict] = []
    doc: str = ""
    doc_name: str = ""
    strict: bool = True

@app.post("/auth/google")
async def auth_google(b: GoogleIn, req: Request):
    throttle("auth:" + client_ip(req), 10)
    try: info = await asyncio.to_thread(id_token.verify_oauth2_token, b.credential, grequests.Request(), CLIENT_ID)
    except Exception: raise HTTPException(401, "Token Google không hợp lệ")
    if not info.get("email_verified"): raise HTTPException(403, "Email chưa được xác minh")
    u = {"email": info["email"], "name": info.get("name", info["email"]), "picture": info.get("picture", ""), "admin": is_admin(info["email"])}
    token = jwt.encode({**u, "exp": datetime.now(timezone.utc) + timedelta(days=7)}, JWT_SECRET, algorithm="HS256")
    return {"token": token, "user": u, "remaining": remaining(u["email"])}

async def call(client, p, msgs, mx):
    r = await client.post(p["baseUrl"].rstrip("/") + "/chat/completions", headers={"Authorization": "Bearer " + p["apiKey"]},
                          json={"model": p["model"], "messages": msgs, "max_tokens": mx, "temperature": 0.3})
    r.raise_for_status(); j = r.json()
    return j["choices"][0]["message"]["content"] or "", j.get("usage", {}).get("total_tokens", 0)

async def try_role(client, role, msgs, mx, trace, skip=None):
    for p in PROVIDERS:  # model lỗi/hết lượt -> tự chuyển model khác cùng vai
        if p is skip or p["role"] not in (role, "both"): continue
        try:
            text, tok = await call(client, p, msgs, mx); stats["ok:" + p["name"]] += 1; return p, text, tok
        except Exception: stats["err:" + p["name"]] += 1; trace.append(f"⚠️ {p['name']} không phản hồi")
    return None

def precheck(req: Request, email: str):
    throttle("ip:" + client_ip(req), 30); throttle("u:" + email, 6)
    if not is_admin(email) and used(email) >= DAILY_LIMIT: raise HTTPException(429, f"Bạn đã dùng hết {DAILY_LIMIT} lượt hôm nay. Mai quay lại nhé!")

async def stream_call(client, p, msgs, mx):
    async with client.stream("POST", p["baseUrl"].rstrip("/") + "/chat/completions", headers={"Authorization": "Bearer " + p["apiKey"]},
                             json={"model": p["model"], "messages": msgs, "max_tokens": mx, "temperature": 0.3, "stream": True}) as r:
        r.raise_for_status()
        async for line in r.aiter_lines():
            if not line.startswith("data:"): continue
            d = line[5:].strip()
            if d == "[DONE]": break
            try: ch = json.loads(d)["choices"][0]["delta"].get("content")
            except Exception: continue
            if ch: yield ch

async def stream_role(client, role, msgs, mx, trace, skip=None):
    """Phát từng đoạn chữ; model lỗi giữa chừng -> gửi 'reset' rồi thử model khác cùng vai."""
    for p in PROVIDERS:
        if p is skip or p["role"] not in (role, "both"): continue
        full = ""
        try:
            async for ch in stream_call(client, p, msgs, mx):
                full += ch; yield ("delta", ch)
            if full: stats["ok:" + p["name"]] += 1; yield ("end", p, full); return
        except Exception: pass
        stats["err:" + p["name"]] += 1; trace.append(f"⚠️ {p['name']} không phản hồi")
        if full: yield ("reset", "")
    yield ("end", None, "")

async def pipeline(b: ChatIn, email: str):
    prompt, doc = b.prompt[:4000], b.doc[:12000]
    key = None if b.history else hashlib.sha256((prompt + doc + str(b.strict)).encode()).hexdigest()
    if key in cache:
        yield {"t": "delta", "v": cache[key]}
        yield {"t": "done", "trace": "♻️ Kết quả có sẵn (không tốn lượt)", "remaining": remaining(email)}; return
    hist = [{"role": "assistant" if h.get("role") == "assistant" else "user", "content": (str(h.get("content", "")) or "(trống)")[:1500]} for h in b.history[-6:]]
    sys = {"role": "system", "content": "Bạn là trợ lý học tập. Trả lời tiếng Việt, Markdown, ngắn gọn, chính xác; nếu không chắc hãy nói rõ. Viết công thức toán bằng LaTeX, đặt trong \\( ... \\) hoặc \\[ ... \\]." + (" Chỉ dựa vào tài liệu đính kèm." if doc else "") + (" Không bịa đặt; nếu thiếu căn cứ hãy nói rõ là không chắc." if b.strict else "")}
    msgs = [sys, *hist, {"role": "user", "content": prompt + (f"\n\n[Tài liệu: {b.doc_name}]\n{doc}" if doc else "")}]
    trace, tokens, p, answer = [], 0, None, ""
    async with httpx.AsyncClient(timeout=60) as client:
        async for ev in stream_role(client, "solver", msgs, 1500, trace):  # người dùng thấy câu trả lời ngay khi model sinh ra
            if ev[0] == "delta": yield {"t": "delta", "v": ev[1]}
            elif ev[0] == "reset": yield {"t": "reset"}
            else: p, answer = ev[1], ev[2]
        if not p: yield {"t": "error", "v": "Hệ thống AI đang quá tải, vui lòng thử lại sau ít phút."}; return
        tokens += len(answer) // 3; trace.insert(0, f"{p['name']} giải đáp")
        if doc or len(prompt) > 200 or COMPLEX.search(prompt):
            yield {"t": "status", "v": "Đang kiểm tra chéo…"}
            chk = [{"role": "system", "content": 'Bạn là người kiểm tra. Chỉ trả JSON: {"ok":true|false,"issues":["..."]}. ok=false chỉ khi có lỗi sự thật, tính toán hoặc code rõ ràng; bỏ qua văn phong.'},
                   {"role": "user", "content": f"Câu hỏi: {prompt[:1500]}\n{('Tài liệu (trích): ' + doc[:3000] + chr(10)) if doc else ''}Câu trả lời cần kiểm tra:\n{answer}"}]
            c = await try_role(client, "checker", chk, 300, trace, skip=p)
            if not c: trace.append("chưa kiểm tra chéo")
            else:
                cp, ctext, ctok = c; tokens += ctok
                try: v = json.loads(re.search(r"\{[\s\S]*\}", ctext).group(0))
                except Exception: v = None
                if v is None: trace.append(f"{cp['name']} kiểm tra: không đọc được")
                elif v.get("ok"): trace.append(f"{cp['name']} kiểm tra ✅")
                else:
                    trace.append(f"{cp['name']} phát hiện lỗi")
                    yield {"t": "status", "v": "Phát hiện lỗi, đang sửa lại…"}
                    fix = [*msgs, {"role": "assistant", "content": answer}, {"role": "user", "content": "Người kiểm tra nêu: " + "; ".join(map(str, v.get("issues", []))) + ". Hãy sửa và trả lời lại đầy đủ, ngắn gọn."}]
                    yield {"t": "reset"}; r = None
                    async for ev in stream_role(client, "solver", fix, 1500, trace):
                        if ev[0] == "delta": yield {"t": "delta", "v": ev[1]}
                        elif ev[0] == "reset": yield {"t": "reset"}
                        else: r = ev
                    if r and r[1]: answer = r[2]; tokens += len(answer) // 3; trace.append(f"{r[1]['name']} sửa lại ✏️")
                    else: yield {"t": "delta", "v": answer}  # sửa thất bại -> trả lại bản gốc
        else: trace.append("câu đơn giản → bỏ qua kiểm tra")
    bump(email)
    if key and len(cache) < 500: cache[key] = answer
    yield {"t": "done", "trace": " → ".join(trace) + f" · ~{tokens} token (ước tính)", "remaining": remaining(email)}

@app.post("/v1/chat/stream")
async def chat_stream(b: ChatIn, req: Request, u=Depends(user_from)):
    precheck(req, u["email"])
    async def gen():
        async for ev in pipeline(b, u["email"]): yield "data: " + json.dumps(ev, ensure_ascii=False) + "\n\n"
    return StreamingResponse(gen(), media_type="text/event-stream", headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

@app.post("/v1/chat")  # bản không streaming (giữ để tương thích)
async def chat(b: ChatIn, req: Request, u=Depends(user_from)):
    precheck(req, u["email"]); text, out = "", {}
    async for ev in pipeline(b, u["email"]):
        if ev["t"] == "delta": text += ev["v"]
        elif ev["t"] == "reset": text = ""
        elif ev["t"] == "error": raise HTTPException(503, ev["v"])
        elif ev["t"] == "done": out = ev
    return {"reply": text, "trace": out.get("trace", ""), "remaining": out.get("remaining")}


# ===== Đồng bộ dữ liệu theo tài khoản (lịch sử chat, mục tiêu, lịch ôn) =====
class SyncIn(BaseModel): data: dict

@app.get("/v1/sync")
async def get_sync(u=Depends(user_from)):
    throttle("sync:" + u["email"], 30)
    r = db.execute("SELECT data, updated FROM userdata WHERE email=?", (u["email"],)).fetchone()
    return {"data": json.loads(r[0]) if r else None, "updated": r[1] if r else 0}

@app.put("/v1/sync")
async def put_sync(b: SyncIn, req: Request, u=Depends(user_from)):
    throttle("sync:" + u["email"], 30)
    if int(req.headers.get("content-length") or 0) > 1_200_000: raise HTTPException(413, "Dữ liệu quá lớn")
    raw = json.dumps(b.data, ensure_ascii=False)
    if len(raw.encode()) > 1_000_000: raise HTTPException(413, "Dữ liệu quá lớn")
    db.execute("INSERT INTO userdata VALUES(?,?,?) ON CONFLICT(email) DO UPDATE SET data=excluded.data, updated=excluded.updated", (u["email"], raw, int(time.time())))
    db.commit(); return {"ok": True}

@app.delete("/v1/sync")
async def del_sync(u=Depends(user_from)):
    for t in ("userdata", "studylog", "profile"): db.execute(f"DELETE FROM {t} WHERE email=?", (u["email"],))
    db.commit(); return {"ok": True}


# ===== Thống kê cho admin (email nằm trong ADMIN_EMAILS) =====
@app.get("/v1/admin/stats")
async def admin_stats(u=Depends(user_from)):
    if not is_admin(u["email"]): raise HTTPException(403, "Chỉ dành cho admin")
    since = (datetime.now(timezone(timedelta(hours=7))) - timedelta(days=6)).strftime("%Y-%m-%d")
    days = [{"day": d, "users": n, "requests": r} for d, n, r in db.execute("SELECT day, COUNT(*), SUM(n) FROM usage WHERE day >= ? GROUP BY day ORDER BY day", (since,))]
    return {"days": days, "synced_users": db.execute("SELECT COUNT(*) FROM userdata").fetchone()[0], "providers_since_restart": dict(stats)}


# ===== Bảng xếp hạng thời gian học (chỉ người đã bật tham gia mới hiển thị) =====
VN = timezone(timedelta(hours=7))
db.execute("CREATE TABLE IF NOT EXISTS studylog(email TEXT, day TEXT, sec INTEGER, ts INTEGER, PRIMARY KEY(email, day))")
db.execute("CREATE TABLE IF NOT EXISTS profile(email TEXT PRIMARY KEY, nick TEXT, optin INTEGER)")
class StudyIn(BaseModel): sec: int
class ProfileIn(BaseModel):
    nick: str = ""
    optin: bool = False

@app.put("/v1/study")
async def put_study(b: StudyIn, u=Depends(user_from)):
    email = u["email"]; throttle("study:" + email, 20)
    now = int(time.time()); d = datetime.now(VN); since_midnight = d.hour * 3600 + d.minute * 60 + d.second
    r = db.execute("SELECT sec, ts FROM studylog WHERE email=? AND day=?", (email, today())).fetchone()
    old, last = r if r else (0, None)
    # chống gian lận cơ bản: số giây không thể tăng nhanh hơn thời gian thật trôi qua
    cap = since_midnight if last is None else min(since_midnight, old + (now - last) + 90)
    new = max(old, min(max(b.sec, 0), cap))
    db.execute("INSERT INTO studylog VALUES(?,?,?,?) ON CONFLICT(email, day) DO UPDATE SET sec=excluded.sec, ts=excluded.ts", (email, today(), new, now)); db.commit()
    return {"sec": new}

@app.post("/v1/profile")
async def set_profile(b: ProfileIn, u=Depends(user_from)):
    nick = re.sub(r"[\x00-\x1f<>]", "", b.nick).strip()[:20]
    if b.optin and len(nick) < 2: raise HTTPException(400, "Biệt danh cần ít nhất 2 ký tự")
    db.execute("INSERT INTO profile VALUES(?,?,?) ON CONFLICT(email) DO UPDATE SET nick=excluded.nick, optin=excluded.optin", (u["email"], nick, int(b.optin))); db.commit()
    return {"ok": True}

@app.get("/v1/leaderboard")
async def leaderboard(period: str = "week", u=Depends(user_from)):
    email = u["email"]; throttle("lb:" + email, 30)
    d = datetime.now(VN); fmt = "%Y-%m-%d"
    start = {"day": d.strftime(fmt), "week": (d - timedelta(days=d.weekday())).strftime(fmt), "month": d.strftime("%Y-%m-01"), "all": "0000-00-00"}.get(period)
    if start is None: raise HTTPException(400, "period không hợp lệ")
    q = "FROM studylog s JOIN profile p ON p.email=s.email AND p.optin=1 WHERE s.day>=? GROUP BY s.email"
    rows = db.execute(f"SELECT p.nick, SUM(s.sec) t, s.email {q} HAVING t>0 ORDER BY t DESC LIMIT 20", (start,)).fetchall()
    mine = db.execute("SELECT COALESCE(SUM(sec),0) FROM studylog WHERE email=? AND day>=?", (email, start)).fetchone()[0]
    pr = db.execute("SELECT nick, optin FROM profile WHERE email=?", (email,)).fetchone() or ("", 0)
    rank = db.execute(f"SELECT COUNT(*) FROM (SELECT SUM(s.sec) t {q} HAVING t>?)", (start, mine)).fetchone()[0] + 1 if pr[1] else None
    return {"top": [{"nick": n, "sec": t, "me": e == email} for n, t, e in rows], "me": {"sec": mine, "rank": rank}, "profile": {"nick": pr[0], "optin": bool(pr[1])}}
