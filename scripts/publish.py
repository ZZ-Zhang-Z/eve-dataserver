"""生成供本地同步的增量包（snapshot / 事件日包 / 事件当天包 / 历史日包）。

输出目录（默认 data/publish/）：

    snapshot.db.gz            订单全量快照（41.8 万行，约 7MB）
    events-YYYY-MM-DD.db.gz   某一天的全部变更事件（约 13MB）
    events-open.db.gz         当天滚动包，每轮覆盖
    history-YYYY-MM-DD.db.gz  某一天的成交历史（约 1MB）
    manifest.json             包清单：行数 / 字节数 / sha256 / 时间范围

为什么这样做（而不是导出 CSV 或直接传整库）：

1. 包本身就是一个 SQLite 文件。本地 ATTACH 后一条 INSERT SELECT 合并，
   不需要解析文本、不需要事务外的临时表，压缩率也最好。
2. 包内**不建任何二级索引**，只保留主键。这一项让 events 包从 200MB
   降到 13MB —— 源库里一半的物理占用是索引。
3. 事件包**故意不带自增 id**。本地的事件表 id 是自己的序列，如果包里
   带 id，跨库合并时会和本地已有行撞主键，INSERT OR IGNORE 会把真实
   数据静默丢掉。去掉 id 后由本地重新分配，配合唯一索引保证幂等。
4. 日包只对「已经过去的日期」生成，且已存在就跳过。当天的数据还在增长，
   生成出来必然不完整；等次日再生成才是定稿。

退出码见 runners/publish_once.py。
"""

import argparse
import gzip
import hashlib
import json
import os
import shutil
import sqlite3
import sys
import time
from datetime import datetime, timedelta, timezone

# EVEDataserver 根目录（本文件位于 EVEDataserver/scripts/）
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))  # 自包含副本：置顶以优先于项目根的同名模块

import paths  # noqa: E402

# 服务器与 EVE 的时区约定：所有「日期」按 CST 切分，与采集器的 skip_windows、
# 历史采集的 19:10 触发保持一致。固定 +8 偏移，不依赖系统 tzdata。
CST = timezone(timedelta(hours=8))
CST_OFFSET = 8 * 3600

DEFAULT_GZ_LEVEL = 6
DEFAULT_RETENTION_HOURS = 120
DEFAULT_HISTORY_DAYS = 7

ORDERS_COLUMNS = (
    'order_id', 'region_id', 'type_id', 'order_type', 'price',
    'volume_remain', 'volume_total', 'min_volume', 'is_buy_order',
    'duration', 'range', 'issued', 'system_id', 'location_id',
    'updated_at',
)

EVENT_COLUMNS = (
    'snapshot_ts', 'order_id', 'type_id', 'location_id', 'is_buy_order',
    'event_type', 'old_price', 'new_price', 'old_volume_remain',
    'new_volume_remain', 'delta_pct',
)

HISTORY_COLUMNS = (
    'region_id', 'type_id', 'date', 'average', 'highest', 'lowest',
    'order_count', 'volume',
)

ORDERS_DDL = """
CREATE TABLE market_orders (
    order_id INTEGER PRIMARY KEY,
    region_id INTEGER NOT NULL,
    type_id INTEGER NOT NULL,
    order_type TEXT NOT NULL,
    price REAL NOT NULL,
    volume_remain INTEGER NOT NULL,
    volume_total INTEGER NOT NULL,
    min_volume INTEGER NOT NULL,
    is_buy_order INTEGER NOT NULL,
    duration INTEGER NOT NULL,
    range INTEGER NOT NULL,
    issued TIMESTAMP NOT NULL,
    system_id INTEGER NOT NULL,
    location_id INTEGER NOT NULL,
    updated_at TIMESTAMP
)
"""

# 注意：没有 id 列（见模块文档第 3 点）
EVENTS_DDL = """
CREATE TABLE market_order_events (
    snapshot_ts INTEGER NOT NULL,
    order_id INTEGER NOT NULL,
    type_id INTEGER NOT NULL,
    location_id INTEGER,
    is_buy_order INTEGER NOT NULL,
    event_type TEXT NOT NULL,
    old_price REAL,
    new_price REAL,
    old_volume_remain INTEGER,
    new_volume_remain INTEGER,
    delta_pct REAL
)
"""

HISTORY_DDL = """
CREATE TABLE market_history (
    region_id INTEGER NOT NULL,
    type_id INTEGER NOT NULL,
    date TEXT NOT NULL,
    average REAL NOT NULL,
    highest REAL NOT NULL,
    lowest REAL NOT NULL,
    order_count INTEGER NOT NULL,
    volume INTEGER NOT NULL,
    PRIMARY KEY (region_id, type_id, date)
)
"""


# ---------------------------------------------------------------- 时间工具

def day_start(day):
    """某一天的 00:00:00 (CST) 对应的 unix 时间戳。"""
    return int(datetime(day.year, day.month, day.day, tzinfo=CST).timestamp())


def day_bounds(day):
    return day_start(day), day_start(day + timedelta(days=1))


def cst_day(ts):
    return datetime.fromtimestamp(ts, CST).date()


def fmt_ts(ts):
    return datetime.fromtimestamp(ts, CST).strftime('%Y-%m-%d %H:%M:%S')


# ---------------------------------------------------------------- 文件工具

def sha256_of(path):
    digest = hashlib.sha256()
    with open(path, 'rb') as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b''):
            digest.update(chunk)
    return digest.hexdigest()


def gzip_file(src, dst, level):
    """流式压缩，避免把整个库读进内存。"""
    with open(src, 'rb') as fin, gzip.open(dst, 'wb', compresslevel=level) as fout:
        shutil.copyfileobj(fin, fout, 1 << 20)
    return os.path.getsize(dst)


def write_manifest(out_dir, payload):
    """原子替换：本地读者要么看到旧的完整文件，要么看到新的，不会读到半个。"""
    tmp = os.path.join(out_dir, 'manifest.json.tmp')
    final = os.path.join(out_dir, 'manifest.json')
    with open(tmp, 'w', encoding='utf-8') as fh:
        json.dump(payload, fh, ensure_ascii=False, indent=1)
        fh.write('\n')
    os.replace(tmp, final)


# ---------------------------------------------------------------- 打包核心

def build_package(pkg_db, source_db, ddl, insert_sql, table, params=()):
    """在 pkg_db 里建一张无索引的表，用 ATTACH 从源库灌数据。返回行数。

    源库以普通连接打开并只执行 SELECT：WAL 模式下读不阻塞采集器的写，
    且读到的是事务一致快照，不会出现半轮的数据。

    行数用 COUNT(*) 取，不用 cursor.rowcount —— 后者对 INSERT ... SELECT
    在部分 SQLite 版本返回 -1（服务器是 3.26），一旦写进 manifest 变成 0，
    本地会把它当成空包跳过，事件就永远同步不下来。
    """
    if os.path.exists(pkg_db):
        os.remove(pkg_db)

    conn = sqlite3.connect(pkg_db)
    try:
        conn.execute('PRAGMA journal_mode=OFF')
        conn.execute('PRAGMA synchronous=OFF')
        conn.execute('ATTACH DATABASE ? AS src', (source_db,))
        conn.execute(ddl)
        conn.execute(insert_sql, params)
        conn.commit()
        rows = conn.execute(f'SELECT COUNT(*) FROM {table}').fetchone()[0]
    finally:
        conn.close()
    return rows


def build_snapshot(source_db, out_dir, work_dir, gz_level):
    """订单全量快照。每轮重建——表结构决定主表只有最新一份。"""
    meta = sqlite3.connect(source_db)
    try:
        row = meta.execute(
            'SELECT snapshot_ts, order_count FROM market_order_snapshots '
            'ORDER BY snapshot_ts DESC LIMIT 1').fetchone()
    except sqlite3.OperationalError:
        row = None
    finally:
        meta.close()

    snapshot_ts = (row[0] if row else int(time.time()))
    expected_rows = (row[1] if row and row[1] else 0)

    pkg_db = os.path.join(work_dir, 'snapshot.db')
    cols = ', '.join(ORDERS_COLUMNS)
    rows = build_package(
        pkg_db, source_db, ORDERS_DDL,
        f'INSERT INTO market_orders ({cols}) SELECT {cols} FROM src.market_orders ORDER BY order_id',
        'market_orders')

    if expected_rows and rows and rows < expected_rows * 0.95:
        # 源库正在被写或者快照元数据滞后，不致命；只是记一笔，由调用方打日志
        print(f'[warn] snapshot 行数 {rows} 低于快照元数据 {expected_rows}', flush=True)

    gz_path = os.path.join(out_dir, 'snapshot.db.gz')
    tmp_path = gz_path + '.tmp'
    size = gzip_file(pkg_db, tmp_path, gz_level)
    os.replace(tmp_path, gz_path)
    os.remove(pkg_db)

    return {
        'file': 'snapshot.db.gz',
        'snapshot_ts': snapshot_ts,
        'snapshot_ts_str': fmt_ts(snapshot_ts),
        'rows': rows,
        'bytes': size,
        'sha256': sha256_of(gz_path),
    }


def list_event_days(source_db):
    """按 CST 日切分，返回 [(date, rows, min_ts, max_ts)]，只统计不取明细。"""
    conn = sqlite3.connect(source_db)
    try:
        rows = conn.execute(f'''
            SELECT CAST((snapshot_ts + {CST_OFFSET}) / 86400 AS INTEGER) AS day_no,
                   COUNT(*), MIN(snapshot_ts), MAX(snapshot_ts)
            FROM market_order_events
            GROUP BY day_no ORDER BY day_no
        ''').fetchall()
    except sqlite3.OperationalError:
        rows = []
    finally:
        conn.close()

    result = []
    for day_no, count, min_ts, max_ts in rows:
        # day_no 是「CST 第几天」的序号，day_no*86400 恰好是那一天的 UTC 零点，
        # 直接取 date 就是对应日期。不能再减 CST_OFFSET —— 减完不足一整日，
        # 会把日期整体往前挪一天，导致分组日期和打包范围对不上。
        day = datetime.fromtimestamp(day_no * 86400, timezone.utc).date()
        result.append((day, count, min_ts, max_ts))
    return result


def build_event_day(source_db, out_dir, work_dir, day, gz_level):
    start, end = day_bounds(day)
    pkg_db = os.path.join(work_dir, f'events-{day}.db')
    cols = ', '.join(EVENT_COLUMNS)
    # 按 (snapshot_ts, order_id) 排序落盘：同代数据相邻，gzip 压缩率明显更好，
    # 本地合并后也是有序的，区间查询直接走索引。
    rows = build_package(
        pkg_db, source_db, EVENTS_DDL,
        f'INSERT INTO market_order_events ({cols}) '
        f'SELECT {cols} FROM src.market_order_events '
        f'WHERE snapshot_ts >= ? AND snapshot_ts < ? '
        f'ORDER BY snapshot_ts, order_id',
        'market_order_events', (start, end))

    name = f'events-{day}.db.gz'
    gz_path = os.path.join(out_dir, name)
    tmp_path = gz_path + '.tmp'
    size = gzip_file(pkg_db, tmp_path, gz_level)
    os.replace(tmp_path, gz_path)
    os.remove(pkg_db)

    return {
        'file': name,
        'day': str(day),
        'final': True,
        'rows': rows,
        'min_ts': start,
        'max_ts': end - 1,
        'bytes': size,
        'sha256': sha256_of(gz_path),
    }


def build_event_open(source_db, out_dir, work_dir, day, gz_level):
    """当天滚动包：00:00 至今。每轮覆盖，当天数据还在长。"""
    start, _ = day_bounds(day)
    now = int(time.time())
    pkg_db = os.path.join(work_dir, 'events-open.db')
    cols = ', '.join(EVENT_COLUMNS)
    rows = build_package(
        pkg_db, source_db, EVENTS_DDL,
        f'INSERT INTO market_order_events ({cols}) '
        f'SELECT {cols} FROM src.market_order_events '
        f'WHERE snapshot_ts >= ? AND snapshot_ts <= ? '
        f'ORDER BY snapshot_ts, order_id',
        'market_order_events', (start, now))

    gz_path = os.path.join(out_dir, 'events-open.db.gz')
    tmp_path = gz_path + '.tmp'
    size = gzip_file(pkg_db, tmp_path, gz_level)
    os.replace(tmp_path, gz_path)
    os.remove(pkg_db)

    return {
        'file': 'events-open.db.gz',
        'day': str(day),
        'final': False,
        'rows': rows,
        'min_ts': start,
        'max_ts': now,
        'bytes': size,
        'sha256': sha256_of(gz_path),
    }


def build_history_days(source_db, out_dir, work_dir, gz_level, keep_days, today):
    """历史按数据日期（date 列）切包，只保留最近 keep_days 天。

    更早的日期不会再有新数据，本地早就同步过了，再传没有意义。
    """
    conn = sqlite3.connect(source_db)
    try:
        days = conn.execute(
            'SELECT date, COUNT(*) FROM market_history '
            'GROUP BY date ORDER BY date DESC LIMIT ?', (keep_days,)).fetchall()
    except sqlite3.OperationalError:
        days = []
    finally:
        conn.close()

    packages = []
    for day_str, expected in days:
        name = f'history-{day_str}.db.gz'
        gz_path = os.path.join(out_dir, name)

        if os.path.exists(gz_path):
            # 已定稿的数据不会再变；用现有文件的元信息，不重压
            packages.append({
                'file': name,
                'day': day_str,
                'rows': expected,
                'bytes': os.path.getsize(gz_path),
                'sha256': sha256_of(gz_path),
            })
            continue

        pkg_db = os.path.join(work_dir, f'history-{day_str}.db')
        cols = ', '.join(HISTORY_COLUMNS)
        rows = build_package(
            pkg_db, source_db, HISTORY_DDL,
            f'INSERT INTO market_history ({cols}) '
            f'SELECT {cols} FROM src.market_history WHERE date = ? ORDER BY type_id',
            'market_history', (day_str,))

        tmp_path = gz_path + '.tmp'
        size = gzip_file(pkg_db, tmp_path, gz_level)
        os.replace(tmp_path, gz_path)
        os.remove(pkg_db)

        packages.append({
            'file': name,
            'day': day_str,
            'rows': rows,
            'bytes': size,
            'sha256': sha256_of(gz_path),
        })

    return packages


def cleanup(out_dir, keep_files, retention_hours, history_keep_days, now):
    """删掉不再需要同步的包：事件超出保留窗口、历史超出本地可能需要的天数。"""
    keep = set(keep_files)
    removed = []
    today = cst_day(now)
    history_cutoff = today - timedelta(days=history_keep_days)

    for name in os.listdir(out_dir):
        if not name.endswith('.db.gz'):
            continue
        if name in keep:
            continue
        path = os.path.join(out_dir, name)
        try:
            if name.startswith('events-'):
                # 只删有明确日期的日包；events-open 每轮都在 keep 里
                day_str = name[len('events-'):-len('.db.gz')]
                day = datetime.strptime(day_str, '%Y-%m-%d').date()
                start, _ = day_bounds(day)
                if start >= now - retention_hours * 3600:
                    continue
            elif name.startswith('history-'):
                day = datetime.strptime(name[len('history-'):-len('.db.gz')], '%Y-%m-%d').date()
                if day >= history_cutoff:
                    continue
            else:
                continue
            os.remove(path)
            removed.append(name)
        except (ValueError, OSError) as exc:
            print(f'[warn] 清理 {name} 失败：{exc}', flush=True)
    return removed


# ---------------------------------------------------------------- 入口

def build_all(out_dir=None, work_dir=None, retention_hours=DEFAULT_RETENTION_HOURS,
              history_days=DEFAULT_HISTORY_DAYS, gz_level=DEFAULT_GZ_LEVEL,
              rebuild=False, source_orders=None, source_history=None):
    """生成全部包并返回 manifest 字典。"""
    out_dir = out_dir or os.path.join(paths.DATA_DIR, 'publish')
    work_dir = work_dir or os.path.join(paths.DATA_DIR, 'publish', '.work')
    source_orders = source_orders or paths.DB_FILES['market_orders']
    source_history = source_history or paths.DB_FILES['market_history']

    os.makedirs(out_dir, exist_ok=True)
    os.makedirs(work_dir, exist_ok=True)

    for db in (source_orders, source_history):
        if not os.path.exists(db):
            raise FileNotFoundError(f'源库不存在：{db}')

    now = int(time.time())
    today = cst_day(now)

    snapshot = build_snapshot(source_orders, out_dir, work_dir, gz_level)

    events = []
    for day, count, min_ts, max_ts in list_event_days(source_orders):
        name = f'events-{day}.db.gz'
        path = os.path.join(out_dir, name)
        if day >= today:
            continue  # 当天走 open 包
        if os.path.exists(path) and not rebuild:
            events.append({
                'file': name, 'day': str(day), 'final': True, 'rows': count,
                'min_ts': min_ts, 'max_ts': max_ts,
                'bytes': os.path.getsize(path), 'sha256': sha256_of(path),
            })
            continue
        if not count:
            continue  # 空日包没有意义，本地也不需要它来推进水位
        # 不按「是否已滚出保留窗口」过滤：数据还在源库里就说明 retention
        # 尚未删到它，本地可能正缺这一段。源库的保留策略本身就是唯一依据。
        events.append(build_event_day(source_orders, out_dir, work_dir, day, gz_level))

    events.append(build_event_open(source_orders, out_dir, work_dir, today, gz_level))

    history = build_history_days(source_history, out_dir, work_dir, gz_level,
                                 history_days, today)

    keep = [snapshot['file']] + [p['file'] for p in events] + [p['file'] for p in history]
    removed = cleanup(out_dir, keep, retention_hours, history_days, now)

    manifest = {
        'version': 1,
        'generated_at': now,
        'generated_at_str': fmt_ts(now),
        'retention_hours': retention_hours,
        'snapshot': snapshot,
        'events': events,
        'history': history,
        'removed': removed,
        'total_bytes': sum(p['bytes'] for p in [snapshot] + events + history),
    }
    write_manifest(out_dir, manifest)

    # .work 目录只在生成期间用，收尾清掉避免占据磁盘
    shutil.rmtree(work_dir, ignore_errors=True)
    return manifest


def main(argv=None):
    parser = argparse.ArgumentParser(description='生成供本地同步的增量包')
    parser.add_argument('--out-dir', default=None,
                        help='输出目录，默认 data/publish')
    parser.add_argument('--retention-hours', type=int, default=DEFAULT_RETENTION_HOURS,
                        help='事件保留窗口，与采集器一致，默认 120')
    parser.add_argument('--history-days', type=int, default=DEFAULT_HISTORY_DAYS,
                        help='保留最近几天的历史包，默认 7')
    parser.add_argument('--gz-level', type=int, default=DEFAULT_GZ_LEVEL,
                        help='gzip 压缩级别，默认 6')
    parser.add_argument('--rebuild', action='store_true',
                        help='强制重建所有日包（默认已存在就跳过）')
    args = parser.parse_args(argv)

    manifest = build_all(
        out_dir=args.out_dir, retention_hours=args.retention_hours,
        history_days=args.history_days, gz_level=args.gz_level,
        rebuild=args.rebuild)

    print(f"snapshot  {manifest['snapshot']['rows']:>9,} 行  "
          f"{manifest['snapshot']['bytes'] / 1048576:6.1f} MB  "
          f"ts={manifest['snapshot']['snapshot_ts_str']}", flush=True)
    for pkg in manifest['events']:
        print(f"events    {pkg['rows']:>9,} 行  {pkg['bytes'] / 1048576:6.1f} MB  "
              f"{pkg['day']}  final={pkg['final']}", flush=True)
    for pkg in manifest['history']:
        print(f"history   {pkg['rows']:>9,} 行  {pkg['bytes'] / 1048576:6.1f} MB  "
              f"{pkg['day']}", flush=True)
    print(f"合计 {manifest['total_bytes'] / 1048576:.1f} MB，"
          f"清理 {len(manifest['removed'])} 个过期包", flush=True)
    return 0


if __name__ == '__main__':
    sys.exit(main())
