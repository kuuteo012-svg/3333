"""Local aggregate diagnostics. No account names, messages, codes, keys or URLs."""
import argparse
import collections
import re
import sqlite3
from pathlib import Path

PATTERNS = {'edge_attach_timeout': r'connect_over_cdp.*Timeout', 'connection_closed': r'Server closed the connection', 'ram_warning': r'RAM cao:', 'media_timeout': r'reason=ocr_stream_timeout', 'media_filtered': r'reason=(?:media_not_ocr_allowed|ocr_video_disabled)', 'manual_verification': r'đang chờ xác minh thủ công', 'rate_limit': r'HTTP 429|Too Many Requests', 'no_account': r'NO_ACCOUNT', 'loop_lag_gt_1s': r'\[EventLoop\] lag=(?:[1-9]\d{3,})ms'}

def inspect_db(path):
    print('\nDB:', path.name)
    if not path.is_file():
        print('  missing'); return
    try:
        with sqlite3.connect(path.resolve().as_uri()+'?mode=ro', uri=True, timeout=2) as c:
            c.execute('PRAGMA query_only=ON')
            print('  quick_check:', 'OK' if c.execute('PRAGMA quick_check').fetchall()==[('ok',)] else 'CHECK REQUIRED')
            names = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            for t in ('telegram_inbox','telegram_inbox_items','telegram_poll_cursor','code_submission','submission_log','account_success_done','account_exhausted'):
                if t in names:
                    print(f'  {t}:',c.execute(f'SELECT count(*) FROM {t}').fetchone()[0])
                    if t in ('telegram_inbox','telegram_inbox_items'):
                        print('    status counts:', c.execute(f'SELECT status,count(*) FROM {t} GROUP BY status').fetchall())
            if 'telegram_inbox_items' in names:
                print('  duplicate identity groups:', c.execute('SELECT count(*) FROM (SELECT inbox_id,domain,code,fanout_index FROM telegram_inbox_items GROUP BY inbox_id,domain,code,fanout_index HAVING count(*)>1)').fetchone()[0])
    except sqlite3.Error as e:
        print('  read failed:',type(e).__name__)

def main():
    ap=argparse.ArgumentParser(); ap.add_argument('--root',default='.'); args=ap.parse_args(); root=Path(args.root)
    try:
        import psutil
        vm=psutil.virtual_memory(); print(f'RAM: {vm.percent:.1f}% (available {vm.available/1024**3:.2f} GiB)')
        print(f'CPU: {psutil.cpu_percent(interval=1):.1f}%')
        edge=[]
        for pr in psutil.process_iter(['name','memory_info']):
            try:
                if (pr.info['name'] or '').lower()=='msedge.exe': edge.append(pr.info['memory_info'].rss)
            except (psutil.Error,AttributeError): pass
        print(f'Edge processes: {len(edge)}; sum RSS (may count shared pages): {sum(edge)/1024**3:.2f} GiB')
    except ImportError: print('psutil unavailable; resource snapshot skipped')
    for n in ('telegram_inbox.db','code_history.db'):
        path=root/'data'/n
        inspect_db(path if path.exists() else root/n)
    log=root/'bot_activity.log'
    if not log.exists(): log=root/'logs'/'bot_activity.log'
    if log.is_file():
        counts=collections.Counter(); push=collections.Counter(); total=0
        for line in log.open(encoding='utf-8',errors='replace'):
            total+=1
            for name,pattern in PATTERNS.items():
                if re.search(pattern,line,re.I): counts[name]+=1
            if '[Telegram accepted]' in line:
                m=re.search(r'\bsource=(\w+)',line)
                if m: push[m.group(1) if m.group(1) in ('push','poll','channel_diff','channel_difference') else 'other']+=1
        print('\nLog lines:',total,'\nPattern counts (not unique incidents):',dict(counts),'\nAccepted sources:',dict(push))
    else: print('\nLog missing')
if __name__=='__main__': main()
