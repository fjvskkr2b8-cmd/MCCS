#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
MCCS 老版本自动归档脚本
- 读 Cloudflare KV 的 meta:releases
- 找出第 KEEP 个及更早的版本中尚未归档的文件
- 从 KV 分片拼出完整文件 -> 上传到 GitHub Release (tag=archive)
- 回写 github_url 到版本记录 -> 删除 KV 分片释放空间
幂等：已带 github_url 的文件跳过；同名 asset 已存在则复用链接。
"""
import os, sys, json, base64, urllib.request, urllib.error, urllib.parse

CF_ACC = os.environ.get('CF_ACCOUNT_ID', '')
CF_KEY = os.environ.get('CF_API_KEY', '')
CF_EMAIL = os.environ.get('CF_EMAIL', '')
CF_NS = os.environ.get('CF_KV_NS', '')
GH_TOKEN = os.environ.get('GH_TOKEN', '')
GH_REPO = os.environ.get('GH_REPO', 'fjvskkr2b8-cmd/MCCS')
KEEP = int(os.environ.get('ARCHIVE_KEEP', '3'))
ONLY_FILES = set(x for x in os.environ.get('ONLY_FILES', '').split(',') if x)  # 测试用：只归档这些 fileId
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
    r = urllib.request.urlopen(req, timeout=120)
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


def gh_req(method, path, data=None, raw=None, host=GH_API):
    h = dict(GH_H)
    body = None
    if raw is not None:
        body = raw
        h['Content-Type'] = 'application/octet-stream'
    elif data is not None:
        body = json.dumps(data).encode('utf-8')
        h['Content-Type'] = 'application/json'
    req = urllib.request.Request(host + path, data=body, headers=h, method=method)
    r = urllib.request.urlopen(req, timeout=600)
    out = r.read()
    return json.loads(out.decode('utf-8')) if out else None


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


def ensure_release():
    try:
        rel = gh_req('GET', f'/repos/{GH_REPO}/releases/tags/archive')
        return rel['id']
    except urllib.error.HTTPError:
        rel = gh_req('POST', f'/repos/{GH_REPO}/releases', {
            'tag_name': 'archive', 'name': '历史版本归档',
            'body': '本站历史版本安装包自动归档（由 GitHub Actions 每日同步）。',
            'draft': False, 'prerelease': False})
        return rel['id']


def list_assets(rid):
    assets = {}
    page = 1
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
    r = urllib.request.urlopen(req, timeout=600)
    return json.loads(r.read().decode('utf-8'))['browser_download_url']


def hard_delete(fid):
    for prefix in ['part:' + fid + ':', 'binpart:' + fid + ':']:
        for k in cf_list(prefix):
            cf_delete(k)
    cf_delete('file:' + fid)


def safe_name(name):
    return (name or 'file').replace('/', '_').replace('\\', '_')


def main():
    print(f'[{ "DRY-RUN" if DRY else "LIVE" }] 归档脚本启动，保留最新 {KEEP} 个版本')
    rels = cf_get_json('meta:releases') or []
    print(f'当前版本数: {len(rels)}')

    pending = []  # (rel_idx, file_idx, file)
    for ri, rel in enumerate(rels):
        if not ONLY_FILES and ri < KEEP:
            continue
        for fi, f in enumerate(rel.get('files', [])):
            if ONLY_FILES and f.get('id') not in ONLY_FILES:
                continue  # 测试模式：只要指定文件
            if f.get('github_url'):
                continue  # 已归档
            pending.append((ri, fi, f))

    if not pending:
        print('没有待归档的老版本文件，退出。')
        return

    print(f'发现 {len(pending)} 个待归档文件')
    rid = None
    assets = {}
    if not DRY:
        rid = ensure_release()
        assets = list_assets(rid)

    changed = False
    for ri, fi, f in pending:
        fid = f['id']
        meta = cf_get_json('file:' + fid)
        if not meta:
            print(f'  [跳过] {fid} 元数据已不存在（可能已被清理）: {f.get("name")}')
            continue
        try:
            data = assemble_file(fid, meta)
        except Exception as e:
            print(f'  [跳过] {fid} 拼接失败: {e}')
            continue
        size = int(meta.get('size') or 0)
        if size and len(data) != size:
            print(f'  [跳过] {fid} 大小不符 {len(data)} != {size}')
            continue
        aname = fid + '__' + safe_name(f.get('name'))
        print(f'  文件 {f.get("name")} ({len(data)} 字节) -> asset {aname}')
        if DRY:
            print('    [dry-run] 校验通过，未上传/未删除')
            continue
        url = assets.get(aname)
        if not url:
            url = upload_asset(rid, aname, data)
            assets[aname] = url
        f['github_url'] = url
        f['archived'] = True
        hard_delete(fid)
        changed = True
        print(f'    已归档: {url}')

    if changed and not DRY:
        cf_put('meta:releases', json.dumps(rels, ensure_ascii=False).encode('utf-8'), 'application/json')
        print('已回写 meta:releases 并释放 KV 空间。')
    print('归档完成。')


if __name__ == '__main__':
    main()
