import datetime as dt, math, urllib.parse
from concurrent.futures import ThreadPoolExecutor
from urllib.error import HTTPError

HUB_URL = "https://apihub.kma.go.kr/api/typ01/cgi-bin/url/nph-dfs_vsrt_grd"

HUB_OBSERVATION_URL = "https://apihub.kma.go.kr/api/typ01/cgi-bin/url/nph-dfs_odam_grd"

WIDTH, HEIGHT = 149, 253

VARIABLES = ("PTY", "RN1", "WSD")

OBSERVATION_VARIABLES = ("T1H", "WSD", "RN1")

def current_cycle(at):
    # Start polling a release one minute after its nominal publication time.
    ready = at - dt.timedelta(minutes=1)
    return ready.replace(minute=ready.minute // 10 * 10, second=0, microsecond=0)

def request_url(key, cycle, valid, variable):
    return HUB_URL + "?" + urllib.parse.urlencode({
        "tmfc": cycle.strftime("%Y%m%d%H%M"), "tmef": valid.strftime("%Y%m%d%H"),
        "vars": variable, "disp": 0, "authKey": key,
    })

def grid_values(payload, cells, variable):
    if not payload.isascii():raise ValueError("Unexpected grid encoding")
    tokens = payload.replace(b",",b" ").split()
    if len(tokens) != WIDTH * HEIGHT:
        raise ValueError("Unexpected KMA grid size")
    values = {}
    for x, y in cells:
        if not (1 <= x <= WIDTH and 1 <= y <= HEIGHT):
            raise ValueError("Invalid KMA grid coordinate")
        value = float(tokens[(y - 1) * WIDTH + x - 1])
        if math.isfinite(value) and (-80 < value < 80 if variable == "T1H" else value >= 0):
            if variable != "PTY" or value in (0, 1, 2, 3, 5, 6, 7):
                values[x, y] = value
    return values

def collect_observation_fields(opener, key, cycle, cells, fields):
    def load(variable):
        query = urllib.parse.urlencode({"tmfc": cycle.strftime("%Y%m%d%H%M"), "vars": variable,
                                       "disp": 0, "authKey": key})
        with opener.open(HUB_OBSERVATION_URL + "?" + query, timeout=15) as response:
            return grid_values(response.read(1_000_001), cells, variable)

    pending = [variable for variable in (*OBSERVATION_VARIABLES, "PTY") if variable not in fields]
    if not pending:
        return fields
    fields = fields.copy()
    with ThreadPoolExecutor(max_workers=len(pending)) as pool:
        futures = {variable: pool.submit(load, variable) for variable in pending}
        for variable, future in futures.items():
            try:
                values = future.result()
            except HTTPError as error:
                error.close()
                if variable != "PTY" and error.code in (401, 403, 429):
                    raise
            except (OSError, ValueError):
                continue
            else:
                if values:
                    fields[variable] = values
    return fields

def collect_grid(opener, key, cycle, regions, cells, fields=None):
    first = cycle.replace(minute=0) + dt.timedelta(hours=1)
    hours = [first + dt.timedelta(hours=offset) for offset in range(6)]

    def load(valid, variable):
        with opener.open(request_url(key, cycle, valid, variable), timeout=20) as response:
            return grid_values(response.read(1_000_001), cells, variable)

    # Check access and release availability before requesting the other fields.
    if fields is None:fields={}
    if (first,"PTY") not in fields:fields[first,"PTY"]=load(first,"PTY")
    if not fields[first,"PTY"]:raise ValueError("not published")
    requests = [(hour, variable) for hour in hours for variable in VARIABLES if (hour, variable) not in fields]
    with ThreadPoolExecutor(max_workers=6) as pool:
        futures = {request: pool.submit(load, *request) for request in requests}
        for request, future in futures.items():
            try:
                fields[request] = future.result()
            except HTTPError as error:
                error.close()
                if error.code in (401,403,429):
                    raise
            except (OSError,ValueError):
                continue

    # One bounded retry for failed fields of this exact issue only.
    for hour,var in [(t,v) for t in hours for v in VARIABLES]:
        if len(fields.get((hour,var),{}))!=len(cells):
            fields[hour,var]=load(hour,var)
            if len(fields[hour,var])!=len(cells):raise ValueError('incomplete field')
    snapshots = {}
    for rid, coordinates in regions.items():
        snapshots[rid] = []
        for hour in hours:
            precip, rain, wind = (fields.get((hour, name), {}) for name in VARIABLES)
            counts = {}
            for coords in coordinates:
                if coords in precip:
                    value = int(precip[coords])
                    counts[value] = counts.get(value, 0) + 1
            snapshots[rid].append({
                "time": hour.isoformat(timespec="minutes"),
                "types": counts,
                "total": len(coordinates),
                "samples": [[x,y,rain.get((x,y)),wind.get((x,y))] for x,y in coordinates],
                "coverage": [sum(coords in field for coords in coordinates) for field in (precip, rain, wind)],
                "rain": max((rain[coords] for coords in coordinates if coords in rain), default=None),
                "wind": max((wind[coords] for coords in coordinates if coords in wind), default=None),
            })
    if not any(any(row["coverage"]) for rows in snapshots.values() for row in rows):
        raise ValueError("KMA grid contains no values for monitored regions")
    return snapshots


RELEASE_WAIT=815

def grid_window(now):
    issue=(now-RELEASE_WAIT)//600*600
    return issue,issue+RELEASE_WAIT+600

def near_target(at):
    return dt.datetime.fromtimestamp(grid_window(int(at.timestamp()))[0],at.tzinfo)

def complete(snapshot,regions):
    try:
        rows=snapshot['regions']
        first=dt.datetime.fromisoformat(snapshot['cycle']).replace(minute=0)+dt.timedelta(hours=1)
        if set(rows)!=set(regions) or not regions:return False
        for rid,coords in regions.items():
            expected=set(coords)
            if not expected or len(rows[rid])!=6:return False
            for i,row in enumerate(rows[rid]):
                if row['time']!=(first+dt.timedelta(hours=i)).isoformat(timespec='minutes'):return False
                n=len(coords)
                if row['total']!=n or row['coverage']!=[n]*3 or sum(row['types'].values())!=n:return False
                if len(row['samples'])!=n or {(x,y) for x,y,r,w in row['samples'] if r is not None and w is not None}!=expected:return False
        return True
    except (TypeError,ValueError,KeyError,AttributeError):return False

