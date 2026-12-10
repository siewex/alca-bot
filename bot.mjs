import fs from 'node:fs';
const env = process.env;
const chat = env.ALCA_CHAT_ID;
const league = 'cfb27-5385379';
const demo = process.argv.includes('--demo');
if (!demo && ![chat, env.BOT_TOKEN, env.DR_API_TOKEN].every(Boolean)) throw Error('Заполни .env по инструкции');
const file = 'alca-state.json';
const state = !demo && fs.existsSync(file) ? JSON.parse(fs.readFileSync(file)) : {icons:{},offset:0};
function save(){
  fs.writeFileSync(file+'.tmp', JSON.stringify(state));
  fs.renameSync(file+'.tmp',file);
}
const html = s => String(s).replaceAll('&','&amp;').replaceAll('<','&lt;').replaceAll('>','&gt;');
function team(name){
  const icon = state.icons[name.toLowerCase()];
  return (icon ? '<tg-emoji emoji-id="'+icon+'">🏈</tg-emoji>' : '🏈')+' '+html(name);
}
function schedule(week,remaining=false){
  const games = week.games.filter(g=>(g.awayUserControlled || g.homeUserControlled) && (!remaining || g.status!=='final'));
  const lines=games.map(g=>{
    const score=g.status==='final' && g.awayScore!=null && g.homeScore!=null ? '  <b>'+g.awayScore+'–'+g.homeScore+'</b>' : '';
    return team(g.awayName)+' @ '+team(g.homeName)+score;
  });
  return '<b>ALCA · '+html(week.label)+'</b>\n'+(remaining?'Осталось сыграть':'Гости @ хозяева')+'\n\n'+(lines.join('\n') || 'Матчей участников нет.');
}
async function request(url, options={}){
  const res=await fetch(url,{...options,signal:AbortSignal.timeout(45000)});
  if(!res.ok) throw Error('HTTP '+res.status);
  return res.json();
}
async function tg(method,data={}){
  const json=await request('https://api.telegram.org/bot'+env.BOT_TOKEN+'/'+method,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(data)});
  if(!json.ok) throw Error('Telegram отклонил запрос');
  return json.result;
}
const cache=new Map();
async function dataset(key){
  const cached=cache.get(key);
  if(cached && Date.now()-cached.time<60000) return cached.value;
  const value=await request('https://dynastyrewired.com/api/developer/v1/leagues/'+league+'/seasons/current/'+key,{headers:{Authorization:'Bearer '+env.DR_API_TOKEN}});
  cache.set(key,{time:Date.now(),value});
  return value;
}
async function send(text){
  let part='';
  for(const line of text.split('\n')){
    if(part.length+line.length>3900){await tg('sendMessage',{chat_id:chat,text:part,parse_mode:'HTML'});part='';}
    part+=line+'\n';
  }
  if(part.trim()) await tg('sendMessage',{chat_id:chat,text:part,parse_mode:'HTML'});
}
const current=d=>d.weeks.find(w=>w.id===d.currentWeekId);
async function advance(){
  const {season,data}=await dataset('schedule');
  const w=current(data);
  if(!w || data.reviewRequired || data.state!=='available') return;
  const key=season+'/'+w.id;
  if(state.week===key) return;
  if(state.week) await send('📣 <b>Адванс!</b>\n'+schedule(w));
  state.week=key; save();
}
async function handle(m,username){
  if(String(m?.chat?.id)!==chat || !m.text?.startsWith('/')) return;
  const [word,...args]=m.text.trim().split(/\s+/);
  const [cmd,target]=word.toLowerCase().split('@');
  if(target && target!==username) return;
  if(cmd==='/setemoji'){
    if(String(m.from?.id)!==env.ALCA_ADMIN_ID) return;
    const entity=m.entities?.find(e=>e.type==='custom_emoji');
    if(!entity) return send('Пример: /setemoji Oregon и кастомный эмоджи в конце сообщения.');
    const name=m.text.slice(word.length,entity.offset).trim().toLowerCase();
    if(!name) return send('Укажи название команды перед эмоджи.');
    state.icons[name]=entity.custom_emoji_id; save();
    return send('Сохранено: '+team(name));
  }
  if(cmd==='/top25'){
    const {data}=await dataset('rankings');
    const polls=data.weeks.flatMap(w=>w.polls).filter(p=>p.poll==='media' && p.state==='available' && p.rows.length);
    const latest=polls.sort((a,b)=>b.capturedAt-a.capturedAt)[0];
    return send(latest?'<b>ALCA · Media Top 25</b>\n'+latest.rows.slice(0,25).map(r=>r.rank+'. '+team(r.school)+' '+html(r.record??'')).join('\n'):'Рейтинг пока не опубликован.');
  }
  if(['/week','/schedule','/remaining'].includes(cmd)){
    const {data}=await dataset('schedule');
    const label=args.join(' ').toLowerCase();
    const w=label?data.weeks.find(x=>[label,'week '+label].includes(x.label.toLowerCase())):current(data);
    return send(w?schedule(w,cmd==='/remaining'):'Этой недели пока нет в расписании.');
  }
  if(cmd==='/start'||cmd==='/help') return send('/week — неделя\n/schedule 3 — третья неделя\n/remaining — осталось сыграть\n/top25 — рейтинг');
}
async function main(){
  const username=(await tg('getMe')).username.toLowerCase();
  let next=0;
  while(true){
    if(Date.now()>next){
      next=Date.now()+180000;
      try{await advance();}catch(e){console.error('Расписание:',e.message);}
    }
    try{
      const updates=await tg('getUpdates',{offset:state.offset,timeout:25,allowed_updates:['message']});
      for(const u of updates){
        try{await handle(u.message,username);}catch(e){console.error('Команда:',e.message);await send('Не удалось получить данные. Попробуй позже.');}
        state.offset=u.update_id+1;save();
      }
    }catch(e){console.error('Получение сообщений:',e.message);await new Promise(r=>setTimeout(r,5000));}
  }
}
if(demo){
  state.icons.oregon='123';
  const w={label:'Week 3',games:[{awayName:'Oregon',homeName:'Texas A&M',awayUserControlled:true,status:'final',awayScore:0,homeScore:7}]};
  if(!schedule(w).includes('emoji-id="123"') || !schedule(w).includes('0–7') || !schedule(w).includes('Texas A&amp;M') || !schedule(w,true).includes('Матчей участников нет')) throw Error('Проверка расписания');
  console.log(schedule(w));
}else await main();

