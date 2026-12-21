// pages/config/useMagpieControl.ts —— Magpie 状态轮询、下载/启停动作与安全打开
// 状态与目录都走 query 层（共享 key、页面隐藏时暂停）；写操作复用 client 的会话/CSRF 处理。
import { useCallback, useEffect, useRef, useState } from 'react';
import { api } from '../../api/endpoints';
import type { MagpieCatalog, MagpieStatus, MagpieUpdateInfo } from '../../api/types';
import { POLL, QK } from '../../data/queryKeys';
import { fetchQuery, invalidateQueries, setQueryData } from '../../data/queryCore';
import { useQuery } from '../../data/useQuery';
import { infoBar } from '../../notifications/infoBar';

export const MAGPIE_FALLBACK_PORT = 9982;

export interface MagpieControl {
  status: MagpieStatus | null;
  catalog: MagpieCatalog | null;
  /** 检查更新结果（null 表示尚未检查成功） */
  updateInfo: MagpieUpdateInfo | null;
  checkingUpdate: boolean;
  /** 最近一次检查更新失败（原位展示） */
  updateError: string;
  /** 首次读取失败（没有可用状态时展示原位错误） */
  readError: string;
  /** 已有状态但刷新失败 */
  staleError: string;
  /** 最近一次写操作失败（原位展示，含权限/远程限制） */
  actionError: string;
  action: string;
  busy: boolean;
  refresh: () => Promise<void>;
  checkUpdate: (manual?: boolean) => Promise<void>;
  install: (mirror: string) => Promise<void>;
  upgrade: (mirror: string) => Promise<void>;
  cancel: () => Promise<void>;
  start: () => Promise<void>;
  stop: () => Promise<void>;
  open: () => Promise<void>;
  retryCatalog: () => Promise<void>;
}

/**
 * Magpie 控制面。
 *
 * `enabled=false` 时仍保留已读取的状态，只暂停轮询（例如只读会话或面板不在分配页）。
 * 安装是后台下载：POST 成功只代表已开始，需要轮询状态直到 busy=false 才能报告最终结果。
 */
export function useMagpieControl(enabled = true): MagpieControl {
  const previousBusy = useRef(false);
  const mounted = useRef(true);
  useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
    };
  }, []);

  const statusQuery = useQuery<MagpieStatus>(
    QK.magpie,
    () => api.magpieStatus().then((result) => result.data),
    {
      enabled,
      // 安装/启停期间加快节奏，让「下载中 → 完成」不必等满一个周期。
      interval: previousBusy.current ? POLL.magpieBusy : POLL.magpie,
    },
  );
  const status = statusQuery.data;
  const isBusy = !!status?.busy;
  previousBusy.current = isBusy;

  const catalogQuery = useQuery<MagpieCatalog>(
    QK.magpieCatalog,
    () => api.magpieCatalog().then((result) => result.data),
    { enabled: enabled && !!status?.running, interval: POLL.magpieCatalog },
  );

  // 在 Magpie 独立页新增供应商/模型后切回面板或让窗口重新获得焦点时立即同步目录，
  // 不必等下一轮轮询；页面隐藏期间暂停额外请求。
  useEffect(() => {
    if (!enabled || !status?.running) return undefined;
    const refresh = () => {
      if (typeof document !== 'undefined' && document.visibilityState === 'hidden') return;
      void fetchQuery(QK.magpieCatalog, { force: true });
    };
    const onVisibility = () => {
      if (typeof document !== 'undefined' && document.visibilityState === 'visible') refresh();
    };
    window.addEventListener('focus', refresh);
    document.addEventListener('visibilitychange', onVisibility);
    return () => {
      window.removeEventListener('focus', refresh);
      document.removeEventListener('visibilitychange', onVisibility);
    };
  }, [enabled, status?.running]);

  const [action, setAction] = useState('');
  const [actionError, setActionError] = useState('');
  const [updateInfo, setUpdateInfo] = useState<MagpieUpdateInfo | null>(null);
  const [checkingUpdate, setCheckingUpdate] = useState(false);
  const [updateError, setUpdateError] = useState('');
  const actionLock = useRef(false);
  const checkingUpdateRef = useRef(false);
  const checkedVersionRef = useRef('');
  const lastActionRef = useRef('');

  const checkUpdate = useCallback(async (manual = false) => {
    if (checkingUpdateRef.current) return;
    checkingUpdateRef.current = true;
    setCheckingUpdate(true);
    if (manual) setUpdateError('');
    try {
      const result = await api.magpieCheckUpdate();
      if (!result.ok || !result.data) {
        if (manual) setUpdateError(result.error || '检查 Magpie 更新失败，请稍后重试');
        return;
      }
      if (mounted.current) {
        setUpdateInfo(result.data);
        setUpdateError('');
      }
    } catch (error) {
      if (manual && mounted.current) {
        setUpdateError(error instanceof Error ? error.message : '检查 Magpie 更新失败，请稍后重试');
      }
    } finally {
      checkingUpdateRef.current = false;
      if (mounted.current) setCheckingUpdate(false);
    }
  }, []);

  // 已安装版本变化时自动查一次更新（手动「检查更新」仍可随时重查；只读会话不触发）。
  useEffect(() => {
    if (!enabled) return;
    const version = status?.installed ? status.version : '';
    if (!version) {
      checkedVersionRef.current = '';
      setUpdateInfo(null);
      setUpdateError('');
      return;
    }
    if (checkedVersionRef.current === version) return;
    checkedVersionRef.current = version;
    setUpdateInfo(null);
    setUpdateError('');
    void checkUpdate(false);
  }, [enabled, status?.installed, status?.version, checkUpdate]);

  // 下载结束的瞬间同步一次状态与目录：安装/升级成功后目录与版本才会更新。
  const wasBusy = useRef(false);
  useEffect(() => {
    if (wasBusy.current && !isBusy && status) {
      if (status.running) invalidateQueries([QK.magpieCatalog]);
      if (status.installed && !status.error) {
        const upgraded = lastActionRef.current === 'upgrade';
        infoBar({ title: upgraded ? 'Magpie 升级完成，可直接启动' : 'Magpie 安装完成，可直接启动', tone: 'ok' });
        checkedVersionRef.current = '';
      }
    }
    if (!isBusy && status?.error) setActionError(status.error);
    wasBusy.current = isBusy;
  }, [isBusy, status]);

  const run = useCallback(
    async (
      name: string,
      operation: () => Promise<{ ok: boolean; data: MagpieStatus | null; error: string | null }>,
      success: (next: MagpieStatus) => string | { title: string; warn?: boolean },
      options: { waitForIdle?: boolean } = {},
    ) => {
      if (actionLock.current) return;
      actionLock.current = true;
      lastActionRef.current = name;
      setAction(name);
      setActionError('');
      try {
        const result = await operation();
        if (!result.ok || !result.data) {
          setActionError(result.error || 'Magpie 操作失败，请稍后重试');
          return;
        }
        setQueryData(QK.magpie, result.data);
        invalidateQueries([QK.magpie]);
        const final = result.data;
        // 唯一的状态轮询由 statusQuery 管理，不让启动按钮被重复轮询锁住。
        if (options.waitForIdle && final.busy) return;
        if (final.error) {
          setActionError(final.error);
          return;
        }
        const message = success(final);
        if (typeof message === 'string') infoBar({ title: message, tone: 'ok' });
        else infoBar({ title: message.title, tone: message.warn ? 'warn' : 'ok' });
      } catch (error) {
        setActionError(error instanceof Error ? error.message : 'Magpie 操作失败，请稍后重试');
      } finally {
        actionLock.current = false;
        if (mounted.current) setAction('');
      }
    },
    [],
  );

  const install = useCallback(
    (mirror: string) =>
      run(
        'install',
        () => api.magpieInstall(mirror),
        (next) =>
          next.installed
            ? { title: 'Magpie 安装完成，可直接启动', tone: 'ok' as const }
            : 'Magpie 下载已结束',
        { waitForIdle: true },
      ),
    [run],
  );

  const upgrade = useCallback(
    (mirror: string) =>
      run(
        'upgrade',
        () => api.magpieUpgrade(mirror),
        (next) =>
          next.installed
            ? { title: `Magpie 已升级到 ${next.version || '新版本'}，可直接启动`, tone: 'ok' as const }
            : 'Magpie 升级已结束',
        { waitForIdle: true },
      ),
    [run],
  );

  const cancel = useCallback(
    () => run('cancel', () => api.magpieCancel(), () => '已取消 Magpie 下载'),
    [run],
  );

  const start = useCallback(
    () => run('start', () => api.magpieStart(), () => 'Magpie 已启动'),
    [run],
  );

  const stop = useCallback(() => run('stop', () => api.magpieStop(), () => 'Magpie 已停止'), [run]);

  const open = useCallback(async () => {
    if (actionLock.current) return;
    actionLock.current = true;
    setAction('open');
    setActionError('');
    let opened: Window | null = null;
    try {
      // 在点击事件内先打开空白窗口；等服务器回包后再 open 常被浏览器拦截。
      opened = window.open('about:blank', '_blank');
      if (!opened) {
        setActionError('浏览器阻止了新窗口，请允许弹出窗口后重试');
        return;
      }
      opened.opener = null;
      const referrer = opened.document.createElement('meta');
      referrer.name = 'referrer';
      referrer.content = 'no-referrer';
      opened.document.head.append(referrer);
      const result = await api.magpieOpen();
      if (!result.ok || !result.data?.url) {
        opened.close();
        setActionError(result.error || '无法打开 Magpie 页面，请确认本机端口未被占用');
        return;
      }
      const url = new URL(result.data.url, window.location.href);
      if (
        url.origin !== window.location.origin ||
        !url.pathname.endsWith('/magpie/')
      ) {
        opened.close();
        setActionError('Magpie 管理入口不可用');
        return;
      }
      opened.location.replace(url.href);
    } catch (error) {
      opened?.close();
      setActionError(error instanceof Error ? error.message : '无法打开 Magpie 页面');
    } finally {
      actionLock.current = false;
      if (mounted.current) setAction('');
    }
  }, []);

  // 依赖 query key 而非 query 对象身份：轮询每帧都会返回新快照，避免回调与下游 memo 抖动。
  const refresh = useCallback(() => fetchQuery(QK.magpie, { force: true }).then(() => undefined), []);
  const retryCatalog = useCallback(
    () => fetchQuery(QK.magpieCatalog, { force: true }).then(() => undefined),
    [],
  );

  const staleError = !status ? '' : statusQuery.error || '';

  return {
    status,
    catalog: catalogQuery.data,
    updateInfo,
    checkingUpdate,
    updateError,
    readError: status ? '' : statusQuery.error || '',
    staleError,
    actionError,
    action,
    busy: !!action,
    refresh,
    checkUpdate,
    install,
    upgrade,
    cancel,
    start,
    stop,
    open,
    retryCatalog,
  };
}
