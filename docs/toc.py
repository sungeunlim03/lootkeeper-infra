#!/usr/bin/env python3
# REPORT.md 의 <!-- toc --> ~ <!-- /toc --> 사이 목차 표를 다시 만든다. REPORT.pdf 가 있으면 각 장의 쪽 번호를 PDF 글자에서 찾아 넣는다.
# 목차 표 자신도 같은 글자를 가지므로, 장 제목이 두 번째로 나오는 쪽을 그 장의 시작 쪽으로 본다.
import re, subprocess, sys, unicodedata
md = open("REPORT.md", encoding="utf-8").read()
titles = re.findall(r"^## (.+)$", md, re.M)
pages = {}
try:
    n = int(re.search(r"Pages:\s+(\d+)", subprocess.run(["pdfinfo", "REPORT.pdf"], capture_output=True, text=True).stdout).group(1))
    seen = {t: 0 for t in titles}
    for i in range(1, n + 1):
        txt = subprocess.run(["pdftotext", "-layout", "-f", str(i), "-l", str(i), "REPORT.pdf", "-"], capture_output=True, text=True).stdout
        for line in txt.splitlines():
            line = unicodedata.normalize("NFC", line.strip())
            for t in titles:
                if t in pages:
                    continue
                if line == t or line.startswith(t + "  ") or re.sub(r"\s{2,}\S+$", "", line) == t:
                    seen[t] += 1
                    if seen[t] == 2:
                        pages[t] = i
except Exception as e:
    print("쪽 번호 없이 만듦:", e, file=sys.stderr)
rows = ["| 장 | 쪽 |", "|---|---|"] + [f"| {t} | {pages.get(t, '')} |" for t in titles]
block = "<!-- toc -->\n목차 (PDF 쪽 번호)\n\n" + "\n".join(rows) + "\n<!-- /toc -->"
md2 = re.sub(r"<!-- toc -->.*?<!-- /toc -->", block, md, flags=re.S)
open("REPORT.md", "w", encoding="utf-8").write(md2)
print({t: pages.get(t) for t in titles})
