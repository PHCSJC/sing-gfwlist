# sing-gfwlist

把 [gfwlist](https://github.com/gfwlist/gfwlist) 的 AutoProxy 规则转换成 **sing-box 原生 domain 规则集**，供 profile 直接引用。

配套仓库：[sing-geoip-cn](https://github.com/PHCSJC/sing-geoip-cn)（国内 IPv4 段）、[SFA-1.14.5-cn](https://github.com/PHCSJC/SFA-1.14.5-cn)（内置两个规则集的 APK）。

---

## 为什么要转换

`gfwlist.txt` 本身是一段 **base64**，解出来是 AutoProxy 语法。sing-box 没有 AutoProxy 解析器，core 拿到原文件毫无用处——必须先变成 `domain` / `domain_suffix` / `domain_keyword` 才能被 profile 引用。

本仓库在 CI 里做这一次转换，手机上只加载编译好的 `.srs`。

### AutoProxy → sing-box 映射

| gfwlist 写法 | 含义 | sing-box |
|---|---|---|
| `\|\|example.com` | example.com 及其所有子域 | `domain_suffix` |
| `\|http://example.com` | 仅 example.com 本身 | `domain` |
| `.example.com` | 同 `\|\|` | `domain_suffix` |
| `example.com` | 裸 token，同 `\|\|` | `domain_suffix` |
| `\|\|goog` | 无点的 token，AutoProxy 当子串匹配 | `domain_keyword` |
| `\|\|cdn*.foo.com` | 通配符收敛到后缀 | `domain_suffix: foo.com` |
| `@@\|\|example.com` | 例外：不得代理 | 构建期从黑名单里剪掉 |
| `/regex/` | 正则 | 提取字面域名 → keyword / suffix |

---

## 两个会静默搞坏列表的坑

### 1. 例外必须剪掉，不能忽略

gfwlist 有 32 条 `@@` 例外。`@@||fonts.gstatic.com` 的存在原因是：这个域名在国内可达，走代理只会增加延迟。忽略例外，`||gstatic.com` 会把它一起吞掉，代理一挂字体就崩。

规则集本身表达不了「匹配 X 但排除 Y」，所以剪枝放在构建期做，结果写在 `dist/gfwlist.txt` 里，一眼可查。

本仓库唯一被剪掉的条目：

```
tokenplus.app  <=  @@tokenplus.app
```

### 2. 通配符可能出现在路径里，不在主机名里

`||addons.mozilla.org/firefox/downloads/file/*/ublock_origin-*.xpi` 的 `*` 在**路径**里。如果直接按 `*` 切分再取尾段，会得到一个叫 `xpi` 的"域名"，然后 keyword 匹配命中所有含 `xpi` 的 URL。

必须先隔离主机名再处理通配符。同理 `|http://*.pimg.tw/` 的主机名带通配符，此时通配符优先于 `|` 的精确锚点，应归为 `domain_suffix`。

---

## 产出

| 文件 | 说明 |
|---|---|
| `dist/gfwlist.srs` | sing-box 二进制规则集，约 29 KB |
| `dist/gfwlist.txt` | 平铺的域名列表，人工核对用 |
| `dist/version` | 构建时间戳，UTC `YYYYMMDDHHMM` |

当前规模：

```
domain (exact)   267
domain_suffix   4152
domain_keyword     4   blogspot / gle / goog / google
exceptions        32
```

`blogspot` / `goog` / `google` 是 keyword，因此 `google.com.hk`、`abc.blogspot.de` 这类无需逐条列举也会命中。

---

## 在 profile 里引用

```json
{
  "route": {
    "rules": [
      { "action": "sniff", "port": 53, "timeout": "300ms" },
      { "protocol": "dns", "action": "hijack-dns" },
      { "ip_is_private": true, "outbound": "direct" },
      { "rule_set": "proxy-domain", "outbound": "proxy" },
      { "action": "resolve" },
      { "rule_set": "geoip-cn", "outbound": "direct" }
    ],
    "rule_set": [
      {
        "type": "remote",
        "tag": "proxy-domain",
        "format": "binary",
        "url": "https://raw.githubusercontent.com/PHCSJC/sing-gfwlist/main/dist/gfwlist.srs",
        "download_detour": "proxy"
      }
    ],
    "final": "proxy"
  }
}
```

要点：

- **`proxy-domain` 必须排在 `resolve` 之前**。域名规则先判，命中就直送代理，不必解析。
- 走 `remote` 时 **`download_detour: proxy`** 不能少，否则拉规则集本身要直连 github，国内拉不到。
- 想离线可用就换 `local` + `path`，或用 SFA 定制版的做法：APK 内置一份，启动时抽到私有目录，profile 里写 `local` 指向该文件。

### 与 sing-geoip-cn 配合

`proxy-domain`（域名）负责"该走代理的站"，`geoip-cn`（IP 段）负责兜底"解析出来是国内 IP 就直连"。两个规则集互补，缺一个都会漏判。

---

## 更新

GitHub Actions 每周一、周四 03:00 UTC 自动跑一次，也可手动 `workflow_dispatch`。每次构建产出新 release，并覆盖 `dist/`。

想换频率就改 `.github/workflows/build.yml` 里的 cron。gfwlist 官方 `! Expires: 6h`，一天最多更新四次；一周两次足够。

---

## 本地跑

```bash
python3 build.py
# 需要 sing-box 可执行文件来编译
./sing-box rule-set compile cache/rule-set-src.json -o dist/gfwlist.srs
./sing-box rule-set match --format binary dist/gfwlist.srs www.google.com
```

`cache/gfwlist.b64` 会被缓存；网络不通时自动用旧副本继续构建。
