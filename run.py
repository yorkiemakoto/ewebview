"""Offline WPT static reftest runner for the actual ewebview SDL2 host. Python 3.9+, Pillow."""
import argparse,os,sys,threading,hashlib,subprocess,collections,json,time,re,datetime,platform,csv
from pathlib import Path
from posixpath import normpath
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import unquote,urlsplit,quote
from PIL import Image, ImageChops, __version__ as pillow
root=Path(__file__).resolve().parent
args=argparse.ArgumentParser()
args.add_argument('--bin',required=True)
args.add_argument('--out',default='out')
args.add_argument('--only',default='',help='Comma-separated IDs or group names')
args.add_argument('--jobs',type=int,default=6)
args.add_argument('--timeout',type=int,default=10)
a=args.parse_args()
binary=Path(a.bin).resolve();assert binary.is_file()
manifest=json.loads((root/'manifest.json').read_text())
out=Path(a.out).resolve();out.mkdir(exist_ok=True,parents=True)
for d in ('first','repeat','diff'):(out/d).mkdir(exist_ok=True)
def iso():return datetime.datetime.now().astimezone().isoformat(timespec='seconds')
def sha(data):return hashlib.sha256(data).hexdigest()
data={}
for p,key in manifest['files'].items():
    body=(root/'wpt'/p).read_bytes()
    assert hashlib.sha1(b'blob '+str(len(body)).encode()+b'\0'+body).hexdigest()==key,p
    data[p]=body
base=dict(SDL_VIDEODRIVER='dummy',EWEB_WINDOW='800x656',EWEB_UI_SCALE='1',EWEB_SOFTWARE_RENDER='1',EWEB_FONTDBG='1',EWEB_NETDBG='1')
settings={'wpt':manifest['wpt'],'binary':str(binary),'binary_sha256':sha(binary.read_bytes()),'platform':platform.platform(),'pillow':pillow,'python':sys.version.split()[0],'env':base,'viewport':[800,600],'timing_ms':[(130,170),(330,290)],'timeout_s_per_document':a.timeout,'jobs':a.jobs,'started':iso()}
access=collections.Counter()
class Handler(BaseHTTPRequestHandler):
    protocol_version='HTTP/1.1'
    def log_message(self,*args):pass
    def do_GET(self):
        p=normpath(unquote(urlsplit(self.path).path)).lstrip('/')
        if p not in data:
            self.send_error(404);return
        self.send_response(200)
        mime={'.htm':'text/html','.html':'text/html','.xht':'application/xhtml+xml','.xhtml':'application/xhtml+xml','.css':'text/css','.ttf':'font/ttf','.png':'image/png','.svg':'image/svg+xml','.jpg':'image/jpeg','.jpeg':'image/jpeg','.gif':'image/gif'}
        self.send_header('Content-Type',mime.get(Path(p).suffix,'application/octet-stream'))
        self.send_header('Content-Length',str(len(data[p])))
        self.send_header('Connection','keep-alive')
        self.end_headers();self.wfile.write(data[p]);access[p]+=1
class Server(ThreadingHTTPServer):
    request_queue_size=100
server=Server(('127.0.0.1',0),Handler)
threading.Thread(target=server.serve_forever,daemon=True).start()
origin='http://127.0.0.1:'+str(server.server_port)+'/'
def snap(c,role,run):
    p=c[role];step=['first','repeat'][run]
    settle,idle=settings['timing_ms'][run]
    stem=out/step/(c['id']+'-'+role)
    name=stem.with_suffix('.bmp')
    name.unlink(missing_ok=True)
    start=time.monotonic()
    record=dict(path=p,role=role,round=step,expected_assets=c['assets'][role=='ref'],issue='')
    env={k:v for k,v in os.environ.items() if not k.startswith(('EWEB','SDL_','SDL2_','SDL3_'))}
    env.update(base,EWEB_SHOT_IDLE_MS=str(idle))
    try:
        proc=subprocess.run([str(binary),origin+quote(p),'--shot',str(name),str(settle)],capture_output=True,env=env,timeout=a.timeout)
        log=proc.stderr.decode('utf-8','replace')
        stem.with_suffix('.log').write_text(log)
        if proc.returncode or not name.exists():
            record.update(issue='ERROR',detail='exit %d, bmp=%s'%(proc.returncode,name.exists()));return record
        fetched={normpath(unquote(k)):[int(s),int(n)] for k,s,n in re.findall(r'\[netdbg\] url='+re.escape(origin)+r'(\S+) status=(-?\d+) body=(\d+)',log)}
        record.update(fetched=fetched,ahem_registered=('registered family=Ahem size=21768' in log))
        required=[p,*record['expected_assets']]
        missing=[x for x in required if fetched.get(x)!=[200,len(data[x])]]
        trouble=[k for k,(code,n) in fetched.items() if code!=200 or k not in data or n!=len(data[k])]
        if p in missing:record.update(issue='ERROR',detail='document not loaded')
        elif missing or trouble or 'REQ-ERR' in log:record.update(issue='SKIP',detail='resource: '+','.join(sorted(set(missing+trouble))))
        elif 'fonts/Ahem.ttf' in required and not record['ahem_registered']:record.update(issue='SKIP',detail='Ahem registration')
        with Image.open(name) as bitmap:im=bitmap.convert('RGB')
        record.update(size=im.size,pixels_sha256=sha(im.tobytes()),nonwhite=480000-sum(n for n,color in im.getcolors(480001) if color==(255,255,255)))
        if im.size!=(800,600):record.update(issue='ERROR',detail='dimensions')
        if record['nonwhite']==0 and not record['issue']:record.update(issue='SKIP',detail='all-white '+role)
        im.save(stem.with_suffix('.png'),compress_level=2)
    except subprocess.TimeoutExpired as ex:
        stem.with_suffix('.log').write_bytes(ex.stderr or b'')
        record.update(issue='TIMEOUT',detail=role)
    except Exception as ex:record.update(issue='ERROR',detail=str(ex))
    finally:
        name.unlink(missing_ok=True)
        record.update(elapsed=round(time.monotonic()-start,3))
    return record
def evaluate(c):
    pages=[];stats=[];begin=time.monotonic()
    for i,step in enumerate(('first','repeat')):
        pair=[snap(c,r,i) for r in ('test','ref')]
        pages.extend(pair)
        if not all('pixels_sha256' in r for r in pair):continue
        pic=[Image.open(out/step/(c['id']+'-'+r+'.png')).convert('RGB') for r in ('test','ref')]
        diff=ImageChops.difference(*pic)
        r,g,b=diff.split();maxch=ImageChops.lighter(r,ImageChops.lighter(g,b))
        px=480000-maxch.histogram()[0]
        stats.append(dict(pixels=px,max_diff=maxch.getextrema()[1],bounds=diff.getbbox()))
        if i==0 and px:
            maxch.point(lambda n:255 if n else 0).save(out/'diff'/(c['id']+'.png'))
    flag='';reason=''
    for bad in ['TIMEOUT','ERROR','SKIP']:
        fails=[p['detail'] for p in pages if p['issue']==bad]
        if fails:flag=bad;reason=' | '.join(dict.fromkeys(fails));break
    if not flag and c.get('skip'):flag='SKIP';reason=c['skip']
    if not flag and any(pages[i]['pixels_sha256']!=pages[i+2]['pixels_sha256'] for i in range(2)):
        flag='SKIP';reason='unstable pixels between rounds'
    if not flag:flag='PASS' if (stats[0]['pixels']==0)==(c['relation']=='match') else 'FAIL'
    return dict(**c,status=flag,reason=reason,stats=stats,pages=pages,seconds=round(time.monotonic()-begin,3))
def write_json(name,data):(out/name).write_text(json.dumps(data,indent=2,ensure_ascii=False))
started=time.monotonic()
with ThreadPoolExecutor(max_workers=a.jobs) as workers:
    controls=list(workers.map(evaluate,manifest['controls']))
    write_json('controls.json',controls)
    for c in controls:
        print(c['id'],c['expected'],c['status'],c['stats'],c['reason'],flush=True)
        assert c['status']==c['expected']
        assert c['stats'][0]['pixels']==(480000 if c['ref'].endswith('/red.html') else 0)
    cases=[c for c in manifest['cases'] if not a.only or c['id'] in a.only.split(',') or c['group'] in a.only.split(',')]
    assert cases
    first=time.monotonic()
    rows=[]
    with (out/'progress.jsonl').open('w') as log:
        for c in workers.map(evaluate,cases):
            rows.append(c);log.write(json.dumps(c,ensure_ascii=False)+'\n');log.flush()
            if len(rows)%20==0:print(len(rows),round(time.monotonic()-first,1),dict(collections.Counter(r['status'] for r in rows)),flush=True)
settings.update(seconds=round(time.monotonic()-first,2),with_controls_s=round(time.monotonic()-started,2),finished=iso(),page_runs=len(rows)*4,requests_including_controls=sum(access.values()))
server.shutdown()
summary={k:dict(collections.Counter(c['status'] for c in rows if k=='all' or c['group']==k)) for k in list(dict.fromkeys(c['group'] for c in rows))+['all']}
write_json('summary.json',dict(options=settings,counts=summary))
write_json('results.json',rows)
with (out/'results.csv').open('w',encoding='utf-8-sig',newline='') as csvfile:
    w=csv.writer(csvfile);w.writerow('id group status reason test relation ref diff_pixels max_difference repeat_diff_pixels elapsed_s title'.split())
    for c in rows:
        st=c['stats']
        w.writerow([c[k] for k in ['id','group','status','reason','test','relation','ref']]+[st[0]['pixels'] if st else '',st[0]['max_diff'] if st else '',st[1]['pixels'] if len(st)==2 else '',c['seconds'],c['title']])
print(settings,summary,flush=True)
