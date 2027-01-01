// SPDX-License-Identifier: GPL-3.0-only
import {useCallback,useEffect,useMemo,useRef,useState} from 'react';
import {Activity,Check,Clipboard,Copy,ExternalLink,Folder,Lock,RefreshCw,Shield,Terminal,Trash2,WandSparkles,Wifi} from 'lucide-react';
import {api} from '../lib/api';

type MCPConfig = {
  mcp_enabled: boolean;
  hide_nsfw: boolean;
  allow_image_preview: boolean;
  allowed_folders: string[];
  tools_permissions: Record<string, boolean>;
};
type MCPFolder = {id:number;name:string;path:string};
type MCPTool = {name:string;description:string};
type MCPGroup = {key:string;label:string;default_enabled:boolean;tools:MCPTool[]};
type MCPInfo = {
  server:{running:boolean;enabled:boolean;status:string;transport:string};
  sse_url:string;
  streamable_http_url:string;
  python_executable:string;
  project_root:string;
  backend_root:string;
  folders:MCPFolder[];
  tool_groups:MCPGroup[];
};
type MCPLog = {
  id:number;
  timestamp:string|null;
  tool_name:string;
  arguments:Record<string,unknown>;
  status:'allowed'|'denied'|'error';
  execution_time_ms:number;
};

const defaultConfig:MCPConfig = {
  mcp_enabled:true,
  hide_nsfw:true,
  allow_image_preview:true,
  allowed_folders:[],
  tools_permissions:{},
};

function Switch({checked,onChange,disabled=false}:{checked:boolean;onChange:(value:boolean)=>void;disabled?:boolean}){
  return <button type="button" className={`mcp-switch ${checked?'is-on':''}`} role="switch" aria-checked={checked} disabled={disabled} onClick={()=>onChange(!checked)}><i/></button>;
}

function statusLabel(status:string){
  if(status==='allowed')return 'Разрешено';
  if(status==='denied')return 'Заблокировано';
  return 'Ошибка';
}

export function MCPSettingsPage({notify}:{notify:(message:string)=>void}){
  const [info,setInfo]=useState<MCPInfo|null>(null);
  const [config,setConfig]=useState<MCPConfig>(defaultConfig);
  const [logs,setLogs]=useState<MCPLog[]>([]);
  const [busy,setBusy]=useState<'load'|'clear'|''>('');
  const savedConfigRef=useRef('');
  const [transport,setTransport]=useState<'sse'|'stdio'>('sse');
  const [loadError,setLoadError]=useState('');

  const refresh=useCallback(async(showMessage=false)=>{
    try{
      const [settingsResult,logsResult]=await Promise.all([api.mcpSettings(),api.mcpLogs()]);
      setInfo(settingsResult);
      const normalized={...defaultConfig,...settingsResult.settings,tools_permissions:{...settingsResult.settings?.tools_permissions}};
      setConfig(normalized);
      savedConfigRef.current=JSON.stringify(normalized);
      setLogs(Array.isArray(logsResult)?logsResult:[]);
      setLoadError('');
      if(showMessage)notify('Настройки MCP и журнал обновлены.');
    }catch(error:any){
      setLoadError(error?.message||'Не удалось загрузить параметры MCP.');
    }
  },[notify]);

  useEffect(()=>{
    let active=true;
    const load=async()=>{
      try{
        const [settingsResult,logsResult]=await Promise.all([api.mcpSettings(),api.mcpLogs()]);
        if(!active)return;
        setInfo(settingsResult);
        const normalized={...defaultConfig,...settingsResult.settings,tools_permissions:{...settingsResult.settings?.tools_permissions}};
        setConfig(normalized);
        savedConfigRef.current=JSON.stringify(normalized);
        setLogs(Array.isArray(logsResult)?logsResult:[]);
        setLoadError('');
      }catch(error:any){
        if(active)setLoadError(error?.message||'Не удалось загрузить параметры MCP.');
      }
    };
    void load();
    const timer=window.setInterval(()=>{void api.mcpLogs().then((items:any)=>{if(active)setLogs(Array.isArray(items)?items:[])}).catch(()=>{})},4000);
    return()=>{active=false;window.clearInterval(timer)};
  },[]);

  useEffect(()=>{
    if(!savedConfigRef.current)return;
    const snapshot=JSON.stringify(config);
    if(snapshot===savedConfigRef.current)return;
    const timer=window.setTimeout(async()=>{
      setBusy('load');
      try{
        const result=await api.saveMcpSettings(config);
        const normalized={...defaultConfig,...result.settings,tools_permissions:{...result.settings?.tools_permissions}};
        savedConfigRef.current=JSON.stringify(normalized);
        setConfig(normalized);
      }catch(error:any){
        notify(error?.message||'Не удалось обновить настройки MCP.');
      }finally{setBusy('')}
    },350);
    return()=>window.clearTimeout(timer);
  },[config,notify]);

  const copyText=async(value:string,success:string)=>{
    try{
      await navigator.clipboard.writeText(value);
      notify(success);
    }catch{
      notify('Браузер запретил доступ к буферу обмена. Разреши Clipboard API для этой страницы.');
    }
  };

  const configJson=useMemo(()=>{
    if(!info)return '';
    const server=transport==='sse'
      ? {url:info.sse_url}
      : {
          command:info.python_executable,
          args:['-m','app.mcp_server'],
          env:{PYTHONPATH:info.backend_root},
        };
    return JSON.stringify({mcpServers:{graphsieve:server}},null,2);
  },[info,transport]);

  const agentPrompt=useMemo(()=>{
    if(!info)return '';
    return [
      'Ты настраиваешь локальную интеграцию Model Context Protocol для GraphSieve.',
      '',
      'Подключение GraphSieve:',
      `- SSE endpoint: ${info.sse_url}`,
      `- Streamable HTTP endpoint: ${info.streamable_http_url}`,
      `- Python: ${info.python_executable}`,
      `- Backend / cwd: ${info.backend_root}`,
      `- Project root: ${info.project_root}`,
      '',
      'Сначала проверь существующую конфигурацию MCP-клиента. Добавь сервер с именем "graphsieve", не удаляя остальные серверы.',
      'Вариант SSE для mcp.json:',
      JSON.stringify({mcpServers:{graphsieve:{url:info.sse_url}}},null,2),
      '',
      'Вариант локального stdio для mcp.json:',
      JSON.stringify({mcpServers:{graphsieve:{command:info.python_executable,args:['-m','app.mcp_server'],env:{PYTHONPATH:info.backend_root}}}},null,2),
      '',
      'GraphSieve — локальный интеллектуальный архив фотографий и видео. Доступные возможности:',
      '- гибридный поиск по названиям, описаниям, OCR, транскрибациям Whisper и эмбеддингам Ollama/Qdrant;',
      '- визуальный поиск SigLIP 2 по содержимому изображений и видеоматериалов;',
      '- полные метаданные, EXIF, semantic_note, распознанные лица и кластеры людей;',
      '- граф связей KùzuDB: люди, темы, группы, события, места и похожие файлы;',
      '- очередь локального AI-пайплайна и безопасный экспорт оригиналов.',
      '',
      'Правила работы:',
      '1. В начале новой задачи вызови get_library_stats, чтобы понять состав доступной библиотеки и состояние очереди.',
      '2. Затем сформулируй конкретный запрос и вызови search_media. Для уточнения используй get_media_details и explore_graph_connections.',
      '3. Вызывай read_media_preview только для небольшого числа уже отобранных результатов, когда нужно визуально проверить конкретный кадр или изображение.',
      '4. Учитывай текущие MCP permissions, hide_nsfw, allowed_folders и allow_image_preview. Не пытайся обходить запреты или читать скрытые каталоги.',
      '5. Инструменты редактирования и системных действий могут быть выключены. При Access denied сообщи об ограничении и продолжай только разрешёнными инструментами.',
      '6. Не изменяй и не перемещай оригиналы. Экспорт используй только по явной просьбе пользователя.',
      '',
      'Настрой подключение в поддерживаемом клиенте (Claude Desktop, Cursor, Copilot или другом MCP-клиенте). Сохрани текущие настройки клиента и проверь доступность инструмента get_library_stats.',
      'Важно: HTTP-транспорты GraphSieve принимают подключения только с localhost. Для удалённого агента используй stdio на компьютере с запущенным GraphSieve или настрой защищённый локальный туннель самостоятельно.'
    ].join('\n');
  },[info]);

  const setTool=(name:string,enabled:boolean)=>{
    setConfig(current=>({...current,tools_permissions:{...current.tools_permissions,[name]:enabled}}));
  };
  const setGroup=(group:MCPGroup,enabled:boolean)=>{
    setConfig(current=>({
      ...current,
      tools_permissions:{
        ...current.tools_permissions,
        ...Object.fromEntries(group.tools.map(tool=>[tool.name,enabled])),
      },
    }));
  };

  const allFolders= !config.allowed_folders.length;
  const chooseAllFolders=()=>{
    setConfig(current=>({...current,allowed_folders:[]}));
  };
  const chooseSelectedFolders=()=>{
    if(!config.allowed_folders.length){
      setConfig(current=>({...current,allowed_folders:(info?.folders||[]).map(folder=>folder.path)}));
    }
  };
  const toggleFolder=(path:string,enabled:boolean)=>{
    setConfig(current=>{
      const selected=new Set(current.allowed_folders.length?current.allowed_folders:(info?.folders||[]).map(folder=>folder.path));
      if(enabled)selected.add(path);else selected.delete(path);
      if(selected.size===0){
        notify('Нужно оставить хотя бы один каталог. Пустой список означает «Все каталоги».');
        return current;
      }
      return {...current,allowed_folders:Array.from(selected)};
    });
  };

  const clearLogs=async()=>{
    if(!window.confirm('Очистить весь журнал MCP?'))return;
    setBusy('clear');
    try{await api.clearMcpLogs();setLogs([]);notify('Журнал MCP очищен.')}
    catch(error:any){notify(error?.message||'Не удалось очистить журнал.')}
    finally{setBusy('')}
  };

  const folderChecked=(path:string)=>{
    if(!config.allowed_folders.length)return true;
    return config.allowed_folders.includes(path);
  };

  return <div className="mcp-page">
    <div className="mcp-heading">
      <div>
        <div className="eyebrow">MODEL CONTEXT PROTOCOL</div>
        <h2>Интеграция MCP</h2>
        <p>Подключай локальный архив GraphSieve к Claude, Cursor, Copilot и другим ИИ-агентам. Все инструменты работают с существующими индексами и базами данных.</p>
      </div>
      <button className="subtle-btn" type="button" onClick={()=>void refresh(true)} disabled={busy==='load'}><RefreshCw size={14}/> Обновить</button>
    </div>

    {loadError&&<div className="hint-box warning"><Shield size={16}/><span>{loadError}</span></div>}

    <section className="panel mcp-hero">
      <div className="mcp-hero-main">
        <div className="mcp-brand-icon"><Activity size={21}/></div>
        <div className="mcp-hero-copy">
          <div className="mcp-status-line"><h3>GraphSieve MCP Server</h3><span className={config.mcp_enabled?'mcp-status active':'mcp-status stopped'}><i/>{config.mcp_enabled?'Активен':'Остановлен'}</span></div>
          <p>Встроенный сервер запускается вместе с GraphSieve. Изменение главного переключателя блокирует или разрешает вызовы MCP-инструментов.</p>
          <div className="mcp-endpoint"><Wifi size={14}/><code>{info?.sse_url||'Загружаю SSE endpoint…'}</code><button className="icon-btn" type="button" title="Скопировать SSE URL" onClick={()=>info&&void copyText(info.sse_url,'SSE URL скопирован.')}><Copy size={14}/></button></div>
        </div>
        <Switch checked={!!config.mcp_enabled} onChange={value=>setConfig(current=>({...current,mcp_enabled:value}))}/>
      </div>
      <div className="mcp-transport">
        <div className="mcp-transport-selector">
          <button type="button" className={transport==='sse'?'active':''} onClick={()=>setTransport('sse')}><Wifi size={14}/> SSE URL</button>
          <button type="button" className={transport==='stdio'?'active':''} onClick={()=>setTransport('stdio')}><Terminal size={14}/> Локальный stdio</button>
        </div>
        <div className="mcp-transport-info">
          {transport==='sse'?<><b>HTTP / SSE</b><span>Для клиентов, которые могут подключаться к локальному адресу.</span><code>{info?.sse_url||'—'}</code></>:<><b>Локальный процесс</b><span>Запускает отдельный MCP-процесс в окружении backend/.venv.</span><code>{info?.python_executable||'—'} -m app.mcp_server</code></>}
        </div>
        <div className="mcp-hero-actions">
          <button className="primary-btn" type="button" disabled={!info} onClick={()=>void copyText(configJson,'Конфигурация GraphSieve скопирована в формате JSON.')}><Clipboard size={15}/> Скопировать конфиг JSON</button>
          <button className="subtle-btn" type="button" disabled={!info} onClick={()=>void copyText(agentPrompt,'Промпт для ИИ-агента скопирован.')}><WandSparkles size={15}/> Скопировать промпт для ИИ-агента</button>
        </div>
        {configJson&&<details className="mcp-config-preview"><summary>Предпросмотр конфигурации mcp.json</summary><pre>{configJson}</pre></details>}
        <div className="mcp-paths"><span>Python: <code>{info?.python_executable||'—'}</code></span><span>Backend: <code>{info?.backend_root||'—'}</code></span></div>
      </div>
    </section>

    <section className="panel mcp-card">
      <div className="mcp-section-title"><div className="mcp-section-icon"><Shield size={17}/></div><div><h3>Безопасность и приватность</h3><p>Ограничения применяются к SQL, векторному поиску, KùzuDB и операциям с файлами.</p></div></div>
      <div className="mcp-setting-row"><div><b>Исключать контент 18+ (NSFW) из ответов MCP</b><small>Скрывает файлы с флагами is_nsfw / is_adult во всех MCP-выборках.</small></div><Switch checked={!!config.hide_nsfw} onChange={value=>setConfig(current=>({...current,hide_nsfw:value}))}/></div>
      <div className="mcp-setting-row"><div><b>Разрешить передачу превью изображений агентам</b><small>Управляет отдельным инструментом read_media_preview. Отключение блокирует base64-превью.</small></div><Switch checked={!!config.allow_image_preview} onChange={value=>setConfig(current=>({...current,allow_image_preview:value}))}/></div>
      <div className="mcp-folder-head"><div><b>Доступные каталоги</b><small>Пустой список разрешает все каталоги. Выбранный режим ограничивает поиск, граф, детали и экспорт отмеченными корнями.</small></div><div className="mcp-folder-modes"><button className={allFolders?'active':''} type="button" onClick={chooseAllFolders}>Все каталоги</button><button className={!allFolders?'active':''} type="button" onClick={chooseSelectedFolders}>Только выбранные</button></div></div>
      {!allFolders&&<div className="mcp-folder-list">
        {(info?.folders||[]).map(folder=><label key={folder.id} className="mcp-folder-item"><input type="checkbox" checked={folderChecked(folder.path)} onChange={event=>toggleFolder(folder.path,event.target.checked)}/><Folder size={15}/><span><b>{folder.name}</b><small>{folder.path}</small></span></label>)}
        {!info?.folders?.length&&<p className="mcp-empty">Нет подключённых каталогов. Добавь каталоги в разделе «Каталоги».</p>}
      </div>}
    </section>

    <section className="panel mcp-card">
      <div className="mcp-section-title"><div className="mcp-section-icon"><Lock size={17}/></div><div><h3>Матрица разрешений инструментов</h3><p>Включай отдельные действия или целую группу. Редактирование и системные действия по умолчанию выключены.</p></div></div>
      <div className="mcp-permission-groups">
        {(info?.tool_groups||[]).map(group=>{
          const enabledCount=group.tools.filter(tool=>!!config.tools_permissions?.[tool.name]).length;
          const allEnabled=enabledCount===group.tools.length;
          return <div className="mcp-permission-group" key={group.key}>
            <div className="mcp-permission-head"><div><h4>{group.label}</h4><small>{enabledCount} из {group.tools.length} разрешено</small></div><label className="mcp-group-master"><input type="checkbox" checked={allEnabled} onChange={event=>setGroup(group,event.target.checked)}/> Включить всю группу</label></div>
            <div className="mcp-tools-list">
              {group.tools.map(tool=><div className="mcp-tool-row" key={tool.name}><div><b>{tool.name}</b><small>{tool.description}</small></div><Switch checked={!!config.tools_permissions?.[tool.name]} onChange={value=>setTool(tool.name,value)}/></div>)}
            </div>
          </div>;
        })}
      </div>
    </section>

    <div className="mcp-save-row"><div><b>Автоматическое применение</b><small>Переключатели, права инструментов и разрешённые каталоги сохраняются автоматически.</small></div><span className="badge">{busy==='load'?'Обновляю…':'Автосохранение'}</span></div>

    <section className="panel mcp-card mcp-audit-card">
      <div className="mcp-section-title"><div className="mcp-section-icon"><Activity size={17}/></div><div><h3>Журнал активности MCP</h3><p>Последние 100 вызовов инструментов. Автообновление каждые 4 секунды.</p></div><div className="mcp-audit-actions"><button className="subtle-btn" type="button" onClick={()=>void refresh(true)}><RefreshCw size={13}/> Обновить</button><button className="subtle-btn danger-hover" type="button" onClick={()=>void clearLogs()} disabled={busy==='clear'}><Trash2 size={13}/> Очистить журнал</button></div></div>
      <div className="mcp-log-table-wrap"><table className="mcp-log-table"><thead><tr><th>Время</th><th>Инструмент</th><th>Параметры</th><th>Статус</th><th>Время</th></tr></thead><tbody>
        {logs.map(log=><tr key={log.id}><td>{log.timestamp?new Date(log.timestamp).toLocaleString():'—'}</td><td><code>{log.tool_name}</code></td><td><code className="mcp-log-args">{JSON.stringify(log.arguments||{})}</code></td><td><span className={`mcp-log-status ${log.status}`}>{statusLabel(log.status)}</span></td><td>{log.execution_time_ms} мс</td></tr>)}
        {!logs.length&&<tr><td className="mcp-no-logs" colSpan={5}>Пока нет вызовов MCP. Здесь появятся разрешённые, заблокированные и завершившиеся ошибкой запросы.</td></tr>}
      </tbody></table></div>
    </section>
  </div>;
}
