/* App-origin bridge and settings. Video blobs and recording parts stay local. */
(function (root) {
  'use strict';
  const databases = {
    'adulthideout.livecam.studio': ['state', 'media', 'cache', 'parts'],
    'adulthideout.multitube': ['state'],
    'adultclient-offline-posters': ['posters'],
  };
  const localAllowed = key => /^(ah-|ac-|adultclient\.)/.test(key) && !/^(ah-settings-draft$|ah-cam-fav-imported$|ah-cam-origin:)|(-lease|-heartbeat|-owner|-instance|-restart)$/.test(key);
  let lastUIChange = 0, mediaDirty = true;
  let running = false, previous = new Map(), pendingTimer, enabled = false;
  const request = async body => {
    const response = await fetch('/api/github-sync', body ? {
      method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body),
    } : {});
    const value = await response.json();
    if (!value.ok) throw Error(value.error || 'Abgleich nicht erreichbar.');
    return value;
  };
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
          if(['media','posters'].includes(store)&&(!mediaDirty||playing())){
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
  async function tick() {
    if (running || document.hidden || !enabled) return;
    running=true;
    try {
      const seen=new Set(),next=new Map(previous),deleted=[];
      const batchId=crypto.randomUUID();
      let result={pending:{}},batch={},size=0;
      async function send(remove=[],final=false){
        const reply=await request({op:'browser',entries:batch,deleted:remove,active:playing(),batch:batchId,final});
        if(reply.busy){setTimeout(tick,5000);return false;}
        Object.assign(result.pending,reply.pending);result.uiChangedAt=reply.uiChangedAt;result.more=reply.more;
        batch={};size=0;return true;
      }
      for await(const [key,value] of collect()){
        seen.add(key);
        if(value===undefined)continue;
        const signature=await fingerprint(value);
        if(previous.get(key)===signature)continue;
        const bytes=JSON.stringify({[key]:value}).length;
        if(size&&size+bytes>8*1024*1024&&!await send())return;
        batch[key]=value;size+=bytes;next.set(key,signature);
      }
      for(const key of previous.keys())if(!seen.has(key)){deleted.push(key);next.delete(key);}
      if(!await send(deleted,true))return;
      previous=next;
      if(!playing())mediaDirty=false;
      if (!playing()) {
        if(result.uiChangedAt && result.uiChangedAt>lastUIChange){const studio=root.SettingsStudio?.instance;if(studio&&!studio.dirty&&!studio.saving){await studio.reloadSaved();lastUIChange=result.uiChangedAt;}}
        const acknowledged={};
        for (const [key,value] of Object.entries(result.pending||{})) {
          await apply(key,value); acknowledged[key]=value;
          if(value==null)previous.delete(key);else previous.set(key,await fingerprint(value));
        }
        if (Object.keys(acknowledged).length) await request({op:'ack',entries:acknowledged});
        if(result.more)setTimeout(tick,1000);
      }
      root.AdultClientSync.lastError='';
    } catch(error) {root.AdultClientSync.lastError=error.message;}
    finally {running=false;}
  }
  const element=(tag,text)=>{const n=document.createElement(tag);if(text)n.textContent=text;return n;};
  async function mount(host) {
    if (host.dataset.syncMounted) return;
    host.dataset.syncMounted='1';
    const section=element('section'), title=element('h3','Private GitHub-Synchronisierung'),
      info=element('p','Favoriten, Einstellungen, Bilder und Anbieterzugänge zwischen deinen PCs abgleichen. Videos und Aufnahmen bleiben auf dem jeweiligen PC.'),
      status=element('p','Verbindung wird geprüft …'), error=element('p'), actions=element('div'),
      token=element('input'),key=element('input'),form=element('form'),keybox=element('textarea');
    section.className='ds-section';error.setAttribute('role','alert');status.setAttribute('role','status');
    token.type='password';token.autocomplete='off';token.placeholder='GitHub-Token mit Schreibzugriff auf AdultClient-Daten';token.setAttribute('aria-label','GitHub-Zugangsschlüssel');
    key.type='password';key.autocomplete='off';key.placeholder='Auf PC 2: Übertragungsschlüssel vom ersten PC';key.setAttribute('aria-label','Gemeinsamer Übertragungsschlüssel');
    keybox.hidden=true;keybox.readOnly=true;keybox.setAttribute('aria-label','Übertragungsschlüssel für den zweiten PC');
    const button=(text,action)=>{const b=element('button',text);b.type='button';b.onclick=async()=>{b.disabled=true;error.textContent='';try{await action();await refresh();}catch(e){error.textContent=e.message;}finally{b.disabled=false;}};return b;};
    let state,editing=false;
    async function refresh() {
      state=await request();enabled=state.connected;
      status.textContent=(state.connected?(state.paused?'Pausiert':state.phase):'Noch nicht verbunden')+(state.progress>0?' · '+state.progress+' %':'')+
        (state.lastSuccess?' · Letzter Abgleich: '+new Date(state.lastSuccess*1000).toLocaleString():'')+
        (state.browserPending?' · Browserdaten warten auf eine Wiedergabepause':'')+
        (state.conflicts?' · '+state.conflicts+' Konflikte':'');
      error.textContent=state.error||root.AdultClientSync.lastError||'';
      form.hidden=state.connected&&!editing;actions.hidden=!state.connected;
    }
    form.append(token,key);const connect=element('button','Verbinden');connect.type='submit';form.append(connect);
    form.onsubmit=async event=>{event.preventDefault();connect.disabled=true;try{enabled=true;await tick();await request({op:'connect',token:token.value.trim(),key:key.value.trim()||null});token.value='';key.value='';editing=false;enabled=true;await tick();await refresh();}catch(e){error.textContent=e.message;}finally{connect.disabled=false;}};
    actions.append(button('GitHub-Zugang erneuern',()=>{editing=true;form.hidden=false;token.focus();}),button('Jetzt abgleichen',async()=>{await tick();await request({op:'now'});}),
      button('Pause / Fortsetzen',()=>request({op:'pause',paused:!state?.paused})),
      button('Schlüssel für PC 2 anzeigen',async()=>{const r=await request({op:'key'});keybox.value=r.key;keybox.hidden=false;keybox.select();}),
      button('Schlüssel ausblenden',()=>{keybox.value='';keybox.hidden=true;}),
      button('Konflikte ansehen',async()=>{const r=await request({op:'conflicts'});const box=element('div');for(const item of r.items){const row=element('p','Abweichende Änderungen ('+item.area+') ');row.append(button('Erste Variante behalten',()=>request({op:'resolve',id:item.id,choice:'local'})),button('Zweite Variante übernehmen',()=>request({op:'resolve',id:item.id,choice:'remote'})));box.append(row);}if(!r.items.length)box.textContent='Keine Konflikte vorhanden.';section.append(box);}),
      button('Videoeinträge anderer PCs ansehen',async()=>{const r=await request({op:'downloads'});const box=element('div');for(const item of r.items){box.append(element('p',(item.title||item.label||'Video')+' · '+(item.status||'Gespeichert')+' · Videodatei bleibt auf dem ursprünglichen PC'));}if(!r.items.length)box.textContent='Noch keine Videoeinträge abgeglichen.';section.append(box);}),
      button('Verbindung trennen',()=>request({op:'disconnect'})));
    const link=element('a','Privates Datenrepository öffnen');link.href='https://github.com/'+ 'Emberhost92/AdultClient-Daten';link.target='_blank';link.rel='noopener noreferrer';
    section.append(title,info,status,error,form,actions,keybox,link);host.append(section);
    await refresh();
    const poll=()=>{if(host.isConnected){if(!document.hidden&&!host.hidden)refresh().catch(e=>{error.textContent=e.message;});setTimeout(poll,5000);}};setTimeout(poll,5000);
  }
  root.AdultClientSync={mount,tick,lastError:'',encode,decode,localAllowed};
  request().then(s=>{enabled=s.connected;if(enabled)tick();}).catch(()=>{});
  setInterval(tick,30000);
  setInterval(()=>{mediaDirty=true;},300000);
  root.addEventListener('adultclient-media-changed',()=>{mediaDirty=true;});
  root.addEventListener('storage',()=>{clearTimeout(pendingTimer);pendingTimer=setTimeout(tick,3000);});
  document.addEventListener('visibilitychange',()=>{if(!document.hidden)tick();});
})(globalThis);
