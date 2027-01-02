// SPDX-License-Identifier: GPL-3.0-only
import { useCallback, useEffect, useRef, useState } from 'react';
import { Activity, Check, Loader2, RefreshCw, ScanFace, Users, Video } from 'lucide-react';
import { api } from '../lib/api';

type FaceRecognitionConfig = {
  enabled: boolean;
  video_enabled: boolean;
  video_frame_limit: number;
  max_keyfaces_per_person: number;
  det_score: number;
  min_face_size_px: number;
  min_sharpness: number;
  similarity_threshold: number;
  min_appearances: number;
};

const defaults: FaceRecognitionConfig = {
  enabled: false, video_enabled: false, video_frame_limit: 4, max_keyfaces_per_person: 2,
  det_score: 0.68, min_face_size_px: 28, min_sharpness: 7,
  similarity_threshold: 0.48, min_appearances: 2,
};

type Props = { notify: (message: string) => void; currentUser?: any };

function SettingSwitch({checked,disabled,onChange}:{checked:boolean;disabled?:boolean;onChange:(value:boolean)=>void}) {
  return <button type="button" role="switch" aria-checked={checked} disabled={disabled}
    className={`face-setting-switch ${checked?'is-on':''}`} onClick={()=>onChange(!checked)}><i/></button>;
}

function RangeSetting({title,value,min,max,step,description,format,disabled,onChange}:{
  title:string;value:number;min:number;max:number;step:number;description:string;
  format?:(value:number)=>string;disabled?:boolean;onChange:(value:number)=>void;
}) {
  const progress=((value-min)/(max-min))*100;
  return <label className={`face-range-setting ${disabled?'is-disabled':''}`}>
    <span className="face-setting-heading"><b>{title}</b><strong>{format?format(value):value}</strong></span>
    <input type="range" min={min} max={max} step={step} value={value} disabled={disabled}
      style={{'--range-progress':`${progress}%`} as React.CSSProperties}
      onChange={event=>onChange(Number(event.target.value))}/>
    <small>{description}</small>
    <span className="face-range-limits"><span>{format?format(min):min}</span><span>{format?format(max):max}</span></span>
  </label>;
}

export function FaceRecognitionSettingsPage({notify,currentUser}:Props) {
  const [config,setConfig]=useState<FaceRecognitionConfig>(defaults);
  const [loading,setLoading]=useState(true);
  const [saveState,setSaveState]=useState<'idle'|'saving'|'saved'|'error'>('idle');
  const [busy,setBusy]=useState(false);
  const [recluster,setRecluster]=useState<any>(null);
  const savedRef=useRef('');
  const hydratedRef=useRef(false);
  const serialRef=useRef(0);
  const canEdit=currentUser?.role==='owner'||currentUser?.role==='admin';

  const load=useCallback(async()=>{
    try {
      const [settings,worker]=await Promise.all([api.faceRecognitionSettings(),api.faceWorkerStatus()]);
      const next={...defaults,...settings};
      setConfig(next);savedRef.current=JSON.stringify(next);setRecluster(worker.recluster||null);hydratedRef.current=true;
    } catch(error:any) {
      notify(error.message||'Не удалось загрузить параметры распознавания лиц.');
    } finally {setLoading(false);}
  },[notify]);

  useEffect(()=>{void load();},[load]);
  useEffect(()=>{
    if(!hydratedRef.current||!canEdit)return;
    const snapshot=JSON.stringify(config);
    if(snapshot===savedRef.current)return;
    const serial=++serialRef.current;
    const timer=window.setTimeout(async()=>{
      setSaveState('saving');
      try {
        const updated=await api.saveFaceRecognitionSettings(config);
        if(serial!==serialRef.current)return;
        const next={...defaults,...updated};
        setConfig(next);savedRef.current=JSON.stringify(next);setSaveState('saved');
      } catch(error:any) {
        if(serial===serialRef.current){setSaveState('error');notify(error.message||'Не удалось сохранить параметры распознавания лиц.');}
      }
    },350);
    return()=>window.clearTimeout(timer);
  },[config,canEdit,notify]);

  useEffect(()=>{
    if(!recluster?.running)return;
    const timer=window.setInterval(()=>{api.faceWorkerStatus().then((status:any)=>setRecluster(status.recluster||null)).catch(()=>{});},1200);
    return()=>window.clearInterval(timer);
  },[recluster?.running]);

  const update=<K extends keyof FaceRecognitionConfig>(key:K,value:FaceRecognitionConfig[K])=>setConfig(current=>({...current,[key]:value}));
  const reset=async()=>{
    if(busy)return;setBusy(true);
    try {
      const updated=await api.resetFaceRecognitionSettings();
      const next={...defaults,...updated};setConfig(next);savedRef.current=JSON.stringify(next);
      setSaveState('saved');notify('Оптимальные параметры распознавания лиц восстановлены.');
    } catch(error:any){notify(error.message||'Не удалось сбросить параметры.');}
    finally{setBusy(false);}
  };
  const rebuild=async()=>{
    if(busy||recluster?.running)return;setBusy(true);
    try {
      const result=await api.reclusterFaces();
      setRecluster(result.status||{running:!!result.started,status:result.started?'processing':'idle',message:result.message});
      notify(result.message||'Пересборка кластеров запущена.');
    } catch(error:any){notify(error.message||'Не удалось запустить пересборку кластеров.');}
    finally{setBusy(false);}
  };
  if(loading)return <div className="face-settings-loading"><Loader2 className="spin" size={20}/> Загружаю параметры распознавания лиц…</div>;

  const locked=!canEdit,disabled=locked||!config.enabled;
  const statusText=recluster?.running?(recluster.message||'Пересборка кластеров выполняется…')
    :recluster?.status==='completed'?(recluster.message||'Кластеры пересобраны.')
    :recluster?.status==='error'?(recluster.error||'Ошибка пересборки кластеров.')
    :'Использует существующие эмбеддинги: детектор и AdaFace повторно не запускаются.';

  return <div className="face-settings-page">
    <div className="face-settings-intro">
      <div className="face-settings-icon"><ScanFace size={21}/></div>
      <div><h2>Распознавание лиц</h2><p>Параметры управляют существующим этапом YuNet → выравнивание 112×112 → AdaFace → кластеризация. Изменения сохраняются автоматически.</p></div>
    </div>
    {locked&&<div className="hint-box">Изменять параметры распознавания может только владелец или администратор.</div>}
    <section className="face-settings-card">
      <div className="face-setting-row"><div><b>Включить распознавание лиц</b><small>Основной переключатель этапа 8. При отключении новые задачи обнаружения лиц не запускаются.</small></div>
        <SettingSwitch checked={config.enabled} disabled={locked} onChange={value=>update('enabled',value)}/></div>
      <div className="face-setting-row"><div><b>Искать лица в видео</b><small>При выключении видео не передаются в YuNet и AdaFace, а фотографии продолжают анализироваться.</small></div>
        <SettingSwitch checked={config.video_enabled} disabled={disabled} onChange={value=>update('video_enabled',value)}/></div>
    </section>
    <section className="face-settings-card">
      <div className="face-settings-section-title"><Video size={17}/><div><h3>Видео</h3><p>Лимиты действуют только при включённом поиске лиц в видео.</p></div></div>
      <div className="face-settings-ranges">
        <RangeSetting title="Анализируемых кадров на одно видео" value={config.video_frame_limit} min={1} max={10} step={1} disabled={disabled||!config.video_enabled} description="Больше кадров повышает шанс обнаружить лицо, но увеличивает время анализа ролика." onChange={value=>update('video_frame_limit',value)}/>
        <RangeSetting title="Опорных кропов на человека в одном видео" value={config.max_keyfaces_per_person} min={1} max={2} step={1} disabled={disabled||!config.video_enabled} description="Оставляет только лучшие кадры одного человека и связывает повторные появления, экономя место." onChange={value=>update('max_keyfaces_per_person',value)}/>
      </div>
    </section>
    <section className="face-settings-card">
      <div className="face-settings-section-title"><Activity size={17}/><div><h3>Детекция и качество</h3><p>Эти параметры фильтруют кандидатов до построения эмбеддингов и кластеризации.</p></div></div>
      <div className="face-settings-ranges">
        <RangeSetting title="Порог уверенности детектора (det_score)" value={config.det_score} min={0.40} max={0.90} step={0.01} format={v=>v.toFixed(2)} disabled={disabled} description="Выше порог — меньше ложных срабатываний на стенах, одежде и текстурах, но выше риск пропустить лицо." onChange={value=>update('det_score',value)}/>
        <RangeSetting title="Минимальный размер лица" value={config.min_face_size_px} min={24} max={128} step={4} format={v=>`${v} px`} disabled={disabled} description="Мелкие лица не отправляются на распознавание. Больший размер ускоряет обработку, но скрывает дальние лица." onChange={value=>update('min_face_size_px',value)}/>
        <RangeSetting title="Минимальная резкость (Laplacian)" value={config.min_sharpness} min={0} max={100} step={1} format={v=>v.toFixed(0)} disabled={disabled} description="Размытые кропы отправляются в «Плохое качество» и не формируют личность." onChange={value=>update('min_sharpness',value)}/>
      </div>
    </section>
    <section className="face-settings-card">
      <div className="face-settings-section-title"><Users size={17}/><div><h3>Личности и кластеризация</h3><p>Управляет объединением наблюдений в профили и отображением карточек людей.</p></div></div>
      <div className="face-settings-ranges">
        <RangeSetting title="Сходство для объединения людей" value={config.similarity_threshold} min={0.35} max={0.70} step={0.01} format={v=>v.toFixed(2)} disabled={disabled} description="Ниже — больше объединений и меньше разрозненных карточек, но выше риск склеить разных людей. Выше — осторожнее, но один человек может распасться на несколько профилей." onChange={value=>update('similarity_threshold',value)}/>
        <RangeSetting title="Минимум появлений в списке «Люди»" value={config.min_appearances} min={1} max={5} step={1} disabled={disabled} description="Профили с меньшим числом различных медиа скрываются из основного списка; одиночные наблюдения остаются отдельно." onChange={value=>update('min_appearances',value)}/>
      </div>
    </section>
    <section className="face-settings-actions">
      <div><span className={`face-settings-save ${saveState}`}>{saveState==='saving'?'Сохраняю…':saveState==='saved'?<><Check size={14}/> Сохранено</>:saveState==='error'?'Ошибка сохранения':'Сохранение автоматически'}</span><small>Новые значения используются при следующих операциях. Для существующих лиц нажми пересчёт ниже.</small></div>
      <button type="button" className="subtle-btn" disabled={busy||locked} onClick={()=>void reset()}><RefreshCw size={15}/> Сбросить к оптимальным</button>
    </section>
    <section className="face-settings-recluster">
      <div className="face-settings-section-title"><RefreshCw size={17}/><div><h3>Применить новые параметры к архиву</h3><p>{statusText}</p></div></div>
      {recluster?.running&&<div className="face-recluster-progress"><span style={{width:recluster.total?`${Math.min(100,100*recluster.processed/recluster.total)}%`:'4%'}}/></div>}
      {recluster?.error&&<small className="face-settings-error">{recluster.error}</small>}
      <button type="button" className="primary-btn" disabled={busy||locked||!!recluster?.running||!config.enabled} onClick={()=>void rebuild()}>{recluster?.running?<><Loader2 className="spin" size={15}/> Пересборка…</>:<><RefreshCw size={15}/> Пересчитать кластеры и применить фильтры</>}</button>
      <small>Повторно использует готовые 512D-векторы AdaFace без повторного запуска нейросети. При выключенном поиске в видео удаляет только производные видеокропы и связи лиц; оригинальные файлы не трогает.</small>
    </section>
  </div>;
}
