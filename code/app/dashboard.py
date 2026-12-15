"""Approval screen: loopback only, JSON-only POSTs carrying the proposal hash, values rendered with textContent."""
from __future__ import annotations

from flask import Flask, jsonify, request

from .runtime import InputError, Runtime

PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width">
<title>Brightcart incident approvals</title>
<style>
:root{--ink:#17212b;--mute:#5b6875;--line:#d5dce3;--bg:#f6f8fa;--ok:#1d6b3a;--no:#9b2c2c}
body{font:15px/1.45 system-ui,sans-serif;color:var(--ink);max-width:980px;margin:2rem auto;padding:0 1rem}
h1{font-size:1.4rem;margin:0 0 .2rem}h2{font-size:1.05rem;margin:0}h3{font-size:.85rem;margin:1rem 0 .3rem;
text-transform:uppercase;letter-spacing:.04em;color:var(--mute)}
.card{border:1px solid var(--line);border-radius:8px;padding:1rem 1.2rem;margin:1rem 0}
.mute{color:var(--mute)}.pill{display:inline-block;background:var(--bg);border:1px solid var(--line);
border-radius:99px;padding:0 .6rem;margin:.1rem .25rem .1rem 0;font-size:.85rem}
table{border-collapse:collapse;width:100%;font-size:.88rem}td,th{border-bottom:1px solid var(--line);
padding:.3rem .4rem;text-align:left;vertical-align:top}code{font-size:.85rem}
input,textarea{font:inherit;padding:.35rem;border:1px solid var(--line);border-radius:6px}
textarea{width:100%;min-height:3rem}button{font:inherit;padding:.45rem 1.1rem;border-radius:6px;border:0;
color:#fff;margin:.6rem .5rem 0 0;cursor:pointer}.approve{background:var(--ok)}.reject{background:var(--no)}
button:disabled{opacity:.5;cursor:wait}.msg{margin-top:.4rem;font-weight:600}
</style></head><body>
<h1>Brightcart incident approvals</h1>
<p class="mute">Rollbacks, config reverts and restarts wait here for the on-call engineer (IP11).
Approving records the decision and writes the ticket and the action; nothing is executed.</p>
<section id="pending"><p class="mute">Loading…</p></section>
<h3>Recent decisions</h3><section id="recent"></section>
<script>
const el=(tag,text,cls)=>{const n=document.createElement(tag);if(text!==undefined&&text!==null)n.textContent=String(text);if(cls)n.className=cls;return n};
function rows(table,pairs){for(const [k,v] of pairs){const tr=el('tr');tr.append(el('th',k),el('td',v));table.append(tr)}}
async function decide(run,action,card){
  const btns=card.querySelectorAll('button');btns.forEach(b=>b.disabled=true);
  const msg=card.querySelector('.msg');
  const body={action,proposal_hash:run.proposal_hash,reviewer:card.querySelector('input').value||null,
    comment:card.querySelector('textarea').value||null};
  const r=await fetch('/api/runs/'+encodeURIComponent(run.run_id)+'/decision',{method:'POST',
    headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
  const data=await r.json().catch(()=>({error:'bad response'}));
  if(!r.ok){msg.textContent='Refused: '+(data.error||r.status);btns.forEach(b=>b.disabled=false);return}
  msg.textContent=action==='approve'?'Approved: result, ticket and action written.':'Rejected: nothing written.';
  setTimeout(load,900);
}
function card(run){
  const p=run.proposal, r=p.result, c=el('article','', 'card');
  c.append(el('h2',r.decision+' → '+(r.fix_target||'none')+'  ('+r.reason_code+')'));
  c.append(el('div','Run '+run.run_id+' · case '+run.case_id+' · needs_human '+r.needs_human,'mute'));
  const alert=r.timeline.find(e=>e.type==='alert')||{};
  const t=el('table');rows(t,[['Alert',alert.ref+' on '+alert.service+': '+alert.metric+' '+alert.value+' (threshold '+alert.threshold+') at '+alert.at],
    ['Root cause',(r.root_cause_service||'-')+' / '+(r.root_cause_ref||'-')],
    ['Action',r.decision+' of '+(r.fix_target||'-')+(r.action&&r.action.restore_value!==undefined?' (restore '+r.action.setting+' = '+r.action.restore_value+')':'')],
    ['Allowlist note',p.allowlist_note||'-'],['Policy',(r.policy||[]).join(', ')]]);c.append(t);
  c.append(el('h3','Orchestrator plan'));
  c.append(el('p',(p.plan&&p.plan.rationale)||'-'));
  const team=el('div');for(const s of (p.plan&&p.plan.dispatch)||[])team.append(el('span',s.specialist+': '+s.question,'pill'));c.append(team);
  c.append(el('div','Specialists verified: '+(p.team||[]).join(', '),'mute'));
  c.append(el('h3','Verified timeline'));const tl=el('table');
  for(const e of r.timeline){const extra=Object.entries(e).filter(([k])=>!['at','type'].includes(k)).map(([k,v])=>k+'='+(typeof v==='object'?JSON.stringify(v):v)).join(' · ');
    const tr=el('tr');tr.append(el('td',e.at),el('td',e.type),el('td',extra));tl.append(tr)}c.append(tl);
  c.append(el('h3','Citations'));const ci=el('div');for(const x of r.citations)ci.append(el('code',x,'pill'));c.append(ci);
  c.append(el('h3','Review'));const who=el('input');who.placeholder='Reviewer name (optional)';who.maxLength=80;
  const note=el('textarea');note.placeholder='Comment (optional)';note.maxLength=500;c.append(who,note);
  const a=el('button','Approve','approve'),j=el('button','Reject','reject');a.onclick=()=>decide(run,'approve',c);
  j.onclick=()=>decide(run,'reject',c);c.append(a,j,el('div','','msg'));return c;
}
async function load(){
  const root=document.getElementById('pending'),recent=document.getElementById('recent');
  const [p,q]=await Promise.all([fetch('/api/pending'),fetch('/api/recent')]);
  root.replaceChildren();recent.replaceChildren();
  const pend=p.ok?await p.json():[];if(!pend.length)root.append(el('p','No runs waiting for approval.','mute'));
  for(const run of pend)root.append(card(run));
  const t=el('table');rows(t,[]);const head=el('tr');['When','Run','Case','Status','Decision','Target','Approval'].forEach(h=>head.append(el('th',h)));t.append(head);
  for(const r of (q.ok?await q.json():[])){const tr=el('tr');[r.updated_at,r.run_id,r.case_id,r.status,(r.decision||'-')+' '+(r.reason_code||''),r.fix_target||'-',
    (r.approval.status||'-')+(r.approval.by?' by '+r.approval.by+(r.approval.reviewer?' ('+r.approval.reviewer+')':''):'')].forEach(v=>tr.append(el('td',v)));t.append(tr)}
  recent.append(t);
}
load();
</script></body></html>"""


def create_app(runtime: Runtime) -> Flask:
    app = Flask(__name__)

    @app.after_request
    def headers(response):
        response.headers["Content-Security-Policy"] = "default-src 'self'; script-src 'unsafe-inline' 'self'; " \
                                                      "style-src 'unsafe-inline'"
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response

    @app.get("/")
    def index():
        return PAGE, 200, {"Content-Type": "text/html; charset=utf-8"}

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
