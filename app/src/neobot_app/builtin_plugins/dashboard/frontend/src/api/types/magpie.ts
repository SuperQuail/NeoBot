// Magpie 本地网关：运行状态、下载源与模型目录。
// 状态接口不返回任何本地网关凭据；打开页面的地址只在点击时取一次，不落盘。

export interface MagpieMirror {
  id: string;
  label: string;
}

export interface MagpieDownloadProgress {
  phase: 'connecting' | 'downloading' | 'verifying' | string;
  mirror: string;
  mirror_label?: string;
  attempt?: number;
  attempts?: number;
  downloaded: number;
  total: number;
  percent: number;
  speed_bps?: number;
}

export interface MagpieStatus {
  installed: boolean;
  running: boolean;
  version: string;
  /** 控制台端口（Magpie 独立页面），默认 9982 */
  web_port: number;
  mirrors: MagpieMirror[];
  /** 安装（后台下载）或启停操作进行中 */
  busy: boolean;
  /** 下载进度；仅在安装下载期间存在 */
  download?: MagpieDownloadProgress | null;
  error: string;
}

/** 检查更新结果：上游最新版本与本机已安装版本 */
export interface MagpieUpdateInfo {
  current: string;
  latest: string;
  update_available: boolean;
}

export interface MagpieCatalogModel {
  /** 原样模型 id，作为模型库的 model_name 使用 */
  id: string;
  name: string;
  provider: string;
  /** 模型上下文窗口（tokens）；0 或缺失表示未知 */
  context_window?: number;
}

export interface MagpieCatalog {
  models: MagpieCatalogModel[];
  error: string;
}

/** 安装：mirror 为 'auto'（自动多镜像）或内置镜像 id */
export interface MagpieInstallBody {
  mirror: string;
}

export interface MagpieOpenResult {
  url: string;
}
