"""PDF 单页文本/表格抽取（无副作用模块）。

为什么单独拆一个模块：解析要迁到独立子进程执行（缺口 P2-05 / B-09），
子进程在 spawn 模式下会重新导入目标函数所在模块。如果这些函数留在
`api/main.py`，子进程就会连带执行 `load_dotenv()`、创建 FastAPI app、
`UPLOAD_ROOT.mkdir()` 等一堆启动副作用——既慢又危险。

本模块只依赖 pdfplumber 的页面对象，导入时不做任何 I/O。
`api/main.py` 以别名方式导入这两个函数，保持既有名字与可替换性。
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Sequence, Tuple


_TABLE_NAME_RE = re.compile(r"^.{0,28}?(决算表|决算总表|预算表|支出表|收入表)$")


class ExtractedTable(list):
    """保持二维 ``list`` 兼容，同时携带结构化解析所需的几何元数据。

    legacy 规则、页面质量评估和 JSON 序列化都继续把它当作普通表格行
    列表使用；structured 路径可以读取 ``bbox`` 和按表裁切得到的表名锚。
    用 list 子类而不是替换为 dict，是为了不破坏已有消费者的输入契约。
    """

    bbox: Optional[Tuple[float, float, float, float]]
    anchor_table_name: str

    def __init__(
        self,
        rows: Sequence[Sequence[str]],
        *,
        bbox: Optional[Tuple[float, float, float, float]] = None,
        anchor_table_name: str = "",
    ) -> None:
        super().__init__(rows)
        self.bbox = bbox
        self.anchor_table_name = anchor_table_name


def _normalize_bbox(raw_bbox: Any) -> Optional[Tuple[float, float, float, float]]:
    if not isinstance(raw_bbox, (list, tuple)) or len(raw_bbox) != 4:
        return None
    try:
        values = tuple(float(item) for item in raw_bbox)
    except (TypeError, ValueError):
        return None
    if not all(math.isfinite(value) for value in values):
        return None
    x0, y0, x1, y1 = values
    if x1 <= x0 or y1 <= y0:
        return None
    return values


def _find_tables(page: Any, table_settings: Optional[Dict[str, Any]]) -> List[Any]:
    """获取与 ``extract_tables`` 同序的 pdfplumber Table 对象（含 bbox）。"""
    finder = getattr(page, "find_tables", None)
    if not callable(finder):
        return []
    try:
        found = finder(table_settings=table_settings) if table_settings is not None else finder()
    except Exception:
        return []
    return list(found or [])


def _table_bbox(table: Any) -> Optional[Tuple[float, float, float, float]]:
    if isinstance(table, dict):
        return _normalize_bbox(table.get("bbox"))
    return _normalize_bbox(getattr(table, "bbox", None))


def _anchor_candidate(raw_text: Any) -> str:
    """归一化并筛选一个可能的业务表名行。"""
    text = re.sub(r"\s+", "", str(raw_text or "")).strip()
    if (
        not text
        or len(text) > 30
        or "部门" in text
        or "单位" in text
        or text.startswith(("一、", "二、", "三、"))
    ):
        return ""
    return text if _TABLE_NAME_RE.search(text) else ""


def _extract_anchor_from_words(
    page: Any, bbox: Tuple[float, float, float, float]
) -> str:
    """用 ``extract_words`` 按几何关系查找表 bbox 上方最近的表名。

    ``crop(...).extract_text()`` 的窗口受限于固定高度，标题稍远时会把
    当前表误判成无锚；整页首行又会把多表页的标题错绑给其它表。词级
    bbox 同时提供垂直距离和水平重叠，只有真正位于当前表上方的最近
    标题才可绑定；找不到时由调用方回退到 crop 兼容路径。
    """
    extractor = getattr(page, "extract_words", None)
    if not callable(extractor):
        return ""
    try:
        words = list(extractor() or [])
    except Exception:
        return ""
    grouped: Dict[float, List[Tuple[str, Tuple[float, float, float, float]]]] = {}
    for word in words:
        if not isinstance(word, dict):
            continue
        word_bbox = _normalize_bbox(
            [word.get("x0"), word.get("top"), word.get("x1"), word.get("bottom")]
        )
        if word_bbox is None:
            continue
        top_key = round(word_bbox[1], 2)
        grouped.setdefault(top_key, []).append((str(word.get("text") or ""), word_bbox))

    candidates: List[Tuple[float, float, str]] = []
    table_left, table_top, table_right, _ = bbox
    for line_top, line_words in grouped.items():
        line_bbox = (
            min(item[1][0] for item in line_words),
            min(item[1][1] for item in line_words),
            max(item[1][2] for item in line_words),
            max(item[1][3] for item in line_words),
        )
        line_text = _anchor_candidate("".join(item[0] for item in line_words))
        if not line_text:
            continue
        distance = table_top - line_bbox[3]
        if distance < 0 or distance > 240.0:
            continue
        overlap = min(table_right, line_bbox[2]) - max(table_left, line_bbox[0])
        line_center = (line_bbox[0] + line_bbox[2]) / 2.0
        if overlap <= 0 and not table_left - 30.0 <= line_center <= table_right + 30.0:
            continue
        candidates.append((distance, -max(overlap, 0.0), line_text))
    if not candidates:
        return ""
    candidates.sort(key=lambda item: (item[0], item[1], item[2]))
    return candidates[0][2]


def _extract_anchor_table_name(page: Any, bbox: Optional[Tuple[float, float, float, float]]) -> str:
    """在单张表 bbox 上方裁切标题，避免整页首个标题误绑定到其他表。"""
    if bbox is None:
        return ""
    word_anchor = _extract_anchor_from_words(page, bbox)
    if word_anchor:
        return word_anchor
    try:
        page_width = float(getattr(page, "width", bbox[2]) or bbox[2])
        page_height = float(getattr(page, "height", bbox[3]) or bbox[3])
        left = max(0.0, bbox[0] - 5.0)
        top = max(0.0, bbox[1] - 120.0)
        right = min(page_width, bbox[2] + 5.0)
        bottom = min(page_height, bbox[1])
        region = page.crop((left, top, right, bottom))
        text = region.extract_text() or ""
    except Exception:
        return ""
    for line in str(text).splitlines()[:8]:
        candidate = _anchor_candidate(line)
        if candidate:
            return candidate
    return ""


def extract_tables_from_page(page: Any) -> List[List[List[str]]]:
    """
    读取单页表格，返回：该页的多张表；每张表是 2D 数组（行→列）
    （和引擎里的逻辑一致，先用线策略，再退回默认）
    """
    tables: List[List[List[str]]] = []
    table_settings: Optional[Dict[str, Any]] = None
    try:
        table_settings = {
            "vertical_strategy": "lines",
            "horizontal_strategy": "lines",
            "intersection_tolerance": 3,
            "min_words_vertical": 1,
            "min_words_horizontal": 1,
        }
        t1 = page.extract_tables(table_settings=table_settings) or []
        tables += t1
    except Exception:
        pass
    try:
        if not tables:
            table_settings = None
            t2 = page.extract_tables() or []
            tables += t2
    except Exception:
        pass

    table_objects = _find_tables(page, table_settings)
    if len(table_objects) != len(tables):
        # 找表结果与二维抽取结果数量不一致时，顺序无法证明相同；不做
        # 部分绑定，避免把另一张表的 bbox/标题错配给当前表。
        table_objects = []
    norm_tables: List[List[List[str]]] = []
    for tb in tables:
        norm_tables.append(
            [[("" if c is None else str(c).replace("\x00", "")).strip() for c in row] for row in (tb or [])]
        )
    # ``find_tables`` 使用同一策略时通常与 ``extract_tables`` 一一对应。
    # 若具体 pdfplumber 版本的 fallback 顺序不同，无法可靠对齐就不猜，
    # structured 侧会因缺 bbox 走 fail-closed；二维表数据仍照常返回。
    extracted: List[List[List[str]]] = []
    for index, rows in enumerate(norm_tables):
        bbox = _table_bbox(table_objects[index]) if index < len(table_objects) else None
        extracted.append(
            ExtractedTable(
                rows,
                bbox=bbox,
                anchor_table_name=_extract_anchor_table_name(page, bbox),
            )
        )
    return extracted


def is_visible_char(obj: Dict[str, Any], page_height: float) -> bool:
    if obj.get("object_type") != "char":
        return True
    top = obj.get("top")
    bottom = obj.get("bottom")
    if top is None or bottom is None:
        return True
    try:
        top_v = float(top)
        bottom_v = float(bottom)
    except Exception:
        return True
    return top_v >= 0 and bottom_v <= page_height


def _rejoin_wrapped_decimals(text: str) -> str:
    """将因窄栏换行或基线偏移被拆断的数字小数片段（如 '4,235.8\\n2'）重新拼接为完整数字。"""
    if not text:
        return ""
    # 页末独立的短整数可能是印刷页码，保留行界给正文规则结合原页位置判断。
    text = re.sub(r"(?<=\d\.)\s*\n\s*(?!\d{1,2}\s*\Z)(?=\d{1,2}(?!\d|\.))", "", text)
    text = re.sub(r"(?<=\d\.\d)\s*\n\s*(?!\d\s*\Z)(?=\d(?!\d|\.))", "", text)
    return text


def page_text_y_tolerance(target: Any) -> float:
    """无表纯文字说明页放宽至 5.2pt 以合并西文字体基线微偏数字；含表页保持 4.5pt 防止跨行粘连。"""
    return 4.5 if _find_tables(target, None) else 5.2


def extract_aligned_page_text_and_chars(target: Any) -> Tuple[str, Optional[List[Dict[str, Any]]]]:
    """返回 (已拼接跨行小数的页文本, None)——统一使用 pdfplumber 原生行聚类保持偏移一致。"""
    raw_text = _extract_page_text_aligned(target).replace("\x00", "")
    return _rejoin_wrapped_decimals(raw_text), None


def _extract_page_text_aligned(target: Any) -> str:
    """以与页面形态匹配的基线容差抽取同页文本，防止同行的金额/年份因几磅微偏被拆行。"""
    y_tol = page_text_y_tolerance(target)
    try:
        return target.extract_text(y_tolerance=y_tol) or ""
    except TypeError:
        return target.extract_text() or ""


def extract_visible_text_from_page(page: Any) -> str:
    try:
        page_height = float(page.height)
        filtered_page = page.filter(lambda obj, h=page_height: is_visible_char(obj, h))
        filtered_text, _ = extract_aligned_page_text_and_chars(filtered_page)
        if filtered_text.strip():
            return filtered_text
    except Exception:
        pass
    raw_text, _ = extract_aligned_page_text_and_chars(page)
    return raw_text


@dataclass
class TablePageBody:
    """保留原页字符偏移的表外正文及其阅读边界。"""

    text: str
    boundaries: List[int]


def _is_white_paragraph_box(
    table: Sequence[Sequence[str]], box: Tuple[float, float, float, float], edges: Sequence[Dict[str, Any]],
) -> bool:
    """排除仅由无描边白色背景拼成的单列伪表，保留有实际网格的单列表。"""
    if any(len(row) > 1 for row in table):
        return False
    left, top, right, bottom = box
    nearby = [edge for edge in edges if edge["x0"] <= right and edge["x1"] >= left
              and edge["top"] <= bottom and edge["bottom"] >= top]
    return bool(nearby) and all(
        edge.get("object_type") == "rect_edge" and edge.get("stroke") is False and edge.get("fill") is True
        and edge.get("non_stroking_color") in (1, (1,), (1, 1, 1), (0, 0, 0, 0))
        for edge in nearby
    )


def extract_table_page_body(page: Any, text: str, tables: Sequence[Any]) -> Optional[TablePageBody]:
    boxes = [_table_bbox(table) for table in tables]
    if any(box is None for box in boxes):
        # 历史 JSON 只保留单元格。只在原件重新抽取的表与快照逐格对应时恢复几何。
        detected = extract_tables_from_page(page)
        if detected != list(tables):
            return None
        boxes = [_table_bbox(table) for table in detected]
        tables = detected
    if not boxes or any(box is None for box in boxes):
        return None
    table_boxes = [box for table, box in zip(tables, boxes, strict=True)
                   if box is not None and not _is_white_paragraph_box(table, box, page.edges)]

    visible = page.filter(lambda obj: is_visible_char(obj, page.height))
    textmap = visible.get_textmap(y_tolerance=page_text_y_tolerance(visible))
    offsets = [i for i, ch in enumerate(text) if not ch.isspace()]
    chars = [(ch, raw) for ch, raw in textmap.tuples if ch != "\x00" and not ch.isspace()]
    if "".join(text[i] for i in offsets) != "".join(ch for ch, _ in chars):
        return None

    masked = list(text)
    rows = []
    boundaries = []
    # 坐标与非空白字符逐字对应。换行及小数拼接只改变空白，不改变输入偏移。
    source_chars = iter(zip(offsets, chars, strict=True))
    for line in textmap.as_string.split("\n"):
        row_boxes = []
        first_offset = None
        last_offset = None
        inside_table = False
        for ch in line:
            if ch == "\x00" or ch.isspace():
                continue
            pos, (_, raw) = next(source_chars)
            if raw is None:
                return None
            box = _normalize_bbox((raw["x0"], raw["top"], raw["x1"], raw["bottom"]))
            if box is None:
                return None
            x0, top, x1, bottom = box
            if any(x0 < box_r and x1 > box_l and top < box_b and bottom > box_t
                   for box_l, box_t, box_r, box_b in table_boxes):
                masked[pos] = " "
                inside_table = True
                continue
            if first_offset is None:
                first_offset = pos
            elif inside_table or any(row_boxes[-1][2] <= box_l and box_r <= x0
                                     and top < box_b and bottom > box_t
                                     for box_l, box_t, box_r, box_b in table_boxes):
                boundaries.append(pos)
            inside_table = False
            last_offset = pos
            row_boxes.append(box)
        if first_offset is not None:
            rows.append((first_offset, last_offset, (
                min(box[0] for box in row_boxes), min(box[1] for box in row_boxes),
                max(box[2] for box in row_boxes), max(box[3] for box in row_boxes),
            )))

    # 同页上方或侧边的表可以排除，位于连续正文之间的表则不能跨过去拼金额。
    for (_, _, before), (start, _, after) in zip(rows, rows[1:], strict=False):
        left, right = min(before[0], after[0]), max(before[2], after[2])
        if any(left < box_r and right > box_l and before[3] <= (box_t + box_b) / 2 <= after[1]
               for box_l, box_t, box_r, box_b in table_boxes):
            boundaries.append(start)
    if rows:
        _, last, body = rows[-1]
        if any(body[0] < box_r and body[2] > box_l and body[3] <= box_t
               for box_l, box_t, box_r, _ in table_boxes):
            boundaries.append(last + 1)

    return TablePageBody("".join(masked), boundaries)
