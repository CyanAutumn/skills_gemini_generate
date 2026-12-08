# 使用说明

以下命令从包含 `gemini-browser` 的项目目录运行；从其他目录执行时使用脚本与依赖文件的实际路径。使用本机可用的 Python，建议在项目虚拟环境内安装依赖。

```powershell
python -m pip install -r gemini-browser/requirements.txt
python gemini-browser/scripts/gemini_browser.py --help
python gemini-browser/scripts/gemini_browser.py login --help
python gemini-browser/scripts/gemini_browser.py account --help
python gemini-browser/scripts/gemini_browser.py status --help
python gemini-browser/scripts/gemini_browser.py image --help
python gemini-browser/scripts/gemini_browser.py video --help
python gemini-browser/scripts/gemini_browser.py result --help
python gemini-browser/scripts/gemini_browser.py cleanup --help
```

## 模板文件夹模式

需要复用多步生图/生视频流程（例如按一套已做好的角色资产目录复刻新角色全套贴图与动画）时，读取 [模板文件夹模式说明](template-folders.md)。项目自带示例模板目录 [template-demo](../examples/template-demo/Readme.txt)。

用法非常直观：无需写 JSON 或注册工作流，使用时直接向 Agent 指定：

- **模板文件夹**：内含 `Readme.txt` 以及固定风格参考图、分步 `.txt` 提示词等附件；
- **目标文件夹**：可以是空文件夹、仅含初始种子图（如 `立绘.jfif`），或已有部分产物用于断点续跑。

Agent 会先读取模板文件夹的 `Readme.txt` 和相关附件，核对目标文件夹状态后，逐步骤调用单任务 `image` / `video --save-as "<目标文件夹>\<约定文件名>"`，每步校验并确认删除聊天后进入下一步。详细规则、路径覆盖与 `Readme.txt` 编写范例见 [模板文件夹模式说明](template-folders.md)。

## 登录、多账号（独立 userdata）与状态

多账号系统通过为每个账号分配**彼此完全隔离的本地浏览器 `userdata` 目录**实现：每个账号对应 `<data-dir>/profiles/<账号名>`，账号池清单与本地额度冷却状态保存在 `<data-dir>/accounts.json` 中（只保存本地别名、启用状态和冷却时间，绝不保存密码、cookies、邮箱或令牌）。

```powershell
# 单账号登录（默认 default，也会自动登记到多账号池）
python gemini-browser/scripts/gemini_browser.py login --timeout 900

# 一次按需登录多个命名账号（每个账号使用独立 userdata 目录，依次弹出窗口登录）
python gemini-browser/scripts/gemini_browser.py login --accounts acc1,acc2,acc3 --timeout 900

# 按需准备指定数量的账号（复用已有账号并自动补充 account-1/account-2/...）
python gemini-browser/scripts/gemini_browser.py login --count 3 --skip-logged-in

# 随时追加登录 1 个或多个新账号
python gemini-browser/scripts/gemini_browser.py login --add
python gemini-browser/scripts/gemini_browser.py login --add --count 2

# 终端交互式按需多账号登录（每保存完一个账号询问是否继续登录下一个）
python gemini-browser/scripts/gemini_browser.py login --interactive

# 检查全部已注册账号的浏览器登录状态 / 查看本地账号池与冷却状态
python gemini-browser/scripts/gemini_browser.py account list
python gemini-browser/scripts/gemini_browser.py status
python gemini-browser/scripts/gemini_browser.py status --all
```

`login` 会为每个目标账号依次启动使用独立 `userdata` 目录的可见浏览器。用户在窗口内完成 Google 登录、两步验证和必要提示，确认成功后正常关闭浏览器并登记到 `accounts.json`。保存的是各账号独立的浏览器登录态，不是脚本保存的明文账号密码。若此前已使用旧版 `default` 目录登录，首次新增其他账号时会自动把已确认的 `default` 一并纳入多账号池。

### 多账号管理命令（本地操作，不打开浏览器）

```powershell
python gemini-browser/scripts/gemini_browser.py account list
python gemini-browser/scripts/gemini_browser.py account use acc2
python gemini-browser/scripts/gemini_browser.py account disable acc1
python gemini-browser/scripts/gemini_browser.py account enable acc1
python gemini-browser/scripts/gemini_browser.py account reset acc1 --media-type image
python gemini-browser/scripts/gemini_browser.py account reset --all
python gemini-browser/scripts/gemini_browser.py account remove acc3
python gemini-browser/scripts/gemini_browser.py account remove acc3 --delete-profile
```

### 额度用完自动切换机制

- **默认池模式**：执行 `image` 或 `video` 且未指定 `--account`/`--profile` 时，默认从当前活跃账号开始；一旦页面提示图片或视频额度已用完（含提交前提示横幅/弹窗或提交后回复中的中英文限额提示，且排除文件大小、提示词长度等非额度限制），工具会：
  1. 按单任务规则清理当前账号本次创建的聊天；
  2. 关闭当前账号浏览器并释放其 `userdata` 目录锁；
  3. 按媒体类型（`image` 与 `video` 分别独立记录）将该账号标记为额度冷却，并推进默认活跃账号；
  4. 发出 `account_quota_exhausted` 与 `account_switched` 事件，打开下一个可用账号的独立 `userdata` 目录重试本次任务。
- **固定单账号与切换控制**：显式传入 `--account NAME` 或 `--profile NAME` 时默认固定使用该账号；需要从指定账号起步且允许切换时可加 `--auto-switch`；池模式下可用 `--no-switch` 禁止自动切换。
- **冷却时间与恢复**：默认按页面提示中的等待时间（如小时/分钟/明天）估算，或使用默认 21600 秒（6 小时）；可通过 `--quota-cooldown SECONDS` 或环境变量 `GEMINI_BROWSER_QUOTA_COOLDOWN_SECONDS` 调整。额度提前恢复后可随时用 `account reset` 清除冷却，或用 `--account NAME` 显式重试指定账号。若所有启用账号均已用完额度，工具会明确报告并停止，可运行 `login --add` 新增账号后继续。

Windows 默认数据根目录位于 `%LOCALAPPDATA%/GeminiBrowserSkill`，各账号独立 `userdata` 目录位于 `<data-dir>/profiles/<账号名>`（默认账号为 `default`）。可用 `--account` / `--profile` 指定独立配置，或用 `--data-dir` 指定私有数据根目录；不要指定日常 Chrome 的配置目录。profile 包含敏感登录信息，不得上传、提交到 Git 或作为调试附件。

同一用户资料目录不能同时供多个浏览器实例使用；[Playwright 官方文档](https://playwright.dev/python/docs/api/class-browsertype#browser-type-launch-persistent-context)也明确不支持自动化日常 Chrome 的默认资料目录。复制普通 Chrome 目录到专用目录也不能保证 CloakBrowser 免登录：考虑到 Windows Chrome 的[应用绑定加密](https://security.googleblog.com/2024/07/improving-security-of-chrome-cookies-on.html)，这是跨浏览器复用登录态可能失效的工程判断，仍应准备人工登录。已有 CloakBrowser 专用资料若采用本工具的 `<data-dir>/profiles/<profile>` 结构，可通过相同的 `--data-dir` 和 `--profile` 复用，先关闭占用该目录的实例。

`status` 返回 `auth_state`：`authenticated` 表示已确认登录，`login_required` 表示页面要求登录，`loading` 表示暂未确认。它不会提交生成请求。需要排查页面控件时可运行 `status --inspect`；截图和控件信息保存在私有数据目录的 `diagnostics` 中，可能包含聊天内容或个人信息，分享前先检查。

## 连接超时与代理

若页面连接超时，先确认这台电脑平时能否打开 Gemini。用户平时需要代理时，显式传入其现有、可用的代理地址，例如：

```powershell
python gemini-browser/scripts/gemini_browser.py status --proxy http://127.0.0.1:7897
```

示例端口不保证适用于本机。也可通过环境变量 `GEMINI_BROWSER_PROXY` 提供地址；命令行 `--proxy` 优先。代理只传给专用浏览器，不修改系统代理，工具不会自动探测或强制使用代理。后续 `login`、`image`、`video`、`cleanup` 应沿用所需连接方式。连接超时不能证明登录失效或生成任务未提交，已创建任务仍按任务记录处理。

## 文生图与图生图

```powershell
python gemini-browser/scripts/gemini_browser.py image --prompt "生成一张水彩插画：一只橘猫坐在窗边，窗外是雨后的花园，柔和晨光，横向构图，无文字" --timeout 300
```

较长提示词使用 UTF-8 文本文件，避免命令行转义改变内容；`--prompt` 与 `--prompt-file` 二选一。工具会**原样提交**传入的提示词内容（不自动拼接前置指令，也不改写文件中的换行符或空白字符）；若希望跳过图片/视频工具菜单切换、在普通对话中直接发送附件与提示词，可附加 `--no-tool`。

```powershell
python gemini-browser/scripts/gemini_browser.py image --prompt-file prompt.txt --output-dir outputs --timeout 300
```

图生图在同一条命令中添加参考图片；`--reference` 可重复，每个参数对应一个本地图片文件。工具先校验文件，再上传至当前新任务；多张参考图用于同一张结果，不是批量生成。

```powershell
python gemini-browser/scripts/gemini_browser.py image --reference "reference.png" --prompt "保留参考图的角色与构图，改成柔和的水彩风格"
python gemini-browser/scripts/gemini_browser.py image --reference "character.png" --reference "scene.jpg" --prompt-file prompt.txt --save-as "D:\assets\hero\立绘-正.png"
```

`--save-as` 为可选参数：在 `outputs/<run_id>/` 完成原生下载和校验后，会将结果原子写入目标文件路径（图片若目标扩展名与源格式不同，例如 Gemini 下载 JPEG 而目标为 `.png`，会自动无损转码并再次校验），同时保留 `outputs/<run_id>/` 记录供 `result` 与 `cleanup` 使用。

## 图生视频

`video` 要求至少一张参考图片，`--reference` 可重复；提示词同样用 `--prompt` 或 `--prompt-file` 二选一。默认生成等待时间为 600 秒，可用 `--timeout` 调整；这不是成片时长设置。

```powershell
python gemini-browser/scripts/gemini_browser.py video --reference "reference.png" --prompt "让参考图中的猫轻轻转头，窗外叶片随风摇动，镜头缓慢推进，保持原有水彩风格" --timeout 600
python gemini-browser/scripts/gemini_browser.py video --reference "character.png" --reference "scene.jpg" --prompt-file video-prompt.txt --save-as "D:\assets\hero\行走视频.mp4"
```

实际顺序是新建聊天、先上传参考图、再选择可用的视频工具；首次使用可能出现 Omni 介绍弹窗，需处理当前可见弹窗后继续。发送前重新检查附件预览完整，并执行不触发提交的可点击检查（trial），确认发送按钮无遮挡后只提交一次。未找到视频工具入口时，可使用明确的视频提示词请求生成，但普通文字回复、静态图片或参考图预览都不能算视频成功。视频通过网页原生下载项保存，部分界面位于 Share → Download video；只保存本地文件，不发布到其他平台。

[Google 的 Gemini Apps 视频帮助](https://support.google.com/gemini/answer/16126339?co=GENIE.Platform%3DDesktop&hl=en)目前说明最多可上传 5 张图片，生成可能需要数分钟，具体数量与功能仍以账号实际页面为准。该帮助未承诺固定成片秒数，不沿用旧教程的固定时长或每日次数；以当前页面与下载文件的实际结果报告。个人账号的视频功能需要 Google AI 计划及相应年龄资格，工作或学校账号需要合格许可证；没有权限或额度时明确报告并停止。

## 每任务新聊天、下载与删除

每个 `image` 或 `video` 任务确认新建独立聊天；仅在已确认空白的本次专用聊天内清除残留草稿和附件，再上传本次参考图、切换图片或视频工具，发送前重查附件预览和按钮可点击状态，只提交一次。随后等待生成、原生下载并校验本地媒体，结束时删除本次聊天。不复用旧聊天继续生成或下载。输出目录默认项目的 `outputs`；页面截图、上传预览不能替代下载结果。完整成功要求媒体校验通过且 `chat_cleanup` 确认删除完成；文件已保存但删除失败时只能报告部分完成，并补删聊天。

`--account`、`--profile`、`--data-dir`、`--output-dir`、`--proxy` 可写在子命令前或后。后续查看结果或补删时沿用原输出目录与数据目录；池模式下 `cleanup RUN_ID` 会根据任务记录自动匹配原账号及切换前未清理尝试的独立 `userdata` 目录，也可显式指定 `--account` / `--profile`。`image` 默认生成等待 300 秒，`video` 默认 600 秒；连接页面、登录等待、上传、下载和清理另计，首次登录最多另外等待 900 秒。

## 查看本地结果与补删聊天

```powershell
python gemini-browser/scripts/gemini_browser.py result RUN_ID
python gemini-browser/scripts/gemini_browser.py cleanup RUN_ID
```

把 `RUN_ID` 替换为工具返回的任务 ID。`result` 只重新校验本地已保存图片或视频并返回实际文件，不打开浏览器；缺失、损坏或与已记录的 SHA-256 摘要不符时报告校验错误，不重新生成或恢复网页下载。旧记录没有摘要时仍执行媒体校验。本地媒体和任务记录会保留，删除网页聊天不会删除它们。

`cleanup` 仅补删该任务记录指向的聊天，不生成媒体、不继续下载。默认只操作本工具确认新建并记录的任务聊天，不清空历史记录或其他聊天；用户已授权每任务结束删除，无需重复确认。无法唯一确认目标时停止，按任务记录人工核对，不猜测删除对象。

正常失败和 Ctrl+C 退出也会尝试删除聊天；外部强杀、断网、登录失效或页面变化可能导致删除失败。独立字段 `chat_cleanup` 记录清理状态，不能用“媒体已生成”替代删除确认；清理失败会明确报告并保留任务 ID，待网络、登录或页面问题解决后用 `cleanup` 补删。程序崩溃时不能保证即时删除。

网页删除方式以[Google 官方帮助](https://support.google.com/gemini/answer/13666746?co=GENIE.Platform%3DDesktop&hl=en)为准：在侧栏准确目标聊天的 More 菜单选择 Delete。删除能力受账号权限影响，工作或学校账号可能无法删除；无法确认删除完成时报告清理失败。

## 状态处理与验收

- 等待人工操作：告诉用户浏览器中需要完成什么，并保留等待任务。
- 登录失效：重新登录后补删原任务聊天，不恢复生成或下载。
- 额度、账号或地区限制：在多账号池模式下，遇到页面明确提示图片或视频额度已用完会自动清理当前聊天并切换到下一个可用账号；全部账号额度耗尽、或遇到地区/账号权限不支持时说明页面实际反馈并停止，不假定固定每日次数。
- 模型拒答或纯文本回复：若 Gemini 返回明确拒答（如“我只是一个语言模型，无法为你提供这方面的帮助”、政策/安全拦截）或回复已结束但仅含纯文本未生成媒体，工具会快速中止（`MediaRefusedError` / `TextOnlyResponseError`，状态 `refused` / `text_only`）并清理本次聊天，避免干等到 300/600 秒超时。这类失败不会触发账号额度冷却；报错中会附带当前生成模式（若为 `prompt_request` 说明未命中图片/视频工具入口），可据此排查工具入口（如尝试 `--no-tool` 在普通对话中提交原样提示词）或由用户决定是否调整提示词，工具不会擅自改写提示词。
- 已提交但超时：保留任务 ID 并核对清理状态，不盲目再次生成；清理失败时使用 `cleanup` 补删。
- 多条模型回复或下载目标不唯一：停止自动下载并尝试清理该任务聊天，报告实际状态。
- 页面入口变化：依据工具反馈检查实际入口；无法定位时报告阻塞位置，不假装已提交。
- 成功：本地媒体校验通过且 `chat_cleanup` 已确认删除，交付文件及实际保存位置。文件已保存但清理失败时说明剩余事项；仅通过帮助、语法或离线检查不能证明网页链路跑通。

当前不支持批量生成，也不接受视频文件作为参考输入。网页路线不产生 Gemini API 调用费用，账号订阅、功能权限和网页额度仍适用；不硬编码额度，按页面限制及恢复时间处理。

2026-11-01 已在本机 Windows 验证登录态重启复用，以及“明确新建空白聊天 → 单次文生图请求 → 原生下载与 Pillow 校验 → 删除 → 网页明确提示聊天不存在”的完整流程。普通输入框的明确图片请求（`prompt_request`）可正常生成，本地文件在聊天删除后仍有效；另有两次连续独立任务的本地真实浏览器测试，确认各任务分别删除、无关聊天保留。

同日图生图实测也已完成：参考图中的蓝色杯子按提示变为绿色杯子与暖夕阳光线；工具确认参考图上传，使用图片工具模式（`tools_image_mode`），下载 2752 × 1536 JPEG，通过 Pillow 校验与视觉核对，并在删除后取得 `chat_not_found` 证据。

同日图生视频已完成真实全流程：确认参考图上传，使用视频工具模式（`tools_video_mode`），原生下载 MP4/H.264（1280 × 720，10.0 秒，4,592,406 字节）；PyAV 完整解码校验 240 帧通过，聊天删除后取得 `chat_not_found` 证据，命令成功退出。首次 Omni 介绍弹窗及发送前遮挡检查已适配。10 秒仅为本次结果，后续任务仍以实际下载文件的校验结果及 `chat_cleanup` 删除确认为准，不承诺固定时长或所有账号均可生成。

## 官方参考

- [CloakBrowser 官方仓库](https://github.com/CloakHQ/CloakBrowser)：浏览器库及持久化配置，以当前所装版本为准。
- [Gemini 登录要求](https://support.google.com/gemini/answer/13278668?hl=en)：账号资格与登录入口。
- [图片生成、编辑与下载](https://support.google.com/gemini/answer/14286560?co=GENIE.Platform%3DDesktop&hl=en)：网页图片功能及原尺寸下载。
- [视频生成与下载](https://support.google.com/gemini/answer/16126339?co=GENIE.Platform%3DDesktop&hl=en)：Gemini Apps 的参考图视频流程，不是 Gemini API 或 Flow。
- [Gemini Apps 功能与额度](https://support.google.com/gemini/answer/16275805?hl=en)：功能权限与使用限制。
