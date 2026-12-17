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
READING_HEAD = r"""
<style id="academy-reading">
@media print{#academyModes{display:none!important}}
@media screen{
html{scroll-padding-top:54px}
body #academyModes{display:block;position:sticky;top:0;z-index:9999;isolation:isolate}
body .shell .side{top:48px;height:calc(100vh - 48px)}
@media(max-width:800px){body .shell .side{height:auto;max-height:calc(100vh - 48px)}}
html[data-reading=night]{color-scheme:dark;--rb:#151a20;--rp:#1d242c;--rs:#27323d;--rt:#dce3ea;--rm:#b4c1ce;--rl:#485561;--ra:#91d7c7;--rx:#15302c;--rg:#95dcb2;--rr:#ffaba3;--rw:#efcb88}
html[data-reading=warm]{color-scheme:light;--rb:#efe4cd;--rp:#f9efd9;--rs:#ebdfc3;--rt:#392e24;--rm:#6b5946;--rl:#bfad8e;--ra:#235e52;--rx:#fff8e5;--rg:#276240;--rr:#982f28;--rw:#764506}
html[data-reading=day]{color-scheme:light}
html[data-reading]:not([data-reading=day]){background:var(--rb);--ink:var(--rt);--paper:var(--rp);--bg:var(--rb);--muted:var(--rm);--line:var(--rl);--blue:var(--ra);--ok:var(--rg);--bad:var(--rr)}
html[data-reading]:not([data-reading=day]) body{background:var(--rb)!important;color:var(--rt)!important}
html[data-reading]:not([data-reading=day]) body :where(div,main,aside,section,article,header,footer,nav,form,details,summary,fieldset,h1,h2,h3,h4,h5,h6,table,tr,th,td,caption,ul,ol,li,p,span,small,strong,b,i,em,label,a,pre,code,blockquote,figure,figcaption,dl,dd,dt,button,input,textarea,select,option,time,mark){
 color:var(--rt)!important;background:transparent!important;border-color:var(--rl)!important;box-shadow:none!important}
html[data-reading]:not([data-reading=day]) body :is(.side,.panel,.tile,.lesson,.reader,.topbar,.v5week,.card,section,article,.stickybar,.knowledgeCard,.readPassage,.question,.gquestion,.tpnotice,.v6passage,details,form,table,.hero,.assignment,header,footer,fieldset,pre){background:var(--rp)!important}
html[data-reading]:not([data-reading=day]) body :is(button,textarea,input,select,option,th,summary,.note,.casebox,.guideCase,.modelAnswer,.formula,.tag,.pill,.info,.tptrial,.feedback,.progress,.v6exercise,tr:nth-child(even),blockquote){background:var(--rs)!important;accent-color:var(--ra)}
html[data-reading]:not([data-reading=day]) body :is(.muted,.eyebrow,.ref,small,figcaption,.navlabel,.num){color:var(--rm)!important}
html[data-reading]:not([data-reading=day]) body :is(a,a *,button:hover,.metric,.arrowlink,.v5link){color:var(--ra)!important}
html[data-reading]:not([data-reading=day]) body :is(button.primary,button.active,.active button.active,.progress>*,button[aria-selected=true],mark){background:var(--ra)!important;color:var(--rx)!important}
html[data-reading]:not([data-reading=day]) body :is(button.primary,button.active,mark) *{color:var(--rx)!important}
html[data-reading]:not([data-reading=day]) body :is(.correct,.good,.correct small,.correct input,.correct select){color:var(--rg)!important;border-color:var(--rg)!important}
html[data-reading]:not([data-reading=day]) body :is(.incorrect,.bad,.err,.incorrect small,.incorrect input,.incorrect select){color:var(--rr)!important;border-color:var(--rr)!important}
html[data-reading]:not([data-reading=day]) body :is(.warn,.deadline,.required){color:var(--rw)!important}
html[data-reading]:not([data-reading=day]) body :is(input,textarea)::placeholder{color:var(--rm)!important;opacity:1}
html[data-reading]:not([data-reading=day]) body img{background:#f6f4ee;border-radius:4px}
html[data-reading=night] body img{filter:brightness(.82)}
html[data-reading]:not([data-reading=day]) body :focus-visible{outline:2px solid var(--ra)!important}
}
</style>
<script>
(()=>{
const key='3hfit.academy.reading.v1',root=document.documentElement,
 modes={auto:'跟随系统',day:'日间',warm:'暖色',night:'深夜'},
 mq=window.matchMedia('(prefers-color-scheme: dark)');
let mode='auto',buttons=[];
function apply(v){
 mode=Object.prototype.hasOwnProperty.call(modes,v)?v:'auto';
 root.dataset.reading=mode==='auto'?(mq.matches?'night':'day'):mode;
 buttons.forEach(b=>b.setAttribute('aria-pressed',String(b.dataset.mode===mode)));
}
function load(){try{apply(localStorage.getItem(key))}catch{apply(mode)}}
load();
if(mq.addEventListener)mq.addEventListener('change',()=>apply(mode));else if(mq.addListener)mq.addListener(()=>apply(mode));
window.addEventListener('storage',e=>{if(e.key===key)apply(e.newValue)});
window.addEventListener('pageshow',e=>{if(e.persisted)load()});
document.addEventListener('DOMContentLoaded',()=>{
 const host=document.createElement('div');host.id='academyModes';
 const sh=host.attachShadow({mode:'open'});
 sh.innerHTML='<style>*{box-sizing:border-box}div{display:flex;justify-content:center;align-items:center;gap:3px;background:var(--rp,#fff);padding:5px 3px;border-bottom:1px solid var(--rl,#d9dee2);font:14px/1.3 system-ui,sans-serif;color:var(--rt,#253949)}span{margin-right:10px}button{font:inherit;font-weight:500;white-space:nowrap;cursor:pointer;background:transparent;color:inherit;border:0;border-radius:7px;padding:0 12px;min-height:37px}button[aria-pressed=true]{background:var(--ra,#184c4a);color:var(--rx,#fff);font-weight:bold}button:focus-visible{outline:2px solid var(--ra,#165b57)}@media(max-width:430px){button{padding:0 8px}span{margin-right:2px}}@media(max-width:355px){span{display:none}}</style><div role="group" aria-label="阅读模式"><span>阅读模式</span></div>';
 for(const [id,title] of Object.entries(modes)){
 const b=document.createElement('button');b.type='button';b.textContent=title;b.dataset.mode=id;
 b.onclick=e=>{e.stopPropagation();apply(id);try{localStorage.setItem(key,id)}catch{}};
 buttons.push(b);sh.querySelector('div').appendChild(b);
 }
 apply(mode);document.body.prepend(host);
},{once:true});
})();
</script>
"""
def reading_page(source):
    return source.replace('</head>',READING_HEAD+'</head>',1)

def page(title,content,u=None,script=''):
    nav=f'<a href="{PREFIX}/">3HFIT 教培中心</a><span>{esc(u["name"])} · {esc(u["grp"])}</span><button id="logout">退出教培</button>' if u else '<span>3HFIT 教培中心</span>'
    cfg=f'<script>window.cfg={safejson({"prefix":PREFIX,"csrf":u["csrf"] if u else ""})};async function api(path,method="GET",data){{let r=await fetch(cfg.prefix+path,{{method,credentials:"same-origin",headers:{{"Content-Type":"application/json","X-CSRF-Token":cfg.csrf}},body:data===undefined?undefined:JSON.stringify(data)}});let j=await r.json();if(!r.ok)throw Error(j.detail||"操作失败");return j;}}document.getElementById("logout")?.addEventListener("click",async()=>{{try{{await api("/api/logout","POST",{{}});location.href=cfg.prefix+"/"}}catch(e){{alert(e.message)}}}});</script>'
    return HTMLResponse(f'<!doctype html><html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>{esc(title)}</title><style>html{{color-scheme:light}}*{{box-sizing:border-box}}body{{margin:0;background:#f4f4f2;font:15px/1.7 system-ui,-apple-system,"PingFang SC",sans-serif;color:#202020}}header{{display:flex;gap:18px;align-items:center;justify-content:space-between;background:#fff;padding:15px max(18px,calc((100% - 1100px)/2));border-bottom:1px solid #d6d6d2}}header a{{font-weight:750;white-space:nowrap}}main{{max-width:1120px;margin:36px auto;padding:0 20px}}section,.panel{{background:#fff;padding:24px;border:1px solid #deded9;margin:18px 0}}h1{{font-size:30px;line-height:1.3;margin:8px 0 20px}}h2{{font-size:20px}}a{{color:#144e58;text-decoration:underline;text-underline-offset:3px}}label{{display:block;font-weight:650;margin:12px 0 5px}}input,textarea,select,button{{font:inherit;padding:9px 12px;border:1px solid #a6a6a0;border-radius:3px;background:#fff;color:#222}}textarea,input,select{{width:100%}}button{{cursor:pointer;background:#292929;color:#fff}}button:disabled{{opacity:.5}}table{{width:100%;border-collapse:collapse}}th,td{{padding:9px 8px;border-bottom:1px solid #ddd;text-align:left;vertical-align:top}}.scroll{{overflow:auto}}.muted{{color:#666}}.err{{color:#a32222}}.grid{{display:grid;grid-template-columns:repeat(auto-fit,minmax(210px,1fr));gap:12px}}.metric{{font-size:28px;font-weight:700}}.row{{display:flex;gap:10px;flex-wrap:wrap;align-items:center}}.row>*{{width:auto}}pre{{white-space:pre-wrap;overflow-wrap:anywhere}}@media(max-width:600px){{main{{margin:20px auto}}section{{padding:17px}}header{{padding:12px;flex-wrap:wrap}}}}</style>{READING_HEAD}<header>{nav}</header><main><h1>{esc(title)}</h1>{content}</main>{cfg}<script>{script}</script></html>',headers={'Cache-Control':'no-store'})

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
# Provision this cohort once. Only salted verifiers, never raw credentials.
def provision_2027_w01():
    with db() as c:
        c.execute('BEGIN IMMEDIATE')
        c.execute('CREATE TABLE IF NOT EXISTS academy_seats(uid TEXT PRIMARY KEY REFERENCES accounts(id),batch TEXT NOT NULL, activated INTEGER)')
        batch='JP27-W01-1214'
        if not c.execute('SELECT 1 FROM academy_seats WHERE batch=?',(batch,)).fetchone():
            data=base64.b64decode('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')
            key=hashlib.sha256(b'academy-seats-v1'+bytes.fromhex(os.environ['ACADEMY_CONTENT_KEY'])).digest()
            rows=json.loads(AESGCM(key).decrypt(data[:12],data[12:],b'w01'))
            for uid,login,grp,role,pwh in rows:
                c.execute('INSERT INTO accounts(id,login,name,grp,role,password) VALUES(?,?,?,?,?,?)',(uid,login,login,grp,role,pwh))
                c.execute('INSERT INTO academy_seats(uid,batch) VALUES(?,?)',(uid,batch))
                c.execute('INSERT INTO tickets(id,hash,grp,role,expires,used) VALUES(?,?,?,?,?,?)',('seat-'+login,dig(secrets.token_hex(32)),grp,role,0,uid))
    with db() as c:
        stats=c.execute("SELECT grp,SUM(role='student'),SUM(role='leader') FROM accounts JOIN academy_seats ON uid=id WHERE batch=? AND active=1 GROUP BY grp ORDER BY grp",(batch,)).fetchall()
        print('W01_SEAT_CHECK groups=%s students=%s leaders=%s balanced=%s'%(len(stats),sum(r[1] for r in stats),sum(r[2] for r in stats),all(tuple(r[1:])==(10,1) for r in stats)),flush=True)
provision_2027_w01()

roles_cn={'student':'学员','leader':'组长','mentor':'导师','admin':'管理员'}
ADMIN_DATA=('w01-a69369d39f379099af', 'JP27-Director', 'a8ea050fcaa6b36f3bbcd52e47d7edbf$1bb5c62f8b7f89218c0ed970d821672cf76cfe0cb168a420428ecaca593bb361')
EXTRA=[('2e39da06d04c68bc', '2e39da06d04c68bc254aa0e8d70c2424d21e0dacfe260ee1242badfa338ffd5e'), ('4b6fa5366fdc6538', '4b6fa5366fdc653864e30a088418f9073681806f2080e0b3e638f32845d6485e'), ('30219b2c3ed82d7f', '30219b2c3ed82d7f29fb85bace6f64117d527b1c185d25d697277f72bcdcdade'), ('9edce67207943c99', '9edce67207943c999dedd40580af278efd5dc623623753ec7af7e97e90e3b02a')]
READ_HASH='9f10d645ba3cb296b69e5e6e98d0fb84b359b5ffed2333f6aca38192947b3155'
EXPIRE=1797868799
def add_w01_access():
    with db() as c:
        c.execute('BEGIN IMMEDIATE')
        c.execute('CREATE TABLE IF NOT EXISTS access_times(uid TEXT PRIMARY KEY,first_at REAL,last_at REAL)')
        c.execute("INSERT OR IGNORE INTO access_times SELECT account_id,MIN(expires-2592000),MAX(expires-2592000) FROM sessions JOIN accounts ON accounts.id=account_id WHERE role IN ('leader','student') GROUP BY account_id")
        c.execute("INSERT OR IGNORE INTO accounts(id,login,name,grp,role,password) VALUES(?,?,'教培管理员','教培中心','admin',?)",ADMIN_DATA)
        c.execute("INSERT OR IGNORE INTO academy_seats(uid,batch) VALUES(?,'W01-direct')",(ADMIN_DATA[0],))
        for ref,hashed in EXTRA:
            c.execute("INSERT OR IGNORE INTO tickets(id,hash,grp,role,expires) VALUES(?,?,'教培1组','student',?)",(ref,hashed,EXPIRE))
        count=c.execute("SELECT count(*) FROM tickets WHERE id IN (?,?,?,?) AND grp='教培1组' AND role='student'",[i for i,h in EXTRA]).fetchone()[0]
        ok=c.execute("SELECT count(*) FROM accounts WHERE id=? AND login=? AND role='admin' AND active=1",ADMIN_DATA[:2]).fetchone()[0]
        ready=c.execute("SELECT COUNT(*) FROM academy_seats WHERE batch='W01-direct' AND activated IS NOT NULL").fetchone()[0]
        print('W01_DIRECT_SETUP completed=%d'%ready,flush=True)
        print('W01_ACCESS extra=%s director=%s reader=enabled'%(count,ok),flush=True)
add_w01_access()

@app.get(PREFIX+'/read')
async def read_gate():
    return page('第一周 · 教材临时阅读','''<section style="max-width:520px;margin:6vh auto"><small>3HFIT　/　第一周</small><h1>六科教材临时阅读</h1><p>仅供预习，不记录进度。领取个人账号后，请登录工作台完成作业。</p><form method="post"><label>班级阅读码<input name="code" required autocomplete="off" maxlength="60"></label><button>打开教材</button></form><p>开放至北京时间 12 月 20 日 23:59</p><a href="/academy/">个人账号登录</a></section>''',script="""if(location.hash.length>1){const f=document.forms[0];f.elements.code.value=location.hash.slice(1);history.replaceState(null,'',location.pathname);f.submit()}""")

@app.post(PREFIX+'/read')
async def read_only(req:Request):
    from urllib.parse import parse_qs
    code=parse_qs((await req.body())[:256].decode(errors='ignore')).get('code',[''])[0].strip().upper()
    if time.time()>DEADLINE or not hmac.compare_digest(dig(code),READ_HASH):
        return page('阅读提示','<section>阅读码有误或已过期。<a href="/academy/read">重新输入</a> · <a href="/academy/">个人账号登录</a></section>')
    return HTMLResponse(reading_page(bundle['book.html']))

def progress_panel():
    def stamp(t):
        return datetime.fromtimestamp(t,ZoneInfo('Asia/Shanghai')).strftime('%m-%d %H:%M') if t else '—'
    with db() as c:
        rows=c.execute("""SELECT a.grp,a.login,a.name,a.role,s.activated,s.uid,t.first_at,t.last_at,
            (SELECT count(distinct subject) FROM submissions WHERE account_id=a.id AND week=? AND category='assignment') n
            FROM accounts a LEFT JOIN academy_seats s ON a.id=s.uid LEFT JOIN access_times t ON t.uid=a.id
            WHERE a.active=1 AND a.role IN ('student','leader') ORDER BY a.grp,a.role,a.login""",(WEEK,)).fetchall()
        pending=c.execute("SELECT count(*) FROM tickets WHERE id IN (?,?,?,?) AND used IS NULL AND revoked=0 AND expires>?",[i for i,h in EXTRA]+[time.time()]).fetchone()[0]
    out='<section><h2>五组登录与作业</h2><p>北京时间 · 含组长　｜　第一组增补邀请码待注册 '+str(pending)+' / 4</p><p>展开查看个人记录。早期登录时间仅能从保留的会话中恢复。</p>'
    for g in sorted(set(r['grp'] for r in rows)):
        team=[r for r in rows if r['grp']==g]
        total=sum(bool(r['activated'] or r['first_at'] or not r['uid']) for r in team)
        out+=f'<details><summary style="cursor:pointer;padding:14px 0;border-top:1px solid #ddd">{esc(g)}　已激活 {total}/{len(team)}　六科交齐 {sum(r["n"]==6 for r in team)} 人</summary><div class="scroll"><table><tr><th>账号</th><th>姓名</th><th>身份</th><th>激活状态 / 时间</th><th>最近登录</th><th>作业</th></tr>'
        for r in team:
            status=stamp(r['activated'] or r['first_at']) if r['activated'] or r['first_at'] else ('未激活' if r['uid'] else '已注册')
            out+=f'<tr><td>{esc(r["login"])}</td><td>{esc(r["name"]) if status!="未激活" else "—"}</td><td>{roles_cn[r["role"]]}</td><td>{status}</td><td>{stamp(r["last_at"] or r["activated"])}</td><td>{r["n"]}/6</td></tr>'
        out+='</table></div></details>'
    return out+'</section>'

def session(c,u):
    c.execute("INSERT INTO access_times VALUES(?,?,?) ON CONFLICT(uid) DO UPDATE SET last_at=excluded.last_at",(u['id'],time.time(),time.time()))
    c.execute('DELETE FROM sessions WHERE expires<?',(time.time(),))
    token=secrets.token_urlsafe(40)
    age=86400*(1 if u['role']=='admin' else 30)
    c.execute('INSERT INTO sessions VALUES(?,?,?,?)',(dig(token),u['id'],secrets.token_urlsafe(32),time.time()+age))
    r=JSONResponse({'ok':True,'login':u['login'],'next':'/admin' if u['role'] in ('admin','mentor') else '/student'})
    r.set_cookie(COOKIE,token,httponly=True,secure=SECURE,samesite='lax',path=PREFIX+'/',max_age=age)
    return r

# Public class information contains neither tickets nor individual results.
NOTICE_CSS = '.tpnotice,.tpnotice *{box-sizing:border-box}\n.tpnotice{color:#19354b;background:#fff;font:16px/1.85 system-ui,-apple-system,"PingFang SC","Microsoft YaHei",sans-serif;letter-spacing:.01em;overflow-wrap:anywhere;max-width:780px;margin:0 auto}\n.tpnotice .tpdate,.tpnotice footer{font-size:13px;letter-spacing:.055em;color:#536c7b}\n.tpnotice h2{font-size:clamp(22px,4vw,29px);font-weight:730;line-height:1.35;color:#12364c;margin:12px 0}\n.tpnotice h3{font-size:19px;font-weight:720;color:#13354d;margin:25px 0 8px}\n.tpnotice p{font-size:inherit;line-height:inherit;color:inherit;margin:7px 0 12px}\n.tpnotice ol{list-style:decimal outside;padding-left:1.4em;margin:0}.tpnotice li{margin:7px 0}.tpnotice a{text-decoration:underline;color:#08695c}\n.tpnotice .tpfirst{padding:14px 17px;border-left:4px solid #16836c;border-radius:0 5px 5px 0;background:#ebf6f3;color:#124c45;margin:17px 0}\n.tpnotice .tpfirst p{margin-bottom:0}.tpnotice b,.tpnotice dt{font-weight:710}.tpnotice dl{margin:15px 0}.tpnotice dt{padding:11px 0 4px;color:#106451;border-top:1px solid #dfebe9}.tpnotice dd{margin:0 0 13px}\n.tpnotice footer{padding-top:14px;border-top:1px solid #e4eeee;text-align:right;margin:15px 0 0}\n.tptrial{box-sizing:border-box;margin:12px 0 18px;padding:14px 17px;border:1px solid #c7dfd9;border-radius:10px;background:#eff8f6;color:#144c44;font:15px/1.7 system-ui,-apple-system,"PingFang SC",sans-serif;overflow-wrap:anywhere}\n.tptrial summary{color:#104b44;font-weight:720;cursor:pointer;list-style:revert;display:list-item}\n.tptrial .tpnotice{padding:clamp(14px,3vw,32px);margin:12px auto 0;border-radius:7px}\n.tptrial a{font-weight:650;color:#0b5d53;text-decoration:underline}\n@media(max-width:580px){.tptrial{padding:11px}.tpnotice{font-size:15px}.tpnotice .tpfirst{padding:11px}}'
NOTICE_GUIDE = '<article class="tpnotice">\n  <div class="tpdate">3HFIT 教培中心\u3000·\u3000第一学期\u3000/\u30002026.12.14 — 12.20</div>\n  <h2>教培工作台试运行通知</h2>\n  <p>各位同学好，第一周的六科教材、作业和小组研讨材料都已放到工作台。本周开始试运行，请大家用自己的账号学习和提交。遇到页面打不开、内容缺失或提交失败，请及时告诉我们。</p>\n  <div class="tpfirst"><b>今天先完成两件事</b><p>登录后核对姓名和小组。点「进入第一周」，再打开「03 教材」读《哲学导论》，带着一个问题参加周二早课。手机上可以用顶部下拉菜单切换栏目。</p></div>\n  <h3>第一次怎样登录</h3><p><b>已分配 JP27 账号的同学</b>　打开<a href="/academy/">账号登录</a>，输入组长私发的账号和初始密码。核对小组与身份，填写真实姓名并设置个人密码，点「确认并进入工作台」。以后用原 JP27 账号和个人密码登录，不用选择小组。以下注册步骤仅适用于另持邀请码的同学。</p>\n  <ol>\n   <li>打开<a href="/academy/">教培学习中心</a>，点「首次注册」。填写真实姓名，粘贴老师单独发给你的个人邀请码，保留 <b>TP-</b> 开头的完整一串字符。设置 10 至 128 位密码，点「注册并进入」。</li>\n   <li>邀请码绑定小组和身份，生成后 7 天内有效，只能用一次。没收到、已过期或小组不对，请私信老师核对。请勿交换邀请码或把它发到群里。</li>\n   <li>已注册的同学直接用姓名或登录账号和密码登录。遇到重名，请记下系统分配的完整登录账号。换设备也用原账号。</li>\n  </ol>\n  <h3>第一周怎么学</h3>\n  <p>时间均为北京时间。周二、周四、周六、周日的四场直播都须全程参加。入会链接及周四、周日的具体时间请看小组通知。</p>\n  <dl>\n   <dt>周一\u300012 月 14 日\u3000教材与作业</dt>\n   <dd>「03 教材」内可以直接阅读哲学、科学哲学、生物化学、功能解剖学、运动营养学和运动生理学的第一章。每读完一科，就可以到「07 本周作业」完成该科 12 题。</dd>\n   <dt>周二\u300012 月 15 日\u300006:30\u3000哲学导论</dt>\n   <dd>课前想一想，怎样判断一个人真的学会了某个动作？请准备一个容易使人误判的例子，带到课堂讨论。</dd>\n   <dt>周三\u300012 月 16 日\u3000独立准备</dt>\n   <dd>进入「04 内容回顾与小组研讨」。每科先读回顾，做一轮 6 空随机自测，点「提交并核对答案」。读完案例后，先独立写下自己的观点和依据，保留到周四讨论。</dd>\n   <dt>周四\u300012 月 17 日\u3000小组研讨</dt>\n   <dd>每人先陈述，再讨论。回到「04」逐科补上讨论后的修订及理由，完成复述后勾选确认，点「提交本章知识回顾与研讨记录」。在「05 周四研讨记录」填写自己的角色、发言和小组成果。组长另从顶部「学术研讨区」选择「本组公开研讨成果」，发布本组纪要。</dd>\n   <dt>周五\u300012 月 18 日\u3000跨组互评</dt>\n   <dd>在「06 跨组学术评价」展开另一组的公开纪要，点「选用这份纪要」。独立完成四项评分和三条文字评价，核对组名后点「提交并锁定独立评价」。提交后不能修改，仅本人和主管理员可见。请勿在群里交流分数或传阅评语。</dd>\n   <dt>周六\u300012 月 19 日\u300006:30\u3000生物化学</dt>\n   <dd>当天结束前打开「10 每周自评报告」，如实填写出勤、学习时长和反思。周日一栏先选「尚未举行（周日前预提交）」，点「提交并保存每周自评报告」。</dd>\n   <dt>周日\u300012 月 20 日\u3000轮值小组复习直播</dt>\n   <dd>带上错题和至少一个未解决的问题。直播后在「08 周日复习直播」保存参与记录，再回到「10」补录实际出勤，更新反思并再次提交自评。</dd>\n  </dl>\n  <div class="tpfirst"><b>周日 12 月 20 日 23:59 前交齐六科作业</b><p>进入「07 本周作业」，每科完成 12 题就点本章提交按钮，确认出现「服务器已接收」和回执编号。六科共 72 题，回到「第一周」确认作业显示 6/6 章已提交，研讨记录也达到 6/6。自动同步只保存草稿。修改答案后请重新提交该科。</p></div>\n  <h3>使用中遇到问题</h3>\n  <p>课程疑问请在「09 导师反馈」点「发送导师留言」，从顶部「刷新导师反馈」查看回复。提交后没有回执，请保留原页面，网络恢复后重试。仍有问题请私信老师，写明姓名、小组、设备、出错栏目和时间，附遮住密码、邀请码和个人成绩的截图。共用设备用完请点「保存并退出」。</p>\n  <footer>3HFIT 教培中心\u3000·\u30002026 年 12 月 14 日</footer>\n</article>'
NOTICE_MESSAGE = '【3HFIT 教培中心｜第一周工作台试运行】\n各位同学好，第一周的六科教材、作业和研讨材料已经上线。请大家今天先登录，核对姓名和小组，点「进入第一周」→「03 教材」，预习《哲学导论》。\n工作台\u3000https://acepresso-learning-testing.up.railway.app/academy/\n操作说明和每日安排\u3000https://acepresso-learning-testing.up.railway.app/academy/notice\n\n收到 JP27 账号的同学请直接登录，按提示填写真实姓名、设置个人密码，系统自动分组。仅持邀请码的同学请点「首次注册」，填写真实姓名、个人邀请码和至少 10 位的密码，点「注册并进入」。邀请码一人一码，7 天内有效，请勿在群内转发。已注册的同学用原账号和密码登录即可。\n\n本周请记好四场必修直播，均须全程参加。周二 12 月 15 日 06:30 上哲学，周四 17 日小组研讨，周六 19 日 06:30 上生物化学，周日 20 日轮值小组复习。时间均为北京时间，入会链接和周四、周日的时间请看小组通知。\n\n周三先独立自测、写观点，周四讨论后逐科交研讨记录，组长发布纪要。周五独立完成跨组评价，提交即锁定。周六预交自评，周日直播后补录出勤再交一次。\n\n六科作业每科 12 题，请在 12 月 20 日 23:59 前逐科提交。每科都要收到回执，最后确认显示 6/6 章已提交。试运行中遇到问题请私信老师，截图请遮住密码、邀请码和个人成绩。'
NOTICE_PANEL = ('<details class="tptrial"><summary>教培工作台试运行通知　·　展开查看注册说明与每日安排</summary>'+NOTICE_GUIDE+'</details>')

@app.get(PREFIX+'/notice')
async def trial_notice(req:Request):
    try: u=who(req)
    except HTTPException: u=None
    nav=('<a class="go" href="'+PREFIX+'/">返回工作台</a>' if u else
         '<a class="go" href="'+PREFIX+'/#register">邀请码注册</a><a href="'+PREFIX+'/">已有账号，去登录</a>')
    style=NOTICE_CSS+"""
    *{box-sizing:border-box}body{margin:0;background:#eff4f6;color:#173b54}
    header{background:#11324b;color:white}main{max-width:820px;margin:22px auto;padding:0 16px 22px}
    main>h1{position:absolute;width:1px;height:1px;overflow:hidden;clip-path:inset(50%)}
    .tpnotice{padding:clamp(18px,4vw,39px);border:1px solid #dce7ed;border-radius:13px}
    .nnav{display:flex;gap:18px;align-items:center;flex-wrap:wrap;justify-content:center;margin:16px 0}
    .nnav a.go{background:#106359;border-radius:8px;color:#fff;text-decoration:none;padding:10px 22px;font-weight:700}
    @media print{header,.nnav{display:none}.tpnotice{font-size:12px;border:none;padding:0}dt,h3{break-after:avoid}dd{break-inside:avoid}main{margin:0}}
    """
    strip='<div class="nnav">'+nav+'</div>'
    return page('第一周教培工作台试运行通知','<style>'+style+'</style>'+strip+NOTICE_GUIDE+strip)

def student_notice(source):
    source=source.replace('</head>','<style>'+NOTICE_CSS+'</style></head>',1)
    source=source.replace('<div class="v5weeklist">','<div class="tptrial"><b>第一周工作台试运行</b><br>六科材料已上线。请先核对姓名和小组，再点「进入第一周」阅读哲学。12 月 20 日 23:59 前请确认六科作业都已收到回执。</div>'+NOTICE_PANEL+'<div class="v5weeklist">',1)
    source=source.replace('<div class="quick" style="grid-template-columns:repeat(auto-fit,minmax(180px,1fr))">',NOTICE_PANEL+'<div class="quick" style="grid-template-columns:repeat(auto-fit,minmax(180px,1fr))">',1)
    return source.replace('专业课堂｜哲学导论（直播需全程参与）','06:30　专业课堂｜哲学导论（直播需全程参与）').replace('专业课堂｜生物化学（直播需全程参与）','06:30　专业课堂｜生物化学（直播需全程参与）').replace('本周课程日历</h2>','本周课程日历（北京时间）</h2>')

def invite_tools():
    return ('<style>section,textarea,input,select{box-sizing:border-box}#notices{display:grid;gap:14px;margin:16px 0}#notices>div{border:1px solid #cfe1df;background:#f5faf8;padding:14px;overflow-wrap:anywhere}#notices textarea,#classnote{font-size:15px;line-height:1.65;margin:8px 0;background:#fff}#notices button,#classcopy{background:#105f58;border-radius:5px}#codes{font-size:14px}.row>*{max-width:100%}</style>'
            '<section><h2>第一周试运行通知</h2><p>通知已在登录页与学员学习中心发布。可复制下方班级通知发到班级群。每人的邀请码请在生成后分别私发。</p>'
            '<p><a href="'+PREFIX+'/notice" target="_blank" rel="noopener">查看学员操作说明</a></p>'
            '<details><summary>查看班级通知</summary><textarea id="classnote" readonly rows="12">'+esc(NOTICE_MESSAGE)+'</textarea></details>'
            '<button type="button" id="classcopy">复制班级通知（不含邀请码）</button><span id="classinfo" aria-live="polite"></span></section>')

INVITE_UI = r"""
const copyNotice=async(field,info)=>{
 try{await navigator.clipboard.writeText(field.value);info.textContent='　已复制，请核对收件人后发送。'}
 catch(e){let d=field.closest('details');if(d)d.open=true;field.focus();field.select();info.textContent='　请手动复制已选中的内容。'}
};
el('classcopy').onclick=()=>copyNotice(el('classnote'),el('classinfo'));
function privateNotices(lines){
 const wrap=el('notices');wrap.replaceChildren();
 for(const line of lines){
  const [ref,grp,role,token]=line.split('　');
  if(!token || !/^TP-[A-F0-9]{24}$/.test(token))continue;
  const box=document.createElement('div'),title=document.createElement('b'),field=document.createElement('textarea'),copy=document.createElement('button'),info=document.createElement('span');
  title.textContent=grp+' · '+role+' · 编号 '+ref+'　仅供本人';
  let guidance=role==='导师'?'请登录后核对负责的小组，进入教师工作台查看本组学习记录。':('请核对姓名和小组，再点「进入第一周」→「03 教材」预习《哲学导论》。周二 12 月 15 日 06:30 上课，六科作业请在 12 月 20 日 23:59 前逐章提交并核对回执，均为北京时间。'+(role==='组长'?'周四研讨后请在「学术研讨区」选择「本组公开研讨成果」，发布本组纪要。':''));
  const base=location.origin+cfg.prefix+'/';
  field.value='【3HFIT 教培中心｜第一周工作台试运行】\n'+grp+' · '+role+'个人邀请码（仅限本人，请勿转发）\n'+token+'\n\n首次注册　'+base+'#register\n填写真实姓名，粘贴上方 TP- 开头的完整邀请码，设置至少 10 位密码，点「注册并进入」。邀请码自生成起 7 天有效，只能使用一次。以后用姓名或系统分配的登录账号和密码登录。\n\n'+guidance+'\n每日安排及操作说明　'+base+'notice';
  field.readOnly=true;field.rows=8;field.setAttribute('aria-label',title.textContent);copy.type='button';copy.textContent='复制这一人的通知与邀请码';info.setAttribute('aria-live','polite');
  copy.onclick=()=>copyNotice(field,info);box.append(title,field,copy,info);wrap.append(box);
 }
}
"""


@app.get(PREFIX+'/')
async def home(req:Request):
    try:u=who(req)
    except HTTPException:
        return page('教培学习中心',"""<style>body{background:#f2f5f6;color:#142e43}header{background:#132f46;color:white;letter-spacing:1px}main{max-width:520px;margin:3vh auto;box-sizing:border-box}input,button{box-sizing:border-box}#invite{font-family:monospace;letter-spacing:0}section{border-radius:14px;border:1px solid #dee4e8;box-shadow:0 8px 24px #17395009}button{border:0;border-radius:8px;background:#12354b}input{border-radius:7px;border-color:#bccad0;font-size:16px}#err{font-weight:bold;margin:8px 0}#direct:not([hidden]){display:block;padding:14px 0}#go:disabled{opacity:1;cursor:wait}form button{width:100%;margin-top:8px;padding:12px}#switch{background:none;color:#06695e;padding-left:0;font-weight:bold}h1{margin-bottom:4px}small{color:#526574}</style>
        <a href="/academy/read">临时阅读教材</a><br><small>第一学期　 /　 W01　六门共同必修课</small><p style="line-height:1.65"><b>教培工作台试运行</b><br>第一周教材、作业与研讨已发布。请在 12 月 20 日 23:59 前逐科提交作业并核对回执（北京时间）。</p><p><a href="/academy/notice">查看试运行通知、每日安排与操作说明 →</a></p><p>登录后在学习中心展开「参考书目与阅读进度」，查看第一周六科书目和阅读范围。</p>
        <section><form id="login"><h2 id="mode">账号登录</h2><div id="credentials"><p>收到 JP27 开头账号的同学，请直接输入账号和初始密码登录，无需邀请码。首次登录后填写姓名并设置个人密码。</p>
        <label for="username" id="nl">姓名或登录账号</label><input id="username" autocomplete="username" maxlength="60" required>
        <div id="first" hidden><label for="invite">个人邀请码</label><input id="invite" placeholder="粘贴 TP- 开头的完整个人邀请码" autocomplete="off" spellcheck="false" autocapitalize="characters"></div>
        <label for="password" id="pl">密码</label><input id="password" type="password" autocomplete="current-password" maxlength="128" required>
        </div><div id="activate" hidden><p id="rolehint"></p><label for="realname">真实姓名</label><input id="realname" maxlength="40" autocomplete="name"><label for="newpw">设置个人密码（10 至 128 位）</label><input type="password" id="newpw" maxlength="128" autocomplete="new-password"><label for="again">再输一次个人密码</label><input type="password" id="again" autocomplete="new-password" maxlength="128"><a href="/academy/">返回并更换账号</a></div><p id="err" class="err" role="alert"></p><button id="go" type="submit" class="primary">登录</button><a id="direct" hidden href="/academy/">进入工作台</a></form>
        <button id="switch">首次注册（仅限持邀请码者）</button><br><small>仅使用 TP- 邀请码注册时需在 7 天内完成。已注册请直接登录。个人设备可保持登录 30 天，共用设备请在使用后退出。</small></section>
        <a href="/academy/director">使用原平台管理员账号进入</a>""",script="""
        const el=id=>document.getElementById(id);let reg=false;
        el('switch').onclick=()=>{el('direct').hidden=true;reg=!reg;el('first').hidden=!reg;el('invite').required=reg;el('nl').textContent=reg?'真实姓名':'姓名或登录账号';el('pl').textContent=reg?'设置密码（至少 10 位）':'密码';el('password').autocomplete=reg?'new-password':'current-password';el('password').value='';el('mode').textContent=reg?'首次注册':'账号登录';el('switch').textContent=reg?'已有账号，去登录':'首次注册';el('go').textContent=reg?'注册并进入':'登录';el('err').textContent=''};
        if(location.hash==='#register')el('switch').click();
        el('invite').addEventListener('input',()=>{const matches=el('invite').value.match(/TP-[0-9A-F]{24}(?![0-9A-F])/ig)||[];if(matches.length===1)el('invite').value=matches[0].toUpperCase()});
        const form=el('login'),go=el('go'),err=el('err'),sw=el('switch'),direct=el('direct');
        let busy=false,initial='',account='';
        function unlock(){
          busy=false;go.disabled=false;sw.disabled=false;form.removeAttribute('aria-busy');
          go.textContent=reg?'注册并进入':initial?'确认并进入工作台':'登录';
        }
        function message(s){err.textContent=s;err.scrollIntoView({block:'nearest'})}
        window.addEventListener('pageshow',()=>{if(!busy)unlock()});
        async function send(path,data){
          const ctl=new AbortController();let timer;
          try{
            const timeout=new Promise((_,reject)=>{timer=setTimeout(()=>{reject(Error('网络等待超时。请重新打开工作台。若刚提交过个人密码，请先用新密码登录，无需再次注册。'));ctl.abort()},15000)});
            const request=(async()=>{
              const r=await fetch(cfg.prefix+path,{method:'POST',credentials:'same-origin',cache:'no-store',headers:{'Content-Type':'application/json'},body:JSON.stringify(data),signal:ctl.signal});
              let result;try{result=await r.json()}catch{throw Error('服务未能正常回应，请重新打开工作台。')}
              if(!r.ok)throw Error(result.detail||'操作未完成，请稍后重试。');
              return result;
            })();
            return await Promise.race([request,timeout]);
          }finally{clearTimeout(timer)}
        }
        form.onsubmit=async e=>{
          e.preventDefault();if(busy)return;
          const activate=!!initial,login=account||el('username').value.trim(),password=initial||el('password').value;
          const realname=el('realname').value.trim(),newpassword=el('newpw').value;
          direct.hidden=true;
          try{
            if(activate&&!realname)throw Error('请填写真实姓名。');
            if(activate&&newpassword.trim().length<10)throw Error('个人密码至少需要 10 位，首尾空格不计入长度。');
            if(activate&&newpassword===initial)throw Error('个人密码需要与初始密码不同。');
            if(activate&&newpassword!==el('again').value)throw Error('两次输入的个人密码不同，请核对。');
            if(reg&&/^JP27/i.test(login))throw Error('已分配 JP27 账号，请切换到登录。');
            busy=true;sw.disabled=true;go.disabled=true;form.setAttribute('aria-busy','true');
            go.textContent=activate?'正在保存并登录…':reg?'正在注册…':'正在登录…';
            err.textContent='';
            const r=await send(reg?'/api/register':'/api/login',{login,password,invite:el('invite').value,activate,realname,newpassword});
            if(r.setup){
              account=login;initial=password;
              el('activate').hidden=false;sw.hidden=true;el('credentials').hidden=true;
              el('username').disabled=true;el('password').disabled=true;el('password').value='';
              el('mode').textContent='首次登录 · 设置个人密码';
              el('rolehint').textContent=r.group+' · '+r.role+'　账号 '+login+'。身份已确认，请填写姓名并设置新密码。';
              el('realname').focus();return;
            }
            if(!r.ok)throw Error('未收到登录确认，请重新打开工作台。');
            if(reg&&r.login!==login)alert('存在同名学员，请记下登录账号 '+r.login);
            direct.textContent='进入工作台';direct.href=cfg.prefix+r.next;direct.hidden=false;
            go.hidden=true;sw.hidden=true;el('activate').hidden=true;el('credentials').hidden=true;
            initial='';el('password').value='';el('again').value='';el('newpw').value='';
            el('mode').textContent='登录成功';message('正在进入工作台，若未自动跳转，请点击下方入口。');
            location.replace(direct.href);
          }catch(ex){
            message(ex.message||'网络连接异常，请重试。');
            direct.hidden=false;direct.href=cfg.prefix+'/';direct.textContent='重新打开工作台';
          }finally{unlock()}
        };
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
    content=invite_tools()+"""<a href="/academy/admin">返回管理后台</a><section><h2>生成个人邀请码</h2><p>同组请使用完全一致的组名。每人一码，有效期 7 天。请单独发送，勿在群内公开。</p><form id="issue" class="row"><input id="grp" required maxlength="40" list="groups" placeholder="小组名称"><select id="role"><option value="student">学员</option><option value="leader">组长</option><option value="mentor">导师（可批改本组作业）</option></select><input aria-label="人数" id="count" type="number" min="1" max="50" value="1" required><button>生成邀请码</button></form><div id="result" hidden><p>完整邀请码仅显示一次，请先复制保存。发给学员时只需发送 TP- 开头的部分。</p><div id="notices"></div><details><summary>管理员备份（严禁整批转发）</summary><textarea id="codes" readonly rows="6"></textarea><button id="copy">复制全部备份</button></details>　<a href="/academy/enrol">已保存，刷新名单</a></div></section>"""
    with db() as c:
        rows=c.execute('SELECT t.*,a.login,a.name,a.active FROM tickets t LEFT JOIN accounts a ON t.used=a.id ORDER BY t.rowid DESC').fetchall()
    content+='<datalist id="groups">'+''.join('<option value="'+esc(g)+'">' for g in sorted(set(r['grp'] for r in rows)))+'</datalist><section class="scroll"><h2>邀请与账号管理</h2><table><tr><th>编号</th><th>组别</th><th>身份</th><th>姓名 / 账号</th><th>状态</th><th>操作</th></tr>'
    for r in rows:
        status=('正常' if r['active'] else '已停用') if r['used'] else '已撤销' if r['revoked'] else '已过期' if r['expires']<time.time() else '未注册'
        action={'正常':('disable','停用'),'已停用':('enable','启用'),'未注册':('revoke','撤销')}.get(status)
        btn=f'<button data-action="{action[0]}" data-id="{r["used"] or r["id"]}">{action[1]}</button>' if action else ''
        if r['id'].startswith('seat-') and status=='正常' and r['name']==r['login']:status='待首次登录'
        content+='<tr>'+''.join('<td>'+esc(v)+'</td>' for v in (r['id'],r['grp'],roles_cn[r['role']],(r['name'] or '')+' / '+(r['login'] or ''),status))+'<td>'+btn+'</td></tr>'
    return page('小组与邀请码',content+'</table></section>',u,script="""
    const el=id=>document.getElementById(id);
    """+INVITE_UI+"""
    el('issue').onsubmit=async e=>{e.preventDefault();let b=e.submitter;b.disabled=true;try{let r=await api('/api/enrol','POST',{action:'issue',grp:el('grp').value,role:el('role').value,count:Number(el('count').value)});el('codes').value=r.codes.join('\\n');el('result').hidden=false;privateNotices(r.codes)}catch(e){alert(e.message);b.disabled=false}};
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
        c.execute('BEGIN IMMEDIATE')
        r=c.execute('SELECT * FROM login_throttle WHERE key=?',(key,)).fetchone()
        if r and time.time()-r['since']<900 and r['failures']>=8:raise HTTPException(429,'尝试次数过多，请稍后重试')
        u=c.execute('SELECT * FROM accounts WHERE login=? AND active=1',(username,)).fetchone()
        valid=pw_verify(password,u['password']) if u else pw_verify(password,'0'*32+'$'+'0'*64)
        if not valid or u is None:
            since=r['since'] if r and time.time()-r['since']<900 else time.time();count=r['failures']+1 if r and since==r['since'] else 1
            c.execute('INSERT OR REPLACE INTO login_throttle VALUES(?,?,?)',(key,count,since));c.commit();raise HTTPException(401,'账号或密码错误')
        c.execute('DELETE FROM login_throttle WHERE key=?',(key,))
        if c.execute('SELECT 1 FROM academy_seats WHERE uid=? AND activated IS NULL',(u['id'],)).fetchone():
            if not o.get('activate'):return {'setup':True,'group':u['grp'],'role':roles_cn[u['role']]}
            name=str(o.get('realname','')).strip()
            new=o.get('newpassword')
            if not re.fullmatch(r"[\w·. '-]{1,40}",name):raise HTTPException(400,'请填写真实姓名')
            if not isinstance(new,str) or not 10<=len(new.strip())<=128 or len(new)>128 or new==password:raise HTTPException(400,'请设置与初始密码不同的个人密码，长度 10 至 128 位')
            c.execute('UPDATE accounts SET name=?,password=? WHERE id=?',(name,pw_hash(new),u['id']))
            c.execute('UPDATE academy_seats SET activated=? WHERE uid=?',(int(time.time()),u['id']))
        return session(c,u)
@app.post(PREFIX+'/api/logout')
async def logout(req:Request):
    u=who(req);csrf(req,u)
    with db() as c:c.execute('DELETE FROM sessions WHERE token_hash=?',(dig(req.cookies[COOKIE]),))
    r=JSONResponse({'ok':True});r.delete_cookie(COOKIE,path=PREFIX+'/');return r

# Personal reading marks are independent of assessed work.
W01_REFS = (
    ('PH1','PH','打开：周濂的100堂西方哲学课','周濂','导论 001—003'),
    ('PS1','PS','科学究竟是什么？','查尔默斯，鲁旭东译，商务印书馆，最新增补本','导言及第 1 章第 1 节「一种广泛持有的常识科学观」'),
    ('BC1','BC','Biochemistry for Sport and Exercise Metabolism','MacLaren 与 Morton','第 3 章 3.1—3.2'),
    ('BC2','BC','Lehninger Principles of Biochemistry','Nelson 与 Cox，第 6 版','第 1—2 章中与原子、化学键及细胞膜相关的内容'),
    ('FA1','FA','Anatomy and Physiology 2e','OpenStax','第 1 章 1.1—1.2'),
    ('FA2','FA','Kinesiology of the Musculoskeletal System','Neumann，第 3 版','第 1 章，第 3—5 页'),
    ('SN1','SN','Sport Nutrition','Jeukendrup 与 Gleeson，第 2 版','第 1 章，第 2—3 页'),
    ('EP1','EP','Exercise Physiology: Theory and Application to Fitness and Performance','Powers 等，2026 年版','第 0 章，第 2—6 页'),
)
REF_STATES=('未读','在读','已读')
with db() as c:
    c.execute("""CREATE TABLE IF NOT EXISTS academy_reading_marks(
        account_id TEXT NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
        week TEXT NOT NULL, item TEXT NOT NULL, stage TEXT NOT NULL,
        updated TEXT NOT NULL, PRIMARY KEY(account_id,week,item))""")

def reading_marks(u):
    with db() as c:
        return dict(c.execute('SELECT item,stage FROM academy_reading_marks WHERE account_id=? AND week=?',(u['id'],WEEK)))

@app.post(PREFIX+'/api/reading-mark')
async def mark_reading(req:Request):
    u=who(req,['student','leader'])
    csrf(req,u)
    data=await body_json(req,1024)
    item,stage=data.get('item'),data.get('stage')
    if item not in [x[0] for x in W01_REFS] or stage not in REF_STATES:
        raise HTTPException(400,'请重新选择书目或阅读状态')
    with db() as c:
        c.execute("""INSERT INTO academy_reading_marks(account_id,week,item,stage,updated) VALUES(?,?,?,?,?)
            ON CONFLICT(account_id,week,item) DO UPDATE SET stage=excluded.stage,updated=excluded.updated""",
            (u['id'],WEEK,item,stage,now()))
    return {'item':item,'stage':stage}

REF_STYLE="""<style>
details.w01refs{border:1px solid var(--rl,#adccc7);background:var(--rp,#f4faf8);color:var(--rt,#163e43);padding:0 16px;margin:16px 0;border-radius:10px;line-height:1.6;overflow-wrap:anywhere}
.w01refs summary{cursor:pointer;padding:15px 0;font-size:18px;font-weight:700;display:list-item}
.w01refs summary span{display:block;font-size:14px;font-weight:500;margin-top:4px}
.w01refs .refrow{padding:14px 0;display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:10px;border-top:1px solid var(--rl,#c6dad7)}
.w01refs .refinfo{flex:1 1 290px;min-width:0;font-size:15px}
.w01refs .refinfo strong{display:block;font-size:16px}
.w01refs select{margin:0;width:auto;max-width:100%;min-height:44px;border:1px solid currentColor;border-radius:6px;padding:6px 12px;font:inherit;background:var(--rp,#fff);color:inherit}
.w01refs [role=status]{font-size:14px;font-weight:600}
.w01refs .refnote{font-size:14px;margin:0 0 12px}
</style>"""
def ref_panel(marks=None):
    rows=[]
    for item,code,title,author,scope in W01_REFS:
        control=''
        if marks is not None:
            current=marks.get(item,REF_STATES[0])
            opts=''.join('<option'+(' selected' if current==v else '')+'>'+v+'</option>' for v in REF_STATES)
            control=f'<select aria-label="{esc(title)}的阅读进度" data-refitem="{item}" data-last="{esc(current)}">{opts}</select>'
        rows.append(f'<div class="refrow"><div class="refinfo"><strong>{NAMES[code]}　《{esc(title)}》</strong>{esc(author)}<br>本周阅读　{esc(scope)}</div><div>{control}<div role="status"></div></div></div>')
    progress='六科共 8 项，点击展开'
    note='学员与组长可以在各自首页记录进度。'
    if marks is not None:
        progress=f'已读 {sum(marks.get(x[0])=="已读" for x in W01_REFS)} / 8　·　在读 {sum(marks.get(x[0])=="在读" for x in W01_REFS)}　·　点击展开'
        note='按本周指定范围标记，进度自动保存到个人账号，不计入作业成绩。'
    return '<details class="w01refs"><summary>参考书目与阅读进度<span>第一周　'+progress+'</span></summary><div class="refnote">六科教材的参考书及对应章节。'+note+'</div>'+''.join(rows)+'</details>'

REF_JS="""<script>
(()=>{
const panels=[...document.querySelectorAll('details.w01refs')];
function summary(panel){
 const items=Array.from(panel.querySelectorAll('[data-refitem]'));
 const count=v=>items.filter(s=>s.dataset.last===v).length;
 panel.querySelector('summary span').textContent='第一周　已读 '+count('已读')+' / '+items.length+'　·　在读 '+count('在读')+(panel.open?'　·　收起':'　·　点击展开');
}
for(const panel of panels){
 panel.addEventListener('toggle',()=>summary(panel));
 panel.addEventListener('input',e=>e.stopPropagation());
 panel.addEventListener('change',async e=>{
  const sel=e.target;
  if(!sel.matches('select[data-refitem]'))return;
  e.stopPropagation();
  const item=sel.dataset.refitem,stage=sel.value;
  const copies=panels.flatMap(p=>Array.from(p.querySelectorAll('[data-refitem]'))).filter(s=>s.dataset.refitem===item);
  const msg=t=>copies.forEach(s=>s.nextElementSibling.textContent=t);
  copies.forEach(s=>s.disabled=true);msg('保存中…');
  try{
   const r=await fetch(window.ONLINE.prefix+'/api/reading-mark',{method:'POST',credentials:'same-origin',headers:{'Content-Type':'application/json','X-CSRF-Token':window.ONLINE.csrf},body:JSON.stringify({item,stage})});
   if(!r.ok)throw Error(r.status===401?'请重新登录':'保存失败，请重试');
   const data=await r.json();
   if(data.item!==item||data.stage!==stage)throw Error();
   copies.forEach(s=>{s.value=stage;s.dataset.last=stage});panels.forEach(summary);msg('已保存');
  }catch(err){copies.forEach(s=>s.value=s.dataset.last);msg(err.message==='请重新登录'?err.message:'未确认保存，请重试')}
  finally{copies.forEach(s=>s.disabled=false)}
 });
}
})();
</script>"""
def add_ref_panel(source,panel):
    for tab in ('center','home'):
        pattern=r'(<section[^>]*id="v-'+tab+r'"[^>]*>\s*<div class="hero">.*?</h1>.*?</div>)'
        source=re.sub(pattern,lambda m:m[1]+panel,source,count=1,flags=re.S)
    return source.replace('</head>',REF_STYLE+'</head>',1).replace('</body>',REF_JS+'</body>',1)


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
    source=add_ref_panel(seminar_card(u,student_notice(bundle['student.html'])),ref_panel(reading_marks(u)));source=source.replace('<script>','<script>window.ONLINE='+safejson(cfg)+';</script><script src="'+PREFIX+'/asset/online.js"></script><script>',1)
    source=source.replace("function storageRead(k){try{return JSON.parse(localStorage.getItem(k)||'null')}catch(e){return null}}","function storageRead(k){return ONLINE.state||null}")
    source=source.replace("function storageWrite(k,v){try{localStorage.setItem(k,JSON.stringify(v));$('saveStatus').textContent='已保存至当前浏览器'}catch(e){$('saveStatus').textContent='无法本地保存，请立即导出'}}","function storageWrite(k,v){window.cloudQueue(v)}")
    source=source.replace('</body>','<script src="'+PREFIX+'/asset/student.js"></script></body>')
    return HTMLResponse(reading_page(source),headers={'Cache-Control':'private, no-store'})
@app.get(PREFIX+'/book')
async def book(req:Request):
    who(req);return HTMLResponse(reading_page(bundle['book.html']))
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

def w01_trial_link(u):
    if u['role']!='admin':return ''
    return f'<section><small>教研试读 · 仅管理员可见</small><h2><a href="{PREFIX}/week1-reading">第一周｜六科原著精读 →</a></h2><p>本周精读 · 臀推的肌电更高，九周后臀肌就长得更多吗？</p></section>'

@app.get(PREFIX+'/week1-reading')
async def w01_trial(req:Request):
    try:who(req,['admin'])
    except HTTPException as exc:
        if exc.status_code==401:return RedirectResponse(PREFIX+'/',303)
        raise
    source=r"""<!doctype html><html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>第一周｜六科原著精读</title>
<style>
*{box-sizing:border-box}html{scroll-behavior:smooth;--bg:#f5f4ed;--ink:#152f37;--accent:#00685d;--paper:#fffefa;--panel:#e6f1eb;--rule:#c9d6cf;color-scheme:light}html.dark{--bg:#131b23;--ink:#e1e8e9;--accent:#86d6be;--paper:#1b2731;--panel:#243943;--rule:#3d535e;color-scheme:dark}
body{margin:0;background:var(--bg);color:var(--ink);font:17px/1.85 system-ui,"PingFang SC",sans-serif}main,header{max-width:880px;margin:auto;padding:24px}header{padding-top:34px}header div{display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap}button,a{font:inherit;color:var(--accent);cursor:pointer}button{background:var(--paper);border:1px solid var(--rule);border-radius:20px;padding:4px 14px;font-size:14px}small,.tag{color:var(--accent);font-size:14px;font-weight:650;letter-spacing:.06em}h1,h2{font-family:Georgia,"Songti SC",serif;line-height:1.4}h1{font-size:clamp(32px,5vw,50px);margin:24px 0 12px}h2{font-size:clamp(23px,4vw,30px);margin:10px 0 20px}h3{font-size:19px;margin:26px 0 6px}p{margin:8px 0 15px}nav{display:flex;gap:6px 18px;flex-wrap:wrap;font-size:15px}section{padding:clamp(18px,4vw,38px);border:1px solid var(--rule);background:var(--paper);margin:0 0 24px;border-radius:14px;scroll-margin:14px}aside,blockquote,details{padding:14px 18px;background:var(--panel);border-radius:8px;margin:16px 0}aside{font-size:15px}blockquote{border-left:4px solid var(--accent)}summary{cursor:pointer;font-weight:600;color:var(--accent)}details p{margin-bottom:3px}section>a:last-child{font-size:14px}svg{width:100%;height:auto;color:var(--ink)}article{border-top:1px solid var(--rule);padding-top:14px;font-size:15px}a{overflow-wrap:anywhere;text-underline-offset:4px}textarea{font:inherit;width:100%;color:inherit;background:var(--bg);border:1px solid var(--rule);border-radius:8px;padding:10px}footer{font-size:14px;padding-bottom:36px}@media(max-width:550px){main,header{padding:14px}body{font-size:16px}}@media print{button,nav,textarea,section>a:last-child{display:none}section{break-before:page}details{break-inside:avoid}html.dark{--ink:black;--bg:white;--paper:white;--accent:#005958;--panel:white}}
</style>
<header id="top"><div><small>3HFIT　 /　讲师教培中心　 ·　试读</small><button id="mode" type="button">深夜阅读</button></div>
<h1>第一周｜六科原著精读</h1>
<p>一位会员问你，“我做臀推时臀部感觉更强，练九周以后，臀肌会比练深蹲长得更多吗？”请先想一想，哪一种证据会让你改变现在的答案。</p>
<p>本周先精读科学哲学。其余五科各找一段原文或一幅图，答出一个问题即可。六科预计共 90 分钟，可分两次读。周四带着一个没想通的地方来，不必准备整章讲解。</p>
<nav><a href="#ph">01 哲学</a><a href="#ps">02 科学哲学</a><a href="#bc">03 生物化学</a><a href="#fa">04 功能解剖学</a><a href="#sn">05 运动营养学</a><a href="#ep">06 运动生理学</a><a href="#group">小组讨论</a></nav></header>
<main>
<section id="ph"><div class="tag">01　哲学　 /　12 分钟</div>
<h2>泰勒斯赚到了钱，就能说明哲学有用吗？</h2>
<aside>周濂《打开》导论 002《哲学有什么用？》 · PDF 第 21–22 页。读「哲学的无用」开头，读到作者解释古希腊哲学与科学的关系。先找两处叙述中评价泰勒斯的标准。</aside>
<blockquote>“一谈起用处，人们的第一反应就是那种可以立竿见影的，最好还能够兑换成金钱的用处。”</blockquote>
<h3>原著导读</h3><p>第一个故事里，泰勒斯仰头看星星，失足掉进了井里。第二个故事里，据说他预见橄榄丰收，提前租下榨油机，赚了一笔钱。读到这里先停一下。假如你觉得他漂亮地回击了嘲笑他的人，你接受了对方的哪一个标准？</p>
<p>周濂接着替读者提出异议。预见丰收和判断供求，也许靠的是天文、农业和经济方面的知识。作者于是提醒我们，古希腊对自然的探究原本就在哲学的范围之内。把今天的学科分工套回去，会影响我们对这个故事的判断。</p>
<h3>教师追问</h3><p>即便承认哲学帮助了泰勒斯赚钱，也只说明它在这个例子里有助于获利。若要进一步断定凡是不能获利的学习都没有价值，还得替“收入是唯一标准”这个主张给出理由。</p>
<details><summary>自检　教练学会纠正一个错误解释，收入没变。能据此说学习无用吗？</summary><p>收入没有变化，只回答了收入问题。若教练希望向会员提供准确解释，还应查他原先错在哪里、现在能否解释清楚。请再提出一个你愿意采用的评价标准。</p></details><a href="#top">回到目录 ↑</a></section>
<section id="ps"><div class="tag">02　科学哲学　 /　30 分钟　 ·　本周精读</div>
<h2>臀推的肌电更高，九周后臀肌就长得更多吗？</h2>
<aside>查尔默斯《科学究竟是什么？》鲁旭东译 · 扫描版 PDF 第 48 页，第 1 章第 1 节「一种广泛持有的常识科学观」。只读第一段。圈出作者介绍的那种科学观，再判断他是在提出待讨论的观点，还是已经完成了论证。</aside>
<p>作者把一种很有吸引力的看法放到读者面前。科学从事实出发，事实似乎可以直接给出可靠的知识。本节先检验其中一步。两个人同意同一条记录，为什么仍可能对训练效果得出不同判断？</p>
<article><b>课堂选读论文 · 教师补充</b><br>Plotkin 等，2023，Frontiers in Physiology，14，1279170。<br><a href="https://www.frontiersin.org/journals/physiology/articles/10.3389/fphys.2023.1279170/full" target="_blank" rel="noopener noreferrer">打开论文全文与原图 ↗</a>　DOI 10.3389/fphys.2023.1279170<br>先找 Figure 1、4B 和 5B，暂时遮住摘要结论。HT 表示杠铃臀推，SQ 表示杠铃后蹲。</article>
<h3>第一遍　图 1 里谁做了哪个动作？</h3>
<p>参加者是缺乏训练经验的大学年龄青年。首次测试时，每个人都做了臀推和后蹲。随后按随机分组进行九周监督训练，两组安排相同的训练组数。完成研究的 34 人中，18 人在臀推组，16 人在后蹲组。</p>
<p>在纸上写下两行。第一行是同一个人做两个动作，第二行是两组人各练一种动作。等会儿每读一幅图，先判断它属于哪一行。</p>
<h3>第二遍　图 4B 的纵轴是什么？</h3>
<p>看左半边的平均值。表面肌电（sEMG）通过皮肤表面的电极记录电活动。图中每个点代表一位参与者的测量值。找臀大肌中部这一项，比较两种动作的平均幅度。这里没有人用尺子去量肌肉大小。</p>
<details><summary>先预测，再展开　哪一项更高？这时能否结束阅读？</summary><p>臀推时四个测点的平均肌电幅度都更高。注意图 4B 右边的峰值，结果并非每个部位都一样。即使平均值的差异很明确，我们仍需要检验一个假设，即首次测得较高的幅度能否预测数周后较多的肌肉增长。会员说的“感觉更强”又是另一种信息，这项测量没有直接检验主观感受。</p></details>
<h3>第三遍　图 5B 换了什么指标？</h3>
<p>找同一个部位，即臀大肌中部。研究者用磁共振成像（MRI）比较训练前后选定位置的肌肉横截面积。现在的单位是平方厘米。图中的点反映个人变化，不能把两组里变化最大的两个人挑出来代表全组。</p>
<svg viewBox="0 0 540 170" role="img" aria-label="臀大肌中部横截面积变化，后蹲减臀推估计差负0.5平方厘米，百分之95置信区间负4.0至正2.6"><g font-size="15" fill="currentColor"><text x="15" y="21">组间差估计 · 后蹲减臀推（cm²）</text><text x="15" y="50">偏向臀推</text><text x="525" y="50" text-anchor="end">偏向后蹲</text><path d="M30 113H510 M270 38V122" stroke="currentColor" opacity=".5"/><path d="M78 89H394.8 M78 81V97 M394.8 81V97" stroke="currentColor" stroke-width="3"/><circle cx="246" cy="89" r="7" fill="var(--accent)"/><text x="238" y="70" text-anchor="end">−0.5</text><text x="78" y="139" text-anchor="middle">−4.0</text><text x="270" y="139" text-anchor="middle">0</text><text x="395" y="139" text-anchor="middle">+2.6</text></g></svg>
<article>教师据论文 Results 中的组间估计重绘，非论文原图。点为两组经基线调整的变化差，横线为 95% 置信区间。两侧臀大肌中部面积合计。</article>
<details><summary>选读　负号能证明臀推胜出吗？</summary><p>作者用后蹲减臀推，所以 −0.5 cm² 的点估计略偏向臀推。区间从 −4.0 到 +2.6 cm²，跨过零。数据还容许两个方向的差异。这里没有充分依据宣布哪组更好，也不能据此断定两种练法严格等效。这个区间描述组间差的估计精度，不能拿它预测某位会员的增长范围。</p></details>
<h3>回到查尔默斯</h3><p>“臀推时平均肌电更高”和“臀推能带来更多增长”之间，藏着一个关于预测能力的假设。作者用另一次测量来检验它。我们可以接受第一次测量的结果，同时对后一个结论保留意见。</p>
<details><summary>合上论文　如果只能给会员说两句话，你怎么说？</summary><p>这项研究里，臀推时记录到的臀部平均肌电更高。九周后，两组的臀肌增长总体相近，单靠一次肌电记录，还不能替你选出更增肌的动作。</p><p>换题试试：若关心的是后蹲最大力量，应该翻到哪幅图？看图 7 的后蹲三次最大负重（3RM），并说清它与一次最大负重的区别。</p></details><a href="#top">回到目录 ↑</a></section>
<section id="bc"><div class="tag">03　生物化学　 /　12 分钟</div>
<h2>图里的六个小点，怎样告诉你这是碳？</h2>
<aside>MacLaren 与 Morton《Biochemistry for Sport and Exercise Metabolism》第 3 章，印刷页 33–34，PDF 第 51–52 页。读图 3.1 及图前解释电子层的一段。</aside>
<h3>先遮住图注，分两次数</h3><p>第一次数原子核里的质子（proton），第二次数核外的电子（electron）。再读图注核对。图中还有六个中子（neutron）。这三个数碰巧相同，判断元素身份却只用到其中一个。</p>
<p>质子数决定元素。六个质子就确定了碳。每个质子带一个单位正电荷，每个电子带一个单位负电荷，中子不带电。这张图里正负电荷刚好相抵。再回到上一页，找作者为什么提醒读者谨慎理解圆圈。它帮助我们数电子层，不能当成电子沿固定圆形轨道运动的照片。</p>
<details><summary>教师练习　分别拿走一个电子和一个中子，哪一次会改变净电荷？</summary><p>从原图分别出发。拿走一个电子，剩六个质子、五个电子，净电荷为 +1。只拿走一个中子，电荷仍为零，质量数变了。两次都还是碳。能分清“什么元素”和“带多少电”就可以停下来。</p></details><a href="#top">回到目录 ↑</a></section>
<section id="fa"><div class="tag">04　功能解剖学　 /　14 分钟</div>
<h2>小腿没向后摆，也能发生屈膝吗？</h2>
<aside>Neumann《Kinesiology of the Musculoskeletal System》第 3 版，第 1 章印刷页 5–7，分卷 PDF 第 25–27 页。先看图 1.4 的矢状面，再比较图 1.6 A、B。只追踪膝关节。</aside>
<h3>两幅图先找相对固定的一段</h3><p>靠近躯干的股骨为近端骨段，胫骨为远端骨段。图 1.6 A 里，注意胫骨相对股骨的运动。换到 B，用手遮住上半身，观察股骨相对胫骨的运动。两幅图都在描述屈膝。若把“小腿向后摆”背成屈膝的定义，第二幅图就很难解释。</p>
<p>把图 1.4 想象成一张透明纸，放到人体侧面。屈伸主要在矢状面内描述，简化模型中的转轴大致左右贯穿膝部。平面帮助你描述运动方向，轴帮助你说明绕哪里转。</p>
<details><summary>教师练习　深蹲下行时脚掌没有移位，可以断定胫骨静止吗？</summary><p>不能。脚掌留在地上时，胫骨仍可以相对地面前倾。判断膝是否屈曲，要比较股骨与胫骨的相对位置。真实深蹲中两段都可以动。图里的固定条件是为了看清关系。</p></details><a href="#top">回到目录 ↑</a></section>
<section id="sn"><div class="tag">05　运动营养学　 /　10 分钟</div>
<h2>水不提供热量，为什么也算营养素？</h2>
<aside>Jeukendrup 与 Gleeson《Sport Nutrition》第 2 版，第 1 章印刷页 2，PDF 第 16 页。先读开头对 nutrient 的定义，再看 Function of Nutrients 下的分类。</aside>
<h3>把定义留在眼前，再读分类</h3><p>作者从某种物质在体内承担的功能来解释营养素。读到供能这一项时，先别合书。继续找构成组织、调节生理过程的例子。再回来看水，问问自己，如果把“有热量”写进营养素的必要条件，会把哪些物质排除在外？</p><p>教师举例：牛奶作为食物，可以同时提供水、蛋白质和钙。同一种食物含有多种营养素，同一种营养素也可能承担多项功能。因此，读食品标签时要先确定自己在比较哪一项。</p>
<details><summary>换一个例子　两种饮料热量相同，能否推断钠含量相同？</summary><p>不能。能量栏没有给出钠含量。先查钠这一行，再核对两边是按每份还是按每 100 毫升标示。即便换算到相同体积，两项信息仍要分别比较。</p></details><a href="#top">回到目录 ↑</a></section>
<section id="ep"><div class="tag">06　运动生理学　 /　12 分钟</div>
<h2>运动时心率升高，练了六周心率又降低，矛盾吗？</h2>
<aside>Powers 等《Exercise Physiology: Theory and Application to Fitness and Performance》2026 版，第 0 章 PDF 第 26 页开头。找到 single bout 和 repeated bouts，标出两种不同的时间范围。</aside>
<h3>教师算例　先选比较对象</h3><p>同一位学员，第一次骑车前静坐心率为 70 次/分，100 W 骑到第 6 分钟为 140 次/分。六周后在相同设备上，以相同功率骑到第 6 分钟，心率为 130 次/分。以上均为练习数据。</p>
<p>第一次从静坐到骑行，心率增加 70 次/分。这个差值描述一次运动中的反应。把两次骑行放在一起，同功率下的心率下降 10 次/分。这个变化值得进一步考察，解释时还要核对环境温度、测试前状态和测量方法等条件。</p>
<details><summary>自检　能算出第二次从静坐到运动的心率升幅吗？</summary><p>还缺第二次测试前的静坐心率。把第一次的 70 直接拿来用，就暗中假定两天的静坐心率相同。回头看臀推论文，想想为什么作者先做训练前测量。</p></details><a href="#top">回到目录 ↑</a></section>
<section id="group"><div class="tag">周四　 /　小组讨论</div><h2>如果论文只发表了图 4，你会删掉建议里的哪几个字？</h2>
<blockquote>“这项研究中，臀推的平均肌电幅度更高，所以你练臀推一定会比练深蹲增肌更多。”</blockquote>
<p>先独立改写一句话。再请同伴读图 5B，比较两人的改法。有人只删了“一定”，有人把“所以”后面整句划掉。请各自说明保留下来的判断靠哪一个测量结果支持。</p>
<label for="notes">我的第一遍判断与读图后的修改</label>
<textarea id="notes" rows="4" placeholder="我原先认为……读到图……以后，我改成……还想问……"></textarea>
<small>只作临时草稿，离开或刷新后不保留，不会提交给老师。</small>
<details><summary>讨论后再看　教师参考</summary><p>若只有图 4，删掉“所以”及之后的推断最稳妥。仅删掉“一定”，仍然把一次肌电比较当成增肌优势的依据。补上图 5 后可以报告两组在这九周的实际观察结果，并说明估计仍有不确定性。若有人提出肌电能够预测另一种训练条件下的增长，请他说出具体条件和检验办法。</p></details>
<article>读到一半也可以参加讨论。带来原书页码或论文图号，说清你理解到了哪一步。阅读结束后，记下实际用时和最费解的一句，供下次调整。</article><a href="#top">回到目录 ↑</a></section>
<footer>3HFIT　/　第一周　·　原著精读试读版 01<br>书页按本期指定版本标示。原著导读和教师解读均为中文转述，引号内的周濂原句为短引。课堂案例与论文实测数据分别标明。本页供比较阅读，原工作台的提交记录及要求不变。</footer></main>
<script>
const mode=document.getElementById('mode');
function theme(d){document.documentElement.classList.toggle('dark',d);mode.textContent=d?'日间阅读':'深夜阅读';mode.setAttribute('aria-pressed',String(d))}
theme(window.matchMedia('(prefers-color-scheme: dark)').matches);
mode.onclick=()=>theme(!document.documentElement.classList.contains('dark'));
</script></html>
"""
    source=source.replace('<div><small>3HFIT',f'<div><a href="{PREFIX}/admin">← 管理首页</a><small>3HFIT',1)
    return HTMLResponse(source,headers={'Cache-Control':'private, no-store'})

def inbox_preview(u):
    if u['role']!='admin':return ''
    from urllib.parse import quote
    with db() as c:rows=inbox_rows(c)
    parts=[f'''<section id="latest-messages" style="border-top:4px solid #177569;overflow-wrap:anywhere">
    <div class="row"><h2 style="margin:0">学员留言 · 本周 {len(rows)} 条</h2>
    <a href="{PREFIX}/inbox">查看全部与搜索 →</a><a href="{PREFIX}/admin">刷新留言</a></div>
    <small>仅管理员可见 · 北京时间 · 投屏前请隐藏留言</small>''']
    if not rows:
        return ''.join(parts)+'<p>本周暂无学员留言。</p></section>'
    parts.append('<details open><summary style="cursor:pointer">显示或隐藏最新留言</summary>')
    for title,kinds in [('个人留言',('个人留言',)),('小组公开发言',('本组公开研讨成果','本组公开回应')),('组内讨论',('组内讨论',))]:
        items=[r for r in rows if r[5] in kinds]
        if not items:continue
        parts.append(f'<h3>{title} · {len(items)} 条</h3>')
        for _,date,uid,name,grp,kind,subject,body in items[:2]:
            body=str(body).strip()
            parts.append(f'<article style="border-top:1px solid #88999855;padding:12px 0"><b>{esc(grp)} · {esc(name)}</b>　<small>{esc(kind)} · {esc(date)}</small>')
            if subject:parts.append(f'<div><strong>{esc(subject)}</strong></div>')
            if len(body)>120 or body.count(chr(10))>3:
                preview=' '.join(body.split())[:120]
                parts.append(f'<details><summary style="cursor:pointer">{esc(preview)}…　<strong>展开全文</strong></summary><div style="white-space:pre-wrap">{esc(body)}</div></details>')
            else:parts.append(f'<div style="white-space:pre-wrap">{esc(body)}</div>')
            if kind=='个人留言':
                parts.append(f'<a href="{PREFIX}/record/{quote(str(uid),safe="")}#reply">私下回复该学员</a>')
            parts.append('</article>')
    return ''.join(parts)+'</details></section>'

def inbox_link(u):
    if u['role']!='admin':return ''
    return f'<section><a style="font-size:20px;font-weight:bold" href="{PREFIX}/inbox">学员留言 →</a>　个人留言、组长发言与组内讨论</section>'

def inbox_rows(c):
    rows=[]
    def add(a,kind,subject,body,stamp):
        if not str(body or '').strip():return
        try:
            dt=datetime.fromisoformat(str(stamp).replace('Z','+00:00'))
            if not dt.tzinfo:dt=dt.replace(tzinfo=ZoneInfo('Asia/Shanghai'))
            local=dt.astimezone(ZoneInfo('Asia/Shanghai'))
            key=local.timestamp()
            date=local.strftime('%Y-%m-%d %H:%M')
        except (ValueError,OverflowError,OSError):
            key=0
            date=str(stamp or '时间未记录')
        rows.append((key,date,a['id'],a['name'],a['grp'],kind,subject,body))
    for a in c.execute("""SELECT a.id,a.name,a.grp,d.body FROM accounts a
        JOIN drafts d ON a.id=d.account_id WHERE a.role IN ('student','leader') AND d.week=?""",(WEEK,)):
        for m in json.loads(a['body']).get('messages') or []:
            if isinstance(m,dict):add(a,'个人留言',m.get('subject'),m.get('text'),m.get('time'))
    labels={'minutes':'本组公开研讨成果','response':'本组公开回应','group':'组内讨论'}
    for a in c.execute("""SELECT a.id,a.name,d.grp,d.kind,d.body,d.created FROM accounts a
        JOIN discussions d ON a.id=d.account_id WHERE a.role IN ('student','leader')
        AND d.week=? AND d.kind IN ('group','minutes','response')""",(WEEK,)):
        add(a,labels[a['kind']],'',a['body'],a['created'])
    return sorted(rows,key=lambda r:r[0],reverse=True)

@app.get(PREFIX+'/inbox')
async def academy_inbox(req:Request):
    u=who(req,['admin'])
    with db() as c:rows=inbox_rows(c)
    out=f'''<div class="row"><a href="{PREFIX}/admin">返回管理后台</a><a href="{PREFIX}/inbox">刷新留言</a></div>
    <section><h2>本周学员留言 · {len(rows)} 条</h2>
    <p>按留言时间倒序显示（北京时间）。个人留言和组内讨论请勿投屏。跨组评价请到<a href="{PREFIX}/discussion#private">学术研讨区</a>单独查看。</p>
    <label>搜索姓名、组别或内容<input type="search" id="findMsg" placeholder="输入关键词"></label>
    <label>留言类型<select id="kindMsg"><option value="">全部类型</option><option>个人留言</option><option>本组公开研讨成果</option><option>本组公开回应</option><option>组内讨论</option></select></label>
    <p aria-live="polite" id="countMsg"></p></section>'''
    from urllib.parse import quote
    cards=[]
    for _,date,uid,name,grp,kind,subject,body in rows:
        action=(f'<a href="{PREFIX}/record/{quote(str(uid),safe="")}#reply">私下回复该学员</a>' if kind=='个人留言'
                else f'<a href="{PREFIX}/discussion#items">查看研讨区</a>')
        cards.append(f'''<section data-inbox="{esc(kind)}" style="overflow-wrap:anywhere">
        <b>{esc(grp)} · {esc(name)}</b>　{esc(kind)}　<small>{esc(date)}</small>
        <div>{esc(subject)}</div><p style="white-space:pre-wrap">{esc(body)}</p>{action}</section>''')
    js="""const search=document.getElementById('findMsg'),kind=document.getElementById('kindMsg');
    function filterInbox(){
      let count=0;
      const q=search.value.trim().toLowerCase();
      document.querySelectorAll('[data-inbox]').forEach(card=>{
        card.hidden=!!((kind.value && card.dataset.inbox!==kind.value)||!card.textContent.toLowerCase().includes(q));
        if(!card.hidden) count++;
      });
      document.getElementById('countMsg').textContent=count?'当前显示 '+count+' 条':'暂无符合条件的留言';
    }
    search.oninput=filterInbox;kind.onchange=filterInbox;filterInbox();"""
    response=page('学员留言',out+''.join(cards),u,js)
    response.headers['Cache-Control']='private, no-store'
    return response

@app.get(PREFIX+'/admin')
async def admin(req:Request):
    try:u=who(req,['admin','mentor'])
    except HTTPException as exc:
        if exc.status_code==401 and 'text/html' in req.headers.get('accept',''):return RedirectResponse(PREFIX+'/',303)
        raise
    content='<div class="row"><a href="'+PREFIX+'/staff">教师工作台</a><a href="'+PREFIX+'/discussion">学术研讨区</a><button id="reload">刷新</button></div><p class="muted">客观题成绩以正式提交时的服务器记录为准；出勤为学员自报，非会议软件自动签到。只显示有权限的学员。</p><section><div id="stats" class="grid"></div></section><section class="scroll"><table><thead><tr><th>学员 / 小组</th><th>本周作业</th><th>客观题</th><th>自评报告</th><th>最近保存</th><th>学业记录</th></tr></thead><tbody id="roster"></tbody></table><p id="msg" class="err"></p></section>'
    js='''const E=s=>String(s??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));async function refresh(){try{let {students}=await api('/api/students');let completed=0,review=0,counts=0;let rows=students.map(s=>{let last={};for(let r of s.receipts)if(r.category==='assignment')last[r.subject]=r;let a=Object.values(last),n=a.length,score=a.reduce((v,r)=>v+r.data.score,0);counts+=n;completed+=n===6;let rv=s.receipts.some(r=>r.category==='review');review+=rv;return `<tr><td>${E(s.name)} / ${E(s.groupName)}</td><td>${n}/6章${a.some(x=>x.late)?' · 有迟交':''}</td><td>${n?score+'/'+n*11:'待提交'}</td><td>${rv?'已提交':'待提交'}</td><td>${E(s.exported||'暂无保存')}</td><td><a href="${cfg.prefix}/record/${encodeURIComponent(s.id)}">查看</a></td></tr>`});document.getElementById('roster').innerHTML=rows.join('')||'<tr><td colspan="6">暂无学员</td></tr>';document.getElementById('stats').innerHTML=`<div>学员<div class="metric">${students.length}</div></div><div>六科全部提交<div class="metric">${completed}</div></div><div>已提交章节<div class="metric">${counts}</div></div><div>自评报告<div class="metric">${review}</div></div>`;document.getElementById('msg').textContent=''}catch(e){document.getElementById('msg').textContent=e.message}}document.getElementById('reload').onclick=()=>location.reload();refresh();'''
    if u['role']=='admin':content=progress_panel()+'<section><a href="/academy/enrol">试运行通知 · 小组与邀请码 · 账号管理</a>　<a href="/emergence-admin">温故知新历史评价</a></section>'+content
    return page('第一周 · 教培管理后台',inbox_preview(u)+w01_trial_link(u)+REF_STYLE+ref_panel()+seminar_staff_link()+content,u,js)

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
    source=bundle['staff.html'].replace('<body>','<body>'+inbox_link(u)+seminar_staff_link(),1);source=source.replace('<script>','<script>window.ONLINE='+safejson(cfg)+';</script><script>',1).replace('</body>','<script src="'+PREFIX+'/asset/staff.js"></script></body>')
    # Separate local cache per authenticated account; remove cached student records on each reload.
    source=source.replace("const KEY='3hfit-w01-v2-staff'","const KEY='3hfit-w01-online-staff-'+ONLINE.user.id")
    source=source.replace("let current='';","let current='';st.students=[];st.replies=[];",1)
    return HTMLResponse(reading_page(source),headers={'Cache-Control':'private, no-store'})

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

# Individual seminar: independent storage, academy identity and permissions.
from contextlib import closing
SEMINAR_DB=DATA.with_name("academy-w01-seminar.sqlite3")
def seminar_init():
    raw=base64.b64decode((ROOT/'seminar.dat').read_bytes())
    payload=AESGCM(bytes.fromhex(os.environ['W01_SEMINAR_KEY'])).decrypt(raw[:12],raw[12:],b'W01-seminar')
    with closing(sqlite3.connect(SEMINAR_DB,timeout=10)) as c:
        c.execute('CREATE TABLE IF NOT EXISTS answers(uid TEXT PRIMARY KEY, rev INTEGER NOT NULL, payload TEXT NOT NULL, receipt TEXT UNIQUE, updated TEXT NOT NULL)')
    os.chmod(SEMINAR_DB,0o600)
    return json.loads(gzip.decompress(payload))
try:
    SEM_HTML,SEM_FIELDS,SEM_TITLES=seminar_init()
except Exception as e:
    SEM_HTML=None
    print('W01_SEMINAR_DISABLED',type(e).__name__,flush=True)

def seminar_read(uid):
    with closing(sqlite3.connect(SEMINAR_DB)) as c:
        row=c.execute('SELECT rev,payload,receipt FROM answers WHERE uid=?',(uid,)).fetchone()
    return {'revision':row[0],'answers':json.loads(row[1]),'receipt':row[2]} if row else {'revision':0,'answers':{},'receipt':None}

def seminar_card(u,source):
    if not SEM_HTML:return source
    try:state=seminar_read(u['id'])
    except sqlite3.Error:return source
    n=sum(bool(state['answers'].get(k,'').strip()) for k,i,t,opt,kind in SEM_FIELDS if not opt)
    label='查看答卷' if state['receipt'] else '继续作答' if state['revision'] else '进入研讨'
    start='#work' if state['revision'] else ''
    status='已提交' if state['receipt'] else '待提交' if n==9 else '草稿' if state['revision'] else '未开始'
    card=f"""<div class="w01seminar" style="margin:16px 0 22px;padding:clamp(18px,3vw,31px);border-radius:9px;background:#103c36;color:#fff;position:relative;overflow:hidden">
    <svg viewBox="0 0 260 220" aria-hidden="true" style="position:absolute;right:2%;width:26%;height:84%;top:8%;pointer-events:none" fill="none" stroke="#9dc598" opacity=".65">{''.join(f'<circle cx="{x}" cy="110" r="{r}"/>' for x in [91,169] for r in range(32,91,10))}</svg>
    <div style="position:relative"><small style="color:#daefa5">第一讲课后研讨　/　个人作业</small>
    <div style="font-size:clamp(20px,3vw,28px);font-weight:700;margin:8px 0">第一周学术讨论<wbr>（新增部分）</div>
    <div>已完成 {n} / 9 组　<progress value="{n}" max="9" style="width:88px;accent-color:#d6eea7"></progress>　{status}</div>
    <div style="margin:16px 0"><a href="{PREFIX}/w01-seminar{start}" style="display:inline-block;background:#d6eea7;color:#103c36;padding:9px 15px;border-radius:5px;font-weight:bold">{label} →</a>　<a style="color:white;text-decoration:underline" href="{PREFIX}/w01-seminar#method">提交说明</a></div>
    <small>北京时间 · 被 @ 的同学 12 月 19 日 06:30 前，其他同学 12 月 20 日 23:59 前。仅提交个人答卷。</small></div></div>"""
    for tab in ['home','assignment']:
        pat=r'(<section[^>]*id="v-'+tab+r'"[^>]*>\s*<div class="hero">.*?</h1>.*?</div>)'
        source=re.sub(pat,lambda m:m[1]+card,source,count=1,flags=re.S)
    return source

def seminar_staff_link():
    return f"""<div style="padding:18px;background:#103c36;color:white;display:flex;flex-wrap:wrap;gap:14px;align-items:center;justify-content:center"><strong>第一周学术讨论（新增部分）</strong>
    <a style="background:#d6eea7;color:#103c36;font-weight:bold;padding:9px 14px;border-radius:5px" href="{PREFIX}/w01-seminar">预览研讨全文 →</a>
    <a style="color:white;text-decoration:underline" href="{PREFIX}/w01-seminar/answers">查看个人答卷</a></div>""" if SEM_HTML else ''

def staff_seminar_preview():
    source=SEM_HTML.replace('@@ROOT@@',PREFIX).replace('@@CONFIG@@',safejson(dict(answers={},name='教师预览',revision=0,receipt=None)))
    source=source.replace(f'href="{PREFIX}/student">← 返回学员工作台',f'href="{PREFIX}/admin">← 返回管理后台').replace('<div id="receipt"', '<div style="padding:10px 5%;color:#d6eea7">教师预览 · 可试填，不保存、不提交　<a style="color:white" href="'+PREFIX+'/w01-seminar/answers">查看个人答卷 →</a></div><div id="receipt"')
    source=source.replace('系统已识别登录账号。草稿自动保存，正式提交后教师可查看。','教师预览 · 试填内容仅在当前页面有效。').replace('核对并提交','预览试填内容').replace('提交成功后请核对回执。提交后答卷锁定。','').replace('提交成功后请核对回执。正式提交后答卷锁定。','本页仅供教师预览，不计入提交记录。')
    source=source[:source.index('function send(final)')]+source[source.index("window.addEventListener('pageshow'"):]
    source=source[:source.index('function save(){')]+"function save(){status='教师预览 · 不保存';update()}"+source[source.index('function go(i){'):]
    source=source.replace("$('confirm').hidden=locked;","$('confirm').hidden=true;")
    source=source[:source.index("$('confirm').onclick=")]+"render();</script></html>"
    return HTMLResponse(source,headers={'Cache-Control':'no-store'})

@app.get(PREFIX+'/w01-seminar')
async def seminar_form(req:Request):
    if not SEM_HTML:raise HTTPException(503,'研讨暂不可用')
    try:u=who(req,['student','leader','admin','mentor'])
    except HTTPException as exc:
        if exc.status_code==401 and director(req):return staff_seminar_preview()
        if exc.status_code==401 and 'text/html' in req.headers.get('accept',''):return RedirectResponse(PREFIX+'/',303)
        raise
    if u['role'] in ('admin','mentor'):return staff_seminar_preview()
    config=dict(seminar_read(u['id']),name=u['name'],csrf=u['csrf'])
    return HTMLResponse(SEM_HTML.replace('@@ROOT@@',PREFIX).replace('@@CONFIG@@',safejson(config)),headers={'Cache-Control':'no-store'})

@app.post(PREFIX+'/api/w01-seminar')
async def seminar_save(req:Request):
    u=who(req,['student','leader']);csrf(req,u)
    if not SEM_HTML:raise HTTPException(503)
    obj=await body_json(req,900000)
    a=obj.get('answers');rev=obj.get('revision');final=obj.get('final')
    if type(a)!=dict or type(rev)!=int or type(final)!=bool or set(a)-{f[0] for f in SEM_FIELDS}:raise HTTPException(400,'答卷格式错误')
    for k,i,t,opt,kind in SEM_FIELDS:
        v=a.get(k,'')
        if k in a and kind=='multi':
            if type(v)!=list or len(v)>40 or any(type(w)!=str or len(w)>3000 for w in v):raise HTTPException(400,'选项格式错误')
        elif type(v)!=str or len(v)>30000:raise HTTPException(400,'请检查内容，单项限三万字')
        if final and not opt and not v.strip():raise HTTPException(400,'请完成全部九组回答')
    uid=u['id'];payload=enc(a);receipt=secrets.token_hex(10) if final else None
    with closing(sqlite3.connect(SEMINAR_DB,timeout=10)) as c, c:
        c.execute('BEGIN IMMEDIATE')
        row=c.execute('SELECT rev,payload,receipt FROM answers WHERE uid=?',(uid,)).fetchone()
        if row and row[2]:
            if final and json.loads(row[1])==a:return {'receipt':row[2],'revision':row[0]}
            raise HTTPException(409,'已有正式答卷，请刷新查看')
        if rev!=(row[0] if row else 0):raise HTTPException(409,'草稿版本已变化，请导出后刷新核对')
        c.execute('INSERT INTO answers VALUES(?,?,?,?,?) ON CONFLICT(uid) DO UPDATE SET rev=excluded.rev,payload=excluded.payload,receipt=excluded.receipt,updated=excluded.updated',(uid,rev+1,payload,receipt,now()))
    return {'revision':rev+1,'receipt':receipt}

@app.get(PREFIX+'/w01-seminar/answers')
async def seminar_answers(req:Request,uid:str='',group:str='',question:int=0):
    u=who(req,['admin','mentor'])
    if not SEM_HTML:raise HTTPException(503)
    with db() as c:
        users=[dict(t) for t in c.execute("SELECT id,name,grp,login FROM accounts WHERE role IN ('student','leader') AND active=1 ORDER BY grp,name") if can_staff(u,t)]
    path=PREFIX+'/w01-seminar/answers'
    body=f'<a href="{PREFIX}/admin">← 教培管理后台</a>　<a href="{PREFIX}/w01-seminar">预览研讨全文 →</a><h2>第一周学术讨论 · 个人答卷</h2>'
    if uid and not any(t['id']==uid for t in users):raise HTTPException(403)
    def option(k,v,current):return f'<option value="{esc(str(k))}" {"selected" if k==current else ""}>{esc(v)}</option>'
    body+='<form><select name="group">'+option('','全部小组',group)+''.join(option(g,g,group) for g in sorted(set(t['grp'] for t in users)))+'</select> <select name="question">'+option(0,'全部题组',question)+''.join(option(i+1,str(i+1)+' · '+t,question) for i,t in enumerate(SEM_TITLES))+'</select> <button>筛选</button></form>'
    shown=[t for t in users if (not uid or uid==t['id']) and (not group or t['grp']==group)]
    if uid:body+=f'<p><a href="{path}">返回全班列表</a></p>'
    with closing(sqlite3.connect(SEMINAR_DB)) as c:
        rows={r[0]:r[1:] for r in c.execute('SELECT uid,receipt,updated FROM answers WHERE receipt IS NOT NULL')}
    body+=f'<p>已提交 {sum(t["id"] in rows for t in shown)} / {len(shown)} 人 · 仅显示正式答卷</p>'
    for t in shown:
        k=t['id'];title=esc(t['grp']+' · '+t['name']+' · '+t['login'])
        if k not in rows:
            body+=f'<p>{title}　未提交</p>';continue
        stamp=datetime.fromisoformat(rows[k][1]).astimezone(ZoneInfo('Asia/Shanghai')).strftime('%m-%d %H:%M')
        body+=f'<section><a href="{path}?uid={esc(k)}"><b>{title}</b>　查看完整答卷 →</a><p>已提交 · 北京时间 {stamp} · 回执 {esc(rows[k][0])}</p>'
        if uid or question:
            a=seminar_read(k)['answers']
            for i,topic in enumerate(SEM_TITLES+['反思与提问']):
                if question and i!=question-1:continue
                content=''
                for key,num,label,opt,kind in SEM_FIELDS:
                    if num!=i or not a.get(key):continue
                    v=a[key];v='、'.join(v) if isinstance(v,list) else v
                    content+=f'<p><b>{esc(label)}</b></p><div style="white-space:pre-wrap;overflow-wrap:anywhere">{esc(v)}</div>'
                if content:body+=f'<h3>{esc(topic)}</h3>'+content
        body+='</section>'
    return page('第一周学术讨论',body,u)

def seminar_verify_release():
    import subprocess,threading
    def run():
        try:
            result=subprocess.run([sys.executable,str(ROOT/'seminar_check.py')],timeout=75,capture_output=True,text=True)
            if result.returncode==0 and 'STAFF_PREVIEW_OK' in result.stdout and 'W01_SEMINAR_SMOKE_OK' in result.stdout:
                print('W01_SEMINAR_SMOKE_OK preview=pass students=2 answers=18 teacher=pass isolation=pass previous=unchanged',flush=True)
            else:
                frames=re.findall(r'seminar_check.py", line (\d+)',result.stderr)
                print('W01_SEMINAR_SMOKE_FAILED steps='+','.join(frames),flush=True)
        except Exception as ex:
            print('W01_SEMINAR_SMOKE_ERROR',type(ex).__name__,flush=True)
    threading.Thread(target=run,daemon=True).start()

if __name__.endswith('.academy') and SEM_HTML:
    seminar_verify_release()

if __name__.endswith('.academy'):
    _ref_check=add_ref_panel(bundle['student.html'],ref_panel({}))
    print('W01_READING_CHECK panels=%d controls=%d' % (_ref_check.count('<details class=\"w01refs\">'),_ref_check.count(' data-refitem=')),flush=True)
    del _ref_check
