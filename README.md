# Singbox Ruleset

[![Build RuleSet](https://github.com/gitercn/singbox_ruleset/actions/workflows/singbox_ruleset.yml/badge.svg)](https://github.com/gitercn/singbox_ruleset/actions/workflows/singbox_ruleset.yml)

sing-box 规则集。每天把上游 [blackmatrix7/ios_rule_script](https://github.com/blackmatrix7/ios_rule_script) 的 Clash 规则转成 sing-box 的格式，同时生成 JSON 源文件和 `.srs` 二进制文件。fork 自 [senshinya/singbox_ruleset](https://github.com/senshinya/singbox_ruleset)，在它的基础上加了[排除名单](#排除名单)。

## 使用方法

### 下载地址

`rule/` 下每个目录是一个规则集，目录名就是规则集名（大小写要一致）：

| 用途 | 地址 |
|---|---|
| 推荐（jsDelivr，国内能直连） | `https://cdn.jsdelivr.net/gh/gitercn/singbox_ruleset@main/rule/<名字>/<名字>.srs` |
| GitHub 原始地址 | `https://raw.githubusercontent.com/gitercn/singbox_ruleset/main/rule/<名字>/<名字>.srs` |

把 `.srs` 换成 `.json` 就是源文件，可以直接打开看里面有哪些域名。规则集格式是 version 2，sing-box 1.10 及以上都能用。

### 常用的几个

| 规则集 | 内容 | 用法 |
|---|---|---|
| `ChinaMaxNoIP` | 国内域名（约 11 万条后缀 + 关键字）和国内 App 的进程名，**不含 IP** | 当 GeoSite-CN 用，DNS 规则和路由规则都能放 |
| `ChinaIPs` | 中国大陆 IP 段 | 当 GeoIP-CN 用，只放路由规则 |
| `ChinaMax` | `ChinaMaxNoIP` 的域名 + 一大批 IP 段（包括国内云厂商的海外机房） | 不推荐：放进 DNS 规则会让 sing-box 1.14 报 Legacy Address Filter 弃用警告，IP 段也会把部分海外服务送去直连 |

两份清单的域名部分完全一样，`ChinaMax` 多出来的域名都已经被关键字覆盖。

### 在 sing-box 里用

sing-box 1.14：

```json
{
  "http_clients": [{ "tag": "direct-client" }],
  "route": {
    "default_http_client": "direct-client",
    "rule_set": [
      {
        "tag": "GeoSite-CN",
        "type": "remote",
        "format": "binary",
        "url": "https://cdn.jsdelivr.net/gh/gitercn/singbox_ruleset@main/rule/ChinaMaxNoIP/ChinaMaxNoIP.srs"
      },
      {
        "tag": "GeoIP-CN",
        "type": "remote",
        "format": "binary",
        "url": "https://cdn.jsdelivr.net/gh/gitercn/singbox_ruleset@main/rule/ChinaIPs/ChinaIPs.srs"
      }
    ],
    "rules": [
      { "rule_set": "GeoSite-CN", "outbound": "direct" },
      { "rule_set": "GeoIP-CN", "outbound": "direct" }
    ]
  }
}
```

sing-box 1.13 及以下没有 `http_clients`，在每个规则集里写 `"download_detour": "direct"`（填一个直连出站的 tag）。

GUI.for.SingBox：在配置的规则集里添加一个**远程**规则集，格式选 **binary**，地址填上面的链接，再在路由规则里引用它。

### 多久能拿到新版本

1. **生成**：GitHub Actions 每天北京时间 03:37 跑一次。GitHub 的定时任务经常推迟几个小时。推送 `main.py`、`compile.sh`、`requirements.txt` 或工作流文件时会马上跑一次，也可以在 Actions 页面手动 Run workflow。
2. **CDN**：jsDelivr 对 `@main` 地址缓存 12 小时。工作流推送后会自动清掉 `ChinaMaxNoIP.srs` 和 `ChinaIPs.srs` 的缓存（工作流里的 `PURGE_FILES`，用了别的规则集可以加进去）。也可以手动清：浏览器打开 `https://purge.jsdelivr.net/gh/gitercn/singbox_ruleset@main/rule/<名字>/<名字>.srs`。
3. **客户端**：sing-box 按 `update_interval`（默认 1 天）检查一次更新，**重启不会强制重新下载**。想马上用上新版本：把地址里的 `cdn.jsdelivr.net` 临时换成 `fastly.jsdelivr.net` 再重启。地址一变，sing-box 会立刻重新下载。

## 排除名单

上游清单偶尔会收录不想直连的东西，比如 `ChinaMax` 里的 `stripe` 关键字、TikTok 国际版的域名。`rule/` 下的文件每次生成都会被覆盖，所以**不要手改生成结果**，把要去掉的条目写进 `main.py` 开头的排除名单：

```python
CN_EXCLUDE = {
    'domain_keyword': ['stripe'],
    'domain_suffix': ['tiktokrow-cdn.com', 'tiktoknewaccount.com'],
    'process_name': ['com.zhiliaoapp.musically'],
}
EXCLUDE = {
    'ChinaMax': CN_EXCLUDE,       # 规则集名 (rule/ 下的目录名): 要删的条目
    'ChinaMaxNoIP': CN_EXCLUDE,
}
```

### 字段

| 字段 | 删掉什么 |
|---|---|
| `domain` | 这个完整域名 |
| `domain_suffix` | 这个后缀，连同列表里它下面的子域名（`a.example.com`、`.example.com` 也一起删） |
| `domain_keyword` | 这个关键字，连同列表里**所有包含它**的域名和后缀 |
| `ip_cidr` | 从网段里扣掉这段地址（大网段会被拆开，只去掉重叠的部分） |
| `process_name` | 这个进程名或安卓包名 |

### 加一条的步骤

以"让 `example.com` 不再走直连"为例：

1. **确认它在清单里，以及是被哪一条命中的**：

   ```bash
   git pull --rebase
   sing-box rule-set match -f binary rule/ChinaMaxNoIP/ChinaMaxNoIP.srs www.example.com   # 有输出 = 命中
   grep -n 'example' rule/ChinaMaxNoIP/ChinaMaxNoIP.json                                 # 看是哪条后缀 / 关键字
   ```

2. **写进排除名单**：命中的是后缀就加到 `domain_suffix`，是关键字就加到 `domain_keyword`。只对某个规则集生效的话，单独给它写一个字典，比如 `'ChinaIPs': {'ip_cidr': ['163.181.0.0/16']}`。
3. **提交推送**：工作流会自动跑，大约 2 分钟。
4. **看构建日志**：打开 Actions 里这次构建的 Update rule-set 步骤：
   - `ChinaMaxNoIP: exclude domain_suffix example.com: removed ...` 表示删掉了。
   - `not present` 表示清单里本来就没有，可能是上游已经删了，也可能是写错了。
   - `... is still matched by ...` 是**警告**：删完之后还会被更短的后缀或别的关键字匹配到。
5. 按[上面的时间](#多久能拿到新版本)等客户端更新。

### 注意

- **关键字影响面大**：删 `domain_keyword` 时，所有包含这个词的域名都会一起删。看构建日志里 `removed` 后面列出的条目，确认没有误伤。
- **有些域名排除不了**：清单里有 `cn`、`wang` 这类整个顶级域的后缀，所以 `*.cn` 下的某个域名靠排除名单去不掉（日志会出现 `still matched` 警告）。这种情况在客户端加一条路由规则，放在 GeoSite-CN 前面。
- **写错会报错**：字段名写错，构建会直接失败；规则集名写错，日志里会有 `no rule-set with this name was generated` 警告。

## 工作流说明

- **保留历史**：生成结果有变化才追加一个 `Update rule-set 日期` 提交，没变化不提交。你的提交和规则的变化历史都会保留。
- **先拉再改**：机器人每天都可能推新提交，本地改之前先 `git pull --rebase`。
- **推送冲突自动处理**：构建期间你推了新提交，工作流会先 rebase 再推。
- **编译失败不推送**：任何一个规则集编译失败，整个任务就失败，不会推上去缺文件的结果。
- **编译用的 sing-box 版本**在工作流的 `SING_BOX_VERSION` 里。规则集格式由 JSON 里的 `version` 决定，跟这个版本无关。
- **IP-ASN 规则**需要 MaxMind 的 ASN 数据库，密钥放在仓库的 Actions secret `MAXMIND_KEY`（免费注册 MaxMind 账号可以拿到）。

### 本地生成（一般不需要）

会下载上游整个仓库的压缩包和 MaxMind ASN 数据库，然后重新生成整个 `rule/` 目录：

```bash
python3 -m venv venv && . venv/bin/activate
pip install -r requirements.txt
MAXMIND_KEY=<你的密钥> python3 main.py
bash compile.sh    # 需要 PATH 里有 sing-box
```

## 致谢

- [blackmatrix7/ios_rule_script](https://github.com/blackmatrix7/ios_rule_script)：规则来源
- [senshinya/singbox_ruleset](https://github.com/senshinya/singbox_ruleset)：转换脚本原作者

许可证 GPL-3.0。
