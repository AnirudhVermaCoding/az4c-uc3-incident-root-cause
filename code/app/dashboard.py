"""Approval screen: loopback only, JSON-only POSTs carrying the proposal hash, values rendered with textContent.

Layout answers four reviewer questions in order: has it been approved, what action is proposed (exact target and a
plain-English why), what happened, and what evidence supports it (timeline and citations).
"""
from __future__ import annotations

import html

from flask import Flask, jsonify, request

from .runtime import InputError, Runtime

PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Brightcart incident approvals</title>
<style>
:root{--ink:#1b2430;--mute:#4f5b67;--line:#d9dee4;--bg:#f5f7f9;--card:#fff;--focus:#1f5fbf;
--ok-bg:#e3f4e8;--ok:#17572f;--warn-bg:#fff1cc;--warn:#6e4500;--bad-bg:#fde7e7;--bad:#8f1d1d;--plain-bg:#eceff2;
--plain:#3d4752;--cause:#fff8e1}
*{box-sizing:border-box}
body{margin:0;font:15px/1.5 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;color:var(--ink);background:var(--bg)}
header{background:var(--card);border-bottom:1px solid var(--line);padding:.8rem 1.25rem;display:flex;
flex-wrap:wrap;gap:.5rem 1rem;align-items:baseline;justify-content:space-between}
h1{font-size:1.15rem;margin:0}header p{margin:0;color:var(--mute);font-size:.88rem;flex:1 1 22rem}
.notice{margin:0;padding:.55rem 1.25rem;background:#e8effa;color:#173a6b;border-bottom:1px solid #c5d5ee;
font-weight:600;font-size:.9rem;overflow-wrap:anywhere}
main{display:grid;grid-template-columns:minmax(230px,300px) minmax(0,1fr);gap:1.25rem;max-width:1180px;
margin:0 auto;padding:1.25rem}
aside{align-self:start;position:sticky;top:1rem}
h2{font-size:1.35rem;line-height:1.25;margin:.1rem 0 .6rem}
h3:not(:first-child){margin-top:1.1rem}h3{font-size:.8rem;margin:0 0 .5rem;text-transform:uppercase;letter-spacing:.05em;color:var(--mute)}
.card{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:1rem 1.15rem;margin:0 0 1rem}
.queue h3{margin-top:.2rem}.queue ul{list-style:none;margin:0 0 1.2rem;padding:0}
.item{display:block;padding:.55rem .65rem;margin:0 0 .4rem;border:1px solid var(--line);border-radius:8px;
background:var(--card);color:inherit;text-decoration:none}
.item:hover{border-color:#9aa7b4}.item[aria-current=true]{border:2px solid var(--focus);padding:calc(.55rem - 1px) calc(.65rem - 1px)}
.item strong{display:block;margin:.25rem 0 .1rem;font-size:.95rem}.item small{color:var(--mute)}
.empty{color:var(--mute);margin:.2rem 0 1rem}
.chip{display:inline-block;border-radius:99px;padding:.05rem .6rem;font-size:.78rem;font-weight:700;white-space:nowrap}
.ok{background:var(--ok-bg);color:var(--ok)}.warn{background:var(--warn-bg);color:var(--warn)}
.bad{background:var(--bad-bg);color:var(--bad)}.plain{background:var(--plain-bg);color:var(--plain)}
.status{display:flex;flex-wrap:wrap;gap:.4rem .7rem;align-items:center;margin-bottom:.7rem}
.status .chip{font-size:.9rem;padding:.15rem .8rem}.status span:last-child{color:var(--mute)}
.eyebrow{margin:0;color:var(--mute);font-size:.85rem;font-weight:600}
dl{display:grid;grid-template-columns:max-content 1fr;gap:.25rem 1rem;margin:0 0 .9rem}dt{color:var(--mute)}dd{margin:0}
.why{margin:0 0 .4rem;padding-left:1.2rem}.why li{margin:.15rem 0}
.decide{border-top:1px solid var(--line);margin-top:1rem;padding-top:.9rem}
.decide label{display:block;font-size:.88rem;font-weight:600;margin:0 0 .6rem}
input,textarea{display:block;width:100%;max-width:32rem;margin-top:.2rem;font:inherit;font-weight:400;padding:.4rem .5rem;
border:1px solid #8995a1;border-radius:6px;background:#fff;color:var(--ink)}textarea{min-height:3.2rem}
.buttons{display:flex;flex-wrap:wrap;gap:.6rem}
button{font:inherit;font-weight:700;padding:.55rem 1.4rem;border-radius:7px;cursor:pointer;min-height:2.6rem}
.approve{background:#17663a;color:#fff;border:2px solid #17663a}.reject{background:#fff;color:#a12828;border:2px solid #a12828}
.ghost{background:transparent;border:1px solid var(--line);color:var(--ink);font-weight:600;padding:.25rem .8rem;min-height:0}
button:disabled{opacity:.55;cursor:wait}
.help{color:var(--mute);font-size:.85rem;margin:.6rem 0 0}.msg{font-weight:700;margin:.6rem 0}
:focus-visible{outline:3px solid var(--focus);outline-offset:2px}
.scroll{overflow-x:auto}
table{border-collapse:collapse;width:100%;font-size:.9rem}
th,td{border-bottom:1px solid var(--line);padding:.4rem .45rem;text-align:left;vertical-align:top}
th{color:var(--mute);font-weight:600;font-size:.8rem}td:first-child{white-space:nowrap;font-variant-numeric:tabular-nums}
tr.cause td{background:var(--cause)}td .sub{display:block;color:var(--mute);font-size:.84rem}
.pills{display:flex;flex-wrap:wrap;gap:.3rem}code{font-size:.82rem;background:var(--bg);border:1px solid var(--line);
border-radius:5px;padding:.05rem .4rem}
details{margin-top:.9rem}summary{cursor:pointer;font-weight:600}
@media (max-width:760px){main{grid-template-columns:1fr;padding:.75rem;gap:.5rem}aside{position:static}
h2{font-size:1.2rem}dl{grid-template-columns:1fr}dt{margin-top:.3rem}.buttons button{flex:1 1 8rem}}
</style></head><body>
<header><h1>Brightcart incident approvals</h1>
<p>Rollbacks, config reverts and restarts wait here for the on-call engineer (IP11). Approving records the decision
and writes the ticket and the action record; nothing is executed.</p>
<button class="ghost" id="refresh" type="button">Refresh</button></header>
<!--NOTICE-->
<main>
<aside class="queue" aria-label="Runs"><div id="queue"><p class="empty">Loading…</p></div></aside>
<section id="detail" aria-live="polite"></section>
</main>
<script>
const el=(tag,text,cls)=>{const n=document.createElement(tag);if(text!==undefined&&text!==null)n.textContent=String(text);if(cls)n.className=cls;return n};
const hm=t=>t?String(t).slice(11,16):'-';
const mins=(a,b)=>Math.round((Date.parse(b)-Date.parse(a))/60000);
const METRIC={error_rate_pct:['error rate',' %'],p95_latency_ms:['p95 latency',' ms'],cpu_pct:['CPU',' %'],mem_pct:['memory',' %'],rps:['load',' requests/s']};
const mname=m=>(METRIC[m]||[m])[0];
const mval=(m,v)=>v+((METRIC[m]||[])[1]||'');
const ACT={rollback:'Roll back deployment',revert_config:'Revert config change',restart:'Restart service',scale_up:'Scale up service'};
const STATUS={pending:['Awaiting approval','warn','Waiting for your decision. Nothing has been written yet.'],
  approved:['Approved','ok','Result, ticket and action record written. Nothing was executed.'],
  rejected:['Rejected','bad','Nothing was written: no result, ticket or action.'],
  auto_approved:['Auto-approved','ok','Approved automatically when saved (eval or --auto-approve).'],
  not_collected:['Approval not collected','plain','Saved by a plain run without asking for approval.'],
  not_required:['No approval needed','plain','This outcome is saved without approval (IP11).']};
let runs=[],flash=null;

function actionText(r){
  if(!r||!r.decision)return 'Unknown action';
  if(r.decision==='escalate')return r.reason_code==='EXTERNAL_PROVIDER'?'Escalate to vendor '+(r.root_cause_ref||''):'Escalate to on-call (no automatic fix)';
  return (ACT[r.decision]||r.decision)+' '+(r.fix_target||'');
}
function targetText(r){
  const a=r.action||{},s=r.root_cause_service||'-';
  if(r.decision==='revert_config')return s+' · '+a.setting+': '+a.current_value+' → '+a.restore_value+' (the recorded old value)';
  if(r.decision==='rollback')return s+' · deployment '+(a.deployment||r.fix_target)+' (version '+a.deployed_version+')';
  if(r.decision==='restart'||r.decision==='scale_up')return r.fix_target;
  if(r.reason_code==='EXTERNAL_PROVIDER')return r.root_cause_ref+' (affects '+s+'). No internal change.';
  return 'None. Nothing is changed.';
}
function why(r){
  const tl=r.timeline||[],out=[],alert=tl.find(e=>e.type==='alert');
  const onset=svc=>tl.find(e=>e.type==='abnormal_onset'&&e.service===svc);
  const isChange=e=>e.type==='config_change'||e.type==='deployment';
  const cause=tl.find(e=>isChange(e)&&e.ref===r.root_cause_ref&&!String(e.status).startsWith('rejected'));
  if(cause&&r.decision!=='escalate'){
    out.push(cause.type==='config_change'?`${cause.ref} changed ${cause.setting} on ${cause.service} from ${cause.old_value} to ${cause.new_value} at ${hm(cause.at)}.`
      :`${cause.ref} deployed version ${cause.version} of ${cause.service} at ${hm(cause.at)}.`);
    const o=onset(cause.service);if(o)out.push(`${cause.service} started failing at ${hm(o.at)}, ${mins(cause.at,o.at)} min after that change.`);
    const a=alert&&onset(alert.service);
    if(alert&&a&&cause.service!==alert.service)out.push(`${alert.service} depends on ${cause.service} and only started failing later, at ${hm(a.at)}.`);
  }
  for(const p of tl.filter(e=>e.type==='provider_incident'))out.push(`${p.ref} reported "${p.status}" affecting ${p.service} from ${hm(p.at)}. A provider incident goes to the vendor (IP3).`);
  const m=tl.find(e=>e.type==='memory_now');if(m)out.push(`Memory on ${m.service} rose ${m.net_rise} points over two hours (${m.rising_steps} of 7 steps up) and is now ${m.mem_pct} %.`);
  const l=tl.find(e=>e.type==='load_saturation');if(l)out.push(`${l.service} served ${l.rps} requests/s against a baseline of ${l.baseline_rps} (×${l.ratio}), with CPU above 90 % for 5 minutes.`);
  const g=tl.find(e=>e.type==='evidence_gap');if(g)out.push(`Only ${g.usable_minutes} usable minutes of metrics in the hour before the alert (${g.required} needed), so no cause can be named. The service team must restore monitoring.`);
  for(const x of tl.filter(e=>isChange(e)&&e!==cause))out.push(String(x.status).startsWith('rejected')?`Ruled out ${x.ref} (${x.service}): ${x.why?x.why.replace(x.ref+' ','change at '):'timing does not fit (IP5)'}.`:`${x.ref} was not chosen: ${x.status}.`);
  if(r.escalated_because)out.push('Escalated because: '+r.escalated_because+'.');
  if(!out.length)out.push(r.decision==='escalate'?'The evidence does not single out one cause, so a person must investigate.':'No supporting detail was recorded.');
  return out;
}
function describe(e,r){
  const ex=Object.entries(e).filter(([k])=>!['at','type','service'].includes(k)).map(([k,v])=>k+'='+(typeof v==='object'?JSON.stringify(v):v)).join(' · ');
  switch(e.type){
    case 'alert':return [`Alert ${e.ref}: ${mname(e.metric)} ${mval(e.metric,e.value)} (threshold ${mval(e.metric,e.threshold)})`,'Alert','plain'];
    case 'abnormal_onset':return ['Started failing ('+Object.keys(e.signals||{}).map(mname).join(', ')+')'+(e.left_censored?', no healthy minute before (left-censored)':''),
      e.service===r.root_cause_service?'Failed first':'Failing','warn'];
    case 'config_change':case 'deployment':{
      const what=e.type==='config_change'?`Config ${e.ref}: ${e.setting} ${e.old_value} → ${e.new_value}`:`Deploy ${e.ref}: version ${e.version}`;
      const rej=String(e.status).startsWith('rejected');
      return [what,e.ref===r.root_cause_ref&&!rej?'Likely cause':rej?'Ruled out':'Not chosen',e.ref===r.root_cause_ref&&!rej?'bad':'plain',e.why||(rej||e.ref===r.root_cause_ref?'':e.status)]}
    case 'provider_incident':return [`${e.ref} status: ${e.status}, until ${e.end||e.reported_end}`,e.ref===r.root_cause_ref?'Likely cause':'Provider','bad'];
    case 'evidence_gap':return [`Only ${e.usable_minutes} usable minutes of metrics (need ${e.required})`,'Evidence gap','warn'];
    case 'memory_trend_start':return [`Memory trend starts at median ${e.median_mem_pct} %`,'Evidence','plain'];
    case 'memory_now':return [`Memory now ${e.mem_pct} % (+${e.net_rise} points)`,'Evidence','plain'];
    case 'load_saturation':return [`${e.rps} requests/s vs baseline ${e.baseline_rps} (×${e.ratio}); CPU ${(e.cpu_pct||[]).join(', ')}`,'Evidence','plain'];
    default:return [e.type+(ex?': '+ex:''),'Evidence','plain'];
  }
}
function entryOf(p){return {id:p.run_id,case_id:p.case_id,state:'pending',result:p.proposal.result,plan:p.proposal.plan,
  team:p.proposal.team,note:p.proposal.allowlist_note,hash:p.proposal_hash,approval:{},when:p.created_at}}
function decidedOf(d){return {id:d.run_id,case_id:d.case_id,state:(d.approval&&d.approval.status)||(d.status==='rejected'?'rejected':'not_required'),
  result:d.result||{},approval:d.approval||{},when:d.updated_at}}
function chip(state){const [t,c]=STATUS[state]||[state,'plain'];return el('span',t,'chip '+c)}
function alertOf(r){return (r.timeline||[]).find(e=>e.type==='alert')||{}}

function renderQueue(sel){
  const q=document.getElementById('queue');q.replaceChildren();
  const pend=runs.filter(x=>x.state==='pending'),done=runs.filter(x=>x.state!=='pending');
  const list=(title,items,empty)=>{q.append(el('h3',title));
    if(!items.length){q.append(el('p',empty,'empty'));return}
    const ul=el('ul');for(const x of items){const a=el('a','','item');a.href='#run-'+encodeURIComponent(x.id);
      if(x.id===sel)a.setAttribute('aria-current','true');
      const al=alertOf(x.result);
      a.append(chip(x.state),el('strong',actionText(x.result)),el('small',(al.service||'-')+' · alert '+hm(al.at)+' · '+x.case_id));
      const li=el('li');li.append(a);ul.append(li)}q.append(ul)};
  list('Awaiting approval ('+pend.length+')',pend,'No incidents are waiting for approval.');
  list('Decided (latest '+done.length+')',done,'No decisions yet.');
}
function renderDetail(x){
  const d=document.getElementById('detail');d.replaceChildren();
  if(!x){const c=el('div','','card');c.append(el('h2','Nothing to review'),el('p',runs.length?'No incident is waiting for approval. Pick a decided run to see what was written.'
    :'No runs yet. Pause one for review with: python -m app run --case <case> --out <file> --await-approval','empty'));d.append(c);return}
  const r=x.result||{},al=alertOf(r),[,,sentence]=STATUS[x.state]||['', '', ''];
  // 1. status + proposed action + target + why + decision
  const top=el('div','','card');
  const st=el('div','','status');st.append(chip(x.state));
  const ap=x.approval||{};
  st.append(el('span',x.state==='pending'?sentence:sentence+(ap.at?' '+(ap.reviewer?ap.reviewer+' via '+ap.by:'By '+(ap.by||'-'))+', '+ap.at.replace('T',' ').slice(0,16)+'.':'')));
  top.append(st);
  if(flash&&flash.id===x.id)top.append(el('p',flash.text,'msg'));
  if(ap.comment)top.append(el('p','Reviewer comment: '+ap.comment,'help'));
  top.append(el('p','Proposed action','eyebrow'),el('h2',actionText(r)));
  const dl=el('dl');const row=(k,v)=>dl.append(el('dt',k),el('dd',v));
  row('Exact target',targetText(r));row('Reason',(r.reason_code||'-')+(r.policy&&r.policy.length?' · '+r.policy.join(', '):''));
  row('Root cause',(r.root_cause_service||'none named')+(r.root_cause_ref?' / '+r.root_cause_ref:''));
  if(x.note)row('Allowlist',x.note);row('Needs human',r.needs_human?'Yes (IP11)':'No');top.append(dl);
  top.append(el('h3','Why'));const ul=el('ul','','why');for(const s of why(r))ul.append(el('li',s));top.append(ul);
  if(x.state==='pending'){
    const f=el('div','','decide');
    const who=el('input');who.maxLength=80;who.autocomplete='name';const lw=el('label','Reviewer name (optional)');lw.append(who);
    const note=el('textarea');note.maxLength=500;const ln=el('label','Comment (optional)');ln.append(note);
    const b=el('div','','buttons'),ok=el('button','Approve','approve'),no=el('button','Reject','reject');ok.type=no.type='button';
    const msg=el('p','','msg');msg.setAttribute('role','status');
    ok.onclick=()=>decide(x,'approve',f);no.onclick=()=>decide(x,'reject',f);b.append(ok,no);
    f.append(lw,ln,b,el('p','Approve writes the result file, one ticket and one action record (marked not executed). Reject writes nothing.','help'),msg);top.append(f);
  }
  d.append(top);
  // 2. what happened
  const what=el('div','','card');what.append(el('h3','What happened'));
  what.append(el('p',al.ref?`${al.ref} fired on ${al.service} at ${String(al.at).replace('T',' ')}: ${mname(al.metric)} ${mval(al.metric,al.value)} (threshold ${mval(al.metric,al.threshold)}).`:'No alert recorded.'));
  what.append(el('p','Case '+x.case_id+' · run '+x.id,'help'));d.append(what);
  // 3. evidence
  const ev=el('div','','card');ev.append(el('h3','Evidence timeline'));
  const tl=r.timeline||[];
  if(!tl.length)ev.append(el('p','None recorded.','empty'));else{
    const wrap=el('div','','scroll'),t=el('table'),hd=el('tr');['Time','Service','Event','Role'].forEach(h=>hd.append(el('th',h)));t.append(hd);
    for(const e of tl){const [txt,role,cls,sub]=describe(e,r),tr=el('tr');if(role==='Likely cause')tr.className='cause';
      const tm=el('td');const time=el('time',hm(e.at));time.dateTime=e.at;time.title=e.at;tm.append(time);
      const what=el('td',txt);if(sub)what.append(el('span',sub,'sub'));
      const rc=el('td');rc.append(el('span',role,'chip '+cls));tr.append(tm,el('td',e.service||'-'),what,rc);t.append(tr)}
    wrap.append(t);ev.append(wrap)}
  ev.append(el('h3','Citations'));const ci=el('div','','pills');
  for(const c of r.citations||[])ci.append(el('code',c));if(!(r.citations||[]).length)ci.append(el('span','None recorded.','empty'));ev.append(ci);
  if(x.plan){const det=el('details');det.append(el('summary','How the agents got here'),el('p',x.plan.rationale||'-'));
    const pl=el('div','','pills');for(const s of x.plan.dispatch||[])pl.append(el('code',s.specialist+': '+s.question));det.append(pl);
    det.append(el('p','Specialists with verified findings: '+((x.team||[]).join(', ')||'none'),'help'));ev.append(det)}
  d.append(ev);
}
function selected(){const id=decodeURIComponent(location.hash.replace(/^#run-/,''));
  return runs.find(x=>x.id===id)||runs.find(x=>x.state==='pending')||runs[0]}
function render(){const x=selected();renderQueue(x&&x.id);renderDetail(x)}
async function decide(x,action,form){
  const btns=form.querySelectorAll('button'),msg=form.querySelector('.msg');btns.forEach(b=>b.disabled=true);msg.textContent='Sending…';
  const body={action,proposal_hash:x.hash,reviewer:form.querySelector('input').value||null,comment:form.querySelector('textarea').value||null};
  let r,data;
  try{r=await fetch('/api/runs/'+encodeURIComponent(x.id)+'/decision',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
    data=await r.json().catch(()=>({error:'bad response'}))}catch(err){r={ok:false};data={error:'network error'}}
  if(!r.ok){msg.textContent='Refused: '+(data.error||r.status);btns.forEach(b=>b.disabled=false);return}
  flash={id:x.id,text:action==='approve'?'Approved just now.':'Rejected just now.'};
  location.hash='run-'+encodeURIComponent(x.id);await load();document.getElementById('detail').scrollIntoView({block:'start'});
}
async function load(){
  try{const [p,q]=await Promise.all([fetch('/api/pending'),fetch('/api/recent')]);
    if(!p.ok||!q.ok)throw new Error('HTTP '+(p.ok?q.status:p.status));
    runs=[...(await p.json()).map(entryOf),...(await q.json()).map(decidedOf)];render()}
  catch(err){document.getElementById('queue').replaceChildren(el('p','Could not load runs: '+err.message,'empty'))}
}
window.addEventListener('hashchange',()=>{render();if(matchMedia('(max-width:760px)').matches)document.getElementById('detail').scrollIntoView()});
document.getElementById('refresh').onclick=()=>{flash=null;load()};
load();
</script></body></html>"""


def create_app(runtime: Runtime, notice: str | None = None) -> Flask:
    """`notice` shows a banner, e.g. that the screen is serving a labelled test fixture."""
    app = Flask(__name__)
    page = PAGE.replace("<!--NOTICE-->", f'<p class="notice" role="note">{html.escape(notice)}</p>' if notice else "")

    @app.after_request
    def headers(response):
        response.headers["Content-Security-Policy"] = "default-src 'self'; script-src 'unsafe-inline' 'self'; " \
                                                      "style-src 'unsafe-inline'"
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response

    @app.get("/")
    def index():
        return page, 200, {"Content-Type": "text/html; charset=utf-8"}

    @app.get("/api/pending")
    def pending():
        return jsonify(runtime.pending())

    @app.get("/api/recent")
    def recent():
        return jsonify(runtime.recent())

    @app.post("/api/runs/<run_id>/decision")
    def decision(run_id: str):
        if not request.is_json:                       # blocks cross-site form posts
            return jsonify({"error": "JSON body required"}), 415
        body = request.get_json(silent=True)
        if not isinstance(body, dict) or body.get("action") not in ("approve", "reject") \
                or not isinstance(body.get("proposal_hash"), str):
            return jsonify({"error": "need action approve|reject and proposal_hash"}), 400
        text = lambda key: body[key] if isinstance(body.get(key), str) and body[key].strip() else None  # noqa: E731
        try:
            return jsonify(runtime.approve(run_id, body["action"], by="screen", reviewer=text("reviewer"),
                                           comment=text("comment"), proposal_hash=body["proposal_hash"]))
        except InputError as exc:
            return jsonify({"error": str(exc)}), 409

    return app
