import { beforeEach, describe, expect, it, vi } from 'vitest';
import { render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { AssignPanel } from '../pages/config/AssignPanel';
import { api } from '../api/endpoints';
import { useAuthGate } from '../auth/AuthContext';
import { confirmAction } from '../components/ui/ConfirmDialog';
import { clearQueries } from '../data/queryCore';
import type { MagpieStatus, ModelsPayload, Result } from '../api/types';

vi.mock('../auth/AuthContext', () => ({ useAuthGate: vi.fn() }));
vi.mock('../components/ui/ConfirmDialog', () => ({ confirmAction: vi.fn() }));
vi.mock('../api/endpoints', () => ({
  api: {
    configModels: vi.fn(),
    modelsAssignmentsSave: vi.fn(),
    modelsLibrarySave: vi.fn(),
    magpieStatus: vi.fn(),
    magpieCatalog: vi.fn(),
    magpieInstall: vi.fn(),
    magpieStart: vi.fn(),
    magpieStop: vi.fn(),
    magpieOpen: vi.fn(),
  },
}));

const PAYLOAD: ModelsPayload = {
  revision: '00000000000000000000000000000010',
  can_manage: true,
  assignments: { roles: { primary_chat_model: 'main', vision_model: '' }, creator_image_models: ['image'] },
  roles_meta: [
    {
      role: 'primary_chat_model',
      label: '主对话模型（Agent 编号 0）',
      required: true,
      model_type: 'chat',
      model_type_label: '对话',
    },
    {
      role: 'vision_model',
      label: '视觉 / 图像识别模型',
      required: false,
      model_type: 'vision',
      model_type_label: '视觉',
    },
    {
      role: 'creator_image_models',
      label: '创作者生图模型',
      multi: true,
      required: false,
      model_type: 'image',
      model_type_label: '生图',
    },
  ],
  role_model_types: { primary_chat_model: 'chat', vision_model: 'vision', creator_image_models: 'image' },
  model_type_labels: { chat: '对话', vision: '视觉', image: '生图' },
  library: [
    {
      model_ref: 'main',
      display_name: '日常对话',
      provider: 'Demo',
      model_name: 'chat-basic',
      model_type: 'chat',
      type_label: '对话',
      registered: true,
    },
    {
      model_ref: 'reason',
      display_name: '长上下文推理模型',
      provider: 'Reason',
      model_name: 'reason-long',
      model_type: 'chat',
      reasoning_effort_label: 'Claude 系 · max',
      registered: true,
    },
    {
      model_ref: 'vision',
      display_name: '图片理解模型',
      provider: 'Viewer',
      model_name: 'vision-1',
      model_type: 'vision',
      registered: true,
    },
    {
      model_ref: 'image',
      display_name: '绘图模型',
      provider: 'Painter',
      model_name: 'draw-1',
      model_type: 'image',
      registered: true,
    },
  ],
  roles: [
    { role: 'primary_chat_model', model_ref: 'main', registered: true },
    { role: 'creator_image_models', model_ref: 'image', registered: true },
  ],
};

const OFFLINE_MAGPIE: MagpieStatus = {
  installed: false,
  running: false,
  version: '',
  web_port: 9982,
  busy: false,
  error: '',
  mirrors: [
    { id: 'github', label: 'GitHub 直连' },
    { id: 'mirror-cn', label: '国内镜像' },
  ],
};

function ok(data: unknown): Result<never> {
  return { ok: true, status: 200, error: null, data } as unknown as Result<never>;
}

function mockStatus(status: Partial<MagpieStatus> = {}) {
  vi.mocked(api.magpieStatus).mockResolvedValue(ok({ ...OFFLINE_MAGPIE, ...status }) as never);
}

beforeEach(() => {
  vi.clearAllMocks();
  clearQueries();
  vi.mocked(useAuthGate).mockReturnValue({ canManage: true, setupRequired: false, refresh: async () => {} });
  vi.mocked(api.configModels).mockResolvedValue(ok(structuredClone(PAYLOAD)));
  vi.mocked(api.modelsAssignmentsSave).mockResolvedValue(ok({ revision: '00000000000000000000000000000011' }));
  vi.mocked(confirmAction).mockResolvedValue(true);
  mockStatus();
  vi.mocked(api.magpieCatalog).mockResolvedValue(ok({ models: [], error: '' }) as never);
});

async function ready(card = '主对话') {
  const article = await screen.findByRole('article', { name: card });
  await waitFor(() => expect(screen.getByRole('button', { name: '保存分配' })).toBeInTheDocument());
  return article;
}

describe('AssignPanel 用途分配', () => {
  it('展示供应商、模型能力与真实注册状态，并按推荐类型分组提供直接选择', async () => {
    render(<AssignPanel />);
    const card = await ready();
    expect(within(card).getAllByText('日常对话').length).toBeGreaterThan(0);
    expect(within(card).getAllByText(/Demo/).length).toBeGreaterThan(0);
    // 已保存且未改动时不显示「未保存」
    expect(within(card).getAllByText('已保存').length).toBeGreaterThan(0);

    const group = within(card).getByRole('region', { name: '推荐类型 · 对话' });
    expect(
      within(group)
        .getAllByRole('button')
        .map((option) => option.querySelector('strong')?.textContent),
    ).toEqual(['日常对话', '长上下文推理模型']);
    expect(
      within(within(card).getByRole('region', { name: '生图' })).getByRole('button', {
        name: /绘图模型/,
      }),
    ).toBeInTheDocument();
  });

  it('点选后显示未保存、保存草稿并用返回的模型视图回填', async () => {
    const user = userEvent.setup();
    const assignments = { roles: { primary_chat_model: 'reason', vision_model: '' }, creator_image_models: ['image'] };
    vi.mocked(api.modelsAssignmentsSave).mockResolvedValue(
      ok({ revision: '00000000000000000000000000000011', models: { ...PAYLOAD, assignments } }) as never,
    );
    render(<AssignPanel />);
    const card = await ready();
    await user.click(within(card).getByRole('button', { name: /长上下文推理模型/ }));
    expect(within(card).getByText('未保存')).toBeInTheDocument();
    expect(within(card).getByText('已保存：')).toBeInTheDocument();
    expect(within(card).getByText('Claude 系 · max')).toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: '保存分配' }));
    await waitFor(() =>
      expect(api.modelsAssignmentsSave).toHaveBeenCalledWith({
        revision: '00000000000000000000000000000010',
        assignments: {
          primary_chat_model: 'reason',
          vision_model: '',
          creator_image_models: ['image'],
        },
      }),
    );
    expect(await screen.findByText('已保存，待重载')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: '保存分配' })).toBeDisabled();
  });

  it('保留缺失引用，先修正单选及缺失多选后才能保存', async () => {
    vi.mocked(api.configModels).mockResolvedValue(
      ok({
        ...PAYLOAD,
        assignments: {
          roles: { primary_chat_model: 'deleted', vision_model: '' },
          creator_image_models: ['image', 'old-image'],
        },
      }) as never,
    );
    render(<AssignPanel />);
    const card = await ready();
    expect(within(card).getByText(/模型库中不存在：deleted/)).toBeInTheDocument();
    expect(screen.getByRole('button', { name: '保存分配' })).toBeDisabled();
  });

  it.each(['session', 'payload'] as const)('遵守 %s 只读状态，候选与保存均禁用', async (source) => {
    if (source === 'session')
      vi.mocked(useAuthGate).mockReturnValue({ canManage: false, setupRequired: false, refresh: async () => {} });
    else vi.mocked(api.configModels).mockResolvedValue(ok({ ...PAYLOAD, can_manage: false }) as never);
    render(<AssignPanel />);
    await screen.findByText('当前会话只读');
    for (const control of screen.getAllByRole('button', { name: /日常对话|长上下文|绘图模型|图片理解/ }))
      expect(control).toBeDisabled();
    expect(screen.getByRole('button', { name: '保存分配' })).toBeDisabled();
    expect(api.modelsAssignmentsSave).not.toHaveBeenCalled();
  });

  it('空模型库保留用途与缺口说明，不允许提交必需用途的空选择', async () => {
    vi.mocked(api.configModels).mockResolvedValue(
      ok({
        ...PAYLOAD,
        library: [],
        assignments: { roles: { primary_chat_model: '', vision_model: '' }, creator_image_models: [] },
      }) as never,
    );
    render(<AssignPanel />);
    expect(await screen.findByText('还没有可分配的模型')).toBeInTheDocument();
    const card = await ready();
    expect(within(card).getByText('此用途必须指定模型')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: '保存分配' })).toBeDisabled();
  });

  it('冲突后保留草稿；确认重新读取后才替换', async () => {
    const user = userEvent.setup();
    vi.mocked(api.modelsAssignmentsSave).mockResolvedValue({
      ok: false,
      status: 409,
      error: 'revision changed',
      data: null,
    } as never);
    render(<AssignPanel />);
    const card = await ready();
    await user.click(within(card).getByRole('button', { name: /长上下文推理模型/ }));
    await user.click(screen.getByRole('button', { name: '保存分配' }));
    expect(await screen.findByText(/当前分配草稿已保留/)).toBeInTheDocument();
    expect(within(card).getAllByText('长上下文推理模型').length).toBeGreaterThan(0);
    vi.mocked(confirmAction).mockResolvedValueOnce(false);
    await user.click(screen.getByRole('button', { name: '重新读取' }));
    expect(within(card).getAllByText('长上下文推理模型').length).toBeGreaterThan(0);
    await user.click(screen.getByRole('button', { name: '重新读取' }));
    await waitFor(() => expect(within(card).getAllByText('日常对话').length).toBeGreaterThan(0));
  });

  it('把 Magpie 网关模型保存为 OpenAI 兼容条目，再按引用名提交分配', async () => {
    const user = userEvent.setup();
    mockStatus({ installed: true, running: true, version: '0.9.1' });
    vi.mocked(api.magpieCatalog).mockResolvedValue(
      ok({ models: [{ id: 'gpt-4o-mini', name: '网关小模型', provider: 'magpie' }], error: '' }) as never,
    );
    vi.mocked(api.modelsLibrarySave).mockResolvedValue(
      ok({ revision: '00000000000000000000000000000012', models: PAYLOAD }) as never,
    );
    render(<AssignPanel />);
    const card = await ready();

    await user.click(within(card).getByRole('button', { name: /网关小模型/ }));
    expect(within(card).getByText('Magpie 网关')).toBeInTheDocument();
    expect(screen.getByText(/保存时会新建 1 个 Magpie 模型条目/)).toBeInTheDocument();

    await user.click(screen.getByRole('button', { name: '保存分配' }));
    await waitFor(() =>
      expect(api.modelsLibrarySave).toHaveBeenCalledWith(
        expect.objectContaining({
          action: 'upsert',
          revision: '00000000000000000000000000000010',
          entry: expect.objectContaining({
            model_name: 'gpt-4o-mini',
            provider: 'magpie',
            model_type: 'chat',
          }),
        }),
      ),
    );
    await waitFor(() =>
      expect(api.modelsAssignmentsSave).toHaveBeenCalledWith(
        expect.objectContaining({
          revision: '00000000000000000000000000000012',
          assignments: expect.objectContaining({ primary_chat_model: 'gpt-4o-mini' }),
        }),
      ),
    );
  });

  it('来源筛选与搜索只保留匹配候选', async () => {
    const user = userEvent.setup();
    mockStatus({ installed: true, running: true, version: '0.9.1' });
    vi.mocked(api.magpieCatalog).mockResolvedValue(
      ok({ models: [{ id: 'qwen-local', name: '本地千问', provider: 'magpie' }], error: '' }) as never,
    );
    render(<AssignPanel />);
    const card = await ready();
    await waitFor(() => expect(within(card).getAllByRole('button', { name: /本地千问/ }).length).toBeGreaterThan(0));
    const search = within(card).getByRole('searchbox', { name: '搜索可选模型' });
    await user.type(search, '本地');
    expect(within(card).getAllByRole('button', { name: /本地千问/ }).length).toBeGreaterThan(0);
    expect(within(card).queryByRole('region', { name: '推荐类型 · 对话' })).not.toBeInTheDocument();
  });
});
