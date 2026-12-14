// pages/config/AssignPanel.tsx —— 按用途分配模型；原生模型库与 Magpie 网关统一选择。
// 选择与「保存后生效的引用名」分开维护：保存时会先把新引用的网关模型落成
// OpenAI 兼容型模型库条目（api_key=@magpie，base_url=http://127.0.0.1:9983/v1），
// 再走原有的分配保存接口，不覆盖任何已有本地配置。
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import {
  Bot,
  Check,
  ChevronDown,
  Eye,
  Image,
  Link2,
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
import MagpiePanel from './MagpiePanel';
import AssignPicker, { type Candidate } from './AssignPicker';
import { useMagpieControl } from './useMagpieControl';
import type { AssignDraft, Selection } from './assignTypes';
import {
  buildCandidates,
  gatewayEntries,
  isMagpieModel,
  modelLabel,
  modelNameOf,
  multiRefs,
  selectionsEqual,
  singleRef,
  sortCandidates,
  typeLabel,
} from './assignmentModel';
import { useConfigAutoRead, useEditorGuard, useEditorOperation } from './shared';

type RoleMeta = NonNullable<ModelsPayload['roles_meta']>[number];
type RoleGroup = 'conversation' | 'perception' | 'creation';
interface RolePresentation {
  title: string;
  description: string;
  group: RoleGroup;
  icon: LucideIcon;
}

const ROLE_PRESENTATION: Record<string, RolePresentation> = {
  chat: { title: '主对话', description: '负责日常交流与主要对话回复。', group: 'conversation', icon: MessageSquare },
  agent: { title: 'Agent 推理', description: '处理 Agent 推理与工具任务。', group: 'conversation', icon: Bot },
  memory: { title: '记忆总结', description: '整理历史对话，生成长期记忆摘要。', group: 'conversation', icon: Bot },
  vision: { title: '图像理解', description: '识别图片内容，为对话提供视觉信息。', group: 'perception', icon: Eye },
  primary_chat_model: {
    title: '主对话',
    description: '负责主要对话回复，对应 Agent 编号 0。',
    group: 'conversation',
    icon: MessageSquare,
  },
  agent_model_1: { title: 'Agent 1', description: 'Agent 调用编号 1 时使用的模型。', group: 'conversation', icon: Bot },
  agent_model_2: { title: 'Agent 2', description: 'Agent 调用编号 2 时使用的模型。', group: 'conversation', icon: Bot },
  agent_model_3: { title: 'Agent 3', description: 'Agent 调用编号 3 时使用的模型。', group: 'conversation', icon: Bot },
  vision_model: {
    title: '图像识别',
    description: '理解图片内容，为对话提供视觉信息。',
    group: 'perception',
    icon: Eye,
  },
  tts_model: { title: '语音合成', description: '将回复文字转换为语音。', group: 'perception', icon: Volume2 },
  creator_image_models: {
    title: '图像创作',
    description: '可选多个生图模型，Agent 会参考模型描述选择。',
    group: 'creation',
    icon: Image,
  },
};
const GROUPS: Array<{ key: RoleGroup; title: string; description: string }> = [
  { key: 'conversation', title: '对话与推理', description: '按调用用途搭配模型，也可以复用同一个模型。' },
  { key: 'perception', title: '视觉与语音', description: '按需要启用图片理解和语音回复。' },
  { key: 'creation', title: '图像创作', description: '为创作任务提供可选的图像生成模型。' },
];

function presentation(meta: RoleMeta): RolePresentation {
  if (ROLE_PRESENTATION[meta.role]) return ROLE_PRESENTATION[meta.role];
  if (meta.multi || meta.model_type === 'image')
    return { title: meta.label || meta.role, description: '选择可供此用途调用的模型。', group: 'creation', icon: Image };
  if (meta.model_type === 'vision' || meta.model_type === 'tts')
    return {
      title: meta.label || meta.role,
      description: '为此用途选择合适的模型。',
      group: 'perception',
      icon: meta.model_type === 'vision' ? Eye : Volume2,
    };
  return {
    title: meta.label || meta.role,
    description: '为此调用用途选择对话模型。',
    group: 'conversation',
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

function selectionDraft(source: ModelsPayload['assignments'] | undefined, library: ModelItem[]) {
  const selections: Record<string, Selection[]> = {};
  const roles = (source?.roles || {}) as Record<string, unknown>;
  for (const [role, value] of Object.entries(roles)) {
    if (typeof value !== 'string' || !value) continue;
    selections[role] = [{ source: 'native', target: { ref: value, model_id: '', label: value } }];
  }
  const images = source?.creator_image_models;
  if (Array.isArray(images))
    selections.creator_image_models = images
      .filter((item): item is string => typeof item === 'string' && !!item)
      .map((ref) => ({ source: 'native' as const, target: { ref, model_id: '', label: ref } }));
  // 已有的网关模型选择在展示时保留来源，不再显示成「原生」。
  for (const models of Object.values(selections)) {
    for (const selection of models) {
      const model = library.find((item) => String(item.model_ref ?? '') === selection.target.ref);
      if (!model) continue;
      if (isMagpieModel(model)) selection.source = 'magpie';
      selection.target.model_id = modelNameOf(model);
      selection.target.label = modelLabel(model);
    }
  }
  return selections;
}

function ModelFacts({ model }: { model: ModelItem }) {
  return (
    <div className="assign-facts">
      <dl className="assign-fact-list">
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
        {isMagpieModel(model) && (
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
  const [expanded, setExpanded] = useState<Record<string, boolean>>({});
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

  const library = Array.isArray(data?.library) ? data.library.filter((item) => !!item.model_ref) : [];
  const roles = Array.isArray(data?.roles_meta) ? data.roles_meta : [];
  const runtimeRoles = Array.isArray(data?.roles) ? data.roles : [];
  const libraryByRef = useMemo(
    () => new Map(library.map((item) => [String(item.model_ref), item])),
    [library],
  );

  const candidatesFor = useCallback(
    (meta: RoleMeta): Candidate[] =>
      buildCandidates(library, magpie.catalog, meta, data) as Candidate[],
    [library, magpie.catalog, data],
  );

  // 每个用途的「已保存引用」「当前引用」与校验结果一次算完，渲染只读结果。
  const evaluated = useMemo(
    () =>
      roles.map((meta) => {
        const candidates = candidatesFor(meta);
        const selections = (draft.selections?.[meta.role] || []) as Selection[];
        const savedRefs = savedSelections(data?.assignments, meta);
        const resolvedRefs = meta.multi
          ? multiRefs(draft, meta, library, candidates)
          : singleRef(draft, meta, library, candidates);
        const refs = Array.isArray(resolvedRefs) ? resolvedRefs : resolvedRefs ? [resolvedRefs] : [];
        const savedSelectionsList = savedRefs.map((ref) => ({
          source: (isMagpieModel(libraryByRef.get(ref) || {}) ? 'magpie' : 'native') as 'native' | 'magpie',
          target: { ref, model_id: '', label: ref },
        }));
        const changed = !selectionsEqual(selections, savedSelectionsList);
        const availableRefs = new Set(candidates.map((model) => String(model.model_ref ?? '')));
        const missing = refs.filter((ref) => !libraryByRef.has(ref) && !availableRefs.has(ref));
        const resolved = selections.map((selection) => ({
          selection,
          model: candidates.find(
            (model) =>
              String(model.model_ref ?? '') === selection.target.ref ||
              (modelNameOf(model) === selection.target.model_id && isMagpieModel(model)),
          ),
        }));
        return { meta, candidates, selections, refs, savedRefs, changed, missing, resolved };
      }),
    [roles, draft, data, library, libraryByRef, candidatesFor],
  );

  const invalidRoles = evaluated.filter(
    (entry) =>
      (entry.meta.required && entry.refs.length === 0 && !entry.selections.length) ||
      entry.missing.length > 0,
  );
  const changedCount = evaluated.filter((entry) => entry.changed).length;
  const gatewayEntriesCount = gatewayEntries(
    draft,
    library,
    roles.flatMap((meta) => candidatesFor(meta)),
    Object.fromEntries(roles.map((meta) => [meta.role, meta.model_type || 'chat'])),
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

  const save = () => {
    if (readOnly || !dirty || invalidRoles.length) return;
    return runOperation('save', async () => {
      const allCandidates = roles.flatMap((meta) => candidatesFor(meta));
      const created = gatewayEntries(
        draft,
        library,
        allCandidates,
        Object.fromEntries(roles.map((meta) => [meta.role, meta.model_type || 'chat'])),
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
          const candidates = candidatesFor(meta);
          if (meta.multi) assignments[meta.role] = multiRefs(draft, meta, library, candidates);
          else assignments[meta.role] = singleRef(draft, meta, library, candidates);
        }
        const result = await api.modelsAssignmentsSave({ assignments, revision });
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
            ? `模型分配已保存，并新建 ${entriesWritten} 个 Magpie 模型条目`
            : '模型分配已保存；重载配置后生效',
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

  // 首次进入时按用途展开推荐项：少点一次就能看到候选。
  const expandedState = useRef(expanded);
  expandedState.current = expanded;
  const isOpen = (role: string) => expandedState.current[role] ?? true;

  if (loading && !data) return <PanelSkeleton className="card" label="正在读取模型分配…" rows={4} />;

  const gatewayReady = !!gatewayStatus?.running && !!magpie.catalog?.models?.length;
  const gatewayInstalledIdle = !!gatewayStatus?.installed && !gatewayStatus.running;

  return (
    <section
      className="card config-card assignment-panel"
      onClickCapture={invalidateAutoRead}
      onInputCapture={invalidateAutoRead}
      onChangeCapture={invalidateAutoRead}
    >
      <div className="assignment-heading">
        <div>
          <h2>按用途分配模型</h2>
          <p>原生模型与 Magpie 网关模型可直接点选；图像创作支持多选。</p>
        </div>
        <div className="assignment-heading-actions">
          <span className="assignment-library-count">
            {library.length + (magpie.catalog?.models?.length || 0)} 个可选模型
          </span>
          <Button
            size="sm"
            aria-expanded={gatewayOpen}
            onClick={() => setGatewayOpen((value) => !value)}
          >
            <ServerCog size={15} aria-hidden="true" />
            Magpie 网关
            {gatewayStatus?.running && <span className="assign-gateway-on">运行中</span>}
            <ChevronDown size={14} aria-hidden="true" data-open={gatewayOpen} className="assign-chevron" />
          </Button>
        </div>
      </div>

      {gatewayOpen && <MagpiePanel control={magpie} readOnly={readOnly} />}

      <div className="config-panel-scroll assignment-scroll">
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
        {data && library.length === 0 && !magpie.catalog?.models?.length && (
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
        {data && roles.length === 0 && (
          <EmptyState icon="bot" title="暂无可分配的用途">
            当前接口没有返回用途信息，恢复后将自动更新。
          </EmptyState>
        )}

        {GROUPS.map((group) => {
          const groupEntries = evaluated.filter((entry) => presentation(entry.meta).group === group.key);
          if (groupEntries.length === 0) return null;
          return (
            <section className="assignment-group" key={group.key} aria-labelledby={`assignment-group-${group.key}`}>
              <div className="assignment-group-heading">
                <h3 id={`assignment-group-${group.key}`}>{group.title}</h3>
                <p>{group.description}</p>
              </div>
              <div className="assignment-cards">
                {groupEntries.map(({ meta, candidates, selections, refs, savedRefs, changed, missing, resolved }) => {
                  const detail = presentation(meta);
                  const Glyph = detail.icon;
                  const expected = meta.model_type || data?.role_model_types?.[meta.role] || '';
                  const expectedLabel = typeLabel(meta, data);
                  const open = isOpen(meta.role);
                  const runtime = runtimeRoles.filter(
                    (role) => role.role === meta.role && refs.includes(role.model_ref || ''),
                  );
                  const registrationStates = refs.map(
                    (ref) =>
                      libraryByRef.get(ref)?.registered ??
                      runtime.find((role) => role.model_ref === ref)?.registered,
                  );
                  const registered = refs.length > 0 && registrationStates.every((value) => value === true);
                  const hasUnregistered = registrationStates.some((value) => value === false);
                  const noRequiredSelection = !!meta.required && selections.length === 0;
                  const preferred = sortCandidates(candidates, expected);
                  const chosen = resolved.filter((item) => !!item.model);
                  const headline = chosen[0]?.model;
                  return (
                    <article
                      className={`assignment-card${meta.multi ? ' assignment-card--multi' : ''}${changed ? ' is-dirty' : ''}`}
                      key={meta.role}
                      aria-labelledby={`assignment-title-${meta.role}`}
                    >
                      <div className="assignment-card-heading">
                        <span className="assignment-role-icon">
                          <Glyph size={18} aria-hidden="true" />
                        </span>
                        <div className="assignment-role-title">
                          <h4 id={`assignment-title-${meta.role}`}>{detail.title}</h4>
                          <p>{detail.description}</p>
                        </div>
                        <span className={`assignment-requirement${meta.required ? ' is-required' : ''}`}>
                          {meta.required ? '必需' : '可选'}
                        </span>
                      </div>

                      <button
                        type="button"
                        className="assign-current"
                        aria-label={`${detail.title}使用的模型`}
                        aria-expanded={open}
                        aria-describedby={`assignment-feedback-${meta.role}`}
                        disabled={readOnly || !!busy}
                        onClick={() => setExpanded((previous) => ({ ...previous, [meta.role]: !open }))}
                      >
                        <span className="assign-current-body">
                          <strong>{headline ? modelLabel(headline) : '未指定模型'}</strong>
                          <small>
                            {headline
                              ? `${headline.source === 'magpie' ? 'Magpie 网关' : '原生模型库'} · ${headline.provider || '未指定供应商'}`
                              : meta.required
                                ? '此用途必须指定模型'
                                : '暂不指定，需要使用时再选择'}
                            {meta.multi && selections.length > 1 ? ` · 共 ${selections.length} 个` : ''}
                          </small>
                        </span>
                        <span className="assign-current-toggle">
                          {open ? '收起候选' : '选择模型'}
                          <ChevronDown size={14} aria-hidden="true" data-open={open} className="assign-chevron" />
                        </span>
                      </button>

                      {headline && <ModelFacts model={headline} />}

                      {open && (
                        <AssignPicker
                          candidates={preferred}
                          selections={selections}
                          expected={expected}
                          expectedLabel={expectedLabel}
                          disabled={readOnly || !!busy}
                          multi={meta.multi}
                          onChange={(next) => setRole(meta.role, next)}
                          emptyHint={
                            candidates.length === 0
                              ? '模型库为空。先在「模型库」添加模型，或在 Magpie 网关启动后使用本地模型。'
                              : undefined
                          }
                        />
                      )}

                      <div id={`assignment-feedback-${meta.role}`} className="assignment-feedback">
                        {missing.length > 0 && (
                          <p className="assignment-warning">模型库中不存在：{missing.join('、')}。请重新选择。</p>
                        )}
                        {noRequiredSelection && <p className="assignment-warning">此用途必须指定模型。</p>}
                        {!meta.multi &&
                          headline &&
                          expected &&
                          headline.model_type &&
                          headline.model_type !== expected && (
                            <p className="assignment-type-hint">
                              此用途推荐{expectedLabel}模型，当前选择仍可保存。
                            </p>
                          )}
                      </div>

                      <div className="assignment-card-status">
                        <span className={changed ? 'assignment-draft-state' : 'muted'}>
                          {changed ? '未保存' : '已保存'}
                        </span>
                        {changed ? (
                          <span className="assignment-saved-value">
                            已保存：<code>{savedRefs.join('、') || '不指定'}</code>
                          </span>
                        ) : refs.length > 0 && !missing.length ? (
                          <span
                            className={`assignment-runtime-state${registered ? ' is-registered' : ''}`}
                            title="注册状态表示模型是否已加载；修改分配后仍需保存并重载。"
                          >
                            {registered
                              ? '运行时已注册'
                              : hasUnregistered
                                ? meta.multi
                                  ? '有模型未注册'
                                  : '运行时未注册'
                                : '注册状态未知'}
                          </span>
                        ) : (
                          <span className="muted">{meta.required ? '等待配置' : '未启用'}</span>
                        )}
                      </div>
                    </article>
                  );
                })}
              </div>
            </section>
          );
        })}
        {roles.length > 0 && (
          <p className="assign-footnote">
            <Link2 size={13} aria-hidden="true" />
            选择 Magpie 模型会以 OpenAI 兼容型条目保存（模型名取网关原名，API Key 记为标记），已有的本地配置不会被覆盖。
          </p>
        )}
      </div>

      <div className="config-footer assignment-footer">
        <div className="assignment-save-state" role="status">
          <strong>
            {readOnly
              ? '只读模式'
              : dirty
                ? `${changedCount} 项分配待保存`
                : savedNotice
                  ? '已保存，待重载'
                  : '分配与文件同步'}
          </strong>
          <span>
            {invalidRoles.length
              ? `${invalidRoles.length} 个用途需要补充或修正模型`
              : gatewayEntriesCount
                ? `保存时会新建 ${gatewayEntriesCount} 个 Magpie 模型条目`
                : '保存后重载配置生效'}
          </span>
        </div>
        <Button variant="primary" disabled={readOnly || !!busy || !dirty || invalidRoles.length > 0} onClick={save}>
          <Icon name="save" />
          {busy === 'save' ? '保存中…' : '保存分配'}
        </Button>
      </div>
    </section>
  );
}

export { AssignPanel };
