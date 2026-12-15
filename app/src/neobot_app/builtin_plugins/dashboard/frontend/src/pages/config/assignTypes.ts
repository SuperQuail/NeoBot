// pages/config/assignTypes.ts —— 分配页的草稿与选择类型（纯类型，避免循环依赖）

/** 来源筛选：全部 / 原生模型库 / Magpie 网关（含路由组，不含原生 TTS、生图模型） */
export type AssignSourceFilter = 'all' | 'native' | 'magpie';

/** 一次选择的来源与目标：来源用于展示，目标用于落成模型库引用 */
export interface Selection {
  /** magpie-group 只出现在候选侧；保存时与 magpie 走同一条条目路径 */
  source: 'native' | 'magpie' | 'magpie-group';
  target: AssignTarget;
}

export interface AssignTarget {
  /** 模型库引用名；网关目录项可以留空，保存时按模型名自动生成 */
  ref: string;
  /** 供应商模型名（网关模型的 id 原样保留） */
  model_id: string;
  label: string;
}

/** 模型分配草稿：后端返回的是「角色 -> 模型 key」映射，生图角色为多选数组 */
export interface AssignDraft extends Record<string, any> {
  /** 选择（含来源信息），与服务器保存的引用名分开维护 */
  selections?: Record<string, Selection | Selection[]>;
  creator_image_models?: string[];
}

/** 网关目录候选项（来自 /api/magpie/catalog） */
export interface GatewayCandidate {
  id: string;
  name: string;
  provider: string;
}
