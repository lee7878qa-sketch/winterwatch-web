"""Android-only KMA portal request validation and credential-free diagnostics."""
import json
import math
import re
import socket
import ssl
import urllib.error
import urllib.parse
import xml.etree.ElementTree as ET
from threading import Lock

import desktop_engine as weather


CODE_LABELS = {
    "01": "서비스 처리 오류", "02": "자료 제공 서버 오류", "03": "해당 회차 자료 없음",
    "04": "제공 API 응답 오류", "05": "제공 서버 시간 초과", "10": "요청 항목 오류",
    "11": "필수 조회 조건 누락", "12": "API 서비스 또는 경로 없음",
    "20": "이 서비스의 이용 승인 필요", "21": "서비스 접근 제한",
    "22": "일일 호출량 초과", "30": "등록되지 않은 인증키", "31": "인증키 사용 기간 만료",
    "32": "등록되지 않은 접근 IP", "33": "서명 오류", "99": "제공 서버 기타 오류",
}
REJECTED_CODES = {"20", "21", "22", "30", "31", "32", "33"}
SERVICES = {"getUltraSrtNcst": "초단기실황", "getUltraSrtFcst": "초단기예보", "getVilageFcst": "단기예보"}


class TransportError(OSError):
    LABELS = {
        "DNS": "기상청 서버 주소를 찾을 수 없음", "TIMEOUT": "기상청 연결 또는 응답 시간 초과",
        "TLS": "기상청 HTTPS 인증 실패", "LIMIT": "기상청 응답 크기 초과",
        "IO": "기상청 통신 장애", "BRIDGE": "Android 수집 연결 오류",
    }

    def __init__(self, tag):
        self.tag = tag
        super().__init__(self.LABELS.get(tag, self.LABELS["IO"]))


class RequestFailure(Exception):
    def __init__(self, reason, *, http=None, code=None, retry=True):
        self.reason, self.http, self.code, self.retry = reason, http, code, retry

    def display(self):
        return " · ".join(part for part in
            (f"HTTP {self.http}" if self.http is not None else "",
             f"API 응답코드 {self.code}" if self.code is not None else "", self.reason) if part)


def code_from_headers(payload):
    if not isinstance(payload, dict):
        return None
    header = payload.get("response", {}).get("header", {})
    gateway = payload.get("OpenAPI_ServiceResponse", {}).get("cmmMsgHeader", {})
    code = str(header.get("resultCode", gateway.get("returnReasonCode", "")))
    return code.zfill(2) if re.fullmatch(r"[0-9]{1,3}", code) else None


def decode_response(raw, http):
    obj, code = None, None
    try:
        obj = json.loads(raw)
        code = code_from_headers(obj)
    except (ValueError, TypeError, AttributeError):
        if raw.lstrip().startswith(b"<"):
            try:
                root = ET.fromstring(raw)
                value = root.findtext(".//returnReasonCode") or root.findtext(".//resultCode") or ""
                if re.fullmatch(r"[0-9]{1,3}", value):
                    code = value.zfill(2)
            except ET.ParseError:
                pass
    if http != 200 or code not in (None, "00"):
        fallback = {401: "인증 요청 거부", 403: "API 접근 거부", 429: "호출 제한"}
        raise RequestFailure(CODE_LABELS.get(code, fallback.get(http, "제공 서버 응답 오류")),
                             http=http, code=code, retry=http not in fallback and code not in REJECTED_CODES)
    if not isinstance(obj, dict):
        raise RequestFailure("JSON 응답 형식 오류", http=http)
    if code != "00":
        raise RequestFailure("API 결과코드 누락", http=http)
    return obj


class PortalClient:
    HUB_API = "https://apihub.kma.go.kr/api/typ02/openApi/VilageFcstInfoService_2.0/"

    def __init__(self, opener, portal_key="", hub_key=""):
        self.opener = opener
        self.results = {}
        self.lock = Lock()
        self.providers = []
        if portal_key:
            self.providers.append(("공공데이터포털", weather.API, "serviceKey", portal_key))
        if hub_key:
            self.providers.append(("기상청 API허브", self.HUB_API, "authKey", hub_key))
        self.rejected = {}

    def get_page(self, address, kind, params):
        url = address + kind + "?" + urllib.parse.urlencode(params)
        try:
            with self.opener.open(url, timeout=18) as response:
                raw = response.read(2_500_001)
                status = getattr(response, "status", 200)
        except urllib.error.HTTPError as error:
            with error:
                raw = error.read(16_384)
            status = error.code
        except TransportError as error:
            raise RequestFailure(str(error), retry=False) from None
        except OSError as error:
            error = getattr(error, "reason", error)
            labels = TransportError.LABELS
            tag = ("TLS" if isinstance(error, ssl.SSLError) else
                   "TIMEOUT" if isinstance(error, TimeoutError) else
                   "DNS" if isinstance(error, socket.gaierror) else "IO")
            raise RequestFailure(labels[tag], retry=False) from None
        if len(raw) > 2_500_000:
            raise RequestFailure("기상청 응답 크기 초과", http=status, retry=False)
        return decode_response(raw, status)

    def fetch(self, key, kind, x, y, stamp, *, cycle=None):
        candidates = [cycle] if cycle is not None else weather.bases(stamp, kind)
        attempts = []
        for name, address, key_parameter, credential in self.providers:
            for base in candidates:
                attempt = {"provider": name, "requested": weather.iso(base)}
                attempts.append(attempt)
                try:
                    with self.lock:
                        rejected = self.rejected.get((name, kind))
                    if rejected is not None:
                        attempt["skipped"] = True
                        reason, http, code = rejected
                        raise RequestFailure(reason, http=http, code=code, retry=False)
                    rows = self.rows_at(address, key_parameter, credential, kind, x, y, base)
                except RequestFailure as error:
                    attempt.update(issue=error.display(), http=error.http, code=error.code)
                    if error.code in REJECTED_CODES or error.http in (401, 403, 429):
                        # Preserve the safe status, not the exception and its request stack.
                        with self.lock:
                            self.rejected[(name, kind)] = (error.reason, error.http, error.code)
                    if not error.retry:
                        break
                else:
                    attempt.update(http=200, code="00", count=len(rows),
                                   returned=str(rows[0]["baseDate"]) + str(rows[0]["baseTime"]).zfill(4))
                    self.record(kind, x, y, candidates[0], attempts)
                    return rows, base, None
        self.record(kind, x, y, candidates[0], attempts)
        issue = attempts[-1]["issue"] if attempts else "기상청 인증키 미설정"
        return [], None, issue

    def record(self, kind, x, y, base, attempts):
        with self.lock:
            self.results[(kind, x, y, weather.iso(base))] = attempts

    def region_details(self, stamp):
        return [{
            "id": rid, "name": name,
            "services": [{
                "name": label,
                "target": weather.iso(weather.bases(stamp, kind)[0]),
                "attempts": self.results.get((kind, x, y, weather.iso(weather.bases(stamp, kind)[0])), []),
            } for kind, label in SERVICES.items()],
        } for rid, name, x, y in weather.REGIONS]

    def rows_at(self, address, key_parameter, key, kind, x, y, base):
        params = dict(pageNo=1, numOfRows=1000, dataType="JSON",
                      base_date=base.strftime("%Y%m%d"), base_time=base.strftime("%H%M"), nx=x, ny=y)
        params[key_parameter] = key
        try:
            first = self.get_page(address, kind, params)["response"]["body"]
            total = int(first["totalCount"])
            if total <= 0:
                raise RequestFailure("해당 회차 자료 없음", http=200, code="03")
            if total > 10000:
                raise RequestFailure("예상 범위를 초과한 자료 건수", http=200, retry=False)
            rows = first["items"]["item"]
            if isinstance(rows, dict):
                rows = [rows]
            if not isinstance(rows, list) or not rows:
                raise RequestFailure("예보 또는 실황 항목 누락", http=200)
            rows = list(rows)
            for page in range(2, math.ceil(total / 1000) + 1):
                params["pageNo"] = page
                items = self.get_page(address, kind, params)["response"]["body"]["items"]["item"]
                rows.extend([items] if isinstance(items, dict) else items)
            ids = {(str(v.get("fcstDate")), str(v.get("fcstTime")), str(v["category"])) for v in rows}
            if len(rows) != total or len(ids) != len(rows):
                raise RequestFailure("페이지 응답 누락 또는 중복", http=200)
            if any((str(v.get("nx")), str(v.get("ny"))) != (str(x), str(y)) for v in rows):
                raise RequestFailure("응답 격자가 조회 격자와 다름", http=200)
            response_cycles = {(str(row["baseDate"]), str(row["baseTime"]).zfill(4)) for row in rows}
            expected = {(params["base_date"], params["base_time"])}
            if kind == "getUltraSrtFcst":
                expected.add((params["base_date"], base.strftime("%H00")))
            if len(response_cycles) != 1 or not response_cycles <= expected:
                raise RequestFailure("응답 발표시각이 조회 회차와 다름", http=200)
        except (KeyError, TypeError, ValueError, AttributeError):
            raise RequestFailure("JSON 자료 항목 형식 오류", http=200) from None
        return rows
