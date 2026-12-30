// SPDX-License-Identifier: GPL-3.0-only
import {useEffect,useMemo,useRef,useState,type FormEvent} from 'react';
import {createPortal} from 'react-dom';
import {BrowserRouter,useLocation,useNavigate,Routes,Route,Navigate} from 'react-router-dom';
import {AnimatePresence,motion} from 'framer-motion';
import {Activity,Archive,CalendarDays,ChevronDown,ChevronLeft,ChevronRight,Clapperboard,Command,Database,FolderPlus,GalleryHorizontal,HardDrive,Images,LayoutDashboard,Network,Pause,Play,Plus,RefreshCw,Search,Settings, Sparkles,Square,Tags,Video, X, Image as ImageIcon, FolderOpen, CheckCircle2, AlertCircle, Cpu, Zap, Menu, MessageSquare, SlidersHorizontal, MapPinned, UserRound, Clock3, Copy, LogOut, Users, Shield, Globe2, Server, LockKeyhole, Smartphone, Monitor, Eye, EyeOff, Heart} from 'lucide-react';
import {api, getAccessToken} from './lib/api';
import {I18nProvider,useI18n} from './i18n';
type DialogRequest={kind:'confirm'|'input';message:string;resolve:(value:any)=>void};
function askConfirm(message:string):Promise<boolean>{return new Promise(resolve=>window.dispatchEvent(new CustomEvent('rosh:dialog-request',{detail:{kind:'confirm',message,resolve}})));}
function askInput(message:string):Promise<string|null>{return new Promise(resolve=>window.dispatchEvent(new CustomEvent('rosh:dialog-request',{detail:{kind:'input',message,resolve}})));}

type Page='overview'|'gallery'|'hidden'|'favorites'|'catalogs'|'groups'|'search'|'calendar'|'map'|'processing'|'models'|'graph'|'settings'|'chat'|'faces'|'duplicates'|'accounts';
const PAGE_PATHS:Record<Page,string>={overview:'/overview',gallery:'/gallery',hidden:'/hidden',favorites:'/favorites',catalogs:'/catalogs',groups:'/groups',search:'/search',calendar:'/timeline',map:'/map',processing:'/processing',models:'/models',graph:'/knowledge-graph',settings:'/settings',chat:'/memory-chat',faces:'/faces',duplicates:'/duplicates',accounts:'/accounts'};
const ROUTE_ALIASES:Record<string,Page>={'/calendar':'calendar','/graph':'graph','/chat':'chat'};
const LEGACY_PATHS=Object.keys(ROUTE_ALIASES);
const pageFromPath=(pathname:string):Page=>pathname.startsWith('/settings/')?'settings':ROUTE_ALIASES[pathname]||(Object.entries(PAGE_PATHS).find(([,path])=>path===pathname)?.[0] as Page)||'overview';
const nav:{id:Page;label:string;icon:any;section:string}[]=[{id:'overview',label:'Обзор',icon:LayoutDashboard,section:'БИБЛИОТЕКА'},{id:'gallery',label:'Галерея',icon:Images,section:'БИБЛИОТЕКА'},{id:'hidden',label:'Скрытый альбом',icon:EyeOff,section:'БИБЛИОТЕКА'},{id:'favorites',label:'Избранное',icon:Heart,section:'БИБЛИОТЕКА'},{id:'duplicates',label:'Дубликаты',icon:Copy,section:'БИБЛИОТЕКА'},{id:'search',label:'Умный поиск',icon:Search,section:'БИБЛИОТЕКА'},{id:'chat',label:'AI Memory Chat',icon:MessageSquare,section:'БИБЛИОТЕКА'},{id:'calendar',label:'Хронология',icon:CalendarDays,section:'БИБЛИОТЕКА'},{id:'map',label:'Карта',icon:MapPinned,section:'БИБЛИОТЕКА'},{id:'catalogs',label:'Каталоги',icon:FolderOpen,section:'УПРАВЛЕНИЕ'},{id:'groups',label:'Группы',icon:Tags,section:'УПРАВЛЕНИЕ'},{id:'graph',label:'Граф знаний',icon:Network,section:'ИНТЕЛЛЕКТ'},{id:'faces',label:'Лица (локально)',icon:UserRound,section:'ИНТЕЛЛЕКТ'},{id:'processing',label:'Обработка',icon:Activity,section:'СИСТЕМА'},{id:'models',label:'AI-модели',icon:Sparkles,section:'СИСТЕМА'},{id:'settings',label:'Настройки',icon:Settings,section:'СИСТЕМА'},{id:'accounts',label:'Аккаунты и сессии',icon:Users,section:'ДОСТУП'}];
const activePageTitle=(page:Page)=>nav.find(item=>item.id===page)?.label||'Обзор';
function AppShell(){
  const navigate=useNavigate();
  const location=useLocation();
  const {t}=useI18n();
  const page=pageFromPath(location.pathname);
  const setPage=(next:Page)=>navigate(PAGE_PATHS[next]);
  const [data,setData]=useState<any>(null);
  const [toast,setToast]=useState('');
  const [dialog,setDialog]=useState<DialogRequest|null>(null);const [dialogValue,setDialogValue]=useState('');const [updateNotice,setUpdateNotice]=useState<any>(null);
  const [mobile,setMobile]=useState(false);
  const [workspaceOpen,setWorkspaceOpen]=useState(false);
  const [query,setQuery]=useState('');
  const [status,setStatus]=useState<any>({});
  const [refresh,setRefresh]=useState(0);
  const [user,setUser]=useState<any>(null);
  const [authReady,setAuthReady]=useState(false);
  const [setupRequired,setSetupRequired]=useState(false);
  const [quickSetup,setQuickSetup]=useState(false);const [initNotice,setInitNotice]=useState<any>(null);
  const [tokenEpoch,setTokenEpoch]=useState(0);
  const notify=(s:string)=>{setToast(s);window.setTimeout(()=>setToast(''),3200)};
  const finishDialog=(value:any)=>{dialog?.resolve(value);setDialog(null);setDialogValue('')};
  useEffect(()=>{const handler=(event:any)=>{setDialog(event.detail);setDialogValue('')};window.addEventListener('rosh:dialog-request',handler);return()=>window.removeEventListener('rosh:dialog-request',handler)},[]);
  const waitForServiceRestart=async()=>{let wentOffline=false;for(let i=0;i<360;i++){await new Promise(r=>window.setTimeout(r,500));try{const state=await api.service();if(wentOffline&&state?.running!==false){window.location.reload();return}}catch{wentOffline=true}}notify('Служба не вернулась после обновления. Проверь .runtime\\service\\service.log')};
  useEffect(()=>{const handler=(event:any)=>{const value=event.detail||null;setUpdateNotice(value)};window.addEventListener('rosh:update-event',handler);return()=>window.removeEventListener('rosh:update-event',handler)},[]);
  useEffect(()=>{let timer:number|undefined;const handler=(event:any)=>{const value=event.detail||null;if(value.state==='complete'&&value.updated_at&&Date.now()/1000-value.updated_at>12){setInitNotice(null);return}setInitNotice(value);window.clearTimeout(timer);if(value.state==='complete')timer=window.setTimeout(()=>setInitNotice(null),8000)};window.addEventListener('rosh:system-initialization',handler);return()=>{window.clearTimeout(timer);window.removeEventListener('rosh:system-initialization',handler)}},[]);
  useEffect(()=>{if(!user)return;api.updateSettings().then((value:any)=>{if(value.available_update){window.dispatchEvent(new CustomEvent('rosh:update-event',{detail:{type:value.settings?.mode==='auto'?'update.auto_scheduled':'update.available',...value.available_update}}))}}).catch(()=>{})},[user]);
  const startUpdate=async()=>{try{const result=await api.applyUpdate();setUpdateNotice({type:'update.installing',version:result.version,release_notes:result.message});notify(result.message||'Обновление запущено');void waitForServiceRestart()}catch(e:any){notify(e.message||'Не удалось запустить обновление')}};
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
    const token=getAccessToken();
    if(!token)return;
    const protocol=window.location.protocol==='https:'?'wss:':'ws:';
    const ws=new WebSocket(`${protocol}//${window.location.host}/ws/status?token=${encodeURIComponent(token)}`);
    ws.onmessage=e=>{try{setStatus(JSON.parse(e.data))}catch{}};
    ws.onclose=()=>{};
    const live=new WebSocket(`${protocol}//${window.location.host}/ws/live?token=${encodeURIComponent(token)}`);
    let refreshTimer:number|undefined;
    live.onmessage=e=>{try{const event=JSON.parse(e.data);if(event.type==='system.initialization')window.dispatchEvent(new CustomEvent('rosh:system-initialization',{detail:event}));if(event.type==='library.changed'){window.dispatchEvent(new CustomEvent('rosh:library-changed',{detail:event}));window.clearTimeout(refreshTimer);refreshTimer=window.setTimeout(()=>setRefresh(v=>v+1),2000)}if(event.type==='discovery.progress'){window.dispatchEvent(new CustomEvent('rosh:discovery-progress',{detail:event.data}))}if(event.type==='catalog.progress'){window.dispatchEvent(new CustomEvent('rosh:catalog-progress',{detail:event}))}if(event.type?.startsWith('module.install.'))window.dispatchEvent(new CustomEvent('rosh:module-event',{detail:event}));if(event.type?.startsWith('model.pull.'))window.dispatchEvent(new CustomEvent('rosh:model-pull',{detail:event}));if(event.type?.startsWith('update.'))window.dispatchEvent(new CustomEvent('rosh:update-event',{detail:event}))}catch{}};
    return()=>{window.clearTimeout(refreshTimer);ws.close();live.close()};
  },[user,tokenEpoch]);

  const visibleNav=user?.role==='viewer'?nav.filter(n=>!['catalogs','groups','processing','models','settings'].includes(n.id)):nav;
  const active=visibleNav.find(n=>n.id===page)||visibleNav[0];
  const activeLabel=t(`nav.${page}`)||active.label;
  const groups=useMemo(()=>{let a:string[]=[];visibleNav.forEach(n=>{if(!a.includes(n.section))a.push(n.section)});return a},[user?.role]);
  if(!authReady)return <div className="auth-screen"><div className="auth-card"><div className="brand-mark"><Sparkles size={22}/></div><h1>RoSH <span>Memory</span></h1><p>Проверяю защищённую сессию…</p><div className="auth-loading"/></div></div>;
  if(setupRequired&&!user)return <AuthScreen mode="setup" onAuthenticated={(u)=>{setUser(u);setSetupRequired(false);setQuickSetup(true)}}/>;
  if(!user)return <AuthScreen mode="login" onAuthenticated={setUser}/>;
  const logout=async()=>{try{await api.authLogout()}finally{clearPhotoImageCache();setUser(null);setData(null);setPage('overview')}};

  return <div className="app-shell">
    {mobile&&<button className="sidebar-backdrop" aria-label="Закрыть меню" onClick={()=>setMobile(false)}/>}
    <aside className={`sidebar ${mobile?'mobile-open':''}`}>
      <div className="brand"><div className="brand-mark"><Sparkles size={20}/></div><div><b>RoSH <span>Memory</span></b><small>PERSONAL ARCHIVE AI</small></div><button className="mobile-close icon-btn" onClick={()=>setMobile(false)}><X/></button></div>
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
    <main className="main"><header className="topbar"><button className="icon-btn menu-btn" onClick={()=>setMobile(true)}><Menu/></button><div className="breadcrumbs">GraphSieve <ChevronRight size={14}/><b>{activeLabel}</b></div><div className="top-actions"><div className="system-pill"><i/>{status.running?(status.paused?'На паузе':'Обработка активна'):'Система готова'}</div><button className="icon-btn" title="Обновить" onClick={()=>setRefresh(x=>x+1)}><RefreshCw size={17}/></button>{user.role!=='viewer'&&<button className="top-add" onClick={()=>setPage('catalogs')}><Plus size={16}/> Добавить каталог</button>}</div></header>
      <div className="page-wrap">
        <div className="page-heading"><div><div className="eyebrow">PERSONAL AI ARCHIVE <span>·</span> LOCAL FIRST</div><h1>{activeLabel}</h1><p>{pageSubtitle(page)}</p></div>{page==='overview'&&user.role!=='viewer'&&<button className="primary-btn" onClick={()=>setPage('catalogs')}><FolderPlus size={16}/> Подключить папку</button>}</div>
        <AnimatePresence mode="wait" initial={false}>
          <motion.div className="route-transition" key={location.pathname} initial={{opacity:0,y:9,filter:'blur(3px)'}} animate={{opacity:1,y:0,filter:'blur(0px)'}} exit={{opacity:0,y:-5,filter:'blur(2px)'}} transition={{duration:.2,ease:'easeOut'}}>
            <Routes location={location}>
              <Route path="/" element={<Navigate to="/overview" replace/>}/>
              <Route path="/overview" element={<Overview data={data} status={status} setPage={setPage}/>}/>
              <Route path="/gallery" element={<Gallery notify={notify} currentUser={user}/>}/><Route path="/hidden" element={<HiddenAlbum notify={notify} currentUser={user}/>}/><Route path="/favorites" element={<FavoritesAlbum notify={notify} currentUser={user}/>}/>
              <Route path="/catalogs" element={<Catalogs notify={notify} refresh={()=>setRefresh(x=>x+1)}/>}/>
              <Route path="/groups" element={<Groups notify={notify} currentUser={user}/>}/>
              <Route path="/search" element={<SearchPage query={query} setQuery={setQuery}/>}/>
              <Route path="/timeline" element={<CalendarPage currentUser={user}/>}/>
              <Route path="/map" element={<MapPage/>}/>
              <Route path="/calendar" element={<Navigate to="/timeline" replace/>}/>
              <Route path="/graph" element={<Navigate to="/knowledge-graph" replace/>}/>
              <Route path="/chat" element={<Navigate to="/memory-chat" replace/>}/>
              <Route path="/processing" element={<Processing status={status} notify={notify}/>}/>
              <Route path="/models" element={<Models/>}/>
              <Route path="/knowledge-graph" element={<Graph/>}/>
              <Route path="/memory-chat" element={<ChatPage notify={notify}/>}/>
              <Route path="/faces" element={<FacesPage notify={notify}/>}/>
              <Route path="/duplicates" element={<DuplicatesPage notify={notify} currentUser={user}/>}/>
              <Route path="/settings/*" element={<SettingsPage notify={notify} currentUser={user}/>}/>
              <Route path="/accounts" element={<AccountsPage currentUser={user} notify={notify}/>}/>
              <Route path="*" element={<Navigate to="/overview" replace/>}/>
            </Routes>
          </motion.div>
        </AnimatePresence>
      </div>
    </main>{quickSetup&&<QuickSetupWizard onClose={()=>setQuickSetup(false)} notify={notify}/>}
    {initNotice&&<div className="notification-card initialization-notice" role="status" aria-live="polite"><div className="notification-icon"><Activity size={18}/></div><div className="notification-copy"><b>{initNotice.state==='complete'?'Система готова':initNotice.title||'Инициализация системы'}</b><p>{initNotice.detail||'Запуск локальных служб…'}</p><small>{initNotice.state==='complete'?'Инициализация завершена':({starting:'Старт',configuration:'Конфигурация',configuration_warning:'Предупреждение',recovery:'Восстановление очередей',workers:'Обработчики',services:'Фоновые службы'} as any)[initNotice.phase]||'Подготовка системы'} · {initNotice.progress??0}%</small><div style={{height:4,marginTop:8,borderRadius:99,overflow:'hidden',background:'rgba(148,163,184,.2)'}}><div style={{height:'100%',width:(initNotice.progress??0)+'%',borderRadius:99,background:'var(--accent, #e87932)',transition:'width .35s ease'}}/></div></div><button className="notification-close" onClick={()=>setInitNotice(null)} aria-label="Закрыть">×</button></div>}
    {updateNotice&&<div className="notification-card"><div className="notification-icon"><RefreshCw size={17}/></div><div className="notification-copy"><b>{updateNotice.type==='update.available'?'Доступно обновление':updateNotice.type==='update.auto_scheduled'?'Обновление запланировано':'Установка обновления'}</b><p>{updateNotice.type==='update.available'?('Версия '+updateNotice.version+' доступна. '+(updateNotice.release_notes||'')):updateNotice.type==='update.auto_scheduled'?('Версия '+updateNotice.version+'. GraphSieve перезапустится через 5 минут.'):((updateNotice.version||'')+' · '+(updateNotice.release_notes||'Служба перезапускается после установки.'))}</p></div><button className="notification-close" onClick={()=>setUpdateNotice(null)} aria-label="Закрыть">×</button>{updateNotice.type==='update.available'&&<button className="primary-btn notification-action" onClick={startUpdate}>Обновить</button>}</div>}
    {dialog&&<div className="dialog-backdrop" role="presentation"><form className="dialog-card" onSubmit={e=>{e.preventDefault();finishDialog(dialog.kind==='confirm'?true:dialogValue)}}><div className="dialog-mark"><Shield size={18}/></div><h3>{dialog.kind==='confirm'?'Подтверди действие':'Введи данные'}</h3><p>{dialog.message}</p>{dialog.kind==='input'&&<input autoFocus type="password" value={dialogValue} onChange={e=>setDialogValue(e.target.value)} className="dialog-input"/>}<div className="dialog-actions"><button type="button" className="subtle-btn" onClick={()=>finishDialog(dialog.kind==='confirm'?false:null)}>Отмена</button><button type="submit" className="primary-btn">{dialog.kind==='confirm'?'Подтвердить':'Продолжить'}</button></div></form></div>}
    {toast&&<div className="toast"><CheckCircle2 size={17}/>{toast}</div>}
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
  return <div className="auth-screen"><div className="auth-card"><div className="auth-logo"><div className="brand-mark"><Sparkles size={22}/></div><div><b>RoSH <span>Memory</span></b><small>PRIVATE MEDIA SERVER</small></div></div>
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
function pageSubtitle(p:Page){return ({overview:'Всё, что происходит с твоими воспоминаниями, — в одном месте.',gallery:'Фотографии и видео, собранные в единую интеллектуальную библиотеку.',hidden:'Скрытые фотографии и видео. Оригиналы и AI-данные остаются на месте.',favorites:'Материалы, которые ты отметил сердечком.',catalogs:'Подключай папки с диска — система сама разберёт их содержимое.',groups:'Объединяй материалы по смыслу, даже если они лежат в разных папках.',search:'Ищи по названиям, описаниям, транскрипциям и визуальному смыслу.',chat:'Задавай вопросы по локально проиндексированным воспоминаниям.',faces:'Локальное обнаружение лиц без установления личности.',duplicates:'Одинаковые файлы, найденные по SHA-256. Оригиналы не удаляются.',calendar:'Хронология твоих фотографий и видео по датам съёмки.',map:'География твоих фотографий и видео. Приближай карту, чтобы раскрывать группы снимков.',processing:'Управляй очередью анализа и следи за каждым этапом.',models:'Настрой локальные AI-модели для разных задач.',graph:'Связи между файлами, каталогами, темами и событиями.',settings:'Параметры локальной библиотеки, сети и безопасности.',accounts:'Управление пользователями, ролями и устройствами с активными сессиями.'} as any)[p]}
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
    if(!removeTarget||removeBusy)return;
    setRemoveBusy(true);
    try{
      const result=await api.removeCatalog(removeTarget.id,mode);
      setRemoveTarget(null);
      await load();
      refresh();
      notify(result.message||(mode==='hide'?'Каталог скрыт и выключен':'Данные анализа каталога удалены'));
    }catch(e:any){
      notify(e.message||'Не удалось выполнить операцию с каталогом');
      await load();
    }finally{setRemoveBusy(false)}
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
        <button className="icon-btn danger-hover" title="Настройки удаления каталога" onClick={()=>setRemoveTarget(c)}><X size={16}/></button>
      </div>)}</div>}
    <div className="hint-box"><AlertCircle size={17}/><span>Можно указывать любые локальные диски, например E:\Фото. Сканирование идёт в фоне, поэтому большие папки не блокируют админку. Система не копирует и не перемещает оригиналы.</span></div>

    {removeTarget&&createPortal(
      <div className="modal-backdrop" onClick={()=>!removeBusy&&setRemoveTarget(null)}>
        <section className="detail-modal processing-error-modal" role="dialog" aria-modal="true" aria-labelledby="catalog-remove-title" onClick={(e:any)=>e.stopPropagation()} style={{width:'min(620px, calc(100vw - 32px))',padding:22}}>
          <div className="panel-title" style={{marginBottom:14}}>
            <div>
              <div className="eyebrow">CATALOG REMOVAL</div>
              <h2 id="catalog-remove-title">Что сделать с каталогом?</h2>
              <p>{removeTarget.name} · {removeTarget.path}</p>
            </div>
            <button className="icon-btn" disabled={removeBusy} onClick={()=>setRemoveTarget(null)} aria-label="Закрыть"><X size={18}/></button>
          </div>
          <div className="hint-box" style={{marginBottom:14,alignItems:'flex-start'}}>
            <AlertCircle size={18}/>
            <span>В обоих вариантах оригинальные фото и видео на диске останутся нетронутыми. Изменения касаются только GraphSieve.</span>
          </div>
          <div style={{display:'grid',gap:10}}>
            <div style={{padding:14,border:'1px solid var(--line, rgba(148,163,184,.2))',borderRadius:12}}>
              <b>Скрыть каталог и остановить анализ</b>
              <p style={{margin:'6px 0 12px',color:'var(--muted, #94a3b8)'}}>Каталог останется в списке, но станет выключенным. Его медиа скроются из галереи, карт, хронологии и поиска. Очереди AI и хеширования для файлов только этого каталога остановятся. Анализы и хеши сохранятся; каталог можно будет включить позже. Файлы, которые одновременно входят в другой включённый каталог, останутся доступны через него.</p>
              <button className="subtle-btn" disabled={removeBusy} onClick={()=>remove('hide')}><EyeOff size={15}/> Скрыть и остановить</button>
            </div>
            <div style={{padding:14,border:'1px solid rgba(220,80,80,.35)',borderRadius:12}}>
              <b>Удалить все данные анализа</b>
              <p style={{margin:'6px 0 12px',color:'var(--muted, #94a3b8)'}}>Удалятся описания AI, OCR, транскрипты, теги, хеши, ошибки и история задач, данные этапов, связи, векторы и миниатюры этого каталога. Записи, которые одновременно используются другим каталогом, сохранятся.</p>
              <p style={{margin:'0 0 12px',fontWeight:600}}>Оригинальные фото и видео на диске не удаляются.</p>
              <button className="primary-btn" style={{background:'#a33c36',borderColor:'#a33c36'}} disabled={removeBusy} onClick={()=>remove('delete')}><X size={15}/> Удалить все данные анализа</button>
            </div>
          </div>
          <div style={{display:'flex',justifyContent:'flex-end',marginTop:16}}>
            <button className="subtle-btn" disabled={removeBusy} onClick={()=>setRemoveTarget(null)}>Отмена</button>
          </div>
          {removeBusy&&<p className="muted" style={{marginTop:12}}>Останавливаю текущие операции и обновляю индекс…</p>}
        </section>
      </div>,document.body
    )}
  </>;
}


type PhotoImageCacheEntry={url:string;bytes:number;refs:number;lastUsed:number;promise?:Promise<string>};
const photoImageCache=new Map<string,PhotoImageCacheEntry>();
let photoImageCacheBytes=0;
let photoImageCacheLimit=256*1024*1024;
let photoImageCacheEpoch=0;
function clearPhotoImageCache(){photoImageCacheEpoch++;for(const entry of photoImageCache.values())if(entry.url)URL.revokeObjectURL(entry.url);photoImageCache.clear();photoImageCacheBytes=0}
function evictPhotoImageCache(){if(photoImageCacheBytes<=photoImageCacheLimit)return;const candidates=[...photoImageCache.entries()].filter(([,entry])=>entry.refs===0&&!entry.promise).sort((x,y)=>x[1].lastUsed-y[1].lastUsed);for(const [key,entry] of candidates){if(photoImageCacheBytes<=photoImageCacheLimit)break;URL.revokeObjectURL(entry.url);photoImageCache.delete(key);photoImageCacheBytes=Math.max(0,photoImageCacheBytes-entry.bytes)}}
function setPhotoImageCacheLimitMB(value:number){photoImageCacheLimit=Math.max(32,Math.min(4096,Math.round(value)))*1024*1024;evictPhotoImageCache()}
async function acquirePhotoImage(src:string){let entry=photoImageCache.get(src);if(!entry){const epoch=photoImageCacheEpoch;const created:PhotoImageCacheEntry={url:'',bytes:0,refs:0,lastUsed:Date.now()};created.promise=(async()=>{let token=getAccessToken();const makeHeaders=()=>{const headers:Record<string,string>={};if(token)headers.Authorization=`Bearer ${token}`;return headers};let response=await fetch(src,{credentials:'include',headers:makeHeaders()});if(response.status===401){token=await api.authRefresh();if(token)response=await fetch(src,{credentials:'include',headers:makeHeaders()})}if(!response.ok)throw new Error(`Image request failed: ${response.status}`);const blob=await response.blob();if(epoch!==photoImageCacheEpoch)throw new Error('Image cache cleared during request');created.url=URL.createObjectURL(blob);created.bytes=blob.size;photoImageCacheBytes+=blob.size;created.lastUsed=Date.now();created.promise=undefined;evictPhotoImageCache();return created.url})();entry=created;photoImageCache.set(src,entry)}entry.refs++;entry.lastUsed=Date.now();try{const url=entry.promise?await entry.promise:entry.url;let released=false;return{url,release:()=>{if(released)return;released=true;entry!.refs=Math.max(0,entry!.refs-1);entry!.lastUsed=Date.now();evictPhotoImageCache()}}}catch(error){entry.refs=Math.max(0,entry.refs-1);entry.promise=undefined;if(photoImageCache.get(src)===entry)photoImageCache.delete(src);throw error}}
function useCachedPhotoImage(src:string|null){const [url,setUrl]=useState<string|null>(null);const [failed,setFailed]=useState(false);useEffect(()=>{let active=true;let release:(()=>void)|null=null;setUrl(null);setFailed(false);if(!src)return;void acquirePhotoImage(src).then(result=>{release=result.release;if(active)setUrl(result.url);else result.release()}).catch(()=>{if(active)setFailed(true)});return()=>{active=false;release?.()}},[src]);return{url,failed}}

let activeMediaImageRequests=0;let maxMediaImageRequests=6;let mediaLoadingPaused=false;const queuedMediaImageRequests:Array<()=>void>=[];function drainMediaImageQueue(){while(!mediaLoadingPaused&&activeMediaImageRequests<maxMediaImageRequests&&queuedMediaImageRequests.length){const next=queuedMediaImageRequests.shift();next?.()}}function setMediaLoadingPaused(value:boolean){mediaLoadingPaused=value;if(!value)drainMediaImageQueue()}function setMediaImageConcurrency(value:number){maxMediaImageRequests=Math.max(1,Math.min(12,Math.round(value)));drainMediaImageQueue()}function requestMediaImageSlot(start:()=>void){let state='queued';const grant=()=>{if(state!=='queued')return;state='active';activeMediaImageRequests++;start()};if(activeMediaImageRequests<maxMediaImageRequests)grant();else queuedMediaImageRequests.push(grant);return ()=>{if(state==='queued'){state='cancelled';const i=queuedMediaImageRequests.indexOf(grant);if(i>=0)queuedMediaImageRequests.splice(i,1);return}if(state==='active'){state='released';activeMediaImageRequests=Math.max(0,activeMediaImageRequests-1);drainMediaImageQueue()}}}
function LazyPhoto({src,alt,preloadZone=650,graceMs=30000}:any){const host=useRef<HTMLDivElement|null>(null);const [requested,setRequested]=useState(false);const [ready,setReady]=useState(false);const timer=useRef<any>(null);const release=useRef<null|(()=>void)>(null);const cachedImage=useCachedPhotoImage(ready?src:null);useEffect(()=>{const node=host.current;if(!node||!src)return;const observer=new IntersectionObserver(entries=>{if(entries[0].isIntersecting){window.clearTimeout(timer.current);setRequested(true)}else{timer.current=window.setTimeout(()=>{setRequested(false);setReady(false)},graceMs)}},{rootMargin:String(preloadZone)+'px 0px'});observer.observe(node);return()=>{observer.disconnect();window.clearTimeout(timer.current)}},[src,preloadZone,graceMs]);useEffect(()=>{if(!requested||!src)return;setReady(false);const releaseSlot=requestMediaImageSlot(()=>setReady(true));release.current=releaseSlot;return()=>{releaseSlot();if(release.current===releaseSlot)release.current=null}},[requested,src]);const finish=()=>{release.current?.();release.current=null};return <div ref={host} className="lazy-photo-host">{ready&&(cachedImage.url||cachedImage.failed&&src)?<img src={cachedImage.url||src} decoding="async" alt={alt} onLoad={finish} onError={finish}/>:<div className="lazy-photo-placeholder"/>}</div>}
function PhotoTiles({items,onOpen,preloadZone=650,graceMs=30000}:any){return <div className="photo-mosaic">{items.map((f:any)=><button className="photo-tile" key={f.id} onClick={()=>onOpen(f)}><div className="photo-tile-image" style={{aspectRatio:f.width>0&&f.height>0?String(f.width)+' / '+String(f.height):'1.35'}}>{f.adult_locked?<div className="adult-lock-plate"><LockKeyhole/><b>18+</b></div>:f.thumbnail_url?<LazyPhoto src={f.thumbnail_url} alt={f.name} preloadZone={preloadZone} graceMs={graceMs}/>:<div className="thumb-placeholder">{f.media_type==='video'?<Video/>:<ImageIcon/>}</div>}{f.media_type==='video'&&<span className="photo-video-mark"><Clapperboard size={12}/>{f.duration?Math.floor(f.duration/60)+':'+String(Math.floor(f.duration%60)).padStart(2,'0'):'VIDEO'}</span>}</div><span className="photo-tile-caption">{f.name}</span></button>)}</div>}
function VirtualPhotoMonth({month,files,onOpen,preloadZone,graceMs}:any){const host=useRef<HTMLElement|null>(null);const [active,setActive]=useState(false);const [height,setHeight]=useState(Math.max(280,Math.ceil(files.length/4)*185+70));const timer=useRef<any>(null);useEffect(()=>{const node=host.current;if(!node)return;const observer=new IntersectionObserver(entries=>{if(entries[0].isIntersecting){window.clearTimeout(timer.current);setActive(true)}else{timer.current=window.setTimeout(()=>setActive(false),graceMs)}},{rootMargin:'1100px 0px'});observer.observe(node);return()=>{observer.disconnect();window.clearTimeout(timer.current)}},[graceMs]);useEffect(()=>{const node=host.current;if(!node||!active)return;const observer=new ResizeObserver(entries=>{const h=entries[0]?.contentRect.height;if(h>0)setHeight(h)});observer.observe(node);return()=>observer.disconnect()},[active,files.length]);return <section ref={host} className="photo-month" style={{minHeight:active?'0px':height+'px'}}><header><div><h3>{month}</h3><small>{files.length} материалов</small></div><span>{files.filter((f:any)=>f.media_type==='video').length} видео</span></header>{active?<PhotoTiles items={files} onOpen={onOpen} preloadZone={preloadZone} graceMs={graceMs}/>:<div className="photo-month-virtual-placeholder" style={{height:Math.max(180,height-58)+'px'}}/>}</section>}
function PhotoViewer({items,selected,onClose,onSelect,onHide,canManage,onRestore,onFavorite}:any){
 const viewerImage=useCachedPhotoImage(selected.media_type==='video'?null:selected.content_url);
 const index=items.findIndex((x:any)=>x.id===selected.id);const [info,setInfo]=useState(true);const [zoom,setZoom]=useState(1);const touchStart=useRef(0);const videoRef=useRef<HTMLVideoElement|null>(null);
 const move=(step:number)=>{const next=items[index+step];if(next)onSelect(next)};
 useEffect(()=>{const key=(e:KeyboardEvent)=>{if(e.key==='Escape')onClose();if(e.key==='ArrowLeft')move(-1);if(e.key==='ArrowRight')move(1);if(e.key==='i')setInfo(v=>!v)};window.addEventListener('keydown',key);return()=>window.removeEventListener('keydown',key)},[index,items]);
 useEffect(()=>setZoom(1),[selected.id]);
 return <div className="photos-viewer-backdrop" onClick={onClose} onTouchStart={e=>{touchStart.current=e.touches[0].clientX}} onTouchEnd={e=>{const delta=e.changedTouches[0].clientX-touchStart.current;if(Math.abs(delta)>65)move(delta>0?-1:1)}}><div className="photos-viewer" onClick={e=>e.stopPropagation()}><header className="photos-viewer-top"><div><b>{selected.name}</b><small>{selected.timeline_at||selected.taken_at||'Дата не определена'} · {index+1}/{items.length}</small></div><div className="photos-viewer-actions"><button onClick={()=>setZoom(v=>Math.max(.5,v-.25))}>−</button><span>{Math.round(zoom*100)}%</span><button onClick={()=>setZoom(v=>Math.min(3,v+.25))}>+</button><button onClick={()=>setInfo(v=>!v)}><Eye size={16}/></button><button onClick={onClose}><X/></button></div></header><div className="photos-viewer-stage"><button className="viewer-arrow" disabled={index<=0} onClick={()=>move(-1)}><ChevronLeft/></button><div className="viewer-media">{selected.media_type==='video'?<video ref={videoRef} src={selected.content_url} poster={selected.thumbnail_url||undefined} controls preload="metadata"/>:viewerImage.url?<img src={viewerImage.url} alt={selected.name} style={{transform:'scale('+zoom+')'}}/>:viewerImage.failed?<img src={selected.content_url} alt={selected.name} style={{transform:'scale('+zoom+')'}}/>:<div className="lazy-photo-placeholder"/>}</div><button className="viewer-arrow" disabled={index>=items.length-1} onClick={()=>move(1)}><ChevronRight/></button>{info&&<aside className="viewer-info"><div className="eyebrow">ИНФОРМАЦИЯ</div><h3>{selected.name}</h3><p>{selected.description||'AI-описание отсутствует.'}</p><div className="viewer-info-row"><span>Дата съёмки</span><b>{selected.taken_at||'—'}</b></div><div className="viewer-info-row"><span>Дата хронологии</span><b>{selected.timeline_at||'—'} · {selected.timeline_date_source||selected.date_source||'unknown'}</b></div><div className="viewer-info-row"><span>Разрешение</span><b>{selected.width||'—'} × {selected.height||'—'}</b></div><div className="viewer-info-row"><span>Размер</span><b>{formatBytes(selected.size||0)}</b></div><div className="viewer-info-row"><span>Формат</span><b>{selected.extension||'—'}</b></div>{selected.tags?.length>0&&<div className="tag-list">{selected.tags.map((t:string)=><span key={t}>{t}</span>)}</div>}{selected.objects?.length>0&&<div className="transcript"><b>Объекты</b><p>{selected.objects.join(', ')}</p></div>}{selected.scene&&<div className="transcript"><b>Сцена</b><p>{selected.scene}</p></div>}{selected.ocr_text&&<div className="transcript"><b>OCR</b><p>{selected.ocr_text}</p></div>}{selected.transcript&&<div className="transcript"><b>Транскрипция речи</b><div className="transcript-segments">{String(selected.transcript).split(/\r?\n/).map((line:string,i:number)=>{const match=line.match(/^(\d+(?:\.\d+)?)-(\d+(?:\.\d+)?):\s*(?:\[([^\]]+)\]\s*)?(.*)$/);if(!match)return <p key={i}>{line}</p>;const stamp=Number(match[1]);return <button key={i} onClick={()=>{if(videoRef.current){videoRef.current.currentTime=stamp;void videoRef.current.play()}}}><time>{Math.floor(stamp/60)+':'+String(Math.floor(stamp%60)).padStart(2,'0')}</time>{match[3]&&<em>{match[3]}</em>}<span>{match[4]}</span></button>})}</div></div>}<details className="viewer-technical"><summary>Технические данные</summary><p>Путь: {selected.path}</p><p>SHA-256: {selected.sha256||'Нет данных'}</p><p>Fast hash: {selected.fast_hash||'Нет данных'}</p><p>Perceptual hash: {selected.perceptual_hash||'Нет данных'}</p><p>Визуальный embedding: {selected.visual_embedding_status||'Нет данных'}</p><p>Классификация приватности: {selected.adult_classification||'Нет данных'} · confidence {selected.adult_confidence??'—'}</p><p>Статус: {selected.status} · {selected.stage}</p></details><div className="viewer-bottom-actions">{onFavorite&&<button className="subtle-btn" onClick={()=>onFavorite(selected)}><Heart size={14} fill={selected.is_favorite?'currentColor':'none'}/>{selected.is_favorite?'Убрать из избранного':'В избранное'}</button>}{onRestore&&<button className="primary-btn" onClick={()=>onRestore(selected)}><Eye size={14}/> Вернуть в галерею</button>}{!onRestore&&canManage&&<button className="subtle-btn" onClick={()=>onHide(selected)}><EyeOff size={14}/> В скрытый альбом</button>}<a className="subtle-btn" href={selected.content_url} target="_blank" rel="noreferrer">Открыть оригинал</a></div></aside>}</div></div></div>
}
function Gallery({notify,currentUser}:any){
 const [items,setItems]=useState<any[]>([]);const [type,setType]=useState('all');const [scale,setScale]=useState('month');const [q,setQ]=useState('');const [selected,setSelected]=useState<any>(null);const [page,setPage]=useState(1);const [pages,setPages]=useState(1);const [total,setTotal]=useState(0);const [busy,setBusy]=useState(false);const [loadingMore,setLoadingMore]=useState(false);
 const canManage=currentUser?.role==='owner'||currentUser?.role==='admin';const [preloadZone,setPreloadZone]=useState(()=>Number(localStorage.getItem('photoarchive.preloadZone')||650));const [graceMs,setGraceMs]=useState(()=>Number(localStorage.getItem('photoarchive.graceMs')||30000));const [maxConcurrent,setMaxConcurrent]=useState(()=>Number(localStorage.getItem('photoarchive.maxConcurrent')||6));const [imageCacheMB,setImageCacheMB]=useState(()=>Number(localStorage.getItem('photoarchive.imageCacheMB')||256));const [scrollFast,setScrollFast]=useState(false);const scrollMetric=useRef({y:0,t:0,timer:0 as any});
 useEffect(()=>{localStorage.setItem('photoarchive.preloadZone',String(preloadZone));localStorage.setItem('photoarchive.graceMs',String(graceMs));localStorage.setItem('photoarchive.maxConcurrent',String(maxConcurrent));localStorage.setItem('photoarchive.imageCacheMB',String(imageCacheMB));setMediaImageConcurrency(maxConcurrent);setPhotoImageCacheLimitMB(imageCacheMB)},[preloadZone,graceMs,maxConcurrent]);
 useEffect(()=>{const onScroll=()=>{const now=performance.now(),y=window.scrollY,dt=Math.max(1,now-scrollMetric.current.t),speed=Math.abs(y-scrollMetric.current.y)/dt;scrollMetric.current={...scrollMetric.current,y,t:now};if(speed>1.5){setScrollFast(true);setMediaLoadingPaused(true);window.clearTimeout(scrollMetric.current.timer);scrollMetric.current.timer=window.setTimeout(()=>{setScrollFast(false);setMediaLoadingPaused(false)},Math.min(900,220+speed*180))}};window.addEventListener('scroll',onScroll,{passive:true});return()=>{window.removeEventListener('scroll',onScroll);window.clearTimeout(scrollMetric.current.timer);setMediaLoadingPaused(false)}},[]);
 const load=async(next=1,append=false)=>{const r=await api.media(next,type,q);setItems(v=>append?[...v,...(r.items||[])]:r.items||[]);setPage(r.page||next);setPages(r.pages||1);setTotal(r.total||0)};
 useEffect(()=>{setBusy(true);setItems([]);load(1).catch((e:any)=>notify(e.message)).finally(()=>setBusy(false))},[type]);
 useEffect(()=>{const onChange=()=>load(1).catch(()=>{});window.addEventListener('rosh:library-changed',onChange);return()=>window.removeEventListener('rosh:library-changed',onChange)},[type,q]);
 useEffect(()=>{if(selected)api.mediaDetail?.(selected.id).then(setSelected).catch(()=>{})},[selected?.id]);
 const more=async()=>{if(scrollFast||loadingMore||page>=pages)return;setLoadingMore(true);try{await load(page+1,true)}catch(e:any){notify(e.message)}finally{setLoadingMore(false)}};
 useEffect(()=>{const node=document.getElementById('photo-load-sentinel');if(!node||page>=pages)return;const io=new IntersectionObserver(es=>{if(es.some(x=>x.isIntersecting)&&!scrollFast)more()},{rootMargin:'850px'});io.observe(node);return()=>io.disconnect()},[page,pages,loadingMore,scrollFast]);
 const toggleFavorite=async(f:any)=>{try{const next=!f.is_favorite;await api.setMediaFavorite(f.id,next);const updated={...f,is_favorite:next};setItems(v=>v.map(x=>x.id===f.id?updated:x));setSelected(updated);notify(next?'Добавлено в избранное':'Удалено из избранного')}catch(e:any){notify(e.message)}};
 const hide=async(f:any)=>{try{await api.setMediaHidden(f.id,true);setItems(v=>v.filter(x=>x.id!==f.id));setSelected(null);setTotal(v=>Math.max(0,v-1));notify('Медиа отправлено в скрытый альбом')}catch(e:any){notify(e.message)}};
 const groups=useMemo(()=>{const map=new Map<string,any[]>();items.forEach(f=>{const d=f.timeline_at||f.taken_at;const dt=d?new Date(d):null;let k='Без даты';if(dt&&!Number.isNaN(dt.getTime())){if(scale==='year')k=String(dt.getFullYear());else if(scale==='day')k=dt.toLocaleDateString('ru-RU',{day:'numeric',month:'long',year:'numeric'});else if(scale==='week'){const monday=new Date(dt);monday.setDate(dt.getDate()-((dt.getDay()+6)%7));const sunday=new Date(monday);sunday.setDate(monday.getDate()+6);k=monday.toLocaleDateString('ru-RU',{day:'numeric',month:'short'})+' — '+sunday.toLocaleDateString('ru-RU',{day:'numeric',month:'short',year:'numeric'})}else k=dt.toLocaleDateString('ru-RU',{month:'long',year:'numeric'})}if(!map.has(k))map.set(k,[]);map.get(k)!.push(f)});return [...map.entries()]},[items,scale]);
 const reveal=async()=>{try{const st=await api.adultStatus();if(!st.can_view_adult)throw new Error('Нет разрешения на просмотр 18+.');if((st.shield_enabled||st.password_required)&&!st.unlocked){const p=st.password_required?await askInput('Пароль хранилища 18+:')||'':'';if(st.password_required&&!p)return;await api.unlockAdult(p)}await load(1);notify('Доступ к хранилищу 18+ открыт')}catch(e:any){notify(e.message)}};
 const lock=async()=>{try{await api.lockAdult();setSelected(null);await load(1);notify('Хранилище 18+ заблокировано')}catch(e:any){notify(e.message)}};
 return <><div className="photos-toolbar"><div><div className="eyebrow">ВАША МЕДИАТЕКА</div><h2>{total.toLocaleString('ru-RU')} воспоминаний</h2><p>Фотографии и видео, собранные по времени съёмки.</p></div><div className="photos-toolbar-controls"><div className="filter-tabs">{[['all','Все'],['image','Фото'],['video','Видео']].map(([v,l])=><button className={type===v?'selected':''} onClick={()=>setType(v)} key={v}>{l}</button>)}</div><div className="filter-tabs photo-scale-tabs">{[['year','Год'],['month','Месяц'],['week','Неделя'],['day','День']].map(([v,l])=><button className={scale===v?'selected':''} onClick={()=>setScale(v)} key={v}>{l}</button>)}</div><div className="mini-search"><Search size={16}/><input placeholder="Поиск по библиотеке" value={q} onChange={e=>setQ(e.target.value)} onKeyDown={e=>e.key==='Enter'&&load(1)}/><button className="subtle-btn" onClick={()=>load(1)}>Найти</button></div></div></div><details className="photo-loading-settings"><summary>Загрузка и память</summary><div><label>Зона предзагрузки: {preloadZone} px<input type="range" min="200" max="1600" step="50" value={preloadZone} onChange={e=>setPreloadZone(Number(e.target.value))}/></label><label>Задержка выгрузки: {Math.round(graceMs/1000)} сек.<input type="range" min="10000" max="90000" step="5000" value={graceMs} onChange={e=>setGraceMs(Number(e.target.value))}/></label><label>Параллельные загрузки: {maxConcurrent}<input type="range" min="1" max="12" step="1" value={maxConcurrent} onChange={e=>setMaxConcurrent(Number(e.target.value))}/></label><label>Лимит LRU-кэша изображений: {imageCacheMB} МБ<input type="range" min="32" max="2048" step="32" value={imageCacheMB} onChange={e=>setImageCacheMB(Number(e.target.value))}/><small>Кэш хранит Blob-изображения в памяти и вытесняет давно неиспользуемые файлы при достижении лимита. Подписи SPEAKER_00 и далее доступны для WhisperX при заданном HF_TOKEN или HUGGINGFACE_TOKEN и доступе к модели diarization.</small></label></div></details><div className="photos-security-row"><span><LockKeyhole size={14}/> Защищённые 18+ материалы сохраняют ограничения доступа.</span><div><button className="subtle-btn" onClick={reveal}><Eye size={14}/> Открыть 18+</button><button className="subtle-btn" onClick={lock}><EyeOff size={14}/> Заблокировать</button></div></div>{busy?<div className="photos-loading">Загружаю библиотеку…</div>:!items.length?<Empty icon={Images} title="Библиотека пока пуста" desc="Добавь каталог и импортируй медиа — после импорта они появятся здесь автоматически."/>:groups.map(([month,files]:any)=><VirtualPhotoMonth key={month} month={month} files={files} onOpen={setSelected} preloadZone={preloadZone} graceMs={graceMs}/>)}<div id="photo-load-sentinel" className="photo-load-sentinel">{loadingMore?'Загружаю следующие фотографии…':page<pages?'Прокрути ниже для следующих фото':''}</div>{selected&&<PhotoViewer items={items} selected={selected} onClose={()=>setSelected(null)} onSelect={setSelected} onHide={hide} onFavorite={canManage?toggleFavorite:undefined} canManage={canManage}/>}</>
}
function FavoritesAlbum({notify,currentUser}:any){const [items,setItems]=useState<any[]>([]);const [selected,setSelected]=useState<any>(null);const [page,setPage]=useState(1);const [pages,setPages]=useState(1);const [total,setTotal]=useState(0);const canManage=currentUser?.role==='owner'||currentUser?.role==='admin';const load=async()=>{const r=await api.favoritesMedia(page);setItems(r.items||[]);setPages(r.pages||1);setTotal(r.total||0)};useEffect(()=>{load().catch((e:any)=>notify(e.message))},[page]);const toggle=async(f:any)=>{try{await api.setMediaFavorite(f.id,false);setItems(v=>v.filter(x=>x.id!==f.id));setTotal(v=>Math.max(0,v-1));setSelected(null);notify('Удалено из избранного')}catch(e:any){notify(e.message)}};return <><div className="photos-toolbar"><div><div className="eyebrow">ВАШИ ЛЮБИМЫЕ МОМЕНТЫ</div><h2>{total} в избранном</h2><p>Отмечай сердечком важные фотографии и видео в просмотрщике.</p></div></div>{items.length?<PhotoTiles items={items} onOpen={setSelected}/>:<Empty icon={Heart} title="Избранное пока пусто" desc="Открой фотографию или видео и нажми «В избранное»."/>}{pages>1&&<div className="pagination"><button className="subtle-btn" disabled={page<=1} onClick={()=>setPage(v=>v-1)}>Назад</button><span>{page} / {pages}</span><button className="subtle-btn" disabled={page>=pages} onClick={()=>setPage(v=>v+1)}>Дальше</button></div>}{selected&&<PhotoViewer items={items} selected={selected} onClose={()=>setSelected(null)} onSelect={setSelected} onFavorite={canManage?toggle:undefined} canManage={false}/>}</>}
function HiddenAlbum({notify,currentUser}:any){
 const [items,setItems]=useState<any[]>([]);const [page,setPage]=useState(1);const [pages,setPages]=useState(1);const [count,setCount]=useState(0);const [selected,setSelected]=useState<any>(null);const canManage=currentUser?.role==='owner'||currentUser?.role==='admin';const favorite=async(f:any)=>{try{const next=!f.is_favorite;await api.setMediaFavorite(f.id,next);const updated={...f,is_favorite:next};setItems(v=>v.map(x=>x.id===f.id?updated:x));setSelected(updated);notify(next?'Добавлено в избранное':'Удалено из избранного')}catch(e:any){notify(e.message)}};
 const load=async()=>{const [r,c]=await Promise.all([api.hiddenMedia(page),api.hiddenCount()]);setItems(r.items||[]);setPages(r.pages||1);setCount(c.count||0)};
 useEffect(()=>{load().catch((e:any)=>notify(e.message))},[page]);
 const restore=async(f:any)=>{try{await api.setMediaHidden(f.id,false);setItems(v=>v.filter(x=>x.id!==f.id));setCount(v=>Math.max(0,v-1));setSelected(null);notify('Медиа возвращено в общую галерею')}catch(e:any){notify(e.message)}};
 return <><div className="photos-toolbar"><div><div className="eyebrow">ПРИВАТНАЯ КОЛЛЕКЦИЯ</div><h2>{count} скрытых материалов</h2><p>Оригиналы остаются на месте, AI-метаданные сохраняются.</p></div></div>{items.length?<PhotoTiles items={items} onOpen={setSelected}/>:<Empty icon={EyeOff} title="Скрытый альбом пуст" desc="Отправляй сюда медиа из просмотрщика."/>}{pages>1&&<div className="pagination"><button className="subtle-btn" disabled={page<=1} onClick={()=>setPage(v=>v-1)}>Назад</button><span>{page} / {pages}</span><button className="subtle-btn" disabled={page>=pages} onClick={()=>setPage(v=>v+1)}>Дальше</button></div>}{selected&&<PhotoViewer items={items} selected={selected} onClose={()=>setSelected(null)} onSelect={setSelected} onRestore={restore} onFavorite={canManage?favorite:undefined} canManage={false}/>}</>
}

function Groups({notify,currentUser}:any){
  const [items,setItems]=useState<any[]>([]);const [name,setName]=useState('');const [desc,setDesc]=useState('');const [kind,setKind]=useState('semantic');const [rules,setRules]=useState('');const [automatic,setAutomatic]=useState(true);const [threshold,setThreshold]=useState(.68);
  const [isAdult,setIsAdult]=useState(false);const [accessMode,setAccessMode]=useState('owner_admin');const [groupPassword,setGroupPassword]=useState('');const [adultUsers,setAdultUsers]=useState<any[]>([]);const [selectedUsers,setSelectedUsers]=useState<number[]>([]);
  const [opened,setOpened]=useState<any>(null);const [files,setFiles]=useState<any[]>([]);const [edit,setEdit]=useState<any>(null);const [searchText,setSearchText]=useState('');const [candidates,setCandidates]=useState<any[]>([]);const [busy,setBusy]=useState(false);const [permissionGroup,setPermissionGroup]=useState<any>(null);const [permissionUsers,setPermissionUsers]=useState<number[]>([]);
  const isOwner=currentUser?.role==='owner';
  const load=()=>api.groups().then(setItems).catch((e:any)=>notify(e.message));
  useEffect(()=>{load();if(isOwner)api.users().then((users:any[])=>setAdultUsers(users.filter(u=>u.is_active&&u.can_view_adult&&u.role!=='owner'))).catch(()=>{})},[isOwner]);
  useEffect(()=>{if(!opened||searchText.trim().length<2){setCandidates([]);return}const timer=setTimeout(()=>api.media(1,'all',searchText.trim()).then((r:any)=>setCandidates((r.items||[]).filter((f:any)=>!files.some((x:any)=>x.id===f.id)))).catch((e:any)=>notify(e.message)),350);return()=>clearTimeout(timer)},[opened,searchText,files]);
  const refreshFiles=async(id:number)=>{const r=await api.groupFiles(id);setFiles(r.items||[]);load()};
  const unlockAndShow=async(g:any)=>{
    try{
      if(g.adult_locked){
        const status=await api.adultStatus();
        if(!status.can_view_adult)throw new Error('У этого аккаунта нет разрешения на просмотр 18+.');
        if((status.shield_enabled||status.password_required)&&!status.unlocked){const pass=status.password_required?await askInput('Пароль хранилища 18+:'):'';if(status.password_required&&pass===null)return;await api.unlockAdult(pass||'')}
        if(g.adult_access_mode==='password'&&!isOwner){const pass=await askInput('Пароль этой защищённой группы:');if(pass===null)return;await api.unlockGroup(g.id,pass)}
      }
      setOpened(g);setSearchText('');const r=await api.groupFiles(g.id);setFiles(r.items||[]);if(r.adult_locked)notify('Часть материалов закрыта. Проверь доступ к хранилищу и группе.');
    }catch(e:any){notify(e.message)}
  };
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
  const saveEdit=async()=>{
    try{
      const payload:any={name:edit.name,description:edit.description,kind:edit.kind,rules:edit.rules,auto_enabled:edit.auto_enabled,threshold:edit.threshold};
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
    <div className="section-row"><div><h3>Мои группы</h3><p>{items.length} коллекций · приватные группы не раскрывают свои названия без доступа</p></div><button className="subtle-btn" onClick={load}><RefreshCw size={15}/> Обновить</button></div>
    {items.length===0?<Empty icon={Tags} title="Групп пока нет" desc="Создай первую группу — например, «Скриншоты», «Друзья» или «МЖД»."/>:<div className="group-grid">{items.map(g=><section className={`group-card-wrap ${g.is_adult?'adult-group-wrap':''}`} key={g.id}><button className="group-card" onClick={()=>unlockAndShow(g)}><div className="group-card-icon">{g.adult_locked?<LockKeyhole size={20}/>:<Tags size={20}/>}</div><div><b>{g.adult_locked?'Закрытая группа 18+':g.name}</b><p>{g.adult_locked?'Название и описание скрыты':(g.description||'Без описания')}</p><small>{g.adult_locked?'Доступ ограничен':`${g.count??0} материалов · ${g.kind==='semantic'?'Семантическая':'По каталогу'} · ${g.auto_enabled?'Автодобавление включено':'Только вручную'}`}</small></div></button><div className="group-card-actions">{g.auto_enabled&&<button className="subtle-btn" onClick={async()=>{try{const result=await api.populateGroup(g.id);notify(`Проверено материалов: ${result.checked} · добавлено: ${result.added}`);load()}catch(e:any){notify(e.message)}}}>Наполнить</button>}{isOwner&&g.is_adult&&<button className="subtle-btn" onClick={()=>openPermissions(g)}>Доступ</button>}<button className="subtle-btn" onClick={()=>setEdit({...g,password:'',selected_user_ids:[],_initial:{...g}})}>Изменить</button><button className="subtle-btn danger-btn" onClick={()=>removeGroup(g)}>Удалить</button></div></section>)}</div>}
    {opened&&<div className="modal-backdrop" onClick={()=>setOpened(null)}><div className="detail-modal group-detail" onClick={e=>e.stopPropagation()}><button className="modal-close icon-btn" onClick={()=>setOpened(null)}><X/></button><div className="detail-body"><div className="eyebrow">{opened.is_adult?'ЗАЩИЩЁННАЯ ГРУППА 18+':'КОЛЛЕКЦИЯ'}</div><h2>{opened.adult_locked?'Закрытая группа 18+':opened.name}</h2><p>{opened.adult_locked?'Содержимое группы закрыто.':(opened.description||'Без описания')}</p><div className="group-manual-add"><input placeholder="Найти материалы в библиотеке для добавления…" value={searchText} onChange={e=>setSearchText(e.target.value)}/>{searchText.length>0&&searchText.length<2&&<small>Введи минимум 2 символа.</small>}{candidates.length>0&&<div className="group-candidates">{candidates.slice(0,8).map((f:any)=><div className="group-candidate" key={f.id}>{f.adult_locked?<LockKeyhole size={20}/>:f.thumbnail_url?<img src={f.thumbnail_url}/>:<ImageIcon size={20}/>}<span><b>{f.adult_locked?'Контент 18+':f.name}</b><small>{f.adult_locked?'Содержимое скрыто':f.path}</small></span>{!f.adult_locked&&<button className="subtle-btn" onClick={()=>addFile(f)}>Добавить</button>}</div>)}</div>}</div><div className="section-row"><div><h3>Материалы группы</h3><p>{files.length} файлов на первой странице</p></div></div><div className="media-grid">{files.map(f=><div className="media-card group-file-card" key={f.id}><div className="media-thumb">{f.adult_locked?<div className="adult-lock-plate"><LockKeyhole/><b>18+</b></div>:f.thumbnail_url?<img src={f.thumbnail_url}/>:<ImageIcon/>}</div><div className="media-meta"><b>{f.adult_locked?'Контент 18+':f.name}</b><small>{f.adult_locked?'Скрыто до разблокировки':f.path}</small>{!f.adult_locked&&<button className="subtle-btn danger-btn" onClick={()=>removeFile(f)}>Убрать из группы</button>}</div></div>)}</div></div></div></div>}
    {edit&&<div className="modal-backdrop" onClick={()=>setEdit(null)}><div className="detail-modal group-edit-modal" onClick={e=>e.stopPropagation()}><button className="modal-close icon-btn" onClick={()=>setEdit(null)}><X/></button><div className="detail-body"><div className="eyebrow">НАСТРОЙКИ КОЛЛЕКЦИИ</div><h2>Редактировать группу</h2><div className="group-form"><input value={edit.name||''} onChange={e=>setEdit({...edit,name:e.target.value})} placeholder="Название"/><input value={edit.description||''} onChange={e=>setEdit({...edit,description:e.target.value})} placeholder="Описание"/><select value={edit.kind||'semantic'} onChange={e=>setEdit({...edit,kind:e.target.value})}><option value="semantic">По смыслу</option><option value="folder">По пути каталога</option></select><input value={edit.rules||''} onChange={e=>setEdit({...edit,rules:e.target.value})} placeholder="Правила или абсолютный путь"/><label className="policy-toggle"><span><b>Автоматически добавлять материалы</b></span><input type="checkbox" checked={!!edit.auto_enabled} onChange={e=>setEdit({...edit,auto_enabled:e.target.checked})}/><i/></label><label className="model-config"><span>Порог: {Number(edit.threshold||.65).toFixed(2)}</span><input className="range-control" type="range" min="0.35" max="0.95" step="0.01" value={edit.threshold||.65} style={{'--range-progress':`${(((edit.threshold||.65)-.35)/.6)*100}%`} as any} onChange={e=>setEdit({...edit,threshold:Number(e.target.value)})}/></label>{isOwner&&<><label className="policy-toggle adult-policy"><span><b>Защищённая группа 18+</b></span><input type="checkbox" checked={!!edit.is_adult} onChange={e=>setEdit({...edit,is_adult:e.target.checked})}/><i/></label>{edit.is_adult&&<><label>Режим доступа<select value={edit.adult_access_mode||'owner_admin'} onChange={e=>setEdit({...edit,adult_access_mode:e.target.value})}><option value="owner_admin">Владелец и администраторы</option><option value="selected_users">Выбранные аккаунты</option><option value="password">Пароль группы</option></select></label>{edit.adult_access_mode==='password'&&<label>Новый пароль группы<input type="password" value={edit.password||''} onChange={e=>setEdit({...edit,password:e.target.value})} placeholder="Оставь пустым, чтобы не менять"/></label>}</>}</>}<button className="primary-btn" onClick={saveEdit} disabled={!edit.name?.trim()}>Сохранить</button></div></div></div></div>}
    {permissionGroup&&<div className="modal-backdrop" onClick={()=>setPermissionGroup(null)}><div className="detail-modal permission-modal" onClick={e=>e.stopPropagation()}><button className="modal-close icon-btn" onClick={()=>setPermissionGroup(null)}><X/></button><div className="detail-body"><div className="eyebrow">ПРИВАТНОСТЬ 18+</div><h2>Кто может открыть «{permissionGroup.name}»</h2><div className="permission-check-list">{adultUsers.map(u=><label key={u.id}><input type="checkbox" checked={permissionUsers.includes(u.id)} onChange={e=>setPermissionUsers(list=>e.target.checked?[...list,u.id]:list.filter(id=>id!==u.id))}/><span>{u.display_name||u.username}</span><small>@{u.username}</small></label>)}</div><button className="primary-btn" onClick={savePermissions}>Сохранить доступ</button></div></div></div>}
  </>;
}

function SearchPage({query,setQuery}:any){
  const [items,setItems]=useState<any[]>([]);const [busy,setBusy]=useState(false);const [semantic,setSemantic]=useState(false);const [visual,setVisual]=useState(false);
  const run=async()=>{if(query.trim().length<2)return;setBusy(true);try{const r=visual?await api.visualSearch(query):await api.search(query);setItems(r.items||[]);setSemantic(!!r.semantic_enabled||!!r.visual_enabled)}catch(e:any){setItems([])}finally{setBusy(false)}};
  return <><div className="search-hero"><div className="search-hero-icon"><Sparkles size={23}/></div><h2>Что будем вспоминать?</h2><p>Опиши сцену, событие, предмет или фразу из видео — система найдёт совпадения.</p><div className="big-search"><Search size={19}/><input value={query} onChange={e=>setQuery(e.target.value)} onKeyDown={e=>e.key==='Enter'&&run()} placeholder="Например: поезд, лето 2023, разговор о поездке…"/><button onClick={run} disabled={busy}>{busy?'Ищу…':'Найти'}</button></div><label className="check-line" style={{marginTop:12}}><input type="checkbox" checked={visual} onChange={e=>setVisual(e.target.checked)}/> Визуальный поиск SigLIP (требует включённой модели)</label><div className="suggestions">{['Фотографии поездов','Скриншоты переписок','Видео с разговорами'].map(s=><button key={s} onClick={()=>setQuery(s)}>{s}</button>)}</div></div>{items.length>0&&<><div className="section-row"><div><h3>Результаты поиска</h3><p>{items.length} материалов · {semantic?'с семантическим поиском':'текстовый поиск'}</p></div></div><div className="media-grid">{items.map(f=><a className="media-card search-result-card" href={f.content_url} target="_blank" rel="noreferrer" key={f.id}><div className="media-thumb">{f.thumbnail_url?<img src={f.thumbnail_url} loading="lazy"/>:<div className="thumb-placeholder">{f.media_type==='video'?<Video/>:<ImageIcon/>}</div>}{f.media_type==='video'&&<span className="video-label">VIDEO</span>}</div><div className="media-meta"><b>{f.name}</b><small>{f.description||f.path}</small></div></a>)}</div></>}{!items.length&&!busy&&query.trim().length>=2&&<Empty icon={Search} title="Ничего не найдено" desc="Попробуй изменить формулировку или дождись завершения индексации."/>}</>
}


const MAP_TILE_SIZE=256;
function mapWorldPoint(lat:number,lon:number,zoom:number){
 const scale=MAP_TILE_SIZE*Math.pow(2,zoom);
 const safeLat=Math.max(-85.05112878,Math.min(85.05112878,lat));
 const sin=Math.sin(safeLat*Math.PI/180);
 return {
  x:(lon+180)/360*scale,
  y:(0.5-Math.log((1+sin)/(1-sin))/(4*Math.PI))*scale
 };
}
function mapGeoPoint(x:number,y:number,zoom:number){
 const scale=MAP_TILE_SIZE*Math.pow(2,zoom);
 const n=Math.PI-2*Math.PI*y/scale;
 let lon=x/scale*360-180;
 lon=((lon+540)%360)-180;
 const lat=180/Math.PI*Math.atan(Math.sinh(n));
 return {lat,lon};
}
function clampMapZoom(value:number){return Math.max(2,Math.min(19,Math.round(value)))}

function MapPage(){
 const mapRef=useRef<HTMLDivElement|null>(null);
 const dragRef=useRef<any>(null);
 const [view,setView]=useState({lat:20,lon:0,zoom:2});
 const [size,setSize]=useState({width:1100,height:620});
 const [mapData,setMapData]=useState<any>({items:[],visible_total:0,scale_label:'Регион / край'});
 const [selected,setSelected]=useState<any>(null);
 const [mediaType,setMediaType]=useState('all');
 const [loading,setLoading]=useState(false);
 const [dragging,setDragging]=useState(false);
 const [tileError,setTileError]=useState(false);

 useEffect(()=>{
  const element=mapRef.current;
  if(!element)return;
  const observer=new ResizeObserver(entries=>{
   const rect=entries[0]?.contentRect;
   if(rect)setSize({width:Math.max(1,rect.width),height:Math.max(1,rect.height)});
  });
  observer.observe(element);
  return()=>observer.disconnect();
 },[]);

 const centerWorld=useMemo(()=>mapWorldPoint(view.lat,view.lon,view.zoom),[view.lat,view.lon,view.zoom]);
 const topLeft={x:centerWorld.x-size.width/2,y:centerWorld.y-size.height/2};
 const firstTileX=Math.floor(topLeft.x/MAP_TILE_SIZE);
 const lastTileX=Math.floor((topLeft.x+size.width)/MAP_TILE_SIZE);
 const firstTileY=Math.floor(topLeft.y/MAP_TILE_SIZE);
 const lastTileY=Math.floor((topLeft.y+size.height)/MAP_TILE_SIZE);
 const tiles:any[]=[];
 const tileCount=Math.pow(2,view.zoom);
 for(let y=firstTileY;y<=lastTileY;y++){
  if(y<0||y>=tileCount)continue;
  for(let x=firstTileX;x<=lastTileX;x++){
   const wrappedX=((x%tileCount)+tileCount)%tileCount;
   tiles.push({
    key:view.zoom+':'+x+':'+y,
    url:`/api/map/tiles/${view.zoom}/${wrappedX}/${y}`,
    left:x*MAP_TILE_SIZE-topLeft.x,
    top:y*MAP_TILE_SIZE-topLeft.y
   });
  }
 }

 useEffect(()=>{
  if(size.width<2||size.height<2)return;
  const top=mapGeoPoint(centerWorld.x,centerWorld.y-size.height/2,view.zoom);
  const bottom=mapGeoPoint(centerWorld.x,centerWorld.y+size.height/2,view.zoom);
  const left=mapGeoPoint(centerWorld.x-size.width/2,centerWorld.y,view.zoom);
  const right=mapGeoPoint(centerWorld.x+size.width/2,centerWorld.y,view.zoom);
  const bounds={
   north:Math.min(85.05112878,Math.max(top.lat,bottom.lat)),
   south:Math.max(-85.05112878,Math.min(top.lat,bottom.lat)),
   west:Math.max(-180,left.lon),
   east:Math.min(180,right.lon),
   zoom:view.zoom,
   media_type:mediaType
  };
  // When the viewport spans the whole world, don't let the antimeridian
  // produce a zero-width bbox.
  if(size.width>=MAP_TILE_SIZE*Math.pow(2,view.zoom)-4){bounds.west=-180;bounds.east=180}
  let cancelled=false;
  const timer=window.setTimeout(()=>{
   setLoading(true);
   api.mapPlaces(bounds).then((result:any)=>{
    if(cancelled)return;
    setMapData(result||{items:[],visible_total:0});
    setTileError(false);
   }).catch((error:any)=>{
    if(!cancelled)console.warn('Не удалось загрузить GPS-точки карты:',error);
   }).finally(()=>{if(!cancelled)setLoading(false)});
  },260);
  return()=>{cancelled=true;window.clearTimeout(timer)};
 },[centerWorld.x,centerWorld.y,view.zoom,size.width,size.height,mediaType]);

 const changeZoom=(delta:number)=>{
  setSelected(null);
  setView(v=>({...v,zoom:clampMapZoom(v.zoom+delta)}));
 };
 const zoomAt=(clientX:number,clientY:number,nextZoom:number)=>{
  const rect=mapRef.current?.getBoundingClientRect();
  if(!rect)return;
  const offsetX=clientX-rect.left-size.width/2;
  const offsetY=clientY-rect.top-size.height/2;
  const oldCenter=mapWorldPoint(view.lat,view.lon,view.zoom);
  const anchorOld={x:oldCenter.x+offsetX,y:oldCenter.y+offsetY};
  const anchorGeo=mapGeoPoint(anchorOld.x,anchorOld.y,view.zoom);
  const anchorNew=mapWorldPoint(anchorGeo.lat,anchorGeo.lon,nextZoom);
  const nextCenter=mapGeoPoint(anchorNew.x-offsetX,anchorNew.y-offsetY,nextZoom);
  setSelected(null);
  setView({lat:nextCenter.lat,lon:nextCenter.lon,zoom:nextZoom});
 };
 const onPointerDown=(event:any)=>{
  if(event.button!==0)return;
  dragRef.current={x:event.clientX,y:event.clientY,center:mapWorldPoint(view.lat,view.lon,view.zoom),moved:false};
  event.currentTarget.setPointerCapture?.(event.pointerId);
  setDragging(true);
 };
 const onPointerMove=(event:any)=>{
  const drag=dragRef.current;
  if(!drag)return;
  const dx=event.clientX-drag.x,dy=event.clientY-drag.y;
  if(Math.abs(dx)+Math.abs(dy)>4)drag.moved=true;
  const next=mapGeoPoint(drag.center.x-dx,drag.center.y-dy,view.zoom);
  setView(v=>({...v,lat:next.lat,lon:next.lon}));
 };
 const onPointerUp=()=>{
  dragRef.current=null;
  setDragging(false);
 };
 const onWheel=(event:any)=>{
  event.preventDefault();
  const next=clampMapZoom(view.zoom+(event.deltaY<0?1:-1));
  if(next!==view.zoom)zoomAt(event.clientX,event.clientY,next);
 };
 const markerPosition=(item:any)=>{
  const p=mapWorldPoint(item.lat,item.lon,view.zoom);
  const world=MAP_TILE_SIZE*Math.pow(2,view.zoom);
  let dx=p.x-centerWorld.x;
  if(dx>world/2)dx-=world;
  if(dx< -world/2)dx+=world;
  return {left:size.width/2+dx,top:size.height/2+(p.y-centerWorld.y)};
 };
 const openMarker=(item:any)=>{
  if(item.count>1&&view.zoom<16){
   setSelected(null);
   setView(v=>({lat:item.lat,lon:item.lon,zoom:clampMapZoom(v.zoom+2)}));
  }else{
   setSelected(item);
  }
 };
 const goToAll=()=>{
  setSelected(null);
  setView({lat:20,lon:0,zoom:2});
 };
 const total=Number(mapData.visible_total||0);
 const points=Array.isArray(mapData.items)?mapData.items:[];
 const inViewPoints=points.map((item:any)=>({...item,screen:markerPosition(item)})).filter((item:any)=>
  item.screen.left>-70&&item.screen.left<size.width+70&&item.screen.top>-70&&item.screen.top<size.height+70
 );

 return <div className="map-page">
  <div className="map-toolbar">
   <div className="map-toolbar-copy">
    <div className="map-toolbar-title"><MapPinned size={17}/><b>География медиатеки</b></div>
    <span>{loading?'Обновляю точки…':`${total.toLocaleString('ru-RU')} медиа в этой области`} · {mapData.scale_label||'Карта'}</span>
   </div>
   <div className="map-toolbar-actions">
    <div className="map-type-switch">
     <button className={mediaType==='all'?'active':''} onClick={()=>setMediaType('all')}>Все</button>
     <button className={mediaType==='image'?'active':''} onClick={()=>setMediaType('image')}>Фото</button>
     <button className={mediaType==='video'?'active':''} onClick={()=>setMediaType('video')}>Видео</button>
    </div>
    <button className="subtle-btn" onClick={goToAll}><Globe2 size={14}/> Вся карта</button>
   </div>
  </div>
  <div
   ref={mapRef}
   className={`photo-map-canvas ${dragging?'is-dragging':''}`}
   onPointerDown={onPointerDown}
   onPointerMove={onPointerMove}
   onPointerUp={onPointerUp}
   onPointerCancel={onPointerUp}
   onLostPointerCapture={onPointerUp}
   onWheel={onWheel}
   onDoubleClick={(event:any)=>{event.preventDefault();zoomAt(event.clientX,event.clientY,clampMapZoom(view.zoom+1))}}
  >
   <div className="photo-map-tiles">
    {tiles.map(tile=><img key={tile.key} className="photo-map-tile" src={tile.url} alt="" draggable={false}
      style={{left:tile.left,top:tile.top,width:MAP_TILE_SIZE,height:MAP_TILE_SIZE}}
      onError={()=>setTileError(true)}/>)}
   </div>
   <div className="photo-map-markers">
    {inViewPoints.map((item:any)=><button
      key={item.key}
      className={`photo-map-marker ${item.count>1?'is-cluster':'is-photo'}`}
      style={{left:item.screen.left,top:item.screen.top}}
      title={item.count>1?`${item.count} объектов · ${item.label}`:item.samples?.[0]?.name||'Открыть фотографию'}
      onPointerDown={(event:any)=>event.stopPropagation()}
      onClick={(event:any)=>{event.stopPropagation();openMarker(item)}}
    >
      {item.thumbnail_url?<img src={item.thumbnail_url} alt="" draggable={false}/>:<ImageIcon size={18}/>}
      {item.count>1&&<span className="photo-map-marker-count">{item.count.toLocaleString('ru-RU')}</span>}
    </button>)}
   </div>
   <div className="photo-map-zoom">
    <button onPointerDown={(e:any)=>e.stopPropagation()} onClick={()=>changeZoom(1)} title="Приблизить"><Plus size={18}/></button>
    <button onPointerDown={(e:any)=>e.stopPropagation()} onClick={()=>changeZoom(-1)} title="Отдалить"><span className="map-minus">−</span></button>
   </div>
   <div className="photo-map-scale"><span>Масштаб {view.zoom}/19</span><i/><span>{mapData.scale_label||'Группы'}</span></div>

   {selected&&<div className="photo-map-selection" onPointerDown={(e:any)=>e.stopPropagation()}>
    <div className="photo-map-selection-head">
     <div><small>ПОДБОРКА НА КАРТЕ</small><b>{selected.count.toLocaleString('ru-RU')} {selected.count===1?'медиа':'медиа'} · {selected.label}</b></div>
     <button className="icon-btn" onClick={()=>setSelected(null)} title="Закрыть"><X size={16}/></button>
    </div>
    <div className="photo-map-selection-grid">
     {(selected.samples||[]).map((photo:any)=><a key={photo.id} href={photo.content_url||`/api/media/${photo.id}/content`} target="_blank" rel="noreferrer" className="photo-map-selection-item" title={photo.name} onClick={(e:any)=>e.stopPropagation()}>
      {photo.thumbnail_url?<img src={photo.thumbnail_url} alt="" loading="lazy"/>:<div className="photo-map-selection-placeholder"><ImageIcon size={18}/></div>}
      <span>{photo.name}</span>
      <small>{photo.taken_at?new Date(photo.taken_at).toLocaleDateString('ru-RU'):'Дата неизвестна'} · {photo.media_type==='video'?'Видео':'Фото'}</small>
     </a>)}
    </div>
    {selected.count>(selected.samples||[]).length&&<p className="photo-map-selection-note">Показаны последние {selected.samples.length} из {selected.count} объектов в этой точке/группе. Приблизь карту, чтобы разделить её на более мелкие группы.</p>}
    <div className="photo-map-selection-coords">{selected.lat.toFixed(5)}, {selected.lon.toFixed(5)}</div>
   </div>}

   {tileError&&<div className="photo-map-tile-warning">Не удалось загрузить часть картографических тайлов. Проверь подключение к интернету.</div>}
   {mapData.truncated&&<div className="photo-map-truncated">Показана часть точек для этой области. Приблизь карту, чтобы загрузить остальные.</div>}
   <div className="photo-map-attribution"><a href="https://www.openstreetmap.org/copyright" target="_blank" rel="noreferrer">© OpenStreetMap contributors</a></div>
   {!loading&&total===0&&<div className="photo-map-empty">
    <div className="photo-map-empty-icon"><MapPinned size={23}/></div>
    <b>В этой области нет медиа с GPS</b>
    <p>Перемести карту или нажми «Вся карта». Здесь отображаются фото и видео, у которых GPS удалось прочитать из EXIF; новые AI-анализы также получают координаты как контекст.</p>
   </div>}
  </div>
  <div className="map-footer">
   <span><MapPinned size={13}/>
    При отдалении отдельные снимки объединяются в региональные, городские и районные группы. Приблизь карту, чтобы раскрыть их.
   </span>
   <a href="https://www.openstreetmap.org/fixthemap" target="_blank" rel="noreferrer">Сообщить об ошибке карты</a>
  </div>
 </div>;
}

function CalendarPage({currentUser}:any){
 const [year,setYear]=useState(new Date().getFullYear());const [days,setDays]=useState<Record<string,number>>({});const [from,setFrom]=useState('');const [to,setTo]=useState('');const [files,setFiles]=useState<any[]>([]);const [selected,setSelected]=useState<any>(null);const [rangePage,setRangePage]=useState(1);const [rangePages,setRangePages]=useState(1);const [rangeTotal,setRangeTotal]=useState(0);const [busy,setBusy]=useState(false);const [month,setMonth]=useState(new Date().getMonth());
 useEffect(()=>{api.calendar(year).then(r=>setDays(r.days||{})).catch(()=>setDays({}))},[year]);
 const apply=async(a=from,b=to,p=1,append=false)=>{if(!a&&!b)return;setBusy(true);try{const r=await api.media(p,'all','',{from:a||undefined,to:b||undefined});setFiles(v=>append?[...v,...(r.items||[])]:r.items||[]);setRangePage(r.page||p);setRangePages(r.pages||1);setRangeTotal(r.total||0)}catch(e:any){if(!append)setFiles([])}finally{setBusy(false)}};
 const choose=(date:string)=>{if(!from||to){setFrom(date);setTo('');apply(date,'')}else{const a=date<from?date:from,b=date<from?from:date;setFrom(a);setTo(b);apply(a,b)}};
 const dateKey=(d:number)=>year+'-'+String(month+1).padStart(2,'0')+'-'+String(d).padStart(2,'0');const offset=(new Date(year,month,1).getDay()+6)%7;const count=new Date(year,month+1,0).getDate();
 const canManage=currentUser?.role==='owner'||currentUser?.role==='admin';const favorite=async(f:any)=>{try{const next=!f.is_favorite;await api.setMediaFavorite(f.id,next);const updated={...f,is_favorite:next};setFiles(v=>v.map(x=>x.id===f.id?updated:x));setSelected(updated)}catch(e:any){}};
 const quick=(kind:string)=>{const now=new Date();let a=new Date(now),b=new Date(now);if(kind==='week'){a.setDate(now.getDate()-((now.getDay()+6)%7));b.setDate(a.getDate()+6)}if(kind==='month'){a=new Date(now.getFullYear(),now.getMonth(),1);b=new Date(now.getFullYear(),now.getMonth()+1,0)}if(kind==='year'){a=new Date(now.getFullYear(),0,1);b=new Date(now.getFullYear(),11,31)}const fmt=(d:Date)=>d.getFullYear()+'-'+String(d.getMonth()+1).padStart(2,'0')+'-'+String(d.getDate()).padStart(2,'0');setFrom(fmt(a));setTo(fmt(b));setYear(a.getFullYear());setMonth(a.getMonth());apply(fmt(a),fmt(b))};
 return <><div className="timeline-hero"><div><div className="eyebrow">ПОИСК ВО ВРЕМЕНИ</div><h2>Хронология</h2><p>{Object.values(days).reduce<number>((a,b)=>a+Number(b),0)} медиа за {year} год</p></div><div className="timeline-year"><button className="icon-btn" onClick={()=>setYear(v=>v-1)}><ChevronLeft/></button><b>{year}</b><button className="icon-btn" onClick={()=>setYear(v=>v+1)}><ChevronRight/></button></div></div><div className="timeline-layout"><section className="timeline-calendar panel"><header><button className="icon-btn" onClick={()=>setMonth(v=>(v+11)%12)}><ChevronLeft/></button><h3>{new Date(year,month,1).toLocaleDateString('ru-RU',{month:'long',year:'numeric'})}</h3><button className="icon-btn" onClick={()=>setMonth(v=>(v+1)%12)}><ChevronRight/></button></header><div className="timeline-month-picker">{['Янв','Фев','Мар','Апр','Май','Июн','Июл','Авг','Сен','Окт','Ноя','Дек'].map((m,i)=><button className={i===month?'active':''} onClick={()=>setMonth(i)} key={m}>{m}</button>)}</div><div className="timeline-days">{['П','В','С','Ч','П','С','В'].map((d,i)=><b key={i}>{d}</b>)}{Array.from({length:offset},(_,i)=><span key={'e'+i}/>)}{Array.from({length:count},(_,i)=>{const d=i+1,k=dateKey(d),n=days[k]||0,active=from&&to?k>=from&&k<=to:k===from;return <button key={d} className={(n?'has-media ':'')+(active?'selected':'')} onClick={()=>choose(k)} title={n?n+' медиа':k}>{d}{n>0&&<i/>}</button>})}</div><small className="timeline-legend">Точки отмечают дни с медиа. Выбери начало и конец диапазона.</small></section><section className="timeline-controls panel"><div className="eyebrow">ВЫБРАННЫЙ ПЕРИОД</div><h3>{from?from+(to?' — '+to:''): 'Все даты'}</h3><div className="timeline-range-inputs"><label>С<input type="date" value={from} onChange={e=>setFrom(e.target.value)}/></label><label>По<input type="date" value={to} onChange={e=>setTo(e.target.value)}/></label></div><div className="timeline-presets"><button onClick={()=>quick('today')}>Сегодня</button><button onClick={()=>quick('week')}>Неделя</button><button onClick={()=>quick('month')}>Месяц</button><button onClick={()=>quick('year')}>Год</button></div><div className="inline-actions"><button className="primary-btn" onClick={()=>apply()} disabled={(!from&&!to)||busy}>Показать медиа</button><button className="subtle-btn" onClick={()=>{setFrom('');setTo('');setFiles([])}}>Сбросить</button></div></section></div><div className="section-row"><div><h3>Медиа за период</h3><p>{busy?'Загружаю…':rangeTotal+' элементов · страница '+rangePage+' из '+rangePages}</p></div></div>{files.length?<PhotoTiles items={files} onOpen={setSelected}/>:!busy&&<Empty icon={CalendarDays} title="Выбери период" desc="Календарь показывает даты с медиа и позволяет задать произвольный диапазон."/>}{rangePage<rangePages&&<div className="pagination"><button className="subtle-btn" disabled={busy} onClick={()=>apply(from,to,rangePage+1,true)}>Загрузить следующие 48</button></div>}{selected&&<PhotoViewer items={files} selected={selected} onClose={()=>setSelected(null)} onSelect={setSelected} onHide={async(f:any)=>{try{await api.setMediaHidden(f.id,true);setFiles(v=>v.filter(x=>x.id!==f.id));setSelected(null)}catch(e:any){}}} onFavorite={canManage?favorite:undefined} canManage={canManage}/>}</>;
}

function statusLabel(value:string){
 const labels:Record<string,string>={queued:'В очереди',processing:'Выполняется',completed:'Завершено',error:'Ошибка',cancelled:'Отменено',pending:'Ожидает',hashing:'Хеширование',starting:'Подготовка',metadata:'Метаданные',visual_analysis:'AI-анализ изображения',video_frames:'Извлечение кадров',transcription:'Распознавание речи',ocr:'Распознавание текста',summarization:'Сводка и структурирование',grouping:'Тематические группы',embedding:'Векторизация',graph:'Связи и граф',retry_wait:'Повторная попытка',waiting_for_resources:'Ожидание ресурсов',skipped_cached:'Уже обработан'};
 return labels[value]||value||'Неизвестно';
}
function Processing({status,notify}:any){
 const [jobs,setJobs]=useState<any[]>([]);
 const [totalJobs,setTotalJobs]=useState(0);
 const [jobCounts,setJobCounts]=useState<any>({});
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
 const [errorKind,setErrorKind]=useState<'ai'|'hash'>('ai');
 const [errorItems,setErrorItems]=useState<any[]>([]);
 const [errorTotal,setErrorTotal]=useState(0);
 const [errorLoading,setErrorLoading]=useState(false);
 const [errorMore,setErrorMore]=useState(false);
 const [stageSummaryOpen,setStageSummaryOpen]=useState(false);
 const [stageSummary,setStageSummary]=useState<any>(null);
 const [stageCatalogId,setStageCatalogId]=useState<number|null>(null);
 const [selectedStage,setSelectedStage]=useState(1);
 const [stageSummaryLoading,setStageSummaryLoading]=useState(false);
 const [stageRestartBusy,setStageRestartBusy]=useState(false);
 useEffect(()=>setControllerPaused(!!status.paused),[status.paused]);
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
  try{
   const [page,hashData,capabilityData,catalogData,auditData]=await Promise.all([
    api.jobs(0,Math.min(500,Math.max(100,jobs.length))),
    api.hashQueue(),
    api.processingCapabilities(),
    api.processingCatalogs(),
    api.hashAudit()
   ]);
   const items=Array.isArray(page)?page:(page.items||[]);
   const merged=[...items,...jobs.filter((j:any)=>!items.some((item:any)=>item.id===j.id))];
   setJobs(merged);
   const total=Number(page.total??items.length);
   setTotalJobs(total);
   setJobCounts(page.counts||{});
   setHasMore(!!page.has_more||total>merged.length);
   setHash(hashData||{running:false,current:null,counts:{}});
   setHashAudit(auditData||{missing_core_hashes:0,missing_perceptual_hashes:0,perceptual_enabled:false,perceptual_available:false});
   setCapabilities(capabilityData||null);
   setCatalogs(catalogData.items||[]);
   setCatalogCurrent(catalogData.current||null);
   if(typeof catalogData.paused==='boolean')setControllerPaused(catalogData.paused);
  }catch{}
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

 const openErrors=async(kind:'ai'|'hash')=>{
  setErrorKind(kind);setErrorOpen(true);setErrorLoading(true);setErrorItems([]);setErrorTotal(0);setErrorMore(false);
  try{
   const page=kind==='ai'?await api.jobs(0,200,'error'):await api.hashErrors(0,200);
   setErrorItems(page.items||[]);
   setErrorTotal(Number(page.total||0));
   setErrorMore(!!page.has_more);
  }catch(e:any){notify(e.message)}finally{setErrorLoading(false)}
 };
 const loadMoreErrors=async()=>{
  if(errorLoading||!errorMore)return;
  setErrorLoading(true);
  try{
   const page=errorKind==='ai'?await api.jobs(errorItems.length,200,'error'):await api.hashErrors(errorItems.length,200);
   setErrorItems(v=>[...v,...(page.items||[])]);
   setErrorMore(!!page.has_more);
  }catch(e:any){notify(e.message)}finally{setErrorLoading(false)}
 };
 const retryError=async(id:number)=>{
  try{await api.retryJob(id);notify('AI-задача поставлена повторно');await openErrors('ai');load()}
  catch(e:any){notify(e.message)}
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
  if(!await askConfirm(`Сбросить частичные результаты «${currentFile}» и запустить этот файл заново с этапа 1/7? Текущий вызов модели завершится на безопасной контрольной точке.`))return;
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
 const counts={
  queued:Number(jobCounts.queued??jobs.filter(j=>j.status==='queued').length),
  processing:Number(jobCounts.processing??jobs.filter(j=>j.status==='processing').length),
  completed:Number(jobCounts.completed??jobs.filter(j=>j.status==='completed').length),
  error:Number(jobCounts.error??jobs.filter(j=>j.status==='error').length)
 };
 const hashCounts=hash.counts||{};
 const paused=controllerPaused||!!hash.paused;
 const running=!!status.running||!!hash.running||paused||counts.processing>0;
 const stopping=!!status.stop_requested;
 const resources=capabilities?.resources||{};
 const policy=capabilities?.settings||{};
 const freeGpuMb=resources.gpu_total_mb!=null&&resources.gpu_used_mb!=null?Math.max(0,Number(resources.gpu_total_mb)-Number(resources.gpu_used_mb)):null;
 const gpuReserveMb=Number(policy.resource_gpu_free_mb??700);
 // Per-catalog processing status is refreshed by /processing/catalogs and is
 // authoritative over the global status snapshot, which may lag one poll behind.
 const current={...(status.current||{}),...(catalogCurrent||{})};
 const activeCatalog=catalogs.find((c:any)=>Number(c.id)===Number(current.catalog_id))||catalogs.find((c:any)=>c.is_current)||null;
 const queuedCatalogs=catalogs.filter((c:any)=>c.has_queue&&!c.is_current&&!c.is_ai_current&&!c.is_hash_current);
 const currentStageIndex=Number(current.stage_index||activeCatalog?.stage_index||0);
 const currentStageTotal=Number(current.stage_total||activeCatalog?.stage_total||7);
 const currentProgress=currentStageIndex?Math.max(0,Math.min(100,currentStageIndex/currentStageTotal*100)):0;
 const stageIsAi=!!(current.job_id&&current.stage&&current.stage!=='hashing');
 const stageIsHash=current.stage==='hashing'||(!stageIsAi&&!!hash.running);
 const stageIsOllama=current.stage==='waiting_for_ollama';
 const stageTitle=stageIsOllama
  ? 'Ollama недоступна — AI-очередь приостановлена'
  : stageIsAi
   ? `Этап ${currentStageIndex||1} · ${current.stage_label||statusLabel(current.stage)}`
   : stageIsHash?'Этап 1 · Индексация и хеширование':'Индексация и AI-обработка';
 const stageDescription=stageIsOllama
  ? (current.warning||'Проверяю адрес Ollama и установленные модели.')
  : stageIsAi
   ? `Каталог: ${current.catalog_name||activeCatalog?.name||'—'} · Файл: ${current.name||current.path||'—'} · Всего файлов: ${activeCatalog?.total??'—'}`
   : stageIsHash
    ? `Каталог: ${current.catalog_name||activeCatalog?.name||'—'} · ${hash.current?.path||'Подготовка файлов перед AI-анализом'}`
    : 'Подготовка файлов, контроль очереди и запуск AI-анализа.';
 const stageBadge=paused?'На паузе':stageIsOllama?'Ollama: проблема подключения':stageIsAi?'AI Worker активен':stageIsHash?'Hash Worker активен':'Ожидание';
 const stageBadgeClass=paused?'queued':(stageIsAi||stageIsHash)?'completed':'queued';

 const refreshStageSummary=async(catalogId:number)=>{
  setStageSummaryLoading(true);
  try{
   const result=await api.processingStageSummary(catalogId);
   setStageSummary(result);
   setSelectedStage((current:number)=>Math.min(7,Math.max(1,current)));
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
  if(!await askConfirm(`Повторно обработать ${candidates} уже начатых/завершённых файлов с этапа ${selectedStage}/7 — «${chosen?.label||'этап'}»? Новые файлы, которые ещё стоят в очереди на первом этапе, останутся на этапе 1. Предыдущие результаты сохранятся.`))return;
  setStageRestartBusy(true);
  try{
   const result=await api.restartFromStage(stageCatalogId,selectedStage);
   notify(result.message||'Каталог поставлен в очередь на повторный анализ');
   setStageSummaryOpen(false);
   await load();
  }catch(e:any){notify(e.message||'Не удалось перезапустить этап')}
  finally{setStageRestartBusy(false)}
 };

 return <>
  <div className="panel processing-stage-overview" style={{marginBottom:18,padding:20}}>
   <div className="panel-title">
    <div>
     <h3>{stageTitle}</h3>
     <p>{stageDescription}</p>
    </div>
    <div style={{display:'flex',gap:8,alignItems:'center',flexWrap:'wrap'}}>
     <button className="subtle-btn" onClick={openStageSummary}><Activity size={14}/> Сводка этапов</button>
     <span className={`badge ${stageBadgeClass}`}>{stageBadge}</span>
    </div>
   </div>
   {stageIsAi&&activeCatalog?
    <div className="stats-grid compact-stats">
     <Stat label="Ожидают AI" value={activeCatalog.ai_queued??0} sub="В очереди текущего каталога" icon={HardDrive}/>
     <Stat label="В работе AI" value={activeCatalog.ai_processing??0} sub="Активные AI-задачи" icon={Cpu} color="orange"/>
     <Stat label="Завершено AI" value={activeCatalog.ai_completed??0} sub={`Из ${activeCatalog.total??0} файлов каталога`} icon={CheckCircle2} color="green"/>
     <Stat label="Ошибки AI" value={activeCatalog.ai_error??0} sub="Нажми, чтобы увидеть детали" icon={AlertCircle} color="violet" onClick={()=>openErrors('ai')}/>
    </div>:
    <div className="stats-grid compact-stats">
     <Stat label="Ожидают хеширования" value={hashCounts.pending??0} sub="Очередь SQLite" icon={HardDrive}/>
     <Stat label="Хешируются" value={hashCounts.processing??0} sub="XXH3 + SHA-256 · CPU" icon={Shield} color="orange"/>
     <Stat label="Проверено" value={hashCounts.done??0} sub="Содержимое идентифицировано" icon={CheckCircle2} color="green"/>
     <Stat label="Ошибки хеширования" value={hashCounts.failed??0} sub="Нажми, чтобы увидеть детали" icon={AlertCircle} color="violet" onClick={()=>openErrors('hash')}/>
    </div>}
   {stageIsAi&&<div className="processing-stage-meta">
    <span>Текущий этап: <b>{current.stage_label||statusLabel(current.stage)}</b></span>
    <span><b>{currentStageIndex||1}/{currentStageTotal}</b></span>
   </div>}
   <div className="hash-backfill-row">
    <div>
     <b>Проверка полноты первого этапа</b>
     <small>
      Не хватает SHA-256 / XXH3: <strong>{Number(hashAudit.missing_core_hashes||0).toLocaleString('ru-RU')}</strong>
      {hashAudit.perceptual_enabled&&hashAudit.perceptual_available&&<> · pHash: <strong>{Number(hashAudit.missing_perceptual_hashes||0).toLocaleString('ru-RU')}</strong></>}
      {hashAudit.perceptual_enabled&&!hashAudit.perceptual_available&&<> · <strong>ImageHash не установлен — pHash недоступен</strong></>}
     </small>
     <small>SHA-256 / XXH3 и pHash считаются на CPU: это чтение файлов и компактное преобразование изображения. GPU остаётся для Vision и других AI-моделей.</small>
    </div>
    <button className="subtle-btn" onClick={rebuildMissingHashes} disabled={hashBackfillBusy||(!Number(hashAudit.missing_core_hashes||0)&&(!hashAudit.perceptual_enabled||!hashAudit.perceptual_available||!Number(hashAudit.missing_perceptual_hashes||0)))}>
     <RefreshCw size={14}/> {hashBackfillBusy?'Постановка…':'Досчитать недостающие хеши'}
    </button>
   </div>
   {(stageIsAi||stageIsHash)&&<div className="processing-stage-meta processing-stage-secondary">
    <span>{stageIsAi?'Хеширование выполняется отдельной очередью':'Текущий hash-файл'}</span>
    <span>{stageIsAi
      ? `${hashCounts.processing??0} выполняются · ${hashCounts.pending??0} ожидают · ${hashCounts.done??0} проверено`
      : (hash.current?.path||hash.current?.name||'Подготовка файлов')}</span>
   </div>}
   {stageIsAi&&<div className="progress-track processing-stage-progress"><i style={{width:currentProgress+'%'}}/></div>}
   <div className="hint-box" style={{marginTop:10}}>
    <Cpu size={16}/>
    <span>Ресурсы: CPU {resources.cpu_percent??'—'}% · RAM {resources.memory_percent??'—'}% · GPU {resources.gpu_used_mb!=null?`${resources.gpu_utilization_percent??'—'}% · ${resources.gpu_used_mb}/${resources.gpu_total_mb} MB`:'не обнаружен'} · свободно VRAM {freeGpuMb!=null?freeGpuMb+' MB':'—'} · резерв {gpuReserveMb} MB · нагрузка: {resources.pressure||'—'} · compute: {resources.compute_device_mode||'авто'}
    </span>
   </div>
   {resources.pressure==='critical'&&policy.pause_heavy_on_pressure!==false&&<div className="hint-box" style={{marginTop:9,border:'1px solid #9a5b32',background:'#a85c2018',color:'#f4c18b',alignItems:'flex-start'}}>
    <AlertCircle size={16}/>
    <span><b>Запуск новых тяжёлых задач приостановлен ограничителем ресурсов.</b><br/>
     {freeGpuMb!=null&&freeGpuMb<gpuReserveMb? `Свободно VRAM ${freeGpuMb} МБ, требуется резерв ${gpuReserveMb} МБ. `:''}
     Профиль «Сервер · автоматический» не отключает защиту от нехватки памяти. Освободи видеопамять или используй более лёгкую модель; снижать резерв ради обхода OOM не рекомендуется.
    </span>
   </div>}
   {!stageIsAi&&(hashCounts.failed||0)>0&&<button className="subtle-btn" onClick={retryAllHashes}>Повторить ошибки хеширования</button>}
  </div>

  <div className="processing-banner">
   <div className="processing-top">
    <div>
     <div className="eyebrow">AI TASK CONTROLLER</div>
     <h2>{running?(stopping?'Остановка после текущего этапа':paused?(current.waiting_for_pause||hash.current?.waiting_for_pause?'Обработка приостановлена':'Пауза запрошена · завершается текущая операция'):'Система обрабатывает файлы'):'Очередь AI ожидает задач'}</h2>
     <p>{current.catalog_name&&<><b>Каталог: {current.catalog_name}</b> · </>}{current.name||current.path||'Индексация и AI-анализ выполняются отдельными очередями.'}</p>
    </div>
    <div className="processing-buttons">
     {!running?<button className="primary-btn" onClick={()=>act('start')}><Play size={15}/> Старт</button>:paused?<button className="primary-btn" onClick={()=>act('resume')} disabled={stopping}><Play size={15}/> Продолжить</button>:<button className="subtle-btn" onClick={()=>act('pause')} disabled={stopping}><Pause size={15}/> Пауза</button>}
     {running&&current.job_id&&<button className="subtle-btn" onClick={restartCurrent} disabled={stopping}><RefreshCw size={14}/> Перезапустить файл</button>}
     {running&&<button className="subtle-btn danger-hover" onClick={()=>act('stop')} disabled={stopping}><Square size={15}/> {stopping?'Отменяется…':'Остановить'}</button>}
    </div>
   </div>
   {current.stage&&<div className="current-task">
    <div className="progress-meta">
     <span>Текущий этап: {current.stage_label||statusLabel(current.stage)}</span>
     <b>{currentStageIndex?currentStageIndex+'/7':statusLabel(current.stage)}</b>
    </div>
    <div className={`progress-track ${paused&&current.waiting_for_pause?'paused-progress':''}`}><i style={{width:currentProgress+'%'}}/></div>
    <small className="muted">Счётчик этапов показывает реальный шаг конвейера. Процент — доля пройденных этапов, а не оценка времени.</small>
   </div>}
  </div>

  <div className="panel" style={{padding:18,marginBottom:18}}>
   <div className="panel-title">
    <div><h3>Обработка по каталогам</h3><p>Запуск другого каталога возвращает текущий файл в очередь на ближайшей безопасной точке.</p></div>
    <button className="subtle-btn" onClick={load}><RefreshCw size={14}/> Обновить</button>
   </div>
   <div className="catalog-list" style={{marginTop:14}}>
    {queuedCatalogs.length===0?<Empty icon={FolderOpen} title="Очередь каталогов пуста" desc="Активный каталог отображается выше в AI TASK CONTROLLER. Здесь появятся только остальные каталоги, ожидающие запуска."/>:queuedCatalogs.map((c:any)=>{
     const queueCount=Number(c.hash_pending||0)+Number(c.ai_queued||0);
     const done=Number(c.ai_completed||0);
     const stageIndex=Math.max(1,Math.min(7,Number(c.stage_index||1)));
     const barWidth=stageIndex/7*100;
     const stateLabel=c.paused?'На паузе':'Ожидает запуска';
     return <div className="catalog-row" key={c.id} style={{alignItems:'flex-start'}}>
      <div className="catalog-icon"><FolderOpen size={18}/></div>
      <div className="catalog-info" style={{minWidth:0}}>
       <b>{c.name}</b>
       <small title={c.path}>{c.path}</small>
       <div style={{display:'flex',gap:12,flexWrap:'wrap',marginTop:7,fontSize:9,color:'#8b97aa'}}>
        <span>Хеши: {c.hash_done||0} готово · {c.hash_pending||0} в очереди · {c.hash_processing||0} сейчас</span>
        <span>AI: {c.ai_completed||0} готово · {c.ai_queued||0} в очереди · {c.ai_error||0} ошибок</span>
       </div>
       {queueCount>0&&<div className="catalog-current-stage">
        <div className="progress-meta"><span>{c.hash_pending?'Ожидает хеширования':'Ожидает AI-анализа'}</span><b>{c.stage_index||1}/7</b></div>
        <div className="progress-track"><i style={{width:barWidth+'%'}}/></div>
       </div>}
      </div>
      <div className="catalog-actions" style={{display:'flex',gap:6,flexWrap:'wrap',justifyContent:'flex-end'}}>
       <button className="primary-btn" onClick={()=>catalogAction(c.id,'start')}><Play size={13}/> Старт</button>
       <button className="subtle-btn danger-hover" onClick={()=>catalogAction(c.id,'cancel')}><X size={13}/> Отменить</button>
      </div>
      <span className="badge queued">{stateLabel}</span>
     </div>
    })}
   </div>
  </div>

  <div className="stats-grid compact-stats">
   <Stat label="В очереди AI" value={counts.queued} sub="Все ожидающие задачи" icon={Activity}/>
   <Stat label="В работе" value={counts.processing} sub="Активные задачи" icon={Zap} color="orange"/>
   <Stat label="Завершено" value={counts.completed} sub="Полный анализ и индексация" icon={CheckCircle2} color="green"/>
   <Stat label="Ошибки" value={counts.error} sub="Нажми, чтобы открыть список ошибок" icon={AlertCircle} color="violet" onClick={()=>openErrors('ai')}/>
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
         <b>{stage.index}. {stage.label}</b>
         <span className="badge">{stage.progress}%</span>
        </div>
        <div className="progress-track" style={{marginTop:9}}><i style={{width:`${stage.progress}%`}}/></div>
        <div style={{display:'flex',flexWrap:'wrap',gap:12,marginTop:8,fontSize:12,color:'var(--muted, #94a3b8)'}}>
         <span>Обработано: <b>{stage.processed}</b></span>
         <span>Осталось: <b>{stage.remaining}</b></span>
         <span>В очереди: <b>{stage.queued}</b></span>
         <span>В работе: <b>{stage.processing}</b></span>
         <span>Ошибки: <b>{stage.errors}</b></span>
         {Number(stage.skipped)>0&&<span>Пропущено: <b>{stage.skipped}</b></span>}
         {Number(stage.unverified)>0&&<span>Не проверено (старые задачи): <b>{stage.unverified}</b></span>}
        </div>
        {!!stage.error_samples?.length&&<div style={{marginTop:9,padding:9,borderRadius:8,background:'rgba(239,68,68,.08)',fontSize:11,color:'var(--muted, #94a3b8)'}}>
         {stage.error_samples.map((item:any,index:number)=><div key={index}><b>{item.file}:</b> {item.message}</div>)}
        </div>}
       </button>
      ))}
     </div>}
     <div style={{display:'flex',justifyContent:'space-between',alignItems:'center',gap:12,flexWrap:'wrap',marginTop:16}}>
      <small className="muted">Выбран этап {selectedStage}/7. Предыдущие результаты не удаляются.</small>
      <button className="primary-btn" onClick={restartFromSelectedStage} disabled={!stageSummary||stageRestartBusy||!stageCatalogId}>
       <RefreshCw size={14}/> {stageRestartBusy?'Постановка в очередь…':`Перезапустить с этапа ${selectedStage}`}
      </button>
     </div>
    </div>
   </section>
  </div>,document.body)}
  {errorOpen&&createPortal(<div className="modal-backdrop processing-error-backdrop" onClick={()=>setErrorOpen(false)}>
   <section className="detail-modal processing-error-modal" role="dialog" aria-modal="true" aria-labelledby="processing-error-title" onClick={(e:any)=>e.stopPropagation()}>
    <header className="processing-error-header">
     <div>
      <div className="eyebrow">{errorKind==='ai'?'AI TASK ERRORS':'HASH QUEUE ERRORS'}</div>
      <h2 id="processing-error-title">{errorKind==='ai'?'Ошибки AI-анализа':'Ошибки хеширования'}</h2>
      <p>Всего ошибок: {errorTotal}. Здесь показаны реальные сообщения worker, а не только счётчик.</p>
     </div>
     <button className="subtle-btn processing-error-close" onClick={()=>setErrorOpen(false)} aria-label="Закрыть окно ошибок"><X size={16}/></button>
    </header>
    {errorKind==='hash'&&errorTotal>0&&<div className="processing-error-toolbar"><button className="subtle-btn" onClick={retryAllHashes}>Повторить все ошибки хеширования</button></div>}
    <div className="processing-error-scroll">
     {errorLoading&&!errorItems.length?<div className="photos-loading">Загружаю список…</div>:!errorItems.length?<Empty icon={CheckCircle2} title="Ошибок нет" desc="В выбранной очереди нет задач со статусом error/failed."/>:
      <div className="processing-error-list">
       {errorItems.map((item:any)=><article className="processing-error-item" key={item.id}>
        <div className="processing-error-heading"><b>{item.file}</b><span className="badge error">{statusLabel(item.stage||'error')}</span></div>
        {item.path&&<small className="processing-error-path">{item.path}</small>}
        <pre>{item.error||'Worker не сохранил подробное сообщение ошибки.'}</pre>
        <div className="processing-error-footer"><small>Попыток: {item.attempts??'—'} · ID задачи: {item.id}</small>
         {errorKind==='ai'&&<button className="subtle-btn" onClick={()=>retryError(item.id)}>Повторить</button>}
        </div>
       </article>)}
      </div>}
     {errorMore&&<button className="subtle-btn processing-error-more" disabled={errorLoading} onClick={loadMoreErrors}>{errorLoading?'Загружаю…':'Показать следующие ошибки'}</button>}
    </div>
   </section>
  </div>,document.body)}
 </>;
}

function Models(){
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

function Graph(){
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

function AppearanceBackupSettings({notify}:any){
 const {prefs,setPrefs,importLocale,t}=useI18n();
 const [backup,setBackup]=useState<any>({enabled:false,destination:'',interval_hours:24,encrypt:false,retention_count:30});
 const [backupBusy,setBackupBusy]=useState(false);const [backupMessage,setBackupMessage]=useState('');
 useEffect(()=>{api.backupStatus().then(setBackup).catch((e:any)=>setBackupMessage(e.message))},[]);
 const saveBackup=async()=>{setBackupBusy(true);try{const password=backup.encrypt?await askInput('Пароль шифрования резервных копий. Он не сохраняется на диск; для автоматических копий введи его после каждого перезапуска сервера.'):'';if(backup.encrypt&&!password)return;const result=await api.saveBackupConfig({...backup,password:password||undefined});setBackup(result);setBackupMessage('Настройки резервного копирования сохранены.')}catch(e:any){setBackupMessage(e.message)}finally{setBackupBusy(false)}};
 const runBackup=async()=>{let password='';if(backup.encrypt){password=await askInput('Пароль для шифрования этой резервной копии:')||'';if(!password)return}setBackupBusy(true);try{const r=await api.createBackup(password);setBackupMessage(`Резервная копия создана: ${r.file} (${formatBytes(r.size_bytes)})`);setBackup(await api.backupStatus())}catch(e:any){setBackupMessage(e.message)}finally{setBackupBusy(false)}};
 const chooseLocale=async(file?:File)=>{if(!file)return;try{const parsed=JSON.parse(await file.text());const r=importLocale(parsed);notify(`Язык ${r.code} проверен: ${r.count} ключей.`)}catch(e:any){notify(`Файл локализации отклонён: ${e.message}`)}};
 return <>
 <div className="section-row"><div><h3>{t('settings.appearance')}</h3><p>Локальные настройки интерфейса сохраняются в этом браузере.</p></div></div>
 <div className="panel preference-panel"><div className="preference-grid"><label>{t('settings.language')}<select value={prefs.locale} onChange={e=>setPrefs({...prefs,locale:e.target.value})}><option value="ru">Русский</option><option value="en">English</option>{Object.keys(prefs.custom).filter(x=>!['ru','en'].includes(x)).map(x=><option key={x} value={x}>{x}</option>)}</select></label><label>{t('settings.theme')}<select value={prefs.theme} onChange={e=>setPrefs({...prefs,theme:e.target.value as any})}><option value="dark">Тёмная</option><option value="light">Светлая</option><option value="system">Как в системе</option></select></label><label>{t('settings.accent')}<div className="accent-picker"><input type="color" value={prefs.accent} onChange={e=>setPrefs({...prefs,accent:e.target.value})}/><code>{prefs.accent}</code><button className="subtle-btn" onClick={()=>setPrefs({...prefs,accent:'#8794ff'})}>Сбросить</button></div></label></div>
 <div className="locale-import"><div><b>Добавить свой язык</b><small>JSON с code и messages. Проверяются формат, типы значений и обязательные ключи.</small></div><label className="subtle-btn">Загрузить JSON<input type="file" accept="application/json,.json" hidden onChange={e=>chooseLocale(e.target.files?.[0])}/></label></div>
 <a className="text-link" href="/locales/ru.json" download>Скачать шаблон русской локализации</a>
 </div>
 <div className="section-row"><div><h3>{t('settings.backups')}</h3><p>Сохраняются настройки, база, группы, граф, векторные индексы и отпечатки медиа. Оригинальные фото и видео не копируются.</p></div></div>
 <div className="panel backup-panel"><label>Папка резервных копий<input value={backup.destination||''} placeholder="Например: E:\RoSH-Backups" onChange={e=>setBackup({...backup,destination:e.target.value})}/><small>Укажи отдельный диск или сетевой путь с достаточным местом.</small></label><div className="preference-grid"><label>Интервал автоматического бэкапа<select value={backup.interval_hours||24} onChange={e=>setBackup({...backup,interval_hours:Number(e.target.value)})}><option value={6}>Каждые 6 часов</option><option value={12}>Каждые 12 часов</option><option value={24}>Раз в сутки</option><option value={72}>Раз в 3 дня</option><option value={168}>Раз в неделю</option></select></label><label>Хранить последних копий<select value={backup.retention_count||30} onChange={e=>setBackup({...backup,retention_count:Number(e.target.value)})}><option value={7}>7 копий</option><option value={14}>14 копий</option><option value={30}>30 копий</option><option value={60}>60 копий</option><option value={100}>100 копий</option></select></label><label className="check-line"><input type="checkbox" checked={!!backup.enabled} onChange={e=>setBackup({...backup,enabled:e.target.checked})}/> Включить автоматические копии</label><label className="check-line"><input type="checkbox" checked={!!backup.encrypt} onChange={e=>setBackup({...backup,encrypt:e.target.checked})}/> Шифровать AES-256-GCM</label></div><div className="hint-box"><Shield size={16}/><span>Пароль шифрования не записывается в конфигурацию. При включённом шифровании автоматический бэкап работает, пока пароль остаётся в памяти процесса; после перезапуска его нужно ввести снова. Потерянный пароль восстановить невозможно.</span></div><div className="inline-actions"><button className="primary-btn" onClick={saveBackup} disabled={backupBusy}>Сохранить настройки бэкапов</button><button className="subtle-btn" onClick={runBackup} disabled={backupBusy||!backup.destination}>Создать копию сейчас</button></div><div className="backup-state"><small>Последняя копия: {backup.last_backup?new Date(backup.last_backup).toLocaleString():'ещё не создавалась'}</small><small>Состояние: {backup.running?'Выполняется':backup.enabled?'Автоматизация включена':'Выключено'}</small>{backup.last_error&&<small className="service-error">{backup.last_error}</small>}{backupMessage&&<small>{backupMessage}</small>}</div></div>
 </>;
}

function SettingsPage({notify,currentUser}:any){
  const settingsLocation=useLocation();const settingsNavigate=useNavigate();
  const settingsPath=settingsLocation.pathname;
  const [settingsTab,setSettingsTab]=useState<'general'|'appearance'|'modules'|'logs'>(settingsPath.includes('/appearance')?'appearance':settingsPath.includes('/plugins')?'modules':settingsPath.includes('/logs')?'logs':'general');
  const [settingsSubTab,setSettingsSubTab]=useState<'processing'|'privacy'|'server'>(settingsPath.includes('/privacy')?'privacy':settingsPath.includes('/server')||settingsPath.includes('/updates')?'server':'processing');
  const goSettings=(path:string)=>settingsNavigate(path);
  useEffect(()=>{setSettingsTab(settingsPath.includes('/appearance')?'appearance':settingsPath.includes('/plugins')?'modules':settingsPath.includes('/logs')?'logs':'general');setSettingsSubTab(settingsPath.includes('/privacy')?'privacy':settingsPath.includes('/server')||settingsPath.includes('/updates')?'server':'processing')},[settingsPath]);
  const [updatePrefs,setUpdatePrefs]=useState<any>({enabled:true,mode:'ask',current_version:'0.13.6'});const [updateBusy,setUpdateBusy]=useState(false);const [recovery,setRecovery]=useState<any>({auto_restart_after_crash:false,max_restarts_per_hour:5});const [recoveryBusy,setRecoveryBusy]=useState(false);const [updateCheck,setUpdateCheck]=useState<any>(null);
  const [info,setInfo]=useState<any>(null);const [service,setService]=useState<any>(null);const [menu,setMenu]=useState<any>(null);const [visualIndex,setVisualIndex]=useState<any>(null);const [nudeIndex,setNudeIndex]=useState<any>(null);
  const [cfg,setCfg]=useState<any>({compute_device_mode:'auto',enable_ocr:true,enable_face_detection:false,monitor_folders:true,auto_discover_folders:false,auto_ai_analysis:false,auto_create_groups:false,auto_fill_groups:false,auto_classify_adult:true,adult_shield_enabled:true,adult_password_required:false,low_resource_mode:true,full_scan_include_removable:true,discovery_throttle_ms:80,monitor_debounce_seconds:2,enable_scene_detection:true,enable_perceptual_hash:true,enable_nudenet:false,enable_siglip:false,pause_heavy_on_pressure:true,nudenet_threshold:.78,scene_detection_threshold:27});
  const [discovery,setDiscovery]=useState<any>({running:false,paused:false,roots:[],files_checked:0,added:0,skipped:0,errors:0});const [adult,setAdult]=useState<any>(null);
  const [busy,setBusy]=useState(false);const [message,setMessage]=useState('');const [network,setNetwork]=useState<any>({client_port:5173,api_port:8000,lan_enabled:false,lan_urls:[]});const [networkBusy,setNetworkBusy]=useState(false);const [networkMessage,setNetworkMessage]=useState('');const [serviceStopping,setServiceStopping]=useState(false);const [serviceStopError,setServiceStopError]=useState('');const [gpuInstallLogs,setGpuInstallLogs]=useState<string[]>([]);const [gpuInstallState,setGpuInstallState]=useState('');
  const isOwner=currentUser?.role==='owner';const canAdult=!!(adult?.can_view_adult||isOwner);
  const load=()=>{api.updateSettings().then((v:any)=>setUpdatePrefs({...v.settings,current_version:v.current_version,available_update:v.available_update})).catch(()=>{});api.recoverySettings().then(setRecovery).catch(()=>{});api.system().then(setInfo).catch(()=>{});api.modelConfig().then(setCfg).catch(()=>{});api.service().then(setService).catch(()=>{});api.contextMenu().then(setMenu).catch(()=>{});api.network().then(setNetwork).catch(()=>{});api.discoveryStatus().then(setDiscovery).catch(()=>{});api.adultStatus().then(setAdult).catch(()=>{});api.visualIndexStatus().then(setVisualIndex).catch(()=>{});api.nudenetStatus().then(setNudeIndex).catch(()=>{});};
  useEffect(()=>{load();const onProgress=(event:Event)=>setDiscovery((event as CustomEvent).detail||{});const onModule=(event:Event)=>{const e=(event as CustomEvent).detail||{};if(e.module_id==='pytorch_cuda'&&e.type==='module.install.log')setGpuInstallLogs(v=>[...v.slice(-119),e.line]);if(e.module_id==='pytorch_cuda'&&e.type==='module.install.done')setGpuInstallState(e.ok?'Подготовка PyTorch backend завершена. Перезапусти приложение для полной активации.':'Подготовка PyTorch backend завершилась ошибкой; смотри лог.')};window.addEventListener('rosh:discovery-progress',onProgress);window.addEventListener('rosh:module-event',onModule);const timer=window.setInterval(()=>{api.service().then(setService).catch(()=>{});api.adultStatus().then(setAdult).catch(()=>{});api.visualIndexStatus().then(setVisualIndex).catch(()=>{});api.nudenetStatus().then(setNudeIndex).catch(()=>{})},10000);return()=>{window.clearInterval(timer);window.removeEventListener('rosh:discovery-progress',onProgress);window.removeEventListener('rosh:module-event',onModule)}},[]);
  const save=async()=>{setBusy(true);try{const payload={...cfg};delete payload.presets;delete payload.adult_vault_password_set;if(!isOwner){delete payload.auto_classify_adult;delete payload.adult_classification_threshold;delete payload.adult_shield_enabled;delete payload.adult_password_required;delete payload.enable_nudenet}const updated=await api.saveModelConfig(payload);setCfg(updated);setMessage('Настройки сохранены. Изменения фонового наблюдения применены сразу.')}catch(e:any){setMessage(e.message)}finally{setBusy(false)}};
  const changeComputeMode=async(mode:string)=>{if(mode!=='cpu'&&!await askConfirm('GraphSieve проверит видеокарту и PyTorch. При совместимой NVIDIA заменит CPU-сборку на CUDA; если CUDA недоступна — сохранит или установит CPU-сборку. Это может скачать несколько гигабайт. Продолжить?'))return;setCfg((v:any)=>({...v,compute_device_mode:mode}));try{const updated=await api.saveModelConfig({...cfg,compute_device_mode:mode});setCfg(updated);setGpuInstallLogs([]);if(mode==='cpu'){setGpuInstallState('CPU-режим сохранён. Установленные пакеты не изменялись.')}else{setGpuInstallState('Проверяю видеокарту и подбираю PyTorch backend…');await api.installModule('pytorch_cuda');setGpuInstallState('Проверка backend завершена. Подробности — на странице «Модули» и в журнале установки. Перезапусти приложение для применения к уже загруженным моделям.')}}catch(e:any){setGpuInstallState(`Ошибка подготовки вычислительного backend: ${e.message}`);notify(e.message)}};
  const applyPreset=async(name:string)=>{setBusy(true);setMessage('');try{const updated=await api.setWorkloadPreset(name);setCfg(updated);setMessage(`Пресет «${updated.presets?.[name]?.label||name}» применён. Можешь изменить любой параметр вручную.`);api.discoveryStatus().then(setDiscovery)}catch(e:any){setMessage(e.message)}finally{setBusy(false)}};
  const applyNetwork=async()=>{setNetworkBusy(true);setNetworkMessage('');try{const saved=await api.saveNetwork({client_port:Number(network.client_port),api_port:Number(network.api_port),lan_enabled:!!network.lan_enabled});if(saved.restart_required){await api.restartService();setNetworkMessage('Настройки сохранены. Сервер перезапускается; адрес в браузере обновится автоматически.');const target=`${window.location.protocol}//${window.location.hostname}:${saved.client_port}`;window.setTimeout(()=>window.location.assign(target),5000)}else setNetworkMessage('Настройки уже применены.')}catch(e:any){setNetworkMessage(e.message||'Не удалось сохранить сетевые настройки')}finally{setNetworkBusy(false)}};
  const firewallAction=async(action:'enable'|'disable')=>{setNetworkBusy(true);try{const result=await api.firewall(action);setNetworkMessage(result.message||'Правило брандмауэра обновлено')}catch(e:any){setNetworkMessage(e.message)}finally{setNetworkBusy(false)}};
  const contextAction=async(action:'install'|'remove')=>{setBusy(true);try{const result=action==='install'?await api.installContextMenu():await api.uninstallContextMenu();setMenu(result);setMessage(action==='install'?'Команды добавлены в контекстное меню Проводника':'Команды удалены из контекстного меню Проводника')}catch(e:any){setMessage(e.message)}finally{setBusy(false)}};
  const saveUpdatePrefs=async()=>{setUpdateBusy(true);try{const saved=await api.saveUpdateSettings({enabled:!!updatePrefs.enabled,mode:updatePrefs.mode});setUpdatePrefs((v:any)=>({...v,...saved.settings}));notify('Настройки обновлений сохранены. Проверка выполняется раз в час.')}catch(e:any){notify(e.message)}finally{setUpdateBusy(false)}};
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
  const unlockVault=async()=>{try{if(!canAdult)throw new Error('Владелец не предоставил этому аккаунту доступ к 18+.');const password=adult?.password_required?await askInput('Пароль хранилища 18+ (минимум 12 символов):'):'';if(adult?.password_required&&password===null)return;await api.unlockAdult(password||'');setAdult(await api.adultStatus());notify('Хранилище 18+ открыто для этой сессии на 20 минут.')}catch(e:any){notify(e.message)}};
  const lockVault=async()=>{try{await api.lockAdult();setAdult(await api.adultStatus());notify('Хранилище 18+ заблокировано для этой сессии.')}catch(e:any){notify(e.message)}};
  const setVaultPassword=async()=>{const first=await askInput('Новый пароль хранилища 18+ (минимум 12 символов):');if(first===null)return;if(first.length<12){notify('Нужно минимум 12 символов.');return}const second=await askInput('Повтори пароль:');if(first!==second){notify('Пароли не совпадают.');return}try{await api.setAdultPassword(first);setAdult(await api.adultStatus());setCfg((v:any)=>({...v,adult_password_required:true}));notify('Пароль хранилища установлен.')}catch(e:any){notify(e.message)}};
  const clearVaultPassword=async()=>{if(!await askConfirm('Удалить пароль общего хранилища 18+? Парольные группы сохранят собственные пароли.'))return;try{await api.clearAdultPassword();setAdult(await api.adultStatus());setCfg((v:any)=>({...v,adult_password_required:false}));notify('Главный пароль хранилища удалён.')}catch(e:any){notify(e.message)}};
  const roots=discovery.roots||[];const rootProgress=roots.length?Math.max(0,Math.min(100,((Number(discovery.root_index||0)-1)/roots.length)*100)):0;
  const policy=(key:string,label:string,description:string,disabled=false)=><label className={`policy-toggle ${disabled?'is-disabled':''}`} key={key}><span><b>{label}</b><small>{description}</small></span><input type="checkbox" checked={!!cfg[key]} disabled={disabled} onChange={e=>setCfg((v:any)=>({...v,[key]:e.target.checked}))}/><i/></label>;
  const presetEntries=Object.entries(cfg.presets||{});
  return <div className="settings-root">
    <div className="settings-tabs" role="tablist" aria-label="Разделы настроек">
      <button role="tab" aria-selected={settingsTab==='general'} className={settingsTab==='general'?'active':''} onClick={()=>goSettings('/settings/general/processing')}><SlidersHorizontal size={15}/> Основные</button>
      <button role="tab" aria-selected={settingsTab==='appearance'} className={settingsTab==='appearance'?'active':''} onClick={()=>goSettings('/settings/appearance')}><Eye size={15}/> Внешний вид и бэкапы</button>
      <button role="tab" aria-selected={settingsTab==='modules'} className={settingsTab==='modules'?'active':''} onClick={()=>goSettings('/settings/plugins')}><Database size={15}/> Плагины и модули</button>
      <button role="tab" aria-selected={settingsTab==='logs'} className={settingsTab==='logs'?'active':''} onClick={()=>goSettings('/settings/logs')}><Activity size={15}/> Журнал событий</button>
    </div>
    {settingsTab==='appearance'&&<AppearanceBackupSettings notify={notify}/>}
    {settingsTab==='modules'&&<ModulesSettings notify={notify}/>}
    {settingsTab==='logs'&&<SystemLogsSettings/>}
    {settingsTab==='general'&&<>
    <div className="settings-subtabs" role="tablist"><button className={settingsSubTab==='processing'?'active':''} onClick={()=>goSettings('/settings/general/processing')}>Обработка и сканирование</button><button className={settingsSubTab==='privacy'?'active':''} onClick={()=>goSettings('/settings/general/privacy')}>Приватность и 18+</button><button className={settingsSubTab==='server'?'active':''} onClick={()=>goSettings('/settings/server')}>Сервер и обслуживание</button></div>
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
      {policy('low_resource_mode','Щадящий режим ресурсов','Пауза между задачами, увеличенные задержки сканера и последовательная обработка без параллельной нагрузки на GPU.')}
      {policy('full_scan_include_removable','Включать съёмные диски в полный поиск','USB-диски и другие локальные съёмные носители будут включены в обход, если Windows сообщает, что они доступны.')}
    </div>
    <div className="tuning-grid"><label className="model-config"><span>Задержка при обходе дисков: {cfg.discovery_throttle_ms??20} мс</span><small>Выше значение — меньше фоновой нагрузки, но сканирование дольше.</small><input className="range-control" type="range" min="0" max="1000" step="10" value={cfg.discovery_throttle_ms??20} style={{'--range-progress':`${Number(cfg.discovery_throttle_ms||0)/10}%`} as any} onChange={e=>setCfg((v:any)=>({...v,discovery_throttle_ms:Number(e.target.value)}))}/></label><label className="model-config"><span>Задержка после изменения файла: {Number(cfg.monitor_debounce_seconds??2).toFixed(1)} сек.</span><small>Система ждёт, пока копирование файла завершится, и не реагирует на каждую запись отдельно.</small><input className="range-control" type="range" min="0.5" max="10" step="0.5" value={cfg.monitor_debounce_seconds??2} style={{'--range-progress':`${((Number(cfg.monitor_debounce_seconds??2)-.5)/9.5)*100}%`} as any} onChange={e=>setCfg((v:any)=>({...v,monitor_debounce_seconds:Number(e.target.value)}))}/></label></div>
    <div className="section-row"><div><h3>Расширенная обработка медиа</h3><p>Необязательные детекторы и адаптивное управление ресурсами. Тяжёлые модели не скачиваются автоматически.</p></div></div>
    <div className="policy-grid">
      {policy('enable_scene_detection','PySceneDetect для видео','Определять границы сцен и анализировать репрезентативные кадры вместо равномерного просмотра всего видео.')}
      {policy('enable_perceptual_hash','Перцептивные хеши фотографий','Находить визуально похожие изображения, даже если они пережаты или изменены по размеру.')}
      {policy('enable_nudenet','Дополнительный NudeNet detector','Проверять отдельные кадры и изображения локальным детектором. Результат является сигналом для классификации, а не безошибочным вердиктом.',!isOwner)}
      {policy('enable_siglip','Мультимодальный SigLIP','Создавать отдельные визуальные эмбеддинги для поиска по смыслу изображения. Требует PyTorch и Transformers.')}
      {policy('pause_heavy_on_pressure','Приостанавливать тяжёлые задачи при высокой нагрузке','Планировщик учитывает CPU, RAM и свободную память NVIDIA GPU.')}
    </div>
    <div className="panel compute-mode-panel" style={{padding:18,marginTop:14}}>
      <div className="compute-panel-heading"><div className="compute-heading-icon"><Cpu size={19}/></div><div><b>Распределение вычислений</b><p>Выбери, где выполнять совместимые AI- и визуальные задачи. Хеширование SHA-256/XXH3 остаётся на CPU.</p></div></div>
      <div className="compute-mode-control"><label htmlFor="compute-device-mode">Устройство вычислений</label><select id="compute-device-mode" value={cfg.compute_device_mode||'auto'} onChange={e=>changeComputeMode(e.target.value)}>
        <option value="auto">Авто — по доступности и нагрузке</option><option value="gpu">GPU — предпочитать видеокарту</option><option value="cpu">CPU — только процессор</option><option value="balanced">Сбалансированно — учитывать свободные ресурсы</option>
      </select></div>
      <div className="compute-mode-notes"><div><b>Авто</b><span>Сам выбирает доступное устройство.</span></div><div><b>GPU</b><span>Строгий режим: несовместимые AI-задачи не должны незаметно переходить на CPU.</span></div><div><b>Сбалансированно</b><span>Сам подбирает backend: CUDA PyTorch для совместимой NVIDIA, CPU PyTorch при отсутствии или несовместимости CUDA.</span></div></div>
      <div className="compute-info"><Shield size={16}/><span>При выборе GPU/сбалансированного режима GraphSieve проверяет CUDA, при необходимости заменяет CPU PyTorch на CUDA wheel, а при неудаче восстанавливает CPU wheel. Установка видна в журнале «Модули». Ollama распределяет слои самостоятельно; whisper.cpp в текущей поставке — CPU-сборка.</span></div>
      {(gpuInstallState||gpuInstallLogs.length>0)&&<section className={`gpu-install-card ${gpuInstallState.startsWith('Ошибка')?'has-error':''}`}>
        <div className="gpu-install-head"><div className="gpu-install-icon"><Cpu size={18}/></div><div className="gpu-install-title"><b>Состояние GPU-режима</b><small>{gpuInstallState}</small></div><span className={`gpu-install-state ${gpuInstallState.startsWith('Ошибка')?'error':gpuInstallState.includes('сохранён')?'success':'pending'}`}>{gpuInstallState.startsWith('Ошибка')?'Ошибка':'Статус'}</span></div>
        {gpuInstallLogs.length>0&&<pre className="module-install-log">{gpuInstallLogs.join('\n')}</pre>}
      </section>}
    </div>
    <div className="tuning-grid"><label className="model-config"><span>Порог NudeNet: {Number(cfg.nudenet_threshold??.78).toFixed(2)}</span><input className="range-control" type="range" min="0.5" max="0.99" step="0.01" value={cfg.nudenet_threshold??.78} style={{'--range-progress':`${((Number(cfg.nudenet_threshold??.78)-.5)/.49)*100}%`} as any} onChange={e=>setCfg((v:any)=>({...v,nudenet_threshold:Number(e.target.value)}))}/></label><label className="model-config"><span>Порог смены сцены: {cfg.scene_detection_threshold??27}</span><input className="range-control" type="range" min="5" max="80" step="1" value={cfg.scene_detection_threshold??27} style={{'--range-progress':`${((Number(cfg.scene_detection_threshold??27)-5)/75)*100}%`} as any} onChange={e=>setCfg((v:any)=>({...v,scene_detection_threshold:Number(e.target.value)}))}/></label><label className="model-config"><span>Порог CPU: {cfg.resource_cpu_limit??88}%</span><small>При достижении этого уровня тяжёлые задачи ставятся на паузу.</small><input className="range-control" type="range" min="40" max="99" value={cfg.resource_cpu_limit??88} style={{'--range-progress':`${((Number(cfg.resource_cpu_limit??88)-40)/59)*100}%`} as any} onChange={e=>setCfg((v:any)=>({...v,resource_cpu_limit:Number(e.target.value)}))}/></label><label className="model-config"><span>Порог RAM: {cfg.resource_memory_limit??92}%</span><small>Пауза при нехватке оперативной памяти.</small><input className="range-control" type="range" min="50" max="99" value={cfg.resource_memory_limit??92} style={{'--range-progress':`${((Number(cfg.resource_memory_limit??92)-50)/49)*100}%`} as any} onChange={e=>setCfg((v:any)=>({...v,resource_memory_limit:Number(e.target.value)}))}/></label><label className="model-config"><span>Свободная VRAM для запуска: {cfg.resource_gpu_free_mb??700} МБ</span><small>Если свободной видеопамяти меньше, Worker ждёт.</small><input className="range-control" type="range" min="256" max="4000" step="128" value={cfg.resource_gpu_free_mb??700} style={{'--range-progress':`${((Number(cfg.resource_gpu_free_mb??700)-256)/3744)*100}%`} as any} onChange={e=>setCfg((v:any)=>({...v,resource_gpu_free_mb:Number(e.target.value)}))}/></label></div>
    <div className="hint-box"><Shield size={16}/><span>Для NudeNet и SigLIP установи дополнительные зависимости из backend/requirements-advanced.txt. Для SigLIP отдельно установи подходящую CUDA-сборку PyTorch. Перцептивные хеши и PySceneDetect устанавливаются вместе с основными зависимостями.</span></div>
    <div className="panel" style={{padding:18,marginTop:12}}><div className="panel-title"><div><b>Визуальный индекс SigLIP</b><p>Отдельная очередь эмбеддингов изображений, не запускающая повторно Whisper или Ollama Vision.</p></div><span className={`badge ${visualIndex?.running?'completed':'queued'}`}>{visualIndex?.running?'Worker активен':'Ожидание'}</span></div><div className="stats-grid compact-stats"><Stat label="Ожидают" value={visualIndex?.counts?.pending??0} sub="Визуальные эмбеддинги" icon={Images}/><Stat label="В работе" value={visualIndex?.counts?.processing??0} sub="SigLIP" icon={Cpu}/><Stat label="Готово" value={visualIndex?.counts?.done??0} sub="Доступны для поиска" icon={CheckCircle2} color="green"/><Stat label="Ошибки" value={visualIndex?.counts?.failed??0} sub="Нужна проверка" icon={AlertCircle} color="violet"/></div><div className="inline-actions"><button className="primary-btn" disabled={!cfg.enable_siglip||busy} onClick={async()=>{try{const r=await api.rebuildVisualIndex();notify(r.message);api.visualIndexStatus().then(setVisualIndex)}catch(e:any){notify(e.message)}}}>Построить / обновить визуальный индекс</button><button className="subtle-btn" onClick={()=>api.visualIndexStatus().then(setVisualIndex)}>Обновить статус</button></div><small>Модель: {visualIndex?.encoder?.model||cfg.siglip_model||'не загружена'} · Устройство: {visualIndex?.encoder?.device||cfg.siglip_device||'auto'}</small></div>
    <div className="panel" style={{padding:18,marginTop:12}}><div className="panel-title"><div><b>Отдельная очередь NudeNet</b><p>Проверяет уже проиндексированные фото и видео без повторного запуска Ollama Vision или Whisper. Положительные результаты скрываются как подозрительные до проверки.</p></div><span className={`badge ${nudeIndex?.running?'completed':'queued'}`}>{nudeIndex?.running?'Worker активен':'Ожидание'}</span></div><div className="stats-grid compact-stats"><Stat label="Ожидают" value={nudeIndex?.counts?.pending??0} sub="Детекция признаков" icon={Shield}/><Stat label="В работе" value={nudeIndex?.counts?.processing??0} sub="NudeNet" icon={Cpu}/><Stat label="Готово" value={nudeIndex?.counts?.done??0} sub="Проверено" icon={CheckCircle2} color="green"/><Stat label="Ошибки" value={nudeIndex?.counts?.failed??0} sub="Нужна проверка" icon={AlertCircle} color="violet"/></div><div className="inline-actions"><button className="primary-btn" disabled={!cfg.enable_nudenet||!isOwner||busy} onClick={async()=>{try{const r=await api.rebuildNudenet();notify(r.message);api.nudenetStatus().then(setNudeIndex)}catch(e:any){notify(e.message)}}}>Проверить существующие фото и видео</button><button className="subtle-btn" onClick={()=>api.nudenetStatus().then(setNudeIndex)}>Обновить статус</button></div><small>Детектор не подтверждает 18+ автоматически: он добавляет признак «подозрительное», требующий контекстной проверки.</small></div>

    <div className="settings-actions"><button className="primary-btn" onClick={save} disabled={busy}>{busy?'Сохраняю…':'Сохранить параметры работы'}</button><button className="subtle-btn" onClick={queuePending} disabled={busy}><Play size={14}/> Запустить AI-анализ ожидающих</button></div>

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
      <div className="policy-grid">{policy('adult_shield_enabled','Скрывать 18+ плашкой','Когда включено, файлы и группы 18+ остаются скрытыми. Снятие плашки действует только для аккаунтов с разрешением 18+ и может требовать пароль.',!isOwner)}{policy('auto_classify_adult','Автоматически находить 18+ при AI-анализе','Подозрительные совпадения скрываются до ручной проверки. Папки с явными маркерами 18+ закрываются независимо от AI.',!isOwner)}</div>
      {isOwner&&<label className="model-config adult-threshold"><span>Порог уверенности AI для подтверждения 18+: {Number(cfg.adult_classification_threshold??.86).toFixed(2)}</span><small>Ниже порога материал всё равно попадёт в «подозрительное» и останется скрытым до проверки.</small><input className="range-control" type="range" min="0.5" max="0.999" step="0.01" value={cfg.adult_classification_threshold??.86} style={{'--range-progress':`${((Number(cfg.adult_classification_threshold??.86)-.5)/.499)*100}%`} as any} onChange={e=>setCfg((v:any)=>({...v,adult_classification_threshold:Number(e.target.value)}))}/></label>}
      <div className="adult-vault-row"><div><b>{adult?.password_set?'Пароль хранилища установлен':'Пароль хранилища не установлен'}</b><small>{adult?.password_required?'Для открытия общего хранилища нужен пароль.':'Можно включить пароль отдельно от разрешений аккаунта.'}</small></div><div className="inline-actions">{adult?.password_set&&isOwner?<button className="subtle-btn danger-btn" onClick={clearVaultPassword}>Удалить пароль</button>:null}{isOwner&&<button className="subtle-btn" onClick={setVaultPassword}>{adult?.password_set?'Изменить пароль':'Установить пароль'}</button>}{canAdult&&<>{adult?.unlocked&&(adult?.shield_enabled||adult?.password_required)?<button className="subtle-btn" onClick={lockVault}><EyeOff size={14}/> Заблокировать</button>:<button className="primary-btn" onClick={unlockVault}><Eye size={14}/> Открыть 18+</button>}</>}</div></div>
      <div className="adult-security-note"><LockKeyhole size={15}/> Одного разрешения «может смотреть 18+» недостаточно для доступа к защищённой группе. У группы также действует собственное правило: владелец/админы, выбранные аккаунты или пароль. При отзыве разрешения сессии разблокировки удаляются.</div>
      <div className="settings-actions"><button className="primary-btn" onClick={save} disabled={busy||!isOwner}>{busy?'Сохраняю…':'Сохранить настройки приватности'}</button></div>
    </div>

    </>}
    {settingsSubTab==='server'&&<>
    <div className="section-row"><div><h3>Состояние системы</h3><p>Ресурсы и внутренние хранилища.</p></div></div>
    <div className="settings-list"><div className="settings-card"><div><b>Векторная база</b><p>{info?.qdrant_mode||'Проверка…'}</p></div><code>{info?.qdrant_local?'Embedded Qdrant':'Qdrant HTTP'}</code></div><div className="settings-card"><div><b>Графовая база</b><p>{info?.graph?.available?'Kuzu подключена':'Kuzu недоступна'}</p></div><code>{info?.graph?.error||'Граф знаний'}</code></div><div className="settings-card"><div><b>Свободное место на диске данных</b><p>{info?.disk?formatBytes(info.disk.free):'—'}</p></div><code>{info?.disk?formatBytes(info.disk.total):'—'} всего</code></div></div>

    <div className="section-row"><div><h3>Фоновая работа GraphSieve</h3><p>Управление службой приложения.</p></div></div>
    <div className="settings-card update-settings-card"><div className="service-control-copy"><b>Обновления GraphSieve</b><p>Проверка GitHub выполняется автоматически раз в час. Версия установлена: {updatePrefs.current_version||'—'}.</p><small>Источник: RomanKarb/GraphSieve · version.json</small></div><div className="update-controls"><label className="update-toggle"><span>Проверять обновления</span><span className="switch-control"><input type="checkbox" checked={!!updatePrefs.enabled} onChange={e=>setUpdatePrefs((v:any)=>({...v,enabled:e.target.checked}))} aria-label="Проверять обновления"/><span/></span></label><label className="update-mode-control">Режим<select value={updatePrefs.mode||'ask'} onChange={e=>setUpdatePrefs((v:any)=>({...v,mode:e.target.value}))}><option value="ask">Спрашивать перед обновлением</option><option value="auto">Автообновление через 5 минут</option></select></label><div className="inline-actions"><button className="subtle-btn" onClick={async()=>{setUpdateBusy(true);try{const result=await api.checkUpdatesNow();setUpdateCheck(result);if(result.available){setUpdatePrefs((v:any)=>({...v,available_update:result.manifest}));notify(result.message)}else notify(result.message)}catch(e:any){notify(e.message)}finally{setUpdateBusy(false)}}} disabled={updateBusy}>{updateBusy?'Проверяю…':'Проверить сейчас'}</button><button className="primary-btn" onClick={saveUpdatePrefs} disabled={updateBusy}>{updateBusy?'Сохраняю…':'Сохранить'}</button>{updatePrefs.available_update&&<button className="primary-btn" onClick={async()=>{if(!await askConfirm('Установить обновление GraphSieve? Служба временно перезапустится.'))return;setUpdateBusy(true);try{const result=await api.applyUpdate();notify(result.message||'Обновление запущено');window.setTimeout(()=>window.location.reload(),8000)}catch(e:any){notify(e.message)}finally{setUpdateBusy(false)}}} disabled={updateBusy}>Установить {updatePrefs.available_update.version}</button>}</div>{updateCheck&&<small>{updateCheck.message}</small>}</div></div>
    <div className="settings-card service-control"><div className="service-control-copy"><b>Автоматическое восстановление</b><p>Отдельный watchdog-процесс следит за диспетчером. Диспетчер дополнительно перезапускает упавший backend или frontend.</p><small>Защита от бесконечного цикла: максимум 5 перезапусков за час.</small></div><div className="inline-actions"><label className="switch-control"><input type="checkbox" checked={!!recovery.auto_restart_after_crash} onChange={e=>setRecovery((v:any)=>({...v,auto_restart_after_crash:e.target.checked}))}/><span/></label><button className="primary-btn" disabled={recoveryBusy} onClick={async()=>{setRecoveryBusy(true);try{const saved=await api.saveRecoverySettings(recovery);setRecovery(saved);notify(saved.auto_restart_after_crash?'Автовосстановление включено. Watchdog запустится/обновит режим.':'Автовосстановление выключено.')}catch(e:any){notify(e.message)}finally{setRecoveryBusy(false)}}}>{recoveryBusy?'Сохраняю…':'Сохранить'}</button></div></div>
    <div className="settings-card service-control"><div className="service-control-copy"><b>Служба приложения</b><p>{serviceStopping||service?.stopping?'Получена команда остановки. Закрываю backend и веб-интерфейс…':service?.orphaned?'Диспетчер не найден, но процессы ещё работают.':(service?.running||service?.manager_alive)?'Backend и React работают в фоне.':'Фоновый диспетчер не найден или приложение уже остановлено.'}</p><small>{service?.manager_pid?`PID диспетчера: ${service.manager_pid}`:'После запуска здесь появится PID службы.'}</small>{service?.error&&<small className="service-error">{service.error}</small>}</div><div className="inline-actions"><span className={`badge ${service?.orphaned?'queued':(service?.running||service?.manager_alive)&&!serviceStopping?'completed':'queued'}`}>{serviceStopping||service?.stopping?'Остановка…':service?.orphaned?'Без диспетчера':(service?.running||service?.manager_alive)?'Работает':'Не запущена'}</span><button className="subtle-btn" onClick={restartServiceAction} disabled={busy||serviceStopping}><RefreshCw size={14}/> Перезапустить</button><button className="subtle-btn danger-btn" onClick={stopService} disabled={busy||serviceStopping}><Square size={14}/> {serviceStopping?'Останавливаю…':'Остановить систему'}</button></div></div>
    {serviceStopError&&<div className="hint-box warning"><AlertCircle size={17}/><span>{serviceStopError}</span></div>}
    <div className="section-row"><div><h3>Локальная сеть и адрес сервера</h3><p>Открывай медиатеку с телефона, планшета и других компьютеров в домашней сети.</p></div></div>
    <div className="panel network-settings-card"><div className="network-header"><div className="network-icon"><Globe2 size={19}/></div><div><b>Доступ по локальной сети</b><small>Без проброса портов в интернет. Доступ защищён аккаунтами GraphSieve.</small></div><label className="switch-control"><input type="checkbox" checked={!!network.lan_enabled} onChange={e=>setNetwork({...network,lan_enabled:e.target.checked})}/><span/></label></div>
      <div className="network-fields"><label>Порт веб-клиента<input type="number" min="1024" max="65535" value={network.client_port??5173} onChange={e=>setNetwork({...network,client_port:e.target.value})}/><small>Адрес браузера и телефона.</small></label><label>Внутренний API-порт<input type="number" min="1024" max="65535" value={network.api_port??8000} onChange={e=>setNetwork({...network,api_port:e.target.value})}/><small>Backend за локальным прокси.</small></label></div>
      <div className="network-addresses"><b><Monitor size={14}/> На этом компьютере</b><code>http://127.0.0.1:{network.client_port||5173}</code></div>{network.lan_enabled&&<div className="network-addresses"><b><Smartphone size={14}/> Адреса для телефона и других устройств</b>{(network.lan_urls||[]).length?(network.lan_urls||[]).map((url:string)=><code key={url}>{url}</code>):<small>IP-адреса пока не обнаружены.</small>}</div>}
      <div className="network-warning"><LockKeyhole size={15}/><span>Не пробрасывай порты роутера в публичный интернет. Для доступа извне используй VPN и HTTPS.</span></div><div className="inline-actions network-actions"><button className="primary-btn" onClick={applyNetwork} disabled={networkBusy}>{networkBusy?'Применяю…':'Сохранить и перезапустить'}</button>{network.lan_enabled&&<button className="subtle-btn" onClick={()=>firewallAction('enable')} disabled={networkBusy}>Разрешить в Windows Firewall</button>}<button className="subtle-btn danger-btn" onClick={()=>firewallAction('disable')} disabled={networkBusy}>Закрыть правило Firewall</button></div>{networkMessage&&<div className="network-result">{networkMessage}</div>}
    </div>
    <div className="section-row"><div><h3>Контекстное меню Windows</h3><p>Добавляй папки и файлы из Проводника.</p></div></div>
    <div className="settings-card service-control"><div className="service-control-copy"><b>Интеграция с Проводником</b><p>{menu?.supported===false?'Доступно только в Windows.':menu?.installed?`Установлено команд: ${menu.items} из ${menu.total}.`:'Команды ещё не добавлены.'}</p><small>Папки, изображения, видео и фон текущей папки.</small></div><div className="inline-actions">{menu?.installed?<span className="badge completed">Установлено</span>:<span className="badge queued">Не установлено</span>}<button className="primary-btn" onClick={()=>contextAction('install')} disabled={busy||menu?.supported===false}><Command size={14}/> Добавить</button><button className="subtle-btn danger-btn" onClick={()=>contextAction('remove')} disabled={busy||!menu?.installed}><X size={14}/> Удалить</button></div></div>
    {message&&<div className="hint-box"><CheckCircle2 size={17}/><span>{message}</span></div>}
    <div className="section-row"><div><h3>Параметры анализа</h3><p>OCR и обнаружение лиц запускаются во время AI-обработки.</p></div></div>
    <div className="policy-grid">{policy('enable_ocr','OCR','Распознавать текст со скриншотов и фотографий. Нужен Tesseract.')} {policy('enable_face_detection','Обнаружение лиц','Локально определять области лиц без идентификации людей.')}</div>
    <div className="settings-actions"><button className="primary-btn" onClick={save} disabled={busy}>{busy?'Сохраняю…':'Сохранить настройки'}</button><button className="subtle-btn" onClick={load}><RefreshCw size={15}/> Обновить состояние</button></div>
    <div className="hint-box"><SlidersHorizontal size={17}/><span>Каталоги добавляются отдельно. Полный поиск использует список доступных дисков; мониторинг работает только для каталогов с включённым «Следить за новыми файлами».</span></div>
    </>}
    </>}
  </div>;
}

function SystemLogsSettings(){
 const [source,setSource]=useState('all');const [level,setLevel]=useState('all');const [items,setItems]=useState<any[]>([]);const [busy,setBusy]=useState(false);const [error,setError]=useState('');const [hasMore,setHasMore]=useState(true);const [total,setTotal]=useState(0);const loadingRef=useRef(false);const requestRef=useRef(0);
 const load=async(reset=false)=>{if((loadingRef.current&&!reset)||(!reset&&!hasMore))return;const requestId=++requestRef.current;loadingRef.current=true;setBusy(true);setError('');try{const offset=reset?0:items.length;const result=await api.systemLogs(source,level,100,offset);if(requestId!==requestRef.current)return;setItems(previous=>reset?(result.items||[]):[...previous,...(result.items||[])]);setTotal(result.total??result.count??0);setHasMore(Boolean(result.has_more));}catch(e:any){if(requestId===requestRef.current)setError(e.message||'Не удалось загрузить журнал')}finally{if(requestId===requestRef.current){loadingRef.current=false;setBusy(false)}}};
 useEffect(()=>{setItems([]);setTotal(0);setHasMore(true);void load(true)},[source,level]);
 const color=(value:string)=>value==='critical'||value==='crash'?'#ff6464':value==='error'?'#ff8585':value==='warning'?'#e7b45b':value==='debug'?'#8b95a8':'#79c8a4';
 return <section className="settings-log-page"><div className="section-row"><div><h3>Журнал событий GraphSieve</h3><p>События диспетчера, backend, frontend и watchdog. Категории: критическая ошибка, вылет, предупреждение, информация и отладка.</p></div><button className="subtle-btn" onClick={()=>void load(true)} disabled={busy}><RefreshCw size={14}/> Обновить</button></div><div className="panel" style={{padding:14}}><div className="preference-grid"><label>Источник<select value={source} onChange={e=>setSource(e.target.value)}><option value="all">Все процессы</option><option value="service">Диспетчер</option><option value="backend">Backend</option><option value="frontend">Frontend</option><option value="watchdog">Watchdog</option><option value="ollama">Ollama</option></select></label><label>Тип события<select value={level} onChange={e=>setLevel(e.target.value)}><option value="all">Все типы</option><option value="critical">Критическое</option><option value="crash">Вылет</option><option value="error">Ошибка</option><option value="warning">Предупреждение</option><option value="info">Информация</option><option value="debug">Отладка</option></select></label></div><div className="inline-actions"><span className="badge">Показано {items.length} из {total}</span><span className="badge">{busy?'Загрузка…':'Журнал обновлён'}</span></div>{error&&<div className="hint-box warning">{error}</div>}<div onScroll={e=>{const el=e.currentTarget;if(el.scrollHeight-el.scrollTop-el.clientHeight<120&&!busy&&hasMore)void load(false)}} style={{display:'grid',gap:6,marginTop:12,maxHeight:560,overflow:'auto'}}>{items.map((item,i)=><div key={item.id||i} style={{display:'grid',gridTemplateColumns:'90px 90px minmax(0,1fr)',gap:10,padding:'8px 10px',borderBottom:'1px solid var(--border)',fontSize:12}}><b style={{color:color(item.level)}}>{item.level.toUpperCase()}</b><span style={{color:'var(--muted)'}}>{item.source}</span><code style={{whiteSpace:'pre-wrap',overflowWrap:'anywhere'}}>{item.message}</code></div>)}{!items.length&&!busy&&!error&&<p>Записей пока нет. Если приложение вылетает до запуска backend, смотри service.log и watchdog.log — они находятся в .runtime/service.</p>}{busy&&<p style={{textAlign:'center',color:'var(--muted)'}}>Загружаю записи…</p>}{!busy&&hasMore&&items.length>0&&<button className="subtle-btn" onClick={()=>void load(false)}>Загрузить ещё</button>}{!hasMore&&items.length>0&&<p style={{textAlign:'center',color:'var(--muted)'}}>Все записи загружены</p>}</div></div></section>;
}

function ModulesSettings({notify}:any){
 const [data,setData]=useState<any>({modules:[],audio_engines:[],hardware:{}});const [busy,setBusy]=useState('');const [paths,setPaths]=useState<Record<string,string>>({});const [url,setUrl]=useState('http://127.0.0.1:11434');const [engine,setEngine]=useState('faster_whisper');const [installLogs,setInstallLogs]=useState<string[]>([]);const [modelCfg,setModelCfg]=useState<any>({whisper_model:'small'});
 const catalog=[
  {id:'ollama',title:'Ollama',kind:'service',group:'AI runtime',hint:'Локальный сервер LLM и Vision-моделей.',external_install:true},
  {id:'tesseract',title:'Tesseract OCR',kind:'binary',group:'OCR',hint:'Извлечение текста из изображений и скриншотов.',external_install:true},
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
  {id:'siglip',title:'SigLIP / Transformers',kind:'python',group:'AI runtime',hint:'Визуальные эмбеддинги и поиск по содержимому изображений.'},
  {id:'nudenet',title:'NudeNet',kind:'python',group:'Анализ медиа',hint:'Локальная классификация изображений 18+.'}
 ];
 const load=async(deep=false)=>{setBusy(deep?'scan':'');try{const r=deep?await api.scanModules():await api.modules();setData(r);const savedLogs=Object.entries(r.installations||{}).flatMap(([id,state]:any)=>(state.logs||[]).map((line:string)=>`[${id}] ${line}`));if(savedLogs.length)setInstallLogs(savedLogs.slice(-250));setUrl(r.ollama_url||'http://127.0.0.1:11434');setEngine(r.audio_engine||'faster_whisper');setPaths(Object.fromEntries((r.modules||[]).map((m:any)=>[m.id,m.path||''])));if(!r.modules?.length)notify('Сервер вернул пустой список модулей. Проверь API и журнал сервера.')}catch(e:any){notify('Не удалось получить статусы модулей: '+e.message)}finally{setBusy('')}};
 useEffect(()=>{load(false);api.modelConfig().then(setModelCfg).catch(()=>{});const onEvent=(event:any)=>{const e=event.detail||{};if(e.type==='module.install.log')setInstallLogs(v=>[...v.slice(-249),`[${e.module_id}] ${e.line}`]);if(e.type==='module.install.progress')setData((v:any)=>({...v,installations:{...(v.installations||{}),[e.module_id]:e.installation}}));if(e.type==='module.install.done'){setInstallLogs(v=>[...v.slice(-249),`[${e.module_id}] ${e.ok?'Установка завершена':'Ошибка установки'}`]);if(e.ok)load()}};window.addEventListener('rosh:module-event',onEvent);return()=>window.removeEventListener('rosh:module-event',onEvent)},[]);
 const discovered=data.modules||[];const modules=catalog.map(base=>({...base,...(discovered.find((m:any)=>m.id===base.id)||{}),installation:data.installations?.[base.id],id:base.id,title:base.title,group:base.group,hint:base.hint,installed:!!discovered.find((m:any)=>m.id===base.id)?.installed,managed:discovered.find((m:any)=>m.id===base.id)?.managed??base.kind==='python',removable:discovered.find((m:any)=>m.id===base.id)?.removable??base.kind==='python'}));
 const update=async(id:string,payload:any)=>{setBusy(id);try{const r=await api.updateModule(id,payload);setData(r);notify('Настройки модуля сохранены')}catch(e:any){notify(e.message)}finally{setBusy('')}};
 const install=async(id:string)=>{if(!await askConfirm('Установить модуль в локальное окружение GraphSieve? Python-зависимости попадут в backend/.venv, whisper.cpp — в .runtime/tools. Для системных приложений установщик может использовать winget.'))return;setBusy(id);setInstallLogs(v=>[...v,`[${id}] Запрос установки отправлен…`]);try{await api.installModule(id);await load();notify('Установка завершена. Подробный вывод — в журнале ниже.')}catch(e:any){notify(e.message)}finally{setBusy('')}};
 const remove=async(id:string)=>{if(!await askConfirm('Удалить управляемый модуль? Это может повлиять на другие функции, использующие эту зависимость.'))return;setBusy(id);try{setData(await api.uninstallModule(id));notify('Модуль удалён')}catch(e:any){notify(e.message)}finally{setBusy('')}};
 const applyAuto=async()=>{const r=data.hardware?.recommendations||{};setBusy('auto');try{await api.saveModelConfig({vision_model:r.vision,text_model:r.text,siglip_device:r.siglip_device,whisper_model:r.whisper});setModelCfg(await api.modelConfig());notify(`Автоподбор применён: Vision ${r.vision}, Whisper ${r.whisper}`)}catch(e:any){notify(e.message)}finally{setBusy('')}};
 const saveOllama=()=>update('ollama',{url});
 const saveAudio=async()=>{setBusy('audio');try{await update('vosk',{audio_engine:engine});await api.saveModelConfig({...modelCfg,whisper_model:modelCfg.whisper_model});notify('Аудиодвижок и модель сохранены')}finally{setBusy('')}};
 const groups=['AI runtime','OCR','Аудио','Видео','Хранилища и поиск','Анализ медиа'];
 const audioModels=['tiny','base','small','medium','large-v3','large-v3-turbo','distil-large-v3'];
 return <div className="modules-page">
  <div className="modules-intro panel"><div><div className="eyebrow">LOCAL RUNTIME MANAGER</div><h2>Модули и зависимости</h2><p>Полный каталог локальных инструментов. Проверяй установку, задавай пути, устанавливай компоненты в проект и управляй ими независимо друг от друга.</p></div><button className="primary-btn" onClick={()=>load(true)} disabled={!!busy}><RefreshCw size={15}/> {busy==='scan'?'Сканирую…':'Сканировать систему'}</button></div>
  <div className="hardware-summary panel"><div><b>Автоподбор под компьютер</b><small>CPU: {data.hardware?.cpu_count||'—'} потоков · RAM: {data.hardware?.ram_gb??'—'} ГБ · GPU: {data.hardware?.gpu||'не обнаружена'} · VRAM: {data.hardware?.vram_mb||0} МБ</small></div><button className="subtle-btn" onClick={applyAuto} disabled={!!busy}>Применить рекомендуемые модели</button></div>
  {groups.map(group=><section className="module-category" key={group}><div className="module-category-head"><h3>{group}</h3><span>{modules.filter((m:any)=>m.group===group).length} компонентов</span></div><div className="module-grid">{modules.filter((m:any)=>m.group===group).map((m:any)=><article className="module-card panel" key={m.id}><div className="module-head"><div><b>{m.title}</b><small>{m.kind==='python'?'Python · backend/.venv':m.kind==='service'?'Локальный сервис':'Внешний бинарный модуль'}</small></div><span className={`badge ${m.installed?(m.enabled===false?'queued':'completed'):'error'}`}>{m.installed?(m.enabled===false?'Отключён':'Обнаружен'):'Не установлен'}</span></div><p className="module-description">{m.hint}</p>{m.installation&&['running','failed','completed'].includes(m.installation.status)&&<div className={`module-install-state ${m.installation.status}`}><div className="section-row"><b>{m.installation.status==='running'?'Установка выполняется':m.installation.status==='completed'?'Установка завершена':'Ошибка установки'}</b><small>{Math.round(m.installation.progress||0)}%{m.installation.eta_seconds!=null&&m.installation.status==='running'?` · осталось ~${Math.ceil(m.installation.eta_seconds/60)} мин`:''}</small></div><div style={{height:6,background:'var(--border, rgba(148,163,184,.2))',borderRadius:99,overflow:'hidden'}}><div style={{height:'100%',width:`${Math.max(0,Math.min(100,m.installation.progress||0))}%`,background:'var(--accent, #e87932)',transition:'width .5s ease'}}/></div>{m.installation.error&&<small>{m.installation.error}</small>}</div>}{m.id!=='ollama'&&<label className="module-path">{m.kind==='python'?'Python-интерпретатор / окружение (для Vosk — папка языковой модели)':'Путь к установленному модулю / исполняемому файлу'}<input value={paths[m.id]||''} placeholder={m.path||'Автоопределение · можно указать свой путь'} onChange={e=>setPaths(v=>({...v,[m.id]:e.target.value}))}/></label>}<div className="module-source"><span>Источник: {m.source==='PATH'?'PATH':m.source==='common-path'?'Стандартный каталог':m.source==='custom'?'Пользовательский путь':m.source==='python'?'Python environment':m.source==='HTTP service'?'Локальный API':'не определён'}</span>{m.path&&<code title={m.path}>{m.path}</code>}</div><div className="module-actions">{m.id!=='ollama'&&<button className="subtle-btn" onClick={()=>update(m.id,{path:paths[m.id]||''})} disabled={!!busy}>Сохранить путь</button>}{m.installed&&m.removable&&m.managed&&<button className="subtle-btn danger-btn" onClick={()=>remove(m.id)} disabled={!!busy}>Удалить из проекта</button>}{m.installed&&m.enabled!==false&&<button className="subtle-btn" onClick={()=>update(m.id,{enabled:false})} disabled={!!busy}>Отключить</button>}{m.installed&&m.enabled===false&&<button className="subtle-btn" onClick={()=>update(m.id,{enabled:true})} disabled={!!busy}>Включить</button>}{!m.installed&&(m.managed||m.external_install||m.id==='whisper_cpp')&&<button className="primary-btn" onClick={()=>install(m.id)} disabled={!!busy}>{busy===m.id?'Установка…':'Установить в проект'}</button>}</div><small className="module-hint">{m.install_hint||m.hint}</small></article>)}</div></section>)}
  <section className="panel module-audio"><div className="section-row"><div><h3>Распознавание аудио</h3><p>Выбери движок и размер модели отдельно. Для Faster-Whisper доступны варианты от tiny до large-v3-turbo.</p></div></div><label>Движок транскрибации<select value={engine} onChange={e=>setEngine(e.target.value)}>{(data.audio_engines||[]).map((x:any)=><option key={x.id} value={x.id} disabled={!x.available}>{x.label} {x.available?'— установлен':'— сначала установи модуль'}</option>)}</select></label><div className="audio-model-settings"><label>Модель Whisper<select value={modelCfg.whisper_model||'small'} onChange={e=>setModelCfg((v:any)=>({...v,whisper_model:e.target.value}))}>{audioModels.map(m=><option key={m} value={m}>{m}</option>)}</select><small>large-v3 — максимум качества; large-v3-turbo — быстрее при близком качестве; small/medium — меньше VRAM.</small></label></div><div className="audio-engine-list">{(data.audio_engines||[]).map((x:any)=><div key={x.id}><b>{x.label}</b><small>{x.quality}</small></div>)}</div><button className="primary-btn" onClick={saveAudio} disabled={!!busy}>Сохранить аудиодвижок и модель</button></section>
  <section className="panel module-audio"><div className="section-row"><div><h3>Ollama и модели</h3><p>Адрес локального сервера моделей. Назначение Vision и текстовых моделей — во вкладке AI-модели.</p></div></div><label>URL Ollama<input value={url} onChange={e=>setUrl(e.target.value)} placeholder="http://127.0.0.1:11434"/></label><button className="primary-btn" onClick={saveOllama} disabled={!!busy}>Сохранить URL</button><small>Автоподбор: Vision {data.hardware?.recommendations?.vision||'—'} · текст {data.hardware?.recommendations?.text||'—'} · Whisper {data.hardware?.recommendations?.whisper||'—'}.</small></section>
  <section className="panel module-audio"><div className="section-row"><div><h3>Журнал установки в реальном времени</h3><p>Логи установщиков поступают по WebSocket, отдельно для каждого модуля.</p></div><button className="subtle-btn" onClick={()=>setInstallLogs([])}>Очистить</button></div><pre className="module-install-log">{installLogs.length?installLogs.join('\n'):'Пока нет активных установок.'}</pre></section>
  <div className="hint-box"><Shield size={16}/><span>Python-модули устанавливаются в backend/.venv, whisper.cpp — в .runtime/tools. Для Tesseract, FFmpeg и Ollama используется штатный Windows-установщик, если он доступен. Путь можно указать вручную, если приложение уже установлено.</span></div>
 </div>;
}
function ChatPage({notify}:any){const [message,setMessage]=useState('');const [history,setHistory]=useState<any[]>([]);const [busy,setBusy]=useState(false);const send=async()=>{const text=message.trim();if(!text||busy)return;setHistory(h=>[...h,{role:'user',text}]);setMessage('');setBusy(true);try{const r=await api.chat(text);setHistory(h=>[...h,{role:'assistant',text:r.answer,items:r.items||[],semantic:r.semantic_enabled}])}catch(e:any){notify(e.message);setHistory(h=>[...h,{role:'assistant',text:`Не удалось получить ответ: ${e.message}`,items:[]}])}finally{setBusy(false)}};return <div className="chat-layout"><div className="chat-intro"><div className="search-hero-icon"><MessageSquare size={22}/></div><h2>Поговори со своей медиатекой</h2><p>Ответы строятся по локально проиндексированным описаниям, OCR и транскрипциям.</p></div><div className="chat-messages">{history.length===0&&<div className="chat-empty"><b>Попробуй спросить:</b><div className="suggestions">{['Что есть про МЖД в 2023 году?','Найди видео, где говорят о поездке','Какие материалы относятся к лету?'].map(x=><button key={x} onClick={()=>setMessage(x)}>{x}</button>)}</div></div>}{history.map((m,i)=><div className={`chat-message ${m.role}`} key={i}><b>{m.role==='user'?'Ты':'GraphSieve'}</b><p>{m.text}</p>{m.items?.length>0&&<div className="chat-results">{m.items.slice(0,8).map((f:any)=><a href={f.content_url} target="_blank" rel="noreferrer" key={f.id}>{f.thumbnail_url?<img src={f.thumbnail_url}/>:<ImageIcon size={22}/>}<span>{f.name}</span></a>)}</div>}</div>)}{busy&&<div className="chat-message assistant"><b>GraphSieve</b><p>Ищу материалы и собираю контекст…</p></div>}</div><div className="chat-input"><textarea value={message} onChange={e=>setMessage(e.target.value)} onKeyDown={e=>{if(e.key==='Enter'&&!e.shiftKey){e.preventDefault();send()}}} placeholder="Спроси что-нибудь о фотографиях и видео…"/><button className="primary-btn" onClick={send} disabled={busy||!message.trim()}>{busy?'Думаю…':'Отправить'}</button></div></div>}


function DuplicatesPage({notify,currentUser}:any){
 const canManage=currentUser?.role==='owner'||currentUser?.role==='admin';
 const [data,setData]=useState<any>({groups:[],total_groups:0});const [busy,setBusy]=useState(false);const [mediaId,setMediaId]=useState('');const [visual,setVisual]=useState<any>(null);const [visualBusy,setVisualBusy]=useState(false);
 const load=()=>{setBusy(true);api.duplicates().then(setData).catch((e:any)=>notify(e.message)).finally(()=>setBusy(false))};
 useEffect(()=>{load()},[]);
 const findVisual=async()=>{const id=Number(mediaId);if(!Number.isInteger(id)||id<=0){notify('Введи корректный ID фотографии из библиотеки.');return}setVisualBusy(true);try{setVisual(await api.visualDuplicates(id,8))}catch(e:any){notify(e.message);setVisual(null)}finally{setVisualBusy(false)}};
 return <>
  <div className="hint-box"><Copy size={17}/><span>Точные дубликаты определяются по SHA-256. Визуально похожие фотографии ищутся отдельно по perceptual hash. Ни один файл не удаляется и не объединяется автоматически.</span></div>
  <div className="section-row"><div><h3>Визуально похожие фотографии</h3><p>Введи ID изображения, чтобы найти пережатые, изменённые или почти одинаковые копии.</p></div></div>
  <div className="panel" style={{padding:18}}><div className="inline-actions"><input type="number" min="1" value={mediaId} onChange={e=>setMediaId(e.target.value)} placeholder="ID фотографии"/><button className="primary-btn" onClick={findVisual} disabled={visualBusy||!mediaId}>{visualBusy?'Ищу…':'Найти похожие'}</button>{canManage&&<button className="subtle-btn" onClick={async()=>{try{const r=await api.buildPerceptualHashes();notify(r.message)}catch(e:any){notify(e.message)}}}>Построить pHash для старых фото</button>}</div><small>Требуется включённый perceptual hash. Для старых фото можно построить pHash отдельно, без повторного AI-анализа. Порог сходства — 8 бит по умолчанию.</small>
   {visual&&<><div className="section-row"><div><h3>Результаты для {visual.source?.name||`файла #${mediaId}`}</h3><p>{visual.matches?.length||0} похожих материалов · проверено кандидатов: {visual.candidate_count}</p></div></div><div className="media-grid">{(visual.matches||[]).map((match:any)=><a className="media-card search-result-card" href={match.media.content_url} target="_blank" rel="noreferrer" key={match.media.id}><div className="media-thumb">{match.media.thumbnail_url?<img src={match.media.thumbnail_url}/>:<ImageIcon/>}</div><div className="media-meta"><b>{match.media.name}</b><small>{match.media.path}</small><small>Расстояние: {match.distance}/64 · сходство {Math.round(match.similarity*100)}%</small></div></a>)}</div>{!visual.matches?.length&&<p>Похожих изображений не найдено.</p>}</>}
  </div>
  <div className="section-row"><div><h3>Одинаковое содержимое</h3><p>{data.total_groups||0} групп точных дубликатов</p></div><button className="subtle-btn" onClick={load} disabled={busy}><RefreshCw size={15}/> Обновить</button></div>
  {data.groups?.length?data.groups.map((group:any)=><section className="panel duplicate-group" key={group.sha256}><div className="duplicate-head"><b>{group.count} одинаковых файла</b><small>SHA-256 · {group.sha256}</small></div><div className="duplicate-items">{group.items.map((f:any)=><a href={f.content_url} target="_blank" rel="noreferrer" key={f.id}><span className="duplicate-thumb">{f.thumbnail_url?<img src={f.thumbnail_url}/>:<ImageIcon size={20}/>}</span><span><b>{f.name}</b><small>{f.path}</small><small>{f.size?formatBytes(f.size):'—'} · ID {f.id}{f.duplicate_of?` · копия файла #${f.duplicate_of}`:' · оригинальная запись'}</small></span></a>)}</div></section>):<Empty icon={Copy} title={busy?'Проверяю…':'Дубликаты не найдены'} desc="После анализа файлов система автоматически сравнит их SHA-256."/>}
 </>;
}

function FacesPage({notify}:any){const [data,setData]=useState<any>({items:[],enabled:false});const load=()=>api.faces().then(setData).catch((e:any)=>notify(e.message));useEffect(()=>{load()},[]);return <><div className="hint-box"><UserRound size={17}/><span>Функция обнаруживает прямоугольные области лиц локально через OpenCV. Она не устанавливает личности и не объединяет людей между фотографиями в надёжные профили.</span></div>{!data.enabled&&<div className="hint-box warning"><AlertCircle size={17}/><span>Обнаружение лиц выключено. Включи его в настройках, затем повторно обработай фотографии.</span></div>}<div className="section-row"><div><h3>Фотографии с обнаруженными лицами</h3><p>{data.items?.length||0} проиндексированных файлов</p></div><button className="subtle-btn" onClick={load}><RefreshCw size={15}/> Обновить</button></div><div className="media-grid">{(data.items||[]).map((f:any)=><a className="media-card" href={f.content_url} target="_blank" rel="noreferrer" key={f.id}><div className="media-thumb">{f.thumbnail_url?<img src={f.thumbnail_url}/>:<UserRound/>}</div><div className="media-meta"><b>{f.name}</b><small>{f.face_count} областей лица</small></div></a>)}</div></>}

export default function App(){return <I18nProvider><BrowserRouter><AppShell/></BrowserRouter></I18nProvider>}
