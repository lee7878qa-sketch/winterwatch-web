"""Headless collector for GitHub Actions -> static JSON (GitHub Pages / Cloudflare Pages)."""
from pathlib import Path
import json
import os
import shutil
import sys

ROOT = Path(__file__).resolve().parent
ENGINE_DIR = ROOT / "engine"
DATA_DIR = ROOT / "data"
OUT_API = ROOT / "public" / "api"

sys.path.insert(0, str(ENGINE_DIR))

import mobile_engine  # noqa: E402


def main() -> int:
    portal_key = os.environ.get("WW_PORTAL_KEY", "").strip()
    hub_key = os.environ.get("WW_HUB_KEY", "").strip()
    if not portal_key and not hub_key:
        print("ERROR: WW_PORTAL_KEY 또는 WW_HUB_KEY 환경변수가 필요합니다.", file=sys.stderr)
        return 1

    DATA_DIR.mkdir(parents=True, exist_ok=True)
    OUT_API.mkdir(parents=True, exist_ok=True)

    # mobile_engine expects asset_path pointing to folder containing area_grids.json
    # and store_path pointing to writable data folder (weather subfolder).
    weather_dir = DATA_DIR / "weather"
    weather_dir.mkdir(parents=True, exist_ok=True)

    # Mark foreground=True inside weather_dir (where mobile_engine.is_foreground checks)
    # so live observations & warnings refresh on every cron run.
    (weather_dir / "app-foreground").write_text("1", encoding="utf-8")

    # Always refresh the 13 representative observation stations (T1H/WSD/RN1)
    # while keeping the heavy 3-hour 502-grid forecast cache intact.
    os.environ["WW_ALWAYS_OBS"] = "1"

    # Always refresh live AWS observation & warning slots on each server run
    # while keeping the heavy 3-hour 502-grid forecast cache intact.
    cadence_file = weather_dir / "cadence.json"
    if cadence_file.exists():
        try:
            cad = json.loads(cadence_file.read_text(encoding="utf-8"))
            for k in ("obs", "minute_obs", "warn"):
                cad.pop(k, None)
            cadence_file.write_text(json.dumps(cad), encoding="utf-8")
        except Exception:
            pass

    force_core = os.environ.get("WW_FORCE", "0") == "1"
    mobile_engine.run(
        str(ENGINE_DIR),
        str(weather_dir),
        portal_key,
        hub_key=hub_key,
        force_core=force_core,
        selected="",
        observation_sites="{}",
    )

    state_src = weather_dir / "dashboard-state.json"
    hist_src = weather_dir / "mobile-history.json"
    if not state_src.exists():
        print("ERROR: dashboard-state.json이 생성되지 않았습니다.", file=sys.stderr)
        return 2

    # Ensure syncing flag is cleared and online/checked stamp reflects this verified server check
    from datetime import datetime, timezone, timedelta
    now_kst = datetime.now(timezone(timedelta(hours=9))).strftime("%Y-%m-%dT%H:%M+09:00")
    state = json.loads(state_src.read_text(encoding="utf-8"))
    af = state.get("area_forecast") or {}
    if isinstance(state.get("mobile"), dict):
        state["mobile"]["syncing"] = False
        state["mobile"]["sync_stage"] = ""
        state["mobile"]["online"] = True
        if not af.get("unverified") and not af.get("stale") and not af.get("incomplete"):
            state["mobile"]["checked"] = now_kst
            af["updated"] = now_kst
            state["area_forecast"] = af
    (OUT_API / "dashboard-state.json").write_text(
        json.dumps(state, ensure_ascii=False, separators=(",", ":")),
        encoding="utf-8",
    )

    if hist_src.exists():
        shutil.copy2(hist_src, OUT_API / "mobile-history.json")

    af = state.get("area_forecast") or {}
    regs = af.get("regions") or []
    rec = sum(r.get("received", 0) for r in regs)
    tot = sum(r.get("total", 0) for r in regs)
    print(f"OK published dashboard-state.json ({rec}/{tot} grids, unverified={af.get('unverified')})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
