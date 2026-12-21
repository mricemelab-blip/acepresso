"""Two-week academy reader. Assets are decrypted only on authorized requests."""
import gzip
import os
from pathlib import Path
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

BOOKS = {'full':'合订本 · 两周全文（原版）','upper':'上册 · 第一周（修订版）','lower':'下册 · 第二周'}
TITLE = '第一、二周六科教材阅读安排'
SUMMARY = '第一周直播请打开「上册 · 第一周（修订版）」。如已下载旧版上册，请重新下载。合订本保留原版，第一周以修订版上册为准。第二周仍使用下册。'

def asset(name):
    if name in ('upper','week'):
        folder = Path(__file__).with_name('r16')
        data = b''.join(p.read_bytes() for p in sorted(folder.glob(name+'.*.dat')))
        cipher = AESGCM(bytes.fromhex(os.environ['ACADEMY_W01_R16_KEY']))
        return gzip.decompress(cipher.decrypt(data[:12],data[12:],name.encode()))
    directory = Path(__file__).with_name('r13')
    files = [directory/'upper.dat'] if name == 'upper' else [directory/(name+'.dat.'+suffix) for suffix in ('aa','ab')]
    data = b''.join(f.read_bytes() for f in files)
    cipher = AESGCM(bytes.fromhex(os.environ['ACADEMY_R13_KEY']))
    return gzip.decompress(cipher.decrypt(data[:12],data[12:], name.encode()))

def notice(prefix, signed=True):
    links = ''
    if signed:
        for i,(part,label) in enumerate(BOOKS.items()):
            links += f'<div style="display:flex;flex-wrap:wrap;gap:8px;justify-content:space-between;border-top:1px solid #93aaa888;padding:10px 0"><a style="color:inherit;font-weight:bold;text-decoration:underline" href="{prefix}/book?part={i}">{label}　{"完整阅读" if not i else "在线阅读"}</a><a style="color:inherit;text-decoration:underline" href="{prefix}/book/pdf/{part}" download aria-label="下载{label} PDF">下载 PDF</a></div>'
    return f"""<div class="academy-r13" style="padding:18px;margin:14px 0;border:1px solid #799e9b88;border-left:4px solid #26877b;border-radius:8px;line-height:1.8;text-align:left">
    <strong style="font-size:1.18em">{TITLE}</strong>
    <p>各位同学好，{SUMMARY}</p>
    <p>大家有两周时间，不用在第一周赶完全书。遇到难懂的段落，可以停下来重读原著，想一想作者的理由，再试着用自己的话讲给组员听。</p>
    {links}</div>"""

def reader(prefix, signed, part='0'):
    if signed and part == '1':
        source = asset('week').decode()
        return source.replace('<div id="subjects">',f'<p><a href="{prefix}/book/pdf/upper" download>下载上册 PDF</a>　<a href="{prefix}/book?part=2">第二周</a>　<a href="{prefix}/">返回工作台</a></p><div id="subjects">',1)
    source = asset('reader').decode('utf-8')
    links = ''.join(f'<a style="display:block;color:inherit;text-decoration:underline;padding:6px" href="{prefix}/book/pdf/{k}" download>{v} PDF ↓</a>' for k,v in BOOKS.items()) if signed else ''
    nav = f'<div style="display:flex;gap:6px;flex-wrap:wrap;align-items:center;margin:10px 0">{links}<a style="display:block;color:inherit;padding:6px" href="{prefix}/">返回工作台</a></div>'
    if signed:
        source = source.replace('onclick="mode(1)"',f'onclick="location.href=\'{prefix}/book?part=1\'"').replace('<div id="plan">','<div id="plan"><p>合订本为原版。第一周直播请使用修订版上册。</p>',1)
    return source.replace('<div id="subjects">',nav+'<div id="subjects">',1).replace('btn.onclick=topMenu;mode(0);',"""btn.onclick=topMenu;
const chosenPart=new URLSearchParams(location.search).get('part');
mode(['1','2'].includes(chosenPart)?Number(chosenPart):0);""",1)
