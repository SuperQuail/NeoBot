// pages/config/AssignPicker.tsx —— 右侧候选面板：搜索、来源过滤与点选即选中
// 纯展示：候选、当前选择与可用状态都由父级给出，选择通过 onChange 回传。
import { useDeferredValue, useMemo, useState } from 'react';
import { Check, Search } from 'lucide-react';
import SelectControl from '../../components/ui/SelectControl';
import type { AssignSourceFilter, Selection } from './assignTypes';
import type { Candidate } from './assignmentModel';
import {
  candidateGroup,
  matchesQuery,
  matchesSource,
  modelLabel,
  modelNameOf,
  sortCandidates,
  sourceLabel,
} from './assignmentModel';

export type { Candidate };

const SOURCE_OPTIONS: ReadonlyArray<{ value: AssignSourceFilter; label: string }> = [
  { value: 'all', label: '全部来源' },
  { value: 'magpie', label: 'Magpie 网关' },
  { value: 'native', label: '原生模型库' },
];

const MAX_VISIBLE = 60;

export function keysOf(model: Candidate): string {
  return `${model.source}:${model.model_ref || ''}:${modelNameOf(model)}`;
}

export function selectionOf(model: Candidate): Selection {
  return {
    // 路由组与供应商模型都落成 Magpie 条目，两边共用保存路径。
    source: model.source === 'native' ? 'native' : 'magpie',
    target: {
      ref: String(model.model_ref || ''),
      model_id: modelNameOf(model),
      label: modelLabel(model),
    },
  };
}

function CandidateButton({
  model,
  selected,
  expected,
  disabled,
  onSelect,
}: {
  model: Candidate;
  selected: boolean;
  expected: string;
  disabled: boolean;
  onSelect: (model: Candidate) => void;
}) {
  const provider = String(model.provider || '');
  return (
    <button
      type="button"
      className={`assign-choice${selected ? ' is-selected' : ''}`}
      aria-pressed={selected}
      disabled={disabled}
      onClick={() => onSelect(model)}
    >
      <span className="assign-choice-glyph" aria-hidden="true">
        {selected ? <Check size={13} /> : null}
      </span>
      <span className="assign-choice-body">
        <strong>{modelLabel(model)}</strong>
        <small>
          {sourceLabel(model)}
          {provider ? (
            <>
              <span aria-hidden="true"> · </span>
              {provider}
            </>
          ) : null}
        </small>
        <span className="assign-choice-meta">
          <code>{modelNameOf(model) || model.model_ref || '—'}</code>
          {model.model_type && model.model_type !== expected && <span>{model.model_type}</span>}
        </span>
      </span>
    </button>
  );
}

export default function AssignPicker({
  owner,
  candidates,
  selections = [],
  expected,
  disabled,
  multi = false,
  onChange,
  emptyHint,
}: {
  /** 当前用途标题：用于搜索框与候选区的可达名称 */
  owner: string;
  candidates: Candidate[];
  selections?: Selection[];
  expected: string;
  disabled: boolean;
  multi?: boolean;
  onChange: (next: Selection[]) => void;
  emptyHint?: string;
}) {
  const [query, setQuery] = useState('');
  const [source, setSource] = useState<AssignSourceFilter>('all');
  const deferredQuery = useDeferredValue(query);

  const selectedKeys = new Set(
    selections.map((item) => `${item.source}:${item.target.ref}:${item.target.model_id}`),
  );
  const isSelected = (model: Candidate) => {
    const key = keysOf(model);
    const nativeKey = key.replace(/^[^:]+:/, 'native:');
    return selectedKeys.has(key) || selectedKeys.has(nativeKey);
  };

  const ordered = useMemo(() => sortCandidates(candidates, expected), [candidates, expected]);
  const visible = useMemo(
    () =>
      ordered
        .filter((model) => matchesSource(model, source) && matchesQuery(model, deferredQuery))
        .slice(0, MAX_VISIBLE),
    [ordered, source, deferredQuery],
  );
  // 固定分组：Magpie 供应商 / Magpie 路由组 / 原生模型库 / 原生生图 / 原生语音。
  // 候选会按类型/名称排序，因此同一组名可能在排序结果中不连续；必须按组名全局
  // 归并（保持首次出现的顺序），否则会生成重复的 section/React key，筛选更新时
  // 还可能让旧分组残留。
  const groups = useMemo(() => {
    const result: Array<{ mode: 'source' | 'type'; label: string; items: Candidate[] }> = [];
    const byLabel = new Map<string, { mode: 'source' | 'type'; label: string; items: Candidate[] }>();
    for (const model of visible) {
      const mode = 'type' as const;
      const label = candidateGroup(model);
      let group = byLabel.get(label);
      if (!group) {
        group = { mode, label, items: [] };
        byLabel.set(label, group);
        result.push(group);
      }
      group.items.push(model);
    }
    return result;
  }, [visible]);

  const toggle = (model: Candidate) => {
    if (disabled) return;
    if (!multi) {
      // 单选：再点一次当前项即清空（可选用途回到「不指定」）。
      onChange(isSelected(model) ? [] : [selectionOf(model)]);
      return;
    }
    const selection = selectionOf(model);
    onChange(
      isSelected(model)
        ? selections.filter((item) => item.target.ref !== selection.target.ref)
        : [...selections, selection],
    );
  };

  const searchLabel = `${owner}的候选模型`;

  return (
    <div className="assign-picker">
      <div className="assign-picker-toolbar">
        <label className="assign-search">
          <Search size={15} aria-hidden="true" />
          <span className="sr-only">{searchLabel}</span>
          <input
            type="search"
            className="input"
            placeholder="按名称、模型 id 或供应商搜索…"
            value={query}
            disabled={disabled}
            onChange={(event) => setQuery(event.target.value)}
          />
        </label>
        <div className="assign-source">
          <SelectControl
            label={`${owner}的来源筛选`}
            value={source}
            disabled={disabled}
            onValueChange={(value) => setSource(value as AssignSourceFilter)}
            options={SOURCE_OPTIONS}
          />
        </div>
      </div>

      {groups.length === 0 ? (
        <p className="assign-picker-empty">{emptyHint || '没有匹配的模型，换个关键词或来源筛选试试。'}</p>
      ) : (
        <div className="assign-groups">
          {groups.map((group) => (
            <section className="assign-group" key={`${group.mode}-${group.label}`} aria-label={group.label}>
              <h5 className="assign-group-title">{group.label}</h5>
              <div className="assign-group-items">
                {group.items.map((model) => (
                  <CandidateButton
                    key={`${keysOf(model)}:${String(model.model_ref ?? '')}`}
                    model={model}
                    selected={isSelected(model)}
                    expected={expected}
                    disabled={disabled}
                    onSelect={toggle}
                  />
                ))}
              </div>
            </section>
          ))}
        </div>
      )}
      {visible.length >= MAX_VISIBLE && (
        <p className="assign-picker-more">只显示前 {MAX_VISIBLE} 个结果；继续输入关键词可缩小范围。</p>
      )}
    </div>
  );
}

/** 候选面板的默认摘要文案（候选为空时使用） */
export function emptyCandidateHint(hasLibrary: boolean, hasGateway: boolean): string {
  if (!hasLibrary && !hasGateway) return '模型库为空。先在「模型库」添加模型，或在 Magpie 网关启动后使用本地模型。';
  return '没有可用的模型，换个用途或调整来源筛选试试。';
}
