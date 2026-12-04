/* Two disposable origins, real IndexedDB/DOM, synthetic account data only. */
const assert=require('node:assert/strict');
const {chromium}=require(process.env.PLAYWRIGHT_MODULE||'playwright');
async function main(){
  const fixture=require('node:child_process').spawn(process.env.PYTHON_EXECUTABLE||'python',['-B',require('node:path').join(__dirname,'github_sync_browser_fixture.py')],{windowsHide:true,stdio:['ignore','pipe','pipe']});
  await new Promise((resolve,reject)=>{fixture.stdout.on('data',d=>{if(d.toString().includes('fixtures ready'))resolve();});fixture.stderr.on('data',d=>reject(Error(d.toString())));fixture.once('exit',code=>reject(Error('Fixture exited '+code)));});
  const browser=await chromium.launch({headless:true,executablePath:'C:/Program Files/BraveSoftware/Brave-Browser/Application/brave.exe'});
  const first=await browser.newContext(),second=await browser.newContext();
  const a=await first.newPage(),b=await second.newPage();
  async function waitStatus(page,predicate){const limit=Date.now()+30000;while(Date.now()<limit){const r=await(await fetch(new URL('/api/github-sync',page.url()))).json();if(predicate(r))return r;await new Promise(resolve=>setTimeout(resolve,100));}throw Error('Sync status timeout');}
  const errors=[];for(const p of [a,b])p.on('pageerror',e=>errors.push(e.message));
  async function mount(p,port){
    await p.goto('http://127.0.0.1:'+port,{waitUntil:'domcontentloaded'});
    await p.waitForFunction(()=>!!globalThis.AdultClientSync&&!!globalThis.LiveCamStore);
    await p.evaluate(async()=>{
      const store=new LiveCamStore();await store.open(LiveCamDomain.initial({}));store.close();
      const host=document.createElement('main');host.id='sync-browser-test';document.body.append(host);await AdultClientSync.mount(host);
    });
  }
  try{
    await mount(a,20808);await mount(b,20809);
    await a.locator('nav button[data-id="settings"]').click();
    await a.getByRole('tab',{name:'Synchronisierung',exact:true}).click();
    await a.locator('#ds-panel-sync').getByRole('heading',{name:'Private GitHub-Synchronisierung'}).waitFor();
    await a.evaluate(()=>localStorage.setItem('ah-ui-language','en'));
    await a.evaluate(async()=>{
      const store=new LiveCamStore();await store.open(LiveCamDomain.initial({}));
      await store.putMedia({id:'synthetic-image',model:'stripchat:Synthetic',created:1,type:'image',mime:'image/png',format:'png',parts:1,complete:true},[{id:'synthetic-image/0',capture:'synthetic-image',part:0,blob:new Blob(['IMAGE-SENTINEL'])}]);
      await store.putMedia({id:'synthetic-video',model:'stripchat:Synthetic',created:2,type:'video',mime:'video/webm',format:'webm',parts:1,complete:true},[{id:'synthetic-video/0',capture:'synthetic-video',part:0,blob:new Blob(['VIDEO-BINARY-SENTINEL'])}]);
      store.close();
    });

    const root=a.locator('#sync-browser-test');
    await root.getByLabel('GitHub-Zugangsschlüssel',{exact:true}).fill('synthetic-github-token');
    await root.getByRole('button',{name:'Verbinden',exact:true}).click();
    await waitStatus(a,r=>r.connected&&!r.error);
    const key=await a.evaluate(async()=>{const response=await fetch('/api/github-sync',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({op:'key'})});const value=await response.json();return value.key;});assert.equal(key.length,44);
    await a.evaluate(()=>AdultClientSync.tick());
    await a.evaluate(()=>fetch('/api/github-sync',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({op:'now'})}));
    await waitStatus(a,r=>!!r.lastSuccess);
    const target=b.locator('#sync-browser-test');
    await target.getByLabel('GitHub-Zugangsschlüssel',{exact:true}).fill('synthetic-github-token');
    await target.getByLabel('Gemeinsamer Übertragungsschlüssel',{exact:true}).fill(key);
    assert.equal(await target.getByLabel('Gemeinsamer Übertragungsschlüssel',{exact:true}).inputValue(),key);
    await target.getByRole('button',{name:'Verbinden',exact:true}).click();
    await waitStatus(b,r=>!!r.lastSuccess);
    await b.evaluate(()=>AdultClientSync.tick());
    await b.waitForFunction(()=>localStorage.getItem('ah-ui-language')==='en');
    const media=await b.evaluate(async()=>{
      await AdultClientSync.tick();
      const store=new LiveCamStore();await store.open(LiveCamDomain.initial({}));
      const images=await store.parts('synthetic-image'),videos=await store.parts('synthetic-video'),entry=await store.get('media','synthetic-video');
      const result={image:await images[0]?.blob.text(),videoParts:videos.length,videoUnavailable:entry.localUnavailable};store.close();return result;
    });
    assert.equal(media.image,'IMAGE-SENTINEL');assert.equal(media.videoParts,0);assert(media.videoUnavailable);

    await b.reload({waitUntil:'domcontentloaded'});
    assert.equal(await b.evaluate(()=>localStorage.getItem('ah-ui-language')),'en');
    const image=await a.evaluate(async()=>{const value=await AdultClientSync.encode({blob:new Blob(['image'],{type:'image/png'}),video:new Blob(['VIDEO-BINARY-SENTINEL'],{type:'video/mp4'})});return value;});
    assert(image.blob.__ac_image__);assert.deepEqual(image.video,{__ac_video_local__:true});
    assert(!JSON.stringify(image).includes('VIDEO-BINARY-SENTINEL'));
    const pause=await b.evaluate(async()=>(await(await fetch('/api/github-sync',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({op:'pause',paused:true})})).json()));
    assert(pause.paused);
    assert.equal(errors.length,0,errors.join('\n'));
    console.log('PASS: setup on two PCs, browser data, restart, pause, image/video boundary, no page errors.');
  }catch(e){for(const p of [a,b])console.log(await p.evaluate(async()=>({bridgeError:AdultClientSync.lastError,language:localStorage.getItem('ah-ui-language'),status:await(await fetch('/api/github-sync')).json()})));throw e;}finally{await first.close();await second.close();await browser.close();fixture.kill();}
}
main().catch(e=>{console.error(e);process.exitCode=1;});
