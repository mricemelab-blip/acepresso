from __future__ import annotations
import os, sys, json, sqlite3, secrets, hashlib, hmac, re, time, html, getpass, unicodedata
from pathlib import Path
from datetime import datetime, timezone
from contextlib import contextmanager
from fastapi import FastAPI, Request, HTTPException
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from zoneinfo import ZoneInfo
ROOT=Path(__file__).resolve().parent
DATA=Path(os.environ.get('ACADEMY_DB',str(Path(os.environ.get('ACE_DB_PATH','/data/acepresso.sqlite3')).parent/'academy-w01.sqlite3')))
PREFIX=os.environ.get('ACADEMY_PREFIX','/academy').rstrip('/')
if not re.fullmatch(r'(/[a-zA-Z0-9_-]+)*', PREFIX): raise RuntimeError('Invalid prefix')
SECURE=os.environ.get('ACADEMY_SECURE_COOKIE','1')!='0'
COOKIE='threehfit_academy_session'
WEEK='2027-2028-W01'
CODES=['PH','PS','BC','FA','SN','EP']
NAMES=dict(zip(CODES,['哲学','科学哲学','生物化学','功能解剖学','运动营养学','运动生理学']))
DEADLINE=datetime(2026,12,20,23,59,59,tzinfo=ZoneInfo('Asia/Shanghai')).timestamp()
import gzip,base64
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
blob=base64.b64decode((ROOT/'academy.dat').read_bytes())
bundle=json.loads(gzip.decompress(AESGCM(bytes.fromhex(os.environ["ACADEMY_CONTENT_KEY"])).decrypt(blob[:12],blob[12:],b"3hfit-w01")))
BANK=json.loads(bundle['bank.json'])['bank']
APP=FastAPI(docs_url=None,redoc_url=None,openapi_url=None)
app=APP

def now():return datetime.now(timezone.utc).isoformat()
def enc(o):return json.dumps(o,ensure_ascii=False,separators=(',',':'))
def esc(s):return html.escape(str(s or ''),quote=True)
def dig(s):return hashlib.sha256(s.encode()).hexdigest()
def norm(s):
    cleaned=re.sub(r'\s+','',unicodedata.normalize('NFKC',str(s)).strip().lower())
    return re.sub(r'[。；;]$','',cleaned)
def pw_hash(password,salt=None):
    salt=salt or secrets.token_hex(16)
    return salt+'$'+hashlib.pbkdf2_hmac('sha256',password.encode(),bytes.fromhex(salt),600000).hex()
def pw_verify(password,value):
    try:return hmac.compare_digest(pw_hash(password,value.split('$')[0]),value)
    except Exception:return False
@contextmanager
def db():
    c=sqlite3.connect(DATA,timeout=15);c.row_factory=sqlite3.Row;c.execute('PRAGMA foreign_keys=ON')
    try:yield c;c.commit()
    except Exception:c.rollback();raise
    finally:c.close()
def init():
    DATA.parent.mkdir(parents=True,exist_ok=True)
    with db() as c:
        c.execute('PRAGMA journal_mode=WAL')
        c.executescript('''
        CREATE TABLE IF NOT EXISTS accounts(id TEXT PRIMARY KEY, login TEXT UNIQUE NOT NULL, name TEXT NOT NULL, grp TEXT NOT NULL, role TEXT NOT NULL CHECK(role IN ('student','leader','mentor','admin')), password TEXT NOT NULL, active INTEGER DEFAULT 1);
        CREATE TABLE IF NOT EXISTS sessions(token_hash TEXT PRIMARY KEY, account_id TEXT NOT NULL REFERENCES accounts(id), csrf TEXT NOT NULL, expires REAL NOT NULL);
        CREATE TABLE IF NOT EXISTS drafts(account_id TEXT REFERENCES accounts(id), week TEXT, revision INTEGER NOT NULL, body TEXT NOT NULL, updated TEXT NOT NULL, PRIMARY KEY(account_id,week));
        CREATE TABLE IF NOT EXISTS submissions(id INTEGER PRIMARY KEY AUTOINCREMENT, account_id TEXT REFERENCES accounts(id), week TEXT, category TEXT NOT NULL, subject TEXT NOT NULL, body TEXT NOT NULL, digest TEXT NOT NULL, created TEXT NOT NULL, late INTEGER NOT NULL DEFAULT 0);
        CREATE INDEX IF NOT EXISTS submissions_lookup ON submissions(account_id,week,category,subject,id);
        CREATE TABLE IF NOT EXISTS replies(id TEXT PRIMARY KEY, account_id TEXT REFERENCES accounts(id), staff_id TEXT REFERENCES accounts(id), week TEXT, body TEXT NOT NULL, created TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS discussions(id INTEGER PRIMARY KEY AUTOINCREMENT, week TEXT, account_id TEXT REFERENCES accounts(id), grp TEXT, kind TEXT, target TEXT, body TEXT NOT NULL, created TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS group_eval(id INTEGER PRIMARY KEY AUTOINCREMENT, week TEXT, student_id TEXT REFERENCES accounts(id), assessor_id TEXT REFERENCES accounts(id), body TEXT, created TEXT);
        CREATE TABLE IF NOT EXISTS staff_drafts(account_id TEXT REFERENCES accounts(id), week TEXT, revision INTEGER NOT NULL, body TEXT NOT NULL, updated TEXT NOT NULL, PRIMARY KEY(account_id,week));
        CREATE TABLE IF NOT EXISTS login_throttle(key TEXT PRIMARY KEY, failures INTEGER NOT NULL, since REAL NOT NULL);
        ''')
    try:os.chmod(DATA,0o600)
    except OSError:pass
init()

def create_account(login,name,group,role,password):
    if not re.fullmatch(r'[A-Za-z0-9_.@-]{3,80}',login):raise ValueError('账号须为3—80个英文数字或 ._@-')
    if role not in ['student','leader','mentor','admin'] or len(password)<12 or len(password)>256 or not name.strip() or not group.strip():raise ValueError('检查姓名、小组、角色及12位以上密码')
    ident=secrets.token_hex(12)
    with db() as c:c.execute('INSERT INTO accounts(id,login,name,grp,role,password) VALUES(?,?,?,?,?,?)',(ident,login,name.strip(),group.strip(),role,pw_hash(password)))
    return ident

def who(req,roles=None):
    token=req.cookies.get(COOKIE,'')
    if not token:raise HTTPException(401,'请先登录')
    with db() as c:r=c.execute('SELECT a.*,s.csrf FROM sessions s JOIN accounts a ON a.id=s.account_id WHERE token_hash=? AND expires>? AND a.active=1',(dig(token),time.time())).fetchone()
    if r is None:raise HTTPException(401,'登录已失效')
    u=dict(r)
    if u['id'].startswith('owner-') and not director(req):raise HTTPException(401,'请重新登录管理员账号')
    if roles and u['role'] not in roles:raise HTTPException(403,'无访问权限')
    return u

def csrf(req,u):
    if not hmac.compare_digest(req.headers.get('x-csrf-token',''),u['csrf']):raise HTTPException(403,'请求校验失败')

def public_user(u):return {k:u[k] for k in ['id','login','name','grp','role']}
def can_staff(staff,student):return staff['role']=='admin' or (staff['role']=='mentor' and staff['grp']==student['grp'])
def eligible(u):return u['role'] in ('student','leader')
async def body_json(req,limit=2_500_000):
    content=bytearray()
    async for chunk in req.stream():
        content+=chunk
        if len(content)>limit:raise HTTPException(413,'提交内容超过限制')
    try:o=json.loads(content)
    except Exception:raise HTTPException(400,'JSON格式错误')
    if not isinstance(o,dict):raise HTTPException(400,'数据格式错误')
    return o

def draft(c,uid,table='drafts'):
    row=c.execute(f'SELECT revision,body,updated FROM {table} WHERE account_id=? AND week=?',(uid,WEEK)).fetchone()
    return {'revision':row['revision'],'state':json.loads(row['body']),'updated':row['updated']} if row else {'revision':0,'state':None,'updated':None}
def check_state(s,u):
    if not isinstance(s,dict) or not isinstance(s.get('fields'),dict):raise HTTPException(400,'学习档案格式错误')
    fields=s['fields']
    if len(fields)>2500 or any(not isinstance(k,str) or len(k)>150 or not isinstance(v,(str,bool,int,float,type(None))) for k,v in fields.items()):raise HTTPException(400,'字段格式错误')
    fields['name']=u['name'];fields['groupName']=u['grp'];s['replies']=[]
    for key,default in [('answers',{'practice':{},'exam':{}}),('attempts',{'practice':[],'exam':[]}),('locked',{}),('messages',[])]:
        if not isinstance(s.get(key),type(default)):s[key]=default
    if len(s['messages'])>1000:raise HTTPException(400,'留言数量超过限制')
    return s

def read_value(fields,k):return str(fields.get(k,'') or '').strip()
def grade(q,values):
    kind=q['kind'];v=values[0] if values else ''
    if kind=='short':return None
    if kind=='fill':return bool(v and norm(v) in [norm(x) for x in q['a']])
    if kind=='mc':return v==str(q['a'])
    if kind=='match':return values==[row[1] for row in q['rows']]
    if kind=='order':return values==[str(i+1) for i in range(len(q['items']))]
    return False

def assignment_from_fields(fields,subject):
    answers=[]
    for i,q in enumerate(BANK[subject]['qs']):
        key=f'as-{subject}-{i}'
        n=len(q['rows']) if q['kind']=='match' else len(q['items']) if q['kind']=='order' else 0
        vs=[read_value(fields,key+'-'+str(j)) for j in range(n)] if n else [read_value(fields,key)]
        answers.append({'values':vs,'done':all(vs),'ok':grade(q,vs),'ans':q.get('e','')})
    return answers

def insert_submission(c,u,category,subject,payload):
    # Idempotent when the most recent submission is identical; revision history is append-only.
    body=enc(payload);digest=dig(body);last=c.execute('SELECT * FROM submissions WHERE account_id=? AND week=? AND category=? AND subject=? ORDER BY id DESC LIMIT 1',(u['id'],WEEK,category,subject)).fetchone()
    if last and last['digest']==digest:return {'id':last['id'],'time':last['created'],'late':bool(last['late']),'unchanged':True}
    at=now();late=int(category=='assignment' and time.time()>DEADLINE)
    cur=c.execute('INSERT INTO submissions(account_id,week,category,subject,body,digest,created,late) VALUES(?,?,?,?,?,?,?,?)',(u['id'],WEEK,category,subject,body,digest,at,late))
    return {'id':cur.lastrowid,'time':at,'late':bool(late)}

def records(c,uid,with_archives=True):
    rows=c.execute("""SELECT id,category,subject,created,late,
        CASE WHEN category='archive' AND NOT ? THEN NULL ELSE body END AS body
        FROM submissions WHERE account_id=? AND week=? ORDER BY id""",(with_archives,uid,WEEK)).fetchall()
    return [{'id':r['id'],'category':r['category'],'subject':r['subject'],
             **({'data':json.loads(r['body'])} if r['body'] is not None else {}),
             'time':r['created'],'late':bool(r['late'])} for r in rows]

def without_intergroup(value):
    # A learner's current draft and archived snapshots both contain private peer feedback.
    if isinstance(value,dict):
        return {k:without_intergroup(v) for k,v in value.items()
                if not k.startswith('ir-') and k not in ('irDone','irStatus','irMinutesFile')}
    if isinstance(value,list):return [without_intergroup(v) for v in value]
    return value

def staff_packet(c,u,viewer=None):
    d=draft(c,u['id']);s=d['state'] or {'fields':{},'answers':{'practice':{},'exam':{}},'attempts':{'practice':[],'exam':[]},'locked':{},'messages':[],'replies':[],'review':False}
    s=check_state(s,u);fields=s['fields'];rr=records(c,u['id'],with_archives=viewer is not None);s['review']=any(r['category']=='review' for r in rr)
    for k in CODES:
        hist=[dict(r['data'],time=r['time'],serverReceipt=r['id'],late=r['late']) for r in rr if r['category']=='assignment' and r['subject']==k]
        fields['as-attempt-'+k]=enc(hist)
        rec=[r for r in rr if r['category']=='recap' and r['subject']==k];fields['rec-mark-'+k]=rec[-1]['time'] if rec else ''
    replies=c.execute('SELECT body FROM replies WHERE account_id=? AND week=? ORDER BY created',(u['id'],WEEK)).fetchall();s['replies']=[json.loads(r['body']) for r in replies]
    packet={'id':u['id'],'type':'3HFIT_W01_STUDENT','version':2,'name':u['name'],'groupName':u['grp'],'exported':d['updated'],'state':s,'receipts':rr}
    if viewer is not None and viewer['role']!='admin' and viewer['id']!=u['id']:
        return without_intergroup(packet)
    return packet

def safejson(o):return enc(o).replace('<','\\u003c').replace('>','\\u003e').replace('&','\\u0026').replace('\u2028','\\u2028').replace('\u2029','\\u2029')
def page(title,content,u=None,script=''):
    nav=f'<a href="{PREFIX}/">3HFIT 教培中心</a><span>{esc(u["name"])} · {esc(u["grp"])}</span><button id="logout">退出教培</button>' if u else '<span>3HFIT 教培中心</span>'
    cfg=f'<script>window.cfg={safejson({"prefix":PREFIX,"csrf":u["csrf"] if u else ""})};async function api(path,method="GET",data){{let r=await fetch(cfg.prefix+path,{{method,credentials:"same-origin",headers:{{"Content-Type":"application/json","X-CSRF-Token":cfg.csrf}},body:data===undefined?undefined:JSON.stringify(data)}});let j=await r.json();if(!r.ok)throw Error(j.detail||"操作失败");return j;}}document.getElementById("logout")?.addEventListener("click",async()=>{{try{{await api("/api/logout","POST",{{}});location.href=cfg.prefix+"/"}}catch(e){{alert(e.message)}}}});</script>'
    return HTMLResponse(f'<!doctype html><html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>{esc(title)}</title><style>html{{color-scheme:light}}*{{box-sizing:border-box}}body{{margin:0;background:#f4f4f2;font:15px/1.7 system-ui,-apple-system,"PingFang SC",sans-serif;color:#202020}}header{{display:flex;gap:18px;align-items:center;justify-content:space-between;background:#fff;padding:15px max(18px,calc((100% - 1100px)/2));border-bottom:1px solid #d6d6d2}}header a{{font-weight:750;white-space:nowrap}}main{{max-width:1120px;margin:36px auto;padding:0 20px}}section,.panel{{background:#fff;padding:24px;border:1px solid #deded9;margin:18px 0}}h1{{font-size:30px;line-height:1.3;margin:8px 0 20px}}h2{{font-size:20px}}a{{color:#144e58;text-decoration:underline;text-underline-offset:3px}}label{{display:block;font-weight:650;margin:12px 0 5px}}input,textarea,select,button{{font:inherit;padding:9px 12px;border:1px solid #a6a6a0;border-radius:3px;background:#fff;color:#222}}textarea,input,select{{width:100%}}button{{cursor:pointer;background:#292929;color:#fff}}button:disabled{{opacity:.5}}table{{width:100%;border-collapse:collapse}}th,td{{padding:9px 8px;border-bottom:1px solid #ddd;text-align:left;vertical-align:top}}.scroll{{overflow:auto}}.muted{{color:#666}}.err{{color:#a32222}}.grid{{display:grid;grid-template-columns:repeat(auto-fit,minmax(210px,1fr));gap:12px}}.metric{{font-size:28px;font-weight:700}}.row{{display:flex;gap:10px;flex-wrap:wrap;align-items:center}}.row>*{{width:auto}}pre{{white-space:pre-wrap;overflow-wrap:anywhere}}@media(max-width:600px){{main{{margin:20px auto}}section{{padding:17px}}header{{padding:12px;flex-wrap:wrap}}}}</style><header>{nav}</header><main><h1>{esc(title)}</h1>{content}</main>{cfg}<script>{script}</script></html>',headers={'Cache-Control':'no-store'})

@app.middleware('http')
async def protect(req,call_next):
    res=await call_next(req)
    res.headers['Cache-Control']='no-store';res.headers['X-Content-Type-Options']='nosniff';res.headers['Referrer-Policy']='same-origin';res.headers['X-Frame-Options']='SAMEORIGIN'
    return res

with db() as c:
    c.executescript("""
    CREATE TABLE IF NOT EXISTS tickets(id TEXT PRIMARY KEY,hash TEXT UNIQUE,grp TEXT,role TEXT,expires INTEGER,used TEXT,revoked INTEGER DEFAULT 0);
    CREATE TABLE IF NOT EXISTS judgement(week TEXT,assessor TEXT,target TEXT,body TEXT,created TEXT,PRIMARY KEY(week,assessor,target));
    """)
roles_cn={'student':'学员','leader':'组长','mentor':'导师','admin':'管理员'}
def session(c,u):
    c.execute('DELETE FROM sessions WHERE expires<?',(time.time(),))
    token=secrets.token_urlsafe(40)
    age=86400*(1 if u['role']=='admin' else 30)
    c.execute('INSERT INTO sessions VALUES(?,?,?,?)',(dig(token),u['id'],secrets.token_urlsafe(32),time.time()+age))
    r=JSONResponse({'ok':True,'login':u['login']})
    r.set_cookie(COOKIE,token,httponly=True,secure=SECURE,samesite='lax',path=PREFIX+'/',max_age=age)
    return r

@app.get(PREFIX+'/')
async def home(req:Request):
    try:u=who(req)
    except HTTPException:
        return page('教培学习中心',"""<style>body{background:#f2f5f6;color:#142e43}header{background:#132f46;color:white;letter-spacing:1px}main{max-width:490px;margin:6vh auto}section{border-radius:14px;border:1px solid #dee4e8;box-shadow:0 8px 24px #17395009}button{border:0;border-radius:8px;background:#12354b}input{border-radius:7px;border-color:#bccad0;font-size:16px}form button{width:100%;margin-top:20px;padding:12px}#switch{background:none;color:#06695e;padding-left:0;font-weight:bold}h1{margin-bottom:4px}small{color:#526574}</style>
        <small>第一学期　 /　 W01　六门共同必修课</small><p style="line-height:1.65">第一周教材、作业与研讨已发布。登录后从“教材”进入哲学与科学哲学导论。六科作业请在 12 月 20 日 23:59 前逐章提交（北京时间）。</p>
        <section><form id="login"><h2 id="mode">账号登录</h2>
        <label for="username" id="nl">姓名或登录账号</label><input id="username" autocomplete="username" maxlength="60" required>
        <div id="first" hidden><label for="invite">个人邀请码</label><input id="invite" placeholder="请粘贴老师发给你的邀请码" autocomplete="off"></div>
        <label for="password" id="pl">密码</label><input id="password" type="password" autocomplete="current-password" maxlength="128" required>
        <button id="go">登录</button><p id="err" class="err" role="alert"></p></form>
        <button id="switch">首次注册</button><br><small>个人设备可保持登录 30 天。共用设备请在使用后退出。</small></section>
        <a href="/academy/director">使用原平台管理员账号进入</a>""",script="""
        const el=id=>document.getElementById(id);let reg=false;
        el('switch').onclick=()=>{reg=!reg;el('first').hidden=!reg;el('invite').required=reg;el('nl').textContent=reg?'真实姓名':'姓名或登录账号';el('pl').textContent=reg?'设置密码（至少 10 位）':'密码';el('password').autocomplete=reg?'new-password':'current-password';el('password').value='';el('mode').textContent=reg?'首次注册':'账号登录';el('switch').textContent=reg?'已有账号，去登录':'首次注册';el('go').textContent=reg?'注册并进入':'登录';el('err').textContent=''};
        el('login').onsubmit=async e=>{e.preventDefault();el('go').disabled=true;try{let login=el('username').value.trim();let r=await api(reg?'/api/register':'/api/login','POST',{login,password:el('password').value,invite:el('invite').value});if(reg&&r.login!==login)alert('存在同名学员。请记下你的登录账号：'+r.login);location.replace(cfg.prefix+'/')}catch(e){el('err').textContent=e.message}finally{el('go').disabled=false}}
        """)
    return RedirectResponse(PREFIX+('/admin' if u['role'] in ('admin','mentor') else '/student'),303)

def director(req):
    if not __package__:return None
    from .app import user
    a=user(req,True)
    return a if a and a['role']=='admin' and a['login']==os.getenv('ACE_ADMIN_LOGIN','').strip().lower() else None

@app.get(PREFIX+'/director')
async def admin_entry(req:Request):
    a=director(req)
    if not a:return page('管理员登录','<section><p>请使用原平台主管理员账号登录，再返回此页进入教培管理。</p><p><a href="/manage" target="_blank" rel="noopener">登录原平台</a></p><a href="/academy/director">已登录，进入教培管理</a></section>')
    return page('教培管理','<section><p>正在进入管理后台…</p></section>',script="""api('/api/director','POST',{}).then(()=>location.replace('/academy/admin')).catch(e=>document.querySelector('section').textContent=e.message)""")

@app.post(PREFIX+'/api/director')
async def enter(req:Request):
    a=director(req)
    if not a or req.headers.get('content-type','').split(';')[0]!='application/json':raise HTTPException(403,'请使用原平台主管理员账号')
    uid='owner-'+str(a['id'])
    with db() as c:
        c.execute("INSERT OR IGNORE INTO accounts(id,login,name,grp,role,password) VALUES(?,?,?,'教培中心','admin','!')",(uid,'@'+uid,a['name']))
        return session(c,c.execute('SELECT * FROM accounts WHERE id=?',(uid,)).fetchone())

@app.post(PREFIX+'/api/register')
async def register(req:Request):
    if not req.headers.get('content-type','').startswith('application/json'):raise HTTPException(415,'格式不正确')
    o=await body_json(req,5000);name=str(o.get('login','')).strip();pw=o.get('password');code=str(o.get('invite','')).strip().upper()
    if not re.fullmatch(r"[\w·. '-]{1,40}",name):raise HTTPException(400,'请填写真实姓名')
    if not isinstance(pw,str) or not 10<=len(pw)<=128 or len(pw.strip())<10:raise HTTPException(400,'密码需要 10 至 128 位')
    with db() as c:
        c.execute('BEGIN IMMEDIATE')
        ticket=c.execute('SELECT * FROM tickets WHERE hash=? AND used IS NULL AND revoked=0 AND expires>?',(dig(code),time.time())).fetchone()
        if not ticket:raise HTTPException(400,'邀请码无效、已使用或已过期，请向老师核对')
        login=name;uid=secrets.token_hex(12)
        while c.execute('SELECT 1 FROM accounts WHERE login=?',(login,)).fetchone():login=name+'-'+secrets.token_hex(3)
        c.execute('INSERT INTO accounts(id,login,name,grp,role,password) VALUES(?,?,?,?,?,?)',(uid,login,name,ticket['grp'],ticket['role'],pw_hash(pw)))
        c.execute('UPDATE tickets SET used=? WHERE id=?',(uid,ticket['id']))
        return session(c,c.execute('SELECT * FROM accounts WHERE id=?',(uid,)).fetchone())

@app.post(PREFIX+'/api/enrol')
async def enrol(req:Request):
    u=who(req,['admin']);csrf(req,u);o=await body_json(req,5000)
    with db() as c:
        c.execute('BEGIN IMMEDIATE')
        if o.get('action')=='issue':
            grp=str(o.get('grp','')).strip();role=o.get('role');n=o.get('count')
            if not re.fullmatch(r"[\w·. ()（）-]{1,40}",grp) or role not in ('leader','student','mentor') or type(n)!=int or not 1<=n<=50:raise HTTPException(400,'请检查组名、身份和人数')
            codes=[]
            for i in range(n):
                token='TP-'+secrets.token_hex(12).upper();ref=secrets.token_hex(4)
                c.execute('INSERT INTO tickets(id,hash,grp,role,expires) VALUES(?,?,?,?,?)',(ref,dig(token),grp,role,int(time.time())+7*86400))
                codes.append(ref+'　'+grp+'　'+roles_cn[role]+'　'+token)
            return {'codes':codes}
        if o.get('action')=='revoke':
            c.execute('UPDATE tickets SET revoked=1 WHERE id=? AND used IS NULL',(o.get('id'),))
        elif o.get('action') in ('enable','disable'):
            c.execute("UPDATE accounts SET active=? WHERE id=? AND role!='admin'",(int(o['action']=='enable'),o.get('id')))
            c.execute("DELETE FROM sessions WHERE account_id=? AND account_id IN (SELECT id FROM accounts WHERE role!='admin')",(o.get('id'),))
        else:raise HTTPException(400,'未知操作')
    return {'ok':True}

@app.get(PREFIX+'/enrol')
async def roster(req:Request):
    u=who(req,['admin'])
    content="""<a href="/academy/admin">返回管理后台</a><section><h2>生成个人邀请码</h2><p>同组请使用完全一致的组名。每人一码，有效期 7 天。请单独发送，勿在群内公开。</p><form id="issue" class="row"><input id="grp" required maxlength="40" list="groups" placeholder="小组名称"><select id="role"><option value="student">学员</option><option value="leader">组长</option><option value="mentor">导师（可批改本组作业）</option></select><input aria-label="人数" id="count" type="number" min="1" max="50" value="1" required><button>生成邀请码</button></form><div id="result" hidden><p>完整邀请码仅显示一次，请先复制保存。发给学员时只需发送 TP- 开头的部分。</p><textarea id="codes" readonly rows="6"></textarea><button id="copy">复制全部</button>　<a href="/academy/enrol">已保存，刷新名单</a></div></section>"""
    with db() as c:
        rows=c.execute('SELECT t.*,a.login,a.name,a.active FROM tickets t LEFT JOIN accounts a ON t.used=a.id ORDER BY t.rowid DESC').fetchall()
    content+='<datalist id="groups">'+''.join('<option value="'+esc(g)+'">' for g in sorted(set(r['grp'] for r in rows)))+'</datalist><section class="scroll"><h2>邀请与账号管理</h2><table><tr><th>编号</th><th>组别</th><th>身份</th><th>姓名 / 账号</th><th>状态</th><th>操作</th></tr>'
    for r in rows:
        status=('正常' if r['active'] else '已停用') if r['used'] else '已撤销' if r['revoked'] else '已过期' if r['expires']<time.time() else '未注册'
        action={'正常':('disable','停用'),'已停用':('enable','启用'),'未注册':('revoke','撤销')}.get(status)
        btn=f'<button data-action="{action[0]}" data-id="{r["used"] or r["id"]}">{action[1]}</button>' if action else ''
        content+='<tr>'+''.join('<td>'+esc(v)+'</td>' for v in (r['id'],r['grp'],roles_cn[r['role']],(r['name'] or '')+' / '+(r['login'] or ''),status))+'<td>'+btn+'</td></tr>'
    return page('小组与邀请码',content+'</table></section>',u,script="""
    const el=id=>document.getElementById(id);
    el('issue').onsubmit=async e=>{e.preventDefault();let b=e.submitter;b.disabled=true;try{let r=await api('/api/enrol','POST',{action:'issue',grp:el('grp').value,role:el('role').value,count:Number(el('count').value)});el('codes').value=r.codes.join('\\n');el('result').hidden=false}catch(e){alert(e.message);b.disabled=false}};
    el('copy').onclick=async()=>{el('codes').select();try{await navigator.clipboard.writeText(el('codes').value);el('copy').textContent='已复制'}catch(e){alert('请手动复制选中的邀请码')}};
    document.querySelectorAll('[data-action]').forEach(b=>b.onclick=async()=>{if(confirm('确认'+b.textContent+'？'))try{await api('/api/enrol','POST',b.dataset);location.reload()}catch(e){alert(e.message)}});
    """)

@app.post(PREFIX+'/api/login')
async def login(req:Request):
    # Login CSRF: require JSON content type; cross-site simple forms cannot submit it.
    if not req.headers.get('content-type','').startswith('application/json'):raise HTTPException(415,'格式不正确')
    o=await body_json(req,8000);username=str(o.get('login','')).strip();password=str(o.get('password',''))
    if not username or not password or len(username)>80 or len(password)>256:raise HTTPException(400,'账号或密码错误')
    key=dig(username.casefold()+'|'+(req.client.host if req.client else ''))
    with db() as c:
        r=c.execute('SELECT * FROM login_throttle WHERE key=?',(key,)).fetchone()
        if r and time.time()-r['since']<900 and r['failures']>=8:raise HTTPException(429,'尝试次数过多，请稍后重试')
        u=c.execute('SELECT * FROM accounts WHERE login=? AND active=1',(username,)).fetchone()
        valid=pw_verify(password,u['password']) if u else pw_verify(password,'0'*32+'$'+'0'*64)
        if not valid or u is None:
            since=r['since'] if r and time.time()-r['since']<900 else time.time();count=r['failures']+1 if r and since==r['since'] else 1
            c.execute('INSERT OR REPLACE INTO login_throttle VALUES(?,?,?)',(key,count,since));c.commit();raise HTTPException(401,'账号或密码错误')
        c.execute('DELETE FROM login_throttle WHERE key=?',(key,))
        return session(c,u)
@app.post(PREFIX+'/api/logout')
async def logout(req:Request):
    u=who(req);csrf(req,u)
    with db() as c:c.execute('DELETE FROM sessions WHERE token_hash=?',(dig(req.cookies[COOKIE]),))
    r=JSONResponse({'ok':True});r.delete_cookie(COOKIE,path=PREFIX+'/');return r

@app.get(PREFIX+'/student')
async def student_page(req:Request):
    u=who(req,['student','leader'])
    with db() as c:
        d=draft(c,u['id']);p=staff_packet(c,u)
        peer_receipts=[dict(r) for r in c.execute("SELECT id,target FROM discussions WHERE week=? AND account_id=? AND kind='review' ORDER BY id",(WEEK,u['id']))]
    # Restore browser draft, but only server records establish submitted status; mentor replies come from DB.
    s=d['state']
    if s:s['replies']=p['state']['replies']
    cfg={'prefix':PREFIX,'user':public_user(u),'csrf':u['csrf'],'revision':d['revision'],'state':s,'peerReceipts':peer_receipts,'receipts':p['receipts'],'replies':p['state']['replies']}
    source=bundle['student.html'];source=source.replace('<script>','<script>window.ONLINE='+safejson(cfg)+';</script><script src="'+PREFIX+'/asset/online.js"></script><script>',1)
    source=source.replace("function storageRead(k){try{return JSON.parse(localStorage.getItem(k)||'null')}catch(e){return null}}","function storageRead(k){return ONLINE.state||null}")
    source=source.replace("function storageWrite(k,v){try{localStorage.setItem(k,JSON.stringify(v));$('saveStatus').textContent='已保存至当前浏览器'}catch(e){$('saveStatus').textContent='无法本地保存，请立即导出'}}","function storageWrite(k,v){window.cloudQueue(v)}")
    source=source.replace('</body>','<script src="'+PREFIX+'/asset/student.js"></script></body>')
    return HTMLResponse(source,headers={'Cache-Control':'private, no-store'})
@app.get(PREFIX+'/book')
async def book(req:Request):
    who(req);return HTMLResponse(bundle['book.html'])
@app.get(PREFIX+'/asset/{name}')
async def asset(req:Request,name:str):
    who(req)
    if name not in ['online.js','student.js','staff.js']:raise HTTPException(404)
    from fastapi.responses import Response
    return Response(bundle[name],media_type='application/javascript',headers={'Cache-Control':'private, no-store'})

@app.post(PREFIX+'/api/save')
async def save_draft(req:Request):
    u=who(req,['student','leader']);csrf(req,u);o=await body_json(req);s=check_state(o.get('state'),u)
    with db() as c:
        c.execute('BEGIN IMMEDIATE');d=draft(c,u['id'])
        if o.get('revision')!=d['revision']:raise HTTPException(409,'另一设备已更新记录。请保存当前备份后重新加载。')
        rev=d['revision']+1;at=now();c.execute('INSERT OR REPLACE INTO drafts VALUES(?,?,?,?,?)',(u['id'],WEEK,rev,enc(s),at))
    return {'revision':rev,'updated':at}

@app.post(PREFIX+'/api/submit')
async def submit(req:Request):
    u=who(req,['student','leader']);csrf(req,u);o=await body_json(req,5000);category=o.get('category');k=o.get('subject','')
    with db() as c:
        c.execute('BEGIN IMMEDIATE');d=draft(c,u['id']);s=d['state']
        if not s or o.get('revision')!=d['revision']:raise HTTPException(409,'请先完成云端保存，再提交')
        f=s['fields']
        if category=='assignment':
            if k not in CODES:raise HTTPException(400,'学科不存在')
            a=assignment_from_fields(f,k)
            if not all(r['done'] for r in a):raise HTTPException(400,'本章12题须全部完成')
            for q,r in zip(BANK[k]['qs'],a):
                if q['kind']=='mc' and r['values'][0] not in [str(i) for i in range(len(q['opts']))]:raise HTTPException(400,'选择题答案无效')
                if q['kind']=='match' and any(x not in q['opts'] for x in r['values']):raise HTTPException(400,'配对题答案无效')
                if q['kind']=='order' and sorted(r['values'])!=sorted(str(i+1) for i in range(len(q['items']))):raise HTTPException(400,'排序题须使用不同序号')
            payload={'score':sum(r['ok'] is True for r in a),'total':11,'answers':a}
        elif category=='recap':
            if k not in CODES or not all(read_value(f,x+'-'+k) for x in ['rec-pre','rec-post','rec-mark']) or not f.get('rec-oral-'+k):raise HTTPException(400,'请完成本章研讨准备、记录与复述')
            try: rounds=json.loads(f.get('v6-history-'+k,'[]'))
            except (ValueError,TypeError): rounds=[]
            if not isinstance(rounds,list) or not any(isinstance(x,dict) and x.get('total')==6 and isinstance(x.get('answers'),list) and len(x['answers'])==6 for x in rounds):raise HTTPException(400,'请先完成一轮六空关键词自测并核对。')
            payload={x:f.get(x+'-'+k) for x in ['rec-pre','rec-post','rec-oral','v6-history']}
        elif category=='review':
            k='';needed=['hours','state','selfPrep','selfUnderstand','selfGroup','selfWork','selfTime','gain','gap','nextPlan']
            try: weekly_hours=float(read_value(f,'hours'))
            except ValueError: raise HTTPException(400,'请填写学习时长')
            if not 0<=weekly_hours<=168: raise HTTPException(400,'学习时长应在 0 至 168 小时之间')
            if not s.get('review') or any(not read_value(f,x) and f.get(x)!=0 for x in needed):raise HTTPException(400,'请完成每周自评报告')
            for day in ['tue','thu','sat','sun']:
                att=read_value(f,'att-'+day)
                if not att or (att!='正常出席' and not att.startswith('尚未举行') and not read_value(f,'reason-'+day)):raise HTTPException(400,'出勤状态或原因未填')
            payload={x:f.get(x) for x in needed+[v+d for d in ['tue','thu','sat','sun'] for v in ['att-','reason-','makeup-']]+['support']}
        elif category=='archive':
            k='';payload={'revision':d['revision'],'snapshot':s}
        else:raise HTTPException(400,'未知提交类型')
        r=insert_submission(c,u,category,k,payload)
    return {'receipt':r,'data':payload if category!='archive' else {},'score':payload.get('score'),'total':payload.get('total')}

@app.get(PREFIX+'/api/feedback')
async def feedback(req:Request):
    u=who(req,['student','leader'])
    with db() as c:p=staff_packet(c,u)
    return {'replies':p['state']['replies'],'receipts':[{k:r[k] for k in ['id','category','subject','time','late']} for r in p['receipts']]}

@app.get(PREFIX+'/api/students')
async def students(req:Request):
    u=who(req,['admin','mentor'])
    with db() as c:
        rows=c.execute("SELECT * FROM accounts WHERE active=1 AND role IN ('student','leader') ORDER BY grp,name").fetchall();p=[staff_packet(c,r,viewer=u) for r in rows if can_staff(u,r)]
    return {'students':p}

@app.get(PREFIX+'/admin')
async def admin(req:Request):
    u=who(req,['admin','mentor'])
    content='<div class="row"><a href="'+PREFIX+'/staff">教师工作台</a><a href="'+PREFIX+'/discussion">学术研讨区</a><button id="reload">刷新</button></div><p class="muted">客观题成绩以正式提交时的服务器记录为准；出勤为学员自报，非会议软件自动签到。只显示有权限的学员。</p><section><div id="stats" class="grid"></div></section><section class="scroll"><table><thead><tr><th>学员 / 小组</th><th>本周作业</th><th>客观题</th><th>自评报告</th><th>最近保存</th><th>学业记录</th></tr></thead><tbody id="roster"></tbody></table><p id="msg" class="err"></p></section><section><h2>账号管理</h2><p>本地接入测试版使用命令行开设账号。正式接入时以原平台统一身份为准，不自动迁移或覆盖密码。</p></section>'
    js='''const E=s=>String(s??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));async function refresh(){try{let {students}=await api('/api/students');let completed=0,review=0,counts=0;let rows=students.map(s=>{let last={};for(let r of s.receipts)if(r.category==='assignment')last[r.subject]=r;let a=Object.values(last),n=a.length,score=a.reduce((v,r)=>v+r.data.score,0);counts+=n;completed+=n===6;let rv=s.receipts.some(r=>r.category==='review');review+=rv;return `<tr><td>${E(s.name)} / ${E(s.groupName)}</td><td>${n}/6章${a.some(x=>x.late)?' · 有迟交':''}</td><td>${n?score+'/'+n*11:'待提交'}</td><td>${rv?'已提交':'待提交'}</td><td>${E(s.exported||'未学习')}</td><td><a href="${cfg.prefix}/record/${encodeURIComponent(s.id)}">查看</a></td></tr>`});document.getElementById('roster').innerHTML=rows.join('')||'<tr><td colspan="6">暂无学员</td></tr>';document.getElementById('stats').innerHTML=`<div>学员<div class="metric">${students.length}</div></div><div>六科全部提交<div class="metric">${completed}</div></div><div>已提交章节<div class="metric">${counts}</div></div><div>自评报告<div class="metric">${review}</div></div>`;document.getElementById('msg').textContent=''}catch(e){document.getElementById('msg').textContent=e.message}}document.getElementById('reload').onclick=refresh;refresh();'''
    if u['role']=='admin':content='<section><a href="/academy/enrol">小组与邀请码 · 账号管理</a>　<a href="/emergence-admin">温故知新历史评价</a></section>'+content
    return page('第一周 · 教培管理后台',content,u,js)

@app.get(PREFIX+'/record/{uid}')
async def record(req:Request,uid:str):
    u=who(req,['admin','mentor'])
    with db() as c:
        t=c.execute('SELECT * FROM accounts WHERE id=? AND role IN (\'student\',\'leader\')',(uid,)).fetchone()
        if not t or not can_staff(u,t):raise HTTPException(403,'无访问权限')
        p=staff_packet(c,t,viewer=u)
        mine=c.execute('SELECT body FROM judgement WHERE assessor=? AND week=? AND target=?',(u['id'],WEEK,uid)).fetchone()
        evaluations=c.execute('SELECT g.body,g.created,a.name FROM group_eval g JOIN accounts a ON g.assessor_id=a.id WHERE g.student_id=? AND g.week=? ORDER BY g.id',(uid,WEEK)).fetchall() if mine else []
    f=p['state']['fields'];rr=p['receipts'];out=f'<p><a href="{PREFIX}/admin">返回管理后台</a></p><section><h2>本周作业提交记录</h2>'
    for k in CODES:
        a=[r for r in rr if r['category']=='assignment' and r['subject']==k]
        out+=f'<details><summary>{NAMES[k]} · '+(f'{a[-1]["data"]["score"]}/11 · {len(a)}次提交' if a else '待提交')+'</summary>'
        for r in reversed(a):
            out+=f'<h3>提交编号 {r["id"]} · {esc(r["time"])}'+(' · 迟交' if r['late'] else '')+'</h3>'
            for i,(q,v) in enumerate(zip(BANK[k]['qs'],r['data']['answers'])):
                vs=v['values'];answer=q.get('opts',[])[int(vs[0])] if q['kind']=='mc' and vs[0].isdigit() and int(vs[0])<len(q['opts']) else ' / '.join(vs);out+=f'<p><b>{i+1}. {esc(q["q"])}</b><br>{esc(answer)} · '+('待导师复核' if v['ok'] is None else '正确' if v['ok'] else '错误')+'</p>'
        out+='</details>'
    out+='</section><section><h2>出勤与每周自评</h2><p>周二、周四、周六、周日均为必修；以下为自报记录。</p>'
    for day,name in [('tue','周二'),('thu','周四'),('sat','周六'),('sun','周日')]:out+=f'<p>{name}：{esc(f.get("att-"+day,"未填写"))}　{esc(f.get("reason-"+day,""))}</p>'
    for r in [r for r in rr if r['category']=='review'][-1:]:out+='<pre>'+esc(enc(r['data']))+'</pre>'
    out+='</section><section><h2>组长参与度评价</h2>'
    for ev in evaluations:
        e=json.loads(ev['body']);out+=f'<p>{esc(ev["name"])} · {sum(e["scores"])}/8 · {esc(ev["created"])}<br>{esc(e["evidence"])}</p>'
    if not mine:
        out+='<p>提交独立教学评价后，可查看组长的参与度记录。两者分别保存。</p><label>教师独立评价</label><textarea id="judgement"></textarea><button id="judge">确认提交并锁定</button>'
    else:
        if not evaluations:out+='<p>尚未提交组长评价。</p>'
        out+='<h3>我的独立评价</h3><pre>'+esc(mine['body'])+'</pre>'
        if u['role']=='admin':
            with db() as c:
                for item in c.execute("SELECT a.name,j.body FROM judgement j JOIN accounts a ON j.assessor=a.id WHERE j.week=? AND j.target=? AND j.assessor!=?",(WEEK,uid,u['id'])):
                    out+='<h3>'+esc(item['name'])+'</h3><pre>'+esc(item['body'])+'</pre>'

    out+='</section><section><h2>随机自测、知识回顾及导师留言</h2>'
    for k in CODES:
        try:h=json.loads(f.get('v6-history-'+k,'[]') or '[]');h=h if isinstance(h,list) else []
        except Exception:h=[]
        recaps=[r for r in rr if r['category']=='recap' and r['subject']==k]
        status=f'已提交 {len(recaps)} 次' if recaps else '待提交'
        out+=f'<details><summary>{NAMES[k]} · 自测 {len(h)} 次（个人练习） · 研讨{status}</summary>'
        for r in reversed(recaps):
            data=r['data']
            at=datetime.fromisoformat(r['time']).astimezone(ZoneInfo('Asia/Shanghai'))
            oral='已确认完成' if data.get('rec-oral') else '未确认'
            out+=f'<h3>研讨回执 {r["id"]} · {at:%Y-%m-%d %H:%M}（北京时间）</h3>'
            out+=f'<b>研讨前的独立观点</b><pre>{esc(data.get("rec-pre"))}</pre>'
            out+=f'<b>研讨结果与个人修订</b><pre>{esc(data.get("rec-post"))}</pre>'
            out+=f'<p>口头复述（学员自报） · {oral}</p>'
        out+='</details>' 
    for m in p['state'].get('messages',[]):
        if isinstance(m,dict):out+=f'<p><b>{esc(m.get("subject"))}</b> · {esc(m.get("time"))}<br>{esc(m.get("text"))}</p>'
    out+='<h3>导师回复</h3>'+''.join('<p>'+esc(r.get('feedback'))+'<br>后续任务：'+esc(r.get('action'))+'</p>' for r in p['state']['replies'])+'<form id="reply"><label>知识点反馈</label><textarea id="feedback" required></textarea><label>定向补学及后续任务</label><textarea id="action" required></textarea><p><button>发送导师反馈</button></p><p id="msg"></p></form></section>'
    return page(t['name']+' · 学业档案',out,u,script=f'''if(document.getElementById('judge'))document.getElementById('judge').onclick=async()=>{{try{{await api('/api/judge','POST',{{studentId:{safejson(uid)},body:document.getElementById('judgement').value}});location.reload()}}catch(e){{alert(e.message)}}}};document.getElementById('reply').onsubmit=async e=>{{e.preventDefault();try{{await api('/api/reply','POST',{{studentId:{safejson(uid)},feedback:document.getElementById('feedback').value,action:document.getElementById('action').value}});document.getElementById('msg').textContent='服务器已保存并发送';document.getElementById('feedback').value='';document.getElementById('action').value='';}}catch(e){{document.getElementById('msg').textContent=e.message}}}};''')

@app.post(PREFIX+'/api/reply')
async def reply(req:Request):
    u=who(req,['admin','mentor']);csrf(req,u);o=await body_json(req,100000);f=str(o.get('feedback','')).strip();a=str(o.get('action','')).strip()
    if not f or not a or len(f)>20000 or len(a)>10000:raise HTTPException(400,'请填写具体反馈及后续任务')
    with db() as c:
        t=c.execute("SELECT * FROM accounts WHERE id=? AND role IN ('student','leader')",(o.get('studentId'),)).fetchone()
        if not t or not can_staff(u,t):raise HTTPException(403,'无访问权限')
        r={'type':'3HFIT_W01_MENTOR_REPLY','id':secrets.token_hex(12),'name':t['name'],'groupName':t['grp'],'mentor':u['name'],'messageId':str(o.get('messageId',''))[:100],'time':now(),'feedback':f,'action':a}
        c.execute('INSERT INTO replies VALUES(?,?,?,?,?,?)',(r['id'],t['id'],u['id'],WEEK,enc(r),r['time']))
    return {'reply':r}

@app.get(PREFIX+'/staff')
async def staff(req:Request):
    u=who(req,['admin','mentor']);cfg={'prefix':PREFIX,'user':public_user(u),'csrf':u['csrf']}
    source=bundle['staff.html'];source=source.replace('<script>','<script>window.ONLINE='+safejson(cfg)+';</script><script>',1).replace('</body>','<script src="'+PREFIX+'/asset/staff.js"></script></body>')
    # Separate local cache per authenticated account; remove cached student records on each reload.
    source=source.replace("const KEY='3hfit-w01-v2-staff'","const KEY='3hfit-w01-online-staff-'+ONLINE.user.id")
    source=source.replace("let current='';","let current='';st.students=[];st.replies=[];",1)
    return HTMLResponse(source,headers={'Cache-Control':'private, no-store'})

@app.get(PREFIX+'/discussion')
async def discussion(req:Request):
    u=who(req);back='/admin' if u['role'] in ['admin','mentor'] else '/student'
    roles=u['role'];options='<option value="group">组内讨论</option><option value="review">跨组评价</option>' if roles in ['student','leader'] else '<option value="response">导师公开回应</option>'
    if roles=='leader':options+='<option value="minutes">本组公开研讨成果</option><option value="response">本组公开回应</option>'
    targets=''
    if eligible(u):
        with db() as c:
            groups=c.execute("SELECT DISTINCT grp FROM accounts WHERE active=1 AND role IN ('student','leader') AND grp<>? ORDER BY grp",(u['grp'],)).fetchall()
            done={r['target'] for r in c.execute("SELECT target FROM discussions WHERE week=? AND account_id=? AND kind='review'",(WEEK,u['id']))}
        for g in groups:
            name=g['grp']
            label=esc(name)+('（已提交）' if name in done else '')
            disabled=' disabled' if name in done else ''
            targets+=f'<option value="{esc(name)}"{disabled}>{label}</option>'
    content=f'''<p><a href="{PREFIX}{back}">返回工作台</a></p>
    <section><h2>本周六科研讨</h2>
    <p>周三先独立阅读案例，写下自己的判断和理由。周四每人先陈述，再围绕依据和分歧展开讨论。课后回到学员工作台的“内容回顾与小组研讨”，逐科提交准备记录、讨论后的修订及口头复述确认。</p>
    <p class="muted">本页的发言和跨组评价单独保存。个人研讨记录与每科作业需要分别提交。</p>'''
    for k in CODES:
        unit=BANK[k]
        questions=''.join(f'<li>{esc(q)}</li>' for q in unit['discussion'])
        content+=f'''<details style="padding:12px 0;border-top:1px solid #ddd">
        <summary style="cursor:pointer"><b>{NAMES[k]}</b> · {esc(unit['title'])}</summary>
        <p>{esc(unit['case'])}</p><ol>{questions}</ol><p><b>研讨成果　</b>{esc(unit['output'])}</p></details>'''
    content+=f'''</section><section><h2>讨论与独立评价</h2>
    <p>组内讨论限本组和授权教学人员查看。公开纪要和回应面向教培全体成员，请勿列出个人评价、出勤原因或成绩。</p>
    <p>跨组评价请独立填写，仅评价人和管理员可查看。每人对同一小组本周只能提交一次，提交后锁定。</p>
    <form id="post"><label for="kind">发表类型</label><select id="kind">{options}</select>
    <div id="reviewTarget" hidden><label for="target">受评小组</label>
    <select id="target" disabled><option value="">请选择其他小组</option>{targets}</select>
    <p><a href="{PREFIX}/student">返回个人工作台</a>，建议在“跨组学术评价”提交四项评分及三段评语。两处共用同一条记录，请勿重复提交。</p></div>
    <p id="scope" aria-live="polite"></p><label for="text">内容</label>
    <textarea id="text" rows="6" required maxlength="15000"></textarea>
    <p><button id="send">提交讨论</button></p><p id="msg" role="status"></p></form></section>
    <section><div class="row"><h2>讨论记录</h2><button id="reload">刷新</button></div>
    <div id="items"></div><details id="private" hidden><summary>跨组评价（私密，请勿投屏）</summary>
    <div id="reviews"></div></details></section>'''
    js='''const el=id=>document.getElementById(id);
    const labels={group:'组内讨论',review:'跨组评价',minutes:'本组公开研讨成果',response:'公开回应'};
    const hints={
        group:'仅本组及授权教学人员可见。请标明学科，说明自己的判断及依据。',
        review:'推荐在学员工作台的“跨组学术评价”页逐项填写。在此直接提交时，请写明四项评分、优点、待澄清处与可核查的问题。仅本人和管理员可见，提交后锁定。',
        minutes:'教培全体成员可见。请按学科整理小组结论、依据、分歧和未解决的问题。',
        response:'教培全体成员可见。请围绕公开的学术问题回应，不要引用私密评价。'
    };
    function showScope(){
        const k=el('kind').value, review=k==='review', target=el('target');
        el('reviewTarget').hidden=!review; target.disabled=!review; target.required=review;
        const noGroups=review && !Array.from(target.options).some(o=>o.value&&!o.disabled);
        el('scope').textContent=noGroups?'目前没有可评价的其他小组，已有评价请在下方私密记录中查看。':hints[k];
        el('send').textContent=review?'提交并锁定跨组评价':'发表'+labels[k];
        el('send').disabled=noGroups;
    }
    const drafts={};let lastKind=el('kind').value;
    el('kind').onchange=()=>{
        drafts[lastKind]=el('text').value;lastKind=el('kind').value;
        el('text').value=drafts[lastKind]||'';el('msg').textContent='';showScope();
    };
    function entry(x){
        const article=document.createElement('article');article.style.cssText='border-top:1px solid #ddd;padding:12px 0;overflow-wrap:anywhere';
        const h=document.createElement('b');h.textContent=x.name+' / '+x.grp+' · '+labels[x.kind]+(x.target?' → '+x.target:'');
        const dt=document.createElement('div');dt.className='muted';
        dt.textContent=new Date(x.created).toLocaleString('zh-CN',{timeZone:'Asia/Shanghai'})+'（北京时间）';
        const p=document.createElement('p');p.style.whiteSpace='pre-wrap';p.textContent=x.body;
        article.append(h,dt,p);return article;
    }
    async function refresh(){
        try{
            const {items}=await api('/api/discussions');
            const feed=items.filter(x=>x.kind!=='review'), reviews=items.filter(x=>x.kind==='review');
            el('items').replaceChildren(...feed.map(entry));
            if(!feed.length)el('items').textContent='暂无讨论。';
            el('reviews').replaceChildren(...reviews.map(entry));el('private').hidden=!reviews.length;
        }catch(e){el('items').textContent='读取失败，请刷新。'+e.message}
    }
    el('reload').onclick=refresh;
    el('post').onsubmit=async e=>{
        e.preventDefault();
        const kind=el('kind').value, target=kind==='review'?el('target').value:'', text=el('text').value.trim();
        if(!text){el('msg').textContent='请先填写内容。';return}
        if(kind==='review'&&!confirm('确认对 '+target+' 提交独立评价？仅本人和管理员可见，提交后锁定。'))return;
        el('send').disabled=true;el('kind').disabled=true;el('target').disabled=true;el('text').readOnly=true;
        try{
            const r=await api('/api/discussions','POST',{kind,target,text});
            el('msg').textContent=labels[kind]+'已保存 · 编号 '+r.id;
            drafts[kind]='';el('text').value='';
            if(kind==='review'){
                const opt=el('target').selectedOptions[0];opt.disabled=true;opt.textContent=target+'（已提交）';
                el('target').value='';
            }
            await refresh();
        }catch(e){el('msg').textContent=e.message}
        finally{el('kind').disabled=false;el('text').readOnly=false;showScope()}
    };showScope();refresh();'''
    return page('小组讨论与跨组学术评价',content,u,js)
@app.get(PREFIX+'/api/discussions')
async def discussion_list(req:Request):
    u=who(req)
    with db() as c:
        rows=c.execute("""SELECT d.*,a.name FROM discussions d JOIN accounts a ON d.account_id=a.id
            WHERE d.week=? AND (?='admin' OR d.kind IN ('minutes','response')
            OR (d.kind='group' AND d.grp=?) OR (d.kind='review' AND d.account_id=?))
            ORDER BY d.id DESC LIMIT 500""",(WEEK,u['role'],u['grp'],u['id'])).fetchall()
    return {'items':[dict(r) for r in rows]}
@app.post(PREFIX+'/api/discussions')
async def discussion_post(req:Request):
    u=who(req);csrf(req,u);o=await body_json(req,50000);kind=o.get('kind');text=str(o.get('text','')).strip();target=str(o.get('target','')).strip()
    allowed={'student':['group','review'],'leader':['group','review','minutes','response'],'mentor':['response'],'admin':['response']}[u['role']]
    if kind not in allowed:raise HTTPException(403,'无发布权限')
    if kind!='review':target=''
    if not text or len(text)>15000 or len(target)>150 or (kind=='review' and (not target or target==u['grp'])):raise HTTPException(400,'请填写研讨内容及有效受评小组')
    with db() as c:
        c.execute("BEGIN IMMEDIATE")
        if kind=='review' and c.execute("SELECT 1 FROM discussions WHERE account_id=? AND week=? AND kind='review' AND target=?",(u['id'],WEEK,target)).fetchone():raise HTTPException(409,'你对该组的评价已经提交并锁定，请查看本人记录')
        if kind=='review' and not c.execute("SELECT 1 FROM accounts WHERE grp=? AND role IN ('student','leader') AND active=1",(target,)).fetchone():raise HTTPException(400,'受评小组不存在')
        r=c.execute('INSERT INTO discussions(week,account_id,grp,kind,target,body,created) VALUES(?,?,?,?,?,?,?)',(WEEK,u['id'],u['grp'],kind,target,text,now()))
    return {'ok':True,'id':r.lastrowid}

@app.get(PREFIX+'/group')
async def group(req:Request):
    u=who(req,['leader']);content=f'<p><a href="{PREFIX}/student">返回学习中心</a>　<a href="{PREFIX}/discussion">发布研讨成果</a></p><section><h2>本组成员参与评价</h2><p>仅记录本组参与行为，不向组长公开个人私密自评或成绩。</p><form id="form"><label>组员</label><select id="member"></select><div id="criteria"></div><label>实际行为依据</label><textarea id="evidence" required></textarea><p><button>提交评价</button></p><p id="msg"></p></form></section>'
    js='''const labels=['学习准备','观点表达','提问回应','修订与贡献'];document.getElementById('criteria').innerHTML=labels.map((s,i)=>`<label>${s}</label><select id="c${i}"><option value="0">0 未完成</option><option value="1">1 部分完成</option><option value="2">2 完成</option></select>`).join('');api('/api/group').then(j=>{let s=document.getElementById('member');j.members.forEach(x=>s.add(new Option(x.name,x.id)))}).catch(e=>document.getElementById('msg').textContent=e.message);document.getElementById('form').onsubmit=async e=>{e.preventDefault();try{await api('/api/group','POST',{studentId:document.getElementById('member').value,scores:labels.map((_,i)=>Number(document.getElementById('c'+i).value)),evidence:document.getElementById('evidence').value});document.getElementById('msg').textContent='服务器已保存参与度评价'}catch(e){document.getElementById('msg').textContent=e.message}};'''
    return page('小组长工作区',content,u,js)
@app.get(PREFIX+'/api/group')
async def group_members(req:Request):
    u=who(req,['leader'])
    with db() as c:rows=c.execute("SELECT id,name FROM accounts WHERE grp=? AND role IN ('student','leader') AND active=1 AND id<>?",(u['grp'],u['id'])).fetchall()
    return {'members':[dict(r) for r in rows]}
@app.post(PREFIX+'/api/group')
async def group_evaluate(req:Request):
    u=who(req,['leader']);csrf(req,u);o=await body_json(req,20000);sc=o.get('scores');ev=str(o.get('evidence','')).strip()
    if not isinstance(sc,list) or len(sc)!=4 or any(type(x)!=int or x not in [0,1,2] for x in sc) or not ev or len(ev)>6000:raise HTTPException(400,'评分或依据不完整')
    with db() as c:
        r=c.execute("SELECT id FROM accounts WHERE grp=? AND id=? AND role IN ('student','leader') AND active=1 AND id<>?",(u['grp'],o.get('studentId'),u['id'])).fetchone()
        if not r:raise HTTPException(403,'仅可评价本组其他成员')
        c.execute('BEGIN IMMEDIATE')
        if c.execute("SELECT 1 FROM group_eval WHERE week=? AND assessor_id=? AND student_id=?",(WEEK,u['id'],r['id'])).fetchone():raise HTTPException(409,'评价已锁定')
        c.execute('INSERT INTO group_eval(week,student_id,assessor_id,body,created) VALUES(?,?,?,?,?)',(WEEK,r['id'],u['id'],enc({'scores':sc,'evidence':ev}),now()))
    return {'ok':True}


@app.post(PREFIX+'/api/judge')
async def judge(req:Request):
    u=who(req,['admin','mentor']);csrf(req,u);o=await body_json(req,40000);v=str(o.get('body','')).strip()
    if not v or len(v)>8000:raise HTTPException(400,'请填写评价依据')
    with db() as c:
        t=c.execute("SELECT * FROM accounts WHERE id=? AND role IN ('student','leader')",(o.get('studentId'),)).fetchone()
        if not t or not can_staff(u,t):raise HTTPException(403,'无访问权限')
        if not c.execute("INSERT OR IGNORE INTO judgement VALUES(?,?,?,?,?)",(WEEK,u['id'],t['id'],v,now())).rowcount:raise HTTPException(409,'评价已锁定')
    return {'ok':True}

@app.get(PREFIX+'/health')
async def health():return {'status':'ok','week':WEEK}
