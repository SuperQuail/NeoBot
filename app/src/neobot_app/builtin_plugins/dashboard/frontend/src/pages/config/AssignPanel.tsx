// pages/config/AssignPanel.tsx —— 按用途分配模型（Magpie 风格主从布局）。
// 左侧是用途列表，右侧是该用途的候选面板：点选即选中，底部固定保存与未保存状态。
// 选择与「保存后生效的引用名」分开维护：保存时会先把新引用的网关模型落成
// OpenAI 兼容型模型库条目（api_key=@magpie 标记），再走原有的分配保存接口，
// 不覆盖任何已有本地配置。
import { useCallback, useEffect, useMemo, useState } from 'react';
import {
  Bot,
  Check,
  ChevronDown,
  ChevronLeft,
  Eye,
  Image,
  Link2,
  Loader2,
  MessageSquare,
  ServerCog,
  Volume2,
  type LucideIcon,
} from 'lucide-react';
import { api } from '../../api/endpoints';
import type { ModelItem, ModelsPayload } from '../../api/types';
import { useAuthGate } from '../../auth/AuthContext';
import { notify } from '../../notifications/infoBar';
import Icon from '../../components/Icon';
import Button from '../../components/ui/Button';
import EmptyState from '../../components/ui/EmptyState';
import { PanelSkeleton } from '../../components/ui/PageSkeleton';
import InlineAlert from '../../components/ui/InlineAlert';
import { confirmAction } from '../../components/ui/ConfirmDialog';
import WorkspaceLayout, { WorkspaceScroll } from '../../components/WorkspaceLayout';
import MagpiePanel from './MagpiePanel';
import AssignPicker, { emptyCandidateHint, type Candidate } from './AssignPicker';
import { useMagpieControl } from './useMagpieControl';
import type { AssignDraft, Selection } from './assignTypes';
import {
  buildCandidates,
  findCandidate,
  gatewayEntries,
  isMagpieModel,
  isMagpieSource,
  modelLabel,
  modelNameOf,
  multiRefs,
  planMagpieConversion,
  roleType,
  selectionsEqual,
  singleRef,
  sortCandidates,
  sourceLabel,
  typeLabel,
} from './assignmentModel';
import { useConfigAutoRead, useEditorGuard, useEditorOperation } from './shared';

type RoleMeta = NonNullable<ModelsPayload['roles_meta']>[number];

interface RolePresentation {
  title: string;
  description: string;
  icon: LucideIcon;
}

const ROLE_PRESENTATION: Record<string, RolePresentation> = {
  chat: { title: '主对话', description: '负责日常交流与主要对话回复。', icon: MessageSquare },
  agent: { title: 'Agent', description: '处理 Agent 推理与工具任务。', icon: Bot },
  memory: { title: '记忆', description: '整理历史对话，生成长期记忆摘要。', icon: Bot },
  vision: { title: '视觉', description: '识别图片内容，为对话提供视觉信息。', icon: Eye },
  tts: { title: 'TTS', description: '将回复文字转换为语音。', icon: Volume2 },
  image: { title: '生图', description: '为创作任务生成图片。', icon: Image },
  primary_chat_model: {
    title: '主对话',
    description: '负责主要对话回复，对应 Agent 编号 0。',
    icon: MessageSquare,
  },
  agent_model_1: { title: 'Agent 1', description: 'Agent 调用编号 1 时使用的模型。', icon: Bot },
  agent_model_2: { title: 'Agent 2', description: 'Agent 调用编号 2 时使用的模型。', icon: Bot },
  agent_model_3: { title: 'Agent 3', description: 'Agent 调用编号 3 时使用的模型。', icon: Bot },
  vision_model: { title: '视觉', description: '理解图片内容，为对话提供视觉信息。', icon: Eye },
  tts_model: { title: 'TTS', description: '将回复文字转换为语音。', icon: Volume2 },
  creator_image_models: {
    title: '生图',
    description: '可选多个生图模型，Agent 会参考模型描述选择。',
    icon: Image,
  },
};

function presentation(meta: RoleMeta): RolePresentation {
  if (ROLE_PRESENTATION[meta.role]) return ROLE_PRESENTATION[meta.role];
  if (meta.multi || meta.model_type === 'image')
    return { title: meta.label || meta.role, description: '选择可供此用途调用的模型。', icon: Image };
  if (meta.model_type === 'vision' || meta.model_type === 'tts')
    return {
      title: meta.label || meta.role,
      description: '为此用途选择合适的模型。',
      icon: meta.model_type === 'vision' ? Eye : Volume2,
    };
  return {
    title: meta.label || meta.role,
    description: '为此调用用途选择对话模型。',
    icon: MessageSquare,
  };
}

/** 服务器保存的引用列表（角色 -> 引用名） */
function savedSelections(source: ModelsPayload['assignments'] | undefined, meta: RoleMeta): string[] {
  if (!source) return [];
  if (meta.multi) {
    const list = source.creator_image_models;
    return Array.isArray(list) ? list.filter((item): item is string => typeof item === 'string' && !!item) : [];
  }
  const value = (source.roles || {})[meta.role];
  return typeof value === 'string' && value ? [value] : [];
}

/** 已保存的引用名 → 草稿选择（模型库里能查到的沿用真实名称与来源） */
function toSelections(refs: string[], library: ModelItem[]): Selection[] {
  return refs.map((ref) => {
    const model = library.find((item) => String(item.model_ref ?? '') === ref);
    return {
      source: model && isMagpieModel(model) ? 'magpie' : 'native',
      target: {
        ref,
        model_id: model ? modelNameOf(model) : '',
        label: model ? modelLabel(model) : ref,
      },
    } satisfies Selection;
  });
}

function selectionDraft(source: ModelsPayload['assignments'] | undefined, library: ModelItem[]) {
  const selections: Record<string, Selection[]> = {};
  for (const [role, value] of Object.entries((source?.roles || {}) as Record<string, unknown>)) {
    if (typeof value !== 'string' || !value) continue;
    selections[role] = toSelections([value], library);
  }
  const images = source?.creator_image_models;
  if (Array.isArray(images))
    selections.creator_image_models = toSelections(
      images.filter((item): item is string => typeof item === 'string' && !!item),
      library,
    );
  return selections;
}

/** 用途列表里的当前模型文案；Magpie 模型统一显示为 `供应商 · 模型名` */
function currentLabel(candidate: Candidate | undefined, selection: Selection | undefined): string {
  if (candidate) return modelLabel(candidate);
  if (selection) return selection.target.label || selection.target.ref;
  return '';
}

function ModelFacts({ model }: { model: Candidate }) {
  return (
    <div className="assign-facts">
      <dl className="assign-fact-list">
        <div>
          <dt>来源</dt>
          <dd>{sourceLabel(model)}</dd>
        </div>
        <div>
          <dt>供应商</dt>
          <dd>{model.provider || '未指定'}</dd>
        </div>
        <div>
          <dt>模型</dt>
          <dd>
            <code>{modelNameOf(model) || model.model_ref || '—'}</code>
          </dd>
        </div>
        {model.reasoning_effort_label && (
          <div>
            <dt>推理强度</dt>
            <dd>{model.reasoning_effort_label}</dd>
          </div>
        )}
      </dl>
      <div className="assign-capabilities">
        {(model.type_label || model.model_type) && <span>{model.type_label || model.model_type}</span>}
        {isMagpieSource(model.source) && (
          <span>
            <ServerCog size={12} aria-hidden="true" />
            Magpie 网关
          </span>
        )}
        {(model.native_vision || model.model_type === 'vision') && (
          <span>
            <Eye size={12} aria-hidden="true" />
            支持看图
          </span>
        )}
        {model.api_key_configured === false && <span className="assign-warning">密钥未配置</span>}
        {model.url_configured === false && <span className="assign-warning">接口地址未配置</span>}
      </div>
    </div>
  );
}

function AssignPanel() {
  const { canManage } = useAuthGate();
  const [data, setData] = useState<ModelsPayload | null>(null);
  const [draft, setDraft] = useState<AssignDraft>({});
  const [baseline, setBaseline] = useState<AssignDraft>({});
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState('');
  const [savedNotice, setSavedNotice] = useState(false);
  const [gatewayOpen, setGatewayOpen] = useState(false);
  const [activeRole, setActiveRole] = useState('');
  const { busy, runOperation } = useEditorOperation();
  const readOnly = canManage === false || data?.can_manage === false;
  const dirty = JSON.stringify(draft) !== JSON.stringify(baseline);
  useEditorGuard(dirty, loading || !!busy);

  const magpie = useMagpieControl(!readOnly);
  // 未开过「网关」编辑器时也要拿到状态，用来提示「已安装未启动」；页面已只读则暂停。
  const gatewayStatus = magpie.status;

  const applyData = useCallback((payload: ModelsPayload) => {
    setData(payload);
    const library = Array.isArray(payload.library) ? payload.library : [];
    const selections = selectionDraft(payload.assignments, library);
    const next: AssignDraft = { selections, creator_image_models: [] };
    setDraft(next);
    setBaseline(next);
  }, []);
  const invalidateAutoRead = useConfigAutoRead({
    enabled: !dirty && !busy && !loading,
    identity: data,
    read: api.configModels,
    apply: (payload) => {
      applyData(payload);
      setError('');
    },
    onError: setError,
    fallback: '自动读取模型分配失败',
  });

  const read = useCallback(
    () =>
      runOperation('read', async () => {
        setLoading(true);
        try {
          const result = await api.configModels();
          if (!result.ok || !result.data) {
            setError(result.error || '读取模型分配失败');
            return;
          }
          applyData(result.data);
          setError('');
        } catch (error) {
          setError(error instanceof Error ? error.message : '读取模型分配失败');
        } finally {
          setLoading(false);
        }
      }),
    [applyData, runOperation],
  );
  useEffect(() => {
    void read();
  }, [read]);

  const library = useMemo(
    () => (Array.isArray(data?.library) ? data.library.filter((item) => !!item.model_ref) : []),
    [data],
  );
  const roles = useMemo(() => (Array.isArray(data?.roles_meta) ? data.roles_meta : []), [data]);
  const runtimeRoles = useMemo(() => (Array.isArray(data?.roles) ? data.roles : []), [data]);
  const libraryByRef = useMemo(
    () => new Map(library.map((item) => [String(item.model_ref), item])),
    [library],
  );
  const roleTypes = useMemo(
    () => Object.fromEntries(roles.map((meta) => [meta.role, meta.model_type || 'chat'])),
    [roles],
  );

  const candidatesByRole = useMemo(() => {
    const map = new Map<string, Candidate[]>();
    for (const meta of roles) map.set(meta.role, buildCandidates(library, magpie.catalog, meta, data));
    return map;
  }, [roles, library, magpie.catalog, data]);
  const candidatesFor = useCallback(
    (meta: RoleMeta): Candidate[] => candidatesByRole.get(meta.role) || [],
    [candidatesByRole],
  );
  const conversionPlan = useMemo(
    () => planMagpieConversion(library, magpie.catalog, data?.assignments),
    [library, magpie.catalog, data?.assignments],
  );

  // 每个用途的「已保存引用」「当前选择」与校验结果一次算完，渲染只读结果。
  const evaluated = useMemo(
    () =>
      roles.map((meta) => {
        const candidates = candidatesFor(meta);
        const selections = (draft.selections?.[meta.role] || []) as Selection[];
        const savedRefs = savedSelections(data?.assignments, meta);
        const resolvedRefs = meta.multi
          ? multiRefs(draft, meta, library)
          : singleRef(draft, meta, library);
        const refs = Array.isArray(resolvedRefs) ? resolvedRefs : resolvedRefs ? [resolvedRefs] : [];
        // 缺失引用：既不在模型库、也不在本次候选里（网关目录已下线的模型仍保留提示）
        const availableRefs = new Set(candidates.map((model) => String(model.model_ref ?? '')));
        const missing = refs.filter((ref) => !libraryByRef.has(ref) && !availableRefs.has(ref));
        const changed = !selectionsEqual(selections, toSelections(savedRefs, library));
        const resolved = selections.map((selection) => ({
          selection,
          model: findCandidate(candidates, selection),
        }));
        return { meta, candidates, selections, refs, savedRefs, changed, missing, resolved };
      }),
    [roles, draft, data, library, libraryByRef, candidatesFor],
  );

  // 窄屏（<740px）先显示用途列表，选中用途后才切到右侧候选面板。
  const [narrow, setNarrow] = useState(
    () => typeof window !== 'undefined' && window.matchMedia('(max-width: 740px)').matches,
  );
  useEffect(() => {
    const query = window.matchMedia('(max-width: 740px)');
    const update = () => setNarrow(query.matches);
    update();
    query.addEventListener('change', update);
    return () => query.removeEventListener('change', update);
  }, []);

  const active = evaluated.find((entry) => entry.meta.role === activeRole) || evaluated[0];
  const chosenRole = evaluated.some((entry) => entry.meta.role === activeRole);

  // 只有「本次改动把它弄坏了」才拦截：缺失引用、必需用途被清空。
  // 历史配置里本来就空的必需用途不阻止保存其它改动，否则整页永远无法保存。
  const invalidRoles = evaluated.filter(
    (entry) =>
      entry.missing.length > 0 ||
      (entry.meta.required && entry.selections.length === 0 && entry.changed),
  );
  const changedRoles = evaluated.filter((entry) => entry.changed);
  const gatewayEntriesCount = gatewayEntries(
    draft,
    library,
    evaluated.flatMap((entry) => entry.candidates),
    roleTypes,
  ).length;

  const setRole = (role: string, next: Selection[]) => {
    invalidateAutoRead();
    setDraft((previous) => {
      const selections = { ...(previous.selections || {}) };
      if (next.length === 0) delete selections[role];
      else selections[role] = next;
      return { ...previous, selections };
    });
  };

  const removeFromRole = (role: string, selection: Selection) =>
    setRole(
      role,
      ((draft.selections?.[role] || []) as Selection[]).filter(
        (item) => item.target.ref !== selection.target.ref,
      ),
    );

  const save = () => {
    if (readOnly || !dirty || invalidRoles.length) return;
    return runOperation('save', async () => {
      const created = gatewayEntries(
        draft,
        library,
        evaluated.flatMap((entry) => entry.candidates),
        roleTypes,
      );
      let entriesWritten = 0;
      let revision = data?.revision;
      try {
        // 先补模型库条目：新引用的网关模型必须先存在，分配才能引用它。
        for (const item of created) {
          if (item.reuse) continue;
          const result = await api.modelsLibrarySave({
            action: 'upsert',
            entry: item.entry,
            revision,
          });
          if (!result.ok) {
            notify(
              result.status === 409
                ? '模型库已被其他会话修改，请重新读取后再保存分配。当前草稿已保留。'
                : result.error || '保存 Magpie 模型条目失败',
              'err',
            );
            setError(
              result.status === 409
                ? '模型库版本已变化。当前分配草稿已保留，请重新读取后继续。'
                : result.error || '保存 Magpie 模型条目失败',
            );
            return;
          }
          entriesWritten += 1;
          revision = result.data?.revision ?? revision;
        }

        // 分配只提交引用名；沿用原有保存路径与 revision 校验。
        const assignments: Record<string, unknown> = {};
        for (const meta of roles) {
          if (meta.multi) assignments[meta.role] = multiRefs(draft, meta, library);
          else assignments[meta.role] = singleRef(draft, meta, library);
        }
        const result = await api.modelsAssignmentsSave({ assignments, revision, reload: true });
        if (!result.ok) {
          setError(
            result.status === 409
              ? '配置已被其他会话修改。当前分配草稿已保留，请核对后重新读取。'
              : result.error || '保存失败',
          );
          notify(
            entriesWritten
              ? `已写入 ${entriesWritten} 个 Magpie 模型条目，但分配未保存成功`
              : result.error || '保存失败',
            'err',
          );
          return;
        }
        const view = result.data?.models;
        if (view) applyData({ ...(data || {}), ...result.data, ...view, revision: result.data?.revision ?? revision });
        else {
          setBaseline(draft);
          setData((previous) => ({ ...previous, ...result.data }));
        }
        setSavedNotice(true);
        setError('');
        notify(
          entriesWritten
            ? `模型分配已保存并重载，新建 ${entriesWritten} 个 Magpie 模型条目`
            : '模型分配已保存并重载生效',
          'ok',
        );
      } catch (error) {
        setError(error instanceof Error ? error.message : '保存失败，当前分配草稿已保留');
      }
    });
  };

  const reread = async () => {
    if (
      busy ||
      (dirty &&
        !(await confirmAction({
          title: '重新读取模型分配？',
          description: '当前未保存的模型分配会丢失。',
          confirmLabel: '重新读取',
          danger: true,
        })))
    )
      return;
    await read();
  };

  if (loading && !data) return <PanelSkeleton className="card" label="正在读取模型分配…" rows={4} />;

  const gatewayReady = !!gatewayStatus?.running && !!magpie.catalog?.models?.length;
  const gatewayInstalledIdle = !!gatewayStatus?.installed && !gatewayStatus.running;
  const hasGateway = !!magpie.catalog?.models?.length;
  const showDetail = !narrow || chosenRole;
  const convertDisabledReason = !gatewayReady
    ? '请先启动 Magpie 并等待模型目录加载'
    : dirty
      ? '请先保存或放弃当前分配草稿'
      : busy
        ? '当前有操作进行中'
        : conversionPlan.items.length === 0
          ? '没有可自动匹配到 Magpie 目录的原生模型'
          : '';

  const convertToMagpie = () => {
    if (readOnly || convertDisabledReason || !conversionPlan.items.length) return;
    return runOperation('convert', async () => {
      let revision = data?.revision;
      let done = 0;
      let failure = '';
      for (const item of conversionPlan.items) {
        if (item.reuse) {
          done += 1;
          continue;
        }
        const result = await api.modelsLibrarySave({
          action: 'upsert',
          entry: item.entry,
          revision,
        });
        if (!result.ok) {
          failure =
            result.status === 409
              ? '模型库已被其他会话修改，请重新读取后再转换'
              : result.error || '转换模型失败';
          break;
        }
        revision = result.data?.revision ?? revision;
        done += 1;
      }
      // 先把调用方引用改到 Magpie 条目的新引用名，再删除旧原生条目。
      if (!failure && conversionPlan.assignmentsChanged) {
        const assigned = await api.modelsAssignmentsSave({
          assignments: conversionPlan.assignments,
          revision,
        });
        if (!assigned.ok) {
          failure =
            assigned.status === 409
              ? '模型库已被其他会话修改，请重新读取后再转换'
              : assigned.error || '同步模型引用失败';
        } else {
          revision = assigned.data?.revision ?? revision;
        }
      }
      if (!failure) {
        for (const oldRef of conversionPlan.deleted_refs) {
          const removed = await api.modelsLibrarySave({
            action: 'delete',
            model_ref: oldRef,
            revision,
          });
          if (!removed.ok) {
            failure =
              removed.status === 409
                ? '模型库已被其他会话修改，请重新读取后再转换'
                : removed.error || `删除旧模型 ${oldRef} 失败`;
            break;
          }
          revision = removed.data?.revision ?? revision;
        }
      }
      if (!failure) {
        const reloaded = await api.configReload();
        if (!reloaded.ok) failure = reloaded.error || '配置重载失败，请稍后手动重载';
      }
      const refreshed = await api.configModels();
      if (!refreshed.ok || !refreshed.data) {
        const readFailure = refreshed.error || '转换后重新读取模型库失败';
        setError(failure || readFailure);
        notify(done ? `已转换 ${done} 个模型，但刷新列表失败：${readFailure}` : readFailure, 'err');
        return;
      }
      applyData(refreshed.data);
      if (failure) {
        setError(failure);
        notify(done ? `已转换 ${done} 个模型，后续失败：${failure}` : failure, 'err');
        return;
      }
      setError('');
      notify(
        conversionPlan.skipped.length
          ? `已转换为 Magpie 托管：${done} 个；${conversionPlan.skipped.length} 个未匹配目录已跳过`
          : `已转换为 Magpie 托管：${done} 个模型`,
        'ok',
      );
    });
  };

  const statusOf = (entry: (typeof evaluated)[number]) => {
    if (entry.missing.length) return { text: '引用缺失', tone: 'is-warn' as const };
    if (entry.changed) return { text: '未保存', tone: 'is-dirty' as const };
    if (entry.refs.length === 0) return { text: entry.meta.required ? '待配置' : '未启用', tone: 'is-idle' as const };
    return { text: '已保存', tone: 'is-saved' as const };
  };

  const roleList = (
    <ul className="assign-role-list" aria-label="用途">
      {evaluated.map((entry) => {
        const detail = presentation(entry.meta);
        const Glyph = detail.icon;
        const status = statusOf(entry);
        const headline = entry.resolved[0]?.model;
        const value = entry.selections.length
          ? currentLabel(headline, entry.selections[0])
          : entry.meta.required
            ? '必需，尚未指定'
            : '暂不指定';
        return (
          <li key={entry.meta.role}>
            <button
              type="button"
              className={`assign-role${entry.meta.role === active?.meta.role ? ' is-active' : ''}`}
              aria-label={`${detail.title}使用的模型`}
              aria-expanded={entry.meta.role === active?.meta.role}
              aria-current={entry.meta.role === active?.meta.role ? 'true' : undefined}
              aria-describedby={`assign-role-status-${entry.meta.role}`}
              disabled={readOnly || !!busy}
              onClick={() => setActiveRole(entry.meta.role)}
            >
              <span className="assign-role-glyph" aria-hidden="true">
                <Glyph size={16} />
              </span>
              <span className="assign-role-body">
                <span className="assign-role-head">
                  <strong>{detail.title}</strong>
                  <span className={`assign-role-status ${status.tone}`}>{status.text}</span>
                </span>
                <span className="assign-role-value">{value}</span>
              </span>
              <span id={`assign-role-status-${entry.meta.role}`} className="sr-only">
                {[
                  `${detail.title}：${value}`,
                  entry.meta.multi ? `已选 ${entry.selections.length} 个` : '',
                  entry.missing.length ? `模型库中不存在：${entry.missing.join('、')}。请重新选择。` : '',
                  !entry.meta.multi && entry.refs.length === 0 && entry.meta.required
                    ? '此用途必须指定模型。'
                    : '',
                ]
                  .filter(Boolean)
                  .join(' ')}
              </span>
            </button>
          </li>
        );
      })}
    </ul>
  );

  const detail = active ? presentation(active.meta) : null;
  const expected = active ? roleType(active.meta, data) : '';
  const expectedLabel = active ? typeLabel(active.meta, data) : '';
  const preferred = active ? sortCandidates(active.candidates, expected) : [];
  const chosen = active
    ? active.resolved.filter((item) => !!item.model || active.missing.includes(item.selection.target.ref))
    : [];
  const headline = chosen.find((item) => !!item.model)?.model;
  const runtime = active ? runtimeRoles.filter((role) => role.role === active.meta.role) : [];
  const registered = active
    ? active.refs.length > 0 &&
      active.refs.every(
        (ref) =>
          libraryByRef.get(ref)?.registered === true ||
          runtime.some((role) => role.model_ref === ref && role.registered === true),
      )
    : false;

  const detailPane = active && detail && (
    <div className="assignment-detail" key={active.meta.role}>
      <div className="assignment-detail-head">
        <Button size="sm" className="assign-back" onClick={() => setActiveRole('')}>
          <ChevronLeft size={15} aria-hidden="true" />
          返回用途
        </Button>
        <div className="assignment-detail-heading">
          <h3>{detail.title}</h3>
          <p>{detail.description}</p>
        </div>
        <span className={`assignment-requirement${active.meta.required ? ' is-required' : ''}`}>
          {active.meta.required ? '必需' : '可选'}
        </span>
        {active.refs.length > 0 && active.missing.length === 0 && (
          <span
            className={`assignment-runtime-state${registered ? ' is-registered' : ''}`}
            title="注册状态表示模型是否已加载；修改分配后仍需保存并重载。"
          >
            {registered ? '运行时已注册' : '运行时未注册'}
          </span>
        )}
      </div>

      <div className="assignment-current" role="group" aria-label={`${detail.title}的当前分配`}>
        {chosen.length ? (
          <ul className="assignment-current-list">
            {chosen.map((item) => {
              const label = item.model
                ? modelLabel(item.model)
                : item.selection.target.label || item.selection.target.ref;
              const isMissing = !item.model || active.missing.includes(item.selection.target.ref);
              return (
                <li key={`${item.selection.source}:${item.selection.target.ref}`} className="assignment-chip">
                  <span className="assignment-chip-body">
                    <strong>{label}</strong>
                    <small>
                      {isMissing
                        ? '模型库中不存在，请重新选择'
                        : item.model
                          ? sourceLabel(item.model)
                          : item.selection.source === 'native'
                            ? '原生模型库'
                            : 'Magpie 网关'}
                    </small>
                  </span>
                  <button
                    type="button"
                    className="assignment-chip-remove"
                    aria-label={`移除 ${label}`}
                    disabled={readOnly || !!busy}
                    onClick={() => removeFromRole(active.meta.role, item.selection)}
                  >
                    <Icon name="trash" size={14} />
                  </button>
                </li>
              );
            })}
          </ul>
        ) : (
          <p className="assignment-current-empty">
            {active.meta.required ? '此用途必须指定模型。' : '暂不指定，需要使用时再选择。'}
          </p>
        )}
        {active.meta.multi && (
          <p className="assignment-current-hint">
            可多选，已选 {active.selections.length} 个；再次点选已选模型即可取消。
          </p>
        )}
        {headline && !active.meta.multi && <ModelFacts model={headline} />}
        <div className="assignment-feedback">
          {active.missing.length > 0 && (
            <p className="assignment-warning">
              模型库中不存在：{active.missing.join('、')}。请重新选择。
            </p>
          )}
          {!active.meta.multi &&
            headline &&
            expected &&
            headline.model_type &&
            headline.model_type !== expected && (
              <p className="assignment-type-hint">此用途推荐{expectedLabel}模型，当前选择仍可保存。</p>
            )}
        </div>
      </div>

      <AssignPicker
        owner={detail.title}
        candidates={preferred}
        selections={active.selections}
        expected={expected}
        disabled={readOnly || !!busy}
        multi={!!active.meta.multi}
        onChange={(next) => setRole(active.meta.role, next)}
        emptyHint={
          preferred.length === 0
            ? emptyCandidateHint(library.length > 0, hasGateway)
            : undefined
        }
      />

      <p className="assign-footnote">
        <Link2 size={13} aria-hidden="true" />
        点选即选中；Magpie 模型以「供应商 · 模型名」显示，保存时落成 OpenAI 兼容型模型库条目，已有的本地配置不会被覆盖。
      </p>
    </div>
  );

  const panel = (
    <aside className="workspace-panel assignment-roles" aria-label="用途列表">
      <div className="assignment-roles-head">
        <div>
          <h2>按用途分配模型</h2>
          <p>选择一个用途，在右侧点选模型。</p>
        </div>
        <Button
          size="sm"
          className="assignment-gateway-toggle"
          aria-expanded={gatewayOpen}
          onClick={() => {
            setGatewayOpen((value) => !value);
            void magpie.retryCatalog();
          }}
        >
          <ServerCog size={15} aria-hidden="true" />
          Magpie
          {gatewayStatus?.running && <span className="assign-gateway-on">运行中</span>}
          <ChevronDown size={14} aria-hidden="true" data-open={gatewayOpen} className="assign-chevron" />
        </Button>
      </div>
      <WorkspaceScroll>
        <div className="assignment-roles-body">
          {data && roles.length === 0 ? (
            <EmptyState icon="bot" title="暂无可分配的用途">
              当前接口没有返回用途信息，恢复后将自动更新。
            </EmptyState>
          ) : (
            roleList
          )}
        </div>
      </WorkspaceScroll>
    </aside>
  );

  const editor = (
    <div className="workspace-editor assignment-editor">
      <WorkspaceScroll>
        <div className="assignment-editor-body">
          {error && (
            <InlineAlert
              tone="error"
              title={error}
              actions={
                <Button size="sm" disabled={!!busy} onClick={reread}>
                  {data ? '重新读取' : '重试'}
                </Button>
              }
            />
          )}
          {readOnly && (
            <InlineAlert tone="info" title="当前会话只读">
              可以查看用途与模型状态，修改分配需要管理权限。
            </InlineAlert>
          )}
          {data && library.length === 0 && !hasGateway && (
            <InlineAlert tone="info" title="还没有可分配的模型">
              先在「模型库」添加模型，或在上方 Magpie 网关下载并启动后使用本地模型。
            </InlineAlert>
          )}
          {gatewayInstalledIdle && !gatewayOpen && (
            <InlineAlert
              tone="info"
              title="Magpie 已安装但未启动"
              actions={
                <Button size="sm" disabled={readOnly} onClick={() => setGatewayOpen(true)}>
                  打开网关设置
                </Button>
              }
            >
              启动后本地模型才会出现在候选里。
            </InlineAlert>
          )}
          {gatewayStatus?.running && !gatewayReady && (
            <InlineAlert tone="warning" title="Magpie 正在运行，但还没有可用的模型目录">
              稍后会自动刷新；持续为空时检查网关是否完成模型加载。
            </InlineAlert>
          )}
          {gatewayOpen && (
            <div className="assignment-gateway">
              <MagpiePanel
                control={magpie}
                readOnly={readOnly}
                onConvertNative={convertToMagpie}
                convertibleCount={conversionPlan.items.length}
                skippedCount={conversionPlan.skipped.length}
                converting={busy === 'convert'}
                convertDisabledReason={convertDisabledReason}
              />
            </div>
          )}
          {detailPane || (
            <EmptyState icon="bot" title="选择一个用途">
              左侧列出所有需要模型的用途，选中后在这里点选模型。
            </EmptyState>
          )}
        </div>
      </WorkspaceScroll>
    </div>
  );

  return (
    <div
      className="assignment-panel"
      onClickCapture={invalidateAutoRead}
      onInputCapture={invalidateAutoRead}
      onChangeCapture={invalidateAutoRead}
    >
      <WorkspaceLayout className="assignment-layout" panelWidth="300px" panel={panel} editor={editor} showDetail={showDetail} />
      <footer className="assignment-footer">
        <div className="assignment-save-state" role="status">
          <strong>
            {readOnly
              ? '只读模式'
              : dirty
                ? `${changedRoles.length} 项分配待保存`
                : savedNotice
                  ? '已保存并重载'
                  : '分配与文件同步'}
          </strong>
          <span>
            {invalidRoles.length
              ? `${invalidRoles.length} 个用途需要补充或修正模型`
              : gatewayEntriesCount
                ? `保存时会新建 ${gatewayEntriesCount} 个 Magpie 模型条目`
                : `${library.length + (magpie.catalog?.models?.length || 0)} 个候选模型 · 保存后自动重载生效`}
          </span>
        </div>
        <Button
          variant="primary"
          disabled={readOnly || !!busy || !dirty || invalidRoles.length > 0}
          onClick={save}
        >
          {busy === 'save' ? (
            <Loader2 size={15} aria-hidden="true" className="assign-spinner" />
          ) : (
            <Icon name="save" />
          )}
          {busy === 'save' ? '保存中…' : '保存分配'}
        </Button>
      </footer>
    </div>
  );
}

export { AssignPanel };
