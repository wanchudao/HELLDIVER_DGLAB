# 绝地潜兵 2 × 郊狼 · DGHub R8 0.2.0

**[下载 DGHub 插件 ZIP](https://github.com/wanchudao/HELLDIVER_DGLAB/releases/download/r8-preview-20261213/HELLDIVER_DGHub_R8_0.2.0_windows_x64.zip)**　｜　[游戏端组件和独立版](https://github.com/wanchudao/HELLDIVER_DGLAB/releases/tag/r8-preview-20261213)

Windows x64 公开测试版，使用 DGHub 外部插件 SDK v1。R8 读取本地游戏日志，管理规则和 A/B 播放优先级。DGHub 负责连接设备、设置上限及选择波形预设。插件包含 Python 和运行库，无需安装 Node 或运行独立版。

## 第一次安装

1. **只看本地模拟时也要从 DGHub 启动插件。** 先停用旧插件并备份配置。打开「插件中心 → 外部插件 → 导入 ZIP」，选择完整的 `HELLDIVER_DGHub_R8_0.2.0_windows_x64.zip`，启用「绝地潜兵 2 · R8 反馈」。不要单独运行 EXE。旧插件 1.0.7 与 R8 用不同 ID，不要同时启用。
2. **已有独立版游戏端组件可直接复用。** 首次安装请退出游戏，准备 [Arsenal](https://github.com/Orbit-Studios/hd2arsenal-release/releases/latest) 和 [Chef Shared Loader 1.5.3](https://github.com/Th3chef/Chef-Shared-Loader/releases/tag/v1.5.3)。按作者说明安装 Chef，再用 Arsenal 分别导入 [Native State 0.3.10](https://github.com/wanchudao/HELLDIVER_DGLAB/releases/download/r8-preview-20261213/Helldiver-Native-State-Experimental-0.3.10.zip) 和 [Held Weapon Probe 0.1.8](https://github.com/wanchudao/HELLDIVER_DGLAB/releases/download/r8-preview-20261213/Helldiver-Held-Weapon-Probe-0.1.8.zip)。每个组件只启用一份，确保 Chef 先加载。后者用于装备读数。两个组件与 DGHub 插件分开下载。
3. 在插件窗口的「数据与设备」确认日志路径，默认是 `%APPDATA%\Arrowhead\Helldivers2\helldiver_native_state.log`。选择 **仅测试识别** 即可本地模拟，不用手机或设备。即使 DGHub 有设备，本模式也只在本机计算反馈。
4. 在舰桥按 **F9**，在 `native state monitor` 下开启 **Diagnostics**。进入任务后核对 HP、体力、治疗针和部位状态。有新读数后按 **F8** 开始或暂停模拟反馈。点「停止读取」后可以切换模式或修改设置。
5. 要通过宿主输出，请在 DGHub 连接目标设备，检查「允许反馈输出」、预设映射和通道上限，将插件待机强度保持为 0。回到 R8 选择 **开始读取**。读数有效且设备已连接后，按 F8 手动启动。再次按 F8 暂停。关闭窗口或停用插件结束会话。

## 自定义反馈

- 停止读取，在「反馈配置 → 肢体与 DEBUFF → 自定义规则」新建规则。例如选择「右臂断伤」等于「是」，触发方式为「条件成立期间持续」，勾选启用并保存。
- 0–15 格式中，左臂、右臂、左腿、右腿和胸部分别按读数归零触发，恢复正数后解除。支持单侧、双侧、任一侧和归零部位数。正数间的变化不触发断伤，缺失读数为未知。原生部位规则不需要图标模板。旧 0–3 格式只保留腿部标记判定。旧损伤档位规则需替换条件后重新启用。
- 选择「最后通牒枪膛状态」等于「空膛」，设为持续。切换装备会保留上次确认的状态，到确认恢复、死亡、离开任务或数据失效时清除。若同时限定「当前已识别武器」，切走后这项条件会失效。
- 在「播放优先级」勾选「启用自定义播放排行」，分别拖动 A、B 的规则，越靠上越优先。实际波形由 DGHub 插件设置中的预设映射决定。缺少对应预设时该通道停止请求。
- 断流或重新连接后不会自动启动反馈。首次启用后的第一条读数也能报告死亡。数据流和配对都连续有效时，正常复活会按规则继续。

## 更新与排查

插件 ID 沿用 `helldiver_dglab_r8`。更新 0.1.0 前备份原插件与设置，用新版 ZIP 替换，保留自己的规则。插件配置在 `%LOCALAPPDATA%\HELLDIVER_DGLAB\DGHub\r8\native_settings.json`。同目录的 `logs` 保存日志。可选的画面图标模板放在 `icon_cnn\templates`。没有模板也可使用原生读数。

界面中显示的是插件请求值。DGHub 会合并多插件的请求。暂停或退出会申请本插件归零并停止续发，其他插件可能仍在输出。SDK v1 不提供设备波形缓存清空确认。如暂停、断流或断开后仍有异常输出，请停止使用并在宿主中停用插件。

本次测试覆盖软件模拟、历史游戏日志和模拟宿主。实机录像已对照右臂、单独左腿和双腿。左臂、单独右腿及胸部另做模拟验证。胸部流血按胸部归零判断，未独立监测持续扣血。未对手机、实体设备或所有 DGHub 版本完成验证。游戏更新后请先核对读数。

## 构建及来源

开发环境为 Windows x64、Python 3.14、PyInstaller、websockets、NumPy、OpenCV、Pillow 和 MSS。构建命令为 `python -B build_dghub_r8.py`。使用 `python -B -m pytest -q dghub_native experiments/native_state_monitor` 运行插件测试，SDK 集成测试只连接本机模拟宿主。共享核心来自 [R8 独立版发布提交](https://github.com/wanchudao/HELLDIVER_DGLAB/commit/a196fa3620b940b649523c9031e4deea333c357c)。

本项目为非官方社区工具。游戏端组件基于 luka189 的 NarrowHUD，免费提供并保留原许可。参见[波形来源与非商业用途声明](docs/waveform_sources.md)和成品包内的 `LICENSES`。Chef、Arsenal 和 DGHub 需另行准备。
