---
title: "DeepSeek 3FS —— 优秀的分布式架构设计浅析"
date: 2026-12-25T16:20:00+08:00
slug: 3fs-architecture
summary: DeepSeek 开源的 3FS 如何应对 AI 负载对存储的冲击？本文从传统方案的失效讲起，逐一拆解客户端、FoundationDB、Meta、Storage、后台进程与 mgmtd 的设计：CRAQ 全副本接读、冷热分层省盘、不自研共识的无状态架构，看清每个取舍背后的错误代价。全部机制经源码核对，既是生产案例，也是分布式系统的学习样本。
tags: ["分布式", "存储", "3FS", "DeepSeek", "FoundationDB", "CRAQ"]
description: 3FS 架构逐组件拆解：AI 负载对传统存储的冲击、FFRecord、USRBIO、FoundationDB 共识外包、Meta 无状态、CRAQ 链式复制、冷热分层与 mgmtd 管理面，全部机制经源码核对。
ShowToc: true
comments: false
---

2025 年初，DeepSeek 在开源周放出了 3FS（Fire-Flyer File System）—— 他们自家大模型训练和推理集群在用的分布式文件系统。

用过 DeepSeek API 的人大多有两个印象：出字快，缓存命中便宜。

这两件事背后是同一套 Infra 能力，3FS 的设计正好能看个究竟。

## 过去的主流分布式存储方案是怎样的？

| 代际 | 方案 | 核心设计 | 诞生背景 | 缺陷 |
|---|---|---|---|---|
| ① 2003– | **GFS/HDFS** | 中心 NameNode 全内存管元数据，DataNode 存 128MB 大块三副本；计算调度到数据所在机器（存算一体） | 机械盘慢、网络窄，数据挪不动就挪计算 | 小文件灾难、文件数受元数据内存限制 |
| ② HPC 血统 | **Lustre/CephFS** | 专职 MDS 管目录树+分布式锁；客户端 Page Cache + 预读 | 完整 POSIX 共享盘，访问有局部性（刚读的还会读） | 千进程同目录建文件→目录锁排队 |
| ③ 2006– | **Ceph RADOS/对象存储** | CRUSH：客户端本地算哈希寻址，不查中心表；读流量发到 Placement Group 主副本 | 通用块/对象存储，去中心化扩展 | 读写只走主副本，从节点纯当备份；伪随机导致宕机恢复流量不均 |
| ④ 云原生 | **JuiceFS 式拼装** | 数据切块扔对象存储（S3），元数据外包 Redis/MySQL/TiKV | 不自研共识、轻运维 | 元数据库天花板即系统天花板 |

这些方案的每个优点都建立在「<span style="color:#D83931">**旧负载的访问规律**</span>」上，但是 AI 时代，这些规律（<span style="color:#DE7802">**局部性、便宜计算节点、温和的元数据操作、均匀的读**</span>）都失效了。

<span style="color:#D83931">**随机采样 → 缓存和预读失效（Lustre/CephFS 的命根）**</span>

传统方案倾向「刚读过的还会读、读了前面会读后面」，所以客户端会做 Page Cache + 预读。

但模型训练为了让梯度分布均匀，从几百 TB 语料里**随机抽样，每条样本一个训练轮次只读一次**，这导致客户端数据缓存命中没有意义了，预读拉回来的相邻块根本用不到。

缓存不但没收益，还白占 GPU 宿主机的宝贵内存，触发内存回收反而造成延迟抖动，优点变负资产。

<span style="color:#DE7802">**GPU 太贵 → 杀死存算一体（HDFS 的命根）**</span>

HDFS 赌「数据挪不动，把计算挪过去」，前提是计算节点便宜、可以每台挂满盘。

但是 GPU 服务器单价是普通机器几十倍，给每台 GPU 配满存储盘纯属烧钱，存算必须分离，数据必须跨网拉。

而 HDFS 的「查 NameNode + 大块顺序扫描」路径是为本地读优化的，跨网随机读不是它的长处。

<span style="color:#2EA121">**Checkpoint 写入 → 踩死 MDS 目录锁（Lustre/CephFS 的死穴）**</span>

上千张 GPU 每 20 分钟同步写几 TB 权重数据，几千个进程**同一瞬间往同一个目录**新建文件。

MDS 的目录锁让这几千个请求排队串行——正好是分布式锁最难受的场景。

传统负载没有这种「周期性全员同步写」的模式。

<span style="color:#245BDB">**Shuffle 小文件 → 撑爆 NameNode（HDFS 的死穴）**</span>

数据预处理（如 GraySort）产生海量**存活几秒的临时小文件**，疯狂创建删除。

HDFS 每个文件/块都占 NameNode 内存，亿级小文件直接顶到内存上限；

对象存储倒是装得下，但没有原子目录 rename、元数据延迟高。

Shuffle 的「写完目录一改名就发布」的行为很难实现。

<span style="color:#6425D0">**热点并发读 → 压死主副本（Ceph 的死穴）**</span>

推理场景公共系统提示词、热门模型的 KVCache 被成千上万请求同时读，全落在一个 PG 的 Primary 单盘上，两个副本闲着。

训练的热门数据集分片也是同理。

**几十毫秒拉 GB 级 → 压死 FUSE/TCP 路径（推理 KVCache 特有）**

KVCache 卸载要求单次请求几十毫秒内跨网并发拉几 GB。

传统 FUSE 每次读写在用户态/内核/守护进程之间来回拷贝，TCP 协议栈再吃一遍 CPU。

200G/400G 网络下 CPU 先于网卡成为瓶颈。

<span style="color:#D83931">**百 PB 容量 → 三副本成本不可接受（推理侧新增）**</span>

KVCache 池到 100 PiB，纯三副本要 300 PiB 裸盘。

传统方案 EC（Erasure Coding，纠删码）能降低成本，但降级读冷数据要拉分片重构、尾延迟涨，直接伤 TTFT（Time To First Token，从发送请求到吐出第一个字的延迟，推理体验的关键指标）——这又是一个 AI 场景独有的挑战。

## 在讲解 3FS 架构前，先了解一下 FFRecord 文件格式

FFRecord = **FireFlyer Record**，幻方（High-Flyer，DeepSeek 的母体）自研的**训练数据集文件格式**，开源在 [HFAiLab/ffrecord](https://github.com/HFAiLab/ffrecord)。

**它解决什么问题**：

AI 训练数据天然是一堆小文件（一张图几十 KB、一段文本几 KB）。

几百万个小文件直接放文件系统上，open/close 的元数据开销就把训练拖死了。

传统解法是打包成 TFRecord（TensorFlow 官方的训练数据容器格式）这类顺序格式，但**顺序格式只能从头流着读，随机采样就得整段扫**——跟训练的随机 shuffle 需求正好不匹配。

FFRecord 的答案：**打包 + 自带索引**。既保留快速索引文件能力，也要能快速的随机读。

![FFRecord 文件字节布局：头部、数据区与偏移量索引](/images/3fs-architecture/ffrecord-format.png)

FFRecord 的三个设计点刚好对应三个能力：

- **偏移量表** → 取第 i 条样本 = 查表拿 offset，一次 pread 直达——**随机批量读**（`FileReader.read([idx1, idx2, ...])`），不用扫前面的数据
- **逐条 crc32 + 头部校验** → 读出来先验校验和再交给训练（`check_data=True`），静默坏数据不会喂进模型
- **合并小文件** → 几百万次 open 变几次 open，大 IO 顺序写制作、随机读消费

## DeepSeek 的 3FS 是如何设计来应对这些问题呢？

先看整体架构（30 秒动画）：

<video src="/images/3fs-architecture/3fs-overview.mp4" controls muted loop playsinline style="width:100%"></video>

各个组件的功能如下：

| 组件 | 职责 |
|---|---|
| POSIX 应用 | 不改代码的普通程序，经 FUSE 挂载点用标准 open/read/write |
| AI 训练框架 | 走 USRBIO（User Space Ring Based IO）高性能接口 |
| hf3fs_fuse 客户端 | 挂载 3FS 为本地目录；控制/数据分离的调度点 |
| KVCache / 原生客户端 | 推理专用入口，跳过 FUSE 和 Meta |
| Meta 服务 | 目录树、inode、文件会话、条带布局等全部元数据操作 |
| Storage 服务 | 数据本体，每台十几到二十块 NVMe |
| ec_worker | 后台把冷三副本转纠删码 |
| gc_worker | KVCache 池的容量/过期回收 |
| mgmtd | 集群管理：心跳、租约、路由拓扑、配置下发 |
| FoundationDB | 元数据与拓扑的事务底座 |

我们接下来逐个研究一下。

## 客户端层

架构图最上面那个虚线框里其实有三个通道，通向同一个集群，但待遇完全不同。

### 1. FUSE 标准接口

hf3fs_fuse 是个用户态进程，把 3FS 挂载成本地目录。

应用照常 open/read/write，内核把这些调用转发给它，它翻译成 RPC。

POSIX 文件系统接口兼容，代价是路径长：每次读写在「应用缓冲 → 内核 → FUSE 进程」之间多搬运几趟。

![FUSE 路径的多次数据搬运](/images/3fs-architecture/fuse-path.png)

### 2. USRBIO 用户态高速通道

USRBIO（User Space Ring Based IO）是一条绕开内核的高速路：

1. hf3fs_iov 注册一大块共享内存，应用和 3FS 客户端看同一块物理内存

   shm_open + mmap 同一个对象，两个进程的页表指向同一组物理页。

   写入即对端可见，进程间传数据从「syscall 拷贝两次」变成「零次」。

2. hf3fs_ior 建 IO 环（io_uring 的核心思路），这里提供了 <span style="color:#336DF4">4 个 API</span>：

```c
hf3fs_iorcreate(entries, for_read, io_depth)   // 建环：entries 是环容量，读环写环分开建
hf3fs_prep_io(ior, iov, read, ptr, fd, off, len, userdata)
  // 往 SQ 塞一个描述符：读/写、fd（要先 hf3fs_reg_fd 注册）、文件内偏移、
  // 长度、数据落在 iov arena 的哪个位置（ptr）、userdata 标签
hf3fs_submit_ios(ior) // 通知 worker「有活了」
hf3fs_wait_for_ios(ior, cqes, cqec, min_results, timeout)
  // 从 CQ 收结果：hf3fs_cqe{index, result, userdata}——result 是字节数或 -errno
```

3. 数据从这块内存 RDMA 直达远端 Storage，全程零拷贝、不进内核协议栈

配合 FFRecord 的偏移索引，「随机采样」和「大 IO」两个矛盾需求在这条路上同时成立。

### 3. KVCache 直连：跳过元数据

推理客户端为了更快的 KVCache 存取，采取更极端的 IO 策略：FUSE 和 Meta 全跳过。

key 哈希直接算出目标链和 chunk，Chunk API 直连 Storage。

<span style="color:#D83931">**为什么敢这么干？**</span>

KVCache 没有目录树语义的需求——不需要 ls、不需要 rename，「文件系统」那套手续是无用开销。

TTFT 对这个场景最为敏感。

## FoundationDB：共识底座

FoundationDB（FDB）= **一个只做一件事、但做到极致的分布式 KV 数据库**：有序键值存储 + 严格 ACID 事务。

它是 3FS 元数据层的底座，也是「<span style="color:#D83931">**不自研共识路线**</span>」的代表作。

### 什么是「不自研共识路线」？

「共识」就是分布式系统里那个<span style="color:#245BDB">**最难**</span>的问题：**一堆机器怎么对「一件事的真相」达成一致**——谁是主、这笔写算不算成功、日志顺序是什么。

机器会宕机、网络会断、消息会乱序，还要保证不出现两个主、不丢已确认的写。

解决它的算法就是 <span style="color:#DE7802">**Paxos/Raft**</span> 这类共识协议。

**为什么说是「最难」**：

- 正确性证明极难，实现里的坑更多——成员变更、日志压缩、快照、脑裂恢复，每个都是论文级难题
- 测试极难：错误只在「特定消息乱序+恰好宕机」的窗口出现，常规测试根本碰不到
- 自研一个「看起来能跑」的 Raft 几个月就够，但要做到「任意故障组合下不丢数据不错乱」，是几年起步的深坑

业界名言：<span style="color:#2EA121">你以为你在写 Raft，其实你在写 Raft 的第 47 个 bug</span>。

**于是存储系统分两条路线**：

| 路线 | 做法 | 代表 | 代价 |
|---|---|---|---|
| **自研共识** | 自己写 Paxos/Raft 变体，元数据服务内部选主复制 | Ceph 的 Monitor（Paxos）、Lustre 的锁恢复、HDFS HA 的 ZK 依赖、etcd/TiKV 内嵌 Raft | 正确性责任全在自己，团队常年养共识专家 |
| **不自研共识** | 把「需要一致性的那部分状态」外包给现成的共识系统，自己只做无状态逻辑和数据面 | **3FS→FoundationDB**、JuiceFS→Redis/TiKV/MySQL、很多云原生系统→etcd/ZooKeeper | 底座的能力边界成为你的边界（FDB 的 5 秒/10MB）、多了运维负担 |

### FoundationDB 提供了什么能力？

- **有序 KV**：key 是字节串，全集群按字节序排好——范围扫描（getRange）天然高效
- **严格可串行化（strict serializability）**：事务级的最高一致性，事务的全局顺序必须符合真实时间先后。你先提交成功、我后开始，我一定看得到你的写。跨目录原子 rename、并发建文件不丢不重，全靠这个保证。对一致性等级感兴趣的可以看：[共识、线性一致性、顺序一致性、最终一致性、强一致性概念区分](https://zhuanlan.zhihu.com/p/618127949)
- **乐观并发控制**：事务执行时不加锁，提交时由 **resolver** 集中检查读写集冲突——冲突就 abort 重试。这就是之前聊的「千进程同目录建文件会冲突风暴」的机制根源

有了 FoundationDB 承担所有共识和一致性的工作后，很多其他组件就可以无状态化了：

- Meta 无状态：所有状态变更都是 FDB 事务，Meta 进程挂了随便换
- mgmtd 主备化：主备切换靠 FDB 抢租约，不用自己写 Raft

工程上没有只有好处没有代价的决策，使用 FoundationDB 承担一致性后，需要支付的成本是什么呢？

### 官方已知的能力限制

| 限制 | 数值 | 限制在哪 |
|---|---|---|
| 事务时长 | **5 秒**，超了直接失败，**不可调** | 长批处理必须自己切块+断点续做；跑到第 4.9 秒的事务提交失败全部白干 |
| 事务总量 | 10MB | 大目录一次删几万条 entry 就得拆多个事务，**原子性边界被物理切断**——递归删除要自己设计中间态 |
| 单 key | 10KB | 长路径/复合 key 要设计紧凑编码 |
| 单 value | **100KB** | 大对象根本放不进 FDB，只能放些小对象 |

### 架构税（为正确性付的结构性成本）

- **写路径长**：客户端 → sequencer 定序 → resolver 查冲突 → tLog 多副本落盘 → 回复成功。每笔写至少两三个网络 RT + 一次日志持久化，**单事务延迟毫秒级起步**——比 Redis 这种内存 KV 慢一个量级
- **提交结果不确定态**：commit 超时后客户端不知道成没成（commit_unknown_result），**每个写操作必须幂等**——3FS 源码里 `src/meta/store/Idempotent.h` 就是专门干这个的，这层代码就是交给 FDB 的税
- **运维债**：不用负担自研共识的负担，就要承担 FDB 集群运维的复杂度，特别是这类不那么流行的 DB，熟悉这个 DB 运维的人就不多

## Meta 元数据服务

客户端层的读写路径已经分开了：元数据操作发给 Meta，数据直连 Storage。

那 Meta 本身——它管什么、怎么组织数据、为什么要弄成无状态。

**Meta 的职责**：

Meta 处理所有元数据 RPC：<span style="color:#2EA121">open、stat、readdir、mkdir、rename、unlink</span>。

它维护四类信息：目录树（哪个目录下有哪些名字）、inode 属性（权限、时间戳、长度）、文件的条带布局（数据切成了哪些 chunk、落在哪些链上）、打开会话（哪个客户端正开着这个文件）。

数据字节不经过 Meta——客户端拿到布局后自己去 Storage 读写。

源码 [src/meta/store/](https://github.com/deepseek-ai/3FS/tree/721c286b1c0ae99b7d2540bf40e2f954514ea707/src/meta/store) 下三个操作族对应三类 KV 记录：Inode.cc、DirEntry.cc、FileSession.cc。

全部编码成 FoundationDB 的有序键值对：

| 记录 | key 结构 | value |
|---|---|---|
| Inode（文件属性） | `"INOD" + InodeId(8B小端)` | 序列化的属性结构（权限/时间戳/长度/布局），Inode.cc:128 serde::serialize |
| DirEntry（目录项） | `"DENT" + 父目录InodeId + 文件名原文`（DirEntry.cc:45） | 序列化条目（指向子 inode、类型） |
| FileSession（打开会话） | `"INOS" + InodeId + sessionId(UUID)`（FileSession.cc:25） | 会话信息（哪个客户端、什么模式） |

一个值得单独说的编码细节：**InodeId 作为 FDB key 时用小端序**（注释原话 "it helps to avoid hot spot"）。

原因是 FDB 按 key 的字节序切分片：如果 ID 用大端序，连续分配的 ID 字节前缀相同，会全部落进同一个分片——创建文件越密集，那个分片越热。

小端序把递增的低位字节放到 key 开头，连续 ID 在 KV 空间里散开，写入压力摊到多个分片。

### 为什么可以无状态？

Meta 的每个写操作都是一个 FDB 事务：读旧值、校验、写新值，提交成功才算数。

进程本地不持久化任何东西，内存里只有缓存，丢了重建即可。

由此推出三个运维特性：

- 不需要选主；不需要日志恢复（日志在 FDB 里）
- 进程挂掉后任意实例可接替（新实例连上 FDB 就能继续服务）

对比 Lustre/CephFS 的 MDS：元数据服务器自己管状态，就要自己管锁、管脑裂恢复——这是分布式系统里最难写对的部分。

Meta 把这部分整体外包，自己只剩「**把文件系统语义翻译成 KV 事务**」这一层业务逻辑。

## Storage：数据本体与链式复制

Meta 交出的条带布局指向一组「链」（chain）。

Storage 服务就是链上那些节点：每台挂十几到二十块 NVMe，客户端的 RDMA 读写最终落在这里。

两个名词先解释一下：

- [NVMe](https://en.wikipedia.org/wiki/NVM_Express) = **Non-Volatile Memory Express**，为闪存盘（SSD）设计的**存储协议**——规定「CPU 和盘之间怎么下命令、怎么传数据」。你买的「NVMe SSD」= 用这个协议的闪存盘，通常走 PCIe 插槽直连主板
- [RDMA](https://en.wikipedia.org/wiki/Remote_direct_memory_access) = **Remote Direct Memory Access，远程直接内存访问**——一台机器的网卡直接读写另一台机器的内存，两边的 CPU 和内核都不参与数据搬运

Storage 就要解决两个问题：多副本怎么保持一致，单盘怎么把 NVMe 用满。

Storage 用了这 2 个方法在一致性和性能上取得了均衡。

### 链式复制（CRAQ）

[CRAQ](https://www.cs.princeton.edu/courses/archive/fall15/cos518/studpres/craq.pdf) = **Chain Replication with Apportioned Queries**，2009 年 USENIX ATC 论文提出的复制协议。名字直译就是它的核心：链式复制 + 把读请求分摊到所有副本。

每条链是同一份数据的多个副本排成的序列：<span style="color:#2EA121">**Head → 中间节点 → Tail**</span>。

先看动画（30 秒一轮写入周期，黄色 = 在途写、绿色 = 已提交，注意三条常驻的读请求打向全部副本）：

<video src="/images/3fs-architecture/craq.mp4" poster="/images/3fs-architecture/craq-poster.png" controls muted loop playsinline style="width:100%"></video>

写路径：

- <span style="color:#2EA121">客户端只把写发给 Head</span>——非 Head 节点直接拒绝客户端写请求
- Head 本地写入后转发给 successor，逐跳传到 Tail；Tail 确定提交版本号，沿链反向传回，全链提交后客户端才收到成功

读路径是 CRAQ 的卖点：**任何副本都能接读**，不限于 Head。

Ceph 一个 PG 的读写只能走 Primary，热点文件的压力集中在一块盘上，另外两个副本存着一样的数据却不接读流量。

3FS 的三副本全部可服务读，热点压力天然除以三，某块盘变慢客户端换副本重试即可。

代价在写：链上走一个来回，写延迟高于单主并行刷副本。

不过训练/推理场景属于<span style="color:#D83931">读多写少</span>，是可以妥协的成本。

### 「全副本可读」怎么保证不读到旧数据

协议层用两个版本号：

- updateVer：最新版本，在途写的用这个版本
- commitVer：到达了 Tail 的最新已提交版本

两者相等说明该副本没有在途写，数据必是最新已提交的，可以放心返回；

<span style="color:#D83931">不等说明有写正在链上传播。</span>

3FS 实现比论文更收敛：

存储引擎里只存一个版本号加一个 uncommitted 标记，两个版本号在读取时合成。

而普通读请求根本不接触在途写——未提交的写放在独立的 writing_list，正常批量读只返回已提交 chunk；

读未提交数据需要显式带调试 flag。

所以工程上「不读到旧/脏数据」不是靠读时判断版本再补救，而是<span style="color:#D83931">**让未提交状态对读路径不可见**</span>。

### chunk_engine：单盘引擎

每块 NVMe 上的空间管理由 Rust 写的 chunk_engine 负责：

- **预建 256 个大文件**（file/clusters.rs:19，文件名 00–FF）

  一个 chunk 不是一个文件，而是在这 256 个文件内按 group 分配空间（fallocate）。

  动机是绕开文件系统中文件创建开销和锁竞争，几十万个 chunk 如果各建一个文件，ext4/XFS 的目录锁和 inode 分配会成为瓶颈

- **chunk 元数据存本地 RocksDB**（core/engine.rs）

  chunk 的位置、版本、校验和用嵌入式 KV 管理，配合写时复制（CoW）更新

数据校验用 CRC32C（硬件指令加速），读写路径都可校验，防静默损坏。

## 后台进程：冷热分层与容量回收

![ec_worker 与 gc_worker 的分工](/images/3fs-architecture/ec-gc.png)

Storage 的数据不是静止不动的。

其中的热数据三副本承接读流量，但推理侧的 KVCache 池到 100 PiB 量级时，单纯三副本意味着 300 PiB 的磁盘成本。

两个后台进程负责数据的「<span style="color:#D83931">治理</span>」：

ec_worker 把冷数据转成纠删码省盘，gc_worker 按容量和过期时间回收。

它们都不在读写主路上，挂掉不影响前台服务，只影响空间效率。

### ec_worker：三副本转纠删码

纠删码（<span style="color:#336DF4">Erasure Coding，EC</span>）**用「算出来的校验块」代替「整份复制」的冗余方案**。

核心承诺：数据切 k 块，额外算 m 块校验，k+m 块里**任意丢 m 块**都能把原数据完整算回来。

主流 EC 用 <span style="color:#336DF4">Reed-Solomon（RS）</span> 编码，源自 1960 年代通信纠错（CD 划痕、深空传照片都靠它）。

副本和 EC 是同一问题的两端：<span style="color:#245BDB">**副本用空间换时间（读快、修快、贵），EC 用计算换空间（省、降级慢）**</span>。

所以业界多采用分层用法：

HDFS 3.x/Ceph 的 EC 池放冷数据，S3 Glacier 底层是 EC，Azure 用 LRC。

3FS 用 RS 3+2 编码：存 5 块、容错 2 块，开销 1.67 倍，100 PiB 逻辑数据省下 133 PiB 裸盘。

代价前面讲过：一旦有块缺失，读要多拉几个块现场重构，延迟上涨。

<span style="color:#D83931">所以只有冷数据才值得转。</span>

### gc_worker：KVCache 池的回收

gc_worker 决定 Storage 中哪些内容（主要是 KVCache）该删。

判断该不该删的核心是**双规则制**：<span style="color:#D83931">容量预算和空闲时长两类规则同时评估</span>，**全部通过才保留，任一拒绝就删**。

具体规则如下：

- 全局水位线——链上占用超过 90% 空间就开始删，这条规则永远生效
- 按表（业务层的 table：KVCache 的命名空间）配额——每组表共享链容量的一个比例，超出了优先删最旧的数据
- 空闲时长限额：blob 的 state_max_idle_time 超过该时长没访问就删

## mgmtd：集群拓扑管理

到这里，数据主路上的组件都讲完了。

mgmtd 不在主链路上——客户端的读写不经过它，但它决定主路长什么样。

收所有节点的心跳、管理 lease、维护全局路由拓扑、下发配置等这些功能都是它的职责。

客户端的路由表需要从 mgmtd 中拉取，Storage 的链成员由它来决定，Meta 无状态实例随便加减也靠它登记。

![mgmtd 的四项职责与 FoundationDB 的关系](/images/3fs-architecture/mgmtd-functions.png)

mgmtd 有 3 个重要功能。

### 心跳与存活管理

每个节点（注册进集群的每个服务进程）定期向 mgmtd 上报心跳，默认每 10 秒一次。

mgmtd 侧的存活判定分两级：

- 20 秒没消息标记<span style="color:#DE7802">可疑</span>
- 60 秒判<span style="color:#D83931">失联</span>

节点租约长 60 秒、每 10 秒续。

这里有个值得注意的时间差：

客户端读写数据前，要先查手里的路由表：**这份数据在哪条链上、链上有哪些 Storage 节点、该把请求发给谁**。

现在假设一个 Storage 节点断电了，会发生什么？

断电瞬间 mgmtd 并不知道，它只能靠心跳缺席来推断：10 秒没心跳，可能只是网络抖动；20 秒没心跳，标记可疑；**满 60 秒才正式判定失联**，然后更新路由表、广播新版本。

这 60 秒里，所有客户端手里的路由表还是旧的——**上面仍写着那个已断电节点的名字和地址**。客户端不知情，照常把读写请求发过去，然后等超时、重试。

<span style="color:#D83931">**为什么不判断得更敏感？**</span>

因为判失联是有代价的动作：一旦宣布节点死亡，就要换链、触发副本同步。

如果 10 秒没心跳就判死，一次网络抖动就会引发全集群折腾。

60 秒是「宁可让个别请求多等一会儿，也不让拓扑轻易抖动」的取舍——**误判的代价比慢判的代价大**。

### 路由分发

在讲路由分发之前我们先熟悉一个概念——「换链」。

<span style="color:#D83931">**什么是换链？**</span>

一条链就是同一份数据的三个副本排成的队。

假设 42 号链是 <span style="color:#2EA121">[A→B→C]</span>，C 的盘坏了，mgmtd 判它离线，把名单改成 <span style="color:#2EA121">[A→B→D]</span>。

这就是换链。

数据没动，变的是「**这份数据由哪三台机器负责**」。

换链的过程不是瞬间完成的。

mgmtd 改完名单，要把新路由发给所有客户端和节点。

这个传播有时间差——有的客户端已经拿到新名单，有的还拿着旧名单，于是出现危险窗口：

- 客户端甲（旧名单）：认为 42 号链是 <span style="color:#2EA121">[A→B→C]</span>，发写请求
- 客户端乙（新名单）：认为 42 号链是 <span style="color:#2EA121">[A→B→D]</span>，也发写请求

如果两种请求都被接受，同一份数据就会出现两条不同的复制路径：

一条往 C 传（C 已经死了，写卡住或落到残留状态），一条往 D 传。**同一份数据的副本历史分叉了**。

那么 3FS 如何解决的呢？

mgmtd 把集群节点拓扑以<span style="color:#2EA121">带版本号</span>的 RoutingInfo 形式对外广播，版本号默认<span style="color:#D83931">每 5 秒</span> bump 一次。

客户端按版本增量拉取，版本没变化就不传全量。

chainVer（Storage 中链的成员版本号）的用途前面见过，Storage 节点收到数据后先比对：

```text
请求: chainId=42, chainVer=7, write(...)
节点本地: 42 号链已是 ver=8
→ 拒绝，返回 kChainVersionMismatch
→ 客户端甲找 mgmtd 拉新路由，按 ver=8 重发
```

**不管客户端手里是新旧哪份名单，写能不能执行，由节点当前的版本说了算**。

旧名单的请求在第一步就被拒绝回去，根本没有机会往 C 转发。

### 自身高可用

mgmtd 自己也可能挂，谁来接管 mgmtd？

答案还是 FoundationDB。

多个 mgmtd 实例竞争 FDB 里的一条租约记录，赢者是 Master、其余是备。

Master 挂了或者租约到期，备节点抢到即换届。

所有拓扑数据本来就持久化在 FDB，新 Master 加载即可用。

至此，我们可以把集群的故障处理串联起来：

- Meta 挂了，随便换一台（无状态，数据在 FDB）
- Storage 节点挂了，mgmtd 60 秒判离线、换链，期间其余副本接读
- mgmtd 主挂了，FDB 租约换届

每个组件都把自己「最难写对的部分」——状态一致性、成员共识——交给了同一个底座 FoundationDB，自己只保留业务逻辑和数据面性能。

这就是「<span style="color:#D83931">不自研共识</span>」路线的完整形态。

## 总结

![3FS 五个设计维度：一致性、复制、故障处理、成本、性能](/images/3fs-architecture/summary.png)

写到这里可以回答开头的问题了：<span style="color:#D83931">DeepSeek 出字快、缓存命中便宜的背后是一套什么样的系统</span>。

3FS 给我最大的感受是：它几乎把分布式系统的经典问题都遇到了一遍，而且每一处都给出了「有代价意识」的答案。

- **一致性**：不自研共识，把最难写对的部分外包给 FoundationDB，自己只做无状态翻译层；代价是 5 秒事务、10MB 上限这些边界，以及幂等重试这类「架构税」
- **复制与读扩展**：CRAQ 让三副本全部承接读流量，热点压力除以三
- **故障处理**：mgmtd 宁可 60 秒慢速判定失联也不让拓扑抖动，chainVer 保证换链瞬间副本不分叉，每个参数背后都是一次「误判和漏判哪个更贵」的权衡
- **成本**：热三副本、冷 EC、GC 数据淘汰等措施，把 300 PiB 的账单砍到 167 PiB
- **性能**：NVMe、RDMA、USRBIO 逐层拆掉旧路径的开销，因为盘和网快了之后，瓶颈只会出现在最慢的那一层

3FS 中没有一处是「<span style="color:#DE7802">免费的强大</span>」。

这也是它作为学习案例的价值：论文里的 CRAQ、教科书里的租约和版本号，在这里都能看到工程落地时的取舍。

**读一个真实生产系统的代码，比读十篇协议综述更能理解「为什么」**。

作为生产案例，它支撑着 DeepSeek 自家训练和推理集群的日常运转，日均 6.3 TiB/s 的聚合读吞吐不是实验室数字；

作为学习案例，它的代码量克制、模块边界清晰，配合开源的设计文档，是少有的能把「架构图上的每个框」都对到具体源码的分布式项目。

本文的所有机制细节都核对过源码（commit [721c286](https://github.com/deepseek-ai/3FS/tree/721c286b1c0ae99b7d2540bf40e2f954514ea707)），有几处还修正了网上的通行转述——这个核对过程本身就说明它的实现经得起细看。

最后感谢 DeepSeek 的开源。把自家核心 Infra 连同设计细节一起放出来，让「大模型时代的存储该怎么做」从一个黑盒问题变成了一份可以逐行研读的参考答案。

对做 Infra 的人来说，这是最好的学习材料；

对行业来说，这种把赚钱的利器拿出来分享的 openness，值得被认真对待。
