# -*- coding: utf-8 -*-
"""把年度报告 HTML 里的所有表格导出成一个 CSV（dump_report_tables）。

用法:
  python offline/dump_report_tables.py                      # 默认读 doc/year_report_2026.html
  python offline/dump_report_tables.py -i <html> -o <csv>

输出格式：所有表格纵向拼接到一个 CSV，每张表前插入一行
    # <序号> | <所属章节> | <表格标题>
再跟一行表头、若干行数据，表之间空一行。这样 Excel 打开后能一眼看出每段是哪张表，
也方便直接 grep / pandas 分段读取。

表格标题取自：就近的 .ct（卡片标题）→ 上方最近的 h3/h4 → 上方最近的 h2。
单元格取纯文本（去标签、合并空白），带千分位的数字去掉逗号，便于后续计算。

文件带 UTF-8 BOM，Excel 双击打开中文不乱码。
"""
from __future__ import annotations

import argparse
import csv
import os
import re
import sys

from bs4 import BeautifulSoup

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
DEFAULT_HTML = os.path.join(REPO_ROOT, "doc", "year_report_2026.html")


def cell_text(el) -> str:
    """单元格纯文本：去标签、压缩空白。

    <span class="sub"> 之类的次要信息用「 / 」接在主值后面，避免丢信息又不串列。
    """
    sub = el.find("span", class_="sub")
    sub_txt = ""
    if sub:
        sub_txt = sub.get_text(" ", strip=True)
        sub.extract()
    main = el.get_text(" ", strip=True)
    main = re.sub(r"\s+", " ", main)
    if sub_txt:
        main = f"{main} / {sub_txt}" if main else sub_txt
    return main


def denumber(s: str) -> str:
    """纯数字（含千分位/百分号）去掉逗号，Excel 才认成数值。

    只处理「整串就是一个数」的情况；像「1,229 / 1,273」这种组合值保持原样。
    """
    t = s.strip()
    if re.fullmatch(r"-?[\d,]+(\.\d+)?%?", t) and "," in t:
        return t.replace(",", "")
    return s


def find_title(table) -> tuple[str, str]:
    """返回 (章节, 表标题)。

    标题优先级：同卡片的 .ct → 本章节内最近的 h3/h4 → 章节名。
    注意 h3/h4 必须出现在最近的 h2 **之后**，否则就是上一章节的残留标题
    （实测会把「口径说明」的表错标成上一节的「平台期」）。
    """
    section_el = None
    for prev in table.find_all_previous("h2", limit=1):
        section_el = prev
        break
    section = section_el.get_text(" ", strip=True) if section_el else ""

    title = ""
    card = table.find_parent(class_="card")
    if card:
        ct = card.find(class_="ct")
        if ct:
            title = ct.get_text(" ", strip=True)
    if not title:
        for prev in table.find_all_previous(["h4", "h3"], limit=1):
            # 只有当这个小标题在本章节内（出现在 h2 之后）才采用
            if section_el is None or prev.sourceline > section_el.sourceline or (
                    prev.sourceline == section_el.sourceline
                    and prev.sourcepos > section_el.sourcepos):
                title = prev.get_text(" ", strip=True)
            break
    if not title:
        title = section or "（无标题）"
    return section, title


def dump(html_path: str, csv_path: str) -> int:
    with open(html_path, encoding="utf-8") as f:
        soup = BeautifulSoup(f.read(), "html.parser")

    tables = soup.find_all("table")
    if not tables:
        print("没找到任何表格", file=sys.stderr)
        return 0

    rows_out: list[list[str]] = []
    for idx, tb in enumerate(tables, 1):
        section, title = find_title(tb)
        rows_out.append([f"# {idx} | {section} | {title}"])

        head = [cell_text(th) for th in tb.select("thead th")]
        if not head:
            first = tb.find("tr")
            if first:
                head = [cell_text(c) for c in first.find_all(["th", "td"])]
        if head:
            rows_out.append(head)

        for tr in tb.select("tbody tr") or tb.find_all("tr")[1:]:
            cells = [denumber(cell_text(c)) for c in tr.find_all(["td", "th"])]
            if any(c for c in cells):
                rows_out.append(cells)
        rows_out.append([])        # 表之间空一行

    os.makedirs(os.path.dirname(os.path.abspath(csv_path)), exist_ok=True)
    # utf-8-sig：Excel 双击打开中文不乱码
    with open(csv_path, "w", encoding="utf-8-sig", newline="") as f:
        csv.writer(f).writerows(rows_out)

    print(f"共导出 {len(tables)} 张表 → {csv_path}")
    for idx, tb in enumerate(tables, 1):
        section, title = find_title(tb)
        n = len(tb.select("tbody tr") or tb.find_all("tr")[1:])
        print(f"  {idx:>2}. [{section}] {title} —— {n} 行")
    return len(tables)


def main() -> None:
    ap = argparse.ArgumentParser(description="把报告 HTML 的所有表格导出成一个 CSV")
    ap.add_argument("-i", "--input", default=DEFAULT_HTML)
    ap.add_argument("-o", "--output", default=None,
                    help="默认与 HTML 同目录同名的 _tables.csv")
    a = ap.parse_args()
    if not os.path.isfile(a.input):
        sys.exit(f"找不到 HTML：{a.input}")
    out = a.output or os.path.splitext(a.input)[0] + "_tables.csv"
    dump(a.input, out)


if __name__ == "__main__":
    main()
