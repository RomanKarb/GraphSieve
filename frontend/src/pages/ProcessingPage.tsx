// SPDX-License-Identifier: GPL-3.0-only
import {useEffect,useRef,useState} from 'react';
import {createPortal} from 'react-dom';
import {Activity,HardDrive,Pause,Play,RefreshCw,Square,X,FolderOpen,CheckCircle2,AlertCircle,Cpu,Shield,Terminal} from 'lucide-react';
import {api} from '../lib/api';

function formatEta(seconds:number){
 const value=Math.max(0,Math.round(Number(seconds)||0));
 if(value<60)return `${value} с`;
 const minutes=Math.floor(value/60),remaining=value%60;
 if(minutes<60)return `${minutes} мин ${remaining} с`;
 const hours=Math.floor(minutes/60),rest=minutes%60;
 return `${hours} ч ${rest} мин`;
}
function statusLabel(value:string){
 const labels:Record<string,string>={queued:'В очереди',processing:'Выполняется',completed:'Завершено',done:'Завершено',error:'Ошибка',failed:'Ошибка',cancelled:'Отменено',pending:'Ожидает',skipped:'Пропущено',unverified:'Не подтверждено',hashing:'Хеширование',starting:'Подготовка',metadata:'Метаданные',visual_analysis:'AI-анализ изображения',video_frames:'Извлечение кадров',transcription:'Распознавание речи',ocr:'Распознавание текста',summarization:'Сводка и структурирование',grouping:'События и локальные связи',embedding:'Векторизация',graph:'Связи и граф',retry_wait:'Повторная попытка',waiting_for_resources:'Ожидание ресурсов',waiting_for_hashes:'Подготовка файлов · хеширование',archive_grouping_batch:'Этап 9/9 · Финальная генерация ИИ-альбомов',album_stage_skipped:'Этап 9/9 · создание ИИ-альбомов отключено',stage_8_wait:'Этап 8/9 · глобальная кластеризация лиц',stage_8_blocked:'Ошибка этапа 8/9',stage_9_failed:'Ошибка этапа 9/9 · ИИ-альбомы',catalog_completed:'Обработка каталога завершена · 9/9',skipped_cached:'Уже обработан'};
 return labels[value]||value||'Неизвестно';
}
export function Processing({status,notify,askConfirm,Empty}:any){
 const [jobs,setJobs]=useState<any[]>([]);
 const [totalJobs,setTotalJobs]=useState(0);
 const [jobCounts,setJobCounts]=useState<any>({queued:0,processing:0,completed:0,error:0});
 const [hasMore,setHasMore]=useState(false);
 const [loadingMore,setLoadingMore]=useState(false);
 const [hash,setHash]=useState<any>({running:false,current:null,counts:{}});
 const [hashAudit,setHashAudit]=useState<any>({missing_core_hashes:0,missing_perceptual_hashes:0,perceptual_enabled:false,perceptual_available:false});
 const [hashBackfillBusy,setHashBackfillBusy]=useState(false);
 const [capabilities,setCapabilities]=useState<any>(null);
 const [catalogs,setCatalogs]=useState<any[]>([]);
 const [catalogCurrent,setCatalogCurrent]=useState<any>(null);
 const [controllerPaused,setControllerPaused]=useState(!!status.paused);
 const [errorOpen,setErrorOpen]=useState(false);
 const [errorKind,setErrorKind]=useState<'ai'|'hash'|'stage'>('ai');
 const [errorTitle,setErrorTitle]=useState('Ошибки AI-анализа');
 const [errorStatus,setErrorStatus]=useState('error');
 const [errorCatalogId,setErrorCatalogId]=useState<number|null>(null);
 const [errorStageIndex,setErrorStageIndex]=useState<number|null>(null);
 const [errorItems,setErrorItems]=useState<any[]>([]);
 const [errorTotal,setErrorTotal]=useState(0);
 const [errorLoading,setErrorLoading]=useState(false);
 const [errorMore,setErrorMore]=useState(false);
 const [stageSummaryOpen,setStageSummaryOpen]=useState(false);
 const [stageSummary,setStageSummary]=useState<any>(null);
 const [liveStageSummary,setLiveStageSummary]=useState<any>(null);
 const stageSummaryRequest=useRef(0);
 const loadInFlight=useRef(false);
 const [stageCatalogId,setStageCatalogId]=useState<number|null>(null);
 const [selectedStage,setSelectedStage]=useState(1);
 const [stageSummaryLoading,setStageSummaryLoading]=useState(false);
 const [stageRestartBusy,setStageRestartBusy]=useState(false);
 const [ollamaTail,setOllamaTail]=useState('');
 const [ollamaStartedAt,setOllamaStartedAt]=useState<number|null>(null);
 const [ollamaFileName,setOllamaFileName]=useState('');
 const [ollamaFullOpen,setOllamaFullOpen]=useState(false);
 const [ollamaFullOutput,setOllamaFullOutput]=useState('');
 const [ollamaDurations,setOllamaDurations]=useState<number[]>([]);
 const [clockNow,setClockNow]=useState(Date.now());
 const [ollamaNow,setOllamaNow]=useState(Date.now());
 const ollamaMediaIdRef=useRef<number|string|null>(null);
 const ollamaStartedRef=useRef<number|null>(null);
 const hasActiveProcessingClock=(
  !['catalog_completed','stage_9_failed'].includes(String(status.current?.stage||''))
  &&!!(status.current?.file_started_at||status.current?.stage_started_at||status.current?.catalog_stage_started_at)
 );
 useEffect(()=>setControllerPaused(!!status.paused),[status.paused]);
 useEffect(()=>{
  if(!hasActiveProcessingClock){
   setClockNow(Date.now());
   return;
  }
  const timer=window.setInterval(()=>setClockNow(Date.now()),1000);
  return()=>window.clearInterval(timer);
 },[hasActiveProcessingClock]);
 useEffect(()=>{
  const onOllamaEvent=(event:Event)=>{
   try{
    const data=(event as CustomEvent<any>)?.detail||{};
    if(data?.type==='ollama.generation.started'){
     const incomingId=data?.media_id??null;
     const isNewFile=incomingId!==null&&incomingId!==ollamaMediaIdRef.current;
     if(isNewFile){
      ollamaMediaIdRef.current=incomingId;
      ollamaStartedRef.current=null;
      setOllamaTail('');
      const label=String(data?.file_name||'Текущий файл');
      setOllamaFullOutput(`--- ${label} ---\n`);
     }
     const started=Number(data?.started_at||data?.generation_started_at||0)*1000||Date.now();
     if(ollamaStartedRef.current===null){
      ollamaStartedRef.current=started;
      setOllamaStartedAt(started);
     }
     setOllamaFileName(String(data?.file_name||''));
    }else if(data?.type==='ollama.generation.token'){
     const token=String(data?.token??'');
     setOllamaTail(String(data?.tail??token).slice(-1200));
     if(token){
      const fragment=(data?.thinking?'[THINKING] ':'')+token;
      setOllamaFullOutput(previous=>(String(previous||'')+fragment).slice(-400000));
     }
    }else if(data?.type==='ollama.generation.completed'&&data?.is_final){
     const duration=ollamaStartedRef.current!==null
      ?Math.max(0,(Date.now()-ollamaStartedRef.current)/1000)
      :Math.max(0,Number(data?.elapsed_seconds||0));
     setOllamaDurations(previous=>[...previous,duration].filter(value=>Number.isFinite(value)&&value>0).slice(-30));
     ollamaStartedRef.current=null;
     setOllamaStartedAt(null);
     setOllamaFullOutput(previous=>(String(previous||'')+'\n\n[Генерация завершена]').slice(-400000));
     // Keep the dialog and buffer open: the final answer is often the most useful part.
    }else if(data?.type==='ollama.generation.failed'){
     ollamaStartedRef.current=null;
     setOllamaStartedAt(null);
     const error=String(data?.error||'Ollama завершила запрос ошибкой или HTTP 400 без подробного сообщения.');
     setOllamaFullOutput(previous=>(String(previous||'')+`\n\n[Ошибка генерации: ${error}]`).slice(-400000));
     setOllamaTail(previous=>(String(previous||'')||error).slice(-1200));
    }
   }catch(error){
    console.error('GraphSieve: Ollama live output handler failed',error);
    const message=error instanceof Error?error.message:String(error||'unknown error');
    setOllamaFullOutput(previous=>(String(previous||'')+`\n[Ошибка отображения потока: ${message}]`).slice(-400000));
   }
  };
  window.addEventListener('rosh:ollama-generation',onOllamaEvent);
  return()=>window.removeEventListener('rosh:ollama-generation',onOllamaEvent);
 },[]);
 useEffect(()=>{
  if(ollamaStartedAt===null)return;
  const timer=window.setInterval(()=>setOllamaNow(Date.now()),250);
  return()=>window.clearInterval(timer);
 },[ollamaStartedAt]);
 useEffect(()=>{
  if(!errorOpen)return;
  const previousOverflow=document.body.style.overflow;
  const previousPadding=document.body.style.paddingRight;
  const scrollbarWidth=Math.max(0,window.innerWidth-document.documentElement.clientWidth);
  document.body.style.overflow='hidden';
  if(scrollbarWidth)document.body.style.paddingRight=scrollbarWidth+'px';
  return()=>{
   document.body.style.overflow=previousOverflow;
   document.body.style.paddingRight=previousPadding;
  };
 },[errorOpen]);

 const load=async()=>{
  // The stage summary can scan a large catalog. Never overlap polling passes:
  // otherwise every 5-second tick invalidates the previous still-running summary.
  if(loadInFlight.current)return;
  loadInFlight.current=true;
  try{
   const results=await Promise.allSettled([
    api.jobs(0,Math.min(500,Math.max(100,jobs.length))),
    api.hashQueue(),
    api.processingCapabilities(),
    api.processingCatalogs(),
    api.hashAudit()
   ]);
   const [pageResult,hashResult,capabilityResult,catalogResult,auditResult]=results;
   const page=pageResult.status==='fulfilled'?pageResult.value:null;
   const hashData=hashResult.status==='fulfilled'?hashResult.value:null;
   const capabilityData=capabilityResult.status==='fulfilled'?capabilityResult.value:null;
   const catalogData=catalogResult.status==='fulfilled'?(catalogResult.value||{}):null;
   const auditData=auditResult.status==='fulfilled'?auditResult.value:null;

   if(page!==null){
    const items=Array.isArray(page)?page:(Array.isArray(page.items)?page.items:[]);
    const merged=[...items,...jobs.filter((j:any)=>!items.some((item:any)=>item.id===j.id))];
    setJobs(merged);
    const total=Number(page.total??items.length);
    setTotalJobs(total);
    setHasMore(!!page.has_more||total>merged.length);
   }
   if(hashData!==null)setHash(hashData||{running:false,current:null,counts:{}});
   if(capabilityData!==null)setCapabilities(capabilityData||null);
   if(auditData!==null)setHashAudit(auditData||{missing_core_hashes:0,missing_perceptual_hashes:0,perceptual_enabled:false,perceptual_available:false});

   const nextCatalogs=catalogData
    ?(Array.isArray(catalogData.items)?catalogData.items:[])
    :catalogs;
   const nextCurrent=catalogData
    ?(catalogData.current||null)
    :catalogCurrent;
   if(catalogData){
    setCatalogs(nextCatalogs);
    setCatalogCurrent(nextCurrent);
    if(typeof catalogData.paused==='boolean')setControllerPaused(catalogData.paused);
   }
   const selectedItem=nextCatalogs.find((item:any)=>item.is_selected)||nextCatalogs.find((item:any)=>item.is_current);
   const liveCatalogId=Number(
    catalogData?.active_catalog_id||selectedItem?.id||catalogData?.current_catalog?.id||
    catalogData?.current_catalog_id||nextCurrent?.catalog_id||status.current?.catalog_id||0
   );

   // /processing/catalogs already includes the authoritative per-catalog Job aggregates.
   // Reuse that snapshot instead of issuing a second /jobs request with a different scope.
   let nextCounts:any=page&&!Array.isArray(page)?(page.counts||{}):{};
   const counterCatalog=nextCatalogs.find((item:any)=>Number(item.id)===liveCatalogId)||selectedItem;
   if(counterCatalog){
    nextCounts={
     queued:Number(counterCatalog.ai_queued||0),
     processing:Number(counterCatalog.ai_processing||0),
     completed:Number(counterCatalog.ai_completed||0),
     error:Number(counterCatalog.ai_error||0),
    };
   }
   if(pageResult.status==='fulfilled'||Object.keys(nextCounts).length)setJobCounts(nextCounts);

   const summaryRequestId=++stageSummaryRequest.current;
   if(liveCatalogId){
    if(liveStageSummary&&Number(liveStageSummary.catalogId)!==liveCatalogId)setLiveStageSummary(null);
    try{
     const progress=await api.processingStageSummary(liveCatalogId);
     if(summaryRequestId===stageSummaryRequest.current)setLiveStageSummary({catalogId:liveCatalogId,data:progress});
    }catch(error){
     // Keep the last good snapshot for this catalog on transient API failures.
     if(summaryRequestId===stageSummaryRequest.current&&Number(liveStageSummary?.catalogId)!==liveCatalogId)setLiveStageSummary(null);
     console.warn('GraphSieve: processing stage summary refresh failed',error);
    }
   }else if(summaryRequestId===stageSummaryRequest.current){
    setLiveStageSummary(null);
   }
  }catch(error){
   console.error('GraphSieve: processing dashboard refresh failed',error);
  }finally{
   loadInFlight.current=false;
  }
 };
 const loadMore=async()=>{
  if(loadingMore||!hasMore)return;
  setLoadingMore(true);
  try{
   const page=await api.jobs(jobs.length,100);
   const items=Array.isArray(page)?page:(page.items||[]);
   setJobs(v=>[...v,...items]);
   setTotalJobs(Number(page.total??totalJobs));
   setJobCounts(page.counts||jobCounts);
   setHasMore(!!page.has_more);
  }catch(e:any){notify(e.message)}finally{setLoadingMore(false)}
 };
 useEffect(()=>{load();const t=setInterval(load,5000);return()=>clearInterval(t)},[jobs.length]);
 useEffect(()=>{
  if(!hasMore||loadingMore)return;
  const node=document.getElementById('jobs-sentinel');
  if(!node)return;
  const observer=new IntersectionObserver(entries=>{if(entries.some(e=>e.isIntersecting))loadMore()},{rootMargin:'500px'});
  observer.observe(node);
  return()=>observer.disconnect();
 },[hasMore,loadingMore,jobs.length]);

 const openQueueDetails=async(statusFilter:string,title:string)=>{
  const catalogId=Number(activeCatalog?.id||0)||null;
  setErrorKind('ai');setErrorTitle(title);setErrorStatus(statusFilter);setErrorCatalogId(catalogId);
  setErrorOpen(true);setErrorLoading(true);setErrorItems([]);setErrorTotal(0);setErrorMore(false);
  try{
   const page=await api.jobs(0,200,statusFilter,catalogId||undefined);
   setErrorItems(page.items||[]);
   setErrorTotal(Number(page.total||0));
   setErrorMore(!!page.has_more);
  }catch(e:any){notify(e.message)}finally{setErrorLoading(false)}
 };
 const openCounterDetails=(statusFilter:'queued'|'processing'|'error'|'completed',title:string)=>{
  if(hasLiveStageCounts){
   const stageStatus:Record<string,string>={queued:'pending',processing:'processing',error:'failed',completed:'completed'};
   return openStageQueueDetails(stageStatus[statusFilter],title);
  }
  return openQueueDetails(statusFilter,title);
 };
 const openStageQueueDetails=async(statusFilter:string,title:string)=>{
  const catalogId=Number(activeCatalog?.id||0)||null;
  const stageIndex=Number(currentStageIndex||activeCatalog?.stage_index||0);
  if(!catalogId||stageIndex<1||stageIndex>9){notify('Не удалось определить текущий этап и каталог.');return}
  setErrorKind('stage');setErrorTitle(title);setErrorStatus(statusFilter);setErrorCatalogId(catalogId);setErrorStageIndex(stageIndex);
  setErrorOpen(true);setErrorLoading(true);setErrorItems([]);setErrorTotal(0);setErrorMore(false);
  try{
   const page=await api.processingStageJobs(0,200,statusFilter,catalogId,stageIndex);
   setErrorItems(page.items||[]);
   setErrorTotal(Number(page.total||0));
   setErrorMore(!!page.has_more);
  }catch(e:any){notify(e.message)}finally{setErrorLoading(false)}
 };
 const openHashDetails=async(statusFilter:string,title:string)=>{
  const catalogId=Number(activeCatalog?.id||0)||null;
  setErrorKind('hash');setErrorTitle(title);setErrorStatus(statusFilter);setErrorCatalogId(catalogId);
  setErrorOpen(true);setErrorLoading(true);setErrorItems([]);setErrorTotal(0);setErrorMore(false);
  try{
   const page=await api.hashJobs(0,200,statusFilter,catalogId||undefined);
   setErrorItems(page.items||[]);
   setErrorTotal(Number(page.total||0));
   setErrorMore(!!page.has_more);
  }catch(e:any){notify(e.message)}finally{setErrorLoading(false)}
 };
 const openErrors=async(kind:'ai'|'hash')=>{
  if(kind==='ai')return openQueueDetails('error','Ошибки AI-анализа');
  return openHashDetails('failed','Ошибки хеширования');
 };
 const loadMoreErrors=async()=>{
  if(errorLoading||!errorMore)return;
  setErrorLoading(true);
  try{
   const page=errorKind==='ai'
    ?await api.jobs(errorItems.length,200,errorStatus,errorCatalogId||undefined)
    :errorKind==='stage'
     ?await api.processingStageJobs(errorItems.length,200,errorStatus,errorCatalogId||undefined,errorStageIndex||undefined)
     :await api.hashJobs(errorItems.length,200,errorStatus,errorCatalogId||undefined);
   setErrorItems(v=>[...v,...(page.items||[])]);
   setErrorMore(!!page.has_more);
  }catch(e:any){notify(e.message)}finally{setErrorLoading(false)}
 };
 const retryError=async(id:number)=>{
  try{
   const result=await api.retryJob(id);
   notify(result.message||`AI-задача возвращена в очередь с этапа ${result.resume_stage||1}/9`);
   if(errorOpen){
    if(errorKind==='stage')await openStageQueueDetails('failed',errorTitle);
    else if(errorKind==='hash')await openErrors('hash');
    else await openErrors('ai');
   }
   await load();
  }catch(e:any){notify(e.message)}
 };
 const retryAllHashes=async()=>{
  try{const r=await api.retryFailedHashes();notify(r.message);await openErrors('hash');load()}
  catch(e:any){notify(e.message)}
 };
 const rebuildMissingHashes=async()=>{
  const core=Number(hashAudit.missing_core_hashes||0);
  const phash=hashAudit.perceptual_enabled&&hashAudit.perceptual_available?Number(hashAudit.missing_perceptual_hashes||0):0;
  if(!core&&!phash){notify('По проверке все обязательные хеши уже рассчитаны.');return}
  if(!await askConfirm(`Поставить в очередь недостающие хеши? Основные SHA-256/XXH3: ${core}; perceptual pHash: ${phash}. Уже обрабатываемые файлы будут пропущены. Старые AI-задачи, упавшие именно из-за ошибки perceptual_hash, будут восстановлены после готовности основных хешей.`))return;
  setHashBackfillBusy(true);
  try{
   const result=await api.rebuildMissingHashes(true);
   notify(result.message||`В очередь добавлено: ${result.queued||0}`);
   await load();
  }catch(e:any){notify(e.message)}
  finally{setHashBackfillBusy(false)}
 };
 const act=async(a:string)=>{
  if(a==='stop'&&!await askConfirm('Немедленно остановить AI- и hash-очереди? Текущие AI-запросы будут прерваны, хеширование остановится на ближайшем 4-МБ блоке. Незаконченные файлы и задания сохранятся в очереди и продолжатся после нажатия «Старт».'))return;
  try{
   const result=await api.action(a);
   if(typeof result?.paused==='boolean')setControllerPaused(result.paused);
   notify(({start:'Общая очередь запущена',pause:'Пауза запрошена для обеих очередей.',resume:'Обработка продолжена',stop:'Остановка принята. Текущие операции прерываются, незаконченные задания сохранены для продолжения.'} as any)[a]);
   load();
  }catch(e:any){notify(e.message)}
 };
 const restartCurrent=async()=>{
  const snapshot=status.current||catalogCurrent||{};
  const currentFile=snapshot.name||'текущий файл';
  const expectedJobId=Number(snapshot.job_id||0);
  if(!expectedJobId){notify('Не удалось определить ID текущей AI-задачи. Обнови страницу.');return}
  if(!await askConfirm(`Сбросить частичные результаты «${currentFile}» и запустить этот файл заново с этапа 1/9? Текущий вызов модели завершится на безопасной контрольной точке.`))return;
  try{
   const result=await api.restartCurrentAnalysis(expectedJobId);
   notify(result.message||'Текущий файл сброшен и возвращён в начало очереди');
   load();
  }catch(e:any){notify(e.message)}
 };
 const catalogAction=async(id:number,action:'start'|'pause'|'cancel')=>{
  if(action==='cancel'&&!await askConfirm('Отменить все ожидающие задачи этого каталога? Уже выполняющийся файл завершится безопасно.'))return;
  try{
   const result=await api.catalogProcessingAction(id,action);
   if(action==='pause')setControllerPaused(true);
   if(action==='start')setControllerPaused(false);
   notify(result.message||'Состояние каталога обновлено');
   load();
  }catch(e:any){notify(e.message)}
 };
 const hashCounts=hash.counts||{};
 const hashAuditMissing=Number(hashAudit.missing_core_hashes||0)+(hashAudit.perceptual_enabled&&hashAudit.perceptual_available?Number(hashAudit.missing_perceptual_hashes||0):0);
 const hashQueuePending=Number(hashCounts.pending||0);
 const hashQueueProcessing=Number(hashCounts.processing||0);
 const hashQueueDone=Number(hashCounts.done||0);
 const hashQueueFailed=Number(hashCounts.failed||0);
 const hashQueueTotal=hashQueuePending+hashQueueProcessing+hashQueueDone+hashQueueFailed;
 const hashCurrentProgress=Number(hash.current?.progress??hash.current?.progress_percent??NaN);
 const hashProgress=Number.isFinite(hashCurrentProgress)?Math.max(0,Math.min(100,hashCurrentProgress)):(hashQueueTotal>0?Math.max(0,Math.min(100,((hashQueueDone+hashQueueFailed)/hashQueueTotal)*100)):0);
 const paused=controllerPaused||!!hash.paused;
 const running=!!status.running||!!hash.running||paused||Number(jobCounts.processing||0)>0;
 const stopping=!!status.stop_requested;
 const resources=capabilities?.resources||{};
 const policy=capabilities?.settings||{};
 const freeGpuMb=resources.gpu_total_mb!=null&&resources.gpu_used_mb!=null?Math.max(0,Number(resources.gpu_total_mb)-Number(resources.gpu_used_mb)):null;
 const gpuReserveMb=Number(policy.resource_gpu_free_mb??700);
 // Per-catalog processing status is refreshed by /processing/catalogs and is
 // authoritative over the global status snapshot, which may lag one poll behind.
 const current={...(status.current||{}),...(catalogCurrent||{})};
 const activeCatalogId=Number(
  catalogs.find((c:any)=>c.is_selected)?.id||catalogs.find((c:any)=>c.is_current)?.id||current.catalog_id||0
 );
 const activeCatalog=catalogs.find((c:any)=>Number(c.id)===activeCatalogId)||catalogs.find((c:any)=>c.is_selected||c.is_current)||null;
 const liveSummaryData=liveStageSummary&&Number(liveStageSummary.catalogId)===Number(activeCatalog?.id)
  ?liveStageSummary.data:null;
 const liveStage=liveSummaryData
  ?(liveSummaryData.stages||[]).find((item:any)=>Number(item.index)===Number(current.stage_index||activeCatalog?.stage_index||1))
  :null;
 const liveStageName=current.stage_label||liveStage?.label||statusLabel(current.stage);
 const ollamaAverage=ollamaDurations.length
  ?ollamaDurations.reduce((sum,value)=>sum+value,0)/ollamaDurations.length
  :0;
 const ollamaElapsed=ollamaStartedAt!==null
  ?Math.max(0,(ollamaNow-ollamaStartedAt)/1000)
  :(ollamaDurations.length?ollamaDurations[ollamaDurations.length-1]:0);
 const ollamaRemaining=Number(liveStage?.remaining??activeCatalog?.ai_queued??0);
 const ollamaEta=ollamaAverage>0&&ollamaRemaining>0?formatEta(ollamaAverage*ollamaRemaining):'—';
 const queuedCatalogs=catalogs.filter((c:any)=>!c.is_current&&(c.has_queue||c.paused||c.has_errors));
 const currentStageIndex=Number(current.stage_index||activeCatalog?.stage_index||0);
 const stageIsHash=current.stage==='hashing'||current.stage==='waiting_for_hashes'||(!current.stage&&!!hash.running);
 const hashCardVisible=!!(hashBackfillBusy||hashAuditMissing>0||hashQueuePending>0||hashQueueProcessing>0||hash.current?.path||hash.current?.file_id);
 const stageIsAi=!!(
  current.stage&&current.stage!=='hashing'&&current.stage!=='waiting_for_hashes'
  &&currentStageIndex>=1&&currentStageIndex<=9
 );
 // The four cards describe the selected stage, matching the progress line below.
 // The global Job queue is a whole-pipeline state and stays queued between stage barriers.
 const hasLiveStageCounts=!!(stageIsAi&&liveStage&&Number(liveStage.total||0)>0);
 const isFaceStage=currentStageIndex===8;
 const faceWorkerCurrent=isFaceStage?(liveStage?.current||{}):{};
 const counts={
  // Stage 8 is one archive-wide worker, not a file-parallel queue.
  queued:hasLiveStageCounts?Number(liveStage.queued??0):Number(jobCounts.queued||0),
  processing:hasLiveStageCounts?Number(liveStage.processing??0):Number(jobCounts.processing||0),
  completed:hasLiveStageCounts?Number(liveStage.processed??(Number(liveStage.completed||0)+Number(liveStage.skipped||0))):Number(jobCounts.completed||0),
  error:hasLiveStageCounts?Number(liveStage.errors||0):Number(jobCounts.error||0),
 };
 const stageIsBlocked=current.stage==='stage_blocked'||current.stage==='stage_8_blocked'||current.stage==='stage_9_failed';
 const stageIsFailureContinue=current.stage==='stage_error_continue';
 const stageIsRetryWait=current.stage==='stage_retry_wait';
 const stageIsQueueWait=current.stage==='stage_queue_wait';
 const stageIsBarrierWait=current.stage==='stage_barrier_wait';
 const stageIsCatalogCompleted=current.stage==='catalog_completed';
 const stageIsOllama=current.stage==='waiting_for_ollama';
 const summaryStages=liveSummaryData?.stages||[];
 const totalFilesForProgress=Number(liveSummaryData?.total_files??activeCatalog?.total??0);
 const totalStageUnits=totalFilesForProgress*9;
 const completedStageUnits=summaryStages.reduce((sum:number,item:any)=>sum+Math.max(0,Number(item.estimated_processed??item.processed??0)),0);
 const overallProgress=totalStageUnits>0?Math.max(0,Math.min(100,completedStageUnits/totalStageUnits*100)):0;
 const elapsedSince=(timestamp:any)=>{
  if(timestamp===null||timestamp===undefined||timestamp==='')return null;
  const numeric=Number(timestamp);
  const startedAtMs=Number.isFinite(numeric)
   ?(numeric>100_000_000_000?numeric:numeric*1000)
   :Date.parse(String(timestamp));
  if(!Number.isFinite(startedAtMs)||startedAtMs<=0||startedAtMs>clockNow+60_000)return null;
  return Math.max(0,(clockNow-startedAtMs)/1000);
 };
 const etaSummary=liveSummaryData?.eta;
 // Stages 1-7 are catalogue-wide barriers: their clock starts when the first
 // file enters that stage. Each file clock starts separately when it is dequeued.
 // Stage 8 has its own global worker clock plus its face-worker file clock;
 // Stage 9 is a catalogue operation with no current media file.
 const currentStageIndexForClock=Number(current.stage_index||0);
 const isCatalogPipelineStage=currentStageIndexForClock>=1&&currentStageIndexForClock<=7;
 const stageElapsed=elapsedSince(
  isCatalogPipelineStage
   ?(current.catalog_stage_started_at??current.stage_started_at)
   :current.stage_started_at
 );
 const fileElapsed=isFaceStage
  ?elapsedSince(faceWorkerCurrent.file_started_at)
  :elapsedSince(current.file_started_at);
 const stageRemainingEstimate=liveStage?.eta_complete&&liveStage.eta_seconds!=null
  ?Number(liveStage.eta_seconds)
  :null;
 const currentFileRemainingEstimate=isFaceStage
  ?(liveStage?.current_file_eta_seconds!=null?Number(liveStage.current_file_eta_seconds):null)
  :(etaSummary?.current_file_complete&&etaSummary?.current_file_seconds!=null
   ?Number(etaSummary.current_file_seconds)
   :null);
 const stageEtaOverrun=Boolean(liveStage?.eta_overrun);
 const currentFileEtaOverrun=isFaceStage?Boolean(liveStage?.eta_overrun):Boolean(etaSummary?.current_file_overrun);
 const catalogEtaIsPartial=!etaSummary?.catalog_eta_complete&&etaSummary?.catalog_partial_seconds!=null;
 const catalogRemainingEstimate=etaSummary?.catalog_eta_complete&&etaSummary?.catalog_seconds!=null
  ?Number(etaSummary.catalog_seconds)
  :catalogEtaIsPartial?Number(etaSummary.catalog_partial_seconds):null;
 const catalogEtaMissingLabels=(Array.isArray(etaSummary?.catalog_eta_missing_stages)?etaSummary.catalog_eta_missing_stages:[]).map((value:string)=>{
  const labels:Record<string,string>={
   stage_1_to_7:'этапы 1–7',
   stage_8:'распознавание лиц',
   stage_9:'финальные ИИ-альбомы',
   blocked_files:'файлы, заблокированные ошибками',
  };
  return labels[value]||value;
 });
 const currentFileEtaDescription=isFaceStage
  ?'Оценка YuNet + доля пакетной AdaFace-векторизации для текущего файла'
  :current.stage==='archive_grouping_batch'
   ?'Это общий этап каталога, а не обработка отдельного файла'
   :'Остаток персональных этапов этого файла';
 const formatDuration=(seconds:number|null)=>seconds===null||!Number.isFinite(seconds)?'—':formatEta(seconds);
 const currentFileEtaBreakdownText=(Array.isArray(etaSummary?.current_file_stage_breakdown)?etaSummary.current_file_stage_breakdown:[])
  .map((item:any)=>{
   const remaining=item.remaining_seconds==null?'остаток неизвестен':formatDuration(Number(item.remaining_seconds));
   const source=item.source==='measured'?'замер':item.source==='mixed'?'частичные замеры':'модель';
   return String(item.label||('Этап '+String(item.stage_index||'?')))+': '+remaining+' ('+source+')';
  }).join(' · ');
 const currentFileEtaUncertain=Boolean(etaSummary?.current_file_eta_uncertain);
 const currentFileLabel=String(isFaceStage
  ?(faceWorkerCurrent.name||(faceWorkerCurrent.path?String(faceWorkerCurrent.path).split(/[\\/]/).pop():'')||'Ожидание файла')
  :(current.name||(current.path?String(current.path).split(/[\\/]/).pop():'')||activeCatalog?.current_file||(current.stage==='archive_grouping_batch'?'Генерация ИИ-альбомов каталога':''))
 ).trim();
 const stageTitle=stageIsBlocked
  ? `Ошибка: этап ${currentStageIndex||1}/9 остановлен`
  : stageIsFailureContinue
   ? 'Ошибка распознавания лиц · перехожу к следующему файлу'
   : stageIsRetryWait
   ? `Этап ${currentStageIndex||1}/9 · ожидается повтор`
   : stageIsQueueWait
    ? `Этап ${currentStageIndex||1}/9 · очередь следующего файла`
    : stageIsBarrierWait
     ? `Этап ${currentStageIndex||1}/9 · ожидание остальных файлов`
     : stageIsCatalogCompleted
      ? 'AI-конвейер каталога завершён'
      : stageIsOllama
    ? 'Ollama недоступна — AI-очередь приостановлена'
    : stageIsAi
     ? `Этап ${currentStageIndex||1} · ${current.stage_label||statusLabel(current.stage)}`
     : stageIsHash?'Подготовка файлов · Хеширование':'Индексация и AI-обработка';
 const stageDescription=stageIsBlocked||stageIsFailureContinue||stageIsRetryWait
  ? (current.warning||current.error||current.stage_label||'Файл отмечен ошибкой.')
  : stageIsOllama
   ? (current.warning||'Проверяю адрес Ollama и установленные модели.')
   : stageIsAi
    ? `Каталог: ${current.catalog_name||activeCatalog?.name||'—'} · ${current.name||current.path?'Файл: '+(current.name||current.path):'Ожидание очереди'} · Всего файлов: ${activeCatalog?.total??'—'}${isFaceStage&&liveStage?.worker_blocked_reason?' · '+liveStage.worker_blocked_reason:''}`
    : stageIsHash
     ? `Каталог: ${current.catalog_name||activeCatalog?.name||'—'} · ${hash.current?.path||'Подготовка файлов перед AI-анализом'}`
     : 'Подготовка файлов, контроль очереди и запуск AI-анализа.';
 const stageBadge=paused?'На паузе':stageIsBlocked?'Очередь заблокирована':stageIsFailureContinue?'Ошибка файла · очередь продолжается':stageIsRetryWait?'Ожидание повтора':stageIsQueueWait?'Ожидание следующего файла':stageIsBarrierWait?'Синхронизация этапа':stageIsCatalogCompleted?'Каталог обработан':stageIsOllama?'Ollama: проблема подключения':stageIsAi?'AI Worker активен':stageIsHash?'Hash Worker активен':'Ожидание';
 const stageBadgeClass=stageIsBlocked||stageIsFailureContinue?'error':paused||stageIsRetryWait||stageIsQueueWait||stageIsBarrierWait||current.stage==='stage_8_wait'?'queued':(stageIsAi||stageIsHash)?'completed':'queued';

 const refreshStageSummary=async(catalogId:number)=>{
  setStageSummaryLoading(true);
  try{
   const result=await api.processingStageSummary(catalogId);
   setStageSummary(result);
   setSelectedStage((current:number)=>Math.min(9,Math.max(1,current)));
  }catch(e:any){notify(e.message||'Не удалось загрузить сводку этапов')}
  finally{setStageSummaryLoading(false)}
 };
 const openStageSummary=()=>{
  const id=Number(activeCatalog?.id||catalogs.find((item:any)=>item.is_selected)?.id||catalogs[0]?.id||0);
  if(!id){notify('Сначала добавь или выбери каталог для обработки.');return}
  setStageCatalogId(id);
  setStageSummaryOpen(true);
  void refreshStageSummary(id);
 };
 useEffect(()=>{
  if(!stageSummaryOpen||!stageCatalogId)return;
  const timer=window.setInterval(()=>{void refreshStageSummary(stageCatalogId)},5000);
  return()=>window.clearInterval(timer);
 },[stageSummaryOpen,stageCatalogId]);
 const restartFromSelectedStage=async()=>{
  if(!stageCatalogId)return;
  const chosen=stageSummary?.stages?.find((item:any)=>Number(item.index)===selectedStage);
  const candidates=Number(chosen?.processed??0)+Number(chosen?.unverified??0)+Number(chosen?.errors??0);
  const prompt=selectedStage===9
   ? 'Повторно выполнить финальный этап 9 — макро-кластеризацию по Qdrant и генерацию ИИ-альбомов через Ollama? Этапы 1–8 не перезапускаются; переименованные и закреплённые альбомы сохраняются.'
   : selectedStage===8
    ? `Повторно выполнить этап 8 — глобальную кластеризацию лиц (YuNet + AdaFace 512D + HDBSCAN) для ${chosen?.total??0} фото и видео? Этапы 1–7 не запускаются; ручные подтверждения и имена сохраняются.`
    : `Перезапустить каталог с этапа ${selectedStage}/9 — «${chosen?.label||'этап'}»? Текущая операция безопасно завершит текущий запрос и остановится на ближайшей границе. Для каждого файла будут удалены результаты выбранного и всех последующих этапов; результаты предыдущих этапов сохранятся. Этапы 8 и 9 будут выполнены только после готовности предыдущих этапов.`;
  if(!await askConfirm(prompt))return;
  setStageRestartBusy(true);
  try{
   const result=await api.restartFromStage(stageCatalogId,selectedStage);
   notify(result.message||'Этап поставлен в очередь на повторный анализ');
   await refreshStageSummary(stageCatalogId);
   await load();
  }catch(e:any){notify(e.message||'Не удалось перезапустить этап')}
  finally{setStageRestartBusy(false)}
 };

 return <>
  <section className="panel processing-stage-overview processing-overview-clean">
   <div className="processing-overview-header">
    <div className="processing-overview-title">
     <h3>{stageTitle}</h3>
     <p>{stageDescription}</p>
    </div>
    <div className="processing-overview-actions">
     <span className={'badge '+stageBadgeClass}>{stageBadge}</span>
     <button className="subtle-btn" onClick={openStageSummary}><Activity size={14}/> Этапы</button>
     {!running
      ?<button className="primary-btn" onClick={()=>act('start')}><Play size={14}/> Старт</button>
      :paused
       ?<button className="primary-btn" onClick={()=>act('resume')} disabled={stopping}><Play size={14}/> Продолжить</button>
       :<button className="subtle-btn" onClick={()=>act('pause')} disabled={stopping}><Pause size={14}/> Пауза</button>}
     {running&&current.job_id&&<button className="subtle-btn" onClick={restartCurrent} disabled={stopping}><RefreshCw size={13}/> Файл заново</button>}
     {running&&<button className="subtle-btn danger-hover" onClick={()=>act('stop')} disabled={stopping}><Square size={13}/> {stopping?'Остановка…':'Стоп'}</button>}
    </div>
   </div>

   {isFaceStage&&(liveStage?.worker_blocked_reason||current.face_blocked_reason)&&(
    <div className="processing-face-stage-note" role="status">
     <b>Состояние очереди распознавания лиц</b>
     <span>{liveStage?.worker_blocked_reason||current.face_blocked_reason}</span>
    </div>
   )}
   <div className="processing-global-progress">
    <div className="processing-global-progress-head">
     <span>Общий прогресс каталога · <b>{completedStageUnits.toLocaleString('ru-RU')} / {totalStageUnits.toLocaleString('ru-RU')} этапов-файлов</b></span>
     <strong>{overallProgress.toFixed(1)}%</strong>
    </div>
    <div className="progress-track processing-global-track" role="progressbar" aria-label="Общий прогресс всех файлов по девяти этапам" aria-valuemin={0} aria-valuemax={100} aria-valuenow={overallProgress}>
     <i style={{width:overallProgress+'%'}}/>
    </div>
    <small>{totalFilesForProgress>0?(currentFileLabel||'Ожидание файла'):'Выбери каталог, чтобы увидеть общий прогресс.'}</small>
   </div>

   <div className="processing-queue-cards" aria-label={hasLiveStageCounts?'Состояние файлов текущего этапа':'Состояние очереди файлов'}>
    <button type="button" className="processing-queue-card is-queued" onClick={()=>openCounterDetails('queued','Файлы в очереди текущего этапа')}>
     <span className="processing-queue-card-icon"><FolderOpen size={17}/></span>
     <span className="processing-queue-card-content"><small>В очереди</small><b>{counts.queued.toLocaleString('ru-RU')}</b><em>{hasLiveStageCounts?'Ожидают текущий этап':'Открыть список файлов'}</em></span>
    </button>
    <button type="button" className="processing-queue-card is-processing" onClick={()=>openCounterDetails('processing','Файлы текущего этапа в работе')}>
     <span className="processing-queue-card-icon"><Activity size={17}/></span>
     <span className="processing-queue-card-content"><small>Сейчас обрабатываются</small><b>{counts.processing.toLocaleString('ru-RU')}</b><em>{hasLiveStageCounts?'На текущем этапе':'Открыть список файлов'}</em></span>
    </button>
    <button type="button" className="processing-queue-card is-errors" onClick={()=>openCounterDetails('error','Ошибки текущего этапа')}>
     <span className="processing-queue-card-icon"><AlertCircle size={17}/></span>
     <span className="processing-queue-card-content"><small>Ошибки</small><b>{counts.error.toLocaleString('ru-RU')}</b><em>{hasLiveStageCounts?'Ошибки текущего этапа':'Открыть список файлов'}</em></span>
    </button>
    <button type="button" className="processing-queue-card is-completed" onClick={()=>openCounterDetails('completed','Файлы, завершившие текущий этап')}>
     <span className="processing-queue-card-icon"><CheckCircle2 size={17}/></span>
     <span className="processing-queue-card-content"><small>Успешно</small><b>{counts.completed.toLocaleString('ru-RU')}</b><em>{hasLiveStageCounts?(Number(liveStage.skipped||0)>0?String(liveStage.completed||0)+' завершено · '+String(liveStage.skipped||0)+' пропущено':'Завершили текущий этап'):'Открыть список файлов'}</em></span>
    </button>
   </div>

   <div className="processing-live-grid">
    <div><small>Текущий файл · прошло</small><b>{fileElapsed===null?'—':formatDuration(fileElapsed)}</b><span>{current.name||current.path||'Ожидание файла'}</span></div>
    <div><small>Текущий этап · прошло</small><b>{stageElapsed===null?'—':formatDuration(stageElapsed)}</b><span>{current.stage_label||statusLabel(current.stage||'')}</span></div>
    <div>
     <small>До завершения оставшихся этапов файла · ETA</small>
     <b>{formatDuration(currentFileRemainingEstimate!==null&&Number.isFinite(currentFileRemainingEstimate)?currentFileRemainingEstimate:null)}</b>
     <span>
      {currentFileEtaOverrun?'Текущий этап превысил реальный средний замер; остаток пока неизвестен. ':currentFileEtaUncertain?'Текущий этап вышел за модельную оценку; остаток пока неизвестен. ':''}
      {currentFileEtaBreakdownText||(
       etaSummary?.current_file_complete
        ?currentFileEtaDescription+(Number(etaSummary.current_file_precision_samples||0)>0?' · '+Number(etaSummary.current_file_precision_samples)+' этапов по реальным замерам':'')+(Number(etaSummary.current_file_mathematical_fallback_stages||0)>0?' · '+Number(etaSummary.current_file_mathematical_fallback_stages)+' по модели':'')
        :'Для текущего файла пока недостаточно данных'
      )}
     </span>
    </div>
    <div>
     <small>До конца этапа · ETA</small>
     <b>{formatDuration(stageRemainingEstimate!==null&&Number.isFinite(stageRemainingEstimate)?stageRemainingEstimate:null)}</b>
     <span>
      {liveStage
       ?String(liveStage.remaining)+' файлов остаётся · '+String(liveStage.eta_estimated_files||0)+' в оценке · '+String(liveStage.eta_coverage_percent??0)+'% реальных замеров'+(stageEtaOverrun?' · текущая операция дольше среднего':'')+(liveStage.eta_uncertain?' · текущая операция вышла за модельную оценку':'')+(Number(liveStage.eta_blocked_files||0)>0?' · '+Number(liveStage.eta_blocked_files)+' заблокировано ошибками':'')
       :'Нет статистики очереди этапа'}
     </span>
    </div>
    <div>
     <small>До завершения всего каталога · ETA</small>
     <b>{catalogEtaIsPartial?'≥ ':''}{formatDuration(catalogRemainingEstimate!==null&&Number.isFinite(catalogRemainingEstimate)?catalogRemainingEstimate:null)}</b>
     <span>
      {etaSummary?.catalog_eta_complete
       ?(etaSummary.source_label||'Последовательный прогноз: этапы 1–7 → лица → ИИ-альбомы')+(etaSummary.analytics_collection_enabled?' · сбор статистики включён':' · без сбора телеметрии')
       :'Полный срок пока неизвестен'+(etaSummary?.catalog_partial_seconds!=null?' · известная часть не менее '+formatDuration(Number(etaSummary.catalog_partial_seconds)):'')+(catalogEtaMissingLabels.length?' · нет данных: '+catalogEtaMissingLabels.join(', '):'')
      }
      {Number(etaSummary?.blocked_files||0)>0?' · '+Number(etaSummary.blocked_files)+' файлов с ошибками исключены из ETA':''}
     </span>
    </div>
   </div>

   {stageIsAi&&liveStage&&<div className="processing-queue-line">
    <span>Этап {currentStageIndex||1}/9</span>
    <span>Готово: <b>{liveStage.processed??0}/{liveStage.total??totalFilesForProgress}</b></span>
    <span>В очереди: <b>{liveStage.queued??0}</b></span>
    <span>В работе: <b>{liveStage.processing??0}</b></span>
    <span>Ошибки: <b>{liveStage.errors??0}</b></span>
   </div>}

   {(stageIsBlocked||stageIsFailureContinue)&&<div className="hint-box warning" style={{marginTop:10,alignItems:'flex-start'}}>
    <AlertCircle size={16}/>
    <span><b>{current.name||'Ошибка этапа обработки'}</b><br/>{stageIsFailureContinue?'Этот файл помечен как ошибочный. Остальные файлы каталога продолжают обрабатываться. ':''}{current.error||current.warning||(stageIsBlocked?'Текущий этап заблокирован.':'Текущий файл пропущен.')}</span>
   </div>}

   {hashCardVisible&&<section className="hash-backfill-card processing-hash-compact">
    <div className="hash-backfill-row">
     <div>
      <b>Хеширование</b>
      <small>Недостаёт SHA-256 / XXH3: <strong>{Number(hashAudit.missing_core_hashes||0).toLocaleString('ru-RU')}</strong>{hashAudit.perceptual_enabled&&hashAudit.perceptual_available?<> · pHash: <strong>{Number(hashAudit.missing_perceptual_hashes||0).toLocaleString('ru-RU')}</strong></>:null}</small>
     </div>
     {hashAuditMissing>0&&<button className="subtle-btn" onClick={rebuildMissingHashes} disabled={hashBackfillBusy}><RefreshCw size={13}/> {hashBackfillBusy?'Постановка…':'Досчитать недостающие'}</button>}
    </div>
    {(hashQueuePending>0||hashQueueProcessing>0||hashQueueFailed>0||hash.current?.path)&&<div className="processing-hash-status">
     <span>{hashQueueDone.toLocaleString('ru-RU')} проверено</span><span>{hashQueueProcessing} выполняется</span><span>{hashQueuePending} в очереди</span><span>{hashQueueFailed} ошибок</span>
     {hash.current?.path&&<small>Сейчас: {hash.current.path}</small>}
    </div>}
    {hashQueueFailed>0&&<button className="subtle-btn" onClick={retryAllHashes}>Повторить ошибки хеширования</button>}
   </section>}

   {(stageIsAi&&(current.stage==='visual_analysis'||current.stage==='summarization'||current.stage==='archive_grouping_batch'))&&<div className="ollama-live-widget processing-ollama-compact">
    <div className="ollama-live-heading"><div><b>Ollama · текущий вывод</b><small>{ollamaStartedAt!==null?'Генерация выполняется':'Ожидание генерации'}</small></div></div>
    <div className="ollama-token-tail"><span>OUTPUT</span><code>{ollamaTail||'Поток токенов появится здесь…'}</code></div>
    <div className="ollama-live-actions"><button type="button" className="subtle-btn" onClick={()=>setOllamaFullOpen(true)}><Terminal size={14}/> Полный вывод</button></div>
   </div>}

   <div className="processing-resource-line">
    <Cpu size={15}/>
    <span>CPU {resources.cpu_percent??'—'}% · RAM {resources.memory_percent??'—'}% · GPU {resources.gpu_used_mb!=null?String(resources.gpu_utilization_percent??'—')+'% · '+resources.gpu_used_mb+'/'+resources.gpu_total_mb+' MB':'—'} · свободно VRAM {freeGpuMb!=null?freeGpuMb+' MB':'—'} · {resources.pressure||'нагрузка неизвестна'}</span>
   </div>
   {resources.pressure==='critical'&&policy.pause_heavy_on_pressure!==false&&<div className="hint-box" style={{marginTop:9,border:'1px solid #9a5b32',background:'#a85c2018',color:'#f4c18b',alignItems:'flex-start'}}>
    <AlertCircle size={16}/><span><b>Новые тяжёлые задачи приостановлены ограничителем ресурсов.</b> Свободной VRAM недостаточно для безопасного старта следующей операции.</span>
   </div>}
  </section>

  {ollamaFullOpen&&typeof document!=='undefined'&&document.body&&createPortal(
   <div className="ollama-output-backdrop" onClick={e=>{if(e.target===e.currentTarget)setOllamaFullOpen(false)}}>
    <section className="ollama-output-modal" role="dialog" aria-modal="true" aria-label="Полный вывод ИИ">
     <header><div><b>Полный вывод ИИ</b><small>{ollamaFileName||current?.name||'Текущий файл'} · поток хранится в памяти страницы</small></div><button type="button" className="subtle-btn" onClick={()=>setOllamaFullOpen(false)}><X size={15}/> Закрыть</button></header>
     <pre>{String(ollamaFullOutput||'Поток ещё не получен. Если Ollama вернула HTTP 400, текст ошибки появится здесь.')}</pre>
    </section>
   </div>,document.body)}
  <div className="panel" style={{padding:18,marginTop:14,marginBottom:18}}>
   <div className="panel-title">
    <div><h3>Обработка по каталогам</h3><p>Запуск другого каталога возвращает текущий файл в очередь на ближайшей безопасной точке.</p></div>
    <button className="subtle-btn" onClick={load}><RefreshCw size={14}/> Обновить</button>
   </div>
   <div className="catalog-list" style={{marginTop:14}}>
    {queuedCatalogs.length===0?<Empty icon={FolderOpen} title="Очередь каталогов пуста" desc="Здесь отображаются только каталоги в очереди, на паузе или заблокированные ошибкой. Активно обрабатываемый каталог показан только в верхней карточке."/>:queuedCatalogs.map((c:any)=>{
     const queueCount=Number(c.hash_pending||0)+Number(c.hash_processing||0)+Number(c.ai_queued||0)+Number(c.ai_processing||0);
     const done=Number(c.ai_completed||0);
     const stageIndex=Math.max(1,Math.min(9,Number(c.stage_index||1)));
     const barWidth=stageIndex/9*100;
     const stateLabel=c.paused?'На паузе':c.is_blocked?'Ошибка этапа':'Ожидает запуска';
     return <div className="catalog-row" key={c.id} style={{alignItems:'flex-start'}}>
      <div className="catalog-icon"><FolderOpen size={18}/></div>
      <div className="catalog-info" style={{minWidth:0}}>
       <b>{c.name}</b>
       <small title={c.path}>{c.path}</small>
       <div style={{display:'flex',gap:12,flexWrap:'wrap',marginTop:7,fontSize:9,color:'#8b97aa'}}>
        <span>Хеши: {c.hash_done||0} готово · {c.hash_pending||0} в очереди · {c.hash_processing||0} сейчас</span>
        <span>AI: {c.ai_completed||0} готово · {c.ai_queued||0} в очереди · {c.ai_processing||0} в работе · {c.ai_error||0} ошибок</span>
       </div>
       {(queueCount>0||c.has_errors)&&<div className="catalog-current-stage">
        <div className="progress-meta"><span>{c.is_blocked?'Заблокирован следующий этап':c.hash_pending?'Ожидает хеширования':'Ожидает AI-анализа'}</span><b>Следующий: {c.stage_index||1}/9</b></div>
        <div className="progress-track"><i style={{width:barWidth+'%'}}/></div>
        {c.is_blocked&&<small style={{display:'block',marginTop:7,color:'var(--danger,#ef4444)',overflowWrap:'anywhere'}}><b>{c.blocked_file||'Ошибка этапа'}:</b> {c.blocked_error||'Этап остановлен'}</small>}
       </div>}
      </div>
      <div className="catalog-actions" style={{display:'flex',gap:6,flexWrap:'wrap',justifyContent:'flex-end'}}>
       {c.is_blocked
        ? <button className="primary-btn" onClick={()=>retryError(Number(c.blocked_job_id))} disabled={!c.blocked_job_id}><RefreshCw size={13}/> Повторить этап</button>
        : <button className="primary-btn" onClick={()=>catalogAction(c.id,'start')}><Play size={13}/> Старт</button>}
       <button className="subtle-btn danger-hover" onClick={()=>catalogAction(c.id,'cancel')}><X size={13}/> Отменить</button>
      </div>
      <span className={`badge ${c.is_blocked?'error':'queued'}`}>{stateLabel}</span>
     </div>
    })}
   </div>
  </div>

  <div className="section-row">
   <div><h3>Последние AI-задачи</h3><p>Всего задач: {totalJobs.toLocaleString('ru-RU')} · список обновляется автоматически.</p></div>
   <button className="subtle-btn" onClick={load}><RefreshCw size={15}/> Обновить</button>
  </div>
  <div className="jobs-list">
   {jobs.length===0?<Empty icon={Activity} title="Очередь AI пуста" desc="После завершения хеширования и включения автоанализа задачи появятся здесь."/>:
    jobs.map(j=><div className="job-row" key={j.id}>
     <div className={`job-status ${j.status}`}><Activity size={16}/></div>
     <div className="job-name"><b>{j.file}</b><small>{statusLabel(j.stage)} {j.error&&'· '+j.error}</small></div>
     <span className={`badge ${j.status}`}>{statusLabel(j.status)}</span>
     {j.status==='error'&&<button className="subtle-btn" onClick={()=>retryError(j.id)}>Повторить</button>}
    </div>)}
  </div>
  {hasMore&&<div id="jobs-sentinel" className="jobs-sentinel">{loadingMore?'Загружаю следующие задачи…':'Прокрути ниже для загрузки следующих задач'}</div>}

  {stageSummaryOpen&&createPortal(<div className="modal-backdrop processing-error-backdrop" onClick={()=>setStageSummaryOpen(false)}>
   <section className="detail-modal processing-error-modal" role="dialog" aria-modal="true" aria-labelledby="processing-stage-summary-title" onClick={(e:any)=>e.stopPropagation()}>
    <header className="processing-error-header">
     <div>
      <div className="eyebrow">PIPELINE DIAGNOSTICS</div>
      <h2 id="processing-stage-summary-title">Сводка этапов обработки</h2>
      <p>Реальные статусы задач и результаты worker. Whisper применяется к видео, OCR — к изображениям и кадрам видео. Новые задачи остаются на этапе 1; перезапускаются только уже начатые файлы.</p>
     </div>
     <button className="subtle-btn processing-error-close" onClick={()=>setStageSummaryOpen(false)} aria-label="Закрыть сводку"><X size={16}/></button>
    </header>
    <div className="processing-error-scroll" style={{padding:18}}>
     <label style={{display:'grid',gap:7,marginBottom:14}}>
      <span className="muted">Каталог</span>
      <select className="dialog-input" value={stageCatalogId||''} onChange={e=>{const id=Number(e.target.value);setStageCatalogId(id);void refreshStageSummary(id)}}>
       {catalogs.map((item:any)=><option key={item.id} value={item.id}>{item.name}</option>)}
      </select>
     </label>
     {!!stageSummary?.current?.warning&&<div className="hint-box" style={{marginBottom:14,alignItems:'flex-start',border:'1px solid rgba(239,68,68,.35)',background:'rgba(239,68,68,.07)'}}>
      <AlertCircle size={16}/>
      <div><b>{stageSummary.current.stage_label||'Ошибка Ollama'}</b><div style={{marginTop:4,overflowWrap:'anywhere'}}>{stageSummary.current.warning}</div></div>
     </div>}
     {(()=>{
      const faceStage=(stageSummary?.stages||[]).find((item:any)=>Number(item.index)===8);
      if(!faceStage||faceStage.state==='skipped')return null;
      const download=faceStage.model_download||{};
      return <div className="hint-box" style={{marginBottom:14,alignItems:'flex-start',border:'1px solid rgba(232,121,50,.28)'}}>
       <Activity size={16}/>
       <div style={{minWidth:0}}>
        <b>Face Worker · YuNet / AdaFace / HDBSCAN</b>
        <div style={{display:'flex',gap:12,flexWrap:'wrap',marginTop:5,fontSize:11}}>
         <span>Worker: <b>{faceStage.worker_running?'работает':'не запущен'}</b></span>
         <span>Модели: <b>{faceStage.models_ready?'проверены':'не подтверждены'}</b></span>
         {download.status==='downloading'&&<span>Загрузка моделей: <b>{download.progress??0}%</b></span>}
         {download.status==='error'&&<span>Загрузка: <b>ошибка</b></span>}
        </div>
        {!!faceStage.worker_error&&<div style={{marginTop:6,overflowWrap:'anywhere',color:'var(--danger,#ef4444)'}}><b>Последняя ошибка worker:</b> {faceStage.worker_error}</div>}
        {!!download.error&&<div style={{marginTop:5,overflowWrap:'anywhere'}}><b>Модели:</b> {download.error}</div>}
        {faceStage.current?.stage_label&&<div style={{marginTop:5,color:'var(--muted)'}}>Сейчас: {faceStage.current.stage_label} · {faceStage.current.name||faceStage.current.path||'текущая операция'}</div>}
       </div>
      </div>;
     })()}
     <div className="hint-box" style={{marginBottom:14}}>
      <b>{stageSummary?.total_files??'—'}</b>
      <span>Файлов в выбранном каталоге · сводка обновляется каждые 5 секунд.</span>
     </div>
     {!!stageSummary?.unattributed_errors?.count&&<div className="hint-box" style={{marginBottom:14,alignItems:'flex-start',border:'1px solid rgba(245,158,11,.35)',background:'rgba(245,158,11,.07)'}}>
      <AlertCircle size={16}/>
      <div style={{minWidth:0}}>
       <b>{stageSummary.unattributed_errors.count} старых ошибок без достоверного этапа</b>
       <div style={{marginTop:4}}>Старая очередь перезаписывала номер шага при переводе задачи в статус «Ошибка». Поэтому эти ошибки не приписываются этапу 1 или любому другому без подтверждения.</div>
       {(stageSummary.unattributed_errors.items||[]).slice(0,5).map((item:any,index:number)=><div key={index} style={{marginTop:7,fontSize:11,overflowWrap:'anywhere'}}>
        <b>{item.file}</b> · сохранённый этап: {item.stage}<br/>{item.message}
       </div>)}
      </div>
     </div>}
     {stageSummaryLoading&&!stageSummary?<div className="photos-loading">Загружаю статистику…</div>:<div style={{display:'grid',gap:9}}>
      {(stageSummary?.stages||[]).map((stage:any)=>(
       <button key={stage.index} type="button" onClick={()=>setSelectedStage(Number(stage.index))}
        style={{textAlign:'left',padding:13,borderRadius:12,border:selectedStage===Number(stage.index)?'1px solid var(--accent, #e87932)':'1px solid var(--line, rgba(148,163,184,.18))',background:selectedStage===Number(stage.index)?'rgba(232,121,50,.09)':'rgba(15,23,42,.35)',color:'inherit',cursor:'pointer'}}>
        <div style={{display:'flex',justifyContent:'space-between',gap:12,alignItems:'center'}}>
         <span style={{display:'flex',alignItems:'center',gap:8,minWidth:0}}>
          <b>{stage.index}. {stage.label}</b>
          {stage.state_label&&stage.state_label!=='Доступен'&&stage.state_label!=='Выполняется'&&<small className="muted">{stage.state_label}</small>}
         </span>
         <span className="badge">{stage.state==='waiting_previous_stage'?'Ожидание':String(stage.progress)+'%'}</span>
        </div>
        <div className="progress-track" style={{marginTop:9}}><i style={{width:`${stage.progress}%`}}/></div>
        <div style={{display:'flex',flexWrap:'wrap',gap:12,marginTop:8,fontSize:12,color:'var(--muted, #94a3b8)'}}>
         {stage.state!=='waiting_previous_stage'&&<span>Обработано подтверждённо: <b>{stage.processed}</b></span>}
         {stage.state==='waiting_previous_stage'&&<span>Запуск после этапа <b>{stage.waiting_for_stage??(Number(stage.index)-1)}</b></span>}
         {Number(stage.inferred)>0&&<span>По текущему/старому статусу: <b>{stage.inferred}</b></span>}
         <span>Осталось: <b>{stage.remaining}</b></span>
         <span>В очереди: <b>{stage.queued}</b></span>
         <span>В работе: <b>{stage.processing}</b></span>
         <span>Ошибки: <b>{stage.errors}</b></span>
         {Number(stage.skipped)>0&&<span>Пропущено: <b>{stage.skipped}</b></span>}
         {Number(stage.waiting_previous_stage_count)>0&&<span>Ожидает этап {stage.waiting_for_stage??(Number(stage.index)-1)}: <b>{stage.waiting_previous_stage_count}</b></span>}
         {Number(stage.unverified)>0&&<span>Не проверено (старые задачи): <b>{stage.unverified}</b></span>}
         {stage.state==='waiting_previous_stage'?<span>ETA: <b>После предыдущего этапа</b></span>:<span>ETA: <b>{stage.eta_complete&&stage.eta_seconds!=null?formatEta(Number(stage.eta_seconds)):(Number(stage.eta_coverage_percent||0)+'% данных')}</b></span>}
        </div>
        {!!stage.error_samples?.length&&<div style={{marginTop:9,padding:9,borderRadius:8,background:'rgba(239,68,68,.08)',fontSize:11,color:'var(--muted, #94a3b8)'}}>
         {stage.error_samples.map((item:any,index:number)=><div key={index}><b>{item.file}:</b> {item.message}</div>)}
        </div>}
       </button>
      ))}
     </div>}
     <div style={{display:'flex',justifyContent:'space-between',alignItems:'center',gap:12,flexWrap:'wrap',marginTop:16}}>
      <small className="muted">Порядок: 6 — векторизация/Qdrant → 7 — граф связей KùzuDB → 8 — глобальная кластеризация лиц → 9 — макро-кластеризация и ИИ-альбомы.</small>
      <button className="primary-btn" onClick={restartFromSelectedStage} disabled={!stageSummary||stageRestartBusy||!stageCatalogId||stageSummary?.stages?.find((item:any)=>Number(item.index)===selectedStage)?.state==='waiting_previous_stage'}>
       <RefreshCw size={14}/> {stageRestartBusy?'Постановка в очередь…':stageSummary?.stages?.find((item:any)=>Number(item.index)===selectedStage)?.state==='waiting_previous_stage'?`Ожидает этап ${selectedStage-1}`:`Начать с этапа ${selectedStage}`}
      </button>
     </div>
    </div>
   </section>
  </div>,document.body)}
  {errorOpen&&createPortal(<div className="modal-backdrop processing-error-backdrop" onClick={()=>setErrorOpen(false)}>
   <section className="detail-modal processing-error-modal" role="dialog" aria-modal="true" aria-labelledby="processing-error-title" onClick={(e:any)=>e.stopPropagation()}>
    <header className="processing-error-header">
     <div>
      <div className="eyebrow">{errorKind==='stage'?'PIPELINE STAGE DETAILS':errorKind==='ai'?'AI TASK ERRORS':'HASH QUEUE ERRORS'}</div>
      <h2 id="processing-error-title">{errorTitle}</h2>
      <p>{errorKind==='stage'?`Этап ${errorStageIndex}/9 · ${liveStageName}. `:errorKind==='ai'?`Каталог: ${activeCatalog?.name||'все доступные каталоги'} · статус: ${statusLabel(errorStatus)}. `:''}Всего файлов: {errorTotal}. Список обновляется из реальной очереди обработки.</p>
     </div>
     <button className="subtle-btn processing-error-close" onClick={()=>setErrorOpen(false)} aria-label="Закрыть окно ошибок"><X size={16}/></button>
    </header>
    {errorKind==='hash'&&errorStatus==='failed'&&errorTotal>0&&<div className="processing-error-toolbar"><button className="subtle-btn" onClick={retryAllHashes}>Повторить все ошибки хеширования</button></div>}
    <div className="processing-error-scroll">
     {errorLoading&&!errorItems.length?<div className="photos-loading">Загружаю список…</div>:!errorItems.length?<Empty icon={CheckCircle2} title="Записей нет" desc="Для выбранного каталога и статуса задач не найдено."/>:
      <div className="processing-error-list">
       {errorItems.map((item:any)=><article className="processing-error-item" key={item.id}>
        <div className="processing-error-heading"><b>{item.file}</b><span className={`badge ${item.status==='error'||item.status==='failed'?'error':item.status==='completed'||item.status==='done'?'completed':'queued'}`}>{statusLabel(item.status||item.stage||'pending')}</span></div>
        {item.path&&<small className="processing-error-path">{item.path}</small>}
        {(item.error||errorStatus==='error'||errorStatus==='failed')&&<pre>{item.error||'Worker не сохранил подробное сообщение ошибки.'}</pre>}
        <div className="processing-error-footer"><small>Этап: {statusLabel(item.stage||'hashing')} · попыток: {item.attempts??'—'} · ID задачи: {item.id}</small>
         {(errorKind==='ai'&&errorStatus==='error'||errorKind==='stage'&&errorStatus==='failed'&&errorStageIndex!==8&&errorStageIndex!==9)&&<button className="subtle-btn" onClick={()=>retryError(item.id)}>Повторить</button>}
        </div>
       </article>)}
      </div>}
     {errorMore&&<button className="subtle-btn processing-error-more" disabled={errorLoading} onClick={loadMoreErrors}>{errorLoading?'Загружаю…':'Показать следующие ошибки'}</button>}
    </div>
   </section>
  </div>,document.body)}
 </>;
}
