#!/usr/bin/env python3
"""lint-bold: 抓 CommonMark 加粗定界符坑（中文标点收尾/空格收尾导致 ** 不渲染）。
用法: python3 scripts/lint-bold.py [files...]  默认扫 content/posts/*.md
退出码: 0 干净 / 1 有问题。shortcut: 只查 ** 加粗，不查 *斜体*；误报再加白名单。"""
import re, sys, glob

PUNCT = set("!\"#$%&'()*+,-./:;<=>?@[\\]^_`{|}~") | {chr(c) for c in range(0x3000,0x3040)} | {chr(c) for c in range(0xFF00,0xFFF0)}
ispunct = lambda c: c in PUNCT
isws = lambda c: c.isspace()

def lint_line(l):
    bad = []
    pos = [m.start() for m in re.finditer(r'\*\*', l)]
    if len(pos) % 2:
        return ["奇数个 **，配对断裂"]
    for k in range(0, len(pos), 2):
        o, c = pos[k], pos[k+1]
        inner = l[o+2:c]
        if not inner:
            bad.append(f"空加粗 @col{o}")
            continue
        prev = l[o-1] if o > 0 else ' '
        nxt = l[c+2] if c+2 < len(l) else ' '
        first, last = inner[0], inner[-1]
        op_ok = (not isws(first)) and ((not ispunct(first)) or isws(prev) or ispunct(prev))
        cl_ok = (not isws(last)) and ((not ispunct(last)) or isws(nxt) or ispunct(nxt))
        if not op_ok:
            bad.append(f"开头定界失效(首字符{first!r}) @col{o}: …{l[max(0,o-8):o+14]}…")
        if not cl_ok:
            bad.append(f"闭合定界失效(尾字符{last!r}后接{nxt!r}) @col{c}: …{l[max(0,c-14):c+12]}…")
    return bad

def main():
    files = sys.argv[1:] or sorted(glob.glob('content/posts/*.md'))
    fails = 0
    for f in files:
        inc = False
        for i, l in enumerate(open(f), 1):
            l = l.rstrip('\n')
            if l.strip().startswith('```'):
                inc = not inc; continue
            if inc or '**' not in l:
                continue
            for msg in lint_line(l):
                print(f'{f}:{i}: {msg}'); fails += 1
    # self-check: known bad + known good
    assert lint_line('问题：**会不会绕过弹窗？**模型直接调'), "self-check bad-case failed"
    assert not lint_line('其中 **2062 条**结果来自'), "self-check good-case failed"
    assert not lint_line('**两条都占才用**：步骤在三步以上'), "self-check colon-after failed"
    print(f'lint-bold: {len(files)} files, {fails} problems')
    sys.exit(1 if fails else 0)

if __name__ == '__main__':
    main()

