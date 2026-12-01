# OpenOCD 来源

便携包的 `OpenOCD/` 目录来自未修改的 xPack OpenOCD `v0.12.0-7` Windows x64 发行档。原 ZIP 的 SHA-256 为 `6bfd3c97135aafef8affc9af1acf34fd0e2b9ca26044506f6abd7f95b7630052`。其可执行文件、驱动脚本及发行许可随包保留，许可证在 `OpenOCD/distro-info/licenses/`。[原发布及 xPack 源码](https://github.com/xpack-dev-tools/openocd-xpack/releases/tag/v0.12.0-7) · [版本固定的构建资产](https://github.com/xpack-dev-tools/openocd-xpack/tree/v0.12.0-7/build-assets)

本工具通过独立子进程使用 OpenOCD。可执行文件嵌入本项目的 [读取配置](read-flash.cfg)，并加载发行档附带的 ST-Link 适配器定义。[OpenOCD ST-Link 配置](https://www.openocd.org/doc/html/Debug-Adapter-Configuration.html) · [OpenOCD 主 Flash 转储命令](https://www.openocd.org/doc/html/General-Commands.html)

分区写入路径使用 [write-flash.cfg](write-flash.cfg) 与 [flash-f071.cfg](flash-f071.cfg)，按 PY32F07X V0.7 参考手册的 256 B 页操作。HSI 时序参数取自芯片的 FT info0，布局与普冉 HAL 的时序初始化相同。[普冉 HAL 源码](https://github.com/OpenPuya/PY32F071_Firmware/tree/0ed2f4b4d3391eccfd4491006a30295fd78e32c2/Drivers)

随包后端报告 `0.12.0+dev-02228-ge5888bda3-dirty`。OpenOCD 基础源码提交为 `e5888bda38f4952e2ae92f7dc5b25fc9a2d1c2b3`，发行构建脚本及其依赖配置来自上方固定版本的 xPack 源码。[OpenOCD 基础源码](https://github.com/openocd-org/openocd/tree/e5888bda38f4952e2ae92f7dc5b25fc9a2d1c2b3)
