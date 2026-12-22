---
title: "节约 Token 的 Agent 神器：CodeMode"
date: 2026-11-26T11:30:00+08:00
slug: fx-codemode-design
summary: 模型不再一个一个调工具，而是写一段 JS 丢进沙箱一次跑完，只把最终结果拿回来。这篇讲 CodeMode 的概念、实现（sandbox、预算、权限、结果回收、找工具）和五条局限。
tags: ["AI", "agent", "CodeMode", "QuickJS", "工具编排"]
description: CodeMode 科普与实现拆解：QuickJS 沙箱三道围栏、预算夹逼、同一道权限安检、两个出口与诚实截断、按需找工具，以及省 token 的五条代价。
ShowToc: true
comments: false
---

## 什么是CodeMode？

在 2025-09，Cloudflare发表了[《Code Mode: the better way to use MCP》](https://blog.cloudflare.com/code-mode/)文章，首次提出了CodeMode的概念，
随后11月，Anthropic也发表了文章[《Code execution with MCP》](https://www.anthropic.com/research/code-execution-with-mcp)，平行探索了这一思路。

随后，Pi 在1.0版本首次将这一思路落地到harness中，作者也专门写了篇文章[《What is Codemode》](https://lucumr.pocoo.org/2026/10/6/codemode/)介绍了这个概念。

平时模型是一个一个调工具，每调一次就要等一轮回复；
codemode 让模型写一小段 JavaScript，把要调的工具串成一段脚本，丢进沙箱一次跑完，只把最终结果拿回来。
省的是来回轮次和塞满上下文的中间垃圾。

### 没codemode时

模型想「读文件 A，再 grep B，再跑个命令」，它得：
1. 发一次 read_file 调用，停下，等结果回来
2. 看到结果，再发 grep 调用，停下，等
3. 看到结果，再发 run_command，停下，等

每一步都是一轮完整的模型往返。三步就是三轮。而且每一步的原始结果（可能几千行）全塞进对话上下文，越堆越大。

### 有codemode时

```javascript
const a = await tools.read_file({ path: "A" });
const b = await tools.grep_files({ pattern: "x" });
const r = await tools.call("run_command", { command: "..." });
text(总结这三步的结果);
```

这段脚本丢进一个 JS 沙箱（fx 用的是 QuickJS），里面的 tools.read_file / tools.call 就是平时那些工具。脚本一次跑完三步，模型只拿回最后 text() 里那句总结。三轮变一轮，中间几千行原始输出不进上下文。

![codemode 把三轮工具往返压成一次脚本执行](/images/codemode-intro/flow-overview.png)

Pi开启Codemode的效果如下：

![Pi 开启 codemode 的效果](/images/codemode-intro/pi-codemode-effect.png)

先展示codemode的token消耗

![codemode 的 token 消耗](/images/codemode-intro/token-usage.png)

笔者基本每天都在相似程度工作量的AI coding，我在17号关闭了codemode做下对照，结果token数量直接起飞了。

![关闭 codemode 当天的 token 对照](/images/codemode-intro/token-compare.png)

## CodeMode是如何实现的？

前面我们看到，codemode 把 N 次工具往返压成一次脚本执行，省下了轮次和上下文。
但一个问题会立刻冒出来：让模型自己写代码、还要真的跑起来，这安全吗？
它会不会删我的文件、把我的密钥发出去、或者写个死循环吃光内存？

这正是实现要回答的第一个问题：答案不是「相信模型」，而是「不信任也照样能用」。
模型写出的代码被关进一个隔离笼子，碰不到笼外任何东西。这个笼子叫 sandbox，是整套设计的地基。

![sandbox：只能进、不能乱出的隔离执行环境](/images/codemode-intro/sandbox.png)

### 笼子（sandbox）

sandbox 是一个「只能进、不能乱出」的隔离执行环境。
模型写的代码在里面跑，碰不到外面的文件系统、网络、内存。

### 笼子长什么样？

Go
```go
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

笼子选项要满足三件事：能被严格限流、能随时掐断、足够轻。

QuickJS 恰好都占：它是个几万行的 C库，嵌进Agent就能跑，内存和时间上限由Agent直接设定，一个中断回调就能把死循环掐停。它没有标准库里的文件系统、网络、子进程——这些「危险能力」压根不存在，不用费心去禁。

Python 沙箱难就难在反面。Py 太强大了：os、subprocess、ctypes、反射、import，逃逸面大得惊人。
要在Python 里造一个真隔离的笼子，最后往往还是得靠操作系统级隔离（seccomp、容器、独立进程），那已经不是「语言内沙箱」，而是另一套重基建。

还有一层顺手的理由：主流模型最擅长写的是 JavaScript/TypeScript，训练语料里代码量最大。

Pi 就采用了 QuickJS 这个轻量 JS 引擎来当笼子，非常合理。

### 从工具调用到一段程序

平时模型调工具，交来的是一条结构化指令：调哪个工具、参数是什么。
codemode 不同。它交来一段完整代码，外加写在开头的一小段预算声明。

这个区别是整节的起点。
Agent收到的不再是「帮我读个文件」，而是「这是一段会自己决定读哪些文件的程序，请把它跑起来」。
形态变了，处理的第一步也跟着变：先看清它声明了什么、有没有越界。

### 输入长啥样？

JavaScript
```javascript
input = {
    script: "...一段 JS 代码...",
    options: {            # 写在脚本开头的 @options 头
        timeout: 30s,
        output_cap: 1MB,
    },
}
```

script 是要执行的代码本体，这是模型直接生成的。
options 是模型对这段代码的资源预期：约要跑多久、会带回多少输出，它不是命令，是审批材料。

### 预算：声明夹进硬上下界

Agent拿到声明后做的第一件事，是把它夹在允许的范围内：

Python
```python
budget.timeout    = clamp(input.options.timeout,    min=1s,  max=5min)
budget.output_cap = clamp(input.options.output_cap, min=..., max=1MB)
```

为什么要夹？因为声明归声明，天花板归天花板。
模型说「我要跑 10 分钟」，Agent最多给 5 分钟；模型说「我不限时」，Agent仍按默认 30 秒兜底。
上一节那三道围栏焊死在笼子上。
这一步还有个好处：失败时能说清超的是哪个预算。
超时了，Agent能告诉模型「你声明的 30 秒到了」还是「Agent的 5 分钟上限到了」，模型据此知道该缩脚本还是该拆任务。

### 投进笼子
校验通过，agent把脚本和核定后的budget一起交给 sandbox：

```javascript
result = sandbox.run(input.script, budget, cancel_token)
```

注意第三个参数 cancel_token。
它不是新开关，而复用主程序同一个取消信号。
用户按 Escape，走和取消普通工具完全相同那条路，这避免了「外面以为停了、里面还在跑」的两套平行世界。

到这里，脚本已经进了笼子开始跑。
但它在笼子里不会安分地只算数——它要读文件、要跑命令，要伸手去够真实工具。而笼子唯一的出口是Agent递进去的工具函数。
下一节就看这道出口上的安检：脚本调工具时，如何仍然走完和平时一模一样的权限审查。

### 过安检
读到这里，一个疑虑应该已经憋了很久：平时模型调一个工具，agent 要审一道；
现在模型写一整段脚本，里面想调多少工具就调多少，这是不是等于给了它一条绕过审查的后门？

![脚本里的每次工具调用仍走同一道权限审查](/images/codemode-intro/admission.png)

### 出口只有一个
上一节说过，笼子唯一的出口是Agent递进去的工具函数。
脚本想读文件、想跑命令，只能调 tools.call，除此之外没有别的路——没有网络、没有文件系统、没有自己开门的能力。
这个「唯一」是关键。
如果脚本有一百种方式碰到真实世界，你得在一百个地方设卡，漏一个就是洞。
但现在只有一扇门，守住这扇门就守住了一切。

### 同一道关卡

Bash
```bash
function tools.call(name, args):
    request = build_admission_request(
        name, args,
        origin = "codemode",      # 标明这次调用来自脚本
    )
    decision = permission_pipeline(request)   # 和直接调用同一条管线
    if decision.denied:
        return { denied: true, reason: decision.reason }
    return execute_tool(name, args)           # 放行后才真正执行
```

这里需要注意两点。

- permission_pipeline 不是为脚本新写的简化版，就是平时那道审查。配置里的允许/拒绝规则、会话已存授权、需人确认事项，都照样生效。
- 每次嵌套调用都带上 origin="codemode" 这个来源标记，审查方知道「这是脚本里发起的」，可以据此做特殊判断，但绝不会因此免审。

换句话说，脚本只是把几次调用打包进一段代码。它改变agent调用的组织方式，不改变agent授权方式。该审的一道不少。

### 被安检拒接了咋整？
安检说不行，tools.call 就返回一个带原因的拒绝，脚本拿到后可以自己决定换条路还是停下。
它不会偷偷绕过去重试，也不会因为「我在脚本里」就获得特权。
拒绝就是拒绝，和直接调用被拒一模一样。

这里有个容易忽略的细节：审查可能要等人点确认，这一等就会占用脚本的时间预算。
所以 agent 需要把「等人」和「命令本身能跑多久」分开算——等你点击按钮的时间，不算进命令的执行时限。
否则你犹豫十秒，命令还没跑就被判超时，那就思密达了。

### 回收大结果
前面说过 codemode 省 token。
但省在哪？一个常见的误解是「把输出压缩了」---- No No No。

真正发生的事更干脆：脚本在笼子里折腾出的大量中间产物，压根没回到上下文里。

举个例子。
脚本读了二十个文件、grep 出几百行匹配、跑了一条命令打印上千行日志。
这些原始内容全都留在沙箱内部。
最终回到模型上下文的，只有脚本主动挑出来、明确说「我要」的那点东西。

![只有 text 与 console 两个出口回到上下文](/images/codemode-intro/capture.png)

### 只有两个出口

```javascript
return {
    text:    script.text(),      # 脚本显式声明要带回的正文
    console: script.console(),   # 脚本打印的日志
```

脚本能送回上下文的路子，只有这两路。
text 是它认定有用的结果，console 是运行日志。
其余一概不带回。
原始数据、临时变量、读进来却没派上用场的文件内容，全留在笼子里。

这就是经济学的核心。
普通工具调用是把整个输出原样塞回上下文，几千行就是几千行。
codemode 让脚本先在笼子里消化，只把结论递出来。中间过程越庞大，省得越多。

### 截断是诚实的
两条出口也不是无限的。
Agent 给它们设了一个捕获上限。
超出的部分会被丢掉，但Agent会如实记下丢了多少字节，连同上限一起告诉模型。

```javascript
result = {
    text: "...", console: "...",
    text_dropped_bytes: 12345,    # 被截掉多少，明说
    capture_limit_bytes: 1MB,
}
```

为什么要明说？
因为模型需要知道「我看到的是不是全部」。

如果它带回了 2MiB 却只收到 1MiB，沉默截断会让它误以为拿到了完整结果。
把丢弃量摆出来，模型才能判断要不要换个更优的脚本重跑。

### 跨调用寄存器
有时脚本想把一个值留给下一次调用用，比如这次算好的索引、下次接着查。
codemode 提供一个键值存储：

```javascript
store("index", build_index())   # 这次写入
idx = load("index")             # 下次读出
```

语义是后写覆盖先写：同一个键，最后一次写入生效。
存储有容量上限（单值 256KiB、总量 1MiB），而且只有脚本成功跑完，这次的写入才会真正并进会话；
脚本失败或被取消，写入不落库。

### 找工具

前面四节解决了「安全地跑一段脚本」。
但还有个规模问题没碰：工具可能有几千个。
若把每个工具的名字、参数、说明全塞进提示，光这份「菜单」就吃掉上百万 token。
还没干活，上下文先被菜单占满。

[Cloudflare 测过](https://blog.cloudflare.com/code-mode/)自家两千多个端点：全量塞入约 117 万 token，按需检索后降到约一千。
那Cloudflare是如何实现的呢？

![按需检索工具：先搜再看](/images/codemode-intro/tool-search.png)

### 如何科学点菜？
codemode 不把菜单全摊开，而是给模型两个动作：先搜，再看。

```javascript
matches = searchTools("读文件相关的工具")   # 第一步：按意图搜，返回少量候选
schema  = describeTool(matches[0])        # 第二步：看中哪个，取它的完整说明书
```

searchTools 按名字、参数、描述去匹配整个工具面，默认只回最相关的几条。
模型不用读完几千个工具，只需扫一眼几个候选。
挑中一个，再用 describeTool 取它完整的 name、description、parameters。

这就是「按需」二字的全部含义：平时提示里只有搜索能力本身，具体工具的详细说明书，用到才取。

### 目录也要预算的！

那一开始到底给模型看什么？一份精简目录，而且这份目录本身也有字节预算。
agent 把工具分层：少数几个最常用的常驻列出，其余按优先级排，预算不够就裁掉低优先级的。
换句话说，连「菜单的摘要」都不是无限的。
agent 会量着上下文给，绝不让目录本身变成新的负担。

## 那么CodeMode节约Token的代价是什么呢？

工程中没有什么策略是只有收益而没有代价的，CodeMode的极致省油也一定会带来一定副作用，经过笔者几个月的实践体验，发现了如下这些局限性。

![codemode 的五条局限](/images/codemode-intro/tradeoffs.png)

**1. 能调的工具是有限的**
sandbox不是想调什么就调什么。
大部分 agent 的 sandbox 都会有个放行工具的白名单。
这是「唯一出口」原则的代价。
出口越少越安全，但也意味着脚本的能力被框死在这几样里。
有时候在非codemode下轻松解决的事情在codemode中会反复折腾。

**2. 一次只跑一段，且是同步的**
sandbox 同一时刻只处理一段脚本。
更关键的是，脚本里每次调工具都可能阻塞：等权限确认、等命令跑完。
这段时间调用方一直停在执行里，别的事插不进来。
换句话说，codemode 不是并发加速器。
它省的是「模型与Agent之间的往返轮次」，不是「工具本身的执行时间」。
二十个文件该读多久还读多久，只是不用每读一个就回模型那里报一次到。

**3. 取消不等于回滚**
按 Escape 能掐停脚本，但已经跑完的子调用，副作用保留。
文件读过就不会变回未读，命令跑过就不会撤销，内容写下就不会消失。
这不是疏忽，是分布式系统的常识：你只能停止未来，不能抹掉过去。
但它提醒我们，一段会改东西的脚本，中途取消可能留下半成品。
要原子性，得靠脚本自己或外部事务，sandbox 不能保证这一点。

**4. 存储和输出都有硬上限**
跨调用存值有容量限制：单个值最多 256KiB，总量最多 1MiB，超了就报错。
带回上下文的输出也有捕获上限，超出截断。
在处理一些特殊任务时，经常发现因为输出截断反复调整脚本的情况，反而拖累了效率。
这些上限保护Agent不被撑爆，但也意味着 codemode 不适合搬运海量数据。

**5. 笼子里没有真实世界**
sandbox 没有网络、没有文件系统、没有定时器。脚本碰不到真实世界。
一切对外动作都得经 tools.call 那道受检的门。
这是安全的根基，也是束缚的根源。脚本不能自己发个 HTTP 请求、不能直接写磁盘、不能起个后台计时器。
它是个纯粹的「编排者」，动手的事全交给Agent。
这也会导致部分模型在编写脚本时会缺少「大局观」，经常要撞到了sandbox的限制出错了才会调整，这个问题会随着模型能力提升得到缓解。

## 总结
回头看，codemode 做的事很朴素。
与其让模型一次次伸手要工具，不如让它写一段程序，把要做的事一口气编排好，再关进笼子跑。
笼子让它碰不到不该碰的东西，唯一出口让每次伸手都过同一道安检。
中间那些庞大的过程产物，干脆不出笼。
省下轮次和 token，是这套安排带来的副产品，不是目的。
