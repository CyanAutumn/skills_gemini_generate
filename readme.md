# Gemini Browser Skill

通过 [CloakBrowser](https://github.com/CloakHQ/CloakBrowser) 操作 [Gemini 网页](https://gemini.google.com/)，完成图片、参考图视频生成和下载，支持独立 `userdata` 多账号按需登录与额度用完自动切换，并提供直观的「**模板文件夹 → 目标文件夹**」可复用生成模式。

本项目不调用 Gemini 生成 API。首次在可见浏览器中手动登录，之后复用专用浏览器的登录态。网页账号的订阅、功能权限、地区限制和额度仍然适用，不代表免费或无限生成。

每个生成任务都会新建独立聊天，下载并校验媒体后删除该任务聊天；本地结果和运行记录保留。

## 当前功能

| 功能 | 用法 |
| --- | --- |
| 登录与多账号独立 userdata | `login`（支持 `--accounts`/`--count`/`--add`/`--interactive` 按需多账号登录） |
| 账号池与额度管理 | `account list/use/enable/disable/reset/remove` |
| 登录状态检查 | `status` / `status --all`，不提交生成请求 |
| 文生图 | `image --prompt ...`（额度用完自动切换账号，可选 `--save-as` 直出目标路径） |
| 图生图 | `image --reference ... --prompt ...`（可重复 `--reference`，可选 `--save-as`） |
| 图生视频 | `video --reference ... --prompt ...`（额度用完自动切换账号，可选 `--save-as`） |
| 模板文件夹模式 | 指定含 `Readme.txt` 与参考附件的模板文件夹 + 目标文件夹，由 Agent 逐步骤生成、质检、断点续跑并平铺落盘 |
| 本地结果查询 | `result RUN_ID` |
| 任务聊天补删 | `cleanup RUN_ID`，按任务记录定位 |

当前不支持无模板的批量循环、定时调度或视频文件作为参考输入。重复 `--reference` 表示同一任务使用多张参考图，不是批量生成。

## 快速开始

### 1. 安装

以下命令适用于 **Windows PowerShell**，均从项目根目录执行。需要 **Python 3.11 或更高版本**、可见桌面，以及能访问 Gemini 的网络和 Google 账号。已在 Windows x64、Python 3.14.5 环境验证；其他系统尚未验证。

```powershell
git clone https://github.com/CyanAutumn/gemini_generate_skills.git
cd gemini_generate_skills

python --version
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r gemini-browser/requirements.txt

$py = (Resolve-Path .\.venv\Scripts\python.exe).Path
$cli = (Resolve-Path .\gemini-browser\scripts\gemini_browser.py).Path
& $py $cli --help
```

已有项目时跳过克隆和切换目录。后面的示例沿用 `$py` 与 `$cli`；换一个 PowerShell 窗口后，需要在项目根目录重新设置这两个变量。

依赖版本固定在 [requirements.txt](gemini-browser/requirements.txt)：CloakBrowser、Playwright、Pillow 和 PyAV。首次启动可能需要下载 CloakBrowser 的浏览器程序，请保留网络连接。

### 2. 首次登录与按需登录多账号

多账号系统为每个账号分配彼此独立的浏览器 `userdata` 目录（`<私有数据目录>/profiles/<账号名>`），账号列表与本地额度冷却状态保存在 `<私有数据目录>/accounts.json` 中（不保存密码、cookies 或邮箱）。

```powershell
# 单账号登录（默认 default）
& $py $cli login --timeout 900

# 一次按需登录多个命名账号（依次打开独立 userdata 窗口完成 Google 登录）
& $py $cli login --accounts acc1,acc2,acc3 --timeout 900

# 按数量按需准备多账号（跳过已登录账号）
& $py $cli login --count 3 --skip-logged-in

# 随时追加登录新账号，或进入交互式逐个按需登录
& $py $cli login --add
& $py $cli login --interactive

# 查看本地账号池及实时浏览器登录状态
& $py $cli account list
& $py $cli status --all
```

`login` 会按顺序为每个目标账号打开独立 `userdata` 浏览器窗口。在窗口内完成 Google 登录、两步验证和必要提示，等待工具确认成功并正常关闭浏览器，登录态即保存在本机该账号目录中。后续命令直接复用账号池；某个账号过期后可针对性重新 `login --account <别名>`。

当多账号池中有多个启用账号时，运行 `image` 或 `video`（未指定 `--account`/`--profile`）会自动开启额度切换：一旦页面提示图片或视频额度已用完，工具会先清理当前账号本次任务聊天、按媒体类型（图片/视频独立跟踪）记录冷却并自动切换到下一个可用账号的独立 `userdata` 目录继续执行。可用 `account use/enable/disable/reset/remove` 管理账号池，也可用 `--account <别名>` 固定单账号，或用 `--no-switch` / `--auto-switch` / `--quota-cooldown` 控制切换行为。

`status` 会打开浏览器检查状态，不生成媒体。`auth_state` 为 `authenticated` 表示已确认登录，`login_required` 表示需要登录，`loading` 表示暂未确认。

请使用本工具的独立 `userdata` 目录，不要直接指定日常 Chrome 的用户资料目录。同一 `userdata` 目录同时只运行一个浏览器任务。profile 含敏感登录信息，不应提交到 Git 或交给其他人。

如果日常访问 Gemini 需要代理，可显式指定已有代理：

```powershell
& $py $cli status --proxy http://127.0.0.1:7897
```

请将地址和端口换成本机实际配置；后续登录、生成和清理也要沿用。也可设置环境变量 `GEMINI_BROWSER_PROXY`，命令行 `--proxy` 优先。该配置只作用于专用浏览器，不修改系统代理。

### 3. 生成并下载一张图片

```powershell
& $py $cli image --prompt "生成一张水彩插画：一只橘猫坐在窗边，柔和晨光，横向构图，无文字"
```

工具会新建聊天、提交一次请求、等待生成、原生下载并校验图片，再删除该任务聊天。输出包含任务 ID、实际文件路径和清理状态，文件默认保存在项目的 `outputs` 目录；加 `--save-as <目标路径>` 可在校验通过后同时原子写入指定文件路径。

## 图片与视频命令

图生图示例使用项目自带的产品参考图：

```powershell
& $py $cli image --reference gemini-browser/examples/template-demo/sample.jpg --prompt "将参考图中的杯子改为浅绿色，保留造型与构图，使用暖夕阳光线" --save-as "outputs/cup.png"
```

图生视频至少需要一张参考图片：

```powershell
& $py $cli video --reference gemini-browser/examples/template-demo/sample.jpg --prompt "根据参考图生成产品展示视频：镜头缓慢推进，杯口热气轻轻上升，保持杯子外观与构图一致" --timeout 600 --save-as "outputs/cup.mp4"
```

- 较长的提示词可保存为 UTF-8 文本文件，用 `--prompt-file` 替代 `--prompt`；两者二选一。工具会**原样提交**提示词（不自动拼接前缀，也不改写换行或首尾空白）；需要跳过图片/视频工具菜单、直接在普通对话中发送附件与提示词时可附加 `--no-tool`。
- `--save-as` 在 `outputs/<任务ID>/` 保留完整原件与任务记录的同时，校验后将成品原子写入目标路径；若图片目标扩展名与下载格式不同（例如 Gemini 返回 JPEG 而目标要求 `.png`），会自动无损转码并再次校验。
- `image` 默认等待生成 300 秒，`video` 默认 600 秒，均可通过 `--timeout` 修改。该参数不是视频时长；连接、登录、上传、下载和清理耗时另计。视频入口、可用参考图数量、成片时长和额度以账号实际页面及下载结果为准。

更多命令细节见 [使用说明](gemini-browser/references/usage.md)。

## 模板文件夹模式

无需编写 `workflow.json` 或注册工作流。你可以直接把任何一套已做好的素材目录当作**模板文件夹**（里面放一份人类可读的 `Readme.txt`，以及风格参考图、各步 `.txt` 提示词、成品样例），再指定一个新的**目标文件夹**（完全为空，或只放了初始种子图如 `立绘.jfif`）：

```text
贴图素材/
├── 僵尸-普通男/                  # 模板文件夹（只读参考）
│   ├── Readme.txt                # 流程说明、输入要求、步骤顺序、质检与暂停约定
│   ├── 三视图-像素-素材.png      # 模板固定风格参考图
│   ├── 三视图-像素.txt           # 各步提示词参考
│   └── ...                       # 成品样例与其余步提示词
└── 僵尸-喷吐/                    # 目标文件夹（空目录，或仅放立绘.jfif）
    └── 立绘.jfif                 # 目标种子输入 → 生成的所有成品将直接平铺落盘到此目录
```

项目自带了一个可直接参考的轻量模板示例 [template-demo](gemini-browser/examples/template-demo/Readme.txt)。使用时直接对 Agent 提出需求即可：

> 按模板文件夹 `C:\Users\Admin\Desktop\assets\贴图素材\僵尸-普通男`，先读其中的 `Readme.txt` 和附件，为目标文件夹 `C:\Users\Admin\Desktop\assets\贴图素材\僵尸-喷吐` 生成全套资产。

> 参考 `gemini-browser/examples/template-demo` 模板，为目标文件夹 `D:\work\blue-cup` 生成磨砂海蓝色陶瓷马克杯的展示图和视频。

> 继续用 `僵尸-普通男` 模板，只重做 `僵尸-喷吐` 的第 4 步受击图。

模板文件夹模式的核心能力：
- **所见即所得**：模板文件夹即示例目录，改 `Readme.txt` 或替换参考图立即生效，无需额外注册或同步副本。
- **自动区分文件角色与覆盖历史路径**：用户本次指定的模板路径、目标路径与附加要求自动覆盖 `Readme.txt` 中写死的旧路径/旧角色词，并防止误把模板旧角色成品当作目标参考图。
- **兼容空目标文件夹与断点续跑**：目标目录已有某步产物时默认跳过，删掉哪张即可单步重抽；目录完全为空时自动判断是否可从文字起手，缺少必需种子图时提前提示。
- **质检、暂停与直出归档**：每步通过 `image` / `video --save-as "<目标文件夹>\<约定文件名>"` 平铺落盘，支持每步读图质检、阶段暂停确认与上传前临时图预处理（不修改原图）。

完整规范与 `Readme.txt` 编写范例见 [模板文件夹模式说明](gemini-browser/references/template-folders.md)。

## 外部 Agent 接入

将 [gemini-browser/SKILL.md](gemini-browser/SKILL.md) 及其同目录资源作为一个完整 Skill 提供给支持本地 Skill 的 Agent；按所用 Agent 的加载方式配置。也可以让 Agent 直接阅读该文件并调用本项目 CLI。

Agent 需要访问运行本项目的电脑、Python、浏览器、素材和输出目录，并使用已登录的专用 profile。它不是远程 API 或 MCP 服务，纯云 Agent 不会自动获得本机浏览器和登录态。执行过程中需要人工登录或验证时，应提示用户在专用浏览器窗口操作。

## 结果、目录与聊天清理

| 内容 | 默认位置 / 参数 |
| --- | --- |
| 私有数据根目录 | Windows `%LOCALAPPDATA%/GeminiBrowserSkill`；`--data-dir` 可修改 |
| 多账号清单与冷却状态 | `<私有数据目录>/accounts.json`（仅本地别名与冷却时间，无凭据） |
| 账号独立 userdata 目录 | `<私有数据目录>/profiles/<账号名>`（默认 `default`）；`--account`/`--profile` 可指定 |
| 单媒体结果和记录 | `<项目根目录>/outputs/<媒体任务ID>/`；`--output-dir` 可修改 |
| 直出目标文件 | `--save-as <目标文件路径>`（可选，校验后原子写入目标文件夹） |

公共路径、profile 和代理参数可放在对应子命令前或后。

```powershell
# 将示例 ID 换成工具返回的实际 ID
& $py $cli result MEDIA_RUN_ID
& $py $cli cleanup MEDIA_RUN_ID
```

查询命令只读取本地记录并复验 `outputs/<任务ID>/` 中的原始媒体，同时检查已记录的文件摘要；文件被替换时会报错。查询不打开网页、不重新生成；查询命令成功退出不代表原任务全部成功，还需查看原任务状态和 `chat_cleanup`。

完整成功要求本地媒体校验通过且聊天已确认删除。文件已保存但删除失败时属于部分完成；恢复网络或登录后，用 `cleanup` 补删。它只删除该任务记录指向的聊天，不清空其他历史聊天。正常失败或 Ctrl+C 也会尝试清理，外部强杀、断网、登录失效或页面变化可能阻止删除。

本地记录包含提示词、引用素材和结果路径，应按内容决定是否分享。登录态、诊断截图与个人资料不应提交到仓库；`outputs/`、`.runtime/`、`.venv/` 和常见登录态目录已在 [.gitignore](.gitignore) 中排除。

## 常见问题

- **页面打不开或超时**：先确认本机能访问 Gemini，再检查显式代理配置。连接超时不代表生成尚未提交，不要盲目重发。
- **需要重新登录**：使用原 profile 运行 `login`，成功后按任务记录补删失败的聊天。
- **没有图片或视频入口、额度不足**：以账号页面提示为准，检查账号权限与额度；脚本不能提供账号没有的功能。
- **聊天删除失败**：检查网络、登录状态和账号是否允许删除。部分工作或学校账号可能受限制；无法确认删除时工具会报告清理失败。
- **页面改版导致定位失败**：可用 `status --inspect` 保存控件信息和截图，位置在私有数据目录的 `diagnostics` 下。分享前检查是否含个人信息或聊天内容。

## 开发与验证

```powershell
# 单元测试
& $py -X utf8 -m unittest discover -s tests -q

# 真实 CloakBrowser 访问本机模拟网页，不调用 Gemini 生成
& $py tests/browser_smoke.py
```

本机已通过单元测试以及独立聊天清理的本地浏览器测试。真实 Gemini 已验证登录态重启复用、文生图、图生图和图生视频的下载校验及聊天删除。

图片使用 Pillow 校验；视频使用 PyAV 完整解码校验，不能把网页截图、参考图预览或损坏文件当作成功结果。真实网页的每次成功仍以本次媒体和清理记录为准。

## 项目结构

```text
gemini-browser/
  SKILL.md                        # Agent 入口
  agents/openai.yaml              # Skill 元数据
  requirements.txt                # 固定依赖
  scripts/                        # 浏览器、多账号与任务 CLI
  references/usage.md             # 登录、多账号、生成与清理说明
  references/template-folders.md  # 模板文件夹模式规范与 Readme.txt 范例
  examples/template-demo/         # 自带模板文件夹示例（Readme.txt、提示词与参考图）
tests/                            # 单元测试和本地浏览器测试
```

## 参考

- [CloakBrowser 官方仓库](https://github.com/CloakHQ/CloakBrowser)
- [Gemini 图片生成、编辑与下载](https://support.google.com/gemini/answer/14286560?co=GENIE.Platform%3DDesktop&hl=en)
- [Gemini 视频生成与下载](https://support.google.com/gemini/answer/16126339?co=GENIE.Platform%3DDesktop&hl=en)
- [Gemini 聊天记录删除说明](https://support.google.com/gemini/answer/13666746?co=GENIE.Platform%3DDesktop&hl=en)
