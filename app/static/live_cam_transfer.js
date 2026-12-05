(function (root) {
  'use strict';

  const maxBytes = 512 * 1024 * 1024;
  const maxDay = 86_400_000;
  const trim = (value, limit) => typeof value === 'string' ? value.trim().slice(0, limit) : '';
  const amount = (value, max = 1e14) => typeof value === 'number' && Number.isFinite(value) && value >= 0 ? Math.min(value, max) : 0;
  const list = value => Array.isArray(value) ? value : [];
  const date = key => /^\d{4}-\d{2}-\d{2}$/.test(key) && Number.isFinite(Date.parse(key)) && new Date(key+'T00:00:00Z').toISOString().slice(0,10) === key;
  const encoder = new TextEncoder();
  const hash = async value => [...new Uint8Array(await crypto.subtle.digest('SHA-256', encoder.encode(value)))].map(byte=>byte.toString(16).padStart(2,'0')).join('');

  function modelKey(name, known = {}) {
    const raw = typeof name === 'string' ? name.trim() : '';
    if (!/^[a-z0-9_-]{2,40}$/i.test(raw)) return '';
    const key = 'chaturbate:' + raw.toLowerCase();
    return known[key] || key;
  }

  async function organization(config, known) {
    const groups = [];
    const groupIds = new Map();
    const systemGroups=new Set(['library','all','online','fav','favorites','__favorites__']);
    for (const group of list(config?.groups)) {
      const name = trim(group?.name, 80);
      if (!name || group.system || typeof group.id !== 'string' || systemGroups.has(group.id) || groupIds.has(group.id)) continue;
      const id = 'camclient_'+(await hash(group.id)).slice(0,26);
      groupIds.set(group.id,id);
      groups.push({ id,name });
    }
    const models = new Map();
    for (const room of list(config?.rooms)) {
      const id = modelKey(room?.id,known);
      if (!id || room.sourceUrl || models.has(id)) continue;
      const personal = { saved:true };
      if (typeof room.notes==='string' && room.notes.trim()) personal.notes=room.notes.slice(0,10000);
      const tags = [...new Set(list(room.localTags).map(value=>trim(value,40)).filter(Boolean))].slice(0,40);
      if(tags.length)personal.tags=tags;
      if(room.watchlist)personal.bookmarked=true;
      if(room.archived)personal.archived=true;
      if(Number.isInteger(room.rating)&&room.rating>=1&&room.rating<=5)personal.rating=room.rating;
      if(Number.isInteger(room.priority)&&room.priority>=1&&room.priority<=10)personal.priority=room.priority;
      const originalGroups=[...list(room.groups),room.group];
      const memberships=[...new Set(originalGroups.map(key=>groupIds.get(key)).filter(Boolean))];
      const favorite=Boolean(room.favorite || originalGroups.some(key=>['fav','favorites','__favorites__'].includes(key)));
      models.set(id,{site:'chaturbate',name:id.slice(11),personal,favorite,groups:memberships});
    }
    return { format:'AdultClient-Models',version:1,groups,models:[...models.values()] };
  }

  function history(statistics, known) {
    const out={days:{},models:{}};
    const ensure=key=>out.days[key]||={active:0,watch:0,models:{}};
    for(const [key,value] of Object.entries(statistics?.meta?.usageDays||{}))if(date(key))ensure(key).active=amount(value,maxDay);
    for(const row of list(statistics?.dailyRollups))if(row && date(row.day)){
      const target=ensure(row.day);
      target.active=Math.max(target.active,amount(row.durations?.usage,maxDay));
      target.watch=Math.max(target.watch,amount(row.durations?.visit,maxDay*24));
    }
    for(const row of list(statistics?.models)){
      const id=modelKey(row?.id,known);if(!id)continue;
      const total=amount(row.totalMs),sessions=Math.floor(amount(row.sessions,1e9));
      if(total||sessions)out.models[id]={watch:total,sessions,first:amount(row.firstWatchedAt),last:amount(row.lastWatchedAt),longest:amount(row.longestSessionMs,maxDay)};
      for(const [key,value] of Object.entries(row.days||{})){
        const watch=amount(value,maxDay);
        if(date(key)&&watch)(ensure(key).models[id]||={watch:0,sessions:[]}).watch=watch;
      }
    }
    for(const event of list(statistics?.events)){
      if(event?.type!=='visit')continue;
      const id=modelKey(event.id,known),start=amount(event.at),elapsed=amount(event.durationMs,maxDay);
      if(!id||!start||!elapsed||start>Date.now()+maxDay)continue;
      const day=root.LiveCamAnalytics.dayKey(start),entry=ensure(day).models[id]||={watch:0,sessions:[]};
      entry.sessions.push([start,elapsed]);
    }
    for(const day of Object.values(out.days))for(const model of Object.values(day.models)){
      model.sessions=[...new Map(model.sessions.map(session=>[session.join(':'),session])).values()].sort((a,b)=>a[0]-b[0]);
      model.watch=Math.max(model.watch,Math.min(maxDay,model.sessions.reduce((sum,[,ms])=>sum+ms,0)));
    }
    return out;
  }

  function inspect(input) {
    if(!input||typeof input!=='object')throw Error('Keine unterstützte Camclient-Sicherung.');
    if(input.kind==='roomgrid-complete-backup'&&[1,2].includes(input.schema))return {config:input.config,stats:input.statistics?.pseudonymized?null:input.statistics,media:list(input.media?.records)};
    if(input.kind==='roomgrid-suite-backup'&&input.schema===2)return {config:input,media:[]};
    if(input.kind==='roomgrid-statistics'&&[2,3,4].includes(input.schema)&&!input.pseudonymized)return {stats:input,media:[]};
    throw Error('Keine vollständige, selektive oder personenbezogene Camclient-Sicherung erkannt.');
  }

  function mediaDetails(source,known) {
    const id=modelKey(source?.id,known),originalId=trim(source?.mediaId,250);
    const mime=trim(source?.blobType,80).toLowerCase().split(';')[0];
    const format={'image/png':'png','image/webp':'webp','image/jpeg':'jpg','video/mp4':'mp4','video/webm':'webm'}[mime];
    const encoded=source?.blobBase64;
    const bytes=typeof encoded==='string'&&encoded.length%4===0 ? encoded.length/4*3-(encoded.endsWith('==')?2:encoded.endsWith('=')?1:0) : 0;
    if(!id||!originalId||!format||!bytes||source.bytes!==bytes||bytes>maxBytes||!/^[A-Za-z0-9+/]*={0,2}$/.test(encoded))return null;
    if(mime.startsWith('video/')&&(!source.userOwned||source.kind!=='recording'))return null;
    return {model:id,originalId,mime,format,bytes,encoded,created:amount(source.capturedAt),width:amount(source.width,32768),
      height:amount(source.height,32768),custom:source.isCustomCover===true&&mime.startsWith('image/')};
  }

  async function saveMedia(store, source) {
    const {model,originalId,mime,format,bytes,encoded,created,width,height}=source;
    const id='media_camclient_'+(await hash(model+'\n'+originalId)).slice(0,40);
    const previous=await store.get('media',id);
    if(previous){if(source.custom&&!previous.trashedAt)await store.setMediaReference(id,'cover',false,true);return false;}
    const parts=[],base64Chunk=4*262144;
    for(let offset=0,index=0;offset<encoded.length;offset+=base64Chunk,index++){
      const data=Uint8Array.from(atob(encoded.slice(offset,offset+base64Chunk)), character=>character.charCodeAt(0));
      parts.push({id:id+'/'+index,capture:id,part:index,blob:new Blob([data],{type:mime})});
    }
    if(parts.reduce((sum,part)=>sum+part.blob.size,0)!==bytes)throw Error('Die Mediendatei ist beschädigt.');
    const entry={id,model,created,mime,format,width,height,size:bytes,type:mime.startsWith('image/')?'image':'video',
      duration:0,number:1,parts:parts.length,complete:true,source:'camclient-import'};
    const saved=await store.putMedia(entry,parts,true);
    if(source.custom&&saved)await store.setMediaReference(id,'cover',false,true);
    return saved;
  }

  function mount(owner) {
    const {dialog,body}=owner.dialog('Camclient-Sicherung importieren');
    const status=document.createElement('p');status.setAttribute('role','status');
    const input=document.createElement('input');input.type='file';input.accept='.json,application/json';input.setAttribute('aria-label','Camclient-Sicherung auswählen');
    const confirm=document.createElement('button');confirm.type='button';confirm.disabled=true;confirm.textContent='Geprüfte Daten lokal übernehmen';
    let prepared, revision=0, busy=false;
    input.onchange=owner.command(async()=>{
      const current=++revision;
      confirm.disabled=true;prepared=null;
      const file=input.files[0];if(!file)return;
      if(file.size>maxBytes)throw Error('Die Sicherung überschreitet das Camclient-Formatlimit von 512 MiB.');
      status.textContent='Sicherung wird lokal gelesen …';
      const source=inspect(JSON.parse(await file.text()));
      const canonical=await owner.ctx.modelsPost({op:'camclient-model-map'});
      if(!canonical.ok)throw Error(canonical.error);
      const known=canonical.identities;
      const document=await organization(source.config,known);
      const usage=history(source.stats,known);
      const media=source.media.map(record=>mediaDetails(record,known)).filter(Boolean);
      const preview=document.models.length||document.groups.length ? await owner.ctx.modelsPost({op:'import-preview',document}) : null;
      if(preview&&!preview.ok)throw Error(preview.error);
      if(current!==revision||!dialog.isConnected)return;
      prepared={document,usage,media,trends:source.stats?.trendHistory,known,preview};
      status.textContent=(preview?.count||0)+' Models in der Organisation · '+(preview?.newGroups||0)+' neue Gruppen · '+(preview?.conflicts||0)+' vorhandene persönliche Daten · '+Object.keys(usage.days).length+' Tage · '+media.length+' Medien'+(source.media.length!==media.length?' · '+(source.media.length-media.length)+' ungültige Medien übersprungen':'')+'.';
      confirm.disabled=false;
    });
    confirm.onclick=owner.command(async()=>{
      owner.assertWritable();if(busy||!prepared)return;
      busy=true;input.disabled=confirm.disabled=true;
      try{
        const {document,usage,media,trends,known,preview}=prepared;
        if(preview){
          const current=await owner.ctx.modelsPost({op:'import-preview',document});
          if(!current.ok)throw Error(current.error);
          const merged=await owner.ctx.modelsPost({op:'import-commit',preview:current.preview});
          if(!merged.ok)throw Error(merged.error);
        }
        if(Object.keys(usage.days).length||Object.keys(usage.models).length){
          const A=root.LiveCamAnalytics, before=await owner.store.get('cache',A.KEY);
          await owner.store.put('cache',before,'usage-before-import');
          A.recorder.data=await owner.store.updateCache(A.KEY, data=>({...data,camclient:A.mergeCamclient(data?.camclient,usage)}));
        }
        if(trends)await root.LiveCamTrends.importArchive(owner.store,trends,known);
        let saved=0,skipped=0;
        for(const [index,entry] of media.entries()){
          owner.assertWritable();
          status.textContent='Lokale Medien · '+(index+1)+' / '+media.length;
          if(await saveMedia(owner.store,entry))saved++;else skipped++;
        }
        status.textContent='Übernahme abgeschlossen · '+saved+' Medien ergänzt · '+skipped+' bereits vorhanden.';
        prepared=null;input.value='';
        owner.notify('Camclient-Daten lokal ergänzt.');
      }finally{busy=false;input.disabled=false;confirm.disabled=!prepared;}
    });
    dialog.addEventListener('cancel',event=>{if(busy)event.preventDefault();});
    const intro=document.createElement('p');intro.textContent='Übernimmt Organisation, Sehzeit und lokale Medien nach der Vorschau. Vorhandene persönliche Angaben haben Vorrang. Zugangsdaten sind kein Bestandteil der Übernahme.';
    body.append(intro,input,status,confirm);
  }

  root.LiveCamTransfer={mount};
  if(typeof module==='object'&&module.exports)module.exports={inspect,organization,history,mediaDetails,modelKey};
})(globalThis);
