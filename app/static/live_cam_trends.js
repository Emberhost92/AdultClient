(function (root) {
  'use strict';

  const hour=3_600_000,day=24*hour,hoursKey='camclient-trend-hours';
  const text=(tag,value,attrs={})=>{
    const node=document.createElement(tag);node.textContent=String(value??'');
    for(const [key,val] of Object.entries(attrs))node.setAttribute(key,val);
    return node;
  };
  const button=(label,fn)=>{const node=text('button',label,{type:'button'});node.onclick=fn;return node;};
  const number=value=> typeof value==='number'&&Number.isFinite(value)&&value>=0?Math.min(value,1e11):0;
  const optional=value=> typeof value==='number'&&Number.isFinite(value)&&value>=0?number(value):null;
  const amount=value=> value==null?'—':new Intl.NumberFormat(root.AppI18n?.locale()||'de-DE',{maximumFractionDigits:1}).format(value);
  const list=value=>Array.isArray(value)?value:[];
  const time=at=>Number.isSafeInteger(at)&&at>0&&at<=Date.now()+day?at:0;
  const date=at=>new Intl.DateTimeFormat(root.AppI18n?.locale()||'de-DE',{dateStyle:'short',timeStyle:'short',timeZone:'UTC'}).format(at);
  const dayKey=at=>new Date(at).toISOString().slice(0,10);
  const groups=rows=>list(rows).slice(0,350).flatMap(row=>typeof row?.name==='string'&&row.name.trim()?[{name:row.name.slice(0,80),rooms:number(row.rooms),viewers:number(row.viewers)}]:[]);

  function parseArchive(source, known={}){
    const changes=new Map(list(source?.changes).filter(row=>Number.isSafeInteger(row?.hour)).map(row=>[row.hour,row]));
    const hours=[];
    for(const row of list(source?.hours)){
      const stamp=time(row?.at);if(!stamp)continue;
      const current=Math.floor(stamp/hour)*hour,delta=changes.get(current);
      const entry={at:stamp,hour:current,coverage:'complete',source:'Camclient',rooms:number(row.rooms),viewers:number(row.viewers),
        top10Viewers:number(row.top10Viewers),bands:list(row.bands).slice(0,4).map(number),
        arrived:delta?list(delta.arrived).length:null,left:delta?list(delta.left).length:null};
      for(const field of ['countries','categories','tags','languages'])entry[field]=groups(row[field]);
      hours.push(entry);
    }
    const models=new Map();
    for(const row of list(source?.models)){
      const name=typeof row?.id==='string'?row.id.toLowerCase():'';
      if(!/^[a-z0-9_-]{2,40}$/.test(name))continue;
      const key='chaturbate:'+name,id=known[key]||key;
      if(!models.has(id))models.set(id,[]);
      const chosen=models.get(id);
      for(const item of list(row.points)){
        const stamp=time(item?.at);if(!stamp)continue;
        const point={at:stamp,viewers:number(item.viewers),followers:optional(item.followers),start:time(item.start),source:'Camclient'};
        for(const field of ['countryTotal','countryRooms','categoryTotal','categoryRooms'])point[field]=number(item[field]);
        chosen.push(point);
      }
    }
    return {hours,models};
  }

  function merge(old, fresh, key){
    return [...new Map([...list(old),...fresh].map(row=>[row[key],row])).values()].sort((a,b)=>a[key]-b[key]);
  }

  async function importArchive(store, source, known){
    const {hours,models}=parseArchive(source,known);
    if(hours.length)await store.updateCache(hoursKey,current=>merge(current,hours,'hour'));
    for(const [id,points] of models)if(points.length)await store.updateCache('camclient-trend-model:'+id,current=>merge(current,points,'at'));
    return {hours:hours.length,models:models.size};
  }

  function rowsTable(columns, rows){
    const table=document.createElement('table'),head=table.createTHead().insertRow(),body=table.createTBody();
    for(const title of columns)head.append(text('th',title,{scope:'col'}));
    for(const row of rows){const line=body.insertRow();for(const value of row)line.insertCell().textContent=value;}
    const wrapper=text('div','',{class:'cam-trend-table'});wrapper.append(table);return wrapper;
  }

  function details(label, load){
    const node=document.createElement('details'),content=document.createElement('div');
    node.append(text('summary',label),content);
    node.addEventListener('toggle',()=>{if(node.open&&!content.childElementCount)load(content);});
    return node;
  }

  function bars(rows, getValue, label){
    const container=text('div','',{class:'cam-trend-bars','aria-label':label,role:'img'});
    const max=Math.max(1,...rows.map(getValue));
    for(const row of rows){
      const bar=text('span','',{title:date(row.at)+' · '+amount(getValue(row))});
      bar.style.setProperty('--reading',Math.max(1,100*getValue(row)/max)+'%');
      container.append(bar);
    }
    return container;
  }

  function catalogue(owner){
    const {dialog,body}=owner.dialog('Chaturbate-Katalogverlauf');
    const period=text('select','',{'aria-label':'Zeitraum des Katalogverlaufs'});
    for(const [key,label] of [[1,'24 Stunden'],[7,'7 Tage'],[30,'30 Tage']])period.append(text('option',label,{value:key}));
    period.value='7';
    const coverage=text('select','',{'aria-label':'Katalogabdeckung'});
    for(const [key,label] of [['all','Alle Messungen'],['complete','Bis Listenende erfasst'],['partial','Teilkataloge']])coverage.append(text('option',label,{value:key}));
    const result=document.createElement('section'),toolbar=text('div','',{class:'row'});
    toolbar.append(period,coverage);body.append(toolbar,result);
    let revision=0;
    async function render(){
      const current=++revision,days=Number(period.value),start=Date.now()-day*days;
      result.replaceChildren(text('p','Gespeicherte Messstunden werden gelesen …',{role:'status'}));
      const [response,imported]=await Promise.all([owner.ctx.modelsPost({op:'catalogue-history',days}),owner.store.get('cache',hoursKey)]);
      if(current!==revision||!dialog.isConnected)return;
      if(!response.ok)throw Error(response.error);
      const all=[...new Map([...list(imported).filter(item=>item.at>=start),...response.hours].map(row=>[row.source+':'+row.hour,row])).values()].sort((a,b)=>a.at-b.at);
      const rows=all.filter(row=>coverage.value==='all'||row.coverage===coverage.value);
      result.replaceChildren(text('p',rows.length+' Messstunden · UTC. Teilkataloge zählen nur erfasste Räume.'));
      if(!rows.length){result.append(text('p','Für diesen Zeitraum liegen noch keine Messungen vor.'));return;}
      const latest=rows.at(-1),earlier=rows.filter(row=>row.coverage===latest.coverage&&row.source===latest.source&&row.at<=latest.at-6*day&&row.at>=latest.at-8*day);
      const benchmark=earlier.find(row=>new Date(row.at).getUTCHours()===new Date(latest.at).getUTCHours());
      const series=Map.groupBy(rows,row=>row.source+' · '+(row.coverage==='complete'?'bis Listenende':'Teilkatalog'));
      result.append(details('Zuschauer im Verlauf',content=>{
        for(const [label,points] of series)content.append(text('h4',label),bars(points.slice(-72),row=>row.viewers,'Zuschauer je beobachteter Stunde'));
      }),rowsTable(['Messzeit UTC','Quelle','Abdeckung','Live-Räume','Zuschauer','Hinzugekommen','Nicht mehr gelistet','Neu erfasst','Wieder gesichtet'],rows.slice(-32).reverse().map(row=>[
          date(row.at),row.source,row.coverage==='complete'?'Bis Listenende':'Teilkatalog',amount(row.rooms),amount(row.viewers),amount(row.arrived),amount(row.left),amount(row.first),amount(row.returned),
        ])));
      for(const [field,label] of [['countries','Länder'],['categories','Kategorien'],['languages','Sprachen'],['tags','Tags']]){
        result.append(details(label,content=>{
          const compare=new Map(list(benchmark?.[field]).map(row=>[row.name,row.rooms]));
          content.append(rowsTable(['Name','Live-Räume','Zuschauer','Änderung zur Vorwoche'],list(latest[field]).slice(0,40).map(row=>[
            row.name,amount(row.rooms),amount(row.viewers),compare.has(row.name)?String(row.rooms-compare.get(row.name)):'—',
          ])));
        }));
      }
      result.append(details('Zuschauerverteilung',content=>content.append(rowsTable(['Gruppe','Wert'],[
        ['Top 10 · Zuschauer',amount(latest.top10Viewers)],...['Unter 50','50–199','200–999','Ab 1.000'].map((label,index)=>[label,amount(latest.bands?.[index])]),
      ]))));
    }
    period.onchange=coverage.onchange=owner.command(render);
    owner.command(render)();
  }

  async function publicSources(owner, container, row){
    const state=text('p','',{role:'status'}),entries=document.createElement('div');
    const refresh=button('Quellen aktualisieren',owner.command(async()=>{refresh.disabled=true;state.textContent='Öffentliche Quellen werden gelesen …';try{await load(true);}finally{refresh.disabled=false;}}));
    async function load(update){
      const response=await owner.ctx.modelsPost({op:'external-model-stats',id:row.id,update});
      if(!container.isConnected)return;
      if(!response.ok)throw Error(response.error);
      state.textContent=response.sources.some(item=>item.at)?'Gespeicherte öffentliche Belege':'Noch keine bestätigten Messungen gespeichert.';
      entries.replaceChildren(...response.sources.map(item=>{
        const section=document.createElement('section');
        section.append(text('h4',item.title),text('a','Quelle öffnen',{href:item.url,target:'_blank',rel:'noopener noreferrer'}));
        if(item.at)section.append(text('p',date(item.at)+' UTC · bestätigter Stand',{class:'muted'}));
        if(item.warning)section.append(text('p',item.warning,{class:'muted'}));
        if(item.metrics?.length)section.append(rowsTable(['Angabe','Wert'],item.metrics.map(row=>[row[0],String(row[1])])));
        if(item.daily?.length)section.append(rowsTable(['Tag','Spitze','Durchschnitt','Beobachtete Stunden','Follower'],item.daily.map(row=>[
          row.day,amount(row.peak),amount(row.average),amount(row.hours),amount(row.followers),
        ])));
        if(item.months?.length)section.append(rowsTable(['Monat','Ø Zuschauer','Stunden','Spitze','Aktive Tage'],item.months.map(row=>row.map((value,index)=>index?amount(value):value))));
        if(item.schedule?.length)section.append(rowsTable(['Veröffentlichter Wochenplan','Angabe'],item.schedule));
        return section;
      }));
    }
    container.append(state,refresh,entries);
    await load(false);
  }

  async function modelHistory(owner,container,row){
    const [response,imported]=await Promise.all([owner.ctx.modelsPost({op:'model-history',id:row.id}),owner.store.get('cache','camclient-trend-model:'+row.id)]);
    if(!container.isConnected)return;
    if(!response.ok)throw Error(response.error);
    const threshold=Date.now()-90*day;
    const points=merge(list(imported),response.points,'at').filter(point=>point.at>=threshold);
    if(!points.length){container.append(text('p','Für die letzten 90 Tage sind noch keine öffentlichen Messpunkte vorhanden.'));return;}
    const daily=new Map(),sessions=new Map();
    for(const point of points){
      const key=dayKey(point.at),values=daily.get(key)||[];values.push(point);daily.set(key,values);
      if(point.start&&point.start<=point.at){
        const id=Math.round(point.start/300000),observed=sessions.get(id)||[];observed.push(point);sessions.set(id,observed);
      }
    }
    const summaries=[...daily].map(([key,values])=>{
      const last=values.at(-1),followers=values.findLast(point=>point.followers!=null)?.followers;
      return {day:key,at:last.at,viewers:Math.max(...values.map(row=>row.viewers)),followers,samples:values.length,sources:[...new Set(values.map(row=>row.source))].join(', ')};
    });
    container.append(text('p',summaries.length+' von 90 Tagen mit Daten. Zuschauerspitzen beruhen auf den vorhandenen Stichproben.'),
      bars(summaries,row=>row.viewers,'Tageshöchstwert der beobachteten Zuschauer'),rowsTable(['Tag UTC','Beobachtete Spitze','Follower','Messpunkte','Quelle'],summaries.slice().reverse().map(row=>[
        row.day,amount(row.viewers),amount(row.followers),amount(row.samples),row.sources,
      ])));
    if(sessions.size)container.append(details('Beobachtete Sendungen und Vergleichsräume',content=>{
      const rows=[...sessions.values()].slice(-45).reverse().map(values=>{
        const first=values[0],last=values.at(-1);
        const peer=(total,rooms)=>last[rooms]>1?Math.max(0,last[total]-last.viewers)/(last[rooms]-1):null;
        return [date(first.start),date(last.at),amount(Math.floor((last.at-first.start)/60000)),amount(first.viewers),amount(last.viewers),
          amount(peer('countryTotal','countryRooms')),amount(peer('categoryTotal','categoryRooms'))];
      });
      content.append(rowsTable(['Gemeldeter Start UTC','Letzte Sichtung UTC','Mind. Minuten','Zuschauer zuerst','Zuschauer zuletzt','Ø Land','Ø Kategorie'],rows));
    }));
  }

  function model(owner,container,row){
    const saved=root.LiveCamAnalytics.recorder.data?.camclient?.models?.[row.id];
    if(saved?.watch||saved?.sessions)container.append(details('Importierter Camclient-Verlauf',content=>{
      const duration=root.LiveCamModelsDomain.duration;
      content.append(rowsTable(['Angabe','Importierter Wert'],[
        ['Sehzeit',duration(saved.watch)],['Sitzungen',amount(saved.sessions)],['Längste Sitzung',duration(saved.longest)],
        ['Erster Besuch (UTC)',saved.first?date(saved.first):'—'],['Letzter Besuch (UTC)',saved.last?date(saved.last):'—'],
      ]));
    }));
    container.append(details('Externe Statistiken und Profillinks',owner.command(content=>publicSources(owner,content,row))),
      details('90-Tage-Verlauf und Sendungen',owner.command(content=>modelHistory(owner,content,row))));
  }

  root.LiveCamTrends={catalogue,model,importArchive};
  if(typeof module==='object'&&module.exports)module.exports={parseArchive};
})(globalThis);
