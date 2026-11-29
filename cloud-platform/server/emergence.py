from __future__ import annotations
import csv, io, json, os, re, secrets, sqlite3, time
from pathlib import Path
from fastapi import Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

GROUPS=("第一组","第二组","第三组","第四组","第五组")
PEER_MAX=(5,5,5)
PERSON_MAX=(35,25,20,20)
TEACHER_MAX=(30,25,20,15,10)

def register_emergence(app,db,user,error,root):
    def init():
        with db() as c:
            c.execute("""CREATE TABLE IF NOT EXISTS emergence_records(
              id TEXT PRIMARY KEY,kind TEXT NOT NULL,lesson INTEGER NOT NULL,
              author TEXT NOT NULL,group_name TEXT NOT NULL,target TEXT NOT NULL,
              subject TEXT NOT NULL,data TEXT NOT NULL,created_at INTEGER NOT NULL,
              updated_at INTEGER NOT NULL,feedback TEXT NOT NULL DEFAULT '',
              review_status TEXT NOT NULL DEFAULT '待评阅')""")
            c.execute("CREATE INDEX IF NOT EXISTS emergence_recent ON emergence_records(updated_at DESC)")
            c.execute("""CREATE TABLE IF NOT EXISTS emergence_attempts(
              ip TEXT NOT NULL, ts INTEGER NOT NULL)""")
    init()
    def check_admin(req):
        u=user(req)
        if u["role"]!="admin":error(403,"只有课程管理员可以查看和评阅")
        return u
    def clean(v,limit=100):
        if not isinstance(v,str):error(400,"请填写正确的文字内容")
        v=v.strip()
        if len(v)>limit:error(400,"内容过长，请缩短")
        return v
    def required(v,limit=80):
        v=clean(v,limit)
        if not v:error(400,"请填写姓名、组别及必要评价")
        return v
    def validate_scores(payload,limits):
        scores=payload.get("scores")
        if not isinstance(scores,list) or len(scores)!=len(limits) or any(type(s)!=int or not 0<=s<=limit for s,limit in zip(scores,limits)):
            error(400,"请完成全部评分项目")
        evidence=payload.get("evidence")
        if not isinstance(evidence,list) or len(evidence)!=len(limits) or any(not isinstance(t,str) or not t.strip() or len(t)>1200 for t in evidence):
            error(400,"每项评分请写明具体课堂观察依据")
        return scores,evidence
    async def receive(req,limit=16000):
        data=await req.body()
        if len(data)>limit:error(413,"内容过长")
        try:
            p=json.loads(data)
        except Exception:error(400,"提交格式不正确")
        if not isinstance(p,dict):error(400,"提交内容不正确")
        return p
    @app.get("/emergence")
    def emergence_form():
        return HTMLResponse((root/"web"/"emergence.html").read_text("utf8"),headers={"Cache-Control":"no-store"})
    @app.get("/emergence-admin")
    def emergence_admin_page(req:Request):
        u=user(req,True)
        if not u:return RedirectResponse("/?return_to=/emergence-admin",status_code=303)
        if u["role"]!="admin":error(403,"只有课程管理员可以查看")
        return HTMLResponse((root/"web"/"emergence-admin.html").read_text("utf8"),headers={"Cache-Control":"no-store"})
    @app.post("/api/emergence/submit")
    async def emergence_submit(req:Request):
        p=await receive(req)
        access=os.getenv("EMERGENCE_REVIEW_CODE","")
        if len(access)<10:error(503,"线上研习提交暂未开放")
        code=clean(p.get("access_code",""),120)
        if not secrets.compare_digest(code,access):error(403,"研习邀请码不正确")
        ip=(req.client.host if req.client else "unknown")
        now=int(time.time())
        with db() as c:
            c.execute("BEGIN IMMEDIATE")
            c.execute("DELETE FROM emergence_attempts WHERE ts<?",(now-3600,))
            count=c.execute("SELECT COUNT(*) AS n FROM emergence_attempts WHERE ip=? AND ts>?",(ip,now-600)).fetchone()["n"]
            if count>=30:error(429,"提交过于频繁，请稍后再试")
            c.execute("INSERT INTO emergence_attempts(ip,ts) VALUES(?,?)",(ip,now))
            kind=p.get("kind")
            if kind not in ("peer","person"):error(400,"评价类型不正确")
            try:lesson=int(p.get("lesson"))
            except (ValueError,TypeError):error(400,"请选择课次")
            if not 1<=lesson<=10:error(400,"只能选择 Lesson 01—10")
            group=required(p.get("group",""))
            if group not in GROUPS:error(400,"请选择五组之一")
            author=required(p.get("author",""))
            target=required(p.get("target",""))
            subject=required(p.get("subject",""))
            if kind=="peer":
                if target not in GROUPS or target==group:error(400,"互评必须选择其他授课组")
                validate_scores(p,PEER_MAX)
                if not clean(p.get("recommended",""),80) or not clean(p.get("recommend_reason",""),1200):
                    error(400,"请填写印象最深的学员及具体原因")
            else:
                if target not in GROUPS:error(400,"小组信息不正确")
                validate_scores(p,PERSON_MAX)
            for field in ("comment","next_task","recommend_reason"):
                if field in p:clean(p[field],2000)
            safe={k:v for k,v in p.items() if k not in ("access_code",)}
            record_id=secrets.token_hex(12)
            c.execute("""INSERT INTO emergence_records
              (id,kind,lesson,author,group_name,target,subject,data,created_at,updated_at)
              VALUES(?,?,?,?,?,?,?,?,?,?)""",
              (record_id,kind,lesson,author,group,target,subject,json.dumps(safe,ensure_ascii=False),now,now))
            c.execute("COMMIT")
        return {"ok":True,"record_id":record_id,"submitted_at":now,"message":"已保存到3HFIT温故知新后台"}
    @app.get("/api/emergence/admin")
    def emergence_records(req:Request):
        check_admin(req)
        with db() as c:
            rows=c.execute("SELECT * FROM emergence_records ORDER BY created_at DESC LIMIT 2500").fetchall()
        return {"rows":[dict(r)|{"data":json.loads(r["data"])} for r in rows]}
    @app.post("/api/emergence/admin/teacher")
    async def emergence_teacher(req:Request):
        u=check_admin(req)
        p=await receive(req)
        try:lesson=int(p.get("lesson"))
        except (TypeError,ValueError):error(400,"课次不正确")
        group=required(p.get("target",""))
        if group not in GROUPS or not 1<=lesson<=10:error(400,"小组或课次错误")
        validate_scores(p,TEACHER_MAX)
        if p.get("bonus_given") and not clean(p.get("bonus_evidence",""),1200):
            error(400,"互动加分必须填写实际课堂事例")
        now=int(time.time());id=secrets.token_hex(12)
        safe={k:v for k,v in p.items() if k!="access_code"}
        with db() as c:
            c.execute("""INSERT INTO emergence_records
                (id,kind,lesson,author,group_name,target,subject,data,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?,?)""",
                (id,"teacher",lesson,u["name"],group,group,group,json.dumps(safe,ensure_ascii=False),now,now))
        return {"ok":True,"record_id":id}
    @app.post("/api/emergence/admin/feedback")
    async def emergence_feedback(req:Request):
        check_admin(req)
        p=await receive(req,6000)
        id=clean(p.get("id",""),64)
        feedback=clean(p.get("feedback",""),3000)
        status=clean(p.get("status",""),30)
        if status not in ("待评阅","已评阅","需补充"):error(400,"状态不正确")
        with db() as c:
            cur=c.execute("UPDATE emergence_records SET feedback=?,review_status=?,updated_at=? WHERE id=?",
                (feedback,status,int(time.time()),id))
            if cur.rowcount<1:error(404,"记录不存在")
        return {"ok":True}
    @app.get("/api/emergence/admin/export")
    def emergence_csv(req:Request):
        check_admin(req)
        out=io.StringIO()
        w=csv.writer(out)
        w.writerow(["记录ID","类型","课次","填写人","填写组","被评价组","被评价人","总评分","时间","审核状态","教师反馈","评价内容JSON"])
        with db() as c:
            rows=c.execute("SELECT * FROM emergence_records ORDER BY created_at DESC").fetchall()
        for r in rows:
            data=json.loads(r["data"])
            scores=data.get("scores",[])
            w.writerow([r["id"],r["kind"],r["lesson"],r["author"],r["group_name"],r["target"],r["subject"],
                        sum(scores) if isinstance(scores,list) else "",r["created_at"],r["review_status"],r["feedback"],
                        json.dumps(data,ensure_ascii=False)])
        return Response("\ufeff"+out.getvalue(),media_type="text/csv; charset=utf-8",
                        headers={"Content-Disposition":"attachment; filename=3hfit_emergence_reviews.csv"})
