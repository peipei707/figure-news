# figure-news 手办新品日报

每天清晨（北京时间）自动抓一次 HPOI、Good Smile 官网、Native 官网、MegaHouse 官网、KDcolle 官网、Tokyo Figure、Sofmap、HLJ、Hobby-Genki、Nin-Nin-Game、Solaris Japan、Figuya 共 12 个网站的新品和商品图片，按天汇总成表。

**最新一期：[2026-12-22](daily/2026-12-22.md)（106 件）**

**公开网页：[https://peipei707.github.io/figure-news/](https://peipei707.github.io/figure-news/)**（GitHub Pages，每天抓取后自动更新，最近 30 天）

网页把同一件商品在几个来源的记录合成一张卡片，按类型分组，可以搜索、筛选、收藏，还有一个按截订时间排的「预订」视图。

## 上次运行

2026-12-22 08:51（北京时间）

| 来源 | 结果 | 新增 | 备注 |
|---|---|---|---|
| HPOI | ✅ 正常 | 34 |  |
| Good Smile 官网 | ✅ 正常 | 23 |  |
| Native 官网 | ✅ 正常 | 0 |  |
| MegaHouse 官网 | ✅ 正常 | 0 |  |
| KDcolle 官网 | ✅ 正常 | 0 |  |
| Tokyo Figure | ✅ 正常 | 0 |  |
| Sofmap | ✅ 正常 | 1 |  |
| HLJ | ✅ 正常 | 6 |  |
| Hobby-Genki | ✅ 正常 | 18 |  |
| Nin-Nin-Game | ⛔ 被网站拦截 | 9 | robots.txt 不允许抓取 https://www.nin-nin-game.com/en/modeling-tools/276302-modeling-tools-precision-micro-tweezers-f90-mineshima-.html |
| Solaris Japan | ✅ 正常 | 14 |  |
| Figuya | ✅ 正常 | 1 |  |

## 最近 30 天

- [2026-12-22](daily/2026-12-22.md) · 106 件
- [2026-12-21](daily/2026-12-21.md) · 11 件
- [2026-12-20](daily/2026-12-20.md) · 27 件
- [2026-12-19](daily/2026-12-19.md) · 178 件
- [2026-12-18](daily/2026-12-18.md) · 73 件
- [2026-12-17](daily/2026-12-17.md) · 40 件
- [2026-12-16](daily/2026-12-16.md) · 26 件
- [2026-12-15](daily/2026-12-15.md) · 121 件
- [2026-12-14](daily/2026-12-14.md) · 73 件
- [2026-12-13](daily/2026-12-13.md) · 7 件
- [2026-12-12](daily/2026-12-12.md) · 65 件
- [2026-12-11](daily/2026-12-11.md) · 158 件
- [2026-12-10](daily/2026-12-10.md) · 105 件
- [2026-12-09](daily/2026-12-09.md) · 58 件
- [2026-12-08](daily/2026-12-08.md) · 86 件
- [2026-12-07](daily/2026-12-07.md) · 46 件
- [2026-12-06](daily/2026-12-06.md) · 68 件
- [2026-12-05](daily/2026-12-05.md) · 152 件
- [2026-12-04](daily/2026-12-04.md) · 153 件
- [2026-12-03](daily/2026-12-03.md) · 2 件
- [2026-12-02](daily/2026-12-02.md) · 125 件
- [2026-12-01](daily/2026-12-01.md) · 129 件
- [2026-11-30](daily/2026-11-30.md) · 24 件
- [2026-11-29](daily/2026-11-29.md) · 13 件
- [2026-11-28](daily/2026-11-28.md) · 68 件
- [2026-11-27](daily/2026-11-27.md) · 286 件
- [2026-11-26](daily/2026-11-26.md) · 32 件
- [2026-11-25](daily/2026-11-25.md) · 71 件
- [2026-11-24](daily/2026-11-24.md) · 75 件
- [2026-11-23](daily/2026-11-23.md) · 47 件

## 文件

- `daily/日期.md`：当天第一次出现的商品，带缩略图
- `data/items.csv`：抓到过的全部商品，一行一件，可以直接用 Excel 打开
- `thumbs/`：商品图，缩到 400×560 以内的 WebP
- `scrape.py`：抓取脚本；`.github/workflows/daily.yml`：每天定时运行
- `build_site.py` 和 `page/`：生成网页版（输出到 build/，不进仓库）
- `page/aliases.json`：作品、厂商在各个来源里的不同写法对照表，网页靠它统一成中文叫法，可以直接往里加

## 字段

| 字段 | 含义 |
|---|---|
| first_seen | 第一次抓到的日期 |
| source / id / url | 来源站 / 站内编号 / 原页面 |
| name / name_alt | 名称 / 日文原名（HPOI 提供） |
| maker / series / character | 厂商 / 作品 / 角色 |
| category / scale | 类型、产品线 / 比例 |
| price / currency / price_note | 价格 / 币种（日元、美元、欧元、人民币）/ 备注（如 HPOI 的人民币参考价） |
| release | 发售（出货）月份。Good Smile 官网只给再贩商品写，新品的月份来自其他同款来源 |
| preorder_start / preorder_end | 预订开始 / 截止 |
| status | 预订中、预订已满、现货、再贩、官网限定、旧品补录等 |
| rating / adult | HPOI 的观感等级 / 成人向标记（1 = 是） |
| size / material / sculptor / painter | 尺寸 / 材质 / 原型 / 涂装 |
| bonus / progress / extra | 特典 / HPOI 进程（开订、出荷等最新动态）/ 其他信息（如 HLJ 取消截止日、Good Smile 再贩商品的发售记录） |
| follows / wants / preorders / owned | HPOI 的关注 / 想买 / 预订 / 已入人数 |
| score / score_count / views | HPOI 评分 / 评分人数 / 访问量 |
| stats_date | 人气数据的读取日期（收录当天、第 2 天、第 7 天各读一次） |
| jan | JAN 条码 |
| image_url / thumb | 原图链接 / 缩略图路径 |

## 运行时间

定时任务在北京时间 2:23、4:17、6:07 各触发一次：哪一次先跑起来就由它抓取，后面的看到当天已经抓过就直接结束，所以每天只抓一遍；只有某个来源当次出错（不是被拒绝）时，后一次才会重抓。

排三次是因为 GitHub 的定时任务不准时，忙的时候会晚几个小时（原来只排 7:37 一次，实际拖到过 11 点和 12 点多）。

想马上抓一次：GitHub 仓库页 → Actions → daily → Run workflow。

## 抓取规矩

如实标明身份（`figure-news/0.1`），遵守各站 robots.txt，同一网站两次请求至少隔 3 秒（HPOI 按它的要求隔 5 秒；Sofmap 隔 15 秒，而且每次最多读 3 个商品页，其余只用它的列表），遇到人机验证直接跳过、不绕过，被拒绝（403、429）当次就停。

试过但没有收录的：AmiAmi、HobbySearch、Hobby Stock（列表页）会弹人机验证；Animate、Joshin、Tokyo Otaku Mode 直接拒绝程序访问；电击 Hobby 的 robots.txt 不允许抓取；CDJapan 不允许抓搜索页和图片。

## 成人向

所有来源（包括 HPOI 观感成熟、Solaris Japan 标为 NSFW、Native 18+ 等）均照常收录并抓取商品封面图，同时标注「成人向」标签，网页的「筛选」里可以一键开关隐藏。HLJ 的成人向商品需要登录并通过年龄验证才可见，匿名访问不展示。

_本文件由 scrape.py 自动生成，手动修改会在下次运行时被覆盖。_
