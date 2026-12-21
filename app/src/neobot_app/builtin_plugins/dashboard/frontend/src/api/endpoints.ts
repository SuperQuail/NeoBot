// endpoints.ts —— 后端 /api/* 端点集中封装（返回类型来自 ./types）
import { deleteJSON, getJSON, getResult, postJSON, putJSON } from './client';
import type {
  ActiveUser,
  PluginConflict,
  ArchiveDeleteBody,
  ArchiveItemDetail,
  ArchiveItemQuery,
  ArchiveItemsPayload,
  ArchiveSnapshotDetail,
  ArchiveSnapshotsPayload,
  ArchiveSummarizeTask,
  ArchiveUpdateBody,
  ArchivesPayload,
  BillingPayload,
  BillingPreviewResult,
  BotSummary,
  ChatFlowDetailPayload,
  ChatFlowLatestPrompt,
  ChatFlowPromptEntry,
  ChatFlowPromptMeta,
  ChatFlowPromptPayload,
  ChatFlowPromptsPayload,
  ChatFlowsPayload,
  ConfigChanges,
  ConfigDocument,
  DeployStatus,
  EnvPayload,
  OfficialDeploy,
  ExtensionEntry,
  LogPayload,
  MagpieCatalog,
  MagpieOpenResult,
  MagpieStatus,
  MagpieUpdateInfo,
  ModelsPayload,
  Overview,
  PluginConflictSide,
  PluginListPayload,
  PluginSurfacePayload,
  PluginActionPayload,
  PluginView,
  PromptAnalysisPayload,
  PromptPreviewPayload,
  PromptsPayload,
  ProxyInfo,
  RankPayload,
  Result,
  ScheduledTaskActionBody,
  ScheduledTasksPayload,
  SeriesPayload,
  SeriesPoint,
  ServiceItem,
  SystemInfo,
  TasksPayload,
  UsagePayload,
  UsageRecordsPayload,
} from './types';

export interface SimpleMessage {
  message?: string;
  /** 保存/重载类接口会带回「已生效 / 需重启」明细 */
  changes?: ConfigChanges;
  ok?: boolean;
  model_ref?: string;
  saved_model_ref?: string;
  provider?: string;
  model_name?: string;
  url?: string;
  proxy?: string;
  reachable?: boolean;
  authorized?: boolean;
  model_found?: boolean;
  latency_ms?: number;
  status?: number;
  detail?: string;
  models?: string[];
  /** 显式替换时的备份路径（spec(4) R27） */
  backup_path?: string;
  /** 安装/更新解析出的版本 */
  version?: string;
  /** 安装冲突（HTTP 409）：两侧来源与版本 + 只能二选一 */
  conflict?: PluginConflict | null;
  /** 仅探测未写盘 */
  dry_run?: boolean;
  [key: string]: unknown;
}

/** 指定插件目标启停状态；省略请求体时兼容旧的反转操作。 */
export interface PluginToggleBody {
  enabled: boolean;
  /** 页面读取到的旧状态，不一致时服务端返回 409。 */
  expected_enabled?: boolean;
}

export interface ChangePasswordBody {
  current_password: string;
  new_password: string;
  confirm: string;
}

export interface ChangePasswordResult {
  reauthenticate: boolean;
  message?: string;
}

/** 运行状态（/api/admin/power，待机 / 软重启） */
export interface PowerState {
  ok?: boolean;
  /** 待机服务不可用时为 false，其余字段可能缺省 */
  available?: boolean;
  /** 包括运行/待机以及停止、启动、清理失败等生命周期阶段。 */
  state?: string;
  standby?: boolean;
  /** 后台生命周期操作尚未完成，此时禁止创建新运行时。 */
  transition?: boolean;
  phase?: string;
  reason?: string;
  operator?: string;
  /** 进入待机的时间戳与可读文本 */
  since?: number;
  since_text?: string;
  standby_seconds?: number;
  /** 待机期间是否保持 OneBot 连接 */
  connect_onebot?: boolean;
  /** 写操作（待机 / 恢复 / 软重启 / OneBot）返回的提示文案 */
  message?: string;
}

export interface PluginConfigSaveBody {
  revision?: string;
  mode: 'form' | 'toml';
  reload?: boolean;
  source?: string;
  config?: Record<string, unknown>;
}

export type ConfigSaveBody = PluginConfigSaveBody;

/** 完整提示词历史的过滤参数（空串 = 全部聊天流） */
const promptsPath = (key: string): string =>
  '/api/chat-flows/prompts' + (key ? '?key=' + encodeURIComponent(key) : '');

/** 档案列表查询串：只带上非空条件，避免把空筛选写进 URL */
export function archiveItemsQuery(query: ArchiveItemQuery): string {
  const params = new URLSearchParams();
  params.set('table', query.table);
  if (query.keyQuery) params.set('key_query', query.keyQuery);
  if (query.valueQuery) params.set('value_query', query.valueQuery);
  if (query.tags) params.set('tags', query.tags);
  params.set('limit', String(query.limit ?? 50));
  params.set('offset', String(query.offset ?? 0));
  if (query.overLimitOnly) params.set('over_limit', '1');
  return params.toString();
}

export const api = {
  // 鉴权
  login: (password: string) =>
    postJSON<{ token?: string; csrf_token?: string }>('/api/auth/login', { password }),
  setup: (password: string, confirm: string) =>
    postJSON<{ token?: string; csrf_token?: string }>('/api/auth/setup', { password, confirm }),
  logout: () => postJSON<SimpleMessage>('/api/auth/logout'),
  changePassword: (body: ChangePasswordBody) => postJSON<ChangePasswordResult>('/api/auth/password', body),
  me: () => getResult<{ authenticated?: boolean }>('/api/auth/me'),

  // 概览 / 统计
  overview: () => getJSON<Overview>('/api/overview'),
  bots: () => getJSON<BotSummary[]>('/api/bots'),
  system: () => getJSON<SystemInfo>('/api/system'),
  services: () => getJSON<{ items?: ServiceItem[] }>('/api/services'),
  tasks: () => getJSON<TasksPayload>('/api/tasks'),
  botDetail: () => getJSON<BotSummary>('/api/bot/detail'),
  logs: (limit = 80) => getJSON<LogPayload>('/api/logs?limit=' + limit),
  logsSince: (since: number, limit = 500) =>
    getJSON<LogPayload>('/api/logs?since=' + since + '&limit=' + limit),
  seriesMessages: (days = 30) => getJSON<SeriesPayload>('/api/series/messages?days=' + days),
  seriesLatency: () => getJSON<SeriesPayload>('/api/series/latency'),
  statsApiCalls: (limit = 10) => getJSON<RankPayload>('/api/stats/api-calls?limit=' + limit),
  statsActiveUsers: (limit = 10) =>
    getJSON<RankPayload & { items?: ActiveUser[] }>('/api/stats/active-users?limit=' + limit),
  statsUsage: (hours = 24) => getJSON<UsagePayload>('/api/stats/usage?hours=' + hours),
  seriesUsage: (hours = 24, bucket = 'hour') =>
    getResult<UsagePayload>('/api/series/usage?hours=' + hours + '&bucket=' + bucket),
  /** 最近调用明细：来源列（内建 / 脚本 / 兜底）+ 按需分项（spec(4) Part A） */
  usageRecords: (hours = 24, limit = 20, detail = false) =>
    getResult<UsageRecordsPayload>(
      '/api/stats/usage/records?hours=' + hours + '&limit=' + limit + '&detail=' + (detail ? '1' : '0'),
    ),

  // 计费脚本（spec(4) Part A）
  configBilling: () => getResult<BillingPayload>('/api/config/billing'),
  configBillingReload: (scripts?: string[]) =>
    postJSON<BillingPayload>('/api/config/billing/reload', scripts ? { scripts } : {}),
  configBillingPreview: (body: {
    model_key?: string;
    billing_script?: string;
    billing_config?: Record<string, unknown>;
    usage?: Record<string, unknown>;
    occurred_at?: string;
  }) => postJSON<BillingPreviewResult>('/api/config/billing/preview', body),

  // 提示词分析
  analysisPrompts: () => getJSON<PromptAnalysisPayload>('/api/analysis/prompts'),

  // 提示词模板（data/prompts）
  prompts: () => getResult<PromptsPayload>('/api/prompts'),
  promptsPreview: (body: {
    template?: string;
    section?: string;
    path?: string;
    values?: Record<string, string>;
  }) => postJSON<PromptPreviewPayload>('/api/prompts/preview', body),
  promptsSave: (body: { section: string; path: string; value: string }) =>
    postJSON<SimpleMessage>('/api/prompts/save', body),
  promptsReset: (body: { section: string; path: string }) =>
    postJSON<SimpleMessage>('/api/prompts/reset', body),

  // 聊天流（最近一次发给模型的内容 + 后台任务）
  chatFlows: () => getJSON<ChatFlowsPayload>('/api/chat-flows'),
  chatFlowDetail: (key: string) =>
    getJSON<ChatFlowDetailPayload>('/api/chat-flows/detail?key=' + encodeURIComponent(key)),

  // 提示词历史（spec(3) 建立，spec(10) 纯内存 + 逐份 diff：列表只给元数据，正文按需读取、不截断）
  chatFlowPrompts: (key = '') => getJSON<ChatFlowPromptsPayload>(promptsPath(key)),
  chatFlowPrompt: (seq: number) =>
    getJSON<ChatFlowPromptPayload>('/api/chat-flows/prompt?seq=' + encodeURIComponent(String(seq))),
  chatFlowPromptClear: () => postJSON<SimpleMessage>('/api/chat-flows/prompts/clear'),
  /**
   * 默认视图：一次拿到元数据列表**和**最新一份全文（列表接口不返回正文）。
   * 这样进入页面 / 切换聊天流时只请求一次；切换到历史里的其它份才走 chatFlowPrompt。
   */
  chatFlowPromptLatest: async (key = ''): Promise<ChatFlowLatestPrompt | null> => {
    const list = await getJSON<ChatFlowPromptsPayload>(promptsPath(key));
    if (!list) return null;
    const items = list.items || [];
    const latest = items.length > 0 ? items[items.length - 1] : null;
    const limit = Number(list.limit || 0);
    const storageBytes = Number(list.storage_bytes || 0);
    const imageRefs = Number(list.image_refs || 0);
    if (!latest || latest.seq === undefined || latest.seq === null) {
      return { items, limit, storage_bytes: storageBytes, image_refs: imageRefs, seq: null, entry: null };
    }
    const payload = await getJSON<ChatFlowPromptPayload>(
      '/api/chat-flows/prompt?seq=' + encodeURIComponent(String(latest.seq)),
    );
    return {
      items,
      limit,
      storage_bytes: storageBytes,
      image_refs: imageRefs,
      seq: latest.seq,
      entry: (payload && payload.ok !== false ? payload.entry : null) ?? null,
    };
  },

  // 档案管理（spec(2)：把模型侧的档案 CRUD 暴露到面板）
  archives: () => getJSON<ArchivesPayload>('/api/archives'),
  archiveItems: (query: ArchiveItemQuery) =>
    getJSON<ArchiveItemsPayload>('/api/archives/items?' + archiveItemsQuery(query)),
  archiveItem: (table: string, key: string) =>
    getResult<ArchiveItemDetail>(
      '/api/archives/item?table=' + encodeURIComponent(table) + '&key=' + encodeURIComponent(key),
    ),
  /** 编辑档案（乐观锁：版本不一致时后端返回 409 + current 内容） */
  archiveUpdate: (body: ArchiveUpdateBody) => putJSON<ArchiveItemDetail>('/api/archives/item', body),
  /** 删除档案（硬删除；需要 X-CSRF-Token 与面板开关 allow_archive_delete） */
  archiveDelete: (body: ArchiveDeleteBody) => deleteJSON<SimpleMessage>('/api/archives/item', body),

  // AI 压缩（spec(4) Part C）：手动触发一条 / 轮询状态 / 批量超限 / 压缩历史
  archiveSummarize: (body: { table: string; key: string; target_chars: number }) =>
    postJSON<ArchiveSummarizeTask>('/api/archives/summarize', body),
  archiveSummarizeStatus: (taskId: string) =>
    getJSON<ArchiveSummarizeTask>('/api/archives/summarize?task_id=' + encodeURIComponent(taskId)),
  archiveSummarizeOverLimit: (body: { target_chars: number; table?: string }) =>
    postJSON<ArchiveSummarizeTask>('/api/archives/summarize/over-limit', body),
  /** 压缩历史（只读快照列表，不含全文；不提供一键恢复） */
  archiveSnapshots: (table: string, key: string) =>
    getJSON<ArchiveSnapshotsPayload>(
      '/api/archives/snapshots?table=' + encodeURIComponent(table) + '&key=' + encodeURIComponent(key),
    ),
  archiveSnapshot: (id: number) =>
    getJSON<ArchiveSnapshotDetail>('/api/archives/snapshot?id=' + encodeURIComponent(String(id))),

  // 定时任务管理
  scheduledTasks: (includeDisabled = true, limit = 200) =>
    getJSON<ScheduledTasksPayload>(
      '/api/scheduled-tasks?include_disabled=' + (includeDisabled ? '1' : '0') + '&limit=' + limit,
    ),
  scheduledTaskAction: (body: ScheduledTaskActionBody) =>
    postJSON<SimpleMessage>('/api/scheduled-tasks/action', body),

  // 面板 HTTP 扩展（依赖面板的插件挂载的页面入口）
  extensions: () => getJSON<{ items?: ExtensionEntry[] }>('/api/extensions'),

  // 插件
  plugins: () => getJSON<PluginListPayload>('/api/plugins'),
  pluginToggle: (name: string, body?: PluginToggleBody) =>
    postJSON<SimpleMessage>('/api/plugins/' + encodeURIComponent(name) + '/toggle', body),
  pluginReload: (name: string) =>
    postJSON<SimpleMessage>('/api/plugins/' + encodeURIComponent(name) + '/reload'),
  pluginUpdate: (name: string) =>
    postJSON<SimpleMessage>('/api/plugins/' + encodeURIComponent(name) + '/update'),
  pluginUninstall: (name: string) =>
    postJSON<SimpleMessage>('/api/plugins/' + encodeURIComponent(name) + '/uninstall'),
  /**
   * 安装第三方插件。dryRun=true 只探测不写盘：返回体带 conflict（若有）。
   * 冲突确认替换时必须显式传 replace=true（spec(4) R27/D24）。
   */
  pluginInstall: (repo: string, branch = 'main', replace = false, dryRun = false) =>
    postJSON<SimpleMessage>('/api/plugins/install', { repo, branch, replace, dry_run: dryRun }),
  pluginsProbe: (name: string) =>
    getJSON<{
      conflict?: boolean;
      existing?: PluginConflictSide | null;
      official?: boolean;
      message?: string;
    }>('/api/plugins/probe?name=' + encodeURIComponent(name)),
  pluginsCheckUpdates: () => getResult<SimpleMessage>('/api/plugins/check-updates'),
  pluginsProxySave: (body: ProxyInfo) => postJSON<{ proxy?: ProxyInfo }>('/api/plugins/proxy', body),
  pluginConfig: (name: string) =>
    getResult<ConfigDocument>('/api/plugins/' + encodeURIComponent(name) + '/config'),
  pluginConfigSave: (name: string, body: PluginConfigSaveBody) =>
    postJSON<ConfigDocument>('/api/plugins/' + encodeURIComponent(name) + '/config', body),
  pluginSurface: (name: string) =>
    getResult<PluginSurfacePayload>('/api/plugins/' + encodeURIComponent(name) + '/surface'),
  pluginViews: (name: string) =>
    getResult<{ ok: boolean; items: PluginView[] }>('/api/plugins/' + encodeURIComponent(name) + '/views'),
  pluginAction: (name: string, action: string, values: unknown) =>
    postJSON<PluginActionPayload>(
      '/api/plugins/' + encodeURIComponent(name) + '/actions/' + encodeURIComponent(action),
      { values },
    ),

  // 本体配置 / 环境变量 / 模型
  config: () => getResult<ConfigDocument>('/api/config'),
  // 快捷部署：只读状态（缺什么 + 官方扫码/手动信息）与扫码绑定
  deployStatus: () => getResult<DeployStatus>('/api/deploy/status'),
  deployOfficialBind: (body: unknown) =>
    postJSON<{ official?: OfficialDeploy; message?: string; applied?: boolean }>(
      '/api/deploy/official-bind',
      body,
    ),
  configSave: (body: ConfigSaveBody) => postJSON<ConfigDocument>('/api/config', body),
  configValidate: (body: ConfigSaveBody) =>
    postJSON<{ errors?: Array<{ path?: string; message?: string }> }>('/api/config/validate', body),
  configReload: () => postJSON<SimpleMessage>('/api/config/reload'),
  configModels: () => getResult<ModelsPayload>('/api/config/models'),
  modelsLibrarySave: (body: unknown) => postJSON<ModelsPayload>('/api/config/models/library', body),
  modelsAssignmentsSave: (body: unknown) => postJSON<ModelsPayload>('/api/config/models/assignments', body),
  modelsTest: (body: unknown) =>
    postJSON<{
      ok?: boolean;
      key?: string;
      provider?: string;
      model_name?: string;
      url?: string;
      proxy?: string;
      reachable?: boolean;
      authorized?: boolean;
      model_found?: boolean;
      latency_ms?: number;
      status?: number;
      detail?: string;
      message?: string;
      [k: string]: unknown;
    }>('/api/config/models/test', body),
  modelsProviderModels: (body: unknown) =>
    postJSON<{ ok?: boolean; models?: string[]; message?: string; provider?: string }>(
      '/api/config/models/provider-models',
      body,
    ),
  env: () => getResult<EnvPayload>('/api/config/env'),
  envSave: (body: unknown) => postJSON<EnvPayload>('/api/config/env', body),
  envAddPlatform: (body: unknown) => postJSON<EnvPayload>('/api/config/env/platform', body),

  // Magpie 本地网关：安装/启停/模型目录，打开独立页面
  magpieStatus: () => getResult<MagpieStatus>('/api/magpie/status'),
  /** 查询上游最新版本，与当前安装版本比较 */
  magpieCheckUpdate: () => getResult<MagpieUpdateInfo>('/api/magpie/check-update'),
  /** 安装为后台下载：返回 busy=true，需轮询状态直到 busy=false */
  magpieInstall: (mirror: string) => postJSON<MagpieStatus>('/api/magpie/install', { mirror }),
  /** 升级到上游最新版本：返回 busy=true，需轮询状态至 busy=false */
  magpieUpgrade: (mirror: string) => postJSON<MagpieStatus>('/api/magpie/upgrade', { mirror }),
  magpieCancel: () => postJSON<MagpieStatus>('/api/magpie/cancel', {}),
  magpieStart: () => postJSON<MagpieStatus>('/api/magpie/start', {}),
  magpieStop: () => postJSON<MagpieStatus>('/api/magpie/stop', {}),
  magpieCatalog: () => getResult<MagpieCatalog>('/api/magpie/catalog'),
  magpieOpen: () => postJSON<MagpieOpenResult>('/api/magpie/open', {}),

  // 运行状态（待机 / 软重启运行）
  powerStatus: () => getJSON<PowerState>('/api/admin/power'),
  standbyEnter: (reason = '') => postJSON<PowerState>('/api/admin/standby', { reason }),
  resume: (reason = '') => postJSON<PowerState>('/api/admin/resume', { reason }),
  reboot: (reason = '') => postJSON<PowerState>('/api/admin/reboot', { reason }),
  setStandbyOnebot: (enabled: boolean) => postJSON<PowerState>('/api/admin/standby/onebot', { enabled }),

  // 管理（重启进程以加载代码改动）
  restart: () => postJSON<SimpleMessage>('/api/admin/restart'),
  // 优雅关闭整个进程（等价 SIGTERM）；宿主 / 桌面端也用它请 NeoBot 自己收尾。
  // 只接受本机来源，见 api.py 的 admin_shutdown。
  shutdownProcess: () => postJSON<SimpleMessage>('/api/admin/shutdown'),
};

export type Api = typeof api;
export type { ChatFlowPromptEntry, ChatFlowPromptMeta, Result, SeriesPoint };
