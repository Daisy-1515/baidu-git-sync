<div align="center">

<img src="docs/logo.svg" width="104" alt="">

# Baidu Git Sync

**把 Git 仓库里的工作文件，增量备份到百度网盘**

先预览再上传，断了能接着传，从不删除云端文件

[![License](https://img.shields.io/github/license/Daisy-1515/baidu-git-sync?color=1668dc)](LICENSE)
[![Python](https://img.shields.io/badge/Python-3.12%2B-1668dc?logo=python&logoColor=white)](https://www.python.org/)
[![Last commit](https://img.shields.io/github/last-commit/Daisy-1515/baidu-git-sync?color=1668dc)](https://github.com/Daisy-1515/baidu-git-sync/commits)

[快速开始](#快速开始) · [上传到网盘](#上传到网盘) · [命令行](#命令行) · [常见问题](#常见问题) · [详细说明](docs/usage.md)

<br>

<img src="docs/preview.svg" width="900" alt="界面示意：左侧填写仓库和网盘目录，右侧按目录显示已备份、有改动和新增的文件">

<sub>界面示意，文件为虚构示例</sub>

</div>

## 特性

- 🔍 **先预览，再上传**：预览只读本地文件，不联网，按目录列出哪些已备份、哪些有改动
- 🌿 **按 Git 规则挑文件**：自动跳过 `.gitignore` 忽略的内容，支持嵌套仓库
- ⏯️ **断点续传**：每传完一个文件就记录，大文件按 4 MiB 分片保存进度
- 🛡️ **不误覆盖、不删除**：云端文件在别处改过就停下来，本地删掉的文件在云端保留
- ✅ **传完就核对**：逐个比对云端的路径、大小和文件标识，少量缺件自动补传
- 📦 **小文件打包**：可以把零碎小文件另存为 ZIP，并下载回来比对 SHA-256
- 🪶 **界面很轻**：一个 Python 文件加一个网页，不需要额外的前端依赖，只在本机打开

## 快速开始

需要 [Git](https://git-scm.com/) 和 [uv](https://docs.astral.sh/uv/getting-started/installation/)。Python 和依赖由 uv 自动准备。

```sh
git clone https://github.com/Daisy-1515/baidu-git-sync.git
cd baidu-git-sync
uv run webui.py
```

浏览器会自动打开界面。添加一个本地仓库，填写网盘目录（例如 `/backup`），点「预览」就能看到会上传什么。**这一步不需要网盘授权。**

## 上传到网盘

上传前还要准备两样东西，填到界面左侧即可。

**1. 网盘授权**

按[百度网盘开放平台的说明](https://github.com/baidu-netdisk/mcp)取得 access token，粘贴到「网盘授权」。它只留在内存里，关闭程序就清除。也可以在启动前设置环境变量 `BAIDU_NETDISK_ACCESS_TOKEN`。

**2. 百度官方上传器**

4 MiB 以内的文件通过百度的 `fileupload_tool.py` 上传。把它下载到待备份目录之外：

```sh
git clone https://github.com/baidu-netdisk/mcp.git ../baidu-uploader
git -C ../baidu-uploader checkout --detach b3983d330fea79c7b72e6b7014803e1830148d2c
```

然后在「上传器」里选择 `baidu-uploader/src/baidu-netdisk/fileupload_tool.py`。上传器会收到你的授权，请先核实来源。

> [!IMPORTANT]
> 目前的测试都使用模拟网盘，尚未验证真实账号的写入限制和大规模上传。第一次使用请先拿一个不重要的仓库试。

## 工作方式

```mermaid
flowchart LR
    A[Git 仓库] -->|git ls-files| B[预览]
    R[(本地上传记录)] --> B
    B -->|新增或有改动| C[上传]
    C --> D[百度网盘]
    C -->|逐个登记| R
    D -->|核对| R
```

仓库的目录名会保留，例如 `notes/README.md` 存到 `/backup/notes/README.md`。

## 命令行

界面里的操作都对应同一个脚本，也可以直接使用：

```sh
# 预览，不联网
uv run Sync-ResearchGit.py --root ./my-project --remote /backup --check

# 上传，会写入百度网盘
uv run Sync-ResearchGit.py ../baidu-uploader/src/baidu-netdisk/fileupload_tool.py --root ./my-project --remote /backup --upload-only
```

| 参数 | 作用 |
| --- | --- |
| `--check` | 离线预览，也是默认行为 |
| `--upload-only` | 上传新增和有改动的文件，默认同时传 4 个 |
| `--verify` | 只核对云端，不上传 |
| `--verify --repair-receipts` | 文件标识变化时下载比对，内容相同才更新本地记录 |
| `--pack-small --check` | 预览小文件打包 |
| `--pack-small --upload-only` | 把小于 64 KiB 的待传文件打成 ZIP 上传 |

`--root` 可以重复，一次备份多个仓库。退出码和其他参数见[详细说明](docs/usage.md)。

## 常见问题

<details>
<summary><b>会上传 <code>.git</code> 历史吗？</b></summary>
<br>

不会，只上传工作文件，包括已跟踪的和未被忽略的未跟踪文件。上传前请检查仓库里有没有密钥等私有内容。
</details>

<details>
<summary><b>本地删除的文件，云端会跟着删吗？</b></summary>
<br>

不会。云端的旧文件会一直保留，需要时请自己在网盘里清理。
</details>

<details>
<summary><b>传到一半断网或关机了怎么办？</b></summary>
<br>

重新上传即可，已完成的文件会跳过，大文件从已确认的分片继续。如果网盘的上传会话已过期，这个文件需要重传。
</details>

<details>
<summary><b>为什么提示文件突然少了一半？</b></summary>
<br>

原来有至少 100 个文件的仓库，如果现在不到一半，工具会暂停，防止误删或磁盘未挂载时继续操作。大规模整理也会触发，请先确认目录完整。
</details>

<details>
<summary><b>它能代替正式备份吗？</b></summary>
<br>

不建议只靠它。普通上传没有历史版本，ZIP 没有加密。重要数据请另存一份，并实际试过恢复。更多限制见[使用边界](docs/usage.md#使用边界)。
</details>

## 开发

```sh
uv run --no-project --python 3.12 --with-requirements requirements.txt python -B -m unittest discover
```

测试使用临时仓库和内存网盘，不需要账号。

## 致谢与许可

设计上参考了 [rclone](https://rclone.org/)、[restic](https://restic.net/)、[Mutagen](https://mutagen.io/) 等项目，完整来源见 [THIRD_PARTY.md](THIRD_PARTY.md)。

代码按 [MIT](LICENSE) 发布。本项目独立维护，与百度没有关联。
