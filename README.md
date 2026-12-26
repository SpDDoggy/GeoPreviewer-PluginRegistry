# GeoPreviewer 扩展超市目录

[公开目录](catalog/index.json) · [官方插件](registry/official.json) · [社区插件](registry/community.json) · [反馈漏收](../../issues/new/choose)

GeoMarket 读取 `catalog/index.json` 展示已上架插件。用户也可以继续在 GeoPreviewer 中安装本地 `.gpplugin`，无需登记或修改旧包。

## 发布一个插件

1. 在 GitHub 或 Gitee 创建公开仓库，例如 `GPPlugins-Example`。建议添加 GitHub Topic `geopreviewer-plugin`。
2. 在仓库根目录保存原有 `plugin.json`、[marketplace.json](schemas/marketplace.schema.json) 和 UTF-8 编码的 `README.md`。这些展示文件可留在仓库，无需塞入安装包。展示名来自 `plugin.json`，简介取自 README 第一行正文。详情页使用版本标签下的 README，文件上限 256 KiB。
3. 通过 GeoPreviewer SDK 校验、打包并测试插件。创建与插件版本相符的稳定 Release，例如 `v1.0.0`。上传安装包与 [release.json](schemas/release.schema.json)，两个附件均须允许匿名下载。
4. 等待下一轮扫描。公开的非 Fork、未归档仓库通过自动校验后进入社区列表，无需提交申请或 PR。插件 ID 首次收录后绑定仓库，其他仓库不能覆盖。

### marketplace.json 示例

```json
{
  "schemaVersion": 1,
  "category": "data-processing",
  "tags": ["数据转换", "矢量"],
  "languages": ["zh-CN"],
  "readme": "README.md"
}
```

可选字段 `icon`、`banner`、`screenshots`、`changelog` 使用仓库相对路径。目录生成器把 README 保留为 Markdown 文本，不执行插件脚本或 HTML。

### 生成 release.json

在仓库根目录运行以下 Python 代码。将包放在 `dist/<版本>/` 中，包文件名使用英文字母、数字、点、短横线或下划线。根据实际可用功能填写宿主版本范围，最低版本包含在范围内，最高版本不包含。

```python
from pathlib import Path
import hashlib, json

manifest = json.loads(Path("plugin.json").read_bytes())
folder = Path("dist") / manifest["version"]
package, = folder.glob("*.gpplugin")
with package.open("rb") as stream:
    digest = hashlib.file_digest(stream, "sha256").hexdigest()
release = {
    "id": manifest["id"], "version": manifest["version"],
    "host": {"minVersion": "5.0.0", "maxVersionExclusive": "6.0.0"},
    "package": package.name, "sha256": digest, "channel": "stable"
}
(folder / "release.json").write_text(json.dumps(release, indent=2), encoding="utf-8")
```

### 自动生成的社区记录

```json
{
  "id": "example.convert",
  "repository": "https://github.com/example/GPPlugins-Example"
}
```

## 5.0.3 和 5.1 并行发布

同一插件沿用同一 ID，每个稳定版有自己的版本号、标签、安装包和宿主范围。GP 5.0.3 支持 API 1.1，GP 5.1 支持 API 1.2。使用 1.2 的插件在 plugin.json 中保留 apiVersion 为 "1"，将 minApiVersion 设为 "1.2"。release.json 中的 host.minVersion 至少为 "5.1.0"。包内声明与仓库标签下的 API 声明应一致。

| 插件版本示例 | 宿主范围 | 最低 API | 5.0.3 | 5.1 |
| --- | --- | --- | --- | --- |
| 1.9.0 | [5.0.0, 6.0.0) | 1.0 | 保留 | 保留 |
| 2.0.0 | [5.1.0, 6.0.0) | 1.2 | 隐藏 | 推荐 |
| 1.10.0，后发修复 | [5.0.3, 5.1.0) | 1.1 | 推荐 | 隐藏 |

目录沿用 schemaVersion 1。旧超市读取 plugins，每个 ID 只会出现一个适用 5.0.3 的最高稳定版。只有 5.1 包的插件不会出现。新版超市从 releases 中按本机版本及 API 选择最高兼容版本。发布 5.1 专用包后，请保留旧版下载附件。

注册表校验 [5.0.3 能力清单](schemas/api-1.1-capabilities.json) 和 5.1 新增的 worker.panel。未声明最低 API 时默认 1.0。未知的必需能力会阻止收录，未知的可选能力允许降级。使用 worker.panel 还须声明 API 1.2 和 worker.run，按协议提供独立进程。发布前仍需用对应宿主的 SDK 校验及运行插件。

## 静态分发

GeoMarket 1.2.1 起，普通浏览完全由静态资源提供。注册表同步任务集中读取 GitHub API，桌面端无需令牌。主动提交 Star 和打开外部链接不属于目录读取。

- `catalog/index.json` 延续 schemaVersion 1。plugins 为旧客户端保留内联 README，releases 提供各版本的包摘要、大小、宿主范围、所需 API、能力、权限、运行时和发布日期。repositories 按插件 ID 存储仓库来源、Star 数量与仅供查阅的其他发布信息。generatedAt 记录最近一次目录内容变化。
- `catalog/details/<detailSha256>.json` 按 UTF-8 文件内容摘要寻址，包含 ID、版本、仓库、包摘要、README、CHANGELOG 和发布说明。客户端核对摘要及身份后缓存。不要手改生成文件或转换换行符。发布或镜像时一并同步整个 catalog 目录。历史链接需要的文件应保留，撤回以当前索引为准。
- 目录每 6 小时刷新一次。Star 最多每 24 小时更新一次，获取失败保留旧值。可验证的附件摘要均未变时跳过重新下载。图片和 GIF 保持在各自的静态资源地址，按需读取。
- [工作流](.github/workflows/catalog.yml) 使用运行期 GitHub 令牌和 [ETag 条件请求](https://docs.github.com/en/rest/using-the-rest-api/best-practices-for-using-the-rest-api#use-conditional-requests)。令牌只发往 GitHub API，重定向和原始文件下载不携带令牌。遇到配额限制时暂停本轮 API 请求，保留已验证的版本。缓存目录位于 runner 临时区，不随目录发布。

## 目录维护

### Gitee 镜像

GitHub 是发布源。维护机上的 [mirror-gitee.ps1](scripts/mirror-gitee.ps1) 只读取 GitHub 已发布的 main、超市版本标签和经过目录核验的官方附件。脚本使用当前 Windows 用户的 Git 凭据管理器，不读取本机 GP 开发分支。默认预演，传入 `-Publish` 后才写入 Gitee。使用 `-Verify` 可以重新下载核验。

1. 先同步超市源码和对应标签。GeoMarket 从 1.2.1 开始镜像完整安装包、release.json 和 SHA256SUMS。
2. 对网络分析和空间分析，在 Gitee 目录仓库按「插件 ID-v版本」发布附件。超过 64 MiB 的包以 .part000、.part001 等文件发布。请使用 GeoMarket 1.2.2 或更新版本自动合并并核验原包。社区作者的附件保留原始下载地址。
3. 校验附件后再更新 Gitee 目录主分支。任务只做快进推送，已存在的冲突附件不会被覆盖。若中断，下一轮从已完成的附件继续。

~~~powershell
pwsh -NoProfile -File scripts/mirror-gitee.ps1
pwsh -NoProfile -File scripts/mirror-gitee.ps1 -Publish
~~~

日志和版本校验记录位于当前用户的 `%LOCALAPPDATA%\GeoPreviewer\RegistryMirror`。定时运行使用经审核的本地脚本副本。同步过程不自动执行远端提交中的脚本。

### 自动收录

- [GitHub Actions](.github/workflows/catalog.yml) 每 6 小时检索一次 GitHub 和 Gitee，使用 `GPPlugins-` 前缀过滤公开仓库，在 GitHub 额外检索 Topic。每个查询最多读取 10 页，每页 50 条。候选列表存放于 Actions 的 `candidates` 附件，保留 14 天。访问失败的平台记录在 `unavailable`。收录只校验发布格式和包的一致性。插件由用户自行选择安装与授权。
- 官方名称前缀 `GPPlugins-official-` 保留给 [官方名单](registry/official.json) 中明确登记的仓库。官方标识由名单中的平台、所有者、仓库名与插件 ID 确定，社区元数据不能自行授予。
- 每个仓库扫描最近 10 页 Release，每页 20 条，跳过草稿和预发布。核对稳定版标签、版本范围、附件来源、SHA-256 和包内 API。安装包上限 1 GiB。下载过程不解压插件到磁盘，不执行仓库代码。已验证版本复用已固定的安装包摘要和宿主范围。同一版本替换包或修改宿主范围会被拒绝。
- 搜索或下载失败时保留同一登记项的已有记录。旧目录升级后，首次成功拉取原包时补验 API 声明，验证出不兼容的旧记录会移除。完整目录上限 16 MiB，超限时停止发布。
- 在 [blocked.json](registry/blocked.json) 字符串数组中添加插件 ID 或完整仓库 URL 可下架全部版本。添加 "example.convert@2.0.0" 只撤回指定版本。撤回在下次目录刷新后生效，不删除用户已安装的插件。仅删除登记的仓库可能在下次扫描时重新收录。
- 定时任务和手动任务验证通过后，只向默认分支提交 `registry/community.json` 和 `catalog/` 的变化。分支策略须允许这个工作流提交生成文件。PR 只跑测试。请限制注册名单和工作流的合并权限。

## 本地运行

使用 Python 3.11 或更高版本和 Git，无需安装第三方库。

```sh
python -m unittest discover -s tests -v
python scripts/catalog.py discover
python scripts/catalog.py refresh
```

`discover` 在本地输出 `candidates.json`。可从 [GitHub 仓库搜索](https://docs.github.com/en/search-github/searching-on-github/searching-for-repositories)、[GitHub Release](https://docs.github.com/en/rest/releases/releases) 和 [Gitee OpenAPI](https://gitee.com/api/v5/swagger) 查看平台接口。

### 离线交付

每个源目录都需是已登记仓库的本地检出，`origin` 为对应的 HTTPS 地址。用 `--source` 指定一个或多个仓库，准备好各自的 `dist/<版本>/release.json` 和原始安装包。

```sh
python scripts/catalog.py offline --source ../GPPlugins-official-SpatialAnalysis --source ../GPPlugins-official-NetworkAnalysis --output offline
```

命令将原包、`index.json` 和 `details/` 写入独立输出目录，离线条目的 `download` 为同目录文件名。要同时提供同一插件的两个版本，可为其两个标签各准备一份检出，分别传入 --source，使用不同的安装包文件名。离线包不会被加入 Git。
