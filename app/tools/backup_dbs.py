# -*- coding: utf-8 -*-
"""SQLite WAL 模式安全热备份脚本。

特点：
  1. 使用官方 sqlite3.Connection.backup() API，在线热备不破坏正在运行的 WAL 数据库；
  2. 只读源库（mode=ro），绝不向源库写入或触发 checkpoint 冲突；
  3. 备份后自动执行 PRAGMA integrity_check，校验通过再落盘；
  4. 自动清理超过 --keep-days（默认 30 天）的旧备份目录。

用法：
  python app/tools/backup_dbs.py                    # 备份 data/*.db 到 backups/<时间戳>/
  python app/tools/backup_dbs.py --keep-days 14     # 仅保留近 14 天
  python app/tools/backup_dbs.py --dry-run          # 仅查看待备份列表，不写盘
"""
import argparse
import datetime
import os
import shutil
import sqlite3
import sys

APP_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if APP_DIR not in sys.path:
    sys.path.insert(0, APP_DIR)

from core import paths  # noqa: E402


def list_db_files(data_dir):
    if not os.path.isdir(data_dir):
        return []
    out = []
    for name in sorted(os.listdir(data_dir)):
        if name.lower().endswith('.db'):
            full = os.path.join(data_dir, name)
            if os.path.isfile(full):
                out.append(full)
    return out


def backup_one(src_path, dst_path):
    """在线热备份单个 SQLite 库并做 integrity_check。"""
    tmp_path = dst_path + '.tmp'
    if os.path.exists(tmp_path):
        os.remove(tmp_path)

    src_uri = 'file:%s?mode=ro' % src_path.replace('\\', '/')
    src_con = sqlite3.connect(src_uri, uri=True, timeout=30.0)
    dst_con = sqlite3.connect(tmp_path)
    try:
        src_con.execute('PRAGMA busy_timeout=15000')
        src_con.backup(dst_con)
        dst_con.commit()
        row = dst_con.execute('PRAGMA integrity_check').fetchone()
        ok = bool(row and str(row[0]).lower() == 'ok')
        if not ok:
            raise RuntimeError('integrity_check failed: %r' % (row,))
    except Exception:
        dst_con.close()
        src_con.close()
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except Exception:
                pass
        raise
    else:
        dst_con.close()
        src_con.close()
        os.replace(tmp_path, dst_path)
    return os.path.getsize(dst_path)


def prune_old_backups(backup_root, keep_days):
    """删除 backup_root 下超过 keep_days 天的 YYYY-MM-DD* 子目录。"""
    if keep_days <= 0 or not os.path.isdir(backup_root):
        return []
    cutoff = datetime.date.today() - datetime.timedelta(days=keep_days)
    removed = []
    for name in sorted(os.listdir(backup_root)):
        full = os.path.join(backup_root, name)
        if not os.path.isdir(full) or len(name) < 10:
            continue
        try:
            d = datetime.datetime.strptime(name[:10], '%Y-%m-%d').date()
        except ValueError:
            continue
        if d < cutoff:
            shutil.rmtree(full, ignore_errors=True)
            removed.append(name)
    return removed


def run_backup(data_dir=None, backup_root=None, keep_days=30, dry_run=False):
    data_dir = data_dir or paths.DATA_DIR
    backup_root = backup_root or os.path.join(paths.ROOT, 'backups')
    dbs = list_db_files(data_dir)
    if not dbs:
        print('[backup] 未在 %s 找到任何 .db 文件' % data_dir)
        return {'ok': True, 'dir': None, 'files': [], 'errors': [], 'pruned': []}

    stamp = datetime.datetime.now().strftime('%Y-%m-%d_%H%M%S')
    target_dir = os.path.join(backup_root, stamp)
    if dry_run:
        print('[backup][dry-run] 目标目录: %s' % target_dir)
        for p in dbs:
            print('  - %s (%d bytes)' % (os.path.basename(p), os.path.getsize(p)))
        return {'ok': True, 'dir': target_dir, 'files': [os.path.basename(p) for p in dbs],
                'errors': [], 'pruned': []}

    os.makedirs(target_dir, exist_ok=True)
    done, errors = [], []
    for src in dbs:
        name = os.path.basename(src)
        dst = os.path.join(target_dir, name)
        try:
            size = backup_one(src, dst)
            done.append({'name': name, 'size': size})
            print('[backup] OK   %-20s -> %s (%d bytes)' % (name, dst, size))
        except Exception as e:
            errors.append({'name': name, 'error': repr(e)})
            print('[backup] FAIL %-20s : %r' % (name, e), file=sys.stderr)

    pruned = prune_old_backups(backup_root, keep_days)
    if pruned:
        print('[backup] 已清理 %d 天前旧备份: %s' % (keep_days, ', '.join(pruned)))

    return {
        'ok': len(errors) == 0,
        'dir': target_dir,
        'files': done,
        'errors': errors,
        'pruned': pruned,
    }


def main():
    parser = argparse.ArgumentParser(description='SQLite WAL 安全热备份工具')
    parser.add_argument('--data-dir', default='', help='源数据库目录（默认 core.paths.DATA_DIR）')
    parser.add_argument('--out-dir', default='', help='备份根目录（默认 <ROOT>/backups）')
    parser.add_argument('--keep-days', type=int, default=30, help='保留最近 N 天备份（默认 30）')
    parser.add_argument('--dry-run', action='store_true', help='仅列出待备份库，不写盘')
    args = parser.parse_args()

    res = run_backup(
        data_dir=args.data_dir or None,
        backup_root=args.out_dir or None,
        keep_days=args.keep_days,
        dry_run=args.dry_run,
    )
    sys.exit(0 if res['ok'] else 1)


if __name__ == '__main__':
    main()
