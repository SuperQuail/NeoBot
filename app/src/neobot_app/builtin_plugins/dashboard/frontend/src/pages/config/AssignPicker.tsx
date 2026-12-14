// pages/config/AssignPicker.tsx —— 单用途的模型选择：搜索、来源筛选与直接点选
// 纯展示：候选、当前选择与可用状态都由父级给出，选择通过 onChange 回传。
import { useDeferredValue, useMemo, useState } from 'react';
import { Check, Search } from 'lucide-react';
import type { ModelItem } from '../../api/types';
import SelectControl from '../../components/ui/SelectControl';
import type { AssignSourceFilter, Selection } from './assignTypes';
import {
  candidateGroup,
  matchesQuery,
  matchesSource,
  modelLabel,
  modelNameOf,
  sortCandidates,
  sourceLabel,
} from './assignmentModel';

export type Candidate = ModelItem & { source: 'native' | 'magpie' };

const SOURCE_OPTIONS: ReadonlyArray<{ value: AssignSourceFilter; label: string }> = [
  { value: 'all', label: '全部来源' },
  { value: 'native', label: '原生模型库' },
  { value: 'magpie', label: 'Magpie 网关' },
];

const MAX_VISIBLE = 60;

export function keysOf(model: Candidate): string {
  return `${model.source}:${model.model_ref || ''}:${modelNameOf(model)}`;
}

export function selectionOf(model: Candidate): Selection {
  return {
    source: model.source,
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
  return (
    <button
      type="button"
      className={`assign-choice${selected ? ' is-selected' : ''}`}
      aria-pressed={selected}
      disabled={disabled}
      onClick={() => onSelect(model)}
    >
      <span className="assign-choice-glyph" aria-hidden="true">
        {selected ? <Check size={14} /> : null}
      </span>
      <span className="assign-choice-body">
        <strong>{modelLabel(model)}</strong>
        <small>
          {sourceLabel(model)}
          <span aria-hidden="true"> · </span>
          {model.provider || '未指定供应商'}
        </small>
        <span className="assign-choice-meta">
          <code>{modelNameOf(model) || model.model_ref || '—'}</code>
          {model.model_ref && model.model_ref !== modelNameOf(model) && (
            <span>引用名 {model.model_ref}</span>
          )}
          {model.model_type && model.model_type !== expected && <span>{model.model_type}</span>}
        </span>
      </span>
    </button>
  );
}

export default function AssignPicker({
  candidates,
  selections = [],
  expected,
  expectedLabel,
  disabled,
  multi = false,
  onChange,
  emptyHint,
}: {
  candidates: Candidate[];
  selections?: Selection[];
  expected: string;
  expectedLabel: string;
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
  const isSelected = (model: Candidate) =>
    selectedKeys.has(`${model.source}:${model.model_ref || ''}:${modelNameOf(model)}`);

  const ordered = useMemo(() => sortCandidates(candidates, expected), [candidates, expected]);
  const filtered = useMemo(
    () =>
      ordered.filter((model) => matchesSource(model, source) && matchesQuery(model, deferredQuery)),
    [ordered, source, deferredQuery],
  );
  const visible = filtered.slice(0, MAX_VISIBLE);
  const grouped = useMemo(() => {
    const groups: Array<{ label: string; items: Candidate[] }> = [];
    for (const model of visible) {
      const label = candidateGroup(model, expectedLabel);
      const last = groups.at(-1);
      if (last && last.label === label) last.items.push(model);
      else groups.push({ label, items: [model] });
    }
    return groups;
  }, [visible, expectedLabel]);

  const toggle = (model: Candidate) => {
    if (disabled) return;
    if (!multi) {
      // 单选：再点一次当前项即清空（可选用途回到「不指定」）。
      onChange(isSelected(model) ? [] : [selectionOf(model)]);
      return;
    }
    onChange(
      isSelected(model)
        ? selections.filter((item) => `${item.source}:${item.target.ref}:${item.target.model_id}` !== keysOf(model))
        : [...selections, selectionOf(model)],
    );
  };

  return (
    <div className="assign-picker">
      <div className="assign-picker-toolbar">
        <label className="assign-search">
          <Search size={15} aria-hidden="true" />
          <span className="sr-only">{multi ? '搜索可选模型' : '搜索可选模型'}</span>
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
            label="来源筛选"
            value={source}
            disabled={disabled}
            onValueChange={(value) => setSource(value as AssignSourceFilter)}
            options={SOURCE_OPTIONS}
          />
        </div>
      </div>

      {grouped.length === 0 ? (
        <p className="assign-picker-empty">
          {emptyHint || '没有匹配的模型，换个关键词或来源筛选试试。'}
        </p>
      ) : (
        <div className="assign-groups">
          {grouped.map((group) => (
            <section className="assign-group" key={group.label} aria-label={group.label}>
              <h5 className="assign-group-title">{group.label}</h5>
              <div className="assign-group-items">
                {group.items.map((model) => (
                  <CandidateButton
                    key={keysOf(model) + model.model_ref}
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
      {filtered.length > visible.length && (
        <p className="assign-picker-more">
          还有 {filtered.length - visible.length} 个结果；继续输入关键词可缩小范围。
        </p>
      )}
    </div>
  );
}
