"""One bounded collection pass for the Kotlin scheduler."""
import base64
import itertools
import gzip
import io
import json
import os
import sqlite3
import time
import urllib.parse
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import closing
from pathlib import Path
from threading import Event, Lock

import desktop_engine as engine
import hub_engine as hub
from portal_client import PortalClient, SERVICES, TransportError


class PlatformTransport:
    def __init__(self, transport):
        self.transport = transport
        self.dns_lock = Lock()
        self.dns_failures = {}
        self.dns_retries = {}

    def open(self, request, timeout=18):
        url = request if isinstance(request, str) else request.full_url
        try:
            host = urllib.parse.urlsplit(url).hostname
            # One shared cooldown per host; never retry authorization or TLS failures.
            for attempt in range(2):
                with self.dns_lock:
                    until = self.dns_failures.get(host,0)
                if until > time.monotonic():
                    if attempt: time.sleep(max(0,until-time.monotonic()))
                    else: raise TransportError('DNS')
                status, body = str(self.transport.request(url, timeout)).split("\n", 1)
                if status != "ERR" or body != "DNS":
                    if status!="ERR":
                        with self.dns_lock:self.dns_failures.pop(host,None)
                    break
                with self.dns_lock:
                    retry=self.dns_retries.get(host,0)
                    if attempt or retry>=3 or self.dns_failures.get(host,0)>time.monotonic():break
                    self.dns_retries[host]=retry+1
                    self.dns_failures[host]=time.monotonic()+3
                audit_tick(engine.STATE.parent,'dns-retry',attempt=retry+1)
            if status == "ERR":
                raise TransportError(body)
            content = io.BytesIO(base64.b64decode(body))
        except TransportError:
            raise
        except Exception:
            raise TransportError("BRIDGE") from None
        if status != "200":
            raise urllib.error.HTTPError(url, int(status), "KMA", {}, content)
        return content


def configure(asset_path, store_path, transport):
    engine.ROOT = Path(asset_path)
    root = Path(store_path)
    root.mkdir(parents=True, exist_ok=True)
    engine.STATE = root / "desktop-state.json"
    engine.ARCHIVE = root / "history.sqlite3"
    if transport is not None:
        engine.OPENER = PlatformTransport(transport)
    return root


def read_json(path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def emit_json(path, value):
    temp = path.with_suffix(".tmp")
    with temp.open("w", encoding="utf-8") as output:
        json.dump(value, output, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
        output.flush()
        os.fsync(output.fileno())
    with temp.open(encoding="utf-8") as saved:
        verified = json.load(saved)
    if type(verified) is not type(value):
        raise ValueError("Saved JSON has an unexpected type")
    os.replace(temp, path)
    return verified


def cache_chunks(path):
    """Read the app's own JSON snapshot, one coordinate at a time."""
    import re
    with gzip.open(path,'rb') as stream:
        buf=b''
        while True:
            part=stream.read(65536)
            buf+=part
            hit=re.search(rb'"rows"\s*:\s*\{',buf)
            if hit:break
            if not part or len(buf)>1048576:raise ValueError('snapshot header')
        head=buf[:hit.start()].rstrip().rstrip(b',')+b'}'
        yield json.loads(head)
        buf=buf[hit.end():]
        while True:
            # The stored row values are scalars, never nested arrays.
            end=buf.find(b']')
            if end<0:
                more=stream.read(131072)
                if not more:
                    if buf.strip()!=b'}}':raise ValueError('short snapshot')
                    break
                buf+=more
                if len(buf)>3000000:raise ValueError('oversized grid')
                continue
            k,sep,payload=buf[:end+1].lstrip(b', \n\r\t').partition(b':')
            if not sep:raise ValueError('missing grid key')
            pos=tuple(map(int,json.loads(k).split(',')))
            yield pos,payload
            buf=buf[end+1:]

def read_grid_raw(path,cycle):
    try:
        it=cache_chunks(path)
        header=next(it)
        base=engine.dt.datetime.fromisoformat(header['cycle'])
        if base.tzinfo is None or (cycle and base!=cycle):return {},{},None
        date,clock=base.strftime('%Y%m%d'),base.strftime('%H%M')
        forecasts={}
        for pos,payload in it:
            rows=json.loads(payload)
            if len(pos)!=2 or pos in forecasts or not rows:raise ValueError('bad coordinate')
            if not valid_issue(rows,pos,date,clock):continue
            forecasts[pos]=engine.forecast(rows)
        return forecasts,{},header
    except (OSError,ValueError,KeyError,TypeError,EOFError,StopIteration,AttributeError):
        return {},{},None

def valid_issue(rows,pos,date,clock):
    x,y=pos
    seen=set()
    for row in rows:
        if (row.get('baseDate')!=date or str(row.get('baseTime')).zfill(4)!=clock
                or int(row.get('nx',-1))!=x or int(row.get('ny',-1))!=y):return False
        key=(row.get('fcstDate'),row.get('fcstTime'),row.get('category'))
        if key in seen:return False
        seen.add(key)
    return bool(seen)

def is_rejected(error):
    text = error or ""
    return any(code in text for code in ("HTTP 401", "HTTP 403", "HTTP 429",
                                         "API 응답코드 20", "API 응답코드 22",
                                         "API 응답코드 30", "API 응답코드 31"))


def is_transient(issue):
    return any(text in issue for text in ("서버 주소를 찾을 수 없음", "시간 초과", "통신 장애",
                                          "HTTP 500", "HTTP 502", "HTTP 503", "HTTP 504"))


def record_morning(root,cycle,values):
    local=cycle.astimezone(engine.KST)
    minute=local.hour*60+local.minute
    if not 181<=minute<=540:return
    path=root/('morning-'+local.date().isoformat()+'.json')
    doc=read_json(path,{})
    for (x,y),v in values.items():
        value=engine.number(v)
        if value is not None and -90<value<60:
            doc.setdefault(f'{x},{y}',{})[str(minute)]=value
    emit_json(path,doc)

def aws_minimum(payload,day,station,detail=None):
    # Parse by field name. Never assume a fixed temperature column.
    header=None
    samples={}
    for line in payload.decode('ascii','replace').splitlines():
        tokens=line.strip().lstrip('#').replace(',',' ').split()
        if not tokens:continue
        if 'STN' in tokens and 'TA' in tokens and tokens[0] in ('TM','YYMMDDHHMI','YYYYMMDDHHMI'):
            header=tokens
            continue
        if not tokens[0].isdigit() or not header:continue
        if len(tokens)<len(header):continue
        if tokens[header.index('STN')]!=station:continue
        stamp=tokens[0]
        if len(stamp)!=12 or stamp[:8]!=day.replace('-',''):continue
        h,m=int(stamp[8:10]),int(stamp[10:])
        minute=h*60+m
        if m>59 or not 181<=minute<=540:continue
        temp=engine.number(tokens[header.index('TA')])
        if temp is None or not -90<temp<60:continue
        if minute in samples and temp!=samples[minute]:return None
        samples[minute]=temp
    if detail is not None:
        import re
        hdr=next((line for line in payload.decode('ascii','replace').splitlines() if 'STN' in line and 'TA' in line),'')
        detail.update(minutes=len(samples),header=bool(header),columns=[v for v in hdr.split() if re.fullmatch('[A-Z0-9_]{1,14}',v)][:30],
            lines=len(payload.splitlines()),denied=any(x in payload.lower() for x in (b'forbidden',b'unauthorized',b'permission',b'error')))
    if len(samples)!=360:return None
    return dict(date=day,verified=True,count=360,station=station,minimum=min(samples.values()),sample_min=min(samples.values()),source='KMA AWS TA')

LIVE_SITES={'ICHEON': ['203', {'203': ['이천', '부발읍 신하리'], '440': ['설봉', '중리동'], '461': ['마장', '마장면 오천리'], '462': ['모가', '모가면 진가리'], '533': ['백사', '백사면 조읍리'], '534': ['장호원', '장호원읍 진암리']}], 'GAPYEONG': ['455', {'455': ['경기가평', '가평읍 읍내리'], '485': ['신천', '설악면 신천리'], '486': ['외서', '청평면 청평리'], '505': ['가평조종', '조종면 현리'], '531': ['가평북면', '북면 소법리'], '542': ['청평', '청평면 대성리']}], 'YANGJU': ['373', {'351': ['남면', '남면 신산리'], '352': ['장흥면', '장흥면 일영리'], '372': ['은현면', '은현면 선암리'], '373': ['양주1', '남방동'], '375': ['백석읍', '백석읍 오산리'], '598': ['양주', '광적면 석우리']}], 'HONGCHEON': ['212', {'212': ['홍천', '홍천읍 연봉리'], '349': ['시동', '남면 시동리'], '498': ['구룡령', '내면 명개리'], '522': ['화촌', '화촌면 주음치리'], '535': ['서석', '서석면 풍암리'], '558': ['팔봉', '서면 팔봉리'], '559': ['내면', '내면 창촌리']}], 'YANGPYEONG': ['202', {'202': ['양평', '양평읍 양근리'], '326': ['용문산', '용문면 중원리'], '449': ['옥천', '옥천면 옥천리'], '547': ['양동', '양동면 쌍학리'], '573': ['청운', '청운면 용두리']}], 'YEOJU': ['548', {'447': ['북내', '북내면 당우리'], '448': ['산북', '산북면 후리'], '463': ['흥천', '흥천면 효지리'], '464': ['점동', '점동면 청안리'], '465': ['가남', '가남읍 태평리'], '466': ['금사', '흥천면 계신리'], '548': ['여주', '점봉동'], '574': ['대신', '대신면 초현리']}], 'NAMYANGJU': ['541', {'451': ['오남', '오남읍 양지리'], '484': ['창현', '화도읍 창현리'], '541': ['남양주', '진건읍 배양리']}], 'SEONGNAM': ['572', {'364': ['분당구', '분당구 수내동'], '572': ['성남', '중원구 여수동']}], 'YONGIN': ['436', {'370': ['이동어비', '처인구 이동읍 어비리'], '371': ['기흥구갈', '기흥구 구갈동'], '436': ['처인역삼', '처인구 역북동'], '549': ['용인', '처인구 포곡읍 둔전리'], '575': ['용인이동', '처인구 이동읍 어비리'], '576': ['백암', '처인구 백암면 용천리']}], 'GURI': ['569', {'368': ['수택동', '수택동'], '569': ['구리', '토평동']}], 'POCHEON': ['504', {'359': ['선단동', '선단동'], '360': ['내촌면', '내촌면 내리'], '361': ['영중면', '영중면 양문리'], '452': ['신북', '신북면 기지리'], '473': ['가산', '가산면 마산리'], '474': ['영북', '영북면 운천리'], '475': ['관인', '관인면 탄동리'], '476': ['화현', '화현면 화현리'], '504': ['포천', '자작동'], '507': ['창수', '창수면 고소성리'], '539': ['포천이동', '이동면 장암리'], '568': ['일동', '일동면 기산리'], '599': ['광릉', '소흘읍 직동리']}], 'SEJONG': ['239', {'239': ['세종', '새롬동'], '494': ['세종고운', '고운동'], '496': ['세종금남', '금남면 성덕리'], '611': ['세종연서', '연서면 봉암리'], '629': ['세종전의', '전의면 읍내리']}], 'GYEONGSAN': ['827', {'827': ['경산', '중방동'], '840': ['하양', '하양읍 금락리']}]}

def live_station(rid,site):
    default,rows=LIVE_SITES[rid]
    label=site.get('label','').split()
    def score(n):
        address=rows[n][1].split()
        return (int(bool(label) and address[:len(label)]==label),len(set(label)&set(address)),n==default)
    n=max(rows,key=score)
    name,area=rows[n]
    return n,name,area,not label or bool(score(n)[0])

def live_parse(data,target,received,sites):
    hdr=[]
    rows={}
    for line in data.decode('ascii','replace').splitlines():
        a=line.strip().lstrip('#').upper().replace(',',' ').replace('RN_','RN-').split()
        if 'STN' in a and 'TA' in a:
            hdr=a
        if not hdr or not a or a[0]!=target.strftime('%Y%m%d%H%M'):continue
        r=dict(zip(hdr,a))
        try:
            temp,rain=[float(r[k]) for k in ('TA','RN-60M')]
            def speed(key):
                try:v=float(r[key])
                except (KeyError,ValueError):return None
                return v if 0<=v<150 else None
            wind=speed('WS10')
            field='WS10'
            if wind is None:
                wind=speed('WS1')
                field='WS1' if wind is not None else None
            if not (-80<temp<60 and 0<=rain<500):continue
            dry=float(r.get('RE','-9'))==0
            rows[r['STN']]=(dict(T1H=temp,WSD=wind,RN1=rain,PTY=0 if dry else None),field,
                {k:r.get(k) for k in ('WS10','WS1')})
        except (KeyError,ValueError):continue
    result={}
    for rid,*_ in engine.REGIONS:
        site=sites.get(rid,{})
        n,name,area,exact=live_station(rid,site)
        if n in rows:
            result[rid]=dict(station=n,name=name,area=area,exact=exact,site=site,current=rows[n][0],wind_field=rows[n][1],wind_raw=rows[n][2],
                observed=engine.iso(target),received_at=engine.iso(received))
    return result,hdr

def live_fetch(root,hub_key,sites):
    found={}
    if not hub_key:return found
    try:
        stamp=engine.now().replace(second=0,microsecond=0)
        for delay in (2,5):
            target=stamp-engine.dt.timedelta(minutes=delay)
            tm=target.strftime('%Y%m%d%H%M')
            status,data=get_aws_minutes(tm[:8],'0',hub_key,tm)
            batch,hdr=live_parse(data,target,engine.now(),sites)
            for k,v in batch.items():found.setdefault(k,v)
            audit_tick(root,'live-aws',http=status,valid=len(found),columns=hdr[:25],size=len(data))
            if len(found)==len(engine.REGIONS) or status in (401,403,429):break
    except Exception as exc:
        audit_tick(root,'live-aws-error',reason=type(exc).__name__)
    return found


def get_aws_minutes(day,station,key,minute=None):
    # Only the KMA minute observations endpoint. No cross-host redirects.
    from java import jclass,jarray,jbyte
    if not station.isdigit() or len(day)!=8 or not day.isdigit():raise ValueError('bad input')
    params=dict(tm1=day+'0301',tm2=day+'0900',stn=station,disp=0,help=0,authKey=key)
    if minute:
        del params['tm1']
        params['tm2']=minute
    addr='https://apihub.kma.go.kr/api/typ01/cgi-bin/url/nph-aws2_min?'+urllib.parse.urlencode(params)
    conn=jclass('java.net.URL')(addr).openConnection()
    try:
        conn.setInstanceFollowRedirects(False)
        conn.setConnectTimeout(6000)
        conn.setReadTimeout(10000)
        conn.setUseCaches(False)
        status=int(conn.getResponseCode())
        if status!=200:return status,b''
        stream=conn.getInputStream()
        try:
            buf=jarray(jbyte)(16384)
            data=bytearray()
            while len(data)<=1000000:
                n=stream.read(buf)
                if n<0:return status,bytes(data)
                data.extend(bytes(buf)[:n])
            raise ValueError('oversized')
        finally:stream.close()
    finally:conn.disconnect()

APP_VERSION = "1.1.1"
APP_BUILD = 111
MORNING_SLOTS = (("03:10", 190), ("04:00", 240), ("05:00", 300), ("06:00", 360), ("07:00", 420), ("08:00", 480), ("09:00", 540))

def backfill_morning(root,stamp,hub_key):
    if not hub_key:return
    local=stamp.astimezone(engine.KST)
    if 6<=local.hour<9 or (local.hour==9 and local.minute<10):return
    day=(local.date()-engine.dt.timedelta(days=int(local.hour<6))).isoformat()
    if 5<=int(day[5:7])<=8:return
    _, _, grids = engine.load_area_grids()
    path=root/('morning-'+day+'.json')
    doc=read_json(path,{})
    if not isinstance(doc,dict):doc={}
    missing=[(label,m) for label,m in MORNING_SLOTS if not all(str(m) in doc.get(f'{x},{y}',{}) for x,y in grids)]
    if not missing:return
    meta_path=root/'morning-backfill.json'
    meta=read_json(meta_path,{})
    if meta.get('day')!=day:meta=dict(day=day,tries=0,last=0,covered=[])
    if meta.get('tries',0)>=3 or stamp.timestamp()-meta.get('last',0)<3600:return
    meta.update(tries=meta.get('tries',0)+1,last=int(stamp.timestamp()))
    fetched=0
    changed=False
    for label,minute in missing:
        cycle=engine.dt.datetime.fromisoformat(f'{day}T{label}:00+09:00')
        try:
            fields=hub.collect_observation_fields(engine.OPENER,hub_key,cycle,grids,{'PTY':{},'WSD':{},'RN1':{}})
        except urllib.error.HTTPError as error:
            error.close()
            if error.code in (401,403,429):break
            continue
        except (OSError,ValueError):
            continue
        temps=fields.get('T1H') or {}
        if temps:
            fetched+=1
            for (x,y),v in temps.items():
                val=engine.number(v)
                if val is not None and -90<val<60:
                    doc.setdefault(f'{x},{y}',{})[str(minute)]=val
                    changed=True
    if changed:
        emit_json(path,doc)
    covered=[m for _,m in MORNING_SLOTS if all(str(m) in doc.get(f'{x},{y}',{}) for x,y in grids)]
    grids_with_data=sum(1 for x,y in grids if isinstance(doc.get(f'{x},{y}'),dict) and doc.get(f'{x},{y}'))
    meta.update(covered=covered,grids=grids_with_data)
    emit_json(meta_path,meta)
    audit_tick(root,'morning-backfill',date=day,count=len(covered),fetched=fetched,ok=grids_with_data==len(grids))

def refresh_minima(root,stamp,hub_key):
    if not hub_key:return
    local=stamp.astimezone(engine.KST)
    if 6<=local.hour<9 or (local.hour==9 and local.minute<10):return
    day=(local.date()-engine.dt.timedelta(days=int(local.hour<6))).isoformat()
    if 5<=int(day[5:7])<=8:return
    path=root/'aws-minima.json'
    state=read_json(path,{})
    if state.get('day')!=day:state=dict(day=day,rows={})
    if state.get('parser')!=3:state.update(parser=3,tries=0,last=0)
    if state['tries']>=3 or stamp.timestamp()-state.get('last',0)<3600:return
    sources={k:v['station'] for k,v in engine.official_cold_normals()['grids'].items() if v.get('reference_only') is False and k not in state['rows']}
    if not sources:return
    state.update(tries=state['tries']+1,last=int(stamp.timestamp()))
    by_station={}
    for k,station in sources.items():
        if station in by_station:
            if by_station[station]:state['rows'][k]=by_station[station]
            continue
        detail={}
        try:
            status,data=get_aws_minutes(day.replace('-',''),station,hub_key)
            detail.update(http=status,size=len(data))
            if status==200:
                item=aws_minimum(data,day,station,detail)
                by_station[station]=item
                if item:state['rows'][k]=item
        except Exception as exc:detail['failure']=type(exc).__name__
        audit_tick(root,'aws-station',station=station,valid=k in state['rows'],**detail)
        if detail.get('http') in (401,403,429) or 'failure' in detail:break
    emit_json(path,state)
    audit_tick(root,'aws-minima',date=day,verified=len(state['rows']))

def previous_morning(root,stamp):
    local=stamp.astimezone(engine.KST)
    date=(local.date()-engine.dt.timedelta(days=int(local.hour<6))).isoformat()
    result={}
    for key,samples in read_json(root/('morning-'+date+'.json'),{}).items():
        if not isinstance(samples,dict):continue
        vals=[engine.number(samples.get(str(i))) for i in range(181,541) if i<=local.hour*60+local.minute or date<local.date().isoformat()]
        good=[v for v in vals if v is not None and -90<v<60]
        if good:
            result[tuple(map(int,key.split(',')))]=dict(date=date,sample_min=min(good),verified=len(good)==360,
                minimum=min(good) if len(good)==360 else None,count=len(good))
    station_cache=read_json(root/'aws-minima.json',{})
    if station_cache.get('day')==date:
        for k,row in station_cache.get('rows',{}).items():
            info=engine.official_cold_normals()['grids'].get(k,{})
            if (info.get('reference_only') is False and info.get('station')==row.get('station')
                and row.get('date')==date and row.get('count')==360 and row.get('verified') is True):
                result[tuple(map(int,k.split(',')))]=row
    return result


def progress_connection(path):
    # This DB contains disposable partial downloads only. Preserve the last good snapshot.
    db=sqlite3.connect(path,timeout=10)
    try:
        db.execute('SELECT count(*) FROM sqlite_master').fetchone()
        return db
    except sqlite3.DatabaseError as exc:
        db.close()
        if getattr(exc,'sqlite_errorcode',None) not in (sqlite3.SQLITE_CORRUPT,sqlite3.SQLITE_NOTADB):raise
        os.replace(path,path.with_suffix('.invalid'))
        return sqlite3.connect(path,timeout=10)

def collect_area(root, key, stamp, previous, eligible_cycle=None, morning_wait=None, on_progress=None):
    grid_data, regions, grids = engine.load_area_grids()
    latest = engine.bases(stamp, "getVilageFcst")[0]
    target = eligible_cycle or latest
    cache_path = root / "grids.json.gz"
    # Stage a new cycle separately. Keep the last fully verified issue intact.
    pending = root / "grids-pending.json.gz"
    prior, mornings, saved = read_grid_cache(cache_path, None)
    recent, partial = {}, None
    same = (saved or {}).get("cycle") == engine.iso(target)
    if not same:
        mornings.update(recent)
    mornings = {c: v for c, v in mornings.items() if isinstance(v, dict)
                and v.get("time", "")[:10] == stamp.date().isoformat()
                and engine.number(v.get("temp")) is not None}
    prior_time = (saved or {}).get("cycle")
    # Each validated grid is committed separately, independent of the app process.
    db_path=root/'grid-progress.sqlite3'
    issue=engine.iso(target)
    current=same and saved.get('format')==2
    raw={}
    cached={}
    date,clock=target.strftime('%Y%m%d'),target.strftime('%H%M')
    errors=set()
    fetched=0
    attempts=0
    started=time.monotonic()
    deadline=started+480
    rejects=Event()
    throttled=Event()
    pace=Lock()
    next_slot=0.0
    last_emit=0.0
    def request_slot():
        nonlocal next_slot
        with pace:
            now=time.monotonic()
            if rejects.is_set() or max(now,next_slot)>=deadline:return False
            time.sleep(max(0,next_slot-now))
            interval=0.22 if throttled.is_set() else 0.07
            next_slot=time.monotonic()+interval
            return True
    def fetch_grid(coords):
        if not request_slot():return coords,[],None
        rows,_,error=engine.fetch(key,"getVilageFcst",*coords,stamp,cycle=target)
        if is_rejected(error):
            if error and ('429' in error or '제한' in error or '초과' in error):throttled.set()
            rejects.set()
        elif error and is_transient(error):throttled.set()
        return coords,rows,error
    def accept(pos,rows,compressed=None):
        if not valid_issue(rows,pos,date,clock):return False
        fc=engine.forecast(rows)
        if not engine.complete_window(fc,stamp):return False
        raw['%s,%s'%pos]=compressed or gzip.compress(json.dumps(rows,separators=(',',':')).encode(),1)
        cached[pos]=fc
        return True
    def progress(stage,force=False):
        nonlocal last_emit
        now_m=time.monotonic()
        if stage=="collect" and not force and now_m-last_emit<1.5:return
        last_emit=now_m
        if stage in ("start","complete","pending"):audit_tick(root,"grid-"+stage,issue=issue,fetched=fetched,received=len(cached),attempts=attempts)
        emit_json(root/'grid-status.json',dict(issue=issue,started=engine.iso(stamp),stage=stage,
            received=len(cached),total=len(grids),fetched=fetched,attempts=attempts,
            elapsed=round(now_m-started,1),dns=any('주소를 찾을 수 없음' in e for e in errors)))
        if on_progress is not None:
            try:on_progress(len(cached),len(grids),stage)
            except Exception:pass
    with closing(progress_connection(db_path)) as db:
        db.execute('CREATE TABLE IF NOT EXISTS checkpoint(issue TEXT,x INTEGER,y INTEGER,payload BLOB,PRIMARY KEY(issue,x,y))')
        db.execute('DELETE FROM checkpoint WHERE issue<>?',(issue,))
        db.commit()
        wanted=set(grids)
        if current:
            for pos in grids:
                if engine.complete_window(prior.get(pos,{}),stamp):cached[pos]=prior[pos]
        # Do not recompress every saved grid when reopening a partial batch.
        for x,y,payload in (() if len(cached)==len(grids) else db.execute('SELECT x,y,payload FROM checkpoint WHERE issue=?',(issue,))):
            if (x,y) in wanted and (x,y) not in cached:
                try:accept((x,y),json.loads(gzip.decompress(payload)),payload)
                except (ValueError,TypeError,AttributeError,OSError,EOFError):pass
        progress('start',True)
        with ThreadPoolExecutor(max_workers=16) as pool:
            for delay in (0,5,10):
                if delay and not any(map(is_transient,errors)):break
                if len(cached)==len(grids) or rejects.is_set() or time.monotonic()+delay>=deadline:break
                time.sleep(delay)
                consecutive=0
                todo=[pos for pos in grids if pos not in cached]
                futures=[pool.submit(fetch_grid,pos) for pos in todo]
                for fut in as_completed(futures):
                    pos,rows,error=fut.result()
                    attempts+=1
                    if error:errors.add(error)
                    if rows and accept(pos,rows):
                        consecutive=0
                        fetched+=1
                        payload=raw['%s,%s'%pos]
                        db.execute('INSERT OR REPLACE INTO checkpoint VALUES (?,?,?,?)',(issue,*pos,payload))
                        if fetched%12==0:
                            db.commit()
                            progress('collect')
                    else:
                        consecutive+=1
                    if rejects.is_set() or time.monotonic()>=deadline or consecutive>=120:
                        for f in futures:
                            if not f.done():f.cancel()
                        break
                db.commit()
                progress('collect',True)
    complete=len(cached)==len(grids)
    new_count=len(cached)
    progress('complete' if complete else 'pending')
    fallback=False
    if complete:errors.clear()
    elif prior_time:
        base=engine.dt.datetime.fromisoformat(prior_time)
        if base<=target and 0*engine.H<=stamp-base<=4*engine.H and all(engine.complete_window(prior.get(c,{}),stamp) for c in grids):
            fallback=True
            cached={c:prior[c] for c in grids}
    if not cached:
        errors.add('시·군 예보 미수신')
        old = previous.get("area_forecast") or {}
        return ({**old, "stale": True} if old.get("regions") else
                {"cycle": engine.iso(target), "error": "시·군 예보 미수신"}), sorted(errors)

    store = dict(format=2,cycle=engine.iso(target), rows=raw,
                 mornings={f"{x},{y}": value for (x, y), value in mornings.items()})
    destination = cache_path if complete else pending
    if not (complete and current and not fetched):
        if complete and current:
            for pos,payload in itertools.islice(cache_chunks(cache_path),1,None):
                k='%s,%s'%pos
                if pos in cached and k not in raw:raw[k]=gzip.compress(payload,1)
        if complete and len(raw)!=len(grids):raise ValueError('incomplete snapshot')
        temporary = destination.with_suffix(".part")
        with gzip.open(temporary, "wt", encoding="utf-8", compresslevel=3) as stream:
            # Encode one grid at a time instead of sending every token to gzip.
            stream.write(json.dumps(dict(format=2,cycle=store["cycle"], mornings=store["mornings"]))[:-1])
            stream.write(', "rows":{')
            for index, (coord, rows) in enumerate(raw.items()):
                if index:
                    stream.write(',')
                stream.write(json.dumps(coord) + ':' + gzip.decompress(rows).decode('utf8'))
            stream.write('}}')
        os.replace(temporary, destination)
    if fallback:
        target = base
    if morning_wait is not None:
        try:morning_wait()
        except Exception:pass
    snapshot = engine.area_snapshot(regions, cached, stamp, target, grid_data["maps"], previous_morning(root,stamp),
                                    {tuple(coords) for coords in grid_data["snow_warning_mountain_grids"]}, monitoring=True)
    if not complete and not errors:
        errors.add("시·군 예보 미완료 · 수집 시간 내 유효자료 미확보")
    snapshot["source_label"] = ("직전 유효자료" if fallback or target != latest else
                                "신규 회차" if not same else "현재 회차 저장자료·보완 수신")
    snapshot["fallback"] = fallback or target != latest
    snapshot["incomplete"] = not complete
    snapshot["requested_cycle"] = engine.iso(latest)
    snapshot["window_start"] = engine.iso(stamp.replace(minute=0, second=0, microsecond=0))
    snapshot["new_cycle_received"] = new_count
    snapshot["coverage"] = {"received": len(cached), "total": len(grids)}
    return snapshot, sorted(errors)


def official_pages(previous,checked_warning=None):
    def decode(url):
        with engine.OPENER.open(urllib.request.Request(url, headers={"Cache-Control": "no-cache"}),
                                timeout=12) as response:
            return response.read(1_000_001).decode("utf-8")

    saved = snow_rows(previous.get("snow_observations", []))
    city = [row for row in saved if row.get("source") == "city"]
    reported = [row for row in saved if row.get("source") == "report"]
    warnings=checked_warning if checked_warning is not None else warn_only(previous)
    reported=warnings.get('_snow',reported)
    try:
        city = engine.city_snow_observations(decode(engine.CITY_OBS_URL), engine.now())
    except (OSError, ValueError):
        pass
    return warnings, city + reported


def snow_rows(value):
    if isinstance(value, dict):
        value = (value.get("city") or []) + (value.get("reported") or [])
    return [row for row in value if isinstance(row, dict)] if isinstance(value, list) else []


def collect_near(key, stamp, previous):
    kind = "getUltraSrtFcst"
    target = engine.bases(stamp, kind)[0]
    old_sites = previous.get("sites", {})
    same = previous.get("cycle") == engine.iso(target)
    cycles = previous.get("site_cycles", {})

    def load(site):
        rid, _, x, y = site
        old_cycle = cycles.get(rid, previous.get("cycle"))
        old_hours = old_sites.get(rid, [])
        if same and old_cycle == engine.iso(target) and len(old_hours) == 6:
            return rid, old_hours, old_cycle
        rows, _, _ = engine.fetch(key, kind, x, y, stamp, cycle=target)
        hours = []
        for at, values in sorted(engine.forecast(rows).items()):
            if target < at <= target + 6 * engine.H:
                wind = engine.number(values.get("WSD"))
                precip = engine.number(values.get("PTY"))
                rain = values.get("RN1")
                hours.append(dict(time=engine.iso(at), precip=precip if precip in range(8) else None,
                                  rain=rain if engine.bounds(rain, "mm") else None,
                                  wind=wind if wind is not None and wind >= 0 else None))
        if len(hours) < 6 and old_cycle == engine.iso(target - engine.H):
            valid = [h for h in old_hours if h.get("time", "") > engine.iso(stamp)]
            if len(valid) > len(hours):
                return rid, valid, old_cycle
        return rid, hours, engine.iso(target)

    with ThreadPoolExecutor(max_workers=3) as pool:
        results = list(pool.map(load, engine.REGIONS))
    return dict(cycle=engine.iso(target), sites={r: h for r, h, _ in results},
                site_cycles={r: c for r, _, c in results})


def warning_state(result, previous):
    old = previous.get("official_warnings", {})
    if result.get("error") or not result.get("checked") or not isinstance(result.get("items"), list):
        return {**old, "error": True, "items": old.get("items", result.get("items", []))}
    def current(data):
        return {(w["area"], w["kind"]): w for w in data.get("items", []) if active_warning(w)}
    before, after = current(old), current(result)
    return {**result, "ended": [before[k] for k in before.keys() - after.keys()]}


def active_warning(w):
    return not w.get("scheduled") and w.get("level") in ("주의보", "경보", "중대경보")


def warning_rank(items):
    return max((2 if w["level"] == "주의보" else 3 for w in items), default=0)


def near_alerts(region, near, hub, stamp):
    """Use the displayed source. Never sum different grids' hourly maxima."""
    rid = region["id"]
    start = stamp.replace(minute=0, second=0, microsecond=0)
    times = [engine.iso(start+i*engine.H) for i in range(1, 7)]
    rows = hub.get("regions", {}).get(rid, [])
    grid = (engine.iso(stamp-engine.H/2) < (hub.get("cycle") or "") <= engine.iso(stamp)
            and any(h["time"] in times and "samples" in h for h in rows))
    if not grid:
        cycle = near.get("site_cycles", {}).get(rid) or near.get("cycle") or ""
        if not engine.iso(stamp-2*engine.H) <= cycle <= engine.iso(stamp):
            return {}
        rows = near.get("sites", {}).get(rid, [])
        site = next((x,y) for key,_,x,y in engine.REGIONS if key == rid)
    cells = {(c["x"],c["y"]): c for c in region["cells"]}
    rain, alerts = {}, {}
    by_time = {row["time"]: row for row in rows}
    for i, at in enumerate(times):
        row = by_time.get(at)
        if not row:
            continue
        row.pop("near_rank", None)
        samples = row.get("samples", []) if grid else [(*site,row.get("rain"),row.get("wind"))]
        for x,y,amount,wind in samples:
            pos = (x,y)
            if pos not in cells:
                continue
            levels = {"강풍": engine.wind_level(engine.number(wind), cells[pos].get("mountain", False))}
            bounds = engine.bounds(amount, "mm") if amount is not None else None
            if bounds and bounds[0] >= 0:
                rain[pos,i] = bounds[0]
                if (pos,i-1) in rain and (pos,i-2) in rain:
                    levels["호우"] = engine.rain_level(3, sum(rain[pos,j] for j in range(i-2,i+1)))
            for kind, level in levels.items():
                if level >= 1:
                    local = alerts.setdefault(pos, {})
                    local[kind] = max(local.get(kind,0), level+1)
                    row["near_rank"] = max(row.get("near_rank",0), level+1)
    return alerts


def combine_risks(area, warnings, obj, snow, near, stamp, hub_obs=None, hub_near=None):
    """Run once after all collectors finish. Preserve raw forecasts and warning scopes."""
    observed = {r["id"]: r for r in obj.get("regions", [])}
    keys = {"대설": "대설", "호우": "호우", "강풍": "강풍", "한파": "기온"}
    active = [w for w in warnings.get("items", []) if active_warning(w) and w["kind"] in keys]
    if not area.get("regions") or area.get("stale"):
        if not active and not any(w.get("level")=="예비" and w.get("kind") in keys for w in warnings.get("items",[])) and not observed and not hub_obs and not area.get("error"):
            return
        specs, regions, grids = engine.load_area_grids()
        empty = engine.area_snapshot(regions, {}, stamp, stamp, specs["maps"])
        empty.update(cycle=area.get("cycle"), forecast_missing=True, unverified=True,
                     coverage=dict(received=0, total=len(grids)))
        area.clear()
        area.update(empty)
    area["policy"] = "official24"
    area["warning_pending"] = bool(warnings.get("error"))
    for region in area["regions"]:
        rid = region["id"]
        source = observed.get(rid, {})
        current = {} if source.get("obs_stale", True) else source.get("current", {})
        hub_site = (hub_obs or {}).get(rid, {})
        recent = engine.iso(stamp-engine.H/2)
        if (recent <= hub_site.get("observed","") <= engine.iso(stamp)
                and hub_site["observed"] >= (source.get("observed") or "")):
            current = {**current, **hub_site.get("current", {})}
        pty = engine.number(current.get("PTY"))
        temp = engine.number(current.get("T1H"))
        snowing = pty in engine.SNOW_TYPES
        alerts = near_alerts(region, near, hub_near or {}, stamp)
        scoped = [w for w in active if w.get("region_id") == rid]
        region["official_targets"] = [w["area"]+" "+w["kind"]+w["level"] for w in scoped]
        preliminary = [w for w in warnings.get("items", []) if w.get("region_id")==rid
                       and w.get("kind") in keys and w.get("level")=="예비"]
        region["preliminary"] = [w["area"]+" "+w["kind"]+" 예비특보" for w in preliminary]
        for key, stat in region["hazards"].items():
            raw = stat["rank"]
            urgent = max((a.get(key,0) for a in alerts.values()), default=0)
            notices = [w for w in scoped if keys[w["kind"]] == key]
            floor = warning_rank(notices)
            pre = any(keys[w["kind"]]==key for w in preliminary)
            pending = bool(stat["limited"] or area.get("unverified") or warnings.get("error"))
            own = min(raw, 1.5)
            final = floor or (1.5 if pre or urgent else own)
            stat.update(intensity_rank=raw, near_rank=urgent, forecast_rank=own, preliminary=pre,
                        official_rank=floor, rank=0 if pending and final==1 else final,
                        targets=[w["area"] for w in notices], check_required=pending)
        stats = list(region["hazards"].values())
        pending = any(s["check_required"] for s in stats)
        own = max(s["forecast_rank"] for s in stats)
        if own == 1 and any(not s["forecast_rank"] or s["limited"] for s in stats):
            own = 0
        floor = warning_rank(scoped)
        urgent = max(s["near_rank"] for s in stats)
        final = max(s["rank"] for s in stats)
        if final == 1 and (pending or not own):
            final = 0
        region.update(near_rank=urgent, forecast_rank=own, official_rank=floor, rank=final,
                      check_required=pending, snowing=snowing)
        for hour in region.get("outlook_hours", []):
            hour["intensity_rank"] = hour["rank"]
            hour["rank"] = min(hour["rank"], 1.5)
            if hour["time"].endswith("06:00+09:00") and hour["time"][:10] in region.get("cold_mornings", {}):
                hour.update(cold=True, rank=max(hour["rank"], region["cold_mornings"][hour["time"][:10]]["rank"]))
        for day in region.get("cold_mornings", {}).values():
            day["analysis_rank"] = day["rank"]
        # A named sub-zone is not a whole grid. Do not extend it to adjacent plains.
        whole = warning_rank(w for w in scoped if w["area"] in
                             (region["name"], region["name"]+"시", region["name"]+"군"))
        mountain_warn = warning_rank(w for w in scoped if w["area"].endswith("산지"))
        plain_warn = warning_rank(w for w in scoped if w["area"].endswith("평지"))
        region["whole_warning"] = whole
        region["partial_targets"] = [w["area"]+" "+w["kind"]+w["level"] for w in scoped
                                     if w["area"] not in (region["name"],region["name"]+"시",region["name"]+"군")]
        whole_pre = any(w["area"] in (region["name"],region["name"]+"시",region["name"]+"군") for w in preliminary)
        mountain_pre = any(w["area"].endswith("산지") for w in preliminary)
        plain_pre = any(w["area"].endswith("평지") for w in preliminary)
        for cell in region["cells"]:
            cell["intensity_rank"] = cell["rank"]
            cell["forecast_rank"] = min(cell["rank"],1.5)
            local = alerts.get((cell["x"],cell["y"]), {})
            cell["near_alerts"] = local
            is_mtn = bool(cell.get("mountain"))
            zone_warn = mountain_warn if is_mtn else plain_warn
            zone_pre = mountain_pre if is_mtn else plain_pre
            cell["rank"] = max(whole, zone_warn) or (1.5 if local or whole_pre or zone_pre else cell["forecast_rank"])
        for field, rank in (("high",3),("watch",2),("interest",1.5)):
            region[field] = sum(c["rank"] == rank for c in region["cells"])
        reasons = set(region.get("icing", []))
        if temp is not None and temp < 0:
            if snowing:
                reasons.add("진눈깨비와 영하 기온" if pty in (2,6) else "강설과 영하 기온")
            if any(o.get("region")==rid and (engine.number(o.get("depth")) or 0)>0 and
                   engine.iso(stamp-2*engine.H)<=o.get("observed","")<=engine.iso(stamp) for o in snow):
                reasons.add("지역 내 잔설 관측과 영하 기온")
        if pty in (1,2,4,5,6) and not source.get("forecast_stale",True) and any(
                h.get("temp") is not None and h["temp"]<0 for h in source.get("hourly",[])):
            reasons.add("강수 후 영하 기온 예보")
        region["icing"] = sorted(reasons)
    area["overall"] = engine.overall_assessment({"area_forecast":area})


def record_assessment(area, warnings, snow, previous, obj, stamp):
    prior = {r["id"]: r for r in previous.get("area_forecast", {}).get("regions", [])}
    observations = {r["id"]: r for r in obj.get("regions", [])}
    rows = []
    for r in area.get("regions", []):
        rid = r["id"]
        before = prior.get(rid, {})
        reasons = []
        if r["received"] < r["total"]:
            reasons.append(f"격자 미수신 {r['total']-r['received']}곳")
        if r.get("missing_fields"):
            reasons.append("필수자료 부족 " + "·".join(r["missing_fields"]))
        if area.get("forecast_missing") or area.get("stale"):
            reasons.append("유효 예보 미확보")
        if area.get("fallback"):
            reasons.append("최신 회차 미확보")
        if warnings.get("error"):
            reasons.append("특보 조회 실패 · 마지막 확인 상태 유지")
        obs = observations.get(rid, {})
        if obs.get("obs_stale", True):
            reasons.append("실황 미갱신")
        elif obs.get("current", {}).get("PTY") is None:
            reasons.append("강수형태 미수신")
        for c in r["cells"]:
            for detail in c.get("limitations", []):
                if detail["name"] in ("한파","저온"):
                    reasons.append(detail["reason"])
                    break
            else:
                continue
            break
        if r.get("check_required") and not reasons:
            reasons.append("대표지점 또는 격자 수신 검증 미완료")
        scans = [s for s in snow if s.get("region")==rid and s.get("observed")]
        depths = [f"{s.get('station',r['name'])} {s['depth']}cm ({s['observed'][:16]})"
                  for s in scans if s.get("depth") is not None]
        notices = [w["area"]+" "+w["kind"]+w["level"]+
                   (" 예정" if w.get("scheduled") else " 예비 안내" if w["level"]=="예비" else
                    " 마지막 확인" if warnings.get("error") else " 발효")
                   for w in warnings.get("items",[]) if w.get("region_id")==rid]
        notices += [w["area"]+" "+w["kind"]+" 해제·종료 확인"
                    for w in warnings.get("ended",[]) if w.get("region_id")==rid and not warnings.get("error")]
        causes = ["한파" if k=="기온" else k for k,v in r["hazards"].items()
                  if v["rank"]==r["rank"] and r["rank"]>1]
        if r["official_rank"]:
            basis = "공식특보 반영" if not warnings.get("error") else "마지막 확인 특보 · 갱신 필요"
        elif r.get("preliminary"):
            basis = " · ".join(r["preliminary"])
        elif causes:
            basis = ("초단기 포함 자체분석 · " if r.get("near_rank") else "자체분석 · ") + "·".join(causes)
        elif r["rank"] == 0:
            basis = "자료 확인 필요"
        else:
            basis = "발효 특보 없음 · 자체 기준 미도달"
        for label,stat in r["hazards"].items():
            raw = max(stat.get("intensity_rank",0),stat.get("near_rank",0))
            if raw>=2:
                basis += " · 자체분석 " + ("한파" if label=="기온" else label) + (" 경보" if raw==3 else " 주의보") + " 수치 예상"
        if before.get("official_rank",0)>r["official_rank"] and not warnings.get("error"):
            basis = "특보 종료·하향 후 재평가 · " + basis
        r["basis"] = basis
        r["reasons"] = reasons
        grade = engine.GRADES[r["rank"]]
        if previous.get("area_forecast",{}).get("policy")==area.get("policy") and before.get("rank") in engine.GRADES and before["rank"]!=r["rank"]:
            grade = engine.GRADES[before["rank"]] + " → " + grade
        valid = sum(c.get("received",False) and not c["limited"] for c in r["cells"])
        diag = r.get("diagnostics") or {}
        partial_n = diag.get("partial", r.get("partial", sum(c.get("received",False) and c.get("eval_status")=="partial" for c in r["cells"])))
        blocked_n = diag.get("blocked", r.get("blocked", sum(not c.get("received",False) or c.get("eval_status")=="blocked" for c in r["cells"])))
        prior_v = diag.get("prior_verified", 0)
        prior_b = diag.get("prior_bound", 0)
        norm_v = diag.get("normal_verified", 0)
        norm_r = diag.get("normal_reference", 0)
        miss_core = diag.get("missing_core", 0)
        limit_reasons = diag.get("limit_reasons") or {}
        reason_text = " · ".join(f"{k} {v}" for k,v in sorted(limit_reasons.items(), key=lambda x:-x[1])[:4])
        summary = (f"{r['name']}  {grade} · 자체 {engine.GRADES[r['forecast_rank']]} · "
                   f"정상 {valid}/{r['total']} (부분 {partial_n} · 제한 {blocked_n} · 수신 {r['received']})\n"
                   f"전일최저 확정 {prior_v} (상한 {prior_b}) · 평년 확정 {norm_v} (참고 {norm_r}) · 필수누락 {miss_core} · v{APP_VERSION}({APP_BUILD})\n"
                   f"{basis} · 특보 " + (" / ".join(notices) or ("미확인" if warnings.get("error") else "없음")) +
                   "\n최대 신적설 " + (r.get("snow_peak") or "미확보") + " · 관측 적설 " +
                   (" / ".join(depths) or "미확보"))
        if reason_text:
            summary += "\n차단 사유 · " + reason_text
        if reasons:
            summary += "\n확인 필요 · " + " / ".join(reasons)
        if r["check_required"] and before.get("last_valid_at"):
            summary += "\n직전 정상 " + before["last_valid_grade"] + " · " + before["last_valid_at"]
        if r["check_required"]:
            for field in ("last_valid_at","last_valid_grade"):
                if field in before:
                    r[field]=before[field]
        else:
            r.update(last_valid_at=engine.iso(stamp),last_valid_grade=engine.GRADES[r["rank"]])
        rows.append(dict(id=rid, rank=r["rank"], forecast=r["forecast_rank"], official=r["official_rank"],
                         received=r["received"], valid=valid, partial=partial_n, blocked=blocked_n,
                         prior_verified=prior_v, prior_bound=prior_b, normal_verified=norm_v,
                         normal_reference=norm_r, missing_core=miss_core, limit_reasons=limit_reasons,
                         app_version=APP_VERSION, app_build=APP_BUILD,
                         total=r["total"], alerts=notices,
                         basis=basis, missing=reasons, peak=r.get("snow_peak"), depths=depths, summary=summary))
    area["assessment"] = rows
    area["receipt"] = ("수신 실패" if not rows or area.get("forecast_missing") else
                       "일부 실패·재확인" if area.get("unverified") or warnings.get("error") else "수신 성공")


def publish_history(root, obj, area, warnings):
    area_changes = []
    warning_changes = []
    day = (engine.now() - 30 * 24 * engine.H).date().isoformat()
    with closing(sqlite3.connect(engine.ARCHIVE, timeout=10)) as con, con:
        con.execute("CREATE TABLE IF NOT EXISTS mobile_runs (at TEXT PRIMARY KEY, payload TEXT)")
        con.execute("CREATE TABLE IF NOT EXISTS mobile_alerts (id TEXT PRIMARY KEY, seen TEXT)")
        fresh = bool(area.get("regions")) and not area.get("stale")
        previous = con.execute("SELECT payload FROM mobile_runs ORDER BY at DESC LIMIT 1").fetchone()
        old = json.loads(previous[0]) if previous else {}
        baseline = old.get("alert_baseline", {})
        confirmed = old.get("last_valid", {})
        if "last_valid" not in old:
            # Legacy records contain regional ranks but no timestamp per hazard.
            for (payload,) in con.execute("SELECT payload FROM mobile_runs ORDER BY at DESC LIMIT 1000"):
                row = json.loads(payload)
                if not row.get("fresh") or row.get("unverified") or row.get("warnings") is None:
                    continue
                for rid, kinds in row.get("areas", {}).items():
                    if any(not v.get("rank") or v.get("limited") for v in kinds.values()):
                        continue
                    for k, v in kinds.items():
                        confirmed.setdefault(rid, {}).setdefault(k, dict(rank=v["rank"], at=row["at"]))
                        baseline.setdefault(rid, {}).setdefault(k, v["rank"])
        if fresh and area.get("policy")=="official24" and old.get("policy")!="official24":
            # A policy change is not a weather clearance.
            for rid, kinds in baseline.items():
                for kind, rank in list(kinds.items()):
                    prior=old.get("areas",{}).get(rid,{}).get(kind,{})
                    if rank>1 and not prior.get("official_rank"):
                        kinds[kind]=0
        if fresh:
            names = {a["id"]: a["name"] for a in area["regions"]}
            for rid, hazards in engine.compact_area_risk(area)["regions"].items():
                prior_hazards = baseline.setdefault(rid, {})
                valid = not area.get("unverified") and not warnings.get("error") and all(
                    v.get("rank") in (1, 1.5, 2, 3) and not v.get("check_required") and v.get("limited") == 0 for v in hazards.values())
                for kind, result in hazards.items():
                    after = result["rank"]
                    before = prior_hazards.get(kind, 0)
                    elevated = after >= 1.5 and after > before
                    eased = valid and before >= 1.5 and 0 < after < before
                    if elevated or eased:
                        identity = f"area:{area['cycle']}:{rid}:{kind}:{before}:{after}"
                        if mark(con, identity, obj["updated"]):
                            label = "한파" if kind == "기온" else kind
                            ranks = engine.GRADES
                            description = f"{ranks[before]} → {ranks[after]}" if before else f"{ranks[after]} 판정"
                            policy = area.get("policy")=="official24"
                            # Active and preliminary bulletins have a separate notification channel.
                            if not policy or not (result.get("official_rank") or result.get("preliminary")):
                                origin = ("[특보 종료 후 재평가] " if before>=2 else "[자체분석] ") if policy else ""
                                area_changes.append(f"{origin}{names[rid]} {label} {description}")
                    if valid:
                        confirmed.setdefault(rid, {})[kind] = dict(rank=after, at=obj["updated"])
                    if elevated or valid:
                        prior_hazards[kind] = after
        if not warnings.get("error") and warnings.get("items") and notifications_allowed():
            for warning in warnings.get("items", []):
                if warning.get('cancelled') or warning.get('ended'):continue
                identity = "kma:" + ":".join(str(warning.get(key, "")) for key in
                                             ("area", "kind", "level", "announced", "effective", "scheduled"))
                if mark(con, identity, obj["updated"]):
                    level = "예비특보" if warning["level"] == "예비" else warning["level"]
                    timing = " · 발효 예정" if warning.get("scheduled") else ""
                    prefix = "[기상청] " if area.get("policy")=="official24" else ""
                    warning_changes.append(f"{prefix}{warning['area']} {warning['kind']} {level}{timing}")
        compact = engine.compact_area_risk(area)["regions"] if fresh else old.get("areas", {})
        entry = dict(at=obj["updated"], policy=area.get("policy"), cycle=area.get("cycle"), areas=compact, alert_baseline=baseline,
                     last_valid=confirmed, unverified=bool(area.get("unverified") or warnings.get("error") or not fresh),
                     names={rid: name for rid, name, *_ in engine.REGIONS},
                     fresh=fresh, observations={r["name"]: [r.get("observed"), r.get("current", {}),
                                                           r.get("obs_stale", True)]
                                                for r in obj["regions"]},
                     warnings=None if warnings.get("error") else len(warnings.get("items", [])),
                     alerts=area_changes + warning_changes)
        if area.get("assessment"):
            entry.update(assessment=area["assessment"], receipt=area["receipt"],
                         official_checked=warnings.get("checked"), source_label=area.get("source_label"))
        if old.get("at") == entry["at"]:
            entry["alerts"] = list(dict.fromkeys(old.get("alerts", []) + entry["alerts"]))
        con.execute("INSERT OR REPLACE INTO mobile_runs VALUES (?,?)", (obj["updated"], json.dumps(entry)))
        con.execute("DELETE FROM mobile_runs WHERE at < ?", (day,))
        con.execute("DELETE FROM mobile_alerts WHERE seen < ?", (day,))
        history = [json.loads(row[0]) for row in con.execute(
            "SELECT payload FROM mobile_runs ORDER BY at DESC LIMIT 50")]
    emit_json(root / "mobile-history.json", history)
    return area_changes, warning_changes


def mark(con, identity, stamp):
    return con.execute("INSERT OR IGNORE INTO mobile_alerts VALUES (?,?)", (identity, stamp)).rowcount


def collect_hub(key, stamp, state,near_due=True,obs_due=True,wind_sites=None,wind_cache=None):
    previous = state.get("hub_near_forecast", {})
    if not key:
        return {"status": "setup"}, {}, {}
    _, regions, grids = engine.load_area_grids()
    target = hub.current_cycle(stamp)
    result=previous
    if near_due:
        wanted=hub.near_target(stamp)
        usable=hub.complete(previous,regions) and previous['cycle']<=engine.iso(stamp)
        result={**previous,'status':'unavailable'} if usable else {'status':'unavailable'}
        for offset in (0,10,20):
            cycle=wanted-engine.dt.timedelta(minutes=offset)
            if stamp-cycle>=engine.H/2:break
            if usable and previous['cycle']>=engine.iso(cycle):
                if not offset:result={**previous,'status':'ready'}
                break
            try:
                forecast=resume_near(engine.STATE.parent,key,cycle,regions,grids) if not offset else hub.collect_grid(engine.OPENER,key,cycle,regions,grids)
                candidate=dict(cycle=engine.iso(cycle),regions=forecast)
                if not hub.complete(candidate,regions):raise ValueError('partial')
            except urllib.error.HTTPError as error:
                error.close()
                audit_tick(engine.STATE.parent,'near-failure',cycle=engine.iso(cycle),http=error.code)
                if error.code in (401,403,429):
                    result['blocked_issue']=engine.iso(wanted)
                    result['status']={401:'key_error',403:'permission',429:'unavailable'}[error.code]
                    break
            except (OSError,ValueError) as error:
                audit_tick(engine.STATE.parent,'near-failure',cycle=engine.iso(cycle),reason=type(error).__name__)
            else:
                result=dict(candidate,status='ready' if not offset else 'unavailable',received_at=engine.iso(engine.now()))
                break
        audit_tick(engine.STATE.parent,'near-grid',target=engine.iso(wanted),cycle=result.get('cycle'),status=result['status'],verified=len(grids) if hub.complete(result,regions) else 0)

    obs = state.get("hub_observations", {})
    previous_rain = state.get("area_rain", {})
    if not obs_due:return result,obs,previous_rain
    rain_state = {**previous_rain, "target": engine.iso(target), "loading": False}
    sites = {rid: (x, y) for rid, _, x, y in engine.REGIONS}
    selected_wind={rid:(v['x'],v['y']) for rid,v in (wind_sites or {}).items() if rid in sites}
    cells = sorted(set(grids) | set(sites.values()) | set(selected_wind.values()))
    for offset in (0, 10, 20):
        cycle = target - engine.dt.timedelta(minutes=offset)
        observed = engine.iso(cycle)
        if previous_rain.get("observed", "") >= observed:
            break
        try:
            fields = hub.collect_observation_fields(engine.OPENER, key, cycle, cells, {})
        except urllib.error.HTTPError as error:
            error.close()
            break
        if wind_cache is not None:
            for rid,pos in {**sites,**selected_wind}.items():
                speed=fields.get('WSD',{}).get(pos)
                if speed is not None and 0<=speed<150 and observed>wind_cache.get(rid,{}).get('observed',''):
                    wind_cache[rid]=dict(site=(wind_sites or {}).get(rid,{}),observed=observed,received_at=engine.iso(engine.now()),speed=speed)
        if fields.get("T1H"):
            try:record_morning(engine.STATE.parent,cycle,fields["T1H"])
            except OSError:pass
        if not all(variable in fields for variable in hub.OBSERVATION_VARIABLES):
            continue
        received = engine.iso(engine.now())
        obs = dict(obs)
        for rid, coords in sites.items():
            current = {variable: values[coords] for variable, values in fields.items() if coords in values}
            if all(variable in current for variable in hub.OBSERVATION_VARIABLES):
                obs[rid] = dict(observed=observed, received_at=received, current=current)
        rain = dict(previous_rain.get("regions", {}))
        for rid, coords in regions.items():
            values = [fields["RN1"][cell] for cell in coords if cell in fields["RN1"]]
            if values:
                rain[rid] = dict(total=len(coords), received=len(values), observed=observed,
                                 minimum=min(values), maximum=max(values))
        rain_state.update(observed=observed, regions=rain)
        break
    return result, obs, rain_state


def verify_portal_key(key, transport=None):
    opener = PlatformTransport(transport) if transport is not None else engine.OPENER
    client = PortalClient(opener, portal_key=key)
    stamp = engine.now()
    _, _, x, y = engine.REGIONS[0]
    for kind in ("getUltraSrtNcst", "getVilageFcst"):
        rows, _, issue = client.fetch("", kind, x, y, stamp)
        if not rows:
            return json.dumps({"ok": False, "issue": f"{SERVICES[kind]} · {issue}"}, ensure_ascii=False)
    return json.dumps({"ok": True})


def site_observations(sites, key, stamp, previous, force):
    """Isolate display-only observations from city forecasts and alert history."""
    chosen = {rid: sites[rid] for rid, *_ in engine.REGIONS if rid in sites}
    if not chosen:
        return {}
    latest = engine.iso(engine.bases(stamp, "getUltraSrtNcst")[0])

    def load(item):
        rid, site = item
        old = previous.get("site_observations", {}).get(rid, {})
        if old.get("site") != site:
            old = {}
        if not force and old.get("observed") == latest and not old.get("obs_stale", True):
            return rid, old
        try:
            rows, base, _ = engine.fetch(key, "getUltraSrtNcst", site["x"], site["y"], stamp)
            fields = engine.observation_fields(rows, base, stamp, old)
        except (OSError, ValueError, KeyError, TypeError):
            fields = engine.observation_fields([], None, stamp, old)
        if fields['obs_stale'] and old.get('received_at'):fields['received_at']=old['received_at']
        if not fields["obs_stale"]:
            fields["received_at"] = engine.iso(engine.now())
        return rid, dict(site=site, **fields)

    with ThreadPoolExecutor(max_workers=3) as pool:
        return dict(pool.map(load, chosen.items()))


def android_app():
    from java import jclass,cast
    return cast(jclass('com.chaquo.python.android.AndroidPlatform'),jclass('com.chaquo.python.Python').getPlatform()).getApplication()

def is_foreground(root):
    try:
        return (root / 'app-foreground').exists()
    except OSError:
        return False

def plan_tick(when):
    from java import jclass
    app=android_app()
    work=jclass('androidx.work.WorkManager').getInstance(app)
    cls=app.getClassLoader().loadClass('kr.winterwatch.mobile.WeatherWorker')
    limits=jclass('androidx.work.Constraints$Builder')()
    limits.setRequiredNetworkType(jclass('androidx.work.NetworkType').CONNECTED)
    req=jclass('androidx.work.OneTimeWorkRequest$Builder')(cls)
    req.setConstraints(limits.build())
    req.addTag('kma-bg-tick')
    delay=max(1,int(when-time.time()+0.999))
    req.setInitialDelay(delay,jclass('java.util.concurrent.TimeUnit').SECONDS)
    tag='kma-tick-'+str(int(when))
    work.enqueueUniqueWork(tag,jclass('androidx.work.ExistingWorkPolicy').KEEP,req.build())
    return tag

def audit_tick(root,event,**data):
    if event in ('warning','warning-dispatched','notification-permission-denied','early-notice-error','worker-enter','near-grid','grid-saved','finish','near-failure','grid-start','grid-complete','grid-pending','dns-retry'):
        try:
            from java import jclass
            safe={k:v for k,v in data.items() if k in ('cycle','issue','target','manual','status','verified','received','fetched','attempts','complete','reason','http','attempt','ok','count','checked','latency_ms')}
            safe['screen']=bool(android_app().getSystemService('power').isInteractive())
            jclass('android.util.Log').i('WWInsideSync',event+' '+json.dumps(safe))
        except Exception:pass
    try:
        app=android_app()
        power=app.getSystemService('power')
        bat=app.getSystemService('batterymanager')
        data.update(screen=bool(power.isInteractive()),charging=bool(bat.isCharging()),uah=int(bat.getIntProperty(1)),pct=int(bat.getIntProperty(4)))
        from java import jclass,cast
        intent=app.registerReceiver(cast(jclass('android.content.BroadcastReceiver'),None),jclass('android.content.IntentFilter')('android.intent.action.BATTERY_CHANGED'))
        data['plugged']=intent.getIntExtra('plugged',-1) if intent else -1

    except Exception as ex:data['probe_error']=type(ex).__name__
    try:
        path=root/'cadence.log'
        if path.exists() and path.stat().st_size>4000000:os.replace(path,root/'cadence.previous')
        with path.open('a',encoding='utf-8') as out:
            out.write(json.dumps(dict(at=engine.now().isoformat(timespec='seconds'),event=event,**data),ensure_ascii=False)+'\n')
    except OSError:pass

def schedule_tick(root,when):
    if not is_foreground(root):
        return
    try:audit_tick(root,'scheduled',tag=plan_tick(when))
    except Exception as ex:audit_tick(root,'schedule-failed',reason=type(ex).__name__)

def warn_only(previous):
    try:
        req=urllib.request.Request(engine.OFFICIAL_WARNING_URL,headers={'Cache-Control':'no-cache'})
        with engine.OPENER.open(req,timeout=12) as r:html=r.read(1000001).decode('utf-8')
        stamp=engine.now()
        result=dict(checked=engine.iso(stamp),items=engine.parse_official_warnings(html,stamp))
        try:result['_snow']=engine.reported_snow_observations(html,stamp)
        except ValueError:pass
        return result
    except (OSError,ValueError):
        return {**previous.get('official_warnings',{}),'error':True}

def notifications_allowed():
    try:
        app=android_app()
        return (app.checkSelfPermission('android.permission.POST_NOTIFICATIONS')==0 and
                bool(app.getSystemService('notification').areNotificationsEnabled()))
    except Exception:
        return False

def early_notice(root,warnings,previous):
    if warnings.get('error'):return
    wanted={x[0] for x in engine.REGIONS}
    fields=('area','kind','level','announced','effective','scheduled')
    def identity(w):return 'kma:'+':'.join(str(w.get(k,'')) for k in fields)
    changes=[w for w in warnings['items'] if w.get('region_id') in wanted and not w.get('ended') and not w.get('cancelled')]
    test=root/'notification-test.once'
    if not changes and not test.exists():return
    try:
        from java import jclass
        app=android_app()
        if not notifications_allowed():
            audit_tick(root,'notification-permission-denied',count=len(changes))
            return
        service=jclass('kr.winterwatch.mobile.WeatherNotifications').INSTANCE
        def deliver(lines):
            service.deliver(app,jclass('org.json.JSONObject')(json.dumps(dict(warning_alerts=lines,area_alerts=[]),ensure_ascii=False)))
        if test.exists():
            test.unlink()
            deliver(['[시험용] 수신 경로 점검입니다. 실제 기상특보가 아닙니다.'])
            audit_tick(root,'test-notification')
        if changes:
            with closing(sqlite3.connect(engine.ARCHIVE,timeout=5)) as con,con:
                con.execute("CREATE TABLE IF NOT EXISTS mobile_alerts (id TEXT PRIMARY KEY, seen TEXT)")
                lines=[]
                for w in changes:
                    if mark(con,identity(w),engine.iso(engine.now())):
                        lines.append('[기상청] '+w['area']+' '+w['kind']+' '+w['level']+(' · 발효 예정' if w.get('scheduled') else ''))
                if lines:
                    deliver(lines)
                    audit_tick(root,'warning-dispatched',count=len(lines),announced=[w.get('announced') for w in changes],checked=warnings.get('checked'))
    except Exception as ex:audit_tick(root,'early-notice-error',reason=type(ex).__name__)

# Restrict reuse to complete, validated responses with an identical issue.
class BatchFetch:
    def __init__(self,client):
        self.client=client
        self.guard=Lock()
        self.cache={}
        self.locks={}
        self.hits=0
    def __call__(self,key,kind,x,y,stamp,*,cycle=None):
        base=cycle if cycle is not None else engine.bases(stamp,kind)[0]
        ident=(kind,x,y,base)
        with self.guard:
            lock=self.locks.setdefault(ident,Lock())
        with lock:
            hit=self.cache.get(ident)
            if hit is not None:
                self.hits+=1
                return hit
            result=self.client.fetch(key,kind,x,y,stamp,cycle=cycle)
            rows,issued,error=result
            if rows and not error and issued==base and (cycle is None or kind!='getVilageFcst'):
                self.cache[ident]=result
            return result

def read_grid_cache(path,cycle):
    # Cache derived hourly data only. No risks, grades or credentials.
    import zlib
    side=path.with_name('verified-hours-v1.z')
    try:
        st=path.stat()
        identity=[st.st_size,st.st_mtime_ns,st.st_ino]
        header=next(cache_chunks(path))
        if cycle and engine.dt.datetime.fromisoformat(header['cycle'])!=cycle:return {},{},None
    except (ValueError,AttributeError,TypeError,OSError,KeyError,EOFError,StopIteration):
        return read_grid_raw(path,cycle)
    try:
        with side.open('rb') as f:
            if json.loads(f.readline(256))==[identity,header['cycle']]:
                forecasts={}
                dates={}
                with gzip.GzipFile(fileobj=f,mode='rb') as stream:
                    for line in stream:
                        x,y,values=json.loads(line)
                        fc={}
                        for at,fields in values:
                            if at not in dates:dates[at]=engine.dt.datetime.fromisoformat(at)
                            fc[dates[at]]=fields
                        forecasts[x,y]=fc
                if set(forecasts)==set(engine.load_area_grids()[2]):
                    return forecasts,{},header
    except (TypeError,ValueError,KeyError,AttributeError,OSError,zlib.error,EOFError):pass
    forecasts,extra,meta=read_grid_raw(path,cycle)
    if meta and set(forecasts)==set(engine.load_area_grids()[2]):
        tmp=side.with_suffix('.part')
        try:
            with tmp.open('wb') as f:
                f.write((json.dumps([identity,header['cycle']])+'\n').encode())
                with gzip.GzipFile(fileobj=f,mode='wb',compresslevel=1) as stream:
                    dates={}
                    for (x,y),fc in forecasts.items():
                        for at in fc:
                            if at not in dates:dates[at]=at.isoformat()
                        stream.write((json.dumps([x,y,[(dates[t],v) for t,v in fc.items()]],separators=(',',':'))+'\n').encode())
            os.replace(tmp,side)
        except (OSError,ValueError,TypeError):pass
    return forecasts,extra,meta

def resume_near(root,key,cycle,regions,grids):
    import zlib
    path=root/'near-parts.gz'
    fields={}
    coords=sorted(grids)
    marker=engine.iso(cycle)
    try:
        with gzip.open(path,'rt',encoding='utf8') as f:data=json.load(f)
        if data['issue']==marker and data['coords']==[list(c) for c in coords]:
            for at,var,vals in data['parts']:
                if len(vals)==len(coords) and all(isinstance(v,(int,float)) and 0<=v<float('inf') and (var!='PTY' or v in (0,1,2,3,5,6,7)) for v in vals):
                    fields[engine.dt.datetime.fromisoformat(at),var]=dict(zip(coords,vals))
    except (ValueError,KeyError,TypeError,AttributeError,EOFError,zlib.error,OSError):pass
    try:
        result=hub.collect_grid(engine.OPENER,key,cycle,regions,grids,fields)
    except (OSError,ValueError):
        parts=[[at.isoformat(),var,[v[c] for c in coords]] for (at,var),v in fields.items() if len(v)==len(coords) and all(c in v for c in coords)]
        if parts:
            try:
                tmp=path.with_suffix('.partial')
                with gzip.open(tmp,'wt',encoding='utf8',compresslevel=1) as f:
                    json.dump(dict(issue=marker,coords=coords,parts=parts),f,allow_nan=False)
                os.replace(tmp,path)
            except (OSError,ValueError):pass
        raise
    return result

_run_lock=Lock()
def run(*args,**kwargs):
    with _run_lock:
        started=time.process_time()
        try:
            return _run(*args,**kwargs)
        finally:
            try:
                from java import jclass
                stats=jclass('android.net.TrafficStats')
                uid=android_app().getApplicationInfo().uid
                jclass('android.util.Log').i('WWInsidePerf','cpu_ms=%d uid_rx=%d uid_tx=%d'%(int(1000*(time.process_time()-started)),stats.getUidRxBytes(uid),stats.getUidTxBytes(uid)))
            except Exception:pass

def _run(asset_path, store_path, key, transport=None, hub_key="", force_core=False, selected="", observation_sites="{}"):
    root = configure(asset_path, store_path, transport)
    client = PortalClient(engine.OPENER, key, hub_key)
    old_regions = engine.REGIONS
    wanted = set(selected.split(","))
    engine.REGIONS = [r for r in old_regions if r[0] in wanted] or old_regions
    old_fetch = engine.fetch
    engine.fetch = BatchFetch(client)
    try:
        return collect_snapshot(root, key, hub_key, client, force_core, json.loads(observation_sites))
    finally:
        engine.fetch = old_fetch
        engine.REGIONS = old_regions


def cached_weather_ready(previous):
    area=previous.get('area_forecast') or {}
    return bool((previous.get('readiness') or {}).get('core_ready') and area.get('regions')
                and not any(area.get(k) for k in ('incomplete','stale','fallback','unverified'))
                and not (previous.get('mobile') or {}).get('errors'))


def collect_snapshot(root, key, hub_key, client, force_core, sites=None):
    state_path = root / "dashboard-state.json"
    backup_path = root / "dashboard-last-good.json"
    previous = read_json(state_path, None)
    if not isinstance(previous, dict):
        previous = read_json(backup_path, {})
    stamp=engine.now()
    now=int(stamp.timestamp())
    run_started=time.monotonic()
    audit_tick(root,'worker-enter',slot_lag_seconds=now%300,manual=bool(force_core))
    fg=is_foreground(root)
    if (key or hub_key) and fg:
        for offset in (1,2,3):schedule_tick(root,(now//300+offset)*300)
    slots=read_json(root/'cadence.json',{})
    issue,next_release=hub.grid_window(now)
    if fg and hub_key and next_release%300 and slots.get('next_release')!=next_release:
        try:
            tag=plan_tick(next_release)
            slots['next_release']=next_release
            audit_tick(root,'release-plan',tag=tag)
            emit_json(root/'cadence.json',slots)
        except Exception as ex:audit_tick(root,'schedule-failed',reason=type(ex).__name__)
    prev_warn=previous.get('official_warnings',{})
    do_warn=force_core or slots.get('warn')!=now//300 or (root/'notification-test.once').exists()
    warning_start=time.monotonic()
    warning=warn_only(previous) if do_warn else prev_warn
    if do_warn:
        if warning.get('error') and (key or hub_key) and slots.get('warn_retry')!=now//300:
            slots['warn_retry']=now//300
            schedule_tick(root,int(time.time())+60)
        audit_tick(root,'warning',latency_ms=int((time.monotonic()-warning_start)*1000),ok=not warning.get('error'),count=len(warning.get('items',[])),checked=warning.get('checked'))
        early_notice(root,warning,previous)
        if not warning.get('error'):slots['warn']=now//300
    selected={r[0] for r in engine.REGIONS}
    changed=([w for w in warning.get('items',[]) if w.get('region_id') in selected]!=prev_warn.get('items',[]) or bool(warning.get('error'))!=bool(prev_warn.get('error')))
    latest=engine.iso(engine.bases(stamp,'getVilageFcst')[0])
    cached_area=previous.get('area_forecast',{})
    grid_due=force_core or (fg and (cached_area.get('cycle')!=latest or any(cached_area.get(k) for k in ('incomplete','stale','fallback'))))
    obs_due=force_core or (fg and (slots.get('obs')!=now//600 or read_json(root/'aws-minima.json',{}).get('parser')!=3 and bool(hub_key) and (stamp.hour<6 or stamp.hour>=10) and (stamp.month<=4 or stamp.month>=10)))
    near_due=force_core or (fg and slots.get('near')!=(now-900)//1800)
    prev_grid=previous.get('hub_near_forecast',{})
    target_issue=engine.iso(hub.near_target(stamp))
    last_cycle=prev_grid.get('cycle') or ''
    need_grid=last_cycle<target_issue or last_cycle>engine.iso(stamp) or not prev_grid.get('received_at') or (bool(hub_key) and not hub.complete(prev_grid,engine.load_area_grids()[1]))
    retry_at=slots.get('retry_near_at',0)
    retry_now=slots.get('retry_near_issue')==issue and retry_at and now>=retry_at
    probe=[issue,now//300,bool(retry_now)]
    near_grid_due=bool(hub_key and need_grid and (force_core or
        (fg and slots.get('grid_probe')!=probe and prev_grid.get('blocked_issue')!=target_issue)))
    def retry_near(result):
        if not near_grid_due or result.get('cycle')==target_issue or result.get('blocked_issue')==target_issue:return
        end=int(time.time())
        if slots.get('retry_near_issue')!=issue and end%300<190 and end+90<next_release:
            slots.update(retry_near_issue=issue,retry_near_at=end+90)
            schedule_tick(root,end+90)
    live=previous.get('live_aws',{})
    light_only=not (force_core or changed or grid_due or obs_due or near_due or near_grid_due or not previous)
    if force_core or (fg and (slots.get('minute_obs')!=now//300 or 'live_aws' not in previous)):
        live=live_fetch(root,hub_key,sites or {})
        previous['live_aws']=live
        slots['minute_obs']=now//300
        if previous.get("mode")=="live" and not (light_only and do_warn):emit_json(state_path,previous)
        emit_json(root/'cadence.json',slots)

    # Only an off-cycle grid update. Avoid re-running unrelated API clients.
    if near_grid_due and not (force_core or changed or grid_due or obs_due or near_due or do_warn) and cached_weather_ready(previous):
        updated,_,_=collect_hub(hub_key,stamp,previous,True,False)
        retry_near(updated)
        slots['grid_probe']=probe
        near_grid_due=False
        previous['hub_near_forecast']=updated
        # Re-evaluate via the normal pipeline whenever an alert could appear or clear.
        regions=cached_area.get('regions',[])
        changed=len(regions)!=len(engine.REGIONS) or any(
            any(row.get('near_rank') for row in prev_grid.get('regions',{}).get(r['id'],[]))
            or any(row.get('near_rank') for row in previous.get('near_forecast',{}).get('sites',{}).get(r['id'],[]))
            or 'cells' not in r or near_alerts(r,previous.get('near_forecast',{}),updated,stamp)
            for r in regions)
        if not changed:
            written=emit_json(state_path,previous)
            emit_json(root/'cadence.json',slots)
            saved=written.get('hub_near_forecast',{})
            _,areas,coords=engine.load_area_grids()
            audit_tick(root,'grid-saved',cycle=saved.get('cycle'),status=saved.get('status'),verified=len(coords) if hub.complete(saved,areas) else 0)
    if not (force_core or changed or grid_due or obs_due or near_due or near_grid_due or not previous):
        if do_warn:
            previous['official_warnings']=warning_state(warning,previous)
            emit_json(state_path,previous)
            emit_json(root/'cadence.json',slots)
        audit_tick(root,'light',checked=do_warn)
        return json.dumps(dict(ready=cached_weather_ready(previous),retryable=False,area_alerts=[],warning_alerts=[],errors=[],key_configured=bool(key or hub_key)))
    old = read_json(engine.STATE, {})
    if not isinstance(old, dict):
        old = {}
    if force_core:
        for region in old.get("regions", []):
            region["_refresh"] = True
    component_errors = []

    def result(task, label, fallback):
        try:
            return task.result()
        except (OSError, ValueError, TypeError, KeyError, sqlite3.Error) as error:
            component_errors.append(f"{label} 처리 실패 ({type(error).__name__})")
            return fallback

    def prepare_mornings():
        try:backfill_morning(root,stamp,hub_key)
        except (OSError,ValueError,KeyError,TypeError):audit_tick(root,'morning-backfill-error')
        try:refresh_minima(root,stamp,hub_key)
        except (OSError,ValueError,KeyError,TypeError):audit_tick(root,'aws-unavailable')

    emit_lock=Lock()
    last_stage_emit=0.0
    def emit_syncing(stage,force=False,extra_warn=False):
        nonlocal last_stage_emit
        if previous.get("mode")!="live" or not isinstance(previous.get("regions"),list):return
        now_m=time.monotonic()
        if not force and now_m-last_stage_emit<3.0:return
        with emit_lock:
            last_stage_emit=now_m
            snap=dict(previous)
            if extra_warn:snap['official_warnings']=warning_state(warning,previous)
            mob=dict(previous.get('mobile') or {})
            mob.update(syncing=True,sync_stage=stage,app_version=APP_VERSION,app_build=APP_BUILD)
            snap['mobile']=mob
            try:emit_json(state_path,snap)
            except Exception:pass
    if not light_only:
        emit_syncing("공식 특보 반영 완료 · 예보 수집 중",force=True,extra_warn=do_warn)
    unavailable = {**previous.get("area_forecast", {}), "stale": True}
    timings={}
    def timed(label,fn,*a,**kw):
        t0=time.monotonic()
        try:return fn(*a,**kw)
        finally:timings[label]=int((time.monotonic()-t0)*1000)
    def on_area_progress(recv,total,stage):
        if stage in ("start","collect"):
            emit_syncing(f"예보 격자 수집 중 ({recv}/{total})")
    with ThreadPoolExecutor(max_workers=6) as pool:
        morning_task = pool.submit(timed,'morning_ms',prepare_mornings) if (hub_key and (fg or force_core)) else None
        local = pool.submit(timed,'local_ms',site_observations, sites or {}, key, stamp, previous, force_core)
        official = pool.submit(timed,'official_ms',official_pages, previous,warning)
        wind_cache={k:v for k,v in previous.get('site_wind',{}).items() if v.get('site')==(sites or {}).get(k,{})}
        grid = pool.submit(timed,'grid_ms',collect_hub, hub_key, stamp, previous,near_grid_due,obs_due,sites,wind_cache)
        if key or hub_key:
            core = pool.submit(timed,'core_ms',engine.collect, key, old, stamp)
            near = pool.submit(timed,'near_ms',collect_near, key, stamp, {} if force_core else previous.get("near_forecast", {})) if near_due else pool.submit(lambda:previous.get("near_forecast",{}))
            morning_wait = (lambda: morning_task.result()) if morning_task is not None else None
            area_task = pool.submit(timed,'area_ms',collect_area, root, key, stamp, previous, None, morning_wait, on_area_progress)
            core_fallback = {**old, "mode": "live", "updated": engine.iso(stamp), "new_alerts": [],
                             "regions": [{**item, "obs_stale": True, "forecast_stale": True, "evidence": {}}
                                         for item in old.get("regions", [])]}
            obj = result(core, "관심지역 수집 또는 이력 저장", core_fallback)
            representative_errors = [item for region in obj["regions"] for item in region.get("errors", [])]
            if representative_errors and all(is_rejected(error) for error in representative_errors) and not any(
                    r.get("evidence", {}).get("forecast_received") for r in obj["regions"]):
                area = unavailable
                errors = sorted(set(representative_errors))
            else:
                try:
                    area, errors = area_task.result()
                except (OSError, ValueError, TypeError, KeyError, sqlite3.Error) as error:
                    area, errors = unavailable, [f"시·군 예보 처리 실패 ({type(error).__name__})"]
            near = result(near, "대표지점 초단기예보", previous.get("near_forecast", {}))
        else:
            obj = {**old, "mode": "live", "updated": engine.iso(stamp),
                   "regions": [], "new_alerts": [], "alerts": [], "low": None}
            area, errors, near = {}, [], {}
            representative_errors = []
        warnings, snow = result(official, "공식 특보", ({"error": True}, []))
        hub_near, hub_obs, rain = result(grid, "API허브 전국 격자", ({**prev_grid,"status": "unavailable"}, previous.get("hub_observations",{}),previous.get("area_rain",{})))
    if area.get("regions"):
        try:
            age = engine.now() - engine.dt.datetime.fromisoformat(area["cycle"])
        except (KeyError, ValueError, TypeError):
            age = None
        if age is None or not engine.dt.timedelta() <= age <= 4 * engine.H:
            area["stale"] = True
            errors.append("단기예보 발표시각 누락 또는 유효시간 경과")
        fc_rows = (obj.get("readiness") or {}).get("regions", [])
        fc_ready = len(fc_rows) == len(engine.REGIONS) and all(r.get("forecast") for r in fc_rows)
        area["unverified"] = bool(errors or component_errors or
                                  area.get("fallback") or area.get("incomplete") or
                                  not fc_ready)
        if area["unverified"] and not area.get("stale"):
            # Preserve positive signals, but never publish an unverified all-clear.
            for region in area["regions"]:
                if region.get("rank") == 1:
                    region["rank"] = 0
                region["check_required"] = True
                for stat in region.get("hazards", {}).values():
                    if stat.get("rank") == 1:
                        stat["rank"] = 0
    warnings = warning_state(warnings, previous)
    wanted = {r[0] for r in engine.REGIONS}
    for field in ("items", "ended"):
        warnings[field] = [w for w in warnings.get(field, []) if w.get("region_id") in wanted]
    snow = snow_rows(snow)
    combine_risks(area, warnings, obj, snow, near, stamp, hub_obs, hub_near)
    record_assessment(area, warnings, snow, previous, obj, stamp)
    try:
        area_changes, warning_changes = publish_history(root, obj, area, warnings)
    except (OSError, ValueError, sqlite3.Error) as error:
        component_errors.append(f"수집 이력 저장 실패 ({type(error).__name__})")
        area_changes, warning_changes = [], []
    state = engine.present(obj)
    regional_status = client.region_details(stamp)
    region_diagnostics = {status["id"]: status for status in regional_status}
    for region in state["regions"]:
        status = region_diagnostics.get(region["id"])
        if status is None:
            continue
        status.update(observed=region.get("observed"), observation_stale=region.get("obs_stale", True),
                      forecast=region.get("forecast_time"), forecast_stale=region.get("forecast_stale", True),
                      valid_24h=region.get("evidence", {}).get("valid_24h", {}))
    issues = list(dict.fromkeys(errors + component_errors + representative_errors))
    fc_rows = (state.get("readiness") or {}).get("regions", [])
    ready = bool(len(fc_rows) == len(engine.REGIONS) and all(r.get("forecast") for r in fc_rows))
    state.update(source="KMA_LIVE", area_forecast=area, official_warnings=warnings, snow_observations=snow_rows(snow),
                 near_forecast=near, hub_near_forecast=hub_near, hub_observations=hub_obs, area_rain=rain,
                 mobile=dict(key_configured=bool(key or hub_key), checked=engine.iso(engine.now()),
                             syncing=False, sync_stage="",
                             app_version=APP_VERSION, app_build=APP_BUILD,
                             query_time=engine.iso(stamp), diagnostics=regional_status,
                             errors=issues, forecast_stale=bool(area.get("stale"))))
    state['live_aws']=live
    state['site_wind']=wind_cache
    state["site_observations"] = local.result()
    state["brief"] = engine.briefing(state)
    ready = bool(ready and area.get("regions") and not area.get("stale") and not area.get("unverified"))
    verified = ready and all(not r.get("check_required") and not r["limited"] for r in area["regions"])
    for field, success in (("last_received", ready and not warnings.get("error")), ("last_evaluated", verified)):
        value = engine.iso(stamp) if success else previous.get("mobile", {}).get(field)
        if value:
            state["mobile"][field] = value
    state["mobile"]["region_list"] = [dict(id=rid,name=name,x=x,y=y) for rid,name,x,y in engine.REGIONS]
    if obs_due:slots['obs']=now//600
    retry_near(hub_near)
    if near_grid_due:slots['grid_probe']=probe
    if near_due:slots['near']=(now-900)//1800
    emit_json(root/'cadence.json',slots)
    if area.get('incomplete') or area.get('fallback') or area.get('stale') or not area.get('regions'):
        if not any(map(is_rejected,issues)) and slots.get('retry')!=latest and (key or hub_key):
            schedule_tick(root,int(time.time())+120)
            slots['retry']=latest
            emit_json(root/'cadence.json',slots)
    # A new warning slot or short-range release may fall inside a long area pass.
    finished=int(time.time())
    crossed=(finished//300!=now//300 or (hub_key and finished>=next_release))
    if (key or hub_key) and crossed and not warning.get('error'):
        schedule_tick(root,finished+5)
    if (key or hub_key) and finished//300!=now//300:
        for offset in (1,2,3):schedule_tick(root,(int(time.time())//300+offset)*300)
    audit_tick(root,'stage-timings',total_ms=int((time.monotonic()-run_started)*1000),**timings)
    audit_tick(root,'finish',cycle=area.get('cycle'),received=area.get('new_cycle_received'),obs=obs_due,near=near_due,grid=grid_due,warning_error=bool(warnings.get('error')),complete=not any(area.get(k) for k in ('incomplete','fallback','stale')) and bool(area.get('regions')))
    stored=emit_json(state_path, state)
    if stored.get("source") != "KMA_LIVE":
        raise OSError("Dashboard snapshot verification failed")
    saved=stored.get('hub_near_forecast',{})
    if hub_key:
        _,areas,coords=engine.load_area_grids()
        audit_tick(root,'grid-saved',cycle=saved.get('cycle'),status=saved.get('status'),verified=len(coords) if hub.complete(saved,areas) else 0)
    if verified:
        import shutil
        tmp=backup_path.with_suffix('.copy')
        with state_path.open('rb') as src,tmp.open('wb') as dst:
            shutil.copyfileobj(src,dst)
            dst.flush()
            os.fsync(dst.fileno())
        os.replace(tmp,backup_path)
    return json.dumps({"area_alerts": area_changes, "warning_alerts": warning_changes,
                       "ready": ready, "retryable": not ready and (any(map(is_transient, issues)) or
                       bool((area.get("incomplete") or area.get("fallback") or area.get("stale")) and not any(map(is_rejected, issues)))),
                       "errors": issues, "key_configured": bool(key or hub_key)}, ensure_ascii=False)
