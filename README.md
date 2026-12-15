# 绝地潜兵 2 × 郊狼 · HELLDIVER DG-LAB

**[下载 R8 独立版 · 12 月 15 日更新](https://github.com/wanchudao/HELLDIVER_DGLAB/releases/download/r8-preview-20261213/HELLDIVER_R8_Preview_20261215_Support_Windows_x64.zip)**　｜　**[下载 R8 DGHub 插件 0.2.0](https://github.com/wanchudao/HELLDIVER_DGLAB/releases/download/r8-preview-20261213/HELLDIVER_DGHub_R8_0.2.0_windows_x64.zip)**　｜　[Windows x64 公开测试版与校验值](https://github.com/wanchudao/HELLDIVER_DGLAB/releases/tag/r8-preview-20261213)

血量只剩 19%，体力只剩 12%，心跳和呼吸谁先来？在 R8 里，你可以让 A 通道播心跳，B 通道播呼吸。两条规则同时生效，按 **F8** 就能一起暂停。

R8 通过游戏端组件写入的本地日志读取生命值、体力、治疗针、部位伤势和部分装备状态。你可以自己设定触发条件、波形、时长和两路优先级。首次体验可选「仅测试识别」，无需连接手机或设备。

[本次更新的 SHA-256](https://github.com/wanchudao/HELLDIVER_DGLAB/releases/download/r8-preview-20261213/HELLDIVER_R8_Preview_20261215_Support_Windows_x64.zip.sha256) · [12 月 13 日原包](https://github.com/wanchudao/HELLDIVER_DGLAB/releases/download/r8-preview-20261213/HELLDIVER_R8_Preview_20261213_Injuries_Windows_x64.zip)

## 选哪个版本

| 想要的体验 | 下载 | 需要准备 |
| --- | --- | --- |
| 直接连接官方 APP，使用 R8 桌面程序 | **[R8 独立版](https://github.com/wanchudao/HELLDIVER_DGLAB/releases/tag/r8-preview-20261213)** | Chef 和 Arsenal，两个游戏端组件已随桌面包提供 |
| 用 DGHub 管理设备，在插件窗口配置 R8 规则 | **[R8 DGHub 插件 0.2.0](https://github.com/wanchudao/HELLDIVER_DGLAB/releases/download/r8-preview-20261213/HELLDIVER_DGHub_R8_0.2.0_windows_x64.zip)** · [插件指南](https://github.com/wanchudao/HELLDIVER_DGLAB/blob/codex/helldiver-r8-dghub/README.md) | DGHub 外部插件 SDK v1、Chef 和 Arsenal，游戏端组件见下方 |
| 通过 DGHub 管理设备和波形，使用画面识别血条 | [DGHub 插件 1.0.7](https://github.com/wanchudao/HELLDIVER_DGLAB/releases/tag/dghub-v1.0.7) | DGHub 宿主，已验证版本为 1.9.7 / SDK v1 |
| 只通过画面识别血条，直接连接官方 APP | [独立版 Beta 3](https://github.com/wanchudao/HELLDIVER_DGLAB/releases/tag/main-v1.0.0-beta.3) | 按游戏画面选择显示器与 HUD 大小 |

**《绝地潜兵 2 × 郊狼 2.0》宣传片中的自定义规则、五部位伤势和 A/B 独立排序，两款 R8 都支持。** 画面识别插件 1.0.7 和独立版 Beta 3 为旧版，未包含这些功能。同一时间只运行一个输出版本。升级前请备份原程序目录和配置。

## 第一次使用 R8 DGHub 插件

1. 在 DGHub 停用旧版潜兵插件，备份已有配置。到「插件中心 → 外部插件 → 导入 ZIP」，选择 **[HELLDIVER_DGHub_R8_0.2.0_windows_x64.zip](https://github.com/wanchudao/HELLDIVER_DGLAB/releases/download/r8-preview-20261213/HELLDIVER_DGHub_R8_0.2.0_windows_x64.zip)**，启用「绝地潜兵 2 · R8 反馈」。整包直接导入，不要双击插件 EXE。
2. 已装好 R8 独立版游戏端组件的玩家可以直接复用。首次安装请退出游戏，准备 [Arsenal](https://github.com/Orbit-Studios/hd2arsenal-release/releases/latest) 和 [Chef Shared Loader 1.5.3](https://github.com/Th3chef/Chef-Shared-Loader/releases/tag/v1.5.3)，再用 Arsenal 分别导入 [Native State 0.3.10](https://github.com/wanchudao/HELLDIVER_DGLAB/releases/download/r8-preview-20261213/Helldiver-Native-State-Experimental-0.3.10.zip) 和 [Held Weapon Probe 0.1.8](https://github.com/wanchudao/HELLDIVER_DGLAB/releases/download/r8-preview-20261213/Helldiver-Held-Weapon-Probe-0.1.8.zip)。确保 Chef 先加载，组件各启用一份。
3. 在舰桥按 **F9**，打开 `native state monitor` 的 **Diagnostics**。插件窗口选择「数据与设备 → 仅测试识别」，进入任务核对读数，按 **F8** 预览模拟反馈。这个模式不会向 DGHub 请求反馈。
4. 需要实际输出时，点「停止读取」，在 DGHub 确认设备、预设和通道上限，保持本插件待机强度为 0。回到 R8 点「开始读取」，等到有效读数后按 **F8** 手动启动。再次按 F8 暂停。断流或重新配对后需要手动重新启动。

0.2.0 沿用插件 ID `helldiver_dglab_r8`。窗口显示插件请求值，DGHub 会合并其他插件的请求。详见[安装、升级与配置指南](https://github.com/wanchudao/HELLDIVER_DGLAB/blob/codex/helldiver-r8-dghub/README.md)。

## 第一次运行 R8 独立版

1. **下载桌面程序。** 将页首的独立版完整包解压到可写目录，保留 `_internal` 和 `Addons`。桌面程序已带 Python 和 Node 运行库。GitHub 的 `Source code` 供开发者使用。
2. **退出游戏，安装游戏端组件。** 准备 [Arsenal](https://github.com/Orbit-Studios/hd2arsenal-release/releases/latest) 和 [Chef Shared Loader 1.5.3](https://github.com/Th3chef/Chef-Shared-Loader/releases/tag/v1.5.3)。按 Chef 的说明安装加载器，再用 Arsenal 分别导入 `Addons` 里的两个 ZIP。确保 Chef 先加载，每个组件只启用一份。
   - `Helldiver-Native-State-Experimental-0.3.10.zip` 提供角色状态。
   - `Helldiver-Held-Weapon-Probe-0.1.8.zip` 提供当前装备状态。只看基础血量时可省略。
3. **启动桌面程序。** 双击 `HELLDIVER_Native_Test.exe`，在「数据与设备」选择「仅测试识别」。
4. **在舰桥按 F9。** 找到 `native state monitor`，开启 **Diagnostics**，关闭菜单后进入任务。舰桥上显示「等待任务」是正常现象。进入任务后用完整 HUD 核对生命值、体力、治疗针和五个部位。
5. **按 F8 开始或暂停反馈。** 「仅测试识别」下看到的是模拟输出。要修改设置或结束会话，先点「停止全部」。如需配对，在「数据与设备」选择手机所在局域网的网卡，点「连接 APP」，用官方 DG-LAB APP 扫码。

## 按自己的玩法设置反馈

先点独立版的「停止全部」或 DGHub 版的「停止读取」，再打开「反馈配置 → 自定义规则」，新建规则，选好条件、触发方式和 A/B 波形，再勾选启用并保存。下面是可自行设置的示例。

| 想收到的提醒 | 条件 | 触发方式 |
| --- | --- | --- |
| 残血心跳 | 生命值百分比低于 25% | 条件成立期间持续 |
| 体力不足 | 体力百分比低于 15% | 条件成立期间持续 |
| 只剩最后一针 | 剩余治疗针等于 1 | 进入条件时短响 |
| 右臂断伤 | 肢体与 DEBUFF → 右臂断伤等于「是」 | 条件成立期间持续 |
| 两条腿同时断伤 | 断腿状态等于「双腿」 | 条件成立期间持续 |
| 最后通牒空膛 | 最后通牒枪膛状态等于「空膛」 | 条件成立期间持续 |

**复现片中的双通道效果**，先给「残血心跳」选 A 通道的「心跳节奏」，给「体力不足」选 B 通道的「呼吸」。在「播放优先级」勾选「启用自定义播放排行」。把「残血心跳」拖到 A 通道第一位，把「体力不足」拖到 B 通道第一位，保存后重新开始读取。两路各自按顺序选择波形。

**五部位反馈**使用 0–15 格式的原生读数。左臂、右臂、左腿、右腿和胸部分别判断，归零时触发，恢复正数时解除。普通数值下降不会触发断伤。多个部位可同时触发，无需图标模板。旧损伤档位规则需替换条件后再启用。

**最后通牒空膛**在切换装备后仍保留上次确认的状态，直到确认恢复、死亡、退出任务或数据失效。要让提醒跨切换持续，只设置枪膛状态条件。额外限定「当前已识别武器」会让规则在切走时失效。

## 常见问题

**进任务后没有读数？** 确认游戏端组件已启用，并检查以下文件是否在更新。桌面程序从新记录开始读取。数据流中断后，恢复读数仍需手动启动反馈。

```text
%APPDATA%\Arrowhead\Helldivers2\helldiver_native_state.log
```

**有血量，部位却是问号？** 先检查 F9 菜单里的 Diagnostics。缺失的部位读数按未知处理。旧 0–3 格式仅支持根据腿部标记判断断腿。画面图标识别是独立选项，模板需自行提供。

**游戏更新后还能用吗？** R8 按运行时字段识别，不锁定单个游戏版本。更新仍可能改变日志格式或影响组件加载。建议先用「仅测试识别」核对读数。

**独立版实测范围**　本次公开测试版已对照右臂、单独左腿和双腿的实机录像，并用 5,549 条游戏日志回放普通和优先级两种模式。左臂、单独右腿和胸部已做模拟验证。胸部流血按胸部归零判断，未独立检测持续扣血。本轮未连接手机 APP 或实体设备复测。

**DGHub R8 验证范围**　0.2.0 已核对本机预览，并用模拟宿主测试握手、双通道、暂停、断流和重连。两批共 8,897 条游戏记录已在普通与优先级模式下回放。验证覆盖源码、模拟请求和 ZIP 内容，尚未在实际 DGHub 宿主中启动成品或连接实体设备复测。

遇到问题可[提交 Issue](https://github.com/wanchudao/HELLDIVER_DGLAB/issues/new)，请附版本、复现步骤和报错。DGHub 用户请同时注明宿主版本。分享前请移除令牌、配对二维码、个人配置和日志中的私人信息。

## 开发与旧版资料

- [R8 DGHub 插件源码和构建说明](https://github.com/wanchudao/HELLDIVER_DGLAB/tree/codex/helldiver-r8-dghub) · [插件 SHA-256](https://github.com/wanchudao/HELLDIVER_DGLAB/releases/download/r8-preview-20261213/HELLDIVER_DGHub_R8_0.2.0_windows_x64.zip.sha256)
- 12 月 15 日独立版的[源码](https://github.com/wanchudao/HELLDIVER_DGLAB/tree/c7bd8b5a69c7f7d0f065c237936767a4a5b5ac10)和[构建说明](https://github.com/wanchudao/HELLDIVER_DGLAB/blob/c7bd8b5a69c7f7d0f065c237936767a4a5b5ac10/docs/build_native_r8.md)。
- 12 月 13 日独立版的[对应源码](https://github.com/wanchudao/HELLDIVER_DGLAB/tree/r8-preview-20261213)、[构建方法](https://github.com/wanchudao/HELLDIVER_DGLAB/blob/r8-preview-20261213/docs/build_native_r8.md)和[安装与验证说明](https://github.com/wanchudao/HELLDIVER_DGLAB/blob/r8-preview-20261213/docs/releases/native-r8-preview.md)。开发中的代码位于 [R8 分支](https://github.com/wanchudao/HELLDIVER_DGLAB/tree/codex/helldiver-r8)。
- 旧版画面识别工具的 [DGHub 插件指南](docs/dghub_plugin_guide.md)、[独立版 Beta 3 指南](docs/main_official_guide.md)、[多分辨率设置与回退](docs/resolution_testing_20261017.md)和[旧版完整说明](https://github.com/wanchudao/HELLDIVER_DGLAB/blob/ab4bc8409d85f21ff6a222ab122392f9a816874e/README.md)。旧版 1440p 和 4K 适配为实验性推算。

## 来源与许可

本项目是非官方社区工具，与 Arrowhead、PlayStation / Sony、DG-LAB 无隶属关系。游戏端组件基于 luka189 的 NarrowHUD，免费分发并保留原许可。Chef 和 Arsenal 由各自作者提供。

请查看[波形来源与非商业用途声明](docs/waveform_sources.md)、[第三方说明](docs/third_party_notices.md)及包内 `Notices`、`LICENSES`。各组件遵循各自的许可，项目公开不代表获得第三方素材或商标的商业授权。

## HELLDIVERS 2 × SQUAD

在[《绝地潜兵 2》](https://github.com/wanchudao/HELLDIVER_DGLAB)里，你可以让 A 通道在血量偏低时模拟心跳，让 B 通道在体力不足时模拟呼吸。在[《Squad》](https://github.com/wanchudao/SQUAD_DGLAB)里，你可以给流血、濒死和压制（BETA）分别设置波形，驾驶员和炮手还能共享车况。

两款工具都支持 DG-LAB 郊狼设备，按你玩的游戏选择对应版本即可。

## 赛博乞讨

**你在游戏里被电，我在现实里交电费。**

如果玩得开心，欢迎请开发者喝杯咖啡。12 月 15 日更新的独立桌面版在左侧最下方增加了「赛博乞讨」，点开后可以用微信扫码赞助。所有功能免费使用。

连接设备请用「数据与设备」里的 APP 配对码。
