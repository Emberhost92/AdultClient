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
  const errors=[];for(const p of [a,b])p.on('pageerror',e=>errors.push(e.stack||e.message));
  async function mount(p,port){
    await p.goto('http://127.0.0.1:'+port,{waitUntil:'domcontentloaded'});
    await p.waitForFunction(()=>!!globalThis.AdultClientSync&&!!globalThis.LiveCamStore);
    await p.evaluate(async()=>{
      const store=new LiveCamStore();await store.open(LiveCamDomain.initial({}));store.close();
    });
    await p.locator('nav button[data-id="settings"]').click();
    await p.getByRole('tab',{name:'Synchronisierung',exact:true}).click();
    await p.locator('#ds-panel-sync').getByRole('heading',{name:'Private GitHub-Synchronisierung'}).waitFor();
  }
  async function checkProgress(page, panel, direction, phase, beforeResume){
    await panel.getByText(phase,{exact:true}).waitFor({timeout:15000});
    const meter=panel.getByRole('progressbar',{name:'Fortschritt der Synchronisierung'});
    await meter.waitFor({timeout:5000});
    const [current,total]=await Promise.all([meter.getAttribute('value'),meter.getAttribute('max')]);
    assert(Number(current)>0 && Number(current)<Number(total),'data transfer must show real partial progress');
    if(beforeResume)await beforeResume();
    const response=await fetch(new URL('/__test__/continue-sync?direction='+direction,page.url()),{method:'POST'});
    assert(response.ok);
  }
  try{
    await mount(a,20808);await mount(b,20809);
    await a.evaluate(()=>localStorage.setItem('ah-ui-language','en'));
    await a.evaluate(async()=>{
      const store=new LiveCamStore();await store.open(LiveCamDomain.initial({}));
      await store.putMedia({id:'synthetic-image',model:'stripchat:Synthetic',created:1,type:'image',mime:'image/png',format:'png',parts:1,complete:true},[{id:'synthetic-image/0',capture:'synthetic-image',part:0,blob:new Blob(['IMAGE-SENTINEL'])}]);
      await store.putMedia({id:'synthetic-video',model:'stripchat:Synthetic',created:2,type:'video',mime:'video/webm',format:'webm',parts:1,complete:true},[{id:'synthetic-video/0',capture:'synthetic-video',part:0,blob:new Blob(['VIDEO-BINARY-SENTINEL'])}]);
      store.close();
    });

    const root=a.locator('#ds-panel-sync');
    await root.getByText('GitHub-Zugang eingeben',{exact:true}).click();
    await root.getByLabel('GitHub-Zugangsschlüssel',{exact:true}).fill('synthetic-github-token');
    await root.getByRole('button',{name:'Mit diesem GitHub-Zugang verbinden',exact:true}).click();
    await root.getByText('Ready · Manual sync only',{exact:true}).or(root.getByText('Bereit · Nur manueller Abgleich',{exact:true})).waitFor();
    const ready=await waitStatus(a,r=>r.connected);
    assert(!ready.running&&!ready.lastSuccess);
    await root.getByRole('button',{name:/^(Jetzt abgleichen|Sync now)$/}).click();
    await checkProgress(a,root,'upload','Änderungen zu GitHub hochladen');
    await waitStatus(a,r=>!!r.lastSuccess&&!r.running);
    const pendingDownload=a.waitForEvent('download');
    await root.getByRole('button',{name:'Einrichtungsdatei für PC 2 speichern',exact:true}).click();
    const downloaded=await pendingDownload;
    const file=await require('node:fs/promises').readFile(await downloaded.path());
    const setup=JSON.parse(file);
    assert.equal(setup.format,'adultclient-sync-device');
    assert(!file.includes('synthetic-github-token'));
    assert(!(await root.innerText()).includes(setup.key));
    const target=b.locator('#ds-panel-sync');
    await target.getByLabel('Einrichtungsdatei auswählen',{exact:true}).setInputFiles({name:downloaded.suggestedFilename(),mimeType:'application/json',buffer:file});
    await target.getByRole('button',{name:'Gespeicherten GitHub-Zugang verwenden',exact:true}).click();
    await target.getByText('Bereit · Nur manueller Abgleich',{exact:true}).waitFor();
    assert(!(await waitStatus(b,r=>r.connected)).running);
    await target.getByRole('button',{name:'Jetzt abgleichen',exact:true}).click();
    await checkProgress(b,target,'download','Daten von GitHub herunterladen',async()=>{
      if(!await b.locator('#fav-nav').isVisible())await b.locator('nav button[data-id="bookmarks"] .chev').click();
      await b.locator('#fav-list').getByText('Transfer-Testgruppe',{exact:true}).waitFor();
      await target.getByText(/^Favoriten, Gruppen und gespeicherte Zugänge sind bereits verfügbar/).waitFor();
    });
    const synced=await waitStatus(b,r=>!!r.lastSuccess&&!r.running);
    await b.waitForFunction(()=>localStorage.getItem('ah-ui-language')==='en');
    const media=await b.evaluate(async()=>{
      await AdultClientSync.tick();
      const store=new LiveCamStore();await store.open(LiveCamDomain.initial({}));
      const images=await store.parts('synthetic-image'),videos=await store.parts('synthetic-video'),entry=await store.get('media','synthetic-video');
      const result={image:await images[0]?.blob.text(),videoParts:videos.length,videoUnavailable:entry.localUnavailable};store.close();return result;
    });
    assert.equal(media.image,'IMAGE-SENTINEL');assert.equal(media.videoParts,0);assert(media.videoUnavailable);
    await target.getByRole('progressbar').waitFor({state:'hidden',timeout:12000});
    await target.getByText(/^(Letzte Datenübertragung|Last data transfer):/).waitFor();

    await b.reload({waitUntil:'domcontentloaded'});
    assert.equal(await b.evaluate(()=>localStorage.getItem('ah-ui-language')),'en');
    const image=await a.evaluate(async()=>{const value=await AdultClientSync.encode({blob:new Blob(['image'],{type:'image/png'}),video:new Blob(['VIDEO-BINARY-SENTINEL'],{type:'video/mp4'})});return value;});
    assert(image.blob.__ac_image__);assert.deepEqual(image.video,{__ac_video_local__:true});
    assert(!JSON.stringify(image).includes('VIDEO-BINARY-SENTINEL'));
    await b.locator('nav button[data-id="settings"]').click();
    await b.getByRole('tab',{name:'Synchronization',exact:true}).click();
    await target.getByText(/^Up to date · Manual sync only/).waitFor();
    const afterReload=await waitStatus(b,r=>r.connected);
    assert.equal(afterReload.lastSuccess,synced.lastSuccess);
    assert(!afterReload.running);
    assert.equal(errors.length,0,errors.join('\n'));
    console.log('PASS: manual sync, upload and download meters, two-PC setup, browser data, reload, images and video metadata.');
  }catch(e){for(const p of [a,b])console.log(await p.evaluate(async()=>({bridgeError:AdultClientSync.lastError,language:localStorage.getItem('ah-ui-language'),panel:document.querySelector('#ds-panel-sync')?.innerText.slice(0,1200),status:await(await fetch('/api/github-sync')).json()})));throw e;}finally{await first.close();await second.close();await browser.close();fixture.kill();}
}
main().catch(e=>{console.error(e);process.exitCode=1;});
