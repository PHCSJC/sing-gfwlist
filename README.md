# sing-gfwlist

把 [gfwlist](https://github.com/gfwlist/gfwlist) 的 AutoProxy 规则转换成 **sing-box 原生 domain 规则集**（同时输出平铺文本 `dist/gfwlist.txt` 供 `brut-android` 等客户端直接加载）。

配套仓库：[sing-geoip-cn](https://github.com/PHCSJC/sing-geoip-cn)（国内 IPv4 段）、[SFA-1.14.5-cn](https://github.com/PHCSJC/SFA-1.14.5-cn)（内置两个规则集的 APK）。

---

## 为什么要转换

`gfwlist.txt` 本身是一段 **base64**，解出来是 AutoProxy 语法。sing-box 没有 AutoProxy 解析器，必须先转换成 `domain` / `domain_suffix` / `domain_keyword` 才能直接引用。

### AutoProxy → sing-box 映射

| gfwlist 写法 | 含义 | sing-box |
|---|---|---|
| `\|\|example.com` | example.com 及其所有子域 | `domain_suffix` |
| `\|http://example.com` | 仅 example.com 本身 | `domain` |
| `.example.com` | 同 `\|\|` | `domain_suffix` |
| `example.com` | 裸 token，同 `\|\|` | `domain_suffix` |
| `\|\|gle` / `\|\|goog` | 短裸 token（`< 6` 字符无点） | `domain_suffix`（避免子串误伤 `single.com`、`angle.cn`、`eagle.com`） |
| `\|\|google` | 长裸 token（`>= 6` 字符无点） | `domain_keyword` |
| `\|\|cdn*.foo.com` | 主机名通配符收敛到后缀 | `domain_suffix: foo.com` |
| `@@\|\|example.com` | 例外：不得代理 | 构建期剪除（被父域/keyword 覆盖的会在日志里提示） |
| `/regex/` | 正则 | 安全提取字面域名 → keyword / suffix |

---

## 自定义附加域名（`EXTRA_DOMAIN_SUFFIX`）

在 `build.py` 中维护了始终并入 `[domain_suffix]` 的自定义列表，自动构建不会被上游覆盖：

- `google.cn`
- `googleapis.cn`
- `gstatic.cn`

> 说明：这几个 `.cn` 域名开启了 GeoDNS，国内 DNS 会返回国内节点 IP，而国外 DNS（`8.8.8.8` / `1.1.1.1`）会返回美国 Google IP。加入 `gfwlist` 后会在代理客户端强制走远端 DNS 并通过代理访问（无需改动 `geoip-cn` IP 段）。其中 `google.cn` / `googleapis.cn` 原本也可被 `domain_keyword: google` 命中，显式固化防止上游变化；`gstatic.cn` 为新增补齐。

---

## 产出与当前规模

| 文件 | 说明 |
|---|---|
| `dist/gfwlist.srs` | sing-box 二进制规则集（约 `29 KB`） |
| `dist/gfwlist.txt` | 平铺域名列表（含 `[domain]` / `[domain_suffix]` / `[domain_keyword]` 三段，供人工核对及 `brut-android` 使用） |
| `dist/gfwlist.json` | sing-box rule-set 源码 JSON（version 3） |
| `dist/version` | 构建时间戳（UTC `YYYYMMDDHHMM`） |

当前规模（版本 `202612300337`）：

```text
domain (exact)   267
domain_suffix   4208
domain_keyword     2   blogspot / google
```

**固定下载地址：**

```
https://raw.githubusercontent.com/PHCSJC/sing-gfwlist/main/dist/gfwlist.srs
https://cdn.jsdelivr.net/gh/PHCSJC/sing-gfwlist@main/dist/gfwlist.srs
https://raw.githubusercontent.com/PHCSJC/sing-gfwlist/main/dist/gfwlist.txt
https://cdn.jsdelivr.net/gh/PHCSJC/sing-gfwlist@main/dist/gfwlist.txt
```

---

## 两个会静默搞坏列表的坑

1. **短裸关键字误伤**：`||gle` / `||goog` 若当成 `domain_keyword` 会误伤 `single.com`、`angle.cn`、`eagle.com` 等正常域名，现已改为按 `MIN_KEYWORD_LEN = 6` 限制，短 token 一律走 `domain_suffix`。
2. **路径里的通配符**：`||addons.mozilla.org/.../*.xpi` 的 `*` 在路径里，必须先隔离主机名再处理通配符，避免提取出 `xpi` 这类垃圾规则。

> 关于 `@@` 例外：受限于 rule-set 无法从父域后缀/keyword 中挖洞，被覆盖的例外（如 `@@||fonts.gstatic.com`）会在构建日志里报告 `shadowed`，如需直连请在客户端规则里把对应条目放在 `gfwlist` 之前。

---

## 更新与校验

- 上游拉取内置三源回退：`raw.githubusercontent.com` → `cdn.jsdelivr.net` → `gcore.jsdelivr.net`。
- GitHub Actions **每天 03:00 UTC（北京时间 11:00）** 自动执行一次（与 `sing-geoip-cn` 一致），也可手动 `workflow_dispatch`。
- 校验涵盖必命中站点（含 `google.cn`、`www.google.cn`、`services.googleapis.cn`、`fonts.googleapis.cn`、`www.gstatic.cn`）与必不命中误伤护栏（`baidu.com`、`single.com`、`angle.cn`、`eagle.com`、`mygoogtest.example.com` 等）。

## 本地跑

```bash
python3 build.py
./sing-box rule-set compile cache/rule-set-src.json -o dist/gfwlist.srs
./sing-box rule-set match --format binary dist/gfwlist.srs www.gstatic.cn
```
