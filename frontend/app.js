"use strict";
const $ = id => document.getElementById(id);
const icons = {tv:"📺",light:"💡",fan:"🌀",speaker:"🔊",other:"⌂"};
const labels = {tv:"TV",light:"Light",fan:"Fan",speaker:"Speaker",other:"Appliance"};
let user=null, dashboard={hub:null,devices:[],history:[]}, registering=false, editing=null, photo="", toastTimer, busy=false, refreshBusy=false;
const pending=new Map();
async function api(path, options={}){
  const {method="GET",body}=options;
  const res=await fetch("/api"+path,{method,credentials:"same-origin",headers:body!==undefined?{"Content-Type":"application/json"}:{},...(body!==undefined?{body:JSON.stringify(body)}:{})});
  let result;
  try{result=await res.json()}catch{throw new Error("Nexus server could not respond.")}
  if(!res.ok){const err=new Error(result.error||"Request failed.");err.status=res.status;throw err}
  return result;
}
function el(tag, className, value){
  const e=document.createElement(tag);
  if(className)e.className=className;
  if(value!==undefined)e.textContent=value;
  return e;
}
function toast(msg){$("toast").textContent=msg;$("toast").hidden=false;clearTimeout(toastTimer);toastTimer=setTimeout(()=>$("toast").hidden=true,4200)}
function speak(text){if($("speech").checked&&"speechSynthesis"in window){window.speechSynthesis.cancel();const u=new SpeechSynthesisUtterance(text);u.lang="en-IN";window.speechSynthesis.speak(u)}}
function bubble(text,who="bot",error=false,voice=true){
  const container=$("conversation");
  const item=el("p","bubble "+who+(error?" error-bubble":""),text);
  container.append(item);container.scrollTop=container.scrollHeight;
  if(who==="bot"&&voice)speak(text);
  if(container.children.length>45)container.firstElementChild.remove();
  return item;
}
function authUI(){
  $("auth-title").textContent=registering?"Create your Nexus ID":"Welcome back";
  $("auth-sub").textContent=registering?"Create an account to unlock your hub.":"Sign in to unlock your Nexus Hub.";
  $("display-wrap").hidden=!registering;$("display").required=registering;
  $("password").autocomplete=registering?"new-password":"current-password";
  $("auth-submit").textContent=registering?"Create account →":"Sign in →";
  $("auth-toggle").textContent=registering?"Already have an account? Sign in":"New here? Create an account";
  $("auth-error").textContent="";
}
function showAuth(){
  user=null;pending.clear();dashboard={hub:null,devices:[],history:[]};
  if("speechSynthesis"in window)window.speechSynthesis.cancel();
  if($("device-dialog").open)$("device-dialog").close();
  $("dashboard").hidden=true;$("auth").hidden=false;$("logout").hidden=true;
  $("head-status").lastChild.textContent=" Personal workspace";
  $("pair-code").hidden=true;$("pair-code").textContent="";
  $("conversation").replaceChildren(el("p","bubble bot","Try “Turn Bruno on” after registering an appliance called Bruno."));
  $("device-list").replaceChildren();$("history").replaceChildren();$("command").value="";
  $("password").value="";authUI();
}
async function showDashboard(loggedIn){user=loggedIn;$("auth").hidden=true;$("dashboard").hidden=false;$("logout").hidden=false;$("greeting").textContent="Welcome, "+user.display+".";await refresh(); }
$("auth-toggle").addEventListener("click",()=>{registering=!registering;authUI()});
$("auth-form").addEventListener("submit",async e=>{e.preventDefault();$("auth-submit").disabled=true;$("auth-error").textContent="";try{const loggedIn=await api("/auth/"+(registering?"register":"login"),{method:"POST",body:{display:$("display").value,email:$("email").value,password:$("password").value}});$("password").value="";await showDashboard(loggedIn)}catch(err){$("auth-error").textContent=err.message}finally{$("auth-submit").disabled=false}});
$("logout").addEventListener("click",async()=>{try{await api("/auth/logout",{method:"POST",body:{}});showAuth()}catch(e){toast(e.message)}});
function render(){
  const {hub,devices,history}=dashboard;
  $("total").textContent=devices.length;$("on-count").textContent=devices.filter(d=>d.state==="on").length;
  $("hub-text").textContent=!hub?"Locked":hub.mode==="demo"?"Demo ready":hub.online?"Online":"Offline";
  $("hub-title").textContent=hub?hub.name:"Unlock your Nexus Hub";
  $("hub-desc").textContent=!hub?"Use a virtual hub for a working demo, or pair an external hub bridge.":hub.mode==="demo"?"Virtual hub active · No physical appliance is being controlled.":hub.engine==="simulator"?"Separate hub simulator · Commands travel through the hub, but are simulated.":hub.online?"Connected to the Home Assistant bridge. States shown are last confirmed by the hub.":"Hub not responding. Commands are disabled until it reconnects.";
  $("demo").hidden=!!hub;$("pair").hidden=!!hub;$("disconnect").hidden=!hub;$("disconnect").disabled=devices.length>0;
  if(hub)$("pair-code").hidden=true;
  $("head-status").lastChild.textContent=hub?" "+(hub.online?"Hub connected":"Hub offline"):" Hub locked";
  $("head-status").classList.toggle("offline",!hub||!hub.online);
  $("add").disabled=!hub;
  const list=$("device-list");list.replaceChildren();
  if(!devices.length)list.append(el("div","empty",hub?"No appliances yet. Add your TV, light, or fan and give it any name.":"Connect your hub to begin registering appliances."));
  devices.forEach(d=>{
    const card=el("article","device-card"),pic=el("div","device-photo");
    if(d.photo){const img=el("img");img.src=d.photo;img.alt=d.name+" photo";pic.append(img)}else pic.textContent=icons[d.kind]||"⌂";
    const content=el("div","device-content"),title=el("div","device-title");
    title.append(el("h3","",d.name),el("span","state "+d.state,d.state==="unknown"?"UNCONFIRMED":d.state.toUpperCase()));
    const actions=el("div","device-actions");
    for(const action of ["on","off"]){const button=el("button",action==="on"?"primary":"secondary",action.toUpperCase());button.disabled=!hub?.online||history.some(h=>h.device_id===d.id&&["queued","sent"].includes(h.status));button.addEventListener("click",()=>sendCommand("Turn "+d.name+" "+action,{id:d.id,action}));actions.append(button)}
    const edit=el("button","ghost","Edit");edit.addEventListener("click",()=>openDevice(d));actions.append(edit);
    const remove=el("button","ghost","Remove");remove.addEventListener("click",async()=>{if(!confirm("Remove "+d.name+" and its command history?"))return;try{await api("/devices/"+d.id,{method:"DELETE"});await refresh();toast("Device removed.")}catch(e){toast(e.message)}});actions.append(remove);
    content.append(title,el("p","",labels[d.kind]+" · "+d.room+(d.target?" · "+d.target:"")),actions);card.append(pic,content);list.append(card);
  });
  const historyDiv=$("history");historyDiv.replaceChildren();
  if(!history.length)historyDiv.append(el("p","muted fine","No commands yet. Your activity will appear here."));
  history.forEach(h=>{const row=el("div","history-row"),detail=el("div");detail.append(el("span","",h.message),el("small","",new Date(h.created*1000).toLocaleString()));row.append(detail,el("span","status "+h.status,h.status));historyDiv.append(row);
    if(pending.has(h.id)&&!["queued","sent"].includes(h.status)){const item=pending.get(h.id);item.textContent=h.message;if(h.status!=="done")item.classList.add("error-bubble");pending.delete(h.id);speak(h.message)}
  });
}
async function refresh(){
  if(!user||refreshBusy)return;
  refreshBusy=true;const active=user;
  try{const data=await api("/dashboard");if(user!==active)return;dashboard=data;render()}catch(e){if(user===active){if(e.status===401){showAuth();toast("Session expired. Sign in again.")}else toast(e.message)}}finally{refreshBusy=false}
}
$("demo").addEventListener("click",async()=>{try{const r=await api("/hub/demo",{method:"POST",body:{}});await refresh();toast(r.message)}catch(e){toast(e.message)}});
$("pair").addEventListener("click",async()=>{try{const r=await api("/hub/pair-code",{method:"POST",body:{}});$("pair-code").hidden=false;$("pair-code").textContent="Pairing code: "+r.code+" · Valid for 5 minutes. Enter it in the hub bridge.";toast("Pairing code generated.")}catch(e){toast(e.message)}});
$("disconnect").addEventListener("click",async()=>{if(!confirm("Disconnect this Nexus Hub?"))return;try{const r=await api("/hub/disconnect",{method:"POST",body:{}});await refresh();toast(r.message)}catch(e){toast(e.message)}});
function renderPhoto(){const p=$("preview");p.replaceChildren();if(photo){const image=el("img");image.src=photo;image.alt="Photo preview";p.append(image)}else p.textContent="📷"}
function openDevice(d=null){
  if(!dashboard.hub)return toast("Connect your hub first.");
  editing=d;photo=d?.photo||"";$("photo").value="";renderPhoto();$("name").value=d?.name||"";$("kind").value=d?.kind||"tv";$("kind").disabled=!!d;$("room").value=d?.room||"Living room";$("target").value=d?.target||"";$("target").disabled=!!d;$("target").required=dashboard.hub.mode==="bridge"&&!d;
  $("target-wrap").hidden=dashboard.hub.mode==="demo";$("dialog-title").textContent=d?"Edit appliance":"Register an appliance";$("save-device").textContent=d?"Save changes":"Register device →";$("device-error").textContent="";$("device-dialog").showModal();
}
$("add").addEventListener("click",()=>openDevice());
$("close-dialog").addEventListener("click",()=>$("device-dialog").close());
$("remove-photo").addEventListener("click",()=>{photo="";$("photo").value="";renderPhoto()});
$("photo").addEventListener("change",async()=>{
  const file=$("photo").files[0];if(!file)return;
  $("save-device").disabled=true;
  try{
    if(!["image/jpeg","image/png","image/webp"].includes(file.type))throw Error("Choose a JPEG, PNG or WebP photo.");
    if(file.size>20_000_000)throw Error("Choose a photo smaller than 20 MB.");
    // Resize and re-encode in-browser to strip EXIF metadata.
    const url=URL.createObjectURL(file);
    try{const img=new Image();img.src=url;await img.decode();const scale=Math.min(1,900/Math.max(img.width,img.height));const canvas=document.createElement("canvas");canvas.width=Math.max(1,Math.round(img.width*scale));canvas.height=Math.max(1,Math.round(img.height*scale));const ctx=canvas.getContext("2d");ctx.fillStyle="#142036";ctx.fillRect(0,0,canvas.width,canvas.height);ctx.drawImage(img,0,0,canvas.width,canvas.height);photo=canvas.toDataURL("image/jpeg",0.82);renderPhoto();$("device-error").textContent=""}finally{URL.revokeObjectURL(url)}
  }catch(e){$("device-error").textContent=e.message}finally{$("save-device").disabled=false}
});
$("device-form").addEventListener("submit",async e=>{e.preventDefault();$("save-device").disabled=true;$("device-error").textContent="";try{const data={name:$("name").value,kind:$("kind").value,room:$("room").value,target:$("target").value,photo};const r=await api(editing?"/devices/"+editing.id:"/devices",{method:editing?"PATCH":"POST",body:data});$("device-dialog").close();await refresh();toast(r.message)}catch(e){$("device-error").textContent=e.message}finally{$("save-device").disabled=false}});
async function sendCommand(text,direct=null){
  if(busy||!user||!text.trim())return;
  busy=true;bubble(text,"user",false,false);$("command").value="";
  try{const r=await api(direct?"/device-control":"/commands",{method:"POST",body:direct||{text}});const item=bubble(r.message,"bot",false,!["queued","sent"].includes(r.status));if(r.status==="queued")pending.set(r.id,item);await refresh()}catch(e){bubble(e.message,"bot",true)}finally{busy=false}
}
$("command-form").addEventListener("submit",e=>{e.preventDefault();sendCommand($("command").value)});
document.querySelectorAll("[data-command]").forEach(btn=>btn.addEventListener("click",()=>{$("command").value=btn.dataset.command;$("command").focus()}));
const Recognition=window.SpeechRecognition||window.webkitSpeechRecognition;
if(Recognition){
  const rec=new Recognition();rec.lang="en-IN";rec.continuous=false;rec.interimResults=false;
  let listening=false;
  rec.onstart=()=>{listening=true;$("mic").classList.add("listening");$("mic-note").textContent="Listening… speak your command."};
  rec.onend=()=>{listening=false;$("mic").classList.remove("listening");$("mic-note").textContent="Speech recognition may use your browser's speech service."};
  rec.onresult=e=>{const text=e.results[0][0].transcript;$("command").value=text;$("command").focus();toast("Review the transcription, then press Send.")};
  rec.onerror=e=>toast("Microphone: "+e.error+". Type your command instead.");
  $("mic").addEventListener("click",()=>{try{if(listening)rec.stop();else rec.start()}catch(e){toast(e.message)}});
}else{$("mic").disabled=true;$("mic-note").textContent="Speech recognition is unavailable in this browser. Type commands instead."}
setInterval(()=>{if(user)refresh()},2500);
api("/me").then(showDashboard).catch(()=>showAuth());
