"""publish 单轮：生成供本地同步的增量包。

挂在 orders 之后每 15 分钟跑一次。做的事很轻：把订单快照、当天事件、
缺失的日包重新打一遍，再写 manifest。CPU 占用约 2-4 秒。

为什么不放在 orders runner 内部：两者职责不同，而且 orders 失败时
publish 仍应该跑（用上一份快照打出来的包是旧的，但本地同步逻辑按
snapshot_ts 判断，不会误以为新数据）。分开还有一个好处——出问题时
能单独 --once publish 排查。

退出码：
  0  成功
  1  未预期异常
  4  磁盘空间不足（低于 MIN_FREE_MB，默认 1024）
"""

import os
import shutil
import sys
import traceback

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(HERE, 'scripts'))
sys.path.insert(0, HERE)

import paths  # noqa: E402
import publish  # noqa: E402

MIN_FREE_MB = int(os.environ.get('EVE_PUBLISH_MIN_FREE_MB', '1024'))


def check_disk():
    """包目录要再放一份压缩产物，空间不足时宁可跳过也不要写坏 manifest。"""
    target = paths.DATA_DIR
    try:
        usage = shutil.disk_usage(target)
    except OSError as exc:
        print(f'[warn] 无法读取磁盘信息：{exc}', flush=True)
        return True
    free_mb = usage.free / 1048576
    if free_mb < MIN_FREE_MB:
        print(f'[error] 可用磁盘 {free_mb:.0f}MB < {MIN_FREE_MB}MB，跳过本轮发布', flush=True)
        return False
    return True


def main():
    if not check_disk():
        return 4

    retention = int(os.environ.get('EVE_RETENTION_HOURS', '120'))
    history_days = int(os.environ.get('EVE_HISTORY_KEEP_DAYS', '7'))

    try:
        manifest = publish.build_all(retention_hours=retention,
                                     history_days=history_days)
    except FileNotFoundError as exc:
        # 源库还没建出来（首次部署、orders 尚未跑过）：不是故障
        print(f'[skip] {exc}', flush=True)
        return 0
    except Exception:
        traceback.print_exc()
        return 1

    snap = manifest['snapshot']
    final_days = [p for p in manifest['events'] if p['final']]
    open_pkg = next((p for p in manifest['events'] if not p['final']), None)
    print(
        f"已发布 snapshot(ts={snap['snapshot_ts_str']}, {snap['rows']:,} 行, "
        f"{snap['bytes'] / 1048576:.1f}MB) + 日包 {len(final_days)} 个 + "
        f"当天包 {open_pkg['rows'] if open_pkg else 0:,} 行 + "
        f"历史 {len(manifest['history'])} 天，合计 "
        f"{manifest['total_bytes'] / 1048576:.1f}MB", flush=True)
    return 0


if __name__ == '__main__':
    sys.exit(main())
