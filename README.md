# Baidu Git Sync

手动把 Git 工作目录中的文件单向备份到百度网盘。可扫描嵌套仓库，支持中断后重跑、检查已有回执，或将待传的小文件另存为 ZIP。默认只在本机预览，没有自动启动、定时任务或云端删除操作。

**适合** 希望在网盘上直接浏览工作文件，并按 Git 忽略规则挑选资料的人。公开版不上传 `.git` 历史。备份包含已跟踪和未被忽略的未跟踪文件，开始前请检查仓库内的私有资料及忽略规则。不要把密钥放进待备份目录。

## 离线试用

需要 Git、Python 3.12 和 [uv](https://docs.astral.sh/uv/)。以下命令在项目根目录运行。在 Windows 和 macOS 上请使用对应的终端路径写法。首次安装依赖需要访问软件源。

```sh
uv run --no-project --python 3.12 --with-requirements requirements.txt python -B -m unittest discover
uv run --no-project --python 3.12 --with-requirements requirements.txt python -B Sync-ResearchGit.py --root . --remote /demo --check
```

第二条命令将当前仓库作为样本。预览不读取网盘凭据、不调用网盘，也不写入上传回执。可重复传入 `--root` 指向名称不同的 Git 工作目录。目标目录用绝对网盘路径指定。预览中的 `changes` 表示与本地回执相比的差异，无法反映此时云上是否缺件。

## 手动上传

1. 选择独立的测试目录，确认账号有对应的网盘目录权限。按[百度网盘开放平台说明](https://github.com/baidu-netdisk/mcp)取得合法授权，在进程环境中设置 `BAIDU_NETDISK_ACCESS_TOKEN`。不要把令牌写进源码、命令参数或公开日志。
2. 将上游上传器放在待备份目录之外，保留其配套客户端目录。以下示例固定到参考版本。请先核实来源，上传器进程会收到你的网盘授权。
3. 把下面的 `./example-project` 换成测试用的 Git 仓库，把 `/demo` 换成获准使用的网盘目录。**带有 `--upload-only` 的命令会写入百度网盘。**

```sh
git clone https://github.com/baidu-netdisk/mcp.git ../baidu-uploader
git -C ../baidu-uploader checkout --detach b3983d330fea79c7b72e6b7014803e1830148d2c
uv run --no-project --python 3.12 --with-requirements requirements.txt python -B Sync-ResearchGit.py ../baidu-uploader/src/baidu-netdisk/fileupload_tool.py --root ./example-project --remote /demo --upload-only --workers 4
```

目标保留仓库目录名，例如 `/demo/example-project/README.md`。成功处理的文件逐个登记到本地 SQLite。中断后重新运行同一条命令。超过 4 MiB 的文件使用网盘分片接口，每片确认后保存进度。会话失效或分片校验失败可能需要重新上传该文件。

| 模式 | 操作与限制 |
| --- | --- |
| 无操作参数或 `--check` | 离线预览。即使与上传参数同用，预览也优先。 |
| `--upload-only` | 上传新增或修改的工作文件，默认并发 4。保留网盘旧路径，已管理的同名文件可以更新。 |
| `--verify` | 在线核对当前文件回执的路径、文件标识、类型和大小。未上传的变更会返回未完成。 |
| `--verify --repair-receipts` | 标识变化时回读远端内容，只有 SHA-256 相同且文件仍稳定才更新本地回执，不上传。 |
| `--pack-small --check` | 预览可归档文件数、原始字节数和预计卷数。 |
| `--pack-small --upload-only` | 将待传且小于 64 KiB 的工作文件增量另存到目标下的 `_small_packs`，每卷至多 1,000 个文件、32 MiB 原始内容。 |

## 如何判断结果

- 常规上传结束后会重新扫描并核对元数据。发现最多 100 个受管路径缺件时，再查父目录及文件列表。确认不存在的文件进入下一轮，读目录失败、目录消失、同名冲突或大规模缺失会停止。网盘未登记文件不会作为清理对象。
- 目录清空或原先至少有 100 条工作文件回执而当前数量不到一半时，工具会暂停。正常的大规模整理也可能触发保护，应先检查来源和历史记录。
- 独立 ZIP 逐卷下载并比对 SHA-256 后登记。每卷内 `__inventory__.json` 记录相对路径、长度、修改时间和内容摘要。恢复时将需要的卷下载到新目录，先校验卷的 SHA-256 与文件名，再按清单核对解压结果。常规上传与 ZIP 分别记账，交替运行可能保留两套副本。
- 公开版在用户主目录的 `.baidu-git-sync` 下按本地根目录和网盘路径隔离状态。此处包含路径、文件标识与分片会话等私人信息。一个配置仅用于一个账号，请勿跨账号复用。检查 `git-sync-summary.json` 或 `small-packs-summary.json`。异常断电可能遗留运行中记录，应重新核查。
- 常规完整运行退出码为 0 表示本次模式完成，1 表示失败或冲突，2 表示仍有待办或命令参数错误，3 表示已有写入任务，130 表示用户中断。指定 `--limit` 或 `--retry-log` 只处理子集，不能当作全量核验。

## 使用边界

本地变化按大小和修改时间筛选，保留两者的内容修改可能漏检。常规元数据核验不会逐字节下载全部文件。上传期间请避免在其他客户端同时编辑相同路径，检查和写入之间仍存在时间窗口。普通上传没有历史版本保证，ZIP 也未加密。重要数据请保留独立副本并测试恢复。

测试使用临时 Git 仓库、内存网盘和故障模拟。本版本尚未验证真实网盘写入、账号限制及大规模上传稳定性。首次使用请先试一个非关键样本。

## 来源

[来源与第三方许可](THIRD_PARTY.md) 列出上传器、设计参考、对应代码及原始许可。原创代码按 [MIT](LICENSE) 发布。
