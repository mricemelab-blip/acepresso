"""W01 smoke test. All writes go to a fresh, isolated pair of databases."""
import asyncio, tempfile, os, json, secrets,re
from pathlib import Path
from http.cookies import SimpleCookie
from urllib.parse import urlsplit
async def check(m):
    assert m.SEM_HTML
    secret=secrets.token_hex(16)
    users={}
    for n,grp,role in [('Alpha','A','student'),('Beta','B','leader'),('Tutor','A','mentor'),('Director','HQ','admin')]:
        users[n]=m.create_account('test'+n,n,grp,role,secret)
    with m.db() as c:
        c.execute("INSERT INTO submissions(account_id,week,category,subject,body,digest,created) VALUES(?,?,?,?,?,?,?)",(users['Alpha'],m.WEEK,'assignment','PH','{}','sample',m.now()))
    def previous():
        with m.db() as c:return [tuple(x) for x in c.execute('SELECT * FROM submissions')]
    old=previous()
    cookies={};csrf={}
    async def request(n,url,data=None,code=200):
        u=urlsplit(m.PREFIX+url)
        headers=[(b'content-type',b'application/json'),(b'cookie',cookies.get(n,'').encode()),(b'x-csrf-token',csrf.get(n,'').encode())]
        scope=dict(type='http',asgi={'version':'3.0','spec_version':'2.4'},method='GET' if data is None else 'POST',path=u.path,raw_path=u.path.encode(),query_string=u.query.encode(),headers=headers,scheme='https',client=('127.0.0.1',0),server=('test',443),root_path='',http_version='1.1')
        sent=False;out=[]
        async def receive():
            nonlocal sent
            if sent:await asyncio.Event().wait()
            sent=True
            return dict(type='http.request',body=json.dumps(data).encode(),more_body=False)
        async def send(e):out.append(e)
        await m.app(scope,receive,send)
        assert out[0]['status']==code,(url,out[0]['status'])
        for k,v in out[0]['headers']:
            if k==b'set-cookie':cookies[n]=v.decode().split(';')[0]
        return b''.join(x.get('body',b'') for x in out).decode()
    await request('none','/w01-seminar',code=401)
    for n in users:await request(n,'/api/login',dict(login='test'+n,password=secret))
    path='/w01-seminar/answers'
    assert path in await request('Director','/admin')
    assert path in await request('Tutor','/staff')
    for staff,entry in [('Director','/admin'),('Tutor','/staff')]:
        assert '预览研讨全文' in await request(staff,entry)
        preview=await request(staff,'/w01-seminar')
        assert '本周学术讨论的背景介绍' in preview and '第九组问题' in preview and '教师预览' in preview
        assert '/api/w01-seminar' not in preview and '@@CONFIG@@' not in preview
        await request(staff,'/api/w01-seminar',{},403)
    print('STAFF_PREVIEW_OK',flush=True)
    for n in ('Alpha','Beta'):
        assert (await request(n,'/student')).count('class="w01seminar"')==2
        await request(n,path,code=403)
        form=await request(n,'/w01-seminar')
        csrf[n]=json.loads(form.split('const server=')[1].split(';\ndata=')[0])['csrf']
        answers={k:n+'-response-'+str(i)+' <b>text</b>' for k,i,t,opt,kind in m.SEM_FIELDS if not opt}
        assert len(answers)==9
        url='/api/w01-seminar'
        await request(n,url,dict(answers={},revision=0,final=True),400)
        await request(n,url,dict(answers=answers,revision=0,final=False))
        assert n+'-response-' not in await request('Director',path+'?uid='+users[n])
        payload=dict(answers=answers,revision=1,final=True)
        v=json.loads(await request(n,url,payload))
        assert v['receipt'] and v==json.loads(await request(n,url,payload))
        assert v['receipt'] in await request(n,'/w01-seminar')
        body=await request('Director',path+'?uid='+users[n])
        assert all(n+'-response-'+str(i)+' &lt;b&gt;' in body for i in range(9))
        assert ('Alpha' if n=='Beta' else 'Beta')+'-response-' not in body
    await request('Tutor',path+'?uid='+users['Beta'],code=403)
    body=await request('Tutor',path+'?question=1')
    assert 'Alpha-response-0' in body and 'Beta-response' not in body
    assert previous()==old
    print('W01_SEMINAR_SMOKE_OK students=2 answers=18 teacher=pass isolation=pass previous=unchanged',flush=True)
if __name__=='__main__':
    with tempfile.TemporaryDirectory() as d:
        os.environ['ACADEMY_DB']=str(Path(d)/'test.sqlite3')
        os.environ['ACE_DB_PATH']=str(Path(d)/'portal.sqlite3')
        import academy
        asyncio.run(check(academy))
