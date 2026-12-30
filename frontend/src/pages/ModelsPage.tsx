// SPDX-License-Identifier: GPL-3.0-only
import {useEffect,useState} from 'react';
import {RefreshCw,AlertCircle,Cpu} from 'lucide-react';
import {api} from '../lib/api';

export function Models({Empty,formatBytes}:any){
 const [data,setData]=useState<any>({models:[],connected:false});
 const [runningModels,setRunningModels]=useState<any[]>([]);
 const [cfg,setCfg]=useState<any>({vision_model:'llava:7b',vision_image_size:1024,text_model:'qwen2.5:7b',embedding_model:'nomic-embed-text',whisper_model:'small',video_frame_interval:12,video_max_frames:20,ollama_keep_alive:'15m',vision_thinking:false,assistant_thinking:true,grouping_thinking:false});
 const [refresh,setRefresh]=useState(0);const [saving,setSaving]=useState(false);const [pullName,setPullName]=useState('');const [pulling,setPulling]=useState(false);const [activePull,setActivePull]=useState('');const [activePullRole,setActivePullRole]=useState<string|null>(null);const [pullLog,setPullLog]=useState<string[]>([]);const [message,setMessage]=useState('');const [reindex,setReindex]=useState<any>({running:false,processed:0,total:0});
 const [recommendations,setRecommendations]=useState<any>({});
 const [configDirty,setConfigDirty]=useState(false);
 const [modelStatusAt,setModelStatusAt]=useState<Date|null>(null);
 const modelKey=(name:string)=>String(name||'').trim().toLowerCase().replace(/:latest$/,'');
 const findInstalledModel=(name:string)=>Array.isArray(data.models)?data.models.find((m:any)=>modelKey(m.name||m.model)===modelKey(name)):undefined;
 const installed=(name:string)=>!!findInstalledModel(name);
 const updateConfig=(key:string,value:any)=>{setCfg((current:any)=>({...current,[key]:value}));setConfigDirty(true)};
 const refreshModelStatus=async()=>{
  let value:any=null;
  try{
   value=await api.models();
   // Ollama may accept TCP before its tag manifest finishes loading.
   for(let attempt=0;attempt<3&&value.connected&&(!Array.isArray(value.models)||value.models.length===0);attempt++){
    await new Promise(r=>window.setTimeout(r,700*(attempt+1)));
    value=await api.models();
   }
   setData(value);
   setModelStatusAt(new Date());
  }catch(e:any){
   value={models:[],connected:false,error:e.message};
   setData(value);
  }
  try{
   const resident=await api.runningModels();
   setRunningModels(resident.models||[]);
  }catch{
   setRunningModels([]);
  }
  return value;
 };
 const load=()=>{
  void refreshModelStatus();
  api.modelConfig().then((value:any)=>{setCfg(value);setConfigDirty(false)}).catch(()=>{});
  api.modules().then((value:any)=>setRecommendations(value.hardware?.recommendations||{})).catch(()=>setRecommendations({}));
  api.vectorReindexStatus().then(setReindex).catch(()=>{});
 };
 useEffect(()=>{
  load();
  const statusTimer=window.setInterval(()=>void refreshModelStatus(),8000);
  const reindexTimer=window.setInterval(()=>api.vectorReindexStatus().then(setReindex).catch(()=>{}),2500);
  return()=>{window.clearInterval(statusTimer);window.clearInterval(reindexTimer)};
 },[refresh]);
 useEffect(()=>{let hideTimer:number|undefined;const onPull=(event:any)=>{
  const d=event.detail||{};
  if(!d.model||modelKey(d.model)===modelKey(activePull)){
   const progress=d.total?Math.min(100,Math.round(100*(d.completed||0)/d.total)):0;
   const complete=d.status==='success'||d.status==='already_installed';
   const line=complete?(d.status==='already_installed'?'Модель уже установлена локально':'Загрузка завершена')
    :d.status==='error'?('Ошибка: '+d.error)
    :d.status==='starting'?'Проверка локальных моделей Ollama…'
    :`${d.status||'Загрузка'} · ${progress}% · ${formatBytes(d.completed||0)} / ${formatBytes(d.total||0)}`;
   setPullLog(prev=>[...prev,line].slice(-40));
   if(complete){
    setPulling(false);
    void refreshModelStatus();
    const roleName=activePullRole;
    const selectedName=d.installed_name||d.model;
    if(roleName&&selectedName){setCfg((current:any)=>({...current,[roleName]:selectedName}));setConfigDirty(true)}
    if(hideTimer)window.clearTimeout(hideTimer);
    hideTimer=window.setTimeout(()=>setPullLog([]),6000);
   }
   if(d.status==='error')setPulling(false);
  }
 };window.addEventListener('rosh:model-pull',onPull);return()=>{window.removeEventListener('rosh:model-pull',onPull);if(hideTimer)window.clearTimeout(hideTimer)}},[activePull,activePullRole]);
 const save=async()=>{
  setSaving(true);
  try{
   const saved=await api.saveModelConfig(cfg);
   setCfg(saved);
   setConfigDirty(false);
   setMessage('Настройки сохранены');
  }catch(e:any){
   setMessage(e.message);
  }finally{
   setSaving(false);
  }
 };
 const startPull=async(name:string,roleKey?:string)=>{
  const model=name.trim();if(!model)return;
  setActivePull(model);setActivePullRole(roleKey||null);setPulling(true);
  setPullLog([`Проверка локальной установки ${model}…`]);setMessage('');
  try{
   const result=await api.pullModel(model);
   const latest=await refreshModelStatus();
   const canonical=result.installed_name||latest?.models?.find((m:any)=>modelKey(m.name||m.model)===modelKey(model))?.name||model;
   if(roleKey){setCfg((current:any)=>({...current,[roleKey]:canonical}));setConfigDirty(true)}
   setMessage(result.status==='already_installed'? `Модель ${canonical} уже установлена и готова к выбору.`:`Модель ${canonical} установлена и готова.`);
   setPulling(false);
   setPullLog(prev=>[...prev,result.status==='already_installed'?'Модель уже установлена локально':'Загрузка завершена']);
   window.setTimeout(()=>setPullLog([]),6000);
  }catch(e:any){
   setPullLog(prev=>[...prev,`Ошибка: ${e.message}`]);setMessage(e.message);setPulling(false);
  }
 };
 const chooseRecommended=(roleKey:string,name:string)=>{
  const local=findInstalledModel(name);
  if(!local)return;
  const canonical=local.name||local.model||name;
  updateConfig(roleKey,canonical);
  setMessage(`${canonical} выбрана для роли ${roles.find(([key])=>key===roleKey)?.[1]||roleKey}. Не забудь сохранить настройки.`);
 };
 const pull=async()=>{if(!pullName.trim())return;const name=pullName.trim();setPullName('');await startPull(name)};
 const unload=async(name:string)=>{try{await api.unloadModel(name);setMessage(`${name} выгружена из памяти`);await refreshModelStatus()}catch(e:any){setMessage(e.message)}};
 const rebuild=async()=>{try{const r=await api.vectorReindex();setMessage(r.message||'Перестроение запущено');api.vectorReindexStatus().then(setReindex)}catch(e:any){setMessage(e.message)}};
 const roles=[['vision_model','Vision','Анализ фотографий и кадров'],['text_model','Текстовая модель','Описания видео, контекст и чат'],['embedding_model','Embeddings','Семантический векторный поиск']];
 const recommendedModels=[
  {key:'vision_model',label:'Vision',name:String(recommendations.vision||cfg.vision_model||''),hint:'Подбор по доступной видеопамяти'},
  {key:'text_model',label:'Текстовая модель',name:String(recommendations.text||cfg.text_model||''),hint:'Подбор по объёму оперативной памяти'},
  {key:'embedding_model',label:'Embeddings',name:String(recommendations.embedding||cfg.embedding_model||''),hint:'Модель семантического векторного поиска'},
 ].filter((item:any)=>item.name);
 const installedModels=Array.isArray(data.models)?data.models:[];
 const memorySize=(m:any)=>m.size_vram!=null?`${formatBytes(m.size_vram)} VRAM · ${formatBytes(m.size||0)} всего`:formatBytes(m.size||0);
 const expiresLabel=(value:string)=>{if(!value)return 'Срок удержания не указан';const date=new Date(value);return Number.isNaN(date.getTime())?'Выгружается по таймеру':`До ${date.toLocaleTimeString('ru-RU')}`};
 return <>
  <div className="models-hero"><div className="ollama-mark">◉</div><div><h3>Ollama Runtime</h3><p>Сервер моделей · {data.url||"127.0.0.1:11434"}</p></div><span className={`connection ${data.connected?'connected':''}`}><i/>{data.connected?'Подключено':'Нет соединения'}</span><button className="subtle-btn" onClick={()=>setRefresh(x=>x+1)}><RefreshCw size={15}/> Проверить</button></div>
  {!data.connected&&<div className="hint-box warning"><AlertCircle size={17}/><span>Не удалось подключиться к Ollama. {data.error||'Проверь локальный сервер.'}</span></div>}
  {data.warning&&<div className="hint-box"><AlertCircle size={16}/><span>{data.warning} Источник списка: {data.source||'/api/tags'}.</span></div>}
  <div className="section-row"><div><h3>Установленные модели</h3><p>{installedModels.length} моделей обнаружено в Ollama · источник: {data.source||'/api/tags'}{modelStatusAt?' · проверено '+modelStatusAt.toLocaleTimeString('ru-RU'):''}</p></div><button className="subtle-btn" onClick={()=>void refreshModelStatus()}><RefreshCw size={14}/> Обновить список</button></div>
  {installedModels.length===0?<Empty icon={Cpu} title={data.connected?'Ollama ответила, но список пуст':'Модели не удалось получить'} desc={data.connected?(data.warning||'Проверь наличие установленных моделей командой ollama list. Выгрузка из VRAM не удаляет файлы моделей с диска.'):(data.error||'Скачай модель через Ollama или проверь адрес сервера.')}/>:<div className="model-list">{installedModels.map((m:any)=>{const name=m.name||m.model;const loaded=runningModels.some((r:any)=>modelKey(r.name||r.model)===modelKey(name));return <div className="model-row" key={name}><div className="model-icon"><Cpu size={19}/></div><div className="model-info"><b>{name}</b><small>{m.details?.family||'Ollama model'} · {m.details?.parameter_size||'Размер неизвестен'} · {formatBytes(m.size||0)}</small></div><span className={`badge ${loaded?'processing':'completed'}`}>{loaded?'В памяти':'На диске'}</span>{loaded&&<button className="subtle-btn" onClick={()=>unload(name)}>Выгрузить</button>}</div>})}</div>}
  <div className="section-row"><div><h3>Сейчас загружены в память</h3><p>Это только модели, находящиеся в RAM/VRAM прямо сейчас. Список обновляется автоматически.</p></div><span className="badge">{runningModels.length} активно</span></div>
  {runningModels.length===0?<div className="panel" style={{padding:14}}><small className="muted">Сейчас ни одна Ollama-модель не удерживается в памяти. Это нормально: установленные модели остаются на диске и загружаются при следующем запросе.</small></div>:<div className="model-list">{runningModels.map((m:any)=><div className="model-row" key={m.name||m.model}><div className="model-icon"><Cpu size={19}/></div><div className="model-info"><b>{m.name||m.model}</b><small>{memorySize(m)} · {expiresLabel(m.expires_at)}</small></div><span className="badge processing">В памяти</span><button className="subtle-btn" onClick={()=>unload(m.name||m.model)}>Выгрузить сейчас</button></div>)}</div>}
  <div className="pull-model"><input value={pullName} onChange={e=>setPullName(e.target.value)} placeholder="Имя модели Ollama, например qwen2.5vl:3b"/><button className="primary-btn" disabled={pulling||!pullName.trim()||!data.connected} onClick={pull}>{pulling?'Скачивается…':'Скачать модель'}</button></div>
  {(pulling||pullLog.length>0)&&<div className="panel model-pull-log"><div className="panel-title"><div><h3>Установка модели: {activePull}</h3><p>Прогресс поступает от Ollama через WebSocket.</p></div><div className="panel-title-actions"><span className={`badge ${pulling?'processing':pullLog.some(line=>line.startsWith('Ошибка:'))?'error':'completed'}`}>{pulling?'Выполняется':pullLog.some(line=>line.startsWith('Ошибка:'))?'Ошибка':'Завершено'}</span><button type="button" className="subtle-btn" onClick={()=>setPullLog([])} aria-label="Закрыть лог установки">Закрыть</button></div></div><div className="module-log-lines">{pullLog.map((line,i)=><div key={i}>{line}</div>)}</div></div>}
  <div className="section-row"><div><h3>Рекомендуемые модели</h3><p>Рекомендации учитывают ресурсы компьютера. Установленные модели можно сразу назначить на нужную роль.</p></div></div>
  <div className="model-config-grid recommended-model-grid">{recommendedModels.map((item:any)=>{
   const local=findInstalledModel(item.name);
   const selected=modelKey(cfg[item.key])===modelKey(item.name);
   const canonical=local?.name||local?.model||item.name;
   return <article className="model-config recommended-model-card" key={item.key}>
    <span>{item.label}</span><small>{item.hint}</small><b>{item.name}</b>
    <div className="inline-actions">
     {!data.connected?<span className="badge">Статус недоступен</span>:local?<span className="badge completed">✓ Модель установлена</span>:<span className="badge queued">Не установлена</span>}
     {data.connected&&local
      ?!selected&&<button className="subtle-btn" onClick={()=>chooseRecommended(item.key,canonical)} disabled={pulling}>Выбрать</button>
      :data.connected&&!local&&<button className="subtle-btn" onClick={()=>startPull(item.name,item.key)} disabled={pulling}>{pulling&&modelKey(activePull)===modelKey(item.name)?'Проверка…':'Скачать'}</button>}
    </div>
    {selected&&<small className="muted">Уже назначена для этой роли</small>}
   </article>;
  })}</div>
  <div className="section-row"><div><h3>Назначение моделей</h3><p>В списке доступны локальные модели из Ollama. Отсутствующие можно установить прямо здесь.</p></div></div>
  <div className="model-config-grid">{roles.map(([key,label,desc])=>{
   const selectedModel=findInstalledModel(cfg[key]);
   const selectedName=selectedModel?.name||selectedModel?.model||cfg[key];
   return <div className="model-config" key={key}>
    <span>{label}</span><small>{desc}</small>
    <select value={selectedName||''} onChange={e=>updateConfig(key,e.target.value)}>
     <option value={selectedName||''}>{cfg[key]||'Модель не выбрана'} {!data.connected?'(статус недоступен)':selectedModel?'(установлена · назначена)':'(не установлена)'}</option>
     {installedModels.filter((m:any)=>modelKey(m.name||m.model)!==modelKey(cfg[key])).map((m:any)=><option value={m.name||m.model} key={m.name||m.model}>{m.name||m.model} (установлена)</option>)}
    </select>
    {selectedModel?<span className="badge completed">✓ Модель установлена</span>:!data.connected?<span className="badge">Статус недоступен · нет соединения</span>:<button className="subtle-btn" disabled={pulling||!cfg[key]} onClick={()=>startPull(cfg[key],key)}>{pulling&&modelKey(activePull)===modelKey(cfg[key])?'Проверка…':`Скачать ${cfg[key]}`}</button>}
   </div>;
  })}
   <label className="model-config"><span>Размер изображения для AI</span><small>768px — быстро; 1024px — стандарт; 1280px — высокое качество. Применяется к Ollama Vision, SigLIP и оценке 18+. Каждый профиль остаётся в пределах 6 ГБ VRAM.</small><select value={Number(cfg.vision_image_size||1024)} onChange={e=>updateConfig('vision_image_size',Number(e.target.value))}><option value={768}>768px · Быстро</option><option value={1024}>1024px · Стандарт</option><option value={1280}>1280px · Высокое качество</option></select></label>
   <label className="model-config"><span>Whisper</span><small>Распознавание речи · Faster-Whisper CPU int8</small><select value={cfg.whisper_model} onChange={e=>updateConfig('whisper_model',e.target.value)}>{['tiny','base','small','medium','large-v3','large-v3-turbo','distil-large-v3'].map(m=><option key={m}>{m}</option>)}</select></label>
   <label className="model-config"><span>Удержание Ollama в памяти</span><small>Через выбранное время после последнего запроса Ollama автоматически выгрузит модель из RAM/VRAM. Установленные файлы на диске не удаляются.</small><select value={cfg.ollama_keep_alive||'30s'} onChange={e=>updateConfig('ollama_keep_alive',e.target.value)}>{[['10s','10 секунд'],['15s','15 секунд'],['30s','30 секунд'],['1m','1 минута'],['2m','2 минуты'],['5m','5 минут'],['0','Сразу после ответа']].map(([value,label]:any)=><option key={value} value={value}>{label}</option>)}</select></label>
   <label className="model-config"><span>Интервал кадров видео: {cfg.video_frame_interval||12} сек.</span><small>Как часто извлекать кадры для visual AI</small><input className="range-control" type="range" min="2" max="60" value={cfg.video_frame_interval||12} style={{'--range-progress':`${(((cfg.video_frame_interval||12)-2)/58)*100}%`} as any} onChange={e=>updateConfig('video_frame_interval',Number(e.target.value))}/></label>
   <label className="model-config"><span>Максимум кадров на видео: {cfg.video_max_frames||20}</span><small>Ограничение нагрузки и длительности анализа</small><input className="range-control" type="range" min="4" max="60" value={cfg.video_max_frames||20} style={{'--range-progress':`${(((cfg.video_max_frames||20)-4)/56)*100}%`} as any} onChange={e=>updateConfig('video_max_frames',Number(e.target.value))}/></label>
  </div>
  <div className="section-row"><div><h3>Режим размышлений (Thinking Mode)</h3><p>Независимые настройки глубины рассуждений Ollama для трёх задач. Для Vision и группировки по умолчанию выбран быстрый режим.</p></div></div>
  <div className="thinking-toggle-grid">
   <div className="policy-toggle compact-policy thinking-toggle">
    <span><b>Анализ медиа · Vision</b><small>Описание фото и кадров видео. Выключено по умолчанию для быстрой индексации.</small></span>
    <label className="switch-control"><input type="checkbox" checked={!!cfg.vision_thinking} onChange={e=>updateConfig('vision_thinking',e.target.checked)} aria-label="Thinking Mode для Vision"/><span/></label>
   </div>
   <div className="policy-toggle compact-policy thinking-toggle">
    <span><b>Поиск и чат · Assistant</b><small>Глубокий разбор сложных запросов и ответов по локальной медиатеке.</small></span>
    <label className="switch-control"><input type="checkbox" checked={!!cfg.assistant_thinking} onChange={e=>updateConfig('assistant_thinking',e.target.checked)} aria-label="Thinking Mode для поиска и чата"/><span/></label>
   </div>
   <div className="policy-toggle compact-policy thinking-toggle">
    <span><b>ИИ-группировка · Grouping</b><small>Размышления при выборе тематических категорий. По умолчанию выключено.</small></span>
    <label className="switch-control"><input type="checkbox" checked={!!cfg.grouping_thinking} onChange={e=>updateConfig('grouping_thinking',e.target.checked)} aria-label="Thinking Mode для группировки"/><span/></label>
   </div>
  </div>
  <div className="reindex-panel"><div><b>Переиндексация векторов</b><small>Нужна после смены embedding-модели. Повторно использует готовые описания, OCR и транскрипции — без повторного анализа фото и видео.</small>{reindex.running&&<div className="progress-track"><i style={{width:`${reindex.total?100*reindex.processed/reindex.total:0}%`}}/></div>}<small>{reindex.running?`Обработано ${reindex.processed} из ${reindex.total} · ошибок ${reindex.errors||0}`:reindex.error?`Ошибка: ${reindex.error}`:reindex.errors?`Готово с ошибками: ${reindex.errors}. ${reindex.last_error||''}`:`Модель: ${reindex.model||cfg.embedding_model}`}</small></div><button className="subtle-btn" onClick={rebuild} disabled={reindex.running||!data.connected}>Перестроить векторы</button></div>
  <button className="primary-btn save-models" style={configDirty?{boxShadow:'0 0 0 2px var(--accent, #e87932)'}:undefined} onClick={save} disabled={saving||!configDirty}>{saving?'Сохранение…':configDirty?'Сохранить выбранные модели':'Настройки сохранены'}</button>{message&&<div className="hint-box">{message}</div>}
 </>;
}
