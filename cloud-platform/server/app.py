from __future__ import annotations
import hashlib, hmac, json, os, re, secrets, sqlite3, time
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlparse
from fastapi import FastAPI, Request, HTTPException
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

ROOT=Path(__file__).resolve().parent.parent
DB=Path(os.getenv("ACE_DB_PATH","/data/acepresso.sqlite3"))
DB.parent.mkdir(parents=True,exist_ok=True)
HTTPS=os.getenv("ACE_HTTPS","1")=="1"
SESSION_AGE=30*86400
app=FastAPI(docs_url=None,redoc_url=None,openapi_url=None)

@contextmanager
def db():
    c=sqlite3.connect(DB,timeout=20,isolation_level=None)
    c.row_factory=sqlite3.Row
    c.execute("PRAGMA foreign_keys=ON")
    c.execute("PRAGMA busy_timeout=20000")
    try: yield c
    finally:c.close()

def password_hash(p):
    salt=secrets.token_bytes(16)
    return salt.hex()+":"+hashlib.scrypt(p.encode(),salt=salt,n=16384,r=8,p=1,maxmem=33554432).hex()

def password_valid(p,record):
    try:
        a,b=record.split(":")
        h=hashlib.scrypt(p.encode(),salt=bytes.fromhex(a),n=16384,r=8,p=1,maxmem=33554432)
        return hmac.compare_digest(h,bytes.fromhex(b))
    except (ValueError,TypeError):return False

def digest(s):return hashlib.sha256(s.encode()).hexdigest()
def error(status,message):raise HTTPException(status_code=status,detail=message)

def initialize():
    with db() as c:
        c.executescript("""
        PRAGMA journal_mode=WAL;
        CREATE TABLE IF NOT EXISTS cohorts(id INTEGER PRIMARY KEY,title TEXT NOT NULL UNIQUE);
        CREATE TABLE IF NOT EXISTS groups(id INTEGER PRIMARY KEY,cohort_id INTEGER NOT NULL REFERENCES cohorts(id),title TEXT NOT NULL,UNIQUE(cohort_id,title));
        CREATE TABLE IF NOT EXISTS users(id INTEGER PRIMARY KEY,name TEXT NOT NULL,login TEXT NOT NULL UNIQUE,passhash TEXT NOT NULL,role TEXT NOT NULL CHECK(role IN('admin','leader','student')),group_id INTEGER REFERENCES groups(id),created_at INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS invites(id INTEGER PRIMARY KEY,code_hash TEXT UNIQUE NOT NULL,group_id INTEGER NOT NULL REFERENCES groups(id),role TEXT NOT NULL CHECK(role IN('leader','student')),expires_at INTEGER NOT NULL,used_by INTEGER UNIQUE REFERENCES users(id),created_by INTEGER REFERENCES users(id),created_at INTEGER NOT NULL,revoked INTEGER NOT NULL DEFAULT 0);
        CREATE TABLE IF NOT EXISTS sessions(token_hash TEXT PRIMARY KEY,user_id INTEGER NOT NULL REFERENCES users(id),expires_at INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS progress(user_id INTEGER PRIMARY KEY REFERENCES users(id),data TEXT NOT NULL,updated_at INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS reviews(student_id INTEGER NOT NULL REFERENCES users(id),reviewer_id INTEGER NOT NULL REFERENCES users(id),day INTEGER NOT NULL CHECK(day BETWEEN 1 AND 21),score INTEGER NOT NULL CHECK(score BETWEEN 0 AND 15),comment TEXT NOT NULL,updated_at INTEGER NOT NULL,PRIMARY KEY(student_id,day));
        CREATE TABLE IF NOT EXISTS attempts(ip TEXT NOT NULL,at INTEGER NOT NULL);
        CREATE INDEX IF NOT EXISTS attempts_ix ON attempts(ip,at);
        CREATE TABLE IF NOT EXISTS leader_password_resets(
          id INTEGER PRIMARY KEY,
          user_id INTEGER NOT NULL REFERENCES users(id),
          code_hash TEXT NOT NULL UNIQUE,
          issued_by INTEGER NOT NULL REFERENCES users(id),
          expires_at INTEGER NOT NULL,
          used_at INTEGER,
          created_at INTEGER NOT NULL
        );
        CREATE INDEX IF NOT EXISTS leader_reset_user_ix ON leader_password_resets(user_id,expires_at);
        CREATE TABLE IF NOT EXISTS student_password_resets(
          id INTEGER PRIMARY KEY,
          user_id INTEGER NOT NULL REFERENCES users(id),
          code_hash TEXT NOT NULL UNIQUE,
          issued_by INTEGER NOT NULL REFERENCES users(id),
          expires_at INTEGER NOT NULL,
          used_at INTEGER,
          created_at INTEGER NOT NULL
        );
        CREATE INDEX IF NOT EXISTS student_reset_user_ix ON student_password_resets(user_id,expires_at);
        """)
        c.execute("INSERT OR IGNORE INTO cohorts(title) VALUES('第一期')")
        cohort=c.execute("SELECT id FROM cohorts WHERE title='第一期'").fetchone()["id"]
        c.execute("INSERT OR IGNORE INTO groups(cohort_id,title) VALUES(?,'A组')",(cohort,))
        admin=os.getenv("ACE_ADMIN_LOGIN","").strip().lower()
        password=os.getenv("ACE_ADMIN_PASSWORD","")
        if admin and password and len(password)>=12:
            if not c.execute("SELECT id FROM users WHERE role='admin'").fetchone():
                c.execute("INSERT INTO users(name,login,passhash,role,created_at) VALUES(?,?,?,'admin',?)",
                          ("课程管理员",admin,password_hash(password),int(time.time())))
initialize()

# One-time, idempotent enrollment provisioning. Secrets and plain invitation codes
# are supplied through Railway environment variables, never committed to GitHub.
def apply_enrollment_batch():
    batch=os.getenv("ACE_ENROLL_BATCH","").strip()
    seed=os.getenv("ACE_ENROLL_SEED","").strip()
    admin_verifier=os.getenv("ACE_ENROLL_ADMIN_VERIFIER","").strip()
    if not (batch and seed and admin_verifier):
        return
    if not re.fullmatch(r"[a-zA-Z0-9_-]{8,90}",batch) or not re.fullmatch(r"[a-fA-F0-9]{64}",seed):
        raise RuntimeError("Enrollment configuration is invalid")
    if not re.fullmatch(r"[a-fA-F0-9]{32}:[a-fA-F0-9]{128}",admin_verifier):
        raise RuntimeError("Admin credential verifier is invalid")
    key=bytes.fromhex(seed)
    now=int(time.time())
    cohort_name="ACEpresso首期·2026年11月"
    with db() as c:
        c.execute("BEGIN IMMEDIATE")
        c.execute("""CREATE TABLE IF NOT EXISTS enrollment_batches
                     (batch_id TEXT PRIMARY KEY, applied_at INTEGER NOT NULL,
                      leader_count INTEGER NOT NULL, student_count INTEGER NOT NULL)""")
        if c.execute("SELECT 1 FROM enrollment_batches WHERE batch_id=?",(batch,)).fetchone():
            c.execute("COMMIT")
            print("ACEpresso enrollment batch already applied",flush=True)
            return
        admin_login=os.getenv("ACE_ADMIN_LOGIN","ace-director").strip().lower()
        admin=c.execute("SELECT id FROM users WHERE role='admin' AND login=?",(admin_login,)).fetchone()
        if not admin:
            c.execute("ROLLBACK")
            raise RuntimeError("Existing ACEpresso administrator not found")
        c.execute("INSERT OR IGNORE INTO cohorts(title) VALUES(?)",(cohort_name,))
        cid=c.execute("SELECT id FROM cohorts WHERE title=?",(cohort_name,)).fetchone()["id"]
        gids=[]
        for letter in "ABCDEFGH":
            title=letter+"组"
            c.execute("INSERT OR IGNORE INTO groups(cohort_id,title) VALUES(?,?)",(cid,title))
            row=c.execute("SELECT id FROM groups WHERE cohort_id=? AND title=?",(cid,title)).fetchone()
            gids.append(row["id"])
        def make_invite(role,number,gid):
            digest_part=hmac.new(key,f"{batch}:{role}:{number}".encode(),hashlib.sha256).hexdigest().upper()[:24]
            code=f"ACE-{role[0].upper()}{number:02d}-{digest_part}"
            c.execute("""INSERT INTO invites
                         (code_hash,group_id,role,expires_at,used_by,created_by,created_at,revoked)
                         VALUES(?,?,?,?,NULL,?,?,0)""",
                      (digest(code),gid,role,now+60*86400,admin["id"],now))
        for num,gid in enumerate(gids,1):
            make_invite("leader",num,gid)
        for num in range(1,61):
            make_invite("student",num,gids[(num-1)%8])
        c.execute("UPDATE users SET passhash=? WHERE id=?",(admin_verifier,admin["id"]))
        c.execute("DELETE FROM sessions WHERE user_id=?",(admin["id"],))
        c.execute("INSERT INTO enrollment_batches VALUES(?,?,8,60)",(batch,now))
        c.execute("COMMIT")
    print("ACEpresso enrollment batch applied: 8 leader invites, 60 student invites, 8 groups; admin credential rotated",flush=True)

apply_enrollment_batch()

@app.middleware("http")
async def headers(req,call_next):
    response=await call_next(req)
    for k,v in {
      "Cache-Control":"no-store","X-Content-Type-Options":"nosniff",
      "X-Frame-Options":"DENY","Referrer-Policy":"no-referrer",
      "Permissions-Policy":"camera=(), microphone=(), geolocation=()"
    }.items():response.headers[k]=v
    if HTTPS:response.headers["Strict-Transport-Security"]="max-age=31536000"
    return response

def user(req,optional=False):
    cookie=req.cookies.get("ace_session")
    if cookie:
        with db() as c:
            found=c.execute("""SELECT u.* FROM sessions s JOIN users u ON s.user_id=u.id
              WHERE s.token_hash=? AND s.expires_at>?""",(digest(cookie),int(time.time()))).fetchone()
            if found:return dict(found)
    if optional:return None
    error(401,"请先登录")

def who(u):
    return {"id":u["id"],"name":u["name"],"role":u["role"],"group_id":u["group_id"]}

def cookie(response,uid):
    now=int(time.time());token=secrets.token_urlsafe(36)
    with db() as c:
        c.execute("INSERT INTO sessions(token_hash,user_id,expires_at) VALUES(?,?,?)",
                  (digest(token),uid,now+SESSION_AGE))
    response.set_cookie("ace_session",token,path="/",max_age=SESSION_AGE,
                        httponly=True,secure=HTTPS,samesite="lax")

async def payload(req,size=10000):
    origin=req.headers.get("origin")
    if origin:
        target=urlparse(origin)
        # Railway terminates HTTPS before forwarding to the ASGI app. The
        # internal request URL may be http://, so compare against an explicit
        # externally configured origin rather than the proxy-side base_url.
        configured=os.getenv("ACE_PUBLIC_ORIGIN","").strip()
        expected_origins=[urlparse(v.strip()) for v in configured.split(",") if v.strip()] if configured else [urlparse(str(req.base_url))]
        if (target.scheme,target.netloc) not in {(o.scheme,o.netloc) for o in expected_origins}:
            error(403,"无效请求来源")
    if req.headers.get("content-type","").split(";")[0].lower()!="application/json":
        error(415,"需要JSON格式")
    b=await req.body()
    if len(b)>size:error(413,"提交内容过大")
    try:
        value=json.loads(b)
        if not isinstance(value,dict):raise ValueError
        return value
    except (ValueError,UnicodeDecodeError):error(400,"JSON格式不正确")

def limited(req,identity):
    host=(req.client.host if req.client else "unknown")[:100]
    ip=digest(host+":"+str(identity).strip().lower())
    now=int(time.time())
    with db() as c:
        c.execute("BEGIN IMMEDIATE")
        c.execute("DELETE FROM attempts WHERE at<?",(now-900,))
        n=c.execute("SELECT COUNT(*) AS n FROM attempts WHERE ip=?",(ip,)).fetchone()["n"]
        if n>=12:
            c.execute("COMMIT");error(429,"尝试过于频繁")
        c.execute("INSERT INTO attempts(ip,at) VALUES(?,?)",(ip,now))
        c.execute("COMMIT")

@app.get("/")
def index(req:Request):
    u=user(req,True)
    if u:
        destination={"admin":"/manage","leader":"/teacher","student":"/study"}.get(u["role"],"/study")
        return RedirectResponse(destination,status_code=303)
    return HTMLResponse((ROOT/"web"/"login.html").read_text("utf8"))

@app.get("/study")
def study(req:Request):
    user(req)
    return HTMLResponse((ROOT/"web"/"study.html").read_text("utf8").replace("</body>", SURVEY_LINK+"</body>"))

def role_access_page(current_role,expected_role):
    role_name={"student":"学员","leader":"组长","admin":"管理员"}.get(current_role,"其他账号")
    home="/teacher" if current_role=="leader" else "/study"
    # All interpolated values above are from fixed, validated role labels and routes.
    return HTMLResponse(f"""<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>ACEpresso｜账户权限</title><style>
*{{box-sizing:border-box}}body{{margin:0;background:#f4f2ed;color:#252622;font:16px/1.65 system-ui,-apple-system,'PingFang SC','Microsoft YaHei',sans-serif}}
main{{max-width:620px;margin:12vh auto;padding:40px 42px;background:#fff;border:1px solid #d9d6ce}}
small{{color:#76746d;letter-spacing:.08em}}h1{{font-size:30px;line-height:1.25;margin:22px 0}}
p{{color:#52534c}}.status{{border-top:1px solid #ddd9d1;border-bottom:1px solid #ddd9d1;padding:17px 0;margin:28px 0}}
button,a.action{{display:inline-block;background:#303c35;color:#fff;padding:12px 20px;border:0;border-radius:3px;font:inherit;text-decoration:none;cursor:pointer}}
a.secondary{{color:#3d5043;margin-left:16px;text-decoration:underline}}#feedback{{color:#9e332d;font-size:14px}}
@media(max-width:650px){{main{{margin:20px 12px;padding:28px 22px}}h1{{font-size:26px}}}}
</style></head><body><main><small>3HFIT / ACEPRESSO</small>
<h1>当前账号没有此页面的访问权限</h1>
<div class="status">当前登录身份：<strong>{role_name}</strong><br>此页面需要：<strong>{expected_role}</strong></div>
<p>如果你需要进入管理员工作台，请退出当前账号，再使用管理员账号登录。不会删除此账号的学习记录。</p>
<button id="switch" type="button">退出当前账号并切换</button>
<a class="secondary" href="{home}">返回我的页面</a>
<p id="feedback" role="status"></p>
</main><script>
document.getElementById('switch').addEventListener('click',async function(){{
 const btn=this;btn.disabled=true;
 try{{
  const res=await fetch('/api/logout',{{method:'POST',credentials:'same-origin',headers:{{'Content-Type':'application/json'}},body:'{{}}'}});
  if(!res.ok)throw Error('退出失败，请重试');
  location.replace('/');
 }}catch(err){{document.getElementById('feedback').textContent=err.message;btn.disabled=false}}
}});
</script></body></html>""",status_code=403)

@app.get("/manage")
def manage(req:Request):
    u=user(req,True)
    if not u:return RedirectResponse("/",status_code=303)
    if u["role"]!="admin":return role_access_page(u["role"],"管理员")
    return HTMLResponse((ROOT/"web"/"manage.html").read_text("utf8").replace("</body>", ADMIN_SURVEY_LINK+"</body>"))

@app.get("/teacher")
def teacher(req:Request):
    u=user(req,True)
    if not u:return RedirectResponse("/",status_code=303)
    if u["role"] not in ("leader","admin"):return role_access_page(u["role"],"组长或管理员")
    return HTMLResponse((ROOT/"web"/"teacher.html").read_text("utf8"))

@app.get("/api/health")
def health():return {"status":"ok"}

@app.get("/api/me")
def me(req:Request):return who(user(req))

@app.get("/recover-admin")
def admin_recovery_page():
    return HTMLResponse((ROOT/"web"/"recover.html").read_text("utf8"))

@app.post("/api/recover-admin")
async def admin_recover(req:Request):
    d=await payload(req,3000)
    limited(req,"admin-recovery")
    code=str(d.get("code","")).strip()
    password=str(d.get("password",""))
    confirm=str(d.get("confirm",""))
    if not 12<=len(password)<=128:
        error(400,"新密码长度必须为12至128个字符")
    if password!=confirm:
        error(400,"两次输入的新密码不一致")
    token_hash=os.getenv("ACE_ADMIN_RECOVERY_HASH","").strip().lower()
    try:
        expires_at=int(os.getenv("ACE_ADMIN_RECOVERY_EXPIRES","0"))
    except ValueError:
        expires_at=0
    now=int(time.time())
    if not token_hash or now>=expires_at or not hmac.compare_digest(digest(code),token_hash):
        error(400,"恢复码无效或已经过期")
    with db() as c:
        c.execute("BEGIN IMMEDIATE")
        c.execute("""CREATE TABLE IF NOT EXISTS admin_recovery_used
                  (token_hash TEXT PRIMARY KEY, used_at INTEGER NOT NULL)""")
        if c.execute("SELECT token_hash FROM admin_recovery_used WHERE token_hash=?",(token_hash,)).fetchone():
            error(400,"恢复码已经使用")
        admin=c.execute("SELECT id FROM users WHERE role='admin' ORDER BY id LIMIT 1").fetchone()
        if not admin:
            error(404,"管理员账号不存在")
        c.execute("UPDATE users SET passhash=? WHERE id=?",(password_hash(password),admin["id"]))
        c.execute("DELETE FROM sessions WHERE user_id=?",(admin["id"],))
        c.execute("INSERT INTO admin_recovery_used(token_hash,used_at) VALUES(?,?)",(token_hash,now))
        c.execute("COMMIT")
    return {"ok":True}

@app.post("/api/register")
async def register(req:Request):
    d=await payload(req,5000);limited(req,d.get("login",""))
    login=str(d.get("login","")).strip().lower()
    name=str(d.get("name","")).strip()
    pw=str(d.get("password",""))
    invite=re.sub(r"[\s\u200b\ufeff]+","",str(d.get("invite",""))).upper()
    if not re.fullmatch(r"[\w.@-]{2,50}",login,flags=re.UNICODE):
        error(400,"登录账号需2—50个字符，可使用中文、英文、数字、点、下划线和短横线，不要包含空格")
    if not 1<=len(name)<=50:
        error(400,"请填写姓名或学习昵称，最多50个字符")
    if not 10<=len(pw)<=128:
        error(400,"注册密码须为10—128个字符")
    if not 10<=len(invite)<=70:
        error(400,"请粘贴完整的邀请码（以 ACE- 开头），不要填在登录账号栏")
    now=int(time.time())
    with db() as c:
        c.execute("BEGIN IMMEDIATE")
        record=c.execute("""SELECT * FROM invites WHERE code_hash=? AND revoked=0
                          AND used_by IS NULL AND expires_at>?""",(digest(invite),now)).fetchone()
        if not record:error(400,"邀请码无效、过期或已经使用")
        if c.execute("SELECT id FROM users WHERE login=?",(login,)).fetchone():
            error(409,"账号已被注册")
        try:
            cur=c.execute("INSERT INTO users(name,login,passhash,role,group_id,created_at) VALUES(?,?,?,?,?,?)",
                (name,login,password_hash(pw),record["role"],record["group_id"],now))
            uid=cur.lastrowid
            c.execute("UPDATE invites SET used_by=? WHERE id=?",(uid,record["id"]))
            c.execute("COMMIT")
        except sqlite3.IntegrityError:
            c.execute("ROLLBACK");error(409,"账号或邀请码已经使用")
    r=JSONResponse({"ok":True,"user":{"id":uid,"name":name,"role":record["role"],"group_id":record["group_id"]}})
    cookie(r,uid);return r

@app.post("/api/login")
async def login(req:Request):
    d=await payload(req,4000);limited(req,d.get("login",""))
    with db() as c:
        u=c.execute("SELECT * FROM users WHERE login=?",(str(d.get("login","")).strip().lower(),)).fetchone()
    if not u or not password_valid(str(d.get("password","")),u["passhash"]):
        error(401,"账号或密码不正确")
    r=JSONResponse({"ok":True,"user":who(u)})
    cookie(r,u["id"]);return r

@app.post("/api/logout")
async def logout(req:Request):
    await payload(req,200)
    raw=req.cookies.get("ace_session")
    if raw:
        with db() as c:c.execute("DELETE FROM sessions WHERE token_hash=?",(digest(raw),))
    r=JSONResponse({"ok":True});r.delete_cookie("ace_session",path="/");return r

@app.post("/api/change-password")
async def change_password(req:Request):
    u=user(req);d=await payload(req,3000)
    pw=str(d.get("old_password",""));new=str(d.get("new_password",""))
    if not pw:error(400,"请输入当前密码")
    if len(new)<12:error(400,"新密码至少需要12个字符")
    if len(new)>128:error(400,"新密码不能超过128个字符")
    if not password_valid(pw,u["passhash"]):
        error(400,"当前密码不正确，请输入登录时使用的密码")
    if hmac.compare_digest(pw,new):error(400,"新密码不能与当前密码相同")
    with db() as c:c.execute("UPDATE users SET passhash=? WHERE id=?",(password_hash(new),u["id"]))
    return {"ok":True}

@app.get("/api/progress")
def get_progress(req:Request):
    u=user(req)
    with db() as c:
        row=c.execute("SELECT data,updated_at FROM progress WHERE user_id=?",(u["id"],)).fetchone()
        reviews=c.execute("SELECT day,score,comment,updated_at FROM reviews WHERE student_id=?",(u["id"],)).fetchall()
    d=json.loads(row["data"]) if row else {}
    d["reviews"]={str(r["day"]):{"score":r["score"],"feedback":r["comment"],
       "status":"pass" if r["score"]>=12 else "revise","updated_at":r["updated_at"]} for r in reviews}
    return {"data":d,"updated_at":row["updated_at"] if row else None}

@app.put("/api/progress")
async def progress(req:Request):
    u=user(req);d=await payload(req,350000)
    val=d.get("data")
    if not isinstance(val,dict):error(400,"记录格式错误")
    keys={"goals","read","activity","activityConfirmed","ratings","answers",
          "submitted","notes","noteConfirmed","exported","groupNotes","lastDay"}
    value={k:v for k,v in val.items() if k in keys}
    for k,v in value.items():
        if k!="lastDay" and not isinstance(v,dict):error(400,"记录字段类型错误")
    txt=json.dumps(value,ensure_ascii=False,separators=(",",":"))
    if len(txt.encode())>300000:error(413,"记录过大")
    with db() as c:c.execute("""INSERT INTO progress(user_id,data,updated_at) VALUES(?,?,?)
       ON CONFLICT(user_id) DO UPDATE SET data=excluded.data,updated_at=excluded.updated_at""",
       (u["id"],txt,int(time.time())))
    return {"ok":True}

@app.get("/api/admin/leaders")
def admin_leader_list(req:Request):
    u=user(req)
    if u["role"]!="admin":error(403,"仅管理员可查看组长账号")
    with db() as c:
        rows=c.execute("""SELECT u.id,u.name,u.login,u.created_at,
            g.title AS group_title,co.title AS cohort
            FROM users u
            LEFT JOIN groups g ON u.group_id=g.id
            LEFT JOIN cohorts co ON g.cohort_id=co.id
            WHERE u.role='leader' ORDER BY u.id""").fetchall()
    return {"leaders":[dict(row) for row in rows]}

@app.post("/api/admin/leader-reset")
async def admin_issue_leader_reset(req:Request):
    u=user(req)
    if u["role"]!="admin":error(403,"仅管理员可以生成密码恢复码")
    d=await payload(req,1500)
    try: leader_id=int(d.get("leader_id",0))
    except (TypeError,ValueError):error(400,"请选择已注册的组长")
    if leader_id<1:error(400,"请选择已注册的组长")
    code="ACE-RST-"+secrets.token_hex(20).upper()
    hashed=digest(code)
    now=int(time.time())
    with db() as c:
        c.execute("BEGIN IMMEDIATE")
        leader=c.execute("SELECT id,login,role FROM users WHERE id=? AND role='leader'",(leader_id,)).fetchone()
        if not leader:error(404,"没有找到这个已注册组长账号")
        c.execute("UPDATE leader_password_resets SET used_at=? WHERE user_id=? AND used_at IS NULL",(now,leader_id))
        c.execute("""INSERT INTO leader_password_resets
                     (user_id,code_hash,issued_by,expires_at,created_at)
                     VALUES(?,?,?,?,?)""",
                  (leader_id,hashed,u["id"],now+24*3600,now))
        c.execute("COMMIT")
    return {"code":code,"login":leader["login"],"expires_in_hours":24}

@app.get("/recover-leader")
def leader_recovery_page():
    return HTMLResponse((ROOT/"web"/"recover-leader.html").read_text("utf8"))

@app.post("/api/recover-leader")
async def recover_leader(req:Request):
    d=await payload(req,2500)
    login=str(d.get("login","")).strip().lower()
    code=str(d.get("code","")).strip().upper()
    password=str(d.get("password",""))
    confirm=str(d.get("confirm",""))
    limited(req,"leader-reset-"+login)
    if len(login)<2 or not code.startswith("ACE-RST-") or len(code)>100:
        error(400,"账号或恢复码不正确，请核对管理员发送的信息")
    if not 10<=len(password)<=128:
        error(400,"新密码应为10至128个字符")
    if password!=confirm:
        error(400,"两次输入的新密码不一致")
    hashval=digest(code)
    now=int(time.time())
    newhash=password_hash(password)
    with db() as c:
        c.execute("BEGIN IMMEDIATE")
        target=c.execute("SELECT id FROM users WHERE login=? AND role='leader'",(login,)).fetchone()
        record=None
        if target:
            record=c.execute("""SELECT id FROM leader_password_resets
              WHERE user_id=? AND code_hash=? AND used_at IS NULL AND expires_at>?
              ORDER BY created_at DESC LIMIT 1""",
              (target["id"],hashval,now)).fetchone()
        if not target or not record:
            error(400,"账号或恢复码不正确，或恢复码已使用、已过期")
        c.execute("UPDATE users SET passhash=? WHERE id=?",(newhash,target["id"]))
        c.execute("DELETE FROM sessions WHERE user_id=?",(target["id"],))
        c.execute("UPDATE leader_password_resets SET used_at=? WHERE id=?",(now,record["id"]))
        c.execute("COMMIT")
    return {"ok":True}


@app.get("/api/admin/students")
def admin_students(req:Request):
    u=user(req)
    if u["role"]!="admin":error(403,"仅管理员可查询学员账号")
    q=(req.query_params.get("q") or "").strip()
    raw_gid=(req.query_params.get("group_id") or "").strip()
    if len(q)>50:error(400,"搜索内容不能超过50个字符")
    try:group_id=int(raw_gid) if raw_gid else None
    except ValueError:error(400,"学习小组编号无效")
    if group_id is not None and group_id<1:error(400,"学习小组编号无效")
    if not q and group_id is None:error(400,"请输入姓名、登录账号或选择一个学习小组")
    where=["u.role='student'"]
    params=[]
    if q:
        where.append("(instr(u.name,?)>0 OR instr(u.login,?)>0)")
        params.extend((q,q.lower()))
    if group_id is not None:
        where.append("u.group_id=?")
        params.append(group_id)
    sql="""SELECT u.id,u.name,u.login,u.group_id,
                  g.title AS group_title,co.title AS cohort,
                  CASE WHEN p.user_id IS NULL THEN 0 ELSE 1 END AS has_progress
           FROM users u
           LEFT JOIN groups g ON g.id=u.group_id
           LEFT JOIN cohorts co ON co.id=g.cohort_id
           LEFT JOIN progress p ON p.user_id=u.id
           WHERE """+" AND ".join(where)+""" ORDER BY co.title,g.title,u.name,u.id LIMIT 101"""
    with db() as c:rows=c.execute(sql,params).fetchall()
    return {"students":[dict(row) for row in rows[:100]],"truncated":len(rows)>100}

@app.post("/api/admin/student-reset")
async def admin_issue_student_reset(req:Request):
    u=user(req)
    if u["role"]!="admin":error(403,"仅管理员可生成学员密码恢复码")
    d=await payload(req,1500)
    try:student_id=int(d.get("student_id"))
    except (TypeError,ValueError):error(400,"请选择已注册学员")
    if student_id<1:error(400,"请选择已注册学员")
    code="ACE-SRST-"+secrets.token_hex(20).upper()
    now=int(time.time())
    with db() as c:
        c.execute("BEGIN IMMEDIATE")
        st=c.execute("""SELECT u.id,u.name,u.login,g.title AS group_title,
                        co.title AS cohort FROM users u
                        LEFT JOIN groups g ON g.id=u.group_id
                        LEFT JOIN cohorts co ON co.id=g.cohort_id
                        WHERE u.id=? AND u.role='student'""",(student_id,)).fetchone()
        if not st:error(404,"没有找到此学员账号")
        c.execute("UPDATE student_password_resets SET used_at=? WHERE user_id=? AND used_at IS NULL",(now,student_id))
        c.execute("""INSERT INTO student_password_resets
                  (user_id,code_hash,issued_by,expires_at,created_at) VALUES(?,?,?,?,?)""",
                  (student_id,digest(code),u["id"],now+24*3600,now))
        c.execute("COMMIT")
    return {"code":code,"login":st["login"],"name":st["name"],
            "cohort":st["cohort"],"group_title":st["group_title"],"expires_in_hours":24}

@app.get("/recover-student")
def student_recovery_page():
    return HTMLResponse((ROOT/"web"/"recover-student.html").read_text("utf8"))

@app.post("/api/recover-student")
async def recover_student(req:Request):
    d=await payload(req,2500)
    login=str(d.get("login","")).strip().lower()
    code=str(d.get("code","")).strip().upper()
    password=str(d.get("password",""))
    confirm=str(d.get("confirm",""))
    limited(req,"student-reset-"+login)
    if len(login)<2 or not re.fullmatch(r"ACE-SRST-[0-9A-F]{40}",code):
        error(400,"登录账号或恢复码不正确")
    if not 12<=len(password)<=128:error(400,"新密码应为12—128个字符")
    if password!=confirm:error(400,"两次输入的新密码不一致")
    now=int(time.time())
    newhash=password_hash(password)
    with db() as c:
        c.execute("BEGIN IMMEDIATE")
        target=c.execute("SELECT id FROM users WHERE login=? AND role='student'",(login,)).fetchone()
        record=None
        if target:
            record=c.execute("""SELECT id FROM student_password_resets
                   WHERE user_id=? AND code_hash=? AND used_at IS NULL AND expires_at>?
                   ORDER BY created_at DESC LIMIT 1""",
                   (target["id"],digest(code),now)).fetchone()
        if not target or not record:error(400,"账号或恢复码不正确，或恢复码已使用、已过期")
        c.execute("UPDATE users SET passhash=? WHERE id=?",(newhash,target["id"]))
        c.execute("DELETE FROM sessions WHERE user_id=?",(target["id"],))
        c.execute("UPDATE student_password_resets SET used_at=? WHERE id=?",(now,record["id"]))
        c.execute("COMMIT")
    return {"ok":True}

@app.get("/api/admin/groups")
def groups(req:Request):
    u=user(req)
    if u["role"]!="admin":error(403,"管理员权限不足")
    with db() as c:
        rows=c.execute("""SELECT g.id,g.title,c.title AS cohort FROM groups g
            JOIN cohorts c ON c.id=g.cohort_id ORDER BY g.id""").fetchall()
    return {"groups":[dict(r) for r in rows]}

@app.post("/api/admin/groups")
async def add_group(req:Request):
    u=user(req)
    if u["role"]!="admin":error(403,"管理员权限不足")
    d=await payload(req,3000)
    cohort=str(d.get("cohort","第一期")).strip()[:50]
    title=str(d.get("title","")).strip()[:50]
    if not cohort or not title:error(400,"请输入名称")
    with db() as c:
        c.execute("INSERT OR IGNORE INTO cohorts(title) VALUES(?)",(cohort,))
        cid=c.execute("SELECT id FROM cohorts WHERE title=?",(cohort,)).fetchone()["id"]
        c.execute("INSERT OR IGNORE INTO groups(cohort_id,title) VALUES(?,?)",(cid,title))
        gid=c.execute("SELECT id FROM groups WHERE cohort_id=? AND title=?",(cid,title)).fetchone()["id"]
    return {"ok":True,"group_id":gid}

@app.post("/api/admin/invitations")
async def invitations(req:Request):
    u=user(req)
    if u["role"]!="admin":error(403,"管理员权限不足")
    d=await payload(req,2000)
    try:
        gid=int(d.get("group_id",0));days=int(d.get("valid_days",14));count=int(d.get("count",1))
    except (ValueError,TypeError):error(400,"邀请码参数错误")
    role=d.get("role","student")
    if role not in ("student","leader") or not 1<=days<=90 or not 1<=count<=30:
        error(400,"邀请码数量、期限或类型不正确")
    with db() as c:
        if not c.execute("SELECT id FROM groups WHERE id=?",(gid,)).fetchone():
            error(404,"小组不存在")
        now=int(time.time());codes=[]
        for _ in range(count):
            code="ACE-"+secrets.token_hex(10).upper()
            c.execute("""INSERT INTO invites(code_hash,group_id,role,expires_at,created_by,created_at)
                        VALUES(?,?,?,?,?,?)""",
                      (digest(code),gid,role,now+days*86400,u["id"],now))
            codes.append(code)
    return {"codes":codes,"role":role,"valid_days":days,"group_id":gid}

@app.get("/api/leader/my-group")
def leader_group(req:Request):
    u=user(req)
    if u["role"]!="leader":
        error(403,"只有组长可管理学习小组")
    with db() as c:
        row=c.execute("""SELECT g.id,g.title,co.title AS cohort FROM groups g
                         JOIN cohorts co ON co.id=g.cohort_id WHERE g.id=?""",
                      (u["group_id"],)).fetchone()
        if not row:error(404,"小组不存在")
        students=c.execute("SELECT COUNT(*) AS n FROM users WHERE role='student' AND group_id=?",
                           (u["group_id"],)).fetchone()["n"]
        names=c.execute("SELECT name FROM users WHERE role='student' AND group_id=? ORDER BY id",
                        (u["group_id"],)).fetchall()
    return {"group_id":row["id"],"title":row["title"],"cohort":row["cohort"],
            "student_count":students,"students":[r["name"] for r in names]}

@app.post("/api/leader/my-group")
async def leader_name_group(req:Request):
    u=user(req)
    if u["role"]!="leader":error(403,"只有组长可管理学习小组")
    d=await payload(req,2500)
    title=str(d.get("title","")).strip()
    if not 2<=len(title)<=32:error(400,"小组名称需要2—32个字符")
    with db() as c:
        try:
            c.execute("UPDATE groups SET title=? WHERE id=?",(title,u["group_id"]))
        except sqlite3.IntegrityError:
            error(409,"该班期已存在同名小组，请换一个名称")
    return {"ok":True,"title":title,"group_id":u["group_id"]}

@app.get("/api/teacher/submissions")
def submissions(req:Request):
    u=user(req)
    if u["role"] not in ("leader","admin"):error(403,"需要组长权限")
    with db() as c:
        if u["role"]=="admin":
            students=c.execute("SELECT id,name,group_id FROM users WHERE role='student'").fetchall()
        else:
            students=c.execute("SELECT id,name,group_id FROM users WHERE role='student' AND group_id=?",(u["group_id"],)).fetchall()
        result=[]
        for st in students:
            row=c.execute("SELECT data,updated_at FROM progress WHERE user_id=?",(st["id"],)).fetchone()
            if not row:continue
            data=json.loads(row["data"]);submitted=data.get("submitted",{});answers=data.get("answers",{})
            for day in range(1,22):
                if submitted.get(str(day)) or submitted.get(day):
                    result.append({"student_id":st["id"],"student":st["name"],
                       "group_id":st["group_id"],"day":day,
                       "answers":answers.get(str(day),{}),"updated_at":row["updated_at"]})
    return {"submissions":result}

@app.post("/api/teacher/reviews")
async def add_review(req:Request):
    u=user(req)
    if u["role"] not in ("leader","admin"):error(403,"需要组长权限")
    d=await payload(req,5000)
    try:
        sid=int(d.get("student_id"));day=int(d.get("day"));score=int(d.get("score"))
    except (ValueError,TypeError):error(400,"批改数据错误")
    comment=str(d.get("comment","")).strip()
    if not 1<=day<=21 or not 0<=score<=15 or not 2<=len(comment)<=2000:
        error(400,"评分或评语格式错误")
    with db() as c:
        st=c.execute("SELECT group_id FROM users WHERE id=? AND role='student'",(sid,)).fetchone()
        if not st or (u["role"]!="admin" and st["group_id"]!=u["group_id"]):
            error(403,"只能批改本组学员")
        c.execute("""INSERT INTO reviews(student_id,reviewer_id,day,score,comment,updated_at)
            VALUES(?,?,?,?,?,?) ON CONFLICT(student_id,day)
            DO UPDATE SET reviewer_id=excluded.reviewer_id,score=excluded.score,
             comment=excluded.comment,updated_at=excluded.updated_at""",
             (sid,u["id"],day,score,comment,int(time.time())))
    return {"ok":True}

# Closing survey: isolated table, existing authenticated roles.
SURVEY_SKILLS=["职业边界","健康筛查","客户沟通","行为改变","功能解剖与生物力学","运动生理与能量代谢","体适能评估","IFT模型","抗阻训练","心肺训练","特殊人群","综合案例","运动损伤预防与应对","ACE考试知识理解与应用"]
SURVEY_LEADER=["通知及时","组织学习","跟进进度","解决困难","专业讨论","鼓励参与","公平对待","履行职责"]
SURVEY_COURSE=["内容系统性","知识讲解清晰度","实践价值","考试关联","案例质量","答疑支持","学习安排","工作台体验","教务服务"]
def survey_table(c):
    c.execute("CREATE TABLE IF NOT EXISTS closing_survey(user_id INTEGER PRIMARY KEY REFERENCES users(id),data TEXT NOT NULL,updated_at INTEGER NOT NULL,status TEXT NOT NULL DEFAULT '待联系')")
@app.get("/survey")
def survey_page(req:Request):
    u=user(req,True)
    if not u:return RedirectResponse("/",status_code=303)
    return HTMLResponse(SURVEY_HTML)
@app.get("/survey-admin")
def survey_admin(req:Request):
    u=user(req,True)
    if not u:return RedirectResponse("/",status_code=303)
    if u["role"]!="admin":return role_access_page(u["role"],"管理员")
    return HTMLResponse(SURVEY_ADMIN)
@app.get("/api/survey")
def survey_get(req:Request):
    u=user(req)
    with db() as c:
        survey_table(c)
        row=c.execute("SELECT data FROM closing_survey WHERE user_id=?",(u["id"],)).fetchone()
    return {"data":json.loads(row["data"]) if row else None,"skills":SURVEY_SKILLS,"leader":SURVEY_LEADER,"course":SURVEY_COURSE}
@app.post("/api/survey")
async def survey_post(req:Request):
    u=user(req)
    if u["role"] not in ("student","leader"):error(403,"请使用学员账号")
    d=await payload(req,40000)
    if d.get("version")==2:
        for k,n in [("leader_extra",3),("course_extra",4),("group_scores",5),("operations_scores",10)]:
            a=d.get(k)
            if not isinstance(a,list) or len(a)!=n or any(type(v)!=int or not 0<=v<=5 for v in a):error(400,"请完成全部评价项目")
    if not isinstance(d.get("leader_name"),str) or not 1<=len(d["leader_name"].strip())<=80:error(400,"请填写组长姓名")
    for key,n,lo,hi in [("before",len(SURVEY_SKILLS),1,5),("after",len(SURVEY_SKILLS),1,5),("leader_scores",len(SURVEY_LEADER),0,5),("course_scores",len(SURVEY_COURSE),0,5)]:
        a=d.get(key)
        if not isinstance(a,list) or len(a)!=n or any(type(v)!=int or not lo<=v<=hi for v in a):error(400,"请完成评分")
    for k,lo,hi in [("satisfaction",1,10),("nps",0,10)]:
        if type(d.get(k))!=int or not lo<=d[k]<=hi:error(400,"请完成总体评分")
    if d.get("interview") not in ("愿意","考虑","不需要"):error(400,"请选择访谈意向")
    if d["interview"]=="愿意" and (not str(d.get("contact","")).strip() or not d.get("person")):error(400,"请选择访谈对象并填写联系方式")
    with db() as c:
        survey_table(c)
        c.execute("INSERT INTO closing_survey(user_id,data,updated_at) VALUES(?,?,?) ON CONFLICT(user_id) DO UPDATE SET data=excluded.data,updated_at=excluded.updated_at",(u["id"],json.dumps(d,ensure_ascii=False),int(time.time())))
    return {"ok":True}
@app.get("/api/admin/survey")
def survey_all(req:Request):
    u=user(req)
    if u["role"]!="admin":error(403,"需要管理员权限")
    with db() as c:
        survey_table(c)
        rows=c.execute("SELECT s.*,u.name FROM closing_survey s JOIN users u ON s.user_id=u.id ORDER BY s.updated_at DESC").fetchall()
        eligible=c.execute("SELECT COUNT(*) AS n FROM users WHERE role IN (\'student\',\'leader\')").fetchone()["n"]
        pending=c.execute("SELECT u.name,u.role FROM users u LEFT JOIN closing_survey s ON s.user_id=u.id WHERE u.role IN (\'student\',\'leader\') AND s.user_id IS NULL ORDER BY u.name").fetchall()
    return {"eligible_count":eligible,"pending":[dict(x) for x in pending],"rows":[{"id":r["user_id"],"name":r["name"],"data":json.loads(r["data"]),"updated_at":r["updated_at"],"status":r["status"]} for r in rows],"skills":SURVEY_SKILLS,"leader":SURVEY_LEADER,"course":SURVEY_COURSE}
@app.post("/api/admin/survey/status")
async def survey_status(req:Request):
    u=user(req)
    if u["role"]!="admin":error(403,"需要管理员权限")
    d=await payload(req)
    if d.get("status") not in ("待联系","已预约","已完成","无需联系"):error(400,"状态错误")
    with db() as c:
        survey_table(c)
        c.execute("UPDATE closing_survey SET status=? WHERE user_id=?",(d["status"],d.get("id")))
    return {"ok":True}
SURVEY_STYLE="""<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><style>*{box-sizing:border-box}body{margin:0;background:#f5f5f7;color:#202124;font:16px/1.6 system-ui,-apple-system,sans-serif}main{max-width:780px;margin:auto;padding:28px 16px 70px}section{background:white;border-radius:16px;padding:22px;margin:16px 0}h1{font-size:30px;line-height:1.2}h2{font-size:21px}small{color:#777}label{display:block;margin:14px 0 6px}input,textarea,select{font:inherit;border:1px solid #ddd;border-radius:9px;padding:10px;width:100%;background:white}textarea{min-height:80px}button{background:#a82932;color:white;border:0;border-radius:10px;padding:12px 20px;font:inherit;cursor:pointer}a{color:#a82932}table{width:100%;border-collapse:collapse}td,th{text-align:left;padding:8px;border-bottom:1px solid #eee}td select{min-width:65px}pre{white-space:pre-wrap;overflow-wrap:anywhere}#msg{color:#a82932} .check{display:flex;gap:8px;align-items:center}.check input{width:auto}</style>"""
SURVEY_HTML=r"""<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>ACEpresso · 结营问卷</title><style>
*{box-sizing:border-box}body{margin:0;background:#f5f5f7;color:#1d1d1f;font:15px/1.65 -apple-system,BlinkMacSystemFont,"PingFang SC","Microsoft YaHei",sans-serif}header{background:rgba(255,255,255,.96);border-bottom:1px solid #e5e5e7;position:sticky;top:0;z-index:5}nav{max-width:860px;margin:auto;padding:14px 22px;display:flex;justify-content:space-between;align-items:center}.brand{font-size:19px;font-weight:800;letter-spacing:-.7px;color:#a72430}nav a{font-size:13px;color:#64646b;text-decoration:none}main{max-width:790px;margin:auto;padding:46px 20px 100px}h1{font-size:clamp(28px,6vw,42px);line-height:1.15;letter-spacing:-1px;margin:10px 0 18px}h2{font-size:25px;line-height:1.3;margin:5px 0 12px}h3{font-size:16px;margin:22px 0 8px}p{margin:8px 0;color:#59595f}.eyebrow{font-size:12px;font-weight:700;letter-spacing:1px;color:#a72430}.intro{margin-bottom:30px}.panel{background:#fff;border:1px solid #e7e7ea;border-radius:22px;padding:30px;margin:16px 0;box-shadow:0 3px 16px #00000004}[hidden]{display:none!important}.muted,small{color:#73737b;font-size:13px}.required{color:#ad2631}.bar{height:4px;background:#e5e5e8}.bar span{display:block;height:100%;background:#a72430;transition:width .2s}.step{display:flex;gap:8px;align-items:center;font-size:12px;color:#777}.step b{color:#a72430}label.prompt{display:block;font-size:15px;font-weight:650;margin:24px 0 10px}input[type=text],textarea,select{font:inherit;color:inherit;background:#fafafa;border:1px solid #d5d5da;border-radius:11px;padding:13px;width:100%;outline:none}input:focus,textarea:focus,select:focus{border-color:#a72430;box-shadow:0 0 0 3px #a7243012}textarea{min-height:92px;resize:vertical}.leadername{font-size:18px!important;padding:17px!important}.question{padding:18px 0;border-bottom:1px solid #eee}.question:last-child{border:0}.question strong{display:block;margin-bottom:10px}.scale{display:flex;gap:5px;flex-wrap:wrap}.scale label{flex:1;min-width:35px;position:relative}.scale input,.choice input{position:absolute;opacity:0}.scale span{display:block;text-align:center;border:1px solid #e1e1e5;border-radius:9px;padding:9px 4px;cursor:pointer;font-size:14px}.scale input:checked+span,.choice input:checked+span{background:#fbebed;color:#9e2330;border-color:#a72430;font-weight:650}.scale input:focus-visible+span,.choice input:focus-visible+span{outline:2px solid #a72430}.scale-note{display:flex;justify-content:space-between;font-size:12px;color:#777;margin:4px 0 12px}.pair{display:grid;grid-template-columns:1fr 1fr;gap:16px}.pair small{display:block;margin:0 0 5px}.choices{display:grid;gap:8px;grid-template-columns:1fr 1fr}.choice{position:relative;display:block}.choice span{display:block;border:1px solid #e4e4e8;border-radius:10px;padding:12px 14px;cursor:pointer;height:100%}.choice input[type=checkbox]+span:before{content:"□ ";color:#888}.choice input[type=checkbox]:checked+span:before{content:"✓ ";color:#a72430}.actions{display:flex;justify-content:space-between;gap:12px;margin-top:24px}button{font:inherit;font-weight:650;border:0;border-radius:12px;padding:13px 24px;background:#a72430;color:white;cursor:pointer}button.secondary{background:#e9e9ed;color:#333}button:disabled{opacity:.5}#msg{color:#a72430;font-weight:600}.legend{background:#f5f5f7;border-radius:12px;padding:12px 16px;font-size:13px;color:#555}.result{border-left:3px solid #a72430;padding:12px 20px;background:#fafafa}#preview{font-size:28px;font-weight:700;color:#a72430}footer{text-align:center;font-size:12px;color:#888;margin-top:25px}@media(max-width:540px){main{padding:26px 12px 70px}.panel{padding:22px 16px;border-radius:17px}.pair{grid-template-columns:1fr;gap:5px}.choices{grid-template-columns:1fr}.scale{gap:4px}.scale label{min-width:25px}.scale span{padding:9px 2px}h2{font-size:22px}}
</style></head><body><header><nav><span class="brand">ACEpresso</span><a href="/">返回工作台</a></nav><div class="bar"><span id="progress" style="width:14.28%"></span></div></header><main><div class="intro"><div class="eyebrow">21天研习营 · 结营评价</div><h1>学习成果与课程反馈</h1><p>请回顾这21天的学习经历，评价课程、小组及教学服务，并告诉我们你接下来希望获得的支持。</p><p class="muted">预计 15–20 分钟。个人问卷仅限授权管理员查阅，组长不能查看个人评价。访谈自愿参加。</p></div><form id="f" novalidate><div class="step"><b id="stepnum">01 / 07</b><span id="steptitle">基本信息与学习回顾</span></div>
<section class="panel" data-step="0"><div class="eyebrow">01 / 学习回顾</div><h2>我的21天学习成果</h2><label class="prompt" for="leader_name">你的组长姓名 <span class="required">*</span></label><input class="leadername" id="leader_name" name="leader_name" type="text" required maxlength="80" placeholder="请输入组长的姓名或常用昵称" autocomplete="off"><p class="muted">请直接填写姓名，不需要填写小组名称或编号。</p><h3>学习前后能力自评</h3><div class="legend">1 不了解　2 了解基础概念　3 能够解释　4 能独立应用　5 能分析复杂案例并说明依据</div><div id="skills"></div><div id="gain" class="result" hidden><small>个人能力自评变化（非客观考试成绩）</small><div id="preview"></div></div></section>
<section class="panel" data-step="1" hidden><div class="eyebrow">02 / 知识应用</div><h2>我学到了什么</h2><p>请先尝试凭记忆回答。可以写下关键词，也可以说明仍不理解的地方。</p><div id="reflection"></div><div id="confidence"></div></section>
<section class="panel" data-step="2" hidden><div class="eyebrow">03 / 小组评价</div><h2>组长与同伴学习</h2><p>评价对象：<strong id="leaderDisplay"></strong></p><div class="legend">1 很差　2 较差　3 一般　4 良好　5 优秀　0 无法评价</div><div id="leader"></div><div id="leaderextra"></div><div id="leadertext"></div></section>
<section class="panel" data-step="3" hidden><div class="eyebrow">04 / 教学质量</div><h2>课程内容与讲师评价</h2><div class="legend">1 很差　2 较差　3 一般　4 良好　5 优秀　0 无法评价</div><div id="course"></div><div id="methods"></div><div id="coursetext"></div></section>
<section class="panel" data-step="4" hidden><div class="eyebrow">05 / 组织管理</div><h2>学习体验与工作改进</h2><div id="difficulty"></div><div id="operations"></div><div id="operationsText"></div></section>
<section class="panel" data-step="5" hidden><div class="eyebrow">06 / 未来发展</div><h2>长期学习与训练需求</h2><p>我们希望了解你未来半年至一年的发展目标，以及目前仍需要帮助的问题。</p><div id="needschoices"></div><div id="needs"></div><div id="supportchoices"></div></section>
<section class="panel" data-step="6" hidden><div class="eyebrow">07 / 总体评价与访谈</div><h2>下一阶段的学习安排</h2><div id="overall"></div><div id="overalltext"></div><h3>30分钟一对一发展访谈</h3><p>如有需要，学院可根据你的实际情况安排一次30分钟交流，讨论专业学习、个人训练、职业发展及适合的课程设计。</p><div id="intent"></div><div id="interview" hidden><div id="person"></div><label class="prompt">如有指定人员，请填写姓名（选填）</label><input type="text" name="specific" placeholder="讲师或学生部工作人员姓名"><label class="prompt">你最希望讨论的问题</label><textarea name="topic" placeholder="请具体描述你的情况和希望获得的帮助"></textarea><label class="prompt">你的微信号或手机号码 <span class="required">*</span></label><input type="text" name="contact" placeholder="便于工作人员与你联系"><small>联系方式仅用于访谈安排及经本人同意的后续沟通。</small></div></section>
<div class="actions"><button type="button" class="secondary" id="prev" hidden>上一部分</button><button type="button" id="next">继续</button><button type="submit" id="submit" hidden>确认并在线提交</button></div><p id="msg" role="status"></p></form><section class="panel" id="done" hidden><div class="eyebrow">已提交</div><h2>感谢你的参与</h2><p>问卷已保存到学院后台，无需下载或回传。</p><div id="finalgain" class="result"></div><button type="button" id="edit" class="secondary">查看或修改我的问卷</button></section><footer>ACEpresso · 教学管理团队</footer></main><script>
const $=id=>document.getElementById(id),f=$('f'),msg=$('msg'),panels=[...document.querySelectorAll('[data-step]')];let config,step=0;const titles=['基本信息与学习回顾','知识应用','组长与同伴学习','课程与讲师评价','组织管理','长期学习需求','总体评价与访谈'];
function escapeHtml(v){return String(v).replace(/[&<>"']/g,x=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[x]))}
function scale(name,lo,hi){return '<div class="scale">'+Array.from({length:hi-lo+1},(_,i)=>{let v=i+lo;return '<label><input type="radio" required name="'+name+'" value="'+v+'"><span>'+v+'</span></label>'}).join('')+'</div>'}
function fields(id,items){$(id).innerHTML=items.map(([k,t,p])=>'<label class="prompt" for="'+k+'">'+escapeHtml(t)+'</label><textarea id="'+k+'" name="'+k+'" placeholder="'+escapeHtml(p||'请填写你的实际情况（选填）')+'"></textarea>').join('')}
function rating(id,items,prefix,lo=0,hi=5){$(id).innerHTML=items.map((n,i)=>'<div class="question"><strong>'+escapeHtml(n)+'</strong>'+scale(prefix+i,lo,hi)+'</div>').join('')}
function choices(id,name,title,items,multi=false,required=false){$(id).innerHTML='<label class="prompt">'+escapeHtml(title)+'</label><div class="choices">'+items.map((v,i)=>'<label class="choice"><input type="'+(multi?'checkbox':'radio')+'" '+(required?'required ':'')+'name="'+name+'" value="'+escapeHtml(v)+'"><span>'+escapeHtml(v)+'</span></label>').join('')+'</div>'}
const leaderExtra=['主动了解组员学习进度','及时回应组员问题','营造良好学习氛围'],courseExtra=['专业知识准确性（根据你的理解）','讲师对复杂知识的讲解能力','课程内容难度安排','整体学习效率'],operationNames=['开营前学习说明','课程时间安排','学习任务发布及时性','学习要求清晰程度','学习资料完整性','工作台使用体验','技术问题处理效率','教务通知准确性','学员意见回应与处理','小组活动组织安排'],groupNames=['组员参与程度','专业讨论质量','同伴相互帮助','案例分析与集体复盘','小组任务完成情况'];
fields('reflection',[['screening','01 新客户训练前，你需要收集哪些信息？'],['behavior','02 客户知道运动重要，却一直没有开始。你如何判断他的行为改变阶段并提供帮助？'],['ift','03 客户目标、评估结果和ACE IFT模型之间有什么关系？'],['boundary','04 客户提出超出教练职业范围的问题，你会如何处理？'],['change','05 哪个知识点改变了你过去的认识或工作习惯？','过去的认识、现在的理解、未来的应用'],['achievement','06 这21天最让你有成就感的事情是什么？'],['application','07 接下来30天，你最希望应用哪项知识或技能？']]);
choices('confidence','confidence','与21天前相比，你在哪些方面更有信心？（可多选）',['客户沟通','健康筛查与风险判断','客户需求分析','体适能评估','训练方案设计','解释训练依据','根据反馈调整训练','帮助客户建立运动习惯','判断职业边界','ACE考试','暂时没有明显变化','其他'],true);
$('leaderextra').innerHTML='<div id="extraL"></div><div id="helpL"></div><div id="recommendL"></div><h3>小组学习整体效果</h3><div id="groupR"></div>';rating('extraL',leaderExtra,'leader_extra');choices('helpL','leader_help','组长的工作在多大程度上帮助你完成学习？',['没有帮助','帮助较小','有一定帮助','帮助较大','帮助非常大','无法评价']);choices('recommendL','leader_recommend','你是否愿意推荐本组组长继续担任下一期组长？',['非常愿意','比较愿意','不确定','不太愿意','完全不愿意','无法评价']);rating('groupR',groupNames,'group_scores');
fields('leadertext',[['leader_good','组长做得比较好的一件事'],['leader_improve','希望组长改进的方面'],['peer','除组长外，对你帮助最大或印象最深的组员是谁？为什么？']]);
$('methods').innerHTML='<div id="extraC"></div><div id="methodChoice"></div><div id="ratioChoice"></div>';rating('extraC',courseExtra,'course_extra');choices('methodChoice','methods','哪些学习方式对你帮助最大？（最多三项）',['讲师直播','教材阅读','Workbook','Workout','每日知识卡','每日练习题','客户案例分析','小组讨论','同伴互评','小组复盘与分享','其他'],true);choices('ratioChoice','ratio','理论与实践的比例如何？',['理论明显过多','理论略多','比例合适','实践略多','实践明显过多']);
fields('coursetext',[['best','最有帮助的一节课或专业主题，为什么？'],['hard','仍存在疑问、希望进一步讲解的主题']]);
choices('difficulty','difficulties','学习过程中遇到哪些困难？（可多选）',['工作与学习时间冲突','每日任务过多','基础知识不足','知识难度较高','缺少及时答疑','缺少实际应用机会','资料查找不便','工作台操作不便','小组活动时间不合适','小组参与度不足','学习动力下降','没有明显困难','其他'],true);
$('operations').innerHTML='<div id="workload"></div><h3>教学管理与服务评价</h3><div class="legend">1 很差 — 5 优秀；0 无法评价</div><div id="opR"></div><div id="unresolvedChoice"></div>';choices('workload','workload','21天学习任务量如何？',['明显过少','略少','合适','略多','明显过多']);rating('opR',operationNames,'operations_scores');choices('unresolvedChoice','resolution','是否遇到反馈后未能有效解决的问题？',['没有','有，后来解决','有，目前仍未解决','未曾反馈问题']);
fields('operationsText',[['difficulty','其他困难或补充说明'],['unresolved','尚未解决的问题及具体情况'],['priority','如果下一期只改变一件事，你希望改变什么？'],['keep','最值得保留的一项工作'],['improve','最需要改进的一项工作及具体建议'],['add','建议增加的一项服务或学习活动']]);
choices('needschoices','needs_choices','未来6–12个月希望在哪些方面获得帮助？（可多选）',['ACE考试','功能解剖与生物力学','运动生理与营养','抗阻训练方案','客户评估与案例','特殊人群','个人力量与体能','个人训练计划','循证实践与文献阅读','客户沟通与行为改变','教练职业发展','教学表达','个人学习方法','其他'],true);
fields('needs',[['long_question','你目前长期存在、尚未解决的训练、学习或工作问题是什么？','具体情况以及已经尝试过的方法'],['one_problem','如果我们能持续帮助你解决一个问题，你最希望解决什么？'],['goal','未来一年最希望达成的一个重要目标'],['support','关于长期支持的其他建议']]);
choices('supportchoices','support_choices','你希望以什么方式获得长期支持？（可多选）',['定期专业课程','专题工作坊','一对一专业指导','个人训练计划与调整','个性化学习计划','案例分析与答疑','读书会与文献解读','固定学习小组','职业发展指导','暂时不需要','其他'],true);
$('overall').innerHTML='<label class="prompt">总体满意度（1 非常不满意，10 非常满意）<span class="required">*</span></label>'+scale('satisfaction',1,10)+'<label class="prompt">你有多大可能向同行推荐课程？（0 完全不可能，10 非常可能）<span class="required">*</span></label>'+scale('nps',0,10);
fields('overalltext',[['recommend_reason','给出推荐评分的主要原因'],['message_self','如果给21天前刚开始学习的自己写一句话，你会写什么？']]);choices('intent','interview','是否愿意参加30分钟访谈？',['愿意','考虑','不需要'],false,true);choices('person','person','你最希望与哪位老师或工作人员交流？',['Rise老师','我的组长','其他专业讲师','学生部工作人员','其他指定人员','由学院安排']);
const arrayKeys=['before','after','leader_scores','course_scores','leader_extra','course_extra','group_scores','operations_scores'],multiKeys=['confidence','methods','difficulties','needs_choices','support_choices'];
const val=n=>f.querySelector('input[name="'+n+'"]:checked')?.value??'';
function toggle(){let v=val('interview');$('interview').hidden=!v||v==='不需要';f.contact.required=v==='愿意';f.querySelectorAll('input[name=person]').forEach(x=>x.required=v==='愿意')}
function show(i){step=i;panels.forEach((p,j)=>p.hidden=j!==i);$('stepnum').textContent=String(i+1).padStart(2,'0')+' / 07';$('steptitle').textContent=titles[i];$('progress').style.width=((i+1)/7*100)+'%';$('prev').hidden=i===0;$('next').hidden=i===6;$('submit').hidden=i!==6;$('leaderDisplay').textContent=f.leader_name.value;msg.textContent='';window.scrollTo(0,0)}
function validate(i){for(let e of panels[i].querySelectorAll('input,textarea,select')){if(e.closest('[hidden]'))continue;if(!e.checkValidity()){e.reportValidity();return false}}return true}
function gains(){if(!config)return;let b=config.skills.map((_,i)=>Number(val('before'+i))),a=config.skills.map((_,i)=>Number(val('after'+i)));if(b.every(Boolean)&&a.every(Boolean)){let avg=x=>(x.reduce((p,c)=>p+c,0)/x.length).toFixed(1);$('gain').hidden=false;$('preview').textContent=avg(b)+' → '+avg(a)+' / 5';return $('preview').textContent}return ''}
$('next').onclick=()=>{if(validate(step))show(step+1)};$('prev').onclick=()=>show(step-1);$('edit').onclick=()=>{$('done').hidden=true;f.hidden=false;show(0)};f.addEventListener('change',e=>{toggle();gains();if(e.target.name==='methods'&&f.querySelectorAll('input[name=methods]:checked').length>3){e.target.checked=false;msg.textContent='请选择最多三种学习方式。'}});
function restore(d){if(!d)return;for(let [k,v] of Object.entries(d)){if(arrayKeys.includes(k)&&Array.isArray(v)){v.forEach((x,i)=>{let e=f.querySelector('input[name="'+k+i+'"][value="'+x+'"]');if(e)e.checked=true})}else if(multiKeys.includes(k)&&Array.isArray(v)){f.querySelectorAll('input[name="'+k+'"]').forEach(e=>e.checked=v.includes(e.value))}else{let inputs=f.querySelectorAll('[name="'+CSS.escape(k)+'"]');inputs.forEach(e=>{if(e.type==='radio')e.checked=e.value===String(v);else if(e.type!=='checkbox')e.value=v??''})}}toggle();gains()}
(async()=>{try{let r=await fetch('/api/survey');if(!r.ok)throw Error('请先登录工作台');config=await r.json();$('skills').innerHTML=config.skills.map((n,i)=>'<div class="question"><strong>'+escapeHtml(n)+'</strong><div class="pair"><div><small>学习前</small>'+scale('before'+i,1,5)+'</div><div><small>目前</small>'+scale('after'+i,1,5)+'</div></div></div>').join('');rating('leader',config.leader,'leader_scores');rating('course',config.course,'course_scores');restore(config.data);if(config.data)msg.textContent='已保存的问卷，可修改后再次提交。'}catch(e){msg.textContent=e.message}})();
f.addEventListener('submit',async e=>{e.preventDefault();if(!config)return;for(let i=0;i<7;i++){if(i!==step)continue;if(!validate(i))return}let btn=$('submit');btn.disabled=true;try{let fd=new FormData(f),d=Object.fromEntries(fd);for(let k of multiKeys)d[k]=fd.getAll(k);for(let [k,n] of [['before',config.skills.length],['after',config.skills.length],['leader_scores',config.leader.length],['course_scores',config.course.length],['leader_extra',leaderExtra.length],['course_extra',courseExtra.length],['group_scores',groupNames.length],['operations_scores',operationNames.length]]){d[k]=Array.from({length:n},(_,i)=>{let v=val(k+i);delete d[k+i];return v===''?null:Number(v)})}d.satisfaction=Number(d.satisfaction);d.nps=Number(d.nps);d.version=2;if(d.interview==='不需要')for(let k of ['person','specific','topic','contact'])d[k]='';let r=await fetch('/api/survey',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(d)});let j=await r.json();if(!r.ok)throw Error(j.detail||'提交失败');$('finalgain').textContent='学习前后自评：'+gains();f.hidden=true;$('done').hidden=false;$('progress').style.width='100%';window.scrollTo(0,0)}catch(e){msg.textContent=e.message}finally{btn.disabled=false}});
</script></body></html>"""

SURVEY_ADMIN=r"""<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>ACEpresso · 结营数据中心</title><style>
*{box-sizing:border-box}body{margin:0;background:#f5f5f7;color:#202124;font:14px/1.6 -apple-system,BlinkMacSystemFont,"PingFang SC","Microsoft YaHei",sans-serif}header{background:#fff;border-bottom:1px solid #e1e1e5;position:sticky;top:0;z-index:10}.top{max-width:1440px;margin:auto;padding:15px 28px;display:flex;align-items:center;justify-content:space-between;gap:12px}.brand{font-size:19px;font-weight:800;color:#a72430;letter-spacing:-.5px}.top a{color:#666;text-decoration:none}.layout{max-width:1440px;margin:auto;display:grid;grid-template-columns:220px minmax(0,1fr);gap:30px;padding:28px}.sidebar{position:sticky;top:90px;align-self:start;display:grid;gap:5px}.sidebar button{font:inherit;text-align:left;border:0;background:transparent;color:#555;padding:12px 14px;border-radius:9px;cursor:pointer}.sidebar button.active{background:#fff;color:#a72430;font-weight:650;box-shadow:0 1px 6px #00000009}.eyebrow{color:#a72430;font-size:11px;font-weight:700;letter-spacing:1.1px}h1{font-size:32px;letter-spacing:-.8px;margin:6px 0}h2{font-size:22px;letter-spacing:-.4px;margin:0 0 15px}h3{font-size:16px;margin:20px 0 10px}.muted,small{color:#777}p{margin:8px 0}.card{background:#fff;border:1px solid #e5e5e8;border-radius:16px;padding:22px;margin-bottom:16px}.metrics{display:grid;grid-template-columns:repeat(3,1fr);gap:12px}.metric{background:white;border:1px solid #e5e5e8;border-radius:14px;padding:18px}.metric b{display:block;font-size:29px;letter-spacing:-.8px;font-variant-numeric:tabular-nums}.metric small{display:block}.actions{display:flex;flex-wrap:wrap;gap:9px;margin:20px 0}.action{font:inherit;font-weight:600;background:#a72430;color:white;border:0;border-radius:9px;padding:10px 15px;cursor:pointer}.action.alt{background:white;color:#444;border:1px solid #ddd}select,input{font:inherit;padding:9px;border:1px solid #d8d8dd;border-radius:8px;background:white;color:inherit;max-width:100%}.tablewrap{overflow:auto}table{width:100%;border-collapse:collapse;white-space:normal}th,td{text-align:left;border-bottom:1px solid #eee;padding:11px 10px;vertical-align:top}th{font-weight:600;color:#777;background:#fafafa;font-size:12px}td.num{font-variant-numeric:tabular-nums;white-space:nowrap}.track{height:7px;background:#eee;border-radius:9px;overflow:hidden;margin-top:4px}.track i{display:block;height:100%;background:#a72430;border-radius:9px}.track.gray i{background:#a3a7af}.dist{display:grid;grid-template-columns:repeat(6,minmax(25px,1fr));gap:3px;min-width:175px}.dist span{background:#f5f5f7;text-align:center;border-radius:4px;padding:4px 2px;font-size:11px}.dist b{display:block;color:#555}.answer{border-top:1px solid #eee;padding:12px 0;white-space:pre-wrap;overflow-wrap:anywhere}.answer small{display:block;margin-bottom:5px}.empty{color:#888;padding:16px 0}.section[hidden]{display:none}details{border:1px solid #e5e5e8;border-radius:11px;margin:9px 0;padding:13px;background:white}summary{cursor:pointer;font-weight:600}dl{margin:12px 0}dt{font-weight:650;margin-top:12px}dd{margin:3px 0 12px;white-space:pre-wrap;overflow-wrap:anywhere}.legend{font-size:12px;color:#666;margin-bottom:12px}.pill{display:inline-block;background:#f5f5f7;padding:4px 9px;border-radius:6px;font-size:12px}#err{color:#a72430}.split{display:grid;grid-template-columns:1fr 1fr;gap:12px}@media(max-width:900px){.layout{display:block;padding:16px}.sidebar{position:static;display:flex;overflow-x:auto;white-space:nowrap;margin-bottom:20px}.sidebar button{flex:none}.top{padding:13px 16px}.metrics{grid-template-columns:repeat(2,1fr)}.split{display:block}.card{padding:16px}h1{font-size:27px}}@media(max-width:480px){.metric b{font-size:23px}th,td{padding:8px 6px}}
</style></head><body><header><div class="top"><span class="brand">ACEpresso <small> / 教学管理</small></span><a href="/manage">返回管理员工作台</a></div></header><div class="layout"><nav class="sidebar" id="nav"></nav><main><div class="eyebrow">21天研习营 / 结营评价</div><h1>结营数据中心</h1><p class="muted">全部统计来自实际提交的问卷。无有效回答时显示「—」，不使用模拟数据。</p><div class="actions"><button class="action" id="refresh">刷新数据</button><button class="action alt" id="csv">导出完整问卷 CSV</button><button class="action alt" id="statscsv">导出逐题统计 CSV</button><select id="filter"><option value="">全部组长</option></select></div><p id="err" role="status"></p>
<section class="section" id="overview"><h2>01 数据总览</h2><div class="metrics" id="metrics"></div><div class="card" style="margin-top:16px"><h3>回收情况</h3><div id="completion"></div><h3>总体满意度与推荐意愿</h3><div id="overall"></div></div></section>
<section class="section" id="learning" hidden><h2>02 学习成果与知识回顾</h2><div class="card"><h3>14项能力学习前后对比</h3><p class="legend">仅使用同一学员同一能力的有效配对评分，变化值为学习后减学习前；自评不等同于客观考核。</p><div id="skills"></div></div><div class="card"><h3>能力信心变化</h3><div id="confidence"></div></div><div id="learningText"></div></section>
<section class="section" id="leader" hidden><h2>03 组长与小组评价</h2><div class="card"><h3>各组长评分及有效人数</h3><p class="legend">0为无法评价，不计入均分。综合分按每位学员有效项目的平均分，再对学员取均值。样本量较小不宜直接用于排名选拔。</p><div id="leaders"></div></div><div class="card"><h3>所有组长履职项目统计</h3><div id="leaderRatings"></div></div><div class="card"><h3>小组学习质量</h3><div id="groupRatings"></div><div id="leaderChoices"></div></div><div id="leaderText"></div></section>
<section class="section" id="teaching" hidden><h2>04 课程与讲师评价</h2><div class="card"><h3>教学项目逐项评分</h3><div id="courseRatings"></div></div><div class="card"><h3>学习方式与理论实践比例</h3><div id="courseChoices"></div></div><div id="courseText"></div></section>
<section class="section" id="operations" hidden><h2>05 组织管理与课程改进</h2><div class="card"><h3>教务及服务逐项评分</h3><div id="opRatings"></div></div><div class="card"><h3>学习困难、任务量与问题解决</h3><div id="opChoices"></div></div><div id="opText"></div></section>
<section class="section" id="needs" hidden><h2>06 长期发展需求</h2><div class="card"><h3>长期学习、训练与支持方式</h3><div id="needChoices"></div></div><div id="needText"></div></section>
<section class="section" id="visits" hidden><h2>07 个人访谈管理</h2><div class="card"><div id="visitChoices"></div></div><div class="card"><h3>访谈申请名单与跟进状态</h3><div id="visitRows"></div></div></section>
<section class="section" id="raw" hidden><h2>08 全部原始问卷</h2><div class="card"><input id="search" placeholder="按学员姓名、组长姓名或回答内容搜索"><p class="muted" id="rawCount"></p><div id="rows"></div></div></section>
</main></div><script>
const $=id=>document.getElementById(id),tabs=[['overview','数据总览'],['learning','学习成果与知识回顾'],['leader','组长与小组评价'],['teaching','课程与讲师评价'],['operations','组织管理与改进'],['needs','长期发展需求'],['visits','个人访谈管理'],['raw','全部原始问卷']];let data,stats=[];
const lex={leader_name:'组长姓名',before:'学习前能力',after:'目前能力',leader_scores:'组长履职评分',leader_extra:'组长补充评分',group_scores:'小组学习质量',course_scores:'课程教学评分',course_extra:'补充教学评分',operations_scores:'教务及服务评分',screening:'新客户训练前信息收集',behavior:'行为改变阶段与帮助',ift:'目标、评估与IFT模型',boundary:'职业边界处理',change:'改变原有认识的知识点',achievement:'最有成就感的事情',application:'未来30天的知识应用',confidence:'更有信心的领域',leader_help:'组长对学习的帮助',leader_recommend:'推荐组长继续任职',leader_good:'组长值得肯定的表现',leader_improve:'组长改进建议',peer:'优秀组员提名',methods:'最有帮助的学习方式',ratio:'理论与实践比例',best:'最有帮助的课程主题',hard:'仍需讲解的主题',difficulties:'学习困难',difficulty:'其他困难说明',workload:'任务量',resolution:'反馈问题解决情况',unresolved:'尚未解决的问题',priority:'最优先的改进事项',keep:'值得保留的工作',improve:'改进建议',add:'建议增加的服务',needs_choices:'长期学习训练需求',long_question:'长期未解决的问题',one_problem:'最希望解决的问题',goal:'未来一年目标',support:'长期支持建议',support_choices:'长期支持方式',satisfaction:'总体满意度',nps:'推荐意愿',recommend_reason:'推荐评分原因',message_self:'给21天前的自己',interview:'访谈意向',person:'希望交流的对象',specific:'指定人员姓名',topic:'访谈主题',contact:'访谈联系方式',version:'问卷版本'};
const extraL=['主动了解组员学习进度','及时回应组员问题','营造良好学习氛围'],extraC=['专业知识准确性（学员感知）','讲师对复杂知识的讲解能力','课程内容难度安排','整体学习效率'],groups=['组员参与程度','专业讨论质量','同伴相互帮助','案例分析与集体复盘','小组任务完成情况'],ops=['开营前学习说明','课程时间安排','学习任务发布及时性','学习要求清晰程度','学习资料完整性','工作台使用体验','技术问题处理效率','教务通知准确性','学员意见回应与处理','小组活动组织安排'];
const choiceOptions={
confidence:['客户沟通','健康筛查与风险判断','客户需求分析','体适能评估','训练方案设计','解释训练依据','根据反馈调整训练','帮助客户建立运动习惯','判断职业边界','ACE考试','暂时没有明显变化','其他'],
leader_help:['没有帮助','帮助较小','有一定帮助','帮助较大','帮助非常大','无法评价'],leader_recommend:['非常愿意','比较愿意','不确定','不太愿意','完全不愿意','无法评价'],
methods:['讲师直播','教材阅读','Workbook','Workout','每日知识卡','每日练习题','客户案例分析','小组讨论','同伴互评','小组复盘与分享','其他'],ratio:['理论明显过多','理论略多','比例合适','实践略多','实践明显过多'],
difficulties:['工作与学习时间冲突','每日任务过多','基础知识不足','知识难度较高','缺少及时答疑','缺少实际应用机会','资料查找不便','工作台操作不便','小组活动时间不合适','小组参与度不足','学习动力下降','没有明显困难','其他'],workload:['明显过少','略少','合适','略多','明显过多'],resolution:['没有','有，后来解决','有，目前仍未解决','未曾反馈问题'],
needs_choices:['ACE考试','功能解剖与生物力学','运动生理与营养','抗阻训练方案','客户评估与案例','特殊人群','个人力量与体能','个人训练计划','循证实践与文献阅读','客户沟通与行为改变','教练职业发展','教学表达','个人学习方法','其他'],support_choices:['定期专业课程','专题工作坊','一对一专业指导','个人训练计划与调整','个性化学习计划','案例分析与答疑','读书会与文献解读','固定学习小组','职业发展指导','暂时不需要','其他'],interview:['愿意','考虑','不需要'],person:['Rise老师','我的组长','其他专业讲师','学生部工作人员','其他指定人员','由学院安排']};
function item(p,tag,t,cls){let e=document.createElement(tag);if(t!==undefined)e.textContent=t;if(cls)e.className=cls;p.append(e);return e}
function clear(id){let p=$(id);p.replaceChildren();return p}
function valid(v,min=1,max=5){return Number.isInteger(v)&&v>=min&&v<=max}
function mean(a){return a.length?a.reduce((x,y)=>x+y,0)/a.length:null}
function fmt(n){return n===null||!Number.isFinite(n)?'—':n.toFixed(2)}
function pct(n,d){return d?(100*n/d).toFixed(1)+'%':'—'}
function rows(){let k=$('filter').value;return data.rows.filter(x=>!k||norm(x.data.leader_name)===k)}
function norm(s){return String(s||'').trim().normalize('NFKC').toLowerCase()}
function table(p,headers){let w=item(p,'div',undefined,'tablewrap'),t=item(w,'table'),tr=item(item(t,'thead'),'tr');headers.forEach(h=>item(tr,'th',h));return item(t,'tbody')}
function cell(tr,t){return item(tr,'td',t)}
function bar(p,v,max=5,gray=false){let tr=item(p,'div',undefined,'track'+(gray?' gray':'')),i=item(tr,'i');i.style.width=(Number.isFinite(v)?Math.max(0,Math.min(100,v/max*100)):0)+'%'}
function record(section,question,option,n,total,value){stats.push([section,question,option,n,total,value??''])}
function showTab(id){tabs.forEach(([k])=>{$(k).hidden=k!==id;$('nav-'+k).classList.toggle('active',k===id)});window.scrollTo(0,0)}
tabs.forEach(([id,label],i)=>{let b=item($('nav'),'button',String(i+1).padStart(2,'0')+'　'+label);b.id='nav-'+id;b.onclick=()=>showTab(id)});showTab('overview');
function ratings(p,rs,sets,section){let tb=table(p,['评价项目','有效人数','均分 / 5','各分值人数（0–5）','未回答']);for(let [key,names] of sets)for(let [i,name] of names.entries()){let all=rs.map(x=>x.data[key]?.[i]),a=all.filter(v=>valid(v)),zeros=all.filter(v=>v===0).length,missing=rs.length-a.length-zeros,m=mean(a),tr=item(tb,'tr');cell(tr,name);cell(tr,a.length);let c=cell(tr,fmt(m));bar(c,m);let dist=item(cell(tr),'div',undefined,'dist');for(let v=0;v<=5;v++){let count=all.filter(x=>x===v).length,d=item(dist,'span');item(d,'b',String(v));item(d,'span',String(count));record(section,name,String(v),count,rs.length,pct(count,rs.length))}cell(tr,missing);record(section,name,'有效均分',a.length,rs.length,fmt(m));record(section,name,'未回答',missing,rs.length,pct(missing,rs.length))}}
function choices(p,rs,key,section,options){item(p,'h3',lex[key]||key);let answer=rs.filter(x=>{let v=x.data[key];return Array.isArray(v)?v.length>0:v!==undefined&&v!==null&&v!==''});let opts=[...new Set([...(options||choiceOptions[key]||[]),...answer.flatMap(x=>Array.isArray(x.data[key])?x.data[key]:[x.data[key]])])];item(p,'p','有效回答 '+answer.length+' / '+rs.length+'；百分比以有效回答人数为分母。多选题合计可超过100%。','legend');let tb=table(p,['选项','人数','占有效回答比例']);for(let o of opts){let n=answer.filter(x=>Array.isArray(x.data[key])?x.data[key].includes(o):String(x.data[key])===String(o)).length,tr=item(tb,'tr');cell(tr,o);cell(tr,n);let c=cell(tr,pct(n,answer.length));bar(c,answer.length?n/answer.length:0,1);record(section,lex[key]||key,String(o),n,answer.length,pct(n,answer.length))}record(section,lex[key]||key,'未回答',rs.length-answer.length,rs.length,pct(rs.length-answer.length,rs.length))}
function texts(id,rs,keys){let p=clear(id);for(let k of keys){let c=item(p,'div',undefined,'card'),a=rs.filter(x=>typeof x.data[k]==='string'&&x.data[k].trim());item(c,'h3',(lex[k]||k)+' · '+a.length+'份');if(!a.length)item(c,'p','暂无回答','empty');for(let x of a){let d=item(c,'div',undefined,'answer');item(d,'small',x.name+' · 组长 '+(x.data.leader_name||'—'));item(d,'div',x.data[k])}}}
function skillTable(rs){let tb=table(clear('skills'),['能力项目','有效配对','学习前','目前','变化值','1–5分人数（前 / 后）']);for(let [i,n] of data.skills.entries()){let a=rs.map(x=>[x.data.before?.[i],x.data.after?.[i]]).filter(([b,c])=>valid(b)&&valid(c)),b=mean(a.map(x=>x[0])),c=mean(a.map(x=>x[1])),delta=b===null?null:c-b,tr=item(tb,'tr');cell(tr,n);cell(tr,a.length);let t=cell(tr,fmt(b));bar(t,b,5,true);t=cell(tr,fmt(c));bar(t,c);cell(tr,delta===null?'—':(delta>0?'+':'')+fmt(delta));let dist=item(cell(tr),'div',undefined,'dist');for(let v=1;v<=5;v++){let bn=a.filter(x=>x[0]===v).length,cn=a.filter(x=>x[1]===v).length,d=item(dist,'span');item(d,'b',String(v));item(d,'span',bn+' / '+cn);record('学习成果',n,'学习前 '+v,bn,a.length,pct(bn,a.length));record('学习成果',n,'目前 '+v,cn,a.length,pct(cn,a.length))}record('学习成果',n,'学习前均分',a.length,rs.length,fmt(b));record('学习成果',n,'目前均分',a.length,rs.length,fmt(c));record('学习成果',n,'变化值',a.length,rs.length,fmt(delta))}}
function leaderTable(rs){let p=clear('leaders'),g=new Map();rs.forEach(x=>{let k=norm(x.data.leader_name);if(!g.has(k))g.set(k,[]);g.get(k).push(x)});let all=[...g.values()].map(a=>({a,m:mean(a.map(x=>mean([...(x.data.leader_scores||[]),...(x.data.leader_extra||[])].filter(v=>valid(v)))).filter(v=>v!==null))})).sort((a,b)=>(b.m??-1)-(a.m??-1));if(!all.length)item(p,'p','暂无有效提交','empty');for(let {a,m} of all){let d=item(p,'details');item(d,'summary',a[0].data.leader_name+'　'+a.length+'份　综合均分 '+fmt(m));ratings(d,a,[['leader_scores',data.leader],['leader_extra',extraL]],'组长 '+a[0].data.leader_name);for(let k of ['leader_good','leader_improve']){item(d,'h3',lex[k]);a.filter(x=>x.data[k]).forEach(x=>item(d,'p',x.name+'：'+x.data[k]))}}}
function fieldMap(k){return {before:data.skills,after:data.skills,leader_scores:data.leader,leader_extra:extraL,group_scores:groups,course_scores:data.course,course_extra:extraC,operations_scores:ops}[k]}
function display(k,v){let n=fieldMap(k);if(n&&Array.isArray(v))return n.map((x,i)=>x+'：'+(v[i]===undefined?'未回答':v[i]===0?'无法评价':v[i])).join('\n');return Array.isArray(v)?v.join('、'):String(v??'')}
function renderRaw(){let p=clear('rows'),q=$('search').value.toLowerCase(),rs=rows().filter(x=>!q||JSON.stringify([x.name,x.data]).toLowerCase().includes(q));$('rawCount').textContent='显示 '+rs.length+' 份问卷';if(!rs.length)item(p,'p','暂无问卷','empty');for(let x of rs){let d=item(p,'details');item(d,'summary',x.name+' · 组长 '+(x.data.leader_name||'—')+' · '+new Date(x.updated_at*1000).toLocaleString());let dl=item(d,'dl');for(let [k,label] of Object.entries(lex)){if(k==='version')continue;item(dl,'dt',label);item(dl,'dd',display(k,x.data[k])||'未回答')}}}
function visits(rs){let p=clear('visitRows'),a=rs.filter(x=>['愿意','考虑'].includes(x.data.interview));if(!a.length)item(p,'p','暂无访谈申请','empty');for(let x of a){let d=item(p,'details');item(d,'summary',x.name+' · '+(x.data.person||'未指定')+' · '+x.status);let z=x.data;for(let [k,l] of [['interview','访谈意向'],['person','希望交流的对象'],['specific','指定姓名'],['contact','联系方式'],['topic','希望讨论的问题'],['long_question','长期问题']])item(d,'p',l+'：'+(z[k]||'—'));let sel=item(d,'select');for(let v of ['待联系','已预约','已完成','无需联系'])sel.add(new Option(v,v));sel.value=x.status;sel.onchange=async()=>{try{let r=await fetch('/api/admin/survey/status',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({id:x.id,status:sel.value})});if(!r.ok)throw Error('状态保存失败');x.status=sel.value;item(d,'small',' 已保存')}catch(e){$('err').textContent=e.message;sel.value=x.status}}}}
function render(){stats=[];let rs=rows(),ds=rs.map(x=>x.data),p=clear('metrics'),sat=ds.map(d=>d.satisfaction).filter(v=>valid(v,1,10)),nps=ds.map(d=>d.nps).filter(v=>valid(v,0,10)),n=nps.length?100*(nps.filter(v=>v>=9).length-nps.filter(v=>v<=6).length)/nps.length:null,paired=ds.flatMap(d=>data.skills.map((_,i)=>[d.before?.[i],d.after?.[i]]).filter(([b,a])=>valid(b)&&valid(a)));for(let [l,v,sub] of [['提交人数',rs.length,'当前筛选范围'],['总体满意度',fmt(mean(sat)),'满分10 · 有效 '+sat.length],['净推荐值 NPS',n===null?'—':n.toFixed(1),'范围 −100 至 +100'],['学习前自评',fmt(mean(paired.map(x=>x[0]))),'有效配对 '+paired.length+' 项'],['学习后自评',fmt(mean(paired.map(x=>x[1]))),'满分5'],['访谈意向',ds.filter(d=>d.interview==='愿意').length,'明确愿意参加']]){let c=item(p,'div',undefined,'metric');item(c,'small',l);item(c,'b',String(v));item(c,'small',sub)}
let c=clear('completion');let all=data.eligible_count??null;item(c,'p','全体注册学员与组长 '+(all??'—')+' 人；已提交 '+data.rows.length+' 份。');if(all!==null)item(c,'p','回收率 '+pct(data.rows.length,all));if(data.pending?.length){let d=item(c,'details');item(d,'summary','尚未提交的注册账号（'+data.pending.length+'）');for(let x of data.pending)item(d,'p',x.name+' · '+(x.role==='leader'?'组长':'学员'))}
p=clear('overall');choices(p,rs,'satisfaction','总体评价',Array.from({length:10},(_,i)=>i+1));choices(p,rs,'nps','总体评价',Array.from({length:11},(_,i)=>i));texts('learningText',rs,['screening','behavior','ift','boundary','change','achievement','application','message_self']);skillTable(rs);choices(clear('confidence'),rs,'confidence','学习成果');
leaderTable(rs);ratings(clear('leaderRatings'),rs,[['leader_scores',data.leader],['leader_extra',extraL]],'组长评价');ratings(clear('groupRatings'),rs,[['group_scores',groups]],'小组评价');p=clear('leaderChoices');choices(p,rs,'leader_help','组长评价');choices(p,rs,'leader_recommend','组长评价');texts('leaderText',rs,['leader_good','leader_improve','peer']);
ratings(clear('courseRatings'),rs,[['course_scores',data.course],['course_extra',extraC]],'课程评价');p=clear('courseChoices');choices(p,rs,'methods','课程评价');choices(p,rs,'ratio','课程评价');texts('courseText',rs,['best','hard','recommend_reason']);
ratings(clear('opRatings'),rs,[['operations_scores',ops]],'组织管理');p=clear('opChoices');for(let k of ['difficulties','workload','resolution'])choices(p,rs,k,'组织管理');texts('opText',rs,['difficulty','unresolved','priority','keep','improve','add']);
p=clear('needChoices');for(let k of ['needs_choices','support_choices'])choices(p,rs,k,'长期需求');texts('needText',rs,['long_question','one_problem','goal','support']);
p=clear('visitChoices');choices(p,rs,'interview','访谈');choices(p,rs,'person','访谈');visits(rs);renderRaw()}
function download(name,lines){let safe=v=>{let s=String(v??'');if(/^[\s]*[=+\-@]/.test(s))s="'"+s;return '"'+s.replaceAll('"','""')+'"'};let csv=lines.map(a=>a.map(safe).join(',')).join('\r\n'),a=document.createElement('a');a.href=URL.createObjectURL(new Blob(['\uFEFF'+csv],{type:'text/csv;charset=utf-8'}));a.download=name;a.click();setTimeout(()=>URL.revokeObjectURL(a.href),1000)}
$('csv').onclick=()=>{if(!data)return;let columns=Object.entries(lex).filter(([k])=>k!=='version').flatMap(([k,l])=>fieldMap(k)?fieldMap(k).map((n,i)=>({k,i,l:l+' / '+n})): [{k,l}]);download('ACEpresso-完整问卷.csv',[['学员姓名','提交时间','访谈状态',...columns.map(c=>c.l)],...rows().map(x=>[x.name,new Date(x.updated_at*1000).toISOString(),x.status,...columns.map(c=>c.i===undefined?display(c.k,x.data[c.k]):x.data[c.k]?.[c.i]??'')])])};
$('statscsv').onclick=()=>{if(data)download('ACEpresso-逐题统计.csv',[['模块','项目','选项或指标','人数','分母','结果'],...stats])};
$('filter').onchange=render;$('search').oninput=renderRaw;$('refresh').onclick=load;
async function load(){try{$('err').textContent='';let r=await fetch('/api/admin/survey',{cache:'no-store'});if(!r.ok)throw Error('无法读取问卷，请确认管理员登录状态');data=await r.json();let f=$('filter'),old=f.value;f.replaceChildren(new Option('全部组长',''));let g=new Map(data.rows.map(x=>[norm(x.data.leader_name),x.data.leader_name]));for(let [k,v] of g)if(k)f.add(new Option(v,k));if(g.has(old))f.value=old;render()}catch(e){$('err').textContent=e.message}}load();
</script></body></html>"""


SURVEY_LINK='<a href="/survey" style="position:fixed;bottom:20px;right:16px;z-index:9999;background:#a82932;color:white;padding:12px 18px;border-radius:10px;text-decoration:none">结营问卷</a>'
ADMIN_SURVEY_LINK='<a href="/survey-admin" style="position:fixed;bottom:20px;right:16px;z-index:9999;background:#a82932;color:white;padding:12px 18px;border-radius:10px;text-decoration:none">结营问卷管理</a>'

# Provision a separate administrator once; credentials remain in environment only.
def provision_survey_admin():
    login=os.getenv("ACE_SURVEY_ADMIN_LOGIN","").strip().lower()
    pw=os.getenv("ACE_SURVEY_ADMIN_PASSWORD","")
    if login and len(pw)>=16:
        with db() as c:
            c.execute("BEGIN IMMEDIATE")
            old=c.execute("SELECT role FROM users WHERE login=?",(login,)).fetchone()
            if not old:
                c.execute("INSERT INTO users(name,login,passhash,role,created_at) VALUES(?,?,?,'admin',?)",("问卷管理员",login,password_hash(pw),int(time.time())))
            elif old["role"]!="admin":
                raise RuntimeError("Survey admin login is already in use")
            c.execute("COMMIT")
provision_survey_admin()

# 3HFIT 温故知新: isolated review records, reused ACEpresso session and SQLite.
from .emergence import register_emergence
register_emergence(app, db, user, error, ROOT)
ADMIN_SURVEY_LINK += '<a href="/emergence-admin" style="position:fixed;bottom:75px;right:16px;z-index:9999;background:#333;color:white;padding:12px 18px;border-radius:10px;text-decoration:none">温故知新评价后台</a>'

@app.get("/academy/w01-preview",include_in_schema=False)
def academy_w01_preview(req:Request):
    u=user(req,True)
    if not u or u["role"]!="admin":
        return HTMLResponse('<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><p>教培第一学期预览仅限管理员。请先<a href="/manage" target="_blank" rel="noopener">登录教师后台</a>，再返回本页刷新。</p><button onclick="location.reload()">刷新预览</button>',status_code=403)
    return HTMLResponse((ROOT/"server"/"w01.html").read_text("utf8"))

# W01 strictly independent records on the service's persistent volume.
from .academy import app as academy_app
app.include_router(academy_app.router)
ADMIN_SURVEY_LINK += '<a href="/academy/director" style="position:fixed;bottom:135px;right:16px;z-index:9999;background:#12354b;color:white;padding:12px 18px;border-radius:10px;text-decoration:none">教培第一学期</a>'
