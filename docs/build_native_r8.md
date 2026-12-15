# R8 独立桌面版源码构建

## Windows 构建

在仓库根目录用 PowerShell 运行。构建环境为 Windows x64、Python 3.14.7、Node.js 24.19.0、npm 11.17.0、PyInstaller 6.22.2。确保 Python 自带的 Tk 可用，并且 PowerShell 能找到 `node` 和 `npm`。

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-desktop.txt "pyinstaller==6.22.2"
npm ci --omit=dev --prefix packaging/backend
.\.venv\Scripts\python.exe -m PyInstaller native_test.spec --noconfirm --distpath release/native_r8 --workpath build/native_r8
```

打开 `release/native_r8/HELLDIVER_Native_Test/HELLDIVER_Native_Test.exe`。运行时保留同目录的 `_internal`。构建会将构建机的 `node.exe`、仓库中的 SOCKET v2 后端源码，以及 `packaging/backend/package-lock.json` 锁定的生产依赖一同打包。构建产物中的 Python 和 Node 运行时可供目标机直接使用。

也可以直接从源码启动。完成上面的 Python 依赖安装和 `npm ci` 后，在仓库根目录运行以下命令。启动器会先查找后端源码旁的依赖，再查找 `packaging/backend/node_modules`。检查结果中的 `ready` 为 `true` 表示必需依赖已就绪，`optional` 列出可选资源的状态。

```powershell
.\.venv\Scripts\python.exe experiments/native_state_monitor/native_app.py --check
.\start_native.bat
```

## 数据与设备

本轮实测使用 [Chef Shared Loader 1.5.3](https://github.com/Th3chef/Chef-Shared-Loader/releases/tag/v1.5.3)、Native State 0.3.10 和 Held Weapon Probe 0.1.8。游戏端组件独立安装，桌面源码不含这些组件。更新时先停用旧版的同名组件。采集器按游戏运行时的字段和类型判断可用性，游戏更新仍可能改变信号含义。桌面程序在「数据与设备」尾读 `%APPDATA%\Arrowhead\Helldivers2\helldiver_native_state.log`，也可以选择其他兼容日志。

在舰桥按 F9，打开 native state monitor 的 **Diagnostics**，进入任务后可在完整 HUD 查看部位状态。自定义反馈按 0–15 格式的五个部位值判断归零，独立于视觉模板。配置步骤和验证范围见 [R8 安装与验证说明](releases/native-r8-preview.md)。

用「仅测试识别」查看读数时不会连接设备。正式使用时先选手机所在局域网的网卡并扫码配对，进入任务有有效新读数后按 F8。F8 可暂停反馈，「停止全部」结束读取和设备连接。读数过期或连接变化后，输出会停止，恢复后需手动开始。

武器字段随实际读数提供。R-36 和最后通牒有膛内状态和弹药字段，无后坐力炮有空膛字段。其他支援武器识别仍属实验功能，支援武器备用弹药、着火和毒气没有内置的已验证读数。「数据与设备」中的自定义数据源可添加自有读取器输出的字段，界面提供 [可复制给 AI Agent 的指南](../experiments/native_state_monitor/custom_source_example/自定义数据源指南.txt) 和一个模拟武器数据的 Python 示例。

## 可选本地资源

将含白边的正方形微信收款码 PNG 放在 `experiments/native_state_monitor/wechat_support.png`，建议分辨率为 380 × 380。构建时会随桌面版打包，源文件由 Git 忽略。正常启动仍显示总览，点击左侧最下方的「赛博乞讨」才会显示收款码。缺图或图片无效时隐藏入口。打包后运行 `--smoke` 也会检查随包图片能否载入。

默认构建使用程序绘制的波形图标。需要替换时，可以将自有 `branding.png` 放在 EXE 同目录，或在打开程序前设置 `HELLDIVER_BRANDING_FILE` 指向完整的本地 PNG。源码构建也可通过同一变量给 PyInstaller 指定要打包的图标。

视觉 DEBUFF 需要一套可读取的本地图标模板。将 `chest.png`、`arm_left.png`、`arm_right.png`、`leg_left.png`、`leg_right.png` 放入 EXE 同目录下的 `icon_cnn/templates`，或在打开程序前设置 `HELLDIVER_HUD_TEMPLATE_DIR` 指向该目录。每张模板须能以灰度图读入，尺寸为 48×48 像素，且应包含有明暗差异的图案。构建时同一变量也可指定随包的模板目录。识别以处于前台的 1920×1080 游戏客户区为准。缺少模板时界面会提示，依赖图标的反馈不可用，原生部位规则和 HP 反馈仍可配置和运行。

本次新增源码不包含本地预览包、游戏标识素材、HUD 采集图、采样日志或个人设置。再分发自建包时应保留随包组件的许可和来源声明。界面和后端使用的第三方组件见 [第三方来源与运行库说明](third_party_notices.md)。

## 播放优先级与核对

停止读取后打开「播放优先级」。勾选「启用自定义播放排行」，分别在通道 A 和 B 拖动内置与自定义规则。越靠上越优先选择该规则的波形。拖放完点「保存设置」；重新打开该页或重启，检查顺序和启用状态是否保留。可用「恢复默认排行」恢复当前通道的顺序。

「强度与抢占设置」中可以选强度相加、取最高强度或使用优先规则的强度。选中短提示后，可设为跳过、在原结束时间前续播或排队补播。排队补播等待期间暂停计时，超过配置的排队时间会丢弃。最终输出按 A/B 各自设置的强度上限处理。

构建环境与窗口可以先离线核对。下面的两次运行分别检查包里的必需依赖和进入再退出窗口，`ExitCode` 为 `0` 表示对应检查通过。运行窗口检查前关闭同名程序实例。

```powershell
$r8Exe = Resolve-Path .\release\native_r8\HELLDIVER_Native_Test\HELLDIVER_Native_Test.exe
(Start-Process -FilePath $r8Exe.Path -ArgumentList '--check' -Wait -PassThru).ExitCode
(Start-Process -FilePath $r8Exe.Path -ArgumentList '--smoke' -Wait -PassThru).ExitCode
```

规则、拖动排序和 A/B 仲裁可用源码自测。游戏识别、手机配对及实体设备输出需要各自的实机核对。

```powershell
.\.venv\Scripts\python.exe -m pip install pytest
.\.venv\Scripts\python.exe -m pytest -q experiments/native_state_monitor tests/test_sender_safety.py tests/test_dglab_sender.py tests/test_feedback_settings.py
.\.venv\Scripts\python.exe experiments/native_state_monitor/native_hud_selftest.py
```
