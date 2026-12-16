# Playnote 原生 ZIP 真机测试代理

Android Debug 夹具使用 Mac 局域网的 HTTPS 地址 `https://10.236.187.227:18742`。Android 连接 Wi-Fi 后即可请求目录、下载 ZIP 和调用 Runtime。现有 iOS 夹具接入同一份内存数据，可用相同的 A/B 合成身份做跨端验收。

| 地址 | 用途 |
| --- | --- |
| Mac 局域网 `:8080` | Beacon 正向代理，可配置到设备 Wi-Fi。到两个 Playnote HTTPS 夹具端口的连接按目的地址透传。 |
| Mac `127.0.0.1:8766` | Beacon 规则编辑器，通过 `/rules` 的现有场景列表和设备 IP 激活规则。 |
| Mac 局域网 `:18742` | Android Debug 专用入口，只接收配置中的 Android Wi-Fi IP 和 Mac 自身的测试请求。 |
| Mac 局域网 `:18740` | iOS Debug 专用入口，沿用现有客户端标记校验。 |
| Mac `127.0.0.1:18733` | Playnote 本地内存夹具，保存和排行数据随服务进程清空。 |

## 启动和切换

1. 本地 Runtime 在回环端口 18733 加载已评审的验收 ZIP。重启时可用以下命令，要求 Node 22.15+、已安装依赖的 Playnote `6a181183` 工作区，以及下方 SHA 对应的验收 ZIP。脚本在内存中发布合成游戏。

   ```sh
   node scripts/playnote-qa/start-fixture.mjs /path/to/playnote /path/to/acceptance.zip
   ```

   本轮验收包位于 `/tmp/playnote-zip-route.KGBXyl/qa/beacon-8080/acceptance.zip`。已运行的旧版夹具还提供回环 HTTPS 18734，Android 从目录返回的局域网地址下载 ZIP。

   Beacon 的 `playnote_native_zip_local` 场景通过显式场景头匹配该发行的精确目录、ZIP 和 Runtime 路径。
2. 在 Mac 的 Beacon 仓库根目录设置两个地址。在停止原 8080 监听后，运行以下命令恢复代理和编辑器。

   ```sh
   export PLAYNOTE_BEACON_IP=10.236.187.227
   export PLAYNOTE_ANDROID_IP=10.236.137.13
   sh scripts/playnote-qa/start-beacon.sh
   ```

3. 在同样的环境中另开一个终端启动 Android 监听。使用系统当前的 Beacon CA。Android Debug 已通过网络安全配置信任用户添加的 CA，若设备尚无该证书，可从 Beacon 编辑器获取公开证书并安装到测试设备。

   ```sh
   sh scripts/playnote-qa/start-android-lan.sh
   ```

4. 在 Mac 打开 `http://127.0.0.1:8766/rules`，在「规则配置」的场景列表选择下表的场景，再进入「规则应用」，点击「激活场景」并填入 Android 的 Wi-Fi IP。变更从下一条请求起生效。Reader 已打开时，退出并重新进入以触发目录和 ZIP 请求。
5. 使用 Community Debug 页的 `Playnote ZIP Reader`、`ZIP fixture B` 或 `ZIP fixture guest` 打开合成笔记。设备可直接连 18742，也可继续使用指向 Mac 的 Wi-Fi 代理 8080。重新打开 Reader 可发起新的目录检查。结束时点击「撤销 ZIP 注入」或重启 App。
6. 改用另一台 Mac 时更新上述 IP 和证书信任，并让 Android Debug 指向新的私有 IPv4。该构建支持已有调试属性机制 `debug.community.playnote_zip_beacon_ip`。设备允许设置该属性时可用 `adb shell setprop debug.community.playnote_zip_beacon_ip <Mac LAN IP>`，否则更新 Debug 的默认值并重建。Android Wi-Fi IP 变化后重启两段 Beacon 监听并更新允许地址。

游戏 ID 为 `d115f36c-8554-4cdc-89bd-0fc5e356bf62`，发行版本 1，ZIP SHA-256 为 `374305791aa69d440224db738fc024a33da0887023d1181bddebe84f7e24c343`。Android 夹具入口只处理该发行和六条 Runtime 操作，校验会话的游戏、版本、摘要及合成身份，操作只接受由本监听签发路径返回的会话令牌。测试场景使用本机发行和合成账号，由 Android Debug 入口提供 Reader 和 Halley 数据。

## 验收用例

| 用例 | 配置和入口 | 预期结果 |
| --- | --- | --- |
| 目录和真实 ZIP | `playnote_native_zip_happy`，A 或游客打开合成 Reader | 新目录和 ZIP 200，目录下载链接为 Mac HTTPS；实际 ZIP SHA 与目录一致。 |
| A 存档与重进 | `playnote_native_zip_happy`，A 写档、查询列表、退出并重进 | 读回同版本，旧版本写入失败。 |
| 账号 B 和游客 | `playnote_native_zip_happy`，分别从 Debug 入口打开 | B 无 A 存档，B 仍能看公共周榜且个人排名为空；游客能玩，云调用无 Runtime 命中。 |
| 周榜和跨端 | `playnote_native_zip_happy`，A 提交成绩，两端使用同一发行和账号 | 周榜列表和个人排名一致；Android 和 iOS 交叉写入、重进读回。 |
| 目录缺失 | 在编辑器选择 `playnote_native_zip_catalog_missing` | 目录返回业务 404，客户端按现有规则回落，可玩的普通包没有云权限。 |
| ZIP 损坏 | 在编辑器选择 `playnote_native_zip_zip_corrupt` | 目录摘要保持不变，返回的 ZIP 字节被修改。客户端拒绝打开，清理损坏的缓存并显示重试。 |
| Runtime 不可用 | 在编辑器选择 `playnote_native_zip_runtime_unavailable` | ZIP 正常打开。建立 Runtime 会话时返回 503，云调用报告会话失败。 |
| 已发布 H5 回归 | 撤销 Debug 注入，打开原有已发布笔记 | 通过原 Reader 打开 `WFC0577UPK175NZY`，进入已发布 H5 并完成一次交互。Beacon 的原生测试场景无请求。 |

四个场景使用现有 `rules/scenarios/`、`rules/definitions/` 和 `rules/activations.yaml`。Android 18742 入口读取同一份设备 IP 激活记录，直连和经过 8080 的 CONNECT 请求均按配置的 Android IP 查找场景。复跑正向用例前激活 `playnote_native_zip_happy`。场景切换保留 Playnote Runtime 进程、存档与周榜数据。

`playnote_native_zip_upstream` 规则的 URL 正则匹配 18742 及限定路径，通过现有目标主机和端口字段转发到 `127.0.0.1:18733`。18742 的 HTTPS 监听由启动命令维护，匹配条件、转发端口和响应覆盖均在规则中维护。故障规则排在转发规则前，勾选「请求转发前返回 Mock」，确保 503 写请求不会先写入 Runtime。损坏包使用规则的响应文件 `fixtures/playnote-corrupt.zip`，目录仍返回原始摘要。编辑器可修改正则、响应文件和转发前返回选项。

当前四个预设用于 Android 18742 入口。iOS 18740 入口沿用现有独立适配，新增预设在该入口的设备联动仍待验证。

## 既有容器和 Publish H5

在「规则配置」选中社区 Android 或 iOS 场景，点击规则的「编辑」可修改名称、说明和 URL 匹配。现有社区规则通过通用的「响应配置 JSON」编辑 `community_mock` 中的测试 ZIP、游戏 ID、包版本、容器开关和 H5 回落。平台由场景对应的测试设备决定，旧规则可保留 `platform` 限制。规则保存在 `rules/definitions/`，场景通过 `rule_ids` 引用。代理在已登记设备及测试接口范围内应用规则，ZIP 从 `rules/community_android.yaml` 指定的目录读取。修改后下一条匹配请求读取新规则，已打开的 Reader 需要重新进入。可通过「移出场景」解除绑定，或在「添加规则」中启用完整响应配置 JSON 创建规则。

Beacon 编辑器按手机 Wi-Fi IP 激活现有的 `community_android_minigame_zip_*` 或 `community_ios_minigame_zip_*` 场景。使用原有笔记入口测试竖屏、横屏、容器能力、损坏包封面和 H5 回落。`disabled` 用于容器关闭时的 H5 回归。原样验证已发布 H5 时，结束 Debug 注入并临时取消该测试设备的容器场景，在 Reader 冷启动后打开笔记，复测结束恢复原绑定。手机正向代理仍可使用 8080。

## 真机复测记录

2026 年 12 月 16 日在 Android CLS-AL00 覆盖安装 Community Debug VC10010，保留应用数据和登录。目录和 ZIP 通过 Mac HTTPS 18742 返回 200，真机缓存 ZIP 的 SHA-256 与发行一致。A 写入版本 3，重新进入读回版本 3。用版本 0 写入收到 HTTP 409，存档仍为版本 3。周榜提交 123 分，榜单和个人排名均为第 1。B 读取版本 0、空存档列表和空个人排名。游客打开 ZIP，存档与周榜调用由 SDK 返回 1004，代理无 Runtime 命中。

- `playnote_native_zip_catalog_missing` 返回业务 404，Reader 打开普通笔记包，云接口返回 `unsupported`。
- `playnote_native_zip_zip_corrupt` 触发 `digest mismatch`，设备移除损坏 ZIP 并显示重新加载。
- `playnote_native_zip_runtime_unavailable` 打开并校验原生 ZIP，存档与周榜请求返回 `session http 503`。
- 容器竖屏场景点击得分 0 → 1。临时取消 Android 的竖屏场景后，笔记 `WFC0577UPK175NZY` 加载原 Publish H5，选择「道歉」进入「重新开始」状态。原绑定已恢复。
- Beacon 与 Android、iOS 相关的 27 项代理测试通过，含地址、路由、合成身份和故障场景的回归测试。

Android 设备侧记录位于 `community-cloudsave/smoke-artifacts/catalog-route-beacon/beacon-lan-*.jsonl`。统一场景配置后，通过浏览器在现有编辑器切换四个预设，实测 18742 直连及经 8080 的 CONNECT 场景命中。Runtime 503 阻止原本可写入的操作，恢复正常场景后存档仍为版本 3，排名仍为第 1。通过 33 项代理测试及场景映射自测。本轮检查结束后恢复 Android 原有竖屏场景绑定。

代理 8080 和规则编辑器 8766 保持运行。Android Wi-Fi 的代理仍为 `10.236.187.227:8080`，旧的手机回环地址例外已清除。设备访问 18742 走 Wi-Fi，无需 USB 端口转发。临时切换地址的适用范围以测试设备的 Android 调试属性权限为准。
