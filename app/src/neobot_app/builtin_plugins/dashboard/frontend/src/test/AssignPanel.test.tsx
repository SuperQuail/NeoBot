import { beforeEach, describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen, waitFor, within } from '@testing-library/react';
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
    configReload: vi.fn(),
    modelsAssignmentsSave: vi.fn(),
    modelsLibrarySave: vi.fn(),
    magpieStatus: vi.fn(),
    magpieCatalog: vi.fn(),
    magpieCheckUpdate: vi.fn(),
    magpieInstall: vi.fn(),
    magpieUpgrade: vi.fn(),
    magpieCancel: vi.fn(),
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
      role: 'agent_model_1',
      label: 'Agent 模型编号 1',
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
      role: 'tts_model',
      label: '语音（TTS）模型',
      required: false,
      model_type: 'tts',
      model_type_label: '语音',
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
  role_model_types: {
    primary_chat_model: 'chat',
    agent_model_1: 'chat',
    vision_model: 'vision',
    tts_model: 'tts',
    creator_image_models: 'image',
  },
  model_type_labels: { chat: '对话', vision: '视觉', image: '生图', tts: '语音' },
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
      model_ref: 'voice',
      display_name: '本地配音模型',
      provider: 'Voice',
      model_name: 'voice-1',
      model_type: 'tts',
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

const GATEWAY_CATALOG = {
  error: '',
  models: [
    { id: 'gpt-4o-mini', name: '网关小模型', provider: 'openai' },
    { id: 'qwen-plus', name: '千问升级版', provider: 'dashscope' },
    { id: 'group/fast', name: 'group/fast', provider: 'magpie' },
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
    vi.mocked(api.configReload).mockResolvedValue(ok({}));
  vi.mocked(confirmAction).mockResolvedValue(true);
  mockStatus();
  vi.mocked(api.magpieCatalog).mockResolvedValue(ok({ models: [], error: '' }) as never);
  vi.mocked(api.magpieCheckUpdate).mockResolvedValue(
    ok({ current: '', latest: '', update_available: false }) as never,
  );
});

/** 左侧用途列表里的某个用途，以及它当前是否已展开在右侧详情。 */
function roleButton(title: string) {
  return screen.getByRole('button', { name: `${title}使用的模型` });
}

async function ready(title = '主对话') {
  await waitFor(() => expect(roleButton(title)).toBeInTheDocument());
  expect(screen.getByRole('button', { name: '保存分配' })).toBeInTheDocument();
  return roleButton(title);
}

/** 右侧候选面板：按当前用途标题定位容器。 */
function detail(title = '主对话') {
  return screen.getByRole('group', { name: `${title}的当前分配` }).closest('.assignment-detail') as HTMLElement;
}

describe('AssignPanel 用途分配', () => {
  it('左侧列出用途与当前模型，右侧默认展示第一个用途的候选并按来源分组', async () => {
    render(<AssignPanel />);
    await ready();

    // 左侧用途列表：主对话 / Agent 1 / 视觉 / TTS / 生图
    const list = screen.getByRole('list', { name: '用途' });
    expect(within(list).getAllByRole('button').map((item) => item.getAttribute('aria-label'))).toEqual([
      '主对话使用的模型',
      'Agent 1使用的模型',
      '视觉使用的模型',
      'TTS使用的模型',
      '生图使用的模型',
    ]);
    // 已保存且未改动
    expect(within(roleButton('主对话')).getByText('已保存')).toBeInTheDocument();
    expect(roleButton('主对话')).toHaveTextContent('日常对话');
    // 必需但未指定的用途在列表里给出缺口说明
    expect(within(roleButton('Agent 1')).getByText('待配置')).toBeInTheDocument();

    // 右侧候选：来源分组，原生模型库在前
    const pane = detail();
    expect(within(pane).getByRole('heading', { name: '主对话' })).toBeInTheDocument();
    const native = within(pane).getByRole('region', { name: '原生模型库' });
    const nativeNames = within(native)
      .getAllByRole('button')
      .map((option) => option.querySelector('strong')?.textContent);
    expect(nativeNames).toHaveLength(3);
    expect(nativeNames).toEqual(
      expect.arrayContaining(['日常对话', '长上下文推理模型', '图片理解模型']),
    );
    // TTS 与生图各成一组，不再混在原生模型库里
    expect(within(pane).getByRole('region', { name: '原生语音（TTS）' })).toBeInTheDocument();
    expect(within(pane).getByRole('region', { name: '原生生图' })).toBeInTheDocument();
    expect(within(native).getByRole('button', { name: /日常对话/ })).toHaveAttribute('aria-pressed', 'true');
    // 当前分配条展示来源与已注册状态
    const current = within(pane).getByRole('group', { name: '主对话的当前分配' });
    expect(within(current).getAllByText('原生模型库').length).toBeGreaterThan(0);
    expect(within(pane).getByText('运行时已注册')).toBeInTheDocument();
  });

  it('切换用途后右侧换成该用途的候选，生图用途按可多选呈现', async () => {
    const user = userEvent.setup();
    render(<AssignPanel />);
    await ready();

    await user.click(roleButton('视觉'));
    expect(roleButton('视觉')).toHaveAttribute('aria-expanded', 'true');
    expect(within(detail('视觉')).getByRole('heading', { name: '视觉' })).toBeInTheDocument();
    expect(within(detail('视觉')).getByRole('button', { name: /图片理解模型/ })).toBeInTheDocument();

    await user.click(roleButton('生图'));
    const image = detail('生图');
    expect(
      within(within(image).getByRole('region', { name: '原生生图' })).getByRole('button', {
        name: /绘图模型/,
      }),
    ).toHaveAttribute(
      'aria-pressed',
      'true',
    );
    expect(within(image).getByText(/可多选，已选 1 个/)).toBeInTheDocument();
  });

  it('点选后显示未保存、保存草稿并用返回的模型视图回填', async () => {
    const user = userEvent.setup();
    const assignments = {
      roles: { primary_chat_model: 'reason', vision_model: '' },
      creator_image_models: ['image'],
    };
    vi.mocked(api.modelsAssignmentsSave).mockResolvedValue(
      ok({ revision: '00000000000000000000000000000011', models: { ...PAYLOAD, assignments } }) as never,
    );
    render(<AssignPanel />);
    await ready();

    await user.click(within(detail()).getByRole('button', { name: /长上下文推理模型/ }));
    expect(within(roleButton('主对话')).getByText('未保存')).toBeInTheDocument();
    expect(roleButton('主对话')).toHaveTextContent('长上下文推理模型');
    expect(within(detail()).getByText('Claude 系 · max')).toBeInTheDocument();
    expect(screen.getByText('1 项分配待保存')).toBeInTheDocument();

    await user.click(screen.getByRole('button', { name: '保存分配' }));
    await waitFor(() =>
      expect(api.modelsAssignmentsSave).toHaveBeenCalledWith({
        revision: '00000000000000000000000000000010',
        reload: true,
        assignments: {
          primary_chat_model: 'reason',
          agent_model_1: '',
          vision_model: '',
          tts_model: '',
          creator_image_models: ['image'],
        },
      }),
    );
    expect(await screen.findByText('已保存并重载')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: '保存分配' })).toBeDisabled();
  });

  it('多选用途点选即加入、再点取消，并提交全部引用', async () => {
    const user = userEvent.setup();
    render(<AssignPanel />);
    await ready();
    await user.click(roleButton('生图'));

    const pane = detail('生图');
    await user.click(
      within(within(pane).getByRole('region', { name: '原生生图' })).getByRole('button', {
        name: /绘图模型/,
      }),
    );
    expect(
      within(within(pane).getByRole('region', { name: '原生生图' })).getByRole('button', {
        name: /绘图模型/,
      }),
    ).toHaveAttribute(
      'aria-pressed',
      'false',
    );
    expect(within(pane).getByText(/已选 0 个/)).toBeInTheDocument();
    expect(screen.getByRole('button', { name: '保存分配' })).toBeEnabled();
    await user.click(screen.getByRole('button', { name: '保存分配' }));
    await waitFor(() =>
      expect(api.modelsAssignmentsSave).toHaveBeenCalledWith(
        expect.objectContaining({ assignments: expect.objectContaining({ creator_image_models: [] }) }),
      ),
    );
  });

  it('保留缺失引用，提示并禁止保存，直到换成现有模型', async () => {
    const user = userEvent.setup();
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
    await ready();

    expect(roleButton('主对话')).toHaveAccessibleDescription(/模型库中不存在：deleted/);
    expect(roleButton('主对话')).toHaveTextContent('引用缺失');
    expect(within(detail()).getAllByText(/模型库中不存在：deleted/).length).toBeGreaterThan(0);
    expect(screen.getByRole('button', { name: '保存分配' })).toBeDisabled();

    await user.click(within(detail()).getByRole('button', { name: /日常对话/ }));
    expect(roleButton('主对话')).not.toHaveTextContent('引用缺失');
    // 生图列表里仍有缺失引用：任何缺失都会阻止保存。
    expect(screen.getByRole('button', { name: '保存分配' })).toBeDisabled();

    await user.click(roleButton('生图'));
    expect(screen.getByRole('button', { name: '保存分配' })).toBeDisabled();
    await user.click(within(detail('生图')).getByRole('button', { name: '移除 old-image' }));
    expect(screen.getByRole('button', { name: '保存分配' })).toBeEnabled();
  });

  it.each(['session', 'payload'] as const)('遵守 %s 只读状态，候选与保存均禁用', async (source) => {
    if (source === 'session')
      vi.mocked(useAuthGate).mockReturnValue({ canManage: false, setupRequired: false, refresh: async () => {} });
    else vi.mocked(api.configModels).mockResolvedValue(ok({ ...PAYLOAD, can_manage: false }) as never);
    render(<AssignPanel />);
    await screen.findByText('当前会话只读');
    await waitFor(() => expect(roleButton('主对话')).toBeDisabled());
    expect(roleButton('视觉')).toBeDisabled();
    for (const control of within(detail()).getAllByRole('button', { name: /日常对话|长上下文|绘图|图片理解/ }))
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
    await ready();
    expect(within(detail()).getByText('此用途必须指定模型。')).toBeInTheDocument();
    expect(within(detail()).getByText(/模型库为空/)).toBeInTheDocument();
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
    await ready();
    const nativePane = within(detail()).getByRole('region', { name: '原生模型库' });
    await user.click(within(nativePane).getByRole('button', { name: /长上下文推理模型/ }));
    await user.click(screen.getByRole('button', { name: '保存分配' }));
    expect(await screen.findByText(/当前分配草稿已保留/)).toBeInTheDocument();
    expect(roleButton('主对话')).toHaveTextContent('长上下文推理模型');
    expect(within(nativePane).getByRole('button', { name: /长上下文推理模型/ })).toHaveAttribute(
      'aria-pressed',
      'true',
    );

    vi.mocked(confirmAction).mockResolvedValueOnce(false);
    await user.click(screen.getByRole('button', { name: '重新读取' }));
    expect(roleButton('主对话')).toHaveTextContent('长上下文推理模型');
    await user.click(screen.getByRole('button', { name: '重新读取' }));
    await waitFor(() => expect(roleButton('主对话')).toHaveTextContent('日常对话'));
  });

  it('把 Magpie 供应商模型保存为 OpenAI 兼容条目，再按引用名提交分配', async () => {
    const user = userEvent.setup();
    mockStatus({ installed: true, running: true, version: '0.9.1' });
    vi.mocked(api.magpieCatalog).mockResolvedValue(ok(GATEWAY_CATALOG) as never);
    vi.mocked(api.modelsLibrarySave).mockResolvedValue(
      ok({ revision: '00000000000000000000000000000012', models: PAYLOAD }) as never,
    );
    render(<AssignPanel />);
    await ready();

    const pane = detail();
    await waitFor(() =>
      expect(within(pane).getByRole('region', { name: 'openai' })).toBeInTheDocument(),
    );
    // Magpie 模型显示为「供应商 · 模型名」，路由组显示组名
    expect(within(pane).getByText('openai · 网关小模型')).toBeInTheDocument();
    expect(within(pane).getByText('dashscope · 千问升级版')).toBeInTheDocument();
    const routes = within(pane).getByRole('region', { name: 'Magpie 路由组' });
    expect(within(routes).getByRole('button', { name: /group\/fast/ })).toBeInTheDocument();

    await user.click(within(pane).getByRole('button', { name: /openai · 网关小模型/ }));
    expect(within(pane).getAllByText('Magpie 网关').length).toBeGreaterThan(0);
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
    // 派生的模型库条目只带真实存在的字段，不再引用已废弃的参数描述
    const saved = vi.mocked(api.modelsLibrarySave).mock.calls[0][0] as unknown as {
      entry: Record<string, unknown>;
    };
    expect(Object.keys(saved.entry).sort()).toEqual(
      ['display_name', 'model_name', 'model_ref', 'model_type', 'provider'].sort(),
    );
  });

  it('原生 TTS 与生图模型单独成组，来源过滤只保留 Magpie 或原生模型', async () => {
    const user = userEvent.setup();
    mockStatus({ installed: true, running: true, version: '0.9.1' });
    vi.mocked(api.magpieCatalog).mockResolvedValue(ok(GATEWAY_CATALOG) as never);
    render(<AssignPanel />);
    await ready();

    const pane = detail();
    await waitFor(() =>
      expect(within(pane).getByRole('region', { name: '原生语音（TTS）' })).toHaveClass('assign-group'),
    );
    expect(within(pane).getByRole('region', { name: '原生生图' })).toBeInTheDocument();
    expect(
      within(within(pane).getByRole('region', { name: '原生语音（TTS）' })).getByRole('button', {
        name: /本地配音模型/,
      }),
    ).toBeInTheDocument();

    const filter = within(pane).getByRole('combobox', { name: '主对话的来源筛选' });
    fireEvent.keyDown(filter, { key: 'ArrowDown' });
    const magpieOption = await screen.findByRole('option', { name: 'Magpie 网关' });
    await user.click(magpieOption);
    await waitFor(() => expect(within(pane).queryAllByText('本地配音模型')).toHaveLength(0));
    expect(within(pane).getByText('openai · 网关小模型')).toBeInTheDocument();
    expect(within(pane).queryAllByText('绘图模型')).toHaveLength(0);
    const sectionLabels = within(pane)
      .getAllByRole('region')
      .map((node) => node.getAttribute('aria-label') || '');
    expect(new Set(sectionLabels).size).toBe(sectionLabels.length);
    expect(sectionLabels).not.toContain('原生模型库');
  });

  it('搜索按名称、模型 id 与供应商筛选候选，不再匹配的分组整体隐藏', async () => {
    const user = userEvent.setup();
    mockStatus({ installed: true, running: true, version: '0.9.1' });
    vi.mocked(api.magpieCatalog).mockResolvedValue(ok(GATEWAY_CATALOG) as never);
    render(<AssignPanel />);
    await ready();

    const pane = detail();
    await waitFor(() =>
      expect(within(pane).getByRole('region', { name: 'openai' })).toBeInTheDocument(),
    );
    const search = within(pane).getByRole('searchbox', { name: '主对话的候选模型' });

    await user.type(search, '千问');
    await waitFor(() =>
      expect(within(pane).getByText('dashscope · 千问升级版')).toBeInTheDocument(),
    );

    // 供应商名也参与匹配
    await user.clear(search);
    await user.type(search, 'painter');
    await waitFor(() =>
      expect(within(pane).getAllByRole('button', { name: /绘图模型/ }).length).toBeGreaterThan(0),
    );

    // 模型 id 也参与匹配
    await user.clear(search);
    await user.type(search, 'reason-long');
    expect(within(pane).getAllByRole('button', { name: /长上下文推理模型/ }).length).toBeGreaterThan(0);

    await user.clear(search);
    await user.type(search, '不存在的模型');
    expect(within(pane).getAllByText('没有匹配的模型，换个关键词或来源筛选试试。').length).toBeGreaterThan(0);
  });

  it('窗口重新聚焦时立即刷新 Magpie 目录并同步新增供应商模型', async () => {
    mockStatus({ installed: true, running: true, version: '0.9.1' });
    vi.mocked(api.magpieCatalog)
      .mockResolvedValueOnce(ok({ models: [], error: '' }) as never)
      .mockResolvedValue(
        ok({
          error: '',
          models: [
            {
              id: 'deepseek/deepseek-flash',
              name: 'DeepSeek Flash',
              provider: 'deepseek',
              context_window: 65536,
            },
          ],
        }) as never,
      );
    render(<AssignPanel />);
    await ready();
    await waitFor(() => expect(api.magpieCatalog).toHaveBeenCalledTimes(1));
    expect(screen.queryByText('deepseek · DeepSeek Flash')).not.toBeInTheDocument();

    fireEvent.focus(window);

    await waitFor(() => expect(api.magpieCatalog).toHaveBeenCalledTimes(2));
    expect(await within(detail()).findByText('deepseek · DeepSeek Flash')).toBeInTheDocument();
  });

  it('一键把能匹配目录的原生模型原地转换为 Magpie 托管并保留引用名', async () => {
    const user = userEvent.setup();
    mockStatus({ installed: true, running: true, version: '0.9.1' });
    vi.mocked(api.magpieCatalog).mockResolvedValue(
      ok({
        error: '',
        models: [{ id: 'demo/chat-basic', name: 'chat-basic', provider: 'demo' }],
      }) as never,
    );
    const updated: ModelsPayload = structuredClone(PAYLOAD);
    updated.revision = '00000000000000000000000000000011';
    updated.library![0] = {
      ...updated.library![0],
      model_ref: 'demo-chat-basic',
      provider: 'magpie',
      model_name: 'demo/chat-basic',
      is_magpie: true,
      source: 'magpie',
    };
    updated.assignments = {
      roles: { primary_chat_model: 'demo-chat-basic', vision_model: '' },
      creator_image_models: ['image'],
    };
    vi.mocked(api.configModels)
      .mockResolvedValueOnce(ok(structuredClone(PAYLOAD)))
      .mockResolvedValue(ok(structuredClone(updated)));
    vi.mocked(api.modelsLibrarySave).mockResolvedValue(
      ok({ revision: updated.revision, models: updated }) as never,
    );
    render(<AssignPanel />);
    await ready();
    await user.click(screen.getByRole('button', { name: /^Magpie/ }));
    const panel = await screen.findByRole('region', { name: 'Magpie 本地网关' });
    const convert = await within(panel).findByRole('button', {
      name: '一键转为 Magpie 托管（1）',
    });
    expect(convert).toBeEnabled();
    await user.click(convert);

    await waitFor(() => expect(api.modelsLibrarySave).toHaveBeenCalledTimes(2));
    expect(api.modelsLibrarySave).toHaveBeenNthCalledWith(
      1,
      expect.objectContaining({
        action: 'upsert',
        revision: PAYLOAD.revision,
        entry: expect.objectContaining({
          model_ref: 'demo-chat-basic',
          provider: 'magpie',
          model_name: 'demo/chat-basic',
        }),
      }),
    );
    await waitFor(() =>
      expect(api.modelsAssignmentsSave).toHaveBeenCalledWith(
        expect.objectContaining({
          revision: updated.revision,
          assignments: expect.objectContaining({
            primary_chat_model: 'demo-chat-basic',
            vision_model: '',
            creator_image_models: ['image'],
          }),
        }),
      ),
    );
    await waitFor(() => expect(api.configReload).toHaveBeenCalledTimes(1));
    expect(api.modelsLibrarySave).toHaveBeenNthCalledWith(
      2,
      expect.objectContaining({
        action: 'delete',
        model_ref: 'main',
        revision: updated.revision,
      }),
    );
    await waitFor(() =>
      expect(within(panel).queryByRole('button', { name: /一键转为 Magpie 托管（1）/ })).not.toBeInTheDocument(),
    );
  });
});
