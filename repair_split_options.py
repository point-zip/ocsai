"""将拆行选择题迁移到独立新库。冲突组全部删除，等待重新作答。"""
import argparse
import json
import sqlite3
from collections import defaultdict
from contextlib import closing
from pathlib import Path

import cache
from normalize import DEFAULT_SEPARATORS, choice_rows, remap_answer


def repair(src: Path, dst: Path) -> dict:
    stats = dict(merged=0, deleted=0, repaired=0, skipped=0, removed_hits=0)
    with closing(sqlite3.connect(src.resolve().as_uri() + '?mode=ro', uri=True)) as source:
        dst.touch(exist_ok=False)
        with closing(sqlite3.connect(dst)) as db:
            source.backup(db)
            db.execute('PRAGMA journal_mode=DELETE')
            db.row_factory = sqlite3.Row
            groups = defaultdict(list)
            for row in db.execute("SELECT * FROM answers WHERE qtype IN ('single','multiple')"):
                opts = json.loads(row['options'])
                title, kind = row['question'], row['qtype']
                if cache.legacy_key(title, opts, kind) != row['key']:
                    # 图片摘要或截断字段无法复原，绝不重算覆盖。
                    continue
                logical = [text for _, text in choice_rows(opts)]
                target = cache.legacy_key(title, logical, kind)
                groups[target].append((row, logical))

            with db:
                for target, group in groups.items():
                    if all(row['key'] == target for row, _ in group):
                        continue
                    row, options = max(group, key=lambda pair: pair[0]['created_at'])
                    answers = set()
                    for item, _ in group:
                        answer = json.loads(item['payload']).get('answer')
                        mapped = remap_answer(answer, options) if isinstance(answer, str) else None
                        if not mapped:
                            break
                        answers.add(tuple(sorted(mapped.split(DEFAULT_SEPARATORS[0]))))
                    if not mapped:
                        stats['skipped'] += len(group)
                        continue
                    hits = sum(item['hits'] for item, _ in group)
                    conflict = len(answers) > 1
                    for item, _ in group:
                        if conflict or item['key'] != row['key']:
                            db.execute('DELETE FROM answers WHERE key=?', (item['key'],))
                    if conflict:
                        stats['deleted'] += len(group)
                        stats['removed_hits'] += hits
                    else:
                        db.execute('UPDATE answers SET key=?, options=?, hits=? WHERE key=?',
                                   (target, json.dumps(options, ensure_ascii=False), hits, row['key']))
                        stats['merged'] += len(group) - 1
                        stats['repaired'] += int(len(group) == 1)
                if db.execute('PRAGMA integrity_check').fetchone()[0] != 'ok':
                    raise ValueError('数据库完整性检查失败')
    return stats


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('src', type=Path)
    parser.add_argument('dst', type=Path)
    args = parser.parse_args()
    print(repair(args.src, args.dst))
