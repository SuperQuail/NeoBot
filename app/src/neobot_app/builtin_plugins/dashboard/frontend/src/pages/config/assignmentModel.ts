// pages/config/assignmentModel.ts —— 模型分配页的纯数据转换（不发起请求）
//
// 三件事集中在这里，避免展示组件各写一份：
//   1. 分配候选：原生模型库 + Magpie 网关（本地 /v1 目录）统一成「来源 + 分组」；
//   2. 网关挂钩：把某个用途的选择落成模型库条目（openai_compatible + @magpie）；
//   3. 引用名：只含字母、数字、下划线、点和短横线，保存时据此识别可自动生成。
import type {
  AssignDraft,
  AssignSourceFilter,
  AssignTarget,
  GatewayCandidate,
  Selection,
} from './assignTypes';
import type { MagpieCatalog, ModelItem, ModelsPayload } from '../../api/types';

/** Magpie 本地网关的契约（后端按来源识别，不读真实密钥） */
export const MAGPIE_BASE_URL = 'http://127.0.0.1:9983/v1';
export const MAGPIE_API_KEY_MARK = '@magpie';
export const MAGPIE_PROVIDER = 'magpie';

type RoleMeta = NonNullable<ModelsPayload['roles_meta']>[number];

/** 模型类型 → 分组（候选项按此排序，分组名与用途一致） */
const GROUP_BY_TYPE: Record<string, string> = {
  chat: '对话',
  vision: '视觉',
  image: '生图',
  tts: '语音',
};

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

/** 现有配置里已有的网关模型：provider=magpie 的条目，或标记为 @magpie 的条目 */
export function isMagpieModel(model: ModelItem): boolean {
  const entry = (model.entry || {}) as Record<string, unknown>;
  const provider = String(model.provider ?? entry.provider ?? '').trim().toLowerCase();
  const apiKey = String(entry.api_key ?? entry.apiKey ?? '').trim();
  return provider === MAGPIE_PROVIDER || apiKey === MAGPIE_API_KEY_MARK;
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

/** 供展示的候选：原生模型库条目 + 一个网关条目（保存时展开为原生模型库条目） */
export function buildCandidates(
  library: ModelItem[],
  catalog: MagpieCatalog | null,
  meta: RoleMeta,
  data: ModelsPayload | null,
): Array<ModelItem & { source: 'native' | 'magpie' }> {
  const expected = roleType(meta, data);
  const candidates: Array<ModelItem & { source: 'native' | 'magpie' }> = library.map((model) => ({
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
    const name = model.name || id;
    const ref = autoRefFor(id, taken);
    taken.add(ref);
    candidates.push({
      model_ref: ref,
      model_name: id,
      display_name: name,
      provider: MAGPIE_PROVIDER,
      model_type: expected || 'chat',
      source: 'magpie',
      group: /^(group|auto)\//.test(id) ? 'Magpie · 路由组' : `Magpie · ${model.provider || id.split('/')[0] || '其他'}`,
      entry: {
        model_ref: ref,
        model_type: expected || 'chat',
        display_name: name,
        provider: MAGPIE_PROVIDER,
        model_name: id,
      },
    });
  }
  return candidates;
}

/** 关键词匹配（名称 / 供应商模型名 / 引用名 / 群组 / 供应商） */
export function matchesQuery(model: ModelItem, query: string): boolean {
  const keyword = query.trim().toLowerCase();
  if (!keyword) return true;
  return [modelLabel(model), modelNameOf(model), model.model_ref, model.group, model.provider]
    .filter(Boolean)
    .some((value) => String(value).toLowerCase().includes(keyword));
}

export function matchesSource(model: { source?: string }, filter: AssignSourceFilter): boolean {
  if (filter === 'all') return true;
  return (model.source || 'native') === filter;
}

/** 候选排序：推荐类型优先，其次按分组与名称；同一顺序在筛选前后保持一致 */
export function sortCandidates<T extends ModelItem & { source: 'native' | 'magpie' }>(
  candidates: T[],
  expected: string,
): T[] {
  return [...candidates].sort((left, right) => {
    const recommend = Number(right.model_type === expected) - Number(left.model_type === expected);
    if (recommend) return recommend;
    const group = String(left.group || GROUP_BY_TYPE[left.model_type || ''] || '其他').localeCompare(
      String(right.group || GROUP_BY_TYPE[right.model_type || ''] || '其他'),
      'zh-Hans-CN',
    );
    if (group) return group;
    return modelLabel(left).localeCompare(modelLabel(right), 'zh-Hans-CN');
  });
}

/** 候选项的分组名：原生模型按类型，网关模型统一为一个分组 */
export function candidateGroup(
  model: { source?: string; group?: string; model_type?: string },
  typeLabelText: string,
): string {
  if ((model.source || 'native') === 'magpie') return model.group || 'Magpie 网关（本地）';
  if (model.group) return String(model.group);
  const label = GROUP_BY_TYPE[model.model_type || ''];
  if (label && typeLabelText && model.model_type && model.model_type === 'chat')
    return `推荐类型 · ${typeLabelText}`;
  if (label) return label;
  return '其他类型（仍可选择）';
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
export function resolveRef(
  selection: Selection,
  library: ModelItem[],
  _candidates: Array<ModelItem & { source: 'native' | 'magpie' }>,
): GatewayMatch {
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
export function singleRef(
  draft: AssignDraft,
  meta: RoleMeta,
  library: ModelItem[],
  candidates: Array<ModelItem & { source: 'native' | 'magpie' }>,
): string {
  const selection = draft.selections?.[meta.role];
  if (!selection) return '';
  const first = Array.isArray(selection) ? selection[0] : selection;
  if (!first) return '';
  return resolveRef(first, library, candidates).ref;
}

/** 多选用途当前的引用列表 */
export function multiRefs(
  draft: AssignDraft,
  meta: RoleMeta,
  library: ModelItem[],
  candidates: Array<ModelItem & { source: 'native' | 'magpie' }>,
): string[] {
  const value = draft.selections?.[meta.role];
  const selections = Array.isArray(value) ? value : value ? [value] : [];
  return selections.map((selection) => resolveRef(selection, library, candidates).ref);
}

/** 草稿是否与已保存的选择一致 */
export function selectionsEqual(left: Selection[] = [], right: Selection[] = []): boolean {
  return left.length === right.length && left.every((item, index) => {
    const other = right[index];
    return item.source === other.source && item.target.ref === other.target.ref;
  });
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
  candidates: Array<ModelItem & { source: 'native' | 'magpie' }>,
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
      if (selection.source !== 'magpie') continue;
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
        },
      });
    }
  }
  return [...pending.values()];
}

/** 选择项展示来源：Magpie 网关 / 原生模型库 */
export function sourceLabel(model: { source?: string }): string {
  return (model.source || 'native') === 'magpie' ? 'Magpie 网关' : '原生模型库';
}
