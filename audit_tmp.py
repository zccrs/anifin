import gzip, json, collections, statistics

d = json.load(gzip.open('/home/abc/.hermes/workspace/chaseanime/builtin_meta/catalog.json.gz', 'rt', encoding='utf-8'))
works = d['works']

print('total works', len(works))
# rating field presence/types
def fnum(v):
    try:
        return float(v)
    except Exception:
        return None

missing_work_rating = 0
ep_rating_total = ep_rating_missing = 0
season_no_rating = 0
multi = []
for w in works:
    if not str(w.get('rating') or '').strip():
        missing_work_rating += 1
    seasons = [s for s in (w.get('seasons') or []) if isinstance(s, dict)]
    for s in seasons:
        if 'rating' not in s:
            season_no_rating += 1
        for e in (s.get('episodes') or []):
            ep_rating_total += 1
            if not str(e.get('rating') or '').strip():
                ep_rating_missing += 1
    if len(seasons) > 1:
        multi.append((w, seasons))

print('works missing work.rating:', missing_work_rating)
print('season objects:', season_no_rating, 'with rating field:', sum(1 for w in works for s in (w.get('seasons') or []) if 'rating' in s))
print('episodes total:', ep_rating_total, 'missing ep.rating:', ep_rating_missing)

print('multi-season works:', len(multi))
print('multi-season with empty work.rating:', sum(1 for w, s in multi if not str(w.get('rating') or '').strip()))

# does work.rating differ from mean of all episode ratings?
diff_large = 0
samples = []
for w, seasons in multi:
    rs = [fnum(e.get('rating')) for s in seasons for e in (s.get('episodes') or [])]
    rs = [r for r in rs if r is not None]
    wr = fnum(w.get('rating'))
    if rs and wr is not None:
        mean = sum(rs) / len(rs)
        if abs(mean - wr) >= 0.6:
            diff_large += 1
            samples.append((w['id'], w['title'], wr, round(mean, 2), len(rs)))
print('multi-season works where work.rating differs >=0.6 from mean(ep ratings):', diff_large)
for x in samples[:20]:
    print('  ', x)

# per-season mean vs work.rating: how many multi-season works have seasons whose ep-mean differs (rounded 1dp) from work rating
differ = 0
differ_works = 0
for w, seasons in multi:
    wr = fnum(w.get('rating'))
    anydiff = False
    for s in seasons:
        rs = [fnum(e.get('rating')) for e in (s.get('episodes') or [])]
        rs = [r for r in rs if r is not None]
        if rs and wr is not None:
            m = round(sum(rs) / len(rs), 1)
            if abs(m - wr) >= 0.1:
                differ += 1
                anydiff = True
    if anydiff:
        differ_works += 1
print('multi-season works where at least one season ep-mean rounds != work.rating:', differ_works, '/', len(multi), ' season instances differing:', differ)

# 青之箱 detail
for w, seasons in multi:
    if w['id'] == '4b87476191de':
        print('--- 青之箱 ---')
        print('work rating', w['rating'], 'seasons', len(seasons), 'quarters', w.get('quarters'))
        for s in seasons:
            rs = [fnum(e.get('rating')) for e in (s.get('episodes') or [])]
            rs2 = [r for r in rs if r is not None]
            print(' season', s.get('season'), 'eps', len(rs), 'rated', len(rs2),
                  'mean', round(sum(rs2)/len(rs2), 2) if rs2 else None,
                  'min', min(rs2) if rs2 else None, 'max', max(rs2) if rs2 else None,
                  'has rating key', 'rating' in s)

# duplicate titles with same tmdb
by_tmdb = collections.defaultdict(list)
for w in works:
    if w.get('tmdb'):
        by_tmdb[str(w['tmdb'])].append(w)
dups = {k: v for k, v in by_tmdb.items() if len(v) > 1}
print('tmdb ids with multiple works:', len(dups))
for k, v in list(dups.items())[:15]:
    print('  tmdb', k, [(x['id'], x['title'], x['year'], x['rating'], x.get('episodes'), len(x.get('seasons') or [])) for x in v])

# find the 青之箱 2026 sibling
for w in works:
    if w['id'] == 'cae394b9b02d' or ('青之箱' in w['title'] and w['id'] != '4b87476191de'):
        print('SIBLING:', w['id'], w['title'], w['year'], w['rating'], w.get('episodes'), w.get('tmdb'), [ (s.get('season'), len(s.get('episodes') or [])) for s in w.get('seasons') or [] ], w.get('quarters'))

# episode rating identical across all episodes (flat)
flat = 0
for w in works:
    rs = [fnum(e.get('rating')) for s in w.get('seasons') or [] for e in (s.get('episodes') or [])]
    rs = [r for r in rs if r is not None]
    if len(rs) >= 3 and len(set(rs)) == 1:
        flat += 1
print('works with >=3 episodes all same rating:', flat)

# rating value distribution (work)
dist = collections.Counter(str(w.get('rating')) for w in works)
print('top work rating values:', dist.most_common(12))
# multi-season work ratings distribution vs single
ms = sum(1 for w in works if len([s for s in (w.get('seasons') or []) if isinstance(s,dict)]) > 1)
print('multi-season count', ms)
