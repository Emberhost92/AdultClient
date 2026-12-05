(function(root){
  'use strict';

  const players=new WeakMap();
  let context;

  function available(){
    const Context=root.AudioContext||root.webkitAudioContext;
    if(!Context)return null;
    if(!context)context=new Context();
    if(context.state==='suspended'&&!context.resuming){
      context.resuming=true;
      context.resume().catch(()=>{}).finally(()=>{context.resuming=false;});
    }
    return context.state==='running'?context:null;
  }

  function clear(video){
    const state=players.get(video);
    if(!state)return;
    clearTrack(state);
    for(const track of state.stream?.getTracks()||[])track.stop();
    players.delete(video);
  }

  function clearTrack(state){
    state.source?.disconnect();state.analyser?.disconnect();state.sink?.disconnect();
    state.track=null;state.analyser=null;state.source=null;state.sink=null;
  }

  function analyser(audio, state, track){
    if(state.track!==track){
      clearTrack(state);
      state.source=audio.createMediaStreamSource(new MediaStream([track]));
      state.analyser=audio.createAnalyser();state.analyser.fftSize=512;
      state.sink=audio.createGain();state.sink.gain.value=0;
      state.source.connect(state.analyser);state.analyser.connect(state.sink);state.sink.connect(audio.destination);
      state.track=track;
    }
    return state.analyser;
  }

  function sound(samples){
    let squares=0;
    for(const sample of samples)squares+=sample*sample;
    return samples.length>0&&Math.sqrt(squares/samples.length)>=0.003;
  }

  function sample(video,hidden,playing,maxMs){
    if(!playing||video.paused||video.ended||video.seeking||video.muted||video.volume<=0||video.readyState<2||!video.captureStream){
      clear(video);return 0;
    }
    try{
      const state=players.get(video)||{samples:new Float32Array(512),at:video.currentTime};
      players.set(video,state);
      const advance=video.currentTime-state.at;state.at=video.currentTime;
      const audio=available();
      if(!audio)return 0;
      state.stream||=video.captureStream();
      const track=state.stream.getAudioTracks().find(track=>track.readyState==='live'&&!track.muted&&track.enabled);
      if(!track){clearTrack(state);return 0;}
      const signal=analyser(audio,state,track);
      if(!hidden||advance<=0||advance*1000>Math.max(maxMs*3,2500))return 0;
      signal.getFloatTimeDomainData(state.samples);
      return sound(state.samples)?Math.min(maxMs,advance*1000):0;
    }catch{clear(video);return 0;}
  }

  root.LiveCamAudible={sample,clear};
  if(typeof module==='object'&&module.exports)module.exports={sound};
})(globalThis);
