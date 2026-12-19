#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
MCCS 文件存放位置双向同步脚本
- 读 Cloudflare KV 的 meta:releases
- 对每个文件计算「目标位置」和「当前位置」，不一致则搬迁：
    目标仓库 / 当前网站 -> 拼接分片上传 GitHub Release，写 github_url，删 KV 分片
    目标网站 / 当前仓库 -> 从 github_url 下载，按 8MB 分片写回 KV，重建元数据，清 github_url
- 目标位置：f.storage='web'|'repo' 优先；否则按版本顺序（前 KEEP 个网站，更早的仓库）
- 幂等：位置一致跳过；asset 同名复用；--dry-run 只打印计划
环境变量：CF_ACCOUNT_ID / CF_API_KEY / CF_EMAIL / CF_KV_NS / GH_TOKEN(上传仓库需要)
"""
import os, sys, json, base64, math, re, urllib.request, urllib.error, urllib.parse

CF_ACC = os.environ.get('CF_ACCOUNT_ID', '')
CF_KEY = os.environ.get('CF_API_KEY', '')
CF_EMAIL = os.environ.get('CF_EMAIL', '')
CF_NS = os.environ.get('CF_KV_NS', '')
GH_TOKEN = os.environ.get('GH_TOKEN', '')
GH_REPO = os.environ.get('GH_REPO', 'fjvskkr2b8-cmd/MCCS')
KEEP = int(os.environ.get('ARCHIVE_KEEP', '3'))
CHUNK = 8 * 1024 * 1024
DRY = '--dry-run' in sys.argv

KVBASE = f'https://api.cloudflare.com/client/v4/accounts/{CF_ACC}/storage/kv/namespaces/{CF_NS}'
CFH = {'X-Auth-Email': CF_EMAIL, 'X-Auth-Key': CF_KEY}
GH_API = 'https://api.github.com'
GH_H = {'Authorization': 'Bearer ' + GH_TOKEN, 'Accept': 'application/vnd.github+json',
        'X-GitHub-Api-Version': '2022-11-28', 'User-Agent': 'mccs-archiver'}


def cf_req(method, path, data=None, ctype=None):
    h = dict(CFH)
    if ctype:
        h['Content-Type'] = ctype
    req = urllib.request.Request(KVBASE + path, data=data, headers=h, method=method)
    with urllib.request.urlopen(req, timeout=180) as r:
        return r.read()


def cf_get_raw(key):
    try:
        return cf_req('GET', '/values/' + key)
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None
        raise


def cf_get_json(key):
    raw = cf_get_raw(key)
    return json.loads(raw.decode('utf-8')) if raw is not None else None


def cf_put(key, data, ctype='application/octet-stream'):
    return cf_req('PUT', '/values/' + key, data=data, ctype=ctype)


def cf_delete(key):
    try:
        cf_req('DELETE', '/values/' + key)
    except urllib.error.HTTPError as e:
        if e.code != 404:
            raise


def cf_list(prefix):
    keys, cursor = [], None
    while True:
        p = f'/keys?prefix={urllib.parse.quote(prefix)}&limit=1000' + (f'&cursor={cursor}' if cursor else '')
        d = json.loads(cf_req('GET', p).decode('utf-8'))
        keys += [k['name'] for k in (d.get('result') or [])]
        ri = d.get('result_info') or {}
        if ri.get('truncated') and ri.get('cursor'):
            cursor = ri['cursor']
        else:
            break
    return keys


def gh_req(method, path, data=None):
    body = json.dumps(data).encode('utf-8') if data is not None else None
    req = urllib.request.Request(GH_API + path, data=body, headers=GH_H, method=method)
    with urllib.request.urlopen(req, timeout=120) as r:
        out = r.read()
    return json.loads(out.decode('utf-8')) if out else None


def safe_tag(version):
    """把版本号清洗成合法的 git tag：只留字母数字点横线，其余转横线。
    纯中文等场景清洗后若太短，追加短 hash 保证不同版本不冲突。"""
    v = str(version or 'ver')
    s = re.sub(r'[^0-9A-Za-z._-]+', '-', v).strip('-._')
    if len(s) < 3:  # 中文被清空或只剩很短前缀，用 hash 兜底
        import hashlib
        h = hashlib.sha1(v.encode('utf-8')).hexdigest()[:8]
        s = (s + '-' + h).strip('-')
    return s or 'archive'


def ensure_version_release(version, date=''):
    """每个版本一个独立 Release 帖（tag=清洗版本号，name=版本号），幂等复用。"""
    tag = safe_tag(version)
    try:
        return gh_req('GET', f'/repos/{GH_REPO}/releases/tags/{urllib.parse.quote(tag)}')['id']
    except urllib.error.HTTPError as e:
        if e.code != 404:
            raise
        body = f'本站历史版本 **{version}** 的安装包归档。\n\n- 发布日期：{date or "未知"}\n- 由 GitHub Actions 从本站自动同步，文件按版本分帖存放。'
        rel = gh_req('POST', f'/repos/{GH_REPO}/releases', {
            'tag_name': tag,
            'name': str(version),
            'body': body,
        })
        print(f'    新建版本帖: {version} (tag={tag}, id={rel["id"]})')
        return rel['id']


def list_assets(rid):
    assets, page = {}, 1
    while True:
        arr = gh_req('GET', f'/repos/{GH_REPO}/releases/{rid}/assets?per_page=100&page={page}')
        if not arr:
            break
        for a in arr:
            assets[a['name']] = a['browser_download_url']
        page += 1
    return assets


def upload_asset(rid, name, data):
    url = f'https://uploads.github.com/repos/{GH_REPO}/releases/{rid}/assets?name={urllib.parse.quote(name)}'
    h = dict(GH_H)
    h['Content-Type'] = 'application/octet-stream'
    req = urllib.request.Request(url, data=data, headers=h, method='POST')
    with urllib.request.urlopen(req, timeout=600) as r:
        return json.loads(r.read().decode('utf-8'))['browser_download_url']


def safe_name(name):
    return (name or 'file').replace('/', '_').replace('\\', '_')


def hard_delete(fid):
    for prefix in ('part:' + fid + ':', 'binpart:' + fid + ':'):
        for k in cf_list(prefix):
            cf_delete(k)
    cf_delete('file:' + fid)


def file_in_web(fid, meta_hint=None):
    """判断文件分片是否在网站：file: 元数据存在即视为在网站。"""
    return cf_get_json('file:' + fid) is not None


def assemble_file(fid, meta):
    n = int(meta.get('parts') or 1)
    is_bin = meta.get('enc') == 'bin'
    prefix = 'binpart:' if is_bin else 'part:'
    out = bytearray()
    for i in range(n):
        raw = cf_get_raw(f'{prefix}{fid}:{i}')
        if raw is None:
            raise RuntimeError(f'分片缺失: {prefix}{fid}:{i}')
        out += raw if is_bin else base64.b64decode(raw)
    return bytes(out)


def to_repo(fid, f, rid, assets):
    """网站 -> 仓库：拼接、上传、写外链、删分片。"""
    meta = cf_get_json('file:' + fid)
    if not meta:
        print(f'    [跳过] {fid} 元数据不存在')
        return False
    data = assemble_file(fid, meta)
    size = int(meta.get('size') or 0)
    if size and len(data) != size:
        print(f'    [跳过] {fid} 大小不符 {len(data)} != {size}')
        return False
    aname = fid + '__' + safe_name(f.get('name'))
    url = assets.get(aname)
    if not url:
        url = upload_asset(rid, aname, data)
        assets[aname] = url
    f['github_url'] = url
    f['archived'] = True
    f.pop('archivePending', None)
    hard_delete(fid)
    print(f'    已搬到仓库: {url}')
    return True


def to_web(fid, f):
    """仓库 -> 网站：下载外链、分片写回 KV、重建元数据、清外链。"""
    url = f.get('github_url')
    if not url:
        print(f'    [跳过] {fid} 没有 github_url，无法拉回')
        return False
    req = urllib.request.Request(url, headers={'User-Agent': 'mccs-restore'})
    total = 0
    idx = 0
    with urllib.request.urlopen(req, timeout=600) as resp:
        mime = (resp.headers.get('Content-Type') or 'application/octet-stream').split(';')[0]
        parts = []
        buf = bytearray()
        while True:
            block = resp.read(1024 * 1024)  # 每次读 1MB，攒够 8MB 写一片
            if not block:
                break
            buf.extend(block)
            total += len(block)
            while len(buf) >= CHUNK:
                chunk = bytes(buf[:CHUNK])
                del buf[:CHUNK]
                parts.append(chunk)
        if buf:
            parts.append(bytes(buf))
    declared = int(f.get('size') or 0)
    if declared and total != declared:
        print(f'    [中止] {fid} 下载大小不符 {total} != {declared}，未改动本站数据')
        return False
    if not DRY:
        for i, chunk in enumerate(parts):
            cf_put(f'binpart:{fid}:{i}', chunk)
        meta = {'id': fid, 'name': f.get('name'), 'size': total, 'mime': mime or 'application/octet-stream',
                'parts': len(parts), 'enc': 'bin', 'uploadedAt': __import__('datetime').datetime.utcnow().isoformat() + 'Z'}
        cf_put('file:' + fid, json.dumps(meta, ensure_ascii=False).encode('utf-8'), 'application/json')
    f.pop('github_url', None)
    f.pop('archived', None)
    f.pop('archivePending', None)
    print(f'    已拉回网站: {total} 字节 / {len(parts)} 片')
    return True


def main():
    print(f'[{"DRY-RUN" if DRY else "LIVE"}] 存放位置同步启动，默认保留最新 {KEEP} 个版本在本站')
    rels = cf_get_json('meta:releases') or []
    print(f'当前版本数: {len(rels)}')
    if not rels:
        print('无版本，退出。')
        return

    plans = []  # (ri, fi, fid, f, target, current)
    for ri, rel in enumerate(rels):
        for fi, f in enumerate(rel.get('files', [])):
            fid = f['id']
            st = f.get('storage')
            if st in ('web', 'repo'):
                target = st
            else:
                target = 'web' if ri < KEEP else 'repo'
            in_web = file_in_web(fid, f)
            current = 'web' if in_web else ('repo' if f.get('github_url') else 'none')
            if current != target:
                plans.append((ri, fi, fid, f, target, current))

    if not plans:
        print('所有文件已在目标位置，无需同步。')
        return
    print(f'发现 {len(plans)} 个需要搬迁的文件:')
    for ri, fi, fid, f, target, current in plans:
        print(f'  [{f.get("name")}] 当前={current} 目标={target}')

    if DRY:
        print('dry-run 结束，未改动。')
        return

    # 按版本分别建帖：tag -> (release_id, assets)，同一版本的文件放同一个帖
    rel_cache = {}
    changed = False
    for ri, fi, fid, f, target, current in plans:
        try:
            if target == 'repo' and current == 'web':
                rel = rels[ri]
                version = rel.get('version') or ('version-' + str(ri))
                date = rel.get('date') or ''
                tag = safe_tag(version)
                if tag not in rel_cache:
                    rid = ensure_version_release(version, date)
                    rel_cache[tag] = (rid, list_assets(rid))
                ok = to_repo(fid, f, rel_cache[tag][0], rel_cache[tag][1])
            elif target == 'web' and current == 'repo':
                ok = to_web(fid, f)
            else:
                print(f'  [跳过] {f.get("name")} 当前={current} 目标={target} 暂不处理')
                ok = False
            changed = changed or ok
        except Exception as e:
            print(f'  [失败] {f.get("name")}: {e}')

    if changed:
        cf_put('meta:releases', json.dumps(rels, ensure_ascii=False).encode('utf-8'), 'application/json')
        print('已回写 meta:releases。')
    print('同步完成。')


if __name__ == '__main__':
    main()
