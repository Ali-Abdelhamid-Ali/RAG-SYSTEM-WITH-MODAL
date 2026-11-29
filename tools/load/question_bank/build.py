"""Build a seeded, source-linked JSONL question bank from exported chunks."""
import argparse
from collections import Counter, defaultdict
import json
import math
import random
import re
import unicodedata

from tools.load.question_bank.export_chunks import COURSES

WORDS = re.compile(r'[^\W_]+', re.UNICODE)
STOP = set('the a an and or of in to for is are with by on from as at be this that these which it its was were into their'.split())
TEMPLATES = {
    'en': [('definition', 'What does {a} mean in this topic?'), ('mechanism', 'How does {a} work?'),
           ('comparison', 'How are {a} and {b} different?'), ('clinical', 'How might {a} matter in a clinical case?'),
           ('list', 'List the key features of {a}.'), ('compound', 'Explain {a} and its relationship to {b}.'),
           ('followup', 'Could you clarify {a} with an example?')],
    'ar': [('definition', 'ما المقصود بمصطلح {a}؟'), ('mechanism', 'كيف تعمل آلية {a}؟'),
           ('comparison', 'ما الفرق بين {a} و {b}؟'), ('clinical', 'ما أهمية {a} في حالة سريرية؟'),
           ('list', 'اذكر أهم خصائص {a}.'), ('compound', 'اشرح {a} وعلاقته بـ {b}.'),
           ('followup', 'هل توضح {a} بمثال آخر؟')],
    'sd': [('definition', 'يعني شنو {a}؟'), ('mechanism', '{a} ده بيشتغل كيف؟'),
           ('comparison', 'الفرق شنو بين {a} و {b}؟'), ('clinical', 'في الحالة السريرية {a} ده مهم كيف؟'),
           ('list', 'وريني أهم نقاط {a}.'), ('compound', 'اشرح لي {a} وعلاقتو مع {b}.'),
           ('followup', 'ممكن توضح لي {a} بمثال؟')],
    'mixed': [('definition', 'شنو معنى {a} في الموضوع ده؟'), ('mechanism', 'كيف بتحصل process بتاعة {a}؟'),
              ('comparison', 'قارن بين {a} و {b} من ناحية function.'), ('clinical', 'كيف نفهم {a} في clinical case؟'),
              ('list', 'اكتب لي main features of {a}.'), ('compound', 'اشرح {a} and its relation to {b}.'),
              ('followup', 'ممكن example تاني يوضح {a}؟')],
}


def tokens(text):
    return set(WORDS.findall(unicodedata.normalize('NFKC', text).casefold()))


class Deduper:
    def __init__(self):
        self.index = defaultdict(set)
        self.sets = []
        self.normal = set()

    def add(self, text):
        words = tokens(text)
        normalized = ' '.join(WORDS.findall(unicodedata.normalize('NFKC', text).casefold()))
        candidates = set().union(*(self.index[w] for w in words)) if words else set()
        if not words or normalized in self.normal or any(
            len(words & self.sets[i]) / len(words | self.sets[i]) >= .8 for i in candidates
        ):
            return False
        index = len(self.sets)
        self.sets.append(words)
        self.normal.add(normalized)
        for word in words:
            self.index[word].add(index)
        return True


def phrases(chunks):
    docs = []
    for row in chunks:
        words = re.findall(r'[A-Za-z][A-Za-z-]{2,}', row['text'].lower())
        terms = Counter(' '.join(words[i:i+n]) for n in (1, 2, 3) for i in range(len(words)-n+1)
                        if all(w not in STOP for w in words[i:i+n]))
        docs.append(terms)
    freq = Counter(term for doc in docs for term in doc)
    return [sorted(doc, key=lambda term: (-doc[term] * math.log((len(docs)+1)/(freq[term]+1)+1), term))[:40]
            for doc in docs]


def harness_cases(path):
    """Read one case at a time, without loading the large harness file."""
    with open(path, encoding='utf-8') as source:
        for line in source:
            if '"cases"' in line:
                break
        buffer = ''
        depth = 0
        for line in source:
            if not buffer and line.lstrip().startswith(']'):
                break
            buffer += line
            # Cases are formatted as one object, indented two spaces.
            if line.startswith('  {'):
                depth += 1
            if line.startswith('  }'):
                depth -= 1
                if depth == 0:
                    yield json.loads(buffer.strip().rstrip(','))
                    buffer = ''
            if len(buffer) > 100_000:
                raise ValueError('harness case exceeds size limit')


def typo(text, rng):
    # Change a template word, leaving extracted technical terms intact.
    changes = [('Explain', 'Explan'), ('What', 'Wht'), ('List', 'Lst'),
               ('اشرح', 'اشرحح'), ('كيف', 'كييف'), ('ممكن', 'ممكنن'), ('شنو', 'شنوو')]
    choices = [(old, new) for old, new in changes if old in text]
    if not choices:
        return text
    old, new = rng.choice(choices)
    return text.replace(old, new, 1)


def build(chunks, count, seed=7, cases=(), typo_rate=0.05):
    if not 0 <= typo_rate <= 1:
        raise ValueError('typo_rate must be between 0 and 1')
    rng = random.Random(seed)
    terms = phrases(chunks)
    candidates = []
    for row, options in zip(chunks, terms):
        for i, a in enumerate(options):
            if len(options) < 2:
                continue
            b = options[(i + max(1, len(options)//2)) % len(options)]
            for lang, templates in TEMPLATES.items():
                for kind, template in templates:
                    candidates.append((row, lang, kind, template.format(a=a, b=b)))
    rng.shuffle(candidates)
    dedupe = Deduper()
    result = []
    resources = {str(row['resource_id']): row for row in chunks}
    for case in cases:
        material = case.get('material') or {}
        course = material.get('course_id')
        if course not in COURSES:
            continue
        text = case.get('question', '')
        if not dedupe.add(text):
            continue
        ref = material.get('resource_id')
        gold = case.get('gold_refs') or []
        if not ref:
            ref = next((item.get('resource_id') for item in gold if item.get('resource_id') in resources), None)
        resource = resources.get(str(ref))
        pages = next((item.get('pages') for item in gold if item.get('resource_id') == ref), None) or []
        result.append({'id': f'q{len(result)+1:06d}', 'course': course,
                       'resource': resource['resource_title'] if resource else None,
                       'lesson': resource.get('lesson') if resource else None,
                       'language': case.get('lang', 'unknown'), 'kind': case.get('kind', 'harness'),
                       'text': text, 'expected_resource_id': ref, 'expected_pages': pages})
        if len(result) == count:
            return result
    for row, lang, kind, text in candidates:
        if rng.random() < typo_rate:
            text = typo(text, rng)
        if dedupe.add(text):
            result.append({'id': f'q{len(result)+1:06d}', 'course': row['course'],
                           'resource': row['resource_title'], 'lesson': row.get('lesson'), 'language': lang, 'kind': kind,
                           'text': text, 'expected_resource_id': row['resource_id'],
                           'expected_pages': [row['page']] if row.get('page') is not None else []})
            if len(result) == count:
                break
    if len(result) != count:
        raise ValueError(f'only {len(result)} distinct questions possible; requested {count}')
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('chunks')
    parser.add_argument('--out', required=True)
    parser.add_argument('--count', type=int, default=5000)
    parser.add_argument('--seed', type=int, default=7)
    parser.add_argument('--typo-rate', type=float, default=0.05)
    parser.add_argument('--harness', default='tools/dev/harness_eval/cases_v2.json')
    args = parser.parse_args()
    if args.count < 1:
        parser.error('--count must be positive')
    with open(args.chunks, encoding='utf-8') as source:
        chunks = [json.loads(line) for line in source if line.strip()]
    if any(row['course'] not in COURSES for row in chunks):
        raise ValueError('unexpected course')
    result = build(chunks, args.count, args.seed, harness_cases(args.harness), args.typo_rate)
    with open(args.out, 'w', encoding='utf-8') as out:
        for row in result:
            out.write(json.dumps(row, ensure_ascii=False) + '\n')
    print(json.dumps({key: dict(Counter(row[key] for row in result))
                      for key in ('course', 'language', 'kind')}, ensure_ascii=False, sort_keys=True))


if __name__ == '__main__':
    main()
