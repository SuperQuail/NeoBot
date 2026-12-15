// 对 Magpie 托管条目无意义的字段（use_system_proxy / balance_query_hint / 计费区）
// 在模型库里编辑 Magpie 条目时隐藏；原生供应商条目照常展示（它们是 Clash / 余额查询的真开关）。
//
// 后端给 entry_schema 的字段打了 magpie_hidden / magpie_note 标记（模型库面板没有实例值，
// 只能在前端按草稿的 provider 过滤），pricing 对 Magpie 条目补「仅本地估算，网关另有账」。
import { describe, expect, it, beforeEach, vi } from 'vitest';
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { ModelsPanel } from '../pages/config/ModelsPanel';
import { api } from '../api/endpoints';
import type { ModelsPayload } from '../api/types';

vi.mock('../notifications/infoBar', () => ({ infoBar: vi.fn(), notify: vi.fn() }));

vi.mock('../api/endpoints', () => ({
  api: {
    configModels: vi.fn(),
    modelsLibrarySave: vi.fn(),
    modelsAssignmentsSave: vi.fn(),
    modelsTest: vi.fn(),
    modelsProviderModels: vi.fn(),
    configBilling: vi.fn(),
    configBillingReload: vi.fn(),
    configBillingPreview: vi.fn(),
  },
}));

const SCHEMA = [
  {
    name: 'provider',
    path: ['provider'],
    kind: 'scalar',
    type: 'str',
    description: '模型供应商（字段说明）',
    value: '',
  },
  {
    name: 'model_name',
    path: ['model_name'],
    kind: 'scalar',
    type: 'str',
    value: '',
  },
  {
    name: 'use_system_proxy',
    path: ['use_system_proxy'],
    kind: 'scalar',
    type: 'bool',
    description: '系统代理说明文本',
    default: false,
    magpie_hidden: true,
    value: false,
  },
  {
    name: 'balance_query_hint',
    path: ['balance_query_hint'],
    kind: 'scalar',
    type: 'str',
    description: '余额查询提示文本',
    magpie_hidden: true,
    value: '',
  },
  {
    name: 'pricing',
    path: ['pricing'],
    kind: 'group',
    description: '价格说明文本',
    magpie_note: '仅本地估算，网关另有账',
    fields: [
      {
        name: 'input_price_per_mtokens',
        path: ['pricing', 'input_price_per_mtokens'],
        kind: 'scalar',
        type: 'float',
        value: 0,
      },
    ],
  },
];

function viewFor(provider: string): ModelsPayload {
  return {
    library: [
      {
        model_ref: 'm1',
        display_name: '模型一',
        provider,
        model_name: 'deepseek-flash',
        model_type: 'chat',
        type_label: '对话',
        entry: { model_ref: 'm1', provider, model_name: 'deepseek-flash', model_type: 'chat' },
      },
    ],
    entry_schema: SCHEMA as never,
    provider_options: ['DeepSeek', 'magpie'],
    model_type_labels: { chat: '对话' },
    revision: '00000000000000000000000000000001',
  } as ModelsPayload;
}

async function openEditor(provider: string) {
  vi.mocked(api.configModels).mockResolvedValue({
    ok: true,
    data: viewFor(provider),
    error: null,
    status: 200,
  });
  const rendered = render(<ModelsPanel />);
  const editButton = await screen.findByRole('button', { name: '编辑' });
  fireEvent.click(editButton);
  await waitFor(() => expect(screen.getByText(/模型供应商（字段说明）/)).toBeInTheDocument());
  return rendered;
}

beforeEach(() => {
  vi.clearAllMocks();
  vi.mocked(api.modelsProviderModels).mockResolvedValue({
    ok: true,
    data: { ok: true, models: [] },
    error: null,
    status: 200,
  });
  vi.mocked(api.configBilling).mockResolvedValue({
    ok: true,
    data: { scripts: [], bindings: [], enabled: true } as never,
    error: null,
    status: 200,
  });
});

describe('模型库：Magpie 条目的字段收敛', () => {
  it('原生供应商条目：代理开关、余额提示、计费区都照常展示', async () => {
    await openEditor('DeepSeek');
    expect(screen.getByText('系统代理说明文本')).toBeInTheDocument();
    expect(screen.getByText('余额查询提示文本')).toBeInTheDocument();
    // 价格区可以点开，且没有「仅本地估算」的标注
    fireEvent.click(screen.getByText('pricing'));
    expect(screen.getByText('价格说明文本')).toBeInTheDocument();
    expect(screen.queryByText(/仅本地估算，网关另有账/)).not.toBeInTheDocument();
    // 计费区（会用计价脚本清单）照常加载
    expect(api.configBilling).toHaveBeenCalled();
  });

  it('Magpie 条目：隐藏无意义字段、隐藏计费区，并标注价格为本地估算', async () => {
    await openEditor('magpie');
    expect(screen.queryByText('系统代理说明文本')).not.toBeInTheDocument();
    expect(screen.queryByText('余额查询提示文本')).not.toBeInTheDocument();
    // 计费区整块隐藏：连脚本清单都不去拉
    expect(api.configBilling).not.toHaveBeenCalled();
    fireEvent.click(screen.getByText('pricing'));
    expect(screen.getByText(/仅本地估算，网关另有账/)).toBeInTheDocument();
  });
});
