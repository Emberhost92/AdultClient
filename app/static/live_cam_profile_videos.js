(function (root) {
  'use strict';

  const indexKey = 'cam-profile-video-catalog';
  const maxBytes = 24 * 1024 * 1024;
  const playerHosts = new Set(['camwhores.tv','leakgallery.com','pornhub.com','xvideos.com','de.xvideos.com','hotleak.vip','leakedzone.com']);
  let active;
  const string = (value, limit = 160) => typeof value === 'string' ? value.trim().slice(0, limit) : '';
  const textList = values => Array.isArray(values) ? values.slice(0, 40).map(value => string(value, 80)).filter(Boolean) : [];

  function sourceURL(value) {
    try {
      const url = new URL(string(value, 2000));
      if (url.protocol==='https:' && !url.username && !url.password && url.hostname.includes('.') &&
          !/^[\d.]+$/.test(url.hostname) && !/\.(?:local|localhost|test|invalid)$/i.test(url.hostname)) return url.href;
    } catch { /* Invalid imported links are omitted. */ }
    return '';
  }

  function durationSeconds(text) {
    if (/^\d{1,3}(?::\d{2}){1,2}$/.test(text)) return text.split(':').reduce((seconds, value) => seconds*60+Number(value), 0);
    const units = [...text.matchAll(/(\d+)\s*(h(?:ours?)?|m(?:in(?:utes?)?)?|s(?:ec(?:onds?)?)?)\b/gi)];
    return units.length ? units.reduce((seconds, [,value,unit]) => seconds+Number(value)*({h:3600,m:60,s:1}[unit[0].toLowerCase()]), 0) : null;
  }

  function viewCount(value) {
    if (Number.isSafeInteger(value) && value>=0) return value;
    const match = /^([\d.,]+)\s*([kmb])?$/i.exec(string(value));
    if (!match) return null;
    if (!match[2]) return Number(match[1].replace(/[,.]/g, ''));
    return Math.round(Number(match[1].replace(',', '.')) * ({k:1e3,m:1e6,b:1e9}[match[2].toLowerCase()]));
  }

  function parseCatalog(raw) {
    const literal = /^\s*const CAMCLIENT_REVIEWED_PROFILE_VIDEOS = (\{[^\r\n]*\});\s*$/m.exec(raw)?.[1];
    const source = JSON.parse(literal || raw);
    if (!source || typeof source!=='object' || Array.isArray(source)) throw Error('Das Dateiformat für den Videokatalog ist ungültig.');
    const index = {};
    for (const [name, entries] of Object.entries(source)) {
      const id = root.LiveCamDomain.key({site:'chaturbate',name:name.toLowerCase()});
      if (!id || !Array.isArray(entries)) continue;
      const unique = new Map((index[id] || []).map(row => [row.url,row]));
      for (const record of entries) {
        if (!record || typeof record!=='object') continue;
        const url=sourceURL(record.link),title=string(record.title,320),site=string(record.service,60);
        if (!url || !title || !site) continue;
        const duration=string(record.duration,40),views=viewCount(record.views);
        const date=string(record.uploadDate,40);
        unique.set(url,{url,title,site,file:sourceURL(record.file),duration,seconds:durationSeconds(duration),views:Number.isFinite(views)?views:null,
          date:/^\d{4}-\d{2}-\d{2}(?:$|T)/.test(date)&&Number.isFinite(Date.parse(date))?date.slice(0,10):'',
          listedDate:string(record.date,40),uploader:string(record.uploader),description:string(record.description,2500),
          cast:textList(record.cast),tags:textList(record.tags),categories:textList(record.categories),resolutions:textList(record.resolutions),
          rating:string(record.rating,40),fps:Number.isFinite(record.fps)&&record.fps>0?record.fps:null});
      }
      if (unique.size) index[id]=[...unique.values()];
    }
    if (!Object.keys(index).length) throw Error('Die Datei enthält keine gültigen Videos.');
    return index;
  }

  function element(tag, label, attrs={}) {
    const node=document.createElement(tag);
    if(label)node.textContent=label;
    for(const [key,value] of Object.entries(attrs))node.setAttribute(key,value);
    return node;
  }

  function filter(label, options) {
    const node=element('select','',{'aria-label':label});
    for(const [value,title] of options)node.append(element('option',title,{value}));
    return node;
  }

  const collator = new Intl.Collator('de',{sensitivity:'base',numeric:true});
  const normalize = value => String(value).normalize('NFD').replace(/\p{M}/gu,'').toLowerCase();

  function hasPlayer(record) {
    const url=sourceURL(record.url);
    return url && playerHosts.has(new URL(url).hostname.replace(/^www\./,''));
  }

  function stop() {
    if(!active)return;
    const state=active;active=null;
    state.controller.abort();state.hls?.destroy();
    state.video.pause();state.video.removeAttribute('src');state.video.load();
    state.panel.remove();state.open.setAttribute('aria-expanded','false');
  }

  async function play(owner, record, card, open) {
    if(active?.card===card){stop();return;}
    stop();
    const controller=new AbortController(),panel=element('section','',{class:'cam-profile-video-player'});
    const video=element('video','',{controls:'',playsinline:'',crossorigin:'anonymous',preload:'metadata','aria-label':record.title});
    const status=element('p','Öffentliche Videoquelle wird geprüft …',{role:'status'});
    const quality=filter('Videoqualität',[['-1','Automatische Qualität']]);quality.hidden=true;
    const close=element('button','Player schließen',{type:'button'});close.onclick=()=>{stop();open.focus();};
    const state={controller,panel,video,card,open,hls:null};active=state;
    panel.append(status,video,quality,close);card.append(panel);open.setAttribute('aria-expanded','true');
    video.hidden=true;
    const failure=message=>{status.textContent=message+' Der Anbieterlink bleibt verfügbar.';video.hidden=true;quality.hidden=true;state.hls?.destroy();state.hls=null;video.removeAttribute('src');};
    video.onerror=()=>{if(active===state&&!video.hidden)failure('Die Quelle konnte nicht abgespielt werden.');};
    video.onplaying=()=>{status.textContent='';};
    try{
      const result=await owner.ctx.modelsPost({op:'resolve-profile-video',url:record.url,file:record.file},controller.signal);
      if(active!==state||!card.isConnected)return;
      if(!result.ok)throw Error(result.error);
      if(!result.source)throw Error('Für dieses Video ist keine öffentliche Direktquelle verfügbar.');
      const src=owner.ctx.profileVideoURL(result.source);
      if(result.source.kind==='hls'&&!video.canPlayType('application/vnd.apple.mpegurl')){
        await owner.ctx.ensureHls();if(active!==state||!card.isConnected)return;
        if(!root.Hls?.isSupported())throw Error('Dieser Browser unterstützt die Wiedergabeliste nicht.');
        const hls=new root.Hls();state.hls=hls;
        hls.on(root.Hls.Events.ERROR,(_,error)=>{if(error.fatal&&active===state)failure('Die Wiedergabeliste ist nicht erreichbar.');});
        hls.on(root.Hls.Events.MANIFEST_PARSED,()=>{
          if(active!==state)return;
          hls.levels.forEach((level,index)=>quality.append(element('option',level.height?level.height+'p':Math.round(level.bitrate/1000)+' kbit/s',{value:index})));
          quality.hidden=hls.levels.length<2;quality.onchange=()=>{hls.currentLevel=Number(quality.value);};
          video.play().catch(()=>{});
        });
        hls.loadSource(src);hls.attachMedia(video);
      }else{video.src=src;video.play().catch(()=>{});}
      video.hidden=false;status.textContent='';
    }catch(error){if(active===state&&!controller.signal.aborted)failure(error.message);}
  }

  async function render(owner, container, row) {
    const identity=row.site+':'+row.name.toLowerCase();
    const index=await owner.store.get('cache',indexKey)||{};
    if (!container.isConnected) return;
    const records=index[identity]||[];
    const toolbar=element('div','',{class:'row'});
    const search=element('input','',{type:'search',placeholder:'Videos suchen','aria-label':'Videos suchen'});
    const site=filter('Anbieter',[['','Alle Anbieter'],...[...new Set(records.map(video=>video.site))].sort().map(v=>[v,v])]);
    const length=filter('Videolänge',[['','Alle Längen'],['short','Unter 5 Min.'],['medium','5 bis 20 Min.'],['long','Über 20 Min.']]);
    const sort=filter('Videos sortieren',[['date','Upload-Datum'],['views','Aufrufe'],['seconds','Dauer'],['site','Anbieter'],['title','Titel']]);
    const count=element('p','',{role:'status',class:'muted'});
    const results=element('div','',{class:'cam-profile-video-results'});
    const more=element('button','Weitere Videos',{type:'button'});
    let displayed=24;
    function show() {
      stop();
      const query=normalize(search.value.trim());
      const rows=records.filter(video=>{
        if(site.value && video.site!==site.value)return false;
        const secs=video.seconds;
        if(length.value && (secs===null || (length.value==='short'?secs>=300:length.value==='medium'?secs<300||secs>1200:secs<=1200)))return false;
        return !query || normalize([video.title,video.site,video.uploader,video.description,...video.tags,...video.categories,...video.cast].join(' ')).includes(query);
      });
      const field=sort.value;
      rows.sort((a,b)=>field==='date'?b.date.localeCompare(a.date)||collator.compare(a.title,b.title):
        ['seconds','views'].includes(field)?(b[field]??-1)-(a[field]??-1)||collator.compare(a.title,b.title):collator.compare(a[field],b[field]));
      results.replaceChildren(...rows.slice(0,displayed).map(video=>{
        const item=element('article');
        item.append(element('h4',video.title),element('small',[video.site,video.duration,video.date||video.listedDate].filter(Boolean).join(' · '),{class:'muted'}),
          element('a','Beim Anbieter öffnen',{href:video.url,target:'_blank',rel:'noopener noreferrer'}));
        if(hasPlayer(video)){
          const open=element('button','Hier abspielen',{type:'button','aria-expanded':'false'});
          open.onclick=()=>play(owner,video,item,open);item.append(open);
        }
        const details=element('details');details.append(element('summary','Videodetails'));
        const facts=[['Upload',video.date],['Aufrufe',video.views],['Kanal',video.uploader],['Mitwirkende',video.cast.join(', ')],['Tags',video.tags.join(', ')],['Kategorien',video.categories.join(', ')],['Bewertung',video.rating],['Auflösungen',video.resolutions.join(', ')],['FPS',video.fps]];
        const list=element('dl');
        for(const [label,value] of facts)if(value!==null && value!=='')list.append(element('dt',label),element('dd',String(value)));
        if(list.childElementCount)details.append(list);
        if(video.description)details.append(element('p',video.description));
        if(details.childElementCount>1)item.append(details);
        return item;
      }));
      count.textContent=rows.length+' Videos';
      more.hidden=rows.length<=displayed;
    }
    for(const input of [search,site,length,sort])input.addEventListener('input',()=>{displayed=24;show();});
    more.onclick=()=>{displayed+=24;show();};
    if(records.length)toolbar.append(search,site,length,sort);
    const importer=element('details');
    const status=element('p','',{role:'status'});
    const file=element('input','',{type:'file',accept:'.js,.json','aria-label':'Camclient-Videokatalog auswählen'});
    const apply=element('button','Lokal übernehmen',{type:'button'});apply.disabled=true;
    let candidate;
    file.onchange=owner.command(async()=>{
      candidate=null;apply.disabled=true;
      const selected=file.files[0];if(!selected)return;
      if(selected.size>maxBytes)throw Error('Die Videokatalog-Datei darf höchstens 24 MiB groß sein.');
      candidate=parseCatalog(await selected.text());
      status.textContent=Object.values(candidate).reduce((total,rows)=>total+rows.length,0)+' Videos in '+Object.keys(candidate).length+' Profilen gelesen.';
      apply.disabled=false;
    });
    apply.onclick=owner.command(async()=>{
      owner.assertWritable();if(!candidate)return;
      apply.disabled=true;
      try{
        await owner.store.updateCache(indexKey, current=>{
          const next={...(current||{})};
          for(const [id,rows] of Object.entries(candidate))next[id]=[...new Map([...(next[id]||[]),...rows].map(video=>[video.url,video])).values()];
          return next;
        });
        if(container.isConnected)await render(owner,container,row);
      }finally{apply.disabled=false;}
    });
    importer.append(element('summary','Camclient-Videokatalog importieren'),element('p','Wähle deine lokale Camclient.user.js oder einen JSON-Videokatalog.'),file,status,apply);
    container.replaceChildren(toolbar,count,results,more,importer);
    show();
  }

  root.LiveCamProfileVideos={render,stop};
  if(typeof module==='object'&&module.exports)module.exports={parseCatalog,durationSeconds,viewCount};
})(globalThis);
