// pages/config/assignmentModel.ts —— 模型分配页的纯数据转换（不发起请求）
//
// 三件事集中在这里，避免展示组件各写一份：
//   1. 分配候选：原生模型库 + Magpie 网关（本地 /v1 目录）统一成「来源 + 分组」；
//   2. 网关挂钩：把某个用途的选择落成模型库条目（openai_compatible + @magpie）；
//   3. 引用名：只含字母、数字、下划线、点和短横线，保存时据此识别可自动生成。
import type { AssignDraft, AssignSourceFilter, AssignTarget, Selection } from './assignTypes';
import type { MagpieCatalog, MagpieCatalogModel, ModelItem, ModelsPayload } from '../../api/types';

/** Magpie 本地网关的契约（后端按来源识别，不读真实密钥） */
export const MAGPIE_BASE_URL = 'http://127.0.0.1:9983/v1';
export const MAGPIE_API_KEY_MARK = '@magpie';
export const MAGPIE_PROVIDER = 'magpie';

type RoleMeta = NonNullable<ModelsPayload['roles_meta']>[number];

/** 候选来源：Magpie 供应商 / Magpie 路由组 / 原生模型库 */
export type CandidateSource = 'native' | 'magpie' | 'magpie-group';

/** 网关目录里以 `group/`、`auto/` 开头的是路由组，其余按供应商归类 */
const GROUP_ROUTE = /^(group|auto)\//;

/** 模型类型 → 分组（候选项按此排序，分组名与用途一致） */
const TYPE_ORDER = ['chat', 'reasoning', 'vision', 'image', 'tts', 'other'];

const GROUP_BY_TYPE: Record<string, string> = {
  chat: '对话',
  vision: '视觉',
  image: '生图',
  tts: '语音',
};

/** Magpie 展示名：`供应商 · 模型名`；路由组只显示组名（组名里已带 `group/` 标记） */
function magpieLabel(model: { name?: string; provider?: string }, id: string): string {
  if (GROUP_ROUTE.test(id)) return id;
  const provider = String(model.provider || '').trim();
  const name = String(model.name || '').trim() || id;
  if (!provider) return name;
  if (name.toLowerCase().startsWith(`${provider.toLowerCase()} ·`)) return name;
  return `${provider} · ${name}`;
}

/** 候选的来源判定：显式的 magpie-group 优先，其余按是否 Magpie 条目区分 */
export function isMagpieSource(source?: string): boolean {
  return source === 'magpie' || source === 'magpie-group';
}

export function modelLabel(model: ModelItem): string {
  return model.display_name || model.model_name || model.model_ref || '未命名模型';
}

/** 语义化版本比较：只用于「网关装了但版本不一致」的提示 */
export function versionAtLeast(version: string, expected: string): boolean {
  const parse = (value: string) =>
    String(value || '')
      .replace(/^v/i, '')
      .split(/[.\-+]/)
      .map((part) => Number.parseInt(part, 10))
      .filter((part) => Number.isFinite(part));
  const left = parse(version);
  const right = parse(expected);
  if (!left.length || !right.length) return false;
  for (let index = 0; index < Math.max(left.length, right.length); index += 1) {
    const a = left[index] ?? 0;
    const b = right[index] ?? 0;
    if (a > b) return true;
    if (a < b) return false;
  }
  return true;
}

export function roleType(meta: RoleMeta, data: ModelsPayload | null): string {
  return data?.role_model_types?.[meta.role] || meta.model_type || '';
}

export function typeLabel(meta: RoleMeta, data: ModelsPayload | null): string {
  const expected = roleType(meta, data);
  return meta.model_type_label || data?.model_type_labels?.[expected] || expected;
}

/**
 * 现有配置里已有的网关模型：只认后端模型视图给的判定结果。
 *
 * 判据（provider / api_key 标记 / 回环网关地址）统一在后端
 * `magpie/entry.py:is_magpie_entry`，前端不再自己推断，避免两套判据错位。
 */
export function isMagpieModel(model: ModelItem): boolean {
  if (typeof model.is_magpie === 'boolean') return model.is_magpie;
  return model.source === 'magpie' || model.source === 'magpie-group';
}

/** 模型库条目里声明的供应商模型名（真正发给供应商的 model 字段） */
export function modelNameOf(model: ModelItem): string {
  const entry = (model.entry || {}) as Record<string, unknown>;
  return String(model.model_name ?? entry.model_name ?? '');
}

/** 模型库的 model_ref 是否可以由前端按模型名自动生成（后端会做同样的事） */
function autoRefFor(modelName: string, taken: Set<string>): string {
  const base =
    String(modelName || '')
      .trim()
      .replace(/[^A-Za-z0-9_.-]+/g, '-')
      .replace(/^-+|-+$/g, '') || 'magpie-model';
  let candidate = base;
  let index = 2;
  while (taken.has(candidate)) {
    candidate = `${base}-${index}`;
    index += 1;
  }
  return candidate;
}

export type Candidate = ModelItem & { source: CandidateSource };

/** 供展示的候选：原生模型库条目 + 网关目录条目（保存时展开为原生模型库条目） */
export function buildCandidates(
  library: ModelItem[],
  catalog: MagpieCatalog | null,
  meta: RoleMeta,
  data: ModelsPayload | null,
): Candidate[] {
  const expected = roleType(meta, data);
  const candidates: Candidate[] = library.map((model) => ({
    ...model,
    source: isMagpieModel(model) ? 'magpie' : 'native',
  }));
  if (!catalog?.models?.length) return candidates;
  const covered = new Set(
    library.filter(isMagpieModel).map((model) => modelNameOf(model)).filter(Boolean),
  );
  const taken = new Set(library.map((model) => String(model.model_ref ?? '')));
  for (const model of catalog.models) {
    if (!model?.id || covered.has(model.id)) continue;
    const id = model.id;
    const label = magpieLabel(model, id);
    const ref = autoRefFor(id, taken);
    const group = GROUP_ROUTE.test(id);
    taken.add(ref);
    candidates.push({
      model_ref: ref,
      model_name: id,
      display_name: label,
      provider: group ? MAGPIE_PROVIDER : model.provider || id.split('/')[0] || MAGPIE_PROVIDER,
      model_type: expected || 'chat',
      source: group ? 'magpie-group' : 'magpie',
      context_window: model.context_window || 0,
      entry: {
        model_ref: ref,
        model_type: expected || 'chat',
        display_name: label,
        provider: MAGPIE_PROVIDER,
        model_name: id,
        ...(model.context_window ? { context_window: model.context_window } : {}),
      },
    });
  }
  return candidates;
}

/** 关键词匹配（名称 / 供应商模型名 / 引用名 / 类型 / 供应商） */
export function matchesQuery(model: ModelItem, query: string): boolean {
  const keyword = query.trim().toLowerCase();
  if (!keyword) return true;
  return [modelLabel(model), modelNameOf(model), model.model_ref, model.provider, model.model_type]
    .filter(Boolean)
    .some((value) => String(value).toLowerCase().includes(keyword));
}

export function matchesSource(model: { source?: string }, filter: AssignSourceFilter): boolean {
  if (filter === 'all') return true;
  if (filter === 'magpie') return isMagpieSource(model.source);
  return (model.source || 'native') === filter;
}

/** 候选排序：推荐类型优先，其次按分组与名称；同一顺序在筛选前后保持一致 */
export function sortCandidates<T extends ModelItem & { source: CandidateSource }>(
  candidates: T[],
  expected: string,
): T[] {
  // 确定性排序：推荐类型在前，其余按类型固定顺序，再按显示名。
  // 不用 localeCompare 分类型：中文排序在不同 ICU 版本下不稳定，候选顺序会漂。
  const rank = (type: string) => {
    const index = TYPE_ORDER.indexOf(type || '');
    return index === -1 ? TYPE_ORDER.length : index;
  };
  return [...candidates].sort((left, right) => {
    const recommend = Number(right.model_type === expected) - Number(left.model_type === expected);
    if (recommend) return recommend;
    const type = rank(String(left.model_type || '')) - rank(String(right.model_type || ''));
    if (type) return type;
    return modelLabel(left).localeCompare(modelLabel(right), 'zh-Hans-CN');
  });
}

/**
 * 候选的分组名（与筛选顺序无关，只取决于候选本身）：
 * - Magpie 路由组 → 组名；
 * - Magpie 供应商 → 供应商名（例如 `magpie`、`openai`）；
 * - 原生 → 模型类型；TTS / 生图单独成组，其余归「其他原生模型」。
 */
export function candidateGroup(model: { source?: string; provider?: string; model_type?: string }): string {
  const source = model.source || 'native';
  if (source === 'magpie-group') return 'Magpie 路由组';
  if (source === 'magpie') return model.provider ? String(model.provider) : MAGPIE_PROVIDER;
  if (model.model_type === 'tts') return '原生语音（TTS）';
  if (model.model_type === 'image') return '原生生图';
  return '原生模型库';
}

export interface GatewayMatch {
  ref: string;
  /** 模型库中已存在、可直接引用，无需新建条目 */
  existing: boolean;
}

/**
 * 找出某个选择对应的模型库引用：
 * - 原生条目：直接用它自己的 model_ref；
 * - 网关目录项：优先复用已有同 model_name 的网关条目，否则用候选预生成的引用名新建。
 */
export function resolveRef(selection: Selection, library: ModelItem[]): GatewayMatch {
  const target = selection.target;
  if (!target.ref && target.model_id) {
    const reused = library.find(
      (model) => isMagpieModel(model) && modelNameOf(model) === target.model_id,
    );
    if (reused?.model_ref) return { ref: String(reused.model_ref), existing: true };
  }
  return {
    ref: target.ref || autoRefFor(target.model_id || '', new Set()),
    existing: library.some((model) => String(model.model_ref ?? '') === target.ref),
  };
}

/** 单选用途当前的引用（空串表示未指定） */
export function singleRef(draft: AssignDraft, meta: RoleMeta, library: ModelItem[]): string {
  const selection = draft.selections?.[meta.role];
  if (!selection) return '';
  const first = Array.isArray(selection) ? selection[0] : selection;
  if (!first) return '';
  return resolveRef(first, library).ref;
}

/** 多选用途当前的引用列表 */
export function multiRefs(draft: AssignDraft, meta: RoleMeta, library: ModelItem[]): string[] {
  const value = draft.selections?.[meta.role];
  const selections = Array.isArray(value) ? value : value ? [value] : [];
  return selections.map((selection) => resolveRef(selection, library).ref);
}

/** 草稿是否与已保存的选择一致 */
export function selectionsEqual(left: Selection[] = [], right: Selection[] = []): boolean {
  return (
    left.length === right.length &&
    left.every((item, index) => {
      const other = right[index];
      return item.source === other.source && item.target.ref === other.target.ref;
    })
  );
}

export interface GatewayEntry {
  entry: Record<string, unknown>;
  /** true 表示模型库中已有同一引用名的条目，保存时只做「沿用」，不覆盖用户既有配置 */
  reuse: boolean;
}

/**
 * 把分配草稿里新引用的网关选择落成模型库条目。
 * 只在条目不存在时新建：已存在的条目（引用名或同供应商模型名）一律不动，避免覆盖本地配置。
 */
export function gatewayEntries(
  draft: AssignDraft,
  library: ModelItem[],
  candidates: Candidate[],
  roleTypes: Record<string, string>,
): GatewayEntry[] {
  const existingRefs = new Set(library.map((model) => String(model.model_ref ?? '')));
  const existingNames = new Set(library.filter(isMagpieModel).map((model) => modelNameOf(model)));
  const pending = new Map<string, GatewayEntry>();
  for (const [role, value] of Object.entries(draft.selections || {})) {
    const selections = Array.isArray(value) ? value : [value];
    for (const selection of selections) {
      const target: AssignTarget | undefined = selection?.target;
      if (!target?.model_id) continue;
      if (!isMagpieSource(selection.source)) continue;
      const candidate = candidates.find(
        (model) =>
          String(model.model_ref ?? '') === target.ref ||
          (modelNameOf(model) === target.model_id && isMagpieModel(model)),
      );
      if (!candidate) continue;
      const ref = target.ref || String(candidate.model_ref || '');
      if (!ref) continue;
      const reuse = existingRefs.has(ref) || existingNames.has(target.model_id);
      if (reuse || pending.has(ref)) continue;
      const modelType = roleTypes[role] || String(candidate.model_type || 'chat');
      pending.set(ref, {
        reuse: false,
        entry: {
          model_ref: ref,
          model_type: modelType,
          display_name: candidate.display_name || target.model_id,
          provider: MAGPIE_PROVIDER,
          model_name: target.model_id,
          ...(candidate.context_window
            ? { context_window: candidate.context_window }
            : {}),
        },
      });
    }
  }
  return [...pending.values()];
}

/** 选择项展示来源：Magpie 网关 / 原生模型库 */
export function sourceLabel(model: { source?: string }): string {
  if (model.source === 'magpie-group') return 'Magpie 路由组';
  return model.source === 'magpie' ? 'Magpie 网关' : '原生模型库';
}

/** 当前选择落在候选列表里的哪一项（引用名优先，其次网关模型名） */
export function findCandidate(candidates: Candidate[], selection: Selection): Candidate | undefined {
  return candidates.find(
    (model) =>
      String(model.model_ref ?? '') === selection.target.ref ||
      (!!selection.target.model_id &&
        isMagpieModel(model) &&
        modelNameOf(model) === selection.target.model_id),
  );
}

/** 已保存的用途分配在缺少候选时的占位条目（保留缺失引用提示，不伪造模型） */
export function missingCandidate(ref: string, selection?: Selection): Candidate {
  return {
    model_ref: ref,
    provider: '',
    model_type: '',
    source: selection?.source || 'native',
    display_name: ref,
  };
}

const PROVIDER_ALIASES: Record<string, string> = {
  '硅基流动': 'siliconflow',
  siliconflow: 'siliconflow',
  '深度求索': 'deepseek',
  deepseek: 'deepseek',
  '火山引擎': 'volcengine',
  '火山': 'volcengine',
  huoshan: 'volcengine',
  volcengine: 'volcengine',
  '阿里云': 'dashscope',
  '通义': 'dashscope',
  dashscope: 'dashscope',
  '智谱': 'zhipu',
  zhipu: 'zhipu',
  '月之暗面': 'moonshot',
  moonshot: 'moonshot',
  google: 'gemini',
  gemini: 'gemini',
  openai: 'openai',
  anthropic: 'anthropic',
};

function normalizeProviderLabel(value: unknown): string {
  const raw = String(value ?? '').trim().toLowerCase();
  if (!raw) return '';
  return PROVIDER_ALIASES[raw] || PROVIDER_ALIASES[raw.replace(/[\s_-]+/g, '')] || raw.replace(/[\s_-]+/g, '');
}

export interface MagpieConversionItem {
  /** 原来的原生条目引用名（转换成功后会被删除） */
  from_ref: string;
  /** 新 Magpie 条目的引用名；assignments 会同步改为引用它 */
  model_ref: string;
  /** true 表示命中了已有 Magpie 条目，无需新建/覆盖 */
  reuse: boolean;
  from_provider: string;
  from_model_name: string;
  to_model_name: string;
  to_provider: string;
  to_label: string;
  entry: Record<string, unknown>;
}

export interface MagpieConversionPlan {
  items: MagpieConversionItem[];
  skipped: ModelItem[];
  /** 已把旧引用名替换为 Magpie 新引用名的 assignments（可直接提交保存） */
  assignments: Record<string, unknown>;
  assignmentsChanged: boolean;
  /** 转换完成后需要删除的原生模型引用名 */
  deleted_refs: string[];
}

/**
 * 为「一键转为 Magpie 托管」生成模型库 + 引用同步计划。
 *
 * 只在 Magpie 目录里能唯一匹配到模型 id 时才转换：
 * - 完整 id 相同最优先；
 * - 否则按 `/` 后的模型名匹配，并优先同供应商；
 * - 多个不同 id 并列匹配时跳过，避免把模型改错。
 * 新条目按目录 id 生成 Magpie 引用名；同时把 assignments 中旧引用名替换成新
 * 引用名（原引用再删除），确保角色引用真正指向 Magpie 来源。
 */
export function planMagpieConversion(
  library: ModelItem[],
  catalog: MagpieCatalog | null,
  assignments?: ModelsPayload['assignments'] | null,
): MagpieConversionPlan {
  const catalogModels = (catalog?.models || []).filter(
    (model) => !!model?.id && !GROUP_ROUTE.test(String(model.id)),
  );
  const taken = new Set(library.map((item) => String(item.model_ref ?? '').trim()).filter(Boolean));
  const existingMagpieByModel = new Map<string, string>();
  for (const item of library) {
    if (!isMagpieModel(item)) continue;
    const name = modelNameOf(item).trim();
    const ref = String(item.model_ref ?? '').trim();
    if (name && ref && !existingMagpieByModel.has(name)) existingMagpieByModel.set(name, ref);
  }
  const items: MagpieConversionItem[] = [];
  const skipped: ModelItem[] = [];
  const refMap = new Map<string, string>();
  for (const model of library) {
    if (isMagpieModel(model)) continue;
    const ref = String(model.model_ref ?? '').trim();
    const modelName = modelNameOf(model).trim();
    if (!ref || !modelName) {
      skipped.push(model);
      continue;
    }
    const wanted = modelName.toLowerCase();
    const nativeProvider = normalizeProviderLabel(model.provider);
    const scored: Array<{ candidate: MagpieCatalogModel; score: number }> = [];
    for (const candidate of catalogModels) {
      const id = String(candidate.id || '').trim();
      const idLower = id.toLowerCase();
      const exact = idLower === wanted;
      const tail = idLower.split('/').pop() || '';
      const suffix = tail === wanted;
      if (!exact && !suffix) continue;
      const catalogProvider = normalizeProviderLabel(
        candidate.provider || id.split('/')[0] || '',
      );
      const providerMatch = !!nativeProvider && nativeProvider === catalogProvider;
      scored.push({
        candidate,
        score: (exact ? 100 : 0) + (providerMatch ? 50 : 10),
      });
    }
    if (!scored.length) {
      skipped.push(model);
      continue;
    }
    scored.sort((left, right) => right.score - left.score);
    const topScore = scored[0].score;
    const best = scored.filter((item) => item.score === topScore);
    const uniqueIds = new Set(best.map((item) => String(item.candidate.id)));
    if (uniqueIds.size !== 1) {
      skipped.push(model);
      continue;
    }
    const matched = best[0].candidate;
    const existingRef = existingMagpieByModel.get(matched.id);
    const targetRef = existingRef || autoRefFor(matched.id, taken);
    const reuse = !!existingRef;
    if (!reuse) taken.add(targetRef);
    const baseEntry =
      typeof model.entry === 'object' && model.entry
        ? { ...(model.entry as Record<string, unknown>) }
        : {};
    const displayName = String(
      model.display_name || baseEntry.display_name || modelLabel(model),
    );
    const entry: Record<string, unknown> = {
      ...baseEntry,
      model_ref: targetRef,
      model_type: String(model.model_type || baseEntry.model_type || 'chat'),
      display_name: displayName,
      provider: MAGPIE_PROVIDER,
      model_name: matched.id,
      ...(matched.context_window ? { context_window: matched.context_window } : {}),
    };
    items.push({
      from_ref: ref,
      model_ref: targetRef,
      reuse,
      from_provider: String(model.provider || ''),
      from_model_name: modelName,
      to_model_name: matched.id,
      to_provider: matched.provider || String(matched.id).split('/')[0] || MAGPIE_PROVIDER,
      to_label: magpieLabel(matched, matched.id),
      entry,
    });
    refMap.set(ref, targetRef);
  }

  const flatAssignments: Record<string, unknown> = {};
  if (assignments) {
    for (const [role, value] of Object.entries(assignments.roles || {})) {
      flatAssignments[role] = value;
    }
    if (Array.isArray(assignments.creator_image_models)) {
      flatAssignments.creator_image_models = [...assignments.creator_image_models];
    }
  }
  const nextAssignments: Record<string, unknown> = {};
  for (const [role, value] of Object.entries(flatAssignments)) {
    if (role === 'creator_image_models' && Array.isArray(value)) {
      nextAssignments[role] = Array.from(
        new Set(value.map((item) => refMap.get(String(item)) ?? String(item))),
      );
    } else if (typeof value === 'string') {
      nextAssignments[role] = refMap.get(value) ?? value;
    } else {
      nextAssignments[role] = value;
    }
  }
  const assignmentsChanged =
    JSON.stringify(nextAssignments) !== JSON.stringify(flatAssignments);
  const deleted_refs = Array.from(
    new Set(
      items
        .map((item) => item.from_ref)
        .filter((ref) => ref !== refMap.get(ref) && refMap.has(ref)),
    ),
  );
  return {
    items,
    skipped,
    assignments: nextAssignments,
    assignmentsChanged,
    deleted_refs,
  };
}
