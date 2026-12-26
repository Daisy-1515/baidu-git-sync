# 来源与许可

原创代码按 [MIT 许可证](LICENSE) 发布。本项目独立维护，未经百度或下列项目背书。

## 运行时依赖

普通小文件上传通过 [baidu-netdisk/mcp 的 upload_file](https://github.com/baidu-netdisk/mcp/blob/b3983d330fea79c7b72e6b7014803e1830148d2c/src/baidu-netdisk/fileupload_tool.py#L57-L186) 完成。项目以 MCP 标准输入输出协议调用外部进程。上传器及其生成的客户端由使用者另行获取，没有打包进本仓库。[上游 MIT 许可证](https://github.com/baidu-netdisk/mcp/blob/b3983d330fea79c7b72e6b7014803e1830148d2c/LICENSE) 全文附在文末。

其他依赖由使用者单独安装，分别适用上游许可。参见 [MCP Python SDK](https://github.com/modelcontextprotocol/python-sdk)、[Requests](https://github.com/psf/requests) 和 [python-dateutil](https://github.com/dateutil/dateutil)。Git 由系统提供。调用网盘服务仍需相应的账号、应用授权和目录权限。

## 设计参考

以下项目用于对照行为与设计。本项目独立实现相关逻辑，没有复制这些项目的代码或发行包。

| 参考项目 | 借鉴点 | 对应实现 |
| --- | --- | --- |
| [baidupan 上传器](https://github.com/y-itao/baidupan/blob/bb6f683d81210572bb9ed8278c64516d1060f976/baidupan/uploader.py#L25-L141) | 保存分片进度 | transfers.py 把上传会话、路径、块长和完整内容摘要绑定，禁止跨会话跳过分片。 |
| [GitDuPan](https://github.com/pengGgxp/gitdupan/blob/86561dff75540b0d1c10844f7318ed31b54a8317/src/gitdupan/core/sync.py#L124-L148) | 增量合包 | small_packs.py 生成附有逐文件清单的标准 ZIP，保留独立的散文件回执。 |
| [BaiduPCS-Rust 2.4.1](https://github.com/komorebiCarry/BaiduPCS-Rust/releases/tag/v2.4.1) | 分享同步的目标缺件处理 | Sync-ResearchGit.py 复查父目录，仅对少量确定缺失的受管文件排队。 |
| [Mutagen 安全机制](https://mutagen.io/documentation/synchronization/safety-mechanisms) · [源码](https://github.com/mutagen-io/mutagen/blob/6ccfeaaf4dfd261e59ef9aac56e3c157b62e605b/pkg/synchronization/controller.go#L1170-L1183) | 目录意外清空时暂停 | 检查各来源的工作文件数量，阈值由本项目自行设定。 |
| [panpack](https://github.com/MayMistery/panpack/blob/2135e1e3c6d97002a0d828ba02816b57a8c9e5b2/internal/audit/audit.go) | 批次核对 | 新 ZIP 先回读核对，再登记卷和成员。 |
| [rclone](https://rclone.org/commands/rclone_sync/) · [restic](https://github.com/restic/restic/blob/c1812b9fb6f13c8ca8ba9edc47af12fb32da57ca/doc/045_working_with_repos.rst) | 预演、区分元数据检查与内容回读 | 默认离线预览，明确各模式验证范围。 |

## 外部上传器许可原文

```text
MIT License

Copyright (c) 2025 baidu-netdisk

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```
