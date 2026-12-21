import { beforeEach, describe, expect, it, vi } from 'vitest';
import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { AssignPanel } from '../pages/config/AssignPanel';
import { api } from '../api/endpoints';
import { useAuthGate } from '../auth/AuthContext';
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
    magpieCheckUpdate: vi.fn(),
    magpieInstall: vi.fn(),
    magpieUpgrade: vi.fn(),
    magpieCancel: vi.fn(),
    magpieStart: vi.fn(),
    magpieStop: vi.fn(),
    magpieOpen: vi.fn(),
  },
}));

const STATUS: MagpieStatus = {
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

const PAYLOAD: ModelsPayload = {
  revision: 'rev-1',
  can_manage: true,
  assignments: { roles: { primary_chat_model: 'main', vision_model: '' }, creator_image_models: [] },
  roles_meta: [
    { role: 'primary_chat_model', label: '主对话', required: true, model_type: 'chat', model_type_label: '对话' },
  ],
  role_model_types: { primary_chat_model: 'chat' },
  library: [
    { model_ref: 'main', display_name: '日常对话', provider: 'Demo', model_name: 'chat-basic', model_type: 'chat' },
  ],
};

const ok = (data: unknown): Result<never> => ({ ok: true, status: 200, error: null, data }) as never;

async function openGateway() {
  render(<AssignPanel />);
  const toggle = await screen.findByRole('button', { name: /^Magpie/ });
  await userEvent.setup().click(toggle);
  return screen.findByRole('region', { name: 'Magpie 本地网关' });
}

beforeEach(() => {
  vi.clearAllMocks();
  clearQueries();
  vi.mocked(useAuthGate).mockReturnValue({ canManage: true, setupRequired: false, refresh: async () => {} });
  vi.mocked(api.configModels).mockResolvedValue(ok(structuredClone(PAYLOAD)));
  vi.mocked(api.magpieStatus).mockResolvedValue(ok({ ...STATUS }));
  vi.mocked(api.magpieCatalog).mockResolvedValue(ok({ models: [], error: '' }));
  vi.mocked(api.magpieCheckUpdate).mockResolvedValue(
    ok({ current: '0.9.1', latest: '0.9.1', update_available: false }),
  );
});

describe('Magpie 网关面板', () => {
  it('未安装时展示自动/指定镜像，下载后轮询到 busy=false 才报告完成', async () => {
    const user = userEvent.setup();
    let resolveStatus!: (value: Result<MagpieStatus>) => void;
    vi.mocked(api.magpieStatus)
      .mockResolvedValueOnce(ok({ ...STATUS }))
      .mockImplementationOnce(
        () =>
          new Promise((resolve) => {
            resolveStatus = resolve;
          }),
      );
    vi.mocked(api.magpieInstall).mockResolvedValue(ok({ ...STATUS, busy: true }));

    const panel = await openGateway();
    expect(panel).toBeInTheDocument();
    expect(await screen.findByText('自动选择可用镜像')).toBeInTheDocument();
    expect(screen.getByText('9982')).toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: '下载并安装' }));
    await waitFor(() => expect(api.magpieInstall).toHaveBeenCalledWith('auto'));
    expect(await screen.findByText(/正在后台下载并校验/)).toBeInTheDocument();
    await waitFor(() => expect(api.magpieStatus).toHaveBeenCalledTimes(2));
    resolveStatus(ok({ ...STATUS, installed: true, version: '0.9.1', mirrors: STATUS.mirrors }));
    expect(await screen.findByText('0.9.1')).toBeInTheDocument();
    // 安装完成 → 可启动；下载完成后按钮文案恢复为「启动」
    await waitFor(() => expect(screen.getByRole('button', { name: '启动' })).toBeEnabled());
    expect(screen.queryByRole('button', { name: '下载并安装' })).not.toBeInTheDocument();
  });

  it('下载中展示进度条、字节数、速度与镜像次序', async () => {
    vi.mocked(api.magpieStatus).mockResolvedValue(
      ok({
        ...STATUS,
        busy: true,
        download: {
          phase: 'downloading',
          mirror: 'ghfast',
          mirror_label: 'ghfast.top',
          attempt: 1,
          attempts: 3,
          downloaded: 50 * 1024 * 1024,
          total: 100 * 1024 * 1024,
          percent: 50,
          speed_bps: 2 * 1024 * 1024,
        },
      }),
    );

    await openGateway();

    const bar = await screen.findByRole('progressbar', { name: 'Magpie 下载进度' });
    expect(bar).toHaveAttribute('aria-valuenow', '50');
    expect(screen.getByText(/正在从 ghfast\.top 下载（镜像 1\/3）/)).toBeInTheDocument();
    expect(screen.getByText('50.0%')).toBeInTheDocument();
    expect(screen.getByText('50.0 MB / 100 MB')).toBeInTheDocument();
    expect(screen.getByText('2.0 MB/s')).toBeInTheDocument();
  });

  it('下载完成校验阶段展示校验态与 100% 进度', async () => {
    vi.mocked(api.magpieStatus).mockResolvedValue(
      ok({
        ...STATUS,
        busy: true,
        download: {
          phase: 'verifying',
          mirror: 'ghproxy',
          mirror_label: 'gh-proxy.com',
          attempt: 2,
          attempts: 3,
          downloaded: 1024,
          total: 1024,
          percent: 100,
          speed_bps: 0,
        },
      }),
    );

    await openGateway();

    const bar = await screen.findByRole('progressbar', { name: 'Magpie 下载进度' });
    expect(bar).toHaveAttribute('aria-valuenow', '100');
    expect(screen.getByText('下载完成，正在校验 SHA-256…')).toBeInTheDocument();
    expect(screen.getByText('100.0%')).toBeInTheDocument();
    expect(screen.getByText('1.0 KB / 1.0 KB')).toBeInTheDocument();
  });

  it('下载中可点击取消下载并调用取消接口', async () => {
    const user = userEvent.setup();
    vi.mocked(api.magpieStatus).mockResolvedValue(
      ok({
        ...STATUS,
        busy: true,
        download: {
          phase: 'downloading',
          mirror: 'ghfast',
          mirror_label: 'ghfast.top',
          attempt: 1,
          attempts: 1,
          downloaded: 1,
          total: 2,
          percent: 50,
          speed_bps: 1024,
        },
      }),
    );
    vi.mocked(api.magpieCancel).mockResolvedValue(ok({ ...STATUS, busy: false }));

    await openGateway();
    const cancel = await screen.findByRole('button', { name: '取消下载' });
    expect(cancel).toBeEnabled();
    await user.click(cancel);

    await waitFor(() => expect(api.magpieCancel).toHaveBeenCalledTimes(1));
  });

  it('下载失败时原位展示后端返回的错误', async () => {
    const user = userEvent.setup();
    vi.mocked(api.magpieInstall).mockResolvedValue(ok({ ...STATUS, error: '下载或校验失败，请更换镜像后重试' }));
    await openGateway();
    await user.click(await screen.findByRole('button', { name: '下载并安装' }));
    expect(await screen.findByText('下载或校验失败，请更换镜像后重试')).toBeInTheDocument();
  });

  it('启动后在独立窗口打开，登录错误原位展示且不写入地址', async () => {
    const user = userEvent.setup();
    const popup = { opener: window, document, close: vi.fn(), location: { replace: vi.fn() } };
    const open = vi.spyOn(window, 'open').mockReturnValue(popup as unknown as Window);
    vi.mocked(api.magpieStatus).mockResolvedValue(
      ok({ ...STATUS, installed: true, running: true, version: '0.9.1' }),
    );
    vi.mocked(api.magpieOpen).mockResolvedValue({ ok: false, status: 403, data: null, error: '远程管理已关闭' } as never);

    await openGateway();
    await user.click(await screen.findByRole('button', { name: /打开独立页面（9982）/ }));
    expect(await screen.findByText('远程管理已关闭')).toBeInTheDocument();
    expect(open).toHaveBeenCalledWith('about:blank', '_blank');
    expect(popup.opener).toBeNull();
    expect(popup.close).toHaveBeenCalledOnce();
    expect(popup.location.replace).not.toHaveBeenCalled();
    open.mockRestore();
  });

  it('在预开的窗口中进入同源 Magpie 代理页', async () => {
    const user = userEvent.setup();
    const popup = {
      opener: window,
      document: document.implementation.createHTMLDocument(''),
      close: vi.fn(),
      location: { replace: vi.fn() },
    };
    const open = vi.spyOn(window, 'open').mockReturnValue(popup as unknown as Window);
    vi.mocked(api.magpieStatus).mockResolvedValue(
      ok({ ...STATUS, installed: true, running: true, version: '0.9.1' }),
    );
    vi.mocked(api.magpieOpen).mockResolvedValue(ok({ url: '/magpie/' }));
    try {
      await openGateway();
      await user.click(await screen.findByRole('button', { name: /打开独立页面（9982）/ }));
      await waitFor(() =>
        expect(popup.location.replace).toHaveBeenCalledWith(
          new URL('/magpie/', window.location.href).href,
        ),
      );
      expect(popup.opener).toBeNull();
      expect(popup.close).not.toHaveBeenCalled();
    } finally {
      open.mockRestore();
    }
  });

  it('已安装时可检查更新并在停止状态下升级到最新版本', async () => {
    const user = userEvent.setup();
    vi.mocked(api.magpieStatus).mockResolvedValue(
      ok({ ...STATUS, installed: true, version: '0.9.1' }),
    );
    vi.mocked(api.magpieCheckUpdate).mockResolvedValue(
      ok({ current: '0.9.1', latest: '0.10.0', update_available: true }),
    );
    vi.mocked(api.magpieUpgrade).mockResolvedValue(
      ok({ ...STATUS, installed: true, version: '0.9.1', busy: true }),
    );

    await openGateway();

    expect(await screen.findByText('可升级到 0.10.0')).toBeInTheDocument();
    await waitFor(() => expect(api.magpieCheckUpdate).toHaveBeenCalled());
    const upgrade = await screen.findByRole('button', { name: /升级到 0\.10\.0/ });
    expect(upgrade).toBeEnabled();
    vi.mocked(api.magpieStatus).mockResolvedValue(
      ok({ ...STATUS, installed: true, version: '0.9.1', busy: true }),
    );
    await user.click(upgrade);

    await waitFor(() => expect(api.magpieUpgrade).toHaveBeenCalledWith('auto'));
    expect(await screen.findByText(/正在后台下载并校验 Magpie 新版本/)).toBeInTheDocument();
  });

  it('只读会话禁用下载与启停入口', async () => {
    vi.mocked(useAuthGate).mockReturnValue({ canManage: false, setupRequired: false, refresh: async () => {} });
    await openGateway();
    expect((await screen.findAllByText('当前会话只读')).length).toBeGreaterThan(0);
    await waitFor(() => expect(screen.getByRole('button', { name: '下载并安装' })).toBeDisabled());
    expect(screen.getByRole('button', { name: '启动' })).toBeDisabled();
    expect(screen.getByRole('button', { name: /打开独立页面/ })).toBeDisabled();
  });

  it('状态读取失败时保留重试入口', async () => {
    const user = userEvent.setup();
    vi.mocked(api.magpieStatus).mockResolvedValue({
      ok: false,
      status: 502,
      data: null,
      error: 'Magpie 操作失败，请检查进程状态与端口占用',
    } as never);
    await openGateway();
    expect(await screen.findByText('读取 Magpie 状态失败')).toBeInTheDocument();
    vi.mocked(api.magpieStatus).mockResolvedValue(ok({ ...STATUS }));
    await user.click(screen.getByRole('button', { name: '重试读取' }));
    await waitFor(() => expect(screen.queryByText('读取 Magpie 状态失败')).not.toBeInTheDocument());
  });
});
