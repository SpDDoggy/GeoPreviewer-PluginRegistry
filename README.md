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

## 目录维护

- [GitHub Actions](.github/workflows/catalog.yml) 每 6 小时检索一次 GitHub 和 Gitee，使用 `GPPlugins-` 前缀过滤公开仓库，在 GitHub 额外检索 Topic。每个查询最多读取 10 页，每页 50 条。候选列表存放于 Actions 的 `candidates` 附件，保留 14 天。访问失败的平台记录在 `unavailable`。收录只校验发布格式和包的一致性。插件由用户自行选择安装与授权。
- 官方名称前缀 `GPPlugins-official-` 保留给 [官方名单](registry/official.json) 中明确登记的仓库。官方标识由名单中的平台、所有者、仓库名与插件 ID 确定，社区元数据不能自行授予。
- 目录抓取新发现和已收录插件的最新稳定版。生成器核对 Release 标签、版本范围、附件来源、SHA-256 和安装包内部清单。安装包上限 1 GiB。下载过程不解压插件到磁盘，不执行仓库代码。同版本更换包或版本回退均被拒绝。请发布新版本来替换安装包。
- 搜索失败时继续更新已收录插件。平台不可用、校验失败或无公开 Release 时，保留同一登记项上次成功的版本，新登记项暂不展示。主动下架可在 [blocked.json](registry/blocked.json) 字符串数组中加入插件 ID 或仓库完整 URL。仅删除登记的仓库可能在下次扫描时重新收录。
- 定时任务和手动任务验证通过后，只向默认分支提交 `registry/community.json` 和 `catalog/index.json` 的变化。分支策略须允许这个工作流提交生成文件。PR 只跑测试。请限制注册名单和工作流的合并权限。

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

命令将原包与 `index.json` 写入独立输出目录，离线条目的 `download` 为同目录文件名。离线包不会被加入 Git。
