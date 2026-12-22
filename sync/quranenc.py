"""QuranEnc.com translations: keep our copies at QuranEnc's latest version.

QuranEnc's terms for re-publishing: the text is not modified, QuranEnc is
cited, the version number is mentioned, and the translation is updated to
the latest version. Each data repo's README lists every item with its
version; that README on main is the record of what we publish.

Daily, from check.py:
  1. One request for all listed versions (/translations/versions/0), plus
     /translations/updates?key=… for the keys QuranEnc serves but does not
     list.
  2. Items whose README version differs: QuranEnc's SQLite file (one
     request) shows whether any words changed. Only then is the exact text
     read from the API (114 requests, one per surah; the SQLite files
     collapse double spaces) and converted as scripts/tafseer/
     import_quranenc.py in the app repo did, and compared with main.
  3. Text unchanged → only the README's version cell, committed on main
     (the app never reads READMEs). Text changed → one pull request per
     repo (branch quranenc/updates) with the changed juz files and the
     README rows; it is only touched again when its content would change.
  4. Names and removals (check_listing): each item's QuranEnc page, in the
     translation's own language where QuranEnc has that interface, else in
     English. A title that differs from the name in Tafseer-Index replaces
     it there (one commit on main; the app reads the index). A page that is
     gone (QuranEnc withdrew it: only what its website lists may be shown)
     is only reported: removing a translation is decided by hand.
"""
import hashlib
import html
import io
import json
import re
import sqlite3
import tempfile
import time
import traceback
import zipfile
from datetime import datetime, timezone

from common import CONFIG, OWNER, HttpError, compact, request
from convert import compare_tafseer, juz_of

API = 'https://quranenc.com/api/v1'
SITE = 'https://quranenc.com'
BRANCH = 'quranenc/updates'
LISTING = 'QuranEnc: withdrawn translations (decide by hand)'
RENAMED = 'QuranEnc: names updated'


def _get_json(url):
    time.sleep(1)  # one request a second: be a light client
    return json.loads(request(url)[1].decode('utf-8'))


def versions(keys):
    """{key: {version, last_update, database_url}} from QuranEnc."""
    out = {v['key']: v for v in _get_json(f'{API}/translations/versions/0')}
    for key in keys:
        if key not in out:  # served, but not in QuranEnc's public list
            try:
                v = _get_json(f'{API}/translations/updates?key={key}')
            except HttpError as e:
                if e.status != 400:  # 400 "Invalid translation id": no version any more
                    raise
                continue
            if isinstance(v, dict) and v.get('version'):
                out[key] = v
    return out


def version_cell(v):
    """The README's Version cell, e.g. '1.0.9 (2026-12-15)'."""
    day = datetime.fromtimestamp(int(v['last_update']), timezone.utc).strftime('%Y-%m-%d') if v.get('last_update') else '?'
    return f'{v["version"]} ({day})'


def readme_versions(readme):
    """{key: version} from a README's table rows (row with browse/<key>)."""
    out = {}
    for line in readme.splitlines():
        if line.startswith('| `') and 'quranenc.com/en/browse/' in line:
            key = line.split('quranenc.com/en/browse/', 1)[1].split(')', 1)[0]
            out[key] = line.rstrip().rstrip('|').rsplit('|', 1)[1].strip().split(' ')[0]
    return out


def set_versions(readme, cells):
    """README with the Version cell of each key's row replaced."""
    lines = readme.split('\n')
    for i, line in enumerate(lines):
        if line.startswith('| `') and 'quranenc.com/en/browse/' in line:
            key = line.split('quranenc.com/en/browse/', 1)[1].split(')', 1)[0]
            if key in cells:
                head = line.rstrip().rstrip('|').rsplit('|', 1)[0]
                lines[i] = f'{head}| {cells[key]} |'
    return '\n'.join(lines)


def ayah_html(translation, footnotes):
    """As import_quranenc.py: the translation, then one <p> per footnote line."""
    parts = [f'<p>{html.escape(translation.strip(), quote=False)}</p>']
    for line in (footnotes or '').strip().splitlines():
        if line.strip():
            parts.append(f'<p>{html.escape(line.strip(), quote=False)}</p>')
    return ''.join(parts)


def texts_from_sqlite(key):
    """{"sura:aya": html} from QuranEnc's SQLite download (one request), or
    None when there is none. Only for spotting changes: these files collapse
    double spaces, so compare them with `same_words`, never byte for byte."""
    time.sleep(1)
    try:
        body = request(f'https://quranenc.com/downloads/sqlite/{key}.zip')[1]
    except HttpError as e:
        if e.status == 404:
            return None
        raise
    z = zipfile.ZipFile(io.BytesIO(body))
    name = next(n for n in z.namelist() if n.endswith(('.sqlite', '.db', '.sqlite3')))
    with tempfile.NamedTemporaryFile(suffix='.sqlite') as tmp:
        tmp.write(z.read(name))
        tmp.flush()
        db = sqlite3.connect(tmp.name)
        rows = db.execute('SELECT sura, aya, translation, footnotes FROM translations').fetchall()
        db.close()
    return {f'{int(s)}:{int(a)}': ayah_html(t, f) for s, a, t, f in rows if (t or '').strip()}


def same_words(old_files, texts):
    """True when every ayah has the same words (spaces ignored)."""
    norm = lambda t: ' '.join(t.split())
    old = {}
    for j in range(1, 31):
        old.update(json.loads(old_files[j]))
    return old.keys() == texts.keys() and all(norm(old[k]) == norm(texts[k]) for k in old)


def files_from_api(key):
    """{juz: compact JSON text} for all 30 juz, read surah by surah from
    QuranEnc's API exactly as import_quranenc.py did (its SQLite files
    collapse double spaces, so they don't match the published text)."""
    by_juz = {j: {} for j in range(1, 31)}
    count = 0
    for sura in range(1, 115):
        time.sleep(0.5)
        answer = json.loads(request(f'{API}/translation/sura/{key}/{sura}')[1].decode('utf-8'))
        if not isinstance(answer, dict) or not isinstance(answer.get('result'), list):
            raise RuntimeError(f'{key}: QuranEnc\'s API gives no data for surah {sura}')
        for item in answer['result']:
            count += 1
            if not (item.get('translation') or '').strip():
                continue  # unfinished translations: the app shows "no text for this ayah"
            k = f'{int(item["sura"])}:{int(item["aya"])}'
            by_juz[juz_of(k)][k] = ayah_html(item['translation'], item.get('footnotes'))
    if count != 6236:
        raise RuntimeError(f'{key}: QuranEnc\'s API gave {count} ayat, expected 6236')
    return {j: compact(by_juz[j]) for j in range(1, 31)}


def git_blob_sha(content: bytes):
    return hashlib.sha1(b'blob %d\0' % len(content) + content).hexdigest()


MAX_API_ITEMS = 3     # full downloads per run (114 requests each); the rest wait for the next run
WAITING = 'Waiting for the next run'


def check(gh, report, dry, changes_table):
    """Run the daily QuranEnc check; findings go into `report`."""
    items = [i for i in CONFIG.get('quranenc') or [] if not i.get('untracked')]
    if not items:
        return
    current = versions([i['key'] for i in items])
    by_repo = {}
    for it in items:
        by_repo.setdefault(it['repo'], []).append(it)
    budget = [MAX_API_ITEMS]
    for repo, its in by_repo.items():
        try:
            check_repo(gh, report, dry, changes_table, repo, its, current, budget)
        except Exception as e:
            report.errors.append(f'QuranEnc check of `{repo}` stopped: {e}')
            traceback.print_exc()


def check_repo(gh, report, dry, changes_table, repo, its, current, budget):
    commit = gh.head(repo)
    readme = gh.raw(repo, commit, 'README.md').decode('utf-8')
    published = readme_versions(readme)
    prs = gh.pulls(repo, BRANCH, 'all')
    open_pr = next((p for p in prs if p['state'] == 'open'), None)
    in_pr = {}
    if open_pr:
        branch = gh.head(repo, BRANCH)
        in_pr = readme_versions(gh.raw(repo, branch, 'README.md').decode('utf-8'))

    same, changed, carried = {}, [], []     # key → cell; [(item, v, diff, files)]; [(item, v)]
    for it in its:
        key = it['key']
        v = current.get(key)
        if not v:
            report.errors.append(f'QuranEnc `{key}` ({it["language"]}, `{repo}/{it["slug"]}`): QuranEnc no longer gives '
                                 f'a version for it (removed or renamed?) — check https://quranenc.com/en/browse/{key}')
            continue
        if published.get(key) == v['version']:
            continue
        if open_pr and in_pr.get(key) == v['version']:
            carried.append((it, v))     # already waiting in the open pull request
            continue
        try:
            old = {j: gh.raw(repo, commit, f'{it["slug"]}/{j}.json').decode('utf-8') for j in range(1, 31)}
            texts = texts_from_sqlite(key)
            if texts is not None and same_words(old, texts):
                diff = []
            elif budget[0] <= 0:
                report.add(WAITING, f'QuranEnc {it["language"]} (`{key}`) {published.get(key, "?")} → {v["version"]} '
                                    f'(at most {MAX_API_ITEMS} full downloads per run)')
                continue
            else:  # (likely) changed: the exact text from the API
                budget[0] -= 1
                new = files_from_api(key)
                diff = compare_tafseer(old, new)
        except Exception as e:
            report.errors.append(f'QuranEnc `{key}` ({it["language"]}): {e}')
            traceback.print_exc()
            continue
        if diff:
            changed.append((it, v, diff, {f'{it["slug"]}/{j}.json': new[j].encode('utf-8')
                                          for j in sorted({juz_of(k) for k, _, _ in diff})}))
        else:
            same[key] = version_cell(v)
            report.add('Checked: no differences',
                       f'QuranEnc {it["language"]} (`{key}`) {published.get(key, "?")} → {v["version"]}: '
                       f'text unchanged, version noted in `{repo}` README')

    if not changed and not open_pr:
        if same:   # only version numbers: straight onto main (the app never reads READMEs)
            if dry:
                report.add('Would open a pull request (dry run)',
                           f'`{repo}` README on main: versions of {", ".join(sorted(same))} (text unchanged)')
            else:
                gh.put_file(repo, 'README.md', set_versions(readme, same).encode('utf-8'),
                            'QuranEnc: new version numbers, text unchanged (' + ', '.join(sorted(same)) + ')')
        return
    if not changed and not same:
        return     # the open pull request already holds everything

    # One pull request per repo: what it already carries + what is new now.
    files = {}
    if carried:
        main_blobs, pr_blobs = gh.blobs(repo, commit), gh.blobs(repo, branch)
        for it, _ in carried:
            for path, (sha, _) in pr_blobs.items():
                if path.startswith(f'{it["slug"]}/') and main_blobs.get(path, (None,))[0] != sha:
                    files[path] = gh.raw(repo, branch, path)
    for _, _, _, fs in changed:
        files.update(fs)
    cells = dict(same)
    cells.update({it['key']: version_cell(v) for it, v in carried})
    cells.update({it['key']: version_cell(v) for it, v, _, _ in changed})
    files['README.md'] = set_versions(readme, cells).encode('utf-8')

    everyone = [(it, v) for it, v in carried] + [(it, v) for it, v, _, _ in changed]
    names = ', '.join(f'{it["language"]} {published.get(it["key"], "?")} → {v["version"]}' for it, v in everyone)
    title = f'QuranEnc updates: {names}' if len(names) < 200 else f'QuranEnc updates: {len(everyone)} translations'
    old_parts = {}
    if open_pr:
        for part in ('\n' + (open_pr.get('body') or '')).split('\n### ')[1:]:
            m = re.search(r'`([a-z0-9_]+)`', part.split('\n', 1)[0])   # the heading names the key
            if m:
                old_parts[m.group(1)] = '### ' + part.split('\n\nMerging publishes it', 1)[0].strip()
    parts = [old_parts.get(it['key'], f'### {it["language"]} — `{it["key"]}` → **{version_cell(v)}**') for it, v in carried]
    for it, v, diff, fs in changed:
        juz = sorted({juz_of(k) for k, _, _ in diff})
        parts.append(f'### {it["language"]} — [`{it["key"]}`](https://quranenc.com/en/browse/{it["key"]}) '
                     f'{published.get(it["key"], "?")} → **{version_cell(v)}**\n\n'
                     f'**{len(diff)} ayah(s) changed** in juz {", ".join(map(str, juz))} (`{it["slug"]}/`):\n\n{changes_table(diff)}')
    if same:
        parts.append('### Version number only (text unchanged)\n\n' + '\n'.join(f'- `{k}` → {c}' for k, c in sorted(same.items())))
    body = ('QuranEnc.com published new versions of translations the app uses. Their terms ask us to keep each one at '
            'the latest version, unmodified, with the version number shown (the README rows are updated too).\n\n'
            + '\n\n'.join(parts) +
            '\n\nMerging publishes it: within about an hour the fingerprints update and phones that already have '
            'one of these translations re-download only the changed juz.\n\n'
            f'Opened by the daily check in {OWNER}/QUL-Sync.')
    summary = f'{len(everyone)} translation(s): {names}'
    if dry:
        report.add('Would open a pull request (dry run)', f'{title} → `{repo}`')
        return
    if any(p['state'] == 'closed' and not p.get('merged_at') and p['title'] == title for p in prs):
        report.add('Checked: no differences', f'`{repo}`: you closed "{title}" without merging — not proposed again '
                                              f'until QuranEnc publishes another version')
        return
    gh.commit_files(repo, BRANCH, files, title)
    pr, created = gh.open_or_update_pr(repo, BRANCH, title, body)
    report.add('Ready for your review', f'[{title}]({pr["html_url"]}) — {summary}' + ('' if created else ' (updated)'))


# ─── 4. Names and removals ───────────────────────────────────────────

def _page_title(page):
    """The translation's title on its QuranEnc page (the first heading)."""
    m = re.search(r'<h[12][^>]*>(.*?)</h[12]>', page, re.S)
    return re.sub(r'\s+', ' ', html.unescape(re.sub(r'<[^>]+>', '', m.group(1)))).strip() if m else ''


def check_listing(gh, report, dry=False):
    """Follow QuranEnc's names and warn when a translation leaves its
    website (Abdullah Radman, 2026-12-22: show the name as published, in
    the translation's language where QuranEnc has that interface, else
    English; only what the website lists may be shown)."""
    items = [i for i in CONFIG.get('quranenc') or [] if not i.get('untracked')]
    if not items:
        return
    index_text = gh.raw('Tafseer-Index', gh.head('Tafseer-Index'), 'languages.json').decode('utf-8')
    index = json.loads(index_text)
    renames = []
    ours = {(t['repo'], t['slug']): (code, t['name'])
            for code, lang in index['languages'].items() for t in lang['tafsirs']}
    home = request(f'{SITE}/en/home')[1].decode('utf-8', 'ignore')
    interfaces = set(re.findall(r'quranenc\.com/([a-z]{2,3})/home', home))
    for it in items:
        key = it['key']
        code, name = ours.get((it['repo'], it['slug']), (None, None))
        if code is None:
            continue  # not in our index (any more)
        # A translation page links to its surahs (browse/<key>/1); a missing
        # one gives 404 or a redirect to the home page. Some interfaces
        # (e.g. Dari) redirect even for listed translations: then English.
        page, url = '', ''
        for loc in dict.fromkeys([code if code in interfaces else 'en', 'en']):
            url = f'{SITE}/{loc}/browse/{key}'
            time.sleep(1)  # one request a second: be a light client
            try:
                body = request(url)[1].decode('utf-8', 'ignore')
            except HttpError as e:
                if e.status != 404:
                    raise
                continue
            if f'browse/{key}/1' in body:
                page = body
                break
        title = _page_title(page)
        if not page:
            report.add(LISTING, f'**{it["language"]}** `{key}` is no longer on QuranEnc\'s website ({url}). '
                                f'Their terms allow only what the website lists: decide whether to remove it '
                                f'(`{it["repo"]}/{it["slug"]}`).')
        elif it.get('name_note'):
            continue  # name agreed by hand (see the note in config.json)
        elif title and title != name:
            renames.append((it, name, title, url))
    if not renames:
        return
    # Only the name lines change: the index has its own layout.
    text, done = index_text, []
    for it, old, new, url in renames:
        line_old = f'"name": {json.dumps(old, ensure_ascii=False)}'
        if text.count(line_old) != 1:
            report.errors.append(f'QuranEnc `{it["key"]}`: could not rename "{old}" to "{new}" in Tafseer-Index '
                                 f'(name found {text.count(line_old)} times) — change it by hand ({url}).')
            continue
        text = text.replace(line_old, f'"name": {json.dumps(new, ensure_ascii=False)}')
        done.append((it, old, new))
    if not done:
        return
    json.loads(text)  # still valid
    if dry:
        for it, old, new in done:
            report.add(RENAMED, f'(dry run) **{it["language"]}**: "{old}" → "{new}"')
        return
    gh.put_file('Tafseer-Index', 'languages.json', text.encode('utf-8'),
                'QuranEnc names: ' + ', '.join(it['language'] for it, _, _ in done))
    for it, old, new in done:
        report.add(RENAMED, f'**{it["language"]}**: "{old}" → "{new}" (Tafseer-Index; phones get it on their next app open)')
