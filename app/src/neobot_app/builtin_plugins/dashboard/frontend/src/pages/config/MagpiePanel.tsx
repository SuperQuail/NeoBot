// pages/config/MagpiePanel.tsx —— Magpie 本地网关：下载、镜像、启停与独立页面入口
// 只展示状态与下发动作；安装是后台下载，展示期间轮询到 busy=false 才报告最终结果。
import { useEffect, useState } from 'react';
import { ArrowUp, ExternalLink, Loader2, Play, RefreshCw, Square, TriangleAlert, X } from 'lucide-react';
import Button from '../../components/ui/Button';
import InlineAlert from '../../components/ui/InlineAlert';
import SelectControl from '../../components/ui/SelectControl';
import { MAGPIE_FALLBACK_PORT, type MagpieControl } from './useMagpieControl';

const AUTO_MIRROR = 'auto';

function formatBytes(value: number): string {
  if (!Number.isFinite(value) || value <= 0) return '0 B';
  const units = ['B', 'KB', 'MB', 'GB'];
  let size = value;
  let unit = 0;
  while (size >= 1024 && unit < units.length - 1) {
    size /= 1024;
    unit += 1;
  }
  return `${unit === 0 || size >= 100 ? size.toFixed(0) : size.toFixed(1)} ${units[unit]}`;
}

function formatSpeed(value: number | undefined): string {
  if (!value || !Number.isFinite(value) || value <= 0) return '';
  return `${formatBytes(value)}/s`;
}

function statusText(control: MagpieControl): { label: string; tone: string } {
  const status = control.status;
  if (!status) return { label: '状态未知', tone: 'is-unknown' };
  if (status.busy) return { label: '正在下载', tone: 'is-busy' };
  if (status.running) return { label: '正在运行', tone: 'is-running' };
  if (status.installed) return { label: '已安装，未启动', tone: 'is-idle' };
  return { label: '未安装', tone: 'is-empty' };
}

export default function MagpiePanel({
  control,
  readOnly,
  onConvertNative,
  convertibleCount = 0,
  skippedCount = 0,
  converting = false,
  convertDisabledReason = '',
}: {
  control: MagpieControl;
  readOnly: boolean;
  onConvertNative?: () => void;
  convertibleCount?: number;
  skippedCount?: number;
  converting?: boolean;
  convertDisabledReason?: string;
}) {
  const { status } = control;
  const [mirror, setMirror] = useState(AUTO_MIRROR);
  const [openError, setOpenError] = useState('');
  const mirrors = status?.mirrors || [];
  const port = status?.web_port || MAGPIE_FALLBACK_PORT;
  const state = statusText(control);
  const installing = control.action === 'install' || (!!status?.busy && !status?.installed && !status.running);
  const upgrading = !!status?.installed && !!status?.busy && !status.running;
  const locked = readOnly || control.busy || !!status?.busy;
  const update = control.updateInfo;
  const updateAvailable = !!update?.update_available;
  const latestVersion = update?.latest || '';
  const upgradeLocked = readOnly || control.busy || !!status?.busy || !!status?.running;
  const download = status?.download || null;
  const progressPercent = download
    ? Math.min(100, Math.max(0, Number.isFinite(download.percent) ? download.percent : 0))
    : 0;
  const mirrorLabel = download?.mirror_label || download?.mirror || '';
  const attemptText =
    download?.attempts && download.attempts > 1 && download.attempt
      ? `（镜像 ${download.attempt}/${download.attempts}）`
      : '';
  const downloadTitle = !download
    ? upgrading
      ? '正在后台下载并校验 Magpie 新版本，完成后会自动更新状态，可停留在此页等待。'
      : '正在后台下载并校验 Magpie，完成后会自动更新状态，可停留在此页等待。'
    : download.phase === 'verifying'
      ? '下载完成，正在校验 SHA-256…'
      : download.phase === 'connecting'
        ? `正在连接 ${mirrorLabel || '下载源'}${attemptText}…`
        : `正在从 ${mirrorLabel || '下载源'} 下载${attemptText}…`;

  // 镜像列表刷新后，已下线的选项回落到自动选择，避免提交一个后端不认识的镜像 id。
  useEffect(() => {
    if (mirror === AUTO_MIRROR) return;
    if (!mirrors.some((item) => item.id === mirror)) setMirror(AUTO_MIRROR);
  }, [mirror, mirrors]);

  const start = async () => {
    setOpenError('');
    await control.start();
  };
  const cancel = async () => {
    setOpenError('');
    await control.cancel();
  };
  const stop = async () => {
    setOpenError('');
    await control.stop();
  };
  const open = async () => {
    setOpenError('');
    await control.open();
  };

  return (
    <section className="card config-card magpie-panel" aria-labelledby="magpie-panel-title">
      <div className="magpie-heading">
        <div>
          <h2 id="magpie-panel-title">Magpie 本地网关</h2>
          <p>在本机下载并运行 Magpie，把它的模型作为 OpenAI 兼容供应商供各用途直接分配。</p>
        </div>
        <span className={`magpie-status ${state.tone}`} role="status">
          <span className="magpie-status-dot" aria-hidden="true" />
          {state.label}
        </span>
      </div>

      <div className="config-panel-scroll magpie-scroll">
        {control.readError && (
          <InlineAlert
            tone="error"
            title="读取 Magpie 状态失败"
            actions={
              <Button size="sm" disabled={control.busy} onClick={() => void control.refresh()}>
                重试读取
              </Button>
            }
          >
            {control.readError}
          </InlineAlert>
        )}
        {control.staleError && (
          <InlineAlert tone="warning" title="状态刷新失败，正在显示上次成功的结果">
            {control.staleError}
          </InlineAlert>
        )}
        {readOnly && (
          <InlineAlert tone="info" title="当前会话只读">
            可以查看安装与运行状态，下载、启停和打开页面需要管理权限。
          </InlineAlert>
        )}

        <dl className="magpie-facts">
          <div>
            <dt>版本</dt>
            <dd>{status?.version || '—'}</dd>
          </div>
          <div>
            <dt>控制台端口</dt>
            <dd>
              <code>{port}</code>
            </dd>
          </div>
          <div>
            <dt>API 地址</dt>
            <dd>
              <code>http://127.0.0.1:9983/v1</code>
            </dd>
          </div>
        </dl>

        {status?.installed && (
          <div className="magpie-update" aria-label="Magpie 版本更新">
            <div className="magpie-update-head">
              <div className="magpie-update-title">
                <span className="magpie-update-name">版本更新</span>
                {updateAvailable ? (
                  <span className="magpie-badge is-update">可升级到 {latestVersion}</span>
                ) : update && !control.updateError ? (
                  <span className="magpie-badge is-current">已是最新版本</span>
                ) : (
                  <span className="magpie-update-muted">
                    {control.checkingUpdate ? '正在检查更新…' : '检查是否有新版本可用'}
                  </span>
                )}
              </div>
              <Button
                size="sm"
                disabled={readOnly || control.busy || !!status?.busy || control.checkingUpdate}
                onClick={() => void control.checkUpdate(true)}
              >
                <RefreshCw
                  size={14}
                  className={control.checkingUpdate ? 'magpie-spinner' : undefined}
                  aria-hidden="true"
                />
                {control.checkingUpdate ? '检查中…' : '检查更新'}
              </Button>
            </div>
            {updateAvailable && (
              <div className="magpie-upgrade">
                <div className="magpie-mirror">
                  <SelectControl
                    label="下载源"
                    value={mirror}
                    disabled={locked}
                    onValueChange={setMirror}
                    options={[
                      { value: AUTO_MIRROR, label: '自动选择可用镜像' },
                      ...mirrors.map((item) => ({ value: item.id, label: item.label, group: '指定镜像' })),
                    ]}
                  />
                </div>
                {upgrading ? (
                  <Button
                    variant="danger"
                    disabled={readOnly || control.action === 'cancel' || !status?.busy}
                    onClick={() => void cancel()}
                  >
                    <X size={16} aria-hidden="true" />
                    {control.action === 'cancel' ? '正在取消…' : '取消升级'}
                  </Button>
                ) : (
                  <Button
                    variant="primary"
                    disabled={upgradeLocked}
                    title={
                      status?.running
                        ? '请先停止 Magpie 再升级'
                        : readOnly
                          ? '当前会话只读'
                          : `下载并校验 Magpie ${latestVersion}`
                    }
                    onClick={() => void control.upgrade(mirror)}
                  >
                    <ArrowUp size={15} aria-hidden="true" />
                    {`升级到 ${latestVersion}`}
                  </Button>
                )}
                <span className="magpie-hint">
                  {status?.running
                    ? '升级前请先停止 Magpie（点击上方「停止」），升级完成后可重新启动。'
                    : `升级会下载并校验 v${latestVersion} 后替换本机程序，完成后可重新启动。`}
                </span>
              </div>
            )}
            {control.updateError && (
              <InlineAlert
                tone="error"
                title="检查 Magpie 更新失败"
                actions={
                  <Button size="sm" disabled={control.checkingUpdate} onClick={() => void control.checkUpdate(true)}>
                    重试检查
                  </Button>
                }
              >
                {control.updateError}
              </InlineAlert>
            )}
          </div>
        )}

        {(installing || upgrading) && (
          <div className="magpie-progress" role="status" aria-live="polite">
            <div className="magpie-progress-head">
              <Loader2 size={16} className="magpie-spinner" aria-hidden="true" />
              <span>{downloadTitle}</span>
            </div>
            <div
              className={`magpie-progress-track${download ? '' : ' is-indeterminate'}`}
              role="progressbar"
              aria-label="Magpie 下载进度"
              aria-valuemin={0}
              aria-valuemax={100}
              aria-valuenow={Math.round(progressPercent)}
            >
              <span
                className="magpie-progress-fill"
                style={download ? { width: `${progressPercent}%` } : undefined}
              />
            </div>
            {download && (
              <div className="magpie-progress-meta">
                <span>{progressPercent.toFixed(1)}%</span>
                {download.total > 0 && (
                  <span>
                    {formatBytes(download.downloaded)} / {formatBytes(download.total)}
                  </span>
                )}
                {download.phase === 'downloading' && formatSpeed(download.speed_bps) && (
                  <span>{formatSpeed(download.speed_bps)}</span>
                )}
              </div>
            )}
          </div>
        )}

        <div className="magpie-actions">
          {!status?.installed ? (
            <div className="magpie-install">
              <div className="magpie-mirror">
                <SelectControl
                  label="下载源"
                  value={mirror}
                  disabled={locked}
                  onValueChange={setMirror}
                  options={[
                    { value: AUTO_MIRROR, label: '自动选择可用镜像' },
                    ...mirrors.map((item) => ({ value: item.id, label: item.label, group: '指定镜像' })),
                  ]}
                />
              </div>
              <Button
                variant="primary"
                disabled={locked || !status}
                onClick={() => void control.install(mirror)}
              >
                {installing ? <Loader2 size={16} className="magpie-spinner" aria-hidden="true" /> : null}
                {installing ? '正在下载…' : '下载并安装'}
              </Button>
              {installing && (
                <Button
                  variant="danger"
                  disabled={readOnly || control.action === 'cancel' || !status?.busy}
                  onClick={() => void cancel()}
                >
                  <X size={16} aria-hidden="true" />
                  {control.action === 'cancel' ? '正在取消…' : '取消下载'}
                </Button>
              )}
            </div>
          ) : null}

          <div className="magpie-run">
            <Button
              variant={status?.running ? 'default' : 'primary'}
              disabled={locked || !status?.installed || !!status?.running}
              onClick={() => void start()}
            >
              <Play size={16} aria-hidden="true" />
              {control.action === 'start' ? '启动中…' : '启动'}
            </Button>
            <Button
              disabled={locked || !status?.running || !!status?.busy}
              onClick={() => void stop()}
            >
              <Square size={15} aria-hidden="true" />
              {control.action === 'stop' ? '停止中…' : '停止'}
            </Button>
            <Button
              disabled={readOnly || control.busy || !status?.running}
              onClick={() => void open()}
              title={`在独立窗口打开 http://127.0.0.1:${port}`}
            >
              <ExternalLink size={16} aria-hidden="true" />
              {control.action === 'open' ? '正在打开…' : `打开独立页面（${port}）`}
            </Button>
          </div>
        </div>

        {!status?.installed && status && !status.busy && (
          <p className="magpie-hint">
            默认自动从多个镜像挑选可用下载源；也可以指定镜像。下载完成后需要手动启动，再回到本页选择模型。
          </p>
        )}

        <div className="magpie-convert">
          <Button
            disabled={
              readOnly ||
              converting ||
              !onConvertNative ||
              !convertibleCount ||
              !!convertDisabledReason
            }
            onClick={() => onConvertNative?.()}
            title={convertDisabledReason || `将 ${convertibleCount} 个原生模型转为 Magpie 托管`}
          >
            {converting ? (
              <Loader2 size={16} className="magpie-spinner" aria-hidden="true" />
            ) : (
              <RefreshCw size={15} aria-hidden="true" />
            )}
            {converting
              ? '转换中…'
              : convertibleCount
                ? `一键转为 Magpie 托管（${convertibleCount}）`
                : '一键转为 Magpie 托管'}
          </Button>
          <span className="magpie-hint">
            {convertDisabledReason ||
              `自动匹配 Magpie 目录，将原生模型原地改为网关托管，保留引用名与现有分配${skippedCount ? `；另有 ${skippedCount} 个未匹配模型会跳过` : ''}。`}
          </span>
        </div>

        {control.actionError && (
          <InlineAlert
            tone="error"
            title="Magpie 操作未完成"
            actions={
              <Button size="sm" disabled={control.busy} onClick={() => void control.refresh()}>
                刷新状态
              </Button>
            }
          >
            {control.actionError}
          </InlineAlert>
        )}
        {openError && <InlineAlert tone="error" title="无法打开 Magpie 页面">{openError}</InlineAlert>}
        {status?.running && (
          <p className="magpie-hint">
            <TriangleAlert size={14} aria-hidden="true" />
            独立页面经控制台同源代理 `/magpie/` 访问；远端会话需开启 dashboard.allow_remote_manage。
          </p>
        )}
      </div>
    </section>
  );
}
