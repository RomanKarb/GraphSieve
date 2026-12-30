// SPDX-License-Identifier: GPL-3.0-only
import {useEffect,useState} from 'react';
import {Square,Play,Sparkles,RefreshCw,Database,ChevronLeft,Network,ChevronRight,Video,Image as ImageIcon,FolderOpen} from 'lucide-react';
import {api} from '../lib/api';

export function Graph({askConfirm}:any){
 const [tree,setTree]=useState<any>(null);
 const [stack,setStack]=useState<any[]>([]);
 const [status,setStatus]=useState<any>({status:'idle',active:false,processed:0,total:0});
 const [busy,setBusy]=useState(false);
 const [message,setMessage]=useState('');
 const [pageOffset,setPageOffset]=useState(0);
 const current=stack.length?stack[stack.length-1]:null;
 const parentId=current?.id||'';
 const load=async(id=parentId,offset=0,append=false)=>{
  const result=await api.graphHierarchy(id,offset,48);
  setTree((previous:any)=>append&&previous?{
   ...result,
   children:[...(previous.children||[]),...(result.children||[])],
   files:[...(previous.files||[]),...(result.files||[])],
  }:result);
  setPageOffset(offset);
  return result;
 };
 const refreshStatus=async()=>{
  try{
   const next=await api.graphBuildStatus();
   setStatus((previous:any)=>{
    if(next.processed!==previous.processed || next.status!==previous.status) {
     window.setTimeout(()=>load(parentId,0,false).catch(()=>{}),0);
    }
    return next;
   });
  }catch(e:any){setMessage(e.message||'Не удалось получить состояние построения графа.')}
 };
 useEffect(()=>{
  const timer=window.setInterval(()=>{refreshStatus()},2500);
  return()=>window.clearInterval(timer);
 },[parentId]);
 const runBuild=async(payload:{resume?:boolean;incremental?:boolean})=>{
  setBusy(true);setMessage('');
  try{
   const result=await api.startGraphBuild(payload);
   setMessage(result.message||'Построение запущено.');
   await refreshStatus();
  }catch(e:any){setMessage(e.message||'Не удалось запустить построение.')}
  finally{setBusy(false)}
 };
 const stopBuild=async()=>{
  setBusy(true);
  try{const result=await api.stopGraphBuild();setMessage(result.message||'Останавливаю построение…');await refreshStatus()}
  catch(e:any){setMessage(e.message||'Не удалось остановить построение.')}
  finally{setBusy(false)}
 };
 const cleanup=async()=>{
  if(!await askConfirm('Удалить из Kuzu узлы медиафайлов, каталогов и AI-групп, которых больше нет в библиотеке? Исходные файлы и актуальные записи не затрагиваются.'))return;
  setBusy(true);
  try{
   const result=await api.cleanupGraph();
   setMessage(`Очистка завершена: удалено медиа — ${result.removed_media||0}, каталогов — ${result.removed_catalogs||0}, AI-групп — ${result.removed_ai_clusters||0}, прочих узлов — ${result.removed_orphan_nodes||0}.`);
   await load(parentId,0,false);
  }catch(e:any){setMessage(e.message||'Не удалось очистить граф.')}
  finally{setBusy(false)}
 };
 const cleanupLegacy=async()=>{
  if(!await askConfirm('Удалить старый плоский граф из Kuzu: старые темы, каталоги, события, места, группы и связи. Медиаузлы, уже подключённые к новой AI-иерархии, и все AI-группы сохранятся. Оригинальные фото и видео не удаляются. Продолжить?'))return;
  setBusy(true);
  try{
   const result=await api.cleanupLegacyGraph();
   setMessage(`Старый плоский граф удалён: ${result.removed_legacy_nodes||0} старых узлов, включая ${result.removed_media_nodes||0} старых медиаузлов. Сохранено медиаузлов новой AI-иерархии: ${result.preserved_ai_media_nodes||0}. AI-групп осталось: ${result.remaining_ai_clusters||0}.`);
   await load(parentId,0,false);
  }catch(e:any){setMessage(e.message||'Не удалось удалить старый плоский граф.')}
  finally{setBusy(false)}
 };
 const openGroup=(item:any)=>setStack((previous:any[])=>[...previous,item]);
 const goRoot=()=>setStack([]);
 const goBack=()=>setStack((previous:any[])=>previous.slice(0,-1));
 const canResume=['stopped','interrupted','error'].includes(status.status);
 const built=Number(tree?.overview?.ai_groups||0)>0;
 const children=tree?.children||[];
 const files=tree?.files||[];
 const hasMore=!!(tree?.has_more_children||tree?.has_more_files);
 const pct=Math.max(0,Math.min(100,Number(status.percent||0)));
 return <>
  <div className="graph-intro graph-ai-intro">
   <div>
    <h2>Иерархический граф знаний</h2>
    <p>AI группирует материалы по содержанию и метаданным. Открывай только нужные ветки — вся библиотека не загружается в браузер.</p>
    <div className="graph-metrics">
     <span><b>{tree?.overview?.media_nodes??0}</b> файлов в Kuzu</span>
     <span><b>{tree?.overview?.ai_groups??0}</b> AI-групп</span>
     <span><b>{tree?.total_children??0}</b> групп в этом разделе</span>
     <span><b>{tree?.total_files??0}</b> файлов в этом разделе</span>
    </div>
   </div>
   <div className="graph-ai-actions">
    {status.active
      ? <button className="subtle-btn danger-btn" onClick={stopBuild} disabled={busy}><Square size={15}/> Остановить</button>
      : canResume
       ? <button className="primary-btn" onClick={()=>runBuild({resume:true})} disabled={busy}><Play size={15}/> Продолжить</button>
       : !built
        ? <button className="primary-btn" onClick={()=>runBuild({})} disabled={busy}><Sparkles size={15}/> Построить AI-граф</button>
        : <button className="primary-btn" onClick={()=>runBuild({incremental:true})} disabled={busy}><Sparkles size={15}/> Добавить новые файлы</button>}
    {built&&!status.active&&<button className="subtle-btn" onClick={()=>runBuild({})} disabled={busy}><RefreshCw size={15}/> Перестроить полностью</button>}
    <button className="subtle-btn" onClick={cleanupLegacy} disabled={busy||status.active}><Database size={15}/> Удалить старый плоский граф</button>
    <button className="subtle-btn" onClick={cleanup} disabled={busy||status.active}><Database size={15}/> Очистить осиротевшие</button>
    <button className="subtle-btn" onClick={()=>load(parentId,0,false)} disabled={busy}><RefreshCw size={15}/> Обновить</button>
   </div>
  </div>
  {(status.active||status.status==='stopped'||status.status==='interrupted'||status.status==='error')&&
   <div className="graph-build-status">
    <div className="graph-build-status-top">
     <b>{status.status==='running'?'AI строит иерархию':status.status==='stopped'?'Построение остановлено':status.status==='interrupted'?'Построение прервано перезапуском':status.status==='error'?'Ошибка построения':'Состояние графа'}</b>
     <span>{status.processed||0} / {status.total||0} файлов · {pct}%</span>
    </div>
    <div className="progress-track"><i style={{width:`${pct}%`}}/></div>
    <small>Каталогов обработано: {status.catalogs_processed||0} / {status.catalogs_total||0} · Модель: {status.model||'—'} · Режим: {status.mode==='incremental'?'добавление новых файлов':'полное построение'}</small>
    {status.error&&<small className="service-error">{status.error}</small>}
   </div>}
  {message&&<div className="hint-box graph-ai-message">{message}</div>}
  <div className="graph-breadcrumbs">
   <button className="subtle-btn" onClick={goRoot} disabled={!stack.length}>Корень графа</button>
   {stack.map((item:any,index:number)=><span key={item.id} className="graph-crumb">
    <span>›</span><button className="subtle-btn" onClick={()=>setStack((previous:any[])=>previous.slice(0,index+1))}>{item.name}</button>
   </span>)}
   {stack.length>0&&<button className="subtle-btn" onClick={goBack}><ChevronLeft size={14}/> Назад</button>}
  </div>
  {current?.summary&&<div className="graph-current-summary"><b>{current.name}</b><span>{current.summary}</span></div>}
  <div className="graph-tree-grid">
   {children.map((item:any)=>(
    <button type="button" className="graph-tree-card" key={item.id} onClick={()=>openGroup(item)}>
     <span className="graph-tree-card-icon"><Network size={20}/></span>
     <span className="graph-tree-card-body"><b>{item.name}</b><small>{item.summary||'AI-группа'}</small>
      <span className="graph-tree-card-meta">{item.child_groups? `${item.child_groups} подгрупп`:''}{item.child_groups&&item.file_count?' · ':''}{item.file_count?`${item.file_count} файлов`:''}{!item.child_groups&&!item.file_count?'Открыть группу':''}</span>
     </span>
     <ChevronRight size={17}/>
    </button>
   ))}
  </div>
  {files.length>0&&<div className="graph-file-list">
   <div className="graph-file-list-title"><b>Файлы в группе</b><span>{tree?.total_files??files.length}</span></div>
   {files.map((item:any)=>(
    <div className="graph-file-row" key={item.id}>
     <span className="graph-file-icon">{item.media_type==='video'?<Video size={17}/>:<ImageIcon size={17}/>}</span>
     <span className="graph-file-info"><b>{item.name}</b><small>{item.path}</small></span>
     <a className="subtle-btn" href={`/api/media/${item.id}/content`} target="_blank" rel="noreferrer">Открыть</a>
    </div>
   ))}
  </div>}
  {hasMore&&<div className="graph-load-more">
   <button className="subtle-btn" onClick={()=>load(parentId,pageOffset+48,true)} disabled={busy}>Загрузить ещё 48</button>
  </div>}
  {!children.length&&!files.length&&<div className="graph-empty graph-ai-empty">
   {!built
    ? <><Sparkles size={28}/><b>Граф ещё не построен</b><span>Запусти AI-построение. Группы будут создаваться по мере анализа каталогов.</span></>
    : <><FolderOpen size={28}/><b>{current?'В этой группе пока нет дочерних узлов':'В библиотеке пока нет корневых AI-групп'}</b><span>{current?'Вернись на уровень выше или обнови построение.':'Добавь каталоги или запусти обновление графа.'}</span></>}
  </div>}
 </>;
}
