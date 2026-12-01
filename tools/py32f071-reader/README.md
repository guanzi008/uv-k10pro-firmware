# PY32F071C1BT6 片内 Flash 备份与分区写入

这是 Windows x64 图形工具，使用 **ST-Link V2 的 SWD** 读取 **PY32F071C1BT6**。按型号取主 Flash `0x08000000–0x0801FFFF`，128 KiB，文件为 `131,072` 字节的原始 `.bin`。[普冉数据手册](https://www.puyasemi.com/download_path/%E6%95%B0%E6%8D%AE%E6%89%8B%E5%86%8C/MCU%20%E5%BE%AE%E5%A4%84%E7%90%86%E5%99%A8/PY32F071%E7%B3%BB%E5%88%97%E6%95%B0%E6%8D%AE%E6%89%8B%E5%86%8C_V1.4.pdf)

## Windows 操作

1. 把 `py32f071-reader-win-x64.zip` 完整解压，双击 `py32f071-reader.exe`。便携包内的 `OpenOCD` 目录和 `.exe` 放在同一层。[下载便携 ZIP 和 SHA256SUMS](https://github.com/guanzi008/uv-k10pro-firmware/releases/tag/py32f071-reader-2026-12-01)
2. 目标板正常供电。探针 `GND` 接目标 `GND`，`SWDIO` 接 `PA13`，`SWCLK` 接 `PA14`。若探针提供 `VTref` 检测脚，接目标板对应的逻辑电平参考。探针的电源输出和 `VTref` 按其实际标识区分。
3. 在工具内选择一个新的 `.bin` 路径，点「开始读取」。默认 SWD 时钟 100 kHz，接触不稳可选 50 kHz。旧版 ST-Link V2 可选择 HLA 兼容模式。[ST-Link Windows 驱动](https://www.st.com/en/development-tools/stsw-link009.html)
4. 软件核对 Cortex-M0+ CPUID，双读完整主 Flash。读回长度正确并且两份镜像逐字节一致后，保存文件并显示 SHA-256。日志保留探针和调试错误，便于复制排查。

「开始读取」会暂停目标 CPU，只读取主 Flash 和 CPUID。正常完成或收到可处理的读取错误后，尝试恢复读取前的运行状态。目标拒绝读取、结果不一致或全区均为同一个字节时，会保留错误日志。

主 Flash 中的整机驻留程序会随该区一起备份。芯片内部 System Memory、选项字节和机外 SPI NOR 各有独立地址范围，导出的 `.bin` 仅对应上述主 Flash。

## 单独写入 BL 或应用区

| 按钮 | 主 Flash 地址（含首尾） | 最大原始 BIN |
| --- | --- | ---: |
| 写入 BL | `0x08000000–0x08001FFF` | 8,192 B |
| 写入应用区 | `0x08002000–0x0801FFFF` | 122,880 B |

1. 点相应按钮，选该区的原始 `.bin`，或选 131,072 B 的整片备份让工具截取所选分区。文件中的初始 SP 和复位向量须与所选区匹配。若源文件是 CPS 加密升级包，先解包得到原始应用。
2. 选择一个**新文件名**保存写前整片备份。确认窗口会显示输入、目标地址和备份路径。确认后工具双读整片并保存，再进入写入会话核对目标内容。
3. 工具只处理有变化的 256 B 页。镜像不足整个分区时会保留余下的旧数据。写后读回整片，逐字节核对写入范围和其余数据。出现校验成功提示后，给目标板重新上电。

写入以原厂 `RDP`、`WRP`、`SDK` 状态为准，选项字节保持本机配置。若写入中途失败，日志会保留故障页和备份路径。开始擦写后，工具保持目标暂停，方便核对写后状态。BL 对应主 Flash 的第一个扇区，芯片 ROM 中的厂商引导位于独立地址范围。[普冉参考手册 V0.7，4.1 至 4.7](https://www.puyasemi.com/download_path/%E7%94%A8%E6%88%B7%E6%89%8B%E5%86%8C/MCU%20%E5%BE%AE%E5%A4%84%E7%90%86%E5%99%A8/PY32F07X%E7%B3%BB%E5%88%97%E5%8F%82%E8%80%83%E6%89%8B%E5%86%8C_V0.7.pdf#page=31)

## 日志里的常见阶段

| 阶段 | 核对内容 |
| --- | --- |
| 探针无法打开 | Windows 设备管理器是否识别 ST-Link V2。关闭已占用探针的调试程序，再核对 ST 官方驱动。 |
| 目标未连接或 IDCODE 错误 | 目标供电、共地、SWDIO/SWCLK 及接触是否可靠。此前 `0x0BC11477` 是 SWD 调试端口识别值。 |
| 目标可识别，Flash 读取失败 | 查看原始 OpenOCD 日志。程序会停止生成备份，读保护和通信故障需按实际设备状态区分。 |
| 窗口显示已保存 | 文件应为 131,072 B。可在 PowerShell 使用 `Get-FileHash -Algorithm SHA256` 核对同一文件。 |

## 源码与复现

Go GUI 使用标准库，目标为 `windows/amd64`。封装脚本使用 Python 3.7 或更高版本。SWD 由同包的 xPack OpenOCD 完成。[配套版本及源码来源](OPENOCD-SOURCE.md)

```sh
go test -race ./...
python3 tools/package.py /path/to/xpack-openocd-0.12.0-7-win32-x64.zip
```

封装脚本将便携 ZIP 和 SHA-256 写入本目录的 `dist/`。离线核对了读取、写前备份、分区边界、读保护和各段写保护、页操作顺序、以及写后整片读回。此版的写入仍需实机验证。

用于 UV-K10 Pro 时，实机 BL 尾页的 104 B 会在中文原厂应用启动时参与设备身份校验。请保存同一台机器读出的完整镜像及其哈希。[BL 样本与回放](../../docs/v7-research/bootloader-8.01.10.md)
