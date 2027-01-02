// SPDX-License-Identifier: GPL-3.0-only
import {useEffect,useMemo,useRef,useState,type FormEvent} from 'react';
import {createPortal} from 'react-dom';
import {BrowserRouter,useLocation,useNavigate,Routes,Route,Navigate} from 'react-router-dom';
import {AnimatePresence,motion} from 'framer-motion';
import {Activity,Archive,CalendarDays,ChevronDown,ChevronLeft,ChevronRight,Clapperboard,Command,Database,FolderPlus,GalleryHorizontal,HardDrive,Images,LayoutDashboard,Network,Pause,Play,Plus,RefreshCw,Search,Settings, Sparkles,Square,Tags,Video, Music2, X, Trash2, Image as ImageIcon, FolderOpen, CheckCircle2, AlertCircle, Cpu, Zap, Menu, MessageSquare, SlidersHorizontal, MapPinned, UserRound, Clock3, Copy, LogOut, Users, Shield, Globe2, Server, LockKeyhole, Smartphone, Monitor, Eye, EyeOff, Heart, FileImage, UploadCloud, ScanFace} from 'lucide-react';
import {api, getAccessToken} from './lib/api';
import appVersion from '../../version.json';
import {I18nProvider,useI18n} from './i18n';
import {Page,PAGE_PATHS,LEGACY_PATHS,pageFromPath,nav,activePageTitle,pageSubtitle} from './navigation';
import {clearPhotoImageCache,setPhotoImageCacheLimitMB,setMediaLoadingPaused,setMediaImageConcurrency,PhotoTiles,VirtualPhotoMonth,VirtualPhotoDay,PhotoViewer} from './components/PhotoArchive';
import {MapPage} from './pages/MapPage';
import {Processing} from './pages/ProcessingPage';
import {Models} from './pages/ModelsPage';
import {Graph} from './pages/GraphPage';
import {FacesPage} from './pages/FacesPage';
import {FaceRecognitionSettingsPage} from './pages/FaceRecognitionSettingsPage';
import {MCPSettingsPage} from './pages/MCPSettingsPage';
import {AnalyticsSettings} from './pages/AnalyticsSettingsPage';
type DialogRequest={kind:'confirm'|'input';message:string;resolve:(value:any)=>void};
function askConfirm(message:string):Promise<boolean>{return new Promise(resolve=>window.dispatchEvent(new CustomEvent('rosh:dialog-request',{detail:{kind:'confirm',message,resolve}})));}
function askInput(message:string):Promise<string|null>{return new Promise(resolve=>window.dispatchEvent(new CustomEvent('rosh:dialog-request',{detail:{kind:'input',message,resolve}})));}

function AppShell(){
  const navigate=useNavigate();
  const location=useLocation();
  const {t}=useI18n();
  const page=pageFromPath(location.pathname);
  const setPage=(next:Page)=>navigate(PAGE_PATHS[next]);
  const [data,setData]=useState<any>(null);
  const [toast,setToast]=useState('');
  const [sharedViewer,setSharedViewer]=useState<any>(null);
  const [dialog,setDialog]=useState<DialogRequest|null>(null);const [dialogValue,setDialogValue]=useState('');const [updateNotice,setUpdateNotice]=useState<any>(null);
  const [rollbackOffer,setRollbackOffer]=useState<any>(null);
  const [updateFlow,setUpdateFlow]=useState<any>(()=>{try{const saved=JSON.parse(window.localStorage.getItem('graphsieve:update-flow')||'null');if(saved?.status==='installing'&&saved?.attemptId)return saved}catch{}return {status:'idle',version:'',message:''}});
  const updateFlowRef=useRef<any>(updateFlow);updateFlowRef.current=updateFlow;
  const updateDisconnectedRef=useRef(false);
  const updateVerificationRef=useRef(false);
  const updateReloadTimerRef=useRef<number|undefined>(undefined);
  const updateAttemptStorageKey='graphsieve:update-active-attempt';
  const rememberUpdateAttempt=(attemptId:string)=>{try{if(attemptId)window.sessionStorage.setItem(updateAttemptStorageKey,attemptId)}catch{}};
  const isCurrentTabUpdate=(value:any)=>{try{const active=window.sessionStorage.getItem(updateAttemptStorageKey);return !!active&&(active==='pending'||!value?.attempt_id||active===String(value.attempt_id))}catch{return false}};
  useEffect(()=>{
    try{
      if(updateFlow.status==='installing')window.localStorage.setItem('graphsieve:update-flow',JSON.stringify(updateFlow));
      else window.localStorage.removeItem('graphsieve:update-flow');
    }catch{}
  },[updateFlow]);
  useEffect(()=>{
    // Completion may arrive through the normal authenticated handler or the
    // pre-auth resume overlay. Both paths must trigger the same client refresh.
    if(updateFlow.status!=='complete')return;
    try{window.sessionStorage.setItem('graphsieve:update-refresh-attempts','0')}catch{}
    const timer=window.setTimeout(()=>{
      const target=new URL(window.location.href);
      target.searchParams.set('gs-updated',String(Date.now()));
      window.location.replace(target.toString());
    },900);
    return()=>window.clearTimeout(timer);
  },[updateFlow.status,updateFlow.attemptId]);

  const [mobile,setMobile]=useState(false);
  const [workspaceOpen,setWorkspaceOpen]=useState(false);
  const [query,setQuery]=useState('');
  const [status,setStatus]=useState<any>({});
  const [refresh,setRefresh]=useState(0);
  const [user,setUser]=useState<any>(null);
  const [adultAccess,setAdultAccess]=useState<any>(null);
  const [adultToggleBusy,setAdultToggleBusy]=useState(false);
  const [authReady,setAuthReady]=useState(false);
  const [setupRequired,setSetupRequired]=useState(false);
  const [quickSetup,setQuickSetup]=useState(false);const [initNotice,setInitNotice]=useState<any>(null);
  const [tokenEpoch,setTokenEpoch]=useState(0);
  const notify=(s:string)=>{setToast(s);window.setTimeout(()=>setToast(''),3200)};
  const toggleAdultAccess=async()=>{
    if(adultToggleBusy)return;
    setAdultToggleBusy(true);
    try{
      const current=await api.adultStatus();
      if(!current.can_view_adult)throw new Error('Владелец не предоставил этому аккаунту доступ к 18+.');
      if(current.unlocked){
        await api.lockAdult();
        setAdultAccess(await api.adultStatus());
      }else{
        const password=current.pin_set
          ?await askInput('PIN-код 18+:')
          :current.password_required
            ?await askInput('Пароль хранилища 18+:')
            :await askInput('PIN ещё не установлен. Для временного открытия 18+ подтверди пароль аккаунта владельца:');
        if(password===null)return;
        await api.unlockAdult(password);
        setAdultAccess(await api.adultStatus());
      }
      setRefresh((value:number)=>value+1);
    }catch(error:any){notify(error.message||'Не удалось изменить доступ 18+')}
    finally{setAdultToggleBusy(false)}
  };
  useEffect(()=>{
    if(!user)return;
    let active=true;
    const refreshAdult=()=>api.adultStatus().then((value:any)=>{if(active)setAdultAccess(value)}).catch(()=>{});
    refreshAdult();
    const onChanged=()=>{refreshAdult();setRefresh((value:number)=>value+1)};
    const onMediaUnlock=async(event:Event)=>{
      const id=Number((event as CustomEvent<any>).detail?.id);
      if(!Number.isInteger(id)||id<=0)return;
      try{
        const current=await api.adultStatus();
        if(!current.can_view_adult)throw new Error('У этого аккаунта нет разрешения на просмотр 18+.');
        let secret='';
        if(current.unlock_mode==='per_media'){
          const entered=current.pin_set?await askInput('PIN-код 18+:'):current.password_set?await askInput('Пароль хранилища 18+:'):await askInput('Пароль аккаунта владельца:');
          if(entered===null)return;
          secret=entered;
          await api.unlockAdultMedia(id,secret);
        }else{
          if(current.pin_set)secret=await askInput('PIN-код 18+:')||'';
          else if(current.password_required)secret=await askInput('Пароль хранилища 18+:')||'';
          if((current.pin_set||current.password_required)&&!secret)return;
          await api.unlockAdult(secret);
          setAdultAccess(await api.adultStatus());
        }
        const media=await api.mediaDetail(id);
        window.dispatchEvent(new CustomEvent('rosh:adult-media-unlocked',{detail:{id,media}}));
      }catch(error:any){notify(error.message||'Не удалось разблокировать медиа')}
    };
    window.addEventListener('rosh:adult-access',onChanged);
    window.addEventListener('rosh:adult-media-unlock',onMediaUnlock);
    return()=>{active=false;window.removeEventListener('rosh:adult-access',onChanged);window.removeEventListener('rosh:adult-media-unlock',onMediaUnlock)};
  },[user?.id]);

  useEffect(()=>{
    let alive=true;let sequence=0;
    const openMedia=(event:Event)=>{
      const detail=(event as CustomEvent<any>).detail||{};
      const mediaId=Number(detail.id??detail.file_id??detail.media?.id);
      if(!Number.isInteger(mediaId)||mediaId<=0)return;
      const requestId=++sequence;const seekTo=Number(detail.seek_to||0);
      void api.mediaDetail(mediaId).then((media:any)=>{
        if(!alive||requestId!==sequence)return;
        const item={...media,seek_to:Number.isFinite(seekTo)?Math.max(0,seekTo):0};
        setSharedViewer({items:[item],selected:item});
      }).catch((error:any)=>{
        if(!alive||requestId!==sequence)return;
        setToast(error?.message||'Не удалось открыть медиа.');
        window.setTimeout(()=>setToast(''),3200);
      });
    };
    window.addEventListener('rosh:open-media',openMedia);
    return()=>{alive=false;sequence++;window.removeEventListener('rosh:open-media',openMedia)};
  },[]);
  const finishDialog=(value:any)=>{dialog?.resolve(value);setDialog(null);setDialogValue('')};
  useEffect(()=>{const handler=(event:any)=>{setDialog(event.detail);setDialogValue('')};window.addEventListener('rosh:dialog-request',handler);return()=>window.removeEventListener('rosh:dialog-request',handler)},[]);
  const showUpdateCompleted=(lastUpdate:any)=>{
    if(!lastUpdate||lastUpdate.status!=='completed'||!isCurrentTabUpdate(lastUpdate))return;
    const activeAttempt=updateFlowRef.current.attemptId;
    if(activeAttempt&&lastUpdate.attempt_id&&activeAttempt!==lastUpdate.attempt_id)return;
    const key='graphsieve:update-complete:'+String(lastUpdate.attempt_id||lastUpdate.version||'unknown')+':'+String(lastUpdate.completed_at||'');
    try{
      if(window.sessionStorage.getItem(key)==='shown'){
        if(updateFlowRef.current.status==='complete'&&updateFlowRef.current.attemptId===String(lastUpdate.attempt_id||''))return;
        const idle={status:'idle',version:'',message:'',attemptId:''};
        setUpdateFlow(idle);updateFlowRef.current=idle;
        return;
      }
      window.sessionStorage.setItem(key,'shown');
      window.sessionStorage.removeItem(updateAttemptStorageKey);
    }catch{}
    const next={status:'complete',version:lastUpdate.version||'unknown',message:'Система GraphSieve успешно обновлена.',attemptId:lastUpdate.attempt_id||activeAttempt||''};
    setUpdateNotice(null);setUpdateFlow(next);updateFlowRef.current=next;

  };
  const showUpdateFailure=(lastUpdate:any)=>{
    const activeAttempt=updateFlowRef.current.attemptId;
    if(activeAttempt&&lastUpdate?.attempt_id&&activeAttempt!==lastUpdate.attempt_id)return;
    const next={
      status:'failed',
      version:lastUpdate?.version||lastUpdate?.attempted_version||updateFlowRef.current.version||'unknown',
      installedVersion:lastUpdate?.installed_version||'unknown',
      previousVersion:lastUpdate?.previous_version||'unknown',
      attemptedVersion:lastUpdate?.attempted_version||lastUpdate?.version||'unknown',
      serverVersion:lastUpdate?.server_version||'unknown',
      message:lastUpdate?.message||'Обновление не завершилось. Проверь журнал установки.',
      errorLog:Array.isArray(lastUpdate?.error_log)?lastUpdate.error_log:[],
      attemptId:lastUpdate?.attempt_id||activeAttempt||'',
      rollbackCompleted:lastUpdate?.rollback_completed===true||lastUpdate?.status==='rolled_back',
      rollbackBackup:lastUpdate?.rollback_backup||'',
    };
    setUpdateFlow(next);updateFlowRef.current=next;
  };
  const showUpdateRestored=(lastUpdate:any)=>{
    if(!isCurrentTabUpdate(lastUpdate))return;
    const key='graphsieve:update-restored:'+String(lastUpdate?.attempt_id||lastUpdate?.version||'unknown')+':'+String(lastUpdate?.completed_at||'');
    try{
      if(window.sessionStorage.getItem(key)==='shown'){
        const idle={status:'idle',version:'',message:'',attemptId:''};
        setUpdateFlow(idle);updateFlowRef.current=idle;
        return;
      }
      window.sessionStorage.setItem(key,'shown');
      window.sessionStorage.removeItem(updateAttemptStorageKey);
    }catch{}
    const next={
      status:'recovered',
      version:lastUpdate?.installed_version||lastUpdate?.version||'unknown',
      message:lastUpdate?.message||'Предыдущая рабочая версия восстановлена.',
      attemptId:lastUpdate?.attempt_id||'',
    };
    setUpdateNotice(null);setUpdateFlow(next);updateFlowRef.current=next;
    if(updateReloadTimerRef.current!==undefined)window.clearTimeout(updateReloadTimerRef.current);
    updateReloadTimerRef.current=window.setTimeout(()=>{
      const target=new URL(window.location.href);
      target.searchParams.set('gs-restored',String(Date.now()));
      window.location.replace(target.toString());
    },2500);
  };
  useEffect(()=>{
    const handler=(event:any)=>{
      const value=event.detail||null;
      if(value?.type==='update.installing'){
        if(!user)return;
        const eventAttempt=String(value.attempt_id||'');
        rememberUpdateAttempt(eventAttempt||'pending');
        const next={
          status:'installing',
          version:value.version||'',
          message:value.message||(value.source==='rollback'?'Восстанавливаю выбранную рабочую версию…':'Запускаю обновление и подключаю общий канал прогресса…'),
          attemptId:eventAttempt,
          progress:value.update_progress||null,
          statusWs:value.update_status_ws||null,
        };
        try{window.localStorage.setItem('graphsieve:update-flow',JSON.stringify(next))}catch{}
        setUpdateNotice(null);setUpdateFlow(next);updateFlowRef.current=next;
        // The initiating owner/admin may reconcile the event against the durable
        // API state. Other authenticated devices receive the same progress over
        // the shared updater WebSocket and must not call admin-only endpoints.
        if(['owner','admin'].includes(user.role)){
          void api.updateSettings().then((state:any)=>{
            const progress=state?.update_progress;
            if(!progress||String(progress.attempt_id||'')!==eventAttempt||!['installing','rolling_back'].includes(String(progress.status||'')))return;
            const current=updateFlowRef.current;
            if(current.attemptId!==eventAttempt)return;
            const merged={...current,version:progress.version||current.version,message:progress.message||current.message,progress,statusWs:state.update_status_ws||current.statusWs||null};
            setUpdateFlow(merged);updateFlowRef.current=merged;
          }).catch(()=>{});
        }
        return;
      }
      if(value?.type==='update.server_rollback_detected'){
        if(user&&['owner','admin'].includes(user.role)&&value.offer)setRollbackOffer(value.offer);
        return;
      }
      setUpdateNotice(value);
    };
    window.addEventListener('rosh:update-event',handler);
    return()=>window.removeEventListener('rosh:update-event',handler);
  },[user?.role]);
  useEffect(()=>{let timer:number|undefined;const handler=(event:any)=>{const value=event.detail||null;if(value.state==='complete'&&value.updated_at&&Date.now()/1000-value.updated_at>12){setInitNotice(null);return}setInitNotice(value);window.clearTimeout(timer);if(value.state==='complete')timer=window.setTimeout(()=>setInitNotice(null),8000)};window.addEventListener('rosh:system-initialization',handler);return()=>{window.clearTimeout(timer);window.removeEventListener('rosh:system-initialization',handler)}},[]);
  useEffect(()=>{
    if(!user)return;
    const lastSent=new Map<string,number>();
    const describe=(value:any):string=>{
      if(value instanceof Error)return value.stack||value.message;
      if(typeof value==='string')return value;
      try{const json=JSON.stringify(value);return json===undefined?String(value):json}catch{return String(value)}
    };
    const report=(level:'warning'|'error'|'critical'|'crash',event:string,message:string,stack='')=>{
      const text=String(message||'Browser diagnostic without a message').slice(0,7000);
      const key=level+':'+text.slice(0,240);
      const now=Date.now();
      if(now-(lastSent.get(key)||0)<5000)return;
      if(lastSent.size>250)lastSent.clear();
      lastSent.set(key,now);
      void api.reportFrontendLog({level,event,message:text,stack:String(stack||'').slice(0,10000)}).catch(()=>{});
    };
    const onWindowError=(event:ErrorEvent)=>{
      report('error','window.error',event.message||'Uncaught browser error',event.error instanceof Error?event.error.stack||'':'');
    };
    const onUnhandledRejection=(event:PromiseRejectionEvent)=>{
      const reason=event.reason;
      report('error','unhandledrejection',describe(reason),reason instanceof Error?reason.stack||'':'');
    };
    const originalWarn=console.warn.bind(console);
    const originalError=console.error.bind(console);
    const wrappedWarn=(...args:any[])=>{
      originalWarn(...args);
      report('warning','console.warn',args.map(describe).join(' '));
    };
    const wrappedError=(...args:any[])=>{
      originalError(...args);
      const first=args.find(value=>value instanceof Error);
      report('error','console.error',args.map(describe).join(' '),first instanceof Error?first.stack||'':'');
    };
    window.addEventListener('error',onWindowError);
    window.addEventListener('unhandledrejection',onUnhandledRejection);
    console.warn=wrappedWarn;
    console.error=wrappedError;
    return()=>{
      window.removeEventListener('error',onWindowError);
      window.removeEventListener('unhandledrejection',onUnhandledRejection);
      if(console.warn===wrappedWarn)console.warn=originalWarn;
      if(console.error===wrappedError)console.error=originalError;
    };
  },[user?.id]);
  useEffect(()=>{
    if(!user||!['owner','admin'].includes(user.role))return;
    let alive=true;
    api.updateSettings().then((value:any)=>{
      if(!alive)return;
      if(value.rollback_offer)setRollbackOffer(value.rollback_offer);
      if(value.available_update){
        window.dispatchEvent(new CustomEvent('rosh:update-event',{detail:{type:value.settings?.mode==='auto'?'update.auto_scheduled':'update.available',...value.available_update}}));
      }
      const last=value.last_update;
      const progress=value.update_progress;
      if(progress&&['installing','rolling_back'].includes(String(progress.status||''))){
        rememberUpdateAttempt(String(progress.attempt_id||'pending'));
        const next={
          status:'installing',
          version:progress.version||last?.version||'',
          message:progress.message||last?.message||'Установка обновления…',
          attemptId:progress.attempt_id||last?.attempt_id||'',
          progress,
          statusWs:value.update_status_ws||null,
        };
        setUpdateFlow(next);updateFlowRef.current=next;
      }else if(last?.status==='completed'&&String(value.current_version)===String(last.installed_version||last.version)){
        const completedAt=last?.completed_at?Date.parse(last.completed_at):0;
        if(completedAt===0||Date.now()-completedAt<180000)showUpdateCompleted(last);
      }else if(last?.status==='restored'){
        showUpdateRestored(last);
      }else if((last?.status==='rolled_back'||last?.status==='failed')&&!last?.diagnostics_acknowledged_at){
        showUpdateFailure(last);
      }
    }).catch(()=>{});
    return()=>{alive=false};
  },[user?.id,user?.role]);
  useEffect(()=>{
    if(!user)return;
    let alive=true;
    api.updateProgress().then((value:any)=>{
      if(!alive)return;
      const progress=value?.update_progress;
      const status=String(progress?.status||'');
      if(progress&&['installing','rolling_back'].includes(status)){
        rememberUpdateAttempt(String(progress.attempt_id||'pending'));
        const current=updateFlowRef.current;
        if(current.attemptId&&current.attemptId!=='pending'&&current.attemptId!==String(progress.attempt_id||''))return;
        const next={
          status:'installing',
          version:progress.version||'',
          message:progress.message||'Установка обновления…',
          attemptId:String(progress.attempt_id||''),
          progress,
          statusWs:value.update_status_ws||null,
        };
        setUpdateFlow(next);updateFlowRef.current=next;
      }else if(value?.last_update?.status==='completed'&&isCurrentTabUpdate(value.last_update)){
        showUpdateCompleted(value.last_update);
      }else if(value?.last_update?.status==='restored'&&isCurrentTabUpdate(value.last_update)){
        showUpdateRestored(value.last_update);
      }else if((value?.last_update?.status==='rolled_back'||value?.last_update?.status==='failed')&&!value.last_update.diagnostics_acknowledged_at){
        showUpdateFailure(value.last_update);
      }
    }).catch(()=>{});
    return()=>{alive=false};
  },[user?.id,user?.role]);

  useEffect(()=>{
    if(!user||!new URLSearchParams(window.location.search).has('gs-updated'))return;
    let disposed=false;
    let timer:number|undefined;
    const refreshKey='graphsieve:update-refresh-attempts';
    const verifyClientVersion=async()=>{
      let serverVersion='';
      try{
        const state=await api.updateProgress();
        serverVersion=String(state?.current_version||'');
      }catch{}
      if(disposed)return;
      const clientVersion=String(appVersion.version||'');
      if(serverVersion&&clientVersion===serverVersion){
        try{window.sessionStorage.removeItem(refreshKey)}catch{}
        const cleanUrl=new URL(window.location.href);
        cleanUrl.searchParams.delete('gs-updated');
        window.history.replaceState(window.history.state,'',cleanUrl.toString());
        return;
      }
      let attempts=0;
      try{
        attempts=Number(window.sessionStorage.getItem(refreshKey)||'0')+1;
        window.sessionStorage.setItem(refreshKey,String(attempts));
      }catch{attempts=1}
      // The updater may report the new backend before the browser's static
      // frontend mount is serving its new Vite bundle. Keep retrying with a
      // unique document URL until the loaded bundle and API version agree.
      const delay=attempts<=5?1400:5000;
      timer=window.setTimeout(()=>{
        if(disposed)return;
        const target=new URL(window.location.href);
        target.searchParams.set('gs-updated',String(Date.now()));
        window.location.replace(target.toString());
      },delay);
    };
    void verifyClientVersion();
    return()=>{
      disposed=true;
      if(timer!==undefined)window.clearTimeout(timer);
    };
  },[user?.id]);

  const dismissRollbackOffer=async()=>{
    const offer=rollbackOffer;
    if(!offer)return;
    try{
      await api.dismissServerRollback(String(offer.server_version||''));
      setRollbackOffer(null);
      notify('Предложение восстановления закрыто. Текущая версия не изменена.');
    }catch(error:any){
      notify(error.message||'Не удалось сохранить решение.');
    }
  };
  const applyServerRollback=async()=>{
    const offer=rollbackOffer;
    if(!offer||!user||!['owner','admin'].includes(user.role))return;
    rememberUpdateAttempt('pending');
    const next={status:'installing',version:offer.restore_version||'',message:'Останавливаю службы и восстанавливаю сохранённую рабочую версию…',attemptId:'pending'};
    setRollbackOffer(null);setUpdateFlow(next);updateFlowRef.current=next;
    try{
      const result=await api.applyServerRollback(String(offer.restore_version||''));
      const accepted={...next,version:result.restore_version||next.version,attemptId:result.attempt_id||'',message:result.message||'Откат принят. Проверяю запуск восстановленной версии…'};
      rememberUpdateAttempt(accepted.attemptId||'pending');
      setUpdateFlow(accepted);updateFlowRef.current=accepted;
    }catch(error:any){
      const failed={status:'failed',version:offer.restore_version||'',installedVersion:offer.installed_version||'unknown',previousVersion:offer.restore_version||'unknown',attemptedVersion:offer.attempted_version||'unknown',serverVersion:offer.server_version||'unknown',message:error.message||'Не удалось запустить безопасный откат.',errorLog:[]};
      setUpdateFlow(failed);updateFlowRef.current=failed;
    }
  };
  const startUpdate=async(manifest:any=null)=>{
    if(!user||!['owner','admin'].includes(user.role))return;
    const version=manifest?.version||updateNotice?.version||updateNotice?.available_update?.version||'';
    rememberUpdateAttempt('pending');
    const next={status:'installing',version,message:'Готовлю обновление и отдельный канал прогресса…',attemptId:'pending',progress:null,statusWs:null};
    setUpdateNotice(null);setUpdateFlow(next);updateFlowRef.current=next;
    try{
      const result=await api.applyUpdate();
      const accepted={
        ...next,
        version:result.version||version,
        attemptId:result.attempt_id||'',
        message:result.message||'Обновление принято. Ожидаю запуска updater…',
        progress:result.update_progress||null,
        statusWs:result.update_status_ws||null,
      };
      setUpdateFlow(accepted);updateFlowRef.current=accepted;
      rememberUpdateAttempt(accepted.attemptId||'pending');
    }catch(e:any){
      try{window.sessionStorage.removeItem(updateAttemptStorageKey)}catch{}
      const failed={status:'failed',version,message:e.message||'Не удалось запустить обновление.',attemptId:''};
      setUpdateFlow(failed);updateFlowRef.current=failed;
    }
  };
  useEffect(()=>{document.title=`${activePageTitle(page)} · GraphSieve`},[page]);

  useEffect(()=>{
    const known=Object.values(PAGE_PATHS).includes(location.pathname)||location.pathname.startsWith('/settings/')||LEGACY_PATHS.includes(location.pathname);
    if(location.pathname==='/'||!known)navigate('/overview',{replace:true});
  },[location.pathname,navigate]);

  useEffect(()=>{
    if(user?.role==='viewer'&&['catalogs','groups','processing','models','settings'].includes(page)){
      navigate('/overview',{replace:true});
    }
  },[user?.role,page,navigate]);

  useEffect(()=>{
    let alive=true;
    (async()=>{
      try{
        const state=await api.authStatus();
        if(!alive)return;
        if(state.setup_required){setSetupRequired(true);return;}
        await api.authRefresh();
        const current=await api.authMe();
        if(alive)setUser(current.user);
      }catch{if(alive)setUser(null)}
      finally{if(alive)setAuthReady(true)}
    })();
    const expired=()=>{clearPhotoImageCache();setUser(null)};
    window.addEventListener('rosh:auth-expired',expired);
    return()=>{alive=false;window.removeEventListener('rosh:auth-expired',expired)};
  },[]);

  useEffect(()=>{if(user){api.dashboard().then(setData).catch(()=>{});}},[user,refresh]);
  useEffect(()=>{
    if(!user)return;
    const timer=window.setInterval(async()=>{
      const token=await api.authRefresh();
      if(token)setTokenEpoch(v=>v+1);
      else window.dispatchEvent(new CustomEvent('rosh:auth-expired'));
    },10*60*1000);
    return()=>window.clearInterval(timer);
  },[user]);
  useEffect(()=>{
    if(!user)return;
    const protocol=window.location.protocol==='https:'?'wss:':'ws:';
    let disposed=false;
    let generation=0;
    let reconnectTimer:number|undefined;
    let reconnectDelay=1000;
    let refreshTimer:number|undefined;
    let statusSocket:WebSocket|null=null;
    let liveSocket:WebSocket|null=null;

    const scheduleReconnect=()=>{
      if(disposed||reconnectTimer!==undefined)return;
      reconnectTimer=window.setTimeout(()=>{
        reconnectTimer=undefined;
        connect();
      },reconnectDelay);
      reconnectDelay=Math.min(10000,Math.round(reconnectDelay*1.6));
    };
    const connect=()=>{
      if(disposed)return;
      const currentGeneration=++generation;
      try{statusSocket?.close();}catch{}
      try{liveSocket?.close();}catch{}
      const token=getAccessToken();
      if(!token){scheduleReconnect();return;}
      const ws=new WebSocket(`${protocol}//${window.location.host}/ws/status?token=${encodeURIComponent(token)}`);
      statusSocket=ws;
      ws.onmessage=e=>{if(currentGeneration===generation){try{setStatus(JSON.parse(e.data))}catch{}}};
      ws.onclose=()=>{if(!disposed&&currentGeneration===generation)scheduleReconnect();};
      ws.onerror=()=>{try{ws.close()}catch{}};

      const live=new WebSocket(`${protocol}//${window.location.host}/ws/live?token=${encodeURIComponent(token)}`);
      liveSocket=live;
      live.onopen=()=>{reconnectDelay=1000;};
      live.onmessage=e=>{
        if(currentGeneration!==generation)return;
        try{
          const event=JSON.parse(e.data);
          if(event.type==='system.initialization')window.dispatchEvent(new CustomEvent('rosh:system-initialization',{detail:event}));
          if(event.type==='library.changed'){
            window.dispatchEvent(new CustomEvent('rosh:library-changed',{detail:event}));
            window.clearTimeout(refreshTimer);
            refreshTimer=window.setTimeout(()=>setRefresh(v=>v+1),2000);
          }
          if(event.type==='discovery.progress')window.dispatchEvent(new CustomEvent('rosh:discovery-progress',{detail:event.data}));
          if(event.type==='catalog.progress')window.dispatchEvent(new CustomEvent('rosh:catalog-progress',{detail:event}));
          if(event.type==='settings.updated')window.dispatchEvent(new CustomEvent('rosh:settings-updated',{detail:event}));
          if(event.type==='adult.access.changed')window.dispatchEvent(new CustomEvent('rosh:adult-access',{detail:event}));
          if(event.type?.startsWith('module.install.'))window.dispatchEvent(new CustomEvent('rosh:module-event',{detail:event}));
          if(event.type?.startsWith('model.pull.'))window.dispatchEvent(new CustomEvent('rosh:model-pull',{detail:event}));
          if(event.type?.startsWith('ollama.generation.'))window.dispatchEvent(new CustomEvent('rosh:ollama-generation',{detail:event}));
          if(event.type?.startsWith('update.'))window.dispatchEvent(new CustomEvent('rosh:update-event',{detail:event}));
        }catch{}
      };
      live.onclose=()=>{
        if(disposed||currentGeneration!==generation)return;
        scheduleReconnect();
      };
      live.onerror=()=>{try{live.close()}catch{}};
    };
    connect();
    return()=>{
      disposed=true;
      generation++;
      if(reconnectTimer!==undefined)window.clearTimeout(reconnectTimer);
      if(refreshTimer!==undefined)window.clearTimeout(refreshTimer);
      try{statusSocket?.close();}catch{}
      try{liveSocket?.close();}catch{}
    };
  },[user,tokenEpoch]);

  const visibleNav=user?.role==='viewer'?nav.filter(n=>!['catalogs','groups','processing','models','settings'].includes(n.id)):nav;
  const active=visibleNav.find(n=>n.id===page)||visibleNav[0];
  const activeLabel=t(`nav.${page}`)||active.label;
  const canManageSharedMedia=user?.role==='owner'||user?.role==='admin';
  const groups=useMemo(()=>{let a:string[]=[];visibleNav.forEach(n=>{if(!a.includes(n.section))a.push(n.section)});return a},[user?.role]);
  const resumeUpdateProgress=(progress:any)=>{
    const current=updateFlowRef.current;
    if(current.attemptId&&current.attemptId!=='pending'&&String(progress?.attempt_id||'')!==current.attemptId)return;
    const terminal=String(progress?.status||'');
    const next={...current,status:terminal==='completed'?'complete':(['failed','rolled_back'].includes(terminal)?'failed':'installing'),progress,message:progress?.message||current.message,rollbackCompleted:terminal==='rolled_back'||progress?.rollback_completed===true};
    setUpdateFlow(next);updateFlowRef.current=next;
  };
  const resumeUpdateReturn=()=>{
    try{window.localStorage.removeItem('graphsieve:update-flow');window.sessionStorage.removeItem(updateAttemptStorageKey)}catch{}
    const idle={status:'idle',version:'',message:'',attemptId:''};setUpdateFlow(idle);updateFlowRef.current=idle;
  };
  const resumeUpdateOverlay=updateFlow.status==='installing'||updateFlow.status==='complete'||updateFlow.status==='failed'||updateFlow.status==='recovered'
    ?<UpdateFlowScreen flow={updateFlow} onProgress={resumeUpdateProgress} onReturn={resumeUpdateReturn}/>
    :null;
  if(!authReady)return <><div className="auth-screen"><div className="auth-card"><div className="brand-mark"><img src="/graphsieve-icon.svg" alt="" aria-hidden="true" style={{width:"100%",height:"100%",display:"block",objectFit:"cover",borderRadius:"inherit"}}/></div><h1>Graph<span>Sieve</span></h1><p>Проверяю защищённую сессию…</p><div className="auth-loading"/></div></div>{resumeUpdateOverlay}</>;
  if(setupRequired&&!user)return <><AuthScreen mode="setup" onAuthenticated={(u)=>{setUser(u);setSetupRequired(false);setQuickSetup(true)}}/>{resumeUpdateOverlay}</>;
  if(!user)return <><AuthScreen mode="login" onAuthenticated={setUser}/>{resumeUpdateOverlay}</>;
  const handleUpdateProgress=(progress:any)=>{
    const current=updateFlowRef.current;
    if(current.attemptId&&current.attemptId!=='pending'&&String(progress?.attempt_id||'')!==current.attemptId)return;
    if(progress?.status==='completed'){
      showUpdateCompleted({
        status:'completed',
        version:progress.version||current.version,
        installed_version:progress.installed_version||progress.version||current.version,
        attempt_id:progress.attempt_id||current.attemptId,
        completed_at:progress.completed_at||progress.updated_at,
        message:progress.message||'Новая версия прошла проверки API и frontend и готова к работе.',
      });
      return;
    }
    if(progress?.status==='restored'){
      showUpdateRestored({...progress,completed_at:progress.completed_at||progress.updated_at});
      return;
    }
    if(progress?.status==='rolled_back'||progress?.status==='failed'){
      showUpdateFailure({
        status:progress.status,
        version:progress.version||current.version,
        installed_version:progress.installed_version||'unknown',
        previous_version:progress.previous_version||'unknown',
        attempted_version:progress.version||current.version,
        server_version:progress.server_version||'unknown',
        attempt_id:progress.attempt_id||current.attemptId,
        rollback_completed:progress.status==='rolled_back'||progress.rollback_completed===true,
        rollback_backup:progress.rollback_backup||'',
        message:progress.message||'Updater завершил попытку с ошибкой.',
        error_log:Array.isArray(progress.error_log)?progress.error_log:[],
      });
      return;
    }
    const next={...current,progress,message:progress?.message||current.message};
    try{window.localStorage.setItem('graphsieve:update-flow',JSON.stringify(next))}catch{}
    setUpdateFlow(next);updateFlowRef.current=next;
  };
  const returnFromUpdate=async()=>{
    if(updateFlow.status==='failed'&&updateFlow.attemptId&&['owner','admin'].includes(user.role)){
      try{await api.dismissUpdateDiagnostics(updateFlow.attemptId)}catch{}
    }
    try{window.sessionStorage.removeItem(updateAttemptStorageKey)}catch{}
    const idle={status:'idle',version:'',message:'',attemptId:''};
    setUpdateFlow(idle);updateFlowRef.current=idle;
  };
  const logout=async()=>{try{await api.authLogout()}finally{clearPhotoImageCache();setUser(null);setData(null);setPage('overview')}};

  return <div className="app-shell">
    {mobile&&<button className="sidebar-backdrop" aria-label="Закрыть меню" onClick={()=>setMobile(false)}/>}
    <aside className={`sidebar ${mobile?'mobile-open':''}`}>
      <div className="brand"><div className="brand-mark"><img src="/graphsieve-icon.svg" alt="" aria-hidden="true" style={{width:"100%",height:"100%",display:"block",objectFit:"cover",borderRadius:"inherit"}}/></div><div><b>Graph<span>Sieve</span></b><small>PERSONAL ARCHIVE AI</small></div><button className="mobile-close icon-btn" onClick={()=>setMobile(false)}><X/></button></div>
      <div className="workspace-wrap">
        <button className="workspace" type="button" aria-expanded={workspaceOpen} onClick={()=>setWorkspaceOpen(v=>!v)}>
          <div className="workspace-icon"><Archive size={16}/></div><div><b>Моя библиотека</b><small>{user.display_name||user.username}</small></div><ChevronDown className={workspaceOpen?'workspace-chevron open':''} size={14}/>
        </button>
        {workspaceOpen&&<div className="workspace-menu">
          <div className="workspace-menu-current"><span className="workspace-menu-dot"/><span><b>Текущий аккаунт</b><small>{user.display_name||user.username} · {user.role==='owner'?'Владелец':user.role==='admin'?'Администратор':'Просмотр'}</small></span></div>
          <button type="button" onClick={()=>{setWorkspaceOpen(false);setPage('accounts');setMobile(false)}}><Users size={15}/> Пользователи и доступ</button>
          <small className="workspace-menu-note">Пользователи управляются отдельно. Персональные изолированные библиотеки пока не включены.</small>
        </div>}
      </div>
      <nav>{groups.map(section=><div className="nav-group" key={section}><div className="nav-label">{section}</div>{visibleNav.filter(n=>n.section===section).map(n=><button key={n.id} className={`nav-item ${page===n.id?'active':''}`} aria-current={page===n.id?'page':undefined} onClick={()=>{setPage(n.id);setMobile(false)}}><n.icon size={17}/><span>{t(`nav.${n.id==='chat'?'chat':n.id==='duplicates'?'duplicates':n.id==='faces'?'faces':n.id}`)}</span>{n.id==='processing'&&data?.pending>0&&<em>{data.pending}</em>}</button>)}</div>)}</nav>
      <div className="sidebar-bottom"><div className="storage-card"><div className="storage-head"><HardDrive size={15}/><span>Объём медиа в библиотеке</span></div><div className="storage-value">{data?formatBytes(data.size):'—'}</div><small>Суммарный размер оригиналов найденных фото и видео. Файлы остаются в исходных папках.</small></div>
        <div className="profile"><div className="avatar">{(user.display_name||user.username||'R').slice(0,1).toUpperCase()}</div><div><b>{user.display_name||user.username}</b><small>{user.role==='owner'?'Владелец':user.role==='admin'?'Администратор':'Только просмотр'}</small></div><button className="icon-btn logout-btn" title="Выйти" onClick={logout}><LogOut size={15}/></button><span className="online-dot"/></div>
      </div>
    </aside>
    <main className="main"><header className="topbar"><button className="icon-btn menu-btn" onClick={()=>setMobile(true)}><Menu/></button><div className="breadcrumbs">GraphSieve <ChevronRight size={14}/><b>{activeLabel}</b></div><div className="top-actions"><div className="system-pill"><i/>{status.running?(status.paused?'На паузе':'Обработка активна'):'Система готова'}</div>{adultAccess?.can_view_adult&&adultAccess?.unlock_mode!=='per_media'&&(adultAccess?.shield_enabled||adultAccess?.password_required||adultAccess?.pin_set)&&adultAccess?.visibility_mode!=='hidden_only'&&adultAccess?.visibility_mode!=='hide_everywhere'&&<button className={`subtle-btn adult-navbar-toggle ${adultAccess.unlocked?'adult-enabled':''}`} onClick={toggleAdultAccess} disabled={adultToggleBusy} title="Переключить доступ к контенту 18+">{adultAccess.unlocked?<Eye size={15}/>:<EyeOff size={15}/>} 18+ {adultAccess.unlocked?'Открыто':'Скрыто'}</button>}<button className="icon-btn" title="Обновить" onClick={()=>setRefresh(x=>x+1)}><RefreshCw size={17}/></button>{user.role!=='viewer'&&<button className="top-add" onClick={()=>setPage('catalogs')}><Plus size={16}/> Добавить каталог</button>}</div></header>
      <div className="page-wrap">
        <div className="page-heading"><div><div className="eyebrow">PERSONAL AI ARCHIVE <span>·</span> LOCAL FIRST</div><h1>{activeLabel}</h1><p>{pageSubtitle(page)}</p></div>{page==='overview'&&user.role!=='viewer'&&<button className="primary-btn" onClick={()=>setPage('catalogs')}><FolderPlus size={16}/> Подключить папку</button>}</div>
        <AnimatePresence mode="wait" initial={false}>
          <motion.div className="route-transition" key={location.pathname+':'+refresh} initial={{opacity:0}} animate={{opacity:1}} exit={{opacity:0}} transition={{duration:.18,ease:'easeOut'}}>
            <Routes location={location}>
              <Route path="/" element={<Navigate to="/overview" replace/>}/>
              <Route path="/overview" element={<Overview data={data} status={status} setPage={setPage}/>}/>
              <Route path="/gallery" element={<Gallery notify={notify} currentUser={user}/>}/><Route path="/hidden" element={<HiddenAlbum notify={notify} currentUser={user} askInput={askInput}/>}/><Route path="/favorites" element={<FavoritesAlbum notify={notify} currentUser={user}/>}/>
              <Route path="/catalogs" element={<Catalogs notify={notify} refresh={()=>setRefresh(x=>x+1)}/>}/>
              <Route path="/groups" element={<Groups notify={notify} currentUser={user}/>}/>
              <Route path="/search" element={<SearchPage query={query} setQuery={setQuery}/>}/>
              <Route path="/timeline" element={<CalendarPage currentUser={user}/>}/>
              <Route path="/map" element={<MapPage/>}/>
              <Route path="/calendar" element={<Navigate to="/timeline" replace/>}/>
              <Route path="/graph" element={<Navigate to="/knowledge-graph" replace/>}/>
              <Route path="/chat" element={<Navigate to="/memory-chat" replace/>}/>
              <Route path="/processing" element={<Processing status={status} notify={notify} askConfirm={askConfirm} Empty={Empty} Stat={Stat}/>}/>
              <Route path="/models" element={<Models Empty={Empty} formatBytes={formatBytes}/>}/>
              <Route path="/knowledge-graph" element={<Graph askConfirm={askConfirm}/>}/>
              <Route path="/memory-chat" element={<ChatPage notify={notify}/>}/>
              <Route path="/faces" element={<FacesPage notify={notify} askConfirm={askConfirm} askInput={askInput}/>}/>
              <Route path="/duplicates" element={<DuplicatesPage notify={notify} currentUser={user}/>}/>
              <Route path="/settings/*" element={<SettingsPage notify={notify} currentUser={user} startUpdate={startUpdate}/>}/>
              <Route path="/accounts" element={<AccountsPage currentUser={user} notify={notify}/>}/>
              <Route path="*" element={<Navigate to="/overview" replace/>}/>
            </Routes>
          </motion.div>
        </AnimatePresence>
      </div>
    </main>{quickSetup&&<QuickSetupWizard onClose={()=>setQuickSetup(false)} notify={notify}/>}
    {rollbackOffer&&<ServerRollbackPrompt offer={rollbackOffer} onDismiss={dismissRollbackOffer} onRestore={applyServerRollback}/> }
    {updateFlow.status!=='idle'&&<UpdateFlowScreen flow={updateFlow} onProgress={handleUpdateProgress} onReturn={returnFromUpdate}/>}
    {initNotice&&<div className="notification-card initialization-notice" role="status" aria-live="polite"><div className="notification-icon"><Activity size={18}/></div><div className="notification-copy"><b>{initNotice.state==='complete'?'Система готова':initNotice.title||'Инициализация системы'}</b><p>{initNotice.detail||'Запуск локальных служб…'}</p><small>{initNotice.state==='complete'?'Инициализация завершена':({starting:'Старт',configuration:'Конфигурация',configuration_warning:'Предупреждение',recovery:'Восстановление очередей',workers:'Обработчики',services:'Фоновые службы'} as any)[initNotice.phase]||'Подготовка системы'} · {initNotice.progress??0}%</small><div style={{height:4,marginTop:8,borderRadius:99,overflow:'hidden',background:'rgba(148,163,184,.2)'}}><div style={{height:'100%',width:(initNotice.progress??0)+'%',borderRadius:99,background:'var(--accent, #e87932)',transition:'width .35s ease'}}/></div></div><button className="notification-close" onClick={()=>setInitNotice(null)} aria-label="Закрыть">×</button></div>}
    {updateNotice&&<div className="notification-card"><div className="notification-icon"><RefreshCw size={17}/></div><div className="notification-copy"><b>{updateNotice.type==='update.available'?'Доступно обновление':updateNotice.type==='update.auto_scheduled'?'Обновление запланировано':'Установка обновления'}</b><p>{updateNotice.type==='update.available'?('Версия '+updateNotice.version+' доступна. '+(updateNotice.release_notes||'')):updateNotice.type==='update.auto_scheduled'?('Версия '+updateNotice.version+'. '+(updateNotice.release_notes||'Список изменений не указан.')+' GraphSieve перезапустится через 5 минут.'):((updateNotice.version||'')+' · '+(updateNotice.release_notes||'Служба перезапускается после установки.'))}</p></div><button className="notification-close" onClick={()=>setUpdateNotice(null)} aria-label="Закрыть">×</button>{updateNotice.type==='update.available'&&<button className="primary-btn notification-action" onClick={startUpdate}>Обновить</button>}</div>}
    {sharedViewer?.selected&&<PhotoViewer items={sharedViewer.items} selected={sharedViewer.selected} onClose={()=>setSharedViewer(null)} onSelect={(item:any)=>setSharedViewer({items:[item],selected:item})} onHide={canManageSharedMedia?async(file:any)=>{try{await api.setMediaHidden(file.id,true);setSharedViewer(null);notify('Медиа перемещено в скрытый альбом')}catch(e:any){notify(e.message)}}:undefined} onFavorite={canManageSharedMedia?async(file:any)=>{try{const next=!file.is_favorite;await api.setMediaFavorite(file.id,next);setSharedViewer((current:any)=>current?{...current,items:current.items.map((item:any)=>item.id===file.id?{...item,is_favorite:next}:item),selected:{...current.selected,is_favorite:next}}:current)}catch(e:any){notify(e.message)}}:undefined} canManage={canManageSharedMedia} formatBytes={formatBytes}/>}
    {dialog&&<div className="dialog-backdrop" role="presentation"><form className="dialog-card" onSubmit={e=>{e.preventDefault();finishDialog(dialog.kind==='confirm'?true:dialogValue)}}><div className="dialog-mark"><Shield size={18}/></div><h3>{dialog.kind==='confirm'?'Подтверди действие':'Введи данные'}</h3><p>{dialog.message}</p>{dialog.kind==='input'&&<input autoFocus type="password" value={dialogValue} onChange={e=>setDialogValue(e.target.value)} className="dialog-input"/>}<div className="dialog-actions"><button type="button" className="subtle-btn" onClick={()=>finishDialog(dialog.kind==='confirm'?false:null)}>Отмена</button><button type="submit" className="primary-btn">{dialog.kind==='confirm'?'Подтвердить':'Продолжить'}</button></div></form></div>}
    {toast&&<div className="toast"><CheckCircle2 size={17}/>{toast}</div>}
  </div>;
}


function ServerRollbackPrompt({offer,onDismiss,onRestore}:any){
  const [busy,setBusy]=useState(false);
  const restore=async()=>{
    if(busy)return;
    setBusy(true);
    try{await onRestore()}finally{setBusy(false)}
  };
  return <div className="dialog-backdrop" role="presentation">
    <section className="dialog-card" role="dialog" aria-modal="true" aria-labelledby="server-rollback-title" style={{width:'min(620px, calc(100vw - 32px))'}}>
      <div className="dialog-mark"><RefreshCw size={18}/></div>
      <h3 id="server-rollback-title">GitHub откатил версию GraphSieve</h3>
      <p>На сервере снова опубликована версия <b>{offer.server_version}</b>, а на этом компьютере установлена <b>{offer.installed_version}</b>.</p>
      <div className="hint-box">
        <b>Предлагаем восстановить {offer.restore_version}</b>
        <p>Это безопасный откат сохранённой рабочей копии. Он заменит только исходники GraphSieve, frontend/dist и Python-зависимости.</p>
        <small>База данных, каталоги, настройки, учётные записи и оригиналы медиа останутся без изменений.</small>
      </div>
      <div className="dialog-actions">
        <button type="button" className="subtle-btn" onClick={onDismiss} disabled={busy}>Оставить текущую версию</button>
        <button type="button" className="primary-btn" onClick={restore} disabled={busy}>{busy?'Подготавливаю откат…':'Восстановить '+offer.restore_version}</button>
      </div>
    </section>
  </div>;
}


function UpdateFlowScreen({flow,onReturn,onProgress}:any){
  const [progress,setProgress]=useState<any>(flow.progress||null);
  const [socketConnected,setSocketConnected]=useState(false);
  const [clockNow,setClockNow]=useState(Date.now());
  const [bridgeConfig,setBridgeConfig]=useState<any>(flow.statusWs||null);
  const socketConfig=bridgeConfig||flow.statusWs||null;
  useEffect(()=>{if(flow.statusWs)setBridgeConfig(flow.statusWs)},[flow.statusWs]);
  useEffect(()=>{
    const receive=(event:any)=>{
      const value=event.detail;
      if(value?.port&&value?.token)setBridgeConfig(value);
    };
    window.addEventListener('rosh:update-bridge',receive);
    return()=>window.removeEventListener('rosh:update-bridge',receive);
  },[]);
  useEffect(()=>{
    const previousOverflow=document.body.style.overflow;
    document.body.style.overflow='hidden';
    return()=>{document.body.style.overflow=previousOverflow};
  },[]);
  useEffect(()=>setProgress(flow.progress||null),[flow.progress]);
  useEffect(()=>{
    if(flow.status!=='installing'||!socketConfig?.port||!socketConfig?.token){
      setSocketConnected(false);
      return;
    }
    let disposed=false;
    let socket:WebSocket|null=null;
    let reconnectTimer:number|undefined;
    let delay=700;
    const connect=()=>{
      if(disposed)return;
      const scheme=window.location.protocol==='https:'?'wss:':'ws:';
      const rawHost=window.location.hostname;
      const host=rawHost.includes(':')&&!rawHost.startsWith('[')?`[${rawHost}]`:rawHost;
      const url=`${scheme}//${host}:${Number(socketConfig.port)}${socketConfig.path||'/ws'}?token=${encodeURIComponent(String(socketConfig.token))}`;
      try{
        socket=new WebSocket(url);
        socket.onopen=()=>{delay=700;setSocketConnected(true)};
        socket.onmessage=event=>{
          try{
            const value=JSON.parse(event.data);
            if(flow.attemptId&&flow.attemptId!=='pending'&&value?.attempt_id!==flow.attemptId)return;
            setProgress(value);
            onProgress?.(value);
          }catch{}
        };
        socket.onclose=()=>{
          setSocketConnected(false);
          if(!disposed){
            reconnectTimer=window.setTimeout(connect,delay);
            delay=Math.min(8000,Math.round(delay*1.6));
          }
        };
        socket.onerror=()=>{try{socket?.close()}catch{}};
      }catch{
        setSocketConnected(false);
        if(!disposed){
          reconnectTimer=window.setTimeout(connect,delay);
          delay=Math.min(8000,Math.round(delay*1.6));
        }
      }
    };
    connect();
    return()=>{
      disposed=true;
      if(reconnectTimer!==undefined)window.clearTimeout(reconnectTimer);
      try{socket?.close()}catch{}
      setSocketConnected(false);
    };
  },[flow.status,flow.attemptId,socketConfig?.port,socketConfig?.token,socketConfig?.path]);
  useEffect(()=>{
    // The dedicated updater WebSocket is the primary progress source.
    // REST is only a reconnect fallback while that socket is unavailable.
    // Once the detached bridge credentials are known, never poll the old API:
    // that API is intentionally stopped during handoff. Reconnect directly to
    // the bridge until the new supervisor publishes a terminal event.
    // Keep the durable API fallback active until the detached updater
    // socket has actually completed its WebSocket handshake. Having credentials
    // or a port is not proof that the bridge is listening/reachable.
    if(flow.status!=='installing'||socketConnected)return;
    let disposed=false;
    let timer:number|undefined;
    const poll=async()=>{
      try{
        const value=await api.updateProgress();
        const result=value?.last_update;
        const resultAttempt=String(result?.attempt_id||'');
        if(result&&(!flow.attemptId||flow.attemptId==='pending'||resultAttempt===flow.attemptId)&&['completed','rolled_back','failed','restored'].includes(String(result.status||''))){
          onProgress?.(result);
        }else{
          const latest=value?.update_progress;
          const latestAttempt=String(latest?.attempt_id||'');
          if(latest&&(!flow.attemptId||flow.attemptId==='pending'||latestAttempt===flow.attemptId)){
            setProgress(latest);
            onProgress?.(latest);
          }
          // The API can publish the bridge endpoint after a page reload or
          // when the initial apply response raced with the installing event.
          const bridge=value?.update_status_ws;
          if(bridge?.port&&bridge?.token&&(!flow.attemptId||flow.attemptId==='pending'||latestAttempt===flow.attemptId)){
            window.dispatchEvent(new CustomEvent('rosh:update-bridge',{detail:bridge}));
          }
        }
      }catch{}
      if(!disposed)timer=window.setTimeout(poll,1400);
    };
    void poll();
    return()=>{
      disposed=true;
      if(timer!==undefined)window.clearTimeout(timer);
    };
  },[flow.status,flow.attemptId,socketConnected,socketConfig?.port]);

  useEffect(()=>{
    if(flow.status!=='installing')return;
    const timer=window.setInterval(()=>setClockNow(Date.now()),1000);
    return()=>window.clearInterval(timer);
  },[flow.status]);
  const complete=flow.status==='complete'||flow.status==='recovered';
  const failed=flow.status==='failed';
  const versionRows=[
    ['Установлена сейчас',flow.installedVersion||'—'],
    ['Предыдущая рабочая',flow.previousVersion||'—'],
    ['Пытались установить',flow.attemptedVersion||flow.version||'—'],
    ['Версия GitHub',flow.serverVersion||'—'],
  ];
  const progressPercent=(
    progress?.progress_determinate&&progress?.progress_percent!=null
      ?Math.max(0,Math.min(100,Number(progress.progress_percent)))
      :null
  );
  const startedAt=progress?.started_at?Date.parse(progress.started_at):0;
  const elapsedSeconds=startedAt>0?Math.max(0,Math.floor((clockNow-startedAt)/1000)):null;
  const elapsedLabel=elapsedSeconds==null?'':elapsedSeconds<60
    ?`Прошло ${elapsedSeconds} с`
    :`Прошло ${Math.floor(elapsedSeconds/60)} мин ${elapsedSeconds%60} с`;
  const phaseLabel=String(progress?.phase_label||'Ожидаю запуск updater…');
  const progressDetail=String(progress?.detail||'');
  const remedies=flow.rollbackCompleted?[
    'Предыдущие файлы GraphSieve автоматически восстановлены и проверены.',
    'Не удаляй .runtime/updates: там хранится последняя рабочая резервная копия.',
    'Если приложение продолжает сбоить, сохрани .runtime/service/service.log и backend.log.',
  ]:[
    'Автоматический откат не завершился. Не запускай обновление повторно, пока не восстановлена рабочая версия.',
    'Не удаляй .runtime/updates и показанную ниже резервную копию. В ней сохранены файлы для ручного восстановления.',
    'Сохрани .runtime/service/service.log и backend.log. Если службы не запускаются, восстановление нужно продолжить из резервной копии.',
  ];
  return <div
    role="dialog"
    aria-modal="true"
    aria-label="Состояние обновления GraphSieve"
    tabIndex={-1}
    onKeyDown={(event:any)=>{if(event.key==='Escape'){event.preventDefault();event.stopPropagation()}}}
    style={{
      position:'fixed',
      inset:0,
      zIndex:12000,
      display:'grid',
      placeItems:'center',
      padding:16,
      background:'rgba(3,6,12,.76)',
      backdropFilter:'blur(9px)',
      WebkitBackdropFilter:'blur(9px)',
      pointerEvents:'auto',
      overscrollBehavior:'contain',
    }}
  >
    <section
      className={`update-fullscreen-card ${complete?'is-complete':failed?'is-failed':'is-installing'}`}
      style={{
        pointerEvents:'auto',
        textAlign:'center',
        width:'min(640px, calc(100vw - 32px))',
        maxHeight:'min(88vh, 760px)',
        overflowY:'auto',
        padding:16,
        borderRadius:18,
        border:'1px solid var(--border, rgba(148,163,184,.24))',
        boxShadow:'0 18px 55px rgba(0,0,0,.3)',
        background:'var(--panel, var(--surface, #171a22))',
        backdropFilter:'blur(18px)',
      }}
    >
      <div style={{position:'relative',display:'flex',alignItems:'center',justifyContent:'center',minWidth:0,minHeight:36,padding:'0 42px'}}>
        <span style={{position:'absolute',left:0,top:0,display:'grid',placeItems:'center',width:34,height:34,borderRadius:11,flex:'0 0 auto',background:'rgba(148,163,184,.14)'}}>
          {complete?<CheckCircle2 size={19}/>:failed?<AlertCircle size={19}/>:<RefreshCw size={18} className="update-fullscreen-spinner"/>}
        </span>
        <div style={{width:'100%',minWidth:0,textAlign:'center'}}>
          <b style={{display:'block',fontSize:14}}>{complete?(flow.status==='recovered'?'Восстановление завершено':'Обновление успешно установлено'):failed?'Проблема при обновлении':'Установка обновления'}</b>
          <small style={{opacity:.72}}>{flow.version?'GraphSieve '+flow.version:'GraphSieve'}</small>
        </div>
        {failed&&<button type="button" className="icon-btn" onClick={onReturn} aria-label="Закрыть уведомление" style={{position:'absolute',right:0,top:0}}>×</button>}
      </div>
      {flow.status==='installing'&&<>
        <div style={{display:'flex',justifyContent:'center',gap:18,alignItems:'center',marginTop:14}}>
          <b style={{fontSize:13}}>{phaseLabel}</b>
          <strong style={{fontVariantNumeric:'tabular-nums',fontSize:14}}>{progressPercent==null?'…':progressPercent+'%'}</strong>
        </div>
        <div style={{height:7,marginTop:8,overflow:'hidden',borderRadius:99,background:'rgba(148,163,184,.18)'}}>
          <i style={{
            display:'block',height:'100%',
            width:progressPercent==null?'28%':progressPercent+'%',
            borderRadius:99,background:'var(--accent, #e87932)',
            transition:'width .35s ease',
            animation:progressPercent==null?'update-progress-indeterminate 1.4s ease-in-out infinite':'none',
          }}/>
        </div>
        <div style={{display:'flex',flexDirection:'column',alignItems:'center',justifyContent:'center',gap:6,width:'100%',minWidth:0,marginTop:9,textAlign:'center'}}>
          <p style={{display:'block',boxSizing:'border-box',width:'100%',maxWidth:'100%',margin:0,padding:0,fontSize:12,lineHeight:1.5,opacity:.88,textAlign:'center',overflowWrap:'anywhere'}}>{progress?.message||flow.message||'Устанавливаю файлы и перезапускаю службы…'}</p>
          <small style={{display:'block',boxSizing:'border-box',width:'100%',maxWidth:'100%',margin:0,opacity:.72,fontSize:11,lineHeight:1.45,textAlign:'center',overflowWrap:'anywhere'}}>{progressDetail||'Выполняю текущую операцию обновления'}</small>
          <div style={{display:'flex',flexWrap:'wrap',alignItems:'center',justifyContent:'center',gap:'4px 14px',width:'100%',minWidth:0,marginTop:2,textAlign:'center'}}>
            <small style={{display:'block',flex:'0 1 auto',minWidth:0,opacity:.72,textAlign:'center',fontVariantNumeric:'tabular-nums'}}>{elapsedLabel}</small>
            <small style={{display:'block',flex:'0 1 auto',minWidth:0,color:socketConnected?'#22c55e':'#f59e0b',textAlign:'center',overflowWrap:'anywhere'}}>{socketConnected?'Канал обновлений подключён':'Канал переподключается…'}</small>
          </div>
        </div>
      </>}
      {failed&&<>
        <p style={{fontSize:13,margin:'12px 0 4px'}}>{flow.message||'Обновление не завершилось.'}</p>
        <details style={{marginTop:8,fontSize:12}}>
          <summary style={{cursor:'pointer',fontWeight:600}}>Диагностика и журнал ошибки</summary>
          <div style={{display:'grid',gridTemplateColumns:'minmax(0,1fr) minmax(0,1fr)',gap:7,textAlign:'left',marginTop:10}}>
            {versionRows.map(([label,value])=><div key={label} style={{padding:8,border:'1px solid var(--border, rgba(148,163,184,.2))',borderRadius:9,minWidth:0}}>
              <small style={{display:'block',opacity:.68}}>{label}</small><b style={{overflowWrap:'anywhere'}}>{value}</b>
            </div>)}
          </div>
          <pre style={{maxHeight:210,overflow:'auto',whiteSpace:'pre-wrap',overflowWrap:'anywhere',fontSize:10,lineHeight:1.4,padding:10,borderRadius:9,background:'rgba(0,0,0,.22)',marginTop:8}}>{Array.isArray(flow.errorLog)&&flow.errorLog.length?flow.errorLog.join('\\n'):'Подробный журнал не сохранён. Полные журналы находятся в .runtime/service/.'}</pre>
          {flow.rollbackBackup&&<p style={{overflowWrap:'anywhere'}}><b>Резервная копия:</b> <code>{flow.rollbackBackup}</code></p>}
          <small>{flow.rollbackCompleted?'Предыдущая рабочая версия восстановлена.':'Откат не завершён. Не запускай обновление повторно, пока службы не восстановлены.'}</small>
        </details>
      </>}
      {complete&&<div style={{marginTop:14}}>
        <div style={{display:'flex',justifyContent:'space-between',gap:10,alignItems:'center'}}><b style={{fontSize:13}}>{flow.status==='recovered'?'Рабочая версия восстановлена':'Обновление успешно установлено'}</b><strong style={{fontVariantNumeric:'tabular-nums'}}>100%</strong></div>
        <div style={{height:7,marginTop:8,overflow:'hidden',borderRadius:99,background:'rgba(148,163,184,.18)'}}><i style={{display:'block',width:'100%',height:'100%',borderRadius:99,background:'#22c55e'}}/></div>
        <p style={{fontSize:12,margin:'10px 0 0',opacity:.88}}>{flow.message||'Система GraphSieve готова к работе.'}</p>
        <small style={{display:'block',marginTop:7,opacity:.75}}>Перезапускаю интерфейс и проверяю, что загружена новая версия. Не закрывайте это окно.</small>
      </div>}
      <style>{'@keyframes update-progress-indeterminate{0%{transform:translateX(-130%)}100%{transform:translateX(470%)}}'}</style>
    </section>
  </div>;
}


function QuickSetupWizard({onClose,notify}:any){
 const [data,setData]=useState<any>({modules:[],hardware:{}});const [busy,setBusy]=useState(false);const [message,setMessage]=useState('');const [logs,setLogs]=useState<string[]>([]);
 const scan=async()=>{setBusy(true);try{setData(await api.scanModules());setMessage('Сканирование завершено. Проверь найденные модули и пути.')}catch(e:any){setMessage(e.message)}finally{setBusy(false)}};
 useEffect(()=>{scan();const onEvent=(event:any)=>{const e=event.detail||{};if(e.type==='module.install.log')setLogs(v=>[...v.slice(-199),`[${e.module_id}] ${e.line}`])};window.addEventListener('rosh:module-event',onEvent);return()=>window.removeEventListener('rosh:module-event',onEvent)},[]);
 const installAll=async()=>{const todo=(data.modules||[]).filter((m:any)=>m.managed&&!m.installed);if(!todo.length){setMessage('Все управляемые модули уже установлены.');return}if(!await askConfirm(`Установить ${todo.length} управляемых модулей? Python-пакеты попадут в backend/.venv, whisper.cpp — в .runtime/tools.`))return;setBusy(true);let ok=0;for(const m of todo){setMessage(`Устанавливаю ${m.title}…`);try{await api.installModule(m.id);ok++}catch(e:any){setMessage(`${m.title}: ${e.message}`)}}try{setData(await api.scanModules())}catch{}setBusy(false);setMessage(`Успешно установлено модулей: ${ok} из ${todo.length}.`)};
 const auto=async()=>{const r=data.hardware?.recommendations||{};try{await api.saveModelConfig({vision_model:r.vision,text_model:r.text,siglip_device:r.siglip_device,whisper_model:r.whisper});notify('Автоматический подбор моделей применён')}catch(e:any){notify(e.message)}};
 return <div className="quick-setup-backdrop"><div className="quick-setup panel"><div className="quick-setup-head"><div><div className="eyebrow">WELCOME TO GraphSieve</div><h2>Быстрая настройка системы</h2><p>Проверим инструменты, подберём модели и подготовим локальные модули.</p></div><button className="icon-btn" onClick={onClose}><X/></button></div><div className="hardware-summary"><div><b>Характеристики ПК</b><small>{data.hardware?.cpu_count||'—'} потоков CPU · {data.hardware?.ram_gb??'—'} ГБ RAM · {data.hardware?.gpu||'GPU не обнаружена'} · {data.hardware?.vram_mb||0} МБ VRAM</small></div><button className="subtle-btn" onClick={scan} disabled={busy}><RefreshCw size={14}/> Сканировать</button></div><div className="quick-module-list">{(data.modules||[]).map((m:any)=><div key={m.id}><span className={m.installed?'module-ok':'module-missing'}>{m.installed?'●':'○'}</span><b>{m.title}</b><small>{m.path||m.install_hint||'Не обнаружен'}</small><em>{m.installed?'Найден':'Не найден'}</em></div>)}</div><div className="inline-actions"><button className="primary-btn" onClick={installAll} disabled={busy}>Установить все доступные модули</button><button className="subtle-btn" onClick={auto} disabled={busy}>Автоподбор AI-моделей</button></div>{message&&<div className="hint-box">{message}</div>}{logs.length>0&&<pre className="module-install-log">{logs.join('\n')}</pre>}<div className="quick-setup-foot"><small>Ollama, FFmpeg и Tesseract — внешние программы. Установи их отдельно или укажи существующие пути во вкладке «Настройки → Модули».</small><button className="primary-btn" onClick={onClose}>Завершить настройку</button></div></div></div>
}

function AuthScreen({mode,onAuthenticated}:{mode:'setup'|'login';onAuthenticated:(user:any)=>void}){
  const [username,setUsername]=useState('');
  const [displayName,setDisplayName]=useState('');
  const [password,setPassword]=useState('');
  const [showPassword,setShowPassword]=useState(false);
  const [busy,setBusy]=useState(false);
  const [error,setError]=useState('');
  const setupAllowed=['127.0.0.1','localhost','::1'].includes(window.location.hostname);
  const submit=async(e:FormEvent)=>{
    e.preventDefault();setError('');setBusy(true);
    try{
      const result=mode==='setup'
        ?await api.authBootstrap({username,display_name:displayName,password})
        :await api.authLogin(username,password);
      onAuthenticated(result.user);
    }catch(err:any){setError(err.message||'Не удалось выполнить вход')}
    finally{setBusy(false)}
  };
  return <div className="auth-screen"><div className="auth-card"><div className="auth-logo"><div className="brand-mark"><img src="/graphsieve-icon.svg" alt="" aria-hidden="true" style={{width:"100%",height:"100%",display:"block",objectFit:"cover",borderRadius:"inherit"}}/></div><div><b>Graph<span>Sieve</span></b><small>PRIVATE MEDIA SERVER</small></div></div>
    <div className="auth-kicker"><Shield size={14}/>{mode==='setup'?'ПЕРВОНАЧАЛЬНАЯ НАСТРОЙКА':'ЗАЩИЩЁННЫЙ ДОСТУП'}</div>
    <h1>{mode==='setup'?'Создай аккаунт владельца':'С возвращением'}</h1>
    <p>{mode==='setup'?'Этот первый аккаунт получит полный контроль над библиотекой и сможет приглашать других пользователей. Создай его на ПК через 127.0.0.1; регистрация с телефона по Wi-Fi закрыта.':'Войди, чтобы открыть личную медиатеку.'}</p>
    <form onSubmit={submit}>
      <label>Логин<input autoComplete="username" value={username} onChange={e=>setUsername(e.target.value)} minLength={3} maxLength={40} required placeholder="например, roshkam"/></label>
      {mode==='setup'&&<label>Отображаемое имя<input value={displayName} onChange={e=>setDisplayName(e.target.value)} maxLength={120} placeholder="Как тебя показывать"/></label>}
      <label>Пароль<div className="password-field"><input autoComplete={mode==='setup'?'new-password':'current-password'} type={showPassword?'text':'password'} value={password} onChange={e=>setPassword(e.target.value)} minLength={mode==='setup'?12:1} maxLength={256} required placeholder={mode==='setup'?'Минимум 12 символов':'Твой пароль'}/><button type="button" className="icon-btn" onClick={()=>setShowPassword(!showPassword)}>{showPassword?<EyeOff size={16}/>:<Eye size={16}/>}</button></div></label>
      {mode==='setup'&&<div className="auth-security-note"><LockKeyhole size={15}/> Пароль хранится только в виде Argon2id-хеша. Открытой регистрации нет; первый владелец создаётся только локально.{!setupAllowed&&' Открой на серверном ПК http://127.0.0.1:5173.'}</div>}
      {error&&<div className="auth-error">{error}</div>}
      <button className="primary-btn auth-submit" disabled={busy||(mode==='setup'&&!setupAllowed)}>{busy?'Проверяю…':mode==='setup'?'Создать владельца':'Войти в библиотеку'}</button>
    </form>
    <div className="auth-foot"><LockKeyhole size={13}/> Локальная авторизация · Refresh-токены с ротацией</div>
  </div></div>;
}

function AccountsPage({currentUser,notify}:any){
  const [users,setUsers]=useState<any[]>([]);
  const [sessions,setSessions]=useState<any[]>([]);
  const [form,setForm]=useState<any>({username:'',display_name:'',password:'',role:'viewer',can_view_adult:false});
  const [passwordForm,setPasswordForm]=useState({current:'',next:'',confirm:''});
  const [busy,setBusy]=useState(false);
  const [showForm,setShowForm]=useState(false);
  const isAdmin=currentUser.role!=='viewer';
  const load=()=>Promise.all([isAdmin?api.users():Promise.resolve([]),api.sessions()]).then(([u,s])=>{setUsers(u);setSessions(s)}).catch((e:any)=>notify(e.message));
  useEffect(()=>{load()},[currentUser.id,currentUser.role]);
  const create=async(e:FormEvent)=>{e.preventDefault();setBusy(true);try{await api.createUser(form);setForm({username:'',display_name:'',password:'',role:'viewer',can_view_adult:false});setShowForm(false);notify('Аккаунт создан');await load()}catch(e:any){notify(e.message)}finally{setBusy(false)}};
  const toggle=async(user:any)=>{try{await api.updateUser(user.id,{is_active:!user.is_active});notify(user.is_active?'Аккаунт отключён':'Аккаунт включён');await load()}catch(e:any){notify(e.message)}};
  const resetPassword=async(user:any)=>{const password=await askInput(`Новый пароль для ${user.username} (минимум 12 символов):`);if(password===null)return;if(password.length<12){notify('Пароль должен содержать минимум 12 символов');return}try{await api.updateUser(user.id,{password});notify('Пароль изменён. Все прежние сессии этого аккаунта отозваны.');await load()}catch(e:any){notify(e.message)}};
  const changeOwnPassword=async(e:FormEvent)=>{e.preventDefault();if(passwordForm.next.length<12){notify('Новый пароль должен содержать минимум 12 символов');return}if(passwordForm.next!==passwordForm.confirm){notify('Новые пароли не совпадают');return}setBusy(true);try{const result=await api.changePassword(passwordForm.current,passwordForm.next);setPasswordForm({current:'',next:'',confirm:''});notify(result.message||'Пароль обновлён');await load()}catch(e:any){notify(e.message)}finally{setBusy(false)}};
  const remove=async(user:any)=>{if(!await askConfirm(`Удалить аккаунт ${user.username}? Все его сессии будут отозваны.`))return;try{await api.deleteUser(user.id);await load();notify('Аккаунт удалён')}catch(e:any){notify(e.message)}};
  const revoke=async(session:any)=>{if(session.current&&!await askConfirm('Отозвать текущую сессию? Придётся войти снова.'))return;try{await api.revokeSession(session.id);await load();if(session.current){setTimeout(()=>window.location.reload(),500)}else notify('Сессия отозвана')}catch(e:any){notify(e.message)}};
  return <div className="account-page">
    <div className="hint-box"><Shield size={17}/><span>Аккаунт: <b>{currentUser.display_name||currentUser.username}</b> · {currentUser.role==='owner'?'Владелец':currentUser.role==='admin'?'Администратор':'Только просмотр'}. Пароли хранятся как Argon2id-хеши. Доступ защищён отдельными сессиями для каждого устройства.</span></div>
    <div className="section-row"><div><h3>Смена моего пароля</h3><p>После смены все остальные устройства выйдут из аккаунта; это устройство останется подключённым.</p></div></div>
    <form className="panel account-create-form password-change-form" onSubmit={changeOwnPassword}>
      <label>Текущий пароль<input type="password" autoComplete="current-password" value={passwordForm.current} onChange={e=>setPasswordForm({...passwordForm,current:e.target.value})} required/></label>
      <label>Новый пароль<input type="password" autoComplete="new-password" minLength={12} maxLength={256} value={passwordForm.next} onChange={e=>setPasswordForm({...passwordForm,next:e.target.value})} required/></label>
      <label>Повтори новый пароль<input type="password" autoComplete="new-password" minLength={12} maxLength={256} value={passwordForm.confirm} onChange={e=>setPasswordForm({...passwordForm,confirm:e.target.value})} required/></label>
      <div className="inline-actions"><button className="primary-btn" disabled={busy}>{busy?'Обновляю…':'Изменить пароль'}</button></div>
    </form>
    {isAdmin&&<>
      <div className="section-row"><div><h3>Пользователи</h3><p>{users.length} аккаунтов в библиотеке</p></div><button className="primary-btn" onClick={()=>setShowForm(!showForm)}><Plus size={15}/> Добавить аккаунт</button></div>
      {showForm&&<form className="panel account-create-form" onSubmit={create}><label>Логин<input value={form.username} onChange={e=>setForm({...form,username:e.target.value})} minLength={3} maxLength={40} required/></label><label>Имя<input value={form.display_name} onChange={e=>setForm({...form,display_name:e.target.value})} maxLength={120}/></label><label>Временный пароль<input type="password" autoComplete="new-password" value={form.password} onChange={e=>setForm({...form,password:e.target.value})} minLength={12} maxLength={256} required/></label><label>Роль<select value={form.role} onChange={e=>setForm({...form,role:e.target.value})}><option value="viewer">Просмотр</option>{currentUser.role==='owner'&&<option value="admin">Администратор</option>}</select></label>{currentUser.role==='owner'&&<label className="policy-toggle compact-policy"><span><b>Доступ к 18+</b><small>Пользователь всё равно увидит только разрешённые группы.</small></span><input type="checkbox" checked={!!form.can_view_adult} onChange={e=>setForm({...form,can_view_adult:e.target.checked})}/><i/></label>}<div className="inline-actions"><button className="primary-btn" disabled={busy}>{busy?'Создаю…':'Создать'}</button><button type="button" className="subtle-btn" onClick={()=>setShowForm(false)}>Отмена</button></div></form>}
      <div className="account-list">{users.map(item=><div className="panel account-row" key={item.id}><div className="avatar">{(item.display_name||item.username)[0].toUpperCase()}</div><div className="account-main"><b>{item.display_name||item.username}</b><small>@{item.username} · {item.role==='owner'?'Владелец':item.role==='admin'?'Администратор':'Просмотр'}</small></div><span className={`badge ${item.is_active?'completed':'queued'}`}>{item.is_active?'Активен':'Отключён'}</span><button className="subtle-btn" onClick={()=>resetPassword(item)}>Пароль</button>{currentUser.role==='owner'&&item.role!=='owner'&&<button className={`subtle-btn ${item.can_view_adult?'adult-enabled':''}`} onClick={async()=>{try{await api.updateUser(item.id,{can_view_adult:!item.can_view_adult});await load();notify(!item.can_view_adult?'Разрешён просмотр 18+':'Доступ к 18+ отозван')}catch(e:any){notify(e.message)}}}>{item.can_view_adult?'18+ разрешён':'Разрешить 18+'}</button>}{item.role!=='owner'&&<><button className="subtle-btn" onClick={()=>toggle(item)}>{item.is_active?'Отключить':'Включить'}</button><button className="subtle-btn danger-btn" onClick={()=>remove(item)}><X size={14}/></button></>}</div>)}</div>
    </>}
    <div className="section-row"><div><h3>Активные сессии</h3><p>{isAdmin?'Устройства, которые сейчас имеют доступ к медиатеке.':'Мои устройства, на которых выполнен вход.'}</p></div><button className="subtle-btn" onClick={load}><RefreshCw size={14}/> Обновить</button></div>
    <div className="session-list">{sessions.map(session=><div className="panel session-row" key={session.id}><div className="session-icon">{/Mobile|Android|iPhone/i.test(session.user_agent)?<Smartphone size={17}/>:<Monitor size={17}/>}</div><div className="session-main"><b>{session.label} {session.current&&<span className="current-session">· Это устройство</span>}</b><small>{isAdmin?`Пользователь #${session.user_id} · `:''}{session.ip_address||'IP не определён'} · Активность: {new Date(session.last_seen_at+'Z').toLocaleString()}</small><small className="session-agent">{session.user_agent}</small></div><button className="subtle-btn danger-btn" onClick={()=>revoke(session)}>Отозвать</button></div>)}{sessions.length===0&&<Empty icon={LockKeyhole} title="Активных сессий нет" desc="Текущая сессия появится после обновления страницы."/>}</div>
  </div>;
}
function formatBytes(n:number){if(!n)return '0 Б';let i=0,u=['Б','КБ','МБ','ГБ','ТБ'];while(n>=1024&&i<u.length-1){n/=1024;i++}return `${n.toFixed(1)} ${u[i]}`}
function Stat({label,value,sub,icon:Icon,color='blue',onClick}:any){return <div className="stat-card" role={onClick?'button':undefined} tabIndex={onClick?0:undefined} onClick={onClick} onKeyDown={onClick?(e:any)=>{if(e.key==='Enter'||e.key===' '){e.preventDefault();onClick()}}:undefined} style={onClick?{cursor:'pointer'}:undefined}><div className={`stat-icon ${color}`}><Icon size={18}/></div><div className="stat-label">{label}</div><div className="stat-value">{value??'—'}</div><div className="stat-sub">{sub}</div></div>}
function Overview({data,status,setPage}:any){return <><div className="stats-grid"><Stat label="Всего материалов" value={data?.total??'—'} sub="В личной библиотеке" icon={GalleryHorizontal}/><Stat label="Фотографии" value={data?.photos??'—'} sub="Изображения и скриншоты" icon={ImageIcon} color="violet"/><Stat label="Видеозаписи" value={data?.videos??'—'} sub="Видеоархив" icon={Video} color="orange"/><Stat label="Проиндексировано" value={data?.completed??'—'} sub={`${data?.pending??0} ожидают анализа`} icon={CheckCircle2} color="green"/></div><div className="overview-grid"><div className="panel welcome-panel"><div className="welcome-art"><div className="orb orb-one"/><div className="orb orb-two"/><div className="memory-symbol"><Sparkles size={31}/></div><div className="float-chip chip-a"><Images size={15}/> Фото</div><div className="float-chip chip-b"><Video size={15}/> Видео</div><div className="float-chip chip-c"><Network size={15}/> Контекст</div></div><div className="welcome-copy"><div className="eyebrow">ТВОЯ ИСТОРИЯ, НАКОНЕЦ-ТО ПОИСКОВАЯ</div><h2>Воспоминания обретают смысл.</h2><p>GraphSieve анализирует содержимое файлов, понимает контекст каталогов и связывает похожие события. Всё работает локально на твоём компьютере.</p><button className="primary-btn" onClick={()=>setPage('catalogs')}>Начать с папки <ChevronRight size={16}/></button></div></div><div className="panel activity-panel"><div className="panel-title"><div><h3>Состояние системы</h3><p>Текущая активность</p></div><span className="live-dot">LIVE</span></div><div className="activity-state"><div className="activity-icon"><Cpu size={20}/></div><div><b>{status.running?(status.paused?'Обработка приостановлена':'Идёт анализ файлов'):'Ожидание задач'}</b><small>{status.current?.name||'Добавь каталог, чтобы начать'}</small></div></div>{status.current&&<><div className="progress-meta"><span>{status.current.stage||'Обработка'}</span><b>{status.current.progress||0}%</b></div><div className="progress-track"><i style={{width:`${status.current.progress||0}%`}}/></div></>}<div className="activity-footer"><span><i className="green-dot"/> Ollama API</span><span><i className="green-dot"/> Локальная БД</span></div><button className="text-btn" onClick={()=>setPage('processing')}>Открыть центр обработки <ChevronRight size={15}/></button></div></div><div className="section-row"><div><h3>Быстрый доступ</h3><p>Основные разделы библиотеки</p></div></div><div className="quick-grid">{[{icon:FolderOpen,title:'Каталоги',desc:'Источники файлов',id:'catalogs',tone:'blue'},{icon:Tags,title:'Умные группы',desc:'Подборки по смыслу',id:'groups',tone:'violet'},{icon:Network,title:'Граф знаний',desc:'Связи и контекст',id:'graph',tone:'orange'},{icon:Search,title:'Семантический поиск',desc:'Найди по описанию',id:'search',tone:'green'}].map(x=><button className="quick-card" key={x.id} onClick={()=>setPage(x.id)}><div className={`quick-icon ${x.tone}`}><x.icon size={19}/></div><div><b>{x.title}</b><small>{x.desc}</small></div><ChevronRight size={16}/></button>)}</div></>}
function Empty({icon:Icon,title,desc,action,click}:any){return <div className="empty"><div className="empty-icon"><Icon size={25}/></div><h3>{title}</h3><p>{desc}</p>{action&&<button className="primary-btn" onClick={click}><Plus size={16}/>{action}</button>}</div>}
function Catalogs({notify,refresh}:any){
  const [items,setItems]=useState<any[]>([]);
  const [path,setPath]=useState('');
  const [loading,setLoading]=useState(false);
  const [watch,setWatch]=useState(true);
  const [removeTarget,setRemoveTarget]=useState<any>(null);
  const [removeBusy,setRemoveBusy]=useState(false);
  const [removeProgress,setRemoveProgress]=useState<any>(null);
  const load=()=>api.catalogs().then(setItems).catch((e:any)=>notify(e.message));
  useEffect(()=>{
    load();
    const onChange=()=>load();
    const onProgress=(event:Event)=>{
      const d=(event as CustomEvent).detail||{};
      setItems(old=>old.map(item=>item.id===d.catalog_id?{
        ...item,scan_status:d.status||'scanning',scan_seen:d.seen??item.scan_seen,
        scan_added:d.added??item.scan_added,scan_errors:d.errors??item.scan_errors,
        scan_error:d.status==='error'?'Сканирование завершилось с ошибкой':item.scan_error
      }:item));
    };
    window.addEventListener('rosh:library-changed',onChange);
    window.addEventListener('rosh:catalog-progress',onProgress);
    return()=>{
      window.removeEventListener('rosh:library-changed',onChange);
      window.removeEventListener('rosh:catalog-progress',onProgress);
    };
  },[]);
  const add=async()=>{
    if(!path.trim())return;
    setLoading(true);
    try{await api.addCatalog(path,watch);setPath('');await load();notify('Каталог добавлен')}
    catch(e:any){notify(e.message)}
    finally{setLoading(false)}
  };
  const scan=async(id:number)=>{
    try{const r=await api.scan(id);notify(r.message||'Сканирование запущено');refresh();load()}
    catch(e:any){notify(e.message)}
  };
  const scanAll=async()=>{
    try{const r=await api.scanAll();notify('Запущено каталогов: '+(r.started?.length||0));load()}
    catch(e:any){notify(e.message)}
  };
  const remove=async(mode:'hide'|'delete')=>{
    const target=removeTarget;
    if(!target||removeBusy)return;
    setRemoveBusy(true);
    setRemoveProgress({
      active:true,completed:false,error:false,mode,percent:0,processed:0,total:0,
      stage:'preparing',
      message:mode==='delete'?'Подготавливаем удаление данных анализа…':'Останавливаем каталог…'
    });
    let pollInFlight=false;
    const poll=async()=>{
      if(pollInFlight)return;
      pollInFlight=true;
      try{
        const state=await api.catalogRemovalProgress(target.id);
        if(state&&state.mode===mode)setRemoveProgress(state);
      }catch{
        // A transient status read must not stop the destructive request.
      }finally{pollInFlight=false}
    };
    let pollTimer:number|undefined;
    try{
      const operation=api.removeCatalog(target.id,mode);
      pollTimer=window.setInterval(poll,300);
      window.setTimeout(poll,100);
      const result=await operation;
      if(pollTimer!==undefined)window.clearInterval(pollTimer);
      setRemoveProgress({
        active:false,completed:true,error:false,mode,percent:100,
        processed:0,total:0,stage:'completed',message:'Операция завершена.'
      });
      setRemoveTarget(null);
      await load();
      refresh();
      notify(result.message||(mode==='hide'?'Каталог скрыт и выключен':'Данные анализа каталога удалены'));
    }catch(e:any){
      if(pollTimer!==undefined)window.clearInterval(pollTimer);
      setRemoveProgress({
        active:false,completed:false,error:true,mode,
        stage:'error',message:e.message||'Не удалось выполнить операцию с каталогом'
      });
      notify(e.message||'Не удалось выполнить операцию с каталогом');
      await load();
    }finally{
      if(pollTimer!==undefined)window.clearInterval(pollTimer);
      setRemoveBusy(false);
    }
  };
  const enable=async(id:number)=>{
    try{
      const result=await api.updateCatalog(id,{enabled:true});
      await load();refresh();
      notify('Каталог включён. Сохранённые задачи возвращены в очередь.');
    }catch(e:any){notify(e.message)}
  };
  return <>
    <div className="panel add-folder-panel">
      <div className="add-folder-icon"><FolderPlus size={22}/></div>
      <div className="add-folder-copy">
        <h3>Подключить каталог</h3>
        <p>Укажи абсолютный путь к папке на компьютере, где запущен backend.</p>
        <div className="path-input-row">
          <input value={path} onChange={e=>setPath(e.target.value)} placeholder="Например: E:\Фото\МЖД 2023" onKeyDown={e=>e.key==='Enter'&&add()}/>
          <button className="primary-btn" disabled={loading||!path.trim()} onClick={add}>{loading?'Добавление…':<><Plus size={16}/> Добавить</>}</button>
        </div>
        <label className="watch-check"><input type="checkbox" checked={watch} onChange={e=>setWatch(e.target.checked)}/> Следить за новыми файлами автоматически</label>
      </div>
    </div>
    <div className="section-row">
      <div><h3>Подключённые источники</h3><p>{items.length} каталогов в библиотеке</p></div>
      <div className="inline-actions"><button className="subtle-btn" onClick={scanAll}><Play size={14}/> Сканировать все</button><button className="subtle-btn" onClick={load}><RefreshCw size={15}/> Обновить</button></div>
    </div>
    {items.length===0
      ?<Empty icon={FolderOpen} title="Пока нет каталогов" desc="Добавь папку с фотографиями или видео. Оригиналы останутся на месте."/>
      :<div className="catalog-list">{items.map(c=><div className="catalog-row" key={c.id}>
        <div className="catalog-icon"><FolderOpen size={20}/></div>
        <div className="catalog-info">
          <b>{c.name}</b>
          <small>{c.path}{!c.exists?' · диск или папка недоступны':''}{c.watch?' · наблюдение включено':''}</small>
          {!c.enabled
            ?<small className="scan-error">Выключен · медиа скрыты · анализ и хеширование остановлены</small>
            :c.scan_status==='scanning'
              ?<small className="scan-running">Сканирование: просмотрено {c.scan_seen||0}, добавлено {c.scan_added||0}, ошибок {c.scan_errors||0}</small>
              :c.scan_status==='error'||c.scan_status==='interrupted'
                ?<small className="scan-error">{c.scan_error||'Нужен повторный запуск сканирования'}</small>
                :c.scan_status==='completed_with_errors'
                  ?<small className="scan-error">Завершено с ошибками: {c.scan_errors}</small>
                  :c.scan_status==='completed'
                    ?<small className="scan-done">Последнее сканирование завершено · добавлено {c.scan_added||0}</small>
                    :null}
        </div>
        <div className="catalog-count"><b>{c.files}</b><small>файлов</small></div>
        {c.enabled
          ?<button className="subtle-btn" disabled={c.scan_status==='scanning'||!c.exists} onClick={()=>scan(c.id)}>{c.scan_status==='scanning'?<><RefreshCw size={14}/> Сканирует…</>:<><Play size={14}/> Сканировать</>}</button>
          :<button className="subtle-btn" onClick={()=>enable(c.id)}><Play size={14}/> Включить</button>}
        <button className="subtle-btn" disabled={!c.enabled} onClick={async()=>{try{await api.updateCatalog(c.id,{watch:!c.watch});load();notify(c.watch?'Наблюдение выключено':'Наблюдение включено')}catch(e:any){notify(e.message)}}}>{c.watch?'Наблюдение: вкл.':'Наблюдение: выкл.'}</button>
        <button className="icon-btn danger-hover" title="Настройки удаления каталога" onClick={()=>{setRemoveProgress(null);setRemoveTarget(c)}}><X size={16}/></button>
      </div>)}</div>}
    <div className="hint-box"><AlertCircle size={17}/><span>Можно указывать любые локальные диски, например E:\Фото. Сканирование идёт в фоне, поэтому большие папки не блокируют админку. Система не копирует и не перемещает оригиналы.</span></div>

    {removeTarget&&createPortal(
      <div className="modal-backdrop catalog-remove-backdrop" onClick={()=>!removeBusy&&setRemoveTarget(null)}>
        <section
          className="catalog-remove-modal"
          role="dialog"
          aria-modal="true"
          aria-labelledby="catalog-remove-title"
          aria-describedby="catalog-remove-description"
          onClick={(e:any)=>e.stopPropagation()}
        >
          <header className="catalog-remove-header">
            <div className="catalog-remove-heading">
              <div className="eyebrow">CATALOG REMOVAL</div>
              <h2 id="catalog-remove-title">Что сделать с каталогом?</h2>
              <p id="catalog-remove-description">Выбран источник: <b>{removeTarget.name}</b></p>
              <small title={removeTarget.path}>{removeTarget.path}</small>
            </div>
            <button className="icon-btn" disabled={removeBusy} onClick={()=>setRemoveTarget(null)} aria-label="Закрыть"><X size={18}/></button>
          </header>
          <div className="catalog-remove-notice">
            <AlertCircle size={17}/>
            <span>В обоих вариантах оригинальные фото и видео на диске останутся нетронутыми. Изменения касаются только GraphSieve.</span>
          </div>
          <div className="catalog-remove-options">
            <article className="catalog-remove-option">
              <div className="catalog-remove-option-icon"><EyeOff size={17}/></div>
              <div className="catalog-remove-option-copy">
                <h3>Скрыть каталог и остановить анализ</h3>
                <p>
                  Каталог останется в списке, но станет выключенным. Его медиа скроются из галереи, карт,
                  хронологии и поиска. Очереди AI и хеширования для файлов только этого каталога остановятся.
                  Анализы и хеши сохранятся; каталог можно будет включить позже. Файлы, которые одновременно
                  входят в другой включённый каталог, останутся доступны через него.
                </p>
              </div>
              <button className="subtle-btn" disabled={removeBusy} onClick={()=>remove('hide')}><EyeOff size={15}/> Скрыть и остановить</button>
            </article>
            <article className="catalog-remove-option catalog-remove-option-danger">
              <div className="catalog-remove-option-icon"><Database size={17}/></div>
              <div className="catalog-remove-option-copy">
                <h3>Удалить все данные анализа</h3>
                <p>
                  Удалятся описания AI, OCR, транскрипты, теги, хеши, ошибки и история задач, данные этапов,
                  связи, векторы и миниатюры этого каталога. Записи, которые одновременно используются
                  другим каталогом, сохранятся.
                </p>
              </div>
              <div className="catalog-remove-original-warning">Оригинальные фото и видео на диске не удаляются.</div>
              <button className="primary-btn catalog-remove-delete-button" disabled={removeBusy} onClick={()=>remove('delete')}>
                <X size={15}/> Удалить все данные анализа
              </button>
            </article>
          </div>
          {removeBusy&&(
            <section className="catalog-remove-progress" aria-live="polite">
              <div className="catalog-remove-progress-heading">
                <div>
                  <b>{removeProgress?.mode==='hide'?'Отключение каталога':'Удаление данных анализа'}</b>
                  <span>{removeProgress?.message||'Выполняем очистку…'}</span>
                </div>
                <strong>{Math.max(0,Math.min(100,Number(removeProgress?.percent||0)))}%</strong>
              </div>
              <div className="catalog-remove-progress-track" role="progressbar"
                aria-label="Прогресс удаления данных каталога" aria-valuemin={0} aria-valuemax={100}
                aria-valuenow={Math.max(0,Math.min(100,Number(removeProgress?.percent||0)))}>
                <i style={{width:`${Math.max(0,Math.min(100,Number(removeProgress?.percent||0)))}%`}}/>
              </div>
              <div className="catalog-remove-progress-meta">
                <small>{removeProgress?.stage||'Подготовка'}</small>
                {Number(removeProgress?.total||0)>0&&(
                  <small>{Number(removeProgress?.processed||0).toLocaleString('ru-RU')} / {Number(removeProgress?.total||0).toLocaleString('ru-RU')} файлов</small>
                )}
              </div>
            </section>
          )}
          {removeProgress?.error&&!removeBusy&&(
            <div className="catalog-remove-error" role="alert">
              <AlertCircle size={17}/>
              <span>{removeProgress.message||'Операция не завершилась. Каталог мог быть уже отключён; проверь его состояние и повтори удаление.'}</span>
            </div>
          )}
          <footer className="catalog-remove-footer">
            <span>{removeBusy?'Не закрывай окно, пока операция не завершится.':'Выбери действие. Оригинальные файлы останутся на диске.'}</span>
            <button className="subtle-btn" disabled={removeBusy} onClick={()=>setRemoveTarget(null)}>
              {removeProgress?.error?'Закрыть':'Отмена'}
            </button>
          </footer>
        </section>
      </div>,document.body
    )}
  </>;
}


function Gallery({notify,currentUser}:any){
 const [items,setItems]=useState<any[]>([]);const [type,setType]=useState('all');const [scale,setScale]=useState('month');const [q,setQ]=useState('');const [selected,setSelected]=useState<any>(null);const [page,setPage]=useState(1);const [pages,setPages]=useState(1);const [total,setTotal]=useState(0);const [busy,setBusy]=useState(false);const [loadingMore,setLoadingMore]=useState(false);const [dimensionRepair,setDimensionRepair]=useState<any>(null);const [dimensionRepairBusy,setDimensionRepairBusy]=useState(false);
 const canManage=currentUser?.role==='owner'||currentUser?.role==='admin';const [preloadZone,setPreloadZone]=useState(()=>Number(localStorage.getItem('photoarchive.preloadZone')||650));const [graceMs,setGraceMs]=useState(()=>Number(localStorage.getItem('photoarchive.graceMs')||30000));const [maxConcurrent,setMaxConcurrent]=useState(()=>Number(localStorage.getItem('photoarchive.maxConcurrent')||6));const [imageCacheMB,setImageCacheMB]=useState(()=>Number(localStorage.getItem('photoarchive.imageCacheMB')||256));const [scrollFast,setScrollFast]=useState(false);const scrollMetric=useRef({y:0,t:0,timer:0 as any});
 useEffect(()=>{localStorage.setItem('photoarchive.preloadZone',String(preloadZone));localStorage.setItem('photoarchive.graceMs',String(graceMs));localStorage.setItem('photoarchive.maxConcurrent',String(maxConcurrent));localStorage.setItem('photoarchive.imageCacheMB',String(imageCacheMB));setMediaImageConcurrency(maxConcurrent);setPhotoImageCacheLimitMB(imageCacheMB)},[preloadZone,graceMs,maxConcurrent]);
 useEffect(()=>{const onScroll=()=>{const now=performance.now(),y=window.scrollY,dt=Math.max(1,now-scrollMetric.current.t),speed=Math.abs(y-scrollMetric.current.y)/dt;scrollMetric.current={...scrollMetric.current,y,t:now};if(speed>1.5){setScrollFast(true);setMediaLoadingPaused(true);window.clearTimeout(scrollMetric.current.timer);scrollMetric.current.timer=window.setTimeout(()=>{setScrollFast(false);setMediaLoadingPaused(false)},Math.min(900,220+speed*180))}};window.addEventListener('scroll',onScroll,{passive:true});return()=>{window.removeEventListener('scroll',onScroll);window.clearTimeout(scrollMetric.current.timer);setMediaLoadingPaused(false)}},[]);
 const load=async(next=1,append=false)=>{const r=await api.media(next,type,q);setItems(v=>append?[...v,...(r.items||[])]:r.items||[]);setPage(r.page||next);setPages(r.pages||1);setTotal(r.total||0)};
 useEffect(()=>{setBusy(true);setItems([]);load(1).catch((e:any)=>notify(e.message)).finally(()=>setBusy(false))},[type]);
 useEffect(()=>{const onChange=()=>load(1).catch(()=>{});window.addEventListener('rosh:library-changed',onChange);return()=>window.removeEventListener('rosh:library-changed',onChange)},[type,q]);
 useEffect(()=>{if(selected)api.mediaDetail?.(selected.id).then((detail:any)=>setSelected((current:any)=>current?.id===detail.id?{...detail,seek_to:current.seek_to}:detail)).catch(()=>{})},[selected?.id]);
 useEffect(()=>{
   const params=new URLSearchParams(window.location.search);
   const mediaId=Number(params.get('faceMediaId'));
   if(!mediaId)return;
   let active=true;
   const seekTo=Math.max(0,Number(params.get('t')||0));
   api.mediaDetail(mediaId).then((media:any)=>{
     if(active&&media)setSelected({...media,seek_to:seekTo});
     if(active)window.history.replaceState({},'',window.location.pathname);
   }).catch((error:any)=>notify(error.message||'Не удалось открыть выбранное медиа.'));
   return()=>{active=false};
 },[]);
 const more=async()=>{if(scrollFast||loadingMore||page>=pages)return;setLoadingMore(true);try{await load(page+1,true)}catch(e:any){notify(e.message)}finally{setLoadingMore(false)}};
 useEffect(()=>{const node=document.getElementById('photo-load-sentinel');if(!node||page>=pages)return;const io=new IntersectionObserver(es=>{if(es.some(x=>x.isIntersecting)&&!scrollFast)more()},{rootMargin:'850px'});io.observe(node);return()=>io.disconnect()},[page,pages,loadingMore,scrollFast]);
 const toggleFavorite=async(f:any)=>{try{const next=!f.is_favorite;await api.setMediaFavorite(f.id,next);const updated={...f,is_favorite:next};setItems(v=>v.map(x=>x.id===f.id?updated:x));setSelected(updated);notify(next?'Добавлено в избранное':'Удалено из избранного')}catch(e:any){notify(e.message)}};
 const hide=async(f:any)=>{try{await api.setMediaHidden(f.id,true);setItems(v=>v.filter(x=>x.id!==f.id));setSelected(null);setTotal(v=>Math.max(0,v-1));notify('Медиа отправлено в скрытый альбом')}catch(e:any){notify(e.message)}};
 const groups=useMemo(()=>{const map=new Map<string,any[]>();items.forEach(f=>{const d=f.timeline_at||f.taken_at;const dt=d?new Date(d):null;let k='Без даты';if(dt&&!Number.isNaN(dt.getTime())){if(scale==='year')k=String(dt.getFullYear());else if(scale==='day')k=dt.toLocaleDateString('ru-RU',{day:'numeric',month:'long',year:'numeric'});else if(scale==='week'){const monday=new Date(dt);monday.setDate(dt.getDate()-((dt.getDay()+6)%7));const sunday=new Date(monday);sunday.setDate(monday.getDate()+6);k=monday.toLocaleDateString('ru-RU',{day:'numeric',month:'short'})+' — '+sunday.toLocaleDateString('ru-RU',{day:'numeric',month:'short',year:'numeric'})}else k=dt.toLocaleDateString('ru-RU',{month:'long',year:'numeric'})}if(!map.has(k))map.set(k,[]);map.get(k)!.push(f)});return [...map.entries()]},[items,scale]);
 const startDimensionRepair=async()=>{
   if(!await askConfirm('Пересчитать EXIF-ориентацию всех фотографий и заново создать миниатюры 640 px? На большой библиотеке операция может выполняться длительное время.'))return;
   setDimensionRepairBusy(true);
   try{
     const result=await api.startMediaDimensionsRepair();
     setDimensionRepair(result.status||{running:true,processed:0,total:0});
     notify(result.started===false?'Пересчёт размеров уже выполняется':'Пересчёт размеров и миниатюр запущен');
   }catch(e:any){notify(e.message)}finally{setDimensionRepairBusy(false)}
 };
 useEffect(()=>{
   if(!canManage)return;
   let active=true;
   api.mediaDimensionsStatus().then((state:any)=>{if(active&&state.running)setDimensionRepair(state)}).catch(()=>{});
   return()=>{active=false};
 },[canManage]);
 useEffect(()=>{
   if(!canManage||!dimensionRepair?.running)return;
   let active=true;
   const poll=async()=>{
     try{
       const state=await api.mediaDimensionsStatus();
       if(!active)return;
       setDimensionRepair(state);
       if(!state.running){
         await load(1).catch(()=>{});
         notify(`Пересчёт завершён: ${state.updated||0} размеров, ${state.thumbnails||0} миниатюр, ошибок: ${state.errors||0}`);
       }
     }catch{}
   };
   const timer=window.setInterval(()=>{void poll()},1200);
   return()=>{active=false;window.clearInterval(timer)};
 },[canManage,dimensionRepair?.running]);
 return <><div className="photos-toolbar"><div><div className="eyebrow">ВАША МЕДИАТЕКА</div><h2>{total.toLocaleString('ru-RU')} воспоминаний</h2><p>Фотографии, видео и аудио, собранные по времени добавления и съёмки.</p></div><div className="photos-toolbar-controls"><div className="filter-tabs">{[['all','Все'],['image','Фото'],['video','Видео'],['audio','Аудио']].map(([v,l])=><button className={type===v?'selected':''} onClick={()=>setType(v)} key={v}>{l}</button>)}</div><div className="filter-tabs photo-scale-tabs">{[['year','Год'],['month','Месяц'],['week','Неделя'],['day','День']].map(([v,l])=><button className={scale===v?'selected':''} onClick={()=>setScale(v)} key={v}>{l}</button>)}</div>{canManage&&<button className="subtle-btn" disabled={dimensionRepairBusy||dimensionRepair?.running} onClick={startDimensionRepair}><RefreshCw size={14}/>{dimensionRepair?.running?'Пересчёт…':'Исправить EXIF и превью'}</button>}{dimensionRepair?.running&&<span className="photo-dimension-progress">{Number(dimensionRepair.processed||0).toLocaleString('ru-RU')} / {Number(dimensionRepair.total||0).toLocaleString('ru-RU')}</span>}<div className="mini-search"><Search size={16}/><input placeholder="Поиск по библиотеке" value={q} onChange={e=>setQ(e.target.value)} onKeyDown={e=>e.key==='Enter'&&load(1)}/><button className="subtle-btn" onClick={()=>load(1)}>Найти</button></div></div></div><details className="photo-loading-settings"><summary>Загрузка и память</summary><div><label>Зона предзагрузки: {preloadZone} px<input type="range" min="200" max="1600" step="50" value={preloadZone} onChange={e=>setPreloadZone(Number(e.target.value))}/></label><label>Задержка выгрузки: {Math.round(graceMs/1000)} сек.<input type="range" min="10000" max="90000" step="5000" value={graceMs} onChange={e=>setGraceMs(Number(e.target.value))}/></label><label>Параллельные загрузки: {maxConcurrent}<input type="range" min="1" max="12" step="1" value={maxConcurrent} onChange={e=>setMaxConcurrent(Number(e.target.value))}/></label><label>Лимит LRU-кэша изображений: {imageCacheMB} МБ<input type="range" min="32" max="2048" step="32" value={imageCacheMB} onChange={e=>setImageCacheMB(Number(e.target.value))}/><small>Кэш хранит Blob-изображения в памяти и вытесняет давно неиспользуемые файлы при достижении лимита. Подписи SPEAKER_00 и далее доступны для WhisperX при заданном HF_TOKEN или HUGGINGFACE_TOKEN и доступе к модели diarization.</small></label></div></details>{busy?<div className="photos-loading">Загружаю библиотеку…</div>:!items.length?<Empty icon={Images} title="Библиотека пока пуста" desc="Добавь каталог и импортируй медиа — после импорта они появятся здесь автоматически."/>:groups.map(([month,files]:any)=><VirtualPhotoMonth key={month} month={month} files={files} onOpen={setSelected} preloadZone={preloadZone} graceMs={graceMs}/>)}<div id="photo-load-sentinel" className="photo-load-sentinel">{loadingMore?'Загружаю следующие фотографии…':page<pages?'Прокрути ниже для следующих фото':''}</div>{selected&&<PhotoViewer items={items} selected={selected} onClose={()=>setSelected(null)} onSelect={setSelected} onHide={hide} onFavorite={canManage?toggleFavorite:undefined} canManage={canManage} formatBytes={formatBytes}/>}</>
}
function FavoritesAlbum({notify,currentUser}:any){const [items,setItems]=useState<any[]>([]);const [selected,setSelected]=useState<any>(null);const [page,setPage]=useState(1);const [pages,setPages]=useState(1);const [total,setTotal]=useState(0);const canManage=currentUser?.role==='owner'||currentUser?.role==='admin';const load=async()=>{const r=await api.favoritesMedia(page);setItems(r.items||[]);setPages(r.pages||1);setTotal(r.total||0)};useEffect(()=>{load().catch((e:any)=>notify(e.message))},[page]);const toggle=async(f:any)=>{try{await api.setMediaFavorite(f.id,false);setItems(v=>v.filter(x=>x.id!==f.id));setTotal(v=>Math.max(0,v-1));setSelected(null);notify('Удалено из избранного')}catch(e:any){notify(e.message)}};return <><div className="photos-toolbar"><div><div className="eyebrow">ВАШИ ЛЮБИМЫЕ МОМЕНТЫ</div><h2>{total} в избранном</h2><p>Отмечай сердечком важные фотографии и видео в просмотрщике.</p></div></div>{items.length?<PhotoTiles items={items} onOpen={setSelected}/>:<Empty icon={Heart} title="Избранное пока пусто" desc="Открой фотографию или видео и нажми «В избранное»."/>}{pages>1&&<div className="pagination"><button className="subtle-btn" disabled={page<=1} onClick={()=>setPage(v=>v-1)}>Назад</button><span>{page} / {pages}</span><button className="subtle-btn" disabled={page>=pages} onClick={()=>setPage(v=>v+1)}>Дальше</button></div>}{selected&&<PhotoViewer items={items} selected={selected} onClose={()=>setSelected(null)} onSelect={setSelected} onFavorite={canManage?toggle:undefined} canManage={false} formatBytes={formatBytes}/>}</>}
function HiddenAlbum({notify,currentUser,askInput}:any){
 const [items,setItems]=useState<any[]>([]);const [page,setPage]=useState(1);const [pages,setPages]=useState(1);const [count,setCount]=useState(0);const [selected,setSelected]=useState<any>(null);const [vault,setVault]=useState<any>(null);const [unlocked,setUnlocked]=useState(false);const [busy,setBusy]=useState(false);const unlockModeRef=useRef('page');unlockModeRef.current=vault?.unlock_mode||'page';const canManage=currentUser?.role==='owner'||currentUser?.role==='admin';
 const favorite=async(f:any)=>{try{const next=!f.is_favorite;await api.setMediaFavorite(f.id,next);const updated={...f,is_favorite:next};setItems(v=>v.map(x=>x.id===f.id?updated:x));setSelected(updated);notify(next?'Добавлено в избранное':'Удалено из избранного')}catch(e:any){notify(e.message)}};
 const load=async()=>{const [r,c]=await Promise.all([api.hiddenMedia(page),api.hiddenCount()]);setItems(r.items||[]);setPages(r.pages||1);setCount(c.count||0)};
 useEffect(()=>{let active=true;api.hiddenAlbumStatus().then((value:any)=>{if(!active)return;setVault(value);setUnlocked(!!value.unlocked)}).catch((e:any)=>{if(active)notify(e.message)});return()=>{active=false;if(unlockModeRef.current==='page')void api.lockHiddenAlbum().catch(()=>{})}},[]);
 useEffect(()=>{if(!unlocked){setItems([]);setCount(0);setSelected(null);return}load().catch((e:any)=>{setUnlocked(false);notify(e.message)})},[page,unlocked]);
 const unlock=async()=>{if(busy)return;if(!vault?.allowed){notify('Владелец ещё не предоставил этому аккаунту доступ к скрытому альбому.');return}if(!vault?.pin_set){notify('Владелец должен сначала установить отдельный PIN скрытого альбома в Настройки → Приватность.');return}const pin=await askInput('Введи PIN-код скрытого альбома:');if(pin===null)return;setBusy(true);try{await api.unlockHiddenAlbum(pin);const next=await api.hiddenAlbumStatus();setVault(next);setUnlocked(!!next.unlocked);notify('Скрытый альбом разблокирован')}catch(e:any){notify(e.message||'Не удалось открыть скрытый альбом')}finally{setBusy(false)}};
 const lock=async()=>{try{await api.lockHiddenAlbum()}catch{}setUnlocked(false);setItems([]);setSelected(null);setVault((v:any)=>v?{...v,unlocked:false}:v)};
 const restore=async(f:any)=>{try{await api.setMediaHidden(f.id,false);setItems(v=>v.filter(x=>x.id!==f.id));setCount(v=>Math.max(0,v-1));setSelected(null);notify('Медиа возвращено в общую галерею')}catch(e:any){notify(e.message)}};
 if(!vault)return <div className="panel"><p>Проверяю доступ к скрытому альбому…</p></div>;
 if(!vault.allowed)return <div className="panel"><div className="empty-state"><EyeOff size={28}/><h3>Нет доступа к скрытому альбому</h3><p>Попроси владельца разрешить доступ этому аккаунту в настройках приватности.</p></div></div>;
 if(!unlocked)return <div className="panel hidden-album-gate"><div className="adult-icon"><LockKeyhole size={22}/></div><div className="eyebrow">ПРИВАТНОЕ ХРАНИЛИЩЕ</div><h2>Скрытый альбом заблокирован</h2><p>Все материалы скрытого альбома защищены сервером. Для просмотра нужен отдельный PIN, не связанный с защитой 18+.</p>{!vault.pin_set&&<div className="hint-box">PIN ещё не установлен. Владелец может настроить его в Настройки → Основные → Приватность.</div>}<button className="primary-btn" onClick={unlock} disabled={busy||!vault.pin_set}>{busy?'Проверяю PIN…':'Разблокировать скрытый альбом'}</button></div>;
 return <><div className="photos-toolbar"><div><div className="eyebrow">ПРИВАТНАЯ КОЛЛЕКЦИЯ</div><h2>{count} скрытых материалов</h2><p>Оригиналы и метаданные доступны только разрешённым аккаунтам после серверной разблокировки.</p></div><button className="subtle-btn" onClick={lock}><LockKeyhole size={15}/> Заблокировать</button></div>{items.length?<PhotoTiles items={items} onOpen={setSelected}/>:<Empty icon={EyeOff} title="Скрытый альбом пуст" desc="Отправляй сюда медиа из просмотрщика."/>}{pages>1&&<div className="pagination"><button className="subtle-btn" disabled={page<=1} onClick={()=>setPage(v=>v-1)}>Назад</button><span>{page} / {pages}</span><button className="subtle-btn" disabled={page>=pages} onClick={()=>setPage(v=>v+1)}>Дальше</button></div>}{selected&&<PhotoViewer items={items} selected={selected} onClose={()=>setSelected(null)} onSelect={setSelected} onRestore={canManage?restore:undefined} onFavorite={canManage?favorite:undefined} canManage={false} formatBytes={formatBytes}/>}</>
}

function Groups({notify,currentUser}:any){
  const [items,setItems]=useState<any[]>([]);const [name,setName]=useState('');const [desc,setDesc]=useState('');const [kind,setKind]=useState('semantic');const [rules,setRules]=useState('');const [automatic,setAutomatic]=useState(true);const [threshold,setThreshold]=useState(.68);
  const [isAdult,setIsAdult]=useState(false);const [accessMode,setAccessMode]=useState('owner_admin');const [groupPassword,setGroupPassword]=useState('');const [adultUsers,setAdultUsers]=useState<any[]>([]);const [selectedUsers,setSelectedUsers]=useState<number[]>([]);
  const [opened,setOpened]=useState<any>(null);const [files,setFiles]=useState<any[]>([]);const [groupSelected,setGroupSelected]=useState<any>(null);const [edit,setEdit]=useState<any>(null);const [searchText,setSearchText]=useState('');const [candidates,setCandidates]=useState<any[]>([]);const [busy,setBusy]=useState(false);const [deletingAll,setDeletingAll]=useState(false);const [groupingBusy,setGroupingBusy]=useState(false);const [permissionGroup,setPermissionGroup]=useState<any>(null);const [permissionUsers,setPermissionUsers]=useState<number[]>([]);
  const isOwner=currentUser?.role==='owner';
  const canManage=currentUser?.role==='owner'||currentUser?.role==='admin';
  const load=()=>api.groups().then(setItems).catch((e:any)=>notify(e.message));
  useEffect(()=>{load();if(isOwner)api.users().then((users:any[])=>setAdultUsers(users.filter(u=>u.is_active&&u.can_view_adult&&u.role!=='owner'))).catch(()=>{})},[isOwner]);
  useEffect(()=>{if(!opened||searchText.trim().length<2){setCandidates([]);return}const timer=setTimeout(()=>api.media(1,'all',searchText.trim()).then((r:any)=>setCandidates((r.items||[]).filter((f:any)=>!files.some((x:any)=>x.id===f.id)))).catch((e:any)=>notify(e.message)),350);return()=>clearTimeout(timer)},[opened,searchText,files]);
  const refreshFiles=async(id:number)=>{const r=await api.groupFiles(id);setFiles(r.items||[]);load()};
  const unlockAndShow=async(g:any)=>{
    try{
      const status=await api.adultStatus();
      if(g.adult_locked||(status.unlock_mode!=='per_media'&&(status.shield_enabled||status.password_required||status.pin_set))){
        if(!status.can_view_adult)throw new Error('У этого аккаунта нет разрешения на просмотр 18+.');
        if(status.unlock_mode!=='per_media'&&!status.unlocked&&(status.shield_enabled||status.password_required||status.pin_set)){
          const pass=status.pin_set?await askInput('PIN-код 18+:'):status.password_required?await askInput('Пароль хранилища 18+:'):'';
          if((status.pin_set||status.password_required)&&pass===null)return;
          await api.unlockAdult(pass||'');
        }
        if(g.adult_access_mode==='password'&&!isOwner){
          const pass=await askInput('Пароль этой защищённой группы:');
          if(pass===null)return;
          await api.unlockGroup(g.id,pass);
        }
      }
      setOpened(g);setSearchText('');
      let result=await api.groupFiles(g.id);
      if(status.unlock_mode!=='per_media'&&(result.items||[]).some((item:any)=>item.adult_locked)){
        const fresh=await api.adultStatus();
        if(!fresh.can_view_adult)throw new Error('У этого аккаунта нет разрешения на просмотр 18+.');
        if(fresh.unlock_mode!=='per_media'&&!fresh.unlocked&&(fresh.shield_enabled||fresh.password_required||fresh.pin_set)){
          const pass=fresh.pin_set?await askInput('PIN-код 18+:'):fresh.password_required?await askInput('Пароль хранилища 18+:'):'';
          if((fresh.pin_set||fresh.password_required)&&pass===null)return;
          await api.unlockAdult(pass||'');
        }
        result=await api.groupFiles(g.id);
      }
      setFiles(result.items||[]);
      if(result.adult_locked||(result.items||[]).some((item:any)=>item.adult_locked))notify('Некоторые материалы всё ещё закрыты политикой доступа 18+.');
    }catch(e:any){notify(e.message)}
  };
  const openGroupMedia=(item:any)=>setGroupSelected(item);
  const create=async()=>{
    if(!name.trim())return;
    if(isAdult&&accessMode==='password'&&groupPassword.length<12){notify('Пароль группы должен содержать минимум 12 символов.');return}
    setBusy(true);
    try{
      const created=await api.createGroup(name,desc,kind,rules,automatic,threshold,{is_adult:isAdult,adult_access_mode:isAdult?accessMode:'owner_admin',password:isAdult&&accessMode==='password'?groupPassword:undefined});
      if(isAdult&&accessMode==='selected_users'&&isOwner)await api.setGroupPermissions(created.id,selectedUsers);
      setName('');setDesc('');setRules('');setGroupPassword('');setSelectedUsers([]);setIsAdult(false);setAccessMode('owner_admin');
      if(automatic){const populated=await api.populateGroup(created.id);notify(`Группа создана · добавлено материалов: ${populated.added}`)}else notify('Группа создана');load();
    }catch(e:any){notify(e.message)}finally{setBusy(false)}
  };
  const removeGroup=async(g:any)=>{if(!await askConfirm(`Удалить группу «${g.name}»? Исходные файлы останутся на месте.`))return;try{await api.deleteGroup(g.id);if(opened?.id===g.id)setOpened(null);notify('Группа удалена');load()}catch(e:any){notify(e.message)}};
  const removeAllGroups=async()=>{
    const total=items.length;
    if(!total||deletingAll)return;
    if(!await askConfirm(`Удалить ВСЕ ${total} групп? Будут удалены сами группы, их настройки, права доступа и связи с материалами. Исходные фото, видео и аудио останутся на диске и в библиотеке. Защита материалов из групп 18+ сохранится.`))return;
    setDeletingAll(true);
    try{
      const result=await api.deleteAllGroups();
      setItems([]);
      setOpened(null);setFiles([]);setCandidates([]);setEdit(null);setPermissionGroup(null);
      notify(`Удалено групп: ${result.deleted??total}. Исходные файлы сохранены.${result.protected_media? ` Защита 18+ сохранена для ${result.protected_media} материалов.`:''}`);
      await load();
      if(result.graph_cleanup_errors)notify(`Группы удалены, но не удалось очистить связи графа для ${result.graph_cleanup_errors} групп. Подробности записаны в backend.log.`);
    }catch(e:any){notify(e.message||'Не удалось удалить группы')}
    finally{setDeletingAll(false)}
  };
  const regenerateAiGroups=async()=>{
    if(groupingBusy)return;
    if(!await askConfirm('Поставить финальную генерацию ИИ-альбомов в очередь? Она стартует только после векторизации Qdrant, графа Kùzu и этапа распознавания лиц. Переименованные и закреплённые альбомы будут сохранены.'))return;
    setGroupingBusy(true);
    try{
      const result=await api.regenerateAiGroups();
      notify(result.message||'Запрос на пакетную генерацию AI-групп поставлен в очередь.');
    }catch(e:any){notify(e.message||'Не удалось поставить генерацию групп в очередь')}
    finally{setGroupingBusy(false)}
  };
  const saveEdit=async()=>{
    try{
      const payload:any={name:edit.name,description:edit.description,kind:edit.kind,rules:edit.rules,auto_enabled:edit.auto_enabled,threshold:edit.threshold};
      if(edit.is_album)payload.is_pinned=!!edit.is_pinned;
      if(isOwner){payload.is_adult=!!edit.is_adult;payload.adult_access_mode=edit.adult_access_mode||'owner_admin';if(edit.password)payload.password=edit.password}
      await api.updateGroup(edit.id,payload);
      if(isOwner&&edit.is_adult&&edit.adult_access_mode==='selected_users')await api.setGroupPermissions(edit.id,edit.selected_user_ids||[]);
      const initial=edit._initial||{};
      const needsBackfill=!!edit.auto_enabled&&(!initial.auto_enabled||initial.name!==edit.name||initial.description!==edit.description||initial.rules!==edit.rules||initial.kind!==edit.kind||Number(initial.threshold)!==Number(edit.threshold));
      let added=0;
      if(needsBackfill){const result=await api.populateGroup(edit.id);added=Number(result.added||0)}
      setEdit(null);notify(needsBackfill?`Настройки сохранены · добавлено материалов: ${added}`:'Настройки группы сохранены');load();if(opened?.id===edit.id)setOpened({...opened,...edit});
    }catch(e:any){notify(e.message)}
  };
  const addFile=async(f:any)=>{try{await api.addToGroup(opened.id,f.id);await refreshFiles(opened.id);setCandidates((x:any[])=>x.filter(y=>y.id!==f.id));notify('Материал добавлен в группу')}catch(e:any){notify(e.message)}};
  const removeFile=async(f:any)=>{try{await api.removeFromGroup(opened.id,f.id);await refreshFiles(opened.id);notify('Материал удалён из группы')}catch(e:any){notify(e.message)}};
  const openPermissions=async(g:any)=>{try{const result=await api.groupPermissions(g.id);setPermissionUsers(result.user_ids||[]);setPermissionGroup(g)}catch(e:any){notify(e.message)}};
  const savePermissions=async()=>{try{await api.setGroupPermissions(permissionGroup.id,permissionUsers);notify('Права группы обновлены');setPermissionGroup(null)}catch(e:any){notify(e.message)}};
  return <>
    <div className="panel group-create"><div><div className="eyebrow">УМНЫЕ КОЛЛЕКЦИИ</div><h3>Создать группу</h3><p>Группа может объединять материалы по смыслу, каталогу или вручную. Один файл может входить в несколько групп.</p></div><div className="group-form"><input placeholder="Название группы" value={name} onChange={e=>setName(e.target.value)}/><input placeholder="Описание: например, все скриншоты телефона" value={desc} onChange={e=>setDesc(e.target.value)}/><select value={kind} onChange={e=>setKind(e.target.value)}><option value="semantic">По смыслу</option><option value="folder">По пути каталога</option></select><input placeholder={kind==='folder'?'Абсолютный путь, например E:\\Фото\\2023':'Дополнительные слова и условия (необязательно)'} value={rules} onChange={e=>setRules(e.target.value)}/><label className="policy-toggle"><span><b>Автоматическое наполнение</b><small>Добавлять подходящие новые и уже проиндексированные материалы.</small></span><input type="checkbox" checked={automatic} onChange={e=>setAutomatic(e.target.checked)}/><i/></label><label className="model-config"><span>Порог добавления: {threshold.toFixed(2)}</span><input className="range-control" type="range" min="0.35" max="0.95" step="0.01" value={threshold} style={{'--range-progress':`${((threshold-.35)/.6)*100}%`} as any} onChange={e=>setThreshold(Number(e.target.value))}/></label>
      <label className="policy-toggle adult-policy"><span><b><LockKeyhole size={15}/> Защищённая группа 18+</b><small>Все участники группы автоматически считаются приватными материалами.</small></span><input type="checkbox" checked={isAdult} onChange={e=>setIsAdult(e.target.checked)}/><i/></label>
      {isAdult&&<div className="adult-policy-options"><label>Кто может открывать группу<select value={accessMode} onChange={e=>setAccessMode(e.target.value)}><option value="owner_admin">Владелец и администраторы</option>{isOwner&&<><option value="selected_users">Только выбранные аккаунты</option><option value="password">По отдельному паролю группы</option></>}</select></label>{accessMode==='password'&&<label>Пароль группы<input type="password" autoComplete="new-password" value={groupPassword} onChange={e=>setGroupPassword(e.target.value)} placeholder="Минимум 12 символов"/></label>}{accessMode==='selected_users'&&isOwner&&<div className="permission-check-list"><b>Разрешить выбранным аккаунтам</b>{adultUsers.length?adultUsers.map(u=><label key={u.id}><input type="checkbox" checked={selectedUsers.includes(u.id)} onChange={e=>setSelectedUsers(list=>e.target.checked?[...list,u.id]:list.filter(id=>id!==u.id))}/><span>{u.display_name||u.username}</span><small>@{u.username}</small></label>):<small>Сначала выдай пользователям право просмотра 18+ в разделе «Аккаунты».</small>}</div>}</div>}
      <button className="primary-btn" onClick={create} disabled={!name.trim()||busy}>{busy?'Создаю…':<><Plus size={16}/> Создать группу</>}</button></div></div>
    <div className="section-row"><div><h3>Мои группы</h3><p>{items.length} коллекций · приватные группы не раскрывают свои названия без доступа</p></div><div style={{display:'flex',alignItems:'center',gap:8,flexWrap:'wrap'}}>{canManage&&<button className="subtle-btn" onClick={regenerateAiGroups} disabled={groupingBusy||deletingAll}><RefreshCw size={15}/>{groupingBusy?'Ставлю в очередь…':'Перегенерировать AI-группы'}</button>}{canManage&&items.length>0&&<button className="subtle-btn danger-btn" onClick={removeAllGroups} disabled={deletingAll||groupingBusy}><Trash2 size={15}/>{deletingAll?'Удаляю группы…':'Удалить все группы'}</button>}<button className="subtle-btn" onClick={load} disabled={deletingAll||groupingBusy}><RefreshCw size={15}/> Обновить</button></div></div>
    {items.length===0?<Empty icon={Tags} title="Групп пока нет" desc="Создай первую группу — например, «Скриншоты», «Друзья» или «МЖД»."/>:<div className="group-grid">{items.map(g=><section className={`group-card-wrap ${g.is_adult?'adult-group-wrap':''}`} key={g.id}><button className="group-card" onClick={()=>unlockAndShow(g)}><div className="group-card-icon">{g.adult_locked?<LockKeyhole size={20}/>:<Tags size={20}/>}</div><div><b>{g.adult_locked?'Закрытая группа 18+':g.name}</b><p>{g.adult_locked?'Название и описание скрыты':(g.description||'Без описания')}</p><small>{g.adult_locked?'Доступ ограничен':`${g.count??0} материалов · ${g.is_album?'ИИ-альбом':g.kind==='semantic'?'Семантическая':'По каталогу'}${g.is_pinned?' · Закреплён':''} · ${g.auto_enabled?'Автодобавление включено':'Только вручную'}`}</small></div></button><div className="group-card-actions">{g.auto_enabled&&<button className="subtle-btn" onClick={async()=>{try{const result=await api.populateGroup(g.id);notify(`Проверено материалов: ${result.checked} · добавлено: ${result.added}`);load()}catch(e:any){notify(e.message)}}}>Наполнить</button>}{isOwner&&g.is_adult&&<button className="subtle-btn" onClick={()=>openPermissions(g)}>Доступ</button>}<button className="subtle-btn" onClick={()=>setEdit({...g,password:'',selected_user_ids:[],_initial:{...g}})}>Изменить</button><button className="subtle-btn danger-btn" onClick={()=>removeGroup(g)}>Удалить</button></div></section>)}</div>}
    {opened&&createPortal(<div className="modal-backdrop group-modal-backdrop" onClick={()=>{setOpened(null);setGroupSelected(null)}}><div className="detail-modal group-detail" role="dialog" aria-modal="true" onClick={e=>e.stopPropagation()}><button className="modal-close icon-btn" onClick={()=>{setOpened(null);setGroupSelected(null)}}><X/></button><div className="detail-body"><div className="eyebrow">{opened.is_adult?'ЗАЩИЩЁННАЯ ГРУППА 18+':'КОЛЛЕКЦИЯ'}</div><h2>{opened.adult_locked?'Закрытая группа 18+':opened.name}</h2><p>{opened.adult_locked?'Содержимое группы закрыто.':(opened.description||'Без описания')}</p><div className="group-manual-add"><input placeholder="Найти материалы в библиотеке для добавления…" value={searchText} onChange={e=>setSearchText(e.target.value)}/>{searchText.length>0&&searchText.length<2&&<small>Введи минимум 2 символа.</small>}{candidates.length>0&&<div className="group-candidates">{candidates.slice(0,8).map((f:any)=><div className="group-candidate" key={f.id}>{f.adult_locked?<LockKeyhole size={20}/>:f.thumbnail_url?<img src={f.thumbnail_url}/>:<ImageIcon size={20}/>}<span><b>{f.adult_locked?'Контент 18+':f.name}</b><small>{f.adult_locked?'Содержимое скрыто':f.path}</small></span>{!f.adult_locked&&<button className="subtle-btn" onClick={()=>addFile(f)}>Добавить</button>}</div>)}</div>}</div><div className="section-row"><div><h3>Галерея группы</h3><p>{files.length} материалов · сортировка по времени съёмки</p></div><button className="subtle-btn" onClick={()=>{setOpened(null);setGroupSelected(null)}}>Вернуться к группам</button></div>{files.length?<div className="media-grid group-gallery-grid">{files.map(f=><button type="button" className="media-card group-file-card" key={f.id} onClick={()=>openGroupMedia(f)}><div className="media-thumb">{f.adult_locked?<div className="adult-lock-plate"><LockKeyhole/><b>18+</b><small>Нажми для разблокировки</small></div>:f.thumbnail_url?<img src={f.thumbnail_url}/>:<ImageIcon/>}</div><div className="media-meta"><b>{f.adult_locked?'Контент 18+':f.name}</b><small>{f.adult_locked?'Защищено сервером':(f.taken_at||f.timeline_at||f.path||'Без даты')}</small></div></button>)}</div>:<Empty icon={ImageIcon} title="В группе пока нет материалов" desc="Добавь медиа через поиск выше или наполни группу автоматически."/>}</div></div></div>,document.body)}
    {groupSelected&&<PhotoViewer items={files} selected={groupSelected} onClose={()=>setGroupSelected(null)} onSelect={setGroupSelected} canManage={false} formatBytes={formatBytes}/>} 
    {edit&&<div className="modal-backdrop" onClick={()=>setEdit(null)}><div className="detail-modal group-edit-modal" onClick={e=>e.stopPropagation()}><button className="modal-close icon-btn" onClick={()=>setEdit(null)}><X/></button><div className="detail-body"><div className="eyebrow">НАСТРОЙКИ КОЛЛЕКЦИИ</div><h2>Редактировать группу</h2><div className="group-form"><input value={edit.name||''} onChange={e=>setEdit({...edit,name:e.target.value})} placeholder="Название"/><input value={edit.description||''} onChange={e=>setEdit({...edit,description:e.target.value})} placeholder="Описание"/><select value={edit.kind||'semantic'} onChange={e=>setEdit({...edit,kind:e.target.value})}><option value="semantic">По смыслу</option><option value="folder">По пути каталога</option></select><input value={edit.rules||''} onChange={e=>setEdit({...edit,rules:e.target.value})} placeholder="Правила или абсолютный путь"/>{edit.is_album&&<label className="policy-toggle"><span><b>Закрепить ИИ-альбом</b><small>Защищает название и состав от автоматического пересчёта.</small></span><input type="checkbox" checked={!!edit.is_pinned} onChange={e=>setEdit({...edit,is_pinned:e.target.checked})}/><i/></label>}<label className="policy-toggle"><span><b>Автоматически добавлять материалы</b></span><input type="checkbox" checked={!!edit.auto_enabled} onChange={e=>setEdit({...edit,auto_enabled:e.target.checked})}/><i/></label><label className="model-config"><span>Порог: {Number(edit.threshold||.65).toFixed(2)}</span><input className="range-control" type="range" min="0.35" max="0.95" step="0.01" value={edit.threshold||.65} style={{'--range-progress':`${(((edit.threshold||.65)-.35)/.6)*100}%`} as any} onChange={e=>setEdit({...edit,threshold:Number(e.target.value)})}/></label>{isOwner&&<><label className="policy-toggle adult-policy"><span><b>Защищённая группа 18+</b></span><input type="checkbox" checked={!!edit.is_adult} onChange={e=>setEdit({...edit,is_adult:e.target.checked})}/><i/></label>{edit.is_adult&&<><label>Режим доступа<select value={edit.adult_access_mode||'owner_admin'} onChange={e=>setEdit({...edit,adult_access_mode:e.target.value})}><option value="owner_admin">Владелец и администраторы</option><option value="selected_users">Выбранные аккаунты</option><option value="password">Пароль группы</option></select></label>{edit.adult_access_mode==='password'&&<label>Новый пароль группы<input type="password" value={edit.password||''} onChange={e=>setEdit({...edit,password:e.target.value})} placeholder="Оставь пустым, чтобы не менять"/></label>}</>}</>}<button className="primary-btn" onClick={saveEdit} disabled={!edit.name?.trim()}>Сохранить</button></div></div></div></div>}
    {permissionGroup&&<div className="modal-backdrop" onClick={()=>setPermissionGroup(null)}><div className="detail-modal permission-modal" onClick={e=>e.stopPropagation()}><button className="modal-close icon-btn" onClick={()=>setPermissionGroup(null)}><X/></button><div className="detail-body"><div className="eyebrow">ПРИВАТНОСТЬ 18+</div><h2>Кто может открыть «{permissionGroup.name}»</h2><div className="permission-check-list">{adultUsers.map(u=><label key={u.id}><input type="checkbox" checked={permissionUsers.includes(u.id)} onChange={e=>setPermissionUsers(list=>e.target.checked?[...list,u.id]:list.filter(id=>id!==u.id))}/><span>{u.display_name||u.username}</span><small>@{u.username}</small></label>)}</div><button className="primary-btn" onClick={savePermissions}>Сохранить доступ</button></div></div></div>}
  </>;
}

function SearchPage({query,setQuery}:any){
  const [items,setItems]=useState<any[]>([]);
  const [busy,setBusy]=useState(false);
  const [semantic,setSemantic]=useState(false);
  const [visualCount,setVisualCount]=useState(0);
  const [selected,setSelected]=useState<any>(null);
  const [viewerItems,setViewerItems]=useState<any[]>([]);
  const [notice,setNotice]=useState('');
  const [mode,setMode]=useState<'text'|'file'>('text');
  const [sample,setSample]=useState<File|null>(null);
  const [dragging,setDragging]=useState(false);
  const [fileBusy,setFileBusy]=useState(false);
  const [fileResults,setFileResults]=useState<any[]>([]);
  const [fileAnalysis,setFileAnalysis]=useState<any>(null);
  const [fileSearched,setFileSearched]=useState(false);
  const [fileNotice,setFileNotice]=useState('');
  const [sensitivity,setSensitivity]=useState(55);
  const [options,setOptions]=useState({visualAi:true,audioAi:true,siglip:true,phash:false});
  const fileInputRef=useRef<HTMLInputElement|null>(null);
  const sampleType=sample?(sample.type.startsWith('image/')?'image':sample.type.startsWith('video/')?'video':sample.type.startsWith('audio/')?'audio':/\.(jpe?g|png|webp|bmp|gif|tiff?|heic|cr2|cr3|nef|arw|dng|orf|rw2|raf|pef|srw)$/i.test(sample.name)?'image':/\.(mp4|mov|mkv|avi|webm|m4v|3gp|mts|m2ts)$/i.test(sample.name)?'video':/\.(mp3|wav|flac|ogg|opus|m4a|aac|wma|aiff)$/i.test(sample.name)?'audio':'unknown'):null;
  const chooseSample=(file?:File|null)=>{if(!file)return;setSample(file);setFileResults([]);setFileAnalysis(null);setFileSearched(false);setFileNotice('');if(fileInputRef.current)fileInputRef.current.value='';};
  const run=async()=>{if(query.trim().length<2)return;setBusy(true);setNotice('');try{const r=await api.search(query);setItems(r.items||[]);setSemantic(!!r.semantic_enabled||!!r.visual_enabled);setVisualCount(Number(r.visual_count||0));setNotice(r.visual_error?String('SigLIP недоступен: '+r.visual_error):String(r.message||''))}catch(e:any){setItems([]);setNotice(String(e?.message||'Не удалось выполнить поиск.'))}finally{setBusy(false)}};
  const runFile=async()=>{
    if(!sample){setFileNotice('Сначала выбери фото, видео или аудио.');return}
    if(sampleType==='unknown'){setFileNotice('Формат файла не поддерживается.');return}
    if(sampleType==='image'&&!options.visualAi&&!options.siglip&&!options.phash){setFileNotice('Для изображения включи хотя бы один режим анализа.');return}
    if(sampleType!=='image'&&!options.visualAi&&!options.audioAi&&!options.siglip&&!options.phash){setFileNotice('Для файла включи хотя бы один режим анализа.');return}
    setFileBusy(true);setFileNotice('Анализирую временный образец и ищу совпадения в библиотеке…');setFileResults([]);setFileAnalysis(null);setFileSearched(false);
    try{
      const payload=new FormData();
      payload.append('file',sample);
      payload.append('analyze_visual_ai',String(options.visualAi&&sampleType!=='audio'));
      payload.append('analyze_audio_ai',String(options.audioAi&&(sampleType==='video'||sampleType==='audio')));
      payload.append('use_siglip',String(options.siglip&&(sampleType==='image'||sampleType==='video')));
      payload.append('use_phash',String(options.phash&&(sampleType==='image'||sampleType==='video')));
      payload.append('sensitivity',String(sensitivity));
      payload.append('limit','30');
      const result=await api.searchByFile(payload);
      const matches=Array.isArray(result.matches)?result.matches:[];
      setFileResults(matches);const analysis=result.analysis||{};setFileAnalysis([analysis.description,analysis.scene,analysis.mood,analysis.audio_vibe,analysis.transcript,analysis.ocr_text,(analysis.tags||[]).length,(analysis.objects||[]).length].some(Boolean)?analysis:null);setFileSearched(true);
      const warnings=Array.isArray(result.warnings)?result.warnings:[];
      setFileNotice((matches.length?'Найдено совпадений: '+matches.length+'. ':'Совпадений не найдено. ')+(warnings.length?'Предупреждения: '+warnings.join(' · '):'Временный файл удаляется после завершения запроса.'));
    }catch(error:any){setFileResults([]);setFileAnalysis(null);setFileSearched(false);setFileNotice(error.message||'Не удалось выполнить поиск по файлу.')}
    finally{setFileBusy(false)}
  };
  const formatSeconds=(value:number)=>{const total=Math.max(0,Math.floor(Number(value)||0));return String(Math.floor(total/60)).padStart(2,'0')+':'+String(total%60).padStart(2,'0')};
  const formatSize=(value:number)=>{const size=Math.max(0,Number(value)||0);if(size<1024)return size+' B';if(size<1024*1024)return (size/1024).toFixed(1)+' KB';if(size<1024*1024*1024)return (size/1024/1024).toFixed(1)+' MB';return (size/1024/1024/1024).toFixed(2)+' GB'};
  const openViewer=(media:any,collection:any[])=>{setViewerItems(collection);setSelected(media)};
  return <>
    <div className="search-mode-tabs">
      <button className={mode==='text'?'active':''} onClick={()=>setMode('text')}><Search size={15}/> Поиск по описанию</button>
      <button className={mode==='file'?'active':''} onClick={()=>setMode('file')}><FileImage size={15}/> Поиск по файлу / Похожие</button>
    </div>
    {mode==='text'&&<>
      <div className="search-hero"><div className="search-hero-icon"><Sparkles size={23}/></div><h2>Что будем вспоминать?</h2><p>Опиши сцену, событие, предмет или фразу из видео — система найдёт совпадения.</p><div className="big-search"><Search size={19}/><input value={query} onChange={e=>setQuery(e.target.value)} onKeyDown={e=>e.key==='Enter'&&run()} placeholder="Например: поезд, лето 2023, разговор о поездке…"/><button onClick={run} disabled={busy}>{busy?'Ищу…':'Найти'}</button></div><div className="search-index-hint">Гибридный поиск: текст · смысловые эмбеддинги · визуальный SigLIP 2. Визуальные кандидаты: {visualCount}</div><div className="suggestions">{['Фотографии поездов','Скриншоты переписок','Видео с разговорами'].map(s=><button key={s} onClick={()=>setQuery(s)}>{s}</button>)}</div></div>
      {notice&&<div className="hint-box" role="status">{notice}</div>}
      {items.length>0&&<><div className="section-row"><div><h3>Результаты поиска</h3><p>{items.length} материалов · {semantic?'гибридный поиск':'текстовый поиск'} · SigLIP-кандидатов: {visualCount}</p></div></div><div className="media-grid">{items.map(f=><a className="media-card search-result-card" href={f.content_url} onClick={e=>{e.preventDefault();openViewer(f,items)}} key={f.id}><div className="media-thumb">{f.thumbnail_url?<img src={f.thumbnail_url} loading="lazy"/>:<div className="thumb-placeholder">{f.media_type==='video'?<Video/>:f.media_type==='audio'?<Music2/>:<ImageIcon/>}</div>}{f.media_type==='video'&&<span className="video-label">VIDEO</span>}{f.media_type==='audio'&&<span className="video-label">AUDIO · {f.audio_bpm?Math.round(f.audio_bpm)+' BPM':''}</span>}</div><div className="media-meta"><b>{f.name}</b><small>{f.description||f.path}</small>{f.matched_transcript&&<small className="search-transcript-match"><strong>{formatSeconds(f.matched_transcript.start_seconds)}</strong> — «{f.matched_transcript.text}»</small>}</div></a>)}</div></>}
      {!items.length&&!busy&&query.trim().length>=2&&<Empty icon={Search} title="Ничего не найдено" desc="Попробуй изменить формулировку или дождись завершения индексации."/>}
    </>}
    {mode==='file'&&<>
      <div className="file-search-hero"><div className="eyebrow">MULTIMODAL SAMPLE SEARCH</div><h2>Найти похожие медиа по образцу</h2><p>Загрузи фото, видео или аудио. Образец анализируется во временной папке и не добавляется в медиатеку.</p></div>
      <div className={'file-search-dropzone '+(dragging?'dragging':'')+(sample?' has-file':'')} onDragOver={e=>{e.preventDefault();setDragging(true)}} onDragLeave={e=>{e.preventDefault();setDragging(false)}} onDrop={e=>{e.preventDefault();setDragging(false);chooseSample(e.dataTransfer.files?.[0])}}>
        <input ref={fileInputRef} type="file" accept="image/*,video/*,audio/*,.cr2,.cr3,.nef,.arw,.dng,.orf,.rw2,.raf,.pef,.srw" onChange={e=>chooseSample(e.target.files?.[0])}/>
        {sample?<><div className="file-search-file-icon">{sampleType==='audio'?<Music2 size={26}/>:sampleType==='video'?<Video size={26}/>:<ImageIcon size={26}/>}</div><b>{sample.name}</b><small>{sampleType?.toUpperCase()||'FILE'} · {formatSize(sample.size)}</small><button type="button" className="subtle-btn" onClick={()=>{setSample(null);setFileResults([]);setFileAnalysis(null);setFileSearched(false);setFileNotice('')}}>Убрать образец</button></>:<><div className="file-search-file-icon"><UploadCloud size={28}/></div><b>Перетащи файл сюда</b><small>Фото, видео или аудио · либо выбери файл на диске</small><button type="button" className="primary-btn" onClick={()=>fileInputRef.current?.click()}>Выбрать файл</button></>}
      </div>
      <div className="section-row"><div><h3>Опции анализа перед поиском</h3><p>Можно комбинировать несколько независимых способов поиска.</p></div></div>
      <div className="panel file-search-options">
        <label className="file-search-option"><input type="checkbox" checked={options.visualAi} disabled={sampleType==='audio'} onChange={e=>setOptions(v=>({...v,visualAi:e.target.checked}))}/><span><b>Анализировать фото / видео через Ollama (по вайбу, сюжету и смыслу)</b><small>Vision без Think Mode: сцена, настроение, объекты, теги и читаемый текст. Затем текстовый embedding и поиск по смыслу.</small></span></label>
        <label className="file-search-option"><input type="checkbox" checked={options.audioAi} disabled={!sampleType||sampleType==='image'} onChange={e=>setOptions(v=>({...v,audioAi:e.target.checked}))}/><span><b>Анализировать аудио через Ollama / Whisper</b><small>Для видео и аудио: транскрипция речи, тема, слова и акустическое настроение.</small></span></label>
        <label className="file-search-option"><input type="checkbox" checked={options.siglip} disabled={!sampleType||sampleType==='audio'} onChange={e=>setOptions(v=>({...v,siglip:e.target.checked}))}/><span><b>Визуальное сходство (SigLIP)</b><small>Cosine similarity по композиции, цветам и объектам. Для видео используется нормализованное среднее пяти ключевых кадров.</small></span></label>
        <label className="file-search-option"><input type="checkbox" checked={options.phash} disabled={!sampleType||sampleType==='audio'} onChange={e=>setOptions(v=>({...v,phash:e.target.checked}))}/><span><b>Быстрый поиск по pHash (почти копии / дубли)</b><small>pHash + dHash с EXIF-ориентацией и настраиваемым расстоянием Хэмминга.</small></span></label>
        <div className="duplicate-sensitivity"><div><b>Чувствительность похожести</b><strong>{sensitivity}%</strong></div><input type="range" min="0" max="100" step="5" value={sensitivity} onChange={e=>setSensitivity(Number(e.target.value))}/><div className="duplicate-sensitivity-labels"><span>Строго</span><span>Больше похожих вариантов</span></div></div>
        <div className="inline-actions"><button className="primary-btn" onClick={runFile} disabled={fileBusy||!sample}>{fileBusy?'Анализирую и ищу…':'Найти похожие медиа'}</button><small>Временный образец не попадает в каталог и удаляется после ответа.</small></div>
      </div>
      {fileNotice&&<div className="hint-box" role="status">{fileNotice}</div>}
      {fileAnalysis&&<div className="panel file-search-analysis"><div className="section-row"><div><h3>Что удалось извлечь из образца</h3><p>{fileAnalysis.filename} · {fileAnalysis.frames_analyzed||0} ключевых кадров</p></div></div>{fileAnalysis.description&&<p><b>Сцена и вайб:</b> {fileAnalysis.description}</p>}{fileAnalysis.scene&&<p><b>Сюжет:</b> {fileAnalysis.scene}</p>}{fileAnalysis.mood&&<p><b>Вайб / настроение:</b> {fileAnalysis.mood}</p>}{fileAnalysis.audio_vibe&&<p><b>Аудио:</b> {fileAnalysis.audio_vibe}</p>}{fileAnalysis.transcript&&<p><b>Whisper:</b> {String(fileAnalysis.transcript).slice(0,1600)}</p>}{fileAnalysis.ocr_text&&<p><b>OCR:</b> {String(fileAnalysis.ocr_text).slice(0,1200)}</p>}{(fileAnalysis.tags||[]).length>0&&<div className="tag-list">{fileAnalysis.tags.map((tag:string)=><span key={tag}>{tag}</span>)}</div>}</div>}
      {fileResults.length>0&&<><div className="section-row"><div><h3>Результаты поиска по образцу</h3><p>{fileResults.length} совпадений · сигналы объединены по весам доступных режимов</p></div></div><div className="media-grid">{fileResults.map((match:any)=><a className="media-card search-result-card" href={match.media.content_url} onClick={e=>{e.preventDefault();openViewer(match.media,fileResults.map((row:any)=>row.media))}} key={match.media.id}><div className="media-thumb">{match.media.thumbnail_url?<img src={match.media.thumbnail_url} loading="lazy"/>:<div className="thumb-placeholder">{match.media.media_type==='video'?<Video/>:match.media.media_type==='audio'?<Music2/>:<ImageIcon/>}</div>}</div><div className="media-meta"><b>{match.media.name}</b><small><strong>{match.similarity_percent}% · {match.badges?.join(' · ')||'Похожее медиа'}</strong></small><small>{match.media.description||match.media.path}</small>{match.signals&&<small>{Object.entries(match.signals).map(([key,value]:any)=>key+': '+Math.round(Number(value)*100)+'%').join(' · ')}</small>}</div></a>)}</div></>}
      {fileSearched&&!fileResults.length&&!fileBusy&&<Empty icon={Search} title="Совпадений не найдено" desc="Попробуй включить дополнительные сигналы или увеличить чувствительность."/>}
    </>}
    {selected&&<PhotoViewer items={viewerItems} selected={selected} onClose={()=>setSelected(null)} onSelect={setSelected} onHide={()=>{}} canManage={false} formatBytes={formatSize}/>}
  </>;
}


function CalendarPage({currentUser}:any){
 const [year,setYear]=useState(new Date().getFullYear());const [days,setDays]=useState<Record<string,number>>({});const [from,setFrom]=useState('');const [to,setTo]=useState('');const [files,setFiles]=useState<any[]>([]);const [selected,setSelected]=useState<any>(null);const [rangePage,setRangePage]=useState(1);const [rangePages,setRangePages]=useState(1);const [rangeTotal,setRangeTotal]=useState(0);const [busy,setBusy]=useState(false);const [month,setMonth]=useState(new Date().getMonth());const dayGroups=useMemo(()=>{const map=new Map<string,any[]>();files.forEach(f=>{const source=f.timeline_at||f.taken_at;const key=source?String(source).slice(0,10):'Без даты';if(!map.has(key))map.set(key,[]);map.get(key)!.push(f)});return [...map.entries()].sort(([a],[b])=>b.localeCompare(a))},[files]);
 useEffect(()=>{api.calendar(year).then(r=>setDays(r.days||{})).catch(()=>setDays({}))},[year]);
 const apply=async(a=from,b=to,p=1,append=false)=>{if(!a&&!b)return;setBusy(true);try{const r=await api.media(p,'all','',{from:a||undefined,to:b||undefined});setFiles(v=>append?[...v,...(r.items||[])]:r.items||[]);setRangePage(r.page||p);setRangePages(r.pages||1);setRangeTotal(r.total||0)}catch(e:any){if(!append)setFiles([])}finally{setBusy(false)}};
 const choose=(date:string)=>{if(!from||to){setFrom(date);setTo('');apply(date,'')}else{const a=date<from?date:from,b=date<from?from:date;setFrom(a);setTo(b);apply(a,b)}};
 const moveMonth=(delta:number)=>{const next=new Date(year,month+delta,1);setYear(next.getFullYear());setMonth(next.getMonth())};
 const dateKey=(d:number)=>year+'-'+String(month+1).padStart(2,'0')+'-'+String(d).padStart(2,'0');const offset=(new Date(year,month,1).getDay()+6)%7;const count=new Date(year,month+1,0).getDate();
 const canManage=currentUser?.role==='owner'||currentUser?.role==='admin';const favorite=async(f:any)=>{try{const next=!f.is_favorite;await api.setMediaFavorite(f.id,next);const updated={...f,is_favorite:next};setFiles(v=>v.map(x=>x.id===f.id?updated:x));setSelected(updated)}catch(e:any){}};
 const quick=(kind:string)=>{const now=new Date();let a=new Date(now),b=new Date(now);if(kind==='week'){a.setDate(now.getDate()-((now.getDay()+6)%7));b.setDate(a.getDate()+6)}if(kind==='month'){a=new Date(now.getFullYear(),now.getMonth(),1);b=new Date(now.getFullYear(),now.getMonth()+1,0)}if(kind==='year'){a=new Date(now.getFullYear(),0,1);b=new Date(now.getFullYear(),11,31)}const fmt=(d:Date)=>d.getFullYear()+'-'+String(d.getMonth()+1).padStart(2,'0')+'-'+String(d.getDate()).padStart(2,'0');setFrom(fmt(a));setTo(fmt(b));setYear(a.getFullYear());setMonth(a.getMonth());apply(fmt(a),fmt(b))};
 return <><div className="timeline-hero"><div><div className="eyebrow">ПОИСК ВО ВРЕМЕНИ</div><h2>Хронология</h2><p>{Object.values(days).reduce<number>((a,b)=>a+Number(b),0)} медиа за {year} год</p></div><div className="timeline-year"><button className="icon-btn" onClick={()=>setYear(v=>v-1)}><ChevronLeft/></button><b>{year}</b><button className="icon-btn" onClick={()=>setYear(v=>v+1)}><ChevronRight/></button></div></div><div className="timeline-layout"><section className="timeline-calendar panel"><header><button className="icon-btn" onClick={()=>moveMonth(-1)}><ChevronLeft/></button><h3>{new Date(year,month,1).toLocaleDateString('ru-RU',{month:'long',year:'numeric'})}</h3><button className="icon-btn" onClick={()=>moveMonth(1)}><ChevronRight/></button></header><div className="timeline-month-picker">{['Янв','Фев','Мар','Апр','Май','Июн','Июл','Авг','Сен','Окт','Ноя','Дек'].map((m,i)=><button className={i===month?'active':''} onClick={()=>setMonth(i)} key={m}>{m}</button>)}</div><div className="timeline-days">{['П','В','С','Ч','П','С','В'].map((d,i)=><b key={i}>{d}</b>)}{Array.from({length:offset},(_,i)=><span key={'e'+i}/>)}{Array.from({length:count},(_,i)=>{const d=i+1,k=dateKey(d),n=days[k]||0,active=from&&to?k>=from&&k<=to:k===from;return <button key={d} className={(n?'has-media ':'')+(active?'selected':'')} onClick={()=>choose(k)} title={n?n+' медиа':k}>{d}{n>0&&<i/>}</button>})}</div><small className="timeline-legend">Точки отмечают дни с медиа. Выбери начало и конец диапазона.</small></section><section className="timeline-controls panel"><div className="eyebrow">ВЫБРАННЫЙ ПЕРИОД</div><h3>{from?from+(to?' — '+to:''): 'Все даты'}</h3><div className="timeline-range-inputs"><label>С<input type="date" value={from} onChange={e=>setFrom(e.target.value)}/></label><label>По<input type="date" value={to} onChange={e=>setTo(e.target.value)}/></label></div><div className="timeline-presets"><button onClick={()=>quick('today')}>Сегодня</button><button onClick={()=>quick('week')}>Неделя</button><button onClick={()=>quick('month')}>Месяц</button><button onClick={()=>quick('year')}>Год</button></div><div className="inline-actions"><button className="primary-btn" onClick={()=>apply()} disabled={(!from&&!to)||busy}>Показать медиа</button><button className="subtle-btn" onClick={()=>{setFrom('');setTo('');setFiles([])}}>Сбросить</button></div></section></div><div className="section-row"><div><h3>Медиа за период</h3><p>{busy?'Загружаю…':rangeTotal+' элементов · страница '+rangePage+' из '+rangePages}</p></div></div>{dayGroups.length?dayGroups.map(([day,dayFiles]:any)=><VirtualPhotoDay key={day} day={day} files={dayFiles} onOpen={setSelected}/>):!busy&&<Empty icon={CalendarDays} title="Выбери период" desc="Календарь показывает даты с медиа и позволяет задать произвольный диапазон."/>}{rangePage<rangePages&&<div className="pagination"><button className="subtle-btn" disabled={busy} onClick={()=>apply(from,to,rangePage+1,true)}>Загрузить следующие 48</button></div>}{selected&&<PhotoViewer items={files} selected={selected} onClose={()=>setSelected(null)} onSelect={setSelected} onHide={async(f:any)=>{try{await api.setMediaHidden(f.id,true);setFiles(v=>v.filter(x=>x.id!==f.id));setSelected(null)}catch(e:any){}}} onFavorite={canManage?favorite:undefined} canManage={canManage} formatBytes={formatBytes}/>}</>;
}

function AppearanceBackupSettings({notify}:any){
 const {prefs,setPrefs,importLocale,t}=useI18n();
 const [backup,setBackup]=useState<any>({enabled:false,destination:'',interval_hours:24,encrypt:false,retention_count:30});
 const [backupBusy,setBackupBusy]=useState(false);const [backupMessage,setBackupMessage]=useState('');const backupSavedRef=useRef('');const backupPasswordRef=useRef('');
 useEffect(()=>{api.backupStatus().then((value:any)=>{setBackup(value);backupSavedRef.current=JSON.stringify({enabled:!!value.enabled,destination:value.destination||'',interval_hours:Number(value.interval_hours||24),encrypt:!!value.encrypt,retention_count:Number(value.retention_count||30)})}).catch((e:any)=>setBackupMessage(e.message))},[]);
 useEffect(()=>{const config={enabled:!!backup.enabled,destination:String(backup.destination||''),interval_hours:Number(backup.interval_hours||24),encrypt:!!backup.encrypt,retention_count:Number(backup.retention_count||30)};const snapshot=JSON.stringify(config);if(!backupSavedRef.current||snapshot===backupSavedRef.current)return;const timer=window.setTimeout(async()=>{setBackupBusy(true);try{let password=backupPasswordRef.current;if(config.encrypt&&!password){const entered=await askInput('Для изменения настроек зашифрованных резервных копий повторно введи пароль. Он не сохраняется на диск.');if(!entered){setBackupMessage('Изменения не сохранены: пароль не введён.');return}password=entered;backupPasswordRef.current=entered}const result=await api.saveBackupConfig({...config,password:password||undefined});backupSavedRef.current=snapshot;setBackup(result);setBackupMessage('Настройка резервного копирования обновлена.')}catch(e:any){setBackupMessage(e.message||'Не удалось обновить настройки бэкапа.')}finally{setBackupBusy(false)}},500);return()=>window.clearTimeout(timer)},[backup.enabled,backup.destination,backup.interval_hours,backup.encrypt,backup.retention_count]);
 const runBackup=async()=>{let password='';if(backup.encrypt){password=await askInput('Пароль для шифрования этой резервной копии:')||'';if(!password)return}setBackupBusy(true);try{const r=await api.createBackup(password);setBackupMessage(`Резервная копия создана: ${r.file} (${formatBytes(r.size_bytes)})`);setBackup(await api.backupStatus())}catch(e:any){setBackupMessage(e.message)}finally{setBackupBusy(false)}};
 const chooseLocale=async(file?:File)=>{if(!file)return;try{const parsed=JSON.parse(await file.text());const r=importLocale(parsed);notify(`Язык ${r.code} проверен: ${r.count} ключей.`)}catch(e:any){notify(`Файл локализации отклонён: ${e.message}`)}};
 return <>
 <div className="section-row"><div><h3>{t('settings.appearance')}</h3><p>Локальные настройки интерфейса сохраняются в этом браузере.</p></div></div>
 <div className="panel preference-panel"><div className="preference-grid"><label>{t('settings.language')}<select value={prefs.locale} onChange={e=>setPrefs({...prefs,locale:e.target.value})}><option value="ru">Русский</option><option value="en">English</option>{Object.keys(prefs.custom).filter(x=>!['ru','en'].includes(x)).map(x=><option key={x} value={x}>{x}</option>)}</select></label><label>{t('settings.theme')}<select value={prefs.theme} onChange={e=>setPrefs({...prefs,theme:e.target.value as any})}><option value="dark">Тёмная</option><option value="light">Светлая</option><option value="system">Как в системе</option></select></label><label>{t('settings.accent')}<div className="accent-picker"><input type="color" value={prefs.accent} onChange={e=>setPrefs({...prefs,accent:e.target.value})}/><code>{prefs.accent}</code><button className="subtle-btn" onClick={()=>setPrefs({...prefs,accent:'#8794ff'})}>Сбросить</button></div></label></div>
 <div className="locale-import"><div><b>Добавить свой язык</b><small>JSON с code и messages. Проверяются формат, типы значений и обязательные ключи.</small></div><label className="subtle-btn">Загрузить JSON<input type="file" accept="application/json,.json" hidden onChange={e=>chooseLocale(e.target.files?.[0])}/></label></div>
 <a className="text-link" href="/locales/ru.json" download>Скачать шаблон русской локализации</a>
 </div>
 <div className="section-row"><div><h3>{t('settings.backups')}</h3><p>Сохраняются настройки, база, группы, граф, векторные индексы и отпечатки медиа. Оригинальные фото и видео не копируются.</p></div></div>
 <div className="panel backup-panel"><label>Папка резервных копий<input value={backup.destination||''} placeholder="Например: E:\RoSH-Backups" onChange={e=>setBackup({...backup,destination:e.target.value})}/><small>Укажи отдельный диск или сетевой путь с достаточным местом.</small></label><div className="preference-grid"><label>Интервал автоматического бэкапа<select value={backup.interval_hours||24} onChange={e=>setBackup({...backup,interval_hours:Number(e.target.value)})}><option value={6}>Каждые 6 часов</option><option value={12}>Каждые 12 часов</option><option value={24}>Раз в сутки</option><option value={72}>Раз в 3 дня</option><option value={168}>Раз в неделю</option></select></label><label>Хранить последних копий<select value={backup.retention_count||30} onChange={e=>setBackup({...backup,retention_count:Number(e.target.value)})}><option value={7}>7 копий</option><option value={14}>14 копий</option><option value={30}>30 копий</option><option value={60}>60 копий</option><option value={100}>100 копий</option></select></label><label className="check-line"><input type="checkbox" checked={!!backup.enabled} onChange={e=>setBackup({...backup,enabled:e.target.checked})}/> Включить автоматические копии</label><label className="check-line"><input type="checkbox" checked={!!backup.encrypt} onChange={async e=>{if(e.target.checked&&!backup.encrypt){const password=await askInput('Пароль AES-256-GCM для резервных копий. Он останется только в памяти сервера и не будет записан на диск.');if(!password)return;backupPasswordRef.current=password;}if(!e.target.checked)backupPasswordRef.current='';setBackup({...backup,encrypt:e.target.checked})}}/> Шифровать AES-256-GCM</label></div><div className="hint-box"><Shield size={16}/><span>Пароль шифрования не записывается в конфигурацию. При включённом шифровании автоматический бэкап работает, пока пароль остаётся в памяти процесса; после перезапуска его нужно ввести снова. Потерянный пароль восстановить невозможно.</span></div><div className="inline-actions"><small className="module-hint">Параметры резервного копирования сохраняются автоматически.</small><button className="subtle-btn" onClick={runBackup} disabled={backupBusy||!backup.destination}>Создать копию сейчас</button></div><div className="backup-state"><small>Последняя копия: {backup.last_backup?new Date(backup.last_backup).toLocaleString():'ещё не создавалась'}</small><small>Состояние: {backup.running?'Выполняется':backup.enabled?'Автоматизация включена':'Выключено'}</small>{backup.last_error&&<small className="service-error">{backup.last_error}</small>}{backupMessage&&<small>{backupMessage}</small>}</div></div>
 </>;
}

const DATABASE_TUNING_DEFAULTS = {
  profile:'standard',batch_size:32,sqlite_cache_mb:64,qdrant_int8:false,
  search_mode:'hybrid',score_threshold:0.30,
  weights:{whisper:1.5,ocr:1.0,vision:1.0,graph:0.9},
};
function DatabaseTuningRange(props:any){
  return <label className="model-config"><span>{props.label}: {Number(props.value).toFixed(2)}</span><input className="range-control" type="range" min={props.min} max={props.max} step={props.step} value={props.value} onChange={e=>props.onChange(Number(e.target.value))}/><small>{props.description}</small></label>;
}
function DatabasePerformanceSettings({notify}:any){
  const [snapshot,setSnapshot]=useState<any>({settings:DATABASE_TUNING_DEFAULTS,storage:{}});
  const savedSettingsRef=useRef(JSON.stringify(DATABASE_TUNING_DEFAULTS));
  const saveSerialRef=useRef(0);
  const [sync,setSync]=useState<any>({running:false,processed:0,total:0,error:''});
  const [busy,setBusy]=useState('');
  const [message,setMessage]=useState('');
  const load=async()=>{
    const result=await api.databasePerformance();
    const normalized={...DATABASE_TUNING_DEFAULTS,...result.settings,weights:{...DATABASE_TUNING_DEFAULTS.weights,...(result.settings?.weights||{})}};setSnapshot({settings:normalized,storage:result.storage||{}});savedSettingsRef.current=JSON.stringify(normalized);
    setSync(result.graph_resync||{running:false,processed:0,total:0,error:''});
  };
  useEffect(()=>{load().catch((e:any)=>setMessage(e.message||'Не удалось загрузить состояние БД'))},[]);
  useEffect(()=>{
    if(!sync.running)return;
    const timer=window.setInterval(()=>api.graphResyncStatus().then(setSync).catch(()=>{}),1500);
    return()=>window.clearInterval(timer);
  },[sync.running]);
  const settings=snapshot.settings||DATABASE_TUNING_DEFAULTS;
  useEffect(()=>{
    const next=JSON.stringify(settings);
    if(next===savedSettingsRef.current)return;
    const serial=++saveSerialRef.current;
    const timer=window.setTimeout(async()=>{
      try{
        const result=await api.saveDatabasePerformance(settings);
        if(serial!==saveSerialRef.current)return;
        const normalized=result.settings||settings;
        savedSettingsRef.current=JSON.stringify(normalized);
        setSnapshot((v:any)=>({...v,settings:normalized,storage:result.storage||v.storage}));
      }catch(error:any){
        if(serial===saveSerialRef.current)notify(error.message||'Не удалось обновить настройки БД.');
      }
    },500);
    return()=>window.clearTimeout(timer);
  },[settings,notify]);
  const setField=(key:string,value:any)=>setSnapshot((v:any)=>({...v,settings:{...v.settings,[key]:value,profile:'custom'}}));
  const setWeight=(key:string,value:number)=>setSnapshot((v:any)=>({...v,settings:{...v.settings,profile:'custom',weights:{...v.settings.weights,[key]:value}}}));
  const selectProfile=(profile:string)=>{
    const preset=profile==='large'?{batch_size:64,sqlite_cache_mb:128,qdrant_int8:true}:profile==='standard'?{batch_size:32,sqlite_cache_mb:64,qdrant_int8:false}:{};
    setSnapshot((v:any)=>({...v,settings:{...v.settings,...preset,profile}}));
  };
  const optimize=async()=>{
    setBusy('optimize');setMessage('');
    try{
      const result=await api.optimizeDatabases();
      setSnapshot((v:any)=>({...v,storage:result.storage||v.storage}));
      const detail=(result.operations||[]).join(' · ');
      const notice=detail?'Обслуживание завершено: '+detail:'Обслуживание завершено.';
      setMessage(notice);notify(notice);
    }catch(e:any){setMessage(e.message||'Ошибка обслуживания баз данных')}finally{setBusy('')}
  };
  const resync=async()=>{
    setBusy('resync');setMessage('');
    try{
      const result=await api.resyncGraphFromSqlite();
      setSync(result.status||{running:!!result.started,processed:0,total:0,error:''});
      setMessage(result.message||'Синхронизация графа запущена.');
      if(!result.started)notify(result.message||'Синхронизация уже выполняется.');
    }catch(e:any){setMessage(e.message||'Не удалось запустить синхронизацию')}finally{setBusy('')}
  };
  const storage=snapshot.storage||{};
  const storageRows=[
    ['SQLite',storage.sqlite?.bytes,'Файл базы данных и WAL'],
    ['Qdrant',storage.qdrant?.bytes,storage.qdrant?.remote?'Внешний сервер · размер определяется на нём':'Локальная векторная коллекция'],
    ['Kùzu',storage.kuzu?.bytes,'Граф связей и сущностей'],
    ['Миниатюры',storage.thumbnails?.bytes,'Готовые превью медиа'],
  ];
  return <section className="database-performance-settings">
    <div className="section-row"><div><h3>Базы данных и производительность поиска</h3><p>Профили для обычной медиатеки и архивов от 100 000 файлов. Настройки применяются к новым операциям записи и поиска; существующие данные не пересоздаются автоматически.</p></div><button className="subtle-btn" onClick={()=>load().catch((e:any)=>setMessage(e.message))} disabled={!!busy}><RefreshCw size={14}/> Обновить</button></div>
    <div className="panel" style={{padding:18}}>
      <b>Профиль нагрузки на БД и диск</b>
      <p className="muted-copy">Большой архив увеличивает пакеты записи, кэш SQLite и включает INT8-квантизацию новых/активных коллекций Qdrant.</p>
      <div className="preset-grid">
        {[
          ['standard','Обычный','До 20 000 файлов'],
          ['large','Большой архив','100 000+ файлов'],
          ['custom','Свой','Ручная настройка'],
        ].map(([key,title,desc]:any)=><button type="button" className={'preset-card '+(settings.profile===key?'active':'')} key={key} onClick={()=>selectProfile(key)}><b>{title}</b><small>{desc}</small><em>{settings.profile===key?'Текущий профиль':'Выбрать'}</em></button>)}
      </div>
      <div className="preference-grid" style={{marginTop:16}}>
        <label>Размер пакета записи<select value={settings.batch_size} onChange={e=>setField('batch_size',Number(e.target.value))}><option value={16}>16 файлов</option><option value={32}>32 файла</option><option value={64}>64 файла</option><option value={128}>128 файлов</option></select><small>Порог пакетной записи Qdrant и объём транзакций пересборки Kùzu.</small></label>
        <label>Кэш SQLite в памяти<select value={settings.sqlite_cache_mb} onChange={e=>setField('sqlite_cache_mb',Number(e.target.value))}><option value={32}>32 МБ</option><option value={64}>64 МБ</option><option value={128}>128 МБ</option></select><small>Применяется на каждом новом соединении SQLite.</small></label>
      </div>
      <label className="policy-toggle" style={{marginTop:14}}><span><b>INT8-квантизация Qdrant</b><small>В Qdrant Server снижает память хранения векторов примерно в 4 раза с небольшим компромиссом точности. В режиме Embedded-local текущий движок не применяет INT8-квантизацию и payload-индексы.</small></span><input type="checkbox" checked={!!settings.qdrant_int8} onChange={e=>setField('qdrant_int8',e.target.checked)}/><i/></label>
    </div>
    <div className="panel" style={{padding:18,marginTop:14}}>
      <b>Точная настройка гибридного поиска</b>
      <div className="preference-grid" style={{marginTop:14}}>
        <label>Режим поиска<select value={settings.search_mode} onChange={e=>setField('search_mode',e.target.value)}><option value="hybrid">Гибридный — граф + векторы + текст</option><option value="strict">Строгий — фильтры и текст</option><option value="wide">Широкий — больше смысловых совпадений</option></select><small>Строгий режим не добавляет векторные и графовые расширения. Широкий расширяет список кандидатов по смыслу.</small></label>
        <div><DatabaseTuningRange label="Минимальный порог сходства" value={settings.score_threshold} min={0.20} max={0.80} step={0.01} onChange={(v:number)=>setField('score_threshold',v)} description="Векторные совпадения ниже этого порога исключаются из выдачи."/></div>
      </div>
      <div className="section-row" style={{marginTop:16}}><div><b>Приоритеты источников</b><p>Множители влияют на ранжирование результатов. 0 отключает вклад источника.</p></div></div>
      <div className="tuning-grid">
        <DatabaseTuningRange label="Речь в видео (Whisper)" value={settings.weights.whisper} min={0} max={3} step={0.05} onChange={(v:number)=>setWeight('whisper',v)} description="Текст транскрипции и временные сегменты."/>
        <DatabaseTuningRange label="Текст на фото (OCR)" value={settings.weights.ocr} min={0} max={3} step={0.05} onChange={(v:number)=>setWeight('ocr',v)} description="Распознанные надписи на изображениях."/>
        <DatabaseTuningRange label="Описание сцены (Vision)" value={settings.weights.vision} min={0} max={3} step={0.05} onChange={(v:number)=>setWeight('vision',v)} description="Описание, теги и семантическая близость векторов."/>
        <DatabaseTuningRange label="Люди и места (Граф)" value={settings.weights.graph} min={0} max={3} step={0.05} onChange={(v:number)=>setWeight('graph',v)} description="Связи людей, мест, папок и AI-групп."/>
      </div>
    </div>
    <div className="panel" style={{padding:18,marginTop:14}}>
      <div className="section-row"><div><b>Занимаемое место на диске</b><p>Размеры локальных баз и каталога миниатюр, включая служебные файлы SQLite WAL.</p></div></div>
      <div className="settings-list">
        {storageRows.map(([name,bytes,desc]:any)=><div className="settings-card" key={name}><div><b>{name}</b><p>{desc}</p></div><code>{bytes==null?(name==='Qdrant'&&storage.qdrant?.remote?'Внешняя БД':'—'):formatBytes(bytes)}</code></div>)}
      </div>
      {storage.qdrant?.mode==='embedded-local'&&<small className="module-hint" style={{display:'block',marginTop:8}}>Qdrant Embedded-local поддерживает фильтры, но payload-индексы в локальном режиме не ускоряют их выполнение. Для максимально быстрых фильтрованных ANN-запросов используйте Qdrant Server; при удалённом сервере индексы применяются полноценно.</small>}
      <div className="inline-actions" style={{marginTop:14}}>
        <button className="primary-btn" onClick={optimize} disabled={!!busy}>{busy==='optimize'?'Обслуживаю…':'Оптимизировать и сжать БД (VACUUM / Optimize)'}</button>
        <button className="subtle-btn" onClick={()=>load().catch((e:any)=>setMessage(e.message))} disabled={!!busy}>Обновить размеры</button>
      </div>
      <div className="settings-card service-control" style={{marginTop:14}}><div className="service-control-copy"><b>Пересинхронизировать граф Kùzu с SQLite</b><p>Пересобрать узлы и связи людей, групп, мест и медиа по актуальным данным SQLite. Исходные файлы и векторы не затрагиваются.</p><small>{sync.running?'Обработано '+Number(sync.processed||0).toLocaleString('ru-RU')+' из '+Number(sync.total||0).toLocaleString('ru-RU'):sync.error?'Ошибка: '+sync.error:sync.finished_at?'Последняя синхронизация завершена':'Синхронизация не запускалась'}</small></div><button className="primary-btn" onClick={resync} disabled={!!busy||!!sync.running}>{sync.running?'Синхронизирую…':'Пересинхронизировать граф'}</button></div>
    </div>
    {message&&<div className="hint-box"><span>{message}</span></div>}
    <div className="settings-actions"><span className="muted">Настройки БД и поиска сохраняются автоматически.</span></div>
  </section>;
}

function SettingsPage({notify,currentUser,startUpdate}:any){
  const settingsLocation=useLocation();const settingsNavigate=useNavigate();
  const settingsPath=settingsLocation.pathname;
  const [settingsTab,setSettingsTab]=useState<'general'|'appearance'|'modules'|'logs'|'mcp'|'faces'>(settingsPath.includes('/faces')?'faces':settingsPath.includes('/mcp')?'mcp':settingsPath.includes('/appearance')?'appearance':settingsPath.includes('/plugins')?'modules':settingsPath.includes('/logs')?'logs':'general');
  const [settingsSubTab,setSettingsSubTab]=useState<'processing'|'privacy'|'server'|'databases'|'analytics'>(settingsPath.includes('/analytics')?'analytics':settingsPath.includes('/databases')?'databases':settingsPath.includes('/privacy')?'privacy':settingsPath.includes('/server')||settingsPath.includes('/updates')?'server':'processing');
  const goSettings=(path:string)=>settingsNavigate(path);
  useEffect(()=>{setSettingsTab(settingsPath.includes('/faces')?'faces':settingsPath.includes('/mcp')?'mcp':settingsPath.includes('/appearance')?'appearance':settingsPath.includes('/plugins')?'modules':settingsPath.includes('/logs')?'logs':'general');setSettingsSubTab(settingsPath.includes('/analytics')?'analytics':settingsPath.includes('/databases')?'databases':settingsPath.includes('/privacy')?'privacy':settingsPath.includes('/server')||settingsPath.includes('/updates')?'server':'processing')},[settingsPath]);
  const [updatePrefs,setUpdatePrefs]=useState<any>({enabled:true,mode:'ask',current_version:'',current_release_notes:'',available_update:null});const [updatePrefsReady,setUpdatePrefsReady]=useState(false);const updatePrefsHydratedRef=useRef(false);const [updateSaveState,setUpdateSaveState]=useState<'idle'|'saving'|'saved'|'error'>('idle');const [updateBusy,setUpdateBusy]=useState(false);const [recovery,setRecovery]=useState<any>({auto_restart_after_crash:false,max_restarts_per_hour:5});const [recoveryBusy,setRecoveryBusy]=useState(false);const recoverySavedRef=useRef('');const recoverySaveSerialRef=useRef(0);const [updateCheck,setUpdateCheck]=useState<any>(null);
  const [info,setInfo]=useState<any>(null);const [service,setService]=useState<any>(null);const [menu,setMenu]=useState<any>(null);const [desktopNotifications,setDesktopNotifications]=useState<any>({enabled:false});const [notificationsBusy,setNotificationsBusy]=useState(false);const [visualIndex,setVisualIndex]=useState<any>(null);const [nudeIndex,setNudeIndex]=useState<any>(null);const [previewOcrRebuild,setPreviewOcrRebuild]=useState<any>({running:false,processed:0,total:0,thumbnail_errors:0,ocr_errors:0});
  const cfgLastSavedRef=useRef('');const cfgHydratedRef=useRef(false);const cfgSaveSerialRef=useRef(0);const [analysisConfigGuard,setAnalysisConfigGuard]=useState<any>(null);const [cfg,setCfg]=useState<any>({compute_device_mode:'auto',ocr_profile:'auto',enable_ocr:true,enable_face_detection:false,monitor_folders:true,auto_discover_folders:false,auto_ai_analysis:false,auto_create_groups:false,auto_fill_groups:false,block_analysis_on_stage_errors:true,auto_classify_adult:true,adult_shield_enabled:true,adult_password_required:false,adult_visibility_mode:'show',adult_unlock_mode:'session',adult_unlock_minutes:20,adult_settings_auth_mode:'owner_password',low_resource_mode:true,full_scan_include_removable:true,discovery_throttle_ms:80,monitor_debounce_seconds:2,enable_scene_detection:true,enable_perceptual_hash:true,enable_nudenet:false,enable_ollama_nsfw_review:true,nsfw_ollama_full_check:false,nsfw_score_threshold:60,enable_reverse_geocoding:false,enable_siglip:false,pause_heavy_on_pressure:true,nudenet_threshold:.78,scene_detection_threshold:27});
  const [discovery,setDiscovery]=useState<any>({running:false,paused:false,roots:[],files_checked:0,added:0,skipped:0,errors:0});const [adult,setAdult]=useState<any>(null);const [hiddenVault,setHiddenVault]=useState<any>(null);const [hiddenSelectedUsers,setHiddenSelectedUsers]=useState<number[]>([]);
  const [busy,setBusy]=useState(false);const [message,setMessage]=useState('');const [network,setNetwork]=useState<any>({client_port:5173,api_port:8000,lan_enabled:false,lan_urls:[]});const [networkBusy,setNetworkBusy]=useState(false);const [networkMessage,setNetworkMessage]=useState('');const networkSavedRef=useRef('');const networkSaveSerialRef=useRef(0);const [serviceStopping,setServiceStopping]=useState(false);const [serviceStopError,setServiceStopError]=useState('');const [gpuInstallLogs,setGpuInstallLogs]=useState<string[]>([]);const [gpuInstallState,setGpuInstallState]=useState('');
  const isOwner=currentUser?.role==='owner';
  useEffect(()=>{
    if(settingsSubTab!=='privacy'||!isOwner)return;
    let active=true;
    api.hiddenAlbumStatus().then((value:any)=>{
      if(!active)return;
      setHiddenVault(value);
      setHiddenSelectedUsers((value.users||[]).filter((item:any)=>item.allowed).map((item:any)=>Number(item.id)));
    }).catch((error:any)=>{if(active)notify(error.message||'Не удалось загрузить доступ к скрытому альбому')});
    return()=>{active=false};
  },[settingsSubTab,isOwner]);
  const isUpdateVersionNewer=(candidate:any,current=updatePrefs.current_version)=>{
    const tuple=(value:any)=>String(value||'0').split(/[^0-9]+/).filter(Boolean).slice(0,3).map((part:string)=>Number(part)||0);
    const a=tuple(candidate?.version||candidate);const b=tuple(current);
    for(let i=0;i<3;i++){if((a[i]||0)!==(b[i]||0))return (a[i]||0)>(b[i]||0)}
    return false;
  };

  const load=()=>{
    api.updateSettings().then((v:any)=>{
      const candidate=v.available_update&&isUpdateVersionNewer(v.available_update,v.current_version)?v.available_update:null;
      setUpdatePrefs({...v.settings,current_version:v.current_version,current_release_notes:v.current_release_notes||'',available_update:candidate});
      setUpdatePrefsReady(true);
    }).catch(()=>{});
api.recoverySettings().then((v:any)=>{setRecovery(v);recoverySavedRef.current=JSON.stringify({auto_restart_after_crash:!!v.auto_restart_after_crash})}).catch(()=>{});api.system().then(setInfo).catch(()=>{});api.modelConfig().then((v:any)=>{setCfg(v);const payload={...v};delete payload.presets;delete payload.adult_vault_password_set;delete payload.analysis_config_guard;if(currentUser?.role!=='owner'){delete payload.auto_classify_adult;delete payload.adult_classification_threshold;delete payload.adult_shield_enabled;delete payload.adult_password_required;delete payload.adult_visibility_mode;delete payload.adult_unlock_mode;delete payload.adult_unlock_minutes;delete payload.adult_settings_auth_mode;delete payload.enable_nudenet;delete payload.nsfw_score_threshold;delete payload.enable_ollama_nsfw_review;delete payload.nsfw_ollama_full_check;delete payload.enable_reverse_geocoding}cfgLastSavedRef.current=JSON.stringify(payload);cfgHydratedRef.current=true;setAnalysisConfigGuard(v.analysis_config_guard||null)}).catch(()=>{});api.service().then(setService).catch(()=>{});api.contextMenu().then(setMenu).catch(()=>{});api.systemNotifications().then(setDesktopNotifications).catch(()=>{});api.network().then((v:any)=>{setNetwork(v);networkSavedRef.current=JSON.stringify({client_port:Number(v.client_port||5173),api_port:Number(v.api_port||8000),lan_enabled:!!v.lan_enabled})}).catch(()=>{});api.discoveryStatus().then(setDiscovery).catch(()=>{});api.adultStatus().then(setAdult).catch(()=>{});api.visualIndexStatus().then(setVisualIndex).catch(()=>{});api.nudenetStatus().then(setNudeIndex).catch(()=>{});api.previewOcrRebuildStatus().then(setPreviewOcrRebuild).catch(()=>{});};
  useEffect(()=>{
    if(!recoverySavedRef.current)return;
    const config={auto_restart_after_crash:!!recovery.auto_restart_after_crash};
    const snapshot=JSON.stringify(config);
    if(snapshot===recoverySavedRef.current)return;
    const serial=++recoverySaveSerialRef.current;
    const timer=window.setTimeout(async()=>{
      setRecoveryBusy(true);
      try{
        const saved=await api.saveRecoverySettings(config);
        if(serial!==recoverySaveSerialRef.current)return;
        recoverySavedRef.current=snapshot;
        setRecovery(saved);
      }catch(error:any){
        if(serial===recoverySaveSerialRef.current)notify(error.message||'Не удалось обновить настройки watchdog.');
      }finally{if(serial===recoverySaveSerialRef.current)setRecoveryBusy(false)}
    },400);
    return()=>window.clearTimeout(timer);
  },[recovery.auto_restart_after_crash]);
  useEffect(()=>{
    if(!updatePrefsReady)return;
    // Settings hydration is read-only: don't POST unchanged preferences on navigation.
    if(!updatePrefsHydratedRef.current){updatePrefsHydratedRef.current=true;return;}
    let active=true;
    setUpdateSaveState('saving');
    const timer=window.setTimeout(async()=>{
      try{
        await api.saveUpdateSettings({enabled:!!updatePrefs.enabled,mode:updatePrefs.mode||'ask'});
        if(active)setUpdateSaveState('saved');
      }catch{
        if(active)setUpdateSaveState('error');
      }
    },350);
    return()=>{active=false;window.clearTimeout(timer)};
  },[updatePrefs.enabled,updatePrefs.mode,updatePrefsReady]);
  useEffect(()=>{
    if(!networkSavedRef.current)return;
    const config={client_port:Number(network.client_port),api_port:Number(network.api_port),lan_enabled:!!network.lan_enabled};
    if(!Number.isInteger(config.client_port)||!Number.isInteger(config.api_port)||config.client_port<1024||config.client_port>65535||config.api_port<1024||config.api_port>65535||config.client_port===config.api_port)return;
    const snapshot=JSON.stringify(config);
    if(snapshot===networkSavedRef.current)return;
    const serial=++networkSaveSerialRef.current;
    const timer=window.setTimeout(async()=>{
      setNetworkBusy(true);
      try{
        const saved=await api.saveNetwork(config);
        if(serial!==networkSaveSerialRef.current)return;
        networkSavedRef.current=snapshot;
        setNetwork((v:any)=>({...v,...saved}));
        if(saved.restart_required){
          setNetworkMessage('Сетевые настройки сохранены. Для применения требуется перезапуск.');
          if(await askConfirm('Сетевые настройки изменены. Перезапустить GraphSieve сейчас? Текущие фоновые задачи восстановятся после запуска.')){
            await api.restartService();
            setNetworkMessage('Перезапуск службы запрошен. Страница откроется по новому адресу после запуска.');
            const target=`${window.location.protocol}//${window.location.hostname}:${saved.client_port}`;
            window.setTimeout(()=>window.location.assign(target),5000);
          }
        }else{
          setNetworkMessage('Сетевая настройка обновлена.');
        }
      }catch(error:any){
        if(serial===networkSaveSerialRef.current)setNetworkMessage(error.message||'Не удалось обновить сетевые настройки.');
      }finally{if(serial===networkSaveSerialRef.current)setNetworkBusy(false)}
    },900);
    return()=>window.clearTimeout(timer);
  },[network.client_port,network.api_port,network.lan_enabled]);
  useEffect(()=>{
    const onSettingsUpdated=(event:Event)=>{
      const detail=(event as CustomEvent<any>).detail||{};
      const keys=Array.isArray(detail.keys)?detail.keys:[];
      notify(keys.length?('Настройки обновлены: '+keys.join(', ')):'Настройка обновлена');
    };
    window.addEventListener('rosh:settings-updated',onSettingsUpdated);
    return()=>window.removeEventListener('rosh:settings-updated',onSettingsUpdated);
  },[notify]);
  useEffect(()=>{
    if(!cfgHydratedRef.current)return;
    const payload={...cfg};
    delete payload.presets;delete payload.adult_vault_password_set;delete payload.analysis_config_guard;
    if(!isOwner){
      delete payload.auto_classify_adult;delete payload.adult_classification_threshold;
      delete payload.adult_shield_enabled;delete payload.adult_password_required;
      delete payload.enable_nudenet;delete payload.nsfw_score_threshold;
      delete payload.enable_ollama_nsfw_review;delete payload.nsfw_ollama_full_check;
      delete payload.enable_reverse_geocoding;
    }
    const snapshot=JSON.stringify(payload);
    if(snapshot===cfgLastSavedRef.current)return;
    const serial=++cfgSaveSerialRef.current;
    const timer=window.setTimeout(async()=>{
      try{
        const updated=await api.saveModelConfig(payload);
        if(serial!==cfgSaveSerialRef.current)return;
        cfgLastSavedRef.current=snapshot;
        setAnalysisConfigGuard(updated.analysis_config_guard||null);
      }catch(error:any){
        if(serial===cfgSaveSerialRef.current)notify(error.message||'Не удалось обновить настройку.');
      }
    },450);
    return()=>window.clearTimeout(timer);
  },[cfg,isOwner]);
  useEffect(()=>{load();const onProgress=(event:Event)=>setDiscovery((event as CustomEvent).detail||{});const onModule=(event:Event)=>{const e=(event as CustomEvent).detail||{};if(['pytorch_cuda','rapidocr_cuda'].includes(e.module_id)&&e.type==='module.install.log')setGpuInstallLogs(v=>[...v.slice(-119),e.line]);if(['pytorch_cuda','rapidocr_cuda'].includes(e.module_id)&&e.type==='module.install.done')setGpuInstallState(e.ok?'Подготовка GPU backend завершена. Перезапусти приложение для полной активации.':'Подготовка GPU backend завершилась ошибкой; смотри лог.')};window.addEventListener('rosh:discovery-progress',onProgress);window.addEventListener('rosh:module-event',onModule);const timer=window.setInterval(()=>{api.service().then(setService).catch(()=>{});api.modelConfig().then((v:any)=>setAnalysisConfigGuard(v.analysis_config_guard||null)).catch(()=>{});api.adultStatus().then(setAdult).catch(()=>{});api.visualIndexStatus().then(setVisualIndex).catch(()=>{});api.nudenetStatus().then(setNudeIndex).catch(()=>{});api.previewOcrRebuildStatus().then(setPreviewOcrRebuild).catch(()=>{})},4000);return()=>{window.clearInterval(timer);window.removeEventListener('rosh:discovery-progress',onProgress);window.removeEventListener('rosh:module-event',onModule)}},[]);
  const rebuildPreviewsAndOcr=async()=>{if(previewOcrRebuild.running)return;try{const result=await api.startPreviewOcrRebuild();setPreviewOcrRebuild(result);notify(result.message||'Пересоздание миниатюр и OCR запущено.')}catch(e:any){notify(e.message||'Не удалось запустить обслуживание изображений')}};
  const installGpuBackends=async()=>{setGpuInstallLogs([]);setGpuInstallState('Проверяю NVIDIA и подготавливаю PyTorch CUDA…');await api.installModule('pytorch_cuda');setGpuInstallState('PyTorch проверен. Устанавливаю ONNX Runtime GPU для RapidOCR…');await api.installModule('rapidocr_cuda');setGpuInstallState('PyTorch CUDA и ONNX Runtime CUDA готовы. Перезапусти GraphSieve для загрузки CUDA provider.')};
  const prepareGpuBackends=async()=>{if(!await askConfirm('GraphSieve проверит NVIDIA, подготовит PyTorch CUDA и заменит старый CPU ONNX Runtime на onnxruntime-gpu 1.20.1. После установки потребуется перезапуск backend. Продолжить?'))return;try{await installGpuBackends()}catch(e:any){setGpuInstallState(`Ошибка подготовки GPU backend: ${e.message}`);notify(e.message)}};
  const changeComputeMode=async(mode:string)=>{if(mode!=='cpu'&&!await askConfirm('GraphSieve проверит NVIDIA, подготовит PyTorch CUDA и ONNX Runtime GPU для RapidOCR. При отсутствии совместимой CUDA OCR в режимах GPU/Balanced завершится явной ошибкой вместо тяжёлого CPU-прогона. После установки потребуется перезапуск backend. Продолжить?'))return;setCfg((v:any)=>({...v,compute_device_mode:mode}));try{const updated=await api.saveModelConfig({...cfg,compute_device_mode:mode});setCfg(updated);if(mode==='cpu'){setGpuInstallState('CPU-режим сохранён.')}else{await installGpuBackends()}}catch(e:any){setGpuInstallState(`Ошибка подготовки GPU backend: ${e.message}`);notify(e.message)}};
  const applyPreset=async(name:string)=>{setBusy(true);setMessage('');try{const updated=await api.setWorkloadPreset(name);setCfg(updated);setMessage(`Пресет «${updated.presets?.[name]?.label||name}» применён. Можешь изменить любой параметр вручную.`);api.discoveryStatus().then(setDiscovery)}catch(e:any){setMessage(e.message)}finally{setBusy(false)}};
  const firewallAction=async(action:'enable'|'disable')=>{setNetworkBusy(true);try{const result=await api.firewall(action);setNetworkMessage(result.message||'Правило брандмауэра обновлено')}catch(e:any){setNetworkMessage(e.message)}finally{setNetworkBusy(false)}};
  const contextAction=async(action:'install'|'remove')=>{setBusy(true);try{const result=action==='install'?await api.installContextMenu():await api.uninstallContextMenu();setMenu(result);setMessage(action==='install'?'Команды добавлены в контекстное меню Проводника':'Команды удалены из контекстного меню Проводника')}catch(e:any){setMessage(e.message)}finally{setBusy(false)}};
  const toggleSystemNotifications=async(enabled:boolean)=>{
    setNotificationsBusy(true);
    try{
      const saved=await api.saveSystemNotifications({enabled});
      setDesktopNotifications(saved);
      notify(enabled?'Все уведомления Windows GraphSieve включены.':'Все уведомления Windows GraphSieve выключены.');
    }catch(e:any){notify(e.message||'Не удалось сохранить настройку уведомлений')}
    finally{setNotificationsBusy(false)}
  };
  const restartServiceAction=async()=>{if(!(await askConfirm('Перезапустить GraphSieve? Все текущие фоновые задачи и очереди восстановятся после запуска.')))return;try{await api.restartService();notify('Перезапуск службы запрошен. Страница обновится автоматически.');window.setTimeout(()=>window.location.reload(),6000)}catch(e:any){notify(e.message)}};
  const stopService=async()=>{
    if(!await askConfirm('Остановить GraphSieve? Фоновый backend и веб-клиент этой копии завершатся.'))return;
    setBusy(true);setServiceStopError('');setServiceStopping(true);
    try{const result=await api.stopService();setService((v:any)=>({...v,stopping:true,running:true}));setMessage(result.message||'Команда остановки принята.');let verified=false,offline=0;
      for(let i=0;i<24;i++){await new Promise(r=>window.setTimeout(r,650));try{const state=await api.service();setService(state);if(!state.running&&!state.manager_alive&&!state.backend_alive&&!state.frontend_alive){verified=true;break}offline=0}catch{try{const response=await fetch(window.location.origin+'/?rosh-health='+Date.now(),{method:'GET',cache:'no-store',credentials:'omit'});offline=response.ok?0:offline+1}catch{offline++}if(offline>=3){verified=true;break}}}
      if(verified){setService((v:any)=>({...v,running:false,manager_alive:false,backend_alive:false,frontend_alive:false,stopping:false}));setMessage('GraphSieve остановлена. Для запуска снова открой ЗАПУСТИТЬ.bat.')}else{setServiceStopError('Остановка не подтверждена. Проверь .runtime\\service\\service.log и backend.log.');setServiceStopping(false)}
    }catch(e:any){setMessage(e.message||'Не удалось отправить команду остановки');setServiceStopping(false)}finally{setBusy(false)}
  };
  const discoveryAction=async(action:'start'|'pause'|'resume'|'stop')=>{
    try{
      if(action==='start'&&!await askConfirm('Начать поиск фото и видео на всех доступных локальных дисках? Сканирование может занять много времени. Оригиналы не изменяются.'))return;
      const result=action==='start'?await api.startDiscovery():action==='pause'?await api.pauseDiscovery():action==='resume'?await api.resumeDiscovery():await api.stopDiscovery();setDiscovery(result);notify(result.message||'Состояние сканирования обновлено');
    }catch(e:any){notify(e.message)}
  };
  const queuePending=async()=>{setBusy(true);try{const r=await api.queuePendingAnalysis();notify(r.message||`В очередь добавлено: ${r.queued}`)}catch(e:any){notify(e.message)}finally{setBusy(false)}};
  const setVaultPassword=async()=>{if(!await authorizeAdultSettings())return;const first=await askInput('Новый пароль хранилища 18+ (минимум 12 символов):');if(first===null)return;if(first.length<12){notify('Нужно минимум 12 символов.');return}const second=await askInput('Повтори пароль:');if(first!==second){notify('Пароли не совпадают.');return}try{await api.setAdultPassword(first);setAdult(await api.adultStatus());setCfg((v:any)=>({...v,adult_password_required:true}));notify('Пароль хранилища установлен.')}catch(e:any){notify(e.message)}};
  const clearVaultPassword=async()=>{if(!await authorizeAdultSettings())return;if(!await askConfirm('Удалить пароль общего хранилища 18+? Парольные группы сохранят собственные пароли.'))return;try{await api.clearAdultPassword();setAdult(await api.adultStatus());setCfg((v:any)=>({...v,adult_password_required:false}));notify('Главный пароль хранилища удалён.')}catch(e:any){notify(e.message)}};
  const setVaultPin=async()=>{
    if(!isOwner)return;
    const ownerPassword=await askInput('Подтверди пароль аккаунта владельца:');
    if(ownerPassword===null)return;
    const first=await askInput('Новый PIN 18+ (4–12 цифр):');
    if(first===null)return;
    if(!/^[0-9]{4,12}$/.test(first.trim())){notify('PIN должен содержать от 4 до 12 цифр.');return}
    const second=await askInput('Повтори PIN 18+:');
    if(second===null)return;
    if(first.trim()!==second.trim()){notify('PIN-коды не совпадают.');return}
    try{await api.setAdultPin(first.trim(),ownerPassword);setAdult(await api.adultStatus());notify('PIN 18+ сохранён на сервере.')}
    catch(error:any){notify(error.message||'Не удалось сохранить PIN')}
  };

  const setHiddenVaultPin=async()=>{
    if(!isOwner)return;
    const ownerPassword=await askInput('Подтверди пароль аккаунта владельца:');
    if(ownerPassword===null)return;
    const first=await askInput('Новый PIN скрытого альбома (4–12 цифр):');
    if(first===null)return;
    if(!/^[0-9]{4,12}$/.test(first.trim())){notify('PIN должен содержать от 4 до 12 цифр.');return}
    const second=await askInput('Повтори PIN скрытого альбома:');
    if(second===null)return;
    if(first.trim()!==second.trim()){notify('PIN-коды не совпадают.');return}
    try{await api.setHiddenAlbumPin(first.trim(),ownerPassword);setHiddenVault(await api.hiddenAlbumStatus());notify('PIN скрытого альбома сохранён на сервере.')}
    catch(error:any){notify(error.message||'Не удалось установить PIN скрытого альбома')}
  };
  const saveHiddenAlbumPermissions=async()=>{
    if(!isOwner)return;
    try{await api.setHiddenAlbumPermissions(hiddenSelectedUsers);setHiddenVault(await api.hiddenAlbumStatus());notify('Доступ к скрытому альбому обновлён. Активные разблокировки отозваны.')}
    catch(error:any){notify(error.message||'Не удалось сохранить доступы')}
  };
  const roots=discovery.roots||[];const rootProgress=roots.length?Math.max(0,Math.min(100,((Number(discovery.root_index||0)-1)/roots.length)*100)):0;
  const authorizeAdultSettings=async()=>{
    if(!isOwner)return false;
    try{
      const current=await api.adultStatus();
      setAdult(current);
      if(current.settings_verified)return true;
      const credential=(current.settings_auth_mode||cfg.adult_settings_auth_mode)==='pin'
        ?await askInput('Подтверди настройки PIN-кодом 18+:')
        :await askInput('Подтверди настройки паролем аккаунта владельца:');
      if(credential===null)return false;
      await api.verifyAdultSettings(credential);
      setAdult(await api.adultStatus());
      return true;
    }catch(error:any){notify(error.message||'Не удалось подтвердить доступ к настройкам');return false}
  };
  const policy=(key:string,label:string,description:string,disabled=false)=><label className={`policy-toggle ${disabled?'is-disabled':''}`} key={key}><span><b>{label}</b><small>{description}</small></span><input type="checkbox" checked={!!cfg[key]} disabled={disabled} onChange={async e=>{if((key.startsWith('adult_')||key==='auto_classify_adult')&&!await authorizeAdultSettings())return;setCfg((v:any)=>({...v,[key]:e.target.checked}))}}/><i/></label>;
  const presetEntries=Object.entries(cfg.presets||{});
  return <div className="settings-root">
    <div className="settings-tabs" role="tablist" aria-label="Разделы настроек">
      <button role="tab" aria-selected={settingsTab==='general'} className={settingsTab==='general'?'active':''} onClick={()=>goSettings('/settings/general/processing')}><SlidersHorizontal size={15}/> Основные</button>
      <button role="tab" aria-selected={settingsTab==='appearance'} className={settingsTab==='appearance'?'active':''} onClick={()=>goSettings('/settings/appearance')}><Eye size={15}/> Внешний вид и бэкапы</button>
      <button role="tab" aria-selected={settingsTab==='modules'} className={settingsTab==='modules'?'active':''} onClick={()=>goSettings('/settings/plugins')}><Database size={15}/> Плагины и модули</button>
      <button role="tab" aria-selected={settingsTab==='logs'} className={settingsTab==='logs'?'active':''} onClick={()=>goSettings('/settings/logs')}><Activity size={15}/> Журнал событий</button>
      <button role="tab" aria-selected={settingsTab==='faces'} className={settingsTab==='faces'?'active':''} onClick={()=>goSettings('/settings/faces')}><ScanFace size={15}/> Распознавание лиц</button>
      <button role="tab" aria-selected={settingsTab==='mcp'} className={settingsTab==='mcp'?'active':''} onClick={()=>goSettings('/settings/mcp')}><Shield size={15}/> MCP</button>
    </div>
    {settingsTab==='appearance'&&<AppearanceBackupSettings notify={notify}/>}
    {settingsTab==='modules'&&<ModulesSettings notify={notify} currentUser={currentUser}/>}
    {settingsTab==='logs'&&<SystemLogsSettings/>}
    {settingsTab==='mcp'&&<MCPSettingsPage notify={notify}/>}
    {settingsTab==='faces'&&<FaceRecognitionSettingsPage notify={notify} currentUser={currentUser}/>}
    {settingsTab==='general'&&<>
    <div className="settings-subtabs" role="tablist"><button className={settingsSubTab==='processing'?'active':''} onClick={()=>goSettings('/settings/general/processing')}>Обработка и сканирование</button><button className={settingsSubTab==='databases'?'active':''} onClick={()=>goSettings('/settings/general/databases')}>Базы данных и поиск</button><button className={settingsSubTab==='analytics'?'active':''} onClick={()=>goSettings('/settings/general/analytics')}>Аналитика</button><button className={settingsSubTab==='privacy'?'active':''} onClick={()=>goSettings('/settings/general/privacy')}>Приватность и 18+</button><button className={settingsSubTab==='server'?'active':''} onClick={()=>goSettings('/settings/server')}>Сервер и обслуживание</button></div>
    {analysisConfigGuard?.pending&&<div className="hint-box" role="status"><span>Настройки анализа сохранены и ждут безопасной границы. Текущая операция не прерывается. {analysisConfigGuard.current_stage?`Сейчас выполняется: ${analysisConfigGuard.current_stage}. `:''}{analysisConfigGuard.affected_stages?.length?`Затронутые этапы: ${analysisConfigGuard.affected_stages.join(', ')}.`:''}</span></div>}
    {settingsSubTab==='analytics'&&<AnalyticsSettings notify={notify} currentUser={currentUser} askConfirm={askConfirm}/>}
    {settingsSubTab==='databases'&&(currentUser?.role==='owner'||currentUser?.role==='admin')&&<DatabasePerformanceSettings notify={notify}/>}
    {settingsSubTab==='databases'&&currentUser?.role!=='owner'&&currentUser?.role!=='admin'&&<div className="hint-box"><span>Управление базами данных доступно владельцу или администратору системы.</span></div>}
    {settingsSubTab==='processing'&&<>
    <div className="settings-list"><div className="settings-card"><div><b>Локальная обработка</b><p>Файлы, индексы и AI-анализ остаются на этом ПК.</p></div><span className="badge completed">Local first</span></div><div className="settings-card"><div><b>Оригиналы файлов</b><p>GraphSieve не перемещает и не удаляет исходные файлы.</p></div><span className="badge completed">Только чтение</span></div><div className="settings-card"><div><b>Папка данных системы</b><p>{info?.data_dir||'Загружаю…'}</p></div><code>SQLite · thumbnails · cache</code></div><div className="settings-card"><div><b>Ресурсы компьютера</b><p>CPU: {info?.hardware?.cpu_percent==null?'—':`${info.hardware.cpu_percent}%`} · RAM: {info?.hardware?.ram_percent==null?'—':`${info.hardware.ram_percent}% (${formatBytes(info.hardware.ram_available)} свободно)`}</p></div><code>{info?.hardware?.gpu?`${info.hardware.gpu.name} · GPU ${info.hardware.gpu.utilization_percent}% · ${info.hardware.gpu.memory_used_mb}/${info.hardware.gpu.memory_total_mb} MB`:'GPU: нет данных / nvidia-smi недоступен'}</code></div></div>

    <div className="section-row"><div><h3>Профиль работы системы</h3><p>Пресет задаёт набор параметров. После применения можно отдельно изменить каждую функцию.</p></div></div>
    <div className="preset-grid">{presetEntries.map(([key,value]:any)=><button type="button" className={`preset-card ${cfg.workload_preset===key?'active':''}`} key={key} onClick={()=>applyPreset(key)} disabled={busy}><span className="preset-icon">{key==='server_full'?<Zap/>:key==='balanced'?<SlidersHorizontal/>:key==='quiet'?<Activity/>:key==='media_server'?<Server/>:<Square/>}</span><b>{value.label}</b><small>{value.description}</small><em>{cfg.workload_preset===key?'Текущий профиль':'Применить профиль'}</em></button>)}</div>

    <div className="section-row"><div><h3>Обнаружение и постоянное наблюдение</h3><p>Разделяет лёгкое отслеживание изменений и полный обход дисков.</p></div></div>
    <div className="policy-grid">
      {policy('monitor_folders','Следить за подключёнными папками','OS watcher замечает создание, изменение, переименование и удаление файлов. Нагрузка обычно низкая.')}
      {policy('auto_discover_folders','Автоматически подключать новые папки','При появлении новой папки внутри отслеживаемого каталога создать источник и проиндексировать его содержимое.',!cfg.monitor_folders)}
      {policy('auto_ai_analysis','Автоматически запускать AI-анализ','Для новых и изменённых файлов создавать задачи Vision, OCR, embeddings и Whisper. Очередь последовательная.')}
      {policy('auto_create_groups','Автоматически создавать группы','ИИ предлагает устойчивые тематические группы, а система создаёт папочные коллекции. Есть ограничение числа автоматически созданных групп.')}
      {policy('auto_fill_groups','Автоматически наполнять группы','Подходящие файлы добавляются в уже существующие и автоматически созданные группы. Может включать семантический подбор.')}
      {policy('block_analysis_on_stage_errors','Блокировать анализ при ошибках этапа','После трёх попыток остановить переход к следующим этапам, пока сбойные файлы не будут исправлены или перезапущены.')}
      {policy('low_resource_mode','Щадящий режим ресурсов','Пауза между задачами, увеличенные задержки сканера и последовательная обработка без параллельной нагрузки на GPU.')}
      {policy('full_scan_include_removable','Включать съёмные диски в полный поиск','USB-диски и другие локальные съёмные носители будут включены в обход, если Windows сообщает, что они доступны.')}
    </div>
    <div className="tuning-grid"><label className="model-config"><span>Задержка при обходе дисков: {cfg.discovery_throttle_ms??20} мс</span><small>Выше значение — меньше фоновой нагрузки, но сканирование дольше.</small><input className="range-control" type="range" min="0" max="1000" step="10" value={cfg.discovery_throttle_ms??20} style={{'--range-progress':`${Number(cfg.discovery_throttle_ms||0)/10}%`} as any} onChange={e=>setCfg((v:any)=>({...v,discovery_throttle_ms:Number(e.target.value)}))}/></label><label className="model-config"><span>Задержка после изменения файла: {Number(cfg.monitor_debounce_seconds??2).toFixed(1)} сек.</span><small>Система ждёт, пока копирование файла завершится, и не реагирует на каждую запись отдельно.</small><input className="range-control" type="range" min="0.5" max="10" step="0.5" value={cfg.monitor_debounce_seconds??2} style={{'--range-progress':`${((Number(cfg.monitor_debounce_seconds??2)-.5)/9.5)*100}%`} as any} onChange={e=>setCfg((v:any)=>({...v,monitor_debounce_seconds:Number(e.target.value)}))}/></label></div>
    <div className="section-row"><div><h3>Расширенная обработка медиа</h3><p>Необязательные детекторы и адаптивное управление ресурсами. Тяжёлые модели не скачиваются автоматически.</p></div></div>
    <div className="policy-grid">
      {policy('enable_scene_detection','PySceneDetect для видео','Определять границы сцен и анализировать репрезентативные кадры вместо равномерного просмотра всего видео.')}
      {policy('enable_perceptual_hash','Перцептивные хеши фотографий','Находить визуально похожие изображения, даже если они пережаты или изменены по размеру.')}
      {policy('enable_nudenet','Дополнительный NudeNet detector','Проверять отдельные кадры и изображения локальным детектором. Результат является сигналом для классификации, а не безошибочным вердиктом.',!isOwner)}
      {policy('enable_siglip','Мультимодальный SigLIP','Создавать отдельные визуальные эмбеддинги для поиска по смыслу изображения. Требует PyTorch, Transformers, SentencePiece и Protobuf.')}
      {policy('pause_heavy_on_pressure','Приостанавливать тяжёлые задачи при высокой нагрузке','Планировщик учитывает CPU, RAM и свободную память NVIDIA GPU.')}
    </div>
    <div className="panel compute-mode-panel" style={{padding:18,marginTop:14}}>
      <div className="compute-panel-heading"><div className="compute-heading-icon"><Cpu size={19}/></div><div><b>Распределение вычислений</b><p>Выбери, где выполнять совместимые AI- и визуальные задачи. Хеширование SHA-256/XXH3 остаётся на CPU.</p></div></div>
      <div className="compute-mode-control"><label htmlFor="compute-device-mode">Устройство вычислений</label><select id="compute-device-mode" value={cfg.compute_device_mode||'auto'} onChange={e=>changeComputeMode(e.target.value)}>
        <option value="auto">Авто — по доступности и нагрузке</option><option value="gpu">GPU — предпочитать видеокарту</option><option value="cpu">CPU — только процессор</option><option value="balanced">Сбалансированно — учитывать свободные ресурсы</option>
      </select></div>
      {cfg.compute_device_mode!=='cpu'&&<div style={{marginTop:10,display:'flex',justifyContent:'flex-end'}}><button className="subtle-btn" type="button" onClick={prepareGpuBackends}><Cpu size={15}/> Проверить / установить GPU backend для OCR</button></div>}
      <div className="compute-mode-control" style={{marginTop:14}}><label htmlFor="ocr-performance-profile">Профиль OCR</label><select id="ocr-performance-profile" value={cfg.ocr_profile||'auto'} onChange={e=>setCfg((v:any)=>({...v,ocr_profile:e.target.value}))}>
        <option value="auto">Авто — от профиля обработки</option><option value="fast">Быстрый — 1280 px, без повторных проходов</option><option value="balanced">Сбалансированный — документы до 3072 px, восстановление только при низкой уверенности</option><option value="maximum">Максимальный — до 4096 px, расширенная обработка и Tesseract fallback</option>
      </select><small className="muted-copy">Каждый файл сначала проходит детекцию текста на уменьшенной копии. Высокое разрешение загружается только для изображений, похожих на документы.</small></div>
      <div className="compute-mode-notes"><div><b>Авто</b><span>Сам выбирает доступное устройство.</span></div><div><b>GPU</b><span>Строгий режим: несовместимые AI-задачи не должны незаметно переходить на CPU.</span></div><div><b>Сбалансированно</b><span>Использует CUDAExecutionProvider для RapidOCR и CUDA PyTorch; при нехватке VRAM/отсутствии CUDA OCR выдаёт явную ошибку вместо скрытого CPU-прогона.</span></div></div>
      <div className="compute-info"><Shield size={16}/><span>RapidOCR использует onnxruntime-gpu и CUDAExecutionProvider (device_id=0); ORT ограничен 2 intra-op / 1 inter-op потоками. CUDA/cuDNN DLL загружаются из CUDA PyTorch runtime. В режимах «GPU» и «Сбалансированно» отсутствие активного CUDA provider или нехватка VRAM останавливает OCR с понятной ошибкой. «Авто» может перейти на ограниченный CPU.</span></div>
      {(gpuInstallState||gpuInstallLogs.length>0)&&<section className={`gpu-install-card ${gpuInstallState.startsWith('Ошибка')?'has-error':''}`}>
        <div className="gpu-install-head"><div className="gpu-install-icon"><Cpu size={18}/></div><div className="gpu-install-title"><b>Состояние GPU-режима</b><small>{gpuInstallState}</small></div><span className={`gpu-install-state ${gpuInstallState.startsWith('Ошибка')?'error':gpuInstallState.includes('сохранён')?'success':'pending'}`}>{gpuInstallState.startsWith('Ошибка')?'Ошибка':'Статус'}</span></div>
        {gpuInstallLogs.length>0&&<pre className="module-install-log">{gpuInstallLogs.join('\n')}</pre>}
      </section>}
    </div>
    <div className="tuning-grid"><label className="model-config"><span>Порог NudeNet: {Number(cfg.nudenet_threshold??.78).toFixed(2)}</span><input className="range-control" type="range" min="0.5" max="0.99" step="0.01" value={cfg.nudenet_threshold??.78} style={{'--range-progress':`${((Number(cfg.nudenet_threshold??.78)-.5)/.49)*100}%`} as any} onChange={e=>setCfg((v:any)=>({...v,nudenet_threshold:Number(e.target.value)}))}/></label><label className="model-config"><span>Порог смены сцены: {cfg.scene_detection_threshold??27}</span><input className="range-control" type="range" min="5" max="80" step="1" value={cfg.scene_detection_threshold??27} style={{'--range-progress':`${((Number(cfg.scene_detection_threshold??27)-5)/75)*100}%`} as any} onChange={e=>setCfg((v:any)=>({...v,scene_detection_threshold:Number(e.target.value)}))}/></label><label className="model-config"><span>Порог CPU: {cfg.resource_cpu_limit??88}%</span><small>При достижении этого уровня тяжёлые задачи ставятся на паузу.</small><input className="range-control" type="range" min="40" max="99" value={cfg.resource_cpu_limit??88} style={{'--range-progress':`${((Number(cfg.resource_cpu_limit??88)-40)/59)*100}%`} as any} onChange={e=>setCfg((v:any)=>({...v,resource_cpu_limit:Number(e.target.value)}))}/></label><label className="model-config"><span>Порог RAM: {cfg.resource_memory_limit??92}%</span><small>Пауза при нехватке оперативной памяти.</small><input className="range-control" type="range" min="50" max="99" value={cfg.resource_memory_limit??92} style={{'--range-progress':`${((Number(cfg.resource_memory_limit??92)-50)/49)*100}%`} as any} onChange={e=>setCfg((v:any)=>({...v,resource_memory_limit:Number(e.target.value)}))}/></label><label className="model-config"><span>Свободная VRAM для запуска: {cfg.resource_gpu_free_mb??700} МБ</span><small>Если свободной видеопамяти меньше, Worker ждёт.</small><input className="range-control" type="range" min="256" max="4000" step="128" value={cfg.resource_gpu_free_mb??700} style={{'--range-progress':`${((Number(cfg.resource_gpu_free_mb??700)-256)/3744)*100}%`} as any} onChange={e=>setCfg((v:any)=>({...v,resource_gpu_free_mb:Number(e.target.value)}))}/></label></div>
    <div className="hint-box"><Shield size={16}/><span>Для NudeNet установи дополнительные зависимости из backend/requirements-advanced.txt. Для SigLIP установи модуль «SigLIP» в разделе «Модули»: он проверит и установит Transformers, SentencePiece и Protobuf. Совместимая CUDA-сборка PyTorch устанавливается отдельно модулем «PyTorch GPU». SentencePiece и Protobuf также включены в backend/requirements.txt. Перцептивные хеши и PySceneDetect устанавливаются вместе с основными зависимостями.</span></div>
    <div className="panel" style={{padding:18,marginTop:12}}><div className="panel-title"><div><b>Визуальный индекс SigLIP</b><p>Отдельная очередь эмбеддингов изображений, не запускающая повторно Whisper или Ollama Vision.</p></div><span className={`badge ${visualIndex?.running?'completed':'queued'}`}>{visualIndex?.running?'Worker активен':'Ожидание'}</span></div><div className="stats-grid compact-stats"><Stat label="Ожидают" value={visualIndex?.counts?.pending??0} sub="Визуальные эмбеддинги" icon={Images}/><Stat label="В работе" value={visualIndex?.counts?.processing??0} sub="SigLIP" icon={Cpu}/><Stat label="Готово" value={visualIndex?.counts?.done??0} sub="Доступны для поиска" icon={CheckCircle2} color="green"/><Stat label="Ошибки" value={visualIndex?.counts?.failed??0} sub="Нужна проверка" icon={AlertCircle} color="violet"/></div><div className="inline-actions"><button className="primary-btn" disabled={!cfg.enable_siglip||busy} onClick={async()=>{try{const r=await api.rebuildVisualIndex();notify(r.message);api.visualIndexStatus().then(setVisualIndex)}catch(e:any){notify(e.message)}}}>Построить / обновить визуальный индекс</button><button className="subtle-btn" onClick={()=>api.visualIndexStatus().then(setVisualIndex)}>Обновить статус</button></div><small>Модель: {visualIndex?.encoder?.model||cfg.siglip_model||'не загружена'} · Устройство: {visualIndex?.encoder?.device||cfg.siglip_device||'auto'}</small></div>
    <div className="panel" style={{padding:18,marginTop:12}}><div className="panel-title"><div><b>Отдельная очередь NudeNet</b><p>Проверяет уже проиндексированные фото и видео без повторного запуска Ollama Vision или Whisper. Положительные результаты скрываются как подозрительные до проверки.</p></div><span className={`badge ${nudeIndex?.running?'completed':'queued'}`}>{nudeIndex?.running?'Worker активен':'Ожидание'}</span></div><div className="stats-grid compact-stats"><Stat label="Ожидают" value={nudeIndex?.counts?.pending??0} sub="Детекция признаков" icon={Shield}/><Stat label="В работе" value={nudeIndex?.counts?.processing??0} sub="NudeNet" icon={Cpu}/><Stat label="Готово" value={nudeIndex?.counts?.done??0} sub="Проверено" icon={CheckCircle2} color="green"/><Stat label="Ошибки" value={nudeIndex?.counts?.failed??0} sub="Нужна проверка" icon={AlertCircle} color="violet"/></div><div className="inline-actions"><button className="primary-btn" disabled={!cfg.enable_nudenet||!isOwner||busy} onClick={async()=>{try{const r=await api.rebuildNudenet();notify(r.message);api.nudenetStatus().then(setNudeIndex)}catch(e:any){notify(e.message)}}}>Проверить существующие фото и видео</button><button className="subtle-btn" onClick={()=>api.nudenetStatus().then(setNudeIndex)}>Обновить статус</button></div><small>Детектор не подтверждает 18+ автоматически: он добавляет признак «подозрительное», требующий контекстной проверки.</small></div>

    <div className="settings-actions"><span className="muted">Изменения настроек сохраняются автоматически.</span><button className="subtle-btn" onClick={queuePending} disabled={busy}><Play size={14}/> Запустить AI-анализ ожидающих</button></div>

    <div className="section-row"><div><h3>Полный поиск медиа на дисках</h3><p>Найдёт изображения и видео на доступных локальных дисках, добавит их в библиотеку и при необходимости поставит в AI-очередь.</p></div></div>
    <div className="discovery-panel"><div className="discovery-top"><div><div className="discovery-kicker"><HardDrive size={15}/> ГЛОБАЛЬНОЕ СКАНИРОВАНИЕ</div><h3>{discovery.running?(discovery.paused?'Поиск приостановлен':'Идёт поиск файлов'):discovery.finished_at?'Последний поиск завершён':'Поиск ещё не запускался'}</h3><p>{discovery.message||'Проверка всех доступных дисков компьютера.'}</p></div><span className={`badge ${discovery.running?(discovery.paused?'queued':'completed'):'queued'}`}>{discovery.running?(discovery.paused?'Пауза':'Сканирует'):'Неактивно'}</span></div>
      {discovery.running&&<><div className={`discovery-progress ${roots.length<=1?'indeterminate':''}`}><i style={roots.length>1?{width:`${rootProgress}%`}:undefined}/></div><div className="discovery-current"><small>Диск {discovery.root_index||0} из {roots.length||0} · {discovery.current_root||'—'}</small><code title={discovery.current_path}>{discovery.current_path||'Подготовка…'}</code></div></>}
      <div className="discovery-stats"><div><b>{Number(discovery.files_checked||0).toLocaleString('ru-RU')}</b><small>файлов проверено</small></div><div><b>{Number(discovery.added||0).toLocaleString('ru-RU')}</b><small>добавлено</small></div><div><b>{Number(discovery.skipped||0).toLocaleString('ru-RU')}</b><small>без изменений</small></div><div><b>{Number(discovery.errors||0).toLocaleString('ru-RU')}</b><small>ошибок доступа</small></div></div>
      <div className="inline-actions discovery-actions">{!discovery.running?<button className="primary-btn" onClick={()=>discoveryAction('start')}><Play size={15}/> Искать на всех дисках</button>:<>{discovery.paused?<button className="primary-btn" onClick={()=>discoveryAction('resume')}><Play size={15}/> Продолжить</button>:<button className="subtle-btn" onClick={()=>discoveryAction('pause')}><Pause size={15}/> Пауза</button>}<button className="subtle-btn danger-btn" onClick={()=>discoveryAction('stop')}><Square size={14}/> Остановить поиск</button></>}<button className="subtle-btn" onClick={()=>api.discoveryStatus().then(setDiscovery)}><RefreshCw size={14}/> Обновить</button></div>
      <div className="discovery-note"><AlertCircle size={15}/> Полный поиск выполняет обход файловой системы с ограничением скорости. Включённый AI-анализ добавляет тяжёлые задачи в последовательную очередь. Оригиналы не перемещаются и не изменяются.</div>
    </div>

    </>}
    {settingsSubTab==='privacy'&&<>
    <div className="section-row"><div><h3>Защита 18+ и приватные группы</h3><p>Скрытие действует на галерею, поиск, календарь, граф, превью и прямые ссылки на оригиналы.</p></div></div>
    <div className="adult-security-panel"><div className="adult-security-head"><div className="adult-icon"><Shield size={20}/></div><div><b>Хранилище 18+</b><small>{adult?.unlocked?'В этой сессии временно разблокировано':'Контент закрыт для этой сессии'}</small></div><span className={`badge ${adult?.unlocked?'completed':'queued'}`}>{adult?.unlocked?'Открыто':'Защищено'}</span></div>
      {isOwner&&<div className="adult-vault-row"><div><b>{adult?.pin_set?'PIN-код 18+ установлен':'PIN-код 18+ не установлен'}</b><small>PIN хранится только в виде Argon2-хеша на сервере. Для изменения требуется пароль владельца.</small></div><button className="subtle-btn" onClick={setVaultPin}>{adult?.pin_set?'Изменить PIN':'Установить PIN'}</button></div>}
      {isOwner&&<label className="model-config adult-threshold"><span>Чем подтверждать изменение настроек 18+</span><select value={cfg.adult_settings_auth_mode||'owner_password'} onChange={async e=>{if(!await authorizeAdultSettings())return;setCfg((v:any)=>({...v,adult_settings_auth_mode:e.target.value}))}}><option value="owner_password">Паролем аккаунта владельца</option><option value="pin" disabled={!adult?.pin_set}>PIN-кодом 18+</option></select><small>Подтверждение действует 10 минут на сервере для текущей авторизованной сессии. После истечения потребуется повторная проверка.</small></label>}
      {isOwner&&<label className="model-config adult-threshold"><span>Как запрашивать подтверждение 18+</span><select value={cfg.adult_unlock_mode||'session'} onChange={async e=>{if(!await authorizeAdultSettings())return;setCfg((v:any)=>({...v,adult_unlock_mode:e.target.value}))}}><option value="session">Один раз на сессию — действует выбранное время</option><option value="per_media" disabled={!adult?.pin_set}>Для каждого медиа отдельно — сначала установи PIN</option></select><small>При режиме на сессию подтверждение снимается на заданное время. При индивидуальном режиме каждый оригинал открывается отдельным PIN/паролем и остаётся доступен только в текущей сессии.</small></label>}
      {isOwner&&(cfg.adult_unlock_mode||'session')==='session'&&<label className="model-config adult-threshold"><span>Время разблокировки: {Number(cfg.adult_unlock_minutes||20)} мин.</span><input className="range-control" type="range" min="1" max="240" step="1" value={cfg.adult_unlock_minutes||20} style={{'--range-progress':`${((Number(cfg.adult_unlock_minutes||20)-1)/239)*100}%`} as any} onChange={async e=>{if(!await authorizeAdultSettings())return;setCfg((v:any)=>({...v,adult_unlock_minutes:Number(e.target.value)}))}}/></label>}
      {isOwner&&<label className="model-config adult-threshold"><span>Где показывать материалы 18+</span><select value={cfg.adult_visibility_mode||'show'} onChange={async e=>{if(!await authorizeAdultSettings())return;setCfg((v:any)=>({...v,adult_visibility_mode:e.target.value}))}}><option value="show">Обычный режим — показывать с защитной плашкой</option><option value="hidden_only">Только в разделе «Скрытое»</option><option value="hide_everywhere">Полностью скрывать во всей системе, включая поиск и AI-ответы</option></select><small>Режим применяется сервером ко всем выдачам: галерее, хронологии, группам, поиску, карте и контексту умного чата.</small></label>}
      <div className="policy-grid">{policy('adult_shield_enabled','Защищать контент 18+','Когда включено, сервер возвращает единый защищённый placeholder до подтверждения доступа.',!isOwner)}{policy('auto_classify_adult','Автоматически находить 18+ при AI-анализе','Подозрительные совпадения скрываются до ручной проверки. Папки с явными маркерами 18+ закрываются независимо от AI.',!isOwner)}</div>
      {isOwner&&<label className="model-config adult-threshold"><span>Порог уверенности AI для подтверждения 18+: {Number(cfg.adult_classification_threshold??.86).toFixed(2)}</span><small>Ниже порога материал всё равно попадёт в «подозрительное» и останется скрытым до проверки.</small><input className="range-control" type="range" min="0.5" max="0.999" step="0.01" value={cfg.adult_classification_threshold??.86} style={{'--range-progress':`${((Number(cfg.adult_classification_threshold??.86)-.5)/.499)*100}%`} as any} onChange={e=>setCfg((v:any)=>({...v,adult_classification_threshold:Number(e.target.value)}))}/></label>}
      {isOwner&&<label className="model-config adult-threshold"><span>Порог итогового NSFW-балла: {Number(cfg.nsfw_score_threshold??60)} / 100</span><small>Материал скрывается при достижении этого балла. По умолчанию — 60.</small><input className="range-control" type="range" min="0" max="100" step="1" value={cfg.nsfw_score_threshold??60} style={{'--range-progress':`${Number(cfg.nsfw_score_threshold??60)}%`} as any} onChange={e=>setCfg((v:any)=>({...v,nsfw_score_threshold:Number(e.target.value)}))}/></label>}
      {isOwner&&<div className="policy-grid"><label className="policy-toggle"><span><b>Ollama Vision для пограничных оценок</b><small>Перепроверять баллы NudeNet в диапазоне 20–75 и снижать ложные срабатывания.</small></span><input type="checkbox" checked={cfg.enable_ollama_nsfw_review!==false} onChange={e=>setCfg((v:any)=>({...v,enable_ollama_nsfw_review:e.target.checked}))}/><i/></label><label className="policy-toggle"><span><b>Полная проверка каждого кадра</b><small>Запускать Vision для всех кадров, включая высокие баллы NudeNet. Существенно увеличивает нагрузку.</small></span><input type="checkbox" checked={!!cfg.nsfw_ollama_full_check} onChange={e=>setCfg((v:any)=>({...v,nsfw_ollama_full_check:e.target.checked}))}/><i/></label><label className="policy-toggle"><span><b>Автоматическое определение места по GPS (Nominatim)</b><small>При включении координаты EXIF отправляются OpenStreetMap Nominatim. Результат кэшируется локально, обращения не чаще одного раза в секунду.</small></span><input type="checkbox" checked={!!cfg.enable_reverse_geocoding} onChange={e=>setCfg((v:any)=>({...v,enable_reverse_geocoding:e.target.checked}))}/><i/></label></div>}
      <div className="adult-vault-row"><div><b>{adult?.password_set?'Пароль хранилища установлен':'Пароль хранилища не установлен'}</b><small>{adult?.password_required?'Для открытия общего хранилища нужен пароль.':'Можно включить пароль отдельно от разрешений аккаунта.'}</small></div><div className="inline-actions">{adult?.password_set&&isOwner?<button className="subtle-btn danger-btn" onClick={clearVaultPassword}>Удалить пароль</button>:null}{isOwner&&<button className="subtle-btn" onClick={setVaultPassword}>{adult?.password_set?'Изменить пароль':'Установить пароль'}</button>}</div></div>
      <div className="adult-security-note"><LockKeyhole size={15}/> Одного разрешения «может смотреть 18+» недостаточно для доступа к защищённой группе. У группы также действует собственное правило: владелец/админы, выбранные аккаунты или пароль. При отзыве разрешения сессии разблокировки удаляются.</div>
      <div className="settings-actions"><span className="muted">Настройки приватности сохраняются автоматически.</span></div>
    </div>
    <div className="adult-security-panel hidden-album-settings">
      <div className="adult-security-head"><div className="adult-icon"><EyeOff size={20}/></div><div><b>Скрытый альбом</b><small>Отдельное хранилище для любых материалов — независимо от классификации 18+.</small></div><span className={`badge ${hiddenVault?.pin_set?'completed':'queued'}`}>{hiddenVault?.pin_set?'PIN установлен':'PIN не установлен'}</span></div>
      {isOwner&&<div className="adult-vault-row"><div><b>{hiddenVault?.pin_set?'Изменить PIN скрытого альбома':'Установить PIN скрытого альбома'}</b><small>PIN хешируется Argon2 на сервере. Для установки или замены требуется пароль владельца.</small></div><button className="subtle-btn" onClick={setHiddenVaultPin}>{hiddenVault?.pin_set?'Изменить PIN':'Установить PIN'}</button></div>}
      {isOwner&&<label className="model-config adult-threshold"><span>Когда автоматически блокировать скрытый альбом</span><select value={cfg.hidden_album_unlock_mode||'page'} onChange={async e=>{if(!await authorizeAdultSettings())return;setCfg((v:any)=>({...v,hidden_album_unlock_mode:e.target.value}))}}><option value="page">При выходе со страницы «Скрытый альбом»</option><option value="timed">Через заданное время</option></select><small>В режиме страницы переход в другой раздел блокирует хранилище. На сервере также действует предельный срок безопасности.</small></label>}
      {isOwner&&(cfg.hidden_album_unlock_mode||'page')==='timed'&&<label className="model-config adult-threshold"><span>Время доступа: {Number(cfg.hidden_album_unlock_minutes||20)} мин.</span><input className="range-control" type="range" min="1" max="240" step="1" value={cfg.hidden_album_unlock_minutes||20} style={{'--range-progress':`${((Number(cfg.hidden_album_unlock_minutes||20)-1)/239)*100}%`} as any} onChange={async e=>{if(!await authorizeAdultSettings())return;setCfg((v:any)=>({...v,hidden_album_unlock_minutes:Number(e.target.value)}))}}/></label>}
      {isOwner&&<div className="hidden-account-access"><div><b>Доступ других аккаунтов</b><small>Разрешённые аккаунты смогут открыть хранилище только после ввода PIN.</small></div>{(hiddenVault?.users||[]).length?(hiddenVault.users.map((item:any)=><label className="policy-toggle" key={item.id}><span><b>{item.display_name||item.username}</b><small>@{item.username}</small></span><input type="checkbox" checked={hiddenSelectedUsers.includes(Number(item.id))} onChange={e=>setHiddenSelectedUsers(v=>e.target.checked?[...v,Number(item.id)]:v.filter(id=>id!==Number(item.id)))}/><i/></label>)):<p className="muted">Нет других активных аккаунтов.</p>}<button className="subtle-btn" onClick={saveHiddenAlbumPermissions}>Сохранить доступы</button></div>}
      <div className="adult-security-note"><LockKeyhole size={15}/> Скрытый альбом защищён отдельно от 18+. Снятие защиты 18+ не открывает скрытое хранилище, а PIN скрытого альбома не даёт доступ к 18+ в обычных разделах.</div>
    </div>

    </>}
    {settingsSubTab==='server'&&<>
    <div className="section-row"><div><h3>Состояние системы</h3><p>Ресурсы и внутренние хранилища.</p></div></div>
    <div className="settings-list">
     <div className="settings-card"><div><b>Векторная база</b><p>{info?.qdrant_mode||'Проверка…'}</p></div><code>{info?.qdrant_local?'Embedded Qdrant':'Qdrant HTTP'}</code></div>
     <div className="settings-card">
      <div>
       <b>Графовая база</b>
       <p>{info?.graph?.available?(info.graph.warning?'Kuzu подключена · старый каталог сохранён':'Kuzu подключена'):'Kuzu недоступна'}</p>
       {info?.graph?.warning&&<small className="module-hint" style={{display:'block',marginTop:6,whiteSpace:'normal'}}>{info.graph.warning}</small>}
       {!info?.graph?.available&&info?.graph?.error&&<small className="service-error" style={{display:'block',marginTop:6,whiteSpace:'normal'}}>{info.graph.error}</small>}
      </div>
      <code>{info?.graph?.database_path||'Граф знаний'}</code>
     </div>
     <div className="settings-card"><div><b>Свободное место на диске данных</b><p>{info?.disk?formatBytes(info.disk.free):'—'}</p></div><code>{info?.disk?formatBytes(info.disk.total):'—'} всего</code></div>
    </div>

    {(isOwner||currentUser?.role==='admin')&&<div className="panel" style={{padding:18,marginTop:14}}>
      <div className="panel-title"><div><b>Обслуживание изображений</b><p>Пересоздать галерейные WebP-превью 512px и повторно выполнить русский/английский OCR для существующих изображений. Работает фоновыми пакетами и не загружает весь каталог в память.</p></div><span className={`badge ${previewOcrRebuild.running?'processing':previewOcrRebuild.last_error?'error':'completed'}`}>{previewOcrRebuild.running?'Выполняется':previewOcrRebuild.finished_at?'Завершено':'Ожидание'}</span></div>
      {previewOcrRebuild.running&&<div className="progress-track"><i style={{width:`${previewOcrRebuild.total?Math.min(100,100*previewOcrRebuild.processed/previewOcrRebuild.total):0}%`}}/></div>}
      <div className="inline-actions" style={{marginTop:12}}><button className="primary-btn" onClick={rebuildPreviewsAndOcr} disabled={previewOcrRebuild.running||busy}><RefreshCw size={15}/> {previewOcrRebuild.running?'Обслуживание выполняется…':'Пересоздать миниатюры и пересканировать OCR'}</button><button className="subtle-btn" onClick={()=>api.previewOcrRebuildStatus().then(setPreviewOcrRebuild)}>Обновить статус</button></div>
      <small style={{display:'block',marginTop:9}}>{previewOcrRebuild.running?`Обработано ${Number(previewOcrRebuild.processed||0).toLocaleString('ru-RU')} из ${Number(previewOcrRebuild.total||0).toLocaleString('ru-RU')} · миниатюр с ошибками: ${previewOcrRebuild.thumbnail_errors||0} · OCR с ошибками: ${previewOcrRebuild.ocr_errors||0} · пропущено OCR: ${previewOcrRebuild.ocr_skipped||0} · сейчас: ${previewOcrRebuild.current||'—'}`:previewOcrRebuild.last_error?`Ошибка: ${previewOcrRebuild.last_error}`:previewOcrRebuild.finished_at?`Готово: ${previewOcrRebuild.processed} файлов · ошибок миниатюр: ${previewOcrRebuild.thumbnail_errors||0} · ошибок OCR: ${previewOcrRebuild.ocr_errors||0} · пропущено OCR: ${previewOcrRebuild.ocr_skipped||0}`:'Поставит все изображения каталога в пакетное обслуживание. Оригиналы не изменяются.'}</small>
     </div>}

     <div className="section-row"><div><h3>Фоновая работа GraphSieve</h3><p>Управление службой приложения.</p></div></div>
     <section className="update-hub">
       <div className="update-hub-heading">
         <span className="update-hub-icon"><RefreshCw size={18}/></span>
         <div><b>Центр обновлений</b><p>Управление проверкой и установкой версий GraphSieve.</p></div>
         <div className="update-installed-pill"><small>Установлена</small><b>{updatePrefs.current_version||'—'}</b></div>
       </div>
       <div className="update-hub-grid">
         <div className="update-preferences">
           <label className="update-setting-row">
             <span><b>Проверять обновления</b><small>Проверка GitHub автоматически раз в час.</small></span>
             <span className="switch-control"><input type="checkbox" checked={!!updatePrefs.enabled} onChange={e=>setUpdatePrefs((v:any)=>({...v,enabled:e.target.checked}))} aria-label="Проверять обновления"/><span/></span>
           </label>
           <label className="update-setting-mode">
             <span><b>Режим установки</b><small>Что делать, когда найдена новая версия.</small></span>
             <select value={updatePrefs.mode||'ask'} onChange={e=>setUpdatePrefs((v:any)=>({...v,mode:e.target.value}))}>
               <option value="ask">Спрашивать перед обновлением</option>
               <option value="auto">Автоустановка через 5 минут</option>
             </select>
           </label>
           <div className={'update-save-state '+updateSaveState}>
             <i/>{updateSaveState==='saving'?'Сохраняю настройки…':updateSaveState==='saved'?'Настройки автоматически сохранены':updateSaveState==='error'?'Не удалось сохранить настройки':'Автосохранение включено'}
           </div>
           <button className="subtle-btn update-check-button" onClick={async()=>{
             setUpdateBusy(true);
             try{
               const result=await api.checkUpdatesNow();
               setUpdateCheck(result);
               setUpdatePrefs((v:any)=>({
                 ...v,
                 current_version:result.current_version||v.current_version,
                 available_update:result.available&&isUpdateVersionNewer(result.manifest,result.current_version)?result.manifest:null,
                 current_release_notes:result.available?(result.manifest?.release_notes||v.current_release_notes||''):v.current_release_notes,
               }));
               notify(result.message||'Проверка обновлений завершена.');
             }catch(e:any){notify(e.message||'Не удалось проверить обновления')}
             finally{setUpdateBusy(false)}
           }} disabled={updateBusy||!updatePrefs.enabled}>
             <RefreshCw size={14}/>{updateBusy?'Проверяю GitHub…':'Проверить сейчас'}
           </button>
           {updateCheck&&<small className="update-check-result">{updateCheck.message}</small>}
         </div>
         <div className={'update-release-card '+(isUpdateVersionNewer(updatePrefs.available_update)?'has-update':'')}>
           <div className="update-release-heading">
             <span><RefreshCw size={15}/></span>
             <div><b>{isUpdateVersionNewer(updatePrefs.available_update)?'Доступно обновление':'Последние изменения'}</b><small>{isUpdateVersionNewer(updatePrefs.available_update)?'Версия '+updatePrefs.available_update.version:'Текущая версия '+(updatePrefs.current_version||'—')}</small></div>
           </div>
           <p>{(isUpdateVersionNewer(updatePrefs.available_update)?updatePrefs.available_update?.release_notes:updatePrefs.current_release_notes)||'Для этой версии описание изменений пока не опубликовано.'}</p>
           {isUpdateVersionNewer(updatePrefs.available_update)
             ?<div className="update-release-actions"><span className="badge queued">Доступно для установки</span><button className="primary-btn" onClick={async()=>{if(!await askConfirm('Установить обновление GraphSieve? Служба временно перезапустится.'))return;startUpdate(updatePrefs.available_update)}} disabled={updateBusy}>Установить {updatePrefs.available_update.version}</button></div>
             :<span className="badge completed">Установлена актуальная версия</span>}
         </div>
       </div>
     </section>
    <div className="settings-card service-control"><div className="service-control-copy"><b>Автоматическое восстановление</b><p>Отдельный watchdog-процесс следит за диспетчером. Диспетчер дополнительно перезапускает упавший backend или frontend.</p><small>Защита от бесконечного цикла: максимум 5 перезапусков за час.</small></div><div className="inline-actions"><label className="switch-control"><input type="checkbox" checked={!!recovery.auto_restart_after_crash} onChange={e=>setRecovery((v:any)=>({...v,auto_restart_after_crash:e.target.checked}))}/><span/></label><span className="badge">{recoveryBusy?'Обновляю…':recovery.auto_restart_after_crash?'Включено':'Выключено'}</span></div></div>
    <div className="settings-card service-control"><div className="service-control-copy"><b>Служба приложения</b><p>{serviceStopping||service?.stopping?'Получена команда остановки. Закрываю backend и веб-интерфейс…':service?.orphaned?'Диспетчер не найден, но процессы ещё работают.':(service?.running||service?.manager_alive)?'Backend и React работают в фоне.':'Фоновый диспетчер не найден или приложение уже остановлено.'}</p><small>{service?.manager_pid?`PID диспетчера: ${service.manager_pid}`:'После запуска здесь появится PID службы.'}</small>{service?.error&&<small className="service-error">{service.error}</small>}</div><div className="inline-actions"><span className={`badge ${service?.orphaned?'queued':(service?.running||service?.manager_alive)&&!serviceStopping?'completed':'queued'}`}>{serviceStopping||service?.stopping?'Остановка…':service?.orphaned?'Без диспетчера':(service?.running||service?.manager_alive)?'Работает':'Не запущена'}</span><button className="subtle-btn" onClick={restartServiceAction} disabled={busy||serviceStopping}><RefreshCw size={14}/> Перезапустить</button><button className="subtle-btn danger-btn" onClick={stopService} disabled={busy||serviceStopping}><Square size={14}/> {serviceStopping?'Останавливаю…':'Остановить систему'}</button></div></div>
    {serviceStopError&&<div className="hint-box warning"><AlertCircle size={17}/><span>{serviceStopError}</span></div>}
    <div className="section-row"><div><h3>Локальная сеть и адрес сервера</h3><p>Открывай медиатеку с телефона, планшета и других компьютеров в домашней сети.</p></div></div>
    <div className="panel network-settings-card"><div className="network-header"><div className="network-icon"><Globe2 size={19}/></div><div><b>Доступ по локальной сети</b><small>Без проброса портов в интернет. Доступ защищён аккаунтами GraphSieve.</small></div><label className="switch-control"><input type="checkbox" checked={!!network.lan_enabled} onChange={e=>setNetwork({...network,lan_enabled:e.target.checked})}/><span/></label></div>
      <div className="network-fields"><label>Порт веб-клиента<input type="number" min="1024" max="65535" value={network.client_port??5173} onChange={e=>setNetwork({...network,client_port:e.target.value})}/><small>Адрес браузера и телефона.</small></label><label>Внутренний API-порт<input type="number" min="1024" max="65535" value={network.api_port??8000} onChange={e=>setNetwork({...network,api_port:e.target.value})}/><small>Backend за локальным прокси.</small></label></div>
      <div className="network-addresses"><b><Monitor size={14}/> На этом компьютере</b><code>http://127.0.0.1:{network.client_port||5173}</code></div>{network.lan_enabled&&<div className="network-addresses"><b><Smartphone size={14}/> Адреса для телефона и других устройств</b>{(network.lan_urls||[]).length?(network.lan_urls||[]).map((url:string)=><code key={url}>{url}</code>):<small>IP-адреса пока не обнаружены.</small>}</div>}
      <div className="network-warning"><LockKeyhole size={15}/><span>Не пробрасывай порты роутера в публичный интернет. Для доступа извне используй VPN и HTTPS.</span></div><div className="inline-actions network-actions"><span className="muted">Порты и доступ по LAN сохраняются автоматически; перезапуск запрашивается отдельно.</span>{network.lan_enabled&&<button className="subtle-btn" onClick={()=>firewallAction('enable')} disabled={networkBusy}>Разрешить в Windows Firewall</button>}<button className="subtle-btn danger-btn" onClick={()=>firewallAction('disable')} disabled={networkBusy}>Закрыть правило Firewall</button></div>{networkMessage&&<div className="network-result">{networkMessage}</div>}
    </div>
    <div className="section-row"><div><h3>Контекстное меню Windows</h3><p>Добавляй папки и файлы из Проводника.</p></div></div>
    <div className="settings-card service-control"><div className="service-control-copy"><b>Интеграция с Проводником</b><p>{menu?.supported===false?'Доступно только в Windows.':menu?.installed?`Установлено команд: ${menu.items} из ${menu.total}.`:'Команды ещё не добавлены.'}</p><small>Папки и файлы: фото, RAW, видео, аудио; также текущая папка.</small></div><div className="inline-actions">{menu?.installed?<span className="badge completed">Установлено</span>:<span className="badge queued">Не установлено</span>}<button className="primary-btn" onClick={()=>contextAction('install')} disabled={busy||menu?.supported===false}><Command size={14}/> Добавить</button><button className="subtle-btn danger-btn" onClick={()=>contextAction('remove')} disabled={busy||!menu?.installed}><X size={14}/> Удалить</button></div></div>
    <div className="settings-card service-control">
      <div className="service-control-copy">
        <b>Системные уведомления Windows</b>
        <p>Общий переключатель всех уведомлений GraphSieve в Windows: завершение анализа библиотеки, успешная установка обновлений и другие системные события.</p>
        <small>При выключении GraphSieve не показывает системные всплывающие уведомления. Внутренние сообщения и состояние приложения продолжают работать.</small>
      </div>
      <div className="inline-actions">
        <label className="switch-control" title="Показывать все системные уведомления GraphSieve в Windows">
          <input type="checkbox" checked={!!desktopNotifications.enabled} disabled={notificationsBusy} onChange={e=>void toggleSystemNotifications(e.target.checked)} aria-label="Все системные уведомления Windows GraphSieve"/>
          <span/>
        </label>
        <span className="badge">{notificationsBusy?'Сохраняю…':desktopNotifications.enabled?'Включено':'Выключено'}</span>
      </div>
    </div>
    {message&&<div className="hint-box"><CheckCircle2 size={17}/><span>{message}</span></div>}
    <div className="section-row"><div><h3>Параметры анализа</h3><p>OCR и другие модули запускаются во время AI-обработки. Параметры лиц вынесены в отдельную вкладку.</p></div></div>
    <div className="policy-grid">{policy('enable_ocr','OCR','Распознавать текст со скриншотов и фотографий. Нужен Tesseract.')}</div>
    <div className="settings-actions"><span className="muted">Настройки анализа сохраняются автоматически.</span><button className="subtle-btn" onClick={load}><RefreshCw size={15}/> Обновить состояние</button></div>
    <div className="hint-box"><SlidersHorizontal size={17}/><span>Каталоги добавляются отдельно. Полный поиск использует список доступных дисков; мониторинг работает только для каталогов с включённым «Следить за новыми файлами».</span></div>
    </>}
    </>}
  </div>;
}

function SystemLogsSettings(){
 const [source,setSource]=useState('all');const [level,setLevel]=useState('problems');const [items,setItems]=useState<any[]>([]);const [busy,setBusy]=useState(false);const [error,setError]=useState('');const [hasMore,setHasMore]=useState(true);const [total,setTotal]=useState(0);const loadingRef=useRef(false);const requestRef=useRef(0);
 const load=async(reset=false)=>{if((loadingRef.current&&!reset)||(!reset&&!hasMore))return;const requestId=++requestRef.current;loadingRef.current=true;setBusy(true);setError('');try{const offset=reset?0:items.length;const result=await api.systemLogs(source,level,100,offset);if(requestId!==requestRef.current)return;setItems(previous=>reset?(result.items||[]):[...previous,...(result.items||[])]);setTotal(result.total??result.count??0);setHasMore(Boolean(result.has_more));}catch(e:any){if(requestId===requestRef.current)setError(e.message||'Не удалось загрузить журнал')}finally{if(requestId===requestRef.current){loadingRef.current=false;setBusy(false)}}};
 const refreshLatest=async()=>{if(loadingRef.current)return;const requestId=++requestRef.current;loadingRef.current=true;setBusy(true);try{const result=await api.systemLogs(source,level,100,0);if(requestId!==requestRef.current)return;const latest=result.items||[];const key=(item:any)=>item.source+'\u0000'+(item.timestamp||'')+'\u0000'+item.message;const latestKeys=new Set(latest.map(key));setItems(previous=>[...latest,...previous.filter((item:any)=>!latestKeys.has(key(item)))].slice(0,500));setTotal(result.total??result.count??0);setHasMore(Boolean(result.has_more));setError('')}catch(e:any){if(requestId===requestRef.current)setError(e.message||'Не удалось обновить журнал')}finally{if(requestId===requestRef.current){loadingRef.current=false;setBusy(false)}}};
 useEffect(()=>{setItems([]);setTotal(0);setHasMore(true);void load(true);const timer=window.setInterval(()=>void refreshLatest(),5000);return()=>{window.clearInterval(timer);requestRef.current+=1;loadingRef.current=false}},[source,level]);
 const color=(value:string)=>value==='critical'||value==='crash'?'#ff6464':value==='error'?'#ff8585':value==='warning'?'#e7b45b':value==='debug'?'#8b95a8':'#79c8a4';
 return <section className="settings-log-page"><div className="section-row"><div><h3>Журнал событий GraphSieve</h3><p>По умолчанию показаны ошибки, предупреждения и важные события всех процессов. Успешные HTTP-запросы и обычные INFO Ollama скрыты.</p></div><button className="subtle-btn" onClick={()=>void load(true)} disabled={busy}><RefreshCw size={14}/> Обновить</button></div><div className="panel" style={{padding:14}}><div className="preference-grid"><label>Источник<select value={source} onChange={e=>setSource(e.target.value)}><option value="all">Все процессы</option><option value="service">Диспетчер</option><option value="backend">Backend</option><option value="frontend">Frontend</option><option value="watchdog">Watchdog</option><option value="ollama">Ollama</option><option value="explorer">Проводник Windows</option></select></label><label>Тип события<select value={level} onChange={e=>setLevel(e.target.value)}><option value="problems">Проблемы и важные события</option><option value="critical">Критические</option><option value="crash">Вылеты</option><option value="error">Ошибки</option><option value="warning">Предупреждения</option><option value="event">Системные события</option><option value="all">Все события, включая INFO и DEBUG</option><option value="info">Информация</option><option value="debug">Отладка</option></select></label></div><div className="inline-actions"><span className="badge">Показано {items.length} из {total}</span><span className="badge">{busy?'Загрузка…':'Журнал обновлён'}</span></div>{error&&<div className="hint-box warning">{error}</div>}<div onScroll={e=>{const el=e.currentTarget;if(el.scrollHeight-el.scrollTop-el.clientHeight<120&&!busy&&hasMore)void load(false)}} style={{display:'grid',gap:6,marginTop:12,maxHeight:560,overflow:'auto'}}><div style={{display:'grid',gridTemplateColumns:'160px 82px 90px minmax(0,1fr)',gap:10,padding:'6px 10px',color:'var(--muted)',fontSize:10,borderBottom:'1px solid var(--border)',minWidth:680}}><b>Время</b><b>Уровень</b><b>Источник</b><b>Сообщение</b></div>{items.map((item,i)=><div key={item.source+'-'+(item.timestamp||'no-time')+'-'+i} style={{display:'grid',gridTemplateColumns:'160px 82px 90px minmax(0,1fr)',gap:10,padding:'8px 10px',borderBottom:'1px solid var(--border)',fontSize:12,minWidth:680}}><time title={item.timestamp||'Время не указано'} style={{color:'var(--muted)',fontVariantNumeric:'tabular-nums',whiteSpace:'nowrap'}}>{item.timestamp||'—'}</time><b style={{color:color(item.level)}}>{item.level.toUpperCase()}</b><span style={{color:'var(--muted)'}}>{item.source}</span><code style={{whiteSpace:'pre-wrap',overflowWrap:'anywhere'}}>{item.message}</code></div>)}{!items.length&&!busy&&!error&&<p>Записей пока нет. Если приложение вылетает до запуска backend, смотри service.log и watchdog.log — они находятся в .runtime/service.</p>}{busy&&<p style={{textAlign:'center',color:'var(--muted)'}}>Загружаю записи…</p>}{!busy&&hasMore&&items.length>0&&<button className="subtle-btn" onClick={()=>void load(false)}>Загрузить ещё</button>}{!hasMore&&items.length>0&&<p style={{textAlign:'center',color:'var(--muted)'}}>Все записи загружены</p>}</div></div></section>;
}

function ModulesSettings({notify,currentUser}:any){
 const [data,setData]=useState<any>({modules:[],audio_engines:[],hardware:{}});const [busy,setBusy]=useState('');const [paths,setPaths]=useState<Record<string,string>>({});const [url,setUrl]=useState('http://127.0.0.1:11434');const [engine,setEngine]=useState('faster_whisper');const [installLogs,setInstallLogs]=useState<string[]>([]);const [modelCfg,setModelCfg]=useState<any>({whisper_model:'small'});const moduleSettingsSavedRef=useRef('');const moduleSettingsHydratedRef=useRef(false);const moduleSettingsSaveSerialRef=useRef(0);
 const canManageModels=currentUser?.role==='owner'||currentUser?.role==='admin';
 const [faceModels,setFaceModels]=useState<any>(null);const [faceModelsBusy,setFaceModelsBusy]=useState(false);const [faceModelsVerifyBusy,setFaceModelsVerifyBusy]=useState(false);
 const [siglipStatus,setSiglipStatus]=useState<any>(null);const [siglipCheckBusy,setSiglipCheckBusy]=useState(false);const [visualRebuildBusy,setVisualRebuildBusy]=useState(false);const [siglipIndex,setSiglipIndex]=useState<any>(null);
 const catalog=[
  {id:'ollama',title:'Ollama',kind:'service',group:'AI runtime',hint:'Локальный сервер LLM и Vision-моделей.',external_install:true},
  {id:'tesseract',title:'Tesseract OCR',kind:'binary',group:'OCR',hint:'Резервный движок извлечения текста (rus+eng).',external_install:true},
  {id:'rapidocr_cyrillic',title:'RapidOCR · Кириллица',kind:'model',group:'OCR',hint:'Основная модель распознавания русского, английского текста и цифр. Загружается локально в backend/data/models/ocr/.'},
  {id:'rawpy',title:'LibRaw / RAW photos',kind:'python',group:'RAW / Фото',hint:'Извлечение встроенных JPEG-превью из CR2/CR3/NEF/ARW/DNG и других RAW.'},
  {id:'mutagen',title:'Mutagen · Audio tags',kind:'python',group:'Аудио',hint:'ID3/Vorbis/MP4 metadata, обложки, длительность и битрейт.'},
  {id:'soundfile',title:'SoundFile',kind:'python',group:'Аудио',hint:'Опциональное чтение ограниченных аудиофрагментов без загрузки полного файла.'},
  {id:'webrtcvad',title:'WebRTC VAD',kind:'python',group:'Аудио',hint:'Быстрое обнаружение речи/вокала перед запуском Whisper.'},
  {id:'pyscenedetect',title:'PySceneDetect',kind:'python',group:'Видео',hint:'Поиск смен сцен в видеозаписях.'},
  {id:'ffmpeg',title:'FFmpeg',kind:'binary',group:'Видео',hint:'Декодирование, извлечение кадров и аудиодорожек.',external_install:true},
  {id:'ffprobe',title:'FFprobe',kind:'binary',group:'Видео',hint:'Метаданные и техническая информация о видео.'},
  {id:'faster_whisper',title:'Faster-Whisper',kind:'python',group:'Аудио',hint:'Быстрая локальная транскрибация на CTranslate2.'},
  {id:'whisperx',title:'WhisperX',kind:'python',group:'Аудио',hint:'Транскрипция, таймкоды слов и диаризация.'},
  {id:'whisper_cpp',title:'whisper.cpp',kind:'binary',group:'Аудио',hint:'Компактный нативный движок Whisper; модели GGML скачиваются отдельно.'},
  {id:'vosk',title:'Vosk',kind:'python',group:'Аудио',hint:'Лёгкое офлайн-распознавание с отдельными языковыми моделями.'},
  {id:'sherpa_onnx',title:'sherpa-onnx',kind:'python',group:'Аудио',hint:'ONNX-движок для офлайн- и потокового распознавания.'},
  {id:'kuzu',title:'Kuzu Graph DB',kind:'python',group:'Хранилища и поиск',hint:'Локальная графовая база знаний.'},
  {id:'qdrant_embedded',title:'Embedded Qdrant',kind:'python',group:'Хранилища и поиск',hint:'Локальная векторная база для семантического поиска.'},
  {id:'pytorch_cuda',title:'PyTorch · CPU / CUDA',kind:'python',group:'AI runtime',hint:'Автоматически выбирает CPU или NVIDIA CUDA: заменяет CPU wheel на CUDA при поддерживаемой видеокарте, иначе оставляет рабочую CPU-сборку.'},
  {id:'nudenet',title:'NudeNet',kind:'python',group:'Анализ медиа',hint:'Локальная классификация изображений 18+.'}
 ];
 const load=async(deep=false)=>{setBusy(deep?'scan':'');try{const [r,config]=await Promise.all([deep?api.scanModules():api.modules(),api.modelConfig()]);setData(r);setModelCfg(config);const siglipModule=(r.modules||[]).find((m:any)=>m.id==='siglip');setSiglipStatus({module:siglipModule||{},encoder:siglipModule?.siglip_status||{}});const savedLogs=Object.entries(r.installations||{}).flatMap(([id,state]:any)=>(state.logs||[]).map((line:string)=>`[${id}] ${line}`));if(savedLogs.length)setInstallLogs(savedLogs.slice(-250));const nextUrl=r.ollama_url||'http://127.0.0.1:11434';const nextEngine=r.audio_engine||'faster_whisper';const nextPaths=Object.fromEntries((r.modules||[]).map((m:any)=>[m.id,m.path||'']));setUrl(nextUrl);setEngine(nextEngine);setPaths(nextPaths);moduleSettingsSavedRef.current=JSON.stringify({paths:nextPaths,url:nextUrl,engine:nextEngine,whisper_model:config.whisper_model||'small'});moduleSettingsHydratedRef.current=true;if(!r.modules?.length)notify('Сервер вернул пустой список модулей. Проверь API и журнал сервера.')}catch(e:any){notify('Не удалось получить статусы модулей: '+e.message)}finally{setBusy('')}};
 useEffect(()=>{load(false);const onEvent=(event:any)=>{const e=event.detail||{};if(e.type==='module.install.log')setInstallLogs(v=>[...v.slice(-249),`[${e.module_id}] ${e.line}`]);if(e.type==='module.install.progress')setData((v:any)=>({...v,installations:{...(v.installations||{}),[e.module_id]:e.installation}}));if(e.type==='module.install.done'){setInstallLogs(v=>[...v.slice(-249),`[${e.module_id}] ${e.ok?'Установка завершена':'Ошибка установки'}`]);if(e.ok)load()}};window.addEventListener('rosh:module-event',onEvent);return()=>window.removeEventListener('rosh:module-event',onEvent)},[]);
 useEffect(()=>{
  if(!moduleSettingsHydratedRef.current)return;
  const next={paths,url,engine,whisper_model:modelCfg.whisper_model||'small'};
  const snapshot=JSON.stringify(next);
  if(snapshot===moduleSettingsSavedRef.current)return;
  const previous=JSON.parse(moduleSettingsSavedRef.current||'{}');
  const serial=++moduleSettingsSaveSerialRef.current;
  const timer=window.setTimeout(async()=>{
   try{
    for(const [id,path] of Object.entries(next.paths||{})){
     if((previous.paths||{})[id]===path)continue;
     const result=await api.updateModule(id,{path});
     setData(result);
    }
    if(previous.url!==next.url){const result=await api.updateModule('ollama',{url:next.url});setData(result)}
    if(previous.engine!==next.engine){const result=await api.updateModule('vosk',{audio_engine:next.engine});setData(result)}
    if(previous.whisper_model!==next.whisper_model){await api.saveModelConfig({whisper_model:next.whisper_model})}
    if(serial===moduleSettingsSaveSerialRef.current)moduleSettingsSavedRef.current=snapshot;
   }catch(error:any){
    if(serial===moduleSettingsSaveSerialRef.current)notify(error.message||'Не удалось обновить настройки модулей.');
   }
  },550);
  return()=>window.clearTimeout(timer);
 },[paths,url,engine,modelCfg.whisper_model,notify]);
 useEffect(()=>{
   let active=true;
   const refreshFaceModelRuntime=()=>api.faceModels().then((value:any)=>{if(active)setFaceModels(value)}).catch(()=>{});
   void refreshFaceModelRuntime();
   const timer=window.setInterval(refreshFaceModelRuntime,3500);
   return()=>{active=false;window.clearInterval(timer)};
  },[]);
 useEffect(()=>{
  let active=true;
  const poll=()=>api.visualIndexStatus().then((value:any)=>{if(active)setSiglipIndex(value)}).catch(()=>{});
  void poll();const timer=window.setInterval(poll,2500);
  return()=>{active=false;window.clearInterval(timer)};
 },[]);
 useEffect(()=>{
  if(busy!=='siglip'&&!siglipCheckBusy)return;
  let active=true;
  const poll=()=>api.siglipStatus().then((value:any)=>{if(active)setSiglipStatus(value)}).catch(()=>{});
  void poll();const timer=window.setInterval(poll,1200);
  return()=>{active=false;window.clearInterval(timer)};
 },[busy,siglipCheckBusy]);
 useEffect(()=>{
  if(!faceModelsBusy)return;
  let active=true;
  const refreshFaceModels=()=>api.faceModels().then((value:any)=>{if(active)setFaceModels(value)}).catch(()=>{});
  void refreshFaceModels();
  const timer=window.setInterval(refreshFaceModels,1200);
  return()=>{active=false;window.clearInterval(timer)};
 },[faceModelsBusy]);
 const discovered=data.modules||[];const modules=catalog.map(base=>({...base,...(discovered.find((m:any)=>m.id===base.id)||{}),installation:data.installations?.[base.id],id:base.id,title:base.title,group:base.group,hint:base.hint,installed:!!discovered.find((m:any)=>m.id===base.id)?.installed,managed:discovered.find((m:any)=>m.id===base.id)?.managed??base.kind==='python',removable:discovered.find((m:any)=>m.id===base.id)?.removable??base.kind==='python'}));
 const update=async(id:string,payload:any)=>{setBusy(id);try{const r=await api.updateModule(id,payload);setData(r);notify('Настройки модуля сохранены')}catch(e:any){notify(e.message)}finally{setBusy('')}};
 const install=async(id:string)=>{if(!await askConfirm(id==='siglip'?'Установить зависимости и скачать мультиязычную модель SigLIP 2 (вес checkpoint около 1,6 ГБ в F32)? Для инференса на CUDA используется FP16.':'Установить модуль в локальное окружение GraphSieve? Python-зависимости попадут в backend/.venv, whisper.cpp — в .runtime/tools. Для системных приложений установщик может использовать winget.'))return;setBusy(id);setInstallLogs(v=>[...v,`[${id}] Запрос установки отправлен…`]);try{await api.installModule(id);await load();if(id==='siglip'&&(modelCfg.enable_siglip??true)){try{const queued=await api.rebuildVisualIndex();notify(`SigLIP 2 установлен. ${queued.message||'Индексация существующей библиотеки поставлена в очередь.'}`)}catch(e:any){notify('Модель установлена, но визуальный backfill не запустился: '+e.message)}}else notify('Установка завершена. Подробный вывод — в журнале ниже.')}catch(e:any){notify(e.message)}finally{setBusy('')}};
 const remove=async(id:string)=>{if(!await askConfirm('Удалить управляемый модуль? Это может повлиять на другие функции, использующие эту зависимость.'))return;setBusy(id);try{setData(await api.uninstallModule(id));notify('Модуль удалён')}catch(e:any){notify(e.message)}finally{setBusy('')}};
 const checkSiglip=async()=>{setSiglipCheckBusy(true);try{const encoder=await api.checkSiglip();setSiglipStatus((v:any)=>({...v,encoder}));notify(encoder.ok?`SigLIP 2 готов: ${encoder.device==='cuda'?(encoder.gpu_name||'CUDA'):'CPU'} · ${encoder.embedding_dimensions} измерений`:`Проверка SigLIP не пройдена: ${encoder.error||'неизвестная ошибка'}`)}catch(e:any){notify(e.message)}finally{setSiglipCheckBusy(false);void load(false)}};
 const setSiglipEnabled=async(enabled:boolean)=>{setBusy('siglip-toggle');try{await api.saveModelConfig({enable_siglip:enabled});const result=await api.updateModule('siglip',{enabled});setData(result);setModelCfg((v:any)=>({...v,enable_siglip:enabled}));await load(false);if(enabled&&siglipStatus?.encoder?.model_cached){try{const queued=await api.rebuildVisualIndex();notify(queued.message||'Визуальная индексация поставлена в очередь.')}catch(e:any){notify('SigLIP включён, но backfill не запустился: '+e.message)}}else notify(enabled?'SigLIP включён.':'SigLIP отключён.')}catch(e:any){notify(e.message)}finally{setBusy('')}};
 const rebuildSiglipIndex=async()=>{setVisualRebuildBusy(true);try{const result=await api.rebuildVisualIndex();notify(result.message||'Визуальная индексация запущена.')}catch(e:any){notify(e.message)}finally{setVisualRebuildBusy(false)}};
 const applyAuto=async()=>{const r=data.hardware?.recommendations||{};setBusy('auto');try{await api.saveModelConfig({vision_model:r.vision,text_model:r.text,siglip_device:r.siglip_device,whisper_model:r.whisper});setModelCfg(await api.modelConfig());notify(`Автоподбор применён: Vision ${r.vision}, Whisper ${r.whisper}`)}catch(e:any){notify(e.message)}finally{setBusy('')}};
 const downloadFaceModels=async()=>{
  if(!canManageModels)return;
  setFaceModelsBusy(true);
  try{
   const result=await api.downloadFaceModels();
   setFaceModels(result.models||await api.faceModels());
   notify('YuNet и AdaFace IR-101 WebFace12M загружены и проверены по SHA-256.');
  }catch(e:any){
   try{setFaceModels(await api.faceModels())}catch{}
   notify(e.message||'Не удалось загрузить YuNet/AdaFace.');
  }finally{setFaceModelsBusy(false)}
 };
 const verifyFaceModels=async()=>{
  if(!canManageModels)return;
  setFaceModelsVerifyBusy(true);
  try{
   const result=await api.verifyFaceModels();
   setFaceModels(result);
   notify(result.ready?'YuNet и AdaFace: контрольные SHA-256 подтверждены.':'Проверка завершена. Отсутствующие или повреждённые веса отмечены в карточке.');
  }catch(e:any){
   notify(e.message||'Не удалось перепроверить SHA-256 моделей лиц.');
  }finally{setFaceModelsVerifyBusy(false)}
 };
 const groups=['AI runtime','OCR','RAW / Фото','Аудио','Видео','Хранилища и поиск','Анализ медиа'];
 const audioModels=['tiny','base','small','medium','large-v3','large-v3-turbo','distil-large-v3'];
 return <div className="modules-page">
  <div className="modules-intro panel"><div><div className="eyebrow">LOCAL RUNTIME MANAGER</div><h2>Модули и зависимости</h2><p>Полный каталог локальных инструментов. Проверяй установку, задавай пути, устанавливай компоненты в проект и управляй ими независимо друг от друга.</p></div><button className="primary-btn" onClick={()=>load(true)} disabled={!!busy}><RefreshCw size={15}/> {busy==='scan'?'Сканирую…':'Сканировать систему'}</button></div>
  <div className="hardware-summary panel"><div><b>Автоподбор под компьютер</b><small>CPU: {data.hardware?.cpu_count||'—'} потоков · RAM: {data.hardware?.ram_gb??'—'} ГБ · GPU: {data.hardware?.gpu||'не обнаружена'} · VRAM: {data.hardware?.vram_mb||0} МБ</small></div><button className="subtle-btn" onClick={applyAuto} disabled={!!busy}>Применить рекомендуемые модели</button></div>

  <section className="module-category module-ai-models">
   <div className="module-category-head"><h3>AI-модели</h3><span>2 компонента</span></div>
   <div className="module-grid">
    <article className="module-card panel module-runtime-card adaface-module-card">
     <div className="module-head">
      <div><b>Распознавание лиц · YuNet + AdaFace IR-101</b><small>YuNet FaceDetectorYN · PyTorch AdaFace WebFace12M · 512D</small></div>
      <span className={faceModels?.ready?'badge completed':faceModels?.download?.status==='downloading'?'badge processing':faceModels?.download?.error?'badge error':'badge'}>{faceModels?.ready?'SHA-256 подтверждён':faceModels?.download?.status==='downloading'?'Загрузка':faceModels?.download?.error?'Ошибка':'Требуется установка'}</span>
     </div>
     <p className="module-description">YuNet используется только для ранней детекции bbox, score и пяти landmarks. AdaFace запускается на этапе 8 для глубокой векторизации, глобальной кластеризации и сборки базы людей. Кропы для AdaFace строго выравниваются по пяти точкам в 112×112.</p>
     <div className="face-model-file-list">
      <div className="face-model-file">
       <div className="face-model-file-head"><b>YuNet · FaceDetectorYN</b><span className={faceModels?.models?.yunet?.installed?'badge completed':'badge'}>{faceModels?.models?.yunet?.installed?'Проверен':'Не установлен'}</span></div>
       <small>Ранние этапы · bbox, confidence score и 5 landmarks</small>
       <div className="face-model-meta"><span>Файл</span><code>{faceModels?.models?.yunet?.filename||'face_detection_yunet_2023mar.onnx'}</code></div>
       <div className="face-model-meta"><span>Размер</span><b>{Number(faceModels?.models?.yunet?.size||232589).toLocaleString('ru-RU')} байт</b></div>
       <div className="face-model-meta"><span>SHA-256</span><code className="face-model-sha">{faceModels?.models?.yunet?.sha256||'8f2383e4dd3cfbb4553ea8718107fc0423210dc964f9f4280604804ed2552fa4'}</code></div>
      </div>
      <div className="face-model-file">
       <div className="face-model-file-head"><b>AdaFace IR-101 · WebFace12M</b><span className={faceModels?.models?.adaface?.installed?'badge completed':'badge'}>{faceModels?.models?.adaface?.installed?'Проверен':'Не установлен'}</span></div>
       <small>Этап 8 · 512D embeddings · global HDBSCAN · Ollama VLM arbitration</small>
       <div className="face-model-meta"><span>Файл</span><code>{faceModels?.models?.adaface?.filename||'adaface_ir101_webface12m.safetensors'}</code></div>
       <div className="face-model-meta"><span>Размер</span><b>{faceModels?.models?.adaface?.size_label||'261 MB'} · {Number(faceModels?.models?.adaface?.expected_size||faceModels?.models?.adaface?.size||260980552).toLocaleString('ru-RU')} байт{faceModels?.models?.adaface?.actual_size?' · скачано '+Number(faceModels.models.adaface.actual_size).toLocaleString('ru-RU')+' байт':''}</b></div>
       <div className="face-model-meta"><span>SHA-256</span><code className="face-model-sha">{faceModels?.models?.adaface?.sha256||'2ea535a43877bd3de8091903935c783ce335be66a9f8917fae9a7a18ae4bbf56'}</code></div>
       <div className="face-model-meta"><span>Вход</span><b>{faceModels?.models?.adaface?.input_color_space||'RGB'} · 112×112 · 5 landmarks</b></div>
      </div>
     </div>
     <div className="face-model-runtime">
      <span>Вычислительный backend</span>
      <b>{faceModels?.active_backend?.label||'PyTorch CPU / CUDA · выбирается при первом запуске этапа 8'}</b>
      {faceModels?.active_backend?.device_name&&<small>{faceModels.active_backend.device_name}</small>}
      {faceModels?.active_backend?.error&&<small className="service-error">{faceModels.active_backend.error}</small>}
     </div>
     {faceModels?.download?.status==='downloading'&&<div className="module-runtime-progress-wrap">
      <div className="module-runtime-progress-head"><span>{faceModels.download.current_model==='yunet'?'Скачивается YuNet':faceModels.download.current_model==='AdaFace IR-101 WebFace12M'?'Скачивается AdaFace safetensors':'Загрузка face-моделей'}</span><b>{faceModels.download.progress||0}%</b></div>
      <div className="module-runtime-progress"><span style={{width:(Math.max(0,Math.min(100,Number(faceModels.download.progress)||0)))+'%'}}/></div>
      <small>{Number(faceModels.download.downloaded_bytes||0).toLocaleString('ru-RU')} / {Number(faceModels.download.total_bytes||0).toLocaleString('ru-RU')} байт</small>
     </div>}
     {faceModels?.download?.error&&<small className="service-error">{faceModels.download.error}</small>}
     <div className="module-actions">
      <button className="primary-btn" onClick={downloadFaceModels} disabled={!canManageModels||faceModelsBusy||faceModels?.download?.status==='downloading'}>{faceModelsBusy?'Загрузка моделей…':faceModels?.ready?'Загрузить повторно / проверить':'Загрузить YuNet + AdaFace · 261 MB'}</button>
      <button className="subtle-btn" onClick={verifyFaceModels} disabled={!canManageModels||faceModelsVerifyBusy||faceModelsBusy}>{faceModelsVerifyBusy?'Проверяю SHA-256…':'Перепроверить SHA-256'}</button>
     </div>
     <small className="module-hint">{canManageModels?'Скачивается только backbone safetensors (~261 MB); тренировочная голова и optimizer state не создаются и не используются. PyTorch backend выбирается через менеджер модулей GraphSieve.':'Для загрузки и проверки моделей нужны права администратора.'}</small>
    </article>
    <article className="module-card panel module-runtime-card">
     <div className="module-head">
      <div><b>Визуальный поиск · SigLIP 2</b><small>Локальная мультиязычная AI-модель</small></div>
      <span className={siglipStatus?.encoder?.ready?'badge completed':siglipStatus?.encoder?.error?'badge error':'badge'}>{siglipStatus?.encoder?.ready?'Готов':siglipStatus?.encoder?.error?'Ошибка':'Проверка не выполнена'}</span>
     </div>
     <p className="module-description">Текстовый и графический энкодер для поиска по содержимому фотографий и ключевым кадрам видео. Модель: google/siglip2-base-patch16-256.</p>
     <div className="module-runtime-copy">
      <div><strong>Статус:</strong> {(data.installations?.siglip?.status==='running'||busy==='siglip')?'Скачивание зависимостей и модели…':data.installations?.siglip?.status==='failed'?'Ошибка установки: '+(data.installations.siglip.error||'установщик завершился с ошибкой'):siglipStatus?.encoder?.error?'Ошибка проверки: '+siglipStatus.encoder.error:siglipStatus?.encoder?.ready?'Установлен и готов ('+(siglipStatus.encoder.device==='cuda'?(siglipStatus.encoder.gpu_name||'CUDA'):'CPU')+')':!siglipStatus?.module?.installed?'Не установлен':siglipStatus?.encoder?.model_cached?'Модель скачана, ожидает проверки запуска':'Зависимости установлены, модель не скачана'}</div>
      <div><strong>Устройство:</strong> {siglipStatus?.encoder?.device==='cuda'?(siglipStatus.encoder.gpu_name||'CUDA'):siglipStatus?.encoder?.device==='cpu'?'CPU':siglipStatus?.encoder?.cuda_available?'CUDA доступна, ожидает запуска':'не активировано'} · <strong>Тип:</strong> {siglipStatus?.encoder?.dtype||'ожидает запуска'}</div>
      <div><strong>Зависимости:</strong> {siglipStatus?.encoder?.missing_dependencies?.length?siglipStatus.encoder.missing_dependencies.join(', '):'torch · transformers · sentencepiece · protobuf'}</div>
      {siglipStatus?.encoder?.model_cached&&<div><strong>Checkpoint в локальном кэше:</strong><code>{siglipStatus.encoder.cache_path}</code></div>}
      {siglipIndex?.counts&&<div><strong>Визуальный индекс:</strong> готово {siglipIndex.counts.done||0} · в очереди {siglipIndex.counts.pending||0} · выполняется {siglipIndex.counts.processing||0} · ошибок {siglipIndex.counts.failed||0}{siglipIndex.current?.file_id?' · текущий файл #'+siglipIndex.current.file_id:''}</div>}
      {data.installations?.siglip?.status==='running'&&<div><strong>{data.installations.siglip.phase||'Установка'}:</strong> {Math.round(data.installations.siglip.progress||0)}%</div>}
     </div>
     <label className="check-line"><input type="checkbox" checked={modelCfg.enable_siglip??true} onChange={e=>setSiglipEnabled(e.target.checked)} disabled={!!busy||!canManageModels}/> Включить SigLIP для гибридного поиска и визуальной индексации</label>
     <div className="module-actions">
      <button className="primary-btn" onClick={()=>install('siglip')} disabled={!canManageModels||!!busy||data.installations?.siglip?.status==='running'}>{busy==='siglip'?'Скачивание…':'Установить / скачать модель'}</button>
      <button className="subtle-btn" onClick={checkSiglip} disabled={!canManageModels||siglipCheckBusy||!!busy}>{siglipCheckBusy?'Проверяю CUDA и модель…':'Проверить'}</button>
      <button className="subtle-btn" onClick={rebuildSiglipIndex} disabled={!canManageModels||visualRebuildBusy||!siglipStatus?.encoder?.model_cached||!modelCfg.enable_siglip}>{visualRebuildBusy?'Индексация…':'Достроить визуальные векторы'}</button>
     </div>
     <small className="module-hint">При доступной NVIDIA CUDA (в том числе RTX 2060) модель загружается в FP16. Проверка запускает текстовый энкодер и тестовое изображение; после установки существующая библиотека ставится в очередь backfill, новые фото и видео индексируются на этапе 6/8.</small>
    </article>
   </div>
  </section>
  {groups.map(group=><section className="module-category" key={group}><div className="module-category-head"><h3>{group}</h3><span>{modules.filter((m:any)=>m.group===group).length} компонентов</span></div><div className="module-grid">{modules.filter((m:any)=>m.group===group).map((m:any)=><article className="module-card panel" key={m.id}><div className="module-head"><div><b>{m.title}</b><small>{m.kind==='python'?'Python · backend/.venv':m.kind==='service'?'Локальный сервис':m.kind==='model'?'Локальная модель':'Внешний бинарный модуль'}</small></div><span className={`badge ${m.installed?(m.enabled===false?'queued':'completed'):'error'}`}>{m.installed?(m.enabled===false?'Отключён':'Обнаружен'):'Не установлен'}</span></div><p className="module-description">{m.hint}</p>{m.installation&&['running','failed','completed'].includes(m.installation.status)&&<div className={`module-install-state ${m.installation.status}`}><div className="section-row"><b>{m.installation.status==='running'?'Установка выполняется':m.installation.status==='completed'?'Установка завершена':'Ошибка установки'}</b><small>{Math.round(m.installation.progress||0)}%{m.installation.eta_seconds!=null&&m.installation.status==='running'?` · осталось ~${Math.ceil(m.installation.eta_seconds/60)} мин`:''}</small></div><div style={{height:6,background:'var(--border, rgba(148,163,184,.2))',borderRadius:99,overflow:'hidden'}}><div style={{height:'100%',width:`${Math.max(0,Math.min(100,m.installation.progress||0))}%`,background:'var(--accent, #e87932)',transition:'width .5s ease'}}/></div>{m.installation.error&&<small>{m.installation.error}</small>}</div>}{m.id!=='ollama'&&<label className="module-path">{m.kind==='python'?'Python-интерпретатор / окружение (для Vosk — папка языковой модели)':'Путь к установленному модулю / исполняемому файлу'}<input value={paths[m.id]||''} placeholder={m.path||'Автоопределение · можно указать свой путь'} onChange={e=>setPaths(v=>({...v,[m.id]:e.target.value}))}/></label>}<div className="module-source"><span>Источник: {m.source==='PATH'?'PATH':m.source==='common-path'?'Стандартный каталог':m.source==='custom'?'Пользовательский путь':m.source==='python'?'Python environment':m.source==='HTTP service'?'Локальный API':'не определён'}</span>{m.path&&<code title={m.path}>{m.path}</code>}</div><div className="module-actions">{m.id!=='ollama'&&<small className="module-hint">Путь сохраняется автоматически после изменения.</small>}{m.installed&&m.removable&&m.managed&&<button className="subtle-btn danger-btn" onClick={()=>remove(m.id)} disabled={!!busy}>Удалить из проекта</button>}{m.installed&&m.enabled!==false&&<button className="subtle-btn" onClick={()=>update(m.id,{enabled:false})} disabled={!!busy}>Отключить</button>}{m.installed&&m.enabled===false&&<button className="subtle-btn" onClick={()=>update(m.id,{enabled:true})} disabled={!!busy}>Включить</button>}{!m.installed&&(m.managed||m.external_install||m.id==='whisper_cpp')&&<button className="primary-btn" onClick={()=>install(m.id)} disabled={!!busy}>{busy===m.id?'Установка…':'Установить в проект'}</button>}</div><small className="module-hint">{m.install_hint||m.hint}</small></article>)}</div></section>)}
  <section className="panel module-audio"><div className="section-row"><div><h3>Распознавание аудио</h3><p>Выбери движок и размер модели отдельно. Для Faster-Whisper доступны варианты от tiny до large-v3-turbo.</p></div></div><label>Движок транскрибации<select value={engine} onChange={e=>setEngine(e.target.value)}>{(data.audio_engines||[]).map((x:any)=><option key={x.id} value={x.id} disabled={!x.available}>{x.label} {x.available?'— установлен':'— сначала установи модуль'}</option>)}</select></label><div className="audio-model-settings"><label>Модель Whisper<select value={modelCfg.whisper_model||'small'} onChange={e=>setModelCfg((v:any)=>({...v,whisper_model:e.target.value}))}>{audioModels.map(m=><option key={m} value={m}>{m}</option>)}</select><small>large-v3 — максимум качества; large-v3-turbo — быстрее при близком качестве; small/medium — меньше VRAM.</small></label></div><div className="audio-engine-list">{(data.audio_engines||[]).map((x:any)=><div key={x.id}><b>{x.label}</b><small>{x.quality}</small></div>)}</div><small className="module-hint">Аудиодвижок и модель Whisper сохраняются автоматически.</small></section>
  <section className="panel module-audio"><div className="section-row"><div><h3>Ollama и модели</h3><p>Адрес локального сервера моделей. Назначение Vision и текстовых моделей — во вкладке AI-модели.</p></div></div><label>URL Ollama<input value={url} onChange={e=>setUrl(e.target.value)} placeholder="http://127.0.0.1:11434"/></label><small className="module-hint">URL Ollama сохраняется автоматически после изменения.</small><small>Автоподбор: Vision {data.hardware?.recommendations?.vision||'—'} · текст {data.hardware?.recommendations?.text||'—'} · Whisper {data.hardware?.recommendations?.whisper||'—'}.</small></section>
  <section className="panel module-audio"><div className="section-row"><div><h3>Журнал установки в реальном времени</h3><p>Логи установщиков поступают по WebSocket, отдельно для каждого модуля.</p></div><button className="subtle-btn" onClick={()=>setInstallLogs([])}>Очистить</button></div><pre className="module-install-log">{installLogs.length?installLogs.join('\n'):'Пока нет активных установок.'}</pre></section>
  <div className="hint-box"><Shield size={16}/><span>Python-модули устанавливаются в backend/.venv, whisper.cpp — в .runtime/tools. Для Tesseract, FFmpeg и Ollama используется штатный Windows-установщик, если он доступен. Путь можно указать вручную, если приложение уже установлено.</span></div>
 </div>;
}
function ChatPage({notify}:any){const [message,setMessage]=useState('');const [history,setHistory]=useState<any[]>([]);const [busy,setBusy]=useState(false);const send=async()=>{const text=message.trim();if(!text||busy)return;setHistory(h=>[...h,{role:'user',text}]);setMessage('');setBusy(true);try{const r=await api.chat(text);setHistory(h=>[...h,{role:'assistant',text:r.answer,items:r.items||[],semantic:r.semantic_enabled}])}catch(e:any){notify(e.message);setHistory(h=>[...h,{role:'assistant',text:`Не удалось получить ответ: ${e.message}`,items:[]}])}finally{setBusy(false)}};return <div className="chat-layout"><div className="chat-intro"><div className="search-hero-icon"><MessageSquare size={22}/></div><h2>Поговори со своей медиатекой</h2><p>Ответы строятся по локально проиндексированным описаниям, OCR и транскрипциям.</p></div><div className="chat-messages">{history.length===0&&<div className="chat-empty"><b>Попробуй спросить:</b><div className="suggestions">{['Что есть про МЖД в 2023 году?','Найди видео, где говорят о поездке','Какие материалы относятся к лету?'].map(x=><button key={x} onClick={()=>setMessage(x)}>{x}</button>)}</div></div>}{history.map((m,i)=><div className={`chat-message ${m.role}`} key={i}><b>{m.role==='user'?'Ты':'GraphSieve'}</b><p>{m.text}</p>{m.items?.length>0&&<div className="chat-results">{m.items.slice(0,8).map((f:any)=><a href={f.content_url} onClick={(event:any)=>{event.preventDefault();window.dispatchEvent(new CustomEvent('rosh:open-media',{detail:{id:f.id}}))}} key={f.id}>{f.thumbnail_url?<img src={f.thumbnail_url}/>:<ImageIcon size={22}/>}<span>{f.name}</span></a>)}</div>}</div>)}{busy&&<div className="chat-message assistant"><b>GraphSieve</b><p>Ищу материалы и собираю контекст…</p></div>}</div><div className="chat-input"><textarea value={message} onChange={e=>setMessage(e.target.value)} onKeyDown={e=>{if(e.key==='Enter'&&!e.shiftKey){e.preventDefault();send()}}} placeholder="Спроси что-нибудь о фотографиях и видео…"/><button className="primary-btn" onClick={send} disabled={busy||!message.trim()}>{busy?'Думаю…':'Отправить'}</button></div></div>}


function DuplicatesPage({notify,currentUser}:any){
 const canManage=currentUser?.role==='owner'||currentUser?.role==='admin';
 const [data,setData]=useState<any>({groups:[],total_groups:0,counts:{},truncated:{}});
 const [busy,setBusy]=useState(false);
 const [mediaId,setMediaId]=useState('');
 const [visual,setVisual]=useState<any>(null);
 const [visualBusy,setVisualBusy]=useState(false);
 const [sensitivity,setSensitivity]=useState(55);
 const [modes,setModes]=useState({sha256:true,phash:false,series:false});
 const sensitivityLabel=sensitivity<34?'Строгий поиск':sensitivity<70?'Сбалансированный поиск':'Чувствительный поиск';
 const load=async(nextPage=1,nextModes=modes)=>{
  if(!Object.values(nextModes).some(Boolean)){notify('Включи хотя бы один режим поиска.');return}
  setBusy(true);
  try{setData(await api.duplicates(nextPage,{sha256:nextModes.sha256,phash:nextModes.phash,series:nextModes.series,sensitivity}))}
  catch(e:any){notify(e.message)}
  finally{setBusy(false)}
 };
 useEffect(()=>{load(1,{sha256:true,phash:false,series:false})},[]);
 const findVisual=async()=>{
  const id=Number(mediaId);
  if(!Number.isInteger(id)||id<=0){notify('Введи корректный ID фотографии из библиотеки.');return}
  setVisualBusy(true);
  try{setVisual(await api.visualDuplicates(id,sensitivity,10))}
  catch(e:any){notify(e.message);setVisual(null)}
  finally{setVisualBusy(false)}
 };
 const toggleMode=(key:'sha256'|'phash'|'series',value:boolean)=>setModes(current=>({...current,[key]:value}));
 const groupTitle=(group:any)=>group.label||(group.kind==='sha256'?'Точные дубликаты · SHA-256':group.kind==='phash'?'Похожие фото по pHash/dHash':'Серия · SigLIP + EXIF');
 return <>
  <div className="hint-box"><Copy size={17}/><span>Выбирай и комбинируй режимы. Побайтовые копии, почти одинаковые изображения и серийные кадры показываются раздельно. Файлы не удаляются автоматически.</span></div>
  <div className="section-row"><div><h3>Режимы поиска дубликатов</h3><p>Запусти один режим или несколько одновременно.</p></div></div>
  <div className="panel duplicate-mode-panel">
   <label className="duplicate-mode-option">
    <input type="checkbox" checked={modes.sha256} onChange={e=>toggleMode('sha256',e.target.checked)}/>
    <span><b>Точные дубликаты (SHA-256)</b><small>Побайтово одинаковые файлы, даже если у них разные имена.</small></span>
   </label>
   <label className="duplicate-mode-option">
    <input type="checkbox" checked={modes.phash} onChange={e=>toggleMode('phash',e.target.checked)}/>
    <span><b>Похожие фото по pHash</b><small>Пережатие, изменение размера и небольшие визуальные изменения. Используются pHash + dHash.</small></span>
   </label>
   <label className="duplicate-mode-option">
    <input type="checkbox" checked={modes.series} onChange={e=>toggleMode('series',e.target.checked)}/>
    <span><b>Серии и близкие ракурсы (SigLIP + EXIF)</b><small>Кадры в одной папке с разницей до 3 минут, подтверждённые визуальным сходством.</small></span>
   </label>
   <div className="duplicate-sensitivity">
    <div><b>Чувствительность pHash / SigLIP</b><strong>{sensitivityLabel}</strong></div>
    <input type="range" min="0" max="100" step="5" value={sensitivity} onChange={e=>setSensitivity(Number(e.target.value))} aria-label="Чувствительность поиска дубликатов"/>
    <div className="duplicate-sensitivity-labels"><span>Строго · меньше ложных срабатываний</span><span>Чувствительно · больше похожих кадров</span></div>
    <small>pHash/dHash: до {4+Math.round(sensitivity*.12)} бит среднего расстояния Хэмминга · SigLIP: от {Math.round((.94-sensitivity*.0015)*100)}% сходства.</small>
   </div>
   <div className="inline-actions"><button className="primary-btn" onClick={()=>load(1)} disabled={busy||!Object.values(modes).some(Boolean)}>{busy?'Ищу группы…':'Найти дубликаты'}</button><button className="subtle-btn" onClick={()=>load(1)} disabled={busy}>Обновить</button>{canManage&&modes.phash&&<button className="subtle-btn" onClick={async()=>{try{const r=await api.buildPerceptualHashes();notify(r.message)}catch(e:any){notify(e.message)}}}>Построить pHash + dHash для старых фото</button>}</div>
  </div>
  <div className="section-row"><div><h3>Поиск похожих по файлу из библиотеки</h3><p>Для быстрого поиска укажи ID исходной фотографии.</p></div></div>
  <div className="panel" style={{padding:18}}>
   <div className="inline-actions"><input type="number" min="1" value={mediaId} onChange={e=>setMediaId(e.target.value)} placeholder="ID фотографии"/><button className="primary-btn" onClick={findVisual} disabled={visualBusy||!mediaId}>{visualBusy?'Ищу…':'Найти похожие'}</button></div>
   {visual&&<><div className="section-row"><div><h3>Результаты для {visual.source?.name||('файла #'+mediaId)}</h3><p>{visual.matches?.length||0} ближайших кадров · кандидатов: {visual.candidate_count}</p></div></div><div className="media-grid">{(visual.matches||[]).map((match:any)=><a className="media-card search-result-card" href={match.media.content_url} onClick={(event:any)=>{event.preventDefault();window.dispatchEvent(new CustomEvent('rosh:open-media',{detail:{id:match.media.id}}))}} key={match.media.id}><div className="media-thumb">{match.media.thumbnail_url?<img src={match.media.thumbnail_url}/>:<ImageIcon/>}</div><div className="media-meta"><b>{match.media.name}</b><small>{match.media.path}</small><small><strong>{Math.round((match.similarity||0)*100)}% схожести · {match.label||'Визуально похоже'}</strong></small><small>{match.visual_similarity>0?('SigLIP '+Math.round(match.visual_similarity*100)+'%'):''}{match.face_similarity>0?(' · лицо '+Math.round(match.face_similarity*100)+'%'):''}{match.distance!=null?(' · pHash/dHash '+match.distance+'/64'):''}</small></div></a>)}</div>{!visual.matches?.length&&<p>Похожих материалов не найдено.</p>}</>}
  </div>
  <div className="section-row"><div><h3>Найденные группы</h3><p>{busy?'Обрабатываю архив…':(data.total_groups||0)+' групп · SHA-256: '+(data.counts?.sha256||0)+' · pHash: '+(data.counts?.phash||0)+' · Серии: '+(data.counts?.series||0)}</p></div><small>{data.thresholds?.siglip_cosine?('SigLIP ≥ '+Math.round(data.thresholds.siglip_cosine*100)+'%'):''}</small></div>
  {data.groups?.length?data.groups.map((group:any)=><section className="panel duplicate-group" key={group.key||group.sha256}>
   <div className="duplicate-head"><span><b>{groupTitle(group)}</b><small>{group.kind==='sha256'?'SHA-256 · '+group.sha256:(group.similarity_percent||0)+'% среднее сходство · '+(group.kind==='phash'?'pHash/dHash':'SigLIP + EXIF')}</small></span><b>{group.count} файла</b></div>
   <div className="duplicate-items">{group.items.map((f:any)=><a href={f.content_url} onClick={(event:any)=>{event.preventDefault();window.dispatchEvent(new CustomEvent('rosh:open-media',{detail:{id:f.id}}))}} key={f.id}><span className="duplicate-thumb">{f.thumbnail_url?<img src={f.thumbnail_url}/>:<ImageIcon size={20}/>}</span><span><b>{f.name}</b><small>{f.path}</small><small>{f.size?formatBytes(f.size):'—'} · ID {f.id}{f.duplicate_of?(' · копия файла #'+f.duplicate_of):''}</small></span></a>)}</div>
  </section>):<Empty icon={Copy} title={busy?'Проверяю архив…':'Группы не найдены'} desc="Включи нужные режимы и запусти поиск. Для pHash и серий требуется готовая индексация соответствующих сигналов."/>}
  {(data.truncated?.phash||data.truncated?.series)&&<div className="hint-box">Поиск ограничил объём сравнения для защиты от квадратичной нагрузки. {data.truncated.phash?'pHash: часть кандидатов пропущена. ':''}{data.truncated.series?'Серии: просмотрена ограниченная выборка архива.':''}</div>}
 </>;
}


export default function App(){return <I18nProvider><BrowserRouter><AppShell/></BrowserRouter></I18nProvider>}
