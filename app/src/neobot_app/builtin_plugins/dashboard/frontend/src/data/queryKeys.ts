// data/queryKeys.ts —— 查询 key 与轮询周期的唯一来源
// 目的：所有页面用同一组 key，才能共享缓存与去重；
// 轮询周期集中在这里，避免每个页面各写一个魔法数字。
export const QK = {
  overview: 'overview',
  system: 'system',
  bots: 'bots',
  botDetail: 'bot-detail',
  services: 'services',
  tasks: 'tasks',
  logs: 'logs',
  latency: 'series:latency',
  messages: 'series:messages',
  apiCalls: 'stats:api-calls',
  activeUsers: 'stats:active-users',
  usage: 'stats:usage',
  usageSeries: 'series:usage',
  analysis: 'analysis:prompts',
  prompts: 'prompts',
  chatFlows: 'chat-flows',
  scheduledTasks: 'scheduled-tasks',
  chatFlowDetail: (key: string) => `chat-flow:${key}`,
  /**
   * 完整提示词历史（元数据列表 + 最新一份全文）；key 为空串表示不按聊天流过滤。
   * 轮询：一轮对话结束后要**立刻**看到最后那份提示词，而不是上一次调用的。
   */
  chatFlowPrompts: (key: string) => `chat-flow-prompts:${key || 'all'}`,
  chatFlowPrompt: (seq: number | string) => `chat-flow-prompt:${seq}`,
  /** 档案管理（spec(2)） */
  archives: 'archives',
  archiveItems: (query: string) => `archive-items:${query}`,
  archiveItem: (table: string, key: string) => `archive-item:${table}:${key}`,
  plugins: 'plugins',
  /** 面板 HTTP 扩展（子插件页面入口） */
  extensions: 'extensions',
  power: 'admin:power',
  pluginConfig: (id: string) => `plugin-config:${id}`,
  pluginSurface: (id: string) => `plugin-surface:${id}`,
  pluginViews: (id: string) => `plugin-views:${id}`,
  pluginResources: (id: string) => `plugin-resource:${id}:`,
  pluginResource: (id: string, resource: string) => `plugin-resource:${id}:${resource}`,
  config: 'config',
  env: 'env',
  models: 'models',
  /** Magpie 本地网关状态（安装 / 运行 / 镜像）与模型目录 */
  magpie: 'magpie:status',
  magpieCatalog: 'magpie:catalog',
} as const;

/** 轮询节奏（毫秒）：沿用改造前各页的既有节奏，只是收敛到一处 */
export const POLL = {
  /** 概览：10s */
  overview: 10_000,
  /** 系统资源：3s（Dashboard）/5s（System）→ 统一 5s，两页共享同一份数据 */
  system: 5_000,
  /** 机器人列表：10s */
  bots: 10_000,
  /** 机器人详情与延迟：10s */
  botDetail: 10_000,
  /** 服务与任务：30s / 15s */
  services: 30_000,
  tasks: 15_000,
  /** 最近日志：5s */
  logs: 5_000,
  /** 日志正文使用增量接口，保留既有 1.5s 节奏。 */
  liveLogs: 1_500,
  /** 消息趋势：30s（Dashboard）/60s（Bots）→ 统一 60s */
  messages: 60_000,
  /** 排行：10s / 60s */
  apiCalls: 10_000,
  activeUsers: 60_000,
  /** 用量统计：60s */
  usage: 60_000,
  /** 提示词分析：30s */
  analysis: 30_000,
  /** 聊天流：5s（管线状态要能实时反映） */
  chatFlows: 5_000,
  /** 聊天流「完整提示词」：5s（跟随最新一份；命中的是内存快照，重建成本为 0） */
  chatFlowPrompts: 5_000,
  /** 定时任务：15s */
  scheduledTasks: 15_000,
  /** 插件列表：20s */
  plugins: 20_000,
  /** 选中插件的契约、配置与页面资源：2s，热重载后及时同步。 */
  pluginSurface: 2_000,
  /** 档案与编辑文档由页面守护草稿后自动读取，避免无条件轮询覆盖编辑基线。 */
  archives: 0,
  editor: 30_000,
  /** 运行状态：5s（待机状态变化要能马上看到） */
  power: 5_000,
  /** Magpie 状态：5s 常驻；安装是后台下载，安装期间由页面加快到 750ms 以平滑展示进度条。 */
  magpie: 5_000,
  magpieBusy: 750,
  /** Magpie 模型目录：5s（用户在 Magpie 页新增供应商/模型后能较快同步到候选）。 */
  magpieCatalog: 5_000,
  /** 编辑类初次查询不直接轮询，后续由 useAutoRefresh 保护草稿。 */
  none: 0,
} as const;
