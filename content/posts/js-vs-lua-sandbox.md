---
title: "JS vs Lua 沙盒能力测试"
date: 2026-12-23T11:20:00+08:00
slug: js-vs-lua-sandbox
summary: QuickJS 漏洞持续在出，JS「语言 + async」双重契约又加重模型出错面。我强迫 AI 做了一场 JS vs Lua 沙盒对照测试：4 模型 × 12 任务，Lua 97.2% 对 JS 92.6%，差距集中在弱模型——deepseek 写 JS 仅 75%，写 Lua 回到 91.7%。AI 劝退时担心的语法坑，276 份脚本零出现：刻板印象比模型过时。Lua 赢的不是语法，是删掉了 async 整条规则负担。
tags: ["AI", "agent", "Lua", "QuickJS", "沙盒", "CodeMode"]
description: JS 与 Lua 沙盒的对照实测：QuickJS 的 CVE 与 async 心智负担、Lua 沙盒的成熟实践、4 模型 12 任务交叉测试、失败逐条验尸，以及「刻板印象比模型过时」的结论。
ShowToc: true
comments: false
---

![两个笼子：左边塞满复杂的 JS 机械，右边只有一轮轻巧的月亮](/images/lua-vs-js/cages.png)

## 背景

最近在研究沙盒的时候发现了 QuickJS 一些问题：

### 1. 有相当多的安全问题

Bellard 上游：

![QuickJS Bellard 上游 CVE 清单](/images/lua-vs-js/cve-upstream.png)

quickjs-ng 分支：

![quickjs-ng 分支 CVE 清单](/images/lua-vs-js/cve-ng.png)

CVE-2025-62494 这类类型混淆理论上可拿宿主进程代码执行，造成沙盒的逃逸。而且 Google 系统性在挖，沙盒的问题产量还会涨，防不胜防。

### 2. 心智负担

JS 契约其实是语言 + async 两件事。其中异步协议是脚本代码错误的重要原因，这点我在 session 记录扫描中有所印证。

JS 的异步是层层递进的规则，模型必须全部内化：

**规则1：欠条要兑现。** `tools.call()` 返回 Promise。如果忘写 `await`，拿到的是 Promise 对象不是文件内容。`.content` 取出 undefined，错不在当场爆，往下流几步才炸。async 错误难调试就在这：错误现场离原因远。

**规则2：函数染色（function coloring）。** 这是个深坑：

```javascript
async function cached_read(path) {   // 里面要 await → 函数必须标 async
  if (cache.has(path)) return cache.get(path);
  const res = await tools.read_file({ path });  // (这行还踩了API幻觉)
  cache.set(path, res);
  return res;
}
const a1 = await cached_read('/proj/a.txt');  // 调它的地方也必须 await
```

一个函数里只要有一处 `await`，它就得标 `async`；所有调用它的函数又得 `await` 它——异步像染料一样沿调用链向上传染。

写「函数 + 缓存」任务，模型要同时推演：缓存逻辑对不对、哪些函数被染了色、每个调用点兑现没有。

简而言之，JS 沙盒还是太强大了，JS 这个语言也太高级了。而对沙盒这个场景来说，强大 + 高级反而是一种拖累，于是我将目光转向了另外一个东西——Lua。

## 什么是 Lua 沙盒

vim 用户和游戏开发者应该很熟悉 Lua 这门语言。巴西人 1993 年造的嵌入式脚本语言，设计目标就是「塞进别的程序里当胶水」。魔兽世界插件、Neovim 配置、OpenResty/Nginx 网关——你可能没写过，但你的工具链里大概率跑过它。

### 什么是沙盒？

sandbox 是一个「只能进、不能乱出」的隔离执行环境。模型写的代码在里面跑，碰不到外面的文件系统、网络、内存。

笼子长什么样？

```text
sandbox = new IsolatedRuntime(
    memory_limit  = 64MB,      # 防吃光内存
    time_limit    = 30s,       # 防死循环
    output_cap    = 1MB,       # 防输出爆炸
    no_network    = true,
    no_filesystem = true,
)
```

这三道围栏各自防止一种失控：

| 围栏 | 防什么 | 超了会怎样？ |
|---|---|---|
| 内存上限 | 无限分配 | 到顶即停 |
| 时间上限 | 死循环 | 超时掐断 |
| 输出上限 | 海量打印 | 截断预留预算 |

Lua 有相当多沙盒实践的成功方案，例如：

| 系统 | 用途 | 沙盒设计要点 |
|---|---|---|
| Redis（EVAL/Functions） | 用户脚本操作数据库 | 只开 base/table/string/math/cjson/cmsgpack/bitop/struct；禁全局变量改写；无文件无网络，唯一出口 redis.call |
| Wikipedia Scribunto | 百万级模板执行 | 用 PHP LuaSandbox：50MB 内存 + 10 秒 CPU；模板代码全世界网民都能写——最 hostile 的用户群跑了十几年 |
| Roblox Luau | 玩家创作游戏逻辑 | 自研 Luau 方言（类型标注+性能改造），能力按 API 白名单给，客户端/服务端权限分离 |

所以使用 Lua 沙盒并不是一个新思路，而是反复实践过的稳定思路。

## Lua 的刻板印象与优势

当我向 AI 提议使用 Lua 沙盒时，AI 首先是想劝退：

![AI 劝退实录](/images/lua-vs-js/ai-pushback.png)

> JS/TS 是模型训练分布绝对主流，Lua 是小语种，模型会高频写出「JS 味的 Lua」（1-based 索引、~=、..拼接、没有 continue），出错率上升会直接吃掉 codemode 的核心收益。

但是就我多年的工程经验来看，这种几十年没怎么变化的老东西才是最适合 AI 的，反而像 JS/TS 这些激烈迭代的新秀在 AI 下的能力需要存疑。

而且 Lua 沙盒的优势实在太香了：

| 维度 | JS（QuickJS） | Lua（PUC 5.4） |
|---|---|---|
| 语言面 | ES2020 全集：Proxy/async/BigInt/TypedArray/正则/iterator helpers | 核心小语言：表+字符串+闭包，无内置正则（模式匹配极简） |
| CVE 总量 | 两线约 25 个，2026 年还在出（0821/1144/3979） | OpenCVE 共 17 个，5.4 系列集中在 2020–2022（5.4.0–5.4.4），5.4.4 后未见新条目 |
| 最新高危 | 2025-09 批 5 个 High 8.8；2026-03 iterator UAF exploit 公开 | 5.4 系列最后一个是 2022-33099（luaG_runerror 堆溢出，7.5） |
| fuzz 压力 | Google 系统性在挖，产量还会涨 | 30 年老代码，被翻烂了 |

不过 Lua 也有一个缺点：无 IO 并发。JS 的 Promise.all 并行读 10 个文件，Lua 只能串行，这是 JS 唯一硬优势。

为了验证我的想法，我强迫 AI 对这两个方案做完整测试。

## 实际测试结果

测试结论先行：

- 交叉轮 Lua 97.2% 领先 JS 92.6%（105/108 vs 100/108，4 模型 × 12 任务）。AI 担心的 Lua 语法坑（1-based 索引、~= 不等号、冒号方法调用、async 惯性残留）在全部失败样本里零出现——逐条验尸，无一死于语法坑。
- Lua 的失败全是「API 契约理解错」：没取 .content、幻觉全局函数。JS 同样犯这类错，还额外多出 const 重赋值、作用域错。换语言没引入新错误类别，反而消掉了 JS 特有类别。
- 长脚本没有放大 Lua 劣势：长任务子集 JS 33/36，Lua 34/36。
- 一个待证假说：同步契约让模型只操心语言一件事；JS 要同时操心语言和 async，出错面更大。本轮 JS 败例里没有直接死于 async 的样本，这条留待后续验证。

为了保证公平，测试方案是这样设计的：

- 同一套工具后端：两语言共用同一个 shim（read_file / grep_files / list_files / run_command）。文件系统是同一个固定 fixture（/proj 下的 config.json、a.txt 等）。返回结构完全一致：{content=...} 或 {error=...}。
- 同一打分器：每个任务一个精确断言（返回值 == 预期值）。结果分四类：ok / syntax（编译不过）/ runtime（运行报错）/ semantic（跑通但结果错）。
- 系统提示对等：JS 版说明 QuickJS ES2020、无 Node/DOM、必须 await；Lua 版说明 PUC Lua 5.4、cjson 可用、tools.call 同步返回。

在保证上述原则的基础上，我设计了 12 个测试任务。a 系列是 2-4 步短链，L 系列是 5+ 步长链带自定义函数/状态，L3 专测「函数 + 缓存」。

| 任务 | 内容 | 测试点 |
|---|---|---|
| a1 | 读 config.json 解析 targets，逐文件读并数非空行 | JSON 解析 + 循环 + 计数 |
| a2 | 列目录，读每个 .txt，返回总字符数 | 目录遍历 + 字符串长度 |
| a3 | 读 pointer.txt 得路径，再读该文件返回内容字符串 | 链式依赖 + 取 .content |
| a4 | 依次试读 3 个文件，error 跳过，返回第一个成功内容 | 错误分支处理 |
| a5 | run_command 拿日志名，grep ERROR 行返回数组 | 跨工具协作 |
| a6 | 按 min_len 过滤 targets 文件返回路径数组 | 条件过滤 + 顺序保持 |
| a7 | 列目录筛 .txt，返回 {文件名: 单词数} | 字符串切分 + 表构造 |
| a8 | 从 pointer.txt 追指针最多 5 步，返回最终内容 | 循环终止条件 |
| L1 | 完整日志分析流程，组合成 4 字段报告对象 | 长链 4 工具 + 报告组装 |
| L2 | 库存核对器：tracked/untracked/total_words | 集合差 + 双表构造 |
| L3 | 带缓存的 cached_read 函数，验证缓存命中 | 函数 + 闭包状态 + 去重调用 |
| L4 | 模板渲染器：逐文件摘要行拼接 | 字符串拼接 + 首行提取 |

为了规避特定模型的能力偏差，我采用了 4 个模型（qwen4-max/MiniMax-M4/deepseek-flash/k3.2-flash）来交叉验证。最终得到的结论如下：

| 模型 | JS | Lua | 差值 |
|---|---|---|---|
| qwen4-max | 36/36 = 100% | 35/36 = 97.2% | Lua -1 |
| MiniMax-M4 | 23/24 = 95.8% | 24/24 = 100% | Lua +1 |
| deepseek-flash | 18/24 = 75% | 22/24 = 91.7% | Lua +4 |
| k3.2-flash | 23/24 = 95.8% | 24/24 = 100% | Lua +1 |
| 合计 | 100/108 = 92.6% | 105/108 = 97.2% | Lua +5 |

测试失败的详细细节如下（左边为 JS，右边为 Lua）：

| JS 败因 | Lua 败因 |
|---|---|
| const 变量重赋值（Assignment to constant variable） | cjson.decode 收到表而非字符串（没取 .content） |
| 幻觉 tools.read_file 不是函数 | 幻觉全局 read_file 函数 |
| 幻觉 tools.run_command 不是函数 | 幻觉 tools.read_file 字段（nil 调用） |
| 幻觉 tools.list_files 不是函数 | |
| 幻觉 tools.read_file 不是函数（cached_read 内） | |
| cache is not defined（作用域错） | |

关键观察：**JS 的短板集中在小体积模型**。deepseek-flash 的 JS 只有 75%。6 个失败里 5 个是幻觉工具函数：把 tools.read_file / tools.run_command / tools.list_files 直接当函数调，而不是走 tools.call。它把 JS 的「对象.方法」直觉带进了工具契约。同一个模型写 Lua 反而 91.7%，因为 Lua 契约里 tools 表只有一个 call 字段，幻觉空间更小。

长脚本子集（L1-L4）：JS 33/36，Lua 34/36。qwen4-max 的 Lua 唯一失败在 L4（把结果表直接传给 cjson.decode），是唯一一个长脚本 Lua 败例。任务长度没有放大 Lua 劣势。

## 总结

回到开头的问题：给 AI 关代码的笼子，语言是不是越强大越好？这轮测试给出的答案是反的。

测试结果有三件事值得注意：

- 差距的分水岭在弱模型：三个主流模型两边几乎打平，deepseek-flash 写 JS 只有 75%，写 Lua 回到 91.7%。你无法控制用户挂什么模型，那就选对差模型更宽容的契约。
- AI 劝退我的那些理由，例如 1-based、~=、JS 语法残留——276 份脚本里一次都没出现。**刻板印象比模型过时**：现在的模型预训练里早就有海量真实 Lua。
- 换语言没有引入新错误类别，反而消掉了 JS 特有的 const/作用域错。Lua 赢的不是语法，是没 async 这整条规则负担。
