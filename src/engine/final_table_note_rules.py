"""决算基金表表题与“本表反映”表注的资金口径一致性。"""
from __future__ import annotations

import re

from .rules_v33 import ALL_RULES, Document, Issue, Rule

_TITLE_SCOPES = (
    ("gov_fund", "政府性基金", re.compile(r"政府性基金预算财政拨款(?:收入)?支出决算表")),
    ("capital", "国有资本经营", re.compile(r"国有资本经营预算(?:财政拨款)?(?:收入)?支出决算表")),
)
_TABLE_NOTE = re.compile(r"(?:注|表注|附注)\s*[:：]\s*本表反映[^。]{0,140}。")
_NOTE_SCOPE_WORDS = (("gov_fund", "政府性基金"), ("capital", "国有资本经营"))


def _note_scope(sentence):
    words = [key for key, word in _NOTE_SCOPE_WORDS if word in sentence]
    return words[0] if len(words) == 1 else None


class N12_TableTitleNoteScope(Rule):
    code, severity = "N-12", "high"
    desc = "决算基金表表题与表注资金口径一致性"

    def apply(self, doc: Document) -> list[Issue]:
        from .final_remediation_rules import final_text, text_issue
        from .rules_v33 import _empty_table_note_present

        text = final_text(doc)
        titles = []
        for line in re.finditer(r"[^\n\r]+", text.raw):
            start, stop = text.compact_range(*line.span())
            literal = text.compact[start:stop]
            for key, label, pattern in _TITLE_SCOPES:
                if re.fullmatch(pattern.pattern + r"(?:单位[:：]万元)?", literal):
                    titles.append((start, stop, key, label, literal))
                    break
        titles.sort(key=lambda item: item[0])
        findings = []
        for index, (start, stop, key, label, literal) in enumerate(titles):
            region_end = titles[index + 1][0] if index + 1 < len(titles) else len(text.compact)
            title_refs = text.refs(start, stop, "实体表题")
            if len(title_refs) != 1:
                continue
            page = title_refs[0]["page"]
            notes = [
                note for note in _TABLE_NOTE.finditer(text.compact, stop, region_end)
                if len(text.refs(note.start(), note.end(), "表下注释")) == 1
                and text.refs(note.start(), note.end(), "表下注释")[0]["page"] == page
            ]
            if len(notes) != 1:
                continue
            note = notes[0]
            actual = _note_scope(note[0])
            if actual is None or actual == key:
                continue
            note_refs = text.refs(note.start(), note.end(), "错误表注")
            keywords = ["政府性基金"] if key == "gov_fund" else ["国有资本经营"]
            page_text = doc.page_texts[page - 1] if page <= len(doc.page_texts) else ""
            original_note = note_refs[0]["span"]
            actual_word = dict(_NOTE_SCOPE_WORDS)[actual]
            note_compact = note[0]
            target_compact = actual_word + "预算"
            replace_word = label + "预算"
            idx = note_compact.find(target_compact)
            if idx < 0:
                target_compact = actual_word
                replace_word = label
                idx = note_compact.find(target_compact)

            replacement = original_note
            if idx >= 0:
                c_lo = note.start() + idx
                c_hi = c_lo + len(target_compact)
                note_raw_lo = text.positions[note.start()]
                word_raw_lo = text.positions[c_lo]
                word_raw_hi = text.positions[c_hi - 1] + 1
                rel_lo = word_raw_lo - note_raw_lo
                rel_hi = word_raw_hi - note_raw_lo
                if 0 <= rel_lo < rel_hi <= len(original_note):
                    replacement = original_note[:rel_lo] + replace_word + original_note[rel_hi:]
            finding = text_issue(
                self, text, note.start(), note.end(),
                f"《{literal}》表题为“{label}”，表下注释却写“{actual_word}”。"
                f"请将表注改为与表题一致的{label}口径；如本表无数据，空表说明仍按本表资金口径保留。",
                evidence=title_refs, table_title=literal, note_text=note[0],
                title_scope=key, note_scope=actual,
                expected_scope_word=label, actual_scope_word=actual_word,
                no_data_disclosed=_empty_table_note_present(page_text, keywords),
                remediation_edit={"original": original_note, "replacement": replacement},
                suggestion=f"将表注改为“{replacement.rstrip('。')}”。",
            )
            if finding:
                findings.append(finding)
        return findings


ALL_RULES.extend([N12_TableTitleNoteScope()])
