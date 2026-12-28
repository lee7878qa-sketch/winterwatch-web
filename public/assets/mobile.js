"use strict";

function currentBulletins(data,now=Date.now()){
 const result=new Map(),checked=Date.parse(data?.checked);
 if(data?.error||!Number.isFinite(checked)||now-checked>900000||checked>now+60000||!Array.isArray(data.items))return result;
 const icons=new Map([['대설','snow'],['한파','cold'],['강풍','wind'],['호우','rain']]);
 for(const n of data.items){
  if(!n?.region_id||n.scheduled||n.cancelled||n.ended)continue;
  const level=n.level==='주의보'?2:['경보','중대경보'].includes(n.level)?3:0;
  if(!level||(n.effective&&!(Date.parse(n.effective)<=now))||(n.expires&&Date.parse(n.expires)<=now))continue;
  const b=result.get(n.region_id)||{rank:0,kinds:new Set(),icons:new Map()};
  b.rank=Math.max(b.rank,level);
  b.kinds.add((n.kind||'')+n.level);
  const icon=icons.get(n.kind);
  if(icon)b.icons.set(icon,Math.max(level,b.icons.get(icon)||0));
  result.set(n.region_id,b);
 }
 return result;
}
// Only the observation panel is decorated. Restore its original attributes on expiry.
const observationLayers=new WeakMap();
function reflectBulletins(){
 const panel=document.querySelector('.observation-panel');
 if(!panel)return;
 const active=currentBulletins(state.mode==='live'?state.official_warnings:null);
 const previous=observationLayers.get(panel);
 const key=JSON.stringify([...active].map(([id,b])=>[id,b.rank,[...b.kinds],[...b.icons]]));
 if(previous?.key===key)return;
 previous?.undo.forEach(fn=>fn());
 const undo=[];
 observationLayers.set(panel,{key,undo});
 function attr(el,name,value){
  const orig=el.getAttribute(name);
  undo.push(()=>orig===null?el.removeAttribute(name):el.setAttribute(name,orig));
  el.setAttribute(name,value);
 }
 function text(el,value){
  const orig=el.textContent;undo.push(()=>el.textContent=orig);el.textContent=value;
 }
 for(const row of panel.querySelectorAll('tr[data-obs-id]')){
  const id=row.dataset.obsId,b=active.get(id);
  if(!b)continue;
  const label=b.rank===3?'위험':'주의',summary='공식특보 · '+[...b.kinds].join(', ');
  const color=areaColors[b.rank],line=b.rank===3?'#ff7981':'#ffb564';
  const pin=panel.querySelector('g[data-obs-id="'+id+'"]');
  if(pin){
   attr(pin.querySelector('circle'),'fill',color);
   attr(pin.querySelector('rect'),'fill',color);
   attr(pin.querySelector('rect'),'stroke',line);
   attr(pin.querySelector('path+path'),'stroke',line);
   attr(pin.querySelector('text'),'fill',b.rank===3?'white':'#112539');
   const title=pin.querySelector('title');text(title,summary+' · 실황 '+title.textContent);
  }
  const grade=row.querySelector('.obs-status');
  const actualDetail=grade.dataset.hazardDetail;
  attr(row,'data-official',b.rank);
  attr(grade,'class','mark obs-status '+observationGradeStyles[b.rank]);
  text(grade,label);
  for(const name of ['aria-label','title','data-hazard-detail'])attr(grade,name,summary+' · '+actualDetail);
  for(const field of row.querySelectorAll('[data-obs-icon]')){
   const rank=b.icons.get(field.dataset.obsIcon);
   if(!rank)continue;
   attr(field,'class','region-hazard '+observationGradeStyles[rank]);
   attr(field,'data-official',rank);
   for(const name of ['title','aria-label','data-hazard-detail'])attr(field,name,summary+' · '+field.getAttribute(name));
  }
 }
 const tbody=panel.querySelector('.current-observations tbody');
 if(tbody){
  const origRows=[...tbody.querySelectorAll('tr[data-obs-id]')];
  undo.push(()=>origRows.forEach(r=>tbody.appendChild(r)));
  const rowRank=r=>Math.max(Number(r.dataset.official)||0,Number(r.dataset.rank)||0);
  const rowName=r=>(r.querySelector('.site-name')?.textContent||'').replace('*','').trim();
  const sorted=[...origRows].sort((a,b)=>(rowRank(b)-rowRank(a))||((Number(b.dataset.official)||0)-(Number(a.dataset.official)||0))||rowName(a).localeCompare(rowName(b),'ko'));
  sorted.forEach(r=>tbody.appendChild(r));
 }
 const open=panel.querySelector('[data-hazard-detail][aria-expanded="true"]');
 if(open)drawWeatherDetail(open);
}

let lastRenderedSignature;

function selectMobileObservation(hourly, hub) {
  const now = Date.now();
  const hourlyTime = Date.parse(hourly?.observed);
  const hubTime = Date.parse(hub?.observed);
  const fresh = (time, minutes) => time <= now && now - time <= minutes * 60_000;
  const hourlyFresh = observationStatus(hourly) === "fresh" && fresh(hourlyTime, 120);
  const hubFresh = observationStatus(hub) === "fresh" && fresh(hubTime, 30);
  const useHub = hub?.observed && (!hourly?.observed ||
    (hubFresh !== hourlyFresh ? hubFresh : hubTime >= hourlyTime));

  if (useHub) {
    const sameTimePrecip = hourlyTime === hubTime ? hourly?.current?.PTY : null;
    return {...hub, current:{...hub.current, PTY:hub.current?.PTY ?? sameTimePrecip}, obs_stale:!hubFresh};
  }
  return hourly ? {...hourly, obs_stale:!hourlyFresh} : hourly;
}

function renderMobile() {
  const focused = document.activeElement;
  const areaOpen = $("area-disclosure")?.open;
  render();
  if (areaOpen && $("area-disclosure")) $("area-disclosure").open = true;
  if (focused?.id) $(focused.id)?.focus({preventScroll:true});
  const health = state.mobile || {};
  const messages = [];
  if (health.online === false) messages.push("인터넷 연결 끊김");
  if (health.syncing) {
    const last = health.last_received || health.checked;
    const lastLabel = last ? last.slice(11,16) + " 갱신" : "기존 자료";
    messages.push(`최신자료 수집 중 · ${health.sync_stage || "예보 갱신"} (기존 자료 표시 · ${lastLabel})`);
  }
  if (!health.key_configured) messages.push("설정에서 배포용 인증을 등록하거나, 공공데이터포털·기상청 API허브 인증키를 입력하세요.");
  else if (!health.checked || Date.now() - Date.parse(health.checked) > 45 * 60_000 ||
    health.forecast_stale || !state.area_forecast?.regions?.length ||
    Date.now() - Date.parse(state.area_forecast.updated) > 45 * 60_000) {
    messages.push("시·군 예보 미갱신");
  }
  const area = state.area_forecast;
  if (area?.fallback || area?.unverified || area?.stale) {
    const cycle = (area.cycle || "").slice(0,16).replace("T"," ");
    messages.push((area.fallback ? "직전 예보 사용" : "자료 확인 필요") + " · 발표 " + cycle);
  }
  const coverage = state.area_forecast?.coverage;
  if (!health.forecast_stale && coverage && coverage.received < coverage.total) {
    messages.push(`시·군 예보 ${coverage.received}/${coverage.total}개 구역 수신 · 미수신 구역 평가 제한`);
  }
  if (health.issue && (area?.fallback || area?.unverified || area?.stale || area?.incomplete)) messages.push(health.issue);
  if (health.storage_issue) messages.push(health.storage_issue);
  if (health.storage === "backup") messages.push("이전 정상 저장 자료 표시 중");
  if (health.errors?.length) messages.push(`수신 상태 · ${health.errors.join(" / ")}`);
  if (messages.length) messages.push("자세한 내용은 설정 → 연결·저장 진단");
  $("banner").textContent = messages.join(" · ");
  $("banner").classList.toggle("mobile-status", messages.length > 0);
}

function mobileBanner(message) {
  $("banner").textContent = message;
  $("banner").classList.add("mobile-status");
}

let mobilePollTimer = null;
let mobileFastTimer = null;
let mobileFetchAbort = null;
let mobileLastFetchAt = 0;

function stopMobilePolling() {
  if (mobilePollTimer !== null) {
    clearInterval(mobilePollTimer);
    mobilePollTimer = null;
  }
  if (mobileFastTimer !== null) {
    clearTimeout(mobileFastTimer);
    mobileFastTimer = null;
  }
  if (mobileFetchAbort) {
    try { mobileFetchAbort.abort(); } catch {}
    mobileFetchAbort = null;
  }
}

function startMobilePolling(checkRefresh) {
  stopMobilePolling();
  if (document.hidden) return;
  if (checkRefresh && (!mobileLastFetchAt || Date.now() - mobileLastFetchAt >= 300000)) {
    mobileRefresh();
  }
  mobilePollTimer = setInterval(() => {
    if (document.hidden) { stopMobilePolling(); return; }
    mobileRefresh();
  }, 15000);
}

async function mobileRefresh() {
  if (document.hidden) return;
  if (mobileFetchAbort) {
    try { mobileFetchAbort.abort(); } catch {}
  }
  const controller = typeof AbortController === "function" ? new AbortController() : null;
  mobileFetchAbort = controller;
  let response;
  try {
    response = await fetch("./api/dashboard-state.json", controller ? {cache:"no-store", signal: controller.signal} : {cache:"no-store"});
  } catch (err) {
    if (err && err.name === "AbortError") return;
    lastRenderedSignature = undefined;
    mobileBanner("앱 내부 자료 연결 실패 · 새로고침을 다시 시도하세요.");
    return;
  } finally {
    if (mobileFetchAbort === controller) mobileFetchAbort = null;
  }
  if (document.hidden) return;
  mobileLastFetchAt = Date.now();
  if (!response.ok) {
    lastRenderedSignature = undefined;
    mobileBanner(`앱 내부 자료 응답 오류 (HTTP ${response.status})`);
    return;
  }
  let payload;
  try {
    payload = await response.json();
    if (!payload || !Array.isArray(payload.regions) ||
        !["live", "scenario"].includes(payload.mode)) throw Error();
    const snow = payload.snow_observations;
    if (!Array.isArray(snow)) {
      payload.snow_observations = [
        ...(Array.isArray(snow?.city) ? snow.city : []),
        ...(Array.isArray(snow?.reported) ? snow.reported : []),
      ];
    }
  } catch {
    lastRenderedSignature = undefined;
    mobileBanner("앱 내부 자료의 JSON 형식을 읽을 수 없습니다.");
    return;
  }
  try {
    const signature = JSON.stringify([payload.mobile?.checked,payload.mobile?.syncing,payload.mobile?.sync_stage,payload.hub_near_forecast?.cycle,payload.hub_near_forecast?.status,payload.mobile?.online,payload.mobile?.observation_sites,payload.site_observations,payload.live_aws,payload.official_warnings,
      payload.mobile?.key_configured,payload.mobile?.attempt,payload.mobile?.issue,payload.mobile?.storage,
      Math.floor(Date.now() / 60_000)]);
    state = payload;
    if (signature !== lastRenderedSignature) {
      renderMobile();
      lastRenderedSignature = signature;
    } else reflectBulletins();
    if (mobileFastTimer !== null) {
      clearTimeout(mobileFastTimer);
      mobileFastTimer = null;
    }
    if (payload.mobile?.syncing && !document.hidden) {
      mobileFastTimer = setTimeout(() => {
        mobileFastTimer = null;
        if (!document.hidden) mobileRefresh();
      }, 2000);
    }
  } catch (error) {
    console.warn("WinterWatch render", error.name);
    mobileBanner("기상자료를 받았으나 화면 표시에 문제가 있습니다.");
    return;
  }
}

document.addEventListener("visibilitychange", () => {
  if (document.hidden) stopMobilePolling();
  else startMobilePolling(true);
});
window.addEventListener("pagehide", stopMobilePolling);
window.addEventListener("pageshow", () => { if (!document.hidden) startMobilePolling(true); });

startMobilePolling(true);

;(()=>{
 const selector='[data-area-region],[data-near-region],.site-name,header,h1';
 function target(el,cell){
   let b=el?.closest?.(selector);
   if(!b&&cell)b=el?.closest?.('th')?.querySelector('.site-name');
   return b?(b.dataset.areaRegion||b.dataset.nearRegion||b.getAttribute('aria-controls')?.replace('observation-','')||'ALL'):'';
 }
 let down=null;
 window.addEventListener('touchstart',e=>{
   down=e.touches.length===1?{id:target(e.target,true),at:performance.now()}:null;
 },{capture:true,passive:true});
 for(const type of ['touchcancel'])window.addEventListener(type,()=>{down=null},{capture:true,passive:true});
 window.trialPressTarget=(x,y,width)=>{
   const k=innerWidth/width,el=document.elementFromPoint(x*k,y*k);
   const id=(down&&performance.now()-down.at<1400?down.id:'')||target(el,true);
   down=null;
   if(!id)return '';
   const old=target(el,false);
   const block=e=>{if(target(e.target,true)===id){e.preventDefault();e.stopImmediatePropagation();}};
   window.addEventListener('click',block,true);
   setTimeout(()=>window.removeEventListener('click',block,true),850);
   return id+'|'+(old||'MISS');
 };
})();
;(()=>{
 let start=null,active=null,timer;
 function clear(){
  clearTimeout(timer);
  active?.classList.remove('cam-pressed');
  active=null;
 }
 function highlight(id){
  clear();
  if(!id)return;
  active=document.querySelector('.observation-panel g[data-obs-id="'+id+'"]');
  active?.classList.add('cam-pressed');
  timer=setTimeout(clear,320);
 }
 function hit(x,y){
  const btn=document.elementFromPoint(x,y)?.closest?.('[data-cctv-region]');
  if(btn)return btn.dataset.cctvRegion||'';
  if(document.getElementById('region-sheet')?.open)return '';
  const svg=document.querySelector('.observation-panel .report-map svg');
  if(!svg)return '';
  const m=svg.getScreenCTM();
  if(!m)return '';
  const pt=new DOMPoint(x,y).matrixTransform(m.inverse());
  if(pt.x<15||pt.x>515||pt.y<200||pt.y>760)return '';
  let best='',score=Infinity;
  for(const group of svg.querySelectorAll('g[data-obs-id]')){
   const r=group.querySelector('rect'),b=r.getBBox(),p=group.querySelector('circle');
   const dx=Math.abs(pt.x-b.x-b.width/2),dy=Math.abs(pt.y-b.y-b.height/2);
   if(dx<=b.width/2+9&&dy<=35)return group.dataset.obsId;
   const d=Math.hypot(pt.x-p.cx.baseVal.value,pt.y-p.cy.baseVal.value);
   if(d<=Math.max(13,12/m.a)&&d<score){best=group.dataset.obsId;score=d;}
  }
  return best;
 }
 window.addEventListener('touchstart',e=>{
  const t=e.touches[0];
  start=e.touches.length===1?{id:hit(t.clientX,t.clientY),time:performance.now(),x:t.clientX,y:t.clientY}:null;
  highlight(start?.id);
 },{capture:true,passive:true});
 window.addEventListener('touchmove',e=>{
  const t=e.touches[0];
  if(start&&Math.hypot(t.clientX-start.x,t.clientY-start.y)>8){start=null;clear();}
 },{capture:true,passive:true});
 window.addEventListener('touchcancel',()=>{start=null;clear();},{capture:true,passive:true});
 window.trialTapTarget=(x,y,width)=>{
  const t=start;start=null;
  const k=innerWidth/width;
  const id=t&&performance.now()-t.time<700?t.id:hit(x*k,y*k);
  if(id)highlight(id);
  return id;
 };
})();

;(()=>{
 function compactObservation(){
  const outlook=document.querySelector('body.onepage #app > .overall-box');
  if(outlook)outlook.style.removeProperty('max-height');
  const panel=document.querySelector('body.onepage #app > .observation-panel');
  if(!panel)return;
  panel.style.removeProperty('max-height');
  if(!matchMedia('(orientation:portrait)').matches||panel.parentNode.querySelector('details[open]'))return;
  const full=panel.getBoundingClientRect().height;
  if(!full)return;
  panel.style.maxHeight=Math.ceil(full*.855)+'px';
  if(panel.scrollHeight>panel.clientHeight+1)panel.style.removeProperty('max-height');
  if(!outlook||outlook.querySelector('.decision-rules:not([hidden])'))return;
  const original=outlook.getBoundingClientRect().height;
  if(!original)return;
  outlook.style.maxHeight=(original*.95)+'px';
  if(outlook.scrollHeight>outlook.clientHeight+1)outlook.style.removeProperty('max-height');
 }
 let queued=false;
 function schedule(){
  if(queued)return;
  queued=true;
  requestAnimationFrame(()=>{queued=false;compactObservation();});
 }
 const app=document.getElementById('app');
 new MutationObserver(schedule).observe(app,{childList:true});
 app.addEventListener('toggle',schedule,true);app.addEventListener('click',e=>{if(e.target.closest('#decision-toggle,[data-check]'))schedule()});
 window.addEventListener('resize',schedule);
 document.fonts.ready.then(schedule);
 schedule();
})();
