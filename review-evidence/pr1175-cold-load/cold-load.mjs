import fs from 'node:fs/promises';
import path from 'node:path';
import { spawn } from 'node:child_process';
import { performance } from 'node:perf_hooks';
const out = process.argv[2], base = 'http://127.0.0.1:8976';
const chrome = process.env.CHROME_BIN || 'chromium';
const pause = ms => new Promise(r => setTimeout(r, ms));
const profile = await fs.mkdtemp('/dev/shm/atlas1175-chrome-');
const child = spawn(chrome, ['--headless=new','--no-sandbox','--disable-gpu','--disable-dev-shm-usage','--disable-background-networking','--disable-sync','--no-first-run','--remote-debugging-port=0','--user-data-dir='+profile,'--window-size=1280,900','about:blank'], {stdio:'ignore'});
let port;
async function waitFor(fn, timeout=10000) { const end=performance.now()+timeout; while(performance.now()<end){try{const v=await fn();if(v)return v;}catch{}await pause(100);}throw new Error('wait timeout'); }
class CDP {
  constructor(url){this.ws=new WebSocket(url);this.n=0;this.pending=new Map();this.listeners=new Map();this.ready=new Promise((ok,fail)=>{this.ws.addEventListener('open',ok,{once:true});this.ws.addEventListener('error',fail,{once:true})});this.ws.addEventListener('message',e=>{const m=JSON.parse(e.data);if(m.id){const p=this.pending.get(m.id);if(p){this.pending.delete(m.id);m.error?p.reject(new Error(JSON.stringify(m.error))):p.resolve(m.result)}}else{for(const f of this.listeners.get(m.method)||[])f(m.params)}})}
  on(n,fn){if(!this.listeners.has(n))this.listeners.set(n,[]);this.listeners.get(n).push(fn)}
  async send(method,params={}){await this.ready;const id=++this.n;return new Promise((resolve,reject)=>{this.pending.set(id,{resolve,reject});this.ws.send(JSON.stringify({id,method,params}));setTimeout(()=>{if(this.pending.delete(id))reject(new Error('CDP timeout: '+method))},15000).unref()})}
  async eval(expression){const x=await this.send('Runtime.evaluate',{expression,returnByValue:true,awaitPromise:true});if(x.exceptionDetails)throw new Error(JSON.stringify(x.exceptionDetails));return x.result.value}
  close(){this.ws.close()}
}
const report=[];
try{
  port=await waitFor(async()=>Number((await fs.readFile(path.join(profile,'DevToolsActivePort'),'utf8')).split('\n')[0]));
  for(const c of [{name:'404-light',id:'windows-xp-luna',mode:'light',fault:'404'},{name:'404-dark',id:'dos-cga',mode:'dark',fault:'404'},{name:'success-light',id:'windows-xp-luna',mode:'light',fault:'none'}]){
    const dir=path.join(out,c.name);await fs.mkdir(dir,{recursive:true});
    const target=await (await fetch('http://127.0.0.1:'+port+'/json/new?about:blank',{method:'PUT'})).json();
    const d=new CDP(target.webSocketDebuggerUrl);await d.ready;await d.send('Page.enable');await d.send('Network.enable');await d.send('Network.setCacheDisabled',{cacheDisabled:true});await d.send('Emulation.setDeviceMetricsOverride',{width:1280,height:900,deviceScaleFactor:1,mobile:false});
    const timeline=[], frames=[], net=[]; let frameN=0;
    const t0=performance.now();
    d.on('Page.screencastFrame',async e=>{const n=frameN++;try{await d.send('Page.screencastFrameAck',{sessionId:e.sessionId});await fs.writeFile(path.join(dir,'frame-'+String(n).padStart(4,'0')+'.jpg'),Buffer.from(e.data,'base64'));frames.push({n,ms:Math.round(performance.now()-t0),timestamp:e.metadata.timestamp})}catch{}});
    d.on('Network.responseReceived',e=>{if(e.response.url.includes('/assets/retro/'))net.push({status:e.response.status,url:e.response.url,ms:Math.round(performance.now()-t0)})});
    d.on('Fetch.requestPaused',async e=>{const ms=Math.round(performance.now()-t0);net.push({request:e.request.url,ms,fault:c.fault});try{if(c.fault==='none'){await d.send('Fetch.continueRequest',{requestId:e.requestId})}else{await pause(c.fault==='404'?350:3500);if(c.fault==='404')await d.send('Fetch.fulfillRequest',{requestId:e.requestId,responseCode:404,responseHeaders:[{name:'Content-Type',value:'text/css'}],body:Buffer.from('not found').toString('base64')});else await d.send('Fetch.continueRequest',{requestId:e.requestId});}}catch(e){net.push({lateRequestResult:String(e),ms:Math.round(performance.now()-t0)})}});
    await d.send('Fetch.enable',{patterns:[{urlPattern:'*/assets/retro/'+c.id+'.css*',requestStage:'Request'}]});
    const injected='('+function(id){if(!location.origin.startsWith('http://127.0.0.1:8976'))return;localStorage.setItem('atlas-theme',id);window.__atlasProof=[];let last='';const record=()=>{const r=document.documentElement;if(!r)return;const state={theme:r.getAttribute('data-atlas-theme'),mode:r.getAttribute('data-theme'),visibility:r.style.visibility,failed:r.getAttribute('data-atlas-theme-css-failed'),links:document.querySelectorAll('link[data-atlas-theme-css]').length};const k=JSON.stringify(state);if(k!==last){last=k;window.__atlasProof.push({...state,ms:Math.round(performance.now())})}};new MutationObserver(record).observe(document,{attributes:true,childList:true,subtree:true,attributeFilter:['style','data-theme','data-atlas-theme','data-atlas-theme-css-failed','data-atlas-theme-css','data-atlas-theme-css-settled']});record();}+')('+JSON.stringify(c.id)+')';
    await d.send('Page.addScriptToEvaluateOnNewDocument',{source:injected});
    await d.send('Page.startScreencast',{format:'jpeg',quality:80,maxWidth:1280,maxHeight:900,everyNthFrame:1});
    const nav=d.send('Page.navigate',{url:base+'/?proof='+c.name});
    for(const at of [150,450,900,1600,2200,3000,4200,5200]){
      await pause(Math.max(0,at-(performance.now()-t0)));
      try { const state=await d.eval('(()=>{const r=document.documentElement;return {theme:r?.getAttribute("data-atlas-theme"),mode:r?.getAttribute("data-theme"),visibility:r?.style.visibility,failed:r?.getAttribute("data-atlas-theme-css-failed"),textLength:document.getElementById("root")?.innerText?.length||0,saved:localStorage.getItem("atlas-theme"),links:document.querySelectorAll("link[data-atlas-theme-css]").length,ms:Math.round(performance.now())}})()');timeline.push(state); } catch(e){timeline.push({error:String(e)})}
    }
    await nav;
    const final=await d.eval('({history:window.__atlasProof,theme:document.documentElement.getAttribute("data-atlas-theme"),mode:document.documentElement.getAttribute("data-theme"),visibility:getComputedStyle(document.documentElement).visibility,failed:document.documentElement.getAttribute("data-atlas-theme-css-failed"),links:document.querySelectorAll("link[data-atlas-theme-css]").length,saved:localStorage.getItem("atlas-theme"),rootTextLength:document.getElementById("root")?.innerText?.length||0})');
    const shot=await d.send('Page.captureScreenshot',{format:'png'});await fs.writeFile(path.join(dir,'settled.png'),Buffer.from(shot.data,'base64'));
    await d.send('Page.stopScreencast');await pause(100);frames.sort((a,b)=>a.n-b.n);
    const hidden=final.history?.find(x=>x.visibility==='hidden');const released=final.history?.find(x=>hidden&&x.ms>=hidden.ms&&x.visibility!=='hidden'&&x.theme);
    const hiddenMs=hidden&&released?released.ms-hidden.ms:null;
    const result={case:c,final,hiddenMs,timeline,network:net,frames,pass:final.visibility==='visible'&&final.mode===c.mode&&final.theme===(c.fault==='none'?c.id:c.mode)&&final.saved===c.id&&final.rootTextLength>0&&net.some(x=>x.request)&&final.links===(c.fault==='none'?1:0)&&(c.fault!=='stall'||(hiddenMs!==null&&hiddenMs<=2400))};
    report.push(result);await fs.writeFile(path.join(dir,'result.json'),JSON.stringify(result,null,2));console.log(JSON.stringify({case:c.name,pass:result.pass,hiddenMs,theme:final.theme,mode:final.mode,rootTextLength:final.rootTextLength,frames:frames.length,requests:net},null,2));
    d.close();await fetch('http://127.0.0.1:'+port+'/json/close/'+target.id);
  }
  await fs.writeFile(path.join(out,'cold-load-report.json'),JSON.stringify(report,null,2));if(report.some(x=>!x.pass))process.exitCode=1;
} finally { child.kill('SIGTERM');await pause(300);await fs.rm(profile,{recursive:true,force:true}); }
