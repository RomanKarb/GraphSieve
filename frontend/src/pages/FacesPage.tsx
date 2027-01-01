// SPDX-License-Identifier: GPL-3.0-only
import { useEffect, useMemo, useState } from 'react';
import {
  AlertCircle, Check, CheckCircle2, ChevronDown, ChevronLeft, ChevronRight,
  CircleHelp, Combine, Download, Image as ImageIcon, Loader2, RefreshCw,
  ShieldCheck, Trash2, UserRound, Users, Video, X,
} from 'lucide-react';
import { api } from '../lib/api';

type Profile = {
  id: number;
  name: string;
  manual_name: boolean;
  is_single: boolean;
  face_count: number;
  media_count: number;
  photo_count: number;
  video_count: number;
  thumbnail_url?: string | null;
};

type PoorQualityFace = {
  id: number;
  file_id: number;
  name: string;
  media_type: 'image' | 'video';
  taken_at?: string | null;
  frame_time?: number | null;
  width: number;
  height: number;
  score: number;
  sharpness: number;
  thumbnail_url: string;
  reason: string;
};

type FaceRegion = {
  id: number;
  file_id: number;
  name: string;
  media_type: 'image' | 'video';
  taken_at?: string | null;
  frame_time?: number | null;
  x: number;
  y: number;
  width: number;
  height: number;
  score: number;
  is_verified: boolean;
  thumbnail_url: string;
  media_thumbnail_url?: string | null;
  content_url?: string | null;
  media?: any;
};

type Props = {
  notify: (message: string) => void;
  askConfirm: (message: string) => Promise<boolean>;
  askInput: (message: string) => Promise<string | null>;
};

function dateLabel(value?: string | null) {
  if (!value) return 'Дата неизвестна';
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? 'Дата неизвестна' : date.toLocaleDateString('ru-RU', { year: 'numeric', month: 'short', day: 'numeric' });
}
function timeLabel(value?: number | null) {
  if (value == null || !Number.isFinite(value)) return '';
  const total = Math.max(0, Math.floor(value));
  return Math.floor(total / 60) + ':' + String(total % 60).padStart(2, '0');
}

const STAGE8_PHASES = [
  { key: 'vectorization', label: 'PyTorch-векторы' },
  { key: 'clustering', label: 'Глобальная кластеризация' },
  { key: 'vlm_arbitration', label: 'VLM-арбитраж' },
  { key: 'profile_assembly', label: 'Профили людей' },
];

export function FacesPage({ notify, askConfirm, askInput }: Props) {
  const [data, setData] = useState<any>({ profiles: [], singles: [], enabled: false, worker: null });
  const [modelStatus, setModelStatus] = useState<any>(null);
  const [loading, setLoading] = useState(true);
  const [busy, setBusy] = useState(false);
  const [detail, setDetail] = useState<Profile | null>(null);
  const [nameDraft, setNameDraft] = useState('');
  const [regions, setRegions] = useState<FaceRegion[]>([]);
  const [cursor, setCursor] = useState<number | null>(null);
  const [hasMore, setHasMore] = useState(false);
  const [loadingMore, setLoadingMore] = useState(false);
  const [mode, setMode] = useState<'faces' | 'media'>('faces');
  const [selected, setSelected] = useState<Set<number>>(new Set());
  const [moveTarget, setMoveTarget] = useState('');
  const [newPersonName, setNewPersonName] = useState('');
  const [showMove, setShowMove] = useState(false);
  const [mergeTarget, setMergeTarget] = useState('');
  const [showMerge, setShowMerge] = useState(false);
  const [profileSearch, setProfileSearch] = useState('');

  const profiles: Profile[] = data.profiles || [];
  const singles: Profile[] = data.singles || [];
  const poorQuality: PoorQualityFace[] = data.poor_quality || [];
  const allProfiles = useMemo(() => [...profiles, ...singles], [profiles, singles]);
  const filteredProfiles = useMemo(() => allProfiles.filter((profile) => profile.name.toLocaleLowerCase('ru').includes(profileSearch.trim().toLocaleLowerCase('ru'))), [allProfiles, profileSearch]);
  const worker = data.worker || {};
  const stage8State = String(data.stage8_status?.state || worker.stage8_state || "pending");
  const stage8Messages: Record<string, string> = {
    pending: "Полный ИИ-анализ лиц ещё не начат",
    processing: "Идёт полный ИИ-анализ и группировка лиц...",
    completed: "Все лица проанализированы и сгруппированы ИИ",
    failed: "Полный ИИ-анализ лиц завершился с ошибками. Повторите обработку ошибок.",
  };
  const stage8Message = String(data.stage8_status?.message || stage8Messages[stage8State] || stage8Messages.pending);
  const faceAnalysisActive = stage8State === "processing" || !!worker.stage8_active;
  const faceErrorCount = Number(worker.regions?.error || 0) + Number(worker.scan?.error || 0);
  const modelsReady = !!(modelStatus?.ready ?? worker.models?.ready);
  const currentPhase = String(worker.current?.phase || '');
  const currentPhaseIndex = STAGE8_PHASES.findIndex((step) => step.key === currentPhase);
  const phaseProgress = Math.max(0, Math.min(100, Number(worker.current?.phase_progress || 0)));
  const phaseLabel = String(worker.current?.phase_label || '');
  const modelDownload = modelStatus?.download || modelStatus?.recognition || {};

  const load = async (initial = false) => {
    if (initial) setLoading(true);
    try {
      const [faces, models] = await Promise.all([api.faces(), api.faceModels()]);
      setData(faces);
      setModelStatus(models);
    } catch (error: any) {
      notify(error.message || 'Не удалось загрузить профили лиц.');
    } finally {
      if (initial) setLoading(false);
    }
  };

  useEffect(() => {
    void load(true);
    const timer = window.setInterval(() => {
      api.faceWorkerStatus().then((status: any) => {
        setData((current: any) => ({
          ...current,
          worker: status,
          stage8_status: {
            state: status.stage8_state || "pending",
            active: !!status.stage8_active,
            message: stage8Messages[String(status.stage8_state || "pending")] || stage8Messages.pending,
          },
        }));
        setModelStatus(status.models || null);
      }).catch(() => {});
    }, 2500);
    return () => window.clearInterval(timer);
  }, []);

  const openProfile = async (profile: Profile) => {
    setDetail(profile);
    setNameDraft(profile.name);
    setRegions([]);
    setCursor(null);
    setHasMore(false);
    setSelected(new Set());
    setMode('faces');
    setShowMove(false);
    setShowMerge(false);
    setLoadingMore(true);
    try {
      const result = await api.faceProfileRegions(profile.id, 0, 48, 'faces');
      setRegions(result.items || []);
      setCursor(result.next_cursor ?? null);
      setHasMore(!!result.has_more);
    } catch (error: any) {
      notify(error.message || 'Не удалось открыть профиль.');
    } finally {
      setLoadingMore(false);
    }
  };

  const reloadRegions = async (nextMode = mode, append = false) => {
    if (!detail) return;
    if (append) setLoadingMore(true);
    try {
      const after = append ? (cursor || 0) : 0;
      const result = await api.faceProfileRegions(detail.id, after, 48, nextMode);
      setRegions((current) => append ? [...current, ...(result.items || [])] : (result.items || []));
      setCursor(result.next_cursor ?? null);
      setHasMore(!!result.has_more);
    } catch (error: any) {
      notify(error.message || 'Не удалось загрузить лица.');
    } finally {
      if (append) setLoadingMore(false);
    }
  };

  const switchMode = async (next: 'faces' | 'media') => {
    setMode(next);
    await reloadRegions(next, false);
  };

  const saveName = async () => {
    if (faceAnalysisActive || !detail) return;
    const clean = nameDraft.trim();
    if (!clean || clean.length > 120) {
      notify('Имя должно содержать от 1 до 120 символов.');
      return;
    }
    setBusy(true);
    try {
      await api.renameFaceProfile(detail.id, clean);
      setDetail({ ...detail, name: clean, manual_name: true });
      await load();
      notify('Имя сохранено.');
    } catch (error: any) {
      notify(error.message || 'Не удалось сохранить имя.');
    } finally {
      setBusy(false);
    }
  };

  const toggleSelected = (id: number) => {
    setSelected((current) => {
      const next = new Set(current);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });
  };

  const selectVisible = () => {
    if (faceAnalysisActive) return;
    setSelected((current) => current.size === regions.length
      ? new Set()
      : new Set(regions.map((region) => region.id)));
  };

  const confirmSelected = async () => {
    if (faceAnalysisActive || !detail || !selected.size) return;
    setBusy(true);
    try {
      const result = await api.verifyFaces(detail.id, [...selected]);
      setSelected(new Set());
      await Promise.all([load(), reloadRegions(mode, false)]);
      notify('Подтверждено лиц: ' + result.updated + '.');
    } catch (error: any) {
      notify(error.message || 'Не удалось подтвердить лица.');
    } finally {
      setBusy(false);
    }
  };

  const applyMove = async () => {
    if (faceAnalysisActive || !selected.size) return;
    setBusy(true);
    try {
      const payload: any = { region_ids: [...selected] };
      if (moveTarget === 'new') {
        const name = newPersonName.trim() || (await askInput('Имя нового человека:'))?.trim();
        if (!name) return;
        payload.new_name = name;
      } else {
        const targetId = Number(moveTarget);
        if (!targetId) {
          notify('Выбери профиль, в который перенести лица.');
          return;
        }
        payload.target_profile_id = targetId;
      }
      const result = await api.moveFaceRegions(payload);
      setShowMove(false);
      setSelected(new Set());
      setNewPersonName('');
      await load();
      await reloadRegions(mode, false);
      if (detail && result.target_profile_id === detail.id) {
        setDetail((current) => current ? { ...current, face_count: current.face_count + result.moved } : current);
      }
      notify('Перенесено лиц: ' + result.moved + '.');
    } catch (error: any) {
      notify(error.message || 'Не удалось переназначить лица.');
    } finally {
      setBusy(false);
    }
  };

  const ignoreSelected = async () => {
    if (faceAnalysisActive || !selected.size) return;
    if (!await askConfirm('Удалить выбранные ' + selected.size + ' лиц из профилей и навсегда добавить их координаты в список игнорирования?')) return;
    setBusy(true);
    try {
      const result = await api.ignoreFaceRegions([...selected]);
      setSelected(new Set());
      await load();
      if (detail) await reloadRegions(mode, false);
      notify('В список игнорирования добавлено: ' + result.ignored + '.');
    } catch (error: any) {
      notify(error.message || 'Не удалось удалить ошибочные лица.');
    } finally {
      setBusy(false);
    }
  };

  const mergeProfiles = async () => {
    if (faceAnalysisActive || !detail || !mergeTarget) return;
    const target = allProfiles.find((profile) => profile.id === Number(mergeTarget));
    if (!target) return;
    if (!await askConfirm('Объединить профиль «' + detail.name + '» с «' + target.name + '»? Все лица из текущего профиля будут перенесены в выбранный.')) return;
    setBusy(true);
    try {
      const result = await api.mergeFaceProfiles(detail.id, target.id);
      setDetail(null);
      setShowMerge(false);
      await load();
      notify('Профили объединены. Перенесено лиц: ' + result.moved + '.');
    } catch (error: any) {
      notify(error.message || 'Не удалось объединить профили.');
    } finally {
      setBusy(false);
    }
  };

  const downloadModels = async () => {
    if (faceAnalysisActive) return;
    setBusy(true);
    try {
      await api.downloadFaceModels();
      await load();
      notify('Модели YuNet и AdaFace IR-101 установлены.');
    } catch (error: any) {
      notify(error.message || 'Не удалось установить модели лиц.');
      try { setModelStatus(await api.faceModels()); } catch {}
    } finally {
      setBusy(false);
    }
  };

  const reevaluate = async () => {
    if (faceAnalysisActive) return;
    setBusy(true);
    try {
      const result = await api.reevaluateFaces();
      await load();
      if (detail) await reloadRegions(mode, false);
      notify(result.message || ('Пересчёт завершён. Переназначено: ' + result.moved + '.'));
    } catch (error: any) {
      notify(error.message || 'Не удалось пересчитать группы.');
    } finally {
      setBusy(false);
    }
  };

  const rescan = async () => {
    if (faceAnalysisActive) return;
    if (!await askConfirm('Сбросить старые автоматические детекции лиц и пересканировать фотографии и ключевые кадры видео через YuNet? Подтверждённые вручную лица и список игнорирования сохранятся.')) return;
    setBusy(true);
    try {
      const result = await api.rescanFaces();
      await load();
      setDetail(null);
      notify(result.message || ('В очередь поставлено файлов: ' + result.queued + '.'));
    } catch (error: any) {
      notify(error.message || 'Не удалось поставить пересканирование в очередь.');
    } finally {
      setBusy(false);
    }
  };

  const retryErrors = async () => {
    if (faceAnalysisActive) return;
    setBusy(true);
    try {
      const result = await api.retryFaceErrors();
      await load();
      notify('Возвращено в очередь: ' + result.queued + '.');
    } catch (error: any) {
      notify(error.message || 'Не удалось повторить ошибки.');
    } finally {
      setBusy(false);
    }
  };

  const profileCard = (profile: Profile) => (
    <button className="face-profile-card" key={profile.id} onClick={() => void openProfile(profile)}>
      <div className="face-profile-avatar">
        {profile.thumbnail_url
          ? <img src={profile.thumbnail_url} alt="" loading="lazy" />
          : <UserRound size={36} />}
      </div>
      <div className="face-profile-info">
        <b title={profile.name}>{profile.name}</b>
        <span>{profile.media_count} {profile.media_count === 1 ? 'материал' : 'материалов'}</span>
        <small>{profile.photo_count} фото · {profile.video_count} видео</small>
      </div>
      <ChevronRight className="face-profile-arrow" size={17} />
    </button>
  );

  return (
    <section className="faces-page">
      <div className="faces-toolbar">
        <div className="faces-toolbar-copy">
          <div className="faces-eyebrow"><UserRound size={15} /> ЛОКАЛЬНОЕ РАСПОЗНАВАНИЕ ЛИЦ</div>
          <h2>Люди на фотографиях и видео</h2>
          <p>GraphSieve объединяет похожие лица в профили. Имена и исправления, которые ты вносишь, сохраняются в локальной базе.</p>
        </div>
        <div className="faces-toolbar-actions">
          <button className="subtle-btn" onClick={reevaluate} disabled={busy || faceAnalysisActive}>
            <RefreshCw size={15} /> Пересчитать группы
          </button>
          <button className="primary-btn" onClick={rescan} disabled={busy || faceAnalysisActive || !data.enabled}>
            <RefreshCw size={15} /> Очистить старые данные и пересканировать
          </button>
        </div>
      </div>

      {!data.enabled && (
        <div className="hint-box warning">
          <AlertCircle size={17} />
          <span>Обнаружение лиц выключено. Включи его в «Настройки → Параметры анализа», затем загрузи модели и запусти пересканирование.</span>
        </div>
      )}

      {!modelsReady && (
        <div className="faces-model-panel">
          <div className="faces-model-icon"><ShieldCheck size={19} /></div>
          <div className="faces-model-copy">
            <b>{modelsReady ? 'Модели распознавания готовы' : 'Нужны локальные модели YuNet и AdaFace IR-101'}</b>
            <small>{modelsReady
              ? 'YuNet быстро находит лица и сохраняет выровненные кропы; AdaFace IR-101 строит 512D-векторы на PyTorch. Веса хранятся локально.'
              : 'YuNet и checkpoint AdaFace (около 1,53 GB) загружаются один раз в локальную директорию данных; перед запуском проверяется SHA-256.'}</small>
            {!modelsReady && modelDownload?.status === 'downloading' && (
              <div className="faces-model-progress">
                <i style={{ width: (modelDownload.progress || 0) + '%' }} />
              </div>
            )}
          </div>
          {!modelsReady && (
            <button className="subtle-btn" onClick={downloadModels} disabled={busy || faceAnalysisActive}>
              {busy ? <Loader2 className="spin" size={15} /> : <Download size={15} />}
              {modelDownload?.status === 'downloading' ? (String(modelDownload.progress || 0) + '%') : 'Загрузить модели'}
            </button>
          )}
        </div>
      )}

      <div className="faces-stage-status">
        <div className="faces-stage-icon"><Users size={17} /></div>
        <div>
          <b>{stage8Message}</b>
          <small>{faceAnalysisActive
            ? 'Переименование, удаление, объединение и переназначение временно заблокированы до завершения пересборки.'
            : worker.current?.name
              ? worker.current.name + ' · ' + (worker.current.stage || 'Обработка')
              : stage8State === 'failed'
                ? 'Ошибочные файлы можно безопасно отправить на повторную обработку.'
                : worker.paused ? 'Обработка лиц приостановлена'
                  : stage8State === 'completed' ? 'Очередь этапа 8 полностью завершена.'
                    : 'Ожидание, пока основные этапы обработки дойдут до этапа 8.'}</small>
        </div>
        <div className="faces-stage-stats">
          <span><b>{worker.pending_scan || 0}</b> файлов в очереди</span>
          <span><b>{worker.pending_vectorization || 0}</b> ожидают векторизации</span>
        </div>
        {faceAnalysisActive && (
          <div className="faces-stage8-details">
            <div className="faces-stage8-phases">
              {STAGE8_PHASES.map((step, index) => {
                const complete = currentPhaseIndex > index || stage8State === 'completed';
                const active = currentPhase === step.key;
                return <span key={step.key} className={complete ? 'complete' : active ? 'active' : ''}>{step.label}</span>;
              })}
            </div>
            <div className="faces-stage8-current">
              <small>{phaseLabel || 'Выполняется этап 8'}</small>
              <b>{phaseProgress}%</b>
            </div>
            <div className="faces-stage8-progress"><i style={{ width: phaseProgress + '%' }} /></div>
          </div>
        )}
      </div>

      <div className="faces-section-heading">
        <div><h3>Люди</h3><p>{profiles.length} профилей · {data.total_singles || 0} одиночных</p></div>
        <button className="subtle-btn" onClick={() => void load()} disabled={loading}><RefreshCw size={14} /> Обновить</button>
      </div>

      {loading ? (
        <div className="faces-empty"><Loader2 className="spin" size={25} /><span>Загружаю профили…</span></div>
      ) : profiles.length ? (
        <div className="faces-profile-grid">{profiles.map(profileCard)}</div>
      ) : (
        <div className="faces-empty">
          <UserRound size={28} />
          <b>Пока нет групп людей</b>
          <span>После детекции и векторизации здесь появятся профили, объединённые по сходству лиц.</span>
        </div>
      )}

      <details className="faces-singles faces-poor-quality">
        <summary>
          <span><AlertCircle size={17} /> Плохого качества — не участвуют в распознавании</span>
          <b>{Number(data.total_poor_quality || poorQuality.length)}</b>
          <ChevronDown size={16} />
        </summary>
        <p>Слишком маленькие, сильно размытые или ненадёжно обнаруженные кропы. Они сохранены отдельно для проверки, не создают карточки людей и не могут испортить центроиды. Дата съёмки не ограничивает поиск: снимки одного человека за 2016 и 2026 годы сравниваются по лицевым признакам.</p>
        {poorQuality.length
          ? <div className="faces-profile-grid">{poorQuality.map((face) => (
            <button className="face-profile-card" key={face.id} onClick={() => window.dispatchEvent(new CustomEvent('rosh:open-media', { detail: { id: face.file_id, seek_to: face.frame_time } }))}>
              <div className="face-profile-avatar">{face.thumbnail_url ? <img src={face.thumbnail_url} alt="" loading="lazy" /> : <UserRound size={30} />}</div>
              <div className="face-profile-info">
                <b title={face.name}>{face.name || 'Медиафайл'}</b>
                <span>{face.width}×{face.height} px · score {Number(face.score || 0).toFixed(2)}</span>
                <small>{dateLabel(face.taken_at)} · резкость {Number(face.sharpness || 0).toFixed(1)}</small>
              </div>
              <ChevronRight className="face-profile-arrow" size={17} />
            </button>
          ))}</div>
          : <div className="faces-single-empty">Кропов с недостаточным качеством нет.</div>}
      </details>

      <details className="faces-singles">
        <summary>
          <span><CircleHelp size={17} /> Одиночные лица (прохожие)</span>
          <b>{singles.length}</b>
          <ChevronDown size={16} />
        </summary>
        <p>Профили, в которых пока найдено лицо только на одном фото или видео. После подтверждения других кадров система может объединить их с известным человеком.</p>
        {singles.length
          ? <div className="faces-profile-grid">{singles.map(profileCard)}</div>
          : <div className="faces-single-empty">Одиночных лиц пока нет.</div>}
      </details>

      {detail && (
        <div className="faces-modal-backdrop" onMouseDown={(event) => { if (event.target === event.currentTarget) setDetail(null); }}>
          <section className="faces-modal" role="dialog" aria-modal="true" aria-label={'Профиль ' + detail.name}>
            <header className="faces-modal-header">
              <button className="faces-back-btn" onClick={() => setDetail(null)} aria-label="Закрыть"><ChevronLeft size={18} /></button>
              <div className="faces-modal-title">
                <input value={nameDraft} maxLength={120} onChange={(event) => setNameDraft(event.target.value)} onKeyDown={(event) => { if (event.key === 'Enter') void saveName(); }} disabled={faceAnalysisActive} />
                <small>{detail.media_count} фото и видео · {detail.face_count} обнаружений</small>
              </div>
              <button className="primary-btn" onClick={saveName} disabled={busy || faceAnalysisActive || !nameDraft.trim() || nameDraft.trim() === detail.name}>
                <Check size={15} /> Сохранить имя
              </button>
              <button className="subtle-btn" onClick={() => setShowMerge((value) => !value)} disabled={busy || faceAnalysisActive}>
                <Combine size={15} /> Объединить
              </button>
            </header>

            {showMerge && (
              <div className="faces-inline-panel">
                <label>Объединить текущий профиль с</label>
                <input value={profileSearch} onChange={(event) => setProfileSearch(event.target.value)} placeholder="Поиск по именам…" disabled={faceAnalysisActive} />
                <select value={mergeTarget} onChange={(event) => setMergeTarget(event.target.value)} disabled={faceAnalysisActive}>
                  <option value="">Выбери человека…</option>
                  {filteredProfiles.filter((profile) => profile.id !== detail.id).map((profile) => <option key={profile.id} value={profile.id}>{profile.name}</option>)}
                </select>
                <button className="primary-btn" onClick={mergeProfiles} disabled={busy || faceAnalysisActive || !mergeTarget}>Объединить профили</button>
              </div>
            )}

            <div className="faces-modal-subbar">
              <div className="faces-view-switch">
                <button className={mode === 'faces' ? 'active' : ''} onClick={() => void switchMode('faces')}><UserRound size={14} /> Только лица</button>
                <button className={mode === 'media' ? 'active' : ''} onClick={() => void switchMode('media')}><ImageIcon size={14} /> Фото и видео целиком</button>
              </div>
              <button className="subtle-btn" onClick={selectVisible} disabled={faceAnalysisActive || !regions.length}>
                {selected.size === regions.length && regions.length ? 'Снять выделение' : 'Выбрать загруженные'}
              </button>
            </div>

            {showMove && (
              <div className="faces-inline-panel faces-move-panel">
                <label>Перенести выбранные лица в</label>
                <input value={profileSearch} onChange={(event) => setProfileSearch(event.target.value)} placeholder="Поиск по именам…" disabled={faceAnalysisActive} />
                <select value={moveTarget} onChange={(event) => setMoveTarget(event.target.value)} disabled={faceAnalysisActive}>
                  <option value="">Выбери человека…</option>
                  {filteredProfiles.filter((profile) => profile.id !== detail.id).map((profile) => <option key={profile.id} value={profile.id}>{profile.name}</option>)}
                  <option value="new">＋ Новый человек</option>
                </select>
                {moveTarget === 'new' && <input value={newPersonName} onChange={(event) => setNewPersonName(event.target.value)} placeholder="Имя нового человека" maxLength={120} disabled={faceAnalysisActive} />}
                <button className="primary-btn" onClick={applyMove} disabled={busy || faceAnalysisActive || !moveTarget || (moveTarget === 'new' && !newPersonName.trim())}>Переназначить</button>
                <button className="subtle-btn" onClick={() => setShowMove(false)}>Отмена</button>
              </div>
            )}

            <div className={'faces-region-grid ' + (mode === 'media' ? 'media-mode' : '')}>
              {regions.map((region) => (
                <article className={'faces-region-card ' + (selected.has(region.id) ? 'selected' : '')} key={region.id}>
                  <label className="faces-select"><input type="checkbox" checked={selected.has(region.id)} onChange={() => toggleSelected(region.id)} disabled={faceAnalysisActive} /><span /></label>
                  {mode === 'faces' ? (
                    <button type="button" className="faces-region-open" onClick={() => window.dispatchEvent(new CustomEvent('rosh:open-media', { detail: { id: region.file_id, seek_to: region.frame_time } }))}><img className="faces-region-image" src={region.thumbnail_url} alt={region.name} loading="lazy" /></button>
                  ) : (
                    <button type="button" className="faces-full-media" onClick={() => window.dispatchEvent(new CustomEvent('rosh:open-media', { detail: { id: region.file_id, seek_to: region.frame_time } }))}>
                      {region.media_thumbnail_url
                        ? <img src={region.media_thumbnail_url} alt={region.name} loading="lazy" />
                        : <span className="faces-media-placeholder"><ImageIcon size={24} /></span>}
                      <span className="faces-bbox" style={{
                        left: (Math.max(0, region.x / Math.max(1, region.media?.width || 1) * 100)) + '%',
                        top: (Math.max(0, region.y / Math.max(1, region.media?.height || 1) * 100)) + '%',
                        width: (Math.min(100, region.width / Math.max(1, region.media?.width || 1) * 100)) + '%',
                        height: (Math.min(100, region.height / Math.max(1, region.media?.height || 1) * 100)) + '%',
                      }} />
                      {region.media_type === 'video' && <span className="faces-video-time"><Video size={12} /> {timeLabel(region.frame_time)}</span>}
                    </button>
                  )}
                  <div className="faces-region-caption">
                    <span title={region.name}>{region.name}</span>
                    <small>{dateLabel(region.taken_at)}{region.media_type === 'video' && region.frame_time != null ? ' · ' + timeLabel(region.frame_time) : ''}</small>
                    {region.is_verified && <em><CheckCircle2 size={12} /> Подтверждено</em>}
                  </div>
                </article>
              ))}
            </div>

            {!regions.length && !loadingMore && <div className="faces-empty compact"><UserRound size={25} /><b>В этом профиле пока нет лиц</b></div>}
            {loadingMore && <div className="faces-load-more"><Loader2 className="spin" size={18} /> Загружаю…</div>}
            {!loadingMore && hasMore && <div className="faces-load-more"><button className="subtle-btn" onClick={() => void reloadRegions(mode, true)}>Загрузить ещё <ChevronDown size={14} /></button></div>}
            {selected.size > 0 && (
              <div className="faces-bulk-bar">
                <b>{selected.size} выбрано</b>
                <button className="subtle-btn" onClick={confirmSelected} disabled={busy || faceAnalysisActive}><CheckCircle2 size={15} /> Подтвердить</button>
                <button className="subtle-btn" onClick={() => setShowMove((value) => !value)} disabled={busy || faceAnalysisActive}><Users size={15} /> Это другой человек</button>
                <button className="subtle-btn danger-btn" onClick={ignoreSelected} disabled={busy || faceAnalysisActive}><Trash2 size={15} /> Ошибка / Лица нет</button>
                <button className="faces-clear-selection" onClick={() => setSelected(new Set())} aria-label="Снять выделение"><X size={16} /></button>
              </div>
            )}
          </section>
        </div>
      )}

      {!!faceErrorCount && (
        <div className="hint-box warning">
          <AlertCircle size={16} />
          <span>Ошибок обработки лиц: {faceErrorCount}. <button className="text-btn" onClick={retryErrors} disabled={faceAnalysisActive}>Повторить</button></span>
        </div>
      )}
    </section>
  );
}
