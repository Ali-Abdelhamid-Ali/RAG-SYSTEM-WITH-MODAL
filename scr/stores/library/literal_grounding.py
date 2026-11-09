"""Conservative cited-literal checks, not a semantic-entailment verifier.

Only the raw model text and the actual cited chunk bodies are evidence. A
question, history, resource title, page metadata or uncited chunk cannot license
an invented numeric value or a verbatim quoted identifier. No unit conversion
or arithmetic equivalence is inferred. Nonliteral factual claims need separate
semantic evaluation and are outside this bounded policy.
"""
from dataclasses import dataclass
import re
import unicodedata
from typing import Mapping
from .answer_contract import CITED_LITERAL_REFUSALS
from .answer_contract import AnswerContractError, _GROUPED_INLINE_MARKER, _grouped_inline_labels

POLICY_VERSION='cited-literals-v1'
_NUMBER=re.compile(r'(?<![\w.,])[+\-\u2212\uff0b\uff0d]?\d+(?:[.,]\d+)*(?!\d|[.,]\d)')
_IDENTIFIER=re.compile(r'\b[^\W\d_]\w*\d[\w-]*\b',re.UNICODE)
_QUOTED=re.compile(r'"([^"\n]{1,160})"|“([^”\n]{1,160})”|‘([^’\n]{1,160})’|«([^»\n]{1,160})»|(?<!\w)\'([^\'\n]{1,160})\'(?!\w)')
_LIST_NUMBER=re.compile(r'(?m)^\s*\d+[.)]\s+')

@dataclass(frozen=True)
class LiteralGrounding:
    supported: bool
    checked_claims: int
    reason: str|None=None


def _normalize(value):
    # Decimal digit/whitespace normalization only. Case and decimal separators
    # retain their meaning: 12.5 != 125 and mg is never converted to g.
    text=''.join(str(unicodedata.decimal(c)) if c.isdecimal() else c for c in value)
    return ' '.join(text.split())


def _literals(text):
    text=_LIST_NUMBER.sub('',_GROUPED_INLINE_MARKER.sub('',text))
    numbers=set(_NUMBER.findall(_normalize(text)))|set(_IDENTIFIER.findall(_normalize(text)))
    quotes=tuple(_normalize(next(v for v in match.groups() if v is not None)) for match in _QUOTED.finditer(text))
    # Harness² L6 (2026-11-09): a quoted span with Arabic letters is a
    # translation of an English excerpt, not a verbatim quotation of it.
    return numbers,tuple(v for v in quotes if any(c.isalnum()for c in v) and not any('\u0600'<=c<='\u06ff' for c in v))


def _supported(claim,body):
    numbers,quotes=_literals(claim);source=_normalize(body)
    source_numbers,_=_literals(body)
    if not numbers<=source_numbers:return False
    for quote in quotes:
        before=r'(?<!\w)' if quote[0].isalnum()else ''
        after=r'(?!\w)' if quote[-1].isalnum()else ''
        if not re.search(before+re.escape(quote)+after,source):return False
    return True


def validate_cited_literals(text:str,source_texts:Mapping[str,str])->LiteralGrounding:
    """Check each citation-delimited claim against its own cited bodies only.

    Adjacent [S1][S2] markers form one citation group. List numbering and source
    markers are not claims. Trailing unmarked literals are denied rather than
    borrowing an earlier sentence's citation. Answers with no inline citations
    retain the separate existing general-knowledge policy.
    """
    matches=[]
    for match in _GROUPED_INLINE_MARKER.finditer(text):
        try:_grouped_inline_labels(match.group(1),declared=tuple(source_texts))
        except AnswerContractError:continue  # e.g. medical [S2-S4], not a sent label
        matches.append(match)
    if not matches:return LiteralGrounding(True,0)
    cursor=0;index=0;checked=0
    while index<len(matches):
        first=matches[index];last=first;labels=[]
        while True:
            for label in _grouped_inline_labels(matches[index].group(1),declared=tuple(source_texts)):
                if label not in labels:labels.append(label)
            last=matches[index];index+=1
            if index==len(matches) or text[last.end():matches[index].start()].strip():break
        claim=text[cursor:first.start()]
        checked+=1
        if not _supported(claim,'\n'.join(source_texts[label]for label in labels)):
            return LiteralGrounding(False,checked,'unsupported_cited_literal')
        cursor=last.end()
    if any(_literals(text[cursor:])):
        return LiteralGrounding(False,checked,'uncited_literal_claim')
    return LiteralGrounding(True,checked)


def strip_unsupported_citation_groups(text:str,source_texts:Mapping[str,str])->tuple[str,int]:
    """``text`` with the citation markers of each unsupported claim removed, and how many.

    Student-modes plan 2026-11-09 (owner: never throw the model's answer away).
    The claims are those ``validate_cited_literals`` checks; a claim whose
    literals its own cited excerpts do not contain keeps its words but loses
    its ``[S#]`` group, so the delivered answer never cites an excerpt for a
    value that excerpt does not state.  Uncited text is left as written.
    """
    matches=[]
    for match in _GROUPED_INLINE_MARKER.finditer(text):
        try:_grouped_inline_labels(match.group(1),declared=tuple(source_texts))
        except AnswerContractError:continue
        matches.append(match)
    spans=[];cursor=0;index=0
    while index<len(matches):
        first=matches[index];last=first;labels=[]
        while True:
            for label in _grouped_inline_labels(matches[index].group(1),declared=tuple(source_texts)):
                if label not in labels:labels.append(label)
            last=matches[index];index+=1
            if index==len(matches) or text[last.end():matches[index].start()].strip():break
        if not _supported(text[cursor:first.start()],'\n'.join(source_texts[label]for label in labels)):
            spans.append((first.start(),last.end()))
        cursor=last.end()
    for start,end in reversed(spans):
        text=text[:start].rstrip(' ')+text[end:]
    return text,len(spans)


def insufficient_literal_response(language:str)->str:
    return CITED_LITERAL_REFUSALS['ar' if language=='ar'else 'en']
