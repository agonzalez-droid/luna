"""The local chat page: one HTML file served by the tools server, no build step.

GET  /          the page
POST /chat      {"text": "...", "session": "web"} -> {"reply": "...", "route": "ollama|claude|fallback", "ms": 1234}
POST /chat/stream   same body; text/event-stream, one JSON event per `data:` line:
                {"type":"status","text":"thinking|calling <tool>"} | {"type":"delta","text":...} |
                {"type":"done","reply":..., "route":..., "ms":...}. The page uses this and falls back to /chat.
POST /reset     {"session": "web"}
GET  /chat/health   model name, ollama reachable, disk free, last reply latency

Everything stays on the laptop: the page calls 127.0.0.1:8100, the agent calls Ollama on
127.0.0.1:11434. No keys, nothing leaves the machine.
"""
from __future__ import annotations

import json
import time

from ..core.config import ENV
from ..core.llm import disk_free_gb

PAGE = r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Luna</title>
<style>
:root{--bg:#fff;--fg:#111;--mute:#666;--line:#ddd;--me:#f2f2f2;--her:#fff}
@media(prefers-color-scheme:dark){:root{--bg:#111;--fg:#eee;--mute:#999;--line:#333;--me:#1e1e1e;--her:#111}}
*{box-sizing:border-box}body{margin:0;font:16px/1.5 Georgia,'Times New Roman',serif;background:var(--bg);color:var(--fg)}
header{display:flex;justify-content:space-between;align-items:baseline;padding:14px 20px;border-bottom:1px solid var(--line)}
header b{font-size:20px;letter-spacing:.04em}#status{font-size:13px;color:var(--mute)}
main{max-width:860px;margin:0 auto;padding:16px 20px 120px}
.msg{padding:12px 16px;margin:10px 0;border:1px solid var(--line);white-space:pre-wrap;word-wrap:break-word}
.me{background:var(--me)}.her{background:var(--her);white-space:normal}.her ul{margin:6px 0 6px 20px;padding:0}.her pre,.her code{font:14px/1.4 ui-monospace,Menlo,Consolas,monospace;background:var(--me);padding:1px 4px}.her pre{padding:8px;overflow:auto;white-space:pre}.her a{color:inherit}.meta{font-size:12px;color:var(--mute);margin-top:6px}
form{position:fixed;left:0;right:0;bottom:0;background:var(--bg);border-top:1px solid var(--line);padding:12px 20px}
.row{max-width:860px;margin:0 auto;display:flex;gap:8px}
textarea{flex:1;font:inherit;padding:10px;border:1px solid var(--line);background:var(--bg);color:var(--fg);resize:none;height:56px}
button{font:inherit;padding:0 18px;border:1px solid var(--fg);background:var(--fg);color:var(--bg);cursor:pointer}
button[disabled]{opacity:.5;cursor:wait}.hint{font-size:12px;color:var(--mute);max-width:860px;margin:6px auto 0}
</style></head><body>
<header><b>LUNA</b><span id="status">checking…</span></header>
<main id="log"></main>
<form id="f"><div class="row"><textarea id="t" placeholder="Talk to Luna. Enter sends, Shift+Enter for a new line." autofocus></textarea><button id="b">Send</button></div>
<div class="hint">/reset clears memory. /status shows services. "halt the book" stops trading. I never trade or change limits.</div></form>
<script>
const log=document.getElementById('log'),t=document.getElementById('t'),b=document.getElementById('b'),st=document.getElementById('status');
const S='web';
function esc(s){return s.replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;')}
function md(s){ // markdown-lite on already-escaped text: code, bold, italics, links, bullets, headings. No raw HTML ever.
 s=esc(s).replace(/```([\s\S]*?)```/g,(m,c)=>'<pre>'+c.replace(/^\n/,'')+'</pre>').replace(/`([^`\n]+)`/g,'<code>$1</code>')
  .replace(/\*\*([^*\n]+)\*\*/g,'<b>$1</b>').replace(/(^|\s)\*([^*\n]+)\*(?=\s|$)/g,'$1<i>$2</i>')
  .replace(/\[([^\]\n]+)\]\((https?:[^)\s]+)\)/g,'<a href="$2" target="_blank" rel="noopener">$1</a>')
  .replace(/^(#{1,3}) (.+)$/gm,(m,h,t)=>'<b>'+t+'</b>').replace(/^[-*] (.+)$/gm,'<li>$1</li>').replace(/(<li>.*<\/li>\n?)+/g,m=>'<ul>'+m+'</ul>');
 return s}
function add(cls,text,meta){const d=document.createElement('div');d.className='msg '+cls;if(cls==='her'){d.innerHTML=md(text)}else{d.textContent=text}if(meta){const m=document.createElement('div');m.className='meta';m.textContent=meta;d.appendChild(m)}log.appendChild(d);window.scrollTo(0,document.body.scrollHeight);return d}
function setReply(w,text){w.innerHTML=md(text)}
async function health(){try{const r=await fetch('/chat/health');const j=await r.json();const up=j.backend==='claude'?j.claude_ready:j.ollama;st.textContent=(up?'● ':'○ ')+j.model+' · '+j.disk_free_gb.toFixed(1)+' GB free'+(up?'':' · model offline');}catch(e){st.textContent='tools server offline'}}
health();setInterval(health,30000);
let busy=false;
function meta(w,text){let m=w.querySelector('.meta');if(!m){m=document.createElement('div');m.className='meta'}m.textContent=text;w.appendChild(m);return m}
async function stream(text,w,t0){ // POST /chat/stream and feed the bubble as events arrive. Throws before the first event if streaming is unavailable.
 const r=await fetch('/chat/stream',{method:'POST',headers:{'content-type':'application/json'},body:JSON.stringify({text,session:S})});
 if(!r.ok||!r.body||!window.ReadableStream)throw new Error('no stream');
 const rd=r.body.getReader(),dec=new TextDecoder();let buf='',acc='',got=false,done=null;
 while(true){const {value,done:end}=await rd.read();if(end)break;buf+=dec.decode(value,{stream:true});
  let i;while((i=buf.indexOf('\n\n'))>=0){const chunk=buf.slice(0,i);buf=buf.slice(i+2);
   for(const line of chunk.split('\n')){if(!line.startsWith('data:'))continue;let ev;try{ev=JSON.parse(line.slice(5))}catch(e){continue}got=true;
    if(ev.type==='status'){meta(w,ev.text+'…')}
    else if(ev.type==='delta'){acc+=ev.text;setReply(w,acc);meta(w,'…')}
    else if(ev.type==='done'){done=ev}
    window.scrollTo(0,document.body.scrollHeight)}}}
 if(!done){if(!got)throw new Error('no events');done={reply:acc,route:''}}
 setReply(w,done.reply||acc||'(no reply)');meta(w,(done.route||'')+' · '+((Date.now()-t0)/1000).toFixed(1)+'s')}
async function plain(text,w,t0){const r=await fetch('/chat',{method:'POST',headers:{'content-type':'application/json'},body:JSON.stringify({text,session:S})});const j=await r.json();
 setReply(w,j.reply||('error: '+(j.detail||JSON.stringify(j))));meta(w,(j.route||'')+' · '+((Date.now()-t0)/1000).toFixed(1)+'s')}
async function send(){const text=t.value.trim();if(!text||busy)return;t.value='';
 if(text==='/reset'){await fetch('/reset',{method:'POST',headers:{'content-type':'application/json'},body:JSON.stringify({session:S})});add('her','Memory cleared.');return}
 add('me',text);busy=true;b.disabled=true;const w=add('her','…');const t0=Date.now();
 try{try{await stream(text,w,t0)}catch(e){await plain(text,w,t0)}}
 catch(e){w.textContent='Could not reach Luna: '+e}
 busy=false;b.disabled=false;t.focus();window.scrollTo(0,document.body.scrollHeight)}
document.getElementById('f').addEventListener('submit',e=>{e.preventDefault();send()});
t.addEventListener('keydown',e=>{if(e.key==='Enter'&&!e.shiftKey){e.preventDefault();send()}});
fetch('/chat/health').then(r=>r.json()).then(j=>add('her',j.backend==='claude'&&j.claude_ready?'Hi. Ask me anything, or try /status.':'Hi. I run on a local model on this laptop. Ask me anything, or try /status.')).catch(()=>add('her','Hi.'));
</script></body></html>"""


def ollama_up() -> bool:
    try:
        import httpx
        r = httpx.get(f"{ENV.ollama_url}/api/tags", timeout=3)
        return r.status_code == 200
    except Exception:  # noqa: BLE001
        return False


def mount(app) -> None:
    """Attach the page and chat endpoints to the tools FastAPI app."""
    from fastapi import Body
    from fastapi.responses import HTMLResponse

    from .agent import Agent, reset as reset_session

    agent = Agent()
    last = {"ms": None, "route": None}

    @app.get("/", response_class=HTMLResponse)
    def page():
        return PAGE

    @app.get("/chat/health")
    def chat_health():
        claude_ready = ENV.chat_backend.lower() == "claude" and bool(ENV.anthropic_key)
        return {"model": ENV.claude_chat_model if claude_ready else ENV.ollama_model, "ollama": ollama_up(),
                "claude_ready": claude_ready, "disk_free_gb": disk_free_gb(),
                "backend": ENV.chat_backend, "last_ms": last["ms"], "last_route": last["route"]}

    @app.post("/chat")
    def chat(text: str = Body(..., embed=True), session: str = Body("web", embed=True)):
        t0 = time.time()
        reply = agent.chat(text, session_id=f"web:{session}")
        last["ms"] = int((time.time() - t0) * 1000)
        route = "fallback"
        offline = reply.startswith(("Luna's local model isn't running", "I'm not loading my local model"))
        if not offline:
            if ENV.chat_backend.lower() == "claude" and ENV.anthropic_key:
                route = "claude"
            elif ollama_up():
                route = "ollama"
        last["route"] = route
        return {"reply": reply, "route": route, "ms": last["ms"]}

    @app.post("/chat/stream")
    def chat_stream(text: str = Body(..., embed=True), session: str = Body("web", embed=True)):
        """Server-sent events. The agent's generator does the work; this only frames each event."""
        from fastapi.responses import StreamingResponse

        def events():
            t0 = time.time()
            for ev in agent.chat_stream(text, session_id=f"web:{session}"):
                if ev.get("type") == "done":
                    last["ms"] = ev["ms"] = int((time.time() - t0) * 1000)
                    last["route"] = ev.get("route")
                yield f"data: {json.dumps(ev)}\n\n"

        return StreamingResponse(events(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    @app.post("/reset")
    def reset(session: str = Body("web", embed=True)):
        reset_session(f"web:{session}")
        return {"ok": True}
