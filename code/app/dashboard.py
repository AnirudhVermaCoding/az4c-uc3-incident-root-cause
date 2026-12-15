from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from flask import Flask, jsonify, request

from .runtime import IncidentRuntime


PAGE = """<!doctype html>
<html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width">
<title>Brightcart incident approvals</title>
<style>
body{font:16px system-ui;max-width:900px;margin:2rem auto;padding:0 1rem;color:#17212b}
article{border:1px solid #ccd4dc;border-radius:8px;padding:1rem;margin:1rem 0}
pre,textarea{white-space:pre-wrap;overflow-wrap:anywhere;background:#f4f6f8;padding:.8rem}
textarea{width:98%;min-height:8rem}button{margin:.5rem .5rem .5rem 0;padding:.5rem 1rem}
</style>
<h1>Brightcart incident approvals</h1><p>Loopback-only review. Reload before deciding if this proposal is stale.</p>
<main id="runs">Loading pending runs…</main>
<script>
async function load(){
 const root=document.querySelector('#runs'); root.textContent='';
 const response=await fetch('/api/runs'); if(!response.ok){root.textContent='Unable to load pending runs.';return}
 const runs=await response.json();
 if(!runs.length){root.textContent='No pending incidents.';return}
 for(const run of runs){
  const card=document.createElement('article'), title=document.createElement('h2'), detail=document.createElement('pre');
  title.textContent='Run '+run.run_id; detail.textContent=JSON.stringify(run.proposal,null,2);
  card.append(title,detail);
  const change=document.createElement('textarea'); change.placeholder='Optional bounded change JSON (timeline/other_reasons only)';
  card.append(change);
  for(const action of ['approve','reject','change']){
   const button=document.createElement('button'); button.textContent=action;
   button.onclick=async()=>{
    let updated;
    if(action==='change'){try{updated=JSON.parse(change.value)}catch{alert('Change must be valid JSON');return}}
    const body={action,proposal_hash:run.proposal_hash}; if(updated)body.change=updated;
    const result=await fetch('/api/runs/'+encodeURIComponent(run.run_id)+'/decision',{
     method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
    const data=await result.json(); if(!result.ok){alert(data.error||'Approval failed');return}
    await load();
   };
   card.append(button);
  }
  root.append(card);
 }
}
load();
</script></html>"""


def create_app(data_dir: Path) -> Flask:
    app = Flask(__name__)

    @app.get("/")
    def index():
        return PAGE, 200, {"Content-Type": "text/html; charset=utf-8"}

    @app.get("/api/runs")
    def pending():
        runtime = IncidentRuntime(data_dir)
        try:
            return jsonify(runtime.pending_runs())
        finally:
            runtime.close()

    @app.get("/api/runs/<run_id>")
    def get_run(run_id: str):
        runtime = IncidentRuntime(data_dir)
        try:
            match = next(
                (item for item in runtime.pending_runs() if item["run_id"] == run_id),
                None,
            )
            if match is None:
                return jsonify({"error": "Pending run not found"}), 404
            return jsonify(match)
        finally:
            runtime.close()

    @app.post("/api/runs/<run_id>/decision")
    def decide(run_id: str):
        body: dict[str, Any] = request.get_json(silent=False)
        if not isinstance(body, dict):
            return jsonify({"error": "Request must be a JSON object"}), 400
        action = body.get("action")
        if action not in {"approve", "reject", "change"}:
            return jsonify({"error": "action must be approve, reject, or change"}), 400
        proposal_hash = body.get("proposal_hash")
        if not isinstance(proposal_hash, str) or not re.fullmatch(
            r"[0-9a-f]{64}", proposal_hash
        ):
            return jsonify({
                "error": "a valid proposal_hash is required for stale-review protection"
            }), 400
        if action == "change" and not isinstance(body.get("change"), dict):
            return jsonify({"error": "change action requires a JSON change object"}), 400
        runtime = IncidentRuntime(data_dir)
        try:
            result = runtime.approve(
                run_id,
                action,
                body.get("change"),
                proposal_hash,
            )
            return jsonify(result)
        except ValueError as exc:
            status = 409 if "Stale" in str(exc) or "not pending" in str(exc) else 400
            return jsonify({"error": str(exc)}), status
        finally:
            runtime.close()

    return app
