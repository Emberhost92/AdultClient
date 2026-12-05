/* App-origin bridge and settings. Video blobs and recording parts stay local. */
(function (root) {
  'use strict';
  const databases = {
    'adulthideout.livecam.studio': ['state', 'media', 'cache', 'parts'],
    'adulthideout.multitube': ['state'],
    'adultclient-offline-posters': ['posters'],
  };
  const localAllowed = key => /^(ah-|ac-|adultclient\.)/.test(key) && !/^(ah-settings-draft$|ah-cam-fav-imported$|ah-cam-origin:)|(-lease|-heartbeat|-owner|-instance|-restart)$/.test(key);
  const manualLabels = {
    'Bereit · Nur manueller Abgleich': 'Ready · Manual sync only',
    'Aktuell · Nur manueller Abgleich': 'Up to date · Manual sync only',
    'Browserdaten vorbereiten': 'Preparing browser data',
    'Abgleich anhalten': 'Stop sync',
    'Abgleich wird angehalten': 'Stopping sync',
    'Abgleich angehalten': 'Sync stopped',
    'Erneut manuell starten': 'Start sync again manually',
  };
  let lastUIChange = 0, lastFavoriteChange = 0, favoriteRefresh;
  let previous = new Map(), browserPass;
  const request = async body => {
    const response = await fetch('/api/github-sync', body ? {
      method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body),
    } : {signal:AbortSignal.timeout(8000)});
    const value = await response.json();
    if (!value.ok) throw Error(value.error || 'Abgleich nicht erreichbar.');
    return value;
  };
  async function refreshFavorites(at) {
    if (!(at > lastFavoriteChange) || !root.AdultClientSyncedFavorites) return;
    if (favoriteRefresh) return favoriteRefresh;
    favoriteRefresh = (async () => {
      try {
        const response = await fetch('/api/ui', {cache:'no-store',signal:AbortSignal.timeout(8000)});
        if (response.ok && root.AdultClientSyncedFavorites(await response.json())) lastFavoriteChange = at;
      } catch {} // The next status update retries without interrupting playback.
      finally { favoriteRefresh = null; }
    })();
    return favoriteRefresh;
  }
  function playing() {
    return [...document.querySelectorAll('video')].some(v => !v.paused && !v.ended && v.readyState >= 2);
  }
  function open(name) {
    return new Promise((resolve, reject) => {
      const req = indexedDB.open(name);
      req.onupgradeneeded = () => req.transaction.abort(); // Do not create an unused database.
      req.onerror = () => resolve(null);
      req.onblocked = () => resolve(null);
      req.onsuccess = () => {req.result.onversionchange = () => req.result.close(); resolve(req.result);};
    });
  }
  async function encode(value) {
    if (value instanceof Blob) {
      if (!value.type.startsWith('image/')) return {__ac_video_local__: true};
      if (value.size > 16 * 1024 * 1024) throw Error('Ein Vorschaubild ist zu groß für den Abgleich.');
      const bytes = new Uint8Array(await value.arrayBuffer());
      let raw = '';
      for (let i = 0; i < bytes.length; i += 8192) raw += String.fromCharCode(...bytes.subarray(i, i + 8192));
      return {__ac_image__: btoa(raw), type: value.type};
    }
    if (Array.isArray(value)) return Promise.all(value.map(encode));
    if (value && typeof value === 'object') {
      const out = Object.create(null);
      for (const [k,v] of Object.entries(value)) {
        if (['owner','lease','leases','activeCapture','recordingOwner','processId','localPath','filePath','downloadFolder','localUnavailable'].includes(k)) continue;
        out[k] = k==='revision' && value.schema===1 ? 0 : await encode(v);
      }
      return out;
    }
    return value;
  }
  function decode(value) {
    if (value?.__ac_video_local__) return null;
    if (value?.__ac_image__) return new Blob([Uint8Array.from(atob(value.__ac_image__), c => c.charCodeAt(0))], {type:value.type});
    if (Array.isArray(value)) return value.map(decode);
    if (value && typeof value === 'object') return Object.fromEntries(Object.entries(value).map(([k,v]) => [k,decode(v)]));
    return value;
  }
  async function readStore(db, store) {
    if (!db.objectStoreNames.contains(store)) return [];
    return new Promise((resolve,reject) => {
      const tx = db.transaction(store), rows = [], cursor = tx.objectStore(store).openCursor();
      cursor.onsuccess = () => {if (cursor.result) {rows.push([cursor.result.key, cursor.result.value]); cursor.result.continue();}};
      tx.oncomplete = () => resolve(rows);
      tx.onabort = tx.onerror = () => reject(tx.error || Error('Browserspeicher nicht lesbar.'));
    });
  }
  async function* collect() {
    for (let i=0;i<localStorage.length;i++) {
      const key=localStorage.key(i);
      if(localAllowed(key))yield ['local/'+encodeURIComponent(key),localStorage.getItem(key)];
    }
    for(const [name,stores] of Object.entries(databases)){
      const db=await open(name),prefix='browser/'+name+'/';
      if(!db){for(const key of previous.keys())if(key.startsWith(prefix))yield [key,undefined];continue;}
      try{
        for(const store of stores){
          if(store==='parts')continue;
          const part=prefix+store+'/';
          if(['media','posters'].includes(store)&&playing()){
            for(const key of previous.keys())if(key.startsWith(part)||store==='media'&&key.startsWith(prefix+'parts/'))yield [key,undefined];
            continue;
          }
          for(const [key,value] of await readStore(db,store)){
            if(store==='cache'&&/^(public-profile:|profile:|thumb:|discover:)/.test(String(key)))continue;
            const wire=store==='state'||store==='cache'?JSON.parse(JSON.stringify(value,(k,v)=>['owner','lease','leases','activeCapture','recordingOwner','processId','localPath','filePath','downloadFolder','localUnavailable'].includes(k)?undefined:k==='revision'&&value.schema===1?0:v)):await encode(value);
            yield [part+encodeURIComponent(JSON.stringify(key)),wire];
            if(store==='media'&&value.type==='image'){
              const parts=await new Promise((resolve,reject)=>{const tx=db.transaction('parts'),r=tx.objectStore('parts').index('capture').getAll(value.id);r.onsuccess=()=>resolve(r.result);r.onerror=()=>reject(r.error);});
              for(const chunk of parts){
                const image={...chunk,blob:new Blob([chunk.blob],{type:value.mime||'image/png'})};
                yield [prefix+'parts/'+encodeURIComponent(JSON.stringify(chunk.id)),await encode(image)];
              }
            }

          }
        }
      }finally{db.close();}
      await new Promise(resolve=>setTimeout(resolve,0));
    }
  }
  async function fingerprint(value){
    const bytes=new TextEncoder().encode(JSON.stringify(value));
    const hash=await crypto.subtle.digest('SHA-256',bytes);
    return [...new Uint8Array(hash)].map(v=>v.toString(16).padStart(2,'0')).join('');
  }
  async function apply(key, encoded) {
    if (key.startsWith('local/')) {
      const name = decodeURIComponent(key.slice(6));
      if (!localAllowed(name)) throw Error('Unbekannte Browsereinstellung.');
      const old = localStorage.getItem(name);
      if (encoded == null) localStorage.removeItem(name); else localStorage.setItem(name, encoded);
      root.dispatchEvent(new StorageEvent('storage', {key:name,oldValue:old,newValue:encoded,storageArea:localStorage}));
      return;
    }
    const [, name, store, rawKey] = key.split('/'), identity = JSON.parse(decodeURIComponent(rawKey));
    if (!databases[name]?.includes(store)) throw Error('Unbekannter Browserbereich.');
    let db = await open(name);
    // Domain stores know their schema and recovery rules; create through them.
    if (!db && name === 'adulthideout.livecam.studio' && root.LiveCamStore) {
      const instance = new root.LiveCamStore();
      await instance.open(root.LiveCamDomain.initial({})); instance.close(); db = await open(name);
    }
    if (!db && name === 'adulthideout.multitube' && root.MultiTubeStore) {
      const instance = new root.MultiTubeStore();
      await instance.open(root.MultiTubeDomain.initial()); instance.close?.(); instance.db?.close(); db = await open(name);
    }
    if (!db && name === 'adultclient-offline-posters') {
      db = await new Promise((resolve,reject) => {const r=indexedDB.open(name,1);r.onupgradeneeded=()=>{const s=r.result.createObjectStore('posters',{keyPath:'key'});s.createIndex('at','at');};r.onsuccess=()=>resolve(r.result);r.onerror=()=>reject(r.error);});
    }
    if (!db) throw Error('Browserspeicher muss zuerst einmal geöffnet werden.');
    try {
      await new Promise((resolve,reject) => {
        const tx=db.transaction(['media','parts'].includes(store)?['media','parts']:store,'readwrite'), object=tx.objectStore(store), read=object.get(identity);
        let next=decode(encoded), failure;
        read.onsuccess=()=>{
          try {
            if (store==='state' && next) {
              const domain=name==='adulthideout.livecam.studio'?root.LiveCamDomain:root.MultiTubeDomain;
              if (!domain) throw Error('Speichermodul ist noch nicht geladen.');
              next=domain.recover?domain.recover(next):next;
              domain.validate(next);
              next.revision=(read.result?.revision||0)+1;
            }
            const save=()=>{
              if(next==null)object.delete(identity);
              else if(object.keyPath)object.put(next);
              else object.put(next,identity);
            };
            if(store==='media'&&next){
              if(read.result?.blob)next.blob=read.result.blob;
              const count=tx.objectStore('parts').index('capture').count(next.id);
              count.onsuccess=()=>{next.localUnavailable=count.result<(next.parts||1);save();};
            }else if(store==='parts'&&next){
              save();
              const parent=tx.objectStore('media').get(next.capture);
              parent.onsuccess=()=>{if(parent.result){const count=tx.objectStore('parts').index('capture').count(next.capture);count.onsuccess=()=>{parent.result.localUnavailable=count.result<(parent.result.parts||1);tx.objectStore('media').put(parent.result);};}};
            }else save();
          } catch(error) {failure=error;tx.abort();}
        };
        tx.oncomplete=()=>{const channel=new BroadcastChannel(name);channel.postMessage(store==='state'?{revision:next?.revision}:{media:true});channel.close();resolve();};
        tx.onabort=tx.onerror=()=>reject(failure||tx.error||Error('Import abgebrochen.'));
      });
    } finally {db.close();}
  }
  function tick() {
    if (!browserPass) browserPass=exchangeBrowserData().finally(()=>{browserPass=null;});
    return browserPass;
  }
  async function exchangeBrowserData() {
    try {
      const seen=new Set(),next=new Map(previous),deleted=[];
      const batchId=crypto.randomUUID();
      let result,batch={},size=0;
      async function send(remove=[],final=false){
        const reply=await request({op:'browser',entries:batch,deleted:remove,active:playing(),batch:batchId,final});
        void refreshFavorites(reply.uiChangedAt);
        if(reply.busy)return false;
        result=reply;
        batch={};size=0;return true;
      }
      for await(const [key,value] of collect()){
        seen.add(key);
        if(value===undefined)continue;
        const signature=await fingerprint(value);
        if(previous.get(key)===signature)continue;
        const bytes=JSON.stringify({[key]:value}).length;
        if(size&&size+bytes>8*1024*1024&&!await send())return false;
        batch[key]=value;size+=bytes;next.set(key,signature);
      }
      for(const key of previous.keys())if(!seen.has(key)){deleted.push(key);next.delete(key);}
      if(!await send(deleted,true))return false;
      previous=next;
      while (!playing()) {
        if(result.uiChangedAt && result.uiChangedAt>lastUIChange){const studio=root.SettingsStudio?.instance;if(studio&&!studio.dirty&&!studio.saving){await studio.reloadSaved();lastUIChange=result.uiChangedAt;}}
        const acknowledged={};
        for (const [key,value] of Object.entries(result.pending||{})) {
          await apply(key,value); acknowledged[key]=value;
          if(value==null)previous.delete(key);else previous.set(key,await fingerprint(value));
        }
        if (Object.keys(acknowledged).length) await request({op:'ack',entries:acknowledged});
        if(!result.more)break;
        result=await request({op:'browser'});
        if(result.busy)return false;
      }
      root.AdultClientSync.lastError='';
      return true;
    } catch(error) {
      root.AdultClientSync.lastError=error.message;
      throw error;
    }
  }
  const element=(tag,text)=>{const n=document.createElement(tag);if(text)n.textContent=text;return n;};
  async function mount(host) {
    if (host.dataset.syncMounted) return;
    host.dataset.syncMounted='1';
    const section=element('section');
    section.className='ds-section ac-sync';
    const status=element('p','Verbindung wird geprüft …');
    status.setAttribute('role','status');
    const meter=element('div');
    meter.className='ac-sync-meter';
    meter.hidden=true;
    const bar=element('progress');
    bar.setAttribute('aria-label','Fortschritt der Synchronisierung');
    const progressText=element('p');
    meter.append(bar,progressText);
    const lastCheck=element('p');
    const lastTransfer=element('p');
    const personalReady=element('p','Favoriten, Gruppen und gespeicherte Zugänge sind bereits verfügbar. Weitere Daten werden abgeglichen.');
    personalReady.hidden=true;
    const error=element('p');
    error.setAttribute('role','alert');
    const connected=element('div');
    const setup=element('section');
    connected.hidden=setup.hidden=true;
    const result=element('div');
    const file=element('input');
    file.type='file';
    file.accept='.adultclient-link,application/json';
    const fileLabel=element('label','Einrichtungsdatei auswählen');
    fileLabel.append(file);
    const chooseFile=element('div');
    chooseFile.append(element('p','Schon einen PC verbunden? Wähle die Einrichtungsdatei von dort.'),fileLabel);

    function password(label) {
      const input=element('input');
      input.type='password';
      input.autocomplete='off';
      input.placeholder=label;
      input.setAttribute('aria-label',label);
      return input;
    }
    const token=password('GitHub-Zugangsschlüssel');
    const key=password('Gemeinsamer Übertragungsschlüssel');
    const manual=element('details');
    const manualKey=element('details');
    const form=element('form');
    const submit=element('button','Mit diesem GitHub-Zugang verbinden');
    submit.type='submit';
    const tokenLink=element('a','Zugang auf GitHub erstellen');
    tokenLink.href='https://github.com/settings/personal-access-tokens/new?name=AdultClient-Daten&target_name=Emberhost92&contents=write';
    tokenLink.target='_blank';
    tokenLink.rel='noopener noreferrer';
    manualKey.append(element('summary','Schlüssel aus einer älteren Version eingeben'),key);
    form.append(element('p','Wähle auf GitHub nur „AdultClient-Daten“ aus und füge den erstellten Zugang hier ein.'),tokenLink,token,submit,manualKey);
    manual.append(element('summary','GitHub-Zugang eingeben'),form);

    let state, editing=false, connecting=false, actionError='', preparing=false, followBrowser=false, refreshSequence=0;
    const locale=()=>root.AppI18n?.locale();
    const translate=text=>(root.AppI18n?.language==='en'&&manualLabels[text])||root.AppI18n?.t(text)||text;
    const number=value=>value.toLocaleString(locale(),{maximumFractionDigits:1});
    function size(bytes) {
      if(bytes>=1e9)return number(bytes/1e9)+' GB';
      if(bytes>=1e6)return number(bytes/1e6)+' MB';
      return number(bytes/1e3)+' KB';
    }
    function writeText(node,text) {
      if((root.AppI18n?.original(node)??node.textContent)!==text)node.textContent=text;
    }
    function renderProgress() {
      const active=state?.running ? state.activity : null;
      const waitingForBrowser=followBrowser&&state?.connected&&!state.running&&state.browserPending>0;
      const browserBusy=!active&&waitingForBrowser&&!playing();
      let phase=state?.phase||'Verbindung wird geprüft …';
      if(connecting)phase='Verbindung mit GitHub herstellen';
      else if(!state?.connected)phase='Dieser PC ist noch nicht verbunden';
      else if(state.canceling)phase='Abgleich wird angehalten';
      else if(preparing)phase='Browserdaten vorbereiten';
      else if(browserBusy)phase='Browserdaten übernehmen';
      else if(!active&&waitingForBrowser)phase='Browserdaten warten auf eine Wiedergabepause';
      else if(phase==='Aktuell')phase='Aktuell · Nur manueller Abgleich';
      else if(phase==='Bereit')phase='Bereit · Nur manueller Abgleich';
      const conflicts=state?.conflicts||0;
      writeText(status,translate(phase)+(conflicts?' · '+conflicts+' '+translate(conflicts===1?'Konflikt':'Konflikte'):''));

      meter.hidden=!(connecting||preparing||state?.running||browserBusy);
      now.disabled=preparing||!!state?.running;
      cancel.hidden=!state?.running;
      cancel.disabled=!!state?.canceling;
      writeText(cancel,translate('Abgleich anhalten'));
      const details=[];
      if(active?.total>0){
        const unit=active.kind==='download'?'Datenpakete':active.kind==='upload'?'Datenbereiche':'Einträge';
        bar.max=active.total;
        bar.value=active.completed;
        details.push(number(active.completed)+' / '+number(active.total)+' '+translate(unit),state.progress+' %');
      }else{
        bar.removeAttribute('value');
        if(active?.kind==='scan'&&active.completed)details.push(number(active.completed)+' '+translate('Einträge geprüft'));
      }
      if(active?.bytes>0)details.push(size(active.bytes)+' '+translate(active.kind==='upload'?'hochgeladen':'heruntergeladen'));
      writeText(progressText,details.join(' · '));
      progressText.hidden=!details.length;

      lastCheck.hidden=!state?.lastSuccess;
      if(state?.lastSuccess)writeText(lastCheck,translate('Letzter erfolgreicher Abgleich')+': '+new Date(state.lastSuccess*1000).toLocaleString(locale()));
      lastTransfer.hidden=!state?.lastTransfer;
      personalReady.hidden=!(state?.connected&&state.personalReady&&!state.lastSuccess);
      if(state?.lastTransfer){
        const transfer=state.lastTransfer;
        const summary=[translate('Letzte Datenübertragung')+': '+new Date(transfer.at*1000).toLocaleString(locale())];
        if(transfer.downloaded)summary.push(size(transfer.downloaded)+' '+translate('heruntergeladen'));
        if(transfer.uploaded)summary.push(size(transfer.uploaded)+' '+translate('hochgeladen'));
        writeText(lastTransfer,summary.join(' · '));
      }
    }
    async function refresh() {
      const sequence=++refreshSequence;
      const next=await request();
      if(sequence!==refreshSequence)return;
      state=next;
      void refreshFavorites(state.uiChangedAt);
      renderProgress();
      error.textContent=actionError||state.error||root.AdultClientSync.lastError||'';
      connected.hidden=!state.connected;
      setup.hidden=state.connected&&!editing;
      chooseFile.hidden=state.connected;
      manualKey.hidden=state.connected;
    }

    async function finishBrowser() {
      if(!followBrowser || state?.running || playing())return;
      if(state?.browserPending && !await tick())return;
      followBrowser=false;
      await refresh();
    }

    async function perform(action) {
      actionError=error.textContent='';
      try { await action(); await refresh(); }
      catch(failure) { renderProgress(); actionError=error.textContent=failure.message; }
    }
    function button(label,action) {
      const control=element('button',label);
      control.type='button';
      control.onclick=async()=>{
        control.disabled=true;
        try { await perform(action); }
        finally { control.disabled=false; renderProgress(); }
      };
      return control;
    }
    async function connect(useSaved) {
      if(connecting)return;
      connecting=true;
      renderProgress();
      saved.disabled=submit.disabled=true;
      try {
        const selected=file.files[0];
        let setupFile=null;
        if(selected&&!state?.connected){
          if(selected.size>4096)throw Error('Diese Datei ist keine AdultClient-Einrichtungsdatei.');
          try { setupFile=JSON.parse(await selected.text()); }
          catch { throw Error('Diese Datei ist keine AdultClient-Einrichtungsdatei.'); }
          if(!setupFile || typeof setupFile!=='object' || Array.isArray(setupFile))throw Error('Diese Datei ist keine AdultClient-Einrichtungsdatei.');
        }
        try {
          state=await request({op:useSaved?'connect-saved':'connect',token:useSaved?undefined:token.value.trim(),
            key:key.value.trim()||null,setup:setupFile});
        } catch(failure) {
          if(useSaved)manual.open=true;
          throw failure;
        }
        file.value=token.value=key.value='';
        editing=false;
        manual.open=manualKey.open=false;
      } finally {
        connecting=false;
        saved.disabled=submit.disabled=false;
      }
    }
    const saved=button('Gespeicherten GitHub-Zugang verwenden',()=>connect(true));
    form.onsubmit=event=>{event.preventDefault();void perform(()=>connect(false));};
    setup.append(chooseFile,saved,manual);

    const download=button('Einrichtungsdatei für PC 2 speichern',async()=>{
      const {setup}=await request({op:'setup-file'});
      const url=URL.createObjectURL(new Blob([JSON.stringify(setup)],{type:'application/json'}));
      const link=element('a');
      link.href=url;
      link.download='AdultClient-PC-2.adultclient-link';
      link.hidden=true;
      section.append(link);
      link.click();
      link.remove();
      setTimeout(()=>URL.revokeObjectURL(url),10000);
    });
    download.classList.add('primary');
    const cancel=button('Abgleich anhalten',()=>request({op:'cancel'}));
    const now=button('Jetzt abgleichen',async()=>{
      preparing=true;
      renderProgress();
      try {
        if(!await tick())throw Error('Auf diesem PC läuft bereits ein Abgleich.');
        state=await request({op:'now'});
        followBrowser=true;
      } finally {
        preparing=false;
        renderProgress();
      }
      while(state.running){
        await new Promise(resolve=>setTimeout(resolve,1200));
        await refresh();
      }
      await finishBrowser();
    });
    const options=element('details');
    const controls=element('div');
    controls.className='row';
    controls.append(
      button('GitHub-Zugang erneuern',()=>{editing=true;setup.hidden=false;manual.open=true;token.focus();}),
      button('Konflikte ansehen',async()=>{
        const {items}=await request({op:'conflicts'});
        result.replaceChildren();
        for(const item of items){
          const row=element('div');
          row.append(element('p','Abweichende Änderungen: '+item.area),
            button('Erste Variante behalten',()=>request({op:'resolve',id:item.id,choice:'local'})),
            button('Zweite Variante übernehmen',()=>request({op:'resolve',id:item.id,choice:'remote'})));
          result.append(row);
        }
        if(!items.length)result.textContent='Keine Konflikte vorhanden.';
      }),
      button('Videoeinträge ansehen',async()=>{
        const {items}=await request({op:'downloads'});
        result.replaceChildren(...items.map(item=>element('p',(item.title||item.label||'Video')+' · '+(item.status||'Gespeichert')+' · Videodatei auf dem ursprünglichen PC')));
        if(!items.length)result.textContent='Noch keine Videoeinträge abgeglichen.';
      }),
      button('Verbindung trennen',async()=>{await request({op:'disconnect'});editing=false;result.replaceChildren();}));
    const repository=element('a','Privates Datenrepository öffnen');
    repository.href='https://github.com/Emberhost92/AdultClient-Daten';
    repository.target='_blank';
    repository.rel='noopener noreferrer';
    options.append(element('summary','Weitere Optionen'),controls,result,repository);
    const actions=element('div');
    actions.className='row';
    actions.append(download,now,cancel);
    connected.append(actions,element('p','Nimm die Datei privat mit und wähle sie auf PC 2 unter Einstellungen → Synchronisierung.'),options);
    section.append(element('h3','Private GitHub-Synchronisierung'),status,meter,personalReady,lastCheck,lastTransfer,error,connected,setup);
    host.append(section);
    await refresh();
    async function poll() {
      if(!host.isConnected)return;
      const visible=!document.hidden&&!host.closest('[hidden], .hidden');
      if(visible){
        try { await refresh(); await finishBrowser(); }
        catch {
          meter.hidden=true;
          writeText(status,'Abgleichstatus nicht erreichbar');
          writeText(error,'Der aktuelle Stand konnte nicht gelesen werden.');
        }
      }
      setTimeout(poll,visible&&!meter.hidden?1200:5000);
    }
    setTimeout(poll,meter.hidden?5000:1200);
  }
  root.AdultClientSync={mount,tick,lastError:'',encode,decode,localAllowed};
})(globalThis);
