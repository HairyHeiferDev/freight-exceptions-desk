"use strict";
const A=id=>document.getElementById(id);
const esc=s=>String(s).replace(/[&<>"']/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
const enc=encodeURIComponent;

async function api(path,opt){
  const r=await fetch("/api"+path,Object.assign({headers:{"Content-Type":"application/json","X-Requested-With":"XMLHttpRequest"},credentials:"same-origin"},opt));
  const j=await r.json().catch(()=>({}));
  if(r.status===401&&!path.startsWith("/auth/")) showAuth();
  if(!r.ok) throw j;
  return j;
}
function errMsg(e){
  if(e instanceof TypeError) return "Could not reach the server. Check your connection.";
  const d=e&&e.detail;
  if(typeof d==="string") return d;
  if(d&&d.errors) return Object.values(d.errors)[0];
  return "Something went wrong. Try again.";
}
const fmt=iso=>{
  const d=new Date(iso+"T00:00:00"),o={month:"short",day:"numeric"};
  if(d.getFullYear()!==new Date().getFullYear()) o.year="numeric";
  return d.toLocaleDateString("en-CA",o);
};
let flashTimer;
function flash(text,bad){
  const f=A("flash");f.textContent=text;f.className="flash"+(bad?" bad":"");
  clearTimeout(flashTimer);flashTimer=setTimeout(()=>{f.textContent="";},6000);
}

const state={svc:"All",ex:false,cancelled:false,q:"",open:null,sort:"eta",limit:100};
let S=[],total=0,sum={active:0,late:0,no_pod:0,at_risk:0},hist={},seq=0,cfg={registration:true,reset:true};

function params(withPaging){
  const p=new URLSearchParams({svc:state.svc,exceptions:state.ex,q:state.q,sort:state.sort,include_cancelled:state.cancelled});
  if(withPaging) p.set("limit",state.limit);
  return p;
}
async function load(){
  const mine=++seq;                       // ignore slow answers that arrive after a newer request
  try{
    const d=await api("/shipments?"+params(true));
    if(mine!==seq) return;
    S=d.shipments;total=d.total;sum=d.summary;render();
  }catch(e){
    if(mine!==seq) return;
    A("rows").innerHTML='<tr><td colspan="6" class="empty">'+esc(errMsg(e))+"</td></tr>";
  }
}
async function loadHistory(ref){
  try{const d=await api("/shipments/"+enc(ref));hist[ref]=d.history;}catch(e){hist[ref]=null;}
  if(state.open===ref) render();
}
const LABEL={created:"Booked",pick:"Marked picked up",done:"Marked delivered",pod:"Recorded POD",cancel:"Cancelled",eta:"ETA revised"};
function history(ref){
  const h=hist[ref];
  if(h===undefined) return "<p class=\"note\">Loading history...</p>";
  if(!h||!h.length) return "<p class=\"note\">No history recorded.</p>";
  return '<ul class="hist">'+h.map(x=>"<li><b>"+esc(LABEL[x.action]||x.action)+"</b> by "+esc(x.actor)+", "+esc(new Date(x.at).toLocaleString("en-CA"))+(x.detail?" ("+esc(x.detail)+")":"")+"</li>").join("")+"</ul>";
}
function stages(s){
  if(s.status==="Cancelled") return '<span class="step on">Cancelled</span>';
  const at=s.status==="Booked"?0:s.status==="Delivered"?2:1;
  return ["Booked","Picked up","Delivered"].map((x,i)=>'<span class="step'+(i<=at?" on":"")+'">'+x+"</span>").join("");
}
function acts(s){
  const b=(a,t)=>'<button class="go" type="button" data-a="'+a+'" data-r="'+esc(s.ref)+'">'+t+"</button>";
  let h="";
  if(s.status==="Booked") h+=b("pick","Mark picked up")+b("cancel","Cancel shipment");
  else if(s.status!=="Delivered"&&s.status!=="Cancelled") h+=b("done","Mark delivered");
  else if(s.status==="Delivered"&&!s.pod) h+=b("pod","Record POD");
  return h;
}
function etaForm(s){
  if(s.status==="Delivered"||s.status==="Cancelled") return "";
  return '<div class="inline"><label for="eta-new">Revise ETA</label><input id="eta-new" type="date" value="'+esc(s.eta)+'"><button class="go" type="button" data-a="eta" data-r="'+esc(s.ref)+'">Save ETA</button></div>';
}
function render(){
  A("stats").innerHTML=
    "<div><b>"+sum.active+"</b><span>active shipments</span></div><div><b>"+sum.late+"</b><span>late</span></div>"+
    "<div><b>"+sum.no_pod+"</b><span>delivered without POD</span></div><div><b>"+sum.at_risk+"</b><span>pickups at risk</span></div>";
  const body=A("rows");
  if(!S.length) body.innerHTML='<tr><td colspan="6" class="empty">No shipments match. Clear the search or turn off Exceptions only.</td></tr>';
  else body.innerHTML=S.map(s=>{
    const fl=s.flags.map(f=>'<span class="tag t-'+esc(f.kind)+'">'+esc(f.label)+"</span>").join("")||(s.status==="Cancelled"?'<span class="tag">Cancelled</span>':'<span class="tag t-ok">On track</span>');
    let h='<tr class="row" tabindex="0" data-r="'+esc(s.ref)+'"><td><b>'+esc(s.ref)+"</b></td><td>"+esc(s.service)+"</td><td>"+esc(s.origin)+" to "+esc(s.destination)+"</td><td>"+fmt(s.eta)+"</td><td>"+esc(s.status)+"</td><td>"+fl+"</td></tr>";
    if(state.open===s.ref) h+='<tr class="detail"><td colspan="6"><div class="steps">'+stages(s)+"</div><dl><dt>Customer</dt><dd>"+esc(s.customer)+"</dd><dt>Pickup</dt><dd>"+fmt(s.pickup)+"</dd><dt>Proof of delivery</dt><dd>"+(s.status==="Cancelled"?"Not applicable":s.status!=="Delivered"?"Not due yet":s.pod?"Received":"Missing: request from driver or consignee")+'</dd></dl><div class="acts">'+acts(s)+"</div>"+etaForm(s)+"<h3>History</h3>"+history(s.ref)+"</td></tr>";
    return h;
  }).join("");
  A("count").textContent="Showing "+S.length+" of "+total;
  A("more").hidden=S.length>=total;
  A("export").href="/api/shipments.csv?"+params(false);
  chart();
}
function chart(){
  const c={"Late":sum.late,"No POD":sum.no_pod,"Pickup at risk":sum.at_risk};
  const k=Object.keys(c),max=Math.max(1,...k.map(x=>c[x]));let g="";
  k.forEach((x,i)=>{const w=Math.round(c[x]/max*300);
    g+='<text x="0" y="'+(i*34+20)+'">'+x+'</text><rect x="120" y="'+(i*34+6)+'" width="'+Math.max(w,2)+'" height="18" fill="var(--accent)"/><text x="'+(128+w)+'" y="'+(i*34+20)+'">'+c[x]+"</text>";});
  A("chart").innerHTML='<svg class="chart" viewBox="0 0 480 104" role="img" aria-label="Count of open exceptions by type">'+g+"</svg>";
}

A("filters").addEventListener("click",e=>{
  const b=e.target.closest("button");if(!b)return;
  if(b.id==="exOnly"){state.ex=!state.ex;b.setAttribute("aria-pressed",state.ex);}
  else if(b.id==="showCancelled"){state.cancelled=!state.cancelled;b.setAttribute("aria-pressed",state.cancelled);}
  else if(b.dataset.s){state.svc=b.dataset.s;document.querySelectorAll("[data-s]").forEach(x=>x.setAttribute("aria-pressed",x===b));}
  else return;
  state.limit=100;load();
});
let timer;
A("q").addEventListener("input",e=>{state.q=e.target.value;state.limit=100;clearTimeout(timer);timer=setTimeout(load,200);});
A("sort").addEventListener("change",e=>{state.sort=e.target.value;load();});
A("more").addEventListener("click",()=>{state.limit+=100;load();});

function toggle(tr){
  if(!tr)return;
  const r=tr.dataset.r;
  state.open=state.open===r?null:r;
  render();
  if(state.open) loadHistory(r);
}
async function act(ref,a){
  try{
    if(a==="cancel"&&!confirm("Cancel "+ref+"? This cannot be undone.")) return;
    if(a==="eta") await api("/shipments/"+enc(ref),{method:"PATCH",body:JSON.stringify({eta:A("eta-new").value})});
    else await api("/shipments/"+enc(ref)+"/action",{method:"POST",body:JSON.stringify({action:a})});
    flash("Updated "+ref+".");
  }catch(e){flash(errMsg(e),true);}
  await load();
  if(state.open===ref) loadHistory(ref);
}
A("rows").addEventListener("click",e=>{
  const b=e.target.closest("button[data-a]");
  if(b){act(b.dataset.r,b.dataset.a);return;}
  toggle(e.target.closest("tr.row"));
});
A("rows").addEventListener("keydown",e=>{          // only the row itself, so buttons and fields inside keep Enter and Space
  if((e.key==="Enter"||e.key===" ")&&e.target.matches("tr.row")){e.preventDefault();toggle(e.target);}
});
A("reset").addEventListener("click",async()=>{
  if(!confirm("Replace all shipments and history with the sample data?")) return;
  try{await api("/reset",{method:"POST"});state.open=null;hist={};flash("Sample data restored.");}catch(e){flash(errMsg(e),true);}
  load();
});

const F={reference:"f-ref",customer:"f-c",origin:"f-o",destination:"f-d",pickup:"f-p",eta:"f-e"},E={reference:"e-ref",customer:"e-c",origin:"e-o",destination:"e-d",pickup:"e-p",eta:"e-e"};
A("save").addEventListener("click",async()=>{
  const v=id=>A(id).value.trim(),out=A("saved");
  const body={reference:v("f-ref"),service:A("f-svc").value,customer:v("f-c"),origin:v("f-o"),destination:v("f-d"),pickup:v("f-p"),eta:v("f-e")};
  Object.values(E).forEach(id=>A(id).textContent="");
  try{
    await api("/shipments",{method:"POST",body:JSON.stringify(body)});
    out.textContent="Added "+body.reference+". It now appears in the table above.";
    Object.values(F).forEach(id=>A(id).value="");
    load();
  }catch(e){
    const errs=(e.detail&&e.detail.errors)||{};
    Object.keys(errs).forEach(k=>{if(E[k])A(E[k]).textContent=errs[k];});
    out.textContent=Object.keys(errs).length?"Fix the highlighted fields and try again.":errMsg(e);
  }
});

let mode="login";
function setMode(m){
  mode=m;A("tab-login").setAttribute("aria-pressed",m==="login");A("tab-reg").setAttribute("aria-pressed",m==="register");
  A("au-go").textContent=m==="login"?"Sign in":"Create account";
  A("au-pass").autocomplete=m==="login"?"current-password":"new-password";
  A("au-hint").hidden=m==="login";A("au-err").textContent="";
}
function showAuth(){A("app").hidden=true;A("who").hidden=true;A("auth").hidden=false;A("tab-reg").hidden=!cfg.registration;}
function showApp(u){
  A("auth").hidden=true;A("app").hidden=false;A("who").hidden=false;
  A("who-name").textContent=u.username+(u.role==="admin"?" (admin)":"");
  A("reset").hidden=u.role!=="admin"||!cfg.reset;load();
}
async function boot(){
  try{cfg=await api("/config");}catch(e){}
  try{showApp(await api("/auth/me"));}catch(e){showAuth();}
}
A("auth").addEventListener("submit",async e=>{
  e.preventDefault();
  const body={username:A("au-user").value,password:A("au-pass").value};
  try{
    const u=await api(mode==="login"?"/auth/login":"/auth/register",{method:"POST",body:JSON.stringify(body)});
    A("au-pass").value="";A("au-err").textContent="";showApp(u);
  }catch(x){A("au-err").textContent=errMsg(x);}
});
A("tab-login").addEventListener("click",()=>setMode("login"));
A("tab-reg").addEventListener("click",()=>setMode("register"));
function signedOut(){S=[];hist={};state.open=null;showAuth();}
A("signout").addEventListener("click",async()=>{try{await api("/auth/logout",{method:"POST"});}catch(e){}signedOut();});
A("signout-all").addEventListener("click",async()=>{try{await api("/auth/logout-all",{method:"POST"});}catch(e){}signedOut();});
A("pw-form").addEventListener("submit",async e=>{
  e.preventDefault();A("pw-err").textContent="";
  try{
    await api("/auth/password",{method:"POST",body:JSON.stringify({current_password:A("pw-cur").value,new_password:A("pw-new").value})});
    A("pw-cur").value="";A("pw-new").value="";flash("Password changed. Other devices were signed out.");
  }catch(x){A("pw-err").textContent=errMsg(x);}
});
boot();
