# Let's Encrypt / ZeroSSL 证书链补全

在 crt 项目目录运行，需要 requirements.txt 中的 cryptography>=50.0.2 和 httpx，无需安装 OpenSSL 命令。

```sh
python -m app.utils.certificate_chain cert.pem fullchain.fixed.pem --hostname example.com
```

输入可以是叶证书，也可以是不完整、重复或乱序的 PEM 链。输出必须是新文件，验证失败不会创建输出，不修改原文件。域名参数可省略；省略时仍检查链签名、有效期和 TLS 服务端用途。

```python
from app.utils.certificate_chain import complete_certificate_chain

result = complete_certificate_chain(pem_text, hostname="example.com")
fullchain_pem = result.fullchain_pem
print(result.missing_ca)
print(result.verify_output)
```

API 抛出 `CertificateChainError` 表示输入、下载或验证失败。可传 `timeout` 控制 HTTP 网络操作超时。

支持的路径（最左端之前均为叶证书）：

| 签发 CA | 补全路径 |
| --- | --- |
| YE1 / YE2 / YE3 | YE → Root YE（X2 交叉签名）→ X2（X1 交叉签名）→ X1 |
| YR1 / YR2 / YR3 | YR → Root YR（X1 交叉签名）→ X1 |
| R10–R14 | R → X1 |
| E5–E9 | E → X2（X1 交叉签名）→ X1 |
| ZeroSSL RSA Domain Secure Site CA | ZeroSSL RSA Domain Secure Site CA → USERTrust RSA Certification Authority |
| ZeroSSL ECC Domain Secure Site CA | ZeroSSL ECC Domain Secure Site CA → USERTrust ECC Certification Authority |
| ZeroSSL RSA DV SSL CA 2 | ZeroSSL RSA DV SSL CA 2 → Sectigo Public Server Authentication Root R46 → USERTrust RSA Certification Authority |
| ZeroSSL ECC DV SSL CA 2 | ZeroSSL ECC DV SSL CA 2 → Sectigo Public Server Authentication Root E46 → USERTrust ECC Certification Authority |
| ZeroSSL ECC DV SSL CA 3 | ZeroSSL ECC DV SSL CA 3 → Sectigo Public Server Authentication Root E46 → USERTrust ECC Certification Authority |

Let's Encrypt 路径依据 [Let's Encrypt 官方 CA 目录](https://letsencrypt.org/certificates/)；ZeroSSL 路径依据 [ZeroSSL 官方链说明](https://help.zerossl.com/hc/en-us/articles/360060198034-Legacy-Client-Compatibility-Cross-Signed-Root-Certificates) 及 Sectigo 官方公开根层级说明。ZeroSSL RSA/ECC `DV SSL CA 2` 分别经 R46/E46 再到 USERTrust 同类自签根；旧证书仍可能使用 `Domain Secure Site CA`。2026-12-08 生效的 ECC DV SSL CA 3 也经 E46，固定指纹来自 [公开 CT/CCADB 记录](https://radar.cloudflare.com/certificate-transparency/ca/3052F396441CFB0F3892B33021760BC9C821BA1F90D36309179369CDC1D04C75)。CA 3 使用叶证书 AIA 中的 Sectigo 官方公开证书地址（HTTP，下载内容必须匹配固定 SHA-256）。已知路径仅下载缺失目录证书，不跟随重定向。已知 CA 同名换证或根轮换仍需要人工审核目录。

`fullchain_pem` 包含叶证书及所需中间/交叉签名证书，末尾包含对应的官方自签根；`ca_pem` 包含中间链和该自签根，`root_pem` 是本次路径实际使用的验证信任锚。Let's Encrypt 路径末尾是 X1，ZeroSSL 路径末尾是对应的 USERTrust RSA/ECC 自签根。`chain_names` 和 `missing_ca` 包括验证根，因此缺失 X1 也会记录并下载，并放到输出链末尾。`duplicates_removed` 统计同指纹重复项，`unused_certificates` 统计未采用的其他 CA。不同签名版本不会按名称错误合并。

验证使用 [cryptography.x509.verification](https://cryptography.io/en/50.0.0/x509/verification/) 的 `PolicyBuilder`、`Store` 和服务端验证器，检查签名、有效期、服务端用途及 WebPKI 扩展约束。仅信任所选路径已固定指纹的官方自签根（X1 或 USERTrust）。全程在内存中验证，不启动子进程、不创建验证临时文件。

指定 `--hostname` 时支持具体 DNS 名称或 IP 地址，拒绝空值和通配符目标。未指定时，以证书首个 DNS/IP SAN 作为验证对象；通配符 SAN 展开为单标签测试名称。这只证明证书链有效，不代表匹配某个外部部署域名。无 DNS/IP SAN 的证书拒绝处理。新验证器使用 WebPKI 默认策略，比旧命令的扩展检查更严格。

工具提供独立 API/CLI，并已接入 DeployService.apply_deploy 的平台分发之前。独立工具不检查私钥；部署入口会额外检查本地及已加载私钥匹配。均不检查吊销状态，也不能解决云平台不支持特定算法或信任根的问题。非支持机构、无法建立可信路径、多叶证书、含私钥或其他文本的输入会明确报错。

### 新中间 CA 的自动兼容

若叶证书的签发组织为已支持的 Let's Encrypt 或 ZeroSSL，但中间 CA 名称尚未收录，优先使用输入完整链中与叶证书签名匹配的中间 CA；缺失时只请求证书 AIA 的 CA Issuers 字段中对应机构官方端点（`*.i.lencr.org/` 或 `crt.sectigo.com/*.crt`）。禁止任意地址、非标准端口、重定向，仅接受单个不超过 64 KiB 的 PEM/DER CA，最多尝试三个允许的 AIA 地址。AIA 可为 HTTP，因为下载结果不受信任，必须验证实际签名及完整 WebPKI 链。

动态兼容只支持一个新签发中间 CA，必须由同一家族已有的固定指纹上级路径签发，并完成域名、有效期和用途验证。不会信任输入自签根、系统任意根或动态修改 CA 目录。已收录的 CA 仍严格按固定指纹选链，不降级为动态模式。部署成功后沿用原有完整链文件写回机制，后续可直接复用。新上级根/新链层级仍需人工核对。

测试（测试中生成临时 CA，实际调用 cryptography 服务端验证器，不需要网络）：

```sh
python -m pytest tests/test_certificate_chain.py -q
```

验证不依赖系统 PATH 或外部命令。

## 部署前自动处理

项目自动续签后部署、手动 CLI 续签后的“仅部署”、手动证书来源，均通过正式部署入口处理一次。只读 dry-run 不下载补链或写回。自动处理针对已识别的正式 Let's Encrypt / ZeroSSL 证书，其他 CA 保留原部署行为。

写回的是本轮路径选择实际得到的 `RenewedCert.fullchain_path`（手动来源即配置的 fullchain_path），跟随符号链接到实际文件；不会另猜默认目录，也不会修改独立叶证书、独立 CA 文件或私钥文件。

链不完整时，验证成功后生成证书目录下的 `bak/原文件名.chain-随机标识.bak`，再原子替换原文件，保留换行、权限及所有者。链已完整时不下载、不备份、不写回。备份保留供人工恢复。

同一轮各云平台及 Nginx 共享更新后的内存证书，避免写回后仍上传旧链；以后再次部署读取完整链，只做验证，不再次更新文件。手动续签覆盖文件后，下一轮部署会重新检测并补齐。补链、私钥校验或写回失败时终止上传；发现源文件与加载快照不符或验证期间被外部更新时，报错要求重新加载，不覆盖外部修改。


## ZeroSSL 真实证书回归

仓库包含一组 2026-09-04 签发的 ZeroSSL ECC DV SSL CA 2 证书样本，以及对应的用户现场三证书不完整链样本。后者包含叶证书、ZeroSSL ECC DV SSL CA 2 和 USERTrust ECC 自签根，实际缺失的是 `Sectigo Public Server Authentication Root E46` 交叉签名证书。

运行：

```sh
python -m pytest -q tests/test_zerossl_chain.py
```

其中 `integration` 用例才会访问 Sectigo 官方 HTTPS CA 下载地址；默认 portable 测试不会访问公网。ZeroSSL 官方文档明确说明 ECC DV SSL CA 2 经 E46，并可通过 USERTrust ECC 根建立兼容链。
## 官方 CA 自动核对

每次进程启动立即在后台强制核对目录中受监控的 Let's Encrypt / ZeroSSL 官方证书（即使上次检查不足 30 天）；运行期间默认每 720 小时（30 天）在定时采集后核对。检查固定官方地址、SHA-256 指纹、CA 身份、有效期、上下级签名、本项目 CA 缓存指纹与主动发现。启动核对与首次采集并行，在线程池执行，不阻塞界面和首次采集，失败不阻断后续部署。配置热更新而非进程重启时不额外强制下载。

配置 `ca_catalog_check.enabled` 可关闭检查，`discovery_enabled`（默认 true）可单独关闭主动发现，`interval_hours` 控制周期（默认 720；已有显式配置继续生效），`warn_days` 默认在到期前 90 天提示，`timeout_seconds` 为每次下载的网络超时（默认 20 秒）。结果和通知状态保存到 `data/ca_catalog_check.json`，Docker 应持久化 `/app/data`。同一问题只通知一次，恢复正常仅记录 INFO 日志并清除告警去重状态（同一问题再次出现仍会告警），发送失败下一轮调度重试。

Let's Encrypt 目录内置状态作为离线回退。主动发现时读取官方页面的 active、backup、retired、expired 标记，仅以对应的官方证书链接更新本轮核对状态，不修改内置 JSON。退役或过期条目不再定期下载、检查签名或报告到期，但保留原固定指纹和历史链，实际部署仍执行有效期校验。目录、发现开关或告警阈值变化后，下一轮立即核对。

### 主动发现和本地 CA 缓存

- Let's Encrypt：读取 [官方 CA 目录](https://letsencrypt.org/certificates/) 的在用、备用、退役、过期及根证书区域；发现新证书链接后只访问官方 PEM 地址。
- ZeroSSL：读取 [CCADB 公共 PEM 年报](https://www.ccadb.org/resources) 当前及上一签发年份的记录，筛选 ZeroSSL 及相关 Sectigo/USERTrust 上级，校验实际证书 SHA-256。报告未提供 ZeroSSL 是否正在签发的生命周期状态，因此只标为 published，不凭缺失或到期猜测退役。更早年份后续首次公开的证书仍由部署时 AIA 回退发现。
- 新中间 CA 必须具备签发权限、处于有效期内，并且由同族已固定指纹的上级链签发，才写入 `data/ca_cache/discovered/<sha256>.pem`。新根、新上级和已知 CA 同名换证只告警，不自动接受。
- 已固定的官方证书核对及成功下载后缓存到 `data/ca_cache/pinned/<sha256>.pem`。启动时核查本项目缓存指纹，损坏项不参与补链，成功从官方源查到的文件原子修复。不扫描系统或用户业务 CA 目录，不改原始目录/证书文件；Docker 持久化 data 即可。
- 部署时优先使用证书自带中间 CA、其次读取已校验缓存，再按允许的 AIA 地址下载；整个叶证书及固定上级链仍须完成 WebPKI 验证。缓存不增加信任根，也不将动态发现结果写进静态目录。
- 网络错误表示核对失败，不代表证书失效。保留已有缓存，不将缺少记录解释为退役。发现数据仅供主动补链，不能代替完整吊销查询；根信任变化仍需人工审核。检查下载不会触发业务证书的补链、备份或部署。
