// SPDX-License-Identifier: GPL-3.0-only
const base = '/api';
let accessToken: string | null = null;
let refreshInFlight: Promise<string | null> | null = null;

export function setAccessToken(value: string | null) {
  accessToken = value;
}
export function getAccessToken() {
  return accessToken;
}

async function refreshAccessToken(): Promise<string | null> {
  if (!refreshInFlight) {
    refreshInFlight = (async () => {
      try {
        const response = await fetch(`${base}/auth/refresh`, {
          method: 'POST', credentials: 'include', headers: { 'Content-Type': 'application/json' },
        });
        if (!response.ok) return null;
        const data = await response.json();
        accessToken = data.access_token || null;
        return accessToken;
      } catch {
        return null;
      } finally {
        refreshInFlight = null;
      }
    })();
  }
  return refreshInFlight;
}

async function request<T>(url: string, options: RequestInit = {}, canRefresh = true): Promise<T> {
  const headers = new Headers(options.headers || {});
  if (options.body && !(options.body instanceof FormData) && !headers.has('Content-Type')) {
    headers.set('Content-Type', 'application/json');
  }
  if (accessToken) headers.set('Authorization', `Bearer ${accessToken}`);
  const response = await fetch(base + url, {
    ...options, headers, credentials: 'include',
  });
  if (response.status === 401 && canRefresh && !url.startsWith('/auth/')) {
    const token = await refreshAccessToken();
    if (token) return request<T>(url, options, false);
    accessToken = null;
    window.dispatchEvent(new CustomEvent('rosh:auth-expired'));
  }
  if (!response.ok) {
    const body = await response.json().catch(() => ({ detail: response.statusText }));
    throw new Error(body.detail || 'Ошибка запроса');
  }
  if (response.status === 204) return undefined as T;
  return response.json();
}

export const api = {
  authStatus: () => request<any>('/auth/status', {}, false),
  authBootstrap: async (payload: any) => {
    const result = await request<any>('/auth/bootstrap', { method: 'POST', body: JSON.stringify(payload) }, false);
    setAccessToken(result.access_token);
    return result;
  },
  authLogin: async (username: string, password: string) => {
    const result = await request<any>('/auth/login', { method: 'POST', body: JSON.stringify({ username, password }) }, false);
    setAccessToken(result.access_token);
    return result;
  },
  authRefresh: () => refreshAccessToken(),
  authMe: () => request<any>('/auth/me'),
  changePassword: async (current_password: string, new_password: string) => {
    const result = await request<any>('/auth/change-password', { method: 'POST', body: JSON.stringify({ current_password, new_password }) });
    if (result.access_token) setAccessToken(result.access_token);
    return result;
  },
  authLogout: async () => {
    try { await request<any>('/auth/logout', { method: 'POST' }, false); }
    finally { setAccessToken(null); }
  },
  users: () => request<any[]>('/auth/users'),
  createUser: (payload: any) => request<any>('/auth/users', { method: 'POST', body: JSON.stringify(payload) }),
  updateUser: (id: number, payload: any) => request<any>(`/auth/users/${id}`, { method: 'PATCH', body: JSON.stringify(payload) }),
  deleteUser: (id: number) => request<any>(`/auth/users/${id}`, { method: 'DELETE' }),
  sessions: () => request<any[]>('/auth/sessions'),
  revokeSession: (id: string) => request<any>(`/auth/sessions/${encodeURIComponent(id)}`, { method: 'DELETE' }),
  dashboard: () => request<any>('/dashboard'),
  system: () => request<any>('/system'),
  mcpSettings: () => request<any>('/mcp/settings'),
  saveMcpSettings: (payload: any) => request<any>('/mcp/settings', { method: 'POST', body: JSON.stringify(payload) }),
  mcpLogs: () => request<any[]>('/mcp/logs'),
  clearMcpLogs: () => request<any>('/mcp/logs', { method: 'DELETE' }),
  databasePerformance: () => request<any>('/system/database-performance'),
  analyticsSettings: () => request<any>('/system/analytics/settings'),
  saveAnalyticsSettings: (payload:any) => request<any>('/system/analytics/settings', { method:'POST', body:JSON.stringify(payload) }),
  analyticsSummary: () => request<any>('/system/analytics/summary'),
  resetAnalytics: () => request<any>('/system/analytics/reset', { method:'POST' }),
  saveDatabasePerformance: (payload:any) => request<any>('/system/database-performance', { method: 'POST', body: JSON.stringify(payload) }),
  optimizeDatabases: () => request<any>('/system/database-performance/optimize', { method: 'POST' }),
  graphResyncStatus: () => request<any>('/system/database-performance/graph-resync'),
  resyncGraphFromSqlite: () => request<any>('/system/database-performance/graph-resync', { method: 'POST' }),
  service: () => request<any>('/system/service'),
  systemLogs: (source='all',level='problems',limit=100,offset=0) => request<any>(`/system/logs?source=${encodeURIComponent(source)}&level=${encodeURIComponent(level)}&limit=${limit}&offset=${offset}`),
  reportFrontendLog: (payload:any) => request<any>('/system/logs/frontend', { method:'POST', body:JSON.stringify(payload) }),
  recoverySettings: () => request<any>('/system/recovery'),
  saveRecoverySettings: (payload:any) => request<any>('/system/recovery',{method:'POST',body:JSON.stringify(payload)}),
  checkUpdatesNow: () => request<any>('/system/updates/check',{method:'POST'}),
  network: () => request<any>('/system/network'),
  saveNetwork: (payload: any) => request<any>('/system/network', { method: 'POST', body: JSON.stringify(payload) }),
  restartService: () => request<any>('/system/restart', { method: 'POST' }),
  updateProgress: () => request<any>('/system/updates/progress?_='+Date.now(), { cache: 'no-store' }),
  updateSettings: () => request<any>('/system/updates?_='+Date.now(), { cache: 'no-store' }),
  saveUpdateSettings: (payload:any) => request<any>('/system/updates', { method: 'POST', body: JSON.stringify(payload) }),
  applyUpdate: () => request<any>('/system/updates/apply', { method: 'POST' }),
  applyServerRollback: (restore_version:string) => request<any>('/system/updates/rollback', { method:'POST', body:JSON.stringify({restore_version}) }),
  dismissServerRollback: (server_version:string) => request<any>('/system/updates/rollback/dismiss', { method:'POST', body:JSON.stringify({server_version}) }),
  dismissUpdateDiagnostics: (attempt_id='') => request<any>('/system/updates/diagnostics/dismiss', { method:'POST', body:JSON.stringify({attempt_id}) }),
  firewall: (action: 'enable' | 'disable') => request<any>('/system/firewall', { method: 'POST', body: JSON.stringify({ action }) }),
  systemNotifications: () => request<any>('/system/notifications'),
  saveSystemNotifications: (payload: any) => request<any>('/system/notifications', { method: 'POST', body: JSON.stringify(payload) }),
  stopService: () => request<any>('/system/shutdown', { method: 'POST' }),
  contextMenu: () => request<any>('/system/context-menu'),
  installContextMenu: () => request<any>('/system/context-menu', { method: 'POST' }),
  uninstallContextMenu: () => request<any>('/system/context-menu', { method: 'DELETE' }),
  catalogs: () => request<any[]>('/catalogs'),
  addCatalog: (path: string, watch = false) => request<any>('/catalogs', { method: 'POST', body: JSON.stringify({ path, watch, recursive: true }) }),
  scan: (id: number) => request<any>(`/catalogs/${id}/scan`, { method: 'POST' }),
  scanAll: () => request<any>('/scan-all', { method: 'POST' }),
  discoveryStatus: () => request<any>('/discovery/status'),
  startDiscovery: (roots?: string[]) => request<any>('/discovery/start', { method: 'POST', body: JSON.stringify({ roots: roots || [] }) }),
  pauseDiscovery: () => request<any>('/discovery/pause', { method: 'POST' }),
  resumeDiscovery: () => request<any>('/discovery/resume', { method: 'POST' }),
  stopDiscovery: () => request<any>('/discovery/stop', { method: 'POST' }),
  queuePendingAnalysis: () => request<any>('/analysis/queue-pending', { method: 'POST' }),
  updateCatalog: (id: number, payload: any) => request<any>(`/catalogs/${id}`, { method: 'PATCH', body: JSON.stringify(payload) }),
  deleteCatalog: (id: number) => request<any>(`/catalogs/${id}`, { method: 'DELETE' }),
  removeCatalog: (id: number, mode: 'hide'|'delete') => request<any>(`/catalogs/${id}/remove`, { method: 'POST', body: JSON.stringify({ mode }) }),
  catalogRemovalProgress: (id: number) => request<any>(`/catalogs/${id}/remove/progress`, { cache: 'no-store' }),
  importFiles: (paths: string[]) => request<any>('/import-files', { method: 'POST', body: JSON.stringify({ paths }) }),
  media: (page = 1, type = 'all', q = '', range: any = {}) => { const params=new URLSearchParams({page:String(page),limit:'48',type,q}); if(range.hidden)params.set('hidden','true'); if(range.favorite)params.set('favorite','true'); if(range.from)params.set('date_from',range.from); if(range.to)params.set('date_to',range.to); return request<any>(`/media?${params.toString()}`); },
  setMediaHidden: (id:number, hidden:boolean) => request<any>(`/media/${id}/hidden`,{method:'POST',body:JSON.stringify({hidden})}),
  setMediaFavorite: (id:number, favorite:boolean) => request<any>(`/media/${id}/favorite`,{method:'POST',body:JSON.stringify({favorite})}),
  favoritesMedia: (page=1) => request<any>(`/media?page=${page}&limit=48&favorite=true`),
  hiddenCount: () => request<any>('/hidden/count'),
  hiddenMedia: (page=1) => request<any>(`/media?page=${page}&limit=48&hidden=true`),
  mediaForDate: (date: string) => request<any>(`/media?date=${encodeURIComponent(date)}&limit=100`),
  mediaDetail: (id:number) => request<any>(`/media/${id}`),
  mediaDimensionsStatus: () => request<any>('/maintenance/media-dimensions'),
  startMediaDimensionsRepair: () => request<any>('/maintenance/media-dimensions', { method: 'POST' }),
  ocrBlocks: (id:number) => request<any>(`/media/${id}/ocr-blocks`),
  objectBoxes: (id:number) => request<any>(`/media/${id}/object-boxes`),
  rescanOcr: (id:number) => request<any>(`/media/${id}/ocr/rescan`, { method: 'POST' }),
  previewOcrRebuildStatus: () => request<any>('/maintenance/previews-ocr'),
  startPreviewOcrRebuild: () => request<any>('/maintenance/previews-ocr', { method: 'POST' }),
  duplicates: (page = 1, options: {sha256?:boolean;phash?:boolean;series?:boolean;sensitivity?:number} = {}) => { const params=new URLSearchParams({page:String(page),include_sha256:String(options.sha256!==false),include_phash:String(!!options.phash),include_series:String(!!options.series),sensitivity:String(options.sensitivity??55)}); return request<any>(`/duplicates?${params.toString()}`); },
  visualDuplicates: (mediaId: number, sensitivity = 55, limit = 10) => request<any>(`/duplicates/visual?media_id=${mediaId}&sensitivity=${sensitivity}&limit=${limit}`),
  searchByFile: (payload: FormData) => request<any>('/search/by-file', {method:'POST',body:payload}),
  groups: () => request<any[]>('/groups'),
  regenerateAiGroups: () => request<any>('/groups/regenerate-ai', { method: 'POST', body: JSON.stringify({}) }),
  createGroup: (name: string, description: string, kind: string, rules = '', auto_enabled = false, threshold = .65, privacy: any = {}) => request<any>('/groups', { method: 'POST', body: JSON.stringify({ name, description, kind, rules, auto_enabled, threshold, ...privacy }) }),
  updateGroup: (id: number, payload: any) => request<any>(`/groups/${id}`, { method: 'PATCH', body: JSON.stringify(payload) }),
  deleteGroup: (id: number) => request<any>(`/groups/${id}`, { method: 'DELETE' }),
  deleteAllGroups: () => request<any>('/groups', { method: 'DELETE' }),
  groupFiles: (id: number) => request<any>(`/groups/${id}/files`),
  unlockGroup: (id: number, password: string) => request<any>(`/groups/${id}/unlock`, { method: 'POST', body: JSON.stringify({ password }) }),
  groupPermissions: (id: number) => request<any>(`/groups/${id}/permissions`),
  setGroupPermissions: (id: number, user_ids: number[]) => request<any>(`/groups/${id}/permissions`, { method: 'PUT', body: JSON.stringify({ user_ids }) }),
  populateGroup: (id: number) => request<any>(`/groups/${id}/populate`, { method: 'POST' }),
  addToGroup: (groupId: number, fileId: number) => request<any>(`/groups/${groupId}/files/${fileId}`, { method: 'POST' }),
  removeFromGroup: (groupId: number, fileId: number) => request<any>(`/groups/${groupId}/files/${fileId}`, { method: 'DELETE' }),
  jobs: (offset = 0, limit = 100, status?: string, catalog_id?: number) => {
    const params = new URLSearchParams({ offset: String(offset), limit: String(limit) });
    if (status) params.set('status_filter', status);
    if (catalog_id) params.set('catalog_id', String(catalog_id));
    return request<any>(`/jobs?${params.toString()}`);
  },
  hashJobs: (offset = 0, limit = 100, status?: string, catalog_id?: number) => {
    const params = new URLSearchParams({ offset: String(offset), limit: String(limit) });
    if (status) params.set('status_filter', status);
    if (catalog_id) params.set('catalog_id', String(catalog_id));
    return request<any>(`/queue/hash-jobs?${params.toString()}`);
  },
  hashQueue: () => request<any>('/queue/hash-status'),
  hashAudit: (catalog_id?: number) => request<any>(`/queue/hash-audit${catalog_id ? `?catalog_id=${catalog_id}` : ''}`),
  rebuildMissingHashes: (include_perceptual=true, catalog_id?: number) => request<any>(`/queue/hash/rebuild-missing?include_perceptual=${include_perceptual}${catalog_id ? `&catalog_id=${catalog_id}` : ''}`, { method: 'POST' }),
  hashErrors: (offset = 0, limit = 100) => request<any>(`/queue/hash-errors?offset=${offset}&limit=${limit}`),
  retryFailedHashes: () => request<any>('/queue/hash/retry-failed', { method: 'POST' }),
  buildPerceptualHashes: () => request<any>('/queue/hash/build-perceptual', { method: 'POST' }),
  processingCapabilities: () => request<any>('/processing/capabilities'),
  processingStageSummary: (catalog_id?: number) => request<any>(`/processing/stage-summary${catalog_id ? `?catalog_id=${catalog_id}` : ''}`),
  processingStageJobs: (offset=0,limit=100,status?:string,catalog_id?:number,stage_index?:number) => {
    const params=new URLSearchParams({offset:String(offset),limit:String(limit)});
    if(status)params.set('status_filter',status);
    if(catalog_id)params.set('catalog_id',String(catalog_id));
    if(stage_index)params.set('stage_index',String(stage_index));
    return request<any>(`/processing/stage-jobs?${params.toString()}`);
  },
  restartFromStage: (catalog_id: number, stage_index: number) => request<any>(`/processing/catalogs/${catalog_id}/restart-from-stage`, { method: 'POST', body: JSON.stringify({ stage_index }) }),
  processingCatalogs: () => request<any>('/processing/catalogs'),
  restartCurrentAnalysis: (job_id: number) => request<any>('/processing/restart-current', { method: 'POST', body: JSON.stringify({ job_id }) }),
  catalogProcessingAction: (id: number, action: 'start'|'pause'|'cancel') => request<any>(`/processing/catalogs/${id}/${action}`, { method: 'POST' }),
  visualIndexStatus: () => request<any>('/visual-index/status'),
  nudenetStatus: () => request<any>('/nudenet/status'),
  rebuildNudenet: () => request<any>('/nudenet/rebuild', { method: 'POST' }),
  rebuildVisualIndex: () => request<any>('/visual-index/rebuild', { method: 'POST' }),
  visualSearch: (q: string) => request<any>(`/search/visual?q=${encodeURIComponent(q)}`),
  retryJob: (id: number) => request<any>(`/jobs/${id}/retry`, { method: 'POST' }),
  action: (action: string) => request<any>(`/processing/${action}`, { method: 'POST' }),
  modules: () => request<any>('/modules'),
  siglipStatus: () => request<any>('/modules/siglip/status'),
  checkSiglip: () => request<any>('/modules/siglip/check',{method:'POST'}),
  scanModules: () => request<any>('/modules/scan',{method:'POST'}),
  updateModule: (id:string,payload:any) => request<any>(`/modules/${id}`,{method:'PATCH',body:JSON.stringify(payload)}),
  installModule: (id:string) => request<any>(`/modules/${id}/install`,{method:'POST'}),
  uninstallModule: (id:string) => request<any>(`/modules/${id}`,{method:'DELETE'}),
  models: () => request<any>('/models'),
  runningModels: () => request<any>('/models/running'),
  pullModel: (name: string) => request<any>('/models/pull', { method: 'POST', body: JSON.stringify({ name }) }),
  unloadModel: (name: string) => request<any>('/models/unload', { method: 'POST', body: JSON.stringify({ name }) }),
  modelConfig: () => request<any>('/model-config'),
  setWorkloadPreset: (name: string) => request<any>('/workload-preset', { method: 'POST', body: JSON.stringify({ name }) }),
  adultStatus: () => request<any>('/adult/status'),
  unlockAdult: (password = '') => request<any>('/adult/unlock', { method: 'POST', body: JSON.stringify({ password }) }),
  unlockAdultMedia: (id: number, password = '') => request<any>(`/adult/media/${id}/unlock`, { method: 'POST', body: JSON.stringify({ password }) }),
  setAdultPin: (pin: string, owner_password: string) => request<any>('/adult/pin', { method: 'POST', body: JSON.stringify({ pin, owner_password }) }),
  verifyAdultSettings: (credential: string) => request<any>('/adult/settings/verify', { method: 'POST', body: JSON.stringify({ credential }) }),
  lockAdult: () => request<any>('/adult/lock', { method: 'POST' }),
  hiddenAlbumStatus: () => request<any>('/hidden/status'),
  setHiddenAlbumPin: (pin:string,owner_password:string) => request<any>('/hidden/pin',{method:'POST',body:JSON.stringify({pin,owner_password})}),
  setHiddenAlbumPermissions: (user_ids:number[]) => request<any>('/hidden/permissions',{method:'POST',body:JSON.stringify({user_ids})}),
  unlockHiddenAlbum: (pin:string) => request<any>('/hidden/unlock',{method:'POST',body:JSON.stringify({pin})}),
  lockHiddenAlbum: () => request<any>('/hidden/lock',{method:'POST'}),
  setAdultPassword: (password: string) => request<any>('/adult/password', { method: 'POST', body: JSON.stringify({ password }) }),
  clearAdultPassword: () => request<any>('/adult/password', { method: 'DELETE' }),
  setMediaAdult: (id: number, is_adult: boolean) => request<any>(`/media/${id}/adult`, { method: 'POST', body: JSON.stringify({ is_adult }) }),
  saveModelConfig: (config: any) => request<any>('/model-config', { method: 'POST', body: JSON.stringify(config) }),
  vectorReindex: () => request<any>('/vectors/reindex', { method: 'POST' }),
  vectorReindexStatus: () => request<any>('/vectors/reindex'),
  search: (q: string) => request<any>(`/search?q=${encodeURIComponent(q)}`),
  calendar: (year: number) => request<any>(`/calendar?year=${year}`),
  graph: () => request<any>('/graph'),
  graphNetwork: (options:any = {}) => {
    const params = new URLSearchParams({
      catalog_path: String(options.catalog_path || ''),
      limit: String(options.limit ?? 120),
      depth: String(options.depth ?? 3),
      include_tags: String(options.include_tags !== false),
      include_groups: String(options.include_groups !== false),
      include_events: String(options.include_events !== false),
      include_faces: String(options.include_faces !== false),
      include_single_faces: String(options.include_single_faces === true),
      include_locations: String(options.include_locations !== false),
      include_entities: String(options.include_entities !== false),
      include_similar: String(options.include_similar !== false),
    });
    return request<any>(`/graph/network?${params.toString()}`);
  },
  graphHierarchy: (parentId = '', offset = 0, limit = 48) => request<any>(`/graph/hierarchy?parent_id=${encodeURIComponent(parentId)}&offset=${offset}&limit=${limit}`),
  graphBuildStatus: () => request<any>('/graph/build/status'),
  startGraphBuild: (payload: {resume?:boolean; incremental?:boolean} = {}) => request<any>('/graph/build', {method:'POST',body:JSON.stringify(payload)}),
  stopGraphBuild: () => request<any>('/graph/build/stop', {method:'POST'}),
  cleanupGraph: () => request<any>('/graph/cleanup', {method:'POST'}),
  cleanupLegacyGraph: () => request<any>('/graph/cleanup/legacy', {method:'POST'}),
  chat: (message: string) => request<any>('/chat', { method: 'POST', body: JSON.stringify({ message }) }),
  mapPlaces: (bounds:any) => { const params=new URLSearchParams({north:String(bounds.north),south:String(bounds.south),east:String(bounds.east),west:String(bounds.west),zoom:String(bounds.zoom),media_type:String(bounds.media_type||'all')}); return request<any>(`/places/map?${params.toString()}`); },
  events: () => request<any[]>('/events'),
  faces: () => request<any>('/faces'),
  faceModels: () => request<any>('/faces/models'),
  verifyFaceModels: () => request<any>('/faces/models/verify', { method: 'POST' }),
  downloadFaceModels: () => request<any>('/faces/models/download', { method: 'POST' }),
  faceWorkerStatus: () => request<any>('/faces/worker/status'),
  faceRecognitionSettings: () => request<any>('/faces/settings'),
  saveFaceRecognitionSettings: (payload:any) => request<any>('/faces/settings', { method:'PUT', body:JSON.stringify(payload) }),
  resetFaceRecognitionSettings: () => request<any>('/faces/settings/reset', { method:'POST' }),
  reclusterFaces: () => request<any>('/faces/recluster', { method:'POST' }),
  faceProfileRegions: (id:number,after=0,limit=48,view:'faces'|'media'='faces') => request<any>(`/faces/profiles/${id}/regions?${new URLSearchParams({after:String(after),limit:String(limit),view}).toString()}`),
  renameFaceProfile: (id:number,name:string) => request<any>(`/faces/profiles/${id}`, {method:'PATCH',body:JSON.stringify({name})}),
  verifyFaces: (id:number,region_ids:number[]) => request<any>(`/faces/profiles/${id}/verify`, {method:'POST',body:JSON.stringify({region_ids})}),
  moveFaceRegions: (payload:any) => request<any>('/faces/regions/move', {method:'POST',body:JSON.stringify(payload)}),
  mergeFaceProfiles: (source_profile_id:number,target_profile_id:number) => request<any>('/faces/profiles/merge', {method:'POST',body:JSON.stringify({source_profile_id,target_profile_id})}),
  ignoreFaceRegions: (region_ids:number[]) => request<any>('/faces/regions/ignore', {method:'POST',body:JSON.stringify({region_ids})}),
  reevaluateFaces: () => request<any>('/faces/re-evaluate', {method:'POST'}),
  rescanFaces: () => request<any>('/faces/rescan', {method:'POST'}),
  retryFaceErrors: () => request<any>('/faces/retry-errors', {method:'POST'}),
  backupStatus: () => request<any>('/backups'),
  saveBackupConfig: (payload:any) => request<any>('/backups/config',{method:'POST',body:JSON.stringify(payload)}),
  createBackup: (password='') => request<any>('/backups/create',{method:'POST',body:JSON.stringify({password})}),
};
