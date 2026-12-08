# v7 与原厂逆向研究

v7 是面向 PY32F071 的独立应用，中文 8.01.49 是其行为参考。仓库根目录的 0.2.0-exp 保留英文 8.02.16 的既有诊断和逆向路径。两个应用分别构建，具体板型、连接和实机验收应按各自文档核对。[v7 源码与用法](../../v7/README.md) · [原厂行为对照](../../v7/docs/原厂功能对照.md)

| 研究方向 | 公开资料 |
| --- | --- |
| 样本与升级边界 | [驻留 BL 8.01.10 的启动与擦写](bootloader-8.01.10.md) · [中英文原厂包、CPS 及显示差分](firmware-language.md) · [v7 升级及板型验收](../../v7/docs/升级与板型验收.md) |
| 信道、字库及持久化 | [4 MiB NOR、读取边界与 CPS 资源](nor-and-fonts.md) · [信道结构](../channel-storage.md) · [掉电日志](../../v7/docs/面板选择保存.md) |
| 频谱与广播前端 | [BK4829 柱状频谱](../../v7/docs/频谱柱状图.md) · [Si4732 FM、短波与 SSB](../../v7/docs/Si4732多波段接收.md) · [BK1080 FM](../../v7/docs/BK1080广播接收.md) |
| 机身收发与信令 | [FM 和 CW PTT、联锁与手拨信令](../../v7/docs/普通语音PTT.md) · [接收亚音](../../v7/docs/接收亚音.md) · [APRS](../../v7/docs/APRS收发.md) |
| 面板与写频 | [149 个普通设置入口](../../v7/docs/机身设置菜单.md) · [USB 普通写频](../../v7/docs/USB普通写频.md) · [蓝牙普通写频](../../v7/docs/蓝牙手机普通写频.md) · [原厂无线复制](../../v7/docs/原厂无线复制.md) |
| 定位与接收算法 | [GNSS 解析及模块配置](../../v7/docs/GNSS定位与航迹.md) · [卫星多普勒、CW/FT8 回放与时序](../../v7/docs/轨道调度与录音时序.md) |

可用 Windows 工具经 ST-Link V2 读回 PY32F071C1BT6 主 Flash，也可按 BL 或应用区取对应分区。[备份与分区写入工具](../../tools/py32f071-reader/README.md)

## 复现入口

使用 GNU Make、Arm GNU Toolchain 14.3.Rel1 与装有 [回放依赖](../../v7/requirements.txt) 的 Python。主机与 ARM 回放所需的测试录音随 `v7/tests/` 保存。

```sh
make -C v7 arm cps test verify BUILD=/tmp/k10pro-v7-si
make -C v7 arm cps test verify BK1080=1 BUILD=/tmp/k10pro-v7-bk
```

原厂差分另传自己的参考输入。下例用中文 8.01.49 运行原厂及合成外设轨迹；`NOR` 和 `V6_FONTS` 留空会跳过依赖固定私有快照的部分。历史报告中的快照哈希用于标记来源，不要求公开设备转储。[验证入口及开关](../../v7/README.md#源码与构建)

```sh
make -C v7 compare-stock BUILD=/tmp/k10pro-v7-si \
  STOCK="$PWD/reference/K10PRO_CHI_v8.01.49_publish.bin" NOR= V6_FONTS=
```

## 证据边界

公开记录使用原厂应用指令、合成外设输入和本机样本的派生结果。设备备份、官方镜像和字库资源由读者在本地提供。当前两种 v7 全开应用已在软件中验证构建与 CPS 解包，驻留引导接收、冷启动、真实射频和音频仍需按板型验收。[当前构建数据](../../v7/docs/verification/current-build.json) · [全部离线验证](../../v7/docs/验证记录.md)
