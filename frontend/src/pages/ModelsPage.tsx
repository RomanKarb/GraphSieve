// SPDX-License-Identifier: GPL-3.0-only
import {useEffect,useState} from 'react';
import {RefreshCw,AlertCircle,Cpu} from 'lucide-react';
import {api} from '../lib/api';

export function Models({Empty,formatBytes}:any){
 const [data,setData]=useState<any>({models:[],connected:false});
 const [runningModels,setRunningModels]=useState<any[]>([]);
 const [cfg,setCfg]=useState<any>({vision_model:'llava:7b',text_model:'qwen2.5:7b',embedding_model:'nomic-embed-text',whisper_model:'small',video_frame_interval:12,video_max_frames:20,ollama_keep_alive:'30s'});
 const [refresh,setRefresh]=useState(0);const [saving,setSaving]=useState(false);const [pullName,setPullName]=useState('');const [pulling,setPulling]=useState(false);const [activePull,setActivePull]=useState('');const [pullLog,setPullLog]=useState<string[]>([]);const [message,setMessage]=useState('');const [reindex,setReindex]=useState<any>({running:false,processed:0,total:0});
 const [modelStatusAt,setModelStatusAt]=useState<Date|null>(null);
 const refreshModelStatus=async()=>{
  try{
   let value=await api.models();
   // An Ollama daemon can accept TCP before its model manifest has finished
   // loading. Retry empty successful replies just like transient failures.
   for(let attempt=0;attempt<3&&value.connected&&(!Array.isArray(value.models)||value.models.length===0);attempt++){
    await new Promise(r=>window.setTimeout(r,700*(attempt+1)));
    value=await api.models();
   }
   setData(value);
   setModelStatusAt(new Date());
  }catch(e:any){
   setData((v:any)=>({...v,connected:false,error:e.message}));
  }
  try{
   const resident=await api.runningModels();
   setRunningModels(resident.models||[]);
  }catch{
   setRunningModels([]);
  }
 };
 const load=()=>{
  void refreshModelStatus();
  api.modelConfig().then(setCfg).catch(()=>{});
  api.vectorReindexStatus().then(setReindex).catch(()=>{});
 };
 useEffect(()=>{
  load();
  const statusTimer=window.setInterval(()=>void refreshModelStatus(),8000);
  const reindexTimer=window.setInterval(()=>api.vectorReindexStatus().then(setReindex).catch(()=>{}),2500);
  return()=>{window.clearInterval(statusTimer);window.clearInterval(reindexTimer)};
 },[refresh]);
 useEffect(()=>{let hideTimer:number|undefined;const onPull=(event:any)=>{const d=event.detail||{};if(!d.model||modelKey(d.model)===modelKey(activePull)){const progress=d.total?Math.min(100,Math.round(100*(d.completed||0)/d.total)):0;const line=d.status==='success'?'Загрузка завершена':d.status==='error'?('Ошибка: '+d.error):d.status==='starting'?'Подключение к Ollama…':`${d.status||'Загрузка'} · ${progress}% · ${formatBytes(d.completed||0)} / ${formatBytes(d.total||0)}`;setPullLog(prev=>[...prev,line].slice(-40));if(d.status==='success'){setPulling(false);void refreshModelStatus();if(hideTimer)window.clearTimeout(hideTimer);hideTimer=window.setTimeout(()=>setPullLog([]),6000)}if(d.status==='error')setPulling(false)}};window.addEventListener('rosh:model-pull',onPull);return()=>{window.removeEventListener('rosh:model-pull',onPull);if(hideTimer)window.clearTimeout(hideTimer)}},[activePull]);
 const save=async()=>{setSaving(true);try{setCfg(await api.saveModelConfig(cfg));setMessage('Настройки сохранены')}catch(e:any){setMessage(e.message)}finally{setSaving(false)}};
 const startPull=async(name:string)=>{const model=name.trim();if(!model)return;setActivePull(model);setPulling(true);setPullLog([`Запуск загрузки ${model}…`]);setMessage('');try{await api.pullModel(model);await refreshModelStatus();setMessage(`Модель ${model} установлена`);setPulling(false);setPullLog(prev=>[...prev,'Загрузка завершена']);window.setTimeout(()=>setPullLog([]),6000)}catch(e:any){setPullLog(prev=>[...prev,`Ошибка: ${e.message}`]);setMessage(e.message);setPulling(false)}};
 const pull=async()=>{if(!pullName.trim())return;const name=pullName.trim();setPullName('');await startPull(name)};
 const unload=async(name:string)=>{try{await api.unloadModel(name);setMessage(`${name} выгружена из памяти`);await refreshModelStatus()}catch(e:any){setMessage(e.message)}};
 const rebuild=async()=>{try{const r=await api.vectorReindex();setMessage(r.message||'Перестроение запущено');api.vectorReindexStatus().then(setReindex)}catch(e:any){setMessage(e.message)}};
 const roles=[['vision_model','Vision','Анализ фотографий и кадров'],['text_model','Текстовая модель','Описания видео, контекст и чат'],['embedding_model','Embeddings','Семантический векторный поиск']];
 const modelKey=(name:string)=>String(name||'').trim().toLowerCase().replace(/:latest$/,'');
 const installed=(name:string)=>Array.isArray(data.models)&&data.models.some((m:any)=>modelKey(m.name||m.model)===modelKey(name));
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
  <div className="section-row"><div><h3>Назначение моделей</h3><p>В списке доступны только реально установленные модели. Отсутствующие можно установить прямо здесь.</p></div></div>
  <div className="model-config-grid">{roles.map(([key,label,desc])=><div className="model-config" key={key}><span>{label}</span><small>{desc}</small><select value={cfg[key]||''} onChange={e=>setCfg({...cfg,[key]:e.target.value})}><option value={cfg[key]}>{cfg[key]} {installed(cfg[key])?'(назначена)':'(не установлена)'}</option>{installedModels.filter((m:any)=>modelKey(m.name||m.model)!==modelKey(cfg[key])).map((m:any)=><option value={m.name||m.model} key={m.name||m.model}>{m.name||m.model}</option>)}</select>{!installed(cfg[key])&&<button className="subtle-btn" disabled={!data.connected||pulling} onClick={()=>startPull(cfg[key])}>Скачать {cfg[key]}</button>}</div>)}
   <label className="model-config"><span>Whisper</span><small>Распознавание речи · Faster-Whisper CPU int8</small><select value={cfg.whisper_model} onChange={e=>setCfg({...cfg,whisper_model:e.target.value})}>{['tiny','base','small','medium','large-v3','large-v3-turbo','distil-large-v3'].map(m=><option key={m}>{m}</option>)}</select></label>
   <label className="model-config"><span>Удержание Ollama в памяти</span><small>Через выбранное время после последнего запроса Ollama автоматически выгрузит модель из RAM/VRAM. Установленные файлы на диске не удаляются.</small><select value={cfg.ollama_keep_alive||'30s'} onChange={e=>setCfg({...cfg,ollama_keep_alive:e.target.value})}>{[['10s','10 секунд'],['15s','15 секунд'],['30s','30 секунд'],['1m','1 минута'],['2m','2 минуты'],['5m','5 минут'],['0','Сразу после ответа']].map(([value,label]:any)=><option key={value} value={value}>{label}</option>)}</select></label>
   <label className="model-config"><span>Интервал кадров видео: {cfg.video_frame_interval||12} сек.</span><small>Как часто извлекать кадры для visual AI</small><input className="range-control" type="range" min="2" max="60" value={cfg.video_frame_interval||12} style={{'--range-progress':`${(((cfg.video_frame_interval||12)-2)/58)*100}%`} as any} onChange={e=>setCfg({...cfg,video_frame_interval:Number(e.target.value)})}/></label>
   <label className="model-config"><span>Максимум кадров на видео: {cfg.video_max_frames||20}</span><small>Ограничение нагрузки и длительности анализа</small><input className="range-control" type="range" min="4" max="60" value={cfg.video_max_frames||20} style={{'--range-progress':`${(((cfg.video_max_frames||20)-4)/56)*100}%`} as any} onChange={e=>setCfg({...cfg,video_max_frames:Number(e.target.value)})}/></label>
  </div>
  <div className="reindex-panel"><div><b>Переиндексация векторов</b><small>Нужна после смены embedding-модели. Повторно использует готовые описания, OCR и транскрипции — без повторного анализа фото и видео.</small>{reindex.running&&<div className="progress-track"><i style={{width:`${reindex.total?100*reindex.processed/reindex.total:0}%`}}/></div>}<small>{reindex.running?`Обработано ${reindex.processed} из ${reindex.total} · ошибок ${reindex.errors||0}`:reindex.error?`Ошибка: ${reindex.error}`:reindex.errors?`Готово с ошибками: ${reindex.errors}. ${reindex.last_error||''}`:`Модель: ${reindex.model||cfg.embedding_model}`}</small></div><button className="subtle-btn" onClick={rebuild} disabled={reindex.running||!data.connected}>Перестроить векторы</button></div>
  <button className="primary-btn save-models" onClick={save} disabled={saving}>{saving?'Сохранение…':'Сохранить настройки моделей'}</button>{message&&<div className="hint-box">{message}</div>}
 </>;
}
