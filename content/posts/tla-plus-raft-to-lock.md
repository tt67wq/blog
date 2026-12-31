---
title: "TLA+ 入门：从 Raft 到一把锁，让 TLC 帮你验证并发设计"
date: 2026-12-31T10:30:00+08:00
slug: tla-plus-raft-to-lock
summary: Raft 的交错多到测不完，TLA+ 是另一条路：把设计写成状态机，让 TLC 穷举所有可达状态。这篇从 Raft 讲到一把三十几行的锁：正确版 3 个状态通过，把「先检查再上锁」拆开写，TLC 第 5 步就给出反例。
description: "TLA+ 入门：从 Raft 的复杂度讲到一把锁的规约，用 TLC 跑出正确版与错误版的真实输出，聊清 TLA+ 的能力边界和 AI 时代的价值。"
tags: ["TLA+", "形式化验证", "分布式", "并发"]
ShowToc: true
comments: false
---

## 一、如何保证复杂状态处理方案的正确性

Raft 是 2014 年 Diego Ongaro 和 John Ousterhout 提出的共识算法，要做的事是让一组机器对同一串操作日志达成一致。

集群一般 5 个节点：1 个 leader、4 个 follower；时间切成一段段任期（term），每个任期最多一个 leader。

写请求都走 leader，leader 把日志条目复制给 follower，多数派（5 个里 3 个）收下，这条日志就算提交。

leader 失联，follower 的选举计时器超时，任期加一、变成候选人拉票；票没过半，就等一个随机时长再选，免得一直分票。

已提交的日志不能丢，靠投票规则兜住：每个节点每个任期只投一票，而且只投日志不比自己旧的候选人。

另外还要处理成员变更和日志快照。

单看每一条都不难。

难的是它们同时跑起来：网络会延迟、丢包、重复投递；节点会重启，重启后只记得落盘的任期和投出去的那一票；选举会分票，一个还以为自己是 leader 的节点可能已经被别人顶替。

一条消息晚到 100 毫秒，两个节点就可能对「谁是 leader」「哪条日志算已提交」各持一种说法。

这类 bug 不在某个分支里，在分支之间的时序里。

测试也很难兜住。

一次测试只跑它碰到的那条路径，而可能的交错数随节点数、消息数、时间步指数增长。

Jepsen 这类工具能抓实现里的一致性毛病，但它抓的是已经写出来的系统，抓到哪一条有运气成分。

<div class="callout">

🐛 网上有句调侃：<mark>你以为你在写 Raft，其实你在写 Raft 的第 47 个 bug。</mark>

</div>

Raft 论文的标题就是《寻找一种易于理解的共识算法》，作者还做过 43 个学生的对照实验，证明它比 Paxos 好懂。

但 Antithesis 2026 年 7 月发了一篇博客，开头第一句是：尽管这篇论文以好懂著称，我们测过的每一个 Raft 实现都有 bug——HashiCorp Raft、Aeron Cluster、OpenRaft、MicroRaft，一个没跑掉。

而 Raft 已经是极少数同时有手工证明、模型检查和机械化证明的共识协议了。

MIT 6.824 的《学生指南》则把实现 Raft 时的 bug 归成四类：死锁、写错或写漏的 RPC 处理、没照 Figure 2 写、任期搞混。
<span class="src-note">来源：[Finding bugs in Raft implementations](https://antithesis.com/blog/2026/finding-bugs-in-raft-implementations)（Antithesis，2026-07-27）、[Students' Guide to Raft](https://thesquareplanet.com/blog/students-guide-to-raft/)（MIT 6.824）</span>

另一条路：在写代码之前，先把设计写成一个能穷举的形式，让机器去走所有可能的状态。

Raft 的作者 Diego Ongaro 2014 年写过一份 TLA+ 规约（[raft.tla](https://github.com/ongardie/raft.tla)，471 行，20 KB），把选举、日志复制、快照、成员变更都放了进去。

这份规约到今天还有 8 个没关的 issue（一共 12 个），比如 follower 的 commitIndex 可能变小、matchIndex 可能变小，跟论文里「只增不减」的说法对不上。

AWS 也公开过用 TLA+ 给 S3、DynamoDB 建模、把设计问题在写代码前找出来的论文（[How Amazon Web Services Uses Formal Methods](https://cacm.acm.org/research/how-amazon-web-services-uses-formal-methods/)，CACM 2015）。

## 二、TLA+ 的定义和基本内容

TLA+ 是 Leslie Lamport（2013 年图灵奖得主，Paxos 和 LaTeX 的作者）设计的一种规约语言。

名字来自 Temporal Logic of Actions，直译是「动作的时序逻辑」。

它的用法和写代码不同：不描述「怎么算」，而是用数学描述系统该怎样运行——Lamport 自己的说法是，把东西描述准确的办法，就是用简单的数学。

在 TLA+ 眼里，一个系统就是一个状态机。

几个词：

- **状态**：几个变量的取值，比如 `pc` 和 `owner` 各是什么。
- **动作**：从当前状态走到下一个状态的一条规则。`x'` 表示「下一步的 x」。
- **行为**：初始状态加一串动作，形成的一条执行路径。
- **不变式**：每个状态都必须成立的性质，比如「不会有两个进程同时持锁」。
- **规约（Spec）**：初始状态，加上所有允许的动作。

先看一个计数器的规约，只有五行：

```tla
---------------- MODULE Counter ----------------
EXTENDS Naturals

VARIABLE x

Init == x = 0
Inc  == x' = x + 1
Next == Inc

Spec == Init /\ [][Next]_x
================================================
```

`Init` 说 x 一开始是 0；`Inc` 说下一步的 x 等于旧值加一；`[Next]_x` 说每一步要么做 `Next`，要么什么都不做、x 不变；`Spec` 把两者合起来。

真写规约时不会只写计数器，但这几行把 TLA+ 的骨架都摆出来了。

配套的工具有四个。

SANY 负责解析和语法检查；TLC 是模型检查器，从初始状态出发，把能走到的状态全走一遍，看有没有违反不变式；Apalache 是另一种基于 SMT 的检查器，状态空间大的时候用；TLAPS 是证明系统，要人写证明。

<div class="callout">

⚠️ 这里要说明白：TLC 不是数学证明。

它做的是「模型检查」：把你给的常量（这里是两个进程）展开成有限状态空间，广度优先地穷举所有可达状态。

没找到反例，意思是「在这个有限空间里没有反例」。

</div>

真要数学意义上的证明，得用 TLAPS——那比写规约难十倍，多数人不这么用。

## 三、用 TLA+ 验证一把锁

场景很小：两个进程（1 和 2）抢一把锁。

要守的性质叫 `MutualExclusion`：任何时刻，最多一个进程持有锁。

<details class="impl-note"><summary>装工具（macOS）</summary>

CLI 全在一个 jar 里：[tla2tools.jar](https://github.com/tlaplus/tlaplus/releases)（v1.8.0，4.5 MB）。

需要 Java，macOS 上 `brew install openjdk` 就行；brew 装的 Java 常常不在 PATH 里，那就用绝对路径：

```sh
java -cp ~/tools/tlaplus/tla2tools.jar tlc2.TLC Lock.tla
```

想用图形界面就装 TLA+ Toolbox（Eclipse 内核，246 MB），跑本文的例子用命令行就够了。

</details>

### 状态与初始状态

```tla
EXTENDS Naturals

VARIABLES pc, owner

Init ==
  /\ pc = [i \in {1,2} |-> "idle"]
  /\ owner = 0
```

`pc` 是一个函数，进程号映射到状态：`[i \in {1,2} |-> "idle"]` 就是「1 号和 2 号都是 idle」。

`owner = 0` 表示没人拿锁。

`Init` 规定了初始状态。

### 拿锁和放锁

```tla
Acquire(i) ==
  /\ pc[i] = "idle"
  /\ owner = 0
  /\ pc' = [pc EXCEPT ![i] = "hold"]
  /\ owner' = i

Release(i) ==
  /\ pc[i] = "hold"
  /\ pc' = [pc EXCEPT ![i] = "idle"]
  /\ owner' = 0
```

`/\` 是「并且」。

`Acquire(i)` 要求四件事同时成立：i 是 idle；锁没人拿；下一步 `pc` 除了第 i 项改成 `hold` 之外不变；下一步 `owner` 变成 i。

`Release` 反过来。

注意这里检查和上锁在同一个动作里：`Acquire` 是一个原子步骤，中间插不进别的进程。

### 下一步和整个规约

```tla
Next == \E i \in {1,2} : Acquire(i) \/ Release(i)

Spec == Init /\ [][Next]_<<pc, owner>>

MutualExclusion ==
  \A i, j \in {1,2} : (pc[i] = "hold" /\ pc[j] = "hold") => i = j
```

`Next`：存在一个 i（1 或 2），这一步要么 `Acquire(i)`，要么 `Release(i)`。

`Spec`：从 `Init` 出发，每一步按 `Next` 走，或者什么都不做。

`MutualExclusion`：对任意 i、j，如果两个都是 `hold`，那么 i 必须等于 j。

再配一个 `Lock.cfg`：

```cfg
SPECIFICATION Spec
INVARIANT MutualExclusion
```

### 跑 TLC

```
$ tlc Lock.tla
...
Computing initial states...
Finished computing initial states: 1 distinct state generated.
Model checking completed. No error has been found.
  Estimates of the probability that TLC did not check all reachable states
  because two distinct states had the same fingerprint:
  calculated (optimistic):  val = 3.3E-19
5 states generated, 3 distinct states found, 0 states left on queue.
The depth of the complete state graph search is 2.
```

3 个可达状态：初始（都 idle、owner=0）、1 号持锁、2 号持锁。

`5 states generated` 是搜索过程中产生过的状态数（含重复），`3 distinct` 是去重后的；`depth 2` 是从初始状态最多走两步就到头。

那一行 `3.3E-19` 是 TLC 的免责声明：它用指纹（哈希）认状态，两个不同状态一旦指纹撞车就会被当成同一个，从而可能漏查；这一行是这种漏查的概率估计，3.3E-19 约等于零。

结论：没找到反例。

### 故意写坏：先检查，再上锁

现在把 `Acquire` 拆成两步，模拟一种很常见的写法：先检查条件，再设置状态。

```tla
Check(i) ==
  /\ pc[i] = "idle"
  /\ owner = 0
  /\ pc' = [pc EXCEPT ![i] = "checked"]
  /\ UNCHANGED owner

Set(i) ==
  /\ pc[i] = "checked"
  /\ pc' = [pc EXCEPT ![i] = "hold"]
  /\ owner' = i
```

再跑：

```
Error: Invariant MutualExclusion is violated.
Error: The behavior up to this point is:
State 1: <Initial predicate>
/\ owner = 0
/\ pc = <<"idle", "idle">>

State 2: <Check(1)>
/\ owner = 0
/\ pc = <<"checked", "idle">>

State 3: <Check(2)>
/\ owner = 0
/\ pc = <<"checked", "checked">>

State 4: <Set(1)>
/\ owner = 1
/\ pc = <<"hold", "checked">>

State 5: <Set(2)>
/\ owner = 2
/\ pc = <<"hold", "hold">>
```

五步。

第 2、3 步两个进程各自通过检查——检查的时候 `owner` 都还是 0；第 4、5 步各自上锁，最后 `pc` 是 `<<"hold", "hold">>`。

互斥被打破了。

<div class="callout">

🔍 这段 trace 就是「先检查再上锁」丢掉的交错：检查和设置之间，另一个进程插了进来。

人眼读代码时，默认检查和上锁是挨在一起的；TLC 不这么想，它把每一步都当成可以被别的进程插队的独立动作。

现实里的 CAS 把这两件事做成一个原子操作，TLA+ 里对应的写法，就是前面那个正确版：把 `Acquire` 写成单个动作。

</div>

## 四、TLA+ 的能力边界

它的能力很实在，边界也很实在：

- **检查的是规约，不是代码**。TLC 只懂 `.tla` 文件里的状态机。你的 Go 实现和规约长得像不像，它不知道；规约里忘了写「节点会重启」「消息会重复」这类条件，它也不会提醒。规约和实现的一致，还得靠人。
- **TLC 是模型检查，不是证明**。它穷举的是写死的有限状态空间：两个进程。把进程数改成 5，或者加两三轮重试，状态数能涨到几百万、几亿。所以「没找到错误」要读作「在我给的常量和枚举范围里没找到错误」。真证明要上 TLAPS，那是另一门手艺。
- **规约也会写错**。不变式写错了，检查会安静通过，给你一种虚假的安全感。
- **只管设计对不对**，不管快不快、占多少内存、代码怎么写。
- **不适合所有场景**。CRUD、单线程业务逻辑、UI，写规约的成本比写代码高得多。并发、分布式、状态多、出错代价大——这几个条件至少重合两个，才值得掏这份学费。

## 五、AI 时代，TLA+ 的价值

<div class="callout">

💡 AI 让写代码变便宜了，但没让犯错变便宜。

</div>

模型一天能吐几万行代码，可它不会替你想「这条消息晚到 100 毫秒会怎样」。

写代码的成本掉下去以后，验证就成了瓶颈。

反过来，规约也可以变成给 AI 的约束：先把 Spec 和不变式写清楚，再让模型在这个范围内写实现，改完拿 TLC 过一遍。

<div class="callout">

🍞 <mark>模型很强，但它不保证对；TLC 不聪明，但它把每种可能都走了一遍。</mark>

</div>

AI 也在降低门槛。

把需求翻译成 TLA+ 草稿、解释一段反例 trace，模型都干得不错。

但最后裁定对错的，仍然是 TLC 的穷举，不是模型的嘴。

不用每个人都去学 TLA+。

但如果你的系统里有一段并发逻辑让你心里没底，花 20 分钟写成三十几行规约，让 TLC 把所有交错走一遍。这 20 分钟，花得值。
