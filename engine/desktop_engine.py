# Generated from the PC weather.py before the Android port.
import copy, sqlite3, hashlib, datetime as dt, json, math, os, re, threading
import tempfile, urllib.parse, urllib.request, urllib.error
from contextlib import closing
from functools import lru_cache
from pathlib import Path
from html import unescape
from html.parser import HTMLParser
from concurrent.futures import ThreadPoolExecutor

ROOT = Path(__file__).resolve().parent
STATE = ROOT / 'state.json'
ARCHIVE = ROOT / 'history.sqlite3'
LOW = None
KST=dt.timezone(dt.timedelta(hours=9))

H=dt.timedelta(hours=1)

REGIONS=[('ICHEON', '이천', 68, 121), ('GAPYEONG', '가평', 69, 133), ('YANGJU', '양주', 61, 131), ('HONGCHEON', '홍천', 75, 130), ('YANGPYEONG', '양평', 69, 125)]

YEOJU_OBSERVATION=('YEOJU','여주',71,121)
REGIONS.append(YEOJU_OBSERVATION)
REGIONS.extend([('NAMYANGJU','남양주',64,128),('SEONGNAM','성남',63,124),
                ('YONGIN','용인',64,119),('GURI','구리',62,127),('POCHEON','포천',64,134),
                ('SEJONG','세종',66,103),('GYEONGSAN','경산',91,90)])

API='https://apis.data.go.kr/1360000/VilageFcstInfoService_2.0/'

OFFICIAL_WARNING_URL='https://www.weather.go.kr/w/wnuri-fct/weather/warning.do'

CITY_OBS_URL="https://www.weather.go.kr/w/weather/land/city-obs.do"

# WSD only. Interest is ~70% of advisory (10 m/s flat, 12 m/s mountain).
WIND_LIMITS = {False: (10, 14, 21), True: (12, 17, 24)}

def wind_level(speed, mountain=False):
    interest, watch, danger = WIND_LIMITS[mountain]
    if speed is None or speed < interest:
        return 0
    return 2 if speed >= danger else 1 if speed >= watch else .5

SNOW_ADVISORY_CM=5

SNOW_WARNING_CM=20

SNOW_MOUNTAIN_WARNING_CM=30

def now(): return dt.datetime.now(KST)

def iso(t): return t.isoformat(timespec='minutes')

def number(x):
    try:
        v=float(x); return v if math.isfinite(v) and v not in (-99,-999,-9999) else None
    except (ValueError,TypeError): return None

def bounds(x,unit=None):
    s=str(x).strip().replace(' ','')
    if unit=='cm' and s in ('미량','미량적설','흔적'):return (0.,math.nextafter(1.,0.))
    if s in ('0','0.0') or (s=='강수없음' and unit!='cm') or (s=='적설없음' and unit!='mm'):return (0.,0.)
    if unit and any(u in s for u in ('mm','cm') if u!=unit):return None
    m=re.fullmatch(r'(\d+(?:\.\d+)?)(?:mm|cm)?',s)
    if m:return (float(m[1]),float(m[1]))
    m=re.fullmatch(r'(\d+(?:\.\d+)?)(?:mm|cm)?[~～-](\d+(?:\.\d+)?)(?:mm|cm)?',s)
    if m and float(m[1])<=float(m[2]):return float(m[1]),float(m[2])
    m=re.fullmatch(r'(\d+(?:\.\d+)?)(?:mm|cm)?미만',s)
    if m:return 0.,math.nextafter(float(m[1]),-math.inf) if float(m[1])>0 else 0.
    m=re.fullmatch(r'(\d+(?:\.\d+)?)(?:mm|cm)?이상',s)
    if m:return float(m[1]),None
    return None

def bases(t,kind):
    t=t.astimezone(KST)
    if kind=='getUltraSrtFcst':
        release=(t-dt.timedelta(minutes=45)).replace(minute=30,second=0,microsecond=0)
        return [release,release-H]
    if kind=='getUltraSrtNcst':
        a=(t-dt.timedelta(minutes=45)).replace(minute=0,second=0,microsecond=0); return [a,a-H]
    a=t-dt.timedelta(minutes=10); opts=[a.replace(hour=h,minute=0,second=0,microsecond=0)-dt.timedelta(days=d) for d in (0,1) for h in (2,5,8,11,14,17,20,23)]
    return sorted((v for v in opts if v<=a),reverse=True)[:2]

class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self,*args,**kwargs):return None

OPENER=urllib.request.build_opener(NoRedirect())

def fetch(key,kind,x,y,t,*,cycle=None):
    last='응답 없음'
    for base in ([cycle] if cycle is not None else bases(t,kind)):
        q={'serviceKey':key,'pageNo':1,'numOfRows':1000,'dataType':'JSON','base_date':base.strftime('%Y%m%d'),'base_time':base.strftime('%H%M'),'nx':x,'ny':y}
        try:
            with OPENER.open(API+kind+'?'+urllib.parse.urlencode(q),timeout=18) as r: obj=json.load(r)
            res=obj['response']; code=str(res['header']['resultCode'])
            if code!='00':last='API 응답코드 '+code; continue
            body=res['body']; rows=body['items']['item']; total=int(body['totalCount'])
            if not isinstance(rows,list) or not rows: last='응답 누락';continue
            for page in range(2,math.ceil(total/1000)+1):
                q['pageNo']=page
                with OPENER.open(API+kind+'?'+urllib.parse.urlencode(q),timeout=18) as r: extra=json.load(r)['response']
                if str(extra['header']['resultCode'])!='00':raise ValueError('page failure')
                rows.extend(extra['body']['items']['item'])
            if len(rows)!=total:last='응답 누락 또는 중복';continue
            ids=[(str(v.get('fcstDate')),str(v.get('fcstTime')),str(v.get('category'))) for v in rows]
            if len(ids)!=len(set(ids)):last='중복 응답';continue
            if any(str(v.get('nx'))!=str(x) or str(v.get('ny'))!=str(y) for v in rows):last='격자 불일치';continue
            response_cycles={(str(row.get('baseDate')),str(row.get('baseTime')).zfill(4)) for row in rows}
            expected_cycles={(q['base_date'],q['base_time'])}
            if kind=='getUltraSrtFcst':
                # The public portal can stamp an HH30 request as HH00 in its response.
                expected_cycles.add((q['base_date'],base.strftime('%H00')))
            if len(response_cycles)!=1 or not response_cycles<=expected_cycles:
                last='발표회차 불일치'
                continue
            return rows,base,None
        except urllib.error.HTTPError as exc:
            last=f'HTTP {exc.code}'
            with exc:
                try:
                    gateway=json.loads(exc.read(8192))['OpenAPI_ServiceResponse']['cmmMsgHeader']
                    code=str(gateway['returnReasonCode'])
                    if re.fullmatch(r'[0-9]{1,3}',code):
                        last+=f' · API 응답코드 {code}'
                except (OSError, ValueError, KeyError, TypeError):
                    pass
            if exc.code in (401,403,429):
                break
        except Exception as e:last=type(e).__name__ # never expose key or URL
    return [],None,last

@lru_cache(maxsize=512)
def forecast_hour(day, clock):
    if len(day)!=8 or len(clock)!=4 or not (day+clock).isdigit():
        raise ValueError('invalid forecast date')
    if clock=='2400':
        return dt.datetime.strptime(day,'%Y%m%d').replace(tzinfo=KST)+24*H
    return dt.datetime.strptime(day+clock,'%Y%m%d%H%M').replace(tzinfo=KST)

def forecast(rows):
    out={}
    for r in rows:
        try:t=forecast_hour(str(r['fcstDate']),str(r['fcstTime']).zfill(4)); k=r['category'];v=r['fcstValue']
        except (KeyError,ValueError):continue
        d=out.setdefault(t,{})
        if k in d and d[k]!=v:d[k]=None
        else:d[k]=v
    return out

# Preserve legacy ranks 0/1/2/3 in persisted JSON and SQLite.
GRADES={0:'평가 제한',1:'양호',1.5:'관심',2:'주의',3:'위험'}
SNOW_TYPES={2,3,6,7}

RAIN_LIMITS = {3: (30, 60, 90), 12: (55, 110, 180)}

def rain_level(hours, mm):
    interest, watch, danger = RAIN_LIMITS[hours]
    return 2 if mm >= danger else 1 if mm >= watch else .5 if mm >= interest else 0

def rain_peak(metrics):
    # Confirm with the lower bound. A different window/grid may have the largest upper bound.
    best = max(metrics, key=lambda m: (m['lower'], m['complete'], m['upper'] or 0)).copy()
    n = best['window']
    upper_bounds = (m.get('possible_upper',m['upper']) for m in metrics)
    top = max((v for v in upper_bounds if v is not None), default=None)
    possible = rain_level(n, top) if top is not None else 0
    best['possible_upper'] = top
    best['value'] = f"{n}시간 {amount(best['lower'],best['upper'],'mm')}"
    if possible > best['level']:
        best['value'] += f" · 상한 {top:g}mm 기준 {GRADES[1+possible]} 도달 가능"
    return best

def evaluate(f,t,low=None,mountain=False,rain_hours=None):
    low=LOW if low is None else low
    start=t.replace(minute=0,second=0,microsecond=0)+H
    times=[start+i*H for i in range(24)]
    results=[]
    for name,cat,windows,unit in [('호우','PCP',[(n,limits[1]) for n,limits in RAIN_LIMITS.items()],'mm'),('대설','SNO',[(24,SNOW_ADVISORY_CM)],'cm')]:
        vals=[bounds(f.get(x,{}).get(cat),unit) for x in times]
        missing=any(x is None or x[1] is None for x in vals)
        snow_signal=False
        if cat=='SNO':
            types=[number(f.get(x,{}).get('PTY')) for x in times]
            snow_signal=any(p in SNOW_TYPES for p in types) or any(
                v and (v[0]>0 or (v[1] or 0)>0) for v in vals)
            missing |= any(p not in range(8) for p in types)
        metrics=[]
        for n,threshold in windows:
            candidates=[]
            for i in range(n-1,24):
                seq=vals[i-n+1:i+1]; known=[v for v in seq if v is not None]
                if not known:continue
                lo=math.fsum(v[0] for v in known)
                hi=sum(v[1] for v in known) if len(known)==n and all(v[1] is not None for v in known) else None
                if cat=='PCP' and hi is not None:
                    # Preserve an exclusive bound such as <1 mm even if summing rounds it up.
                    upper=[v[1] for v in known]
                    limits=[math.ceil(v) if v==math.nextafter(math.ceil(v),-math.inf) else v for v in upper]
                    hi=math.fsum(limits)
                    if limits!=upper:hi=math.nextafter(hi,-math.inf)
                # Known lower bound is evidence even with missing values. Unknown upper is not evidence of normality.
                if cat=='PCP':
                    level=rain_level(n,lo)
                    if level and rain_hours is not None:
                        for k in range(i-n+1,i+1):
                            rain_hours[k]=max(rain_hours[k],level)
                else:
                    danger=SNOW_MOUNTAIN_WARNING_CM if mountain else SNOW_WARNING_CM
                    level=2 if lo>=danger else 1 if lo>=threshold else .5 if snow_signal else 0
                if len(known)==n or level:
                    candidates.append(dict(level=level,lower=lo,upper=hi,window=n,threshold=threshold,complete=len(known)==n and hi is not None,window_start=iso(times[i-n+1]),window_end=iso(times[i])))
            if candidates:
                best=max(candidates,key=lambda z:(z['level'],z['upper'] is None and z['level']>0,z['upper'] if z['upper'] is not None else z['lower'],z['lower']))
                best['value']=f"{n}시간 {amount(best['lower'],best['upper'],unit)}"
                if cat=='PCP':best=rain_peak(candidates)
                metrics.append(best)
        level=max((m['level'] for m in metrics),default=0)
        if cat=='SNO' and snow_signal:
            level=max(.5,level)
        r=dict(name=name,level=level,missing=missing,metrics=metrics,
               status=GRADES[level+1 if level else 0 if missing else 1])
        if metrics:
            best=max(metrics,key=lambda z:(z['level'],z['lower']/z['threshold']))
            r.update({k:best[k] for k in ('lower','upper','window','value','window_start','window_end')})
        results.append(r)
    valid=[(x,number(f.get(x,{}).get('TMP'))) for x in times];valid=[(x,v) for x,v in valid if v is not None];miss=len(valid)!=24
    hit=low is not None and any(v<=low for _,v in valid)
    r=dict(name='기온',status='저온 기준 충족 예보' if hit else '기준 미설정' if low is None else '판단 불가' if miss else '위험기준 미도달',level=2 if hit else 0,missing=miss or low is None,configured=low is not None)
    if valid:
        x,v=min(valid,key=lambda z:z[1]);r.update(value=f'최저 {v:g}℃',minimum=v,minimum_time=iso(x),cold_hours=sum(v<=0 for _,v in valid),cold_hours_complete=not miss)
    results.append(r)
    wind=[(stamp,number(f.get(stamp,{}).get('WSD'))) for stamp in times]
    wind=[(stamp,v) for stamp,v in wind if v is not None and v>=0]
    complete=len(wind)==24
    peak=max(wind,key=lambda pair:pair[1],default=None)
    level=wind_level(peak[1],mountain) if peak else 0
    status='강풍 '+GRADES[1+level] if level else '풍속 평가 제한' if not complete else '풍속 기준 미도달'
    value=(f'{peak[1]:g} m/s ({peak[0]:%m/%d %H:%M})' if peak else '예보 풍속 미확보')
    results.append(dict(name='강풍',level=level,missing=not complete,
                        status=status,value=value,gust_available=False,
                        peak_time=iso(peak[0]) if peak else None,
                        peak_speed=peak[1] if peak else None))
    return results

def amount(lo,hi,unit):
    return f'{lo:.4g}{unit} 이상 (상한 미확정)' if hi is None else f'{lo:.4g}~{hi:.4g}{unit}' if abs(hi-lo)>1e-9 else f'{lo:.4g}{unit}'

def summarize(f,t):
    result=[]
    for i in range(3):
        day=t.date()+dt.timedelta(days=i); rows=[(x,v) for x,v in sorted(f.items()) if x.date()==day]
        low=[number(v.get('TMN')) for _,v in rows];high=[number(v.get('TMX')) for _,v in rows];pop=[number(v.get('POP')) for _,v in rows]
        sky={'1':'맑음','3':'구름 많음','4':'흐림'}; kinds={'1':'비','2':'비/눈','3':'눈','4':'소나기'}
        skies=list(dict.fromkeys(kinds.get(str(v.get('PTY')),sky.get(str(v.get('SKY')),'')) for _,v in rows));
        result.append({'day':str(day),'low':next((v for v in low if v is not None),None),'high':next((v for v in high if v is not None),None),'pop':max((v for v in pop if v is not None),default=None),'sky':' / '.join(s for s in skies if s) or '미확보'})
    return result

def cold_advisory(f, t, normals, morning_observation=None, normal_station=None):
    """Compare the next two mornings against the KMA advisory criteria."""
    today=t.date()
    if morning_observation:
        observed=morning_observation.get('time','')
        temp=number(morning_observation.get('temp'))
        if (not iso(t.replace(hour=3,minute=0))<=observed<=min(iso(t),iso(t.replace(hour=6,minute=0)))
                or temp is None or not -90<temp<60):
            morning_observation=None
        else:
            morning_observation=dict(time=observed,temp=temp)
    dates=[today+dt.timedelta(days=i) for i in range(3)]
    minima={}
    for stamp, row in f.items():
        value=number(row.get('TMN'))
        if stamp.date() in dates and value is not None:
            minima.setdefault(stamp.date(),set()).add(value)
    lows=[next(iter(values)) if len(values)==1 else None for day in dates
          for values in [minima.get(day,set())]]
    matches=[]
    cold_dates=set()
    gaps=[]
    observation_note=[]
    normal_notes=[]
    needs_morning_observation=False
    level=0
    cold_days=[day for day,v in zip(dates[1:],lows[1:]) if v is not None and v<=-12]
    if len(cold_days)==2:
        level=2 if max(lows[1:])<=-15 else 1
        matches.append(f'아침 최저 { -15 if level==2 else -12 }℃ 이하 이틀 연속')
        cold_dates.update(cold_days)
    elif cold_days:
        level=.5
        matches.append(f'{cold_days[0]:%m/%d} 아침 최저 -12℃ 이하')
        cold_dates.update(cold_days)
        if None in lows[1:]:
            gaps.append('이틀 지속 여부를 판단할 아침 최저기온 부족')
    for previous, current, day in zip(lows,lows[1:],dates[1:]):
        if current is not None and current>3:
            continue
        if current is None:
            gaps.append(f'{day:%m/%d} 아침 최저기온 미확보')
            continue
        if previous is not None and previous-current<10:
            continue
        if previous is None and day==dates[1] and morning_observation:
            recorded=morning_observation['temp']
            if recorded-current<10:
                # A measured morning temperature bounds the true morning minimum from above.
                stamp=dt.datetime.fromisoformat(morning_observation['time'])
                observation_note.append(f'{stamp:%m/%d %H:%M} 실황 {recorded:g}℃로 다음 날 10℃ 하강 조건 배제')
                continue
        normal=number(normals.get(day.strftime('%m-%d')))
        if normal is not None and normal_station:
            normal_notes.append(f"{day:%m/%d} {normal_station} 일 최저기온 평년값 {normal:g}℃ (1991~2020)")
        if normal is not None and normal-current<3:
            continue
        if previous is None or normal is None:
            needs_morning_observation |= previous is None and day==dates[1]
            missing=' · '.join(label for value,label in (
                (previous,'전날 아침 최저기온'),(normal,'평년 아침 최저기온')) if value is None)
            gaps.append(f'{day:%m/%d} {missing} 미확보')
        else:
            drop_level=2 if previous-current>=15 else 1
            if drop_level>level:
                cold_dates.clear()
                matches.clear()
                level=drop_level
            if drop_level<level:
                continue
            matches.append(f'{day:%m/%d} 전날 대비 {previous-current:g}℃ 하강 · 평년 대비 {normal-current:g}℃ 낮음')
            cold_dates.add(day)
    readings=' / '.join(f'{day:%m/%d} '+('미확보' if v is None else f'{v:g}℃')
                        for day,v in zip(dates[1:],lows[1:]))
    season=t.month>=10 or t.month<=4
    if not season:
        matches=[]
        gaps=[]
        normal_notes=[]
        level=0
    status=('한파 '+GRADES[level+1] if level else '한파 평가 제한' if gaps else
            '한파주의보 기준 미도달' if season else '한파특보 적용 기간 외')
    return dict(name='기온',configured=True,level=level,missing=bool(gaps),
                status=status,value=' / '.join([readings,*matches,*gaps,*observation_note,*normal_notes]),
                morning_dates=[day.isoformat() for day in sorted(cold_dates)] if matches else [],
                **({'morning_lows':{day.isoformat():v for day,v in zip(dates,lows)
                                    if day in cold_dates and v is not None}} if matches else {}),
                matched_criteria=matches,
                needs_morning_observation=needs_morning_observation)

@lru_cache(maxsize=1)
def official_cold_normals():
    try:
        data=json.loads((ROOT/'cold_normals_kma.json').read_text(encoding='utf-8'))
        return data if isinstance(data,dict) else {}
    except (OSError,ValueError):
        return {}

def cold_for_grid(f,t,x,y,observation=None,custom=None):
    station=official_cold_normals().get('grids',{}).get(f'{x},{y}',{})
    if station.get('reference_only'):station={}
    if custom:
        return cold_advisory(f,t,custom,observation)
    return cold_advisory(f,t,station.get('minima',{}),observation,station.get('name'))

def cold_normals(rid):
    try:
        data=json.loads((ROOT/'cold_normals.json').read_text(encoding='utf-8'))
        values=data.get(rid,{}) if isinstance(data,dict) else {}
        return values if isinstance(values,dict) else {}
    except (OSError, ValueError):
        return {}

def morning_observation(key,x,y,t,old):
    """Use a published same-grid morning observation up to 06:00 KST."""
    # A same-day morning reading is only an upper bound, never a measured minimum.
    stamp=min(t.replace(hour=6,minute=0,second=0,microsecond=0),bases(t,'getUltraSrtNcst')[0])
    cached=old.get('cold_morning_observation',{})
    if cached.get('time')==iso(stamp) and number(cached.get('temp')) is not None:
        return cached
    if stamp.date()!=t.date() or stamp.hour<3:
        return None
    rows,base,_=fetch(key,'getUltraSrtNcst',x,y,stamp+dt.timedelta(minutes=45))
    if base!=stamp:
        return None
    value=next((number(row.get('obsrValue')) for row in rows if row.get('category')=='T1H'),None)
    if value is None or not -90<value<60:
        return None
    return {'time':iso(stamp),'temp':value}

def observation_fields(rows, base, t, old):
    if not rows:
        return dict(received_at=old.get('received_at'),current=old.get('current',{}),observed=old.get('observed'),obs_stale=True)
    vals={v['category']:number(v.get('obsrValue')) for v in rows}
    for k in ('REH','WSD','RN1'):
        if vals.get(k) is not None and (vals[k]<0 or (k=='REH' and vals[k]>100)):
            vals[k]=None
    return dict(received_at=iso(now()),current={k:vals.get(k) for k in ('T1H','REH','WSD','RN1','PTY')},observed=iso(base),obs_stale=(t-base)>2*H)

def yeoju_observation(key, t, old):
    rid,name,x,y=YEOJU_OBSERVATION
    try:
        rows,base,error=fetch(key,'getUltraSrtNcst',x,y,t)
        fields=observation_fields(rows,base,t,old)
    except (KeyError,TypeError,ValueError) as exc:
        rows,error=[],type(exc).__name__
        fields=observation_fields(rows,None,t,old)
    return dict(id=rid,name=name,errors=[error] if error else [],
                evidence=dict(obs_received=bool(rows),obs_rows=len(rows)),**fields)

def complete_window(f,t):
    start=t.replace(minute=0,second=0,microsecond=0)
    for i in range(1,25):
        row=f.get(start+i*H,{})
        wind=number(row.get('WSD'))
        if number(row.get('TMP')) is None or wind is None or wind<0:
            return False
        if not bounds(row.get('PCP'),'mm') or not bounds(row.get('SNO'),'cm'):
            return False
    return True

def region(key,r,t,old):
    rid,name,x,y=r
    issue=bases(t,'getUltraSrtNcst')[0]
    prior_obs=old.get('source_observation_rows') or []
    try:
        received=dt.datetime.fromisoformat(old.get('received_at',''))
        reuse=(not old.get('_refresh') and not os.environ.get('WW_ALWAYS_OBS') and not old.get('obs_stale',True)
               and old.get('observed')==iso(issue) and received<=t
               and int(received.timestamp())//900==int(t.timestamp())//900
               and all(old.get('current',{}).get(k) is not None for k in ('T1H','REH','WSD','RN1','PTY'))
               and bool(prior_obs) and all((int(v['nx']),int(v['ny']),v['baseDate'],str(v['baseTime']).zfill(4))==
                 (x,y,issue.strftime('%Y%m%d'),issue.strftime('%H%M')) for v in prior_obs))
    except (ValueError,TypeError,KeyError,AttributeError):reuse=False
    if reuse:a,ab,ae=prior_obs,issue,None
    else:a,ab,ae=fetch(key,'getUltraSrtNcst',x,y,t)
    target=bases(t,'getVilageFcst')[0]
    prior_rows=old.get('source_forecast_rows') or []
    prior_base=dt.datetime.fromisoformat(old['forecast_time']) if prior_rows and old.get('forecast_time') else None
    prior_fc=forecast(prior_rows) if prior_base else {}
    usable=prior_base and dt.timedelta()<=t-prior_base<=4*H and complete_window(prior_fc,t)
    if usable and prior_base==target and not old.get('_refresh'):
        b,bb,be=old['source_forecast_rows'],target,None
    else:
        b,bb,be=fetch(key,'getVilageFcst',x,y,t)
    fallback=False
    if usable and (not b or not complete_window(forecast(b),t) or bb<prior_base):
        b,bb,be=prior_rows,prior_base,be or '신규 예보 불완전 · 직전 유효 회차 사용'
        fallback=True
    result={'forecast_fallback':fallback,'id':rid,'name':name,'errors':[z for z in (ae,be) if z], 'evidence':{'obs_received':bool(a),'forecast_received':bool(b),'obs_rows':len(a),'forecast_rows':len(b)}}
    if old.get('cold_morning_observation',{}).get('time','')[:10]==t.date().isoformat():  # same KST day only
        result['cold_morning_observation']=old['cold_morning_observation']
    if a:
        result['source_observation_rows']=a
    result.update(observation_fields(a,ab,t,old))
    if reuse:result['received_at']=old['received_at']
    if b:
        f=prior_fc if b is prior_rows else forecast(b); stale=(t-bb)>4*H
        risks=evaluate(f,t)
        if LOW is None:
            normals=cold_normals(rid)
            cold=cold_for_grid(f,t,x,y,custom=normals)
            if not stale and cold['needs_morning_observation']:
                reading=result.get('current',{}).get('T1H')
                if (ab and ab.date()==t.date() and 3<=ab.hour<=6 and reading is not None
                        and not result['obs_stale']):
                    observed=dict(time=iso(ab),temp=reading)
                else:
                    observed=morning_observation(key,x,y,t,old)
                if observed:
                    result['cold_morning_observation']=observed
                    cold=cold_for_grid(f,t,x,y,observed,normals)
            risks[2].update(cold)
        result['source_forecast_rows']=b
        result['evidence']['forecast_categories']=sorted({str(v.get('category')) for v in b})
        result['evidence']['forecast_hours']=len(f)
        result['evidence']['valid_24h']={k:sum((number(f.get(t.replace(minute=0,second=0,microsecond=0)+j*H,{}).get(k)) is not None if k=='TMP' else bounds(f.get(t.replace(minute=0,second=0,microsecond=0)+j*H,{}).get(k), 'mm' if k=='PCP' else 'cm') is not None) for j in range(1,25)) for k in ('TMP','PCP','SNO')}
        result.update(forecast_time=iso(bb),forecast_stale=stale,forecast_raw={iso(x):v for x,v in f.items()},risk=risks,days=summarize(f,t),hourly=[{'time':iso(x),'temp':number(v.get('TMP')),'rain':v.get('PCP'),'snow':v.get('SNO')} for x in [t.replace(minute=0,second=0,microsecond=0)+j*H for j in range(1,25)] for v in [f.get(x,{})]])
    else:result.update(source_forecast_rows=prior_rows,forecast_time=old.get('forecast_time'),forecast_raw=old.get('forecast_raw',{}),forecast_stale=True,risk=old.get('risk',[]),days=old.get('days',[]),hourly=old.get('hourly',[]))
    if b and not result['forecast_stale'] and old.get('forecast_raw') and old.get('forecast_time') != result['forecast_time']:
        prior_f={dt.datetime.fromisoformat(k):v for k,v in old['forecast_raw'].items()}
        prior={v['name']:v for v in evaluate(prior_f,t)}
        comparisons=[]
        for v in result['risk']:
            z=prior.get(v['name'],{})
            if v['name']=='기온':
                if LOW is not None and z.get('cold_hours_complete') and v.get('cold_hours_complete') and z.get('minimum') is not None and v.get('minimum') is not None:
                    comparisons.append(dict(label='24시간 최저기온',before=z['value'],after=v['value']))
            else:
                for m in v.get('metrics',[]):
                    q=next((q for q in z.get('metrics',[]) if q['window']==m['window']),None)
                    if q and q['complete'] and m['complete'] and not z.get('missing') and not v.get('missing'):
                        comparisons.append(dict(label=f"{v['name']} {m['window']}시간 선정 누적구간 예보",before=q['value'],after=m['value']))
        result['comparisons']=comparisons;result['comparison_cycle']=old.get('forecast_time')
    elif b and not result['forecast_stale'] and old.get('forecast_time')==result['forecast_time']:
        # No claim of a new comparison when publication cycle is unchanged.
        result['comparisons']=[]
    return result

def meaningful(p,v):
    if not v['level']:return None  # No clearance or downgrade notification.
    if not p or not p['level']:return '위험 예보 식별'
    if v['level']>p['level']:return '위험 근거 강화'
    return None

def changes(old,new,t):
    prev={r['id']:r for r in old.get('regions',[])}; events=[]
    for r in new:
        if r.get('forecast_stale'):continue
        prior=prev.get(r['id'],{})
        prior_risks={v['name']:v for v in prior.get('risk',[])}
        raw=prior.get('forecast_raw',{})
        same=prior.get('forecast_time')==r.get('forecast_time')
        aligned={v['name']:v for v in evaluate({dt.datetime.fromisoformat(k):x for k,x in raw.items()},t)} if raw else {}
        for v in r.get('risk',[]):
            p=prior_risks.get(v['name']);reason=meaningful(p,v)
            # Compare exactly the same forecast times, never different rolling horizons.
            a=aligned.get(v['name']); differences=[]
            if not same and a and v['level'] and not a.get('missing') and not v.get('missing'):
                if v['name']!='기온':
                    for m in v.get('metrics',[]):
                        z=next((q for q in a.get('metrics',[]) if q['window']==m['window']),None)
                        if z and m['level']>z['level']:differences.append(f"{m['window']}시간 기준 수준 상승")
            if not reason and differences:reason=' / '.join(differences)
            if not reason:continue
            events.append(dict(time=iso(t),region=r['name'],id=r['id'],name=v['name'],reason=reason,before=(a or p or {}).get('value','비교자료 없음'),after=v.get('value','미확보'),status=v['status'],old_cycle=prior.get('forecast_time'),new_cycle=r.get('forecast_time'),text=v['status']))
    return events

def overall_rank(high, watch, limited, interest=False):
    """Apply the same precedence to a phenomenon and the dashboard summary."""
    if high:
        return 3
    if watch:
        return 2
    if interest:
        return 1.5
    if limited:
        return 0
    return 1

def overall_assessment(obj):
    """Summarize fresh regional forecasts, never infer safety from missing data."""
    regions=obj.get('regions') or []
    by_id={r['id']:r for r in regions if isinstance(r,dict) and 'id' in r}
    hazards=[]
    for key,label in [('호우','호우'),('대설','대설'),('기온','한파' if obj.get('low') is None else '저온(자체기준)'),('강풍','강풍(풍속)')]:
        high=[]; watch=[]; limited=[]; clear=[]; interest=[]
        for rid,name,*_ in REGIONS:
            if 'area_forecast' in obj:
                area=obj['area_forecast']
                a=next((a for a in area.get('regions',[]) if a['id']==rid),{})
                stat=a.get('hazards',{}).get(key,{}) if not area.get('stale') else {}
                grade=stat.get('rank',0)
                if not grade or stat.get('limited') or stat.get('check_required'):limited.append(name)
                if grade==3:high.append(name)
                elif grade==2:watch.append(name)
                elif grade==1.5:interest.append(name)
                elif grade==1 and not stat.get('limited'):clear.append(name)
                continue
            r=by_id.get(rid,{})
            v=next((x for x in r.get('risk',[]) if x.get('name')==key),None)
            valid=(bool(obj.get('updated')) and bool(r.get('forecast_time')) and r.get('forecast_stale') is False and v is not None and v.get('configured') is not False and type(v.get('level')) in (int,float) and v['level'] in (0,.5,1,2))
            if not valid:
                limited.append(name);continue
            if v.get('missing') is not False:limited.append(name)
            if v['level']==2:high.append(name)
            elif v['level']==1:watch.append(name)
            elif v['level']==.5:interest.append(name)
            elif v.get('missing') is False:clear.append(name)
        rank=overall_rank(high,watch,limited,interest)
        hazards.append(dict(interest=interest,name=label,rank=rank,high=high,watch=watch,limited=limited,clear=clear))
    high_regions={n for h in hazards for n in h['high']}
    watch_regions={n for h in hazards for n in h['watch']}-high_regions
    limited_regions={n for h in hazards for n in h['limited']}
    attention={n for h in hazards for n in h['interest']}-high_regions-watch_regions
    rank=overall_rank(high_regions,watch_regions,limited_regions,attention)
    order=[r[1] for r in REGIONS]
    return dict(rank=rank,label=GRADES[rank],interest=[n for n in order if n in attention],hazards=hazards,high=[n for n in order if n in high_regions],watch=[n for n in order if n in watch_regions],limited=[n for n in order if n in limited_regions],total=len(order),complete=sum(len(h['clear'])+len(set(h['high']+h['watch']+h['interest'])-set(h['limited'])) for h in hazards))

def briefing(obj):
    rows=[];limited=[];unconfigured=[]
    if 'area_forecast' in obj:
        overall=overall_assessment(obj)
        limited=overall['limited']
        for hazard in overall['hazards']:
            for group,level in [('high',2),('watch',1),('interest',.5)]:
                for name in hazard[group]:
                    rows.append(dict(region=name,id=next(r[0] for r in REGIONS if r[1]==name),
                                     name=hazard['name'],level=level,missing=name in hazard['limited'],
                                     status=GRADES[level+1],value='시·군 예보·특보 종합'))
    for r in ([] if 'area_forecast' in obj else obj.get('regions',[])):
        if r.get('forecast_stale') or not r.get('risk') or any(v.get('missing') for v in r['risk']):limited.append(r['name'])
        if r.get('forecast_stale'):continue
        for v in r.get('risk',[]):
            if v.get('configured') is False:unconfigured.append(r['name'])
            if v['level']:rows.append(dict(v,region=r['name'],id=r['id']))
    rows.sort(key=lambda x:(-x['level'],x['region'],x['name']))
    regions=len({v['id'] for v in rows});recent=obj.get('new_alerts',[])
    lines=['[기상위험 스마트 관제체계 상황보고]','평가시각: '+obj.get('updated','수집 전'),f'감시 {len(REGIONS)}개 지역 / 위험예보 식별 {regions}개 지역·{len(rows)}건 / 평가 제한 {len(limited)}개 지역']
    for v in rows:lines.append(f"- {v['region']} {v['name']}: {v['status']} / {v.get('value','미확보')}"+(' (자료 제한 동시 존재)' if v.get('missing') else ''))
    if limited:lines.append('평가 제한: '+', '.join(limited)+' (정상 판정 아님)')
    if unconfigured:lines.append('저온 자동평가: 자체 기준 미설정')
    if not obj.get('updated'):lines.append('최초 자료 수집 전. 위험 여부 미평가.')
    elif not rows:lines.append('평가 제한 존재: 전체 위험 여부 판단 불가.' if limited else '확보된 최신 예보에서 설정 기준에 해당하는 위험예보 미식별.')
    for v in recent:lines.append(f"변화: {v['region']} {v['name']} / {v['reason']} / {v['before']} → {v['after']}")
    lines.append('기상청 단기예보 비교 결과. 호우·대설·강풍은 향후 24개 시간대, 한파는 향후 이틀 아침. 강풍은 일반·산지 예보 풍속 기준 비교이며 순간풍속 자료 미확보. 공식특보·실제 현장 안전판정 아님. 외부발송 없음.')
    overall=overall_assessment(obj)
    lines.insert(2,'종합 위험판단 결과: '+overall['label']+' / 위험예보 식별 '+str(len(overall['high'])+len(overall['watch']))+'개 지역 / 관심 '+str(len(overall['interest']))+'개 지역 / 평가 제한 '+str(len(overall['limited']))+'개 지역')
    return dict(overall=overall,items=rows,limited=limited,risk_regions=regions,changes=recent,report='\n'.join(lines))

def save(obj):
    with tempfile.NamedTemporaryFile(mode='w',encoding='utf-8',dir=ROOT,delete=False) as f:json.dump(obj,f,ensure_ascii=False);p=f.name
    os.replace(p,STATE)

def readiness(obj):
    rs=obj.get('regions',[])
    rows=[]
    for r in rs:
        e=r.get('evidence',{}); c=r.get('current',{})
        obs=bool(e.get('obs_received')) and not r.get('obs_stale') and all(c.get(k) is not None for k in ('T1H','REH','WSD','RN1'))
        valid=e.get('valid_24h',{})
        fc=bool(e.get('forecast_received')) and not r.get('forecast_stale') and all(valid.get(k)==24 for k in ('TMP','PCP','SNO'))
        rows.append(dict(id=r['id'],name=r['name'],obs=obs,forecast=fc,obs_rows=e.get('obs_rows',0),forecast_rows=e.get('forecast_rows',0),valid_24h=valid,errors=r.get('errors',[])))
    return {'core_ready':{r['id'] for r in rows}=={r[0] for r in REGIONS} and all(r['obs'] and r['forecast'] for r in rows),'regions':rows,'verified':sum(r['obs'] and r['forecast'] for r in rows),'required':len(REGIONS),'scope':'핵심 실황·24시간 예보 수집 확인에 한정. 운용 승인 아님.'}

def record(obj):
    with closing(sqlite3.connect(ARCHIVE,timeout=10)) as con, con:
        con.execute('CREATE TABLE IF NOT EXISTS cycles (region TEXT, cycle TEXT, payload TEXT, PRIMARY KEY(region,cycle))')
        con.execute('CREATE TABLE IF NOT EXISTS runs (at TEXT PRIMARY KEY, evidence TEXT)')
        con.execute('CREATE TABLE IF NOT EXISTS notices (id TEXT PRIMARY KEY, payload TEXT)')
        for r in obj['regions']:
            if r.get('forecast_time') and r.get('evidence',{}).get('forecast_received') and not r.get('forecast_stale'):
                con.execute('INSERT OR IGNORE INTO cycles VALUES (?,?,?)',(r['id'],r['forecast_time'],json.dumps(r,ensure_ascii=False)))
        con.execute('INSERT OR REPLACE INTO runs VALUES (?,?)',(obj['updated'],json.dumps(obj['readiness'],ensure_ascii=False)))
        kept=[]
        for e in obj['new_alerts']:
            uid=hashlib.sha256(json.dumps([e['id'],e['name'],e['new_cycle'],e['reason'],e.get('first'),e['status']],ensure_ascii=False).encode()).hexdigest()
            if con.execute('INSERT OR IGNORE INTO notices VALUES (?,?)',(uid,json.dumps(e,ensure_ascii=False))).rowcount:kept.append(e)
        obj['new_alerts']=kept
        obj['alerts']=[json.loads(x[0]) for x in con.execute('SELECT payload FROM notices ORDER BY rowid DESC LIMIT 100')]
        # Keep 30 days of cycle and run data; alert history capped independently.
        cutoff=iso(now()-dt.timedelta(days=30))
        con.execute('DELETE FROM cycles WHERE cycle < ?',(cutoff,));con.execute('DELETE FROM runs WHERE at < ?',(cutoff,))
        con.execute('DELETE FROM notices WHERE rowid NOT IN (SELECT rowid FROM notices ORDER BY rowid DESC LIMIT 2000)')

def collect(key,old,stamp=None):
    t=stamp or now(); prev={r['id']:r for r in old.get('regions',[])}
    def safe(r):
        try:return region(key,r,t,prev.get(r[0],{}))
        except Exception as exc:
            x=copy.deepcopy(prev.get(r[0],{}));x.update(id=r[0],name=r[1],obs_stale=True,forecast_stale=True,errors=[type(exc).__name__],evidence={});return x
    with ThreadPoolExecutor(max_workers=3) as pool:
        prev.setdefault('YEOJU',old.get('yeoju_observation',{}))
        rs=list(pool.map(safe,REGIONS))
        yeoju=next((r for r in rs if r['id']=='YEOJU'),{})
        observation={k:v for k,v in yeoju.items() if k in ('id','name','observed','current','obs_stale','errors','received_at')}
    obj={'mode':'live','updated':iso(t), 'collected_at':iso(now()),'regions':rs,'yeoju_observation':observation,
         'new_alerts':changes(old,rs,t),'alerts':old.get('alerts',[]),'low':LOW}
    obj['readiness']=readiness(obj);record(obj);obj['brief']=briefing(obj);save(obj);return obj

def present(obj):
    obj=copy.deepcopy(obj)
    if obj.get('mode')!='live':return obj
    if not obj.get('updated'):
        obj['readiness']=readiness(obj);obj['brief']=briefing(obj);return obj
    t=now()
    for r in obj.get('regions',[]):
        for k,stamp,limit in [('obs_stale','observed',2),('forecast_stale','forecast_time',4)]:
            if not r.get(stamp) or t-dt.datetime.fromisoformat(r[stamp])>limit*H:r[k]=True
    yeoju=obj.get('yeoju_observation',{})
    if yeoju.get('observed') and t-dt.datetime.fromisoformat(yeoju['observed'])>2*H:
        yeoju['obs_stale']=True
    fresh={r['id'] for r in obj.get('regions',[]) if not r.get('forecast_stale')}
    obj['new_alerts']=[a for a in obj.get('new_alerts',[]) if a['id'] in fresh]
    obj['readiness']=readiness(obj);obj['brief']=briefing(obj)
    for r in obj.get('regions',[]):
        for hour in r.get('hourly',[]):
            raw=r.get('forecast_raw',{}).get(hour['time'],{})
            for field,key,limit in [('pop','POP',100),('wind','WSD',150)]:
                value=number(raw.get(key))
                hour[field]=value if value is not None and 0<=value<=limit else None
        r.pop('source_forecast_rows',None);r.pop('source_observation_rows',None);r.pop('forecast_raw',None)
    return obj

class WarningTableParser(HTMLParser):
    """Extract the weather service's published warning table by its headers."""
    HEADERS=['특보','수준','해당지역','발표시각','발효시각','해제예고']

    def __init__(self):
        super().__init__()
        self.table=self.row=self.cell=None
        self.warning_rows=None

    def handle_starttag(self, tag, attrs):
        if tag=='table':
            self.table=[]
        elif tag=='tr' and self.table is not None:
            self.row=[]
        elif tag in ('td','th') and self.row is not None:
            self.cell=[]

    def handle_data(self, data):
        if self.cell is not None:
            self.cell.append(data)

    def handle_endtag(self, tag):
        if tag in ('td','th') and self.cell is not None:
            self.row.append(' '.join(''.join(self.cell).split()))
            self.cell=None
        elif tag=='tr' and self.row is not None:
            self.table.append(self.row)
            self.row=None
        elif tag=='table' and self.table is not None:
            if self.table and self.table[0]==self.HEADERS:
                self.warning_rows=self.table[1:]
            self.table=None

def confirmed_empty_bulletins(html, checked):
    # A blank table alone cannot establish that both types of notices are empty.
    clean=re.sub(r'<!--.*?-->', '', html, flags=re.S)
    if not re.search(r'<tbody\b[^>]*>\s*</tbody>\s*</table>',clean,re.I):
        return False
    sections=re.split(r'<h3[^>]*>\s*기상정보',clean,maxsplit=1)
    if len(sections)!=2:return False
    parts=re.split(r'<div\s+class="tab-cont0[12]"\s*>',sections[0])
    if len(parts)!=3 or '예비특보' not in parts[1]:return False
    for i,part in enumerate(parts[1:]):
        if ('예비특보 현황 지도' if i else '특보 발효현황 지도') not in part:return False
        block=re.split(r'<h3[^>]*>\s*특보 내용\s*</h3>',part,maxsplit=1)
        if len(block)!=2:return False
        main=re.search(r'<div class="paragraph">\s*(.*?)</div>',block[1],re.S)
        if not main or not re.fullmatch(r'<p class="tit">\s*[oO○]?\s*없\s*음\s*\.?\s*</p>',main[1].strip()):return False
        following=block[1][main.end():].lstrip()
        if not following.startswith(('<div class="paragraph">','</div>')):return False
        if following.startswith('<div class="paragraph">') and not re.match(r'<div class="paragraph">\s*<p class="tit">&lt;참고사항&gt;',following):return False
        text=' '.join(re.sub('<[^>]+>',' ',block[0]).split())
        for field in (['발표시각'] if i else ['발표시각','발효시각']):
            match=re.search(field+r'\s*:\s*(\d{4})년 (\d+)월 (\d+)일\(.\) (\d+):(\d+)',text)
            if not match:return False
            instant=dt.datetime(*map(int,match.groups()),tzinfo=KST)
            if instant>checked:return False
    return True



def parse_official_warnings(html, checked):
    parser=WarningTableParser()
    parser.feed(html)
    if parser.warning_rows==[] and confirmed_empty_bulletins(html,checked):
        return []
    if not parser.warning_rows:
        raise ValueError('official table unavailable')
    region_ids={name:rid for rid,name,*_ in REGIONS}
    targets=re.compile(r'('+'|'.join(map(re.escape,region_ids))+r')(?:시|군)?(?:산지|평지|동부|서부|남부|북부|중부|동남부|동북부|서남부|서북부)?')
    notices=[]
    for row in parser.warning_rows:
        if len(row)==1 and re.fullmatch(r'(?:현재 )?(?:발효 중인 )?기상특보가? 없습니다\.?',row[0]):
            continue
        kind,level,areas,announced,effective,_=row
        if level in ('해제','종료'):continue
        preliminary=level=='예비'
        if level not in ('예비','경보','주의보','중대경보'):
            raise ValueError('unknown official severity')
        # Name-only KMA table: do not expand a sub-zone to the county.
        areas=areas.replace('세종특별자치시','세종시')
        for suffix in ('산지','평지'):
            for prefix in ('홍천군','홍천'):
                areas=areas.replace(prefix+' '+suffix,prefix+suffix).replace(prefix+'('+suffix+')',prefix+suffix)
        targets_in_row=[match for area in re.split(r'[(),·.、，\s]+',areas) if (match:=targets.fullmatch(area))]
        if not targets_in_row:
            if any(name in areas for name in region_ids):
                raise ValueError('unrecognized warning area')
            continue
        published=dt.datetime.strptime(announced,'%Y-%m-%d %H:%M').replace(tzinfo=KST)
        starts=None if preliminary else dt.datetime.strptime(effective,'%Y-%m-%d %H:%M').replace(tzinfo=KST)
        for match in targets_in_row:
            notice=dict(region_id=region_ids[match[1]],area=match[0],kind=kind,level=level,announced=iso(published),
                        effective=iso(starts) if starts else None,scheduled=bool(starts and starts>checked))
            if preliminary:
                notice['effective_period']=effective
            notices.append(notice)
    notices=list({tuple(sorted(n.items())):n for n in notices}.values())
    return sorted(notices,key=lambda v:(v['level']=='예비',v['scheduled'],v['level']=='주의보',v['area'],v['kind']))

def city_snow_observations(html, checked):
    """Read total snow depth from the explicitly named observation column."""
    stamp=re.search(r'<strong>기상실황표</strong>\s*(\d{4}\.\d{2}\.\d{2}\.\d{2}:\d{2})',html)
    table=re.search(r'<table\b[^>]*\bid="weather_table"[^>]*>(.*?)</table>',html,re.S)
    if not stamp or not table:
        raise ValueError('snow observation table unavailable')
    observed=dt.datetime.strptime(stamp[1],'%Y.%m.%d.%H:%M').replace(tzinfo=KST)
    if observed>checked+dt.timedelta(minutes=5):
        raise ValueError('future snow observation')
    headers=re.search(r'<tr\b[^>]*\bid="table_header2"[^>]*>(.*?)</tr>',table[1],re.S)
    if not headers:
        raise ValueError('snow observation headers unavailable')
    names=[unescape(re.sub(r'<[^>]+>','',h)).strip()
           for h in re.findall(r'<th\b[^>]*>(.*?)</th>',headers[1],re.S)]
    if '적설cm' not in names:
        raise ValueError('snow depth column missing')
    column=names.index('적설cm')
    regions={name:rid for rid,name,*_ in REGIONS}
    if '세종' in regions:regions['세종특별자치시']=regions['세종']
    out=[]
    for row in re.findall(r'<tr\b[^>]*>(.*?)</tr>',table[1],re.S):
        values=[unescape(re.sub(r'<[^>]+>','',v)).strip()
                for v in re.findall(r'<td\b[^>]*>(.*?)</td>',row,re.S)]
        if not values or values[0] not in regions or len(values)<=column:
            continue
        value=number(values[column])
        if value is not None and value>=0:
            out.append(dict(region=regions[values[0]],station=values[0],depth=value,
                            observed=iso(observed),source='city'))
    return out

def reported_snow_observations(html, checked):
    """Read named in-region stations from official measured-depth bulletins."""
    text=unescape(re.sub(r'<br\s*/?>','\n',html,flags=re.I))
    text=re.sub(r'<[^>]+>','',text)
    regions={name:rid for rid,name,*_ in REGIONS}
    if '세종' in regions:regions['세종특별자치시']=regions['세종']
    out=[]
    for report in re.finditer(r'주요지점 적설 현황\((\d{1,2})일\s+(\d{1,2})시(?:\s+(\d{1,2})분)?\s+현재,\s*단위:\s*cm\)\s*\n([^\n]+(?:\n\s*- [^\n]+)*)',text):
        day,hour,minute=map(int,(report[1],report[2],report[3] or '0'))
        base=next((d for d in (checked.date(),checked.date()-dt.timedelta(days=1)) if d.day==day),None)
        if base is None:
            continue
        observed=dt.datetime.combine(base,dt.time(hour,minute),tzinfo=KST)
        if not dt.timedelta(0)<=checked-observed<=dt.timedelta(hours=24):
            continue
        for station,region,depth in re.findall(r'([가-힣]+)\(([가-힣]+)\)\s+(\d+(?:\.\d+)?)',report[4]):
            if region in regions:
                out.append(dict(region=regions[region],station=station,depth=float(depth),
                                observed=iso(observed),source='report'))
    return out

def risk_windows(risks):
    for risk in risks:
        if not risk['level']:
            continue
        name=risk['name']
        if name in ('호우','대설'):
            for metric in risk['metrics']:
                if metric['level']:
                    start=dt.datetime.fromisoformat(metric['window_start'])-H
                    yield dict(name=name,level=metric['level'],hours=metric['window'],
                               start=iso(start),end=metric['window_end'],value=metric['value'])
        elif name=='강풍':
            yield dict(name=name,level=risk['level'],start=risk['peak_time'],
                       value=f"{risk['peak_speed']:g} m/s · 예보 최대풍속")
        elif risk.get('morning_dates'):
            yield dict(name='한파',level=risk['level'],dates=risk['morning_dates'],
                       lows=risk.get('morning_lows',{}),value=' / '.join(risk['matched_criteria']))
        else:
            yield dict(name='저온',level=risk['level'],start=risk.get('minimum_time'),
                       value=risk.get('value',risk['status']))

def period_amounts(grids,cached,t):
    """Maximum of six-hour totals at individual grids, never a sum of hourly maxima."""
    start=t.replace(minute=0,second=0,microsecond=0)
    result=[]
    for offset in range(0,24,6):
        times=[start+(offset+i)*H for i in range(1,7)]
        period={}
        for field,category,unit in [('snow','SNO','cm'),('rain','PCP','mm')]:
            totals=[]
            for coords in grids:
                forecast=cached.get(coords,{})
                values=[bounds(forecast.get(at,{}).get(category),unit) for at in times]
                if None in values:
                    continue
                lo=math.fsum(v[0] for v in values)
                hi=None if any(v[1] is None for v in values) else math.fsum(v[1] for v in values)
                totals.append((lo,hi))
            if not totals:
                period[field]=None
                continue
            lo=max(v[0] for v in totals)
            hi=None if any(v[1] is None for v in totals) else max(v[1] for v in totals)
            if hi is None:
                label=f'≥{lo:g}'
            elif abs(hi-lo)<1e-9:
                label=f'{lo:g}'
            elif lo==0 and hi<round(hi,6):
                label=f'<{round(hi,6):g}'
            else:
                label=f'{lo:g}~{hi:g}'
            period[field]=label+('*' if len(totals)<len(grids) else '')
        result.append(period)
    return result

def area_hourly_outlook(grids,cached,t,findings,rain_levels,mountain_grids=()):
    start=t.replace(minute=0,second=0,microsecond=0)
    forecasts=[cached.get(coords,{}) for coords in grids]
    output=[]
    for offset in range(1,25):
        hour=start+offset*H
        rows=[forecast.get(hour,{}) for forecast in forecasts]
        signals={'rain':False,'snow':False,'wind':False}
        peak_wind=None
        peak=1
        limited=False
        for coords,row in zip(grids,rows):
            p=number(row.get('PTY'))
            wind=number(row.get('WSD'))
            rain=bounds(row.get('PCP'),'mm')
            snow=bounds(row.get('SNO'),'cm')
            limited |= (p not in range(8) or wind is None or wind<0 or rain is None or
                        snow is None or rain[1] is None or snow[1] is None)
            if p in SNOW_TYPES or (snow and (snow[0] or snow[1])):
                signals['snow']=True
                level,gap=findings.get(coords,{}).get('대설',(0,True))
                peak=max(peak,1.5,1+level)
                limited |= gap
            if p in (1,2,4,5,6) or (rain and (rain[0] or rain[1])):
                signals['rain']=True
                if coords in rain_levels:
                    peak=max(peak,1+rain_levels[coords][offset-1])
            if wind is not None and wind>=0:
                peak_wind=wind if peak_wind is None else max(peak_wind,wind)
            wind_grade=wind_level(wind,coords in mountain_grids)
            if wind_grade:
                signals['wind']=True
                peak=max(peak,1+wind_grade)
        output.append(dict(time=iso(hour),rank=0 if limited and peak==1 else peak,
                           limited=limited,wind_max=peak_wind,**signals))
    return output

def snow_alert_threshold(metric, mountain):
    warning=SNOW_MOUNTAIN_WARNING_CM if mountain else SNOW_WARNING_CM
    lower,upper=metric['lower'],metric['upper']
    met=sum(lower>=threshold for threshold in (SNOW_ADVISORY_CM,warning))
    possible=sum(upper is not None and upper>=threshold for threshold in (SNOW_ADVISORY_CM,warning))
    return dict(met=met,possible=possible if possible>met else 0)

def monitoring_cold(f,t,coords,observation=None):
    t=t.astimezone(KST)
    at=t.replace(hour=6,minute=0,second=0,microsecond=0)
    if at<=t: at+=24*H
    day=at.date().isoformat()
    def low_at(i):
        v=number(f.get(at+24*i*H,{}).get('TMN'))
        return v if v is not None and -90<v<60 else None
    low,nxt=low_at(0),low_at(1)
    active=at.month>=10 or at.month<=4
    level=0; matches=[]; gaps=[]; notes=[]
    prior_verified=False; bound=None; normal_verified=False; normal_reference=False; excluded=False
    if active and low is None:gaps.append('아침 최저 미확보')
    if active and low is not None:
        if low<=-12:
            level=.5
            if nxt is None:gaps.append('다음 날 최저 미확보')
            elif nxt<=-12 and (at+24*H).month!=5:
                level=2 if max(low,nxt)<=-15 else 1
                matches.append(f'이틀 연속 {low:g}/{nxt:g}℃ · 자체분석 '+('경보' if level==2 else '주의보')+' 수치')
            if level==.5:matches.append('아침 최저 −12℃ 이하')
        if low<=3:
            prev=at-24*H
            obs=observation or {}
            prior=None
            if obs.get('date')==prev.date().isoformat() and obs.get('verified') is True:
                prior=number(obs.get('minimum'))
                if prior is not None and not -90<prior<60:prior=None
                prior_verified=prior is not None
            elif prev>t or obs.get('projection'):
                prior=low_at(-1)
                if prior is not None:notes.append('예보 간 비교')
            station=official_cold_normals().get('grids',{}).get('%s,%s'%coords,{})
            raw_normal=number(station.get('minima',{}).get(at.strftime('%m-%d')))
            normal=raw_normal
            if station.get('reference_only') and raw_normal is not None:
                normal_reference=True
                notes.append(f"{station['name']} 평년 {raw_normal:g}℃ 참고")
                normal=None
            elif raw_normal is not None:
                normal_verified=True
            bound=number(obs.get('sample_min')) if obs.get('date')==prev.date().isoformat() else None
            excluded=((prior is not None and prior-low<10) or (normal is not None and normal-low<3)
                      or (prior is None and bound is not None and bound-low<10))
            if not excluded:
                if prior is None:gaps.append('전일 아침 최저 미확인')
                if normal is None:gaps.append('격자 평년 미확인')
                if prior is not None and normal is not None:
                    level=max(level,2 if prior-low>=15 else 1)
                    matches.append(f'전일 대비 {prior-low:g}℃ 하강 · 평년 대비 {normal-low:g}℃ 낮음')
    else:
        prev=at-24*H
        obs=observation or {}
        if obs.get('date')==prev.date().isoformat():
            if obs.get('verified') is True:
                pv=number(obs.get('minimum'))
                prior_verified=pv is not None and -90<pv<60
            bound=number(obs.get('sample_min'))
        station=official_cold_normals().get('grids',{}).get('%s,%s'%coords,{})
        raw_normal=number(station.get('minima',{}).get(at.strftime('%m-%d')))
        if raw_normal is not None:
            if station.get('reference_only'):normal_reference=True
            else:normal_verified=True
    cold_meta=dict(
        active=active,
        low_present=low is not None,
        nxt_present=nxt is not None,
        prior_verified=prior_verified,
        prior_bound=bound is not None,
        normal_verified=normal_verified,
        normal_reference=normal_reference,
        drop_excluded=bool(excluded),
        independent_ok=bool(not active or (low is not None and (low>-12 or nxt is not None))),
        gaps=list(gaps),
    )
    value=f'{at:%m/%d} 아침 최저 '+(f'{low:g}℃' if low is not None else '미확보')
    return dict(name='기온',configured=True,level=level,missing=bool(gaps),status=value,
                value=' / '.join([value,*matches,*notes,*gaps]),matched_criteria=matches,
                morning_dates=[day] if level else [],morning_lows={day:low} if level else {},
                cold_meta=cold_meta)


def advance_signals(f,t,coords,mountain):
    # Two later 24-hour blocks are informational only. Never feed them to ranks.
    for offset in (24,48):
        start=t+offset*H
        if not any(start<at<=start+24*H for at in f):
            continue
        later=evaluate(f,start,mountain=mountain)
        later[2]=monitoring_cold(f,start,coords,{'projection':True})
        for risk in later:
            if not risk['level']:
                continue
            when=(risk.get('morning_dates') or [risk.get('peak_time') or risk.get('window_end')])[0]
            if when:
                kind='한파' if risk['name']=='기온' else risk['name']
                peak_val=risk.get('peak_speed') if kind=='강풍' else risk.get('lower')
                yield dict(kind=kind,date=when[:10],
                           level=risk['level'],value=risk.get('value',''),
                           low=next(iter(risk.get('morning_lows',{}).values()),None),
                           peak_value=peak_val,peak_time=risk.get('peak_time'))


def area_snapshot(regions,cached,t,cycle,maps=None,mornings=None,mountain_grids=(),monitoring=False):
    """Evaluate each unique grid independently, retaining gaps in the total."""
    cells={}
    findings={}
    snow_metrics={}
    snow_thresholds={}
    rain_metrics={}
    timings={}
    advance={}
    rain_levels={}
    icing={}
    missing_fields={}
    cold_metas={}
    mornings=mornings or {}
    for coords,f in cached.items():
        rain_levels[coords]=[0]*24
        risks=evaluate(f,t,mountain=coords in mountain_grids,rain_hours=rain_levels[coords])
        if monitoring:
            risks[2]=monitoring_cold(f,t,coords,mornings.get(coords))
            advance[coords]=list(advance_signals(f,t,coords,coords in mountain_grids))
        elif LOW is None:
            risks[2].update(cold_for_grid(f,t,*coords,mornings.get(coords)))
        gaps=set()
        wet=False
        snow_events=[]
        reasons=set()
        for i in range(1,25):
            row=f.get(t.replace(minute=0,second=0,microsecond=0)+i*H,{})
            p=number(row.get('PTY'))
            temp=number(row.get('TMP'))
            rain=bounds(row.get('PCP'),'mm')
            snow=bounds(row.get('SNO'),'cm')
            if p in SNOW_TYPES:
                when=t.replace(minute=0,second=0,microsecond=0)+i*H
                kind={2:'비·눈',3:'눈',6:'빗방울·눈날림',7:'눈날림'}[p]
                temperature=f'{temp:g}℃' if temp is not None else '미확인'
                precip=str(row.get('PCP')) if rain else '미확인'
                if number(precip) is not None:precip+='mm'
                snow_events.append(f'{when:%m/%d %H시} {kind} 예보 · 기온 {temperature} · 강수량 {precip}')
            if temp is None:gaps.add('기온')
            if p not in range(8):gaps.add('강수형태')
            if rain is None or rain[1] is None:gaps.add('강수량')
            if snow is None or snow[1] is None:gaps.add('신적설')
            wind=number(row.get('WSD'))
            if wind is None or wind<0:gaps.add('풍속')
            if temp is not None and temp<0:
                if p in (2,6):reasons.add('진눈깨비와 영하 기온')
                elif p in SNOW_TYPES or (snow and (snow[0] or snow[1])):reasons.add('강설과 영하 기온')
                if wet:reasons.add('강수 후 영하 기온 예보')
            wet=wet or p in (1,2,4,5,6) or bool(rain and (rain[0] or rain[1]))
        missing_fields[coords]=gaps
        icing[coords]=reasons
        findings[coords]={v['name']:(v['level'],bool(v.get('missing'))) for v in risks}
        timings[coords]=list(risk_windows(risks))
        rain_metrics[coords]={m['window']:m for m in risks[0]['metrics'] if m['complete'] or m['level']}
        snow=risks[1]
        if snow.get('metrics') and (not snow['missing'] or snow['level']):
            snow_metrics[coords]=snow['metrics'][0]
            snow_thresholds[coords]=snow_alert_threshold(snow_metrics[coords],coords in mountain_grids)
        high=[v['name'] for v in risks if v['level']==2]
        watch=[v['name'] for v in risks if v['level']==1]
        interest=[v['name'] for v in risks if v['level']==.5]
        limited=[v['name'] for v in risks if v.get('missing')]
        causes=['한파' if n=='기온' and LOW is None else '저온' if n=='기온' else n
                for n in (high or watch or interest or limited)]
        primary=high or watch or interest or limited
        details=[dict(name=label,value=v.get('value',v['status']))
                 for name,label in zip(primary,causes)
                 for v in risks if v['name']==name]
        if snow_events and not risks[1]['missing'] and risks[1].get('upper')==0:
            for detail in details:
                if detail['name']=='대설':
                    more=f' 외 {len(snow_events)-1}개 시간대' if len(snow_events)>1 else ''
                    detail.update(name='강수형태',value=snow_events[0]+more+' · 24시간 예상 신적설 없음(0cm)')
        limitations=[dict(name='한파' if v['name']=='기온' and LOW is None else '저온' if v['name']=='기온' else v['name'],
                          reason=v.get('value','자료 미확보') if v['name']=='기온' else '향후 24시간 '+v['name']+' 자료 결측 또는 상한 미확정') for v in risks if v['name'] in limited]
        cold_metas[coords]=risks[2].get('cold_meta',{})
        core_missing=bool(gaps)
        if not limited:
            eval_status='complete'
        elif not core_missing and set(limited)=={'기온'}:
            eval_status='partial'
        else:
            eval_status='blocked'
        cells[coords]=(overall_rank(high,watch,limited,interest),bool(limited),causes,details,limitations,eval_status,core_missing)
    result=[]
    for rid,name,*_ in REGIONS:
        grids=regions[rid]
        items=[dict(x=x,y=y,mountain=(x,y) in mountain_grids,received=(x,y) in cached,rank=rank,limited=limited,causes=causes,details=details,limitations=limitations,
                    eval_status=eval_status,core_missing=core_missing,
                    snow=snow_metrics.get((x,y),{}).get('value'),
                    snow_threshold=snow_thresholds.get((x,y)),
                    rain={n:m['value'] for n,m in rain_metrics.get((x,y),{}).items()})
               for x,y in grids for rank,limited,causes,details,limitations,eval_status,core_missing in [cells.get((x,y),(0,True,[],[],[],'blocked',True))]]
        high=sum(item['rank']==3 for item in items)
        watch=sum(item['rank']==2 for item in items)
        interest=sum(item['rank']==1.5 for item in items)
        unavailable=sum(item['limited'] for item in items)
        partial_count=sum(item['received'] and item['eval_status']=='partial' for item in items)
        blocked_count=sum(not item['received'] or item['eval_status']=='blocked' for item in items)
        valid_count=sum(item['received'] and item['eval_status']=='complete' for item in items)
        missing_core_count=sum(not item['received'] or item['core_missing'] for item in items)
        prior_verified_count=sum(bool(cold_metas.get(c,{}).get('prior_verified')) for c in grids if c in cached)
        prior_bound_count=sum(bool(cold_metas.get(c,{}).get('prior_bound') or cold_metas.get(c,{}).get('prior_verified')) for c in grids if c in cached)
        normal_verified_count=sum(bool(cold_metas.get(c,{}).get('normal_verified')) for c in grids if c in cached)
        normal_reference_count=sum(bool(cold_metas.get(c,{}).get('normal_reference')) for c in grids if c in cached)
        limit_reasons={}
        for c in grids:
            if c not in cached:
                limit_reasons['격자 예보 미수신']=limit_reasons.get('격자 예보 미수신',0)+1
                continue
            for g in cold_metas.get(c,{}).get('gaps',[]):
                limit_reasons[g]=limit_reasons.get(g,0)+1
            for fgap in missing_fields.get(c,()):
                key='필수자료 결측('+fgap+')'
                limit_reasons[key]=limit_reasons.get(key,0)+1
            for hname,(_,hmiss) in findings.get(c,{}).items():
                if hmiss and hname!='기온':
                    key=hname+' 평가 제한'
                    limit_reasons[key]=limit_reasons.get(key,0)+1
        diagnostics=dict(
            total=len(items),received=sum(c in cells for c in grids),
            valid=valid_count,partial=partial_count,blocked=blocked_count,
            prior_verified=prior_verified_count,prior_bound=prior_bound_count,
            normal_verified=normal_verified_count,normal_reference=normal_reference_count,
            missing_core=missing_core_count,limit_reasons=limit_reasons,
        )
        hazards={}
        for key in ('호우','대설','기온','강풍'):
            grades=[findings.get(coords,{}).get(key,(0,True)) for coords in grids]
            high_count=sum(level==2 for level,_ in grades)
            watch_count=sum(level==1 for level,_ in grades)
            limited_count=sum(limited for _,limited in grades)
            attention=sum(level==.5 for level,_ in grades)
            hazards[key]=dict(rank=overall_rank(high_count,watch_count,limited_count,attention),interest=attention,
                              high=high_count,watch=watch_count,limited=limited_count)
        snow_peak=max((snow_metrics[c] for c in grids if c in snow_metrics),
                      key=lambda m:m['upper'] if m['upper'] is not None else m['lower'],default=None)
        levels=[snow_thresholds[c] for c in grids if c in snow_thresholds]
        snow_met=max((item['met'] for item in levels),default=0)
        snow_possible=max((item['possible'] for item in levels),default=0)
        snow_threshold=dict(met=snow_met,possible=snow_possible if snow_possible>snow_met else 0)
        rain_peaks={}
        for window in (3,12):
            candidates=[rain_metrics[c][window] for c in grids if window in rain_metrics.get(c,{})]
            if candidates:
                rain_peaks[window]=rain_peak(candidates)['value']
        windows={}
        cold_mornings={}
        for coords in grids:
            for entry in timings.get(coords,()):
                for date,low in entry.get('lows',{}).items():
                    daily=cold_mornings.setdefault(date,dict(low=low,rank=1))
                    if low<=daily['low']:
                        if low<daily['low']:daily['low_grids']=[]
                        daily.setdefault('low_grids',[]).append(coords)
                    if entry['level']+1>daily['rank']:daily['rank_grids']=[]
                    if entry['level']+1>=daily['rank']:daily.setdefault('rank_grids',[]).append(coords)
                    daily['low']=min(daily['low'],low)
                    daily['rank']=max(daily['rank'],entry['level']+1)
                key=(entry['name'],entry.get('hours'))
                sort_key=(-entry['level'],entry.get('start') or (entry.get('dates') or ['9999'])[0])
                if key not in windows or sort_key<windows[key][0]:
                    windows[key]=(sort_key,entry)
        if monitoring:
            for key,stats in hazards.items():
                stats['signal_grids']=[pos for pos in grids if findings.get(pos,{}).get(key,(0,))[0]>0]
        later={}
        for pos in grids:
            for event in advance.get(pos,()):
                key=(event['kind'],event['date'])
                is_new=key not in later
                item=later.setdefault(key,dict(**event,grids=[]))
                item['grids'].append(pos)
                if event['low'] is not None:
                    if is_new or item.get('low_min') is None or event['low']<item['low_min']:
                        item['low_min']=event['low']
                        item['low_grid']=list(pos)
                    if is_new or item.get('low_max') is None or event['low']>item['low_max']:
                        item['low_max']=event['low']
                pv=event.get('peak_value')
                if pv is not None:
                    if is_new or item.get('peak_min') is None or pv<item['peak_min']:
                        item['peak_min']=pv
                    if is_new or item.get('peak_max') is None or pv>item['peak_max']:
                        item['peak_max']=pv
                        item['peak_grid']=list(pos)
                if event['level']>item['level'] or (event['low'] is not None and (item.get('low') is None or event['low']<item['low'])) or (event['kind']!='한파' and pv is not None and (item.get('peak_value') is None or pv>item['peak_value'])):
                    keep={k:item[k] for k in ('low_min','low_max','low_grid','peak_min','peak_max','peak_grid') if k in item}
                    item.update(event)
                    item.update(keep)
        if monitoring:
            for event in later.values():
                if event['kind']!='한파':
                    continue
                day=dt.date.fromisoformat(event['date'])
                next_day=later.get(('한파',(day+dt.timedelta(days=1)).isoformat()))
                if not next_day:
                    continue
                pairs=[]
                for pos in set(event['grids']).intersection(next_day['grids']):
                    pair=[v['low'] for v in advance[pos] if v['kind']=='한파']
                    if len(pair)==2 and max(pair)<=-12:
                        pairs.append(pair)
                if pairs:
                    threshold='경보' if any(max(pair)<=-15 for pair in pairs) else '주의보'
                    event['value']+=f' · {len(pairs)}격자 이틀 연속 {threshold} 수치 예상'
        result.append(dict(id=rid,name=name,advance=list(later.values()),total=len(items),received=sum(c in cells for c in grids),
                           missing_fields=sorted(set().union(*(missing_fields.get(c,set()) for c in grids))),
                           icing=sorted(set().union(*(icing.get(c,set()) for c in grids))),
                           rain_peaks=rain_peaks,cold_mornings=cold_mornings,risk_windows=[entry for _,entry in windows.values()],
                           amounts_6h=period_amounts(grids,cached,t),
                           outlook_hours=area_hourly_outlook(grids,cached,t,findings,rain_levels,mountain_grids),
                           snow_peak=snow_peak['value'] if snow_peak else None,
                           snow_threshold=snow_threshold,
                           rank=overall_rank(high,watch,unavailable,interest),interest=interest,high=high,watch=watch,
                           limited=unavailable,partial=partial_count,blocked=blocked_count,
                           diagnostics=diagnostics,hazards=hazards,cells=items,map=(maps or {}).get(rid)))
    return dict(updated=iso(t),cycle=iso(cycle),regions=result)

def load_area_grids():
    data=json.loads((ROOT/'area_grids.json').read_text(encoding='utf-8'))
    regions={rid:[tuple(c) for c in data['regions'][rid]] for rid,*_ in REGIONS}
    grids=sorted({coords for entries in regions.values() for coords in entries})
    return data,regions,grids

def compact_area_risk(snapshot):
    return dict(cycle=snapshot['cycle'],regions={
        area['id']:area['hazards'] for area in snapshot['regions'] if area['received'] or area.get('official_rank') or area.get('near_rank') or area.get('preliminary')
    })

def compare_area_risk(snapshot,previous):
    changes=[]
    uncertain=0
    for area in snapshot['regions']:
        old_hazards=previous.get('regions',{}).get(area['id'],{})
        for name,hazard in area['hazards'].items():
            before=old_hazards.get(name,{}).get('rank',0)
            after=hazard['rank']
            if before==0 or after==0 or (before>after and (hazard['limited'] or hazard.get('check_required') or area.get('check_required'))):
                uncertain+=1
                continue
            if before==after or max(before,after)<1.5:
                continue
            label=('한파' if LOW is None else '저온') if name=='기온' else name
            evidence=[entry for entry in area['risk_windows']
                      if entry['name']==label and entry['level']==after-1]
            changes.append(dict(region=area['name'],name=label,before=before,after=after,
                                evidence=evidence))
    changes.sort(key=lambda item:(item['after']<item['before'],-item['after'],item['region'],item['name']))
    return dict(previous_cycle=previous['cycle'],items=changes,uncertain=uncertain)

def area_comparison_record(snapshot):
    comparison=snapshot['comparison']
    return dict(previous_cycle=comparison['previous_cycle'],cycle=snapshot['cycle'],
                regions=len(snapshot['regions']),changes=len(comparison['items']),
                uncertain=comparison['uncertain'])
