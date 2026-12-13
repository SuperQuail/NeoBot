# 插件 SDK 与工程验收

NeoBot 插件 SDK 提供配置、动作、资源和说明书声明，并配套工程检查、契约导出、测试、打包和升级工具。配置模型由面板渲染为固定表单；业务交互使用独立的 iframe 插件页面。普通 Python 插件不需要 Node。

## 创建并检查第一个工程

准备 Python 3.13 或 3.14、uv 和包含 SDK 的 NeoBot 源码仓库。在仓库根目录运行；插件与 NeoBot 同级放置，后续可按生成 README 继续操作：

```powershell
uv sync --all-packages --locked
uv run --no-sync python -m neobot_modloader.sdk init ../hello_plugin --name hello_plugin
uv run --no-sync python -m neobot_modloader.sdk check ../hello_plugin
uv run --no-sync python -m neobot_modloader.sdk export ../hello_plugin --check
uv run --no-sync python scripts/plugin_ci.py ../hello_plugin --output-dir tmp/hello_plugin_acceptance
uv run --no-sync python scripts/plugin_demo.py --sample ../hello_plugin --port 19981
```

`init` 要求目标目录不存在。生成的 `/ping` 显式声明所有人权限和中文帮助，接入宿主命令表；配置模型同时供自动表单与命令注入使用。说明书包含完整表单流程和可复制命令，业务测试通过合成宿主端口实际执行 SDK 注册与回复处理。更改声明后执行 `export`，再检查生成的契约差异。

验收命令退出码为 0、`report.json` 中 `ok=true` 且生成最终 ZIP，表示离线工程验收通过。最后一条命令启动隔离面板：使用终端给出的地址和密码登录，在插件列表选择 `hello_plugin`，打开“配置表单”或“使用说明”。面板不提供聊天发送入口，离线 `/ping` 由前面的业务测试验证；演示不会连接真实 QQ，也不能证明外部平台联调成功。

需要真实使用时，把插件工程放入实际部署的 `plugins.dir`（默认 `plugins/`），重启宿主并确认插件正在运行。保存配置后查看生效通知，在机器人私聊通过 `/help` 核对实际命令名，再发送 `/ping` 检查回复；重名时宿主会使用带插件名前缀的名称，群聊还需要 @机器人。

静态检查先校验 Schema 遍历需要的对象、列表和正则表达式，再检查公开默认值与教程引用。声明写错时，`check --json` 返回带字段位置的失败报告，不执行插件入口，也不把默认值写进错误信息。

配置、动作和业务存储按需添加到同一工程；普通配置由宿主统一渲染，只有特殊交互才增加自定义页面。有独立前端工程时再引入 pnpm。需要使用本地模板时，可通过 `init --template <目录>` 指定模板目录。

| 文件 | 用途 | 作者需要维护的内容 |
| --- | --- | --- |
| `plugin.toml` | 插件身份、依赖和 SDK 声明 | 名称、版本、Python 依赖和可选前端 |
| `__init__.py` | 插件入口 | 配置模型、业务函数、资源和教程引用 |
| `plugin.contract.json` | 可公开的静态契约 | 通过 `export` 生成，修改后检查差异 |
| `tests/` | 离线业务测试 | 真实业务断言，外部服务使用合成数据 |
| `pyproject.toml` | 工程工具配置 | 模板已配置异步 pytest |
| `README.md` | 第一次成功路线和故障恢复 | 环境、离线面板、真实安装与验证结果 |
| `AGENTS.md` | 开发助手可直接读取的约定 | API 选择、权限、数据边界、验证和交付要求 |
| `GUIDE.md` | 当前教程目标和编写方法 | 按配置、动作和页面更新目标及完整样例 |

用户配置保存在宿主的 `plugins_data/<name>/config.toml`，不写进插件代码目录。包内默认值与用户保存值由宿主合并，重载与回滚按实际插件代恢复。

嵌套模型和对象列表沿用模型实际验证的输入别名与优先级，表单读取、编辑和保存使用同一路径。`alias`、`validation_alias`、`AliasChoices` 和 `AliasPath` 不会被强制改成 Python 字段名；序列下标保持为数值，凭据继续按模型元数据脱敏。

找不到 SDK 或 pytest 时，先完成环境同步并使用上述 `uv run --no-sync`；从插件目录运行则显式加 `--project <NeoBot目录>`，不要误用另一份 Python 环境。契约过期时重新导出并查看差异；教程目标失效时按报错字段更新引用；其他失败查看报告的 `errors` 和对应阶段日志，修正后重跑，不跳过失败用例。

## 开发时自动热重载

独立命令行控制台可以在当前实例中选择一个本地插件进行开发，运行中开启或关闭其
源码监听，无需再启动演示 Bot。控制接口、实例锁和目录规则见
[命令行控制台与同实例开发](命令行控制台.md)。

宿主配置的 `[plugins]` 中设置 `watch = true` 并重启后，保存已加载插件的 Python 源码、清单或静态契约会自动触发事务重载。连续保存合并处理，候选导入失败保留旧版本，激活失败沿用运行时回滚；修好后再次保存即可重试。监听不会自动启用已停止的插件或安装 Python 依赖，也不会直接执行存储维护升级。

插件页面 HTML、JS、CSS 的内容版本独立更新，不要求重载后端。已打开面板每 2 秒同步配置表单、能力契约和页面版本；表单草稿、正在输入的焦点与保存操作会延后刷新，隐藏或聚焦的插件页面保留当前会话，恢复后再替换最新页面。页面替换清理旧消息桥，避免旧请求回包进入新实例。

普通插件仍可用面板“重载”按钮；声明 `hot_reload = false` 的插件需重启。自动监听默认关闭，适用于开发目录，完整范围和边界见 [插件开发](../07-插件开发.md)。设计参考 [Koishi 插件生命周期](https://koishi.chat/zh-CN/guide/plugin/lifecycle) 与 [官方 HMR 实现](https://github.com/koishijs/koishi/blob/master/plugins/hmr/src/index.ts)。

## SDK 契约与说明书素材

`Plugin` 提供 `action/resource/guide/view`，也可通过 `plugin.surface` 访问同一入口。动作处理器接收校验后的输入与 `ActionInvocation`；同步和异步函数均可。可明确向使用者公开的业务失败使用 `ActionError`；未知异常仍只返回固定错误，不公开输入或异常正文。

| 参数 | 约束 | 契约用途 |
| --- | --- | --- |
| `id` | 小写稳定 ID，允许数字、点、横线、下划线，不能含空点段 | HTTP 和教程使用这个 ID |
| `input_model` | 提供 Pydantic 模型协议；省略时接收对象参数 | 描述参数结构，供校验和样例舞台使用 |
| `output_model` | 可选，校验后按序列化别名返回 JSON | 返回字段与输出 Schema 使用同一套名称 |
| `title/description` | 面向使用者的中文标题和解释 | 用于说明书样例标题 |
| `permission` | `read/operate/manage`，默认 `manage` | 服务端再次检查，页面仅据此禁用控件 |

输入 Schema 使用模型的 validation 模式，输出使用 serialization 模式。`RootModel` 的数组、数字、布尔、字符串和 null 保留原类型。模型校验失败返回字段位置与错误类型，不回显输入或处理器异常正文。SDK 接口继续保留既有验证规则，说明书不调用真实动作。

`ActionInvocation` 由可信入口构造，包含调用身份、权限集合和当前插件上下文。HTTP 请求中的 `identity/permissions/context` 不能替代它。动作调用与插件停止、卸载和重载共用插件操作锁，防止业务运行到一半被切换成另一代。

| 权限 | 使用场景 | 当前面板提供条件 |
| --- | --- | --- |
| `read` | 列表、查询、教程状态检查 | 已登录会话 |
| `operate` | 作者明确允许普通会话执行的业务操作 | 已登录会话；POST 仍需要 CSRF |
| `manage` | 新增、删除、管理性修改 | 已登录且满足面板管理开关与来源策略 |

## 把说明书接入面板

既有资源声明使用 `list_action` 和 `columns`，其动作引用规则继续保留；说明书只使用声明和明确提供的样例，不为这些资源生成真实列表或增删入口。

界面分为「配置表单」和「插件页面」：前者根据配置模型映射固定控件，只开放标签、说明、校验和少量显示提示；后者通过 `view` 声明 sandbox iframe，业务调用走原动作接口。自定义页面优先复用 `_ui.css` 组件样式，并必须通过 `_sdk.js` 响应宿主主题；不再提供业务表单布局 DSL。两条路径沿用原权限和操作锁，详见 [插件设置界面](插件设置界面.md)。

教程步骤引用稳定目标：

| 目标 | 示例 | 效果 |
| --- | --- | --- |
| 配置字段 | `config.greeting` | 解析实际字段 Schema，复用配置控件展示只读样例及真实位置 |
| 动作 | `action.status` | 展示动作声明及合成样例 |
| 资源 | `resource.subscriptions` | 说明资源用途及示例内容 |
| 自定义页面锚点 | `view.subscriptions.preview` | 在演示舞台定位样例页面元素 |

动作和资源 ID 可以含点号；页面 ID 和锚点 ID 不含点号，`view.<页面>.<锚点>` 由三部分组成。删除字段、动作或页面锚点后未更新教程会在导出、静态检查或运行时契约读取中报错。

为兼容现有声明，`completion_action` 仍要求引用 `read` 动作，但说明书不执行它，也不显示业务完成检查。看完说明仅表示阅读结束。插件停止或禁用时仍可读取包内静态教程，读取静态契约不会执行插件入口。

在面板的“插件”页选择插件后，点击“使用说明”直接进入思索说明书。没有声明说明书的插件隐藏该入口。原有配置表单、TOML 编辑和未保存草稿继续使用原流程。

说明书只有章节、演示舞台、字幕和播放控件；多篇说明可以切换篇目。真实操作留在配置表单或插件页面，不增加跟做工具条或完成检查。

## 思索说明书

思索进入覆盖整个应用的教程舞台，顶部提供说明选择与“返回配置”，画面下方集中分章时间线、播放控制和字幕。首次打开默认手动阅读，点击播放才连续推进；连播时间同时考虑说明、命令和使用场景，长内容不再统一截在 8 秒。点击章节段切章，点击当前章的落点回看步骤；键盘左右键回看、方括号切章、空格播放或暂停、Esc 返回。重播从当前章开始，暂停和隐藏页面保留剩余播放时间；减少动态效果时重播也保持手动切换。业务动作、权限与持久化由 NeoBot 宿主负责。

“目录与全文”在舞台区域展示全部步骤、场景和命令，可搜索章节、正文或命令。打开时暂停连播，点击步骤返回对应演示并保持暂停，焦点回到目录按钮；搜索输入使用自己的键盘操作。它只读取同一份合成教程，不访问真实配置或执行动作。

教程作者仍然声明 `target/text`，可增加 `chapter` 和有限 JSON `example`。聊天步骤增加 `command={text, context, reply?}`，展示可复制的真实命令和使用场景，可选回复必须明确是样例。该元数据不注册或执行命令；静态检查验证结构和目标引用，作者业务回归还必须验证命令可达性。`guide.demo` 明确提供演示动作结果和配置：

```python
plugin.guide(
    "first",
    title="添加第一条记录",
    steps=[{"chapter": "开始使用", "target": "view.tasks.new", "text": "填入一项待办。", "example": {"title": "演示待办"}}],
    demo={"actions": {"items.list": {"items": []}}, "config": {"caption": "演示清单"}},
)
```

思索只读取这些合成结果，宿主不代发真实动作，也不保存真实配置；缺少样例的动作明确失败。打开和关闭说明书不会替换原配置节点或修改原草稿。

完整配置表单教程可给步骤增加 `form="start" / "edit" / "validate" / "save" / "saved"`。仅 `config` 和 `config.<字段>` 目标支持此字段，且插件必须声明配置模型；不能与 `command` 混用。每步 `example` 是完整独立快照，缺省值来自脱敏后的公开默认值或空值，不继承真实配置或其他章节；敏感字段始终为空。`validate` 只在本地演示数值范围，`save/saved` 仅模拟保存位置和结果，真实保存仍需返回配置界面。示例见 [插件设置界面](插件设置界面.md#从零填写表单的说明书)。

入口直接打开整屏思索。键盘可操作播放、暂停和章节；长字幕可滚动，低高度窗口提供内容滚动退路。相同章节的后台刷新不重置播放计时。

`streaming_parser` 提供“从零添加订阅”“从零填写配置”“群聊命令”“面板设置”四篇说明。订阅教程从空群、空链接开始，逐步演示选群、填写与识别、预览、开始监听、保存结果、群设置和监听健康；配置教程使用完整表单演示填写、错误样例、修正、模拟保存及生效。其余两篇分别解释真实群聊命令及全部全局字段的作用。思索只使用合成样例，不读取或创建真实订阅；跳章、后退和重播均重建对应快照。

## 导出可公开的契约

清单启用版本 1 契约：

```toml
[sdk]
version = 1
contract = "plugin.contract.json"
```

契约只描述类型、字段、动作、页面和教程。导出不会实例化模型或执行默认工厂；`writeOnly/sensitive/x-neobot.secret` 和认证字段名标记的默认值不会公开，父对象、字典与元组的嵌套默认值也会按声明处理。真实凭据不要放进代码、清单或测试样例。

配置接口与桥接遵守同样的只写语义，含敏感值时不返回 TOML 源码。占位符和留空保留原值，在模型校验前恢复；`SecretStr/SecretBytes` 保存真实文本，不把显示掩码写入文件。配置校验失败只公开字段位置与固定消息，避免作者校验器将存量凭据回传页面。

`export` 会导入作者代码；`check` 与 `build` 只读取静态文件。`export --check` 只比较，不改写契约，避免 CI 悄悄替作者更新过期文件。

## 可选前端工程

自动配置表单不需要前端工程。自定义页面可直接使用 HTML、共享组件样式和 SDK；需要构建时才显式声明前端目录。这些页面用于真实业务，也可作为思索的隔离样例素材：

```toml
[sdk]
version = 1
contract = "plugin.contract.json"
pages = ["web/index.html"]

[sdk.frontend]
path = "frontend"
```

`frontend/package.json` 必须把 `packageManager` 锁定为精确的 `pnpm@x.y.z`，提供 `verify/build`，并携带 `pnpm-lock.yaml`。验收先冻结安装依赖、验证和构建，再检查页面入口。声明的页面构建树会进入最终 ZIP，`node_modules`、虚拟环境、缓存和未声明构建目录不分发。

同时注册页面与稳定锚点：

```python
plugin.view("tasks", title="待办清单", entry="web/tasks/index.html", anchors=["new", "list"])
```

页面以入口所在目录为分发边界；私有文件、Python、TOML、隐藏路径和逃逸符号链接不公开。宿主与工具共用资源解析规则，静态检查会验证明确的相对资源引用。页面文件为公开分发内容，不应放凭据或真实用户数据。

特殊页面引用相对 `_sdk.js` 后使用 `window.NeoBotPlugin`；可按需引用宿主 `frontend/public/assets/plugin-view-sdk.d.ts` 的同版本类型声明，普通 Python 模板不需要前端文件：

| 方法 | 行为 |
| --- | --- |
| `ready()` / `onContext()` | 当前插件、权限、可用状态、主题 token、语言与动态效果偏好 |
| `action(id, values)` | 宿主验证当前页面会话和插件，再走原动作鉴权、输入校验与操作锁 |
| `getConfig()` / `saveConfig(values, revision)` | 复用原配置接口；revision 是不透明字符串，新文件为空串；冲突返回 409 |
| `notify()` / `navigate()` | 统一通知与宿主内的受限定位 |
| `registerAnchor()` / `onGuideStep()` | 登记可定位元素、接收当前步骤与合成样例，注销函数用于清理 |

锚点可以贴着页面边缘或位于局部滚动容器中。SDK 自动报告可见范围，宿主将思索高亮与指针保持在舞台内；滚动或调整尺寸后自动更新，目标完全不可见时隐藏高亮。开发者无需为描边增加空白占位，也不要另加向外扩展的高亮 outline。页面控件使用 `_ui.css` 时，键盘焦点描边同样保持在控件内侧。

内联设置页通过 Tab 等操作聚焦控件时，SDK 会配合宿主滚动正文，使控件完整显示；固定的标题、工具栏和保存区保持不动。开发者不需要自行操作宿主滚动位置。暂停、思索演示或焦点已经离开该页面时，不触发此滚动。

说明书加载、演示结束和错误统一通过全局 InfoBar 反馈，不在布局内追加通知条。演示页面始终以 demo 模式使用明确样例，真实配置的 get/save 和真实动作不由说明书入口调用。

唯一 InfoBar 宿主通过 Portal 挂在 body，避免被应用固定容器的堆叠上下文困住。通知的关闭与详情操作不视作业务弹窗的外部关闭；真实浏览器回归同时检查通知的命中点和交互，不能只凭 DOM 可见性判定未被遮挡。

iframe 使用 `sandbox="allow-scripts allow-forms"`，允许页面用 JS 处理标准表单事件；CSP 的 `form-action 'none'` 仍阻止所有网络表单外发。响应本身也带 CSP sandbox，直接打开页面仍是空源。只有公开静态文件开放无凭据 CORS，支持 ES module、动态 import 和字体；不向页面开放面板 Cookie、token、CSRF 或任意 HTTP 代理。桥接绑定 window、当前页面与随机会话；重载或切换插件后旧页面不能继续调用。保存配置与动作共用入口锁，演示中的配置保存明确拒绝。

## 本地和 CI 执行同一套检查

完整入口是 [`scripts/plugin_ci.py`](../../scripts/plugin_ci.py)。报告保存在 `--output-dir`，该目录必须位于插件工程外。

| 顺序 | 检查内容 | 失败条件 |
| --- | --- | --- |
| 1 | 静态工程声明 | 入口、身份、依赖、契约或前端声明无效 |
| 2 | 安装清单的 Python 依赖并检查环境 | 安装失败、依赖不一致 |
| 3 | 可选前端 | 锁文件、验证或构建失败 |
| 4 | 静态契约与显式导出比较 | 页面缺失、引用失效、敏感默认值、契约过期 |
| 5 | 作者业务 pytest | 零用例、失败、错误、skip、xfail、xpass 或 deselected；通过数按父测试项统计，子测试中的失败或跳过也会阻断 |
| 6 | 两次确定性构建 | 两份 ZIP 的 SHA256 不相同 |
| 7 | 最终 ZIP 安装冒烟 | 真实安装、启停、重启、重载或配置位置检查失败 |

输出包括 `report.json`、`pytest.xml`、阶段日志、`plugin.zip` 和 `SHA256SUMS`。安装冒烟使用与构建报告相同摘要的 ZIP，在临时插件与数据目录运行真实安装器和运行时，模拟出站服务并清理任务与模块缓存。

作者业务 suite 默认是 `tests/`。含历史网络测试的工程可以显式声明 `[sdk.tests] path = "tests/acceptance"`；报告写出实际验收范围，所选 suite 必须有真实业务断言且零跳过。历史测试继续独立运行，不通过删测试或标记跳过换取验收通过。

所有会执行作者代码的步骤都应在可信开发环境或无凭据 CI 中执行。模拟适配器不是进程或网络沙箱。报告保留真实服务、数据库迁移等未验收项，作者测试也只证明所写的业务断言。

可复用工作流是 [`plugin-ci.yml`](../../.github/workflows/plugin-ci.yml)，调用方需要传入包含本实现的完整 40 位 SDK 提交，以及插件相对路径。SDK 仓库固定为 `SuperQuail/NeoBot`；不接受浮动分支。默认矩阵为 Windows/Linux、Python 3.13/3.14。纯 Python 插件不会安装 Node。

宿主的新增 [`plugin-sdk-validation.yml`](../../.github/workflows/plugin-sdk-validation.yml) 分别检查生成模板、SDK 回归和最终包的真实浏览器流程。工作流只有读取权限，不负责签名、入库或发布；必需任务失败、取消或跳过不能形成整体通过。

## 维护期升级与恢复

需要迁移存储的插件显式声明 `[sdk.storage] config_version/data_version` 和连续的 `[[sdk.migrations]]`，分别升级配置与业务数据。版本变化时在线安装器拒绝直接替换，提示先退出宿主，再运行维护工具：

```powershell
uv run python -m neobot_modloader.sdk upgrade plugin.zip --name my_board --plugin-dir ./plugins --data-dir ./plugins_data --json
```

工具需要取得操作系统数据租约，不能用一个 `offline=true` 参数假装宿主已经停止。迁移先在备份副本执行，再切换代码与数据，按实际宿主版本检查兼容性并验证启动。迁移失败不改现有目录；候选启动写入后失败也恢复旧代码、配置与 SQLite 数据。运行时所有插件卸载后释放租约，进程退出也会释放。

声明前置插件时，工具先检查旧版与候选的依赖闭包、版本和启用状态，再迁移数据。启动验收只导入并按顺序启动目标及其前置，不导入无关插件；候选和回滚使用同一组来源。第三方前置从 `--plugin-dir` 查找；官方前置必须额外用 `--builtin-dir <官方插件目录>` 指定，多个来源可重复传入。官方身份优先，第三方同名副本不能接管。缺少前置或依赖成环时在切换前退出。

维护验收会执行受信任插件及前置的生命周期，使用模拟消息适配器，仍须提供它们所需的宿主能力和正确配置。备份和自动回滚只覆盖本次升级目标；前置启动可能写入自身数据，维护前应备份关联数据。真实服务和在线升级不属于这项验收。

这是停止宿主后的维护流程。成功提交并开始处理实际业务后，不自动用旧备份覆盖新业务数据，也没有宣称支持无停机迁移。备份位置、恢复情况和未验证范围写入报告。

## 元信息与受控入库

独立元信息仓库的正式条目要求固定源码提交、HTTPS 最终包地址和 SHA256，以及插件、SDK API、存储和环境兼容范围。商店身份可以使用 `publisher/name`，机器名继续用于插件数据目录和依赖，不混为一谈。

本地候选使用实际 ZIP 摘要和源码树摘要，状态标记为 `local`。受控验收重新执行作者 suite、契约与构建，核对重建摘要，并再次安装最初输入的 ZIP；作者自报 `report.ok` 不能作为唯一放行依据。

如果本地已有模板和元信息仓库，可从 NeoBot 仓库运行完整的生态验收：

```powershell
uv run python scripts/plugin_ecosystem.py --template ../NeoBot-Plugin-Template --registry ../NeoBot-Plugin-Registry --output tmp/new-ecosystem-acceptance
```

输出目录需要不存在。报告记录兼容复验、历史版本升级以及迁移失败和启动失败时的恢复结果。工作流使用 SDK 的完整 40 位提交标识。

## 打开本地演示

```powershell
uv run --frozen python scripts/plugin_demo.py --port 19981
```

脚本每次建立全新的临时数据目录，将直播订阅插件打包并安装，再启动实际运行时、SQLite、轮询和面板。打开终端输出的本地地址，使用终端显示的演示密码登录。选择插件后，可在配置页操作或点击“使用说明”查看演示。需要加载其他本地插件时，可添加 `--sample <插件目录>`。

群、直播响应和图片传输使用合成数据；平台响应解析、订阅服务、模板预览、数据库和面板实际运行。演示不读取用户真实配置，不连接真实 QQ 或付费模型，不能代替外部平台联调。

## 把插件发送写入模型上下文

宿主注入记录器后，`ctx.send` / `ctx.reply` / `send_image` / `send_audio` 会在
**发送成功**后按配置写入模型上下文，让模型知道「自己刚发过什么」。默认策略由
`chat.sent_history.plugin_writes` 决定（出厂 `default_off`）。

```python
await ctx.send_group(gid, "上证 3639.59", record=True)   # 显式记录（覆盖默认值）
await ctx.send_group(gid, "高频广播", record=False)      # 显式不记
await ctx.send_group(gid, "开播了", proactive=True)      # 主动推送，另受 record_proactive 控制
```

- `record=None`（默认）：按宿主配置；`True/False` 显式覆盖，但仍受总开关、
  `never`、`exclude_plugins` 约束；
- 文本段写正文，图片/语音/视频/文件/表情写占位符，`@` 不写入（与后端历史去重口径一致）；
- 模型工具调用内部由插件自动发出的消息不重复记录，避免和 tool result 重复；
  显式 `record=True` 的手动补记除外。

绕过 `ctx.send` 直接调用适配器时，用 `ctx.history` 补记或只告知：

```python
ctx.history.record(conversation, "已经发到群里的原文", origin="plugin:my_plugin")
ctx.history.note(conversation, "定时刷新完成，写入 8 条", source="plugin:my_plugin")
```

`note` 以 `[通知:source]` 的 user 块进入下一轮，不冒充 Bot 发言、不落库、重启即失；
它适合「发生了什么」，不能替代 `record` 的「我已经说过」。

## 使用消息链

OneBot 发送入口统一调用现有消息归一化规则，`Bot/PluginContext/Reply` 对 `MessageChain`、单段、段数组和文本使用相同载荷。适配器返回结果与异常仍按原接口传递。

`MessageChain` 支持 `get/has/first/include/exclude/copy`、迭代、下标与切片；查询条件可用段类型名称或 `MessageSegment` 子类。`copy` 和 `Message.to_chain` 提供独立快照，未知消息段保留原始类型及数据。

`plain_text` 按顺序读取文本段，不把图片、@ 和引用当作正文。小游戏关键词入口已使用类型化 `IncomingEvent`、组合规则和消息链读取；命令意图入口使用 `plugin.event`。

## 聊天命令与多轮交互

`plugin.command(..., permission=0/1/2, description=...)` 将 DSL 参数解析接入宿主命令表，复用权限、帮助、别名、重名回退和停用清理。省略权限保留旧消息匹配行为。完整接口及边界见 [插件开发](../07-插件开发.md#类型化事件与组合规则)。

直播插件通过 `/直播监听向导` 实际使用托管任务和后续消息等待。后台交互由 `create_task` 托管，使用 `message_session` 避免同一用户并行发起多步骤交互；每步 `wait_for_message` 默认 60 秒，并在发送提示前挂载监听。仅发起者在同一机器人、同一会话中的合格消息会被消费。确认前不落库，最终写入前重新检查权限；确认前取消、超时或等待中停用不新增订阅。确认后已经提交的数据沿用正常持久化规则。

## 验证边界

本地合成数据和插件工程验收不能代替真实 QQ、直播平台、网络环境或目标操作系统的联调。插件发布前应在实际运行环境中验证连接、权限、更新和迁移恢复。
