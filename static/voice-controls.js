/* Explicit, role-local voice commands. No fuzzy matching, remote action dispatch or stored audio. */
(function () {
  'use strict';
  const WAIT_MS = 12000;
  const normalize = (s) => String(s ?? '').normalize('NFKC').toLowerCase()
    .trim().replace(/[.!?]+$/, '').replace(/\s+/g, ' ').trim();
  function phraseOf(text) {
    if (typeof text !== 'string' || text.length > 120) return null;
    const normal = normalize(text).replace(/\b80\s*%$/, '80 percent');
    const match = /^chakra(?:\s*[, :]\s*|\s+)([a-z0-9 ]+)$/.exec(normal);
    return match ? match[1].trim() : null;
  }
  function createController({commands, status, context = () => '', now = Date.now, onNote, mayMutate = () => true}) {
    const allowed = new Map(commands.map((c) => [c.phrase, c]));
    let pending = null, busy = false, expiry = null;
    const reset = () => { pending = null; clearTimeout(expiry); expiry = null; };
    async function run(action) {
      busy = true;
      try {
        const result = await action.run();
        if (result === false) { status('That action is unavailable in the current screen or room.'); return false; }
        status(typeof result === 'string' ? result : 'Command sent. Check the screen for its result.');
        return true;
      } catch {
        status('The action could not be completed. Check the screen and retry.'); return false;
      } finally { busy = false; }
    }
    return {
      reset,
      async submit(text, source = 'manual') {
        if (busy) { status('One command at a time.'); return false; }
        const phrase = phraseOf(text);
        if (phrase === 'cancel action') {
          reset(); status('Confirmation canceled. No action was taken.'); return true;
        }
        if (phrase === 'confirm action') {
          const staged = pending; reset();
          if (!staged || now() >= staged.until || staged.scope !== context() || staged.source !== source) {
            status('No matching, current confirmation. Request the action again.'); return false;
          }
          if (!mayMutate()) { status('Confirmed voice actions are available only in an enabled synthetic rehearsal.'); return false; }
          return run(staged.action);
        }
        // A different command or an unclear final result always cancels the old action.
        reset();
        const draft = onNote && typeof text === 'string' && text.length <= 2000
          ? /^\s*chakra(?:\s*[, :]\s*|\s+)note(?:\s*[:,]\s*|\s+)([\s\S]{1,1900})$/i.exec(text) : null;
        if (draft && draft[1].trim()) return run({run: () => onNote(draft[1].trim(), source)});
        const action = allowed.get(phrase);
        if (!action) { status('Command not recognized. Say “Chakra” and one exact command.'); return false; }
        if (!action.confirm) return run(action);
        if (!mayMutate()) { status('Confirmed voice actions are available only in an enabled synthetic rehearsal.'); return false; }
        pending = {action, scope:context(), source, until:now()+WAIT_MS};
        expiry = setTimeout(() => { if(pending) { reset();status('Confirmation expired. No action was taken.'); } }, WAIT_MS);
        status(`Ready: ${action.phrase}. Say “Chakra, confirm action” within 12 seconds, or “Chakra, cancel action.”`);
        return true;
      },
    };
  }
  function mount(opts) {
    const node = document.createElement('section');
    node.className = 'chakra-voice-control';
    node.setAttribute('aria-label','Role-local voice commands');
    const style = document.createElement('style');
    style.textContent = `
      .chakra-voice-control{margin:12px auto;padding:12px 16px;border:1px solid #688681;border-radius:12px;max-width:min(1380px,calc(100% - 24px));color:var(--text,#143b37);background:var(--bg,#eef8f4);font:inherit}
      .chakra-voice-control .voice-row{display:flex;gap:.55rem;align-items:center;flex-wrap:wrap}
      .chakra-voice-control button{background:#106653;color:white;border:0;border-radius:8px;padding:8px 12px;font:inherit;cursor:pointer}
      .chakra-voice-control button[aria-pressed=true]{background:#9c4127}
      .chakra-voice-control input{color:inherit;background:transparent;border:1px solid #688681;border-radius:6px;padding:7px 9px;max-width:100%;flex:1 1 220px;font:inherit}
      .chakra-voice-control :focus-visible{outline:3px solid #dfa553;outline-offset:2px}
      .chakra-voice-control p{margin:.5rem 0}.chakra-voice-control details{margin-top:5px;max-height:220px;overflow:auto}
      .chakra-voice-control summary{cursor:pointer}.chakra-voice-control ul{margin:.4em 0}`;
    document.head.append(style);
    const heading = document.createElement('strong');heading.textContent='CHAKRA voice commands';
    const help = document.createElement('p');help.textContent='Fictional demo data only. Browser speech may use your browser provider. Start the mic on purpose, then say one exact command. Stop when finished.';
    const row = document.createElement('form');row.className='voice-row';
    const arm = document.createElement('button');arm.type='button';arm.textContent='Enable voice commands';arm.setAttribute('aria-pressed','false');
    const cmd = document.createElement('input');cmd.placeholder='Chakra, show command guide';cmd.maxLength=opts.onNote?2000:120;
    cmd.setAttribute('aria-label','Reviewed command text');cmd.autocomplete='off';
    const send = document.createElement('button');send.textContent='Run reviewed text';send.type='submit';
    const note = document.createElement('p');note.setAttribute('role','status');note.setAttribute('aria-live','polite');note.textContent='Mic off. You can also use the original controls.';
    const seen = document.createElement('p');seen.textContent='No command input received.';
    const guide = document.createElement('details'), summary = document.createElement('summary');
    summary.textContent='Command guide';guide.append(summary);
    const list=document.createElement('ul');
    for(const c of opts.commands){
      const li=document.createElement('li');li.textContent=`Chakra, ${c.phrase} · ${c.description}${c.confirm?' (confirm separately)':''}`;list.append(li);
    }
    if(opts.onNote){const li=document.createElement('li');li.textContent='Chakra, note [fictional words] · stages text without saving it';list.append(li);}
    guide.append(list);
    const commands=[...opts.commands];
    if(!commands.some(c=>c.phrase==='show command guide'))commands.push({phrase:'show command guide',run:()=>{guide.open=true;guide.scrollIntoView({block:'nearest'});return 'Command guide shown.';}});
    if(!commands.some(c=>c.phrase==='stop listening'))commands.push({phrase:'stop listening',run:()=>{stop();return 'Mic off.';}});
    let enabled=false, recognition=null, launchTimer=null;
    const status=(text)=>{note.textContent=text;};
    let mutatingDemo=false;
    const controller=createController({...opts,commands,status,mayMutate:()=>mutatingDemo});
    fetch('/api/v2/voice-demo-status',{cache:'no-store'}).then(res=>res.ok?res.json():null)
      .then(mode=>{mutatingDemo=mode?.mutations_enabled===true;}).catch(()=>{});
    const recognitionClass=window.SpeechRecognition||window.webkitSpeechRecognition;
    function stop({quiet=false}={}){
      enabled=false;clearTimeout(launchTimer);controller.reset();
      const active=recognition;recognition=null;
      if(active) try {active.abort();} catch {}
      arm.setAttribute('aria-pressed','false');arm.textContent='Enable voice commands';
      if(!quiet)status('Mic off. Any unconfirmed action was canceled.');
    }
    function listen() {
      if(!enabled||document.hidden)return;
      const rec = new recognitionClass();recognition=rec;
      let accepted=false;
      rec.lang='en-IN';rec.interimResults=false;rec.continuous=false;rec.maxAlternatives=1;
      rec.onresult=(evt)=>{
        if(rec!==recognition||!enabled||accepted)return;
        const results=Array.from(evt.results).slice(evt.resultIndex).filter(r=>r.isFinal);
        if(!results.length)return;
        accepted=true;
        const r=results.length===1?results[0][0]:null;
        // A positive, non-zero published confidence below this floor is treated as unclear;
        // some providers omit confidence or return zero for all results.
        const clean=(r&&!(r.confidence>0&&r.confidence<0.6)&&r.transcript.length<=(opts.onNote?2000:120))?r.transcript:'';
        seen.textContent=clean?(/^\s*chakra(?:\s*[, :]\s*|\s+)note\b/i.test(clean)?'Browser captured a note phrase. Review the draft below.':`Browser heard: ${clean}`):'Browser did not capture one clear command.';
        void controller.submit(clean,'browser');
      };
      rec.onerror=(evt)=>{
        if(rec!==recognition)return;
        if(evt.error==='no-speech'){controller.reset();status('No command heard. Listening again.');return;}
        stop({quiet:true});status('Browser mic unavailable. No sample was submitted. Use reviewed text or on-screen controls.');
      };
      rec.onend=()=>{
        if(rec!==recognition)return;
        recognition=null;
        if(enabled&&!document.hidden)launchTimer=setTimeout(listen,300);
      };
      try{rec.start();}catch{stop({quiet:true});status('Could not start the microphone. No command ran.');}
    }
    arm.addEventListener('click',()=>{
      if(enabled){stop();return;}
      if(!recognitionClass){status('Browser voice recognition is not available. Use reviewed text or installed system dictation.');return;}
      enabled=true;arm.setAttribute('aria-pressed','true');arm.textContent='Stop voice commands';status('Listening for “Chakra” plus one exact command.');
      listen();
    });
    row.addEventListener('submit',(evt)=>{
      evt.preventDefault();
      seen.textContent='Input source: reviewed text (not browser speech).';
      void controller.submit(cmd.value,'manual');cmd.select();
    });
    document.addEventListener('visibilitychange',()=>{if(document.hidden)stop({quiet:true});});
    window.addEventListener('pagehide',()=>stop({quiet:true}));
    row.append(arm,cmd,send);node.append(heading,help,row,note,seen,guide);
    const container=opts.container || document.querySelector('header') || document.body.firstElementChild;
    if(container)container.after(node);else document.body.prepend(node);
    return { stop, openGuide:()=>{guide.open=true;guide.scrollIntoView({block:'nearest'});return 'Command guide shown.';}, reset:controller.reset };
  }
  const api={mount,phraseOf,createController};
  if(typeof module==='object'&&module.exports)module.exports=api;
  if(typeof window!=='undefined')window.ChakraVoice=api;
})();
