#!/usr/bin/env bash
# REPORT.md → REPORT.pdf (pandoc + Chrome 헤드리스). 그림은 docs/img/*.mmd 를 mermaid-cli 로 미리 PNG 로 만든다.
# 목차 쪽 번호: 한 번 만든 PDF 에서 toc.py 가 쪽을 찾아 REPORT.md 목차 표에 넣고, 다시 만든다(pdftotext 필요).
# 사용: bash docs/build-pdf.sh   (CHROME 환경 변수로 브라우저 경로를 바꿀 수 있음)
set -euo pipefail
cd "$(dirname "$0")"
CHROME="${CHROME:-google-chrome}"
TMP="$(mktemp -d)"
render() {
  pandoc REPORT.md -f gfm -t html5 -s --metadata pagetitle="LootKeeper 최종 과제 보고서" --css "$PWD/report.css" -o "$TMP/REPORT.html"
  sed -i.bak "s#src=\"img/#src=\"$PWD/img/#g; s#src=\"../evidence/#src=\"$PWD/../evidence/#g" "$TMP/REPORT.html"
  "$CHROME" --headless=new --no-sandbox --disable-gpu --allow-file-access-from-files --no-pdf-header-footer --print-to-pdf="$PWD/REPORT.pdf" "$TMP/REPORT.html" 2>/dev/null
}
render
python3 toc.py
render
python3 toc.py
echo "만듦: $PWD/REPORT.pdf"
