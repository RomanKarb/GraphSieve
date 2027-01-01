// SPDX-License-Identifier: GPL-3.0-only
import { useCallback, useEffect, useMemo, useState } from 'react';
import { Activity, BarChart3, Clock3, Cpu, Database, LockKeyhole, Send, ShieldCheck, Trash2 } from 'lucide-react';
import { api } from '../lib/api';

type AnalyticsPrefs = {
  enabled: boolean;
  collect_performance: boolean;
  collect_hardware: boolean;
  upload_enabled: boolean;
  upload_available?: boolean;
  hardware?: Record<string, any>;
  hardware_updated_at?: string | null;
};

const DEFAULT_PREFS: AnalyticsPrefs = {
  enabled: true,
  collect_performance: true,
  collect_hardware: true,
  upload_enabled: false,
  upload_available: false,
  hardware: {},
};

const OPERATION_LABELS: Record<string, string> = {
  ocr: 'OCR · распознавание текста',
  whisper: 'Whisper · распознавание речи',
  ollama_vision: 'Ollama Vision · описание медиа',
  ollama_summary: 'Ollama · сводка и структурирование',
  ollama_summary_retry: 'Ollama · повторная сводка',
  audio_analysis: 'Акустический анализ',
  stage_1: 'Этап 1 · метаданные',
  stage_2: 'Этап 2 · подготовка',
  stage_3: 'Этап 3 · OCR / речь',
  stage_4: 'Этап 4 · AI-анализ',
  stage_5: 'Этап 5 · группы',
  stage_6: 'Этап 6 · эмбеддинги',
  stage_7: 'Этап 7 · граф',
  stage_8: 'Этап 8 · лица',
  face_detection: 'Этап 8 · YuNet · обнаружение лиц',
  face_vectorization: 'Этап 8 · AdaFace · пакетная векторизация',
  stage_9: 'Этап 9 · генерация групп и ИИ-альбомов',
};

function secondsLabel(value: number) {
  const seconds = Math.max(0, Number(value) || 0);
  if (seconds < 1) return Math.round(seconds * 1000) + ' мс';
  if (seconds < 60) return seconds.toFixed(2) + ' с';
  const minutes = Math.floor(seconds / 60);
  const rest = Math.round(seconds % 60);
  return minutes + ' мин ' + rest + ' с';
}

export function AnalyticsSettings({ notify, currentUser, askConfirm }: any) {
  const [prefs, setPrefs] = useState<AnalyticsPrefs>(DEFAULT_PREFS);
  const [summary, setSummary] = useState<any>({ sample_count: 0, bucket_count: 0, buckets: [], hardware: {} });
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [resetting, setResetting] = useState(false);
  const [error, setError] = useState('');
  const canManage = currentUser?.role === 'owner' || currentUser?.role === 'admin';

  const refresh = useCallback(async () => {
    try {
      const [settings, aggregates] = await Promise.all([api.analyticsSettings(), api.analyticsSummary()]);
      setPrefs({ ...DEFAULT_PREFS, ...settings, upload_enabled: false, upload_available: false });
      setSummary(aggregates || { sample_count: 0, bucket_count: 0, buckets: [], hardware: {} });
      setError('');
    } catch (e: any) {
      setError(e.message || 'Не удалось загрузить аналитику.');
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    void refresh();
    const timer = window.setInterval(() => {
      if (prefs.enabled && prefs.collect_performance) {
        api.analyticsSummary().then(setSummary).catch(() => {});
      }
    }, 10000);
    return () => window.clearInterval(timer);
  }, [refresh, prefs.enabled, prefs.collect_performance]);

  const persist = async (patch: Partial<AnalyticsPrefs>) => {
    if (!canManage || saving) return;
    const previous = prefs;
    const next = { ...prefs, ...patch, upload_enabled: false };
    setPrefs(next);
    setSaving(true);
    try {
      const saved = await api.saveAnalyticsSettings({
        enabled: next.enabled,
        collect_performance: next.collect_performance,
        collect_hardware: next.collect_hardware,
        upload_enabled: false,
      });
      setPrefs({ ...DEFAULT_PREFS, ...saved, upload_enabled: false, upload_available: false });
      const aggregates = await api.analyticsSummary();
      setSummary(aggregates || summary);
      notify('Настройки аналитики сохранены.');
    } catch (e: any) {
      setPrefs(previous);
      setError(e.message || 'Не удалось сохранить настройки аналитики.');
      notify(e.message || 'Не удалось сохранить настройки аналитики.');
    } finally {
      setSaving(false);
    }
  };

  const reset = async () => {
    if (!canManage || saving || resetting) return;
    const confirmed = await askConfirm(
      'Сбросить всю локальную аналитику? Будут удалены накопленные измерения скорости обработки и история успешных обновлений. Настройки сбора и характеристики компьютера сохранятся. Старые длительности этапов перестанут использоваться для ETA, но журнал статусов файлов останется нетронутым. Это действие нельзя отменить.'
    );
    if (!confirmed) return;

    setResetting(true);
    setError('');
    try {
      const result = await api.resetAnalytics();
      await refresh();
      notify(
        'Аналитика сброшена. Удалено групп измерений: '
        + Number(result.processing_samples_cleared || 0)
        + ', историй обновлений: '
        + Number(result.update_records_cleared || 0)
        + '. Новые замеры будут собираться с нуля.'
      );
    } catch (e: any) {
      const message = e.message || 'Не удалось сбросить аналитику.';
      setError(message);
      notify(message);
    } finally {
      setResetting(false);
    }
  };

  const buckets = useMemo(() => Array.isArray(summary?.buckets) ? summary.buckets : [], [summary]);
  const updateInstalls = useMemo(() => Array.isArray(summary?.update_installs) ? summary.update_installs : [], [summary]);
  const hardware = prefs.hardware || summary.hardware || {};
  const operationCount = buckets.length;

  if (!canManage) {
    return <div className="hint-box"><LockKeyhole size={17} /><span>Управление системной аналитикой доступно владельцу или администратору.</span></div>;
  }

  return (
    <div className="analytics-settings">
      <section className="panel analytics-intro">
        <div className="analytics-intro-icon"><Activity size={21} /></div>
        <div>
          <div className="eyebrow">LOCAL PERFORMANCE TELEMETRY</div>
          <h2>Аналитика системы</h2>
          <p>Локальная статистика скорости обработки и характеристик компьютера включена по умолчанию и помогает точнее оценивать время обработки файлов, этапов и всего каталога.</p>
        </div>
        <span className={prefs.enabled ? 'badge completed' : 'badge'}>{prefs.enabled ? 'Включена' : 'Выключена'}</span>
      </section>

      {error && <div className="hint-box warning">{error}</div>}

      <section className="panel analytics-controls">
        <div className="analytics-toggle-row analytics-master">
          <div className="analytics-toggle-icon"><ShieldCheck size={19} /></div>
          <div className="analytics-toggle-copy">
            <b>Аналитика системы</b>
            <small>Главный переключатель. При включённой аналитике локальные агрегаты скорости помогают прогнозировать оставшееся время этапов, текущего файла и всего каталога. Сбор можно отключить в любой момент.</small>
          </div>
          <label className="switch-control" aria-label="Аналитика системы">
            <input type="checkbox" checked={prefs.enabled} disabled={saving || loading} onChange={e => void persist({ enabled: e.target.checked })} />
            <span />
          </label>
        </div>

        <div className="analytics-subsettings">
          <div className="analytics-toggle-row">
            <div className="analytics-toggle-icon"><BarChart3 size={18} /></div>
            <div className="analytics-toggle-copy">
              <b>Собирать скорость обработки</b>
              <small>Среднее, минимальное и максимальное время OCR, Whisper, Ollama Vision, YuNet, пакетной векторизации AdaFace, генерации групп и этапов конвейера. Данные агрегируются по размеру файла, типу медиа и длительности; генерация альбомов измеряется один раз на каталог. Отдельные записи о файлах не сохраняются.</small>
            </div>
            <label className="switch-control" aria-label="Собирать скорость обработки">
              <input type="checkbox" checked={prefs.collect_performance} disabled={!prefs.enabled || saving || loading} onChange={e => void persist({ collect_performance: e.target.checked })} />
              <span />
            </label>
          </div>

          <div className="analytics-toggle-row">
            <div className="analytics-toggle-icon"><Cpu size={18} /></div>
            <div className="analytics-toggle-copy">
              <b>Собирать характеристики компьютера</b>
              <small>Модель процессора, число ядер/потоков, объём RAM, видеокарта и VRAM, семейство ОС. Имя пользователя, имя ПК и серийные номера не читаются.</small>
            </div>
            <label className="switch-control" aria-label="Собирать характеристики компьютера">
              <input type="checkbox" checked={prefs.collect_hardware} disabled={!prefs.enabled || saving || loading} onChange={e => void persist({ collect_hardware: e.target.checked })} />
              <span />
            </label>
          </div>

          <div className="analytics-toggle-row analytics-upload-row">
            <div className="analytics-toggle-icon"><Send size={18} /></div>
            <div className="analytics-toggle-copy">
              <b>Отправлять на сервер</b>
              <small>В будущем агрегаты помогут подбирать подходящие модели для компьютеров с похожими характеристиками и ускорять обработку. Серверный протокол ещё не реализован: сейчас отправка полностью отключена, никаких сетевых запросов с аналитикой нет.</small>
            </div>
            <label className="switch-control" aria-label="Отправлять на сервер">
              <input type="checkbox" checked={false} disabled />
              <span />
            </label>
            <span className="badge">Скоро</span>
          </div>
        </div>
        {saving && <small className="analytics-saving">Сохраняю настройки…</small>}
      </section>

      <section className="panel analytics-summary">
        <div className="section-row">
          <div><h3>Локальная статистика</h3><p>Данные накапливаются локально во время обработки. Исторические файлы задним числом не пересчитываются; по мере накопления выборок прогноз становится точнее.</p></div>
          <div className="inline-actions">
            <button type="button" className="subtle-btn" onClick={() => void refresh()} disabled={loading || resetting}><Activity size={14} /> Обновить</button>
            <button type="button" className="subtle-btn danger-btn" onClick={() => void reset()} disabled={loading || saving || resetting} title="Удалить накопленные измерения скорости и историю обновлений">
              <Trash2 size={14} /> {resetting ? 'Сбрасываю…' : 'Сбросить аналитику'}
            </button>
          </div>
        </div>
        <div className="analytics-metrics">
          <div><small>Измерений в агрегатах</small><b>{Number(summary.sample_count || 0).toLocaleString('ru-RU')}</b></div>
          <div><small>Групп статистики</small><b>{Number(summary.bucket_count || operationCount).toLocaleString('ru-RU')}</b></div>
          <div><small>Типов операций</small><b>{new Set(buckets.map((item: any) => item.operation)).size}</b></div>
          <div><small>Успешных обновлений</small><b>{Number(summary.update_install_count || updateInstalls.length).toLocaleString('ru-RU')}</b></div>
        </div>
        {prefs.enabled && prefs.collect_hardware && Object.keys(hardware || {}).length > 0 && (
          <div className="analytics-hardware">
            <div className="analytics-section-title"><Cpu size={16} /><b>Характеристики этого ПК</b></div>
            <div className="analytics-hardware-grid">
              <span>CPU <b>{hardware.cpu || '—'}</b></span>
              <span>Ядра / потоки <b>{hardware.physical_cores ?? '—'} / {hardware.logical_threads ?? '—'}</b></span>
              <span>RAM <b>{hardware.ram_gb != null ? hardware.ram_gb + ' ГБ' : '—'}</b></span>
              <span>GPU <b>{hardware.gpu || '—'}</b></span>
              <span>VRAM <b>{hardware.gpu_vram_mb ? Math.round(hardware.gpu_vram_mb / 1024 * 10) / 10 + ' ГБ' : '—'}</b></span>
              <span>ОС <b>{[hardware.os_family, hardware.os_release].filter(Boolean).join(' ') || '—'}</b></span>
            </div>
            <small>Профиль используется только для локального разделения статистики. Отправки на сервер нет.</small>
          </div>
        )}

        {prefs.enabled && prefs.collect_performance && (
          <div className="analytics-update-history">
            <div className="analytics-section-title"><Activity size={16} /><b>История успешных обновлений</b></div>
            <p className="muted">Время измеряется от остановки старых backend/Node-процессов до запуска новой версии и успешных HTTP-проверок API и frontend. В историю попадают только подтверждённые обновления.</p>
            {updateInstalls.length ? (
              <div className="analytics-table-wrap">
                <table className="analytics-table">
                  <thead><tr><th>Версия</th><th>Длительность</th><th>Успешно запущена</th></tr></thead>
                  <tbody>
                    {updateInstalls.map((item: any, index: number) => (
                      <tr key={String(item.version) + String(item.completed_at) + index}>
                        <td><b>{item.version || '—'}</b></td>
                        <td>{secondsLabel(item.duration_seconds)}</td>
                        <td>{item.completed_at ? new Date(item.completed_at).toLocaleString('ru-RU') : '—'}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            ) : (
              <div className="analytics-empty"><Clock3 size={20} /><b>Пока нет измерений обновлений</b><span>После следующего успешного обновления здесь появятся его версия и длительность.</span></div>
            )}
          </div>
        )}

        {!prefs.enabled || !prefs.collect_performance ? (
          <div className="analytics-empty"><Database size={22} /><b>Пока нет измерений скорости</b><span>Измерения появятся после обработки следующих файлов. Аналитика остаётся локальной и используется для ETA.</span></div>
        ) : !buckets.length ? (
          <div className="analytics-empty"><BarChart3 size={22} /><b>Пока нет измерений</b><span>Новые измерения появятся после обработки следующих файлов. Время операций будет усредняться внутри групп размера и длительности.</span></div>
        ) : (
          <div className="analytics-table-wrap">
            <table className="analytics-table">
              <thead><tr><th>Операция</th><th>Медиа / размер</th><th>Длительность</th><th>Выборок</th><th>Среднее</th><th>Мин. / макс.</th></tr></thead>
              <tbody>
                {buckets.map((item: any, index: number) => (
                  <tr key={item.operation + item.media_type + item.size_bucket + item.duration_bucket + index}>
                    <td>{OPERATION_LABELS[item.operation] || item.operation}</td>
                    <td>{item.media_type} · {item.size_bucket}</td>
                    <td>{item.duration_bucket === 'not_applicable' ? '—' : item.duration_bucket}</td>
                    <td>{Number(item.sample_count || 0).toLocaleString('ru-RU')}</td>
                    <td><b>{secondsLabel(item.average_seconds)}</b></td>
                    <td>{secondsLabel(item.min_seconds)} / {secondsLabel(item.max_seconds)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </section>
      <div className="hint-box"><LockKeyhole size={16} /><span>Аналитика остаётся в локальной SQLite. Сохраняются агрегаты обработки и версия/длительность подтверждённых обновлений; имя, путь, содержимое, ID и хеши файлов не записываются. Кнопка сброса удаляет эти замеры, но сохраняет настройки, профиль компьютера и журнал статусов обработки. Отправка на сервер отключена.</span></div>
    </div>
  );
}
