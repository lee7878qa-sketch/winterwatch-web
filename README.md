# 스마트 기상위험 관제체계 — 무료 웹 캐시 서버 키트

GitHub Actions가 **20분마다 1번만** 기상청 자료를 수집해 정적 JSON(`public/api/dashboard-state.json`)을 만들고, **GitHub Pages**(또는 **Cloudflare Pages**)로 배포하는 무료 구성입니다.

- 동료 10~100명이 동시에 열어도 **기상청 API 호출량은 1대분**만 소모됩니다.
- 문구·색상·배치를 수정할 때 **`public/index.html`만 올려두면 전원 자동 반영**됩니다. (APK 재배포 불필요)
- API 인증키는 **GitHub Secrets**에만 저장되어 외부에 노출되지 않습니다.

---

## 폴더 구성
- `collect_web.py` — GitHub Actions용 무인 수집기 (환경변수 `WW_PORTAL_KEY`, `WW_HUB_KEY` 사용)
- `engine/` — 기존 `v1.1.1` Python 판정·수집 엔진 그대로 포함 (`desktop_engine.py`, `hub_engine.py`, `mobile_engine.py`, `portal_client.py`, `area_grids.json`, `cold_normals_kma.json`, `cameras.json`)
- `public/` — 배포되는 정적 웹 화면 (`index.html`, `assets/mobile.css`, `assets/mobile.js`, `api/dashboard-state.json`)
- `.github/workflows/collect.yml` — 20분 주기 자동 수집 + Pages 배포 워크플로

---

## 5분 설치 가이드 (GitHub 단독 · 가장 쉬움)

### 1단계: GitHub 저장소 만들기
1. https://github.com/new 에서 새 저장소 생성 (예: `winterwatch-web`).
   - **Public(공개)**: Actions 무제한 + GitHub Pages 무료 (인증키는 Secrets로 안전하게 숨겨짐)
   - **Private(비공개)**: Actions 월 2,000분 무료 *(20분 주기면 무료 구간 안, Pages 배포만 Cloudflare Pages 무료 연결 권장)*
2. 이 폴더(`WinterWatch-WebServer`) 안의 **모든 파일과 `.github` 폴더**를 저장소에 업로드(또는 `git push`).

### 2단계: API 인증키 등록 (`GitHub Secrets`)
1. 저장소 상단 **`Settings` → `Secrets and variables` → `Actions` → `New repository secret`**
2. 아래 2개 키를 등록:
   - `WW_PORTAL_KEY` : 공공데이터포털 일반 인증키(**Decoding**)
   - `WW_HUB_KEY` : 기상청 API허브 인증키
   *(CCTV는 일 20만 건 한도라 기존 단말 직접 연결 유지)*

### 3단계: GitHub Pages 켜기
1. 저장소 상단 **`Settings` → `Pages`**
2. **Build and deployment → Source**를 **`GitHub Actions`**로 선택

### 4단계: 첫 실행 확인
1. 저장소 상단 **`Actions` → `Collect Weather & Deploy` → `Run workflow`** 클릭
2. 완료되면 `https://<계정명>.github.io/<저장소명>/` 주소로 접속해 1초 이내 로딩 확인!

---

## 비공개(Private) 저장소로 쓰고 싶을 때 (Cloudflare Pages 추가)
1. Cloudflare 무료 계정 가입 → **`Workers & Pages` → `Create` → `Pages` → `Connect to Git`**
2. 위 GitHub 비공개 저장소 선택 → **Build output directory**를 `public`으로 설정
3. 완료! (무료 HTTPS + 국내 빠른 응답 속도)
   *(단, 비공개 저장소에서 GitHub Actions가 `public/api/dashboard-state.json`을 배포하려면 `collect.yml`의 마지막 배포 단계를 `cloudflare/wrangler-action` 또는 커밋 푸시로 바꾸면 됩니다.)*

---

## 주의 사항
- 절대 코드·HTML·`README.md` 안에 실제 API 인증키를 적지 마세요.
- 기존 `v1.1.1` APK(`kr.winterwatch.inside`)와는 완전히 별도 폴더이므로 기존 앱에는 아무 영향이 없습니다.
