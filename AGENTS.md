# blog 项目约定

- 文章一律不加封面图：front matter 不写 cover 字段，也不生成封面图片文件。
- 构建走 make build（先过 scripts/lint-bold.py 再 hugo）。
- .agents/tasks/ 是派工 manifest，不入库。
