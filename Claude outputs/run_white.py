"""Тестирование методами «белого ящика»: эталон (shadow.py) против копии с ошибками."""
import json, shadow, shadow_err6

SETS = {
 "statements": [[], [(4, 1), (3, 6), (8, 9)]],
 "decisions":  [[], [(1, 4), (6, 3), (5, 5.5), (8, 9)]],
 "conditions": [[], [(3, 0)], [(1, 4), (4, 6), (5, 5.5), (8, 9)]],
 "combinatorial": [[], [(5, 2)], [(1, 4), (4, 7), (5, 6), (9, 8)]],
}
out = {}
for k, tests in SETS.items():
    rows = []
    for t in tests:
        e = shadow.shadow_length(t); a = shadow_err6.shadow_length(t)
        rows.append([t, e, a, "успешно" if e != a else "неуспешно"])
        print(f"{k:14} {str(t):40} ожидается {e:<5} получено {a:<5} {'ОШИБКА НАЙДЕНА' if e != a else '-'}")
    out[k] = rows
json.dump(out, open("white.json", "w", encoding="utf-8"), ensure_ascii=False)
