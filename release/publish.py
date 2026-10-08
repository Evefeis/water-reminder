#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""按功能线创建 GitHub Release 并上传对应 exe。

用法：
    export GITHUB_TOKEN=ghp_xxx
    python release/publish.py            # 建 Release + 传附件
    python release/publish.py --tag-only  # 只建 Release 不传附件

说明：
    - tag 名用 ASCII（GitHub 会静默拒绝非 ASCII 附件名，tag 名同理求稳）
    - 附件名统一 ASCII，中文原名写在 Release body 里
    - 私有仓库的 browser_download_url 未登录时返回 404，属正常现象
"""
import json
import mimetypes
import os
import sys
import urllib.error
import urllib.parse
import urllib.request

REPO = "Evefeis/water-reminder"
API = "https://api.github.com"
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# (tag, 显示名, 说明文件, [(本地exe, 上传名)], 是否预发布)
MILESTONES = [
    ("v3.2.0", "喝水提醒 v3.2.0（结构化包版）",
     "release/notes/v3.2.0.md",
     [(r"tray_reminder_v3.2\tray_reminder_v3\dist\WaterReminder.exe",
       "WaterReminder-v3.2.0.exe")],
     False),

    ("full", "喝水提醒 · 完整版",
     "release/notes/full.md",
     [(r"dist\喝水提醒.exe", "WaterReminder-Full.exe")],
     True),

    ("animated", "喝水提醒 · 动画版",
     "release/notes/animated.md",
     [(r"dist\喝水提醒_备份20260929.exe", "WaterReminder-Animated.exe")],
     True),

    ("float", "喝水提醒 · 桌面悬浮版（Tom）",
     "release/notes/float.md",
     [(r"dist_v2\喝水提醒_悬浮版.exe", "WaterReminder-Float.exe")],
     False),
]


def _req(url, method="GET", data=None, headers=None):
    req = urllib.request.Request(API + url, data=data, method=method)
    req.add_header("Authorization", "Bearer " + TOKEN)
    req.add_header("Accept", "application/vnd.github+json")
    req.add_header("X-GitHub-Api-Version", "2022-11-28")
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    with urllib.request.urlopen(req) as r:
        return json.loads(r.read().decode())


def existing_tags():
    try:
        out = os.popen(f'git ls-remote --tags git@github.com:{REPO}.git').read()
        return {ln.split("refs/tags/")[-1].replace("^{}", "").strip()
                for ln in out.splitlines() if "refs/tags/" in ln}
    except Exception:
        return set()


def ensure_tag(tag, sha):
    if tag in existing_tags():
        return f"tag {tag} 已存在"
    os.system(f'git tag -a "{tag}" -m "release: {tag}" "{sha}"')
    os.system(f'git push origin "{tag}"')
    return f"tag {tag} 已创建并推送"


def create_release(tag, name, body, prerelease):
    data = json.dumps({
        "tag_name": tag, "name": name, "body": body,
        "prerelease": prerelease, "draft": False,
    }).encode()
    return _req(f"/repos/{REPO}/releases", "POST", data,
                {"Content-Type": "application/json"})


def upload(upload_url, path, name):
    # upload_url 形如 .../assets{?name,label}，需截掉模板段再拼查询串
    full = upload_url.split("{")[0] + "?name=" + urllib.parse.quote(name)
    data = open(path, "rb").read()
    ctype = mimetypes.guess_type(name)[0] or "application/octet-stream"
    req = urllib.request.Request(full, data=data, method="PUT")
    req.add_header("Authorization", "Bearer " + TOKEN)
    req.add_header("Content-Type", ctype)
    req.add_header("Content-Length", str(len(data)))
    req.add_header("X-GitHub-Api-Version", "2022-11-28")
    with urllib.request.urlopen(req) as r:
        return json.loads(r.read().decode())


def main():
    global TOKEN
    TOKEN = os.environ.get("GITHUB_TOKEN", "")
    if not TOKEN:
        print("[错误] 未设置 GITHUB_TOKEN")
        print("  https://github.com/settings/tokens/new  → 勾选 repo 权限")
        return 1

    tag_only = "--tag-only" in sys.argv
    sha = os.popen("git rev-parse HEAD").read().strip()
    ok = fail = 0

    for tag, name, notes, assets, pre in MILESTONES:
        print("=" * 52)
        print(f"  {tag}   {name}")
        print("=" * 52)

        notes_path = os.path.join(ROOT, notes.replace("/", os.sep))
        if not os.path.isfile(notes_path):
            print(f"[跳过] 说明文件不存在：{notes}")
            fail += 1
            continue
        body = open(notes_path, encoding="utf-8").read()

        try:
            print(" ", ensure_tag(tag, sha))
            rel = create_release(tag, name, body, pre)
            print(f"  Release 已建 id={rel['id']}  {'预发布' if rel['prerelease'] else '正式'}")
        except urllib.error.HTTPError as e:
            msg = e.read().decode(errors="ignore")[:200]
            if "already_exists" in msg:
                print(f"[跳过] Release 已存在：{tag}")
                rel = None
            else:
                print(f"  [错误] 建 Release 失败 HTTP {e.code}: {msg}")
                fail += 1
                continue
        except Exception as e:  # noqa: BLE001
            print(f"  [错误] {e}")
            fail += 1
            continue

        if tag_only:
            ok += 1
            print()
            continue

        for local, remote in assets:
            p = os.path.join(ROOT, local.replace("/", os.sep))
            if not os.path.isfile(p):
                print(f"  [跳过] exe 不存在：{local}")
                fail += 1
                continue
            size = os.path.getsize(p)
            print(f"  上传 {local}")
            print(f"    {size / 1048576:.1f} MB → {remote}")
            try:
                if rel is None:  # 已存在则重新查 upload_url
                    for r in _req(f"/repos/{REPO}/releases?per_page=100"):
                        if r["tag_name"] == tag:
                            rel = r
                            break
                res = upload(rel["upload_url"], p, remote)
                print(f"    ✓ {res['name']}  {res['size'] / 1048576:.1f} MB")
                ok += 1
            except Exception as e:  # noqa: BLE001
                print(f"    ✗ 上传失败：{e}")
                fail += 1
        print()

    print("=" * 52)
    print(f"  成功 {ok} / 失败 {fail}")
    print(f"  https://github.com/{REPO}/releases")
    print("=" * 52)
    return 0 if fail == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
